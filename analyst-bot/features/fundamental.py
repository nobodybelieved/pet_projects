# -*- coding: utf-8 -*-
"""
FR-9. Stage 2a/2b: производные фундаментальные метрики (point-in-time).

Вход — строки fundamentals, уже отфильтрованные по filing_date <= as_of
(store.facts.fundamentals_as_of). Все деления защищены: NULL, не inf
(ловушка из spec). Все метрики descriptive до прохождения Rule Admission Gate.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: F401  (пороги гейтов ниже — эвристики из spec §5)

# Пороги gates_failed (эвристики литературы, НЕ валидированы — см. spec).
GATE_NET_DEBT_EBITDA_MAX = 3.0
GATE_INTEREST_COVERAGE_MIN = 4.0
GATE_ST_DEBT_COVER_MAX = 1.0
GATE_PAYOUT_COVERAGE_MIN = 1.0
QUARTER_MAX_GAP_DAYS = 130          # разрыв в серии кварталов -> YoY не считаем
YOY_MATCH_TOLERANCE_DAYS = 45       # поиск одноимённого квартала год назад


def _safe_div(a, b):
    if a is None or b is None or not np.isfinite(a) or not np.isfinite(b) or b == 0:
        return None
    return float(a / b)


def _quarterly(df: pd.DataFrame, metric: str) -> pd.Series:
    """Истинная 3-месячная квартальная серия потоковой метрики.

    XBRL отдаёт один period_end в нескольких длительностях (3мес квартал,
    6/9мес YTD, FY). Реконструируем настоящие кварталы:
      - нативные 3-месячные (dur 75-100д) берём напрямую;
      - для остального внутри одного фингода (общий period_start) разности
        последовательных накоплений дают Q2=H1−Q1, Q3=9M−H1, Q4=FY−9M.
    Так снимается и ловушка «TTM через границу года»: Q4 больше не теряется."""
    part = df[df["metric"] == metric].copy()
    if part.empty or "period_start" not in part.columns:
        return pd.Series(dtype=float)
    part = part.dropna(subset=["period_start"])          # instant-метрики мимо
    if part.empty:
        return pd.Series(dtype=float)
    part["start"] = pd.to_datetime(part["period_start"], errors="coerce")
    part["end"] = pd.to_datetime(part["period_end"], errors="coerce")
    part = part.dropna(subset=["start", "end"])
    part["dur"] = (part["end"] - part["start"]).dt.days
    part = (part.sort_values("filing_date")
                .drop_duplicates(["start", "end"], keep="last"))

    quarters = {}
    native = part[(part["dur"] >= 75) & (part["dur"] <= 100)]
    for _, r in native.iterrows():
        quarters[r["end"]] = r["value"]

    # разности накоплений внутри фингода (записи с общим start)
    for _, grp in part.sort_values("end").groupby("start"):
        if len(grp) < 2:
            continue
        prev_val = None
        prev_end = None
        for _, r in grp.iterrows():
            if prev_val is not None:
                gap = (r["end"] - prev_end).days
                if 60 <= gap <= 100 and r["end"] not in quarters:
                    quarters[r["end"]] = r["value"] - prev_val
            prev_val, prev_end = r["value"], r["end"]

    if not quarters:
        return pd.Series(dtype=float)
    s = pd.Series(quarters).sort_index()
    return s[~s.index.duplicated(keep="last")]


def _latest_instant(df: pd.DataFrame, metric: str):
    """Последнее значение балансовой (instant) метрики."""
    part = df[df["metric"] == metric]
    if part.empty:
        return None
    part = part.sort_values("period_end")
    return float(part.iloc[-1]["value"])


def _ttm(q: pd.Series):
    """Сумма 4 последних кварталов; разрыв в серии -> None (ловушка spec)."""
    if len(q) < 4:
        return None
    last4 = q.tail(4)
    gaps = last4.index.to_series().diff().dt.days.dropna()
    if (gaps > QUARTER_MAX_GAP_DAYS).any():
        return None
    return float(last4.sum())


def _yoy(q: pd.Series):
    """YoY по одноимённым кварталам (Q4'25 vs Q4'24). QoQ не считаем —
    на сезонном бизнесе он бессмысленен (spec п.1)."""
    if len(q) < 5:
        return None
    t_end = q.index[-1]
    target = t_end - pd.DateOffset(years=1)
    diffs = (q.index - target).days
    candidates = np.abs(np.asarray(diffs, dtype=float))
    i = int(candidates.argmin())
    if candidates[i] > YOY_MATCH_TOLERANCE_DAYS:
        return None
    prev = q.iloc[i]
    return _safe_div(q.iloc[-1] - prev, abs(prev))


def compute_fundamental_block(fund_df: pd.DataFrame, price: float | None) -> dict:
    """-> {"fundamentals": {...}, "leverage": {...}, "gates_failed": [...]}.

    fund_df — выход fundamentals_as_of() для одного тикера.
    price — close на as_of (для P/E, EV); None, если бара нет.
    """
    if fund_df is None or fund_df.empty:
        return {"fundamentals": None, "leverage": None,
                "gates_failed": ["NO_FUNDAMENTAL_DATA"]}

    rev_q = _quarterly(fund_df, "revenue")
    ni_q = _quarterly(fund_df, "net_income")
    cfo_q = _quarterly(fund_df, "cfo")
    capex_q = _quarterly(fund_df, "capex")
    sbc_q = _quarterly(fund_df, "sbc")
    eps_q = _quarterly(fund_df, "eps_diluted")
    ebit_q = _quarterly(fund_df, "ebit")
    dna_q = _quarterly(fund_df, "dna")
    int_q = _quarterly(fund_df, "interest_expense")
    shares_q = _quarterly(fund_df, "shares_diluted")
    buyb_q = _quarterly(fund_df, "buybacks")
    div_q = _quarterly(fund_df, "dividends")
    tax_q = _quarterly(fund_df, "tax_expense")
    pretax_q = _quarterly(fund_df, "pretax_income")

    rev_ttm, ni_ttm, cfo_ttm = _ttm(rev_q), _ttm(ni_q), _ttm(cfo_q)
    capex_ttm, sbc_ttm = _ttm(capex_q), _ttm(sbc_q)
    eps_ttm = _ttm(eps_q)
    ebit_ttm, dna_ttm, int_ttm = _ttm(ebit_q), _ttm(dna_q), _ttm(int_q)
    buyb_ttm, div_ttm = _ttm(buyb_q), _ttm(div_q)
    tax_ttm, pretax_ttm = _ttm(tax_q), _ttm(pretax_q)

    cash = _latest_instant(fund_df, "cash")
    lt_nc = _latest_instant(fund_df, "lt_debt_noncurrent")
    lt_c = _latest_instant(fund_df, "lt_debt_current")
    st_debt = _latest_instant(fund_df, "short_term_debt")
    total_assets = _latest_instant(fund_df, "total_assets")
    total_equity = _latest_instant(fund_df, "total_equity")
    assets_c = _latest_instant(fund_df, "assets_current")
    liab_c = _latest_instant(fund_df, "liabilities_current")
    shares = float(shares_q.iloc[-1]) if len(shares_q) else None

    total_debt = None
    debt_parts = [x for x in (lt_nc, lt_c, st_debt) if x is not None]
    if debt_parts:
        total_debt = float(sum(debt_parts))

    fcf_ttm = None
    if cfo_ttm is not None and capex_ttm is not None:
        fcf_ttm = cfo_ttm - capex_ttm
    fcf_ex_sbc = None
    if fcf_ttm is not None and sbc_ttm is not None:
        fcf_ex_sbc = fcf_ttm - sbc_ttm

    # FCF: три числа вместо среднего (CAGR, число провалов, вариативность)
    fcf_q = (cfo_q - capex_q).dropna() if len(cfo_q) and len(capex_q) else pd.Series(dtype=float)
    fcf_neg_count_5y = int((fcf_q.tail(20) < 0).sum()) if len(fcf_q) else None
    fcf_cv = None
    if len(fcf_q) >= 8:
        m = fcf_q.tail(20).mean()
        fcf_cv = _safe_div(fcf_q.tail(20).std(ddof=1), abs(m)) if m else None

    accruals = None
    if ni_ttm is not None and cfo_ttm is not None and total_assets:
        accruals = _safe_div(ni_ttm - cfo_ttm, total_assets)

    market_cap = None
    if price is not None and shares:
        market_cap = price * shares
    pe = _safe_div(price, eps_ttm) if (eps_ttm or 0) > 0 else None
    earnings_yield = _safe_div(eps_ttm, price)
    ev = None
    if market_cap is not None and total_debt is not None and cash is not None:
        ev = market_cap + total_debt - cash
    ev_fcf = _safe_div(ev, fcf_ttm) if (fcf_ttm or 0) > 0 else None
    fcf_yield = _safe_div(fcf_ttm, ev)

    net_margin = _safe_div(ni_ttm, rev_ttm)
    net_margin_yoy_pp = None
    if len(ni_q) >= 5 and len(rev_q) >= 5:
        m_now = _safe_div(ni_q.iloc[-1], rev_q.iloc[-1] if rev_q.iloc[-1] else None)
        m_yoy = _yoy(rev_q)  # только для проверки наличия годовой пары
        if m_now is not None and m_yoy is not None:
            target = ni_q.index[-1] - pd.DateOffset(years=1)
            ni_diffs = np.abs(np.asarray((ni_q.index - target).days, dtype=float))
            rv_diffs = np.abs(np.asarray((rev_q.index - target).days, dtype=float))
            i, j = int(ni_diffs.argmin()), int(rv_diffs.argmin())
            if ni_diffs[i] <= YOY_MATCH_TOLERANCE_DAYS and rv_diffs[j] <= YOY_MATCH_TOLERANCE_DAYS:
                m_prev = _safe_div(ni_q.iloc[i], rev_q.iloc[j] if rev_q.iloc[j] else None)
                if m_prev is not None:
                    net_margin_yoy_pp = m_now - m_prev

    shares_cagr_5y = None
    if len(shares_q) >= 2:
        t_end = shares_q.index[-1]
        target = t_end - pd.DateOffset(years=5)
        diffs = np.abs(np.asarray((shares_q.index - target).days, dtype=float))
        i = int(diffs.argmin())
        if diffs[i] <= 200 and shares_q.iloc[i] > 0:
            years = (t_end - shares_q.index[i]).days / 365.25
            if years >= 3:
                shares_cagr_5y = float(
                    (shares_q.iloc[-1] / shares_q.iloc[i]) ** (1 / years) - 1)

    ebitda_ttm = None
    if ebit_ttm is not None and dna_ttm is not None:
        ebitda_ttm = ebit_ttm + dna_ttm
    net_debt = None
    if total_debt is not None and cash is not None:
        net_debt = total_debt - cash
    net_debt_ebitda = _safe_div(net_debt, ebitda_ttm) if (ebitda_ttm or 0) > 0 else None
    interest_coverage = _safe_div(ebit_ttm, int_ttm) if (int_ttm or 0) > 0 else None
    st_debt_cover = None
    st_all = [x for x in (lt_c, st_debt) if x is not None]
    if st_all and cash is not None and fcf_ttm is not None:
        st_debt_cover = _safe_div(sum(st_all), cash + fcf_ttm)

    payout = None
    payout_base = (div_ttm or 0) + (buyb_ttm or 0)
    if payout_base > 0 and fcf_ttm is not None:
        payout = _safe_div(fcf_ttm, payout_base)
    buyback_from_fcf = None
    if buyb_ttm is not None and fcf_ttm is not None:
        buyback_from_fcf = bool(buyb_ttm <= fcf_ttm)

    roic = None
    if (ebit_ttm is not None and pretax_ttm and tax_ttm is not None
            and total_debt is not None and total_equity is not None
            and cash is not None):
        rate = tax_ttm / pretax_ttm if pretax_ttm > 0 else None
        if rate is not None:
            rate = min(max(rate, 0.0), 0.5)
            nopat = ebit_ttm * (1 - rate)
            invested = total_debt + total_equity - cash
            roic = _safe_div(nopat, invested) if invested and invested > 0 else None

    gates_failed = []
    if net_debt_ebitda is not None and net_debt_ebitda > GATE_NET_DEBT_EBITDA_MAX:
        gates_failed.append("NET_DEBT_EBITDA_GT_3")
    if interest_coverage is not None and interest_coverage < GATE_INTEREST_COVERAGE_MIN:
        gates_failed.append("INTEREST_COVERAGE_LT_4")
    if st_debt_cover is not None and st_debt_cover > GATE_ST_DEBT_COVER_MAX:
        gates_failed.append("ST_DEBT_GT_CASH_PLUS_FCF")
    if payout is not None and payout < GATE_PAYOUT_COVERAGE_MIN:
        gates_failed.append("PAYOUT_NOT_COVERED_BY_FCF")
    if buyback_from_fcf is False:
        gates_failed.append("BUYBACK_EXCEEDS_FCF")

    return {
        "fundamentals": {
            "rev_ttm": rev_ttm, "rev_yoy": _yoy(rev_q),
            "ni_ttm": ni_ttm, "ni_yoy": _yoy(ni_q),
            "cfo_ttm": cfo_ttm, "accruals": accruals,
            "fcf_ttm": fcf_ttm, "fcf_ex_sbc_ttm": fcf_ex_sbc,
            "fcf_neg_count_5y": fcf_neg_count_5y, "fcf_cv": fcf_cv,
            "pe_ttm": pe, "earnings_yield": earnings_yield,
            "ev_fcf": ev_fcf, "fcf_yield": fcf_yield,
            "net_margin": net_margin, "net_margin_yoy_pp": net_margin_yoy_pp,
            "shares_diluted_cagr_5y": shares_cagr_5y,
            "total_payout_coverage": payout,
            "roic": roic,
            "current_ratio": _safe_div(assets_c, liab_c),
        },
        "leverage": {
            "net_debt_ebitda": net_debt_ebitda,
            "interest_coverage": interest_coverage,
            "st_debt_cover": st_debt_cover,
        },
        "gates_failed": gates_failed,
    }
