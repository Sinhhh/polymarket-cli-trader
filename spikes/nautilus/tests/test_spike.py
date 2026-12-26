"""Run: python -m pytest spikes/nautilus/tests -q   (no Nautilus needed)."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import common  # noqa: E402
import compare  # noqa: E402
import run  # noqa: E402
from book import Book  # noqa: E402

BIDS = [[0.40, 100.0], [0.39, 50.0]]
ASKS = [[0.42, 100.0], [0.43, 50.0]]


# --- start-up checks ---------------------------------------------------------


def problems(env, tmp_path, needs_home=True, real=None):
    return common.env_problems(
        env, needs_home=needs_home, cwd=tmp_path, real_home=real or tmp_path / "real"
    )


def test_an_unlisted_variable_is_refused_by_name_only(tmp_path):
    out = problems({"PATH": "x", "SOME_TOKEN": "s3cret"}, tmp_path, needs_home=False)
    assert any("SOME_TOKEN" in p for p in out)
    assert "s3cret" not in " ".join(out)


def test_pmbot_home_is_required_only_where_pmbot_is_imported(tmp_path):
    assert problems({}, tmp_path)
    assert problems({}, tmp_path, needs_home=False) == []


def test_the_real_pmbot_home_is_refused_through_a_symlink(tmp_path):
    real = tmp_path / "user"
    (real / ".polymarket-bot").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real / ".polymarket-bot")
    out = problems({"PM_BOT_HOME": str(link)}, tmp_path, real=real)
    assert any("real" in p for p in out)


def test_a_used_folder_without_the_marker_is_refused(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {"PM_BOT_HOME": str(home)}
    assert problems(env, tmp_path) == []
    (home / "bot.db").write_text("x")
    assert problems(env, tmp_path)
    (home / common.MARKER).write_text("")
    assert problems(env, tmp_path) == []


@pytest.mark.parametrize("where", ["cwd", "home", "pmbot"])
def test_a_dotenv_file_is_refused(tmp_path, where):
    dirs = {k: tmp_path / k for k in ("cwd", "home", "pmbot")}
    for d in dirs.values():
        d.mkdir()
    (dirs["pmbot"] / common.MARKER).write_text("")
    (dirs[where] / ".env").write_text("A=b")
    env = {"HOME": str(dirs["home"]), "PM_BOT_HOME": str(dirs["pmbot"])}
    out = common.env_problems(
        env, needs_home=True, cwd=dirs["cwd"], real_home=tmp_path / "real"
    )
    assert any(".env" in p for p in out)


def test_the_launcher_environment_passes_its_own_checks(tmp_path):
    parent = {
        "PATH": "/bin",
        "ANTHROPIC_API_KEY": "k",
        "POLYMARKET_PRIVATE_KEY": "k",
        "SSL_CERT_FILE": "/ca",
    }
    for needs_home in (True, False):
        env = run.child_env(parent, tmp_path, proxy="http://x", needs_home=needs_home)
        assert "ANTHROPIC_API_KEY" not in env and "POLYMARKET_PRIVATE_KEY" not in env
        assert problems(env, tmp_path / "home", needs_home=needs_home) == []


def test_the_spike_names_no_execution_client_or_order_method():
    banned = ("ExecutionClient", "submit_order", "add_exec_client", "SecureClient")
    banned += ("add_simulated_exec", "PositionClient", "SessionKey", "place_order")
    for f in HERE.glob("*.py"):
        # check_nautilus.py: simulated fills, for the fee row only
        allowed = {"submit_order"} if f.name == "check_nautilus.py" else set()
        names = {
            n.id if isinstance(n, ast.Name) else getattr(n, "attr", "")
            for n in ast.walk(ast.parse(f.read_text()))
        } | {
            a.name
            for n in ast.walk(ast.parse(f.read_text()))
            if isinstance(n, ast.ImportFrom)
            for a in n.names
        }
        for name in names:
            assert not any(b in name for b in banned if b not in allowed), (f, name)


# --- writer ------------------------------------------------------------------


def test_the_writer_stops_at_its_size_limit(tmp_path):
    w = common.Writer(tmp_path, "sdk", max_bytes=500)
    with pytest.raises(common.Full):
        for i in range(5000):
            w.write("heartbeat", n=i)
    assert sum(f.stat().st_size for f in tmp_path.glob("sdk-*")) <= 600


def test_the_size_limit_counts_files_from_before_a_restart(tmp_path):
    (tmp_path / "sdk-1.jsonl.gz").write_bytes(b"x" * 1000)
    w = common.Writer(tmp_path, "sdk", max_bytes=500)
    with pytest.raises(common.Full):
        w.write("heartbeat")


def test_a_killed_writer_loses_no_finished_row(tmp_path):
    w = common.Writer(tmp_path, "sdk")
    for i in range(20):
        w.write("heartbeat", n=i)
    # Not closed: this is what `kill -9` leaves, plus a torn tail.
    f = next(tmp_path.glob("sdk-*"))
    f.write_bytes(f.read_bytes() + b"\x12\x34")
    second = common.Writer(tmp_path, "sdk")
    second.write("heartbeat", n=20)
    rows, _ = compare.read(tmp_path, "sdk")
    assert [r["n"] for r in rows] == list(range(21))


def test_trim_keeps_five_levels_and_enough_depth():
    thin = [[0.01, 1.0]] * 9 + [[0.02, 5000.0], [0.03, 1.0]]
    assert len(common.trim(thin)) == 10
    assert len(common.trim([[0.5, 100.0]] * 9)) == 5


# --- book builder ------------------------------------------------------------


def book(seq=("e", 10), ts=1000):
    b = Book()
    b.snapshot(BIDS, ASKS, seq, ts)
    return b


def test_updates_in_order_change_the_book():
    b = book()
    assert b.change("BUY", 0.41, 10.0, ("e", 11), 1001)
    assert b.change("BUY", 0.40, 0.0, ("e", 12), 1002)
    assert b.valid and b.bids() == [[0.41, 10.0], [0.39, 50.0]]


def test_a_gap_makes_the_book_invalid_until_a_snapshot():
    b = book()
    assert not b.change("BUY", 0.41, 10.0, ("e", 12), 1001)
    assert not b.valid
    assert not b.change("BUY", 0.41, 10.0, ("e", 13), 1002)
    b.snapshot(BIDS, ASKS, ("e", 13), 1003)
    assert b.valid


def test_a_new_epoch_makes_the_book_invalid():
    b = book()
    b.change("BUY", 0.41, 10.0, ("f", 11), 1001)
    assert not b.valid


def test_a_repeated_update_is_ignored():
    b = book()
    b.change("BUY", 0.41, 10.0, ("e", 10), 1001)
    assert b.valid and b.bids()[0] == [0.40, 100.0]


def test_an_older_snapshot_does_not_replace_a_newer_book():
    b = book()
    b.change("BUY", 0.41, 10.0, ("e", 11), 1001)
    b.snapshot(BIDS, ASKS, ("e", 10), 1000)
    assert b.bids()[0] == [0.41, 10.0]


def test_the_first_sequence_is_adopted_after_an_unsequenced_snapshot():
    b = book(seq=None)
    b.change("SELL", 0.41, 5.0, ("e", 7), 999)  # already inside the snapshot
    assert b.asks()[0] == [0.42, 100.0]
    b.change("SELL", 0.41, 5.0, ("e", 50), 1001)
    assert b.valid and b.asks()[0] == [0.41, 5.0]
    b.change("SELL", 0.41, 6.0, ("e", 52), 1002)
    assert not b.valid


def test_a_missing_sequence_after_one_was_seen_is_a_gap():
    b = book()
    b.change("BUY", 0.41, 10.0, None, 1001)
    assert not b.valid


# --- comparison --------------------------------------------------------------

T0 = 1_000_000


def rest(t, bids=BIDS, asks=ASKS, asset="a", took=100, book_ts=None):
    return {
        "source": "rest",
        "kind": "book",
        "asset_id": asset,
        "rest_request_ts_ms": t,
        "rest_receive_ts_ms": t + took,
        "rest_book_ts_ms": book_ts,
        "bids": bids,
        "asks": asks,
    }


def line(t, kind="book", bids=BIDS, asks=ASKS, asset="a", **kw):
    out = {"source": "s", "kind": kind, "asset_id": asset, "ts_recv_ms": t, **kw}
    if kind == "book":
        out.update(bids=bids, asks=asks, ts_event_ms=t)
    return out


def beats(start, end):
    return [line(t, "heartbeat", asset=None) for t in range(start, end + 1, 10_000)]


def score(rests, stream, faults=(), ticks=None):
    return compare.score(rests, stream, list(faults), ticks or {"a": 0.01})


def alive(end=300_000):
    return beats(T0 - 10_000, T0 + end)


def test_an_equal_book_matches():
    s = score([rest(T0)], [line(T0 - 5000), *alive()])
    assert (s.comparable, s.matched, s.persistent) == (1, 1, [])


def test_an_old_exchange_timestamp_does_not_matter():
    s = score([rest(T0, book_ts=T0 - 900_000)], [line(T0 - 5000), *alive()])
    assert s.matched == 1


def test_a_stream_that_went_wrong_after_the_exchange_timestamp_is_caught():
    wrong = line(T0 - 60_000, bids=[[0.30, 100.0]])
    stream = [line(T0 - 90_000), wrong, *beats(T0 - 90_000, T0 + 10_000)]
    assert score([rest(T0, book_ts=T0 - 80_000)], stream).matched == 0


def test_a_change_delivered_within_two_seconds_still_matches():
    late = line(T0 + 1900, bids=[[0.41, 100.0]])
    s = score([rest(T0, bids=[[0.41, 100.0]])], [line(T0 - 5000), late, *alive()])
    assert (s.matched, s.matched_strict) == (1, 0)


def test_a_change_delivered_too_late_is_a_mismatch():
    late = line(T0 + 3000, bids=[[0.41, 100.0]])
    s = score([rest(T0, bids=[[0.41, 100.0]])], [line(T0 - 5000), late, *alive()])
    assert (s.comparable, s.matched) == (1, 0)


def test_depth_for_fifteen_dollars_is_compared_not_only_the_top():
    thin = [[0.42, 1.0], [0.60, 500.0]]
    s = score([rest(T0, asks=thin)], [line(T0 - 5000), *alive()])
    assert s.matched == 0


def test_the_tolerance_follows_a_tick_that_became_finer():
    fine = [[0.017, 1000.0], [0.016, 1000.0]]
    wrong = [[0.019, 1000.0]]  # within half of the old tick, 0.01
    s = score([rest(T0, bids=fine)], [line(T0 - 5000, bids=wrong), *alive()])
    assert s.matched == 0


def test_a_side_too_thin_in_both_matches():
    thin = [[0.42, 1.0]]
    s = score([rest(T0, asks=thin)], [line(T0 - 5000, asks=thin), *alive()])
    assert s.matched == 1


def test_an_invalid_book_costs_coverage_not_correctness():
    gap = line(T0 - 4000, "gap", reason="x")
    s = score([rest(T0)], [line(T0 - 5000), gap, *alive()])
    assert (s.samples, s.comparable, s.coverage) == (1, 0, 0.0)


def test_a_gap_without_an_asset_covers_every_book():
    gap = line(T0 - 4000, "gap", asset=None, reason="socket")
    assert score([rest(T0)], [line(T0 - 5000), gap, *alive()]).comparable == 0


def test_a_silent_process_has_no_valid_book():
    s = score([rest(T0 + 60_000)], [line(T0), *beats(T0, T0 + 10_000)])
    assert s.comparable == 0


def test_two_mismatches_in_a_row_are_persistent():
    bad = [[0.30, 100.0]]
    rs = [rest(T0, bids=bad), rest(T0 + 60_000, bids=bad)]
    s = score(rs, [line(T0 - 5000), *alive()])
    assert [p["asset_id"] for p in s.persistent] == ["a"]


def test_a_match_between_two_mismatches_is_not_persistent():
    bad = [[0.30, 100.0]]
    rs = [rest(T0, bids=bad), rest(T0 + 60_000), rest(T0 + 120_000, bids=bad)]
    assert score(rs, [line(T0 - 5000), *alive()]).persistent == []


def test_a_slow_request_is_left_out_and_counted():
    s = score([rest(T0, took=2500)], [line(T0 - 5000), *alive()])
    assert (s.samples, s.slow) == (0, 1)


def test_only_a_changed_rest_book_is_active():
    new = [[0.41, 100.0]]
    rs = [rest(T0), rest(T0 + 60_000), rest(T0 + 120_000, bids=new)]
    s = score(rs, [line(T0 - 5000), line(T0 + 119_000, bids=new), *alive()])
    assert (s.comparable, s.active, s.active_matched) == (3, 1, 1)


def test_samples_during_a_forced_fault_are_scored_apart():
    f = {"kind": "fault", "type": "cut", "start_ms": T0 - 1000, "end_ms": T0 - 1000}
    s = score([rest(T0)], [line(T0 - 5000), *alive()], [f])
    assert (s.samples, s.in_fault) == (0, 1)


def fault(kind, start, end=None):
    end = start if end is None else end
    return {"kind": "fault", "type": kind, "start_ms": start, "end_ms": end}


def test_recovery_after_a_cut_needs_a_matching_book_in_time():
    f = fault("cut", T0)
    good = [
        line(T0 - 5000),
        line(T0 + 500, "gap", asset=None),
        line(T0 + 9000),
        *alive(),
    ]
    late = [
        line(T0 - 5000),
        line(T0 + 500, "gap", asset=None),
        line(T0 + 80_000),
        *alive(),
    ]
    rs = [rest(T0 + 61_000)]
    assert compare.recovery(f, rs, good, {"a": 0.01})["ok"]
    assert not compare.recovery(f, rs, late, {"a": 0.01})["ok"]


def test_a_frozen_connection_must_be_noticed():
    f = fault("freeze", T0, T0 + 180_000)
    rs = [rest(T0 + 241_000)]
    unnoticed = [line(T0 - 5000), line(T0 + 190_000), *alive()]
    noticed = [*unnoticed, line(T0 + 45_000, "gap", asset=None)]
    assert not compare.recovery(f, rs, unnoticed, {"a": 0.01})["ok"]
    assert compare.recovery(f, rs, noticed, {"a": 0.01})["ok"]


def test_a_recovery_nobody_measured_is_not_a_pass():
    f = fault("cut", T0)
    assert compare.recovery(f, [], [line(T0 - 5000), *alive()], {"a": 0.01})["ok"] is (
        None
    )


def close(t, payout, asset="a", source="s"):
    return {
        "source": source,
        "kind": "close",
        "asset_id": asset,
        "ts_recv_ms": t,
        "payout": payout,
    }


def test_resolutions_equal_false_missed_and_too_recent():
    ms = 60_000
    beat = beats(T0, T0 + 60 * ms)
    r = [close(T0, 1.0, "a"), close(T0, 1.0, "b"), close(T0, 0.0, "c")]
    r += [close(T0, 0.5, "d"), close(T0 + 45 * ms, 1.0, "e"), close(T0, 0.5, "f")]
    got = [close(T0, 1.0, "a"), close(T0, 0.0, "b"), close(T0, 1.0, "d")]
    r += rest_beats(T0 - 60_000, T0 + 60 * ms)
    out = compare.resolutions(r, got + beat)
    assert out["equal"] == ["a"]
    assert sorted(out["false"]) == ["b", "d"]
    assert out["missed"] == ["c"]
    assert out["too_recent"] == ["e"]
    assert out["split_unresolved"] == ["f"]


def rest_beats(start, end):
    return [
        {"source": "rest", "kind": "heartbeat", "asset_id": None, "ts_recv_ms": t}
        for t in range(start, end + 1, 60_000)
    ]


def test_a_market_resolved_before_the_session_counts_for_nobody():
    hour = 3_600_000
    rows = [close(T0, 1.0), *rest_beats(T0 + 100, T0 + hour)]
    out = compare.resolutions(rows, beats(T0 - 1000, T0 + hour))
    assert out["while_off"] == ["a"] and out["missed"] == []


def test_a_later_session_does_not_move_a_resolution():
    hour, day = 3_600_000, 86_400_000
    seen = T0 + 60_100
    rows = [*rest_beats(T0, T0 + hour), close(seen, 1.0)]
    rows += [close(T0 + day, 1.0), *rest_beats(T0 + day + 100, T0 + day + hour)]
    stream = beats(T0, T0 + hour) + beats(T0 + day, T0 + day + hour)
    assert compare.resolutions(rows, stream)["missed"] == ["a"]


def test_a_resolution_seen_while_the_stream_was_off_counts_for_nobody():
    out = compare.resolutions([close(T0 + 10**7, 1.0)], beats(T0, T0 + 60_000))
    assert out["while_off"] == ["a"] and out["missed"] == []


def test_reading_a_stream_keeps_the_score_and_drops_repeats(tmp_path):
    w = common.Writer(tmp_path, "s")
    deeper = [*BIDS, [0.10, 9.0]]
    for t, bids in (
        (T0 - 5000, BIDS),
        (T0 - 4000, deeper),
        (T0 - 3000, [[0.3, 100.0]]),
    ):
        w.write("book", "a", ts_recv_ms=t, ts_event_ms=t - 50, bids=bids, asks=ASKS)
    w.write("heartbeat", ts_recv_ms=T0)
    full, _ = compare.read(tmp_path, "s")
    slim, delays = compare.read_stream(tmp_path, "s")
    assert len(slim) == 3  # the second book has the same prices as the first
    assert delays == [50, 50, 50]
    rs = [rest(T0, bids=[[0.3, 100.0]])]
    assert score(rs, slim).matched == score(rs, full).matched == 1


def test_a_book_after_a_gap_is_never_dropped_as_a_repeat(tmp_path):
    w = common.Writer(tmp_path, "s")
    w.write("book", "a", ts_recv_ms=T0, bids=BIDS, asks=ASKS)
    w.write("gap", None, ts_recv_ms=T0 + 1)
    w.write("book", "a", ts_recv_ms=T0 + 2, bids=BIDS, asks=ASKS)
    assert len(compare.read_stream(tmp_path, "s")[0]) == 3


def test_a_book_that_arrived_after_the_answer_is_not_comparable():
    s = score([rest(T0)], [line(T0 + 500), *alive()])
    assert (s.samples, s.comparable) == (1, 0)


def test_a_mismatch_says_when_the_stream_had_that_book():
    old = line(T0 - 9000, bids=[[0.41, 100.0]])
    s = score([rest(T0, bids=[[0.41, 100.0]])], [old, line(T0 - 5000), *alive()])
    assert s.mismatches[0]["same_ms"] == -5000


# --- resolutions from the SDK, fees ---------------------------------------------


def resolved_event(**kw):
    events = pytest.importorskip("polymarket.models.clob.market_events")
    raw = {"id": "1", "market": "0x" + "1" * 64, "assets_ids": ["11", "12"], **kw}

    class Event:
        type = "market_resolved"
        payload = events.MarketResolvedPayload.model_validate(raw)

    return Event()


@pytest.mark.parametrize("winner, closes", [("11", [1.0, 0.0]), (None, []), ("", [])])
def test_the_sdk_recorder_never_turns_a_split_into_a_winner(
    tmp_path, monkeypatch, winner, closes
):
    monkeypatch.setattr(common, "check_environment", lambda **_: None)
    pytest.importorskip("polymarket")
    import record_sdk

    market = {"asset_ids": ["11", "12"]}
    (tmp_path / "markets.json").write_text(json.dumps({"markets": [market]}))
    r = record_sdk.Recorder(tmp_path)
    r.handle(resolved_event(winning_asset_id=winner))
    rows, _ = compare.read(tmp_path, "sdk")
    assert [x["payout"] for x in rows if x["kind"] == "close"] == closes


def test_fee_differences_are_found():
    import check_fees

    def pmbot_fee(price, shares):
        return round(shares * 0.05 * price * (1 - price), 5)

    row = {"loaded": True, "shares": 30, "fees": [[p, 0.0] for p in check_fees.PRICES]}
    row["schedule"] = {"rate": "0.05", "exponent": "1", "takerOnly": True}
    params = (0.05, 1.0, True)
    assert check_fees.problems(row, params, pmbot_fee)
    row["fees"] = [[p, pmbot_fee(p, 30)] for p in check_fees.PRICES]
    assert check_fees.problems(row, params, pmbot_fee) == []
    assert check_fees.problems(row, (0.07, 1.0, True), pmbot_fee)
    row["fees"].pop()
    assert check_fees.problems(row, params, pmbot_fee)
    assert check_fees.problems({"loaded": False}, params, pmbot_fee)


def test_memory_growth_is_measured_inside_one_process():
    hour = 3_600_000

    def beat(t, rss, cpu):
        return {**line(t, "heartbeat", asset=None), "rss_mb": rss, "cpu_s": cpu}

    start = line(T0, "gap", asset=None, reason="start")
    again = line(T0 + 3 * hour, "gap", asset=None, reason="start")
    rows = [start, beat(T0, 50, 0), beat(T0 + hour, 100, 10)]
    rows += [beat(T0 + 2 * hour, 120, 20), again, beat(T0 + 3 * hour, 50, 0)]
    use = compare.resources(rows)
    assert use["growth"] == pytest.approx([0.2])  # the restarted one is too short
    assert (use["peak_mb"], use["cpu_s"]) == (120, 20)


def test_the_fault_plan_is_parsed():
    assert run.parse_plan("cut@60,freeze@200:180,kill@500") == [
        (60.0, "cut", 0.0),
        (200.0, "freeze", 180.0),
        (500.0, "kill", 0.0),
    ]
    with pytest.raises(ValueError):
        run.parse_plan("boom@3")


def test_the_fault_proxy_works_without_an_upstream_proxy():
    import asyncio

    from fault_proxy import FaultProxy

    async def go():
        async def echo(r, w):
            while data := await r.read(100):
                w.write(data)
            w.close()

        far = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = far.sockets[0].getsockname()[1]
        proxy = FaultProxy(None)
        await proxy.start()
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
        assert b" 200 " in await r.readuntil(b"\r\n\r\n")
        w.write(b"a")
        assert await asyncio.wait_for(r.read(10), 2) == b"a"
        proxy.freeze()
        w.write(b"b")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                asyncio.shield(held := asyncio.create_task(r.read(10))), 0.2
            )
        proxy.thaw()
        assert await asyncio.wait_for(held, 2) == b"b"
        assert proxy.cut() == 2
        with pytest.raises((ConnectionError, asyncio.IncompleteReadError)):
            await asyncio.wait_for(r.readexactly(1), 2)

    asyncio.run(go())
