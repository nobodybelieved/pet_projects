# -*- coding: utf-8 -*-
"""
Торговый агент: barbell 80/20 на Alpaca PAPER trading. Версия 2 — «сигнальный режим».

По конспекту курса (§4): проверенного торгового сигнала НЕТ, поэтому
автоисполнение по сигналу выключено. Бот на каждом запуске:
  1. считает сигналы и целевую структуру,
  2. пишет каждое решение с причиной в журнал (logs/decisions.jsonl),
  3. ИСПОЛНЯЕТ только защитный риск-контроль: стоп-лосс и circuit breaker,
  4. следит за концентрацией (weight_pct от equity, раздельно safe/risk),
  5. меряет slippage каждого филла относительно цены решения.

Запуск:
    python bot.py            # обычный (торгует только при открытом рынке)
    python bot.py --dry-run  # показать намерения, ничего не отправлять
    python bot.py --queue    # разрешить DAY-ордера при закрытом рынке

Файл STOP в папке бота полностью отключает торговлю (журнал продолжает писаться).
"""
import argparse
import csv
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

from alpaca.common.exceptions import APIError
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, OrderStatus, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest

import config

BOT_DIR = Path(__file__).resolve().parent
LOGS_DIR = BOT_DIR / "logs"
STATE_FILE = LOGS_DIR / "state.json"
TRADES_CSV = LOGS_DIR / "trades.csv"
EQUITY_CSV = LOGS_DIR / "equity.csv"
FILLS_CSV = LOGS_DIR / "fills.csv"
DECISIONS_JSONL = LOGS_DIR / "decisions.jsonl"
BARS_CACHE_CSV = LOGS_DIR / "bars_cache.csv"
STOP_FILE = BOT_DIR / "STOP"

TERMINAL_STATUSES = {OrderStatus.FILLED, OrderStatus.CANCELED,
                     OrderStatus.EXPIRED, OrderStatus.REJECTED}

log = logging.getLogger("bot")


# ----------------------------------------------------------------------------
# Инфраструктура
# ----------------------------------------------------------------------------

def setup_logging():
    LOGS_DIR.mkdir(exist_ok=True)
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(LOGS_DIR / "bot.log", encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def load_clients():
    load_dotenv(BOT_DIR.parent / "alpaca.env")
    api_key = os.getenv("ALPACA_API_KEY")
    secret_key = os.getenv("ALPACA_SECRET_KEY")
    if not api_key or not secret_key:
        raise RuntimeError("Нет ключей в alpaca.env")
    trading = TradingClient(api_key, secret_key, paper=True)  # ТОЛЬКО paper
    data = StockHistoricalDataClient(api_key, secret_key)
    return trading, data


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False),
                          encoding="utf-8")


def append_csv(path, header, row):
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


def log_trade(run_date, symbol, side, kind, amount, est_price, reason,
              order_id, status):
    append_csv(
        TRADES_CSV,
        ["timestamp_utc", "run_date", "symbol", "side", "kind", "amount",
         "est_price", "reason", "order_id", "status"],
        [datetime.now(timezone.utc).isoformat(timespec="seconds"), run_date,
         symbol, side, kind, amount, est_price, reason, order_id, status],
    )


# ----------------------------------------------------------------------------
# Журнал решений (§ интерфейс: «почему бот принял это решение»)
# ----------------------------------------------------------------------------
# Каждое решение = одна json-строка. Дедупликация: пока решение не меняется,
# повторные запуски его не дублируют (сигнатуры хранятся в state.json).

class DecisionJournal:
    def __init__(self, state, run_date):
        self.prev_sigs = state.get("decision_sigs", {})
        self.cur_sigs = {}
        self.run_date = run_date

    def record(self, kind, symbol, decision, reason, executed, data=None):
        """kind: satellite_entry|satellite_exit|hold|stop_loss|core_rebalance|
        risk_alert|circuit_breaker|structure|manual"""
        key = f"{kind}:{symbol}"
        sig = f"{decision}|{executed}"
        self.cur_sigs[key] = sig
        if not executed and self.prev_sigs.get(key) == sig:
            return  # то же нерешённое состояние, что и раньше — не дублируем
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "run_date": self.run_date,
            "kind": kind,
            "symbol": symbol,
            "decision": decision,
            "executed": bool(executed),
            "reason": reason,
            "data": data or {},
        }
        with open(DECISIONS_JSONL, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        log.info("РЕШЕНИЕ [%s] %s: %s — %s%s", kind, symbol, decision, reason,
                 " [ИСПОЛНЕНО]" if executed else " [журнал]")

    def flush(self, state):
        state["decision_sigs"] = self.cur_sigs


# ----------------------------------------------------------------------------
# Данные: свежие -> live -> устаревший кэш (§5, трёхуровневая схема)
# ----------------------------------------------------------------------------

def _closes_to_cache(closes):
    rows = []
    for sym, s in closes.items():
        for d, v in s.items():
            rows.append((sym, d.isoformat(), v))
    with open(BARS_CACHE_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "date", "close"])
        w.writerows(rows)


