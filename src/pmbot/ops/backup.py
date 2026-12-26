"""One checked copy of the database a day (roadmap v0.12 §4.4), in backups/ beside
it. Only files named as this module names them are ever deleted."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path

from ..db.schema import copy_database, file_of
from ..utils.bot_config import num_setting
from ..utils.paths import sync_dir

PARTIAL = ".partial"


def daily_backup(db: sqlite3.Connection) -> Path | None:
    """Today's (UTC) backup, or None when there is one, the database is in memory,
    or runtime.backup_keep is 0. A copy gets its name only once it is complete and
    checked, and older ones are deleted only after that."""
    keep = int(num_setting("runtime.backup_keep"))
    path = file_of(db)
    if keep == 0 or path is None:
        return None
    folder = path.parent / "backups"
    dest = (
        folder
        / f"{path.stem}-daily-{time.strftime('%Y%m%d', time.gmtime(time.time()))}.db"
    )
    if dest.exists():
        return None
    folder.mkdir(mode=0o700, exist_ok=True)
    ours = re.compile(rf"{re.escape(path.stem)}-daily-\d{{8}}\.db")
    for f in folder.iterdir():
        name, partial, rest = f.name.partition(PARTIAL)
        if (
            partial
            and ours.fullmatch(name)
            and rest in ("", "-wal", "-shm", "-journal")
        ):
            f.unlink()  # a run that died while copying
    tmp = folder / (dest.name + PARTIAL)
    try:
        os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        copy_database(path, tmp)
        b = sqlite3.connect(tmp)
        try:
            check = b.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            b.close()
        if check != "ok":
            raise sqlite3.DatabaseError(f"the copy failed its integrity check: {check}")
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, dest)
        sync_dir(folder)
    except BaseException:
        for f in folder.glob(tmp.name + "*"):
            f.unlink()
        raise
    for old in sorted(f for f in folder.iterdir() if ours.fullmatch(f.name))[:-keep]:
        old.unlink()
    return dest
