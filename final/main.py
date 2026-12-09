"""Serve NH MANCE LAB backtests and live virtual sessions."""

import argparse
import asyncio
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import asdict
from datetime import date, datetime, timedelta
from math import isfinite
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
# The shared market clients in earlier weeks are imported as repository modules.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mance.lab import (CLOCKS, FIELDS, MULTIPLIER, PRESETS, PRESET_FIELDS,
                        SYMBOL, TICK_VALUE, settings, simulate, strategy_name)
from week05.copper.strategy import KST

RUNS = ROOT / "results" / "lab-runs"
LIVE_RUNS = RUNS / "live"
ASSETS = ROOT / "mance"


def prompt(run):
    context = {key: run[key] for key in ("mode", "symbol", "contract", "periods", "settings",
                                         "thresholds", "status", "quality", "report")}
    context["report"] = {k: v for k, v in context["report"].items() if k != "equity"}
    context["comparison_without_entry_filters"] = run["comparison"]
    context["allowed_settings"] = FIELDS
    payload = json.dumps(context, ensure_ascii=False, indent=2).replace(": null", ': "N/A"')
    return ("너는 선물 시스템트레이딩 전략을 검토하는 퀀트 분석가야. 아래 결과를 바탕으로 "
            "수익성, 최대낙폭, 국면·시간대·청산 사유별 손실, 거래비용 민감도와 "
            "보류 규칙 적용·제외의 체결 수와 순손익 차이를 검토해 줘. "
            "두 운용은 같은 진입 신호·동시 1계약·청산 규칙·비용을 사용해.\n"
            "확인된 사실과 추론을 구분하고 표본이나 정보가 부족하면 결론을 유보해 줘. "
            "허용 범위 내 설정 실험값을 최대 3개 제안하고 근거, 부작용, 독립 기간 검증 방법을 "
            "설명해 줘. R1~R6 해제나 사용자 위험 한도 확대는 제안하지 말아 줘. "
            "개별 보류 신호 추적 합계와 독립 비교 운용의 손익을 구분해 줘.\n\n"
            "설정 허용 범위 배열은 [기본값, 최솟값, 최댓값, 입력 단위] 순서야.\n" + payload)


def run_request(payload, *, env_file, bar_stamp):
    if payload.get("source", "nh") != "nh":
        raise ValueError("백테스트는 NH 모의 환경 시세만 사용합니다.")
    cfg = settings(payload["settings"])
    warm, base_first, base_last, first, last = (
        date.fromisoformat(payload["periods"][key])
        for key in ("warmup", "base_first", "base_last", "test_first", "test_last"))
    if not warm < base_first <= base_last < first <= last:
        raise ValueError("워밍업, 기준 기간, 시험 기간을 시간순으로 입력하세요.")
    try:
        from mance.market import connect, fetch_bars
        session = connect(env_file, timeout=20)
        try:
            bars = fetch_bars(SYMBOL, "FCME", warm, last, bar_stamp)
        finally:
            session.close()
    except Exception:
        raise ValueError("NH 모의 환경의 시세 조회에 실패했습니다. 인증 설정과 연결을 확인하세요.") from None
    run = simulate(bars, cfg, warm, (base_first, base_last), (first, last))
    selected = sorted((bar for bar in bars if warm <= bar.start.date() <= last
                       and bar.end <= datetime.now(KST)), key=lambda b: b.start)
    data = json.dumps([asdict(bar) for bar in selected], default=str, separators=(",", ":"))
    run.update(id=uuid4().hex, name=strategy_name(run["settings"]), data_source="nh",
               data_sha256=hashlib.sha256(data.encode()).hexdigest())
    run["prompt"] = prompt(run)
    RUNS.mkdir(parents=True, exist_ok=True)
    path = RUNS / f"{run['id']}.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(run, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temporary.replace(path)
    return run


