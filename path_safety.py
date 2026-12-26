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
