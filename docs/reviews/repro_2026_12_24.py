"""Each test PASSES when the defect (or the refutation) named in it is observed."""
from __future__ import annotations
import json, os, subprocess, sys, threading, textwrap
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS
from datetime import UTC, datetime, timedelta
import pytest
import pmbot.trading.reconcile as rec
import pmbot.trading.orders as orders
from conftest import make_market
from pmbot.db import create_db
from pmbot.db.repo import get_open_positions
from pmbot.trading.ledger import create_order, get_order_row, record_fill
from pmbot.utils import bot_config as bc
from test_reconcile import FakeExchange


def mk_order(db, **over):
    o = dict(market_id="501", slug="s", question="q", category="c", event_id="77", asset_id="yes-asset",
             side="yes", action="buy", order_type="limit", requested_shares=10.0, limit_price=0.5, bound=0.5,
             mode="live", source="cli", model_prob=None, market_prob=None)
    o.update(over)
    ref = create_order(db, o)
    db.execute("UPDATE orders SET exchange_order_id=?, status='open' WHERE id=?", ("x1", ref))
    return ref


def race(tmp_path, matched_a, matched_b):
    path = str(tmp_path / "l.db")
    d0 = create_db(path)
    ref = mk_order(d0)
    record_fill(d0, ref, fill_id="x1:5.000000", shares=5, price=0.5, price_source="t")
    gate = threading.Barrier(2)
    a_done = threading.Event()

    class Api(FakeExchange):
        def __init__(self, m, first):
            super().__init__(); self.first = first
            self.set_order("x1", status="LIVE", matched=m, size=10, price=0.5)
        def get_order(self, oid):
            gate.wait(5)                      # both have already read filled_shares=5
            if not self.first: a_done.wait(5)  # B books after A
            return super().get_order(oid)

    def run(m, first):
        db = create_db(path)
        rec.reconcile_order(db, ref, Api(m, first))
        if first: a_done.set()

    ts = [threading.Thread(target=run, args=(matched_a, True)), threading.Thread(target=run, args=(matched_b, False))]
    [t.start() for t in ts]; [t.join() for t in ts]
    return get_order_row(d0, ref)["filled_shares"], get_open_positions(d0, False)[0]["shares"]


def test_race_same_total_is_NOT_double_booked(tmp_path):
    assert race(tmp_path, 8, 8) == (8, 8)


def test_race_different_totals_double_books(tmp_path):
    got = race(tmp_path, 8, 10)
    print("exchange=10 ledger=", got)
    assert got == (13, 13)


def test_failed_order_read_then_wallet_import_doubles_position():
    db = create_db(":memory:")
    ref = mk_order(db)
    api = FakeExchange()
    api.wallet = [NS(asset_id="yes-asset", size=8.0, avg_price=0.5, title="q", slug="s", condition_id="c", redeemable=False)]
    api.markets["s"] = make_market()
    rec.sync_live(db, api)                       # get_order fails, wallet is imported anyway
    assert get_open_positions(db, False)[0]["shares"] == 8
    api.set_order("x1", status="LIVE", matched=8, size=10, price=0.5)
    r = rec.sync_live(db, api)                   # now the fill is booked on top
    got = get_open_positions(db, False)[0]["shares"]
    print("wallet=8 ledger=", got, "mismatches=", r.mismatches, "pending=", r.pending)
    assert got == 16


def test_two_syncs_import_same_wallet_position_twice(tmp_path):
    path = str(tmp_path / "l.db"); d0 = create_db(path)
    gate = threading.Barrier(2)
    class Api(FakeExchange):
        def resolve_market(self, ref):
            gate.wait(5); return make_market()
    def run():
        api = Api()
        api.wallet = [NS(asset_id="yes-asset", size=8.0, avg_price=0.5, title="q", slug="s", condition_id="c", redeemable=False)]
        rec.sync_live(create_db(path), api)
    ts = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    rows = get_open_positions(d0, False)
    print([r["shares"] for r in rows])
    assert sum(r["shares"] for r in rows) == 16


@pytest.mark.parametrize("touch,slip", [(0.20, 0.02), (0.03, 0.02), (0.05, 0.10)])
def test_market_buy_sends_dollars_priced_at_bound(monkeypatch, live_account, stub_book, touch, slip):
    sent = {}
    def fake(**kw):
        sent.update(kw); raise RuntimeError("stop")
    monkeypatch.setattr(orders, "place_market_order", fake)
    stub_book([(str(round(touch - 0.01, 2)), "100000")], [(str(touch), "100000")])
    with pytest.raises(orders.OrderRejectedError):
        orders.execute_order(create_db(":memory:"), orders.OrderRequest(make_market(), "yes", "buy", 10, False, "cli", slippage=slip))
    at_touch = sent["amount"] / touch
    print(f"asked 10 shares; amount=${sent['amount']} buys {at_touch:.2f} shares if filled at touch {touch}")
    assert at_touch > 10


def test_sell_beyond_local_basis_is_silently_dropped():
    db = create_db(":memory:")
    b = mk_order(db, requested_shares=5); record_fill(db, b, fill_id="b", shares=5, price=0.4, price_source="t")
    s = create_order(db, dict(market_id="501", slug="s", question="q", category="c", event_id="77", asset_id="yes-asset",
        side="yes", action="sell", order_type="limit", requested_shares=8.0, limit_price=0.6, bound=0.6,
        mode="live", source="cli", model_prob=None, market_prob=None))
    f = record_fill(db, s, fill_id="s", shares=8, price=0.6, price_source="t")
    assert f.realized_pnl == pytest.approx(1.0)   # 5 shares only; the other 3 vanish
    assert db.execute("select count(*) from audit_log").fetchone()[0] == 0


