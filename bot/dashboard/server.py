# -*- coding: utf-8 -*-
"""
Веб-дашборд торгового агента (Alpaca paper).

- Мониторинг: equity-кривая vs SPY, позиции, сигналы, сделки, лог
- Управление: пауза/возобновление, ручной запуск бота, закрытие позиций
- Реалтайм-режим: пока сервер работает и рынок открыт, каждую минуту
  пишется снимок equity, каждые 15 минут запускается проверка бота
  (стоп-лоссы и сигналы) — поверх обычного расписания Планировщика.

Запуск: python server.py  ->  http://127.0.0.1:8787
"""
import csv
import json
import logging
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

DASH_DIR = Path(__file__).resolve().parent
BOT_DIR = DASH_DIR.parent
sys.path.insert(0, str(BOT_DIR))

import config  # noqa: E402
import bot as botmod  # noqa: E402  (используем fetch_daily_closes / satellite_signals)

LOGS_DIR = BOT_DIR / "logs"
LOGS_DIR.mkdir(exist_ok=True)
INTRADAY_CSV = LOGS_DIR / "intraday.csv"
STOP_FILE = BOT_DIR / "STOP"
PYTHON = sys.executable

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOGS_DIR / "dashboard.log", encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("dashboard")

app = FastAPI(title="Alpaca Paper Bot Dashboard")

_trading = None
_data = None
_run_lock = threading.Lock()
_signals_cache = {"ts": 0.0, "data": None}

REALTIME_SNAPSHOT_SEC = 60        # снимок equity раз в минуту
REALTIME_BOTCHECK_SEC = 15 * 60   # проверка бота раз в 15 минут


def clients():
    global _trading, _data
    if _trading is None:
        from dotenv import load_dotenv
        import os
        load_dotenv(BOT_DIR.parent / "alpaca.env")
        from alpaca.trading.client import TradingClient
        from alpaca.data.historical import StockHistoricalDataClient
        _trading = TradingClient(os.getenv("ALPACA_API_KEY"),
                                 os.getenv("ALPACA_SECRET_KEY"), paper=True)
        _data = StockHistoricalDataClient(os.getenv("ALPACA_API_KEY"),
                                          os.getenv("ALPACA_SECRET_KEY"))
    return _trading, _data


def read_csv_rows(path):
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def spy_last_price(data_client):
    try:
        from alpaca.data.requests import StockLatestTradeRequest
        t = data_client.get_stock_latest_trade(
            StockLatestTradeRequest(symbol_or_symbols="SPY"))
        return float(t["SPY"].price)
    except Exception as e:
        log.warning("Не смог получить цену SPY: %s", e)
        return None


# ---------------------------------------------------------------------------
# API: мониторинг
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(DASH_DIR / "static" / "index.html")


@app.get("/api/status")
def api_status():
    trading, _ = clients()
    account = trading.get_account()
    clock = trading.get_clock()
    equity = float(account.equity)
    positions = []
    for p in trading.get_all_positions():
        weight = float(p.market_value) / equity if equity else 0
        limit = (config.MAX_WEIGHT_SAFE if p.symbol in config.CORE_WEIGHTS
                 else config.MAX_WEIGHT_RISK)
        positions.append({
            "symbol": p.symbol,
            "qty": float(p.qty),
            "entry": float(p.avg_entry_price),
            "price": float(p.current_price),
            "value": float(p.market_value),
            "pl": float(p.unrealized_pl),
            "plpc": float(p.unrealized_plpc),
            "today_pl": float(p.unrealized_intraday_pl or 0),
            "core": p.symbol in config.CORE_WEIGHTS,
            "weight": weight,
            "weight_limit": limit,
            "over_limit": weight > limit,
        })
    positions.sort(key=lambda x: -x["value"])
    state = {}
    state_file = LOGS_DIR / "state.json"
    if state_file.exists():
        state = json.loads(state_file.read_text(encoding="utf-8"))
    return {
        "equity": float(account.equity),
        "cash": float(account.cash),
        "market_open": clock.is_open,
        "next_open": str(clock.next_open),
        "next_close": str(clock.next_close),
        "server_time_et": str(clock.timestamp),
        "positions": positions,
        "baseline_equity": state.get("baseline_equity"),
        "baseline_date": state.get("baseline_date"),
        "halted": state.get("halted", False),
        "paused": STOP_FILE.exists(),
        "mode": {
            "auto_enter": config.AUTO_ENTER_SATELLITE,
            "auto_exit_signal": config.AUTO_EXIT_ON_SIGNAL,
            "auto_rebalance": config.AUTO_REBALANCE_CORE,
            "auto_stop_loss": config.AUTO_STOP_LOSS,
        },
    }


