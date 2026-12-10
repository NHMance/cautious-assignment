"""Historical simulation for NH MANCE LAB (HGH27, one contract)."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from math import ceil, isclose, isfinite
from statistics import median, quantiles

from week05.copper.strategy import KST, STEP, TICK, Costs, time_bucket

from .indicators import IndicatorSeries

SYMBOL = "HGH27"
TICK_VALUE = 12.50
MULTIPLIER = 25_000
VERSION = "1.2"
# default, minimum, maximum, increment (zero means unrestricted)
FIELDS = {
    "fast": (9, 3, 20, 1), "slow": (21, 10, 60, 1),
    "z_period": (24, 12, 48, 1), "z_entry": (1.5, 1, 3, .1),
    "z_exit": (.25, 0, 1, .05), "er_period": (24, 12, 48, 1),
    "er_low": (30, 10, 40, 1), "er_high": (70, 60, 90, 1),
    "atr_period": (14, 7, 30, 1), "vol_percentile": (90, 80, 99, 1),
    "atr_multiple": (1.5, 1, 3, 0), "min_stop": (8, 4, 20, 1),
    "max_minutes": (60, 15, 240, 5), "max_entries": (5, 1, 10, 1),
    "daily_multiple": (3, 1, 5, 0), "slippage": (1, 0, 3, 1),
    "fee": (0, 0, None, 0),
}
CLOCKS = dict(start="17:00", cutoff="22:20", force="22:45", end="23:30")
PRESETS = {"strict": (85, 3, 2, 45), "standard": (90, 5, 3, 60),
           "relaxed": (95, 7, 4, 90)}
PRESET_FIELDS = ("vol_percentile", "max_entries", "daily_multiple", "max_minutes")
PRESET_NAMES = {"strict": "강화형", "standard": "기본형", "relaxed": "완화형"}
SHADOW_REASONS = {"HOLD_POSITION", "HOLD_DAILY_LOSS", "HOLD_MAX_TRADES",
                  "HOLD_HIGH_VOL", "HOLD_BUDGET"}


def settings(raw):
    result = {}
    for key, (default, low, high, step) in FIELDS.items():
        try:
            value = float(raw.get(key, default))
        except (TypeError, ValueError):
            raise ValueError(f"{key}: 숫자를 입력하세요.") from None
        if (not isfinite(value) or value < low or (high is not None and value > high)
                or (step and not isclose((value - low) / step, round((value - low) / step),
                                         rel_tol=0, abs_tol=1e-8))):
            raise ValueError(f"{key}: 허용 범위 또는 입력 단위를 확인하세요.")
        result[key] = int(value) if step >= 1 else value
    for key, default in CLOCKS.items():
        try:
            value = time.fromisoformat(raw.get(key, default))
            if value.tzinfo or value.second or value.microsecond:
                raise ValueError
            result[key] = value
        except (TypeError, ValueError):
            raise ValueError(f"{key}: KST 시각을 HH:MM으로 입력하세요.") from None
    if not result["start"] < result["cutoff"] < result["force"] < result["end"]:
        raise ValueError("운영 시작 < 진입 마감 < 강제청산 < 운영 종료 순으로 입력하세요.")
    if result["fast"] >= result["slow"] or result["z_exit"] >= result["z_entry"]:
        raise ValueError("단기 EMA < 장기 EMA, Z 청산 < Z 진입 조건을 확인하세요.")
    for key in ("capital", "trade_limit", "daily_limit"):
        try:
            result[key] = float(raw[key])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{key}: USD 한도를 입력하세요.") from None
        if not isfinite(result[key]):
            raise ValueError(f"{key}: 유한한 숫자를 입력하세요.")
    if not 0 < result["trade_limit"] <= result["daily_limit"] <= result["capital"]:
        raise ValueError("0 < 거래당 한도 ≤ 일일 한도 ≤ 초기자본이어야 합니다.")
    result["template"] = raw.get("template", "C")
    if result["template"] not in ("A", "B", "C"):
        raise ValueError("전략은 A, B, C 중 선택하세요.")
    return result


def strategy_name(raw):
    cfg = settings(raw)
    values = tuple(cfg[key] for key in PRESET_FIELDS)
    preset = next((PRESET_NAMES[key] for key, preset in PRESETS.items() if preset == values), "직접설정")
    ema = f"EMA{cfg['fast']}~{cfg['slow']}"
    zscore = f"Z{cfg['z_period']}"
    indicator = {"A": ema, "B": zscore, "C": f"{ema}+{zscore}"}[cfg["template"]]
    return f"{cfg['template']}/{preset}/{indicator}/ATR{cfg['atr_multiple']:g}"


def percentile(values, percent):
    return quantiles(values, n=100, method="inclusive")[percent - 1]


def stop_ticks(atr, cfg):
    return max(cfg["min_stop"], ceil(round(cfg["atr_multiple"] * atr / TICK, 10)))


def indicator_rows(bars, cfg):
    series = IndicatorSeries(fast=cfg["fast"], slow=cfg["slow"], z_period=cfg["z_period"],
                             er_period=cfg["er_period"], atr_period=cfg["atr_period"],
                             flat_z=None)
    return [(bar, series.push(bar)) for bar in bars]


def calibrate(rows, cfg, costs):
    buckets = defaultdict(list)
    ers, risks = [], []
    for bar, row in rows:
        if row.er is not None:
            ers.append(row.er)
        if row.atr is not None:
            buckets[time_bucket(bar)].append(row.atr)
            risks.append(stop_ticks(row.atr, cfg) * TICK_VALUE)
    # Require at least two observations for each calibrated time bucket.
    baselines = {key: median(values) for key, values in buckets.items()
                 if len(values) >= 2 and median(values) > 0}
    relative = [row.atr / baselines[time_bucket(bar)] for bar, row in rows
                if row.atr is not None and time_bucket(bar) in baselines]
    if min(len(ers), len(risks), len(relative)) < 2:
        raise ValueError("기준 기간 지표 표본이 부족합니다.")
    low, high = percentile(ers, cfg["er_low"]), percentile(ers, cfg["er_high"])
    if low >= high:
        raise ValueError("기준 기간 ER 하한이 상한보다 작아야 합니다.")
    budget = 5 * ceil((percentile(risks, 80) + costs.round_trip) / 5)
    return dict(er_low=low, er_high=high, high_vol=percentile(relative, cfg["vol_percentile"]),
                atr_medians=baselines, market_budget=budget,
                daily_limit=min(cfg["daily_limit"], budget * cfg["daily_multiple"]))


def classification(bar, row, limits):
    baseline = limits["atr_medians"].get(time_bucket(bar))
    relative = row.atr / baseline if baseline and row.atr is not None else None
    regime = None
    if row.er is not None:
        regime = "TREND" if row.er >= limits["er_high"] else (
            "RANGE" if row.er <= limits["er_low"] else "NEUTRAL")
    return regime, relative


def condition(row, regime, cfg):
    template = cfg["template"]
    if template == "C" and regime is None:
        return None
    rule = template if template != "C" else {"TREND": "A", "RANGE": "B"}.get(regime)
    if rule == "A":
        if row.ema21 is None:
            return None
        return rule, (row.ema9 > row.ema21) - (row.ema9 < row.ema21)
    if rule == "B":
        if row.z is None:
            return None
        return rule, (row.z <= -cfg["z_entry"]) - (row.z >= cfg["z_entry"])
    return "", 0


@dataclass
class Position:
    signal: dict
    entered: datetime
    entry_reference: float
    fill: float
    stop: float
    shadow: bool
    exit_pending: bool = False
    comparison: bool = False


def open_position(signal, bar, costs, shadow):
    return position_at(signal, bar.start, bar.open, costs, shadow)


def position_at(signal, at, reference, costs, shadow):
    fill = reference + signal["side"] * costs.slippage_ticks * TICK
    stop = fill - signal["side"] * signal["stop_ticks"] * TICK
    return Position(signal, at, reference, fill, round(stop, 4), shadow)


def strategy_should_exit(position, row, cfg):
    side = position.signal["side"]
    if position.signal["rule"] == "A":
        return row.ema21 is not None and (row.ema9 - row.ema21) * side <= 0
    return row.z is not None and row.z * side >= -cfg["z_exit"]


def exit_position(position, bar, row, cfg, costs):
    side = position.signal["side"]
    clock = bar.start.time()
    adverse = bar.low if side == 1 else bar.high
    scheduled = ("EXIT_FORCE" if clock >= cfg["force"] else
                 "EXIT_TIME" if bar.start - position.entered >= timedelta(minutes=cfg["max_minutes"]) else
                 "EXIT_SIGNAL" if position.exit_pending else None)
    if clock > cfg["end"]:
        return None
    if (bar.open - position.stop) * side <= 0:
        reference, reason = bar.open, "EXIT_STOP"
    elif scheduled:
        reference, reason = bar.open, scheduled
    elif (adverse - position.stop) * side <= 0:
        reference, reason = position.stop, "EXIT_STOP"
    else:
        position.exit_pending = strategy_should_exit(position, row, cfg)
        return None
    return close_at(position, bar.start, reference, reason, costs)


def close_at(position, at, reference, reason, costs):
    side = position.signal["side"]
    fill = reference - side * costs.slippage_ticks * TICK
    gross = round((reference - position.entry_reference) * side * MULTIPLIER, 8)
    return dict(signal_id=position.signal["id"], side=side, rule=position.signal["rule"],
                regime=position.signal["regime"], hold=position.signal["primary"],
                entered=position.entered.isoformat(), exit_bar=at.isoformat(),
                entry_reference=position.entry_reference, exit_reference=reference,
                entry=position.fill, exit=fill, reason=reason, gross=gross,
                cost=costs.round_trip, net=round((fill - position.fill) * side * MULTIPLIER
                                                - 2 * costs.fee_per_side, 8))


def entry_reasons(signal, at, cfg, limits, costs, daily_pnl, entries, occupied, equity,
                  unresolved=False):
    risk = signal["stop_ticks"] * TICK_VALUE + costs.round_trip if signal["stop_ticks"] else None
    room = max(0, limits["daily_limit"] - max(0, -daily_pnl))
    budget = min(limits["market_budget"], cfg["trade_limit"], room)
    signal.update(risk=risk, budget=budget)
    return [reason for blocked, reason in (
        (unresolved or risk is None or signal["relative_atr"] is None, "HOLD_DATA"),
        (not cfg["start"] <= at.time() < cfg["cutoff"], "HOLD_ENTRY_TIME"),
        (occupied, "HOLD_POSITION"),
        (daily_pnl <= -limits["daily_limit"] or equity <= 0, "HOLD_DAILY_LOSS"),
        (entries >= cfg["max_entries"], "HOLD_MAX_TRADES"),
        (signal["high_vol"], "HOLD_HIGH_VOL"),
        (risk is not None and risk > budget, "HOLD_BUDGET"),
    ) if blocked]


def comparison_can_enter(signal, at, cfg):
    return (cfg["start"] <= at.time() < cfg["cutoff"]
            and signal["stop_ticks"] is not None and signal["relative_atr"] is not None)


def simulate(bars, cfg, warmup, baseline, test):
    if not warmup < baseline[0] <= baseline[1] < test[0] <= test[1]:
        raise ValueError("워밍업, 기준 기간, 시험 기간을 중복 없이 시간순으로 설정하세요.")
    selected = sorted((b for b in bars if warmup <= b.start.date() <= test[1]),
                      key=lambda b: b.start)
    if len({b.start for b in selected}) != len(selected):
        raise ValueError("중복 확정봉이 있습니다.")
    if any(not isclose(p / TICK, round(p / TICK), rel_tol=0, abs_tol=1e-7)
           for b in selected for p in (b.open, b.high, b.low, b.close)):
        raise ValueError("HGH27 호가 단위에 맞지 않는 가격이 있습니다.")
    now = datetime.now(KST)
    selected = [b for b in selected if b.end <= now]
    if sum(b.start.date() < baseline[0] for b in selected) < max(
            cfg["slow"], cfg["z_period"], cfg["er_period"], cfg["atr_period"]):
        raise ValueError("워밍업 확정봉이 부족합니다.")
    costs = Costs(cfg["fee"], cfg["slippage"], TICK_VALUE)
    rows = indicator_rows(selected, cfg)
    base_rows = [(bar, row) for bar, row in rows if baseline[0] <= bar.start.date() <= baseline[1]]
    limits = calibrate(base_rows, cfg, costs)
    test_rows = [(bar, row) for bar, row in rows if test[0] <= bar.start.date() <= test[1]]
    if not test_rows:
        raise ValueError("시험 기간에 확정봉이 없습니다.")
    if not any(classification(bar, row, limits)[1] is not None for bar, row in test_rows
               if cfg["start"] <= bar.start.time() < cfg["cutoff"]):
        raise ValueError("시험 운영시간에 기준 ATR과 대조할 수 있는 봉이 없습니다.")

    signals, trades, shadow_trades, issues = [], [], [], []
    comparison_trades = []
    positions, incomplete = [], []
    pending = previous = last_bar = None
    daily_pnl = total = 0.0
    entries = 0
    unresolved = False
    comparison_unresolved = False
    for bar, row in test_rows:
        if last_bar is None or bar.start.date() != last_bar.start.date():
            daily_pnl, entries = 0.0, 0
            unresolved = False
            comparison_unresolved = False
        gap = last_bar is not None and bar.start != last_bar.end
        if gap:
            if last_bar.start.date() == bar.start.date():
                missing_from = max(last_bar.end, datetime.combine(bar.start.date(), cfg["start"], KST))
                missing_to = min(bar.start, datetime.combine(bar.start.date(), cfg["end"], KST))
                if missing_from < missing_to:
                    issues.append(dict(code="MISSING_BARS", start=missing_from.isoformat(),
                                       end=missing_to.isoformat(),
                                       count=(missing_to - missing_from) // STEP))
            previous = None
            unresolved = unresolved or (last_bar.start.date() == bar.start.date()
                                        and any(not pos.shadow for pos in positions))
            comparison_unresolved = comparison_unresolved or (last_bar.start.date() == bar.start.date()
                                    and any(pos.comparison for pos in positions))
            incomplete.extend(positions)
            positions.clear()
        occupied = any(not pos.shadow for pos in positions)
        if pending is not None:
            signal = pending
            if bar.start != datetime.fromisoformat(signal["at"]):
                signal.update(primary="EXPIRED_MISSING_BAR")
                if signal.get("shadow_status") == "SHADOW_PENDING":
                    signal["shadow_status"] = "SHADOW_SKIPPED"
            else:
                reasons = entry_reasons(signal, bar.start, cfg, limits, costs, daily_pnl, entries,
                                        occupied, cfg["capital"] + total, unresolved)
                signal.update(primary=reasons[0] if reasons else None, additional=reasons[1:])
                if (not comparison_unresolved and not any(pos.comparison for pos in positions)
                        and comparison_can_enter(signal, bar.start, cfg)):
                    alternate = open_position(signal, bar, costs, shadow=True)
                    alternate.comparison = True
                    positions.append(alternate)
                if not reasons or reasons[0] in SHADOW_REASONS:
                    shadow = bool(reasons)
                    positions.append(open_position(signal, bar, costs, shadow))
                    if shadow:
                        signal["shadow_status"] = "SHADOW_OPEN"
                    else:
                        signal.pop("shadow_status", None)
                        entries += 1
                elif signal.get("shadow_status") == "SHADOW_PENDING":
                    signal["shadow_status"] = "SHADOW_SKIPPED"
            pending = None

        for pos in positions[:]:
            trade = exit_position(pos, bar, row, cfg, costs)
            if trade is None:
                if bar.start.time() > cfg["end"]:
                    incomplete.append(pos)
                    positions.remove(pos)
                continue
            positions.remove(pos)
            if pos.comparison:
                comparison_trades.append(trade)
            elif pos.shadow:
                shadow_trades.append(trade)
                pos.signal["shadow_status"] = "SHADOW_CLOSED"
            else:
                trades.append(trade)
                daily_pnl += trade["net"]
                total += trade["net"]

        regime, relative = classification(bar, row, limits)
        current = condition(row, regime, cfg)
        if previous is not None and current and current[1] and current != previous:
            pending = dict(id=len(signals) + 1, at=bar.end.isoformat(), side=current[1],
                           rule=current[0], regime=regime, relative_atr=relative,
                           high_vol=relative is not None and relative >= limits["high_vol"],
                           stop_ticks=stop_ticks(row.atr, cfg) if row.atr is not None else None,
                           indicators=asdict(row), primary=None, additional=[])
            reasons = entry_reasons(pending, bar.end, cfg, limits, costs, daily_pnl, entries,
                                    any(not pos.shadow for pos in positions), cfg["capital"] + total,
                                    unresolved)
            if reasons and reasons[0] in SHADOW_REASONS:
                pending["shadow_status"] = "SHADOW_PENDING"
            signals.append(pending)
        previous, last_bar = current, bar
    if pending:
        pending["primary"] = "EXPIRED_TEST_END"
        if pending.get("shadow_status") == "SHADOW_PENDING":
            pending["shadow_status"] = "SHADOW_SKIPPED"
    incomplete.extend(positions)
    for pos in incomplete:
        if pos.comparison:
            continue
        if pos.shadow:
            pos.signal["shadow_status"] = "SHADOW_INCOMPLETE"
        issues.append(dict(code="SHADOW_INCOMPLETE" if pos.shadow else "POSITION_INCOMPLETE",
                           signal_id=pos.signal["id"], entry=pos.fill,
                           entered=pos.entered.isoformat()))
    issues.extend(dict(code=s["primary"], signal_id=s["id"]) for s in signals
                  if (s["primary"] or "").startswith("EXPIRED"))
    return dict(version=VERSION, symbol=SYMBOL, contract=dict(count=1, multiplier=MULTIPLIER,
                tick=TICK, tick_value=TICK_VALUE), mode="historical", thresholds=limits,
                settings={k: v.isoformat(timespec="minutes") if isinstance(v, time) else v
                          for k, v in cfg.items()},
                periods=dict(warmup=warmup.isoformat(),
                             baseline=[d.isoformat() for d in baseline],
                             test=[d.isoformat() for d in test]),
                status="INCOMPLETE" if any(not p.comparison for p in incomplete)
                    or any(i["code"] == "MISSING_BARS" for i in issues)
                else "COMPLETED",
                quality=dict(test_bars=len(test_rows), baseline_bars=len(base_rows),
                             first=test_rows[0][0].start.isoformat(),
                             last=test_rows[-1][0].end.isoformat(), issues=issues),
                bars=[chart_bar(bar) for bar, _ in test_rows],
                signals=signals, trades=trades, shadow_trades=shadow_trades,
                comparison_trades=comparison_trades,
                comparison=comparison_report(trades, comparison_trades,
                                             sum(p.comparison for p in incomplete)),
                report=report(trades, shadow_trades, signals, base_rows, test_rows, cfg, limits))


def chart_bar(bar):
    return dict(at=bar.start.isoformat(), open=bar.open, high=bar.high,
                low=bar.low, close=bar.close)


def divide(n, d):
    return n / d if d else None


def metrics(trades):
    values = [t["net"] for t in trades]
    wins = [v for v in values if v > 0]
    losses = [-v for v in values if v < 0]
    gain, loss = divide(sum(wins), len(wins)), divide(sum(losses), len(losses))
    return dict(count=len(values), net=sum(values), win_pct=divide(100 * len(wins), len(values)),
                mean=divide(sum(values), len(values)), mean_win=gain, mean_loss=loss,
                payoff=divide(gain, loss) if gain is not None else None,
                profit_factor=divide(sum(wins), sum(losses)))


def comparison_report(trades, comparison_trades, pending):
    reference = metrics(comparison_trades)
    return dict(performance=reference, pending=pending,
                net_difference=sum(trade["net"] for trade in trades) - reference["net"])


def grouped(trades, key):
    groups = defaultdict(list)
    for trade in trades:
        groups[trade[key] or "N/A"].append(trade)
    return {name: metrics(group) for name, group in groups.items()}


def mix(rows, cfg, limits):
    counts = Counter()
    for bar, row in rows:
        if not cfg["start"] <= bar.start.time() < cfg["end"]:
            continue
        regime, relative = classification(bar, row, limits)
        if regime is not None and relative is not None:
            counts["HIGH_VOL" if relative >= limits["high_vol"] else regime] += 1
    return {name: divide(100 * counts[name], sum(counts.values()))
            for name in ("HIGH_VOL", "TREND", "RANGE", "NEUTRAL")}


def shadow_report(shadow, signals):
    states = Counter(s["shadow_status"] for s in signals if "shadow_status" in s)
    targets = sum(states.values())
    avoided = -sum(t["net"] for t in shadow if t["net"] < 0)
    missed = sum(t["net"] for t in shadow if t["net"] > 0)
    return dict(held=sum((s["primary"] or "").startswith("HOLD_") for s in signals),
                targets=targets, completed=len(shadow),
                completion_pct=divide(100 * len(shadow), targets),
                avoided=avoided, missed=missed, net_effect=avoided - missed,
                loss_pct=divide(100 * sum(t["net"] < 0 for t in shadow), len(shadow)),
                mean=divide(missed - avoided, len(shadow)), states=dict(states),
                by_reason=grouped(shadow, "hold"), by_regime=grouped(shadow, "regime"))


def report(trades, shadow, signals, base_rows, test_rows, cfg, limits):
    stats = metrics(trades)
    equity = peak = cfg["capital"]
    curve = [dict(equity=equity, drawdown=0, drawdown_pct=0)]
    for trade in trades:
        equity += trade["net"]
        peak = max(peak, equity)
        curve.append(dict(at=trade["exit_bar"], equity=equity, drawdown=peak - equity,
                          drawdown_pct=100 * (peak - equity) / peak))
    gross = sum(t["gross"] for t in trades)
    fees = len(trades) * 2 * cfg["fee"]
    base_mix, test_mix = mix(base_rows, cfg, limits), mix(test_rows, cfg, limits)
    before, after = base_mix["HIGH_VOL"], test_mix["HIGH_VOL"]
    return dict(performance=dict(stats, return_pct=100 * stats["net"] / cfg["capital"],
                                 cost=sum(t["cost"] for t in trades),
                                 mdd=max(p["drawdown"] for p in curve),
                                 mdd_pct=max(p["drawdown_pct"] for p in curve)),
                equity=curve, sensitivity={ticks: gross - fees - len(trades) * 2 * ticks * TICK_VALUE
                                          for ticks in range(4)},
                breakeven_slippage=divide(gross - fees, len(trades) * 2 * TICK_VALUE),
                by_regime=grouped(trades, "regime"), by_exit=grouped(trades, "reason"),
                by_rule=grouped(trades, "rule"),
                environment=dict(baseline=base_mix, test=test_mix,
                                 high_vol_warning=bool(before and after is not None and after >= 2 * before),
                                 high_vol_change_pp=after - before if None not in (after, before) else None),
                shadow=shadow_report(shadow, signals))
