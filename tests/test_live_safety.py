"""Live orders survive a crash, and the account stops itself (roadmap v0.12 §7–§9).
The exchange here is a fake that lives in this process and keeps its own state; the
process that places the order is another one, and is killed with SIGKILL."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import httpx
import pytest
from eth_account import Account
from polymarket._internal.actions.orders import orders as sdk_orders
from polymarket._internal.actions.orders import place as sdk_place
from polymarket._internal.actions.orders.typed_data import (
    build_order_signature,
    build_order_typed_data,
)
from polymarket._internal.actions.orders.types import OrderDraft
from polymarket._internal.wallet import wrap_deposit_wallet_signature
from polymarket.environments import PRODUCTION as ENVIRONMENT
from polymarket.errors import RequestRejectedError, TransportError

import pmbot.risk.exposure as exposure_mod
import pmbot.trading.reconcile as rec
from conftest import make_market, move_home
from pmbot.db import create_db, now_sec
from pmbot.db.repo import get_open_positions
from pmbot.polymarket import access
from pmbot.polymarket import trading as pm
from pmbot.risk.mandate import (
    engage_kill_switch,
    kill_switch_on,
    release_kill_switch,
)
from pmbot.trading import orders
from pmbot.trading.ledger import create_order, fills_for, get_order_row, update_order
from pmbot.trading.orders import (
    CommitRefusedError,
    OrderRejectedError,
    OrderUnknownError,
    commit_prepared,
    execute_order,
    prepare_order,
)
from pmbot.trading.reconcile import sync_live
from pmbot.utils.bot_config import set_bot_setting
from test_paper_depth import req
from test_reconcile import FakeExchange, taker_trade

PRODUCTION = ENVIRONMENT._config  # contract addresses and chain id
KEY = "0x" + "11" * 32  # a throwaway key: it signs, and holds nothing
TOKEN = str(int("5a" * 32, 16))  # like the ids of a CTF market
V3_TOKEN = str(1 << 248)  # a position id of the newer contract
WALLET = "0x" + "22" * 20


def sign(
    *,
    side: str = "BUY",
    wallet_type: Any = "EOA",
    exchange: str = PRODUCTION.standard_exchange,
    signer_type: Any = "OWNER",
    token: str = TOKEN,
) -> Any:
    """A real order, signed as the SDK signs it."""
    acct = Account.from_key(KEY)
    draft = OrderDraft(
        chain_id=PRODUCTION.chain_id,
        exchange_address=exchange,  # type: ignore[arg-type]
        expiration=0,
        funder_address=WALLET,  # type: ignore[arg-type]
        offered_amount=5_000_000,
        order_type="FAK",
        side=side,  # type: ignore[arg-type]
        signer=acct.address,
        requested_amount=10_000_000,
        asset_id=token,  # type: ignore[arg-type]
    )
    unsigned = sdk_orders.create_unsigned_order(
        draft, wallet=WALLET, wallet_type=wallet_type  # type: ignore[arg-type]
    )
    typed = build_order_typed_data(unsigned)
    raw = "0x" + acct.sign_typed_data(full_message=typed).signature.hex()
    sig = wrap_deposit_wallet_signature(
        signer=acct.address,
        signer_type=signer_type,
        signature=build_order_signature(unsigned, raw),  # type: ignore[arg-type]
    )
    return sdk_orders.create_signed_order(unsigned, sig)


# --- the id is known before the send ---------------------------------------------------


class TestOrderHash:
    @pytest.mark.parametrize("side", ["BUY", "SELL"])
    @pytest.mark.parametrize(
        ("wallet_type", "signer_type"),
        [
            ("EOA", "OWNER"),
            ("GNOSIS_SAFE", "OWNER"),
            ("DEPOSIT_WALLET", "OWNER"),
            ("DEPOSIT_WALLET", "SESSION_KEY"),
        ],
    )
    @pytest.mark.parametrize(
        ("exchange", "token", "version"),
        [
            (PRODUCTION.standard_exchange, TOKEN, "2"),
            (PRODUCTION.neg_risk_exchange, TOKEN, "2"),
            (PRODUCTION.exchange_v3, V3_TOKEN, "3"),
        ],
    )
    def test_it_is_the_eip712_hash_of_the_order(
        self,
        side: str,
        wallet_type: str,
        signer_type: str,
        exchange: str,
        token: str,
        version: str,
    ) -> None:
        from eth_account.messages import encode_typed_data
        from eth_utils.crypto import keccak

        s = sign(
            side=side,
            wallet_type=wallet_type,
            signer_type=signer_type,
            exchange=exchange,
            token=token,
        )
        plain = replace(s, signature_type=0)
        typed = build_order_typed_data(
            NS(
                **{k: getattr(plain, k) for k in plain.__slots__},
                chain_id=PRODUCTION.chain_id,
                exchange_address=exchange,
                protocol_version=version,
            )  # type: ignore[arg-type]
        )
        typed["message"]["signatureType"] = s.signature_type
        m = encode_typed_data(full_message=typed)
        want = "0x" + keccak(b"\x19" + m.version + m.header + m.body).hex()
        assert pm.order_hash(s, PRODUCTION) == want

    @pytest.mark.parametrize("wallet_type", ["EOA", "DEPOSIT_WALLET"])
    def test_a_hash_the_signature_does_not_confirm_is_no_id(
        self, wallet_type: str
    ) -> None:
        other = sign(wallet_type=wallet_type, exchange="0x" + "33" * 20)
        assert pm.order_hash(other, PRODUCTION) is None

    def test_the_id_is_reported_after_signing_and_before_the_send(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        s = sign()
        client = NS(
            environment=ENVIRONMENT,
            create_market_order=lambda **kw: events.append("sign") or s,
        )
        monkeypatch.setattr(pm, "secure_client", lambda: client)
        ok = NS(ok=True, order_id="x", status="matched")
        monkeypatch.setattr(pm, "_post", lambda c, o: events.append("send") or ok)
        pm.place_market_order(
            asset_id=TOKEN,
            side="buy",
            amount=5,
            price_limit=0.5,
            before_send=lambda oid: events.append(str(oid)),
        )
        assert events == ["sign", pm.order_hash(s, PRODUCTION), "send"]

    @pytest.mark.parametrize("at", ["sign", "record"])
    def test_a_failure_before_the_send_is_never_an_unknown_order(
        self, at: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(*_: Any, **__: Any) -> Any:
            raise TransportError("metadata timed out")

        client = NS(
            environment=ENVIRONMENT,
            create_limit_order=broken if at == "sign" else (lambda **kw: sign()),
        )
        monkeypatch.setattr(pm, "secure_client", lambda: client)
        monkeypatch.setattr(pm, "_post", lambda *a: pytest.fail("sent"))
        with pytest.raises(pm.OrderNotSentError) as e:
            pm.place_limit_order(
                asset_id=TOKEN,
                side="buy",
                price=0.5,
                shares=10,
                before_send=broken if at == "record" else None,
            )
        assert orders._definitely_not_placed(e.value)


# --- kill -9 ---------------------------------------------------------------------------

CHILD = r"""
import json, os, signal, sqlite3, sys
from pathlib import Path
home, tests, url, at, action = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
sys.path.insert(0, tests)
from types import SimpleNamespace as NS
from conftest import fresh_live_snapshot
os.environ["PM_BOT_HOME"] = str(home)
import httpx
from polymarket.environments import PRODUCTION as ENVIRONMENT
PRODUCTION = ENVIRONMENT._config
from polymarket.errors import TransportError
from pmbot.db import create_db
from pmbot.polymarket import access, trading as pm
from pmbot.polymarket.public import set_public_client_for_tests
from pmbot.trading import orders
from pmbot.trading.bankroll import Bankroll
import pmbot.risk.exposure as exposure, pmbot.trading.reconcile as rec
from test_paper_depth import req
from test_live_safety import Api, sign

