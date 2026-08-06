# -*- coding: utf-8 -*-
"""
FR-4. Адаптер SEC EDGAR XBRL (companyfacts) + сектор по SIC (submissions).

Правила из fundamental_analysis_spec.md:
- каждая строка хранится с period_end И filing_date (point-in-time);
- fallback-список тегов, фактически сработавший тег пишется в xbrl_tag;
- User-Agent с контактом, rate limit;
- unit проверяется всегда.
"""
import json
import logging
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from adapters.cache import Cache

log = logging.getLogger("edgar")

_HEADERS = {"User-Agent": config.EDGAR_USER_AGENT,
            "Accept-Encoding": "gzip, deflate"}

_cache_tickers = Cache("edgar_tickers")
_cache_facts = Cache("edgar_facts")
_cache_subs = Cache("edgar_submissions")

# metric -> (fallback-теги в порядке приоритета, допустимые unit-ключи)
TAGS = {
    "revenue": (["RevenueFromContractWithCustomerExcludingAssessedTax",
                 "Revenues",
                 "RevenueFromContractWithCustomerIncludingAssessedTax",
                 "SalesRevenueNet"], ["USD"]),
    "net_income": (["NetIncomeLoss"], ["USD"]),
    "cfo": (["NetCashProvidedByUsedInOperatingActivities",
             "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
            ["USD"]),
    "capex": (["PaymentsToAcquirePropertyPlantAndEquipment"], ["USD"]),
    "sbc": (["ShareBasedCompensation"], ["USD"]),
    "eps_diluted": (["EarningsPerShareDiluted"], ["USD/shares"]),
    "assets_current": (["AssetsCurrent"], ["USD"]),
    "liabilities_current": (["LiabilitiesCurrent"], ["USD"]),
    "lt_debt_noncurrent": (["LongTermDebtNoncurrent", "LongTermDebt"], ["USD"]),
    "lt_debt_current": (["LongTermDebtCurrent"], ["USD"]),
    "short_term_debt": (["ShortTermBorrowings", "DebtCurrent"], ["USD"]),
    "cash": (["CashAndCashEquivalentsAtCarryingValue"], ["USD"]),
    "interest_expense": (["InterestExpense", "InterestExpenseDebt"], ["USD"]),
    "ebit": (["OperatingIncomeLoss"], ["USD"]),
    "shares_diluted": (["WeightedAverageNumberOfDilutedSharesOutstanding"],
                       ["shares"]),
    "buybacks": (["PaymentsForRepurchaseOfCommonStock"], ["USD"]),
    "dividends": (["PaymentsOfDividendsCommonStock", "PaymentsOfDividends"],
                  ["USD"]),
    "total_assets": (["Assets"], ["USD"]),
    "total_equity": (["StockholdersEquity",
                      "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
                     ["USD"]),
    "dna": (["DepreciationDepletionAndAmortization",
             "DepreciationAndAmortization", "Depreciation"], ["USD"]),
    "pretax_income": (["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                       "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"],
                      ["USD"]),
    "tax_expense": (["IncomeTaxExpenseBenefit"], ["USD"]),
}


def _get(url: str) -> bytes:
    time.sleep(config.EDGAR_RATE_LIMIT_SEC)
    resp = requests.get(url, headers=_HEADERS,
                        timeout=config.DOWNLOAD_TIMEOUT_SEC)
    resp.raise_for_status()
    return resp.content


def ticker_cik_map() -> dict:
    """ticker -> CIK (int). Ключ по CIK стабильнее тикера, но вход — тикер."""
    body, _ = _cache_tickers.fetch(
        "company_tickers.json",
        lambda: _get(config.EDGAR_COMPANY_TICKERS_URL),
        config.CACHE_TTL_HOURS["edgar_tickers"])
    data = json.loads(body)
    mapping = {row["ticker"].upper(): int(row["cik_str"])
               for row in data.values()}
    mapping.update(config.EDGAR_CIK_OVERRIDES)   # ручные оверрайды (spec)
    return mapping


# ----------------------------------------------------------------------------
# Сектор по SIC (EDGAR submissions)
# ----------------------------------------------------------------------------

# Диапазоны SIC -> крупный сектор (стандартные division'ы SIC).
_SIC_SECTORS = [
    (100, 999, "Agriculture"),
    (1000, 1499, "Mining"),
    (1500, 1799, "Construction"),
    (2000, 3999, "Manufacturing"),
    (4000, 4899, "Transport"),
    (4900, 4999, "Utilities"),
    (5000, 5199, "Wholesale"),
    (5200, 5999, "Retail"),
    (6000, 6799, "Finance"),
    (7000, 8999, "Services"),
    (9100, 9999, "PublicAdmin"),
]


def sic_to_sector(sic) -> str:
    try:
        code = int(sic)
    except (TypeError, ValueError):
        return "UNKNOWN"
    for lo, hi, name in _SIC_SECTORS:
        if lo <= code <= hi:
            return name
    return "UNKNOWN"


def fetch_security_meta(ticker: str, cik: int, as_of: str) -> dict:
    """SIC/сектор из submissions. При недоступности -> UNKNOWN (не исключение)."""
    try:
        body, _ = _cache_subs.fetch(
            f"CIK{cik:0>10}.json",
            lambda: _get(config.EDGAR_SUBMISSIONS_URL.format(cik=cik)),
            config.CACHE_TTL_HOURS["edgar_submissions"])
        data = json.loads(body)
        sic = data.get("sic") or None
        return {"symbol": ticker, "cik": str(cik), "sic": sic,
                "sic_description": data.get("sicDescription"),
                "sector": sic_to_sector(sic), "as_of": str(as_of)}
    except Exception as e:  # noqa: BLE001
        log.warning("submissions %s: %s", ticker, e)
        return {"symbol": ticker, "cik": str(cik), "sic": None,
                "sic_description": None, "sector": "UNKNOWN",
                "as_of": str(as_of)}


# ----------------------------------------------------------------------------
# Companyfacts -> строки fundamentals
# ----------------------------------------------------------------------------

def fetch_fundamentals(ticker: str, cik: int, as_of: str) -> list:
    """Все метрики из TAGS для одной компании -> строки для insert_fundamentals.

    ingested_at = as_of прогона (НЕ wall-clock: NFR-9/NFR-2 — повторный прогон
    на ту же дату должен дать те же строки).
    """
    body, status = _cache_facts.fetch(
        f"CIK{cik:0>10}.json",
        lambda: _get(config.EDGAR_COMPANYFACTS_URL.format(cik=cik)),
        config.CACHE_TTL_HOURS["edgar_facts"])
    data = json.loads(body)
    gaap = data.get("facts", {}).get("us-gaap", {})
    rows = []
    for metric, (tags, units_ok) in TAGS.items():
        # Объединяем записи по ВСЕМ тегам fallback-списка, не только по первому:
        # филер может сменить тег во времени (XOM сменил тег выручки ~2023).
        # Ключ (start,end,filed); приоритет — тег раньше в списке (не
        # перезаписываем уже занятый ключ более поздним тегом).
        merged = {}
        for tag in tags:
            node = gaap.get(tag)
            if not node:
                continue
            for unit in units_ok:
                for e in node.get("units", {}).get(unit, []):
                    filed, end = e.get("filed"), e.get("end")
                    if not filed or not end or e.get("val") is None:
                        continue
                    key = (e.get("start"), end, filed)
                    if key in merged:
                        continue
                    merged[key] = (e, tag, unit)
        for (start, end, filed), (e, tag, unit) in merged.items():
            rows.append({
                "ticker": ticker, "cik": str(cik), "metric": metric,
                "period_start": start,            # None для instant (баланс)
                "period_end": end,
                "fiscal_period": e.get("fp") or "",
                "filing_date": filed,
                "value": float(e["val"]), "unit": unit,
                "xbrl_tag": tag, "source": "edgar",
                "ingested_at": str(as_of),
            })
    log.info("EDGAR %s: %d строк (%s)", ticker, len(rows), status)
    return rows