@app.get("/api/decisions")
def api_decisions(limit: int = 200):
    """Журнал решений бота: что решил, исполнил ли и ПОЧЕМУ."""
    path = LOGS_DIR / "decisions.jsonl"
    if not path.exists():
        return {"decisions": []}
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return {"decisions": out[::-1]}


@app.get("/api/fills")
def api_fills():
    """Исполненные филлы с замером slippage (bp) от цены решения."""
    return {"fills": read_csv_rows(LOGS_DIR / "fills.csv")[::-1][:30]}


@app.get("/api/history")
def api_history():
    points = []
    for r in read_csv_rows(LOGS_DIR / "equity.csv"):
        points.append({"t": r["timestamp_utc"], "equity": float(r["equity"]),
                       "spy": float(r["spy_close"]) if r.get("spy_close") else None})
    for r in read_csv_rows(INTRADAY_CSV):
        points.append({"t": r["timestamp_utc"], "equity": float(r["equity"]),
                       "spy": float(r["spy"]) if r.get("spy") else None})
    points.sort(key=lambda x: x["t"])
    return {"points": points}


@app.get("/api/trades")
def api_trades():
    rows = read_csv_rows(LOGS_DIR / "trades.csv")
    return {"trades": rows[::-1][:50]}


@app.get("/api/signals")
def api_signals():
    now = time.time()
    if _signals_cache["data"] and now - _signals_cache["ts"] < 600:
        return _signals_cache["data"]
    trading, data_client = clients()
    clock = trading.get_clock()
    today_et = clock.timestamp.date()
    closes = botmod.fetch_daily_closes(
        data_client, config.SATELLITE_UNIVERSE, today_et)
    signals = botmod.satellite_signals(closes)
    held = {p.symbol for p in trading.get_all_positions()}
    out = {"computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "signals": [
               {"symbol": s, "on": sig["on"],
                "momentum": sig["momentum"], "close": sig["last_close"],
                "held": s in held}
               for s, sig in sorted(signals.items(),
                                    key=lambda kv: -kv[1]["momentum"])]}
    _signals_cache.update(ts=now, data=out)
    return out


@app.get("/api/logs")
def api_logs():
    path = LOGS_DIR / "bot.log"
    if not path.exists():
        return {"lines": []}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": lines[-120:]}


@app.get("/api/config")
def api_config():
    return {
        "core_weights": config.CORE_WEIGHTS,
        "satellite_universe": config.SATELLITE_UNIVERSE,
        "satellite_slot_pct": config.SATELLITE_SLOT_PCT,
        "satellite_max_positions": config.SATELLITE_MAX_POSITIONS,
        "sma": [config.SMA_FAST, config.SMA_SLOW],
        "stop_loss_pct": config.STOP_LOSS_PCT,
        "max_drawdown_halt": config.MAX_DRAWDOWN_HALT,
    }


# ---------------------------------------------------------------------------
# API: управление
# ---------------------------------------------------------------------------

