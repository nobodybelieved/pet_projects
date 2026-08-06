# -*- coding: utf-8 -*-
"""
FR-11. Кросс-секционные перцентили ВНУТРИ сектора.

Перцентиль по всей вселенной запрещён: коммуналки всегда тише софта,
и без секторной нормализации score выродится в "выбери коммуналки".
"""
import pandas as pd


def percentile_ranks_in_sector(metrics: pd.DataFrame,
                               sectors: pd.Series) -> pd.DataFrame:
    """metrics: index=symbol, колонки — метрики. sectors: symbol -> сектор.
    -> те же колонки, значения = перцентиль (0..1] внутри сектора.
    NaN остаётся NaN (rank его не трогает)."""
    sec = sectors.reindex(metrics.index).fillna("UNKNOWN")
    return metrics.groupby(sec).rank(pct=True)


def sector_sizes(sectors: pd.Series) -> pd.Series:
    return sectors.value_counts()
