import ast
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAIN = (ROOT / "hostbotcode.py").read_text(encoding="utf-8")
ADDONS = (ROOT / "hostpy_addons.py").read_text(encoding="utf-8")
ADVANCED = (ROOT / "hostpy_advanced.py").read_text(encoding="utf-8")


class DashboardActionTests(unittest.TestCase):
    def test_all_runtime_modules_parse(self):
        for source in (MAIN, ADDONS, ADVANCED):
            ast.parse(source)

    def test_addon_modules_import_telegram_types_explicitly(self):
        for source in (ADDONS, ADVANCED):
            tree = ast.parse(source)
            imported = any(
                isinstance(node, ast.ImportFrom)
                and node.module == "telebot"
                and any(alias.name == "types" for alias in node.names)
                for node in tree.body
            )
            self.assertTrue(imported, "dashboard module must import telebot.types itself")

    def test_home_callback_uses_bot_instance_not_callback_bot(self):
        start = MAIN.index("def _dashboard_home_callback(call):")
        end = MAIN.index("\ndef _dashboard_user_queue", start)
        body = MAIN[start:end]
        self.assertIn("bot.edit_message_text", body)
        self.assertNotIn("call.bot", body)
        self.assertNotIn("c.bot", body)

    def test_wallet_home_buttons_have_owner_only_routes(self):
        self.assertIn('callback_data="dash_wallet_credit"', MAIN)
        self.assertIn('callback_data="dash_wallet_debit"', MAIN)
        self.assertIn("data == 'dash_wallet_credit': owner_required_callback", MAIN)
        self.assertIn("data == 'dash_wallet_debit': owner_required_callback", MAIN)
        self.assertIn("def _process_dashboard_wallet_adjustment", MAIN)
        self.assertIn("INSERT INTO wallet_ledger", MAIN)

    def test_dashboard_placeholders_replaced_with_real_dispatch(self):
        for route in ("dash_payments", "dash_audit", "dash_scheduler", "dash_webhooks",
                      "dash_coupons", "dash_tickets", "dash_github", "dash_export"):
            self.assertIn('"'+route+'":', ADDONS if route in {
                "dash_payments", "dash_audit", "dash_scheduler", "dash_webhooks",
                "dash_coupons", "dash_tickets", "dash_github", "dash_export"
            } else ADVANCED)
        for route in ("dash_analyticsx", "dash_monitorx", "dash_diagnostics", "dash_disk",
                      "dash_revenue", "dash_features", "dash_theme", "dash_plans",
                      "dash_tunnels", "dash_templates", "dash_janitor"):
            self.assertIn('"'+route+'":', ADVANCED)
        self.assertIn('elif data.startswith(\'addon_\'):', MAIN)
        self.assertIn('elif data.startswith(\'adv_\'):', MAIN)

    def test_mutating_addon_callbacks_are_owner_guarded(self):
        for name in ("dashboard_payment_decision", "dashboard_schedule_cancel",
                     "dashboard_schedule_add", "dashboard_webhook_delete",
                     "dashboard_webhook_add", "dashboard_coupon_delete",
                     "dashboard_coupon_add", "dashboard_ticket_action",
                     "dashboard_github_backup", "dashboard_export_file"):
            start = ADDONS.index("def "+name+"(call):")
            end = ADDONS.find("\n    def ", start+5)
            body = ADDONS[start:end if end >= 0 else len(ADDONS)]
            self.assertIn("_dash_owner(call)", body, name)

    def test_mutating_advanced_callbacks_are_owner_guarded(self):
        for name in ("dashboard_feature_toggle", "dashboard_theme_set",
                     "dashboard_plan_assign", "dashboard_tunnel_stop",
                     "dashboard_template_edit", "dashboard_janitor_run"):
            start = ADVANCED.index("def "+name+"(call):")
            end = ADVANCED.find("\n    def ", start+5)
            body = ADVANCED[start:end if end >= 0 else len(ADVANCED)]
            self.assertIn("_dash_owner(call)", body, name)

    def test_scheduler_insert_matches_actual_schema(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS schedules(", ADDONS)
        self.assertIn("INSERT INTO schedules(run_at,body,status,created_at)", ADDONS)
        self.assertNotIn("INSERT INTO schedules(run_at,body,status,created_by,created_at)", ADDONS)

    def test_project_review_callbacks_use_short_tokens(self):
        self.assertIn("pending_project_callback_map[token] = (int(uid), project_name)", MAIN)
        self.assertIn('callback_data="pa_%s" % token', MAIN)
        self.assertIn('callback_data="pr_%s" % token', MAIN)

    def test_owner_only_dashboard_sections_hidden_from_admins(self):
        self.assertIn('if section in {"advanced", "security"}:', MAIN)
        self.assertIn('"dash_wallet"', MAIN)
        self.assertIn('"dash_userqueue"', MAIN)

    def test_health_endpoints_are_available(self):
        self.assertIn("@app.route('/health/live')", MAIN)
        self.assertIn("@app.route('/health/ready')", MAIN)
        self.assertIn("def health_live():", MAIN)
        self.assertIn("def health_ready():", MAIN)

    def test_readiness_waits_for_startup_and_checks_database(self):
        self.assertIn("BOT_READY = False", MAIN)
        self.assertIn("if not BOT_READY:", MAIN)
        self.assertIn('connection.execute("SELECT 1").fetchone()', MAIN)
        self.assertIn("BOT_READY = True", MAIN)
        self.assertIn("global BOT_READY", MAIN)

    def test_railway_server_binds_only_injected_port(self):
        start = MAIN.index("def run_flask():")
        end = MAIN.index("\ndef keep_alive():", start)
        body = MAIN[start:end]
        self.assertIn('os.environ.get("PORT", "8080")', body)
        self.assertIn("app.run(host='0.0.0.0', port=port", body)
        self.assertNotIn("candidates =", body)
        self.assertNotIn("range(8081, 8096)", body)

    def test_database_startup_failures_are_not_swallowed(self):
        init_start = MAIN.index("def init_db():")
        load_start = MAIN.index("def load_data():")
        helper_start = MAIN.index("# --- Helper Functions ---", load_start)
        init_body = MAIN[init_start:load_start]
        load_body = MAIN[load_start:helper_start]
        self.assertIn("startup must stop", init_body)
        self.assertRegex(init_body, r"except Exception as e:[\s\S]*?raise")
        self.assertIn("startup must stop", load_body)
        self.assertRegex(load_body, r"except Exception as e:[\s\S]*?raise")


if __name__ == "__main__":
    unittest.main()