def die():
    os.kill(os.getpid(), signal.SIGKILL)

book = NS(asset_id="yes-asset", timestamp=None,
          bids=[NS(price="0.48", size="1000000")], asks=[NS(price="0.50", size="1000000")])
set_public_client_for_tests(NS(get_order_book=lambda **_: book))
db = create_db(str(home / "bot.db"))

def refresh(d, paper):
    fresh_live_snapshot(d)
    return Bankroll(1000.0, "live")

exposure.live_sources = lambda: ([NS(asset_id="yes-asset", size=20.0, cost_basis=10.0)] if action == "sell" else [], [])
orders.refresh_risk_snapshot = refresh
access.trading_problem = lambda: None
rec.live_buy_block_reason = lambda d, asset: None
rec.live_api = Api(url)
def create(**kw):
    if at == "signing":
        die()
    return sign(side=kw["side"])
pm.secure_client = lambda: NS(environment=ENVIRONMENT, create_market_order=create)

def post(client, signed):
    if at == "before_send":
        die()
    oid = pm.order_hash(signed, PRODUCTION)
    r = httpx.post(url + "/order", json={"id": oid, "side": signed.side, "shares": 20}, trust_env=False).json()
    if at == "after_send":
        die()
    if at == "lost_answer":
        raise TransportError("connection reset")
    n = r["matched"]
    usd, sh = str(n * 0.5), str(n)
    making, taking = (usd, sh) if signed.side == "BUY" else (sh, usd)
    return NS(ok=True, order_id=oid, status="matched", making_amount=making, taking_amount=taking)
pm._post = post

real = orders.record_fill
def record(*a, **k):
    if at == "db_error":
        raise sqlite3.OperationalError("disk I/O error")
    out = real(*a, **k)
    if at == "after_booking":
        die()
    return out
