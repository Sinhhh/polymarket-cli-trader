"""Net Kelly: AI BUYs are sized on the edge net of the taker fee, level by level,
with the fee schedule checked against the SDK's own formula and the CLOB's own
parameters. No gross fallback, and no fixed haircut."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from typing import Any

import pytest

from conftest import make_market
from pmbot.polymarket import clob_fees
from pmbot.polymarket.clob_fees import fee_schedule_mismatch as real_mismatch
from pmbot.polymarket.types import NO_FEES, BookLevel, FeeParams
from pmbot.risk.kelly import UNKNOWN_FEE_REASON, kelly_core, kelly_on_books
from pmbot.trading.execution import walk_buy
from pmbot.trading.fees import fee_per_share, fill_fee, match_fee

FEES = FeeParams(rate=0.05)


def books(**over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "model_prob": 0.6,
        "yes_asks": [BookLevel(0.5, 100000)],
        "no_asks": [BookLevel(0.52, 100000)],
        "bankroll": 1000,
        "multiplier": 1.0,
        "max_position_pct": 1.0,
        "min_edge": 0.01,
        "fee": FEES,
    }
    return {**kw, **over}


def core(**over: Any) -> Any:
    kw = books(**over)
    yes = kw.pop("yes_asks")
    no = kw.pop("no_asks")
    return kelly_core(
        yes_ask=yes[0].price if yes else None, no_ask=no[0].price if no else None, **kw
    )


class TestSdkFeeSemantics:
    """pmbot's fee per share must be the SDK's: `adjust_buy_amount_for_fees`
    shrinks a capped spend M to M / (1 + eff/p), so eff = p × (M/ret − 1)."""

    @pytest.mark.parametrize("rate", [0.02, 0.05, 0.1])
    @pytest.mark.parametrize("exponent", [1, 2])
    @pytest.mark.parametrize("p", [0.05, 0.1, 0.25, 0.5, 0.7, 0.9, 0.95])
    def test_fee_per_share_matches_the_sdk(
        self, rate: float, exponent: int, p: float
    ) -> None:
        from polymarket._internal.actions.orders.market import (
            adjust_buy_amount_for_fees,
        )
        from polymarket._internal.actions.orders.market_data import PlatformFeeInfo

        price = Decimal(str(p))
        info = PlatformFeeInfo(rate=Decimal(str(rate)), exponent=Decimal(exponent))
        amount, max_spend = Decimal(100), Decimal(100)  # spend capped: fee is netted
        ret = adjust_buy_amount_for_fees(
            amount=amount, price=price, max_spend=max_spend, fee=info
        )
        sdk_eff = float(price * (max_spend / ret - 1))
        fees = FeeParams(rate=rate, exponent=exponent)
        assert fee_per_share(fees, p) == pytest.approx(sdk_eff, rel=1e-9, abs=1e-12)
        # the matched fee of `amount` USDC bought at p is (amount / p) × eff
        shares = float(amount / price)
        assert match_fee(fees, shares=shares, price=p) == pytest.approx(
            shares * sdk_eff, abs=1e-5
        )


class TestNetKellyMath:
    def test_a_single_deep_level_is_the_closed_form_on_the_net_cost(self) -> None:
        k = kelly_on_books(**books())
        c = 0.5 + fee_per_share(FEES, 0.5)
        full = (0.6 - c) / (1 - c)  # Kelly fraction for a $1 payoff at cost c
        assert k.side == "yes" and k.fraction == pytest.approx(full, rel=1e-3)
        assert k.shares == pytest.approx(full * 1000 / c, abs=0.02)
        assert core().fraction == pytest.approx(full)
        assert core().shares == pytest.approx(k.shares, abs=0.02)

    def test_zero_rate_is_the_gross_result(self) -> None:
        zero = kelly_on_books(**books(fee=FeeParams(rate=0.0)))
        free = kelly_on_books(**books(fee=NO_FEES))
        assert zero.shares == free.shares and zero.fee == 0
        assert zero.executable_edge == pytest.approx(0.1)
        assert zero.gross_edge == pytest.approx(zero.executable_edge)
        assert core(fee=NO_FEES).fraction == pytest.approx((0.6 - 0.5) / 0.5)

    def test_not_a_fixed_haircut(self) -> None:
        """The fee changes the size by a different factor at different prices."""

        def ratio(q: float, p: float) -> float:
            asks = [BookLevel(p, 1_000_000)]
            net = kelly_on_books(**books(model_prob=q, yes_asks=asks, no_asks=[]))
            gross = kelly_on_books(
                **books(model_prob=q, yes_asks=asks, no_asks=[], fee=NO_FEES)
            )
            assert net.shares > 0
            return net.shares / gross.shares

        assert abs(ratio(0.6, 0.5) - ratio(0.2, 0.1)) > 0.03  # ≈ 0.876 vs 0.918

    def test_a_level_with_gross_edge_but_no_net_edge_is_not_bought(self) -> None:
        asks = [BookLevel(0.5, 50), BookLevel(0.55, 100000)]
        kw = books(yes_asks=asks, no_asks=[], min_edge=0.03)
        gross = kelly_on_books(**{**kw, "fee": NO_FEES})
        net = kelly_on_books(**kw)
        # 0.55 is 5pp gross: 3.76pp net of a 5% fee, 2.53pp net of a 10% fee
        heavy = kelly_on_books(**{**kw, "fee": FeeParams(rate=0.1)})
        assert gross.levels_used == 2 and gross.shares > 50
        assert net.levels_used == 2  # 3.76pp net still clears 3pp
        assert heavy.levels_used == 1 and heavy.shares <= 50  # 2.5pp net does not
        assert heavy.limit_price == 0.5

    def test_the_side_is_chosen_on_the_net_edge(self) -> None:
        fees = FeeParams(rate=0.1)
        kw = books(
            yes_asks=[BookLevel(0.53, 100000)], no_asks=[BookLevel(0.3301, 100000)]
        )
        # gross: YES 7pp vs NO 6.99pp; net: YES 4.5pp vs NO 4.78pp
        assert kelly_on_books(**{**kw, "fee": NO_FEES}).side == "yes"
        assert kelly_on_books(**{**kw, "fee": fees}).side == "no"

    def test_edge_dollars_and_fee_are_net(self) -> None:
        asks = [BookLevel(0.5, 300), BookLevel(0.51, 300), BookLevel(0.52, 100000)]
        k = kelly_on_books(**books(yes_asks=asks, no_asks=[]))
        est = walk_buy(asks, k.shares, max_price=k.limit_price)
        fee = fill_fee(FEES, [(s, p, "taker") for s, p in est.matches]).fee
        assert fee is not None and k.fee == pytest.approx(fee)
        assert k.dollars == pytest.approx(est.gross_cost + fee, abs=0.01)
        assert k.executable_edge == pytest.approx(
            0.6 - (est.gross_cost + fee) / k.shares
        )
        assert k.gross_edge == pytest.approx(0.6 - est.gross_vwap)  # type: ignore[operator]
        assert k.fee_per_share == pytest.approx(fee / k.shares, abs=1e-6)

    def test_the_position_cap_includes_the_fee(self) -> None:
        k = kelly_on_books(**books(max_position_pct=0.1))
        assert k.dollars <= 100 + 0.01
        assert k.shares * 0.5 < 100  # the notional alone is below the cap

    def test_kelly_core_dollars_include_the_fee(self) -> None:
        k = core()
        assert k.fee == pytest.approx(match_fee(FEES, shares=k.shares, price=0.5))
        assert k.dollars == pytest.approx(k.shares * 0.5 + k.fee, abs=0.01)


class TestUnknownFee:
    def test_no_size_and_no_gross_fallback(self) -> None:
        for k in (kelly_on_books(**books(fee=None)), core(fee=None)):
            assert k.shares == 0 and k.dollars == 0
            assert k.skipped_reason == UNKNOWN_FEE_REASON
            assert k.fee_source == "unknown" and k.fee_per_share is None
            assert k.gross_edge == pytest.approx(0.1)


class TestClobFeeCheck:
    @pytest.fixture(autouse=True)
    def _real(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(clob_fees, "fee_schedule_mismatch", real_mismatch)

    def clob(self, monkeypatch: pytest.MonkeyPatch, fee: Any) -> None:
        def read(cid: str) -> FeeParams:
            if isinstance(fee, Exception):
                raise fee
            return fee  # type: ignore[no-any-return]

        monkeypatch.setattr(clob_fees, "clob_fee_params", read)

    def test_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clob(monkeypatch, FeeParams(rate=0.05))
        assert real_mismatch(make_market(fee=FEES)) is None

    def test_mismatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clob(monkeypatch, FeeParams(rate=0.05, exponent=2))
        assert "differs" in (real_mismatch(make_market(fee=FEES)) or "")

    def test_unavailable_is_a_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clob(monkeypatch, RuntimeError("boom"))
        assert "unavailable" in (real_mismatch(make_market(fee=FEES)) or "")

    def test_zero_rates_agree_whatever_the_exponent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.clob(monkeypatch, FeeParams(rate=0.0, exponent=0.0))
        assert real_mismatch(make_market(fee=NO_FEES)) is None

    def test_unknown_or_unaddressable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clob(monkeypatch, FEES)
        assert "unknown" in (real_mismatch(make_market(fee=None)) or "")
        assert "condition id" in (
            real_mismatch(make_market(fee=FEES, condition_id="")) or ""
        )

    def test_reads_the_clob_market_fd_field_through_the_sdk(self) -> None:
        from pmbot.polymarket.public import set_public_client_for_tests

        paths: list[str] = []

        def get_json(path: str, **_: Any) -> Any:
            paths.append(path)
            return {"fd": {"r": 0.05, "e": 1}}

        set_public_client_for_tests(NS(_ctx=NS(clob=NS(get_json=get_json))))
        try:
            got = clob_fees.clob_fee_params("0x" + "ab" * 32)
        finally:
            set_public_client_for_tests(None)
        assert got == FeeParams(rate=0.05, exponent=1.0)
        assert paths == ["/clob-markets/0x" + "ab" * 32]
