# -*- coding: utf-8 -*-
"""
FR-2. Сборка point-in-time вселенной из сырого архива FR-1.

- Test Issue == 'Y' -> выброс (карантин TEST_ISSUE).
- Financial Status содержит 'D' -> флаг financially_deficient, НЕ выброс.
- Варранты / юниты / права / префы -> выброс (INSTRUMENT_TYPE).
- ETF не выбрасывается, помечается is_etf (в портфеле ICLN, PHYS, SLVP).
- NFR-8: ЕДИНСТВЕННЫЙ модуль проекта, которому разрешён импорт alpaca.trading
  (get_all_assets(status='inactive') для делистнутых символов).
"""
import hashlib
import logging
import re
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

log = logging.getLogger("universe")

_NAME_DERIVATIVE_RE = re.compile(
    r"warrant|right(s)?\b|\bunit(s)?\b|preferred|preference|"
    r"depositary sh|% note|due 20", re.IGNORECASE)


def latest_snapshot_date(as_of: str):
    """Последняя дата архива <= as_of (point-in-time: не заглядываем вперёд)."""
    dates = set()
    for f in config.UNIVERSE_RAW_DIR.glob("*_nasdaqlisted.txt"):
        d = f.name.split("_")[0]
        if d <= str(as_of):
            dates.add(d)
    return max(dates) if dates else None


def archive_start_date():
    """Первая дата архива — до неё вся история survivorship_contaminated."""
    dates = [f.name.split("_")[0]
             for f in config.UNIVERSE_RAW_DIR.glob("*_nasdaqlisted.txt")]
    return min(dates) if dates else None


def _parse_pipe_file(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines:
        return []
    header = [h.strip() for h in lines[0].split("|")]
    rows = []
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            break
        parts = line.split("|")
        if len(parts) != len(header):
            continue
        rows.append(dict(zip(header, parts)))
    return rows


def is_derivative_instrument(symbol: str, name: str, exchange: str):
    """(True, детали) для варрантов/юнитов/прав/префов, иначе (False, '')."""
    m = _NAME_DERIVATIVE_RE.search(name or "")
    if m:
        return True, f"name:{m.group(0).strip().lower()}"
    # NYSE/прочие: суффиксы через $ (префы) и .W/.U/.R
    if "$" in symbol:
        return True, "symbol:$-preferred"
    if re.search(r"\.(W|WS|U|R)$", symbol):
        return True, "symbol:.suffix"
    # NASDAQ: 5-я буква W (варрант), R (право), U (юнит)
    if re.fullmatch(r"[A-Z]{5}", symbol) and symbol[4] in ("W", "R", "U"):
        return True, f"symbol:5th-letter-{symbol[4]}"
    return False, ""


def parse_snapshot(snapshot_date: str) -> pd.DataFrame:
    """Оба файла архива за дату -> DataFrame строк universe_snapshot."""
    rows = []
    nasdaq = config.UNIVERSE_RAW_DIR / f"{snapshot_date}_nasdaqlisted.txt"
    other = config.UNIVERSE_RAW_DIR / f"{snapshot_date}_otherlisted.txt"
    for r in _parse_pipe_file(nasdaq):
        rows.append({
            "snapshot_date": snapshot_date,
            "symbol": r.get("Symbol", "").strip(),
            "exchange": "NASDAQ",
            "security_name": r.get("Security Name", "").strip(),
            "is_etf": 1 if r.get("ETF", "").strip() == "Y" else 0,
            "test_issue": 1 if r.get("Test Issue", "").strip() == "Y" else 0,
            "financial_status": r.get("Financial Status", "").strip(),
        })
    exch_map = {"A": "NYSEMKT", "N": "NYSE", "P": "ARCA", "Z": "BATS", "V": "IEX"}
    for r in _parse_pipe_file(other):
        rows.append({
            "snapshot_date": snapshot_date,
            "symbol": r.get("ACT Symbol", "").strip(),
            "exchange": exch_map.get(r.get("Exchange", "").strip(),
                                     r.get("Exchange", "").strip()),
            "security_name": r.get("Security Name", "").strip(),
            "is_etf": 1 if r.get("ETF", "").strip() == "Y" else 0,
            "test_issue": 1 if r.get("Test Issue", "").strip() == "Y" else 0,
            "financial_status": "",
        })
    df = pd.DataFrame(rows)
    df = df[df["symbol"] != ""].drop_duplicates(subset="symbol", keep="first")
    return df


def _stable_sample(symbols: list[str], limit: int) -> list[str]:
    """Детерминированная псевдослучайная подвыборка: сортировка по md5(symbol).
    Стабильна между прогонами (идемпотентность) и не смещена к букве 'A'."""
    return sorted(symbols,
                  key=lambda s: hashlib.md5(s.encode()).hexdigest())[:limit]


def build_universe(conn, as_of: str):
    """-> (DataFrame вселенной, funnel: list[dict], snapshot_date).

    Funnel-шаги пишутся по ходу — UI-2 читает их из отчёта как есть.
    """
    from store import facts

    snap_date = latest_snapshot_date(as_of)
    if snap_date is None:
        # Bootstrap: архив моложе as_of. Берём самый ранний снапшот и НЕ
        # притворяемся, что это point-in-time: отчёт и так несёт
        # survivorship_contaminated=true до созревания архива.
        all_dates = [f.name.split("_")[0] for f in
                     config.UNIVERSE_RAW_DIR.glob("*_nasdaqlisted.txt")]
        if not all_dates:
            raise RuntimeError(
                f"Нет ни одного снапшота списка тикеров — запусти universe.snapshot")
        snap_date = min(all_dates)
        log.warning("PIT-нарушение (bootstrap): снапшота <= %s нет, "
                    "использую %s", as_of, snap_date)
    df = parse_snapshot(snap_date)
    facts.insert_universe_snapshot(conn, df.to_dict("records"))
    funnel = [{"step": "snapshot", "in": int(len(df)), "out": int(len(df)),
               "dropped": 0, "top_reasons": []}]

    # --- Test Issue ---
    n_in = len(df)
    test_syms = df[df["test_issue"] == 1]["symbol"].tolist()
    for s in test_syms:
        facts.add_quarantine(conn, as_of, s, "stage0", "TEST_ISSUE", "")
    df = df[df["test_issue"] == 0]
    funnel.append({"step": "test_issue", "in": n_in, "out": int(len(df)),
                   "dropped": len(test_syms),
                   "top_reasons": [["TEST_ISSUE", len(test_syms)]]})

    # --- Тип инструмента ---
    n_in = len(df)
    keep, dropped = [], 0
    for _, r in df.iterrows():
        bad, why = is_derivative_instrument(r["symbol"], r["security_name"],
                                            r["exchange"])
        if bad:
            facts.add_quarantine(conn, as_of, r["symbol"], "stage0",
                                 "INSTRUMENT_TYPE", why)
            dropped += 1
        else:
            keep.append(r["symbol"])
    df = df[df["symbol"].isin(keep)]
    funnel.append({"step": "instrument_type", "in": n_in, "out": int(len(df)),
                   "dropped": dropped,
                   "top_reasons": [["INSTRUMENT_TYPE", dropped]]})

    df = df.copy()
    df["financially_deficient"] = df["financial_status"].str.contains(
        "D", na=False).astype(int)

    # --- Dev-лимит (детерминированная подвыборка) + обязательные тикеры ---
    if config.DEV_UNIVERSE_LIMIT:
        n_in = len(df)
        pool = [s for s in df["symbol"] if s not in config.FORCE_INCLUDE]
        chosen = set(_stable_sample(pool, config.DEV_UNIVERSE_LIMIT))
        chosen.update(s for s in config.FORCE_INCLUDE
                      if s in set(df["symbol"]))
        df = df[df["symbol"].isin(chosen)]
        funnel.append({"step": "dev_limit", "in": n_in, "out": int(len(df)),
                       "dropped": n_in - int(len(df)), "top_reasons": []})

    conn.commit()
    return df.reset_index(drop=True), funnel, snap_date


def fetch_inactive_assets() -> pd.DataFrame:
    """Делистнутые символы из Alpaca (без даты делистинга — её даст последний
    бар). Единственное разрешённое место импорта alpaca.trading (NFR-8)."""
    import os
    from dotenv import load_dotenv
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetAssetsRequest
    from alpaca.trading.enums import AssetStatus

    load_dotenv(config.ALPACA_ENV_FILE)
    client = TradingClient(os.getenv("ALPACA_API_KEY"),
                           os.getenv("ALPACA_SECRET_KEY"), paper=True)
    assets = client.get_all_assets(GetAssetsRequest(status=AssetStatus.INACTIVE))
    return pd.DataFrame([{"symbol": a.symbol, "name": a.name,
                          "exchange": str(a.exchange)} for a in assets])
