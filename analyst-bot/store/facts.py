# -*- coding: utf-8 -*-
"""
FR-7. Запись/чтение фактов с point-in-time семантикой.

Инварианты:
- append-only: bars и fundamentals никогда не перезаписываются
  (INSERT OR IGNORE); restatement = новая строка с новым filing_date;
- features перезаписываются только в пределах одного as_of (идемпотентный
  повторный прогон того же дня);
- функция отбора читает ТОЛЬКО category='selective' (see selective_features).
"""
import sqlite3
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def get_conn(db_path=None) -> sqlite3.Connection:
    path = Path(db_path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn


# ----------------------------------------------------------------------------
# Universe
# ----------------------------------------------------------------------------

def insert_universe_snapshot(conn, rows):
    """rows: iterable of dicts с ключами по колонкам universe_snapshot."""
    conn.executemany(
        """INSERT OR IGNORE INTO universe_snapshot
           (snapshot_date, symbol, exchange, security_name, is_etf,
            test_issue, financial_status)
           VALUES (:snapshot_date, :symbol, :exchange, :security_name,
                   :is_etf, :test_issue, :financial_status)""",
        rows)
    conn.commit()


def upsert_security_meta(conn, rows):
    conn.executemany(
        """INSERT OR REPLACE INTO security_meta
           (symbol, cik, sic, sic_description, sector, as_of)
           VALUES (:symbol, :cik, :sic, :sic_description, :sector, :as_of)""",
        rows)
    conn.commit()


def get_sectors(conn) -> dict:
    cur = conn.execute("SELECT symbol, sector FROM security_meta")
    return dict(cur.fetchall())


# ----------------------------------------------------------------------------
# Bars
# ----------------------------------------------------------------------------

def insert_bars(conn, df: pd.DataFrame):
    """df: MultiIndex(symbol, date), колонки open/high/low/close/volume."""
    if df.empty:
        return 0
    records = [
        (sym, d.isoformat() if hasattr(d, "isoformat") else str(d),
         float(r.open), float(r.high), float(r.low), float(r.close),
         float(r.volume))
        for (sym, d), r in df.iterrows()
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?,?)", records)
    conn.commit()
    return len(records)


def get_bars(conn, symbols=None, as_of=None, start=None) -> pd.DataFrame:
    """Бары с date <= as_of (point-in-time). MultiIndex(symbol, date)."""
    q = "SELECT symbol, date, open, high, low, close, volume FROM bars WHERE 1=1"
    params = []
    if symbols is not None:
        q += f" AND symbol IN ({','.join('?' * len(symbols))})"
        params.extend(symbols)
    if as_of is not None:
        q += " AND date <= ?"
        params.append(str(as_of))
    if start is not None:
        q += " AND date >= ?"
        params.append(str(start))
    df = pd.read_sql_query(q, conn, params=params, parse_dates=["date"])
    if df.empty:
        return df
    return df.set_index(["symbol", "date"]).sort_index()


def bars_coverage(conn) -> pd.DataFrame:
    """first_bar / last_bar / n_bars на символ — для гейтов Stage 0."""
    return pd.read_sql_query(
        """SELECT symbol, MIN(date) AS first_bar, MAX(date) AS last_bar,
                  COUNT(*) AS n_bars
           FROM bars GROUP BY symbol""", conn)


# ----------------------------------------------------------------------------
# Fundamentals (point-in-time)
# ----------------------------------------------------------------------------

def insert_fundamentals(conn, rows):
    conn.executemany(
        """INSERT OR IGNORE INTO fundamentals
           (ticker, cik, metric, period_start, period_end, fiscal_period,
            filing_date, value, unit, xbrl_tag, source, ingested_at)
           VALUES (:ticker, :cik, :metric, :period_start, :period_end,
                   :fiscal_period, :filing_date, :value, :unit, :xbrl_tag,
                   :source, :ingested_at)""",
        rows)
    conn.commit()


def fundamentals_as_of(conn, ticker: str, as_of: str) -> pd.DataFrame:
    """Как это выглядело на дату as_of: фильтр ВСЕГДА по filing_date,
    для каждого (metric, period_start, period_end) берётся последний филинг."""
    return pd.read_sql_query(
        """SELECT ticker, metric, period_start, period_end, fiscal_period,
                  filing_date, value, unit, xbrl_tag
           FROM fundamentals f
           WHERE ticker = :t AND filing_date <= :as_of
             AND filing_date = (
                 SELECT MAX(filing_date) FROM fundamentals
                 WHERE ticker = f.ticker AND metric = f.metric
                   AND period_start IS f.period_start
                   AND period_end = f.period_end AND filing_date <= :as_of)
           ORDER BY metric, period_end""",
        conn, params={"t": ticker, "as_of": str(as_of)})


# ----------------------------------------------------------------------------
# Features
# ----------------------------------------------------------------------------

def replace_features(conn, as_of: str, records):
    """records: iterable (symbol, name, value, category).
    Идемпотентность: прогон на ту же дату полностью заменяет свои строки."""
    conn.execute("DELETE FROM features WHERE as_of = ?", (str(as_of),))
    conn.executemany(
        "INSERT INTO features (symbol, as_of, name, value, category) "
        "VALUES (?,?,?,?,?)",
        [(s, str(as_of), n, v, c) for s, n, v, c in records])
    conn.commit()


def get_features(conn, as_of: str, category=None) -> pd.DataFrame:
    q = "SELECT symbol, name, value, category FROM features WHERE as_of = ?"
    params = [str(as_of)]
    if category:
        q += " AND category = ?"
        params.append(category)
    return pd.read_sql_query(q, conn, params=params)


def selective_features(conn, as_of: str) -> pd.DataFrame:
    """ЕДИНСТВЕННАЯ функция, которой разрешено кормить отбор.
    descriptive-поля отсюда не выходят по конструкции."""
    return get_features(conn, as_of, category="selective")


def feature_dates(conn):
    return [r[0] for r in
            conn.execute("SELECT DISTINCT as_of FROM features ORDER BY as_of")]


# ----------------------------------------------------------------------------
# Quarantine
# ----------------------------------------------------------------------------

def clear_quarantine(conn, as_of: str):
    conn.execute("DELETE FROM quarantine WHERE as_of = ?", (str(as_of),))
    conn.commit()


def add_quarantine(conn, as_of: str, symbol: str, stage: str,
                   reason_code: str, detail: str = ""):
    if reason_code not in config.QUARANTINE_REASON_CODES:
        raise ValueError(f"Неизвестный reason_code: {reason_code} (NFR-4)")
    conn.execute(
        "INSERT INTO quarantine (as_of, symbol, stage, reason_code, detail) "
        "VALUES (?,?,?,?,?)",
        (str(as_of), symbol, stage, reason_code, detail))


def get_quarantine(conn, as_of: str) -> pd.DataFrame:
    return pd.read_sql_query(
        "SELECT symbol, stage, reason_code, detail FROM quarantine "
        "WHERE as_of = ? ORDER BY stage, reason_code, symbol",
        conn, params=[str(as_of)])


# ----------------------------------------------------------------------------
# Manual exclusions (Stage 3) и Rule Admission
# ----------------------------------------------------------------------------

def add_manual_exclusion(conn, symbol: str, excluded_at: str,
                         reason_code: str, note: str = ""):
    if reason_code not in config.MANUAL_REASON_CODES:
        raise ValueError(f"Код причины вне закрытого списка: {reason_code}")
    conn.execute(
        "INSERT OR REPLACE INTO manual_exclusions VALUES (?,?,?,?)",
        (symbol, str(excluded_at), reason_code, note))
    conn.commit()


def get_manual_exclusions(conn) -> pd.DataFrame:
    return pd.read_sql_query(
        "SELECT symbol, excluded_at, reason_code, note FROM manual_exclusions "
        "ORDER BY excluded_at DESC, symbol", conn)


def add_rule_admission(conn, row: dict):
    conn.execute(
        """INSERT OR REPLACE INTO rule_admission
           (rule_name, tested_at, hypothesis, prediction, statistic,
            k_tests, observed, noise_median, verdict)
           VALUES (:rule_name, :tested_at, :hypothesis, :prediction,
                   :statistic, :k_tests, :observed, :noise_median, :verdict)""",
        row)
    conn.commit()


def get_rule_admissions(conn) -> pd.DataFrame:
    return pd.read_sql_query(
        "SELECT * FROM rule_admission ORDER BY tested_at DESC, rule_name", conn)
