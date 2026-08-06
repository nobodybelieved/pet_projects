# -*- coding: utf-8 -*-
"""
FR-8. Метрики Stage 1 — тихость. ТОЛЬКО OHLCV, никакого фундаментала
(порядок зависимостей: Stage 1 не имеет права смотреть на Stage 2).

Одна функция на метрику, подпись (bars: DataFrame, cfg) -> float.
bars — бары ОДНОГО символа, индекс date (возрастающий), колонки ohlcv,
уже обрезанные по date <= as_of. Недостаточное окно -> NaN (карантин
METRIC_NAN пишет вызывающий, fail-loud политика NFR-3).
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config


def log_returns(close: pd.Series) -> pd.Series:
    return np.log(close).diff().dropna()


def ann_vol(bars: pd.DataFrame, cfg=config) -> float:
    """std(log_ret) * sqrt(252), окно 252d. Ниже = тише."""
    r = log_returns(bars["close"]).tail(cfg.ANN_VOL_WINDOW)
    if len(r) < cfg.ANN_VOL_WINDOW:
        return np.nan
    return float(r.std(ddof=1) * np.sqrt(cfg.TRADING_DAYS_PER_YEAR))


def vol_stability(bars: pd.DataFrame, cfg=config) -> float:
    """std/mean годовой волы по последним 8 календарным кварталам.
    Отличает структурно спокойный бизнес от сейчас-спокойного волатильного.
    Помнить: 8 кварталов = 8 наблюдений, SE большая (см. spec)."""
    r = log_returns(bars["close"])
    if r.empty:
        return np.nan
    q = r.groupby(pd.PeriodIndex(r.index, freq="Q"))
    qvol = q.agg(lambda x: x.std(ddof=1) * np.sqrt(cfg.TRADING_DAYS_PER_YEAR))
    qcnt = q.count()
    qvol = qvol[qcnt >= cfg.VOL_STABILITY_MIN_DAYS_PER_Q]
    if len(qvol) < cfg.VOL_STABILITY_QUARTERS:
        return np.nan
    last = qvol.tail(cfg.VOL_STABILITY_QUARTERS)
    m = last.mean()
    if not np.isfinite(m) or m == 0:
        return np.nan
    return float(last.std(ddof=1) / m)


def downside_corr(bars: pd.DataFrame, anchor_returns: pd.Series,
                  cfg=config) -> float:
    """corr(r_t, r_anchor) на днях, где r_anchor в худшем дециле (окно 3 года).
    Безусловная корреляция врёт там, где нужна, — считаем на хвосте якоря."""
    if anchor_returns is None or anchor_returns.empty:
        return np.nan
    r = log_returns(bars["close"])
    joint = pd.concat([r, anchor_returns], axis=1, join="inner",
                      keys=["sym", "anchor"]).dropna()
    joint = joint.tail(cfg.DOWNSIDE_CORR_WINDOW)
    if len(joint) < cfg.DOWNSIDE_CORR_WINDOW // 2:
        return np.nan
    thr = joint["anchor"].quantile(cfg.DOWNSIDE_DECILE)
    worst = joint[joint["anchor"] <= thr]
    if len(worst) < cfg.DOWNSIDE_MIN_OBS:
        return np.nan
    c = worst["sym"].corr(worst["anchor"])
    return float(c) if np.isfinite(c) else np.nan


def gap_max(bars: pd.DataFrame, cfg=config) -> float:
    """max |log(open_t / close_{t-1})| за 252d — амплитуда гэп-риска."""
    lo = np.log(bars["open"])
    lc_prev = np.log(bars["close"]).shift(1)
    gaps = (lo - lc_prev).abs().dropna().tail(cfg.GAP_WINDOW)
    if len(gaps) < cfg.GAP_WINDOW:
        return np.nan
    return float(gaps.max())


def tail_count_4sigma(bars: pd.DataFrame, cfg=config) -> float:
    """count(|r_t| > 4*sigma_252) за 252d — частота жирных хвостов."""
    r = log_returns(bars["close"]).tail(cfg.TAIL_WINDOW)
    if len(r) < cfg.TAIL_WINDOW:
        return np.nan
    sigma = r.std(ddof=1)
    if not np.isfinite(sigma) or sigma == 0:
        return np.nan
    return float((r.abs() > cfg.TAIL_SIGMA * sigma).sum())


def median_dollar_volume_20d(bars: pd.DataFrame, cfg=config) -> float:
    """median(close*volume, 20d). Гейт Stage 0, не метрика тишины."""
    dv = (bars["close"] * bars["volume"]).tail(cfg.DOLLAR_VOLUME_WINDOW)
    if len(dv) < cfg.DOLLAR_VOLUME_WINDOW:
        return np.nan
    return float(dv.median())


def portfolio_returns(bars_all: pd.DataFrame, weights: dict) -> pd.Series:
    """Дневная лог-доходность портфеля с фиксированными весами
    (для downside_corr_port). bars_all: MultiIndex(symbol, date)."""
    closes = bars_all["close"].unstack(level="symbol")
    cols = [s for s in weights if s in closes.columns]
    if not cols:
        return pd.Series(dtype=float)
    simple = closes[cols].pct_change()
    w = pd.Series({s: weights[s] for s in cols})
    w = w / w.sum()
    port = (simple * w).sum(axis=1, min_count=len(cols))
    return np.log1p(port.dropna())


def compute_stage1(bars_all: pd.DataFrame, anchor_ret: pd.Series,
                   port_ret: pd.Series, cfg=config) -> pd.DataFrame:
    """Все метрики Stage 1 для всех символов. Векторизация через groupby,
    никаких копипаст-блоков на тикер (FR-8)."""
    def per_symbol(g: pd.DataFrame) -> pd.Series:
        g = g.droplevel("symbol").sort_index()
        return pd.Series({
            "ann_vol": ann_vol(g, cfg),
            "vol_stability": vol_stability(g, cfg),
            "downside_corr_nvda": downside_corr(g, anchor_ret, cfg),
            "downside_corr_port": downside_corr(g, port_ret, cfg),
            "gap_max": gap_max(g, cfg),
            "tail_count_4sigma": tail_count_4sigma(g, cfg),
            "median_dollar_volume_20d": median_dollar_volume_20d(g, cfg),
        })
    return bars_all.groupby(level="symbol", group_keys=False).apply(per_symbol)
