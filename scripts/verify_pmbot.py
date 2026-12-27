#!/usr/bin/env python3
"""Drive the real pmbot CLI the way a user does, and record what it printed.

Every command is its own process with a throwaway home, no keys and no network. The
only fake part is the exchange: one market with one order book, read from
`exchange.json` in that home, so a check can move the price or resolve the market
between two commands.

    verify_pmbot.py run [journey ...] [--out DIR] [--src DIR]
    verify_pmbot.py cli --home DIR [--answer TEXT] -- buy will-it-rain 10 yes --paper
    verify_pmbot.py set --home DIR bids=[[0.6,500]] asks=[[0.62,500]]

Exit code 0 when every journey passed, 1 when one failed.
"""

from __future__ import annotations

import argparse
import json
import os
import pty
import select
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SLUG = "will-it-rain"
TIMEOUT = 60.0
MARKET: dict[str, Any] = {
    "bids": [[0.49, 100], [0.48, 400]],
    "asks": [[0.51, 50], [0.52, 50], [0.54, 400]],
    "fee_rate": 0.04,
    "resolved": None,  # "yes" or "no" once the market has resolved
}


# The offline exchange, installed inside the pmbot process -----------------------


class OfflineExchange:
    """The part of polymarket-client's PublicClient that pmbot reads. Prices are
    YES prices; the NO book is their mirror image."""

    @property
    def _m(self) -> dict[str, Any]:
        path = Path(os.environ["PM_BOT_HOME"]) / "exchange.json"
        return {
            **MARKET,
            **(json.loads(path.read_text("utf-8")) if path.exists() else {}),
        }

    def _market(self) -> Any:
        m = self._m
        won = m["resolved"]
        yes = {"yes": 1.0, "no": 0.0}.get(won, 0.5)
        bid = m["bids"][0][0] if m["bids"] else None
        ask = m["asks"][0][0] if m["asks"] else None
        now = datetime.now(UTC)
        return NS(
            id="501",
            slug=SLUG,
            condition_id="0x" + "ab" * 32,
            question="Will it rain?",
            description="Resolves YES if it rains.",
            version="v2",
            tags=[NS(label="Weather", slug="weather")],
            events=[NS(id="77", slug="rain-event", title="Rain event")],
            outcomes=NS(
                yes=NS(label="Yes", position_id="yes-asset", price=yes),
                no=NS(label="No", position_id="no-asset", price=1 - yes),
            ),
            state=NS(
                active=True,
                closed=won is not None,
                accepting_orders=won is None,
                neg_risk=False,
                end_date=now + timedelta(days=30),
                closed_time=now if won else None,
            ),
            prices=NS(
                best_bid=bid,
                best_ask=ask,
                last_trade_price=0.5,
                spread=None,
                one_day_price_change=0.0,
            ),
            metrics=NS(volume_num=1e6, volume_24hr=6e4, liquidity_num=1e5),
            trading=NS(
                minimum_tick_size=0.01,
                minimum_order_size=5,
                fees_enabled=True,
                fee_schedule=NS(
                    rate=m["fee_rate"], exponent=1, taker_only=True, rebate_rate=0
                ),
            ),
            resolution=NS(
                source=None,
                resolution_status="resolved" if won else None,
                uma_resolution_status=None,
            ),
        )

    def _event(self) -> Any:
        m = self._market()
        return NS(
            id="77",
            slug="rain-event",
            title="Rain event",
            description=None,
            tags=m.tags,
            markets=[m],
            schedule=NS(end_date=m.state.end_date),
            state=NS(active=True, closed=m.state.closed),
            metrics=NS(volume=1e6, volume_24hr=6e4, liquidity=1e5),
            trading=NS(neg_risk=False),
        )

    @staticmethod
    def _unknown() -> Exception:
        from polymarket.errors import RequestRejectedError

        return RequestRejectedError("not found", status=404)

    def get_market(
        self,
        *,
        slug: str | None = None,
        id: str | None = None,
        url: str | None = None,
        include_tag: bool = True,
    ) -> Any:
        if slug == SLUG or str(id) == "501":
            return self._market()
        raise self._unknown()

    def get_event(
        self, *, slug: str | None = None, id: str | None = None, url: str | None = None
    ) -> Any:
        if slug == "rain-event" or str(id) == "77":
            return self._event()
        raise self._unknown()

    def list_markets(
        self,
        *,
        ids: Any = None,
        condition_ids: Any = None,
        closed: bool | None = None,
        **_: Any,
    ) -> Any:
        m = self._market()
        asked = (ids is None or 501 in ids) and (
            condition_ids is None or m.condition_id in condition_ids
        )
        return _Pages([m] if asked and bool(closed) == m.state.closed else [])

    def list_events(self, **_: Any) -> Any:
        return _Pages([self._event()])

    def search(self, *, q: str, **_: Any) -> Any:
        return _Pages([NS(events=[self._event()] if "rain" in q.lower() else [])])

    def get_order_book(self, *, asset_id: str) -> Any:
        m = self._m
        bids, asks = m["bids"], m["asks"]
        if asset_id == "no-asset":
            bids, asks = [[round(1 - p, 4), s] for p, s in asks], [
                [round(1 - p, 4), s] for p, s in bids
            ]
        # The real CLOB lists the best level last on both sides.
        return NS(
            asset_id=asset_id,
            timestamp=datetime.now(UTC),
            bids=[NS(price=str(p), size=str(s)) for p, s in reversed(bids)],
            asks=[NS(price=str(p), size=str(s)) for p, s in reversed(asks)],
        )

    def get_order_books(self, *, token_ids: list[str]) -> list[Any]:
        return [self.get_order_book(asset_id=t) for t in token_ids]


