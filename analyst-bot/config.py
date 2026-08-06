# -*- coding: utf-8 -*-
"""
Конфигурация analyst-bot. ЕДИНСТВЕННОЕ место для порогов, окон и путей (NFR-5).

Правило NFR-9: ни один вычислительный модуль не вызывает datetime.now().
Дата as_of передаётся сверху (run_daily.py — единственная граница, где
определяется "сегодня").
"""
from pathlib import Path

# ----------------------------------------------------------------------------
# Пути
# ----------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = DATA_DIR / "facts.sqlite"
UNIVERSE_DIR = DATA_DIR / "universe"
UNIVERSE_RAW_DIR = UNIVERSE_DIR / "raw"
REPORTS_DIR = DATA_DIR / "reports"
MANUAL_DIR = DATA_DIR / "manual"
VALIDATION_DIR = DATA_DIR / "validation"
LOGS_DIR = DATA_DIR / "logs"

ALPACA_ENV_FILE = ROOT.parent / "alpaca.env"   # ключи Alpaca (paper)

# ----------------------------------------------------------------------------
# FR-1. Архив списков тикеров (сырые файлы, без парсинга)
# ----------------------------------------------------------------------------
LISTING_SOURCES = {
    "nasdaqlisted": "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt",
    "otherlisted": "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt",
}
DOWNLOAD_RETRIES = 5           # соединение нестабильное — повторы обязательны
DOWNLOAD_TIMEOUT_SEC = 60

# ----------------------------------------------------------------------------
# Stage 0. Universe
# ----------------------------------------------------------------------------
# Порог ликвидности: median(close*volume, 20d). В спеке помечен как открытый
# вопрос; стартовое значение — $2 млн/день (ASBN-урок: из позиции нельзя выйти).
LIQUIDITY_MIN_MEDIAN_DOLLAR_VOLUME = 2_000_000.0
MIN_HISTORY_TRADING_DAYS = 500          # < 500 баров -> карантин insufficient_history

# Режим разработки: ограничение размера вселенной для быстрых прогонов.
# None = полная вселенная (боевой режим, NFR-1: 1500 тикеров <= 15 минут).
DEV_UNIVERSE_LIMIT = None

# Тикеры, всегда включаемые в прогон (портфель + учебная корзина Дней 22-23).
FORCE_INCLUDE = [
    "NVDA", "SPY", "QQQ", "GLD", "BIL",            # книга paper-бота
    "ICLN", "INTC", "IWM", "KO", "SLVP", "XOM",    # корзина курса
    "AAPL", "MSFT", "AMD",
]

# Этапы прогона (выключенное = пропущено с пометкой в отчёте, не ошибка)
FETCH_SECTORS = True          # сектор по SIC из EDGAR submissions (кэшируется)
FETCH_FUNDAMENTALS = True     # M6: полный EDGAR-блок (Stage 2a/2b по вселенной)
INCLUDE_DELISTED = False      # Alpaca inactive assets во вселенную (борьба с
                              # survivorship bias; включить после созревания архива)

# ----------------------------------------------------------------------------
# FR-3. Адаптер цен (Alpaca)
# ----------------------------------------------------------------------------
BARS_BATCH_SIZE = 200                   # символов в одном запросе
BARS_BATCH_RETRIES = 4                  # повторов батча на сетевых обрывах
# Докачка: пропускаем символ, только если его last_bar УЖЕ дошёл до as_of
# (0 = точное совпадение). Делает прогон возобновляемым после обрыва связи,
# но НЕ мешает ежедневному обновлению: как только as_of сдвигается на новый
# торговый день, все символы снова качаются.
# ВНИМАНИЕ: значение > 0 приводит к отчёту, помеченному свежей датой, но
# посчитанному на старых ценах. Не увеличивать без веской причины.
BARS_RESUME_SKIP_IF_FRESH_DAYS = 0
# Календарных дней истории. 756 торговых (3 года, downside_corr) + 252 forward
# для Filter Validation + буфер выходных => ~6.5 лет.
BARS_HISTORY_CALENDAR_DAYS = 2400