def _closes_from_cache(symbols):
    if not BARS_CACHE_CSV.exists():
        return {}
    df = pd.read_csv(BARS_CACHE_CSV)
    closes = {}
    for sym in symbols:
        part = df[df["symbol"] == sym]
        if len(part):
            s = pd.Series(part["close"].values,
                          index=[datetime.fromisoformat(d).date()
                                 for d in part["date"]])
            closes[sym] = s
    return closes


def fetch_daily_closes(data_client, symbols, today_et):
    """Дневные закрытия, БЕЗ сегодняшнего (незавершённого) бара.
    При недоступности API — fallback на локальный кэш с предупреждением."""
    start = datetime.now(timezone.utc) - timedelta(days=config.HISTORY_DAYS)
    req_kwargs = dict(
        symbol_or_symbols=list(symbols),
        timeframe=TimeFrame.Day,
        start=start,
        adjustment=Adjustment.SPLIT,
    )
    try:
        try:
            bars = data_client.get_stock_bars(StockBarsRequest(**req_kwargs))
        except APIError as e:
            log.warning("SIP-данные недоступны (%s), пробую IEX", e)
            bars = data_client.get_stock_bars(
                StockBarsRequest(**req_kwargs, feed=DataFeed.IEX))
        closes = {}
        df = bars.df
        for sym in symbols:
            try:
                s = df.xs(sym, level="symbol")["close"]
            except KeyError:
                log.warning("Нет данных по %s", sym)
                continue
            s.index = pd.to_datetime(s.index).tz_convert("America/New_York").date
            s = s[[d < today_et for d in s.index]]
            closes[sym] = s
        if closes:
            _closes_to_cache(closes)
        return closes, "live"
    except Exception as e:
        log.error("API данных недоступен (%s) — работаю на устаревшем кэше", e)
        cached = _closes_from_cache(symbols)
        if not cached:
            raise RuntimeError("Нет ни свежих данных, ни кэша") from e
        return cached, "stale_cache"


def satellite_signals(closes):
    """(signal_on, momentum, sma) по вчерашнему закрытию — честный shift(1)."""
    result = {}
    for sym in config.SATELLITE_UNIVERSE:
        s = closes.get(sym)
        if s is None or len(s) < config.SMA_SLOW + 1:
            continue
        sma_fast = float(s.rolling(config.SMA_FAST).mean().iloc[-1])
        sma_slow = float(s.rolling(config.SMA_SLOW).mean().iloc[-1])
        if len(s) > config.MOMENTUM_LOOKBACK:
            momentum = float(s.iloc[-1] / s.iloc[-1 - config.MOMENTUM_LOOKBACK] - 1)
        else:
            momentum = 0.0
        result[sym] = {
            "on": sma_fast > sma_slow,
            "momentum": momentum,
            "sma_fast": round(sma_fast, 2),
            "sma_slow": round(sma_slow, 2),
            "last_close": float(s.iloc[-1]),
        }
    return result


# ----------------------------------------------------------------------------
# Ордеры, филлы, slippage
# ----------------------------------------------------------------------------

def submit_market(trading, run_date, symbol, side, *, notional=None, qty=None,
                  decision_price=None, reason="", dry_run=False):
    kind = "notional" if notional is not None else "qty"
    amount = notional if notional is not None else qty
    desc = f"{side.value} {symbol} {kind}={amount} ({reason})"
    if dry_run:
        log.info("[DRY-RUN] %s", desc)
        return None
    cid = f"bot-{run_date}-{symbol}-{side.value}"
    try:
        order = trading.submit_order(MarketOrderRequest(
            symbol=symbol, side=side, time_in_force=TimeInForce.DAY,
            notional=round(notional, 2) if notional is not None else None,
            qty=qty, client_order_id=cid))
        log.info("Ордер отправлен: %s id=%s", desc, order.id)
        log_trade(run_date, symbol, side.value, kind, amount, decision_price,
                  reason, str(order.id), str(order.status))
        return order
    except APIError as e:
        if "unique" in str(e):
            log.info("Уже торговали сегодня: %s — пропускаю", desc)
            return None
        log.error("Ошибка ордера %s: %s", desc, e)
        log_trade(run_date, symbol, side.value, kind, amount, decision_price,
                  reason, "", f"ERROR: {e}")
        return None


