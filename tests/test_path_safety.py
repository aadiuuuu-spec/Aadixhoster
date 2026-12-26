import os
import tempfile
import unittest

from path_safety import safe_project_directory, safe_project_file


class ProjectPathSafetyTests(unittest.TestCase):
    def test_returns_user_and_project_directories_under_root(self):
        with tempfile.TemporaryDirectory() as root:
            user = safe_project_directory(root, 12345)
            project = safe_project_directory(root, 12345, "my-project")
            self.assertEqual(user, os.path.join(root, "12345"))
            self.assertEqual(project, os.path.join(root, "12345", "my-project"))

    def test_rejects_path_traversal_and_absolute_names(self):
        for name in ("..", "../escape", "nested/name", "nested\\name", "/tmp/escape", ""):
            with tempfile.TemporaryDirectory() as root:
                with self.assertRaises(ValueError):
                    safe_project_directory(root, 12345, name)

    def test_rejects_non_positive_or_invalid_user_ids(self):
        with tempfile.TemporaryDirectory() as root:
            for uid in (0, -1, "not-a-number"):
                with self.assertRaises(ValueError):
                    safe_project_directory(root, uid)

    def test_rejects_preexisting_symlink_escape(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            os.symlink(outside, os.path.join(root, "12345"))
            with self.assertRaises(ValueError):
                safe_project_directory(root, 12345, "project")


    def test_rejects_file_path_traversal_and_absolute_paths(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                safe_project_file(root, 12345, "project", "../outside.py", allow_nested=True)
            with self.assertRaises(ValueError):
                safe_project_file(root, 12345, "project", "/tmp/outside.py", allow_nested=True)
            with self.assertRaises(ValueError):
                safe_project_file(root, 12345, "project", "nested/main.py", allow_nested=False)

    def test_rejects_existing_symlink_escape_for_project_file(self):
        with tempfile.TemporaryDirectory() as root:
            project = os.path.join(root, "12345", "project")
            outside = os.path.join(root, "outside.py")
            os.makedirs(project)
            with open(outside, "w", encoding="utf-8") as handle:
                handle.write("print('outside')")
            os.symlink(outside, os.path.join(project, "linked.py"))
            with self.assertRaises(ValueError):
                safe_project_file(root, 12345, "project", "linked.py")


if __name__ == "__main__":
    unittest.main()
