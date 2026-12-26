"""Start the three recorders with a clean environment, and force the faults.

    python run.py --out DIR --python-a VENV_A/bin/python --python-b VENV_B/bin/python \\
        --minutes 60 --plan "cut@600,freeze@1200:180,kill@1800"

Stop it with Ctrl+C at any time. Nothing keeps running afterwards."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from common import MARKER, now_ms
from fault_proxy import FaultProxy

HERE = Path(__file__).resolve().parent
RECORDERS = {
    "nautilus": ("a", "record_nautilus.py", False),
    "sdk": ("b", "record_sdk.py", True),
    "rest": ("b", "record_rest.py", True),
}


def parse_plan(text: str) -> list[tuple[float, str, float]]:
    out = []
    for part in filter(None, text.split(",")):
        kind, _, when = part.partition("@")
        at, _, length = when.partition(":")
        if kind not in ("cut", "freeze", "kill"):
            raise ValueError(f"unknown fault: {kind}")
        out.append((float(at), kind, float(length or 0)))
    return sorted(out)


def child_env(
    parent: Mapping[str, str], folder: Path, *, proxy: str | None, needs_home: bool
) -> dict[str, str]:
    """Built from nothing (`env -i`), never copied from the parent."""
    env = {"PATH": parent.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    for name, sub in (("HOME", "home"), ("PM_BOT_HOME", "pmbot-home")):
        if name == "PM_BOT_HOME" and not needs_home:
            continue
        path = folder / sub
        path.mkdir(parents=True, exist_ok=True)
        (path / MARKER).touch()
        env[name] = str(path)
    if ca := parent.get("SSL_CERT_FILE"):
        env["SSL_CERT_FILE"] = ca
    if proxy:
        env["HTTPS_PROXY"] = env["https_proxy"] = proxy
    return env


class Runner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.out: Path = args.out.resolve()
        self.upstream = os.environ.get("HTTPS_PROXY") or None
        self.proxy = FaultProxy(self.upstream)
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.stopping = False

    def log(self, **row: object) -> None:
        with (self.out / "faults.jsonl").open("a") as f:
            f.write(json.dumps({"ts_recv_ms": now_ms(), **row}) + "\n")

    async def launch(self, name: str) -> None:
        venv, script, needs_home = RECORDERS[name]
        # REST is the reference: no fault may touch it.
        local = f"http://127.0.0.1:{self.proxy.port}"
        env = child_env(
            os.environ,
            self.out,
            proxy=self.upstream if name == "rest" else local,
            needs_home=needs_home,
        )
        with (self.out / f"{name}.log").open("ab") as log:
            self.procs[name] = await asyncio.create_subprocess_exec(
                self.args.python_a if venv == "a" else self.args.python_b,
                str(HERE / script),
                str(self.out),
                cwd=self.out / "home",
                env=env,
                stdout=log,
                stderr=log,
            )

    async def checks(self) -> None:
        """Rows 7 and 8, one after the other, straight to the network."""
        for venv, script, needs_home in (
            ("a", "check_nautilus.py", False),
            ("b", "check_fees.py", True),
        ):
            env = child_env(
                os.environ, self.out, proxy=self.upstream, needs_home=needs_home
            )
            with (self.out / "checks.log").open("ab") as log:
                p = await asyncio.create_subprocess_exec(
                    self.args.python_a if venv == "a" else self.args.python_b,
                    str(HERE / script),
                    str(self.out),
                    cwd=self.out / "home",
                    env=env,
                    stdout=log if venv == "a" else None,
                    stderr=log,
                )
                if await p.wait():
                    sys.exit(f"{script} failed: see checks.log")

    async def keep(self, name: str) -> None:
        while not self.stopping:
            await self.launch(name)
            p = self.procs[name]
            code = await p.wait()
            if self.stopping:
                return
            if code != -signal.SIGKILL:
                self.log(kind="exit", name=name, code=code)
                print(f"{name} ended by itself (code {code}): see {name}.log")
                await asyncio.sleep(5)

    async def faults(self, start: float) -> None:
        for at, kind, length in parse_plan(self.args.plan):
            await asyncio.sleep(max(0.0, start + at - time.monotonic()))
            began = now_ms()
            if kind == "cut":
                self.proxy.cut()
            elif kind == "freeze":
                self.proxy.freeze()
                await asyncio.sleep(length)
                self.proxy.thaw()
            else:
                for name in ("nautilus", "sdk"):
                    self.procs[name].kill()
            self.log(kind="fault", type=kind, start_ms=began, end_ms=now_ms())
            print(f"{time.strftime('%H:%M:%S')} {kind}", flush=True)

    async def main(self) -> None:
        if not (self.out / "markets.json").exists():
            sys.exit("no markets.json: run select_markets.py first")
        if self.args.checks:
            return await self.checks()
        parse_plan(self.args.plan)
        await self.proxy.start()
        tasks = [asyncio.create_task(self.keep(n)) for n in RECORDERS]
        tasks.append(asyncio.create_task(self.faults(time.monotonic())))
        try:
            await asyncio.sleep(self.args.minutes * 60)
        finally:
            self.stopping = True
            for p in self.procs.values():
                if p.returncode is None:
                    p.terminate()
            await asyncio.sleep(3)
            for p in self.procs.values():
                if p.returncode is None:
                    p.kill()
            for t in tasks:
                t.cancel()


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--out", type=Path, required=True)
    a.add_argument("--python-a", required=True)
    a.add_argument("--python-b", required=True)
    a.add_argument("--minutes", type=float, default=0)
    a.add_argument("--plan", default="")
    a.add_argument("--checks", action="store_true")
    try:
        asyncio.run(Runner(a.parse_args()).main())
    except KeyboardInterrupt:
        print("stopped")