# ----------------------------------------------------------------------------
# FR-4. Адаптер EDGAR
# ----------------------------------------------------------------------------
EDGAR_USER_AGENT = "analyst-bot rahymstar13@gmail.com"
# Ручные оверрайды ticker->CIK: SEC company_tickers.json иногда мапит тикер на
# новый пустой CIK, тогда как история подаётся под старым (ловушка merged/
# renamed из spec, ключ = CIK, не тикер). Проверять на data.sec.gov.
EDGAR_CIK_OVERRIDES = {
    "XOM": 34088,          # Exxon Mobil (map даёт 2115436 с 0 фактов)
}
EDGAR_RATE_LIMIT_SEC = 0.15             # <= ~7 запросов/сек (лимит SEC ~10/с)
EDGAR_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
EDGAR_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:0>10}.json"
EDGAR_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:0>10}.json"

# ----------------------------------------------------------------------------
# FR-5. Кэш (3-tier: fresh -> live -> stale -> RuntimeError)
# ----------------------------------------------------------------------------
CACHE_TTL_HOURS = {
    "listing": 20,          # списки тикеров обновляются раз в день
    "edgar_facts": 24,
    "edgar_tickers": 24 * 7,
    "edgar_submissions": 24 * 30,   # SIC-код компании меняется редко
}

# ----------------------------------------------------------------------------
# Stage 1. Метрики тихости (только OHLCV)
# ----------------------------------------------------------------------------
TRADING_DAYS_PER_YEAR = 252
ANN_VOL_WINDOW = 252                    # ann_vol
VOL_STABILITY_QUARTERS = 8              # vol_stability: 8 календарных кварталов
VOL_STABILITY_MIN_DAYS_PER_Q = 30       # квартал с < 30 барами не считается
DOWNSIDE_CORR_WINDOW = 756              # 3 года торговых дней
DOWNSIDE_DECILE = 0.10                  # худший дециль дней якоря
DOWNSIDE_MIN_OBS = 40                   # меньше наблюдений -> NaN + карантин
GAP_WINDOW = 252                        # gap_max
TAIL_WINDOW = 252                       # tail_count_4sigma
TAIL_SIGMA = 4.0
DOLLAR_VOLUME_WINDOW = 20               # median_dollar_volume_20d

STAGE1_METRICS = [
    "ann_vol", "vol_stability", "downside_corr_nvda",
    "downside_corr_port", "gap_max", "tail_count_4sigma",
]
# Направление: -1 = ниже -> тише/лучше. Все шесть метрик "ниже = лучше".
STAGE1_DIRECTION = {m: -1 for m in STAGE1_METRICS}
# Минимум непустых метрик, чтобы тикер получил quiet_score.
MIN_STAGE1_METRICS_FOR_SCORE = 4
# Порог "две метрики — одна ось" в матрице корреляций 6x6.
METRIC_CORR_DUPLICATE_THRESHOLD = 0.8

# --- Две корзины (барбелл): тихая (core) vs активная (satellite) ---
# Тихая корзина требует ДВУХ условий сразу:
#   1) верхние QUIET_BASKET_TOP_PCT по quiet_score — структурная спокойность
#      ОТНОСИТЕЛЬНО СЕКТОРА;
#   2) абсолютный потолок годовой волы QUIET_BASKET_MAX_ANN_VOL.
# Только (1) недостаточно: quiet_score — перцентиль внутри сектора, поэтому
# самый спокойный из бешеного сектора (LCID 80% волы, NB 100%) получал высокий
# score и попадал в "тихие". Абсолютный порог режет это независимо от сектора.
QUIET_BASKET_TOP_PCT = 0.20
QUIET_BASKET_MAX_ANN_VOL = 0.30
# ETF вне корзин: корзины строятся только из отдельных акций (у ETF нет бизнеса
# для Stage 2, а кэш-подобные ETF механически занимали бы верх тихой корзины).
# basket=None, в UI показываются отдельным фильтром.
QUIET_BASKET_EXCLUDE_ETF = True

# Якорь downside-корреляции (62% книги — NVDA).
DOWNSIDE_ANCHOR = "NVDA"
# Портфель для downside_corr_port: текущая книга paper-бота, равные веса
# пересчитывать не надо — веса заданы явно. Обновлять руками при изменении книги.
PORTFOLIO_WEIGHTS = {
    "SPY": 0.40, "QQQ": 0.15, "GLD": 0.10, "BIL": 0.15, "NVDA": 0.20,
}

# ----------------------------------------------------------------------------
# Stage 2c. Описательные price-статистики (descriptive, НЕ отбирают)
# ----------------------------------------------------------------------------
DESCRIPTIVE_WINDOW = 756                # 3 года
EFF_RATIO_WINDOW = 60                   # роллинг-окно eff_ratio (на log-ценах)
DESCRIPTIVE_METRICS = [
    "sharpe_3y", "max_dd_3y", "ulcer_index",
    "autocorr1", "autocorr5", "eff_ratio_60d_median",
]

