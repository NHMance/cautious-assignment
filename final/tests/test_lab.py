import asyncio
import io
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import main as lab
from mance import lab_live, market
from mance.lab import entry_reasons, exit_position, open_position, settings
from mance.lab_live import Session
from week05.copper.strategy import Bar, Costs, Indicators, KST


def configuration(**overrides):
    return settings(dict(capital=10_000, trade_limit=350, daily_limit=1_000, **overrides))


def bar(clock, prices=(4.0, 4.001, 3.999, 4.0)):
    return Bar(datetime.combine(date(2026, 11, 2), time.fromisoformat(clock), KST), *prices, 1)


def test_dynamic_budget_and_hold_priority():
    cfg = configuration()
    costs = Costs(0, 1, 12.50)
    signal = dict(stop_ticks=8, relative_atr=2, high_vol=True)
    limits = dict(market_budget=400, daily_limit=1000)
    reasons = entry_reasons(signal, bar("17:00").start, cfg, limits, costs, -900, 5, False, 9100)
    assert reasons == ["HOLD_MAX_TRADES", "HOLD_HIGH_VOL", "HOLD_BUDGET"]
    assert signal["risk"] == 125
    assert signal["budget"] == 100
    assert entry_reasons(signal, bar("17:00").start, cfg, limits, costs,
                         -1000, 5, False, 9000)[0] == "HOLD_DAILY_LOSS"


def test_adverse_gap_precedes_scheduled_exit_without_double_cost():
    cfg = configuration()
    costs = Costs(2, 1, 12.50)
    signal = dict(id=1, side=1, stop_ticks=8, rule="A", regime="TREND", primary=None)
    position = open_position(signal, bar("22:40"), costs, False)
    trade = exit_position(position, bar("22:45", (3.995, 4.0, 3.990, 3.998)),
                          Indicators(None, None, None, None, None), cfg, costs)
    assert trade["reason"] == "EXIT_STOP"
    assert trade["exit_reference"] == 3.995
    assert trade["net"] == pytest.approx(trade["gross"] - costs.round_trip)


