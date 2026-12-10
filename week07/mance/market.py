"""NH read-only data adapter for the final project."""

import time
from datetime import datetime, timedelta

from week05.copper import market as legacy

from backend.config import DEFAULT_BASE_URLS, Config, EnvironmentConfig, MarketConfig
from backend.nh_api import runtime
from backend.nh_api.errors import GatewayError, TransportError
from backend.nh_api.session import create_session
from bot.credentials import load_env_file

from week05.copper.strategy import KST

api = legacy.api
at_end = legacy.at_end
parse_bar = legacy.parse_bar


def connect(env_file, *, credentials=None, **session_options):
    import os

    environment = "paper"
    prefix = "NH_PAPER_OVERSEAS_APP_"
    if credentials is None:
        load_env_file(env_file)
        credentials = tuple(os.environ.get(prefix + name, "").strip() for name in ("KEY", "SECRET"))
    key, secret = credentials
    if not key or not secret:
        raise ValueError(f"Set {prefix}KEY and {prefix}SECRET in {env_file}")
    config = EnvironmentConfig(environment, DEFAULT_BASE_URLS[environment],
                               MarketConfig(environment, "domestic", "", ""),
                               MarketConfig(environment, "overseas", key, secret))
    session = create_session(config=Config(environment, {environment: config}), **session_options)
    runtime.use(session)
    return session


quote_symbol = legacy.quote_symbol


def fetch_bars(symbol, exchange, first, last, stamp, *, now=None):
    now = now or datetime.now(KST)
    result = {}
    # End-labelled midnight belongs to the previous day.
    last_request = min(now.date(), last + timedelta(days=stamp == "end"))
    if first > last_request:
        return []
    cursor = api.FIRST_PAGE
    seen = set()
    while cursor:
        if cursor in seen:
            raise ValueError(f"Repeated NH REST pagination cursor for {symbol}")
        seen.add(cursor)
        for delay in (1, 2, 4, None):
            try:
                raw = api.chart_minute(symbol, exch_cd=exchange, inq_strt_dt=first.strftime("%Y%m%d"),
                                       inq_ed_dt=last_request.strftime("%Y%m%d"), dcnt="5", next_key=cursor)
                break
            except GatewayError as exc:
                if exc.code != "EGW036" or delay is None:
                    raise
                time.sleep(delay)
            except TransportError:
                if delay is None:
                    raise
                time.sleep(5)
        for row in raw.get("Occurs1") or []:
            bar = parse_bar(row, stamp)
            if first <= bar.start.date() <= last and bar.end <= now:
                if bar.start in result and result[bar.start] != bar:
                    raise ValueError(f"Conflicting NH REST bars at {bar.start.isoformat()}")
                result.setdefault(bar.start, bar)
        cursor = str(raw.get("nxt_key") or "").strip()
        if at_end(cursor):
            break
    return [result[key] for key in sorted(result)]
