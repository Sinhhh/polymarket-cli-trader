"""All user data lives under ~/.polymarket-bot (override with PM_BOT_HOME, which
tests use to stay off the real directory). Always build paths with app_path()."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def app_home() -> Path:
    return Path(os.environ.get("PM_BOT_HOME") or Path.home() / ".polymarket-bot")


def app_path(*parts: str) -> Path:
    return app_home().joinpath(*parts)


def ensure_app_home() -> Path:
    home = app_home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    return home


def write_atomic(path: Path, text: str) -> None:
    """Replace a file in one step (mode 0600), on disk before this returns."""
    ensure_app_home()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    sync_dir(path.parent)


def sync_dir(folder: Path) -> None:
    """Make a rename or a delete in this folder survive a power cut."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