def test_nh_run_is_reproducible_and_shadow_is_independent(monkeypatch, tmp_path):
    monkeypatch.setattr(lab, "RUNS", tmp_path)
    path = lab.REPO / "week05" / "results" / "period-studies" / "raw" / "results.json"
    rows = json.loads(path.read_text(encoding="utf-8"))["HGH27"]
    bars = [Bar(datetime.fromisoformat(row["start"]),
                *(float(row[key]) for key in ("open", "high", "low", "close")), int(row["volume"]))
            for row in rows]
    monkeypatch.setattr(market, "connect", lambda *args, **kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(market, "fetch_bars", lambda *args: bars)
    periods = dict(warmup="2026-10-05", base_first="2026-10-19", base_last="2026-10-30",
                   test_first="2026-11-02", test_last="2026-11-06")
    payload = dict(source="nh", periods=periods,
                   settings=dict(capital=10000, trade_limit=350, daily_limit=1000))
    first = lab.run_request(payload, env_file=None, bar_stamp="start")
    second = lab.run_request(payload, env_file=None, bar_stamp="start")
    assert first["id"] != second["id"]
    assert first["data_source"] == "nh"
    assert first["name"] == "C/기본형/EMA9~21+Z24/ATR1.5"
    assert first["report"] == second["report"]
    assert first["data_sha256"] == second["data_sha256"]
    assert first["shadow_trades"]
    assert first["comparison_trades"]
    assert first["comparison"] == second["comparison"]
    alternate = first["comparison_trades"]
    assert all(previous["exit_bar"] <= current["entered"]
               for previous, current in zip(alternate, alternate[1:]))
    assert first["comparison"]["net_difference"] == pytest.approx(
        first["report"]["performance"]["net"] - sum(trade["net"] for trade in alternate))
    assert len(first["bars"]) == first["quality"]["test_bars"]
    assert any(trade["hold"] == "HOLD_POSITION" for trade in first["shadow_trades"])
    assert first["report"]["performance"]["net"] == sum(t["net"] for t in first["trades"])
    assert first["report"]["sensitivity"][1] == pytest.approx(first["report"]["performance"]["net"])
    assert first["status"] == "INCOMPLETE"
    assert {t["signal_id"] for t in first["trades"]}.isdisjoint(
        t["signal_id"] for t in first["shadow_trades"])
    assert len(list(Path(tmp_path).glob("*.json"))) == 2
    with pytest.raises(ValueError, match="NH 모의 환경 시세만"):
        lab.run_request(dict(payload, source="csv"), env_file=None, bar_stamp="start")
    periods["test_first"] = periods["base_last"]
    with pytest.raises(ValueError):
        lab.run_request(payload, env_file=None, bar_stamp="start")


@pytest.mark.parametrize(("spread", "stale", "primary"), [
    (2, False, None), (4, False, "HOLD_SPREAD"), (2, True, "HOLD_STALE"),
])
def test_live_uses_fresh_book_and_does_not_fill_past_signals(spread, stale, primary):
    cfg = configuration(template="A")
    limits = dict(er_low=.3, er_high=.6, high_vol=2, atr_medians={"17:00": .002},
                  market_budget=350, daily_limit=1000)
    run = Session(cfg, limits, date(2026, 11, 2))
    flat = Indicators(4, 4, .002, .7, 0)
    up = Indicators(4.001, 4, .002, .7, 0)
    first, current = bar("17:00"), bar("17:05")
    run.observe(first, flat, first.end, None, actionable=False)
    quote = SimpleNamespace(at=first.end if stale else current.end,
                            bid=4, ask=4 + spread * .0005, spread=spread)
    run.observe(current, up, current.end, quote, actionable=True)
    assert len(run.signals) == 1
    assert run.signals[0]["primary"] == primary
    if stale:
        assert run.positions == []
        return
    assert run.positions[0].fill == pytest.approx(quote.ask + .0005)
    assert run.positions[0].shadow is (primary == "HOLD_SPREAD")
    exit_quote = SimpleNamespace(bid=3.99, ask=3.991)
    run.on_quote(current.end, exit_quote)
    if primary == "HOLD_SPREAD":
        assert not run.trades
        assert run.snapshot()["shadow"]["avoided"] > 0
        assert len(run.comparison_trades) == 1
        assert run.snapshot()["comparison"]["performance"]["net"] == run.shadow_trades[0]["net"]
        return
    assert run.trades[0]["reason"] == "EXIT_STOP"
    assert run.trades[0]["exit_reference"] == exit_quote.bid


def test_live_start_uses_saved_calibration_and_prevents_duplicate_worker(monkeypatch, tmp_path):
    monkeypatch.setattr(lab, "LIVE_RUNS", tmp_path)
    monkeypatch.setattr(lab, "saved_run", lambda run_id: {
        "id": run_id, "settings": {"capital": 10000, "trade_limit": 350, "daily_limit": 1000},
        "periods": {"baseline": ["2026-10-19", "2026-10-30"]},
        "thresholds": dict(er_low=.3, er_high=.6, high_vol=2, market_budget=350,
                           daily_limit=1000, atr_medians={"17:00": .002}),
    })
    monkeypatch.setattr(lab, "datetime", SimpleNamespace(now=lambda tz: bar("17:00").start))
    commands = []

    def launch(argv, **options):
        commands.append(argv)
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(lab.subprocess, "Popen", launch)
    handler = SimpleNamespace(server=SimpleNamespace(env_file=tmp_path / ".env", bar_stamp="end"))
    result = lab.Handler.start_live(handler, {"calibration": "a" * 32})
    assert handler.server.live_file.name == result["id"] + ".json"
    assert commands[0][-2:] == ["--bar-stamp", "end"]
    assert "--calibration" in commands[0] and "a" * 32 in commands[0]
    with pytest.raises(ValueError, match="이미"):
        lab.Handler.start_live(handler, {"calibration": "b" * 32})

    pipe = io.BytesIO()
    pipe.close = lambda: None
    handler.server.live_process = SimpleNamespace(poll=lambda: 0)

    def launch_with_credentials(argv, **options):
        assert options["stdin"] == lab.subprocess.PIPE
        assert "sample-key" not in argv and "sample-secret" not in argv
        return SimpleNamespace(stdin=pipe, poll=lambda: None)

    monkeypatch.setattr(lab.subprocess, "Popen", launch_with_credentials)
    lab.Handler.start_live(handler, {"calibration": "b" * 32, "app_key": "sample-key",
                                    "app_secret": "sample-secret"})
    assert json.loads(pipe.getvalue()) == ["sample-key", "sample-secret"]
    assert "sample-" not in handler.server.live_file.read_text()


def test_week_scheduler_keeps_daily_results_and_skips_weekend(monkeypatch, tmp_path):
    started = datetime(2026, 11, 6, 17, tzinfo=KST)
    now = started
    operated = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now

    async def sleep(seconds):
        nonlocal now
        now += timedelta(days=1)

    async def operate(publish, setup, env_file, stamp, stop_file, deadline, credentials):
        assert deadline == started + timedelta(days=7)
        operated.append(now.date())
        run = Session(configuration(), {}, now.date())
        run.state = "COMPLETED"
        run.signals.append({"primary": "HOLD_POSITION", "shadow_status": "SHADOW_CLOSED"})
        run.shadow_trades.append({"net": -10 if len(operated) % 2 else 25,
                                  "hold": "HOLD_POSITION", "regime": "TREND"})
        publish(run.snapshot())

    monkeypatch.setattr(lab_live, "datetime", Clock)
    monkeypatch.setattr(lab_live.asyncio, "sleep", sleep)
    monkeypatch.setattr(lab_live, "operate", operate)
    file = tmp_path / "week.json"
    setup = {"id": "saved", "settings": dict(capital=10_000, trade_limit=350, daily_limit=1_000)}
    asyncio.run(lab_live.operate_week(file, setup, None, "start", started, None))
    report = json.loads(file.read_text(encoding="utf-8"))
    assert operated == [started.date() + timedelta(days=offset) for offset in (0, 3, 4, 5, 6)]
    assert report["status"] == "COMPLETED"
    assert report["shadow"]["avoided"] == 30
    assert report["shadow"]["missed"] == 50
    assert report["performance"]["net"] == 0
