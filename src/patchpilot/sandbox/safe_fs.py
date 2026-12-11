"""Race-free reads and writes of workspace files.

`paths.resolve_inside` decides *which* file a model-supplied path means: it
follows symlinks and checks the result is inside the workspace. That check
alone is check-then-use: if a directory on the path were swapped for a symlink
between the check and the open, the open would follow it.

The functions here close that gap. They take the already-resolved path
(which, by construction, contains no symlinks) and open it one component at a
time from a directory file descriptor, with O_NOFOLLOW on every component.
If any component has become a symlink, the open fails instead of following
it. Only regular files are read or written; FIFOs, devices and sockets are
refused without being opened for blocking I/O.

Writes go to a new temporary file in the same directory and are renamed into
place, so a failed write never leaves a partial file and a write never goes
through an existing hard or symbolic link.

POSIX only (Linux, macOS): it relies on O_NOFOLLOW, O_DIRECTORY and dir_fd.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from patchpilot.sandbox.paths import PathViolation

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# O_NONBLOCK: opening a FIFO for reading must not block before we can fstat it.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_SYMLINK_ERRNOS = {errno.ELOOP, errno.ENOTDIR}


class NotRegularFileError(PathViolation):
    """The path exists but is not a regular file (directory, FIFO, device, socket, ...)."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"not a regular file ({kind})")
        self.kind = kind


class FileTooLargeError(ValueError):
    pass


@dataclass(frozen=True)
class FileData:
    data: bytes
    mode: int  # permission bits only (no setuid/setgid/sticky)


def file_kind(mode: int) -> str:
    for check, name in (
        (stat.S_ISREG, "regular file"), (stat.S_ISDIR, "directory"),
        (stat.S_ISLNK, "symlink"), (stat.S_ISFIFO, "fifo"), (stat.S_ISSOCK, "socket"),
        (stat.S_ISCHR, "character device"), (stat.S_ISBLK, "block device"),
    ):  # fmt: skip
        if check(mode):
            return name
    return "unknown"


def _parts(root: Path, target: Path) -> tuple[Path, tuple[str, ...]]:
    real_root = root.resolve(strict=True)
    if not target.is_absolute() or not target.is_relative_to(real_root):
        raise PathViolation("path is outside the repository")
    parts = target.relative_to(real_root).parts
    if not parts:
        raise NotRegularFileError("directory")
    return real_root, parts


@contextmanager
def _open_parent(real_root: Path, parts: tuple[str, ...], *, create: bool) -> Iterator[int]:
    """Yield a descriptor for the directory holding parts[-1], never following symlinks."""
    fd = os.open(real_root, _DIR_FLAGS)
    try:
        for name in parts[:-1]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(name, 0o755, dir_fd=fd)
            try:
                next_fd = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS:
                    raise PathViolation(
                        f"'{name}' is a symlink or not a directory; access refused"
                    ) from exc
                raise
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def read_regular_file(root: Path, target: Path, max_bytes: int) -> FileData:
    """Read a regular file at the resolved path `target` inside `root`.

    Raises FileNotFoundError, PathViolation (symlink found during the walk),
    NotRegularFileError or FileTooLargeError.
    """
    real_root, parts = _parts(root, target)
    with _open_parent(real_root, parts, create=False) as parent:
        try:
            fd = os.open(parts[-1], _READ_FLAGS, dir_fd=parent)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise NotRegularFileError("symlink") from exc
            raise
    # Check the type before wrapping the descriptor: fdopen refuses directories.
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFileError(file_kind(info.st_mode))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as handle:
        if info.st_size > max_bytes:
            raise FileTooLargeError(f"file is larger than {max_bytes} bytes")
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:  # grew after fstat
        raise FileTooLargeError(f"file is larger than {max_bytes} bytes")
    return FileData(data=data, mode=stat.S_IMODE(info.st_mode) & 0o777)


def write_regular_file(
    root: Path, target: Path, data: bytes, *, mode: int, create_new: bool
) -> None:
    """Atomically write `data` to the resolved path `target` inside `root`.

    create_new=True: the file must not exist; missing parent directories are
    created (without following symlinks). create_new=False: an existing
    regular file is replaced. Raises FileExistsError, FileNotFoundError,
    PathViolation or NotRegularFileError.
    """
    real_root, parts = _parts(root, target)
    name = parts[-1]
    with _open_parent(real_root, parts, create=create_new) as parent:
        try:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if not create_new:
                raise
        else:
            if create_new:
                raise FileExistsError(name)
            if not stat.S_ISREG(current.st_mode):
                raise NotRegularFileError(file_kind(current.st_mode))
        temp = f".patchpilot-edit-{secrets.token_hex(8)}"
        fd = os.open(temp, _TEMP_FLAGS, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                os.fchmod(handle.fileno(), mode & 0o777)
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=parent)
            raise