# ----------------------------------------------------------------------------
# Stage 3. Ручные исключения — закрытый список кодов причин
# ----------------------------------------------------------------------------
MANUAL_REASON_CODES = [
    "PENDING_LITIGATION", "REGULATORY_RISK", "ACCOUNTING_DOUBT",
    "DONT_UNDERSTAND_BUSINESS", "CONCENTRATION_OVERLAP", "DATA_LOOKS_WRONG",
]

# ----------------------------------------------------------------------------
# Карантин — закрытый список кодов (NFR-4)
# ----------------------------------------------------------------------------
QUARANTINE_REASON_CODES = [
    "TEST_ISSUE",            # Test Issue == 'Y' в снапшоте
    "INSTRUMENT_TYPE",       # варрант / юнит / право / преф
    "NO_BARS",               # Alpaca не вернул баров
    "INSUFFICIENT_HISTORY",  # < MIN_HISTORY_TRADING_DAYS баров
    "ILLIQUID",              # median dollar volume ниже порога
    "METRIC_NAN",            # метрика не посчиталась (окно неполное и т.п.)
    "INCOMPLETE_STAGE1",     # < MIN_STAGE1_METRICS_FOR_SCORE метрик
    "NO_FUNDAMENTAL_COVERAGE",  # KZ и прочие не-SEC-филеры
    "EDGAR_NO_CIK",          # тикер не найден в маппинге SEC
    "DATA_ERROR",            # прочие ошибки данных (детали в detail)
]

# ----------------------------------------------------------------------------
# Stage 4. Бэктест стратегии (порядок реализации, шаг 8)
# ----------------------------------------------------------------------------
# Наборы параметров m: тестируется k тикеров × m наборов. k*m идёт в поправку
# на множественную проверку (медиана max|t| при шуме).
STAGE4_STRATEGIES = [
    {"kind": "sma", "fast": 20, "slow": 50},
    {"kind": "sma", "fast": 50, "slow": 200},
    {"kind": "macd", "fast": 12, "slow": 26, "signal": 9},
]
STAGE4_BACKTEST_DAYS = 756          # 3 года торговых дней на бэктест
STAGE4_COST_BPS = 5.0               # транзакционные издержки на сделку (5 б.п.)
STAGE4_ANN_FACTOR = 252
# Порог pass объявляется тут, ДО запуска. Барьер pass — 95-й перцентиль
# распределения max|t| при шуме для k*m тестов (НЕ медиана: медиана = 50-й
# перцентиль, шум проходил бы её в половине случаев). Ниже медианы = fail,
# между медианой и 95-м перцентилем = undetermined.
STAGE4_PASS_NOISE_PCTL = 0.95

# ----------------------------------------------------------------------------
# Filter Validation (FR-14)
# ----------------------------------------------------------------------------
FV_N_RANDOM = 1000                      # случайных подвыборок
FV_FORWARD_DAYS = 252                   # forward-окно 12 месяцев
FV_TOP_DECILE = 0.10
FV_RANDOM_SEED = 20260723               # фиксированный seed -> воспроизводимость
FV_PASS_PERCENTILE = 5.0                # топ-дециль ниже 5-го перцентиля -> pass (вола)
# Вопрос B (доходность): пороги объявлены ЗАРАНЕЕ, до просмотра результатов.
FV_RETURN_FAIL_PCTL = 25.0              # ниже 25-го перцентиля случайных -> fail
FV_RETURN_PASS_PCTL = 50.0              # не ниже медианы случайных -> pass

# ----------------------------------------------------------------------------
# FR-16. Веб-сервер
# ----------------------------------------------------------------------------
WEB_HOST = "127.0.0.1"                  # только localhost, без 0.0.0.0
WEB_PORT = 8899
REPORT_STALE_RED_TRADING_DAYS = 2       # data_as_of старше 2 торг. дней -> красный
UI_REVIEW_QUEUE_SIZE = 40               # UI-7: топ-N по quiet_score на отсмотр

# ----------------------------------------------------------------------------
# Логи (NFR-6)
# ----------------------------------------------------------------------------
LOG_LEVEL = "INFO"

# Точность чисел в JSON-отчёте: фиксированное округление — часть контракта
# идемпотентности (NFR-2), а не косметика.
REPORT_FLOAT_DECIMALS = 6
