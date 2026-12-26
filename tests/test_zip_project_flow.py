import ast
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "hostbotcode.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_node(name):
    return next(
        node for node in TREE.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


class ZipProjectFlowTests(unittest.TestCase):
    def test_zip_extraction_uses_safe_archive_and_project_path_helpers(self):
        node = function_node("process_zip_file")
        calls = {
            child.func.id for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        self.assertIn("safe_extract_zip", calls)
        self.assertIn("flatten_single_root_directory", calls)
        self.assertIn("get_user_folder", calls)

    def test_zip_dependencies_are_installed_by_project_runners(self):
        node = function_node("process_zip_file")
        calls = [child for child in ast.walk(node) if isinstance(child, ast.Call)]
        names = {
            child.id for child in ast.walk(node)
            if isinstance(child, ast.Name)
        }
        self.assertIn("run_script", names)
        self.assertIn("run_js_script", names)
        self.assertNotIn("_pip_install_requirements", names)
        self.assertFalse(any(
            isinstance(child.func, ast.Attribute)
            and isinstance(child.func.value, ast.Name)
            and child.func.value.id == "subprocess"
            and child.func.attr == "run"
            for child in calls
        ), "ZIP dependencies must not be installed in the temporary extraction folder")


    def test_zip_approval_uses_fixed_filename_and_validates_before_scanning(self):
        node = function_node("_queue_zip_for_approval")
        source = ast.get_source_segment(SOURCE, node)
        self.assertIn('os.path.join(temp_dir, "upload.zip")', source)
        self.assertNotIn("os.path.join(temp_dir, file_name_zip)", source)
        self.assertLess(source.index("safe_extract_zip"), source.index("scan_zip_security"))

    def test_zip_main_file_is_resolved_inside_project(self):
        node = function_node("process_zip_file")
        names = {
            child.func.id for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        self.assertIn("safe_relative_file", names)
        self.assertIn("get_user_file_path", names)


if __name__ == "__main__":
    unittest.main()