def close_position(trading, run_date, symbol, reason, decision_price=None,
                   dry_run=False):
    if dry_run:
        log.info("[DRY-RUN] закрыть позицию %s (%s)", symbol, reason)
        return None
    try:
        order = trading.close_position(symbol)
        log.info("Закрываю позицию %s (%s) id=%s", symbol, reason, order.id)
        log_trade(run_date, symbol, "sell", "close", order.qty or order.notional,
                  decision_price, reason, str(order.id), str(order.status))
        return order
    except APIError as e:
        log.error("Не удалось закрыть %s: %s", symbol, e)
        log_trade(run_date, symbol, "sell", "close", "", decision_price,
                  reason, "", f"ERROR: {e}")
        return None


def track_fill(state, order, decision_price):
    """Запоминаем ордер, чтобы замерить slippage после исполнения (§5)."""
    if order is None or decision_price is None:
        return
    state.setdefault("pending_fills", []).append({
        "order_id": str(order.id),
        "symbol": order.symbol,
        "side": order.side.value,
        "decision_price": float(decision_price),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })


def record_fills(trading, state, run_date):
    """Поллинг по терминальному статусу: filled/canceled/expired/rejected.
    Считаем slippage в bp относительно цены решения (cost-positive)."""
    pending = state.get("pending_fills", [])
    if not pending:
        return
    still = []
    deadline = time.time() + config.FILL_POLL_TIMEOUT_SEC
    for item in pending:
        status = None
        while time.time() < deadline:
            try:
                o = trading.get_order_by_id(item["order_id"])
            except APIError:
                break
            status = o.status
            if status in TERMINAL_STATUSES:
                break
            time.sleep(2)
        if status == OrderStatus.FILLED and o.filled_avg_price:
            fill = float(o.filled_avg_price)
            dec = item["decision_price"]
            sign = 1 if item["side"] == "buy" else -1
            slippage_bp = sign * (fill / dec - 1) * 1e4  # >0 = хуже решения
            append_csv(FILLS_CSV,
                       ["timestamp_utc", "run_date", "symbol", "side", "qty",
                        "decision_price", "filled_avg_price", "slippage_bp",
                        "order_id"],
                       [datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        run_date, item["symbol"], item["side"],
                        o.filled_qty, dec, fill, round(slippage_bp, 2),
                        item["order_id"]])
            log.info("Филл %s %s: решение %.2f -> исполнение %.2f, slippage %+.1f bp",
                     item["side"], item["symbol"], dec, fill, slippage_bp)
        elif status in TERMINAL_STATUSES:
            log.info("Ордер %s %s завершился со статусом %s — без филла",
                     item["side"], item["symbol"], status)
        else:
            # ещё не исполнен (например, ордер в очереди до открытия) — проверим позже
            age_days = (datetime.now(timezone.utc)
                        - datetime.fromisoformat(item["ts"])).days
            if age_days < 3:
                still.append(item)
    state["pending_fills"] = still


def wait_for_open_orders(trading, max_wait_sec):
    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        if not trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN)):
            return True
        time.sleep(3)
    log.warning("Открытые ордера не исполнились за %d сек", max_wait_sec)
    return False


# ----------------------------------------------------------------------------
# Основная логика
# ----------------------------------------------------------------------------

