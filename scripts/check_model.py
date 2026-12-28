#!/usr/bin/env python3
"""Check spec/LiveOrder.tla with TLC: `python scripts/check_model.py --jar tla2tools.jar`.

The design must satisfy its properties, and each deliberate change of it must break
the one named here. A change that breaks nothing would mean that the model cannot
see that part of the design, so that is a failure too.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

SPEC = Path(__file__).resolve().parents[1] / "spec" / "LiveOrder.tla"
SAFETY = ("TypeOK", "RejectedIsGone", "NoBlindRetry", "KillStopsBuys", "KillIsSeen")


@dataclass(frozen=True)
class Case:
    name: str
    breaks: str | None = None  # the property that must fail; None: all must hold
    change: str = "none"
    slow: tuple[str, ...] = ()
    twin: bool = False
    syncs: int = 2
    invariants: tuple[str, ...] = SAFETY
    settles: bool = False


CASES = [
    # Signing may take any time: it needs the network, and a laptop can sleep.
    Case("the design", slow=("signing",), invariants=(*SAFETY, "NotMistaken")),
    Case("the design: every order settles", syncs=1, settles=True),
    # Each part of the design is needed.
    Case("no id stored before the send, and a twin order", "Settles", "no_id_before_send", twin=True, syncs=1, invariants=(), settles=True),
    Case("one missed reading is enough to reject", "RejectedIsGone", "one_reading"),
    Case("a lost answer counts as a rejection", "RejectedIsGone", "timeout_is_rejected"),
    Case("no check for an unresolved order", "NoBlindRetry", "no_unresolved_check"),
    Case("kill does not wait for order.lock", "KillStopsBuys", "kill_takes_no_lock"),
    Case("no second look at the kill switch before the send", "KillIsSeen", "no_kill_check_before_send"),
    Case("no second look at the ledger before the send", "RejectedIsGone", "no_recheck_before_send", slow=("signing",)),
    Case("no second look before sending again after an approval", "RejectedIsGone", "no_recheck_before_resend", slow=("signing",)),
    # Known limits: the design relies on these not happening.
    Case("limit: the process stalls between storing the id and sending", "RejectedIsGone", slow=("sending",)),
    Case("limit: the exchange answers after the grace time", "RejectedIsGone", slow=("exchange",)),
    Case("limit: a sync acts on a reading that is too old", "RejectedIsGone", slow=("sync",)),
    Case("limit: a twin order is taken for a lost one", "NotMistaken", twin=True, invariants=("NotMistaken",)),
]  # fmt: skip


def config(c: Case) -> str:
    slow = ", ".join(f'"{s}"' for s in c.slow)
    lines = [
        "SPECIFICATION Spec",
        "CONSTANTS",
        '  Orders = {"o1", "o2"}',
        "  Syncs = {" + ", ".join(f'"s{i + 1}"' for i in range(c.syncs)) + "}",
        f"  Twin = {str(c.twin).upper()}",
        f"  Slow = {{{slow}}}",
        f'  Change = "{c.change}"',
        "CHECK_DEADLOCK FALSE",
        *(f"INVARIANT {i}" for i in c.invariants),
        *(["PROPERTY Settles"] if c.settles else []),
    ]
    return "\n".join(lines) + "\n"


def broken(output: str) -> str | None:
    """The property that TLC found violated, None when it checked everything."""
    if m := re.search(r"Invariant (\w+) is violated", output):
        return m[1]
    if "Temporal properties were violated" in output:
        return "Settles"
    if "Model checking completed. No error has been found." in output:
        return None
    raise RuntimeError(f"TLC did not finish:\n{output[-3000:]}")


def run(c: Case, jar: Path) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        # TLC looks for the configuration next to the specification.
        shutil.copy(SPEC, tmp)
        (Path(tmp) / "case.cfg").write_text(config(c), "utf-8")
        p = subprocess.run(
            ["java", "-XX:+UseParallelGC", "-cp", str(jar), "tlc2.TLC", "-workers", "auto", "-metadir", "states", "-config", "case.cfg", SPEC.name],
            capture_output=True, text=True, cwd=tmp,
        )  # fmt: skip
        return p.stdout + p.stderr


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check spec/LiveOrder.tla with TLC.")
    parser.add_argument("--jar", type=Path, required=True, help="tla2tools.jar")
    parser.add_argument(
        "--show", metavar="TEXT", help="print TLC's output for matching cases only"
    )
    a = parser.parse_args(argv)
    failed = 0
    for c in CASES:
        if a.show and a.show not in c.name:
            continue
        out = run(c, a.jar.resolve())
        if a.show:
            print(out)
        got = broken(out)
        states = re.findall(r"([\d,]+) distinct states found", out)
        ok = got == c.breaks
        failed += not ok
        want = f"breaks {c.breaks}" if c.breaks else "holds"
        print(
            f"{'ok  ' if ok else 'FAIL'} {c.name}: {want}"
            + ("" if ok else f", but got {got or 'no violation'}")
            + f" ({states[-1] if states else '?'} states)",
            flush=True,
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
