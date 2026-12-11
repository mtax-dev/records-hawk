"""Accept original .eml files from providers and local automation tools."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections import Counter
from pathlib import Path
from uuid import uuid4

from .evidence import safe_filename
from .inbound import import_raw
from .service import Hawk, ValidationError


def _read_message(path: Path, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as message:
        if not stat.S_ISREG(os.fstat(message.fileno()).st_mode):
            raise OSError("Expected a regular file")
        return message.read(limit + 1)


def _archive(path: Path, directory: Path) -> None:
    name = safe_filename(path.name, "message.eml")
    path.replace(directory / f"{uuid4().hex}-{name}")


def import_drop(hawk: Hawk, directory: Path, limit: int = 200) -> dict[str, int]:
    """Consume atomically published .eml files. Archive them only after inbox commit."""
    if limit < 1:
        raise ValueError("Mail drop limit must be positive.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    archives = {status: directory / status for status in ("processed", "rejected")}
    for folder in archives.values():
        if folder.is_symlink():
            raise ValueError("Mail drop archive directories must be ordinary folders.")
        folder.mkdir(mode=0o700, exist_ok=True)

    counts: Counter[str] = Counter()
    candidates = sorted(
        path for path in directory.iterdir()
        if path.suffix.lower() == ".eml" and not path.is_symlink() and path.is_file()
    )
    for path in candidates[:limit]:
        try:
            data = _read_message(path, hawk.cfg.max_message_bytes)
            result = import_raw(hawk, data, source="mail_drop", actor="worker")
        except ValidationError:
            destination, status = archives["rejected"], "rejected"
        except (OSError, sqlite3.Error):
            hawk.db.rollback()
            if path.exists():
                counts["errors"] += 1
            continue
        else:
            destination, status = archives["processed"], result["status"]

        try:
            _archive(path, destination)
        except FileNotFoundError:
            # Another worker may already have archived the same file.
            continue
        except OSError:
            counts["errors"] += 1
        else:
            counts[status] += 1

    return dict(counts)
