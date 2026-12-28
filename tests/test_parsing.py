from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from polymarket.errors import RequestRejectedError, TransportError

from conftest import make_market
from pmbot.cli.parse_args import (
    ArgError,
    parse_args,
    parse_price_input,
    parse_trade_args,
)
from pmbot.llm.providers import assert_provider_configured, resolve_provider
from pmbot.polymarket.input import MarketRef, looks_like_market_ref, parse_market_ref
from pmbot.polymarket.normalize import market_probability, normalize_book
from pmbot.research.parse import parse_research_json


class TestParseArgs:
    def test_no_args_is_chat(self) -> None:
        assert parse_args([]).command == "chat"

    def test_flags_and_aliases(self) -> None:
        a = parse_args(["status", "--json", "--paper", "--min-edge", "7", "--limit=5"])
        assert a.command == "portfolio"
        assert a.json and a.paper
        assert a.min_edge == pytest.approx(0.07)
        assert a.limit == 5

    def test_cancel_all_flag(self) -> None:
        a = parse_args(["cancel", "--all"])
        assert a.command == "cancel" and a.all and not a.positionals
        assert not parse_args(["cancel", "abc"]).all

    def test_sync_command(self) -> None:
        a = parse_args(["sync", "--json"])
        assert a.command == "sync" and a.json
        with pytest.raises(ArgError):
            parse_args(["sync", "--nope"])

    def test_execution_command(self) -> None:
        a = parse_args(["execution", "--live", "--days", "7", "--limit", "3", "--json"])
        assert a.command == "execution" and a.paper is False and a.json
        assert a.days == 7 and a.limit == 3
        assert parse_args(["execution"]).paper is None  # both modes
        with pytest.raises(ArgError):
            parse_args(["execution", "--mode", "x", "--nope"])

    def test_arb_scan_command(self) -> None:
        a = parse_args(["arb-scan", "fed-decision", "--limit", "20", "--json"])
        assert a.command == "arb-scan" and a.positionals == ["fed-decision"]
        assert a.limit == 20 and a.json
        assert parse_args(["arb-scan"]).limit is None  # the command's default
        with pytest.raises(ArgError):
            parse_args(["arb-scan", "--nope"])

    def test_evidence_and_its_read(self) -> None:
        assert not parse_args(["evidence", "--json"]).read
        a = parse_args(["evidence", "--read"])
        assert a.command == "evidence" and a.read

    def test_arb_scan_interval_and_arb_report(self) -> None:
        a = parse_args(["arb-scan", "--interval", "60", "--json"])
        assert a.command == "arb-scan" and a.interval == 60 and a.json
        r = parse_args(["arb-report", "--days", "3", "--limit", "5"])
        assert r.command == "arb-report" and r.days == 3 and r.limit == 5
        with pytest.raises(ArgError):
            parse_args(["arb-report", "--nope"])

    def test_memory_command(self) -> None:
        a = parse_args(
            [
                "memory",
                "some-market",
                "--category",
                "Sports",
                "--as-of",
                "2026-06-01",
                "--json",
            ]
        )
        assert a.command == "memory" and a.positionals == ["some-market"]
        assert a.category == "Sports" and a.as_of == 1780272000 and a.json
        assert parse_args(["memory"]).as_of is None  # now
        with pytest.raises(ArgError):
            parse_args(["memory", "--as-of", "soon"])

    def test_fee_check_command(self) -> None:
        a = parse_args(["fee-check", "--limit", "20", "--json"])
        assert a.command == "fee-check" and a.limit == 20 and a.json
        assert parse_args(["fee-check"]).limit is None  # the command's default
        with pytest.raises(ArgError):
            parse_args(["fee-check", "--nope"])

    def test_approve_command(self) -> None:
        a = parse_args(["approve", "--amount", "200.5"])
        assert a.command == "approve" and a.amount == 200.5 and not a.revoke
        assert parse_args(["approve", "--revoke"]).revoke
        assert parse_args(["approve"]).amount is None  # the plain view
        with pytest.raises(ArgError):
            parse_args(["approve", "--amount", "max"])

    def test_notify_command(self) -> None:
        a = parse_args(["notify", "--test", "--json"])
        assert a.command == "notify" and a.test and a.json
        assert not parse_args(["notify"]).test

    def test_unknown_flag_or_command(self) -> None:
        with pytest.raises(ArgError):
            parse_args(["search", "--nope"])
        with pytest.raises(ArgError):
            parse_args(["frobnicate"])

    def test_review_shadow_and_record(self) -> None:
        a = parse_args(["review", "--shadow", "--record", "--refresh"])
        assert (a.command, a.shadow, a.record, a.refresh) == (
            "review",
            True,
            True,
            True,
        )
        assert parse_args(["review", "--paper"]).shadow is False

    def test_trade_args_any_order(self) -> None:
        t = parse_trade_args(parse_args(["buy", "slug-a", "10", "no", "42"]))
        assert (t.ref, t.shares, t.price, t.side) == ("slug-a", 10, 0.42, "no")
        t = parse_trade_args(parse_args(["sell", "slug-a", "3.333"]))
        assert (t.ref, t.shares, t.price, t.side) == ("slug-a", 3.33, None, "yes")

    def test_price_input(self) -> None:
        assert parse_price_input("0.37") == 0.37
        assert parse_price_input("37") == 0.37
        assert parse_price_input("37¢") == 0.37
        with pytest.raises(ArgError):
            parse_price_input("150")


