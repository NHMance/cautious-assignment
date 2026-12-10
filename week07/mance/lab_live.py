"""Track one live KST session using NH market data and local virtual fills."""

import asyncio
import json
from dataclasses import asdict
from datetime import datetime, timedelta

from .lab import (SHADOW_REASONS, SYMBOL, TICK_VALUE, chart_bar, classification,
                  close_at, comparison_can_enter, comparison_report, condition, entry_reasons, indicator_rows, metrics,
                  position_at, settings, shadow_report, stop_ticks, strategy_name, strategy_should_exit)
from week05.copper.strategy import Costs, KST, STEP

REST_INTERVAL = timedelta(seconds=5)
SIGNAL_MAX_AGE = timedelta(seconds=60)


class Session:
    def __init__(self, cfg, limits, day):
        self.cfg, self.limits, self.day = cfg, limits, day
        self.costs = Costs(cfg["fee"], cfg["slippage"], TICK_VALUE)
        self.positions, self.signals, self.trades, self.shadow_trades, self.events = [], [], [], [], []
        self.comparison_trades = []
        self.last = self.previous = None
        self.entries = 0
        self.daily_pnl = 0.0
        self.state = "READY"
        self.gap = False
        self.stream_state = "connecting"
        self.rest_ok = False
        self.observed_live_bars = 0
        self.bars = {}
        self.forming_bar = None
        self.last_tick = None

    def record_tick(self, tick):
        if self.last_tick == tick.received:
            return
        self.last_tick = tick.received
        at = boundary(tick.received).isoformat()
        price = tick.price
        if not self.forming_bar or self.forming_bar["at"] != at:
            self.forming_bar = dict(at=at, open=price, high=price, low=price, close=price, forming=True)
        else:
            bar = self.forming_bar
            bar.update(high=max(bar["high"], price), low=min(bar["low"], price), close=price)

    def write(self, kind, **details):
        self.events.append(dict(kind=kind, at=datetime.now(KST).isoformat(), **details))

    def observe(self, bar, row, now, quote, *, actionable):
        regime, relative = classification(bar, row, self.limits)
        current = condition(row, regime, self.cfg)
        continuous = self.last == bar.start
        previous = self.previous
        self.last, self.previous = bar.end, current
        if not continuous and actionable:
            self.gap = True
            self.write("BAR_GAP", bar_end=bar.end.isoformat())
        if not actionable:
            return
        if quote is not None and quote.at >= bar.end and self.cfg["start"] <= now.time() < self.cfg["cutoff"]:
            self.observed_live_bars += 1
        occupied = any(not p.shadow for p in self.positions)
        for pos in self.positions:
            pos.exit_pending |= strategy_should_exit(pos, row, self.cfg)
        self.on_quote(now, quote)
        if not continuous or previous is None or not current or not current[1] or current == previous:
            return
        signal = dict(id=len(self.signals) + 1, at=bar.end.isoformat(), side=current[1],
                      rule=current[0], regime=regime, relative_atr=relative,
                      high_vol=relative is not None and relative >= self.limits["high_vol"],
                      stop_ticks=stop_ticks(row.atr, self.cfg) if row.atr is not None else None,
                      indicators=asdict(row))
        reasons = entry_reasons(signal, now, self.cfg, self.limits, self.costs,
                                self.daily_pnl, self.entries, occupied,
                                self.cfg["capital"] + self.daily_pnl)
        market_reasons = []
        if quote is None or quote.at < bar.end:
            market_reasons.append("HOLD_STALE")
        elif quote.spread > 3 + 1e-9:
            market_reasons.append("HOLD_SPREAD")
        reasons = market_reasons + reasons
        signal.update(primary=reasons[0] if reasons else None, additional=reasons[1:])
        self.signals.append(signal)
        shadow = bool(reasons)
        if shadow and ({"HOLD_STALE", "HOLD_DATA", "HOLD_ENTRY_TIME"}.intersection(reasons)
                       or signal["primary"] not in SHADOW_REASONS | {"HOLD_SPREAD"}):
            return
        reference = quote.ask if signal["side"] == 1 else quote.bid
        self.positions.append(position_at(signal, now, reference, self.costs, shadow))
        if shadow:
            signal["shadow_status"] = "SHADOW_OPEN"
        else:
            self.entries += 1
        if (not any(pos.comparison for pos in self.positions)
                and comparison_can_enter(signal, now, self.cfg)):
            alternate = position_at(signal, now, reference, self.costs, shadow=True)
            alternate.comparison = True
            self.positions.append(alternate)

    def on_quote(self, now, quote, *, shutdown=False):
        if quote is None or now.time() > self.cfg["end"]:
            return
        for position in self.positions[:]:
            side = position.signal["side"]
            reference = quote.bid if side == 1 else quote.ask
            if (reference - position.stop) * side <= 1e-10:
                reason = "EXIT_STOP"
            elif now.time() >= self.cfg["force"]:
                reason = "EXIT_FORCE"
            elif now - position.entered >= timedelta(minutes=self.cfg["max_minutes"]):
                reason = "EXIT_TIME"
            elif shutdown:
                reason = "EXIT_SHUTDOWN"
            elif position.exit_pending:
                reason = "EXIT_SIGNAL"
            else:
                continue
            trade = close_at(position, now, reference, reason, self.costs)
            self.positions.remove(position)
            if position.comparison:
                self.comparison_trades.append(trade)
            elif position.shadow:
                position.signal["shadow_status"] = "SHADOW_CLOSED"
                self.shadow_trades.append(trade)
            else:
                self.trades.append(trade)
                self.daily_pnl += trade["net"]

    def snapshot(self):
        pending = [dict(id=p.signal["id"], shadow=p.shadow, side=p.signal["side"],
                        fill=p.fill, stop=p.stop, entered=p.entered.isoformat())
                   for p in self.positions if not p.comparison]
        return dict(mode="live_virtual", symbol=SYMBOL, day=self.day.isoformat(),
                    updated=datetime.now(KST).isoformat(), status=self.state,
                    stream=self.stream_state, rest_ok=self.rest_ok,
                    observed_live_bars=self.observed_live_bars,
                    last_bar=self.last.isoformat() if self.last else None,
                    open_positions=pending, performance=metrics(self.trades),
                    bars=list(self.bars.values()),
                    forming_bar=self.forming_bar,
                    shadow=shadow_report(self.shadow_trades, self.signals),
                    signals=self.signals, trades=self.trades, shadow_trades=self.shadow_trades,
                    comparison_trades=self.comparison_trades,
                    comparison=comparison_report(self.trades, self.comparison_trades,
                                                 sum(pos.comparison for pos in self.positions)),
                    events=self.events, thresholds=self.limits,
                    settings={key: value.isoformat() if hasattr(value, "isoformat") else value
                              for key, value in self.cfg.items()})


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def boundary(now):
    return now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)


