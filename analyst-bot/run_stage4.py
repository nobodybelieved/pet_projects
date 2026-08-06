# -*- coding: utf-8 -*-
"""
Точка входа Stage 4 — бэктест стратегии на отобранных именах.

    python run_stage4.py --prediction-file pred.md [--as-of YYYY-MM-DD] [--top-n N]

Запускается «при изменении вселенной или стратегии» (не ежедневно).

Обязательные требования спеки, механизированные здесь:
- Клетка предсказания заполнена ДО запуска: --prediction-file непустой и с
  mtime раньше начала расчёта (иначе отказ — как в Rule Admission Gate).
- Прогон на ДВУХ вселенных: до и после Stage 3 (ручных исключений). Разница =
  измеренный вклад руки.
- Поправка на множественную проверку: k тикеров × m стратегий, сравнение
  max|t| с медианой max|t| при шуме для k*m.
- Вердикт pass / fail / undetermined с явным указанием сравнения с шумом.

Результат: data/validation/stage4_YYYY-MM-DD.json. Дневной прогон подхватит
его и заполнит поля stage4 в отчёте.
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config
from store import facts
from report import publish
from strategy import backtest as bt
from validation.rule_gate import (noise_median_max_abs_t,
                                  noise_percentile_max_abs_t)


def _check_prediction(pred_path: Path, calc_start: float) -> str:
    """Клетка предсказания: непустая и записана ДО начала расчёта."""
    if not pred_path.exists() or pred_path.stat().st_size == 0:
        raise SystemExit(f"ОТКАЗ: файл предсказания пуст/отсутствует: {pred_path}")
    if pred_path.stat().st_mtime >= calc_start:
        raise SystemExit(
            "ОТКАЗ: предсказание записано ПОСЛЕ старта расчёта "
            "(mtime предсказания >= начало прогона). Клетку нельзя "
            "заполнять задним числом (протокол Дня 23).")
    return pred_path.read_text(encoding="utf-8").strip()


def _r(v, nd=config.REPORT_FLOAT_DECIMALS):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return None
    return round(float(v), nd)


def _run_universe(closes: pd.DataFrame, symbols: list, label: str) -> dict:
    """Бэктест всех стратегий по всем тикерам вселенной + портфель.
    Возвращает per-ticker, портфель и агрегаты для поправки k*m."""
    per_ticker = {}
    all_abs_t = []          # для множественно-проверочного диагностика (двусторонний)
    all_pos_t = []          # t только там, где edge > 0 — на этом строится pass
    strategies = config.STAGE4_STRATEGIES
    for sym in symbols:
        c = closes[sym].dropna().tail(config.STAGE4_BACKTEST_DAYS) \
            if sym in closes.columns else pd.Series(dtype=float)
        if len(c) < 120:
            continue
        r = c.pct_change()
        per_ticker[sym] = {}
        for strat in strategies:
            pos = bt.position_for(c, strat)
            res = bt.backtest(r, pos)
            per_ticker[sym][bt.strat_label(strat)] = res
            t = res.get("t_stat")
            if t is not None:
                all_abs_t.append(abs(t))
                if res.get("signal_edge") is not None and res["signal_edge"] > 0:
                    all_pos_t.append(t)

    k = len(per_ticker)
    m = len(strategies)
    km = max(k * m, 1)
    noise_med = noise_median_max_abs_t(km)
    noise_95 = noise_percentile_max_abs_t(km, config.STAGE4_PASS_NOISE_PCTL)
    observed_max_t = max(all_abs_t) if all_abs_t else None   # двусторонний диагностик
    observed_max_pos_t = max(all_pos_t) if all_pos_t else None  # решает pass

    # pass требует ПОЛОЖИТЕЛЬНЫЙ edge выше 95-го перцентиля шума: стратегия,
    # которая значимо ПРОИГРЫВАЕТ (как BIL/macd, |t| велик но edge<0), — не pass.
    # fail: даже лучший положительный edge ниже медианы шума. Иначе undetermined.
    verdict = "undetermined"
    if observed_max_pos_t is None or observed_max_pos_t <= noise_med:
        verdict = "fail"
    elif observed_max_pos_t >= noise_95:
        verdict = "pass"

    # Портфель equal-weight по всем стратегиям — decision-релевантная единица.
    # Здесь k=1 портфель × m стратегий, поэтому своя поправка на m.
    port = {}
    sub = closes[[s for s in symbols if s in closes.columns]]
    port_abs_t = []
    for strat in strategies:
        res = bt.portfolio_backtest(sub, strat)
        port[bt.strat_label(strat)] = res
        if res.get("t_stat") is not None:
            port_abs_t.append(abs(res["t_stat"]))
    port_noise_med = noise_median_max_abs_t(m)
    port_max_t = max(port_abs_t) if port_abs_t else None
    port_verdict = "undetermined"
    if port_max_t is not None:
        port_verdict = "fail" if port_max_t <= port_noise_med else \
            ("pass" if port_max_t >= noise_percentile_max_abs_t(
                m, config.STAGE4_PASS_NOISE_PCTL) else "undetermined")

    return {
        "label": label,
        "k_tickers": k, "m_strategies": m, "k_times_m": km,
        "observed_max_abs_t": _r(observed_max_t),
        "observed_max_pos_edge_t": _r(observed_max_pos_t),
        "noise_median_max_abs_t": _r(noise_med),
        "noise_p95_max_abs_t": _r(noise_95),
        "verdict": verdict,
        "portfolio_verdict": port_verdict,
        "portfolio_max_abs_t": _r(port_max_t),
        "portfolio_noise_median": _r(port_noise_med),
        "t_stat_caveat": ("t-stat считается по n_in дням как по независимым "
                          "(шаг 4 спеки: n в наблюдениях, не в строках); при "
                          "кластеризации волы эффективное n меньше, t завышен. "
                          "Одиночный высокий max|t| среди k×m — кандидат в "
                          "артефакт множественной проверки, портфель честнее."),
        "portfolio": {name: {kk: _r(vv) if isinstance(vv, float) else vv
                             for kk, vv in res.items()}
                      for name, res in port.items()},
        "per_ticker": {sym: {name: {kk: _r(vv) if isinstance(vv, float) else vv
                                    for kk, vv in res.items()}
                             for name, res in strat_res.items()}
                       for sym, strat_res in per_ticker.items()},
    }


def run(as_of: str, prediction_text: str, top_n: int | None) -> dict:
    conn = facts.get_conn()
    rep = publish.latest_report()
    if rep is None:
        raise SystemExit("Нет отчёта — сначала run_daily.py")

    scored = [(t["ticker"], t["stage1"]["quiet_rank"], t["stage3"]["excluded"])
              for t in rep["tickers"]
              if t["stage1"]["quiet_rank"] is not None]
    scored.sort(key=lambda x: x[1])
    if top_n:
        scored = scored[:top_n]

    universe_before = [s for s, _, _ in scored]           # до Stage 3
    universe_after = [s for s, _, excl in scored if not excl]  # после Stage 3

    bars = facts.get_bars(conn, universe_before, as_of=as_of)
    conn.close()
    if bars.empty:
        raise SystemExit("Нет баров для бэктеста")
    closes = bars["close"].unstack(level="symbol")

    res_before = _run_universe(closes, universe_before, "before_stage3")
    res_after = _run_universe(closes, universe_after, "after_stage3")

    n_excluded = len(universe_before) - len(universe_after)
    return {
        "as_of": str(as_of),
        "generated_at": f"{as_of}T00:00:00Z",
        "prediction": prediction_text,
        "top_n": top_n,
        "cost_bps": config.STAGE4_COST_BPS,
        "backtest_days": config.STAGE4_BACKTEST_DAYS,
        "strategies": [bt.strat_label(s) for s in config.STAGE4_STRATEGIES],
        "hand_contribution": {
            "n_excluded_by_stage3": n_excluded,
            "note": ("вклад руки = разница before/after по вердикту и "
                     "портфельным мультипликаторам; при 0 исключений вселенные "
                     "совпадают"),
        },
        "before_stage3": res_before,
        "after_stage3": res_after,
    }


def save(result: dict) -> Path:
    config.VALIDATION_DIR.mkdir(parents=True, exist_ok=True)
    out = config.VALIDATION_DIR / f"stage4_{result['as_of']}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True,
                              indent=2), encoding="utf-8")
    return out


def latest_result() -> dict | None:
    files = sorted(config.VALIDATION_DIR.glob("stage4_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def main():
    from datetime import date, timedelta
    p = argparse.ArgumentParser()
    p.add_argument("--prediction-file", required=True,
                   help="непустой файл с числовым предсказанием ДО запуска")
    p.add_argument("--as-of", default=None)
    p.add_argument("--top-n", type=int, default=None,
                   help="бэктест на топ-N по quiet_score (по умолчанию все)")
    a = p.parse_args()

    calc_start = time.time()
    pred = _check_prediction(Path(a.prediction_file), calc_start)

    if a.as_of:
        as_of = a.as_of
    else:
        d = date.today() - timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        as_of = d.isoformat()

    result = run(as_of, pred, a.top_n)
    path = save(result)
    b, af = result["before_stage3"], result["after_stage3"]
    print(f"Stage 4 {as_of} -> {path}")
    for u in (b, af):
        print(f"  {u['label']}: kxm={u['k_times_m']}, "
              f"max_pos_edge_t={u['observed_max_pos_edge_t']} "
              f"(pass-барьер 95pct={u['noise_p95_max_abs_t']}) -> {u['verdict'].upper()}; "
              f"портфель max|t|={u['portfolio_max_abs_t']} -> {u['portfolio_verdict'].upper()}")
    print(f"  исключено рукой (Stage 3): {result['hand_contribution']['n_excluded_by_stage3']}")


if __name__ == "__main__":
    main()
