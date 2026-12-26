# -*- coding: utf-8 -*-
"""Advanced, additive AadiXHost controls: Cloudflare tunnels, plans, analytics and settings."""
import os
import atexit
import re
import io
import csv
import time
import signal
import shutil
import sqlite3
import threading
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta

import psutil


def register_advanced(bot, owner_id, database_path, upload_dir, bot_scripts,
                      active_user_ids, subscription_cache, logger, owner_guard=None):
    db_lock = threading.RLock()
    tunnel_lock = threading.RLock()
    tunnels = {}
    cloudflared = os.environ.get("CLOUDFLARED_BIN", "").strip() or shutil.which("cloudflared")

    PLAN_CATALOG = {
        "free":       {"days": 0,    "tunnels": 0, "label": "Free"},
        "starter":    {"days": 30,   "tunnels": 1, "label": "Starter"},
        "basic":      {"days": 30,   "tunnels": 1, "label": "Basic"},
        "pro":        {"days": 30,   "tunnels": 2, "label": "Pro"},
        "enterprise": {"days": 30,   "tunnels": 3, "label": "Enterprise"},
        "lifetime":   {"days": None, "tunnels": 3, "label": "Lifetime"},
    }
    FLAG_DEFAULTS = {
        "cloudflare_tunnels": 1,
        "project_scanner": 1,
        "github_backup": 1,
        "scheduled_broadcasts": 1,
        "webhooks": 1,
        "manual_payments": 1,
        "support_tickets": 1,
        "referrals": 1,
        "coupons": 1,
        "maintenance_mode": 0,
    }
    THEMES = {
        "midnight": {"icon": "🌙", "accent": "◆"},
        "ocean":    {"icon": "🌊", "accent": "◇"},
        "forest":   {"icon": "🌿", "accent": "❖"},
        "rose":     {"icon": "🌹", "accent": "♡"},
        "mono":     {"icon": "◼", "accent": "▪"},
    }
    TEMPLATE_DEFAULTS = {
        "welcome": "Welcome {name} to AadiXHost.",
        "plan_active": "Your {plan} plan is active until {expiry}.",
        "project_approved": "Your project {project} has been approved.",
        "project_rejected": "Your project {project} was not approved. Reason: {reason}",
    }

    @contextmanager
    def connect():
        db = sqlite3.connect(database_path, timeout=25)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def init_schema():
        with db_lock, connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS host_plan_assignments(
                user_id INTEGER PRIMARY KEY, plan TEXT NOT NULL, expires_at TEXT,
                assigned_by INTEGER NOT NULL, assigned_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_feature_flags(
                key TEXT PRIMARY KEY, enabled INTEGER NOT NULL, updated_by INTEGER,
                updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_settings(
                key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by INTEGER,
                updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_templates(
                key TEXT PRIMARY KEY, body TEXT NOT NULL, updated_by INTEGER,
                updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_user_preferences(
                user_id INTEGER PRIMARY KEY, theme TEXT NOT NULL DEFAULT 'midnight')""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_tunnels(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                project_name TEXT NOT NULL, port INTEGER NOT NULL, url TEXT,
                status TEXT NOT NULL, created_at TEXT NOT NULL, stopped_at TEXT)""")
            stamp = datetime.now().isoformat()
            for key, enabled in FLAG_DEFAULTS.items():
                db.execute("INSERT OR IGNORE INTO host_feature_flags(key,enabled,updated_at) VALUES(?,?,?)",
                           (key, enabled, stamp))
            for key, body in TEMPLATE_DEFAULTS.items():
                db.execute("INSERT OR IGNORE INTO host_templates(key,body,updated_at) VALUES(?,?,?)",
                           (key, body, stamp))
            # A process restart terminates ephemeral tunnels; reconcile persistent state.
            db.execute("UPDATE host_tunnels SET status='stopped',stopped_at=? WHERE status='running'", (stamp,))

    init_schema()

    def audit(actor, action, detail=""):
        try:
            with db_lock, connect() as db:
                db.execute("INSERT INTO audit(actor,action,detail,created_at) VALUES(?,?,?,?)",
                           (int(actor), str(action)[:80], str(detail)[:800], datetime.now().isoformat()))
        except Exception:
            logger.exception("Advanced audit write failed")

    def owner(message):
        if owner_guard is not None:
            return owner_guard(message)
        if message.from_user.id != owner_id:
            bot.reply_to(message, "Owner only.")
            return False
        return True

    def flag_enabled(key):
        with db_lock, connect() as db:
            row = db.execute("SELECT enabled FROM host_feature_flags WHERE key=?", (key,)).fetchone()
        return bool(row[0]) if row else bool(FLAG_DEFAULTS.get(key, 0))

    def active_plan(user_id):
        if int(user_id) == int(owner_id):
            return "lifetime"
        with db_lock, connect() as db:
            row = db.execute("SELECT plan,expires_at FROM host_plan_assignments WHERE user_id=?",
                             (int(user_id),)).fetchone()
        if not row:
            # Preserve existing paid subscriptions created before the plan catalogue.
            with db_lock, connect() as db:
                legacy = db.execute("SELECT expiry FROM subscriptions WHERE user_id=?", (int(user_id),)).fetchone()
            if legacy and legacy[0]:
                try:
                    if datetime.fromisoformat(legacy[0]) > datetime.now():
                        return "basic"
                except Exception:
                    pass
            return "free"
        plan, expiry = row
        if plan == "lifetime":
            return plan
        if not expiry:
            return "free"
        try:
            exp = datetime.fromisoformat(expiry)
            if exp <= datetime.now():
                return "free"
        except Exception:
            return "free"
        return plan if plan in PLAN_CATALOG else "free"

    def render_template(key, **values):
        with db_lock, connect() as db:
            row = db.execute("SELECT body FROM host_templates WHERE key=?", (key,)).fetchone()
        body = row[0] if row else TEMPLATE_DEFAULTS.get(key, "")
        safe_values = {k: str(v) for k, v in values.items()}
        try:
            return body.format_map({k: safe_values.get(k, "") for k in
                                    ("name", "plan", "expiry", "project", "reason", "amount")})
        except Exception:
            return body

    def theme_for(user_id):
        with db_lock, connect() as db:
            row = db.execute("SELECT theme FROM host_user_preferences WHERE user_id=?", (int(user_id),)).fetchone()
            global_row = db.execute("SELECT value FROM host_settings WHERE key='global_theme'").fetchone()
        chosen = row[0] if row else (global_row[0] if global_row else "midnight")
        return chosen if chosen in THEMES else "midnight"

    def panel(user_id, title, body):
        theme = THEMES[theme_for(user_id)]
        return "%s <b>%s</b>\n%s\n%s" % (theme["icon"], title, body, theme["accent"])

    def project_owner(message, uid, project):
        if int(message.from_user.id) != int(owner_id) and int(message.from_user.id) != int(uid):
            bot.reply_to(message, "You can manage only your own projects.")
            return False
        if not project or os.path.basename(project) != project or project in {".", ".."} or "/" in project or "\\" in project:
            bot.reply_to(message, "Invalid project name.")
            return False
        with db_lock, connect() as db:
            row = db.execute("SELECT 1 FROM user_files WHERE user_id=? AND project_name=?",
                             (int(uid), project)).fetchone()
        if not row:
            bot.reply_to(message, "Approved project not found.")
            return False
        return True

    def running_project(uid, project):
        key = "%s_%s" % (int(uid), project)
        info = bot_scripts.get(key)
        if not info:
            return None
        proc = info.get("process")
        try:
            if not proc or proc.poll() is not None:
                return None
            return proc
        except Exception:
            return None

    def project_listener_pids(proc, port):
        root = psutil.Process(proc.pid)
        processes = [root] + root.children(recursive=True)
        found = set()
        for process in processes:
            try:
                for conn in process.net_connections(kind="inet"):
                    if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == int(port):
                        found.add(process.pid)
            except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
        return found

    def stop_tunnel_record(key):
        with tunnel_lock:
            rec = tunnels.pop(key, None)
        if not rec:
            return False
        proc = rec.get("process")
        if proc and proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
            except Exception:
                logger.exception("Cloudflare tunnel stop failed")
        with db_lock, connect() as db:
            db.execute("UPDATE host_tunnels SET status='stopped',stopped_at=? WHERE id=?",
                       (datetime.now().isoformat(), rec["db_id"]))
        return True

    @bot.message_handler(commands=["tunnel_start"])
    def tunnel_start_cmd(message):
        if not flag_enabled("cloudflare_tunnels"):
            bot.reply_to(message, "Cloudflare tunnel feature is disabled by the owner.")
            return
        parts = (message.text or "").split()
        if len(parts) != 3 or not parts[2].isdigit():
            bot.reply_to(message, "Use: /tunnel_start PROJECT_NAME PORT")
            return
        project, port = parts[1], int(parts[2])
        uid = int(message.from_user.id)
        if not 1 <= port <= 65535:
            bot.reply_to(message, "Port must be between 1 and 65535.")
            return
        if not project_owner(message, uid, project):
            return
        if not cloudflared or not os.path.isfile(cloudflared) and not shutil.which(cloudflared):
            bot.reply_to(message, "cloudflared is not installed on this host. Install it or set CLOUDFLARED_BIN.")
            return
        plan = active_plan(uid)
        limit = PLAN_CATALOG[plan]["tunnels"]
        if uid != owner_id and limit <= 0:
            bot.reply_to(message, "Your current plan does not include Cloudflare tunnels. Ask the owner about an upgrade.")
            return
        key = "%s_%s" % (uid, project)
        with tunnel_lock:
            if key in tunnels and tunnels[key]["process"].poll() is None:
                bot.reply_to(message, "A tunnel is already running for this project.")
                return
            user_tunnel_count = sum(1 for k, v in tunnels.items()
                                    if v["user_id"] == uid and v["process"].poll() is None)
        if uid != owner_id and user_tunnel_count >= limit:
            bot.reply_to(message, "Your %s plan allows %s concurrent tunnel(s)." % (plan.title(), limit))
            return
        proc = running_project(uid, project)
        if not proc:
            bot.reply_to(message, "Start this approved project first, then create its tunnel.")
            return
        try:
            listeners = project_listener_pids(proc, port)
        except Exception as exc:
            bot.reply_to(message, "Could not verify that this project owns the listening port: %s" % str(exc)[:160])
            return
        if not listeners:
            bot.reply_to(message, "Port %s is not listening inside this project's process tree. Bind your web server to 127.0.0.1 or 0.0.0.0 and retry." % port)
            return
        try:
            child = subprocess.Popen(
                [cloudflared, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%s" % port],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace",
                start_new_session=(os.name == "posix")
            )
        except Exception as exc:
            bot.reply_to(message, "Could not start cloudflared: %s" % str(exc)[:180])
            return
        stamp = datetime.now().isoformat()
        with db_lock, connect() as db:
            cur = db.execute("INSERT INTO host_tunnels(user_id,project_name,port,status,created_at) VALUES(?,?,?,'starting',?)",
                             (uid, project, port, stamp))
            db_id = cur.lastrowid
        rec = {"process": child, "user_id": uid, "project": project, "port": port,
               "url": None, "db_id": db_id, "logs": []}
        with tunnel_lock:
            tunnels[key] = rec
        bot.reply_to(message, "Starting Cloudflare quick tunnel for %s on port %s…" % (project, port))

        def read_output():
            try:
                for line in child.stdout:
                    line = line.rstrip()
                    rec["logs"].append(line[:500])
                    if len(rec["logs"]) > 60:
                        del rec["logs"][:-60]
                    match = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
                    if match and not rec["url"]:
                        rec["url"] = match.group(0)
                        with db_lock, connect() as db:
                            db.execute("UPDATE host_tunnels SET url=?,status='running' WHERE id=?",
                                       (rec["url"], db_id))
                        try:
                            bot.send_message(message.chat.id, "✅ Tunnel ready for %s:\n%s" % (project, rec["url"]))
                        except Exception:
                            pass
            except Exception:
                logger.exception("Cloudflare output reader failed")
            finally:
                if child.poll() is not None:
                    with db_lock, connect() as db:
                        db.execute("UPDATE host_tunnels SET status='stopped',stopped_at=? WHERE id=?",
                                   (datetime.now().isoformat(), db_id))
        threading.Thread(target=read_output, name="cf-%s" % db_id, daemon=True).start()

    @bot.message_handler(commands=["tunnel_stop"])
    def tunnel_stop_cmd(message):
        parts = (message.text or "").split()
        if len(parts) == 2:
            uid, project = message.from_user.id, parts[1]
        elif len(parts) == 3 and message.from_user.id == owner_id and parts[1].isdigit():
            uid, project = int(parts[1]), parts[2]
        else:
            bot.reply_to(message, "Use: /tunnel_stop PROJECT_NAME (owner: /tunnel_stop USER_ID PROJECT_NAME)")
            return
        if not project_owner(message, uid, project):
            return
        key = "%s_%s" % (uid, project)
        if stop_tunnel_record(key):
            audit(message.from_user.id, "tunnel_stopped", key)
            bot.reply_to(message, "Cloudflare tunnel stopped.")
        else:
            bot.reply_to(message, "No active tunnel found for that project.")

    @bot.message_handler(commands=["tunnels"])
    def tunnels_cmd(message):
        if message.from_user.id == owner_id:
            with db_lock, connect() as db:
                rows = db.execute("SELECT user_id,project_name,port,url,status,created_at FROM host_tunnels ORDER BY id DESC LIMIT 30").fetchall()
        else:
            with db_lock, connect() as db:
                rows = db.execute("SELECT user_id,project_name,port,url,status,created_at FROM host_tunnels WHERE user_id=? ORDER BY id DESC LIMIT 20",
                                  (message.from_user.id,)).fetchall()
        if not rows:
            bot.reply_to(message, "No tunnel records found.")
            return
        lines = ["%s / %s · port %s · %s%s" %
                 (r[0], r[1], r[2], r[4], ("\n" + r[3]) if r[3] else "") for r in rows]
        bot.reply_to(message, panel(message.from_user.id, "Cloudflare tunnels", "\n".join(lines))[:3900])

    @bot.message_handler(commands=["plansx"])
    def plansx_cmd(message):
        if not owner(message):
            return
        with db_lock, connect() as db:
            rows = db.execute("SELECT plan,COUNT(*) FROM host_plan_assignments GROUP BY plan").fetchall()
        counts = {r[0]: r[1] for r in rows}
        lines = ["%s · %s day(s) · %s tunnel(s) · assigned %s" %
                 (p.title(), PLAN_CATALOG[p]["days"] if PLAN_CATALOG[p]["days"] is not None else "lifetime",
                  PLAN_CATALOG[p]["tunnels"], counts.get(p, 0)) for p in PLAN_CATALOG]
        bot.reply_to(message, panel(owner_id, "Plan catalogue", "\n".join(lines)))

    @bot.message_handler(commands=["plan_set"])
    def plan_set_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) not in (3, 4) or not p[1].isdigit() or p[2].lower() not in PLAN_CATALOG:
            bot.reply_to(message, "Use: /plan_set USER_ID free|starter|basic|pro|enterprise|lifetime [DAYS]")
            return
        uid, plan = int(p[1]), p[2].lower()
        if plan == "free":
            with db_lock, connect() as db:
                db.execute("DELETE FROM host_plan_assignments WHERE user_id=?", (uid,))
                db.execute("DELETE FROM subscriptions WHERE user_id=?", (uid,))
            if subscription_cache is not None:
                subscription_cache.pop(uid, None)
            expiry_text = "Free"
        else:
            try:
                days = int(p[3]) if len(p) == 4 else PLAN_CATALOG[plan]["days"]
                if plan != "lifetime" and not 1 <= days <= 3650:
                    raise ValueError()
                expiry = None if plan == "lifetime" else (datetime.now() + timedelta(days=days))
            except Exception:
                bot.reply_to(message, "Days must be between 1 and 3650.")
                return
            expiry_text = "Lifetime" if expiry is None else expiry.isoformat(timespec="seconds")
            with db_lock, connect() as db:
                db.execute("INSERT OR REPLACE INTO host_plan_assignments(user_id,plan,expires_at,assigned_by,assigned_at) VALUES(?,?,?,?,?)",
                           (uid, plan, expiry_text if expiry else None, owner_id, datetime.now().isoformat()))
                # Existing host subscription logic reads this table/cache; keep it in sync.
                legacy_expiry = datetime.max if expiry is None else expiry
                db.execute("INSERT OR REPLACE INTO subscriptions(user_id,expiry) VALUES(?,?)",
                           (uid, legacy_expiry.isoformat()))
            if subscription_cache is not None:
                subscription_cache[uid] = {"expiry": datetime.max if expiry is None else expiry}
        audit(owner_id, "plan_assigned", "%s:%s:%s" % (uid, plan, expiry_text))
        try:
            bot.send_message(uid, render_template("plan_active", plan=plan.title(), expiry=expiry_text, name=str(uid)))
        except Exception:
            pass
        bot.reply_to(message, "Plan %s assigned to %s. Expiry: %s. Existing 5-project cap remains unchanged." %
                     (plan.title(), uid, expiry_text))

    @bot.message_handler(commands=["plan_extend"])
    def plan_extend_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) != 3 or not p[1].isdigit() or not p[2].isdigit() or not 1 <= int(p[2]) <= 3650:
            bot.reply_to(message, "Use: /plan_extend USER_ID DAYS (1–3650)")
            return
        uid, days = int(p[1]), int(p[2])
        plan = active_plan(uid)
        if plan == "free" or plan == "lifetime":
            bot.reply_to(message, "User must have an active time-based plan to extend.")
            return
        with db_lock, connect() as db:
            row = db.execute("SELECT expires_at FROM host_plan_assignments WHERE user_id=?", (uid,)).fetchone()
            base = datetime.fromisoformat(row[0]) if row and row[0] else datetime.now()
            if base < datetime.now():
                base = datetime.now()
            exp = base + timedelta(days=days)
            db.execute("UPDATE host_plan_assignments SET expires_at=?,assigned_by=?,assigned_at=? WHERE user_id=?",
                       (exp.isoformat(), owner_id, datetime.now().isoformat(), uid))
            db.execute("INSERT OR REPLACE INTO subscriptions(user_id,expiry) VALUES(?,?)",
                       (uid, exp.isoformat()))
        if subscription_cache is not None:
            subscription_cache[uid] = {"expiry": exp}
        audit(owner_id, "plan_extended", "%s:+%s" % (uid, days))
        bot.reply_to(message, "Extended %s plan for user %s until %s." % (plan.title(), uid, exp.isoformat(timespec="seconds")))

    @bot.message_handler(commands=["plan_clear"])
    def plan_clear_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) != 2 or not p[1].isdigit():
            bot.reply_to(message, "Use: /plan_clear USER_ID")
            return
        uid = int(p[1])
        with db_lock, connect() as db:
            db.execute("DELETE FROM host_plan_assignments WHERE user_id=?", (uid,))
            db.execute("DELETE FROM subscriptions WHERE user_id=?", (uid,))
        if subscription_cache is not None:
            subscription_cache.pop(uid, None)
        audit(owner_id, "plan_cleared", str(uid))
        bot.reply_to(message, "Plan and subscription cleared for user %s." % uid)

    @bot.message_handler(commands=["plan_status"])
    def plan_status_cmd(message):
        p = (message.text or "").split()
        uid = message.from_user.id
        if len(p) == 2 and message.from_user.id == owner_id and p[1].isdigit():
            uid = int(p[1])
        elif len(p) != 1:
            bot.reply_to(message, "Use: /plan_status (owner: /plan_status USER_ID)")
            return
        plan = active_plan(uid)
        with db_lock, connect() as db:
            row = db.execute("SELECT expires_at,assigned_at FROM host_plan_assignments WHERE user_id=?", (uid,)).fetchone()
        expiry = row[0] if row else ("Owner lifetime" if uid == owner_id else "Free")
        bot.reply_to(message, panel(message.from_user.id, "Plan status",
                                    "User: %s\nPlan: %s\nExpiry: %s\nConcurrent tunnels: %s" %
                                    (uid, plan.title(), expiry or "Lifetime", PLAN_CATALOG[plan]["tunnels"])))

    @bot.message_handler(commands=["featuresx"])
    def featuresx_cmd(message):
        if not owner(message):
            return
        with db_lock, connect() as db:
            rows = db.execute("SELECT key,enabled FROM host_feature_flags ORDER BY key").fetchall()
        body = "\n".join("%s · %s" % (r[0], "ON" if r[1] else "OFF") for r in rows)
        bot.reply_to(message, panel(owner_id, "Feature flags", body) +
                     "\nSet: /feature_set KEY on|off")

    @bot.message_handler(commands=["feature_set"])
    def feature_set_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) != 3 or p[1] not in FLAG_DEFAULTS or p[2].lower() not in ("on", "off"):
            bot.reply_to(message, "Use: /feature_set KEY on|off\nKeys: " + ", ".join(FLAG_DEFAULTS))
            return
        enabled = int(p[2].lower() == "on")
        with db_lock, connect() as db:
            db.execute("UPDATE host_feature_flags SET enabled=?,updated_by=?,updated_at=? WHERE key=?",
                       (enabled, owner_id, datetime.now().isoformat(), p[1]))
        audit(owner_id, "feature_flag_changed", "%s=%s" % (p[1], p[2]))
        bot.reply_to(message, "%s is now %s." % (p[1], p[2].upper()))

    @bot.message_handler(commands=["theme"])
    def theme_cmd(message):
        p = (message.text or "").split()
        if len(p) == 1:
            selected = theme_for(message.from_user.id)
            bot.reply_to(message, panel(message.from_user.id, "Your theme",
                                        "Current: %s\nAvailable: %s\nSet yours: /theme NAME" %
                                        (selected, ", ".join(THEMES))))
            return
        name = p[1].lower()
        if name not in THEMES:
            bot.reply_to(message, "Themes: " + ", ".join(THEMES))
            return
        with db_lock, connect() as db:
            db.execute("INSERT OR REPLACE INTO host_user_preferences(user_id,theme) VALUES(?,?)",
                       (message.from_user.id, name))
        bot.reply_to(message, panel(message.from_user.id, "Theme updated", "Your add-on panels now use the %s theme." % name.title()))

    @bot.message_handler(commands=["theme_set"])
    def theme_set_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) != 2 or p[1].lower() not in THEMES:
            bot.reply_to(message, "Use: /theme_set " + "|".join(THEMES))
            return
        name = p[1].lower()
        with db_lock, connect() as db:
            db.execute("INSERT OR REPLACE INTO host_settings(key,value,updated_by,updated_at) VALUES('global_theme',?,?,?)",
                       (name, owner_id, datetime.now().isoformat()))
        audit(owner_id, "global_theme_changed", name)
        bot.reply_to(message, "Global add-on theme set to %s. Users can still choose a personal theme with /theme NAME." % name.title())

    @bot.message_handler(commands=["template_list"])
    def template_list_cmd(message):
        if not owner(message):
            return
        with db_lock, connect() as db:
            rows = db.execute("SELECT key,body FROM host_templates ORDER BY key").fetchall()
        bot.reply_to(message, panel(owner_id, "Message templates",
                                    "\n".join("%s: %s" % (r[0], r[1][:180]) for r in rows)) +
                     "\nEdit: /template_set KEY TEXT")

    @bot.message_handler(commands=["template_set"])
    def template_set_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split(maxsplit=2)
        if len(p) != 3 or p[1] not in TEMPLATE_DEFAULTS or len(p[2]) > 700:
            bot.reply_to(message, "Use: /template_set KEY TEXT\nKeys: " + ", ".join(TEMPLATE_DEFAULTS))
            return
        # Keep the documented placeholders; reject unknown fields and format strings.
        allowed = {"name", "plan", "expiry", "project", "reason", "amount"}
        keys = set(re.findall(r"{([^{}]+)}", p[2]))
        if not keys.issubset(allowed):
            bot.reply_to(message, "Unknown placeholder. Allowed: " + ", ".join(sorted(allowed)))
            return
        with db_lock, connect() as db:
            db.execute("INSERT OR REPLACE INTO host_templates(key,body,updated_by,updated_at) VALUES(?,?,?,?)",
                       (p[1], p[2], owner_id, datetime.now().isoformat()))
        audit(owner_id, "template_updated", p[1])
        bot.reply_to(message, "Template %s updated." % p[1])

    @bot.message_handler(commands=["analyticsx"])
    def analyticsx_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        days = int(p[1]) if len(p) == 2 and p[1].isdigit() else 30
        if len(p) > 2 or not 1 <= days <= 365:
            bot.reply_to(message, "Use: /analyticsx [days 1-365]")
            return
        since = (datetime.now() - timedelta(days=days)).isoformat()
        with db_lock, connect() as db:
            users = db.execute("SELECT COUNT(*) FROM active_users").fetchone()[0]
            projects = db.execute("SELECT COUNT(*) FROM user_files").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM pending_scripts").fetchone()[0]
            pending_zips = db.execute("SELECT COUNT(*) FROM pending_zips").fetchone()[0]
            subscriptions = db.execute("SELECT COUNT(*) FROM subscriptions WHERE expiry>?", (datetime.now().isoformat(),)).fetchone()[0]
            payments = db.execute("SELECT COUNT(*) FROM payment_requests WHERE status='pending'").fetchone()[0]
            tickets = db.execute("SELECT COUNT(*) FROM tickets WHERE status='open'").fetchone()[0]
            new_users = db.execute("SELECT COUNT(*) FROM active_users WHERE join_date>=?", (since,)).fetchone()[0]
            top = db.execute("SELECT user_id,COUNT(*) AS n FROM user_files GROUP BY user_id ORDER BY n DESC LIMIT 5").fetchall()
            plan_rows = db.execute("SELECT plan,COUNT(*) FROM host_plan_assignments GROUP BY plan").fetchall()
        running = sum(1 for info in bot_scripts.values()
                      if info.get("process") and info["process"].poll() is None)
        body = (
            "Period: %s days\nUsers: %s\nNew users: %s\nProjects: %s\nPending scripts/ZIPs: %s/%s\n"
            "Active subscriptions: %s\nRunning projects: %s\nPending payments: %s\nOpen tickets: %s\n"
            "Plan distribution: %s\nTop uploaders: %s" %
            (days, users, new_users, projects, pending, pending_zips, subscriptions, running,
             payments, tickets, ", ".join("%s:%s" % (r[0], r[1]) for r in plan_rows) or "none",
             ", ".join("%s(%s)" % (r[0], r[1]) for r in top) or "none")
        )
        bot.reply_to(message, panel(owner_id, "Admin analytics", body))

    @bot.message_handler(commands=["monitorx"])
    def monitorx_cmd(message):
        if not owner(message):
            return
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(upload_dir or os.getcwd())
        cpu = psutil.cpu_percent(interval=0.2)
        running = sum(1 for info in bot_scripts.values()
                      if info.get("process") and info["process"].poll() is None)
        body = ("CPU: %.1f%%\nRAM: %.1f%% (%s MB / %s MB)\nDisk: %.1f%% (%s GB free)\n"
                "Running projects: %s\nThreads: %s\nBot PID: %s" %
                (cpu, vm.percent, int(vm.used/1048576), int(vm.total/1048576),
                 disk.percent, round(disk.free/1073741824, 2), running,
                 threading.active_count(), os.getpid()))
        bot.reply_to(message, panel(owner_id, "System monitor", body))

    @bot.message_handler(commands=["processx"])
    def processx_cmd(message):
        p = (message.text or "").split(maxsplit=2)
        if len(p) == 2:
            uid, project = message.from_user.id, p[1]
        elif len(p) == 3 and message.from_user.id == owner_id and p[1].isdigit():
            uid, project = int(p[1]), p[2]
        else:
            bot.reply_to(message, "Use: /processx PROJECT (owner: /processx USER_ID PROJECT)")
            return
        if not project_owner(message, uid, project):
            return
        proc = running_project(uid, project)
        if not proc:
            bot.reply_to(message, "That project is not currently running.")
            return
        try:
            process = psutil.Process(proc.pid)
            children = process.children(recursive=True)
            memory = process.memory_info().rss + sum(x.memory_info().rss for x in children if x.is_running())
            cpu = process.cpu_percent(interval=0.2)
            uptime = max(0, int(time.time() - process.create_time()))
            body = ("Project: %s\nOwner: %s\nPID: %s\nStatus: running\nCPU: %.1f%%\n"
                    "RAM (parent): %.1f MB\nChild processes: %s\nUptime: %s seconds" %
                    (project, uid, process.pid, cpu, memory / 1048576, len(children), uptime))
            bot.reply_to(message, panel(message.from_user.id, "Project process monitor", body))
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            bot.reply_to(message, "Process details unavailable: %s" % str(exc)[:160])

    @bot.message_handler(commands=["diagnosticsx"])
    def diagnosticsx_cmd(message):
        if not owner(message):
            return
        checks = []
        try:
            with db_lock, connect() as db:
                integrity = db.execute("PRAGMA quick_check").fetchone()[0]
                tables = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
                users = db.execute("SELECT COUNT(*) FROM active_users").fetchone()[0]
                projects = db.execute("SELECT COUNT(*) FROM user_files").fetchone()[0]
            checks.append("Database integrity: %s" % integrity)
            checks.append("Database tables: %s" % tables)
            checks.append("Registered users: %s" % users)
            checks.append("Approved projects: %s" % projects)
        except Exception as exc:
            checks.append("Database: ERROR - %s" % str(exc)[:140])
        checks.append("Upload directory: %s" % ("OK" if upload_dir and os.path.isdir(upload_dir) else "MISSING"))
        checks.append("cloudflared: %s" % (cloudflared or "not installed"))
        checks.append("Advanced tables: OK")
        bot.reply_to(message, panel(owner_id, "System diagnostics", "\n".join(checks)))

    @bot.message_handler(commands=["diskx"])
    def diskx_cmd(message):
        if not owner(message):
            return
        path = upload_dir or os.getcwd()
        try:
            usage = psutil.disk_usage(path)
            total = usage.total / 1073741824
            used = usage.used / 1073741824
            free = usage.free / 1073741824
            body = "Path: %s\nTotal: %.2f GB\nUsed: %.2f GB (%.1f%%)\nFree: %.2f GB" % (
                path, total, used, usage.percent, free)
        except Exception as exc:
            body = "Disk information unavailable: %s" % str(exc)[:180]
        bot.reply_to(message, panel(owner_id, "Disk usage", body))

    @bot.message_handler(commands=["revenuex"])
    def revenuex_cmd(message):
        if not owner(message):
            return
        with db_lock, connect() as db:
            approved = db.execute("SELECT COUNT(*),COALESCE(SUM(amount),0) FROM payment_requests WHERE status='approved'").fetchone()
            pending = db.execute("SELECT COUNT(*),COALESCE(SUM(amount),0) FROM payment_requests WHERE status='pending'").fetchone()
            wallet_in = db.execute("SELECT COALESCE(SUM(amount),0) FROM wallet_ledger WHERE amount>0").fetchone()[0]
            wallet_out = db.execute("SELECT COALESCE(SUM(ABS(amount)),0) FROM wallet_ledger WHERE amount<0").fetchone()[0]
            referrals = db.execute("SELECT COUNT(*) FROM referrals").fetchone()[0]
            coupon_uses = db.execute("SELECT COUNT(*) FROM coupon_uses").fetchone()[0]
        body = ("Approved payments: %s (%.2f)\nPending payments: %s (%.2f)\n"
                "Wallet credits: %.2f\nWallet debits: %.2f\nReferrals: %s\nCoupon redemptions: %s" %
                (approved[0], approved[1], pending[0], pending[1], wallet_in, wallet_out, referrals, coupon_uses))
        bot.reply_to(message, panel(owner_id, "Revenue and growth", body))

    @bot.message_handler(commands=["expiringx"])
    def expiringx_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        days = int(p[1]) if len(p) == 2 and p[1].isdigit() else 7
        if len(p) > 2 or not 1 <= days <= 90:
            bot.reply_to(message, "Use: /expiringx [days 1-90]")
            return
        now_dt = datetime.now()
        until = (now_dt + timedelta(days=days)).isoformat()
        with db_lock, connect() as db:
            rows = db.execute("SELECT user_id,plan,expires_at FROM host_plan_assignments WHERE expires_at IS NOT NULL AND expires_at>? AND expires_at<=? ORDER BY expires_at LIMIT 40",
                              (now_dt.isoformat(), until)).fetchall()
        body = "\n".join("%s · %s · %s" % (r[0], r[1], r[2][:16]) for r in rows) or "No plans expiring in this period."
        bot.reply_to(message, panel(owner_id, "Upcoming expiries (%s days)" % days, body))

    @bot.message_handler(commands=["exportx"])
    def exportx_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        if len(p) != 2 or p[1] not in ("users", "projects", "payments", "audit"):
            bot.reply_to(message, "Use: /exportx users|projects|payments|audit")
            return
        queries = {
            "users": ("SELECT user_id,join_date,last_seen FROM active_users ORDER BY user_id", ["user_id","join_date","last_seen"]),
            "projects": ("SELECT user_id,project_name,main_file,file_type FROM user_files ORDER BY user_id,project_name", ["user_id","project_name","main_file","file_type"]),
            "payments": ("SELECT id,user_id,days,amount,method,reference,status,created_at,reviewed_at,reviewed_by,reason FROM payment_requests ORDER BY id", ["id","user_id","days","amount","method","reference","status","created_at","reviewed_at","reviewed_by","reason"]),
            "audit": ("SELECT id,actor,action,detail,created_at FROM audit ORDER BY id", ["id","actor","action","detail","created_at"]),
        }
        query, headers = queries[p[1]]
        with db_lock, connect() as db:
            rows = db.execute(query).fetchall()
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)
        payload = io.BytesIO(stream.getvalue().encode("utf-8-sig"))
        payload.name = "aadixhost-%s.csv" % p[1]
        bot.send_document(message.chat.id, payload, caption="AadiXHost %s export (%s rows)" % (p[1], len(rows)))
        audit(owner_id, "data_exported", "%s:%s" % (p[1], len(rows)))

    @bot.message_handler(commands=["janitorx"])
    def janitorx_cmd(message):
        if not owner(message):
            return
        p = (message.text or "").split()
        with db_lock, connect() as db:
            old_audit = db.execute("SELECT COUNT(*) FROM audit WHERE created_at<?",
                                   ((datetime.now()-timedelta(days=90)).isoformat(),)).fetchone()[0]
            expired_coupons = db.execute("SELECT COUNT(*) FROM coupons WHERE expires_at IS NOT NULL AND expires_at<?",
                                         (datetime.now().isoformat(),)).fetchone()[0]
            closed_tickets = db.execute("SELECT COUNT(*) FROM tickets WHERE status='closed' AND updated_at<?",
                                        ((datetime.now()-timedelta(days=90)).isoformat(),)).fetchone()[0]
            if len(p) == 2 and p[1].lower() == "run":
                db.execute("DELETE FROM audit WHERE created_at<?", ((datetime.now()-timedelta(days=90)).isoformat(),))
                db.execute("DELETE FROM coupons WHERE expires_at IS NOT NULL AND expires_at<?",
                           (datetime.now().isoformat(),))
                db.execute("DELETE FROM tickets WHERE status='closed' AND updated_at<?",
                           ((datetime.now()-timedelta(days=90)).isoformat(),))
        body = "Old audit entries: %s\nExpired coupons: %s\nOld closed tickets: %s" % (old_audit, expired_coupons, closed_tickets)
        if len(p) == 2 and p[1].lower() == "run":
            audit(owner_id, "janitor_run", body)
            bot.reply_to(message, "Cleanup completed.\n" + body)
        else:
            bot.reply_to(message, panel(owner_id, "Janitor dry run", body) + "\nRun cleanup: /janitorx run")


    # Owner dashboard actions. They call the same persistent stores and helper
    # functions as the command handlers, with owner checks on every callback.
    def _dash_owner(call):
        if not call.from_user or call.from_user.id != owner_id:
            bot.answer_callback_query(call.id, "Owner access required.", show_alert=True)
            return False
        return True

    def _dash_render(call, body, markup=None):
        bot.answer_callback_query(call.id)
        try:
            bot.edit_message_text(body, call.message.chat.id, call.message.message_id,
                                  reply_markup=markup, disable_web_page_preview=True)
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                logger.exception("Advanced dashboard render failed")
                bot.send_message(call.message.chat.id, body, reply_markup=markup,
                                 disable_web_page_preview=True)

    def dashboard_analytics(call):
        if not _dash_owner(call): return
        days=30; since=(datetime.now()-timedelta(days=days)).isoformat()
        with db_lock, connect() as db:
            users=db.execute("SELECT COUNT(*) FROM active_users").fetchone()[0]
            new_users=db.execute("SELECT COUNT(*) FROM active_users WHERE join_date>=?",(since,)).fetchone()[0]
            projects=db.execute("SELECT COUNT(*) FROM user_files").fetchone()[0]
            pending=db.execute("SELECT COUNT(*) FROM pending_scripts").fetchone()[0]+db.execute("SELECT COUNT(*) FROM pending_zips").fetchone()[0]
            subs=db.execute("SELECT COUNT(*) FROM subscriptions WHERE expiry>?",(datetime.now().isoformat(),)).fetchone()[0]
            payments=db.execute("SELECT COUNT(*) FROM payment_requests WHERE status='pending'").fetchone()[0]
            tickets=db.execute("SELECT COUNT(*) FROM tickets WHERE status='open'").fetchone()[0]
            plans=db.execute("SELECT plan,COUNT(*) FROM host_plan_assignments GROUP BY plan").fetchall()
        running=sum(1 for info in bot_scripts.values() if info.get("process") and info["process"].poll() is None)
        body=("📊 ADMIN ANALYTICS · LAST 30 DAYS\\n\\nUsers: %s\\nNew users: %s\\nProjects: %s\\nPending uploads: %s\\nActive subscriptions: %s\\nRunning projects: %s\\nPending payments: %s\\nOpen tickets: %s\\nPlan distribution: %s"%
              (users,new_users,projects,pending,subs,running,payments,tickets,", ".join("%s:%s"%(r[0],r[1]) for r in plans) or "none"))
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🔄 Refresh",callback_data="dash_analyticsx"),types.InlineKeyboardButton("🏠 Home",callback_data="dash_home"))
        _dash_render(call,body,markup)

    def dashboard_monitor(call):
        if not _dash_owner(call): return
        vm=psutil.virtual_memory(); disk=psutil.disk_usage(upload_dir or os.getcwd())
        cpu=psutil.cpu_percent(interval=0.2)
        running=sum(1 for info in bot_scripts.values() if info.get("process") and info["process"].poll() is None)
        body=("🖥 HOST RESOURCE MONITOR\\n\\nCPU: %.1f%%\\nRAM: %.1f%% (%s / %s MB)\\nDisk: %.1f%% · %.2f GB free\\nRunning projects: %s\\nThreads: %s\\nBot PID: %s"%
              (cpu,vm.percent,int(vm.used/1048576),int(vm.total/1048576),disk.percent,disk.free/1073741824,running,threading.active_count(),os.getpid()))
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🔄 Refresh",callback_data="dash_monitorx"),types.InlineKeyboardButton("🏠 Home",callback_data="dash_home"))
        _dash_render(call,body,markup)

    def dashboard_diagnostics(call):
        if not _dash_owner(call): return
        checks=[]
        try:
            with db_lock, connect() as db:
                integrity=db.execute("PRAGMA quick_check").fetchone()[0]
                tables=db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
                users=db.execute("SELECT COUNT(*) FROM active_users").fetchone()[0]
                projects=db.execute("SELECT COUNT(*) FROM user_files").fetchone()[0]
                required=("user_access_approvals","project_access_approvals","wallets","wallet_ledger","payment_requests","host_feature_flags","host_plan_assignments")
                present={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            checks.extend(["Database integrity: %s"%integrity,"Tables: %s"%tables,"Users: %s"%users,"Projects: %s"%projects])
            checks.extend(["Table %s: %s"%(name,"OK" if name in present else "MISSING") for name in required])
        except Exception as exc: checks.append("Database ERROR: %s"%str(exc)[:180])
        checks.append("Upload directory: %s"%("OK" if upload_dir and os.path.isdir(upload_dir) else "MISSING"))
        checks.append("cloudflared: %s"%(cloudflared or "not installed"))
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🔄 Recheck",callback_data="dash_diagnostics"),types.InlineKeyboardButton("🏠 Home",callback_data="dash_home"))
        _dash_render(call,"🩺 SYSTEM DIAGNOSTICS\\n\\n"+"\\n".join(checks),markup)

    def dashboard_disk(call):
        if not _dash_owner(call): return
        usage=psutil.disk_usage(upload_dir or os.getcwd())
        _dash_render(call,"💽 STORAGE\\n\\nPath: %s\\nTotal: %.2f GB\\nUsed: %.2f GB (%.1f%%)\\nFree: %.2f GB"%(upload_dir or os.getcwd(),usage.total/1073741824,usage.used/1073741824,usage.percent,usage.free/1073741824),
                     types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🏠 Home",callback_data="dash_home")))

    def dashboard_revenue(call):
        if not _dash_owner(call): return
        with db_lock, connect() as db:
            approved=db.execute("SELECT COUNT(*),COALESCE(SUM(amount),0) FROM payment_requests WHERE status='approved'").fetchone()
            pending=db.execute("SELECT COUNT(*),COALESCE(SUM(amount),0) FROM payment_requests WHERE status='pending'").fetchone()
            wallet_in=db.execute("SELECT COALESCE(SUM(amount),0) FROM wallet_ledger WHERE amount>0").fetchone()[0]
            wallet_out=db.execute("SELECT COALESCE(SUM(-amount),0) FROM wallet_ledger WHERE amount<0").fetchone()[0]
            referrals=db.execute("SELECT COUNT(*) FROM referrals").fetchone()[0]
            coupon_uses=db.execute("SELECT COUNT(*) FROM coupon_uses").fetchone()[0]
        body=("💰 REVENUE & WALLET SUMMARY\\n\\nApproved payments: %s · %.2f\\nPending payments: %s · %.2f\\nWallet credits: %.2f\\nWallet debits: %.2f\\nReferrals: %s\\nCoupon redemptions: %s"%
              (approved[0],approved[1],pending[0],pending[1],wallet_in,wallet_out,referrals,coupon_uses))
        _dash_render(call,body,types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🏠 Home",callback_data="dash_home")))

    def dashboard_features(call):
        if not _dash_owner(call): return
        with db_lock, connect() as db:
            rows=db.execute("SELECT key,enabled FROM host_feature_flags ORDER BY key").fetchall()
        markup=types.InlineKeyboardMarkup(row_width=1)
        for key,enabled in rows:
            markup.add(types.InlineKeyboardButton("%s %s"%( "🟢" if enabled else "🔴",key.replace("_"," ").title()),callback_data="adv_flag_"+key))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_render(call,"🧩 FEATURE FLAGS\\nTap a feature to switch it on/off. Turning a feature off blocks its related command where the feature gate is implemented.",markup)

    def dashboard_feature_toggle(call):
        if not _dash_owner(call): return
        key=call.data[len("adv_flag_"):]
        if key not in FLAG_DEFAULTS: bot.answer_callback_query(call.id,"Unknown feature.",show_alert=True); return
        with db_lock, connect() as db:
            row=db.execute("SELECT enabled FROM host_feature_flags WHERE key=?",(key,)).fetchone()
            if not row: bot.answer_callback_query(call.id,"Feature flag not found.",show_alert=True); return
            value=0 if row[0] else 1
            db.execute("UPDATE host_feature_flags SET enabled=?,updated_by=?,updated_at=? WHERE key=?",(value,owner_id,datetime.now().isoformat(),key))
        audit(owner_id,"feature_flag_changed","%s=%s"%(key,value))
        bot.answer_callback_query(call.id,"Enabled" if value else "Disabled")
        dashboard_features(call)

    def dashboard_themes(call):
        if not _dash_owner(call): return
        with db_lock, connect() as db:
            row=db.execute("SELECT value FROM host_settings WHERE key='global_theme'").fetchone()
        current=row[0] if row else "midnight"
        markup=types.InlineKeyboardMarkup(row_width=2)
        for name,info in THEMES.items():
            markup.add(types.InlineKeyboardButton("%s %s%s"%(info["icon"],name.title()," ✓" if name==current else ""),callback_data="adv_theme_"+name))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_render(call,"🎨 GLOBAL DASHBOARD THEME\\nCurrent theme: %s\\nThis changes the global theme used by add-on panels; user preferences can still override personal add-on responses."%current.title(),markup)

    def dashboard_theme_set(call):
        if not _dash_owner(call): return
        name=call.data[len("adv_theme_"):]
        if name not in THEMES: bot.answer_callback_query(call.id,"Unknown theme.",show_alert=True); return
        with db_lock, connect() as db:
            db.execute("INSERT OR REPLACE INTO host_settings(key,value,updated_by,updated_at) VALUES('global_theme',?,?,?)",(name,owner_id,datetime.now().isoformat()))
        audit(owner_id,"global_theme_changed",name)
        bot.answer_callback_query(call.id,"Global theme set to "+name.title())
        dashboard_themes(call)

    def dashboard_plans(call):
        if not _dash_owner(call): return
        with db_lock, connect() as db:
            rows=db.execute("SELECT plan,COUNT(*) FROM host_plan_assignments GROUP BY plan").fetchall()
        counts={r[0]:r[1] for r in rows}
        lines=["💎 PLAN CATALOGUE"]
        for name,meta in PLAN_CATALOG.items():
            lines.append("%s · %s days · %s tunnel(s) · assigned %s"%(meta["label"],meta["days"] if meta["days"] is not None else "lifetime",meta["tunnels"],counts.get(name,0)))
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("➕ Assign / Change User Plan",callback_data="adv_plan_assign"),
                                                types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_render(call,"\\n".join(lines),markup)

    def dashboard_plan_assign(call):
        if not _dash_owner(call): return
        bot.answer_callback_query(call.id)
        prompt=bot.send_message(call.message.chat.id,"Send: USER_ID PLAN [DAYS]\\nPlans: free, starter, basic, pro, enterprise, lifetime\\nExample: 123456789 pro 30\\n/cancel to abort.")
        def receive(message):
            raw=(message.text or "").strip()
            if raw.lower()=="/cancel": bot.reply_to(message,"Plan change cancelled."); return
            p=raw.split()
            if len(p) not in (2,3) or not p[0].isdigit() or p[1].lower() not in PLAN_CATALOG:
                bot.reply_to(message,"Invalid format. Send USER_ID PLAN [DAYS]."); return
            uid=int(p[0]); plan=p[1].lower()
            try:
                if plan=="free":
                    with db_lock, connect() as db:
                        db.execute("DELETE FROM host_plan_assignments WHERE user_id=?",(uid,))
                        db.execute("DELETE FROM subscriptions WHERE user_id=?",(uid,))
                    if subscription_cache is not None: subscription_cache.pop(uid,None)
                    detail="Free plan"
                else:
                    days=int(p[2]) if len(p)==3 else PLAN_CATALOG[plan]["days"]
                    expiry=None if plan=="lifetime" else datetime.now()+timedelta(days=days)
                    if plan!="lifetime" and not 1<=days<=3650: raise ValueError()
                    expires=expiry.isoformat(timespec="seconds") if expiry else None
                    with db_lock, connect() as db:
                        db.execute("INSERT OR REPLACE INTO host_plan_assignments(user_id,plan,expires_at,assigned_by,assigned_at) VALUES(?,?,?,?,?)",(uid,plan,expires,owner_id,datetime.now().isoformat()))
                        legacy=datetime.max if expiry is None else expiry
                        db.execute("INSERT OR REPLACE INTO subscriptions(user_id,expiry) VALUES(?,?)",(uid,legacy.isoformat()))
                    if subscription_cache is not None: subscription_cache[uid]={"expiry":legacy}
                    detail=plan.title()+" · "+("Lifetime" if expiry is None else expires[:10])
                audit(owner_id,"plan_assigned","user=%s; %s"%(uid,detail))
                bot.reply_to(message,"✅ %s assigned to user %s."%(detail,uid))
            except Exception:
                bot.reply_to(message,"Invalid plan duration. Use 1–3650 days for timed plans.")
        bot.register_next_step_handler(prompt,receive)

    def dashboard_tunnels(call):
        if not _dash_owner(call): return
        with db_lock, connect() as db:
            rows=db.execute("SELECT id,user_id,project_name,port,url,status,created_at FROM host_tunnels ORDER BY id DESC LIMIT 20").fetchall()
        markup=types.InlineKeyboardMarkup()
        for row in rows:
            if row[5] in ("running","active"):
                markup.add(types.InlineKeyboardButton("⏹ Stop %s/%s"%(row[1],row[2])[:55],callback_data="adv_tunnel_stop_%s"%row[0]))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        body="🌐 CLOUDFLARE QUICK TUNNELS\\n\\n"+("\\n\\n".join("#%s · user %s · %s:%s · %s\\n%s"%(r[0],r[1],r[2],r[3],r[5],r[4] or "No URL") for r in rows) or "No tunnel records.")
        _dash_render(call,body,markup)

    def dashboard_tunnel_stop(call):
        if not _dash_owner(call): return
        raw=call.data[len("adv_tunnel_stop_"):]
        if not raw.isdigit(): bot.answer_callback_query(call.id,"Invalid tunnel ID.",show_alert=True); return
        tunnel_id=int(raw)
        with db_lock, connect() as db:
            row=db.execute("SELECT user_id,project_name FROM host_tunnels WHERE id=?",(tunnel_id,)).fetchone()
        if not row: bot.answer_callback_query(call.id,"Tunnel not found.",show_alert=True); return
        key="%s_%s"%(row[0],row[1])
        stopped=stop_tunnel_record(key)
        bot.answer_callback_query(call.id,"Tunnel stopped." if stopped else "Tunnel process is not tracked in memory; database record was not changed.",show_alert=True)
        dashboard_tunnels(call)

    def dashboard_templates(call):
        if not _dash_owner(call): return
        with db_lock, connect() as db: rows=db.execute("SELECT key,body FROM host_templates ORDER BY key").fetchall()
        markup=types.InlineKeyboardMarkup()
        for row in rows:
            markup.add(types.InlineKeyboardButton("✏️ Edit "+row[0],callback_data="adv_template_"+row[0]))
        markup.add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        body="📝 MESSAGE TEMPLATES\\n\\n"+("\\n\\n".join("%s: %s"%(r[0],r[1][:180]) for r in rows) or "No custom templates stored; built-in defaults are active.")
        _dash_render(call,body,markup)

    def dashboard_template_edit(call):
        if not _dash_owner(call): return
        key=call.data[len("adv_template_"):]
        if key not in TEMPLATE_DEFAULTS: bot.answer_callback_query(call.id,"Unknown template.",show_alert=True); return
        bot.answer_callback_query(call.id)
        prompt=bot.send_message(call.message.chat.id,"Send the new text for template '%s' (max 700 chars). Keep placeholders such as {name}, {plan}, {expiry}, {project}, {reason}. /cancel to abort."%key)
        def receive(message):
            body=(message.text or "").strip()
            if body.lower()=="/cancel": bot.reply_to(message,"Template edit cancelled."); return
            if not body or len(body)>700: bot.reply_to(message,"Template must be 1–700 characters."); return
            with db_lock, connect() as db:
                db.execute("INSERT OR REPLACE INTO host_templates(key,body,updated_by,updated_at) VALUES(?,?,?,?)",(key,body,owner_id,datetime.now().isoformat()))
            audit(owner_id,"template_updated",key); bot.reply_to(message,"✅ Template updated.")
        bot.register_next_step_handler(prompt,receive)

    def dashboard_janitor(call):
        if not _dash_owner(call): return
        cutoff=(datetime.now()-timedelta(days=90)).isoformat()
        with db_lock, connect() as db:
            old_audit=db.execute("SELECT COUNT(*) FROM audit WHERE created_at<?",(cutoff,)).fetchone()[0]
            expired=db.execute("SELECT COUNT(*) FROM coupons WHERE expires_at IS NOT NULL AND expires_at<?",(datetime.now().isoformat(),)).fetchone()[0]
            closed=db.execute("SELECT COUNT(*) FROM tickets WHERE status='closed' AND updated_at<?",(cutoff,)).fetchone()[0]
        markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("⚠️ Confirm Cleanup",callback_data="adv_janitor_run"),
                                                types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home"))
        _dash_render(call,"🧹 DATABASE CLEANUP PREVIEW\\n\\nOld audit entries: %s\\nExpired coupons: %s\\nOld closed tickets: %s\\n\\nOnly these records older than 90 days / expired coupons will be removed. Review before confirming."%(old_audit,expired,closed),markup)

    def dashboard_janitor_run(call):
        if not _dash_owner(call): return
        cutoff=(datetime.now()-timedelta(days=90)).isoformat()
        with db_lock, connect() as db:
            a=db.execute("DELETE FROM audit WHERE created_at<?",(cutoff,)).rowcount
            c=db.execute("DELETE FROM coupons WHERE expires_at IS NOT NULL AND expires_at<?",(datetime.now().isoformat(),)).rowcount
            t=db.execute("DELETE FROM tickets WHERE status='closed' AND updated_at<?",(cutoff,)).rowcount
        audit(owner_id,"janitor_run","audit=%s; coupons=%s; tickets=%s"%(a,c,t))
        bot.answer_callback_query(call.id,"Cleanup completed.")
        _dash_render(call,"✅ CLEANUP COMPLETED\\n\\nAudit entries removed: %s\\nExpired coupons removed: %s\\nOld closed tickets removed: %s"%(a,c,t),
                     types.InlineKeyboardMarkup().add(types.InlineKeyboardButton("🏠 Dashboard Home",callback_data="dash_home")))

    def dashboard_advanced_routes():
        return {
            "dash_analyticsx":dashboard_analytics,"dash_monitorx":dashboard_monitor,
            "dash_diagnostics":dashboard_diagnostics,"dash_disk":dashboard_disk,
            "dash_revenue":dashboard_revenue,"dash_features":dashboard_features,
            "dash_theme":dashboard_themes,"dash_plans":dashboard_plans,
            "dash_tunnels":dashboard_tunnels,"dash_templates":dashboard_templates,
            "dash_janitor":dashboard_janitor
        }

    def dashboard_advanced_dispatch(call):
        data=call.data
        if data.startswith("adv_flag_"): return dashboard_feature_toggle(call)
        if data.startswith("adv_theme_"): return dashboard_theme_set(call)
        if data=="adv_plan_assign": return dashboard_plan_assign(call)
        if data.startswith("adv_tunnel_stop_"): return dashboard_tunnel_stop(call)
        if data.startswith("adv_template_"): return dashboard_template_edit(call)
        if data=="adv_janitor_run": return dashboard_janitor_run(call)
        return False

    def stop_all_tunnels():
        for key in list(tunnels):
            try:
                stop_tunnel_record(key)
            except Exception:
                logger.exception("Tunnel shutdown cleanup failed")

    atexit.register(stop_all_tunnels)
    try:
        previous_term = signal.getsignal(signal.SIGTERM)
        def _shutdown_tunnels_on_term(signum, frame):
            stop_all_tunnels()
            if callable(previous_term):
                previous_term(signum, frame)
            else:
                raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, _shutdown_tunnels_on_term)
    except (ValueError, OSError):
        # Signal handlers can only be installed from the main thread.
        pass
    logger.info("AadiXHost advanced tools registered: Cloudflare tunnels, plans, analytics, feature flags, themes, templates, monitor, exports, janitor")
    return {"active_plan": active_plan, "feature_enabled": flag_enabled, "stop_all_tunnels": stop_all_tunnels, "dashboard_routes": dashboard_advanced_routes(), "dashboard_dispatch": dashboard_advanced_dispatch}