async def operate(publish, setup, env_file, stamp, stop_file, deadline, credentials):
    from .market import connect, fetch_bars, quote_symbol
    from week05.copper.live import Feed

    cfg = settings(setup["settings"])
    now = datetime.now(KST)
    day = now.date()
    baseline_end = datetime.fromisoformat(setup["periods"]["baseline"][1]).date()
    if baseline_end >= day:
        raise ValueError("실시간 세션보다 앞선 기준 기간을 사용하세요.")
    if now.time() >= cfg["cutoff"]:
        raise ValueError("오늘 신규 진입 시간이 지났습니다. 다음 운용일에 시작하세요.")
    run = Session(cfg, setup["thresholds"], day)
    run.write("LIVE_STARTED", calibration_id=setup["id"])
    publish(run.snapshot())
    connection = poll = websocket = None
    stop = asyncio.Event()

    class Quotes:
        def writerow(self, row):
            pass

    class MarketFeed(Feed):
        def data(self, message):
            super().data(message)
            tick = self.ticks.get(SYMBOL)
            if tick:
                run.record_tick(tick)
            at = datetime.now(KST)
            run.on_quote(at, self.quote(SYMBOL, at))

        def status(self, event, detail):
            super().status(event, detail)
            run.stream_state = event

    stage = "NH_CONNECTION_SETUP_ERROR"
    try:
        connection = await asyncio.to_thread(connect, env_file, credentials=credentials, timeout=20)
        stage = "NH_SYMBOL_LOOKUP_ERROR"
        code = await asyncio.to_thread(quote_symbol, SYMBOL, "FCME")
        lookback = day - timedelta(days=7)
        stage = "NH_HISTORY_ERROR"
        # Earlier bars initialize the live indicator stream, independent of baseline calibration.
        history = await asyncio.to_thread(fetch_bars, SYMBOL, "FCME", lookback, day, stamp)
        history = {bar.start: bar for bar in history}
        warmup = max(cfg["slow"], cfg["z_period"], cfg["er_period"], cfg["atr_period"])
        if len(history) < warmup:
            raise ValueError("실시간 지표 워밍업에 필요한 최근 확정봉이 부족합니다.")
        now = datetime.now(KST)
        run.bars.update((bar.start, chart_bar(bar)) for bar in history.values()
                        if bar.start.date() == day and bar.start.time() >= cfg["start"])
        for bar, row in indicator_rows(sorted(history.values(), key=lambda b: b.start), cfg):
            run.observe(bar, row, now, None, actionable=False)
        stage = "NH_STREAM_ERROR"
        feed = MarketFeed({code: SYMBOL}, connection, Quotes(), run)
        websocket = asyncio.create_task(feed.stream.run(stop))
        started = next_poll = next_save = now
        opening = datetime.combine(day, cfg["start"], KST)
        forced = datetime.combine(day, cfg["force"], KST)
        observed_boundary = None
        while True:
            now = datetime.now(KST)
            if stop_file.exists() or now >= deadline:
                run.on_quote(now, feed.quote(SYMBOL, now), shutdown=True)
                run.write("STOP_REQUESTED" if stop_file.exists() else "WINDOW_ENDED")
                break
            if now.date() != day or now.time() > cfg["end"]:
                break
            if websocket.done():
                run.write("WS_STOPPED")
                run.state = "INCOMPLETE"
                break
            quote = feed.quote(SYMBOL, now)
            run.on_quote(now, quote)
            if now >= forced and not run.positions:
                last_exit = max((datetime.fromisoformat(trades[-1]["exit_bar"])
                                 for trades in (run.trades, run.shadow_trades, run.comparison_trades) if trades),
                                default=None)
                if (last_exit is None or boundary(last_exit) in run.bars
                        or now > boundary(last_exit) + STEP + SIGNAL_MAX_AGE):
                    break
            bar_boundary = boundary(now)
            if (opening < bar_boundary < forced
                    and now > bar_boundary + SIGNAL_MAX_AGE
                    and observed_boundary != bar_boundary
                    and (run.last is None or run.last < bar_boundary)):
                if run.rest_ok:
                    run.write("BAR_DELAY", bar_end=bar_boundary.isoformat())
                run.rest_ok = False
                run.gap = True
            if poll is None and now >= next_poll and observed_boundary != bar_boundary:
                poll = asyncio.create_task(asyncio.to_thread(fetch_bars, SYMBOL, "FCME", day, day,
                                                            stamp, now=now))
                next_poll = now + REST_INTERVAL
            if poll is not None and poll.done():
                try:
                    latest = poll.result()
                except Exception as exc:
                    run.rest_ok = False
                    run.write("REST_BAR_ERROR", error_type=type(exc).__name__)
                else:
                    old_last = run.last
                    corrections = any(bar.start in history and history[bar.start] != bar for bar in latest)
                    history.update((bar.start, bar) for bar in latest)
                    run.bars.update((bar.start, chart_bar(bar)) for bar in latest)
                    run.rest_ok = any(bar.end == bar_boundary for bar in latest)
                    if run.rest_ok:
                        observed_boundary = bar_boundary
                    if corrections:
                        run.gap = True
                        run.write("BAR_CORRECTION")
                        run.last = run.previous = None
                    rows = indicator_rows(sorted(history.values(), key=lambda b: b.start), cfg)
                    for bar, row in rows:
                        if run.last is not None and bar.end <= run.last:
                            continue
                        if old_last is not None and max(old_last, opening) < bar.start and bar.start.date() == day:
                            run.gap = True
                        actionable = (now < forced and not corrections and bar.end == bar_boundary and
                                      started < bar.end <= now <= bar.end + SIGNAL_MAX_AGE)
                        run.observe(bar, row, now, feed.tradable(SYMBOL, now), actionable=actionable)
                poll = None
            run.state = "RUNNING" if run.rest_ok and feed.tradable(SYMBOL, now) else "PAUSED"
            if now >= next_save:
                publish(run.snapshot())
                next_save = now + REST_INTERVAL
            await asyncio.sleep(.25)
    except asyncio.CancelledError:
        run.write("STOP_REQUESTED")
        run.state = "INCOMPLETE"
        raise
    except Exception as exc:
        run.state = "FAILED"
        run.write(stage, error_type=type(exc).__name__)
        raise ValueError("NH 실시간 세션 오류. 모의 환경 인증 설정, 시세 접근 및 저장 기록을 확인하세요.") from None
    finally:
        if poll is not None:
            await asyncio.gather(poll, return_exceptions=True)
        if websocket is not None:
            stop.set()
            await asyncio.gather(websocket, return_exceptions=True)
        if connection is not None:
            connection.close()
        if run.state not in ("FAILED", "INCOMPLETE"):
            run.state = ("INCOMPLETE" if any(not pos.comparison for pos in run.positions)
                         or run.gap or not run.observed_live_bars
                         else "COMPLETED")
        for pos in run.positions:
            if pos.shadow and not pos.comparison:
                pos.signal["shadow_status"] = "SHADOW_INCOMPLETE"
        publish(run.snapshot())


