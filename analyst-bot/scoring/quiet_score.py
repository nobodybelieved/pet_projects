# -*- coding: utf-8 -*-
"""
FR-12. Свёртка quiet_score.

quiet_score = mean( ориентированный секторный перцентиль по 6 метрикам ).
Все метрики "ниже = тише" (direction = -1), поэтому вклад = 1 - перцентиль.
Веса равные — любые другие пришлось бы выдумать. Это не оптимально, честно.

Выход — ранг и score, НЕ класс. Порог top_n задаёт человек в конфиге
портфеля, не бот в коде.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from scoring.ranks import percentile_ranks_in_sector


def compute_quiet_score(stage1: pd.DataFrame,
                        sectors: pd.Series) -> pd.DataFrame:
    """stage1: index=symbol, колонки = config.STAGE1_METRICS (сырые значения).
    -> DataFrame: pct_<metric>..., quiet_score, quiet_rank, n_metrics,
    data_completeness."""
    metrics = stage1[config.STAGE1_METRICS]
    pct = percentile_ranks_in_sector(metrics, sectors)

    oriented = pct.copy()
    for m in config.STAGE1_METRICS:
        if config.STAGE1_DIRECTION[m] == -1:      # ниже = тише
            oriented[m] = 1.0 - pct[m]

    n_ok = oriented.notna().sum(axis=1)
    score = oriented.mean(axis=1, skipna=True)
    score[n_ok < config.MIN_STAGE1_METRICS_FOR_SCORE] = np.nan

    out = pct.add_prefix("pct_")
    out["quiet_score"] = score
    out["quiet_rank"] = score.rank(ascending=False, method="min")
    out["n_metrics"] = n_ok
    out["data_completeness"] = n_ok / len(config.STAGE1_METRICS)
    return out


def metric_diagnostics(stage1: pd.DataFrame,
                       prev_stage1: pd.DataFrame | None = None) -> dict:
    """UI-5: матрица корреляций 6x6 (Spearman, по тикерам), дубли > порога,
    NaN-счётчики, rank-persistence к предыдущей дате (если есть).
    Считается в прогоне и кладётся в отчёт — UI ничего не пересчитывает (NFR-7).
    """
    metrics = stage1[config.STAGE1_METRICS]
    corr = metrics.corr(method="spearman")
    dupes = []
    cols = list(corr.columns)
    for i in range(len(cols)):
        for j in range(i + 1, len(cols)):
            v = corr.iloc[i, j]
            if pd.notna(v) and abs(v) > config.METRIC_CORR_DUPLICATE_THRESHOLD:
                dupes.append([cols[i], cols[j], round(float(v), 4)])

    nan_counts = metrics.isna().sum().astype(int).to_dict()

    hists = {}
    for m in config.STAGE1_METRICS:
        vals = metrics[m].dropna()
        if len(vals) >= 5:
            counts, edges = np.histogram(vals, bins=20)
            hists[m] = {"counts": counts.tolist(),
                        "edges": [round(float(e), 6) for e in edges]}
        else:
            hists[m] = None

    persistence = None
    if prev_stage1 is not None and not prev_stage1.empty:
        persistence = {}
        common = metrics.index.intersection(prev_stage1.index)
        for m in config.STAGE1_METRICS:
            if m not in prev_stage1.columns:
                continue
            a = metrics.loc[common, m]
            b = prev_stage1.loc[common, m]
            mask = a.notna() & b.notna()
            n = int(mask.sum())
            if n >= 10:
                rho = a[mask].corr(b[mask], method="spearman")
                persistence[m] = {"spearman": round(float(rho), 4), "n": n}
            else:
                persistence[m] = {"spearman": None, "n": n}

    return {
        "corr_matrix": {
            "metrics": cols,
            "values": [[None if pd.isna(v) else round(float(v), 4)
                        for v in row] for row in corr.values],
        },
        "duplicate_pairs": dupes,
        "nan_counts": nan_counts,
        "histograms": hists,
        "rank_persistence": persistence,
        "n_tickers": int(len(metrics)),
    }