class _Pages(list[Any]):
    """One page of results, iterable like the SDK's paginator."""

    def __init__(self, items: list[Any]) -> None:
        super().__init__([NS(items=items)])

    def first_page(self) -> Any:
        return self[0]


def _child(argv: list[str]) -> int:
    """Runs inside the pmbot process: no network, the offline exchange, the real main()."""
    import socket

    def refuse(*_: Any, **__: Any) -> Any:
        raise OSError("verify_pmbot: the network is off")

    socket.socket.connect = refuse  # type: ignore[method-assign]
    socket.getaddrinfo = refuse

    from pmbot.cli.main import main as pmbot_main
    from pmbot.polymarket.public import set_public_client_for_tests

    set_public_client_for_tests(OfflineExchange())
    return pmbot_main(argv)


# The driver ---------------------------------------------------------------------


class CheckFailedError(Exception):
    pass


class Session:
    """One throwaway home, and the transcript of every command run in it."""

    def __init__(self, home: Path, src: Path = ROOT / "src") -> None:
        self.home, self.src = home, src
        self.log: list[str] = []

    def _start(self) -> tuple[list[str], dict[str, Any]]:
        self.home.mkdir(parents=True, exist_ok=True)
        # Built from nothing, so no key, live switch or proxy of the caller gets in.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "PM_BOT_HOME": str(self.home),
            "PYTHONPATH": str(self.src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "TERM": "dumb",
        }
        # cwd matters too: pmbot loads .env from the current directory.
        return [sys.executable, str(Path(__file__).resolve()), "_child"], {
            "env": env,
            "cwd": self.home,
        }

    def _record(self, shown: str, output: str, code: int) -> None:
        self.log.append(f"$ {shown}\n{output.rstrip()}\n[exit {code}]\n")

    def run(self, *args: str) -> tuple[int, str, str]:
        """One command as a script runs it (no terminal): exit code, stdout, stderr."""
        argv, where = self._start()
        p = subprocess.run(
            [*argv, *args],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            stdin=subprocess.DEVNULL,
            **where,
        )
        self._record("pmbot " + " ".join(args), p.stdout + p.stderr, p.returncode)
        return p.returncode, p.stdout, p.stderr

    def json(self, *args: str) -> Any:
        """The data of a command that must succeed."""
        code, out, err = self.run(*args, "--json")
        check(code == 0, f"{' '.join(args)} exits 0, got {code}: {out}{err}")
        return json.loads(out)["data"]

    def refused(self, code: str, *args: str) -> str:
        """The message of a command that must fail with this error code."""
        status, out, err = self.run(*args, "--json")
        check(
            status == 1,
            f"{' '.join(args)} is refused with exit 1, got {status}: {out}{err}",
        )
        error = json.loads(out)["error"]
        check(error["code"] == code, f"{' '.join(args)} fails with {code}, got {error}")
        return str(error["message"])

    def terminal(self, args: list[str], talk: list[tuple[str, str]]) -> tuple[int, str]:
        """One command in a real terminal. `talk`: wait for this text, then type that line."""
        argv, where = self._start()
        master, slave = pty.openpty()
        p = subprocess.Popen(
            [*argv, *args],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            **where,
        )
        os.close(slave)
        seen, start, deadline, waiting = "", 0, time.monotonic() + TIMEOUT, list(talk)
        try:
            while True:
                if waiting and (at := seen.find(waiting[0][0], start)) >= 0:
                    text, line = waiting.pop(0)
                    start = at + len(text)
                    os.write(master, line.encode() + b"\r")
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([master], [], [], left)[0]:
                    wanted = repr(waiting[0][0]) if waiting else "the command to end"
                    raise CheckFailedError(
                        f"waited {TIMEOUT:g}s for {wanted}; the terminal shows:\n{seen}"
                    )
                try:
                    chunk = os.read(master, 65536)
                except OSError:  # Linux: the other end is closed
                    break
                if not chunk:
                    break
                seen += chunk.decode("utf-8", "replace")
            code = p.wait(TIMEOUT)
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
            os.close(master)
            self._record(
                f"pmbot {' '.join(args)}   (terminal)",
                seen.replace("\r", ""),
                p.returncode,
            )
        check(
            not waiting,
            f"the terminal never showed {waiting[0][0]!r}:\n{seen}" if waiting else "",
        )
        return code, seen

    def exchange(self, **changes: Any) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        path = self.home / "exchange.json"
        now = json.loads(path.read_text("utf-8")) if path.exists() else {}
        path.write_text(json.dumps({**now, **changes}), "utf-8")
        self.log.append(f"# the exchange changes: {json.dumps(changes)}\n")