@app.post("/api/pause")
def api_pause():
    STOP_FILE.write_text("paused from dashboard "
                         + datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    log.info("Бот поставлен на паузу из дашборда")
    return {"paused": True}


@app.post("/api/resume")
def api_resume():
    if STOP_FILE.exists():
        STOP_FILE.unlink()
    log.info("Бот снят с паузы из дашборда")
    return {"paused": False}


@app.post("/api/run")
def api_run(dry: bool = False, queue: bool = False):
    if not _run_lock.acquire(blocking=False):
        return JSONResponse({"ok": False, "output": "Запуск уже идёт, подождите."},
                            status_code=409)
    try:
        cmd = [PYTHON, str(BOT_DIR / "bot.py")]
        if dry:
            cmd.append("--dry-run")
        if queue:
            cmd.append("--queue")
        log.info("Ручной запуск бота из дашборда: %s", cmd)
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=300, cwd=str(BOT_DIR),
                              env={**__import__("os").environ, "PYTHONUTF8": "1"})
        output = (proc.stdout or "") + (proc.stderr or "")
        return {"ok": proc.returncode == 0, "output": output[-4000:]}
    except subprocess.TimeoutExpired:
        return JSONResponse({"ok": False, "output": "Таймаут запуска (300 c)"},
                            status_code=500)
    finally:
        _run_lock.release()


@app.post("/api/close/{symbol}")
def api_close(symbol: str):
    symbol = symbol.upper()
    trading, _ = clients()
    from alpaca.common.exceptions import APIError
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    try:
        for o in trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN,
                                                     symbols=[symbol])):
            trading.cancel_order_by_id(o.id)
        time.sleep(1)
        order = trading.close_position(symbol)
        botmod.log_trade(datetime.now(timezone.utc).date().isoformat(), symbol,
                         "sell", "close", order.qty or order.notional, "",
                         "закрыто вручную из дашборда", str(order.id),
                         str(order.status))
        with open(LOGS_DIR / "decisions.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "run_date": datetime.now(timezone.utc).date().isoformat(),
                "kind": "manual", "symbol": symbol,
                "decision": "Позиция закрыта вручную",
                "executed": True,
                "reason": "Команда пользователя: кнопка «закрыть» в дашборде.",
                "data": {},
            }, ensure_ascii=False) + "\n")
        log.info("Позиция %s закрыта вручную из дашборда", symbol)
        return {"ok": True}
    except APIError as e:
        log.error("Не удалось закрыть %s: %s", symbol, e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


# ---------------------------------------------------------------------------
# Реалтайм-цикл
# ---------------------------------------------------------------------------

def realtime_loop():
    last_snapshot = 0.0
    last_botcheck = time.time()  # первый запуск бота — через 15 мин, не сразу
    log.info("Реалтайм-цикл запущен (снимки %ds, проверки бота %ds)",
             REALTIME_SNAPSHOT_SEC, REALTIME_BOTCHECK_SEC)
    while True:
        try:
            trading, data_client = clients()
            clock = trading.get_clock()
            now = time.time()
            if clock.is_open:
                if now - last_snapshot >= REALTIME_SNAPSHOT_SEC:
                    account = trading.get_account()
                    spy = spy_last_price(data_client)
                    new = not INTRADAY_CSV.exists()
                    with open(INTRADAY_CSV, "a", newline="",
                              encoding="utf-8") as f:
                        w = csv.writer(f)
                        if new:
                            w.writerow(["timestamp_utc", "equity", "cash", "spy"])
                        w.writerow([datetime.now(timezone.utc)
                                    .isoformat(timespec="seconds"),
                                    account.equity, account.cash, spy or ""])
                    last_snapshot = now
                if (now - last_botcheck >= REALTIME_BOTCHECK_SEC
                        and not STOP_FILE.exists()):
                    last_botcheck = now
                    if _run_lock.acquire(blocking=False):
                        try:
                            log.info("Реалтайм-проверка: запускаю бота")
                            subprocess.run(
                                [PYTHON, str(BOT_DIR / "bot.py")],
                                capture_output=True, timeout=300,
                                cwd=str(BOT_DIR))
                        finally:
                            _run_lock.release()
        except Exception as e:
            log.warning("Ошибка реалтайм-цикла: %s", e)
        time.sleep(20)


app.mount("/static", StaticFiles(directory=DASH_DIR / "static"), name="static")

if __name__ == "__main__":
    threading.Thread(target=realtime_loop, daemon=True).start()
    # Только localhost: без авторизации наружу не светим
    uvicorn.run(app, host="127.0.0.1", port=8787, log_level="warning")