def saved_run(run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("기준으로 사용할 저장된 백테스트를 선택하세요.")
    path = RUNS / f"{run_id}.json"
    if not path.is_file():
        raise ValueError("선택한 기준 실행을 찾을 수 없습니다.")
    run = json.loads(path.read_text(encoding="utf-8"))
    run["name"] = strategy_name(run["settings"])
    return run


def check_calibration(run, today):
    try:
        baseline_end = date.fromisoformat(run["periods"]["baseline"][1])
        limits = run["thresholds"]
        values = [limits[key] for key in ("er_low", "er_high", "high_vol", "market_budget", "daily_limit")]
        medians = limits["atr_medians"]
        if not medians or not all(isfinite(value) for value in values) or not all(
                isfinite(value) and value > 0 for value in medians.values()):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError("운용에 필요한 기준 데이터가 있는 저장된 백테스트를 선택하세요.") from None
    if baseline_end >= today:
        raise ValueError("오늘보다 앞선 기준 기간의 실행을 선택하세요.")


def live_worker(args):
    from mance.lab_live import operate_week, save

    file = LIVE_RUNS / f"{args.live_id}.json"
    stage = "LIVE_INPUT_ERROR"
    try:
        current = json.loads(file.read_text(encoding="utf-8"))
        credentials = tuple(json.load(sys.stdin)) if args.live_credentials else None
        setup = saved_run(args.calibration)
        stage = "LIVE_DEPENDENCY_ERROR"
        from mance import market
        from week05.copper import live

        stage = "LIVE_WORKER_ERROR"
        asyncio.run(operate_week(file, setup, args.env_file, args.bar_stamp,
                                 datetime.fromisoformat(current["started"]), credentials))
    except Exception as exc:
        current = json.loads(file.read_text(encoding="utf-8"))
        current.update(status="FAILED", updated=datetime.now(KST).isoformat())
        current.setdefault("events", []).append(dict(kind=stage, at=current["updated"],
                                                       error_type=type(exc).__name__))
        save(file, current)


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, value, status=200):
        self.reply(json.dumps(value, ensure_ascii=False, allow_nan=False).encode(),
                   "application/json; charset=utf-8", status)

    def local_host(self):
        return self.headers.get("Host") in {
            f"localhost:{self.server.server_port}", f"127.0.0.1:{self.server.server_port}"}

    def do_GET(self):
        if not self.local_host():
            self.send_error(403)
        elif self.path == "/":
            self.reply((ASSETS / "lab.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/config":
            self.json(dict(fields=FIELDS, clocks=CLOCKS, presets=PRESETS,
                           preset_fields=PRESET_FIELDS, tick_value=TICK_VALUE, multiplier=MULTIPLIER))
        elif self.path == "/runs":
            runs = []
            today = datetime.now(KST).date()
            for path in sorted(RUNS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    run = saved_run(path.stem)
                    if (run.get("mode") != "historical"
                            or not {"performance", "shadow"} <= run.get("report", {}).keys()
                            or not run.get("periods", {}).get("test")):
                        continue
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
                try:
                    check_calibration(run, today)
                    eligible = True
                except ValueError:
                    eligible = False
                runs.append(dict(id=run["id"], name=run["name"], period=run["periods"]["test"],
                                 live_eligible=eligible,
                                 saved_at=datetime.fromtimestamp(path.stat().st_mtime, KST).isoformat()))
            self.json(runs)
        elif self.path == "/live":
            latest = max(LIVE_RUNS.glob("*.json"), key=lambda p: p.stat().st_mtime, default=None)
            if latest is None:
                self.json(None)
            else:
                run = json.loads(latest.read_text(encoding="utf-8"))
                active = getattr(self.server, "live_process", None)
                running = active is not None and active.poll() is None
                if not running and run["status"] in ("READY", "WAITING", "RUNNING", "PAUSED"):
                    run["status"] = "INCOMPLETE"
                self.json(dict(run, id=latest.stem, active=running))
        elif re.fullmatch(r"/runs/[0-9a-f]{32}", self.path):
            try:
                self.json(saved_run(self.path.rsplit("/", 1)[-1]))
            except (OSError, ValueError, KeyError, TypeError):
                self.send_error(404)
        else:
            self.send_error(404)

    def do_POST(self):
        if (not self.local_host() or
                self.headers.get("Origin") not in (None, f"http://{self.headers.get('Host')}")):
            self.send_error(403)
            return
        if self.path not in ("/runs", "/live", "/live/stop") or self.headers.get_content_type() != "application/json":
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 20_000_000:
                raise ValueError("요청 크기는 최대 20MB입니다.")
            request = json.loads(self.rfile.read(size))
            if not isinstance(request, dict):
                raise ValueError("잘못된 실행 요청입니다.")
            if self.path == "/live":
                self.json(self.start_live(request), 202)
            elif self.path == "/live/stop":
                live_file = getattr(self.server, "live_file", None)
                if live_file is None or self.server.live_process.poll() is not None:
                    raise ValueError("진행 중인 실시간 세션이 없습니다.")
                live_file.with_suffix(".stop").touch()
                self.json({"status": "STOP_REQUESTED"}, 202)
            else:
                self.json(run_request(request, env_file=self.server.env_file, bar_stamp=self.server.bar_stamp))
        except (TypeError, KeyError, AttributeError):
            self.json({"error": "실행 요청에 필요한 입력을 확인하세요."}, 400)
        except ValueError as exc:
            self.json({"error": str(exc)}, 400)
        except OSError:
            self.json({"error": "실행 기록을 저장하지 못했습니다."}, 500)

    def start_live(self, request):
        active = getattr(self.server, "live_process", None)
        if active is not None and active.poll() is None:
            raise ValueError("이미 실시간 운용이 진행 중입니다.")
        run = saved_run(request.get("calibration"))
        now = datetime.now(KST)
        check_calibration(run, now.date())
        credentials = [request.get("app_key", ""), request.get("app_secret", "")]
        if any(not isinstance(value, str) or len(value) > 4096 for value in credentials):
            raise ValueError("NH 앱 키와 Secret을 확인하세요.")
        credentials = [value.strip() for value in credentials]
        if any(credentials) and not all(credentials):
            raise ValueError("NH 앱 키와 Secret을 모두 입력하세요.")
        use_credentials = all(credentials)
        LIVE_RUNS.mkdir(parents=True, exist_ok=True)
        run_id = uuid4().hex
        file = LIVE_RUNS / f"{run_id}.json"
        initial = dict(status="READY", started=now.isoformat(),
                       name=strategy_name(run["settings"]), calibration=run["id"],
                       deadline=(now + timedelta(days=7)).isoformat(),
                       updated=now.isoformat(), events=[])
        file.write_text(json.dumps(initial), encoding="utf-8")
        try:
            command = [sys.executable, str(Path(__file__).resolve()), "--live-id", run_id,
                       "--calibration", run["id"], "--env-file", str(self.server.env_file.resolve()),
                       "--bar-stamp", self.server.bar_stamp]
            if use_credentials:
                command.append("--live-credentials")
            self.server.live_process = subprocess.Popen(
                command, stdin=subprocess.PIPE if use_credentials else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if use_credentials:
                with self.server.live_process.stdin as pipe:
                    pipe.write(json.dumps(credentials).encode("ascii"))
        except OSError:
            file.write_text(json.dumps(dict(initial, status="FAILED")),
                            encoding="utf-8")
            raise
        self.server.live_file = file
        return {"id": run_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--bar-stamp", choices=("start", "end"), default="start")
    parser.add_argument("--live-id", help=argparse.SUPPRESS)
    parser.add_argument("--calibration", help=argparse.SUPPRESS)
    parser.add_argument("--live-credentials", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (ROOT / ".deps").is_dir():
        sys.path.append(str(ROOT / ".deps"))
    if args.live_id:
        if not re.fullmatch(r"[0-9a-f]{32}", args.live_id):
            parser.error("Invalid live run ID")
        live_worker(args)
        return
    with HTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.env_file, server.bar_stamp = args.env_file, args.bar_stamp
        print(f"NH MANCE LAB  http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if getattr(server, "live_process", None) and server.live_process.poll() is None:
                server.live_file.with_suffix(".stop").touch()


if __name__ == "__main__":
    main()