def check(ok: bool, what: str) -> None:
    if not ok:
        raise CheckFailedError(what)


def near(got: float, want: float, what: str) -> None:
    check(abs(got - want) < 0.001, f"{what}: want {want:.4f}, got {got:.4f}")


# Journeys. Expected numbers are worked out by hand in the comments, never by
# calling pmbot: a check that shares the code under test agrees with its bugs. -----


def cash(s: Session) -> float:
    return float(s.json("portfolio", "--paper")["balance"]["cash"])


def discovery(s: Session) -> None:
    """Find a market, open it, read its book; an unknown one is a clear error."""
    check(SLUG in json.dumps(s.json("search", "rain")), "search finds the market")
    check(s.json("market", SLUG)["slug"] == SLUG, "market opens it by slug")
    code, out, _ = s.run("book", SLUG)
    check(
        code == 0 and "51" in out and "49" in out,
        f"book shows the best bid and ask:\n{out}",
    )
    s.refused("NOT_FOUND", "market", "no-such-market-anywhere")
    s.refused("INVALID_ARGS", "buy", SLUG)


def paper_trade(s: Session) -> None:
    """Buy through two price levels, see it everywhere, sell part of it."""
    near(cash(s), 1000, "a new paper account's cash")
    # Neither --paper nor --live: paper is the default. The 2-cent slippage cap from
    # the best ask of 0.51 leaves the 0.54 level out, so 100 of the 150 are filled.
    o = s.json("buy", SLUG, "150", "yes", "--yes")
    check(o["paper"] is True, "an order is paper unless --live is given")
    near(o["shares"], 100, "shares bought within the slippage cap")
    near(o["price"], 0.515, "price paid, (50×0.51 + 50×0.52) / 100")
    fee = 0.999  # 0.04 × (50×0.51×0.49 + 50×0.52×0.48)
    near(o["fee"], fee, "fee of the buy")
    near(cash(s), 1000 - 51.5 - fee, "cash after the buy")
    (p,) = s.json("portfolio", "--paper")["positions"]
    near(p["shares"], 100, "shares held")
    near(p["now"], 0.49, "a holding is valued at the bid")

    s.exchange(bids=[[0.60, 500]], asks=[[0.62, 500]])
    o = s.json("sell", SLUG, "50", "yes", "--paper", "--yes")
    near(o["price"], 0.60, "price received")
    near(o["realized_pnl"], 50 * (0.60 - 0.515), "profit before fees")
    near(o["fee"], 0.48, "fee of the sell, 0.04 × 50×0.60×0.40")
    near(cash(s), 1000 - 51.5 - fee + 30 - 0.48, "cash after the sell")
    s.refused("ORDER_REJECTED", "sell", SLUG, "51", "yes", "--paper", "--yes")
    trades = s.json("trades")
    check(
        [t["action"] for t in trades] == ["sell", "buy"],
        f"trades lists both, newest first: {trades}",
    )