class TestMarketRef:
    def test_event_and_market_url(self) -> None:
        r = parse_market_ref(
            "https://polymarket.com/event/fed-decision/fed-cuts-25bps?tid=1"
        )
        assert r == MarketRef(
            "url",
            url="https://polymarket.com/event/fed-decision/fed-cuts-25bps",
            event_slug="fed-decision",
            market_slug="fed-cuts-25bps",
        )

    def test_localized_url_without_protocol(self) -> None:
        r = parse_market_ref("polymarket.com/es/event/some-event")
        assert r.kind == "url" and r.event_slug == "some-event"

    def test_condition_id_numeric_id_slug(self) -> None:
        assert parse_market_ref("0x" + "A" * 64).kind == "conditionId"
        assert parse_market_ref("12345") == MarketRef("id", value="12345")
        assert parse_market_ref("Will-BTC-Hit-100k") == MarketRef(
            "slug", value="will-btc-hit-100k"
        )

    def test_search_heuristics(self) -> None:
        assert not looks_like_market_ref("crypto")
        assert not looks_like_market_ref("bitcoin price 2027")
        assert looks_like_market_ref("will-btc-hit-100k")


class TestNormalize:
    def test_book_resorted_best_first(self) -> None:
        # The CLOB sends bids ascending and asks descending: best levels LAST.
        b = normalize_book(
            NS(
                asset_id="a",
                timestamp=None,
                bids=[NS(price="0.40", size="10"), NS(price="0.45", size="5")],
                asks=[NS(price="0.60", size="10"), NS(price="0.52", size="5")],
            )
        )
        assert b.best_bid == 0.45
        assert b.best_ask == 0.52
        assert b.spread == 0.07
        assert b.mid == pytest.approx(0.485)

    def test_market_probability(self) -> None:
        assert market_probability(make_market(best_bid=0.4, best_ask=0.44)) == 0.42
        assert (
            market_probability(
                make_market(best_bid=0.2, best_ask=0.6, last_trade_price=0.33)
            )
            == 0.33
        )


VALID = {
    "probability_yes": 0.62,
    "confidence": "moderate",
    "evidence_grade": "B",
    "base_rate": "x",
    "summary": "s",
    "resolution_notes": "r",
    "drivers": [{"claim": "c", "direction": "yes", "impact": "high"}],
    "catalysts": [],
    "sources": [{"title": "t", "url": "https://e.com"}],
}


class TestResearchParse:
    def test_fenced_json(self) -> None:
        assert (
            parse_research_json(
                f"Here:\n```json\n{json.dumps(VALID)}\n```"
            ).probability_yes
            == 0.62
        )

    def test_percent_and_clamp(self) -> None:
        assert (
            parse_research_json(
                json.dumps({**VALID, "probability_yes": 62})
            ).probability_yes
            == 0.62
        )
        assert (
            parse_research_json(
                json.dumps({**VALID, "probability_yes": 1})
            ).probability_yes
            == 0.99
        )

    def test_invalid_shape_rejected(self) -> None:
        with pytest.raises(ValueError):
            parse_research_json(json.dumps({**VALID, "confidence": "certain"}))


def test_provider_routing() -> None:
    assert resolve_provider("claude-sonnet-5-6").id == "anthropic"
    assert resolve_provider("gpt-5.4").id == "openai"
    assert resolve_provider("gemini-2.5-pro").id == "google"
    assert resolve_provider("grok-4").id == "xai"
    assert resolve_provider("ollama:qwen3").model == "qwen3"


