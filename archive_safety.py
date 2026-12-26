"""Defensive ZIP extraction for user-uploaded project archives.

This validates archive metadata before writing and enforces limits while streaming
files to disk. It is defense-in-depth; it does not sandbox the code being hosted.
"""
import os
import stat
import zipfile
from pathlib import PurePosixPath, PureWindowsPath


MAX_FILES = 500
MAX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024
MAX_FILE_UNCOMPRESSED = 25 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
MAX_PATH_DEPTH = 12
CHUNK_SIZE = 1024 * 1024


def safe_extract_zip(archive, destination):
    """Extract a ZIP into destination or raise BadZipFile without path escapes."""
    root = os.path.realpath(destination)
    os.makedirs(root, exist_ok=True)
    infos = archive.infolist()
    if len(infos) > MAX_FILES:
        raise zipfile.BadZipFile("Archive contains too many entries.")

    seen = set()
    total_size = 0
    normalized = []

    for info in infos:
        name = info.filename
        if not name or "\x00" in name or "\\" in name:
            raise zipfile.BadZipFile("Archive contains an invalid path.")
        posix = PurePosixPath(name)
        windows = PureWindowsPath(name)
        if posix.is_absolute() or windows.is_absolute() or windows.drive:
            raise zipfile.BadZipFile("Archive contains an absolute path.")
        parts = posix.parts
        if not parts or any(part in ("", ".", "..") for part in parts):
            raise zipfile.BadZipFile("Archive contains a path traversal entry.")
        if len(parts) > MAX_PATH_DEPTH:
            raise zipfile.BadZipFile("Archive path is nested too deeply.")
        clean_name = "/".join(parts)
        if clean_name in seen:
            raise zipfile.BadZipFile("Archive contains duplicate paths.")
        seen.add(clean_name)

        mode = (info.external_attr >> 16) & 0xFFFF
        kind = stat.S_IFMT(mode)
        is_dir = info.is_dir()
        if stat.S_ISLNK(mode):
            raise zipfile.BadZipFile("Archive contains a symbolic link.")
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise zipfile.BadZipFile("Archive contains a special file.")
        if is_dir and kind == stat.S_IFREG:
            raise zipfile.BadZipFile("Archive has inconsistent directory metadata.")
        if not is_dir and kind == stat.S_IFDIR:
            raise zipfile.BadZipFile("Archive has inconsistent file metadata.")
        if not is_dir and info.file_size > MAX_FILE_UNCOMPRESSED:
            raise zipfile.BadZipFile("An archive file exceeds the size limit.")

        if not is_dir:
            total_size += info.file_size
            if total_size > MAX_TOTAL_UNCOMPRESSED:
                raise zipfile.BadZipFile("Archive expands beyond the total size limit.")
            if info.file_size and info.compress_size == 0:
                raise zipfile.BadZipFile("Archive has an invalid compression ratio.")
            if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise zipfile.BadZipFile("Archive compression ratio is too high.")
        normalized.append((info, parts, is_dir))

    written_total = 0
    for info, parts, is_dir in normalized:
        target = os.path.realpath(os.path.join(root, *parts))
        try:
            if os.path.commonpath((root, target)) != root:
                raise zipfile.BadZipFile("Archive path escapes the extraction directory.")
        except ValueError:
            raise zipfile.BadZipFile("Archive path escapes the extraction directory.")

        if is_dir:
            os.makedirs(target, exist_ok=True)
            continue

        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        if os.path.commonpath((root, os.path.realpath(parent))) != root:
            raise zipfile.BadZipFile("Archive path escapes the extraction directory.")
        try:
            with archive.open(info, "r") as source, open(target, "xb") as output:
                written = 0
                while True:
                    chunk = source.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    written_total += len(chunk)
                    if written > MAX_FILE_UNCOMPRESSED or written_total > MAX_TOTAL_UNCOMPRESSED:
                        raise zipfile.BadZipFile("Archive expands beyond the extraction limit.")
                    output.write(chunk)
                if written != info.file_size:
                    raise zipfile.BadZipFile("Archive entry size does not match its metadata.")
        except FileExistsError:
            raise zipfile.BadZipFile("Archive attempts to overwrite an existing path.")
        except Exception:
            if os.path.exists(target):
                try:
                    os.remove(target)
                except OSError:
                    pass
            raise

    return None


def flatten_single_root_directory(destination, excluded=("upload.zip",)):
    """Unwrap the common ZIP layout where every project file sits in one folder."""
    root = os.path.realpath(destination)
    entries = [name for name in os.listdir(root) if name not in set(excluded)]
    if len(entries) != 1:
        return False
    wrapper = os.path.join(root, entries[0])
    if not os.path.isdir(wrapper) or os.path.islink(wrapper):
        return False
    children = os.listdir(wrapper)
    for name in children:
        source = os.path.join(wrapper, name)
        target = os.path.join(root, name)
        if os.path.lexists(target):
            raise zipfile.BadZipFile("Archive root folder contains conflicting paths.")
        os.replace(source, target)
    os.rmdir(wrapper)
    return True
