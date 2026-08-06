# -*- coding: utf-8 -*-
"""
Stage 4. Бэктест торгового правила на отобранных именах.

Критично (analysis_stages_spec, Stage 4): это НЕ бэктест фильтра (тот живёт
в Filter Validation). Здесь проверяется, зарабатывает ли SMA/MACD на субсете.

Три обязательных требования спеки, зашитые в код:
1. Сравнивается per-day edge (signal_edge с t-статистикой), НЕ мультипликаторы:
   при share_in_market 7-17% strat_mult ниже bh_mult почти механически —
   это разные экспозиции, а не разные решения.
2. Поправка на множественную проверку: k тикеров × m наборов параметров,
   порог |t|>2 недействителен; сравниваем max|t| с медианой max|t| при шуме
   для k*m (validation.rule_gate.noise_median_max_abs_t).
3. Издержки и std_ratio вместе — два разных штрафа, оба в отчёте.

Никаких ордеров (NFR-8): чистый расчёт на барах. Сигнал сдвинут shift(1) —
решение по вчерашнему закрытию, никакого lookahead.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config


# ----------------------------------------------------------------------------
# Сигналы (0/1 позиция, уже сдвинутая на 1 день — торгуем по вчерашнему бару)
# ----------------------------------------------------------------------------

def sma_position(close: pd.Series, fast: int, slow: int) -> pd.Series:
    sf = close.rolling(fast).mean()
    ss = close.rolling(slow).mean()
    return (sf > ss).astype(float).shift(1).fillna(0.0)


def macd_position(close: pd.Series, fast: int, slow: int,
                  signal: int) -> pd.Series:
    ema_f = close.ewm(span=fast, adjust=False).mean()
    ema_s = close.ewm(span=slow, adjust=False).mean()
    macd = ema_f - ema_s
    sig = macd.ewm(span=signal, adjust=False).mean()
    return (macd > sig).astype(float).shift(1).fillna(0.0)


def position_for(close: pd.Series, strat: dict) -> pd.Series:
    if strat["kind"] == "sma":
        return sma_position(close, strat["fast"], strat["slow"])
    if strat["kind"] == "macd":
        return macd_position(close, strat["fast"], strat["slow"],
                             strat["signal"])
    raise ValueError(f"Неизвестная стратегия: {strat['kind']}")


def strat_label(strat: dict) -> str:
    if strat["kind"] == "sma":
        return f"sma({strat['fast']},{strat['slow']})"
    return f"macd({strat['fast']},{strat['slow']},{strat['signal']})"


# ----------------------------------------------------------------------------
# Один бэктест: серия доходностей + позиция -> метрики
# ----------------------------------------------------------------------------

def _max_dd(curve: pd.Series) -> float:
    if curve.empty:
        return np.nan
    return float((curve / curve.cummax() - 1.0).min())


def backtest(daily_ret: pd.Series, position: pd.Series,
             cost_bps: float = config.STAGE4_COST_BPS) -> dict:
    """daily_ret: простые дневные доходности; position: 0/1 (уже сдвинута).
    Возвращает полный набор метрик Stage 4 для одного (тикер, стратегия)."""
    df = pd.concat([daily_ret, position], axis=1, keys=["r", "pos"]).dropna()
    if len(df) < 60:
        return {"n": len(df)}
    r, pos = df["r"], df["pos"]

    strat_ret = r * pos
    trades = pos.diff().abs().fillna(pos.abs())      # смены позиции = сделки
    cost = trades * (cost_bps / 1e4)
    strat_ret_net = strat_ret - cost

    bh_curve = (1 + r).cumprod()
    strat_curve = (1 + strat_ret).cumprod()
    strat_curve_net = (1 + strat_ret_net).cumprod()

    in_pos = r[pos > 0]
    n_in = len(in_pos)
    mean_in_pos = float(in_pos.mean()) if n_in else np.nan
    mean_market = float(r.mean())
    signal_edge = (mean_in_pos - mean_market) if n_in else np.nan
    std_in_pos = float(in_pos.std(ddof=1)) if n_in > 1 else np.nan
    std_market = float(r.std(ddof=1))

    # t-stat per-day edge: превышают ли доходности в позиции средний рынок.
    # H0: mean_in_pos == mean_market. t = edge / (std_in_pos / sqrt(n_in)).
    if n_in > 2 and np.isfinite(std_in_pos) and std_in_pos > 0:
        t_stat = signal_edge / (std_in_pos / np.sqrt(n_in))
    else:
        t_stat = np.nan

    std_ratio = (std_in_pos / std_market) if (std_market and
                np.isfinite(std_in_pos)) else np.nan

    return {
        "n": len(df),
        "bh_mult": float(bh_curve.iloc[-1]),
        "strat_mult": float(strat_curve.iloc[-1]),
        "cost_adjusted_mult": float(strat_curve_net.iloc[-1]),
        "share_in_market": float(pos.mean()),
        "days_in_market": int(pos.sum()),
        "mean_in_pos": mean_in_pos,
        "mean_market": mean_market,
        "signal_edge": signal_edge,
        "std_ratio": std_ratio,
        "t_stat": float(t_stat) if np.isfinite(t_stat) else None,
        "max_dd_strat": _max_dd(strat_curve),
        "max_dd_bh": _max_dd(bh_curve),
        "turnover": float(trades.sum()),
    }


def portfolio_backtest(closes: pd.DataFrame, strat: dict,
                       cost_bps: float = config.STAGE4_COST_BPS) -> dict:
    """Equal-weight портфель: усредняем дневные strat-доходности по именам."""
    rets, poss = {}, {}
    for sym in closes.columns:
        c = closes[sym].dropna()
        if len(c) < 60:
            continue
        rets[sym] = c.pct_change()
        poss[sym] = position_for(c, strat)
    if not rets:
        return {"n": 0}
    R = pd.DataFrame(rets)
    P = pd.DataFrame(poss).reindex(R.index).fillna(0.0)
    port_r = R.mean(axis=1, skipna=True)
    port_strat = (R * P).mean(axis=1, skipna=True)
    port_pos = P.mean(axis=1)                        # доля имён в позиции
    return backtest(port_r, (port_pos > 0.5).astype(float), cost_bps)
