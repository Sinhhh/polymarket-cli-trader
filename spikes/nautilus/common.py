"""Shared by every process of the spike. Standard library only.

Rules: docs/roadmap/nautilus-data-spike.md (§2 record format, §7 safety)."""

from __future__ import annotations

import json
import os
import pwd
import resource
import sys
import time
import zlib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

USD = 15.0  # the rehearsal's max order
MIN_LEVELS = 5
HEARTBEAT_S = 10
MAX_BYTES = 700_000_000  # per recorder: three of them stay near 2 GB
MARKER = ".nautilus-spike"

# An allowlist: a credential variable nobody thought of is refused as well.
ALLOWED = frozenset(
    [
        "PATH",
        "HOME",
        "LANG",
        "LC_CTYPE",
        "TZ",
        "PM_BOT_HOME",
        "SSL_CERT_FILE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    ]
)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


# --- safety ------------------------------------------------------------------


def env_problems(
    env: Mapping[str, str], *, needs_home: bool, cwd: Path, real_home: Path
) -> list[str]:
    """Why this process must not start. Names only, never a value."""
    out = [f"variable not allowed: {n}" for n in sorted(set(env) - ALLOWED)]
    folders = [cwd]
    if env.get("HOME"):
        folders.append(Path(env["HOME"]))
    home = env.get("PM_BOT_HOME")
    if not home:
        if needs_home:
            out.append("PM_BOT_HOME is not set")
    else:
        path = Path(home)
        folders.append(path)
        if path.resolve() == (real_home / ".polymarket-bot").resolve():
            out.append("PM_BOT_HOME is the real pmbot folder")
        elif path.is_dir() and any(path.iterdir()) and not (path / MARKER).exists():
            out.append("PM_BOT_HOME holds files the spike did not create")
    out += [f".env file in {d}" for d in folders if (d / ".env").exists()]
    return out


def check_environment(*, needs_home: bool) -> None:
    """Call before and again after the imports: a library can load a .env."""
    problems = env_problems(
        os.environ,
        needs_home=needs_home,
        cwd=Path.cwd(),
        real_home=Path(pwd.getpwuid(os.getuid()).pw_dir),
    )
    if problems:
        sys.exit("refusing to start:\n  " + "\n  ".join(problems))


# --- records -----------------------------------------------------------------


class Full(Exception):
    """The recording reached its size limit."""


class Writer:
    """Compressed rows, one file per process start, readable after `kill -9`."""

    def __init__(self, folder: Path, source: str, max_bytes: int = MAX_BYTES) -> None:
        old = list(folder.glob(f"{source}-*.jsonl.gz"))
        self._size = sum(f.stat().st_size for f in old)
        name = f"{source}-{time.time_ns()}.jsonl.gz"
        self._f = (folder / name).open("xb", buffering=0)
        self._z = zlib.compressobj(wbits=31)
        self._source, self._max = source, max_bytes

    def write(self, kind: str, asset_id: str | None = None, **fields: Any) -> None:
        if self._size >= self._max:
            raise Full(f"recording reached {self._max} bytes")
        row = {"source": self._source, "kind": kind, "asset_id": asset_id, **fields}
        row.setdefault("ts_recv_ms", now_ms())
        text = json.dumps(row, separators=(",", ":")) + "\n"
        data = self._z.compress(text.encode()) + self._z.flush(zlib.Z_SYNC_FLUSH)
        self._f.write(data)
        self._size += len(data)

    def heartbeat(self) -> None:
        self.write("heartbeat", **usage())


def usage() -> dict[str, float]:
    rss = 0.0
    status = Path("/proc/self/status")
    if status.exists():
        for ln in status.read_text().splitlines():
            if ln.startswith("VmRSS:"):
                rss = int(ln.split()[1]) / 1024
    r = resource.getrusage(resource.RUSAGE_SELF)
    return {"rss_mb": round(rss, 1), "cpu_s": round(r.ru_utime + r.ru_stime, 2)}


def trim(levels: Iterable[list[float]]) -> list[list[float]]:
    """Best levels first: at least five, and enough of them for $15."""
    out: list[list[float]] = []
    usd = 0.0
    for price, size in levels:
        if len(out) >= MIN_LEVELS and usd >= USD:
            break
        out.append([price, size])
        usd += price * size
    return out


def load_markets(path: Path) -> list[dict[str, Any]]:
    return json.loads(path.read_text())["markets"]
