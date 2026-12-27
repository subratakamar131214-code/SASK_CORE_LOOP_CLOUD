"""Small atomic write helpers for SASK JSON state snapshots.

Each write goes to a temporary file in the same directory, is flushed and
fsynced, and is then moved over the destination with ``os.replace``. A crash
mid-write leaves the previous snapshot intact instead of a truncated file.

These helpers use only the standard library and do not import ``core`` so
root-level modules (``telos.py`` and friends) can use them without triggering
the legacy ``core.py`` bootstrap.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Optional

__all__ = ["atomic_write_text", "atomic_write_json"]


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync so the rename is durable on POSIX systems."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    fsync: bool = True,
) -> Path:
    """Write ``text`` to ``path`` atomically via temp file + replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    previous_mode: Optional[int] = None
    try:
        previous_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        previous_mode = None

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
            handle.write(text)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        if previous_mode is not None:
            try:
                os.chmod(tmp, previous_mode)
            except OSError:
                pass
        os.replace(tmp, target)
        if fsync:
            _fsync_directory(target.parent)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def atomic_write_json(
    path: Path | str,
    payload: Any,
    *,
    indent: Optional[int] = None,
    sort_keys: bool = False,
    separators: Optional[tuple[str, str]] = None,
    default: Any = None,
    ensure_ascii: bool = True,
    fsync: bool = True,
    encoding: str = "utf-8",
) -> Path:
    """Serialize ``payload`` as JSON and write it atomically to ``path``."""
    kwargs: dict[str, Any] = {
        "indent": indent,
        "sort_keys": sort_keys,
        "default": default,
        "ensure_ascii": ensure_ascii,
    }
    if separators is not None:
        kwargs["separators"] = separators
    text = json.dumps(payload, **kwargs)
    return atomic_write_text(path, text, encoding=encoding, fsync=fsync)
