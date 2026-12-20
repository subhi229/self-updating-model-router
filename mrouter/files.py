"""Safe changes to the files this skill keeps: whole files only, one writer at a time."""
from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def write_atomic(path: Path, text: str) -> None:
    """Replace `path` with `text` in one step: a temporary file beside it, then a rename. A reader never sees half
    a file, and a write that fails (a full disk, text that can't be encoded) leaves the old file as it was. A
    symlink keeps pointing at its target, which is the file replaced. The temporary file is a new one that only
    this user can read until it takes the old file's permissions (a new file gets the usual ones)."""
    path = Path(os.path.realpath(path))
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
        else:
            mask = os.umask(0)
            os.umask(mask)
            os.chmod(tmp, 0o666 & ~mask)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


@contextmanager
def locked(lock_file: Path) -> Iterator[None]:
    """Hold `lock_file` while reading, changing and saving a file, so commands run at the same time (several
    `mark`s after a batch of pings) take turns and none overwrites another's change. The lock ends with the
    process, however it ends. Where there is no `fcntl` (Windows) nothing is locked."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    lock_file = Path(lock_file)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield
