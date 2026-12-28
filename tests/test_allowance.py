"""`pmbot approve`, and orders that never change an allowance (roadmap v0.14)."""

from __future__ import annotations

import ast
import io
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest
from eth_abi.abi import decode
from polymarket import SecureClient
from polymarket._internal.actions.orders import place as sdk_place
from polymarket._internal.actions.orders.context import resolve_order_exchange_address
from polymarket._internal.eoa.rpc import JsonRpcCallError
from polymarket.environments import PRODUCTION as ENVIRONMENT
from polymarket.errors import (
    RequestRejectedError,
    SigningError,
    TransactionFailedError,
    TransportError,
    UserInputError,
)
from polymarket.errors import TimeoutError as SdkTimeoutError

import pmbot.risk.exposure as exposure_mod
from pmbot.cli.dispatch import RunContext, run_command
from pmbot.cli.parse_args import ArgError, parse_args
from pmbot.commands.approve import handle_approve
from pmbot.db import create_db
from pmbot.polymarket import access, allowance
from pmbot.polymarket import trading as pm
from pmbot.risk.mandate import engage_kill_switch
from pmbot.trading.orders import OrderRejectedError
from test_live_safety import (
    TOKEN,
    V3_TOKEN,
    WALLET,
    buy,
    ex,
    held_position,
    last_order,
    sign,
)

__all__ = ["ex"]  # a fixture

REAL_CHECK = allowance.buy_problem  # `live_account` replaces it

CONFIG = ENVIRONMENT._config
SRC = Path(pm.__file__).resolve().parents[1]
NEVER = (1 << 256) - 1


class Wallet:
    """A client whose wallet lives here: allowances on the chain, and what the
    exchange has cached of them."""

    def __init__(self, wallet_type: str = "DEPOSIT_WALLET") -> None:
        self.wallet = WALLET
        self.environment = ENVIRONMENT
        self.pusd: dict[str, int] = {}
        self.tokens: dict[tuple[str, str], bool] = {}
        self.balance = 180_000_000
        self.held = 0  # of any token, in base units
        self.changes: list[tuple[str, str, Any]] = []
        self.fails: dict[int, Exception] = {}  # the n-th change: what its wait raises
        self.deployed: Any = True
        self.closed = False
        self.refreshed = 0
        self._ctx = NS(
            wallet=WALLET,
            wallet_type=wallet_type,
            environment_config=CONFIG,
            rpc=NS(eth_call_batch=self._batch),
            relayer=NS(get_json=self._relayer),
            api_key=None,
            secure_clob=NS(get_bytes=self._refresh),
        )

    def grant_all(self, dollars: float = 1000) -> Wallet:
        for c in allowance.contracts(CONFIG):
            self.pusd[c.address.lower()] = int(dollars * 1e6)
            self.tokens[(c.token.lower(), c.address.lower())] = True
        return self

    def _relayer(self, path: str, params: Any = None) -> Any:
        assert path == "/deployed"
        if isinstance(self.deployed, Exception):
            raise self.deployed
        return {"deployed": self.deployed}

    def _refresh(self, path: str, params: Any = None) -> bytes:
        self.refreshed += 1
        return b""

    def _batch(self, calls: Any) -> list[str]:
        out = []
        for to, data in calls:
            _, who = decode(["address", "address"], bytes.fromhex(data[10:]))
            if to.lower() == CONFIG.collateral_token.lower():
                v = self.pusd.get(who.lower(), 0)
            else:
                v = int(self.tokens.get((to.lower(), who.lower()), False))
            out.append("0x" + v.to_bytes(32, "big").hex())
        return out

    def get_balance_allowance(self, *, asset_type: str, asset_id: Any = None) -> Any:
        if asset_type == "COLLATERAL":
            return NS(balance=self.balance, allowances=dict(self.pusd))
        allowed = {who: NEVER for (_, who), yes in self.tokens.items() if yes}
        return NS(balance=self.held, allowances=allowed)

    def _change(
        self, what: str, who: str, value: Any, apply: Callable[[], None]
    ) -> Any:
        if self._ctx.wallet_type != "EOA" and self._ctx.api_key is None:
            raise UserInputError("Gasless transactions require a Relayer API Key")
        self.changes.append((what, who.lower(), value))
        error = self.fails.get(len(self.changes))

        def wait() -> Any:
            if error:
                raise error
            apply()

        return NS(transaction_hash="0xt", transaction_id="t", wait=wait)

    def approve_erc20(
        self, *, token_address: str, spender_address: str, amount: Any
    ) -> Any:
        assert token_address == CONFIG.collateral_token
        who = spender_address.lower()
        return self._change(
            "pusd", who, amount, lambda: self.pusd.__setitem__(who, amount)
        )

    def approve_erc1155_for_all(
        self, *, token_address: str, operator_address: str, approved: bool = True
    ) -> Any:
        key = (token_address.lower(), operator_address.lower())
        return self._change(
            "tokens",
            operator_address,
            approved,
            lambda: self.tokens.__setitem__(key, approved),
        )

    def open(self, *, api_key: Any = None, **_: Any) -> Wallet:
        self._ctx.api_key = api_key
        return self

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def wallet(monkeypatch: pytest.MonkeyPatch) -> Wallet:
    w = Wallet()
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "11" * 32)
    monkeypatch.setattr(pm, "_secure", None)
    monkeypatch.setenv("POLYMARKET_RELAYER_API_KEY", "relayer-secret")
    monkeypatch.setenv("POLYMARKET_RELAYER_API_KEY_ADDRESS", WALLET)
    monkeypatch.setattr(SecureClient, "_create", w.open)
    monkeypatch.setattr(
        SecureClient, "create", lambda **_: pytest.fail("this can create a wallet")
    )
    monkeypatch.setattr(access, "trading_problem", lambda *_: None)
    return w


def approve(*flags: str, typed: str | None = None, terminal: bool = True) -> Any:
    def ask(_: str) -> str:
        assert typed is not None, "asked"
        return typed

    db = create_db(":memory:")
    res = handle_approve(
        parse_args(["approve", *flags]), db, interactive=terminal, ask=ask
    )
    res.audits = [r[0] for r in db.execute("SELECT payload FROM audit_log")]  # type: ignore[attr-defined]
    return res


class TestContracts:
    @pytest.mark.parametrize(
        ("token", "neg_risk"), [(TOKEN, False), (TOKEN, True), (V3_TOKEN, False)]
    )
    def test_the_three_cover_every_order(self, token: str, neg_risk: bool) -> None:
        used = resolve_order_exchange_address(CONFIG, asset_id=token, neg_risk=neg_risk)
        c = allowance.contract_for(CONFIG, token, neg_risk)
        assert c.address == used
        assert c in allowance.contracts(CONFIG)
        v3 = token == V3_TOKEN
        assert c.token == (CONFIG.position_manager if v3 else CONFIG.conditional_tokens)

    def test_only_the_approve_command_reaches_a_grant(self) -> None:
        grants = {"approve_erc20", "approve_erc1155_for_all", "set_pusd", "set_tokens"}
        grants |= {"setup_trading_approvals", "post_order_with_allowance_recovery_sync"}
        grants |= {"_approve_order_if_under_allowance_sync"}
        found: dict[str, set[str]] = {}
        for f in SRC.rglob("*.py"):
            for n in ast.walk(ast.parse(f.read_text("utf-8"))):
                name = getattr(n, "attr", None) or getattr(n, "id", None)
                if isinstance(n, ast.alias):
                    name = n.name
                if name in grants:
                    found.setdefault(f.relative_to(SRC).as_posix(), set()).add(name)
        assert found == {
            "polymarket/allowance.py": {"approve_erc20", "approve_erc1155_for_all"},
            "commands/approve.py": {"set_pusd", "set_tokens"},
        }


class TestView:
    def test_it_shows_and_changes_nothing(self, wallet: Wallet) -> None:
        wallet.grant_all(12)
        res = approve(terminal=False)
        assert res.data["wallet"] == WALLET and res.data["balance"] == 180
        assert [r["pusd"] for r in res.data["contracts"]] == [12, 12, 12]
        assert all(r["tokens"] for r in res.data["contracts"])
        assert CONFIG.standard_exchange in res.human and "$12.00" in res.human
        assert not wallet.changes and not res.audits

    def test_an_unlimited_allowance_is_named(self, wallet: Wallet) -> None:
        wallet.pusd[CONFIG.standard_exchange.lower()] = NEVER
        res = approve("--json", terminal=False)
        assert res.data["contracts"][0]["unlimited"] is True
        assert res.data["contracts"][0]["pusd"] is None
        assert "unlimited" in res.human


class TestNoWallet:
    @pytest.mark.parametrize("flags", [(), ("--amount", "5"), ("--revoke",)])
    @pytest.mark.parametrize("deployed", [False, OSError("relayer down")])
    def test_it_stops_and_creates_nothing(
        self, wallet: Wallet, flags: tuple[str, ...], deployed: Any
    ) -> None:
        wallet.deployed = deployed
        with pytest.raises(pm.NoWalletError) as e:
            approve(*flags)
        assert WALLET in str(e.value) and wallet.closed and not wallet.changes
        assert ("does not create one" in str(e.value)) is (deployed is False)
        assert pm._secure is None  # nothing else goes on with that client

    def test_an_eoa_is_its_own_wallet(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eoa = Wallet("EOA")
        eoa.deployed = False
        monkeypatch.setattr(SecureClient, "_create", eoa.open)
        assert approve().data["wallet_type"] == "EOA"

    def test_the_location_check_uses_the_same_client(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Any] = []
        monkeypatch.setattr(access, "trading_problem", seen.append)
        approve("--amount", "5", typed="5")
        assert seen == [wallet]


class TestRelayerKey:
    """The relayer sends the transactions of every wallet but an EOA, for a key only."""

    @pytest.fixture
    def no_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("POLYMARKET_RELAYER_API_KEY")
        monkeypatch.delenv("POLYMARKET_RELAYER_API_KEY_ADDRESS")

    @pytest.mark.parametrize("flags", [("--amount", "5"), ("--revoke",)])
    def test_without_one_it_stops_before_the_question(
        self, wallet: Wallet, no_key: None, flags: tuple[str, ...]
    ) -> None:
        with pytest.raises(pm.TradingNotConfiguredError, match="RELAYER_API_KEY"):
            approve(*flags)  # asking would fail the test
        assert not wallet.changes and wallet.closed

    def test_the_plain_view_needs_none_and_sends_none(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        approve()
        assert wallet._ctx.api_key is None
        monkeypatch.delenv("POLYMARKET_RELAYER_API_KEY")
        approve()

    def test_an_eoa_needs_none(
        self, wallet: Wallet, no_key: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eoa = Wallet("EOA")
        monkeypatch.setattr(SecureClient, "_create", eoa.open)
        assert approve("--amount", "5", typed="5").exit_code == 0

    @pytest.mark.parametrize("address", ["", "relayer-secret"])
    def test_a_half_set_one_is_named_without_its_value(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch, address: str
    ) -> None:
        monkeypatch.setenv("POLYMARKET_RELAYER_API_KEY_ADDRESS", address)
        with pytest.raises(pm.TradingNotConfiguredError, match="KEY_ADDRESS") as e:
            approve("--amount", "5")
        assert "relayer-secret" not in str(e.value)

    def test_no_other_command_gets_it(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the key, the client of any command could deploy a wallet."""
        approve("--amount", "5", typed="5")
        assert pm._secure is None and wallet.closed
        made: list[dict[str, Any]] = []
        monkeypatch.setattr(
            SecureClient, "create", lambda **kw: made.append(kw) or object()
        )
        pm.secure_client()
        assert made and "api_key" not in made[0]

    def test_a_client_of_the_chat_is_not_reused(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = Wallet()
        monkeypatch.setattr(pm, "_secure", old)
        assert approve("--amount", "5", typed="5").exit_code == 0
        assert pm._secure is old and not old.changes and not old.closed


class TestGrant:
    def test_tokens_first_then_the_amount(self, wallet: Wallet) -> None:
        res = approve("--amount", "200", typed="200")
        kinds = [(what, value) for what, _, value in wallet.changes]
        assert kinds == [("tokens", True)] * 3 + [("pusd", 200_000_000)] * 3
        assert [r["pusd"] for r in res.data["contracts"]] == [200] * 3
        assert res.exit_code == 0 and len(res.audits) == 12  # sent, and its outcome

    def test_the_question_shows_contracts_amounts_and_the_sum(
        self, wallet: Wallet
    ) -> None:
        asked: list[str] = []
        args = parse_args(["approve", "--amount=200"])
        db = create_db(":memory:")
        handle_approve(
            args, db, interactive=True, ask=lambda q: asked.append(q) or "no"
        )
        for c in allowance.contracts(CONFIG):
            assert c.address in asked[0]
        assert "$0.00 → $200.00" in asked[0] and "$600.00" in asked[0]
        assert not wallet.changes

    def test_the_word_to_type_is_the_whole_amount(self, wallet: Wallet) -> None:
        asked: list[str] = []
        args = parse_args(["approve", "--amount", "123456.78"])
        handle_approve(
            args,
            create_db(":memory:"),
            interactive=True,
            ask=lambda q: asked.append(q) or "no",
        )
        assert "Type 123456.78 to" in asked[0]

    def test_a_chat_fed_from_a_pipe_is_no_terminal(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("sys.stdin", io.StringIO("200\n"))
        ctx = RunContext(db=create_db(":memory:"), interactive=True)  # as the chat does
        with pytest.raises(ArgError, match="terminal"):
            run_command(parse_args(["approve", "--amount", "200"]), ctx)
        assert not wallet.changes

    def test_what_is_there_is_not_granted_again(self, wallet: Wallet) -> None:
        wallet.grant_all(200)
        res = approve("--amount", "200")  # not even asked
        assert not wallet.changes and "Nothing to change" in res.human

    def test_an_amount_replaces_an_unlimited_one(self, wallet: Wallet) -> None:
        wallet.grant_all()
        wallet.pusd[CONFIG.standard_exchange.lower()] = NEVER
        approve("--amount", "200.5", typed="$200.50")
        assert set(wallet.pusd.values()) == {200_500_000}

    @pytest.mark.parametrize("typed", ["", "y", "yes", "2000", "revoke"])
    def test_anything_else_typed_changes_nothing(
        self, wallet: Wallet, typed: str
    ) -> None:
        res = approve("--amount", "200", typed=typed)
        assert not wallet.changes and "Nothing was changed" in res.human

    @pytest.mark.parametrize("change", [("--amount", "200"), ("--revoke",)])
    @pytest.mark.parametrize("extra", ["--yes", "--json", None])
    def test_it_needs_a_person_at_a_terminal(
        self, wallet: Wallet, change: tuple[str, ...], extra: str | None
    ) -> None:
        flags = (*change, extra) if extra else change
        with pytest.raises(ArgError, match="terminal"):
            approve(*flags, terminal=extra is not None)
        assert not wallet.changes

    @pytest.mark.parametrize(
        "flags",
        [
            ("--amount", "0"),
            ("--amount", "-5"),
            ("--amount", "0.001"),
            ("--amount", "max"),
            ("--amount", "1e30"),  # a limit in name only
            ("--amount", "5", "--revoke"),
            ("--amount", "5", "--paper"),
            ("200",),
        ],
    )
    def test_bad_arguments(self, wallet: Wallet, flags: tuple[str, ...]) -> None:
        with pytest.raises(ArgError):
            approve(*flags)
        assert not wallet.changes

    def test_a_blocked_account_may_revoke_but_not_grant(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wallet.grant_all()
        monkeypatch.setattr(access, "trading_problem", lambda *_: "closed-only mode")
        with pytest.raises(RuntimeError, match="closed-only"):
            approve("--amount", "5")
        assert not wallet.changes
        approve("--revoke", typed="revoke")
        assert len(wallet.changes) == 6

    def test_the_kill_switch_stops_neither(self, wallet: Wallet) -> None:
        engage_kill_switch(wait=0)
        approve("--amount", "5", typed="5")
        approve("--revoke", typed="revoke")
        assert len(wallet.changes) == 12

    @pytest.mark.parametrize("n", range(1, 7))
    def test_a_failure_stops_the_rest_and_never_leaves_buys_without_sells(
        self, wallet: Wallet, n: int
    ) -> None:
        wallet.fails = {n: TransactionFailedError("reverted")}
        res = approve("--amount", "5", typed="5")
        assert res.exit_code == 1 and len(wallet.changes) == n
        assert "failed" in res.human
        for r in res.data["contracts"]:
            assert r["tokens"] or not r["pusd"]

    @pytest.mark.parametrize(
        "error",
        [
            UserInputError("no key"),
            SigningError("x"),
            RequestRejectedError("bad key", status=401),
        ],
    )
    def test_what_never_left_failed(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        def refuse(**_: Any) -> Any:
            raise error

        monkeypatch.setattr(wallet, "approve_erc1155_for_all", refuse)
        res = approve("--amount", "5", typed="5")
        assert res.exit_code == 1 and "failed" in res.human
        assert "not known" not in res.human
        assert any('"state": "failed"' in a for a in res.audits)

    @pytest.mark.parametrize(
        ("method", "message", "says"),
        [
            # An EOA without POL: the node refuses the transaction.
            ("eth_sendRawTransaction", "Insufficient funds for gas * price", "failed"),
            ("eth_estimateGas", "execution reverted", "failed"),  # before the send
            ("eth_sendRawTransaction", "already known", "not known"),  # it is there
        ],
    )
    def test_a_refusal_of_the_node(
        self,
        wallet: Wallet,
        monkeypatch: pytest.MonkeyPatch,
        method: str,
        message: str,
        says: str,
    ) -> None:
        def refuse(**_: Any) -> Any:
            raise JsonRpcCallError(method, -32000, message, None)

        monkeypatch.setattr(wallet, "approve_erc1155_for_all", refuse)
        res = approve("--amount", "5", typed="5")
        assert res.exit_code == 1 and f"tokens: {says} (" in res.human.replace(
            "outcome ", ""
        )

    @pytest.mark.parametrize("stage", ["send", "wait"])
    @pytest.mark.parametrize(
        "error", [TransportError("lost"), RequestRejectedError("x", status=503)]
    )
    def test_what_may_have_left_is_not_known(
        self,
        wallet: Wallet,
        monkeypatch: pytest.MonkeyPatch,
        stage: str,
        error: Exception,
    ) -> None:
        def lose(**_: Any) -> Any:
            raise error

        if stage == "send":
            monkeypatch.setattr(wallet, "approve_erc1155_for_all", lose)
        else:
            wallet.fails = {1: error}
        assert "not known" in approve("--amount", "5", typed="5").human

    def test_a_refused_question_about_a_sent_one_is_not_known(
        self, wallet: Wallet
    ) -> None:
        wallet.fails = {1: RequestRejectedError("not found", status=404)}
        assert "not known" in approve("--amount", "5", typed="5").human

    def test_no_answer_is_not_known_and_never_done(self, wallet: Wallet) -> None:
        wallet.fails = {1: SdkTimeoutError("200s")}
        res = approve("--amount", "5", typed="5")
        assert res.exit_code == 1 and "not known" in res.human
        assert any('"state": "unknown"' in a for a in res.audits)
        assert not res.data["contracts"][0]["tokens"]


class TestRevoke:
    def test_buys_first_then_the_tokens(self, wallet: Wallet) -> None:
        wallet.grant_all()
        res = approve("--revoke", typed="revoke")
        kinds = [(what, value) for what, _, value in wallet.changes]
        assert kinds == [("pusd", 0)] * 3 + [("tokens", False)] * 3
        assert not any(r["pusd"] or r["tokens"] for r in res.data["contracts"])

    def test_a_failure_does_not_keep_the_others(self, wallet: Wallet) -> None:
        wallet.grant_all()
        wallet.fails = {1: TransactionFailedError("reverted")}
        res = approve("--revoke", typed="revoke")
        assert len(wallet.changes) == 6 and res.exit_code == 1


# --- orders ----------------------------------------------------------------------------


@pytest.fixture
def trade(ex: Any, wallet: Wallet, monkeypatch: pytest.MonkeyPatch) -> Any:
    """trade(db, action, reply) -> (orders posted, the error)."""
    monkeypatch.setattr(pm, "_secure", wallet)
    monkeypatch.setattr(allowance, "buy_problem", REAL_CHECK)
    monkeypatch.setattr(
        exposure_mod,
        "live_sources",
        lambda: ([held_position("yes-asset", 20.0)], []),
    )
    posted: list[Any] = []
    wallet.create_limit_order = lambda **_: sign()  # type: ignore[attr-defined]

    def run(action: str = "buy", reply: Exception | None = None) -> Any:
        def post(_: Any, signed: Any) -> Any:
            posted.append(signed)
            if reply:
                raise reply
            return NS(ok=True, order_id="0xa", status="live")

        monkeypatch.setattr(sdk_place, "_post_order_sync", post)
        db = create_db(":memory:")
        try:
            buy(db, action=action)
        except OrderRejectedError as e:
            return posted, str(e), db
        return posted, "", db

    return run


def refusal() -> Exception:
    return RequestRejectedError(
        "not enough balance / allowance: the allowance is not enough", status=400
    )


class TestBeforeABuy:
    def test_enough_of_both_lets_it_through(self, trade: Any, wallet: Wallet) -> None:
        wallet.grant_all()
        posted, error, _ = trade()
        assert len(posted) == 1 and not error

    def test_a_token_never_held_is_read_from_the_chain(
        self, trade: Any, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What the exchange says of a token nobody held is not known."""
        wallet.grant_all()
        read = wallet.get_balance_allowance

        def money_only(*, asset_type: str, asset_id: Any = None) -> Any:
            assert asset_type == "COLLATERAL"
            return read(asset_type=asset_type)

        monkeypatch.setattr(wallet, "get_balance_allowance", money_only)
        posted, error, _ = trade()
        assert len(posted) == 1 and not error

    def test_an_exchange_without_a_refresh_is_read_anyway(
        self, wallet: Wallet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(pm, "_secure", wallet)
        status = [404]

        def refresh(path: str, params: Any = None) -> bytes:
            raise RequestRejectedError("x", status=status[0])

        wallet._ctx.secure_clob.get_bytes = refresh
        assert "$0.00" in str(REAL_CHECK(TOKEN, False, 10))
        status[0] = 500
        assert "cannot be read" in str(REAL_CHECK(TOKEN, False, 10))

    @pytest.mark.parametrize("missing", ["pusd", "tokens", "unreadable", "no chain"])
    def test_a_missing_one_stops_it_before_any_row(
        self, trade: Any, wallet: Wallet, missing: str
    ) -> None:
        wallet.grant_all()
        if missing == "pusd":
            wallet.pusd = dict.fromkeys(wallet.pusd, 9_990_000)  # it needs $10
        elif missing == "tokens":
            wallet.tokens = {}
        elif missing == "no chain":
            wallet._ctx.rpc.eth_call_batch = lambda _: 1 / 0
        else:
            wallet.get_balance_allowance = lambda **_: 1 / 0  # type: ignore
        posted, error, db = trade()
        assert not posted and not wallet.changes
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
        want = {
            "pusd": "$9.99",
            "tokens": "could not be sold",
            "unreadable": "cannot be read",
            "no chain": "cannot be read",
        }
        assert want[missing] in error and "pmbot approve" in error

    def test_exactly_enough_is_enough(self, wallet: Wallet) -> None:
        wallet.grant_all(55)
        pm._secure = wallet
        assert 0.55 * 100 > 55  # in floating point
        assert REAL_CHECK(TOKEN, False, 0.55 * 100) is None

    def test_a_cached_shortage_is_read_again(self, trade: Any, wallet: Wallet) -> None:
        def refresh(path: str, params: Any = None) -> bytes:
            assert path.startswith("/balance-allowance/update")
            wallet.grant_all()
            return b""

        wallet._ctx.secure_clob.get_bytes = refresh
        assert len(trade()[0]) == 1

    def test_a_sell_is_never_checked(self, trade: Any, wallet: Wallet) -> None:
        wallet.get_balance_allowance = lambda **_: 1 / 0  # type: ignore[method-assign]
        assert len(trade("sell")[0]) == 1


class TestAfterARefusal:
    """One send, no grant, `rejected`; only a missing allowance suggests a grant."""

    @pytest.mark.parametrize("action", ["buy", "sell"])
    @pytest.mark.parametrize(
        ("money", "allowed", "says", "advises"),
        [
            (True, False, "allowance", True),
            (False, True, "short", False),
            (False, False, "short", True),
            (True, True, "not known", False),
        ],
    )
    def test_the_cause_is_read_before_any_advice(
        self,
        trade: Any,
        wallet: Wallet,
        monkeypatch: pytest.MonkeyPatch,
        action: str,
        money: bool,
        allowed: bool,
        says: str,
        advises: bool,
    ) -> None:
        monkeypatch.setattr(allowance, "buy_problem", lambda *_: None)
        wallet.balance = 180_000_000 if money else 4_000_000
        wallet.held = 20_000_000 if money else 4_000_000
        if allowed:
            wallet.grant_all()
        posted, error, db = trade(action, refusal())
        assert len(posted) == 1 and not wallet.changes
        assert last_order(db)["status"] == "rejected"
        assert says in error
        assert ("approve --amount" in error) is advises

    def test_an_unreadable_cause_is_not_guessed(
        self, trade: Any, wallet: Wallet
    ) -> None:
        wallet.get_balance_allowance = lambda **_: 1 / 0  # type: ignore[method-assign]
        posted, error, db = trade("sell", refusal())
        assert len(posted) == 1 and last_order(db)["status"] == "rejected"
        assert "not enough balance" in error and "approve --amount" not in error

    def test_another_refusal_reads_nothing(self, trade: Any, wallet: Wallet) -> None:
        wallet.get_balance_allowance = lambda **_: pytest.fail("read")  # type: ignore
        _, error, _ = trade("sell", RequestRejectedError("bad tick", status=400))
        assert "bad tick" in error