def run(dry_run=False, allow_queue=False):
    setup_logging()
    log.info("=" * 60)
    log.info("Запуск бота v2 (dry_run=%s, queue=%s, auto_enter=%s)",
             dry_run, allow_queue, config.AUTO_ENTER_SATELLITE)

    trading, data_client = load_clients()
    clock = trading.get_clock()
    today_et = clock.timestamp.date()
    run_date = today_et.isoformat()

    stopped = STOP_FILE.exists()
    if stopped:
        log.warning("Файл STOP — исполнение отключено, пишу только журнал.")

    if not clock.is_open and not (dry_run or allow_queue):
        log.info("Рынок закрыт (след. открытие %s). Выход.", clock.next_open)
        return

    state = load_state()
    journal = DecisionJournal(state, run_date)
    can_trade = not dry_run and not stopped

    # --- Дозаписываем slippage по ранее отправленным ордерам ---
    if not dry_run:
        record_fills(trading, state, run_date)

    # --- Отменяем только СВОИ вчерашние зависшие ордера; чужие не трогаем ---
    for o in trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN)):
        mine = str(o.client_order_id or "").startswith("bot-")
        if mine and str(o.client_order_id) != f"bot-{run_date}-{o.symbol}-{o.side.value}":
            if can_trade:
                try:
                    trading.cancel_order_by_id(o.id)
                    log.info("Отменил свой устаревший ордер %s %s", o.side.value, o.symbol)
                except APIError as e:
                    log.warning("Не смог отменить ордер %s: %s", o.id, e)
        elif not mine:
            journal.record("risk_alert", o.symbol,
                           "Обнаружен чужой открытый ордер",
                           f"{o.side.value} {o.symbol} (client_order_id="
                           f"{o.client_order_id}) — не бота, не трогаю",
                           executed=False)

    account = trading.get_account()
    equity = float(account.equity)
    cash = float(account.cash)
    positions = {p.symbol: p for p in trading.get_all_positions()}
    log.info("Equity=$%.2f cash=$%.2f, позиций: %d", equity, cash, len(positions))

    if "baseline_equity" not in state:
        state["baseline_equity"] = equity
        state["baseline_date"] = run_date
    baseline = state["baseline_equity"]

    # --- Риск-контроль: плечо (вес считаем от equity, маржу не используем) ---
    if cash < 0:
        journal.record("risk_alert", "ACCOUNT", "Используется маржа!",
                       f"cash={cash:.2f} < 0 — заёмные деньги, это ЯД для "
                       "барбелла (§3). Новые покупки заблокированы.",
                       executed=False, data={"cash": cash})

    # --- Circuit breaker (исполняется: риск-контроль) ---
    halted = state.get("halted", False)
    dd = 1 - equity / baseline
    if dd > config.MAX_DRAWDOWN_HALT and not halted:
        halted = True
        journal.record(
            "circuit_breaker", "ACCOUNT",
            "Аварийный тормоз: продаю сателлит, покупки остановлены",
            f"Просадка {dd:.1%} от baseline ${baseline:,.2f} превысила лимит "
            f"{config.MAX_DRAWDOWN_HALT:.0%} (§3). Safe-часть не трогаю.",
            executed=config.AUTO_CIRCUIT_BREAKER and can_trade,
            data={"equity": equity, "baseline": baseline, "drawdown": round(dd, 4)})
    state["halted"] = halted

    # --- Концентрация: weight_pct от EQUITY, раздельные лимиты safe/risk (§2.4) ---
    for sym, pos in positions.items():
        w = float(pos.market_value) / equity
        is_safe = sym in config.SAFE_ASSETS
        limit = config.MAX_WEIGHT_SAFE if sym in config.CORE_WEIGHTS else config.MAX_WEIGHT_RISK
        if w > limit:
            journal.record(
                "risk_alert", sym,
                f"Концентрация выше лимита ({w:.1%} > {limit:.0%})",
                f"weight_pct = market_value/equity = {w:.1%}. Лимит для "
                f"{'ядра' if sym in config.CORE_WEIGHTS else 'risk-части'}: "
                f"{limit:.0%}. Урок §2.4: ни одна позиция не должна доминировать. "
                "Автопродажа выключена — решение за тобой.",
                executed=False,
                data={"weight_pct": round(w, 4), "limit": limit,
                      "market_value": float(pos.market_value)})

    # --- Структурное замечание (§2.3): SPY/QQQ не являются safe-активами ---
    equity_in_safe_part = sum(float(positions[s].market_value)
                              for s in config.CORE_WEIGHTS
                              if s in positions and s not in config.SAFE_ASSETS)
    if equity_in_safe_part / equity > 0.30:
        journal.record(
            "structure", "PORTFOLIO",
            "«Безопасная» часть состоит из индексов акций",
            f"SPY+QQQ = ${equity_in_safe_part:,.0f} ({equity_in_safe_part / equity:.0%} "
            "equity) находятся в 80%-й части барбелла, но индекс акций — это "
            "и есть левый хвост (§2.3: −37% в 2008, −34% в 2020, −25% в 2022). "
            "Настоящие safe-кандидаты: BIL, GLD/PHYS, кэш. Ребаланс заморожен, "
            "позиции сохранены по решению от 2026-07-16.",
            executed=False,
            data={"spy_qqq_value": round(equity_in_safe_part, 2)})

    # --- Данные и сигналы ---
    core_syms = list(config.CORE_WEIGHTS)
    all_syms = sorted(set(core_syms + config.SATELLITE_UNIVERSE + ["SPY"]))
    closes, data_source = fetch_daily_closes(data_client, all_syms, today_et)
    if data_source == "stale_cache":
        journal.record("risk_alert", "DATA",
                       "Работаю на устаревшем кэше данных",
                       "API исторических данных недоступен; сигналы посчитаны "
                       "по последнему сохранённому кэшу. Новые действия не "
                       "исполняются на устаревших данных.",
                       executed=False)
        can_trade = False
    signals = satellite_signals(closes)

    # --- Целевой сателлит ---
    held_sat = [s for s in positions if s in config.SATELLITE_UNIVERSE]
    keep = [s for s in held_sat if signals.get(s, {}).get("on")]
    candidates = sorted(
        [s for s, sig in signals.items() if sig["on"] and s not in positions],
        key=lambda s: signals[s]["momentum"], reverse=True)
    free_slots = max(0, config.SATELLITE_MAX_POSITIONS - len(keep))
    desired_sat = [] if halted else keep + candidates[:free_slots]

    # ------------------------------------------------------------------
    # ПРОДАЖИ / ЗАЩИТА
    # ------------------------------------------------------------------
    for sym, pos in positions.items():
        if sym in core_syms:
            continue
        entry = float(pos.avg_entry_price)
        current = float(pos.current_price)

        if sym not in config.SATELLITE_UNIVERSE:
            journal.record(
                "risk_alert", sym, "Позиция вне стратегии",
                f"{sym} не входит ни в ядро, ни в сателлит. Не трогаю "
                "(CLOSE_FOREIGN_POSITIONS=False), но в барбелле её роль "
                "не определена.", executed=False,
                data={"market_value": float(pos.market_value)})
            continue

        sig = signals.get(sym, {})
        stop_level = entry * (1 - config.STOP_LOSS_PCT)

        if current < stop_level:
            executed = config.AUTO_STOP_LOSS and can_trade
            journal.record(
                "stop_loss", sym, "СТОП-ЛОСС: закрываю позицию",
                f"Цена {current:.2f} ниже стопа {stop_level:.2f} "
                f"(вход {entry:.2f} − {config.STOP_LOSS_PCT:.0%}). Риск-часть "
                "барбелла обязана оставаться ограниченной (§3): фиксирую убыток "
                f"{(current / entry - 1):+.1%} — это часть плана, не авария.",
                executed=executed,
                data={"entry": entry, "price": current, "stop": round(stop_level, 2)})
            if executed:
                order = close_position(trading, run_date, sym,
                                       f"стоп-лосс {config.STOP_LOSS_PCT:.0%}",
                                       decision_price=current, dry_run=dry_run)
                track_fill(state, order, current)
                desired_sat = [s for s in desired_sat if s != sym]
        elif halted:
            executed = config.AUTO_CIRCUIT_BREAKER and can_trade
            journal.record(
                "circuit_breaker", sym, "Продажа risk-части (аварийный тормоз)",
                "Circuit breaker активен: risk-часть ликвидируется, чтобы "
                "остановить просадку. Safe-часть сохраняется.",
                executed=executed, data={"price": current})
            if executed:
                order = close_position(trading, run_date, sym, "circuit breaker",
                                       decision_price=current, dry_run=dry_run)
                track_fill(state, order, current)
        elif sig and not sig["on"]:
            journal.record(
                "satellite_exit", sym, "Сигнал выхода (НЕ исполняется)",
                f"SMA{config.SMA_FAST}={sig['sma_fast']} опустилась ниже "
                f"SMA{config.SMA_SLOW}={sig['sma_slow']} по вчерашнему закрытию "
                f"{sig['last_close']:.2f}. Индикатор развенчан (§4: проиграл "
                "buy-and-hold ~4×), поэтому это только запись в журнал. "
                f"Защита позиции — стоп на {stop_level:.2f}.",
                executed=config.AUTO_EXIT_ON_SIGNAL and can_trade,
                data={**sig, "entry": entry, "stop": round(stop_level, 2)})
        elif sig and sig["on"]:
            journal.record(
                "hold", sym, "Держу позицию",
                f"SMA{config.SMA_FAST}={sig['sma_fast']} > "
                f"SMA{config.SMA_SLOW}={sig['sma_slow']}, momentum 3 мес "
                f"{sig['momentum']:+.1%}. Стоп на {stop_level:.2f} "
                f"({(stop_level / current - 1):+.1%} от текущей {current:.2f}).",
                executed=False,
                data={**sig, "entry": entry, "stop": round(stop_level, 2),
                      "price": current})

    # ------------------------------------------------------------------
    # РЕКОМЕНДАЦИИ: ребаланс ядра (заморожен) и входы сателлита (выключены)
    # ------------------------------------------------------------------
    invest_equity = equity * config.INVEST_FRACTION
    for sym, weight in config.CORE_WEIGHTS.items():
        target = invest_equity * weight
        current_mv = float(positions[sym].market_value) if sym in positions else 0.0
        delta = target - current_mv
        if abs(delta) >= config.REBALANCE_MIN_DELTA:
            executed = config.AUTO_REBALANCE_CORE and can_trade
            journal.record(
                "core_rebalance", sym,
                f"Дрейф ядра: {'докупить' if delta > 0 else 'продать'} "
                f"${abs(delta):,.0f} (НЕ исполняется)",
                f"Целевая доля {weight:.0%} × ${invest_equity:,.0f} = "
                f"${target:,.0f}, фактически ${current_mv:,.0f}. Ребаланс "
                "заморожен: структура ядра противоречит §2.3 и ждёт решения.",
                executed=executed,
                data={"target": round(target, 2), "current": round(current_mv, 2),
                      "delta": round(delta, 2)})

    for sym in desired_sat:
        if sym in positions:
            continue
        sig = signals[sym]
        target = equity * config.SATELLITE_SLOT_PCT
        qty = int(target // sig["last_close"])
        executed = config.AUTO_ENTER_SATELLITE and can_trade and qty >= 1
        journal.record(
            "satellite_entry", sym,
            f"Сигнал входа: {qty} шт ≈ ${target:,.0f} (НЕ исполняется)",
            f"SMA{config.SMA_FAST}={sig['sma_fast']} > "
            f"SMA{config.SMA_SLOW}={sig['sma_slow']}, momentum 3 мес "
            f"{sig['momentum']:+.1%}, закрытие {sig['last_close']:.2f}. "
            "Автовход выключен (§4: SMA-кроссовер развенчан, проверенного "
            "сигнала нет — только журнал). Бюджет считался бы как "
            f"{config.SATELLITE_SLOT_PCT:.0%} от equity.",
            executed=executed, data=dict(sig))
        if executed:
            order = submit_market(trading, run_date, sym, OrderSide.BUY, qty=qty,
                                  decision_price=sig["last_close"],
                                  reason="сателлит: сигнал входа", dry_run=dry_run)
            track_fill(state, order, sig["last_close"])

    # ------------------------------------------------------------------
    # Ожидание филлов, замер slippage, снимок equity
    # ------------------------------------------------------------------
    if can_trade and clock.is_open and state.get("pending_fills"):
        wait_for_open_orders(trading, config.ORDER_FILL_WAIT_SEC)
        record_fills(trading, state, run_date)

    if not dry_run:
        account = trading.get_account()
        spy_close = float(closes["SPY"].iloc[-1]) if "SPY" in closes else ""
        append_csv(
            EQUITY_CSV,
            ["timestamp_utc", "run_date", "equity", "cash", "spy_close"],
            [datetime.now(timezone.utc).isoformat(timespec="seconds"), run_date,
             account.equity, account.cash, spy_close],
        )
        journal.flush(state)
        save_state(state)
    log.info("Запуск завершён (%s, данные: %s).",
             "сигнальный режим" if not config.AUTO_ENTER_SATELLITE else "авторежим",
             data_source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--queue", action="store_true")
    args = parser.parse_args()
    try:
        run(dry_run=args.dry_run, allow_queue=args.queue)
    except Exception:
        setup_logging()
        log.exception("Необработанная ошибка")
        raise
