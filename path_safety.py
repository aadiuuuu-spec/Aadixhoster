"""Path validation for per-user uploaded project directories."""
import os


def safe_project_directory(base_dir, user_id, project_name=None):
    """Return a canonical directory path contained within the upload root."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        raise ValueError("Invalid user ID.")
    if uid <= 0:
        raise ValueError("Invalid user ID.")

    root = os.path.realpath(base_dir)
    user_dir = os.path.realpath(os.path.join(root, str(uid)))
    try:
        if os.path.commonpath((root, user_dir)) != root:
            raise ValueError("User directory escapes the upload root.")
    except ValueError as exc:
        raise ValueError("User directory escapes the upload root.") from exc

    if project_name is None:
        return user_dir

    name = str(project_name).strip()
    if (not name or name in {".", ".."} or "\x00" in name
            or "/" in name or "\\" in name or os.path.isabs(name)):
        raise ValueError("Invalid project name.")

    project_dir = os.path.realpath(os.path.join(user_dir, name))
    try:
        if os.path.commonpath((user_dir, project_dir)) != user_dir:
            raise ValueError("Project directory escapes the user's upload directory.")
    except ValueError as exc:
        raise ValueError("Project directory escapes the user's upload directory.") from exc
    return project_dir


def safe_relative_file(base_dir, file_name, allow_nested=False):
    """Resolve a user-supplied relative file path without allowing directory escape."""
    from pathlib import PurePosixPath, PureWindowsPath

    root = os.path.realpath(base_dir)
    raw = str(file_name or "").strip()
    windows = PureWindowsPath(raw)
    posix = PurePosixPath(raw)
    if (not raw or "\\x00" in raw or "\\\\" in raw
            or posix.is_absolute() or windows.is_absolute() or windows.drive):
        raise ValueError("Invalid file name.")
    parts = posix.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid file path.")
    if not allow_nested and len(parts) != 1:
        raise ValueError("Nested file paths are not allowed here.")

    target = os.path.realpath(os.path.join(root, *parts))
    try:
        if os.path.commonpath((root, target)) != root:
            raise ValueError("File path escapes the project directory.")
    except ValueError as exc:
        raise ValueError("File path escapes the project directory.") from exc
    return target


def safe_project_file(base_dir, user_id, project_name, file_name, allow_nested=False):
    """Return a file path contained within the user's validated project directory."""
    project_dir = safe_project_directory(base_dir, user_id, project_name)
    return safe_relative_file(project_dir, file_name, allow_nested=allow_nested)