orders.record_fill = record
try:
    out = orders.execute_order(db, req(shares=20, paper=False, action=action))
    print(out.order_status)
except Exception as e:
    print(type(e).__name__, e)
"""


class Exchange:
    """Orders, trades and wallet of one account, over HTTP."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.posts = 0
        self.fill = 1.0  # share of an order that matches at once
        self.settles = True  # does a match reach the wallet?
        self.hides_orders = False  # only the trades show it
        self.held = 0.0
        self.down = False
        me = self

        class H(BaseHTTPRequestHandler):
            def _answer(self, body: Any) -> None:
                raw = json.dumps(body).encode()
                self.send_response(503 if me.down else 200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                o = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                me.posts += 1
                n = o["shares"] * me.fill
                me.orders[o["id"]] = {**o, "matched": n, "at": time.time()}
                if me.settles:
                    me.held += n if o["side"] == "BUY" else -n
                self._answer({"matched": n})

            def do_GET(self) -> None:
                self._answer(
                    {
                        "orders": me.orders,
                        "held": me.held,
                        "hides_orders": me.hides_orders,
                    }
                )

            def log_message(self, *a: Any) -> None:
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(
            target=self.http.serve_forever, args=(0.02,), daemon=True
        ).start()


class Api:
    """What sync reads of it (reconcile.LiveApi)."""

    def __init__(self, url: str) -> None:
        self.url = url

    def _state(self) -> Any:
        r = httpx.get(self.url, trust_env=False)
        r.raise_for_status()
        return r.json()

    def get_order(self, order_id: str) -> Any:
        s = self._state()
        if s["hides_orders"] or order_id not in s["orders"]:
            raise RequestRejectedError("not found", status=404)
        o = s["orders"][order_id]
        done = o["matched"] >= o["shares"]
        return NS(
            status="MATCHED" if done else "CANCELED",  # FAK: the rest is killed
            size_matched=o["matched"],
            original_size=o["shares"],
            price=0.5,
            side=o["side"],
            asset_id="yes-asset",
            created_at=datetime.fromtimestamp(o["at"], UTC),
        )

    def account_trades(self, asset_id: str) -> list[Any]:
        return [
            taker_trade(i, o["matched"], 0.5, o["side"])
            for i, o in self._state()["orders"].items()
            if o["matched"] > 0
        ]

    def open_orders(self) -> list[Any]:
        self._state()
        return []

    def wallet_address(self) -> str:
        return WALLET

    def wallet_positions(self) -> list[Any]:
        held = self._state()["held"]
        return [held_position("yes-asset", held)] if held > 0 else []

    def resolve_market(self, ref: str) -> Any:
        return make_market()


def held_position(asset: str, size: float, value: float | None = None) -> Any:
    cost = size * 0.5
    return NS(
        asset_id=asset,
        size=size,
        avg_price=0.5,
        redeemable=False,
        title="X",
        slug="will-x-happen",
        condition_id="c",
        cost_basis=cost,
        current_value=cost if value is None else value,
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Moves the time sync sees; the database keeps the real one."""
    later = [0]
    monkeypatch.setattr(rec, "now_sec", lambda: now_sec() + later[0])
    return lambda s: later.__setitem__(0, later[0] + s)


@pytest.fixture
def crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    move_home(monkeypatch, tmp_path)
    server = Exchange()

    def run(at: str, action: str = "buy") -> tuple[Exchange, Any, str]:
        if action == "sell":
            server.held = 20.0
            d = create_db(str(tmp_path / "bot.db"))
            sync_live(d, Api(server.url))  # imports what the wallet holds
            d.close()
        p = subprocess.run(
            [
                sys.executable,
                "-c",
                CHILD,
                str(tmp_path),
                str(Path(__file__).parent),
                server.url,
                at,
                action,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        killed = at in ("signing", "before_send", "after_send", "after_booking")
        assert p.returncode == (-signal.SIGKILL if killed else 0), p.stderr
        db = create_db(str(tmp_path / "bot.db"))
        monkeypatch.setattr(rec, "live_api", Api(server.url))
        return server, db, p.stdout

    run.server = server  # type: ignore[attr-defined]
    yield run
    server.http.shutdown()


def live_shares(db: Any) -> float:
    return sum(p["shares"] for p in get_open_positions(db, False))


def last_order(db: Any) -> Any:
    return dict(db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone())


class TestCrash:
    @pytest.mark.parametrize("action", ["buy", "sell"])
    @pytest.mark.parametrize(
        "at", ["after_send", "lost_answer", "db_error", "after_booking"]
    )
    def test_a_sent_order_is_found_by_its_id_and_booked_once(
        self, crash: Any, at: str, action: str
    ) -> None:
        ex, db, _ = crash(at, action)
        o = last_order(db)
        assert o["exchange_order_id"] in ex.orders  # known before the answer
        for _ in range(3):
            sync_live(db)
        o = last_order(db)
        assert o["status"] == "filled" and o["filled_shares"] == 20
        assert ex.posts == 1 and len(fills_for(db, o["id"])) == 1
        assert live_shares(db) == ex.held
        assert not kill_switch_on()

    def test_a_partial_fill_books_what_matched(self, crash: Any) -> None:
        crash.server.fill = 0.4
        ex, db, _ = crash("after_send")
        sync_live(db)
        o = last_order(db)
        assert o["status"] == "cancelled" and o["filled_shares"] == 8
        assert live_shares(db) == ex.held == 8 and ex.posts == 1

    @pytest.mark.parametrize("at", ["signing", "before_send"])
    def test_an_order_that_never_left_is_rejected_after_two_readings(
        self, crash: Any, clock: Any, at: str
    ) -> None:
        ex, db, _ = crash(at)
        assert (last_order(db)["exchange_order_id"] is None) == (at == "signing")
        sync_live(db)
        assert last_order(db)["status"] == "unknown"  # within the grace time
        clock(130)
        sync_live(db)
        sync_live(db)  # at once: the same reading, not a second one
        assert last_order(db)["status"] == "unknown"
        clock(31)
        sync_live(db)
        assert last_order(db)["status"] == "rejected"
        assert ex.posts == 0 and live_shares(db) == 0 and not kill_switch_on()

    def test_an_exchange_that_is_down_settles_nothing(
        self, crash: Any, clock: Any
    ) -> None:
        ex, db, _ = crash("after_send")
        ex.down = True
        for _ in range(3):
            clock(200)
            assert sync_live(db).errors
        assert last_order(db)["status"] == "submitting"
        ex.down = False
        sync_live(db)
        assert last_order(db)["status"] == "filled" and live_shares(db) == 20

    def test_an_order_only_the_trades_show_is_booked(
        self, crash: Any, clock: Any
    ) -> None:
        ex, db, _ = crash("after_send")
        ex.hides_orders = True
        sync_live(db)
        assert live_shares(db) == 20 and last_order(db)["status"] == "filled"

    def test_a_match_that_never_reached_the_wallet_stops_the_account(
        self, crash: Any, clock: Any
    ) -> None:
        ex, db, _ = crash("after_send")
        ex.held = 0.0  # its settlement on chain failed
        sync_live(db)
        clock(3600)  # past the wallet's index lag
        assert sync_live(db).mismatches and not kill_switch_on()
        clock(601)
        sync_live(db)
        assert kill_switch_on()


# --- recovery details, in one process --------------------------------------------------


@pytest.fixture
def ex(monkeypatch: pytest.MonkeyPatch, live_account: Any, stub_book: Any) -> Any:
    stub_book([("0.48", "100000")], [("0.50", "100000")])
    fake = FakeExchange()
    monkeypatch.setattr(rec, "live_api", fake)
    return fake


def answers(monkeypatch: pytest.MonkeyPatch, oid: str | None, reply: Any) -> list[Any]:
    sent: list[Any] = []

    def place(*, before_send: Any, **kw: Any) -> Any:
        before_send(oid)
        sent.append(kw)
        if isinstance(reply, Exception):
            raise reply
        base = {"making_amount": None, "taking_amount": None, "error": None}
        return NS(**{"status": "live", "raw": None, **base, **reply})

    monkeypatch.setattr(orders, "place_limit_order", place)
    return sent


def buy(db: Any, shares: float = 20, **kw: Any) -> Any:
    return execute_order(db, req(paper=False, shares=shares, limit_price=0.5, **kw))


class TestIdMismatch:
    def test_an_order_sent_without_an_id_is_on_record(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers(monkeypatch, None, {"order_id": "0xa"})
        db = create_db(":memory:")
        buy(db)
        assert _audits(db, "ORDER_ID_UNKNOWN") == 1

    def test_the_exchanges_own_id_wins_and_it_is_recorded(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers(monkeypatch, "0xhash", {"order_id": "0xreal"})
        ex.set_order("0xreal", status="LIVE", matched=0, size=20, price=0.5)
        db = create_db(":memory:")
        o = buy(db)
        assert get_order_row(db, o.order_ref)["exchange_order_id"] == "0xreal"
        assert _audits(db, "ORDER_ID_MISMATCH") == 1

    def test_the_same_id_in_other_letters_is_no_mismatch(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers(monkeypatch, "0xab", {"order_id": "0xAB"})
        ex.set_order("0xAB", status="LIVE", matched=0, size=20, price=0.5)
        db = create_db(":memory:")
        buy(db)
        assert _audits(db, "ORDER_ID_MISMATCH") == 0

    def test_a_lost_answer_under_another_id_is_still_found_by_search(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers(monkeypatch, "0xhash", TransportError("timed out"))
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            buy(db)
        ex.set_order("0xreal", status="MATCHED", matched=20, size=20, price=0.5)
        ex.trades = [taker_trade("0xreal", 20, 0.5)]
        sync_live(db)
        o = last_order(db)
        assert o["exchange_order_id"] == "0xreal" and o["status"] == "filled"
        assert _audits(db, "ORDER_ID_MISMATCH") == 1

    def test_an_order_that_shows_up_between_two_reads_is_found(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers(monkeypatch, "0xa", TransportError("timed out"))
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            buy(db)
        real, reads = ex.get_order, []

        def get_order(oid: str) -> Any:
            reads.append(oid)
            if len(reads) == 1:
                raise RequestRejectedError("not found", status=404)
            return real(oid)

        monkeypatch.setattr(ex, "get_order", get_order)
        ex.open = [NS(id="0xa", asset_id="yes-asset")]
        ex.set_order("0xa", status="LIVE", matched=0, size=20, price=0.5)
        sync_live(db)
        assert last_order(db)["status"] == "open"

    def test_an_order_the_exchange_confirmed_is_never_rejected_as_missing(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch, clock: Any
    ) -> None:
        answers(monkeypatch, "0xa", {"order_id": "0xa"})  # then unreadable
        db = create_db(":memory:")
        o = buy(db)
        for _ in range(4):
            clock(500)
            assert sync_live(db).errors
        assert get_order_row(db, o.order_ref)["status"] != "rejected"


class TestStalledSender:
    """`sync` in another process may give an order up while the one that places it is
    still signing (spec/LiveOrder.tla). Such an order must not leave any more."""

    @pytest.fixture
    def place(self, ex: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
        """place(db, during_signing) -> what was sent."""

        def run(db: Any, during_signing: Any, action: str = "buy") -> list[Any]:
            sent: list[Any] = []

            def create(**_: Any) -> Any:
                during_signing()
                return sign()

            def post(_: Any, signed: Any) -> Any:
                sent.append(signed)
                raise TransportError("the answer is lost")

            client = NS(environment=ENVIRONMENT, create_limit_order=create)
            monkeypatch.setattr(pm, "secure_client", lambda: client)
            monkeypatch.setattr(pm, "_post", post)
            with pytest.raises(OrderRejectedError):  # unknown is one of them
                buy(db, action=action)
            return sent

        return run

    @pytest.mark.parametrize("known_id", [True, False])
    def test_an_order_that_sync_gave_up_is_not_sent(
        self, place: Any, clock: Any, monkeypatch: pytest.MonkeyPatch, known_id: bool
    ) -> None:
        if not known_id:
            monkeypatch.setattr(pm, "_known_id", lambda *_: None)
        db = create_db(":memory:")

        def two_syncs() -> None:
            for wait in (130, 31):
                clock(wait)
                sync_live(db)
            assert last_order(db)["status"] == "rejected"

        assert place(db, two_syncs) == []
        assert last_order(db)["status"] == "rejected"

    def test_an_order_older_than_the_grace_time_is_not_sent(
        self, place: Any, clock: Any
    ) -> None:
        db = create_db(":memory:")
        assert place(db, lambda: clock(130)) == []
        assert last_order(db)["status"] == "rejected"

    @pytest.mark.parametrize("grace", [0, 120])
    def test_a_sync_during_a_normal_signing_stops_nothing(
        self, place: Any, clock: Any, grace: int
    ) -> None:
        set_bot_setting("orders.unknown_grace_seconds", grace)
        db = create_db(":memory:")

        def one_sync() -> None:
            clock(20)
            sync_live(db)
            assert last_order(db)["status"] == "unknown"

        assert len(place(db, one_sync)) == 1
        assert last_order(db)["status"] == "unknown"

    @pytest.mark.parametrize("known_id", [True, False])
    def test_a_kill_during_the_signing_stops_a_buy(
        self, place: Any, monkeypatch: pytest.MonkeyPatch, known_id: bool
    ) -> None:
        if not known_id:
            monkeypatch.setattr(pm, "_known_id", lambda *_: None)
        db = create_db(":memory:")
        assert place(db, lambda: engage_kill_switch(wait=0)) == []
        o = last_order(db)
        assert o["status"] == "rejected" and "Kill switch is ON" in o["note"]

    def test_a_kill_during_the_signing_does_not_stop_a_sell(
        self, place: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held = held_position("yes-asset", 20.0)
        monkeypatch.setattr(exposure_mod, "live_sources", lambda: ([held], []))
        db = create_db(":memory:")
        sent = place(db, lambda: engage_kill_switch(wait=0), action="sell")
        assert len(sent) == 1 and last_order(db)["status"] == "unknown"


class TestAllowance:
    """The exchange refuses an order for a missing allowance. The approval can take
    minutes (the SDK polls for up to 200 s), and then the same order is sent again."""

    @pytest.fixture
    def place(self, ex: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
        """place(db, approve) -> the orders posted; the second post gets no answer."""

        def run(db: Any, approve: Any) -> list[Any]:
            posted: list[Any] = []

            def post(_: Any, signed: Any) -> Any:
                posted.append(signed)
                if len(posted) == 1:
                    raise RequestRejectedError(
                        "not enough balance / allowance: the allowance is not enough",
                        status=400,
                    )
                raise TransportError("the answer is lost")

            signed = sign()
            client = NS(environment=ENVIRONMENT, create_limit_order=lambda **_: signed)
            monkeypatch.setattr(pm, "secure_client", lambda: client)
            monkeypatch.setattr(sdk_place, "_post_order_sync", post)
            monkeypatch.setattr(
                sdk_place,
                "_approve_order_if_under_allowance_sync",
                lambda *_: approve(),
            )
            with pytest.raises(OrderRejectedError):  # unknown is one of them
                buy(db)
            return posted

        return run

    def test_an_order_that_sync_gave_up_meanwhile_is_not_sent_again(
        self, place: Any, clock: Any
    ) -> None:
        db = create_db(":memory:")

        def approve() -> bool:
            for wait in (130, 31):
                clock(wait)
                sync_live(db)
            assert last_order(db)["status"] == "rejected"
            return True

        assert len(place(db, approve)) == 1
        assert last_order(db)["status"] == "rejected"

    def test_an_order_past_the_grace_time_is_not_sent_again(
        self, place: Any, clock: Any
    ) -> None:
        db = create_db(":memory:")
        assert len(place(db, lambda: clock(130) or True)) == 1
        assert last_order(db)["status"] == "rejected"

    def test_a_quick_approval_sends_the_same_order_again(
        self, place: Any, clock: Any
    ) -> None:
        db = create_db(":memory:")

        def approve() -> bool:
            clock(20)
            sync_live(db)  # finds nothing yet, which must not stop the order
            return True

        first, second = place(db, approve)
        assert first is second
        o = last_order(db)
        assert o["status"] == "unknown"
        assert o["exchange_order_id"] == pm.order_hash(first, PRODUCTION)

    def test_a_kill_during_the_approval_stops_the_second_send(self, place: Any) -> None:
        db = create_db(":memory:")
        assert len(place(db, lambda: engage_kill_switch(wait=0) or True)) == 1
        o = last_order(db)
        assert o["status"] == "rejected" and "Kill switch is ON" in o["note"]

    def test_a_failed_approval_is_a_rejection_not_an_unknown_order(
        self, place: Any
    ) -> None:
        def approve() -> bool:
            raise TransportError("the relayer does not answer")

        db = create_db(":memory:")
        assert len(place(db, approve)) == 1  # which the exchange refused
        assert last_order(db)["status"] == "rejected"

    def test_a_missing_balance_is_a_rejection(self, place: Any) -> None:
        db = create_db(":memory:")
        assert len(place(db, lambda: False)) == 1
        assert last_order(db)["status"] == "rejected"


def _audits(db: Any, kind: str) -> int:
    sql = "SELECT COUNT(*) FROM audit_log WHERE type = ?"
    return int(db.execute(sql, (kind,)).fetchone()[0])


# --- checked again right before the send -----------------------------------------------


class TestRecheckUnderTheLock:
    def prepared(self, db: Any, asset: str, **kw: Any) -> Any:
        from pmbot.polymarket.types import PmOutcome

        m = make_market(
            id=asset,
            yes=PmOutcome("Yes", asset, 0.5),
            no=PmOutcome("No", asset + "-no", 0.5),
            **kw,
        )
        r = req(paper=False, shares=100, limit_price=0.5)
        return prepare_order(db, replace(r, market=m))

    def commit(self, db: Any, p: Any, sent: list[Any], n: int, why: str) -> None:
        with pytest.raises(CommitRefusedError, match=why) as e:
            commit_prepared(db, p)
        assert e.value.code == "limits_changed"
        assert len(sent) == n
        rows = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        assert rows == n  # a refusal writes nothing

    def test_two_orders_cannot_pass_one_exposure_cap(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_bot_setting("mandate.max_total_exposure", 80)
        sent = answers(monkeypatch, None, {"order_id": "0xa"})
        db = create_db(":memory:")
        a, b = self.prepared(db, "a"), self.prepared(db, "b")  # $50 each
        commit_prepared(db, a)
        self.commit(db, b, sent, 1, "exposure")

    def test_two_orders_cannot_spend_the_same_cash(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.trading.bankroll import Bankroll

        real = orders.refresh_risk_snapshot
        monkeypatch.setattr(
            orders,
            "refresh_risk_snapshot",
            lambda d, p: real(d, p) and Bankroll(80.0, "live"),
        )
        sent = answers(monkeypatch, None, {"order_id": "0xa"})
        db = create_db(":memory:")
        a, b = self.prepared(db, "a"), self.prepared(db, "b")
        commit_prepared(db, a)
        self.commit(db, b, sent, 1, "cash")

    @pytest.mark.parametrize("action", ["buy", "sell"])
    def test_a_token_with_an_unknown_order_gets_no_second_one(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch, action: str
    ) -> None:
        monkeypatch.setattr(
            exposure_mod,
            "live_sources",
            lambda: ([held_position("yes-asset", 50)], []),
        )
        sent = answers(monkeypatch, "0xa", TransportError("timed out"))
        db = create_db(":memory:")
        r = req(paper=False, shares=10, limit_price=0.5, action=action)
        a, b = prepare_order(db, r), prepare_order(db, r)
        with pytest.raises(OrderUnknownError):
            commit_prepared(db, a)
        self.commit(db, b, sent, 1, "unknown outcome")

    @pytest.mark.parametrize(
        ("setting", "market", "why"),
        [
            ("risk.max_positions", {"category": "Other"}, "positions"),
            ("risk.max_per_category", {}, "category"),
            (None, {"neg_risk": True}, "mutually-exclusive"),
        ],
    )
    def test_ai_limits_count_orders_still_on_their_way(
        self,
        ex: Any,
        monkeypatch: pytest.MonkeyPatch,
        setting: str | None,
        market: dict[str, Any],
        why: str,
    ) -> None:
        if setting:
            set_bot_setting(setting, 1)
        sent = answers(monkeypatch, "0xa", TransportError("timed out"))
        db = create_db(":memory:")
        a, b = self.prepared(db, "a"), self.prepared(db, "b", **market)
        with pytest.raises(OrderUnknownError):
            commit_prepared(db, a)
        by_ai = replace(b, req=replace(b.req, source="agent"))
        self.commit(db, by_ai, sent, 1, why)
        commit = pytest.raises(OrderUnknownError)  # by hand it may go
        with commit:
            commit_prepared(db, b)

    def test_an_old_book_is_not_traded_on(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = answers(monkeypatch, None, {"order_id": "0xa"})
        db = create_db(":memory:")
        p = self.prepared(db, "a")
        with pytest.raises(CommitRefusedError, match="old"):
            commit_prepared(db, replace(p, fetched_at=time.time() - 3600))
        assert not sent


# --- may this account trade ------------------------------------------------------------


class TestAccess:
    @pytest.fixture
    def site(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        state = NS(closed_only=False, geo=(200, '{"blocked": false}'))

        def closed() -> bool:
            if isinstance(state.closed_only, Exception):
                raise state.closed_only
            return bool(state.closed_only)

        monkeypatch.setattr(
            access, "secure_client", lambda: NS(get_closed_only_mode=closed)
        )

        def get(url: str, **_: Any) -> Any:
            if isinstance(state.geo, Exception):
                raise state.geo
            code, text = state.geo
            return httpx.Response(code, text=text, request=httpx.Request("GET", url))

        monkeypatch.setattr(access.httpx, "get", get)
        return state

    def test_an_open_account_may_buy(self, site: Any) -> None:
        assert access.trading_problem() is None

    @pytest.mark.parametrize(
        ("field", "value", "why"),
        [
            ("closed_only", True, "closed-only"),
            ("closed_only", TransportError("x"), "cannot be read"),
            ("geo", (200, '{"blocked": true, "country": "XX"}'), "location"),
            ("geo", (200, "{}"), "cannot be read"),
            ("geo", (200, '{"blocked": "false"}'), "cannot be read"),
            ("geo", (200, "<html>"), "cannot be read"),
            ("geo", (403, '{"blocked": false}'), "cannot be read"),
            ("geo", httpx.ConnectTimeout("x"), "cannot be read"),
        ],
    )
    def test_anything_else_may_not(
        self, site: Any, field: str, value: Any, why: str
    ) -> None:
        setattr(site, field, value)
        assert why in str(access.trading_problem())

    def test_it_stops_live_buys_only(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(access, "trading_problem", lambda: "closed-only mode")
        monkeypatch.setattr(
            exposure_mod,
            "live_sources",
            lambda: ([held_position("yes-asset", 50)], []),
        )
        sent = answers(monkeypatch, None, {"order_id": "0xa"})
        db = create_db(":memory:")
        with pytest.raises(OrderRejectedError, match="closed-only"):
            buy(db)
        assert not sent
        assert buy(db, action="sell").ok
        assert execute_order(db, req(shares=20, limit_price=0.5)).ok  # paper


# --- the account stops itself ----------------------------------------------------------


class TestAutomaticKill:
    def stuck(self, db: Any) -> int:
        ref = create_order(
            db,
            {
                "market_id": "501",
                "asset_id": "yes-asset",
                "side": "yes",
                "action": "buy",
                "order_type": "limit",
                "requested_shares": 10,
                "limit_price": 0.5,
                "bound": 0.5,
                "mode": "live",
                "source": "cli",
            },
        )
        update_order(db, ref, status="unknown")
        return ref

    def ambiguous(self, ex: Any) -> None:
        ex.trades = [taker_trade("a", 10, 0.5), taker_trade("b", 10, 0.5)]
        for oid in ("a", "b"):
            ex.set_order(oid, status="MATCHED", matched=10, size=10, price=0.5)

    def test_an_order_unknown_for_ten_minutes(self, ex: Any, clock: Any) -> None:
        db = create_db(":memory:")
        self.stuck(db)
        self.ambiguous(ex)
        sync_live(db)
        clock(590)
        sync_live(db)
        assert not kill_switch_on()
        clock(20)
        r = sync_live(db)
        assert kill_switch_on() and "order #1" in str(r.stopped)
        assert _audits(db, "KILL_SWITCH") == 1
        assert sync_live(db).stopped is None  # on already: not told again

    def test_a_problem_that_went_away_starts_from_zero(
        self, ex: Any, clock: Any
    ) -> None:
        db = create_db(":memory:")
        ref = self.stuck(db)
        self.ambiguous(ex)
        sync_live(db)
        update_order(db, ref, status="rejected")
        clock(400)
        sync_live(db)
        update_order(db, ref, status="unknown")
        clock(400)
        sync_live(db)
        assert not kill_switch_on()

    def test_a_return_after_a_long_absence_is_no_ten_minutes(
        self, ex: Any, clock: Any
    ) -> None:
        db = create_db(":memory:")
        self.stuck(db)
        self.ambiguous(ex)
        clock(86_400)
        sync_live(db)  # the first reading of it
        assert not kill_switch_on()

    @pytest.mark.parametrize("dedicated", [True, False])
    @pytest.mark.parametrize("what", ["order", "position"])
    def test_trading_pmbot_does_not_know(
        self, ex: Any, dedicated: bool, what: str
    ) -> None:
        set_bot_setting("live.dedicated_wallet", dedicated)
        db = create_db(":memory:")
        if what == "order":
            ex.open = [NS(id="theirs", asset_id="yes-asset")]
        else:
            ex.wallet = [held_position("yes-asset", 5)]
            ex.markets = {"will-x-happen": make_market()}
        sync_live(db)
        assert kill_switch_on() == dedicated

    def test_its_own_resting_order_is_known(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_bot_setting("live.dedicated_wallet", True)
        answers(monkeypatch, "0xa", TransportError("timed out"))
        db = create_db(":memory:")
        with pytest.raises(OrderUnknownError):
            buy(db)
        ex.open = [NS(id="0xA", asset_id="yes-asset")]
        ex.set_order("0xa", status="LIVE", matched=0, size=20, price=0.5)
        sync_live(db)
        assert not kill_switch_on()

    @pytest.mark.parametrize(
        ("limit", "value", "on"), [(3, 1.0, True), (5, 1.0, False), (0, 0.0, False)]
    )
    def test_the_total_loss(
        self, ex: Any, limit: float, value: float, on: bool
    ) -> None:
        """10 shares bought for $5, worth `value` now."""
        set_bot_setting("live.max_total_loss", limit)
        db = create_db(":memory:")
        ex.wallet = [held_position("yes-asset", 10, value)]
        ex.markets = {"will-x-happen": make_market()}
        sync_live(db)
        assert kill_switch_on() == on

    @pytest.mark.parametrize("redeemed", [True, False])
    def test_a_settled_loss_counts_once(self, ex: Any, redeemed: bool) -> None:
        """$5 lost at settlement, whether its worthless tokens still show or not."""
        from pmbot.risk.live_guard import total_pnl

        db = create_db(":memory:")
        ex.wallet = [held_position("yes-asset", 10)]
        ex.markets = {"will-x-happen": make_market()}
        sync_live(db)
        db.execute("UPDATE positions SET status = 'settled', settled_outcome = 0")
        assert total_pnl(db, []) == -5
        wallet = [] if redeemed else [held_position("yes-asset", 10, 0.0)]
        assert total_pnl(db, wallet) == -5

    def test_resume_does_not_hide_a_problem_that_lasts(self, ex: Any) -> None:
        set_bot_setting("live.max_total_loss", 3)
        db = create_db(":memory:")
        ex.wallet = [held_position("yes-asset", 10, 1.0)]
        ex.markets = {"will-x-happen": make_market()}
        sync_live(db)
        release_kill_switch()
        sync_live(db)
        assert kill_switch_on()

    def test_an_unread_wallet_is_an_error_not_a_loss(
        self, ex: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_bot_setting("live.max_total_loss", 3)

        def fail() -> Any:
            raise ConnectionError("down")

        monkeypatch.setattr(ex, "wallet_positions", fail)
        db = create_db(":memory:")
        assert sync_live(db).errors and not kill_switch_on()


def test_the_new_settings_end_no_epoch() -> None:
    from pmbot.utils.bot_config import guarded_settings

    assert not {"live.dedicated_wallet", "live.max_total_loss"} & set(
        guarded_settings()
    )
