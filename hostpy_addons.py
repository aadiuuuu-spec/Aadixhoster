# -*- coding: utf-8 -*-
"""Additive AadiXHost utilities; existing hosting handlers and UI remain unchanged."""
import os, re, sqlite3, tempfile, threading, time, ipaddress, socket
from contextlib import contextmanager
from datetime import datetime, timedelta
from urllib.parse import urlparse
import requests


def register_addons(bot, owner_id, database_path, data_dir, logger):
    addon_db = os.path.join(data_dir, "aadixhost_addons.sqlite3")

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

    def owner(message):
        if message.from_user.id != owner_id:
            bot.reply_to(message, "Owner only.")
            return False
        return True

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
        """)

    @bot.message_handler(commands=["ticket"])
    def ticket_cmd(message):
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
        if len(p) not in (3,4) or not p[2].isdigit() or (len(p)==4 and not p[3].isdigit()):
            bot.reply_to(message, "Use: /coupon_create CODE DAYS [MAX_USES]")
            return
        code = re.sub(r"[^A-Z0-9_-]", "", p[1].upper())[:32]
        days = int(p[2])
        max_uses = int(p[3]) if len(p)==4 else 0
        if not code or not 1 <= days <= 3650:
            bot.reply_to(message, "Invalid code or days (1-3650).")
            return
        try:
            with dbopen() as db:
                db.execute("INSERT INTO coupons(code,days,max_uses,created_at) VALUES(?,?,?,?)",
                           (code, days, max_uses, now().isoformat()))
            audit(owner_id, "coupon_created", code)
            bot.reply_to(message, "Coupon %s created for %s days." % (code, days))
        except sqlite3.IntegrityError:
            bot.reply_to(message, "Coupon already exists.")

    @bot.message_handler(commands=["redeem"])
    def redeem_cmd(message):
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
            if c["max_uses"] and c["uses"] >= c["max_uses"]:
                db.rollback(); bot.reply_to(message, "Coupon usage limit reached."); return
            if db.execute("SELECT 1 FROM coupon_uses WHERE code=? AND user_id=?", (code,uid)).fetchone():
                db.rollback(); bot.reply_to(message, "You already used this coupon."); return
            main = sqlite3.connect(database_path, timeout=20)
            try:
                main.execute("CREATE TABLE IF NOT EXISTS subscriptions(user_id INTEGER PRIMARY KEY,expiry TEXT)")
                row = main.execute("SELECT expiry FROM subscriptions WHERE user_id=?", (uid,)).fetchone()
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
                expiry = (base + timedelta(days=int(c["days"]))).isoformat()
                main.execute("INSERT INTO subscriptions(user_id,expiry) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET expiry=excluded.expiry",
                             (uid, expiry))
                main.commit()
            finally:
                main.close()
            db.execute("INSERT INTO coupon_uses(code,user_id,used_at) VALUES(?,?,?)", (code,uid,now().isoformat()))
            db.execute("UPDATE coupons SET uses=uses+1 WHERE code=?", (code,))
            db.commit()
        audit(uid, "coupon_redeemed", code)
        send_webhooks("coupon_redeemed", {"user_id": uid, "code": code, "days": int(c["days"])})
        bot.reply_to(message, "Coupon applied. Subscription extended by %s days." % c["days"])

    @bot.message_handler(commands=["schedule"])
    def schedule_cmd(message):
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

    threading.Thread(target=scheduler_loop,name="aadixhost-addon-scheduler",daemon=True).start()
    logger.info("AadiXHost add-ons registered: tickets, coupons, scheduler, webhooks, audit, stats, backup")
