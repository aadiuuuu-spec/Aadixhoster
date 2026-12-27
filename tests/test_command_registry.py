"""Static checks for Telegram slash-command registration and discoverability."""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "hostbotcode.py").read_text(encoding="utf-8")
SOURCES = ("hostbotcode.py", "hostpy_addons.py", "hostpy_advanced.py")


def _command_handlers():
    found = set()
    for filename in SOURCES:
        tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not (isinstance(decorator, ast.Call)
                        and isinstance(decorator.func, ast.Attribute)
                        and decorator.func.attr == "message_handler"):
                    continue
                for kw in decorator.keywords:
                    if kw.arg == "commands" and isinstance(kw.value, (ast.List, ast.Tuple)):
                        found.update(x.value for x in kw.value.elts
                                     if isinstance(x, ast.Constant) and isinstance(x.value, str))
    return found


def _menu_commands():
    tree = ast.parse((ROOT / "hostbotcode.py").read_text(encoding="utf-8"))
    setup = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "setup_command_menu")
    menus = {}
    for node in setup.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "user_commands", "admin_extra_commands", "owner_extra_commands"
                }:
                    menus[target.id] = [
                        item.args[0].value for item in node.value.elts
                        if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                        and item.func.attr == "BotCommand" and item.args
                        and isinstance(item.args[0], ast.Constant)
                    ]
    return menus


