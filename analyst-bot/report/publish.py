# -*- coding: utf-8 -*-
"""
FR-15. Публикация analysis_YYYY-MM-DD.json по контракту v0.2.

Идемпотентность (NFR-2): повторный запуск на ту же дату даёт побитово
одинаковый файл. Поэтому:
- generated_at детерминирован: as_of + "T00:00:00Z" (wall-clock убил бы
  воспроизводимость — инвариант 1 архитектуры);
- float округляются до REPORT_FLOAT_DECIMALS;
- ключи сортируются, тикеры сортируются по символу.
"""
import csv
import json
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config


def _clean(o):
    """Рекурсивно: numpy -> python, NaN/inf -> None, float -> round."""
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        o = float(o)
    if isinstance(o, float):
        if not math.isfinite(o):
            return None
        return round(o, config.REPORT_FLOAT_DECIMALS)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    return o


def build_report(as_of, universe_info, funnel, tickers, diagnostics,
                 validation_summary, adapters, survivorship_contaminated,
                 stage4_summary=None):
    return _clean({
        "schema_version": "0.2",
        # Детерминированно, НЕ wall-clock — см. докстринг модуля
        "generated_at": f"{as_of}T00:00:00Z",
        "data_as_of": str(as_of),
        "survivorship_contaminated": survivorship_contaminated,
        "universe": universe_info,
        "funnel": funnel,
        "adapters": adapters,
        "filter_validation": validation_summary,
        "stage4": stage4_summary,
        "diagnostics": diagnostics,
        "tickers": sorted(tickers, key=lambda t: t["ticker"]),
    })


def write_report(report: dict, as_of) -> Path:
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.REPORTS_DIR / f"analysis_{as_of}.json"
    body = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    path.write_text(body, encoding="utf-8", newline="\n")
    return path


def write_quarantine_csv(quarantine_df, as_of) -> Path:
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = config.REPORTS_DIR / f"quarantine_{as_of}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["symbol", "stage", "reason_code", "detail"])
        for _, r in quarantine_df.iterrows():
            w.writerow([r["symbol"], r["stage"], r["reason_code"], r["detail"]])
    return path


def latest_report() -> dict | None:
    files = sorted(config.REPORTS_DIR.glob("analysis_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def report_path_dates() -> list:
    return [f.stem.replace("analysis_", "")
            for f in sorted(config.REPORTS_DIR.glob("analysis_*.json"))]