def refusals(s: Session) -> None:
    """Orders that must not happen, and leave no trace."""
    code, _, err = s.run("buy", SLUG, "10", "yes")
    check(
        code == 1 and "--yes" in err,
        f"no order without --yes outside a terminal: {err}",
    )
    s.refused(
        "ORDER_REJECTED", "buy", SLUG, "4", "yes", "--paper", "--yes"
    )  # the minimum is 5
    s.refused(
        "ORDER_REJECTED", "buy", SLUG, "10", "0.515", "yes", "--paper", "--yes"
    )  # off the tick grid
    s.refused(
        "ORDER_REJECTED", "buy", SLUG, "300", "yes", "--paper", "--yes"
    )  # over $100 an order
    status, out, err = s.run("buy", SLUG, "10", "yes", "--live", "--yes")
    check(status == 1, f"a live order without a key fails: {out}{err}")
    check(s.json("trades") == [], "no refused order is in the ledger")
    near(cash(s), 1000, "cash after refused orders")


def kill_switch(s: Session) -> None:
    """The switch outlives the process, stops buying, and still lets you out."""
    s.json("buy", SLUG, "10", "yes", "--paper", "--yes")
    s.json("kill", "testing")
    s.refused("ORDER_REJECTED", "buy", SLUG, "10", "yes", "--paper", "--yes")
    check(s.json("mandate")["kill_switch"] is True, "mandate shows the switch on")
    s.json("sell", SLUG, "10", "yes", "--paper", "--yes")
    s.json("resume")
    s.json("buy", SLUG, "10", "yes", "--paper", "--yes")


def settings(s: Session) -> None:
    """A changed cap binds the next command; a bad value changes nothing."""
    s.json("config", "mandate.max_notional_per_order", "4")
    s.refused("ORDER_REJECTED", "buy", SLUG, "10", "yes", "--paper", "--yes")
    status, out, _ = s.run("config", "mandate.max_notional_per_order", "lots", "--json")
    check(status == 1, f"a word is not a cap: {out}")
    near(
        s.json("config", "mandate.max_notional_per_order")[
            "mandate.max_notional_per_order"
        ],
        4,
        "the cap",
    )


def settlement(s: Session) -> None:
    """YES wins: YES pays $1 a share, NO pays nothing."""
    s.json("buy", SLUG, "10", "yes", "--paper", "--yes")  # $5.10 + 0.04×10×0.51×0.49
    s.json(
        "buy", SLUG, "10", "no", "--paper", "--yes"
    )  # the NO ask is 1 − 0.49: the same cost
    before = 1000 - 2 * (5.10 + 0.09996)
    near(cash(s), before, "cash after both buys")
    check(
        s.json("settle")["positions_settled"] == 0,
        "nothing settles while the market is open",
    )
    s.exchange(resolved="yes")
    check(s.json("settle")["positions_settled"] == 2, "both positions settle")
    near(cash(s), before + 10, "cash after settlement")
    check(s.json("portfolio", "--paper")["positions"] == [], "no position is left")
    s.json("settle")
    near(cash(s), before + 10, "cash after settling again")