class CommandRegistryTests(unittest.TestCase):
    def test_every_registered_slash_command_is_discoverable(self):
        handlers = _command_handlers()
        menus = _menu_commands()
        exposed = set(menus.get("user_commands", [])) | set(menus.get("admin_extra_commands", [])) | set(menus.get("owner_extra_commands", []))
        assert handlers <= exposed, f"Commands missing from Telegram menu: {sorted(handlers - exposed)}"


    def test_admin_command_menu_refreshes_after_role_changes(self):
        assert "def setup_command_menu(chat_id=None):" in MAIN
        assert "target_admin_ids = [chat_id] if chat_id is not None else sorted(admin_ids)" in MAIN
        assert "bot.delete_my_commands(scope=scope)" in MAIN
        assert "setup_command_menu(chat_id=new_admin_id)" in MAIN
        assert "setup_command_menu(chat_id=admin_id_remove)" in MAIN


    def test_menu_scopes_stay_within_telegram_limit_and_have_no_duplicates(self):
        menus = _menu_commands()
        user = menus.get("user_commands", [])
        admin = user + menus.get("admin_extra_commands", [])
        owner = admin + menus.get("owner_extra_commands", [])
        for scope, commands in (("user", user), ("admin", admin), ("owner", owner)):
            assert len(commands) <= 100, f"{scope} command menu exceeds Telegram's 100-command limit"
            assert len(commands) == len(set(commands)), f"{scope} command menu contains duplicates"



    def test_start_welcome_uses_current_repo_banner_and_text_fallback(self):
        assert "raw.githubusercontent.com/aadiuuuu-spec/Aadixhoster/main/" in MAIN
        assert "bot.send_photo(chat_id, photo_file_id" in MAIN
        assert "bot.send_message(chat_id, welcome_msg" in MAIN
        assert "Pending owner review" in MAIN


    def test_start_referral_payload_is_processed_once(self):
        tree = ast.parse(MAIN)
        start = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "command_send_welcome")
        welcome = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_logic_send_welcome")
        assert "process_referral_start" not in ast.get_source_segment(MAIN, start)
        assert "process_referral_start" in ast.get_source_segment(MAIN, welcome)


    def test_reply_keyboard_labels_have_registered_actions(self):
        tree = ast.parse(MAIN)
        layouts = {}
        mapping = set()
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "COMMAND_BUTTONS_LAYOUT_USER_SPEC", "ADMIN_COMMAND_BUTTONS_LAYOUT_USER_SPEC"
                }:
                    layouts[target.id] = {
                        item.value for row in node.value.elts for item in row.elts
                        if isinstance(item, ast.Constant) and isinstance(item.value, str)
                    }
                elif isinstance(target, ast.Name) and target.id == "BUTTON_TEXT_TO_LOGIC":
                    mapping = {key.value for key in node.value.keys if isinstance(key, ast.Constant)}
        labels = set().union(*layouts.values())
        assert labels <= mapping, f"Reply buttons without handlers: {sorted(labels - mapping)}"
    
    def test_ui_messages_do_not_render_literal_newline_escape_sequences(self):
        for filename in SOURCES:
            source = (ROOT / filename).read_text(encoding="utf-8")
            assert r"\\n" not in source, f"{filename} contains a literal \\n sequence"

    def test_project_control_callbacks_use_compact_tokens(self):
        tree = ast.parse(MAIN)
        functions = {
            node.name: ast.get_source_segment(MAIN, node)
            for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        controls = functions["create_control_buttons"]
        self.assertIn("_project_callback_token", controls)
        for prefix in ("startp_", "stopp_", "restartp_", "deletep_", "logsp_", "changemainp_"):
            self.assertIn(prefix, controls)
        self.assertIn('hexdigest()[:20]', functions["_project_callback_token"])
        self.assertIn('data.startswith(\'restartp_\')', functions["handle_callbacks"])

    def test_project_lists_and_review_buttons_use_compact_tokens(self):
        tree = ast.parse(MAIN)
        functions = {
            node.name: ast.get_source_segment(MAIN, node)
            for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        for name in ("_logic_check_files", "check_files_callback",
                     "_show_user_files_admin", "_show_user_files_admin_inline"):
            self.assertIn("_project_callback_token", functions[name], name)
        for name in ("_finalize_upload", "_queue_zip_for_approval", "_show_pending_user_files"):
            self.assertIn("_pending_upload_callback_data", functions[name], name)
        self.assertIn("pending_project_callback_map[token]", functions["projectqueue_cmd"])
        for name in ("process_approve_file", "process_reject_file",
                     "process_approve_zip", "process_reject_zip"):
            self.assertIn("_resolve_pending_upload_callback", functions[name], name)



    def test_dashboard_dispatch_reports_unavailable_callbacks(self):
        assert 'handled is False' in MAIN
        assert 'This dashboard action is unavailable.' in MAIN
        assert 'ADDON_HANDLERS.get("dashboard_dispatch"' in MAIN
        assert 'ADVANCED_HANDLERS.get("dashboard_dispatch"' in MAIN

    def test_callback_errors_have_safe_reference_ids_for_log_correlation(self):
        assert 'error_ref = hashlib.sha256(' in MAIN
        assert 'Callback failed ref=%s user=%s data=%r error_type=%s' in MAIN
        assert 'Reference: %s. Please retry' in MAIN


    def test_more_features_is_visible_to_users_and_admins(self):
        tree = ast.parse(MAIN)
        layouts = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in {
                        "COMMAND_BUTTONS_LAYOUT_USER_SPEC", "ADMIN_COMMAND_BUTTONS_LAYOUT_USER_SPEC"
                    }:
                        layouts[target.id] = {
                            item.value for row in node.value.elts for item in row.elts
                            if isinstance(item, ast.Constant) and isinstance(item.value, str)
                        }
        assert "🧩 More Features" in layouts["COMMAND_BUTTONS_LAYOUT_USER_SPEC"]
        assert "🧩 More Features" in layouts["ADMIN_COMMAND_BUTTONS_LAYOUT_USER_SPEC"]
        assert '"🧩 More Features": _logic_more_features' in MAIN

    def test_more_features_guide_only_lists_registered_user_commands(self):
        commands = _command_handlers()
        tree = ast.parse(MAIN)
        guide = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name == "_logic_more_features")
        source = ast.get_source_segment(MAIN, guide)
        for command in ("myinfo", "plan_status", "wallet", "wallethistory",
                        "payrequest", "paymentstatus", "redeem", "referral",
                        "uploadfile", "checkfiles", "manualinstall", "scanproject",
                        "tunnel_start", "tunnels", "tunnel_stop", "theme", "ticket"):
            assert command in commands, f"/{command} is shown but has no registered handler"
            assert "/" + command in source, f"/{command} missing from More Features guide"
