# -*- coding: utf-8 -*-
"""
Докачка исторических цен за произвольный период (например 2008-2010).

Зачем отдельно от run_daily: обычный прогон качает окно
BARS_HISTORY_CALENDAR_DAYS назад от as_of (сейчас ~6.5 лет, с 2019-12).
Чтобы получить более старую историю, нужен явный интервал.

Запуск:
    python backfill.py --start 2008-01-01 --end 2010-12-31 [--scope basket|full]

Данные пишутся в ту же таблицу bars (INSERT OR IGNORE — append-only, уже
имеющиеся дни не перезаписываются). Перед закачкой сообщает, что уже есть.

ВАЖНО про Alpaca: бесплатный тариф отдаёт историю примерно с 2016 года.
Более ранние периоды вернут пусто — это ограничение источника, не баг.
"""
import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config
from adapters import prices_alpaca
from store import facts
from run_daily import basket_symbols

log = logging.getLogger("backfill")


def coverage_report(conn, symbols, start, end) -> dict:
    """Что уже есть в базе за интервал: сколько символов и дней."""
    ph = ",".join("?" * len(symbols))
    row = conn.execute(
        f"""SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(date), MAX(date)
            FROM bars WHERE symbol IN ({ph}) AND date >= ? AND date <= ?""",
        list(symbols) + [str(start), str(end)]).fetchone()
    return {"rows": row[0], "symbols": row[1],
            "first": row[2][:10] if row[2] else None,
            "last": row[3][:10] if row[3] else None}


def run_backfill(start: str, end: str, scope: str = "basket") -> dict:
    conn = facts.get_conn()
    if scope == "basket":
        symbols = sorted(basket_symbols() | set(config.FORCE_INCLUDE)
                         | {config.DOWNSIDE_ANCHOR})
        if not symbols:
            conn.close()
            raise SystemExit("Корзина пуста — сначала сделай прогон run_daily.py")
    else:
        symbols = sorted({r[0] for r in
                          conn.execute("SELECT DISTINCT symbol FROM bars")})
    log.info("Докачка истории %s..%s, scope=%s, символов: %d",
             start, end, scope, len(symbols))

    have = coverage_report(conn, symbols, start, end)
    log.info("Уже в базе за этот период: %d строк по %d символам (%s..%s)",
             have["rows"], have["symbols"], have["first"], have["last"])

    bars, missing = prices_alpaca.fetch_daily_bars(symbols, as_of=end,
                                                   start=start)
    if bars.empty:
        conn.close()
        log.warning("Источник не вернул данных за %s..%s "
                    "(бесплатный тариф Alpaca обычно не отдаёт до ~2016)",
                    start, end)
        return {"added_rows": 0, "had": have, "missing": len(missing),
                "note": "источник не отдал данные за этот период"}

    # Оставляем только запрошенный интервал (fetch мог принести и позже start)
    idx_dates = bars.index.get_level_values("date")
    bars = bars[(idx_dates >= pd.Timestamp(start))
                & (idx_dates <= pd.Timestamp(end))]
    added = facts.insert_bars(conn, bars)      # INSERT OR IGNORE: дубли не тронет
    after = coverage_report(conn, symbols, start, end)
    conn.close()
    log.info("Записано строк: %d (в базе за период стало %d по %d символам)",
             added, after["rows"], after["symbols"])
    return {"added_rows": added, "had": have, "after": after,
            "missing": len(missing)}


def main():
    p = argparse.ArgumentParser(description="Докачка исторических цен")
    p.add_argument("--start", required=True, help="YYYY-MM-DD")
    p.add_argument("--end", required=True, help="YYYY-MM-DD")
    p.add_argument("--scope", choices=["basket", "full"], default="basket")
    a = p.parse_args()
    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    res = run_backfill(a.start, a.end, a.scope)
    print(f"Готово: добавлено строк {res['added_rows']}, "
          f"было {res['had']['rows']}")


if __name__ == "__main__":
    main()
