# -*- coding: utf-8 -*-
"""Additive AadiXHost utilities; existing hosting handlers and UI remain unchanged."""
import os, re, sqlite3, tempfile, threading, time, ipaddress, socket, io, base64, posixpath, hashlib, hmac, struct
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import urlparse
import requests


def register_addons(bot, owner_id, database_path, data_dir, logger, subscription_cache=None, active_user_ids=None, upload_dir=None):
    # Add-on tables live in the existing SQLite DB so backups and transactions cover them too.
    addon_db = database_path

    @contextmanager
    def dbopen():
        db = sqlite3.connect(addon_db, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def now():
        return datetime.now().astimezone()

    def audit(actor, action, detail=""):
        try:
            with dbopen() as db:
                db.execute("INSERT INTO audit(actor,action,detail,created_at) VALUES(?,?,?,?)",
                           (int(actor), action[:80], str(detail)[:800], now().isoformat()))
        except Exception:
            logger.exception("Add-on audit write failed")

    totp_secret = os.environ.get("ADMIN_TOTP_SECRET", "").strip().replace(" ", "").upper()
    owner_sessions = {}
    owner_session_lock = threading.RLock()

    def verify_totp(code):
        if not totp_secret or not re.fullmatch(r"\d{6}", str(code or "")):
            return False
        try:
            key = base64.b32decode(totp_secret + "=" * ((8 - len(totp_secret) % 8) % 8), casefold=True)
            counter = int(time.time() // 30)
            for offset in (-1, 0, 1):
                digest = hmac.new(key, struct.pack(">Q", counter + offset), hashlib.sha1).digest()
                pos = digest[-1] & 0x0F
                value = (struct.unpack(">I", digest[pos:pos + 4])[0] & 0x7FFFFFFF) % 1000000
                if hmac.compare_digest("%06d" % value, str(code)):
                    return True
        except Exception:
            logger.exception("TOTP verification configuration error")
        return False

    @bot.message_handler(commands=["admin2fa"])
    def admin2fa_cmd(message):
        if message.from_user.id != owner_id:
            bot.reply_to(message, "Owner only.")
            return
        if not totp_secret:
            bot.reply_to(message, "ADMIN_TOTP_SECRET is not configured in the host environment.")
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not verify_totp(parts[1].strip()):
            bot.reply_to(message, "Invalid or missing 2FA code. Use your authenticator's current 6-digit code.")
            return
        with owner_session_lock:
            owner_sessions[owner_id] = time.time() + 600
        bot.reply_to(message, "🔐 Owner add-on session unlocked for 10 minutes.")

    @bot.message_handler(commands=["admin2fa_logout"])
    def admin2fa_logout_cmd(message):
        if message.from_user.id != owner_id:
            bot.reply_to(message, "Owner only.")
            return
        with owner_session_lock:
            owner_sessions.pop(owner_id, None)
        bot.reply_to(message, "Owner add-on session locked.")

    @bot.message_handler(commands=["admin2fa_status"])
    def admin2fa_status_cmd(message):
        if message.from_user.id != owner_id:
            bot.reply_to(message, "Owner only.")
            return
        if not totp_secret:
            bot.reply_to(message, "2FA is not configured. Set ADMIN_TOTP_SECRET in your host environment.")
            return
        with owner_session_lock:
            expires = owner_sessions.get(owner_id, 0)
        if expires > time.time():
            bot.reply_to(message, "2FA enabled; owner add-on session is unlocked for %s more seconds." % int(expires - time.time()))
        else:
            bot.reply_to(message, "2FA enabled; owner add-on session is locked. Use /admin2fa CODE.")

    def owner(message):
        if message.from_user.id != owner_id:
            bot.reply_to(message, "Owner only.")
            return False
        if totp_secret:
            with owner_session_lock:
                expires = owner_sessions.get(owner_id, 0)
            if expires <= time.time():
                bot.reply_to(message, "🔐 Owner add-on session locked. Authenticate with /admin2fa CODE.")
                return False
        return True

    FEATURE_DEFAULTS = {
        "cloudflare_tunnels": 1, "project_scanner": 1, "github_backup": 1,
        "scheduled_broadcasts": 1, "webhooks": 1, "manual_payments": 1,
        "support_tickets": 1, "referrals": 1, "coupons": 1, "maintenance_mode": 0,
    }

    def feature_enabled(key):
        try:
            with dbopen() as db:
                row = db.execute("SELECT enabled FROM host_feature_flags WHERE key=?", (key,)).fetchone()
            return bool(row[0]) if row else bool(FEATURE_DEFAULTS.get(key, 0))
        except sqlite3.Error:
            return bool(FEATURE_DEFAULTS.get(key, 0))

    def safe_url(value):
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return False
        host = parsed.hostname.lower()
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return False
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            return bool(infos) and all(ipaddress.ip_address(x[4][0]).is_global for x in infos)
        except Exception:
            return False

    def send_webhooks(event, data):
        with dbopen() as db:
            urls = [r["url"] for r in db.execute("SELECT url FROM webhooks WHERE enabled=1")]
        for url in urls:
            try:
                requests.post(url, json={"source":"AadiXHost","event":event,"data":data},
                              timeout=(3,5), allow_redirects=False)
            except Exception as exc:
                logger.warning("Webhook delivery failed: %s", exc)

    os.makedirs(data_dir, exist_ok=True)
    with dbopen() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS tickets(
          id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,body TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open',created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS coupons(
          code TEXT PRIMARY KEY,days INTEGER NOT NULL,max_uses INTEGER NOT NULL DEFAULT 0,
          uses INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS coupon_uses(
          code TEXT NOT NULL,user_id INTEGER NOT NULL,used_at TEXT NOT NULL,PRIMARY KEY(code,user_id));
        CREATE TABLE IF NOT EXISTS schedules(
          id INTEGER PRIMARY KEY AUTOINCREMENT,run_at TEXT NOT NULL,body TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS webhooks(
          id INTEGER PRIMARY KEY AUTOINCREMENT,url TEXT NOT NULL UNIQUE,
          enabled INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(
          id INTEGER PRIMARY KEY AUTOINCREMENT,actor INTEGER NOT NULL,action TEXT NOT NULL,
          detail TEXT NOT NULL,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS payment_requests(
          id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,days INTEGER NOT NULL,
          amount REAL NOT NULL,method TEXT NOT NULL,reference TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',created_at TEXT NOT NULL,reviewed_at TEXT,
          reviewed_by INTEGER,reason TEXT);
        CREATE TABLE IF NOT EXISTS wallets(
          user_id INTEGER PRIMARY KEY,balance REAL NOT NULL DEFAULT 0,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS wallet_ledger(
          id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,actor INTEGER NOT NULL,
          amount REAL NOT NULL,kind TEXT NOT NULL,note TEXT NOT NULL,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS referrals(
          referrer_id INTEGER NOT NULL,referred_id INTEGER NOT NULL UNIQUE,
          created_at TEXT NOT NULL,PRIMARY KEY(referrer_id,referred_id));
        """)
        coupon_cols = {row[1] for row in db.execute("PRAGMA table_info(coupons)").fetchall()}
        if "expires_at" not in coupon_cols:
            db.execute("ALTER TABLE coupons ADD COLUMN expires_at TEXT")

    @bot.message_handler(commands=["ticket"])
    def ticket_cmd(message):
        if not feature_enabled("support_tickets"):
            bot.reply_to(message, "Support tickets are temporarily disabled.")
            return
        body = (message.text or "").partition(" ")[2].strip()
        if not body:
            bot.reply_to(message, "Use: /ticket describe your issue")
            return
        if len(body) > 3000:
            bot.reply_to(message, "Ticket is too long (max 3000 characters).")
            return
        stamp = now().isoformat()
        with dbopen() as db:
            cur = db.execute("INSERT INTO tickets(user_id,body,created_at,updated_at) VALUES(?,?,?,?)",
                             (message.from_user.id, body, stamp, stamp))
            ticket_id = cur.lastrowid
        audit(message.from_user.id, "ticket_created", str(ticket_id))
        send_webhooks("ticket_created", {"ticket_id": ticket_id, "user_id": message.from_user.id})
        try:
            bot.send_message(owner_id, "New support ticket #%s from %s\n\n%s" %
                             (ticket_id, message.from_user.id, body))
        except Exception:
            pass
        bot.reply_to(message, "Ticket #%s created. Owner notified." % ticket_id)

    @bot.message_handler(commands=["tickets"])
    def tickets_cmd(message):
        if not owner(message):
            return
        with dbopen() as db:
            rows = db.execute("SELECT id,user_id,body,created_at FROM tickets WHERE status='open' ORDER BY id DESC LIMIT 8").fetchall()
        if not rows:
            bot.reply_to(message, "No open tickets.")
            return
        bot.reply_to(message, "\n\n".join(
            "#%s | user %s | %s\n%s" % (r["id"], r["user_id"], r["created_at"][:16], r["body"][:350])
            for r in rows) + "\n\nReply: /ticketreply ID message\nClose: /ticketclose ID")

    @bot.message_handler(commands=["ticketreply"])
    def ticket_reply_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split(maxsplit=2)
        if len(p) != 3 or not p[1].isdigit():
            bot.reply_to(message, "Use: /ticketreply ID your reply")
            return
        with dbopen() as db:
            row = db.execute("SELECT user_id,status FROM tickets WHERE id=?", (int(p[1]),)).fetchone()
        if not row or row["status"] != "open":
            bot.reply_to(message, "Open ticket not found.")
            return
        try:
            bot.send_message(row["user_id"], "Support reply for ticket #%s:\n\n%s" % (p[1], p[2][:3000]))
            audit(owner_id, "ticket_replied", p[1])
            bot.reply_to(message, "Reply sent.")
        except Exception as exc:
            bot.reply_to(message, "Delivery failed: %s" % str(exc)[:200])

    @bot.message_handler(commands=["ticketclose"])
    def ticket_close_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) != 2 or not p[1].isdigit():
            bot.reply_to(message, "Use: /ticketclose ID")
            return
        with dbopen() as db:
            cur = db.execute("UPDATE tickets SET status='closed',updated_at=? WHERE id=? AND status='open'",
                             (now().isoformat(), int(p[1])))
        bot.reply_to(message, "Ticket closed." if cur.rowcount else "Open ticket not found.")
        if cur.rowcount:
            audit(owner_id, "ticket_closed", p[1])

    @bot.message_handler(commands=["coupon_create"])
    def coupon_create_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) not in (3,4,5) or not p[2].isdigit() or (len(p)>=4 and not p[3].isdigit()):
            bot.reply_to(message, "Use: /coupon_create CODE DAYS [MAX_USES] [YYYY-MM-DD]")
            return
        code = re.sub(r"[^A-Z0-9_-]", "", p[1].upper())[:32]
        days = int(p[2])
        max_uses = int(p[3]) if len(p)>=4 else 0
        expires_at = None
        if len(p)==5:
            try:
                expires_at = datetime.strptime(p[4], "%Y-%m-%d").replace(tzinfo=now().tzinfo).isoformat()
            except ValueError:
                bot.reply_to(message, "Expiry must use YYYY-MM-DD.")
                return
        if not code or not 1 <= days <= 3650 or max_uses < 0:
            bot.reply_to(message, "Invalid code, days (1-3650), or max uses.")
            return
        try:
            with dbopen() as db:
                db.execute("INSERT INTO coupons(code,days,max_uses,created_at,expires_at) VALUES(?,?,?,?,?)",
                           (code, days, max_uses, now().isoformat(), expires_at))
            audit(owner_id, "coupon_created", code)
            bot.reply_to(message, "Coupon %s created for %s days%s." %
                         (code, days, ("; expires " + p[4]) if expires_at else ""))
        except sqlite3.IntegrityError:
            bot.reply_to(message, "Coupon already exists.")

    @bot.message_handler(commands=["coupons"])
    def coupons_cmd(message):
        if not owner(message):
            return
        with dbopen() as db:
            rows = db.execute("SELECT code,days,max_uses,uses,expires_at FROM coupons ORDER BY code LIMIT 30").fetchall()
        if not rows:
            bot.reply_to(message, "No coupons configured.")
            return
        bot.reply_to(message, "\n".join("%s | %s days | uses %s/%s | expiry %s" %
            (r["code"],r["days"],r["uses"],r["max_uses"] or "∞",r["expires_at"][:10] if r["expires_at"] else "never")
            for r in rows))

    @bot.message_handler(commands=["coupon_delete"])
    def coupon_delete_cmd(message):
        if not owner(message):
            return
        p=(message.text or "").split(maxsplit=1)
        if len(p)!=2:
            bot.reply_to(message,"Use: /coupon_delete CODE")
            return
        code=re.sub(r"[^A-Z0-9_-]","",p[1].upper())[:32]
        with dbopen() as db:
            cur=db.execute("DELETE FROM coupons WHERE code=?",(code,))
        if cur.rowcount:
            audit(owner_id,"coupon_deleted",code)
            bot.reply_to(message,"Coupon deleted.")
        else:
            bot.reply_to(message,"Coupon not found.")

    @bot.message_handler(commands=["redeem"])
    def redeem_cmd(message):
        if not feature_enabled("coupons"):
            bot.reply_to(message, "Coupon redemption is disabled by the owner.")
            return
        p = (message.text or "").split(maxsplit=1)
        if len(p) != 2:
            bot.reply_to(message, "Use: /redeem CODE")
            return
        code = re.sub(r"[^A-Z0-9_-]", "", p[1].upper())[:32]
        uid = message.from_user.id
        with dbopen() as db:
            db.execute("BEGIN IMMEDIATE")
            c = db.execute("SELECT * FROM coupons WHERE code=?", (code,)).fetchone()
            if not c:
                db.rollback(); bot.reply_to(message, "Coupon not found."); return
            if c["expires_at"] and c["expires_at"] < now().isoformat():
                db.rollback(); bot.reply_to(message, "Coupon expired."); return
            if c["max_uses"] and c["uses"] >= c["max_uses"]:
                db.rollback(); bot.reply_to(message, "Coupon usage limit reached."); return
            if db.execute("SELECT 1 FROM coupon_uses WHERE code=? AND user_id=?", (code,uid)).fetchone():
                db.rollback(); bot.reply_to(message, "You already used this coupon."); return
            expiry = extend_subscription(uid, int(c["days"]), db=db)
            db.execute("INSERT INTO coupon_uses(code,user_id,used_at) VALUES(?,?,?)", (code,uid,now().isoformat()))
            db.execute("UPDATE coupons SET uses=uses+1 WHERE code=?", (code,))
            db.commit()
        audit(uid, "coupon_redeemed", code)
        send_webhooks("coupon_redeemed", {"user_id": uid, "code": code, "days": int(c["days"])})
        bot.reply_to(message, "Coupon applied. Subscription extended by %s days." % c["days"])

    @bot.message_handler(commands=["schedule"])
    def schedule_cmd(message):
        if not feature_enabled("scheduled_broadcasts"):
            bot.reply_to(message, "Scheduled broadcasts are disabled.")
            return
        if not owner(message):
            return
        raw = (message.text or "").partition(" ")[2]
        if "|" not in raw:
            bot.reply_to(message, "Use: /schedule YYYY-MM-DD HH:MM | announcement")
            return
        when, body = [x.strip() for x in raw.split("|",1)]
        try:
            run_at = datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=now().tzinfo)
        except ValueError:
            bot.reply_to(message, "Date format: YYYY-MM-DD HH:MM")
            return
        if run_at <= now() or not body or len(body)>3500:
            bot.reply_to(message, "Choose a future time and provide text up to 3500 characters.")
            return
        with dbopen() as db:
            cur = db.execute("INSERT INTO schedules(run_at,body,created_at) VALUES(?,?,?)",
                             (run_at.isoformat(),body,now().isoformat()))
        audit(owner_id, "broadcast_scheduled", str(cur.lastrowid))
        bot.reply_to(message, "Broadcast #%s scheduled for %s." % (cur.lastrowid, when))

    @bot.message_handler(commands=["schedule_list"])
    def schedule_list_cmd(message):
        if not owner(message):
            return
        with dbopen() as db:
            rows = db.execute("SELECT id,run_at,status,body FROM schedules ORDER BY id DESC LIMIT 20").fetchall()
        bot.reply_to(message, "\n\n".join(
            "#%s | %s | %s\n%s" % (r["id"],r["status"],r["run_at"],r["body"][:160]) for r in rows
        ) or "No scheduled broadcasts.")

    @bot.message_handler(commands=["webhook_add"])
    def webhook_add_cmd(message):
        if not feature_enabled("webhooks"):
            bot.reply_to(message, "Webhook management is disabled.")
            return
        if not owner(message):
            return
        url = (message.text or "").partition(" ")[2].strip()
        if not safe_url(url):
            bot.reply_to(message, "Only public HTTPS webhook URLs are accepted.")
            return
        try:
            with dbopen() as db:
                db.execute("INSERT INTO webhooks(url,created_at) VALUES(?,?)", (url,now().isoformat()))
            audit(owner_id, "webhook_added", url[:250])
            bot.reply_to(message, "Webhook saved.")
        except sqlite3.IntegrityError:
            bot.reply_to(message, "Webhook already exists.")

    @bot.message_handler(commands=["webhook_test"])
    def webhook_test_cmd(message):
        if not owner(message):
            return
        bot.reply_to(message, "Sending test event…")
        send_webhooks("test", {"actor":owner_id,"at":now().isoformat()})

    @bot.message_handler(commands=["auditx"])
    def audit_cmd(message):
        if not owner(message):
            return
        with dbopen() as db:
            rows = db.execute("SELECT actor,action,detail,created_at FROM audit ORDER BY id DESC LIMIT 20").fetchall()
        bot.reply_to(message, "\n\n".join(
            "%s | %s | %s\n%s" % (r["created_at"][:19],r["actor"],r["action"],r["detail"][:160])
            for r in rows) or "No add-on audit events.")

    @bot.message_handler(commands=["statsx"])
    def stats_cmd(message):
        if not owner(message):
            return
        with sqlite3.connect(database_path) as main:
            users = main.execute("SELECT COUNT(*) FROM active_users").fetchone()[0]
            projects = main.execute("SELECT COUNT(*) FROM user_files").fetchone()[0]
            pending = main.execute("SELECT COUNT(*) FROM pending_scripts").fetchone()[0]
        with dbopen() as db:
            tickets = db.execute("SELECT COUNT(*) FROM tickets WHERE status='open'").fetchone()[0]
            coupons = db.execute("SELECT COUNT(*) FROM coupons").fetchone()[0]
            jobs = db.execute("SELECT COUNT(*) FROM schedules WHERE status='pending'").fetchone()[0]
        bot.reply_to(message, "Extended stats\nUsers: %s\nProjects: %s\nPending: %s\nOpen tickets: %s\nCoupons: %s\nScheduled: %s" %
                     (users,projects,pending,tickets,coupons,jobs))

    @bot.message_handler(commands=["backupx"])
    def backup_cmd(message):
        if not owner(message):
            return
        if not os.path.exists(database_path):
            bot.reply_to(message, "Database not found.")
            return
        fd, path = tempfile.mkstemp(prefix="aadixhost-",suffix=".sqlite3")
        os.close(fd)
        try:
            src = sqlite3.connect(database_path)
            dst = sqlite3.connect(path)
            try:
                src.backup(dst)
            finally:
                dst.close(); src.close()
            with open(path,"rb") as f:
                bot.send_document(message.chat.id,f,visible_file_name="aadixhost-backup.sqlite3",
                                  caption="AadiXHost database backup")
            audit(owner_id,"database_backup","manual")
        finally:
            try: os.remove(path)
            except OSError: pass


    def extend_subscription(uid, days, db=None):
        def _apply(connection):
            connection.execute("CREATE TABLE IF NOT EXISTS subscriptions(user_id INTEGER PRIMARY KEY,expiry TEXT)")
            row = connection.execute("SELECT expiry FROM subscriptions WHERE user_id=?", (uid,)).fetchone()
            base = now()
            if row and row[0]:
                try:
                    old = datetime.fromisoformat(row[0])
                    if old.tzinfo is None:
                        old = old.replace(tzinfo=base.tzinfo)
                    if old > base:
                        base = old
                except Exception:
                    pass
            new_expiry = (base + timedelta(days=days)).isoformat()
            connection.execute("INSERT INTO subscriptions(user_id,expiry) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET expiry=excluded.expiry",
                               (uid, new_expiry))
            return new_expiry
        if db is None:
            with dbopen() as connection:
                expiry = _apply(connection)
        else:
            expiry = _apply(db)
        if subscription_cache is not None:
            try:
                subscription_cache[uid] = {"expiry": datetime.fromisoformat(expiry)}
            except Exception:
                pass
        return expiry

    def process_referral_start(message):
        if not feature_enabled("referrals"):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not parts[1].startswith("ref_"):
            return
        try:
            referrer = int(parts[1][4:])
            referred = int(message.from_user.id)
        except ValueError:
            return
        # Reward only the first-ever registration; do not let existing users
        # repeatedly trigger rewards by opening a referral link.
        if referrer <= 0 or referrer == referred:
            return
        if active_user_ids is not None:
            if referred in active_user_ids or referrer not in active_user_ids:
                return
        with dbopen() as db:
            cur = db.execute("INSERT OR IGNORE INTO referrals(referrer_id,referred_id,created_at) VALUES(?,?,?)",
                             (referrer, referred, now().isoformat()))
        if cur.rowcount:
            expiry = extend_subscription(referrer, 7)
            audit(referrer, "referral_reward", "referred=%s; +7 days" % referred)
            try:
                bot.send_message(referrer, "🎉 A friend joined through your referral link. Your subscription was extended by 7 days.\nNew expiry: %s" % expiry[:10])
            except Exception:
                pass

    @bot.message_handler(commands=["referral"])
    def referral_cmd(message):
        if not feature_enabled("referrals"):
            bot.reply_to(message, "Referrals are temporarily disabled.")
            return
        try:
            username = bot.get_me().username
            link = "https://t.me/%s?start=ref_%s" % (username, message.from_user.id)
            with dbopen() as db:
                count = db.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (message.from_user.id,)).fetchone()[0]
            bot.reply_to(message, "🎁 Your referral link:\n%s\n\nSuccessful referrals: %s\nReward: +7 subscription days per new user." % (link, count))
        except Exception as exc:
            bot.reply_to(message, "Could not create referral link: %s" % str(exc)[:180])

    @bot.message_handler(commands=["wallet"])
    def wallet_cmd(message):
        with dbopen() as db:
            row = db.execute("SELECT balance FROM wallets WHERE user_id=?", (message.from_user.id,)).fetchone()
        balance = float(row[0]) if row else 0.0
        bot.reply_to(message, "💳 Wallet balance: %.2f credits\nFor a manual top-up, contact the owner." % balance)

    @bot.message_handler(commands=["payrequest"])
    def payrequest_cmd(message):
        if not feature_enabled("manual_payments"):
            bot.reply_to(message, "Manual payments are temporarily disabled.")
            return
        parts = (message.text or "").split(maxsplit=4)
        if len(parts) != 5 or not parts[1].isdigit():
            bot.reply_to(message, "Use: /payrequest DAYS AMOUNT METHOD TRANSACTION_REFERENCE")
            return
        days = int(parts[1])
        try:
            amount = round(float(parts[2]), 2)
        except ValueError:
            bot.reply_to(message, "Amount must be a number.")
            return
        method, reference = parts[3][:40], parts[4][:160]
        if not 1 <= days <= 3650 or not 0.01 <= amount <= 10000000:
            bot.reply_to(message, "Days must be 1-3650 and amount must be between 0.01 and 10000000.")
            return
        stamp = now().isoformat()
        with dbopen() as db:
            cur = db.execute("INSERT INTO payment_requests(user_id,days,amount,method,reference,created_at) VALUES(?,?,?,?,?,?)",
                             (message.from_user.id,days,amount,method,reference,stamp))
            request_id = cur.lastrowid
        audit(message.from_user.id,"payment_request_created","request=%s; amount=%.2f" % (request_id,amount))
        try:
            bot.send_message(owner_id,"💳 Payment request #%s\nUser: %s\nDays: %s\nAmount: %.2f\nMethod: %s\nReference: %s\n\nReview with /payments then /paymentapprove %s or /paymentreject %s reason." %
                             (request_id,message.from_user.id,days,amount,method,reference,request_id,request_id))
        except Exception:
            pass
        bot.reply_to(message,"Payment request #%s submitted for manual verification. No subscription is activated until the owner approves it." % request_id)

    @bot.message_handler(commands=["paymentstatus"])
    def paymentstatus_cmd(message):
        with dbopen() as db:
            rows = db.execute("SELECT id,days,amount,method,status,created_at,reason FROM payment_requests WHERE user_id=? ORDER BY id DESC LIMIT 8",
                              (message.from_user.id,)).fetchall()
        if not rows:
            bot.reply_to(message, "You have no payment requests yet.")
            return
        bot.reply_to(message, "\n\n".join("#%s | %s | %.2f | %s days\n%s · %s%s" %
            (r["id"],r["status"],r["amount"],r["days"],r["method"],r["created_at"][:16],
             ("\nReason: " + r["reason"]) if r["reason"] else "") for r in rows))

    @bot.message_handler(commands=["wallethistory"])
    def wallethistory_cmd(message):
        with dbopen() as db:
            rows = db.execute("SELECT amount,kind,note,created_at FROM wallet_ledger WHERE user_id=? ORDER BY id DESC LIMIT 10",
                              (message.from_user.id,)).fetchall()
        if not rows:
            bot.reply_to(message, "No wallet transactions yet.")
            return
        bot.reply_to(message, "\n".join("%+.2f | %s | %s | %s" %
            (r["amount"],r["kind"],r["created_at"][:16],r["note"][:100]) for r in rows))

    @bot.message_handler(commands=["payments"])
    def payments_cmd(message):
        if not owner(message):
            return
        with dbopen() as db:
            rows = db.execute("SELECT id,user_id,days,amount,method,reference,created_at FROM payment_requests WHERE status='pending' ORDER BY id DESC LIMIT 10").fetchall()
        if not rows:
            bot.reply_to(message,"No pending payment requests.")
            return
        bot.reply_to(message,"\n\n".join("#%s | user %s | %.2f | %s days\n%s: %s\n%s" %
            (r["id"],r["user_id"],r["amount"],r["days"],r["method"],r["reference"],r["created_at"][:16]) for r in rows))

    payment_lock = threading.RLock()

    @bot.message_handler(commands=["paymentapprove"])
    def paymentapprove_cmd(message):
        if not owner(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts)!=2 or not parts[1].isdigit():
            bot.reply_to(message,"Use: /paymentapprove REQUEST_ID"); return
        request_id=int(parts[1])
        with payment_lock:
            with dbopen() as db:
                row=db.execute("SELECT * FROM payment_requests WHERE id=?",(request_id,)).fetchone()
                if not row or row["status"]!="pending":
                    bot.reply_to(message,"Pending request not found."); return
                expiry=extend_subscription(int(row["user_id"]),int(row["days"]),db=db)
                cur=db.execute("UPDATE payment_requests SET status='approved',reviewed_at=?,reviewed_by=? WHERE id=? AND status='pending'",
                               (now().isoformat(),owner_id,request_id))
                if cur.rowcount != 1:
                    bot.reply_to(message,"Request changed during review; check /payments again."); return
        audit(owner_id,"payment_approved","request=%s; user=%s; %.2f" % (request_id,row["user_id"],row["amount"]))
        try:
            bot.send_message(row["user_id"],"✅ Payment approved. Subscription extended by %s days.\nExpiry: %s" % (row["days"],expiry[:10]))
        except Exception:
            pass
        bot.reply_to(message,"Payment request #%s approved." % request_id)

    @bot.message_handler(commands=["paymentreject"])
    def paymentreject_cmd(message):
        if not owner(message):
            return
        parts=(message.text or "").split(maxsplit=2)
        if len(parts)<2 or not parts[1].isdigit():
            bot.reply_to(message,"Use: /paymentreject REQUEST_ID [reason]"); return
        reason=parts[2][:300] if len(parts)==3 else "Not verified"
        with dbopen() as db:
            row=db.execute("SELECT user_id,status FROM payment_requests WHERE id=?",(int(parts[1]),)).fetchone()
            if not row or row["status"]!="pending":
                bot.reply_to(message,"Pending request not found."); return
            db.execute("UPDATE payment_requests SET status='rejected',reviewed_at=?,reviewed_by=?,reason=? WHERE id=? AND status='pending'",
                       (now().isoformat(),owner_id,reason,int(parts[1])))
        audit(owner_id,"payment_rejected","request=%s; %s"%(parts[1],reason))
        try: bot.send_message(row["user_id"],"❌ Payment request #%s was rejected: %s"%(parts[1],reason))
        except Exception: pass
        bot.reply_to(message,"Payment request rejected.")

    @bot.message_handler(commands=["walletcredit"])
    def walletcredit_cmd(message):
        if not owner(message):
            return
        p=(message.text or "").split(maxsplit=3)
        if len(p)<3 or not p[1].isdigit():
            bot.reply_to(message,"Use: /walletcredit USER_ID AMOUNT [reason]"); return
        try: amount=round(float(p[2]),2)
        except ValueError:
            bot.reply_to(message,"Amount must be numeric."); return
        if not 0 < amount <= 10000000:
            bot.reply_to(message,"Amount must be greater than 0 and at most 10000000."); return
        uid=int(p[1]); note=p[3][:250] if len(p)==4 else "Owner credit"
        with dbopen() as db:
            db.execute("INSERT INTO wallets(user_id,balance,updated_at) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET balance=balance+excluded.balance,updated_at=excluded.updated_at",
                       (uid,amount,now().isoformat()))
            db.execute("INSERT INTO wallet_ledger(user_id,actor,amount,kind,note,created_at) VALUES(?,?,?,?,?,?)",
                       (uid,owner_id,amount,"credit",note,now().isoformat()))
        audit(owner_id,"wallet_credit","user=%s; amount=%.2f"%(uid,amount))
        bot.reply_to(message,"Wallet credited: user %s +%.2f"%(uid,amount))
        try: bot.send_message(uid,"💳 Your wallet was credited by %.2f. Reason: %s"%(amount,note))
        except Exception: pass

    @bot.message_handler(commands=["walletdebit"])
    def walletdebit_cmd(message):
        if not owner(message):
            return
        p=(message.text or "").split(maxsplit=3)
        if len(p)<3 or not p[1].isdigit():
            bot.reply_to(message,"Use: /walletdebit USER_ID AMOUNT [reason]"); return
        try: amount=round(float(p[2]),2)
        except ValueError:
            bot.reply_to(message,"Amount must be numeric."); return
        if not 0 < amount <= 10000000:
            bot.reply_to(message,"Amount must be greater than 0 and at most 10000000."); return
        uid=int(p[1]); note=p[3][:250] if len(p)==4 else "Owner debit"
        with dbopen() as db:
            db.execute("BEGIN IMMEDIATE")
            cur=db.execute("UPDATE wallets SET balance=balance-?,updated_at=? WHERE user_id=? AND balance>=?",
                           (amount,now().isoformat(),uid,amount))
            if cur.rowcount != 1:
                db.rollback(); bot.reply_to(message,"Wallet not found or insufficient balance."); return
            db.execute("INSERT INTO wallet_ledger(user_id,actor,amount,kind,note,created_at) VALUES(?,?,?,?,?,?)",
                       (uid,owner_id,-amount,"debit",note,now().isoformat()))
        audit(owner_id,"wallet_debit","user=%s; amount=%.2f"%(uid,amount))
        bot.reply_to(message,"Wallet debited: user %s -%.2f"%(uid,amount))
        try: bot.send_message(uid,"💳 %.2f was debited from your wallet. Reason: %s"%(amount,note))
        except Exception: pass

    def scheduler_loop():
        while True:
            try:
                due = []
                with dbopen() as db:
                    rows = db.execute("SELECT id,body FROM schedules WHERE status='pending' AND run_at<=?",
                                      (now().isoformat(),)).fetchall()
                    for row in rows:
                        cur = db.execute("UPDATE schedules SET status='sending' WHERE id=? AND status='pending'",
                                         (row["id"],))
                        if cur.rowcount:
                            due.append((row["id"],row["body"]))
                if due:
                    with sqlite3.connect(database_path) as main:
                        recipients = [r[0] for r in main.execute("SELECT user_id FROM active_users").fetchall()]
                    for job_id, body in due:
                        delivered = 0
                        for uid in recipients:
                            try:
                                bot.send_message(uid,body); delivered += 1; time.sleep(0.04)
                            except Exception:
                                pass
                        with dbopen() as db:
                            db.execute("UPDATE schedules SET status='sent' WHERE id=?",(job_id,))
                        audit(owner_id,"scheduled_broadcast_sent","%s delivered=%s"%(job_id,delivered))
                        send_webhooks("scheduled_broadcast_sent", {"job_id": job_id, "delivered": delivered})
                time.sleep(10)
            except Exception:
                logger.exception("AadiXHost add-on scheduler failed")
                time.sleep(15)

    # Recover jobs interrupted by a process restart without silently duplicating a
    # partially delivered broadcast. Owners can inspect and reschedule them.
    with dbopen() as db:
        db.execute("UPDATE schedules SET status='interrupted' WHERE status='sending'")

    @bot.message_handler(commands=["webhooks"])
    def webhooks_cmd(message):
        if not owner(message):
            return
        with dbopen() as db:
            rows = db.execute("SELECT id,url,enabled,created_at FROM webhooks ORDER BY id DESC LIMIT 20").fetchall()
        if not rows:
            bot.reply_to(message, "No webhook endpoints configured.")
            return
        bot.reply_to(message, "\\n".join(
            "#%s | %s | %s" % (r["id"], "enabled" if r["enabled"] else "disabled", r["url"][:180])
            for r in rows
        ) + "\\nDelete with /webhook_delete ID")

    @bot.message_handler(commands=["webhook_delete"])
    def webhook_delete_cmd(message):
        if not owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            bot.reply_to(message, "Use: /webhook_delete ID")
            return
        with dbopen() as db:
            cur = db.execute("DELETE FROM webhooks WHERE id=?", (int(parts[1]),))
        if cur.rowcount:
            audit(owner_id, "webhook_deleted", parts[1])
            bot.reply_to(message, "Webhook endpoint deleted.")
        else:
            bot.reply_to(message, "Webhook ID not found.")

    @bot.message_handler(commands=["schedule_cancel"])
    def schedule_cancel_cmd(message):
        if not owner(message):
            return
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            bot.reply_to(message, "Use: /schedule_cancel ID")
            return
        with dbopen() as db:
            cur = db.execute("UPDATE schedules SET status='cancelled' WHERE id=? AND status='pending'",
                             (int(parts[1]),))
        if cur.rowcount:
            audit(owner_id, "schedule_cancelled", parts[1])
            bot.reply_to(message, "Scheduled broadcast cancelled.")
        else:
            bot.reply_to(message, "Pending schedule not found.")

    # Read-only project security scanner. It never executes uploaded code.
    SECURITY_PATTERNS = [
        (re.compile(r"subprocess\s*\.\s*(?:Popen|run|call)\s*\([^\n]*shell\s*=\s*True", re.I),
         "Shell execution with shell=True"),
        (re.compile(r"marshal\.loads\s*\(", re.I), "Marshalled bytecode loader"),
        (re.compile(r"(?:base64\.b64decode|zlib\.decompress)\s*\([^\n]*\)\s*;?\s*(?:exec|eval)\s*\(", re.I),
         "Decoded/compressed content passed to dynamic execution"),
        (re.compile(r"os\.walk\s*\(\s*['\"]/(?:root|etc|home|proc|sys)", re.I),
         "Sensitive system directory traversal"),
        (re.compile(r"requests\.(?:post|put)\s*\([^\n]*(?:/etc/|/root/|/proc/)", re.I),
         "Possible system-file exfiltration"),
        (re.compile(r"multiprocessing\.Pool\s*\(\s*(?:None|[2-9]\d{2,})", re.I),
         "Unusually large process pool"),
    ]
    TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b")

    def scan_project_tree(project_path):
        findings = []
        scanned = 0
        total_bytes = 0
        skipped = 0
        for root, dirs, files in os.walk(project_path):
            dirs[:] = [d for d in dirs if d not in {".venv", "venv", "node_modules", ".git", "__pycache__"}]
            for filename in files:
                if not filename.lower().endswith((".py", ".js")):
                    continue
                full = os.path.join(root, filename)
                try:
                    if os.path.islink(full):
                        skipped += 1
                        continue
                    size = os.path.getsize(full)
                    if size > 2 * 1024 * 1024 or total_bytes + size > 12 * 1024 * 1024:
                        skipped += 1
                        continue
                    with open(full, "r", encoding="utf-8", errors="replace") as fh:
                        code = fh.read()
                    scanned += 1
                    total_bytes += size
                    relative = os.path.relpath(full, project_path)
                    for pattern, description in SECURITY_PATTERNS:
                        if pattern.search(code):
                            findings.append("%s: %s" % (relative, description))
                    if TOKEN_PATTERN.search(code):
                        findings.append("%s: Possible hard-coded Telegram bot token (value hidden)" % relative)
                    if filename.lower().endswith(".py"):
                        try:
                            import ast
                            tree = ast.parse(code, filename=relative)
                            for node in ast.walk(tree):
                                if isinstance(node, ast.Call):
                                    func = node.func
                                    if isinstance(func, ast.Name) and func.id in {"eval", "exec"} and node.args:
                                        arg = node.args[0]
                                        if isinstance(arg, (ast.Call, ast.Attribute, ast.Subscript)):
                                            findings.append("%s:%s: Dynamic %s() call" %
                                                            (relative, getattr(node, "lineno", "?"), func.id))
                                    if isinstance(func, ast.Name) and func.id == "__import__" and node.args:
                                        if isinstance(node.args[0], ast.Constant) and node.args[0].value == "os":
                                            findings.append("%s:%s: Dynamic __import__('os')" %
                                                            (relative, getattr(node, "lineno", "?")))
                        except SyntaxError as exc:
                            findings.append("%s: Python syntax error at line %s" % (relative, exc.lineno))
                except (OSError, UnicodeError):
                    skipped += 1
        return scanned, total_bytes, skipped, list(dict.fromkeys(findings))

    @bot.message_handler(commands=["scanproject"])
    def scan_project_cmd(message):
        if not feature_enabled("project_scanner"):
            bot.reply_to(message, "Project scanning is disabled by the owner.")
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) == 2:
            uid, project_name = message.from_user.id, parts[1]
        elif len(parts) == 3 and message.from_user.id == owner_id and parts[1].isdigit():
            uid, project_name = int(parts[1]), parts[2]
        else:
            bot.reply_to(message, "Use: /scanproject PROJECT_NAME (owner: /scanproject USER_ID PROJECT_NAME)")
            return
        if not upload_dir:
            bot.reply_to(message, "Project scanner is not configured.")
            return
        if not project_name or project_name in {".", ".."} or os.path.basename(project_name) != project_name or "/" in project_name or "\\" in project_name:
            bot.reply_to(message, "Invalid project name.")
            return
        if message.from_user.id != owner_id and uid != message.from_user.id:
            bot.reply_to(message, "You can scan only your own projects.")
            return
        with sqlite3.connect(database_path, timeout=20) as db:
            exists = db.execute("SELECT 1 FROM user_files WHERE user_id=? AND project_name=?",
                                (uid, project_name)).fetchone()
        if not exists:
            bot.reply_to(message, "Approved project not found.")
            return
        project_path = os.path.abspath(os.path.join(upload_dir, str(uid), project_name))
        if os.path.islink(project_path) or os.path.commonpath([os.path.abspath(upload_dir), project_path]) != os.path.abspath(upload_dir) or not os.path.isdir(project_path):
            bot.reply_to(message, "Project directory not found or invalid.")
            return
        bot.reply_to(message, "🔎 Scanning project files (read-only; no code will be executed)…")
        scanned, total_bytes, skipped, findings = scan_project_tree(project_path)
        status = "⚠️ Findings need manual review" if findings else "✅ No matching high-risk patterns found"
        lines = [status, "Files scanned: %s | Size: %.1f KB | Skipped: %s" %
                 (scanned, total_bytes / 1024, skipped)]
        lines.extend("• " + item[:220] for item in findings[:12])
        if len(findings) > 12:
            lines.append("…and %s more finding(s)." % (len(findings) - 12))
        lines.append("Note: static scanning can miss threats and can flag legitimate code; it is not a sandbox or safety guarantee.")
        bot.reply_to(message, "\n".join(lines)[:3900])

    # GitHub repository tools use environment-only credentials. Tokens are never
    # accepted in chat or persisted to the database.
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    github_api = "https://api.github.com"

    def github_headers():
        return {
            "Authorization": "Bearer " + github_token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def github_repo_ready(write=False):
        if not github_token or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github_repo):
            return False, "Set GITHUB_TOKEN and GITHUB_REPOSITORY (owner/repo) in your host environment."
        try:
            response = requests.get(github_api + "/repos/" + github_repo,
                                    headers=github_headers(), timeout=(5, 12))
            if response.status_code != 200:
                return False, "GitHub repository check failed (HTTP %s)." % response.status_code
            info = response.json()
            if not info.get("private"):
                return False, "For safety, AadiXHost backups require a private GitHub repository."
            if write and not github_token:
                return False, "GITHUB_TOKEN is missing."
            return True, info.get("full_name", github_repo)
        except Exception as exc:
            return False, "GitHub API unavailable: %s" % str(exc)[:160]

    @bot.message_handler(commands=["githubstatus"])
    def github_status_cmd(message):
        if not owner(message):
            return
        ok, detail = github_repo_ready()
        bot.reply_to(message, ("✅ " if ok else "⚠️ ") + str(detail))

    @bot.message_handler(commands=["githubbackup"])
    def github_backup_cmd(message):
        if not feature_enabled("github_backup"):
            bot.reply_to(message, "GitHub backup tools are disabled.")
            return
        if not owner(message):
            return
        ok, detail = github_repo_ready(write=True)
        if not ok:
            bot.reply_to(message, str(detail))
            return
        fd, backup_path = tempfile.mkstemp(prefix="aadixhost-gh-", suffix=".sqlite3")
        os.close(fd)
        try:
            src = sqlite3.connect(database_path, timeout=20)
            dst = sqlite3.connect(backup_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            size = os.path.getsize(backup_path)
            if size > 25 * 1024 * 1024:
                bot.reply_to(message, "Database backup exceeds 25 MB. Use /backupx to download it directly.")
                return
            with open(backup_path, "rb") as fh:
                encoded = base64.b64encode(fh.read()).decode("ascii")
            filename = "backups/aadixhost-%s.sqlite3" % now().strftime("%Y%m%d-%H%M%S")
            response = requests.put(
                github_api + "/repos/" + github_repo + "/contents/" + filename,
                headers=github_headers(),
                json={"message": "AadiXHost database backup", "content": encoded},
                timeout=(10, 60),
            )
            if response.status_code not in (200, 201):
                bot.reply_to(message, "GitHub backup failed (HTTP %s): %s" %
                             (response.status_code, response.text[:250]))
                return
            audit(owner_id, "github_backup_created", filename)
            bot.reply_to(message, "✅ Database backup uploaded to private repository: %s" % filename)
        except Exception as exc:
            logger.exception("GitHub backup failed")
            bot.reply_to(message, "GitHub backup failed: %s" % str(exc)[:200])
        finally:
            try:
                os.remove(backup_path)
            except OSError:
                pass

    @bot.message_handler(commands=["githubfiles"])
    def github_files_cmd(message):
        if not feature_enabled("github_backup"):
            bot.reply_to(message, "GitHub repository tools are disabled.")
            return
        if not owner(message):
            return
        ok, detail = github_repo_ready()
        if not ok:
            bot.reply_to(message, str(detail))
            return
        path = (message.text or "").partition(" ")[2].strip().strip("/")
        if path and (path.startswith("../") or "/../" in path or path == ".."):
            bot.reply_to(message, "Invalid repository path.")
            return
        endpoint = github_api + "/repos/" + github_repo + "/contents"
        if path:
            endpoint += "/" + path
        try:
            response = requests.get(endpoint, headers=github_headers(), timeout=(5, 20))
            if response.status_code != 200:
                bot.reply_to(message, "GitHub path lookup failed (HTTP %s)." % response.status_code)
                return
            data = response.json()
            entries = data if isinstance(data, list) else [data]
            lines = []
            for item in entries[:30]:
                kind = "DIR" if item.get("type") == "dir" else "FILE"
                lines.append("%s · %s" % (kind, item.get("path", item.get("name", "?"))))
            bot.reply_to(message, "\n".join(lines) or "Directory is empty.")
        except Exception as exc:
            bot.reply_to(message, "GitHub browse failed: %s" % str(exc)[:180])

    @bot.message_handler(commands=["githubdownload"])
    def github_download_cmd(message):
        if not feature_enabled("github_backup"):
            bot.reply_to(message, "GitHub repository tools are disabled.")
            return
        if not owner(message):
            return
        ok, detail = github_repo_ready()
        if not ok:
            bot.reply_to(message, str(detail))
            return
        path = (message.text or "").partition(" ")[2].strip().lstrip("/")
        if not path or path.startswith("../") or "/../" in path:
            bot.reply_to(message, "Use: /githubdownload path/to/file")
            return
        try:
            response = requests.get(github_api + "/repos/" + github_repo + "/contents/" + path,
                                    headers=github_headers(), timeout=(5, 25))
            if response.status_code != 200 or response.json().get("type") != "file":
                bot.reply_to(message, "GitHub file not found or is not a file.")
                return
            item = response.json()
            if item.get("size", 0) > 15 * 1024 * 1024:
                bot.reply_to(message, "File is larger than the 15 MB Telegram download limit.")
                return
            raw = base64.b64decode(item.get("content", ""))
            if not raw and item.get("download_url"):
                download = requests.get(item["download_url"], headers=github_headers(), timeout=(5, 25), allow_redirects=True)
                download.raise_for_status()
                raw = download.content
            if len(raw) > 15 * 1024 * 1024:
                bot.reply_to(message, "File is larger than the 15 MB Telegram download limit.")
                return
            safe_filename = os.path.basename(path) or "github-file"
            bot.send_document(message.chat.id, io.BytesIO(raw), visible_file_name=safe_filename,
                              caption="GitHub file: %s" % path)
            audit(owner_id, "github_file_downloaded", path[:300])
        except Exception as exc:
            bot.reply_to(message, "GitHub download failed: %s" % str(exc)[:180])


    # Dashboard callback actions: these use the same DB helpers and business
    # rules as the slash-command handlers, rather than merely printing commands.
    def _dash_owner(call):
        if not call.from_user or call.from_user.id != owner_id:
            bot.answer_callback_query(call.id, "Owner access required.", show_alert=True)
            return False
        return True

    def _dash_show(call, text, markup=None):
        bot.answer_callback_query(call.id)
        try:
            bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                                  reply_markup=markup, disable_web_page_preview=True)
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                logger.exception("Add-on dashboard render failed")
                bot.send_message(call.message.chat.id, text, reply_markup=markup,
                                 disable_web_page_preview=True)

    def dashboard_payments(call):
        if not _dash_owner(call): return
        with dbopen() as db:
            rows = db.execute("SELECT id,user_id,days,amount,method,reference,created_at FROM payment_requests WHERE status='pending' ORDER BY id DESC LIMIT 15").fetchall()
            count = db.execute("SELECT COUNT(*) FROM payment_requests WHERE status='pending'").fetchone()[0]
        markup = types.InlineKeyboardMarkup()
        for row in rows:
            markup.row(types.InlineKeyboardButton("✅ Approve #%s" % row["id"], callback_data="addon_pay_ok_%s" % row["id"]),
                       types.InlineKeyboardButton("❌ Reject #%s" % row["id"], callback_data="addon_pay_no_%s" % row["id"]))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home", callback_data="dash_home"))
        body = ["💳 PAYMENT REVIEW", "Pending requests: %s" % count, ""]
        for row in rows:
            body.append("#%s · User %s · %.2f · %s days" % (row["id"],row["user_id"],row["amount"],row["days"]))
            body.append("%s: %s" % (row["method"],row["reference"][:100]))
        if not rows: body.append("No pending payment requests.")
        _dash_show(call, "\\n".join(body), markup)

    def dashboard_payment_decision(call):
        if not _dash_owner(call): return
        parts = call.data.split("_")
        if len(parts) != 4 or not parts[3].isdigit():
            bot.answer_callback_query(call.id, "Invalid payment action.", show_alert=True); return
        request_id = int(parts[3]); approve = parts[2] == "ok"
        with payment_lock:
            with dbopen() as db:
                row = db.execute("SELECT * FROM payment_requests WHERE id=?", (request_id,)).fetchone()
                if not row or row["status"] != "pending":
                    bot.answer_callback_query(call.id, "Request is no longer pending.", show_alert=True); return
                if approve:
                    expiry = extend_subscription(int(row["user_id"]), int(row["days"]), db=db)
                    cur = db.execute("UPDATE payment_requests SET status='approved',reviewed_at=?,reviewed_by=? WHERE id=? AND status='pending'",
                                      (now().isoformat(),owner_id,request_id))
                else:
                    expiry = None
                    cur = db.execute("UPDATE payment_requests SET status='rejected',reviewed_at=?,reviewed_by=?,reason=? WHERE id=? AND status='pending'",
                                      (now().isoformat(),owner_id,"Rejected from admin dashboard",request_id))
                if cur.rowcount != 1:
                    bot.answer_callback_query(call.id, "Request changed; refresh the queue.", show_alert=True); return
        audit(owner_id, "payment_approved" if approve else "payment_rejected",
              "request=%s; user=%s" % (request_id,row["user_id"]))
        try:
            if approve:
                bot.send_message(row["user_id"], "✅ Payment approved. Subscription extended by %s days.\\nExpiry: %s" % (row["days"],expiry[:10]))
            else:
                bot.send_message(row["user_id"], "❌ Payment request #%s was rejected. Contact support if you need help." % request_id)
        except Exception: pass
        bot.answer_callback_query(call.id, "Payment approved." if approve else "Payment rejected.")
        # Re-render the queue with a fresh snapshot.
        class _Call: pass
        proxy = _Call(); proxy.from_user=call.from_user; proxy.id=call.id; proxy.message=call.message
        dashboard_payments(proxy)

    def dashboard_audit(call):
        if not _dash_owner(call): return
        with dbopen() as db:
            rows=db.execute("SELECT actor,action,detail,created_at FROM audit ORDER BY id DESC LIMIT 15").fetchall()
        body="🧾 RECENT AUDIT EVENTS\\n\\n"+("\\n\\n".join("%s · %s\\n%s\\n%s"%(r["created_at"][:16],r["actor"],r["action"],r["detail"][:140]) for r in rows) or "No audit events yet.")
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_show(call,body,markup)

    def dashboard_schedules(call):
        if not _dash_owner(call): return
        with dbopen() as db:
            rows=db.execute("SELECT id,run_at,status,body FROM schedules ORDER BY id DESC LIMIT 15").fetchall()
        markup=types.InlineKeyboardMarkup()
        for row in rows:
            if row["status"] == "pending":
                markup.row(types.InlineKeyboardButton("✖ Cancel #%s"%row["id"],callback_data="addon_schedule_cancel_%s"%row["id"]))
        markup.add(types.InlineKeyboardButton("➕ Schedule Broadcast",callback_data="addon_schedule_add"),
                   types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        body="🗓 SCHEDULED BROADCASTS\\n\\n"+("\\n\\n".join("#%s · %s · %s\\n%s"%(r["id"],r["status"],r["run_at"],r["body"][:120]) for r in rows) or "No scheduled broadcasts.")
        _dash_show(call,body,markup)

    def dashboard_schedule_cancel(call):
        if not _dash_owner(call): return
        p=call.data.rsplit("_",1)
        if len(p)!=2 or not p[1].isdigit():
            bot.answer_callback_query(call.id,"Invalid schedule ID.",show_alert=True); return
        with dbopen() as db:
            cur=db.execute("UPDATE schedules SET status='cancelled' WHERE id=? AND status='pending'",(int(p[1]),))
        audit(owner_id,"schedule_cancelled",p[1]) if cur.rowcount else None
        bot.answer_callback_query(call.id,"Schedule cancelled." if cur.rowcount else "Pending schedule not found.",show_alert=True)
        dashboard_schedules(call)

    def dashboard_schedule_add(call):
        if not _dash_owner(call): return
        bot.answer_callback_query(call.id)
        prompt=bot.send_message(call.message.chat.id,"Send: YYYY-MM-DD HH:MM | announcement\\nUse server local time. /cancel to abort.")
        def receive(message):
            raw=(message.text or "").strip()
            if raw.lower()=="/cancel": bot.reply_to(message,"Schedule creation cancelled."); return
            left,sep,body=raw.partition("|")
            try:
                when=datetime.strptime(left.strip(),"%Y-%m-%d %H:%M").replace(tzinfo=now().tzinfo)
                if not sep or not body.strip() or when <= now(): raise ValueError()
                with dbopen() as db: db.execute("INSERT INTO schedules(run_at,body,status,created_by,created_at) VALUES(?,?,'pending',?,?)",(when.isoformat(),body.strip()[:3500],owner_id,now().isoformat()))
                audit(owner_id,"broadcast_scheduled",when.isoformat())
                bot.reply_to(message,"✅ Broadcast scheduled for %s."%when.strftime("%Y-%m-%d %H:%M"))
            except Exception:
                bot.reply_to(message,"Invalid format or time is in the past. Send YYYY-MM-DD HH:MM | announcement, or /cancel.")
        bot.register_next_step_handler(prompt,receive)

    def dashboard_webhooks(call):
        if not _dash_owner(call): return
        with dbopen() as db: rows=db.execute("SELECT id,url,enabled,created_at FROM webhooks ORDER BY id DESC LIMIT 15").fetchall()
        markup=types.InlineKeyboardMarkup()
        for row in rows:
            markup.row(types.InlineKeyboardButton("🗑 Delete #%s"%row["id"],callback_data="addon_webhook_delete_%s"%row["id"]))
        markup.row(types.InlineKeyboardButton("➕ Add Webhook",callback_data="addon_webhook_add"),
                   types.InlineKeyboardButton("🧪 Test Webhooks",callback_data="addon_webhook_test"))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        body="🔗 WEBHOOK ENDPOINTS\\n\\n"+("\\n".join("#%s · %s\\n%s"%(r["id"],"enabled" if r["enabled"] else "disabled",r["url"][:170]) for r in rows) or "No webhooks configured.")
        _dash_show(call,body,markup)

    def dashboard_webhook_delete(call):
        if not _dash_owner(call): return
        p=call.data.rsplit("_",1)
        if len(p)!=2 or not p[1].isdigit(): bot.answer_callback_query(call.id,"Invalid ID.",show_alert=True); return
        with dbopen() as db: cur=db.execute("DELETE FROM webhooks WHERE id=?",(int(p[1]),))
        if cur.rowcount: audit(owner_id,"webhook_deleted",p[1])
        bot.answer_callback_query(call.id,"Webhook deleted." if cur.rowcount else "Webhook not found.",show_alert=True)
        dashboard_webhooks(call)

    def dashboard_webhook_add(call):
        if not _dash_owner(call): return
        bot.answer_callback_query(call.id)
        prompt=bot.send_message(call.message.chat.id,"Send a public HTTPS webhook URL. /cancel to abort.")
        def receive(message):
            url=(message.text or "").strip()
            if url.lower()=="/cancel": bot.reply_to(message,"Cancelled."); return
            if not safe_url(url): bot.reply_to(message,"Only public HTTPS webhook URLs are accepted."); return
            try:
                with dbopen() as db: db.execute("INSERT INTO webhooks(url,created_at) VALUES(?,?)",(url,now().isoformat()))
                audit(owner_id,"webhook_added",url[:250]); bot.reply_to(message,"✅ Webhook saved.")
            except sqlite3.IntegrityError: bot.reply_to(message,"Webhook already exists.")
        bot.register_next_step_handler(prompt,receive)

    def dashboard_webhook_test(call):
        if not _dash_owner(call): return
        bot.answer_callback_query(call.id,"Sending test event…")
        send_webhooks("test",{"actor":owner_id,"at":now().isoformat()})
        bot.send_message(call.message.chat.id,"Webhook test event sent. Check endpoint responses in the bot logs.")

    def dashboard_coupons(call):
        if not _dash_owner(call): return
        with dbopen() as db: rows=db.execute("SELECT code,days,max_uses,uses,expires_at FROM coupons ORDER BY code LIMIT 20").fetchall()
        markup=types.InlineKeyboardMarkup()
        for row in rows:
            markup.row(types.InlineKeyboardButton("🗑 Delete %s"%row["code"][:18],callback_data="addon_coupon_delete_"+row["code"]))
        markup.row(types.InlineKeyboardButton("➕ Create Coupon",callback_data="addon_coupon_add"),
                   types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        body="🎟 COUPONS\\n\\n"+("\\n".join("%s · %s days · %s/%s uses · expires %s"%(r["code"],r["days"],r["uses"],r["max_uses"] or "∞",(r["expires_at"] or "never")[:10]) for r in rows) or "No coupons configured.")
        _dash_show(call,body,markup)

    def dashboard_coupon_delete(call):
        if not _dash_owner(call): return
        code=call.data[len("addon_coupon_delete_"):]
        with dbopen() as db: cur=db.execute("DELETE FROM coupons WHERE code=?",(code,))
        if cur.rowcount: audit(owner_id,"coupon_deleted",code)
        bot.answer_callback_query(call.id,"Coupon deleted." if cur.rowcount else "Coupon not found.",show_alert=True)
        dashboard_coupons(call)

    def dashboard_coupon_add(call):
        if not _dash_owner(call): return
        bot.answer_callback_query(call.id)
        prompt=bot.send_message(call.message.chat.id,"Send: CODE DAYS [MAX_USES] [YYYY-MM-DD]\\nExample: WELCOME30 30 100 2027-12-31\\n/cancel to abort.")
        def receive(message):
            raw=(message.text or "").strip()
            if raw.lower()=="/cancel": bot.reply_to(message,"Cancelled."); return
            p=raw.split()
            if len(p) not in (2,3,4) or not p[1].isdigit() or (len(p)>=3 and not p[2].isdigit()):
                bot.reply_to(message,"Invalid format. Use CODE DAYS [MAX_USES] [YYYY-MM-DD]."); return
            code=re.sub(r"[^A-Z0-9_-]","",p[0].upper())[:32]; days=int(p[1]); uses=int(p[2]) if len(p)>=3 else 0
            expires=None
            try:
                if len(p)==4: expires=datetime.strptime(p[3],"%Y-%m-%d").replace(tzinfo=now().tzinfo).isoformat()
                if not code or not 1<=days<=3650 or uses<0: raise ValueError()
                with dbopen() as db: db.execute("INSERT INTO coupons(code,days,max_uses,created_at,expires_at) VALUES(?,?,?,?,?)",(code,days,uses,now().isoformat(),expires))
                audit(owner_id,"coupon_created",code); bot.reply_to(message,"✅ Coupon %s created."%code)
            except sqlite3.IntegrityError: bot.reply_to(message,"That coupon code already exists.")
            except Exception: bot.reply_to(message,"Invalid days, uses, or expiry date.")
        bot.register_next_step_handler(prompt,receive)

    def dashboard_tickets(call):
        if not _dash_owner(call): return
        with dbopen() as db: rows=db.execute("SELECT id,user_id,body,created_at FROM tickets WHERE status='open' ORDER BY id DESC LIMIT 12").fetchall()
        markup=types.InlineKeyboardMarkup()
        for row in rows:
            markup.row(types.InlineKeyboardButton("✉ Reply #%s"%row["id"],callback_data="addon_ticket_reply_%s"%row["id"]),
                       types.InlineKeyboardButton("✔ Close #%s"%row["id"],callback_data="addon_ticket_close_%s"%row["id"]))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        body="🎫 OPEN SUPPORT TICKETS\\n\\n"+("\\n\\n".join("#%s · User %s · %s\\n%s"%(r["id"],r["user_id"],r["created_at"][:16],r["body"][:220]) for r in rows) or "No open tickets.")
        _dash_show(call,body,markup)

    def dashboard_ticket_action(call):
        if not _dash_owner(call): return
        prefix="addon_ticket_reply_" if call.data.startswith("addon_ticket_reply_") else "addon_ticket_close_"
        raw=call.data[len(prefix):]
        if not raw.isdigit(): bot.answer_callback_query(call.id,"Invalid ticket.",show_alert=True); return
        ticket_id=int(raw)
        if prefix.endswith("close_"):
            with dbopen() as db: cur=db.execute("UPDATE tickets SET status='closed',updated_at=? WHERE id=? AND status='open'",(now().isoformat(),ticket_id))
            if cur.rowcount: audit(owner_id,"ticket_closed",str(ticket_id))
            bot.answer_callback_query(call.id,"Ticket closed." if cur.rowcount else "Open ticket not found.",show_alert=True)
            dashboard_tickets(call); return
        with dbopen() as db: row=db.execute("SELECT user_id,status FROM tickets WHERE id=?",(ticket_id,)).fetchone()
        if not row or row["status"]!="open": bot.answer_callback_query(call.id,"Open ticket not found.",show_alert=True); return
        bot.answer_callback_query(call.id)
        prompt=bot.send_message(call.message.chat.id,"Send your reply for ticket #%s. /cancel to abort."%ticket_id)
        def receive(message):
            body=(message.text or "").strip()
            if body.lower()=="/cancel": bot.reply_to(message,"Reply cancelled."); return
            try:
                bot.send_message(row["user_id"],"Support reply for ticket #%s:\\n\\n%s"%(ticket_id,body[:3000]))
                audit(owner_id,"ticket_replied",str(ticket_id)); bot.reply_to(message,"✅ Reply delivered.")
            except Exception as exc: bot.reply_to(message,"Delivery failed: %s"%str(exc)[:160])
        bot.register_next_step_handler(prompt,receive)

    def dashboard_github_status(call):
        if not _dash_owner(call): return
        ok,detail=github_repo_ready()
        text_body="🐙 GITHUB BACKUP STATUS\\n\\nRepository: %s\\nToken: %s\\n\\n%s"%(
            os.environ.get("GITHUB_REPOSITORY","not configured"),
            "configured" if os.environ.get("GITHUB_TOKEN") else "missing",
            str(detail)[:700] if not ok else "Connection and repository access are ready.")
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("☁️ Upload Database Backup",callback_data="addon_github_backup"),
                                                 types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_show(call,text_body,markup)

    def dashboard_github_backup(call):
        if not _dash_owner(call): return
        if not os.path.exists(database_path):
            bot.answer_callback_query(call.id,"Database not found.",show_alert=True); return
        ok,detail=github_repo_ready()
        if not ok:
            bot.answer_callback_query(call.id,str(detail)[:180],show_alert=True); return
        bot.answer_callback_query(call.id,"Creating backup…")
        # Reuse the same private-repository API configuration as /githubbackup.
        fd,path=tempfile.mkstemp(prefix="aadixhost-dashboard-",suffix=".sqlite3"); os.close(fd)
        try:
            src=sqlite3.connect(database_path); dst=sqlite3.connect(path)
            try: src.backup(dst)
            finally: dst.close(); src.close()
            with open(path,"rb") as fh: encoded=base64.b64encode(fh.read()).decode("ascii")
            filename="backups/aadixhost-%s.sqlite3"%now().strftime("%Y%m%d-%H%M%S")
            response=requests.put(github_api+"/repos/"+github_repo+"/contents/"+filename,
                                  headers=github_headers(),json={"message":"AadiXHost dashboard database backup","content":encoded},
                                  timeout=(10,60))
            if response.status_code not in (200,201):
                bot.send_message(call.message.chat.id,"GitHub backup failed (HTTP %s)."%response.status_code); return
            audit(owner_id,"github_backup_created",filename)
            bot.send_message(call.message.chat.id,"✅ Database backup uploaded to private repository: %s"%filename)
        except Exception as exc:
            logger.exception("Dashboard GitHub backup failed")
            bot.send_message(call.message.chat.id,"Backup failed: %s"%str(exc)[:180])
        finally:
            try: os.remove(path)
            except OSError: pass

    def dashboard_export(call):
        if not _dash_owner(call): return
        markup=types.InlineKeyboardMarkup(row_width=2)
        for kind in ("users","projects","payments","audit"):
            markup.add(types.InlineKeyboardButton("📤 Export "+kind.title(),callback_data="addon_export_"+kind))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_show(call,"📤 DATA EXPORT\\nChoose which CSV you want to download.",markup)

    def dashboard_export_file(call):
        if not _dash_owner(call): return
        kind=call.data.rsplit("_",1)[-1]
        queries={
            "users":("SELECT user_id,join_date,last_seen FROM active_users ORDER BY user_id",["user_id","join_date","last_seen"]),
            "projects":("SELECT user_id,project_name,main_file,file_type FROM user_files ORDER BY user_id,project_name",["user_id","project_name","main_file","file_type"]),
            "payments":("SELECT id,user_id,days,amount,method,reference,status,created_at,reviewed_at,reviewed_by,reason FROM payment_requests ORDER BY id",["id","user_id","days","amount","method","reference","status","created_at","reviewed_at","reviewed_by","reason"]),
            "audit":("SELECT id,actor,action,detail,created_at FROM audit ORDER BY id",["id","actor","action","detail","created_at"])
        }
        if kind not in queries: bot.answer_callback_query(call.id,"Unknown export.",show_alert=True); return
        query,headers=queries[kind]
        with dbopen() as db: rows=db.execute(query).fetchall()
        stream=io.StringIO(); writer=csv.writer(stream); writer.writerow(headers); writer.writerows([tuple(r) for r in rows])
        payload=io.BytesIO(stream.getvalue().encode("utf-8-sig")); payload.name="aadixhost-%s.csv"%kind
        bot.answer_callback_query(call.id,"Preparing CSV…")
        bot.send_document(call.message.chat.id,payload,caption="AadiXHost %s export · %s rows"%(kind,len(rows)))
        audit(owner_id,"data_exported","%s:%s"%(kind,len(rows)))

    def dashboard_addon_dispatch(call):
        routes={
            "dash_payments":dashboard_payments,"dash_audit":dashboard_audit,
            "dash_scheduler":dashboard_schedules,"dash_webhooks":dashboard_webhooks,
            "dash_coupons":dashboard_coupons,"dash_tickets":dashboard_tickets,
            "dash_github":dashboard_github_status,"dash_export":dashboard_export
        }
        return routes

    def dashboard_callback_dispatch(call):
        data=call.data
        if data.startswith("addon_pay_ok_") or data.startswith("addon_pay_no_"): return dashboard_payment_decision(call)
        if data.startswith("addon_schedule_cancel_"): return dashboard_schedule_cancel(call)
        if data=="addon_schedule_add": return dashboard_schedule_add(call)
        if data.startswith("addon_webhook_delete_"): return dashboard_webhook_delete(call)
        if data=="addon_webhook_add": return dashboard_webhook_add(call)
        if data=="addon_webhook_test": return dashboard_webhook_test(call)
        if data.startswith("addon_coupon_delete_"): return dashboard_coupon_delete(call)
        if data=="addon_coupon_add": return dashboard_coupon_add(call)
        if data.startswith("addon_ticket_reply_") or data.startswith("addon_ticket_close_"): return dashboard_ticket_action(call)
        if data=="addon_github_backup": return dashboard_github_backup(call)
        if data.startswith("addon_export_"): return dashboard_export_file(call)
        return False

    threading.Thread(target=scheduler_loop,name="aadixhost-addon-scheduler",daemon=True).start()
    logger.info("AadiXHost add-ons registered: tickets, coupons, payments, wallet, referrals, scheduler, webhooks, GitHub tools, audit, stats, backup")
    return {"process_referral_start": process_referral_start, "owner": owner, "dashboard_routes": dashboard_addon_dispatch(), "dashboard_dispatch": dashboard_callback_dispatch}
