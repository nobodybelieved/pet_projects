# -*- coding: utf-8 -*-
"""
Точка входа Filter Validation (квартально).

    python run_validation.py --t-date YYYY-MM-DD
    python run_validation.py            # t = последний бар минус 12 месяцев

Требует, чтобы в БД уже были бары: и история до t (для quiet_score),
и 12 месяцев ПОСЛЕ t (forward-окно). Результат кладётся в
data/validation/filter_validation_YYYY-QN.json; следующий дневной прогон
подхватит вердикт и, при vol_test=pass, повысит Stage 1 до selective.
"""
import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config
from store import facts
from validation import filter_validation as fv


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--t-date", default=None)
    p.add_argument("--rolling", action="store_true",
                   help="прогон по многим t (квартальный шаг), распределение "
                        "вердиктов + эффективное n")
    p.add_argument("--step-months", type=int, default=3)
    a = p.parse_args()
    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    conn = facts.get_conn()

    if a.rolling:
        dates = fv.generate_rolling_dates(conn, a.step_months)
        if not dates:
            raise SystemExit("Недостаточно истории для роллинга")
        print(f"Роллинг по {len(dates)} датам: {dates[0]} .. {dates[-1]}")
        result = fv.run_rolling(conn, dates)
        path = fv.save_rolling(result)
        conn.close()
        print(f"Роллинг {result['as_of']}: vol_test={result['verdicts']['vol_test']}, "
              f"return_test={result['verdicts']['return_test']}")
        print(f"  дат отработало: {result['n_dates']}, эффективное n ≈ "
              f"{result['effective_n']}")
        print(f"  медиана перцентиля: вола={result['median_vol_pctl']}, "
              f"доходность={result['median_return_pctl']}")
        print(f"  доля дат с pass: вола={result['frac_vol_pass']}, "
              f"доходность={result['frac_return_pass']}")
        print(f"  -> {path}")
        return

    if a.t_date:
        t = a.t_date
    else:
        row = conn.execute("SELECT MAX(date) FROM bars").fetchone()
        if not row or not row[0]:
            raise SystemExit("В БД нет баров — сначала run_daily.py")
        t = (pd.Timestamp(row[0][:10])
             - pd.Timedelta(days=365)).date().isoformat()
        print(f"t не задан, беру последний бар минус 12м: {t}")

    result = fv.run_validation(conn, t)
    path = fv.save_result(result)
    conn.close()
    print(f"Filter Validation {result['as_of']}: "
          f"vol_test={result['verdicts']['vol_test']}, "
          f"return_test={result['verdicts']['return_test']} -> {path}")
    print(f"Перцентили топ-дециля среди {result['config']['n_random']} "
          f"случайных: {result['percentile_vs_random']}")


if __name__ == "__main__":
    main()
