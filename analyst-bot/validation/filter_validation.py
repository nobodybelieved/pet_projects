# -*- coding: utf-8 -*-
"""
FR-14. Filter Validation — проверка Stage 1 ЦЕЛИКОМ (не отдельных правил).

Вопрос: отличается ли топ-дециль по quiet_score от случайной подвыборки
того же размера?

Протокол:
1. На дату t (point-in-time: бары date <= t) посчитать quiet_score, взять
   топ-дециль.
2. 1000 случайных подвыборок того же размера из той же вселенной
   (фиксированный seed -> воспроизводимость).
3. Forward 12m: реализованная ann_vol, max_dd, суммарная доходность
   equal-weight портфеля.
4. Вопрос A (вола): топ-дециль ниже 5-го перцентиля случайных -> вола
   персистентна. Вопрос B (доходность): реальный риск фильтра — отобрать
   тишину ценой доходности.

Ловушка: forward-окна соседних t перекрываются на 11/12 — эффективное n
считается по неперекрывающимся окнам и пишется в выход честно.
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from store import facts
from features import price as fprice
from scoring.quiet_score import compute_quiet_score


def _portfolio_stats(fwd_simple: pd.DataFrame, members: list) -> tuple:
    """(ann_vol, max_dd, total_return) equal-weight портфеля на forward-окне."""
    sub = fwd_simple[members].mean(axis=1, skipna=True)
    if sub.dropna().empty:
        return np.nan, np.nan, np.nan
    curve = (1.0 + sub.fillna(0)).cumprod()
    vol = float(sub.std(ddof=1) * np.sqrt(config.TRADING_DAYS_PER_YEAR))
    dd = float((curve / curve.cummax() - 1.0).min())
    ret = float(curve.iloc[-1] - 1.0)
    return vol, dd, ret


def _hist(values: np.ndarray) -> dict:
    counts, edges = np.histogram(values[np.isfinite(values)], bins=40)
    return {"counts": counts.tolist(),
            "edges": [round(float(e), 6) for e in edges]}


def run_validation(conn, t_date: str) -> dict:
    """Один прогон валидации на дату t. Требует в БД bars до t + 12m forward."""
    universe = pd.read_sql_query(
        "SELECT DISTINCT symbol FROM bars", conn)["symbol"].tolist()
    bars = facts.get_bars(conn, universe, as_of=t_date)
    if bars.empty:
        raise RuntimeError(f"Нет баров на {t_date}")

    anchor_ret = None
    if config.DOWNSIDE_ANCHOR in bars.index.get_level_values("symbol"):
        anchor_ret = fprice.log_returns(
            bars.xs(config.DOWNSIDE_ANCHOR, level="symbol")["close"])
    port_ret = fprice.portfolio_returns(bars, config.PORTFOLIO_WEIGHTS)

    stage1 = fprice.compute_stage1(bars, anchor_ret, port_ret)
    sectors = pd.Series(facts.get_sectors(conn))
    scored = compute_quiet_score(stage1, sectors)
    eligible = scored["quiet_score"].dropna()
    n_eligible = len(eligible)
    top_n = max(1, int(round(n_eligible * config.FV_TOP_DECILE)))
    if n_eligible < 20:
        raise RuntimeError(
            f"Слишком мало тикеров со score ({n_eligible}) для валидации")
    top = eligible.nlargest(top_n).index.tolist()

    # Forward-окно: бары строго ПОСЛЕ t, первые FV_FORWARD_DAYS торговых дней
    fwd_bars = facts.get_bars(conn, eligible.index.tolist(), start=t_date)
    fwd_close = fwd_bars["close"].unstack(level="symbol")
    fwd_close = fwd_close[fwd_close.index > pd.Timestamp(t_date)]
    fwd_close = fwd_close.iloc[:config.FV_FORWARD_DAYS]
    fwd_days = len(fwd_close)
    fwd_simple = fwd_close.pct_change()

    top_vol, top_dd, top_ret = _portfolio_stats(fwd_simple, top)

    rng = np.random.default_rng(config.FV_RANDOM_SEED)
    pool = np.array(eligible.index)
    rand = np.empty((config.FV_N_RANDOM, 3))
    for i in range(config.FV_N_RANDOM):
        members = rng.choice(pool, size=top_n, replace=False).tolist()
        rand[i] = _portfolio_stats(fwd_simple, members)

    def pctl(value, col):
        arr = rand[:, col]
        arr = arr[np.isfinite(arr)]
        if not np.isfinite(value) or len(arr) == 0:
            return None
        return float((arr < value).mean() * 100.0)

    p_vol, p_dd, p_ret = pctl(top_vol, 0), pctl(top_dd, 1), pctl(top_ret, 2)

    # Вердикты по порогам, объявленным в config ДО запуска
    vol_test = "undetermined"
    if p_vol is not None:
        vol_test = "pass" if p_vol <= config.FV_PASS_PERCENTILE else "fail"
    return_test = "undetermined"
    if p_ret is not None:
        if p_ret < config.FV_RETURN_FAIL_PCTL:
            return_test = "fail"
        elif p_ret >= config.FV_RETURN_PASS_PCTL:
            return_test = "pass"

    q = pd.Timestamp(t_date).quarter
    result = {
        "as_of": f"{pd.Timestamp(t_date).year}-Q{q}",
        "t_date": str(t_date),
        "n_eligible": n_eligible,
        "top_n": top_n,
        "top_decile_symbols": sorted(top),
        "forward_days_actual": fwd_days,
        "effective_n_note": ("окна forward 12m для соседних t перекрываются "
                             "на 11/12; одна дата = одно наблюдение"),
        "n_dates": 1,
        "top_decile": {"ann_vol": _r(top_vol), "max_dd": _r(top_dd),
                       "total_return": _r(top_ret)},
        "percentile_vs_random": {"ann_vol": _r(p_vol), "max_dd": _r(p_dd),
                                 "total_return": _r(p_ret)},
        "verdicts": {"vol_test": vol_test, "return_test": return_test},
        "histograms": {"ann_vol": _hist(rand[:, 0]),
                       "max_dd": _hist(rand[:, 1]),
                       "total_return": _hist(rand[:, 2])},
        "config": {"n_random": config.FV_N_RANDOM,
                   "forward_days": config.FV_FORWARD_DAYS,
                   "seed": config.FV_RANDOM_SEED,
                   "pass_pctl_vol": config.FV_PASS_PERCENTILE,
                   "fail_pctl_return": config.FV_RETURN_FAIL_PCTL,
                   "pass_pctl_return": config.FV_RETURN_PASS_PCTL},
    }
    return result


def _r(v, nd=config.REPORT_FLOAT_DECIMALS):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return None
    return round(float(v), nd)


def save_result(result: dict) -> Path:
    config.VALIDATION_DIR.mkdir(parents=True, exist_ok=True)
    out = config.VALIDATION_DIR / f"filter_validation_{result['as_of']}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True,
                              indent=2),
                   encoding="utf-8")
    return out


def latest_result() -> dict | None:
    """Роллинг-результат приоритетнее одиночного: он несёт распределение
    по многим t, а одиночный — одну дату (spec: сообщать распределение)."""
    rolling = sorted(config.VALIDATION_DIR.glob("filter_validation_rolling_*.json"))
    if rolling:
        return json.loads(rolling[-1].read_text(encoding="utf-8"))
    files = sorted(config.VALIDATION_DIR.glob("filter_validation_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


# ----------------------------------------------------------------------------
# Роллинг по многим t (spec FR-14: сообщать распределение, не одно значение)
# ----------------------------------------------------------------------------

def generate_rolling_dates(conn, step_months: int = 3) -> list:
    """Даты t между «есть 3y истории» и «есть 12m forward», с шагом.
    Окна forward соседних t перекрываются — эффективное n считаем отдельно."""
    row = conn.execute("SELECT MIN(date), MAX(date) FROM bars").fetchone()
    if not row or not row[0]:
        return []
    first = pd.Timestamp(row[0][:10])
    last = pd.Timestamp(row[1][:10])
    # нужно 3 года истории до t (downside_corr 756d) и 12m forward после t
    t_start = first + pd.DateOffset(days=config.DOWNSIDE_CORR_WINDOW * 1.45)
    t_end = last - pd.DateOffset(days=int(config.FV_FORWARD_DAYS * 1.45))
    dates, t = [], t_start
    while t <= t_end:
        dates.append(t.date().isoformat())
        t = t + pd.DateOffset(months=step_months)
    return dates


def run_rolling(conn, dates: list) -> dict:
    """Прогоняет run_validation на каждой t, агрегирует в распределение."""
    per_date = []
    base = None
    for t in dates:
        try:
            res = run_validation(conn, t)
        except Exception as e:  # noqa: BLE001 — дата без данных пропускается
            per_date.append({"t_date": t, "error": str(e)})
            continue
        base = res  # последняя успешная — как база для гистограмм в UI
        per_date.append({
            "t_date": t, "as_of": res["as_of"],
            "n_eligible": res["n_eligible"], "top_n": res["top_n"],
            "vol_pctl": res["percentile_vs_random"]["ann_vol"],
            "return_pctl": res["percentile_vs_random"]["total_return"],
            "maxdd_pctl": res["percentile_vs_random"]["max_dd"],
            "vol_test": res["verdicts"]["vol_test"],
            "return_test": res["verdicts"]["return_test"],
        })
    ok = [d for d in per_date if "error" not in d]
    if not ok:
        raise RuntimeError("Ни одна дата роллинга не отработала")

    vol_p = [d["vol_pctl"] for d in ok if d["vol_pctl"] is not None]
    ret_p = [d["return_pctl"] for d in ok if d["return_pctl"] is not None]
    med_vol = float(np.median(vol_p)) if vol_p else None
    med_ret = float(np.median(ret_p)) if ret_p else None

    # Агрегатный вердикт — по МЕДИАНЕ перцентиля across t, не по одной дате
    vol_test = "undetermined"
    if med_vol is not None:
        vol_test = "pass" if med_vol <= config.FV_PASS_PERCENTILE else "fail"
    return_test = "undetermined"
    if med_ret is not None:
        if med_ret < config.FV_RETURN_FAIL_PCTL:
            return_test = "fail"
        elif med_ret >= config.FV_RETURN_PASS_PCTL:
            return_test = "pass"

    # Эффективное n: forward-окна перекрываются, независимых ≈ размах / 12m
    span_days = ((pd.Timestamp(ok[-1]["t_date"]) - pd.Timestamp(ok[0]["t_date"]))
                 .days) if len(ok) > 1 else 0
    effective_n = round(span_days / 365.0, 2) if span_days else 1

    result = dict(base)  # база: гистограммы/top_decile последней даты для UI
    q = pd.Timestamp(ok[-1]["t_date"]).quarter
    result.update({
        "as_of": f"rolling_{pd.Timestamp(ok[-1]['t_date']).year}-Q{q}",
        "rolling": True,
        "n_dates": len(ok),
        "effective_n": effective_n,
        "effective_n_note": (f"{len(ok)} дат с шагом квартал; forward-окна 12m "
                             f"перекрываются на 11/12 -> независимых наблюдений "
                             f"≈ {effective_n} (размах / 12m), НЕ {len(ok)}"),
        "median_vol_pctl": _r(med_vol),
        "median_return_pctl": _r(med_ret),
        "frac_vol_pass": _r(np.mean([d["vol_test"] == "pass" for d in ok])),
        "frac_return_pass": _r(np.mean([d["return_test"] == "pass" for d in ok])),
        "verdicts": {"vol_test": vol_test, "return_test": return_test},
        "per_date": per_date,
    })
    return result


def save_rolling(result: dict) -> Path:
    config.VALIDATION_DIR.mkdir(parents=True, exist_ok=True)
    out = config.VALIDATION_DIR / f"filter_validation_rolling_{result['as_of'].replace('rolling_','')}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True,
                              indent=2), encoding="utf-8")
    return out
