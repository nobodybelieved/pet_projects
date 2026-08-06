# -*- coding: utf-8 -*-
"""
FR-3. Адаптер дневных баров Alpaca.

- Батчевая загрузка, adjustment='all' (сплиты + дивиденды).
- Возврат: DataFrame MultiIndex(symbol, date), колонки open/high/low/close/volume.
- Частичные ответы: отсутствующий символ попадает в список missing
  (карантин с кодом NO_BARS у вызывающего), НЕ исключение на весь батч.
- NFR-8: этот модуль не импортирует alpaca.trading.
"""
import logging
import os
import sys
import time
from datetime import timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

log = logging.getLogger("prices")

_client = None


def _get_client():
    global _client
    if _client is None:
        from dotenv import load_dotenv
        from alpaca.data.historical import StockHistoricalDataClient
        load_dotenv(config.ALPACA_ENV_FILE)
        _client = StockHistoricalDataClient(
            os.getenv("ALPACA_API_KEY"), os.getenv("ALPACA_SECRET_KEY"))
    return _client


def fetch_daily_bars(symbols, as_of, start=None) -> tuple[pd.DataFrame, list]:
    """Дневные бары date <= as_of.

    По умолчанию окно = config.BARS_HISTORY_CALENDAR_DAYS назад от as_of.
    `start` (YYYY-MM-DD) переопределяет начало — для докачки старой истории
    (например 2008-2010), где нужен произвольный интервал.

    -> (df, missing): df MultiIndex(symbol, date); missing — символы,
    по которым Alpaca не вернул ни одного бара.
    """
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.common.exceptions import APIError

    client = _get_client()
    as_of_ts = pd.Timestamp(as_of)
    start = (pd.Timestamp(start) if start is not None
             else as_of_ts - timedelta(days=config.BARS_HISTORY_CALENDAR_DAYS))
    # end на конец дня as_of по ET; на бесплатном тарифе SIP-хвост может быть
    # закрыт — тогда fallback на IEX (паттерн из bot/bot.py).
    end = as_of_ts + timedelta(days=1)

    frames = []
    missing = []
    symbols = list(dict.fromkeys(symbols))          # дедуп, порядок стабилен
    n_batches = (len(symbols) + config.BARS_BATCH_SIZE - 1) // config.BARS_BATCH_SIZE
    for i in range(0, len(symbols), config.BARS_BATCH_SIZE):
        chunk = symbols[i:i + config.BARS_BATCH_SIZE]
        req = dict(symbol_or_symbols=chunk, timeframe=TimeFrame.Day,
                   start=start.to_pydatetime(), end=end.to_pydatetime(),
                   adjustment=Adjustment.ALL)
        # Повтор батча на сетевых обрывах (флаки-соединение): обрыв — это не
        # «нет данных», а «связь упала»; сдаёмся только после N попыток.
        bars = None
        for attempt in range(1, config.BARS_BATCH_RETRIES + 1):
            try:
                try:
                    bars = client.get_stock_bars(StockBarsRequest(**req))
                except APIError as e:
                    log.warning("SIP недоступен (%s) — пробую IEX", e)
                    bars = client.get_stock_bars(
                        StockBarsRequest(**req, feed=DataFeed.IEX))
                break
            except Exception as e:  # noqa: BLE001 — сетевой сбой, повторяем
                if attempt < config.BARS_BATCH_RETRIES:
                    wait = min(2 ** attempt, 30)
                    log.warning("Батч %d/%d попытка %d/%d не удалась (%s), "
                                "жду %ds", i // config.BARS_BATCH_SIZE + 1,
                                n_batches, attempt, config.BARS_BATCH_RETRIES,
                                e, wait)
                    time.sleep(wait)
                else:
                    log.error("Батч %d..%d не загрузился после %d попыток: %s",
                              i, i + len(chunk), config.BARS_BATCH_RETRIES, e)
        if bars is None:
            missing.extend(chunk)
            continue
        df = bars.df
        if df is None or df.empty:
            missing.extend(chunk)
            continue
        got = set(df.index.get_level_values("symbol"))
        missing.extend([s for s in chunk if s not in got])
        frames.append(df[["open", "high", "low", "close", "volume"]])
        log.info("Бары: %d/%d символов в батче %d/%d", len(got), len(chunk),
                 i // config.BARS_BATCH_SIZE + 1, n_batches)

    if not frames:
        return pd.DataFrame(), missing

    out = pd.concat(frames)
    # Таймстемпы -> календарная дата ET; бар за сам as_of оставляем (полный
    # день, прогон идёт после закрытия), всё позже as_of — отрезаем.
    ts = out.index.get_level_values("timestamp")
    dates = ts.tz_convert("America/New_York").normalize().tz_localize(None)
    out.index = pd.MultiIndex.from_arrays(
        [out.index.get_level_values("symbol"), dates],
        names=["symbol", "date"])
    out = out[out.index.get_level_values("date") <= as_of_ts]
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out, missing
