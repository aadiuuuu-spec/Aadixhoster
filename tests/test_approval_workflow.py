import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "hostbotcode.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_node(name):
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError("Missing function: " + name)


def calls_named(node, name):
    return [
        child for child in ast.walk(node)
        if isinstance(child, ast.Call)
        and isinstance(child.func, ast.Name)
        and child.func.id == name
    ]


class TwoStageApprovalTests(unittest.TestCase):
    def test_persistent_tables_default_to_pending(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS user_access_approvals", SOURCE)
        self.assertIn("CREATE TABLE IF NOT EXISTS project_access_approvals", SOURCE)
        self.assertIn("DEFAULT 'pending'", SOURCE)
        self.assertIn("SELECT user_id,'pending',?", SOURCE)
        self.assertIn("SELECT user_id,project_name,'pending',?", SOURCE)

    def test_new_accounts_are_pending(self):
        node = function_node("add_active_user")
        self.assertIn("INSERT OR IGNORE INTO user_access_approvals", ast.get_source_segment(SOURCE, node))

    def test_uploads_revoke_previous_project_approval(self):
        self.assertIn("New upload awaiting owner review", SOURCE)
        self.assertIn("New ZIP upload awaiting owner review", SOURCE)
        self.assertIn("Project requires owner review", SOURCE)

    def test_execution_gate_checks_both_levels(self):
        node = function_node("execution_approval_error")
        text = ast.get_source_segment(SOURCE, node)
        self.assertIn("get_user_access_status", text)
        self.assertIn("get_project_access_status", text)
        for name in ("run_script", "run_js_script", "start_bot_callback", "restart_bot_callback"):
            self.assertTrue(calls_named(function_node(name), "execution_approval_error"), name)

    def test_process_launchers_check_before_spawning(self):
        for name in ("run_script", "run_js_script"):
            node = function_node(name)
            gate = calls_named(node, "execution_approval_error")
            spawns = [
                child for child in ast.walk(node)
                if isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "Popen"
            ]
            self.assertTrue(gate, name + " missing approval gate")
            self.assertTrue(spawns, name + " missing process spawn")
            self.assertLess(min(x.lineno for x in gate), min(x.lineno for x in spawns))

    def test_project_approval_requires_user_approval_first(self):
        for name in ("process_approve_file", "process_approve_zip"):
            text = ast.get_source_segment(SOURCE, function_node(name))
            self.assertIn('get_user_access_status(user_id) != "approved"', text, name)
            self.assertIn("set_project_access_status", text, name)

    def test_rejecting_a_user_resets_project_approvals(self):
        text = ast.get_source_segment(SOURCE, function_node("set_user_access_status"))
        self.assertIn('if status == "rejected"', text)
        self.assertIn("UPDATE project_access_approvals", text)

    def test_saved_projects_default_to_pending_and_can_be_reviewed(self):
        text = ast.get_source_segment(SOURCE, function_node("save_user_file"))
        self.assertIn("INSERT OR IGNORE INTO project_access_approvals", text)
        self.assertIn("VALUES(?,?,'pending'", text)
        self.assertIn("def process_project_access_callback", SOURCE)

    def test_owner_only_review_commands_and_callbacks_exist(self):
        for command in ("userqueue", "userapprove", "userreject", "useraccess", "projectqueue"):
            self.assertIn('commands=["' + command + '"]', SOURCE)
        self.assertIn("data.startswith('ua_'): owner_required_callback", SOURCE)
        self.assertIn("data.startswith('ur_'): owner_required_callback", SOURCE)
        self.assertIn("data.startswith('pa_'): owner_required_callback", SOURCE)
        self.assertIn("data.startswith('pr_'): owner_required_callback", SOURCE)

    def test_saved_project_queue_and_migration_are_present(self):
        self.assertIn("JOIN user_files f ON f.user_id=p.user_id AND f.project_name=p.project_name", SOURCE)
        self.assertIn("WHERE p.status='pending'", SOURCE)


if __name__ == "__main__":
    unittest.main()