async def operate_week(file, setup, env_file, stamp, started, credentials):
    cfg = settings(setup["settings"])
    name = strategy_name(setup["settings"])
    deadline = started + timedelta(days=7)
    stop_file = file.with_suffix(".stop")
    days = {}
    active_day = None
    waiting = False

    def publish(status):
        sessions = list(days.values())
        combined = {key: [item for session in sessions for item in session[key]]
                    for key in ("bars", "signals", "trades", "shadow_trades", "comparison_trades", "events")}
        latest = days.get(active_day, {})
        save(file, dict(**combined, mode="live_virtual", symbol=SYMBOL, status=status, name=name,
                        updated=datetime.now(KST).isoformat(), started=started.isoformat(),
                        deadline=deadline.isoformat(), calibration=setup["id"], day=active_day,
                        sessions=[dict(day=session["day"], status=session["status"],
                                       open_count=len(session["open_positions"]))
                                  for session in sessions],
                        last_bar=next((session["last_bar"] for session in reversed(sessions)
                                       if session["last_bar"]), None),
                        stream=latest.get("stream") if status in ("RUNNING", "PAUSED") else None,
                        forming_bar=latest.get("forming_bar") if status in ("RUNNING", "PAUSED") else None,
                        rest_ok=latest.get("rest_ok"), open_positions=latest.get("open_positions", []),
                        performance=metrics(combined["trades"]),
                        comparison=comparison_report(combined["trades"], combined["comparison_trades"],
                                                     sum(session["comparison"]["pending"] for session in sessions)),
                        shadow=shadow_report(combined["shadow_trades"], combined["signals"])))

    def update(snapshot):
        days[snapshot["day"]] = snapshot
        publish("PAUSED" if snapshot["status"] == "PAUSED" else "RUNNING")

    while not stop_file.exists():
        now = datetime.now(KST)
        if now >= deadline:
            break
        active_day = now.date().isoformat()
        opening = datetime.combine(now.date(), cfg["start"], KST)
        if now.weekday() < 5 and opening <= now and now.time() < cfg["cutoff"] and active_day not in days:
            waiting = False
            try:
                await operate(update, setup, env_file, stamp, stop_file, deadline, credentials)
            except ValueError:
                if active_day not in days:
                    raise
        else:
            if not waiting:
                publish("WAITING")
                waiting = True
            await asyncio.sleep(5)
    active_day = None
    if stop_file.exists() and not any(day["open_positions"] for day in days.values()):
        publish("STOPPED")
    elif not stop_file.exists() and days and all(day["status"] == "COMPLETED" for day in days.values()):
        publish("COMPLETED")
    else:
        publish("INCOMPLETE")