def confirmation(s: Session) -> None:
    """In a terminal, an order waits for a yes."""
    order = ["buy", SLUG, "10", "yes", "--paper"]
    for answer in ("n", ""):
        _, seen = s.terminal(order, [("[y/N]", answer)])
        check("[PAPER]" in seen and "Cancelled" in seen, f"{answer!r} cancels:\n{seen}")
    check(s.json("trades") == [], "a declined order is not in the ledger")
    code, _ = s.terminal(order, [("[y/N]", "y")])
    check(code == 0 and len(s.json("trades")) == 1, "y places it")


def repl(s: Session) -> None:
    """The interactive prompt runs the same commands and survives a bad one."""
    s.home.mkdir(parents=True, exist_ok=True)
    (s.home / ".env").write_text("# no keys: only skips the first-run setup\n", "utf-8")
    code, seen = s.terminal(
        [],
        [
            ("> ", "market no-such-market-anywhere"),
            ("No Polymarket market found", ""),
            ("> ", f"/market {SLUG}"),
            ("Will it rain?", ""),
            ("> ", "exit"),
        ],
    )
    check(
        code == 0 and "PAPER mode" in seen,
        f"the prompt starts in paper mode and exits cleanly:\n{seen}",
    )


JOURNEYS: dict[str, Callable[[Session], None]] = {
    f.__name__: f
    for f in (
        discovery,
        paper_trade,
        refusals,
        kill_switch,
        settings,
        settlement,
        confirmation,
        repl,
    )
}


def run_journeys(names: list[str], src: Path, out: Path | None) -> list[str]:
    """Run journeys, each in a new home. Returns the names of those that failed."""
    failed = []
    for name in names:
        with tempfile.TemporaryDirectory(prefix="pmbot-verify-") as tmp:
            s = Session(Path(tmp), src)
            try:
                JOURNEYS[name](s)
                verdict = "PASS"
            except (
                Exception
            ) as e:  # noqa: BLE001: a crash of a journey is a failure of it
                failed.append(name)
                verdict = f"FAIL: {e if isinstance(e, CheckFailedError) else f'{type(e).__name__}: {e}'}"
        print(f"{name}: {verdict}", flush=True)
        if out:
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{name}.txt").write_text("\n".join([*s.log, verdict, ""]), "utf-8")
    return failed


def main(argv: list[str]) -> int:
    if argv[:1] == ["_child"]:
        return _child(argv[1:])
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="do", required=True)
    p = sub.add_parser("run", help="run journeys, each in a new home")
    p.add_argument(
        "journeys",
        nargs="*",
        metavar="journey",
        help=f"default: all of {', '.join(JOURNEYS)}",
    )
    p.add_argument("--out", type=Path, help="write one transcript per journey here")
    p.add_argument(
        "--src", type=Path, default=ROOT / "src", help="the source tree to run"
    )
    p = sub.add_parser("cli", help="run one pmbot command in a home that you keep")
    p.add_argument("--home", type=Path, required=True)
    p.add_argument(
        "--answer", help="run in a terminal and type this at the [y/N] question"
    )
    p.add_argument("args", nargs="*")
    p = sub.add_parser("set", help="change the offline exchange of a home")
    p.add_argument("--home", type=Path, required=True)
    p.add_argument(
        "changes", nargs="+", metavar="key=json", help=f"keys: {', '.join(MARKET)}"
    )
    a = parser.parse_args(argv)
    if a.do == "run":
        if unknown := [j for j in a.journeys if j not in JOURNEYS]:
            parser.error(f"no such journey: {', '.join(unknown)}")
        return (
            1
            if run_journeys(a.journeys or list(JOURNEYS), a.src.resolve(), a.out)
            else 0
        )
    if a.home.resolve() == (Path.home() / ".polymarket-bot").resolve():
        parser.error("that is the real data folder: use a throwaway --home")
    s = Session(a.home.resolve())
    if a.do == "set":
        changes = dict(c.split("=", 1) for c in a.changes)
        if unknown := [k for k in changes if k not in MARKET]:
            parser.error(f"no such key: {', '.join(unknown)}")
        s.exchange(**{k: json.loads(v) for k, v in changes.items()})
        return 0
    if a.answer is not None:
        code, seen = s.terminal(a.args, [("[y/N]", a.answer)])
        print(seen)
        return code
    code, out, err = s.run(*a.args)
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
