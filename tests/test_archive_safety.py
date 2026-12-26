import io
import os
import tempfile
import unittest
import warnings
import zipfile

from archive_safety import safe_extract_zip


class SafeZipExtractionTests(unittest.TestCase):
    def _archive(self, entries):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in entries:
                archive.writestr(name, content)
        stream.seek(0)
        return stream

    def test_extracts_normal_nested_project(self):
        stream = self._archive([("project/main.py", "print('ok')"), ("project/requirements.txt", "")])
        with tempfile.TemporaryDirectory() as root:
            with zipfile.ZipFile(stream) as archive:
                safe_extract_zip(archive, root)
            self.assertTrue(os.path.isfile(os.path.join(root, "project", "main.py")))

    def test_rejects_parent_traversal(self):
        stream = self._archive([("../outside.txt", "bad")])
        with tempfile.TemporaryDirectory() as root:
            with zipfile.ZipFile(stream) as archive:
                with self.assertRaises(zipfile.BadZipFile):
                    safe_extract_zip(archive, root)
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(root), "outside.txt")))

    def test_rejects_absolute_and_windows_paths(self):
        for name in ("/tmp/outside.txt", "C:\\outside.txt"):
            stream = self._archive([(name, "bad")])
            with tempfile.TemporaryDirectory() as root:
                with zipfile.ZipFile(stream) as archive:
                    with self.assertRaises(zipfile.BadZipFile):
                        safe_extract_zip(archive, root)

    def test_rejects_duplicate_entries(self):
        stream = self._archive([("same.txt", "one"), ("same.txt", "two")])
        with tempfile.TemporaryDirectory() as root:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                with zipfile.ZipFile(stream) as archive:
                    with self.assertRaises(zipfile.BadZipFile):
                        safe_extract_zip(archive, root)

    def test_flattens_a_single_wrapping_project_folder(self):
        from archive_safety import flatten_single_root_directory
        stream = self._archive([("my-project/main.py", "print('ok')")])
        with tempfile.TemporaryDirectory() as root:
            with zipfile.ZipFile(stream) as archive:
                safe_extract_zip(archive, root)
            self.assertTrue(flatten_single_root_directory(root))
            self.assertTrue(os.path.isfile(os.path.join(root, "main.py")))
            self.assertFalse(os.path.exists(os.path.join(root, "my-project")))

    def test_rejects_symbolic_links(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = (0o120777 << 16)
            archive.writestr(info, "target.txt")
        stream.seek(0)
        with tempfile.TemporaryDirectory() as root:
            with zipfile.ZipFile(stream) as archive:
                with self.assertRaises(zipfile.BadZipFile):
                    safe_extract_zip(archive, root)

    def test_rejects_too_many_files(self):
        from archive_safety import MAX_FILES
        stream = self._archive([("f%d.txt" % i, "") for i in range(MAX_FILES + 1)])
        with tempfile.TemporaryDirectory() as root:
            with zipfile.ZipFile(stream) as archive:
                with self.assertRaises(zipfile.BadZipFile):
                    safe_extract_zip(archive, root)


if __name__ == "__main__":
    unittest.main()