def test_coerce_accepts_absurd_values_but_rejects_ture():
    for k, v in [("risk.max_drawdown", "10"), ("risk.max_edge", "2"), ("mandate.max_total_exposure", "-1"), ("research.daily_limit", "-5"), ("risk.max_position_pct", "50")]:
        bc.coerce_setting(k, v)
    with pytest.raises(ValueError):
        bc.coerce_setting("mandate.kill_switch", "ture")


def test_hand_edited_ture_disables_kill_switch():
    bc._config_file().write_text(json.dumps({"mandate.kill_switch": "ture"})); bc.reset_bot_config_cache()
    assert bc.bool_setting("mandate.kill_switch") is False


def test_corrupt_config_turns_kill_switch_off():
    bc.set_bot_setting("mandate.kill_switch", True)
    bc._config_file().write_text('{"mandate.kill_switch": tr'); bc.reset_bot_config_cache()
    assert bc.bool_setting("mandate.kill_switch") is False


def other_process(code):
    subprocess.run([sys.executable, "-c", code], check=True, env=os.environ)


def test_kill_from_another_process_is_ignored_by_running_process():
    bc.reset_bot_config_cache()
    assert bc.bool_setting("mandate.kill_switch") is False
    other_process("from pmbot.risk.mandate import engage_kill_switch as k; k()")
    from pmbot.risk.mandate import check_mandate
    d = check_mandate(create_db(":memory:"), action="buy", shares=10, price=0.5, paper=True)
    print(d)
    assert d.allowed


def test_running_process_overwrites_and_reverts_the_kill_switch():
    bc.reset_bot_config_cache(); bc.bool_setting("mandate.kill_switch")
    other_process("from pmbot.risk.mandate import engage_kill_switch as k; k()")
    bc.set_bot_setting("scan.limit", 10)            # unrelated change in the old process
    assert json.loads(bc._config_file().read_text())["mandate.kill_switch"] is False


def test_concurrent_buys_pass_the_exposure_cap(tmp_path, monkeypatch, stub_book):
    bc.set_bot_setting("mandate.max_total_exposure", 60)
    stub_book([("0.48", "100000")], [("0.50", "100000")])
    path = str(tmp_path / "p.db"); d0 = create_db(path)
    gate = threading.Barrier(2); real = orders.measure_exposure
    def slow(db, paper):
        x = real(db, paper); gate.wait(5); return x
    monkeypatch.setattr(orders, "measure_exposure", slow)
    out = []
    def run():
        out.append(orders.execute_order(create_db(path), orders.OrderRequest(make_market(), "yes", "buy", 80, True, "cli")))
    ts = [threading.Thread(target=run) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    total = sum(p["shares"] * p["avg_price"] for p in get_open_positions(d0, True))
    print("cap=60 exposure=", total, len(out))
    assert total > 60


def test_scan_cache_only_alerts_from_stale_report(monkeypatch):
    import pmbot.commands.scan as scan
    db = create_db(":memory:")
    m = make_market()
    db.execute("insert into research_reports (market_id,question,provider,model,model_prob,confidence,evidence_grade,market_prob_at,drivers_json,catalysts_json,sources_json,raw_json,created_at,expires_at)"
               " values ('501','q','p','m',0.7,'moderate','B',0.5,'[]','[]','[]','{}',1,2)")
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: [m])
    r = scan.run_scan(db, limit=5, min_edge=0.05, min_liquidity=0, cache_only=True)
    assert r.rows and db.execute("select count(*) from alerts").fetchone()[0] == 1
    assert not hasattr(r.rows[0], "stale_reason")
    from pmbot.research import get_research
    assert get_research(db, m, cache_only=True).stale_reason == "expired"   # get_research does keep it


def test_alert_fires_even_when_net_edge_is_none(monkeypatch):
    import pmbot.commands.scan as scan
    db = create_db(":memory:")
    db.execute("insert into research_reports (market_id,question,provider,model,model_prob,confidence,evidence_grade,market_prob_at,drivers_json,catalysts_json,sources_json,raw_json,created_at,expires_at)"
               " values ('501','q','p','m',0.7,'moderate','B',0.5,'[]','[]','[]','{}',1,9999999999)")
    monkeypatch.setattr(scan, "list_top_markets", lambda **_: [make_market(fee=None)])
    r = scan.run_scan(db, limit=5, min_edge=0.05, min_liquidity=0, cache_only=True)
    assert r.rows[0].net_edge is None and db.execute("select count(*) from alerts").fetchone()[0] == 1


def test_fetch_page_text_reaches_loopback_through_redirect(monkeypatch):
    for k in ("HTTP_PROXY","HTTPS_PROXY","http_proxy","https_proxy","ALL_PROXY","all_proxy"): monkeypatch.delenv(k, raising=False)
    from pmbot.research.web_search import fetch_page_text
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/r":
                self.send_response(302); self.send_header("Location", "/secret"); self.end_headers()
            else:
                self.send_response(200); self.end_headers(); self.wfile.write(b"INTERNAL-SECRET")
        def log_message(self, *a): pass
    s = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start()
    assert fetch_page_text(f"http://127.0.0.1:{s.server_port}/r") == "INTERNAL-SECRET"
    s.shutdown()


def test_watch_scan_dies_on_one_api_error(monkeypatch):
    import pmbot.commands.watch as w
    calls = []
    def boom(*a, **k): calls.append(1); raise ConnectionError("blip")
    monkeypatch.setattr(w, "run_scan", boom)
    with pytest.raises(ConnectionError):
        w.handle_watch(NS(scan=True, interval=1, limit=None, min_edge=None, min_liquidity=None, dry_run=False, category=None, json=True), create_db(":memory:"), threading.Event())
    assert calls == [1]
