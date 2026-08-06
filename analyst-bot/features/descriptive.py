# -*- coding: utf-8 -*-
"""
FR-10. Stage 2c: описательные price-статистики. Категория descriptive —
НЕ участвуют в отборе (Sharpe на 3y статистически неразличим, max_dd —
статистика одного наблюдения, autocorr/eff_ratio не прошли Gate Дня 23).
Существуют для чтения человеком и будущих гипотез.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from features.price import log_returns


def sharpe_3y(bars: pd.DataFrame, cfg=config) -> float:
    """Годовой Sharpe без rf (rf=0, сравнение только относительное).
    SE ~ 0.6 на 3 годах — ранжировать по нему нельзя, потому descriptive."""
    r = log_returns(bars["close"]).tail(cfg.DESCRIPTIVE_WINDOW)
    if len(r) < cfg.DESCRIPTIVE_WINDOW // 2:
        return np.nan
    s = r.std(ddof=1)
    if not np.isfinite(s) or s == 0:
        return np.nan
    return float(r.mean() / s * np.sqrt(cfg.TRADING_DAYS_PER_YEAR))


def max_dd_3y(bars: pd.DataFrame, cfg=config) -> float:
    close = bars["close"].tail(cfg.DESCRIPTIVE_WINDOW)
    if len(close) < cfg.DESCRIPTIVE_WINDOW // 2:
        return np.nan
    dd = close / close.cummax() - 1.0
    return float(dd.min())


def ulcer_index(bars: pd.DataFrame, cfg=config) -> float:
    """sqrt(mean(dd^2)) — использует все дни просадки, не один худший."""
    close = bars["close"].tail(cfg.DESCRIPTIVE_WINDOW)
    if len(close) < cfg.DESCRIPTIVE_WINDOW // 2:
        return np.nan
    dd = close / close.cummax() - 1.0
    return float(np.sqrt((dd ** 2).mean()))


def _autocorr(bars: pd.DataFrame, lag: int, cfg=config) -> float:
    r = log_returns(bars["close"]).tail(cfg.DESCRIPTIVE_WINDOW)
    if len(r) < cfg.DESCRIPTIVE_WINDOW // 2:
        return np.nan
    c = r.autocorr(lag)
    return float(c) if np.isfinite(c) else np.nan


def autocorr1(bars, cfg=config):
    return _autocorr(bars, 1, cfg)


def autocorr5(bars, cfg=config):
    return _autocorr(bars, 5, cfg)


def eff_ratio_60d_median(bars: pd.DataFrame, cfg=config) -> float:
    """Efficiency ratio НА ЛОГАРИФМАХ цен (на ценах метрика становится
    функцией роста, см. spec), роллинг 60d, медиана по 3 годам."""
    lc = np.log(bars["close"]).tail(cfg.DESCRIPTIVE_WINDOW + cfg.EFF_RATIO_WINDOW)
    if len(lc) < cfg.EFF_RATIO_WINDOW * 2:
        return np.nan
    net = (lc - lc.shift(cfg.EFF_RATIO_WINDOW)).abs()
    path = lc.diff().abs().rolling(cfg.EFF_RATIO_WINDOW).sum()
    er = (net / path).replace([np.inf, -np.inf], np.nan).dropna()
    if er.empty:
        return np.nan
    return float(er.median())


def compute_descriptive(bars_all: pd.DataFrame, cfg=config) -> pd.DataFrame:
    def per_symbol(g: pd.DataFrame) -> pd.Series:
        g = g.droplevel("symbol").sort_index()
        return pd.Series({
            "sharpe_3y": sharpe_3y(g, cfg),
            "max_dd_3y": max_dd_3y(g, cfg),
            "ulcer_index": ulcer_index(g, cfg),
            "autocorr1": autocorr1(g, cfg),
            "autocorr5": autocorr5(g, cfg),
            "eff_ratio_60d_median": eff_ratio_60d_median(g, cfg),
        })
    return bars_all.groupby(level="symbol", group_keys=False).apply(per_symbol)
