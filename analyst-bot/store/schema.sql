-- FR-6. Схема хранилища analyst-bot. Append-only факты, point-in-time.
-- Все DDL идемпотентны (IF NOT EXISTS): init можно звать при каждом старте.

CREATE TABLE IF NOT EXISTS universe_snapshot (
    snapshot_date DATE NOT NULL,
    symbol TEXT NOT NULL,
    exchange TEXT,
    security_name TEXT,
    is_etf INTEGER,
    test_issue INTEGER,
    financial_status TEXT,
    PRIMARY KEY (snapshot_date, symbol)
);

CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL,
    date DATE NOT NULL,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (symbol, date)
);

-- Фундаментал: filing_date в первичном ключе НАМЕРЕННО.
-- Restatement не перезаписывает строку, а добавляет новую.
-- period_start в PK: XBRL отдаёт один period_end в нескольких длительностях
-- (3мес квартал, 6/9мес YTD, FY). Без start они сталкиваются по ключу и
-- 3-месячный квартал теряется. start различает длительность потока.
CREATE TABLE IF NOT EXISTS fundamentals (
    ticker TEXT NOT NULL,
    cik TEXT,
    metric TEXT NOT NULL,
    period_start DATE,
    period_end DATE NOT NULL,
    fiscal_period TEXT,
    filing_date DATE NOT NULL,
    value REAL,
    unit TEXT,
    xbrl_tag TEXT,
    source TEXT,
    ingested_at TIMESTAMP,
    PRIMARY KEY (ticker, metric, period_start, period_end, filing_date)
);

-- features.category: CHECK на уровне БД. Функция отбора читает ТОЛЬКО
-- WHERE category='selective' — забыть невозможно по конструкции.
CREATE TABLE IF NOT EXISTS features (
    symbol TEXT NOT NULL,
    as_of DATE NOT NULL,
    name TEXT NOT NULL,
    value REAL,
    category TEXT NOT NULL CHECK (category IN ('selective','descriptive')),
    PRIMARY KEY (symbol, as_of, name)
);

CREATE TABLE IF NOT EXISTS quarantine (
    as_of DATE,
    symbol TEXT,
    stage TEXT,
    reason_code TEXT,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS manual_exclusions (
    symbol TEXT,
    excluded_at DATE,
    reason_code TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (symbol, excluded_at)
);

CREATE TABLE IF NOT EXISTS rule_admission (
    rule_name TEXT,
    tested_at DATE,
    hypothesis TEXT,
    prediction TEXT,
    statistic TEXT,
    k_tests INTEGER,
    observed REAL,
    noise_median REAL,
    verdict TEXT CHECK (verdict IN ('pass','fail','undetermined')),
    PRIMARY KEY (rule_name, tested_at)
);

-- Справочник бумаги: CIK + SIC-сектор (источник: EDGAR submissions).
-- Не "факт", а кэшируемый справочник; допускается upsert.
CREATE TABLE IF NOT EXISTS security_meta (
    symbol TEXT PRIMARY KEY,
    cik TEXT,
    sic TEXT,
    sic_description TEXT,
    sector TEXT,
    as_of DATE
);

CREATE INDEX IF NOT EXISTS idx_bars_date ON bars(date);
CREATE INDEX IF NOT EXISTS idx_features_asof ON features(as_of);
CREATE INDEX IF NOT EXISTS idx_fund_ticker ON fundamentals(ticker, metric, period_end);
CREATE INDEX IF NOT EXISTS idx_quarantine_asof ON quarantine(as_of);