def test_a_model_of_the_removed_openrouter_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never sent to OpenAI, which takes every name without a known prefix."""
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    with pytest.raises(RuntimeError, match="OpenRouter .*pmbot config model"):
        assert_provider_configured("openrouter/meta/llama")


class TestLookupFailures:
    """A network failure must not read as "no such market"."""

    def _stub(self, get_market: object) -> None:
        from pmbot.polymarket import public

        def missing(**_: object) -> object:
            raise RequestRejectedError("slug not found", status=404)

        public.set_public_client_for_tests(NS(get_market=get_market, get_event=missing))

    @pytest.fixture(autouse=True)
    def _no_search(self, monkeypatch: pytest.MonkeyPatch) -> object:
        from pmbot.polymarket import public

        monkeypatch.setattr(
            public, "search_events", lambda q, limit=20, closed=False: []
        )
        yield
        public.set_public_client_for_tests(None)

    def test_transient_failure_is_retried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.polymarket import public

        calls: list[int] = []
        raw, m = NS(), make_market(slug="val-game2")

        def flaky(**_: object) -> object:
            calls.append(1)
            if len(calls) == 1:
                raise TransportError("connection reset")
            return raw

        self._stub(flaky)
        monkeypatch.setattr(public, "normalize_market", lambda x: m)
        assert public.resolve_market("val-game2") is m
        assert len(calls) == 2

    @pytest.mark.parametrize(
        "err",
        [
            TransportError("connection reset"),
            RequestRejectedError("bad gateway", status=502),
            TimeoutError("read timed out"),
        ],
    )
    def test_persistent_failure_is_not_not_found(self, err: Exception) -> None:
        from pmbot.cli.json_out import error_code
        from pmbot.polymarket import public

        def down(**_: object) -> object:
            raise err

        self._stub(down)
        with pytest.raises(public.MarketLookupError, match="did not answer") as info:
            public.resolve_market("val-tl1-gm-2026-12-19-game2")
        assert error_code(info.value) == "UPSTREAM_UNAVAILABLE"

    def test_real_not_found_stays_not_found(self) -> None:
        from pmbot.polymarket import public

        def missing(**_: object) -> object:
            raise RequestRejectedError("slug not found", status=404)

        self._stub(missing)
        with pytest.raises(public.MarketNotFoundError, match="No Polymarket"):
            public.resolve_market("val-tl1-gm-2026-12-19-game9")


class TestPrivateKeyValidation:
    def test_placeholder_or_malformed_key_disables_live(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.utils.env import has_trading_keys, private_key_problem

        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0xyour-private-key")
        assert not has_trading_keys()
        problem = private_key_problem()
        assert (
            problem and "placeholder" in problem and "your-private-key" not in problem
        )
        monkeypatch.setenv(
            "POLYMARKET_PRIVATE_KEY", "0x" + "ab" * 31
        )  # 62 hex chars: too short
        assert not has_trading_keys()
        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "ab" * 32)
        assert has_trading_keys() and private_key_problem() is None
        monkeypatch.setenv(
            "POLYMARKET_PRIVATE_KEY", "ab" * 32
        )  # without 0x is accepted
        assert has_trading_keys()
        monkeypatch.delenv("POLYMARKET_PRIVATE_KEY")
        assert not has_trading_keys() and private_key_problem() is None

    def test_no_usable_key_defaults_to_paper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a wallet the bot is research + paper only: commands, the
        analyze trade offer and the agent must not default to LIVE."""
        from pmbot.cli.dispatch import paper_for
        from pmbot.utils.env import default_paper_mode

        monkeypatch.delenv("PM_BOT_PAPER", raising=False)
        for key in ("0xyour-private-key", None):
            if key is None:
                monkeypatch.delenv("POLYMARKET_PRIVATE_KEY", raising=False)
            else:
                monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", key)
            assert default_paper_mode()
            assert paper_for(parse_args(["analyze", "some-market"])) is True
            # An explicit --live is still honoured (and then refused by the key check).
            assert paper_for(parse_args(["buy", "m", "1", "--live"])) is False
        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "ab" * 32)
        monkeypatch.setenv("PM_BOT_LIVE", "true")
        assert not default_paper_mode()
        assert paper_for(parse_args(["analyze", "some-market"])) is False
        monkeypatch.setenv("PM_BOT_PAPER", "true")
        assert paper_for(parse_args(["analyze", "some-market"])) is True

    def test_live_is_opt_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A usable key alone never makes orders live: that needs PM_BOT_LIVE
        (or --live), and PM_BOT_PAPER=true still wins over it."""
        from pmbot.cli.dispatch import paper_for
        from pmbot.utils.env import default_paper_mode, live_opt_in_notice

        monkeypatch.delenv("PM_BOT_PAPER", raising=False)
        monkeypatch.delenv("PM_BOT_LIVE", raising=False)
        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0x" + "ab" * 32)
        assert default_paper_mode()
        assert paper_for(parse_args(["buy", "m", "1"])) is True
        assert paper_for(parse_args(["buy", "m", "1", "--live"])) is False
        notice = live_opt_in_notice()
        assert notice and "PM_BOT_LIVE" in notice
        # A pre-opt-in setup (`PM_BOT_PAPER=false`) is no longer an opt-in.
        monkeypatch.setenv("PM_BOT_PAPER", "false")
        assert default_paper_mode() and live_opt_in_notice()
        for value in ("1", "true", "YES"):
            monkeypatch.setenv("PM_BOT_LIVE", value)
            assert not default_paper_mode()
            assert live_opt_in_notice() is None
        monkeypatch.setenv("PM_BOT_LIVE", "false")
        assert default_paper_mode()
        monkeypatch.setenv("PM_BOT_LIVE", "true")
        monkeypatch.setenv("PM_BOT_PAPER", "true")
        assert default_paper_mode() and live_opt_in_notice() is None
        monkeypatch.delenv("PM_BOT_PAPER")
        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0xyour-private-key")
        assert default_paper_mode() and live_opt_in_notice() is None

    def test_invalid_key_gives_hypothetical_bankroll(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pmbot.db import create_db
        from pmbot.trading.bankroll import get_bankroll

        monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "0xyour-private-key")
        assert get_bankroll(create_db(":memory:"), False).source == "hypothetical"


class TestPrefixSlugs:
    def test_ellipsis_is_stripped(self) -> None:
        from pmbot.polymarket.input import parse_market_ref

        assert (
            parse_market_ref("what-price-will-bitcoin-hit-in-dece…").value
            == "what-price-will-bitcoin-hit-in-dece"
        )
        assert parse_market_ref("will-x-hap...").value == "will-x-hap"

    def test_prefix_resolves_unique_event_and_reports_ambiguity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from conftest import make_market
        from pmbot.polymarket import public
        from pmbot.polymarket.types import PmEvent

        def missing(**_: object) -> object:
            raise RequestRejectedError("slug not found", status=404)

        def ev(slug: str, market_slug: str) -> PmEvent:
            return PmEvent(
                id=slug,
                slug=slug,
                title=slug,
                description=None,
                category=None,
                end_date=None,
                active=True,
                closed=False,
                volume=0,
                volume_24h=0,
                liquidity=0,
                markets=[make_market(slug=market_slug)],
            )

        events = [
            ev("what-price-will-bitcoin-hit-in-december-2026", "bitcoin-150k-dec"),
            ev("what-price-will-bitcoin-hit-in-2026", "bitcoin-200k-2026"),
        ]
        public.set_public_client_for_tests(
            SimpleNamespace(get_market=missing, get_event=missing)
        )
        monkeypatch.setattr(
            public, "search_events", lambda q, limit=20, closed=False: events
        )
        try:
            assert (
                public.resolve_event("what-price-will-bitcoin-hit-in-dece…").slug
                == "what-price-will-bitcoin-hit-in-december-2026"
            )
            assert (
                public.resolve_market("what-price-will-bitcoin-hit-in-dec").slug
                == "bitcoin-150k-dec"
            )
            with pytest.raises(public.MarketNotFoundError, match="several"):
                public.resolve_event("what-price-will-bitcoin-hit-in")
            with pytest.raises(public.MarketNotFoundError, match="No Polymarket"):
                public.resolve_event("nothing-like-this")
        finally:
            public.set_public_client_for_tests(None)


def test_backtest_mode_ab() -> None:
    assert parse_args(["backtest", "--mode", "ab", "--days", "90"]).mode == "ab"
    assert parse_args(["backtest", "--mode", "AB"]).mode == "ab"


def test_backtest_mode_ab_record() -> None:
    a = parse_args(["backtest", "--mode", "ab", "--record"])
    assert a.mode == "ab" and a.record


def test_run_paper_and_status() -> None:
    a = parse_args(["run", "--paper", "--interval", "30"])
    assert a.command == "run" and a.paper is True and a.interval == 30
    assert parse_args(["run", "--status", "--json"]).status
