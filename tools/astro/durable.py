"""Writes that survive a power cut: a file is either its old content or its new one, never empty or cut off.

write_text: a temp file in the same directory, flushed and fsynced, renamed over the target (os.replace),
then the directory fsynced so the rename itself is on disk. create: a new file that must not exist yet (a
backup), fsynced with its directory. append: lines added, flushed and fsynced (the directory too when the
file is new). A robot loses power without warning; without the fsyncs a file written a second before can
come back at 0 bytes, its backup too."""
import os
from pathlib import Path
import tempfile


def _sync_dir(directory):
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return                        # a directory that cannot be opened (some filesystems): the file is synced
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_text(path, text, mode=None):
    """Replace PATH's content with TEXT atomically and durably; PATH keeps its permissions (MODE: new ones)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o7777
        except FileNotFoundError:
            mode = 0o666 & ~_umask()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _sync_dir(path.parent)
    return path


def create(path, text):
    """Write TEXT to the new file PATH (FileExistsError when it exists), durably."""
    path = Path(path)
    with open(path, 'x') as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    _sync_dir(path.parent)
    return path


def append(path, text):
    """Add TEXT at the end of PATH (created when missing), durably."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, 'a') as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    if new:
        _sync_dir(path.parent)
    return path


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask
