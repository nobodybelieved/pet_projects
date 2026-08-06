# -*- coding: utf-8 -*-
"""
Точка входа полного дневного прогона analyst-bot.

    python run_daily.py [--as-of YYYY-MM-DD] [--skip-fetch]

Единственное место, где определяется "сегодня" (NFR-9): всё ниже по стеку
получает as_of параметром. --skip-fetch = пересчёт на уже загруженных барах
(для проверки идемпотентности NFR-2).

Аналитик НЕ отправляет ордера. Никогда. Ордерных клиентов в проекте нет (NFR-8).
"""
import argparse
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config
from store import facts
from universe import build as ubuild
from universe import snapshot as usnapshot
from adapters import prices_alpaca
from features import price as fprice
from features.descriptive import compute_descriptive
from features.fundamental import compute_fundamental_block
from scoring.quiet_score import compute_quiet_score, metric_diagnostics
from validation import filter_validation as fv
from report import publish

log = logging.getLogger("run_daily")


def _setup_logging(as_of: str):
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=config.LOG_LEVEL,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.FileHandler(config.LOGS_DIR / f"run_{as_of}.log",
                                encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )


def basket_symbols() -> set:
    """Символы текущей корзины (всё, что получило quiet_rank в последнем
    отчёте). Пусто, если отчёта ещё нет."""
    rep = publish.latest_report()
    if not rep:
        return set()
    return {t["ticker"] for t in rep["tickers"]
            if t["stage1"].get("quiet_rank") is not None}


def run(as_of: str, skip_fetch: bool = False, scope: str = "basket") -> Path:
    _setup_logging(as_of)
    log.info("=== Прогон analyst-bot, as_of=%s, scope=%s ===", as_of, scope)
    conn = facts.get_conn()
    facts.clear_quarantine(conn, as_of)
    adapters_status = {}

    # ---------------- Stage 0: вселенная из архива -------------------------
    universe_df, funnel, snap_date = ubuild.build_universe(conn, as_of)
    log.info("Вселенная из снапшота %s: %d тикеров после фильтров типа",
             snap_date, len(universe_df))

    symbols = sorted(set(universe_df["symbol"])
                     | set(config.FORCE_INCLUDE)
                     | set(config.PORTFOLIO_WEIGHTS)
                     | {config.DOWNSIDE_ANCHOR})

    # ---------------- Бары ---------------------------------------------------
    if skip_fetch:
        adapters_status["alpaca"] = "skipped (--skip-fetch)"
    else:
        # scope=basket: качаем только текущую корзину (+ якорь и книгу).
        # Быстро (минуты вместо часа), но имена ВНЕ корзины остаются на старых
        # ценах — их метрики считаются по устаревшему окну. Полный скан рынка
        # (scope=full) обновляет всех и позволяет новым именам войти в корзину.
        fetch_pool = symbols
        basket = basket_symbols() if scope == "basket" else set()
        if scope == "basket" and basket:
            keep = (basket | set(config.FORCE_INCLUDE)
                    | set(config.PORTFOLIO_WEIGHTS) | {config.DOWNSIDE_ANCHOR})
            fetch_pool = [s for s in symbols if s in keep]
            log.info("scope=basket: качаю только корзину — %d из %d символов",
                     len(fetch_pool), len(symbols))
        elif scope == "basket":
            log.info("scope=basket, но отчёта ещё нет — качаю всех")

        # Докачка: не перекачиваем символы, чьи бары уже дошли до as_of.
        # Делает прогон возобновляемым после обрыва соединения.
        fresh_cut = (pd.Timestamp(as_of)
                     - pd.Timedelta(days=config.BARS_RESUME_SKIP_IF_FRESH_DAYS))
        cov = facts.bars_coverage(conn)
        fresh = set(cov[pd.to_datetime(cov["last_bar"]) >= fresh_cut]["symbol"]) \
            if not cov.empty else set()
        to_fetch = [s for s in fetch_pool if s not in fresh]
        log.info("Докачка: %d символов уже свежие, качаю %d из %d",
                 len(fetch_pool) - len(to_fetch), len(to_fetch), len(fetch_pool))
        if to_fetch:
            bars_new, missing = prices_alpaca.fetch_daily_bars(to_fetch, as_of)
            n_rows = facts.insert_bars(conn, bars_new)
        else:
            missing, n_rows = [], 0
        adapters_status["alpaca"] = (
            f"scope={scope}: {len(to_fetch) - len(missing)}/{len(to_fetch)} докачано "
            f"(+{n_rows} строк), {len(fresh)} уже свежих")
        for s in missing:
            if s in set(universe_df["symbol"]):
                facts.add_quarantine(conn, as_of, s, "stage0", "NO_BARS", "")
        conn.commit()

    bars = facts.get_bars(conn, symbols, as_of=as_of)
    if bars.empty:
        raise RuntimeError("В БД нет баров — fail-loud (инвариант 3)")
    have_bars = sorted(set(bars.index.get_level_values("symbol")))

    in_universe = [s for s in universe_df["symbol"] if s in set(have_bars)]
    n_in = len(universe_df)
    funnel.append({"step": "bars_available", "in": n_in,
                   "out": len(in_universe), "dropped": n_in - len(in_universe),
                   "top_reasons": [["NO_BARS", n_in - len(in_universe)]]})

    # ---------------- Гейты: история и ликвидность -------------------------
    counts = bars.groupby(level="symbol").size()
    enough_hist = counts[counts >= config.MIN_HISTORY_TRADING_DAYS].index
    survivors = [s for s in in_universe if s in enough_hist]
    for s in in_universe:
        if s not in set(survivors):
            facts.add_quarantine(conn, as_of, s, "stage0",
                                 "INSUFFICIENT_HISTORY",
                                 f"{int(counts.get(s, 0))} баров")
    funnel.append({"step": "min_history", "in": len(in_universe),
                   "out": len(survivors),
                   "dropped": len(in_universe) - len(survivors),
                   "top_reasons": [["INSUFFICIENT_HISTORY",
                                    len(in_universe) - len(survivors)]]})

    dv = bars["close"].mul(bars["volume"]).groupby(level="symbol") \
        .apply(lambda s: s.tail(config.DOLLAR_VOLUME_WINDOW).median())
    n_in = len(survivors)
    liquid = [s for s in survivors
              if dv.get(s, 0) >= config.LIQUIDITY_MIN_MEDIAN_DOLLAR_VOLUME]
    for s in survivors:
        if s not in set(liquid):
            facts.add_quarantine(conn, as_of, s, "stage0", "ILLIQUID",
                                 f"median_dv={dv.get(s, 0):.0f}")
    funnel.append({"step": "liquidity", "in": n_in, "out": len(liquid),
                   "dropped": n_in - len(liquid),
                   "top_reasons": [["ILLIQUID", n_in - len(liquid)]]})
    conn.commit()

    # ---------------- Сектора (EDGAR submissions, кэшируется) --------------
    from adapters import fundamentals_edgar as edgar
    umap = universe_df.set_index("symbol")
    known_sectors = facts.get_sectors(conn)
    meta_rows = []
    no_fund_coverage = set()
    if config.FETCH_SECTORS:
        try:
            cik_map = edgar.ticker_cik_map()
            adapters_status["edgar"] = "tickers map ok"
        except Exception as e:  # noqa: BLE001
            log.error("EDGAR ticker map: %s", e)
            cik_map = {}
            adapters_status["edgar"] = f"fail: {e}"
        for s in liquid:
            # UNKNOWN не считается «известным»: мог залипнуть при обрыве связи,
            # пере-запрашиваем при докачке. ETF/реальный сектор — пропускаем.
            if known_sectors.get(s) not in (None, "UNKNOWN"):
                continue
            if s in umap.index and umap.loc[s, "is_etf"] == 1:
                meta_rows.append({"symbol": s, "cik": None, "sic": None,
                                  "sic_description": None, "sector": "ETF",
                                  "as_of": as_of})
                continue
            cik = cik_map.get(s)
            if cik is None:
                no_fund_coverage.add(s)
                meta_rows.append({"symbol": s, "cik": None, "sic": None,
                                  "sic_description": None, "sector": "UNKNOWN",
                                  "as_of": as_of})
                continue
            meta_rows.append(edgar.fetch_security_meta(s, cik, as_of))
        if meta_rows:
            facts.upsert_security_meta(conn, meta_rows)
    else:
        adapters_status["edgar"] = "skipped (FETCH_SECTORS=False)"
    sectors = pd.Series(facts.get_sectors(conn))

    # ---------------- Stage 1 + Stage 2c ------------------------------------
    anchor_ret = None
    if config.DOWNSIDE_ANCHOR in set(have_bars):
        anchor_ret = fprice.log_returns(
            bars.xs(config.DOWNSIDE_ANCHOR, level="symbol")["close"])
    port_ret = fprice.portfolio_returns(bars, config.PORTFOLIO_WEIGHTS)

    bars_l = bars[bars.index.get_level_values("symbol").isin(liquid)]
    stage1 = fprice.compute_stage1(bars_l, anchor_ret, port_ret)
    desc = compute_descriptive(bars_l)

    for sym, row in stage1[config.STAGE1_METRICS].iterrows():
        for m, v in row.items():
            if pd.isna(v):
                facts.add_quarantine(conn, as_of, sym, "stage1", "METRIC_NAN", m)
    for sym, row in desc.iterrows():
        for m, v in row.items():
            if pd.isna(v):
                facts.add_quarantine(conn, as_of, sym, "stage2c", "METRIC_NAN", m)

    scored = compute_quiet_score(stage1, sectors)
    n_scored = int(scored["quiet_score"].notna().sum())
    for sym in scored.index[scored["quiet_score"].isna()]:
        facts.add_quarantine(conn, as_of, sym, "stage1", "INCOMPLETE_STAGE1",
                             f"метрик: {int(scored.loc[sym, 'n_metrics'])}")
    funnel.append({"step": "scored", "in": len(liquid), "out": n_scored,
                   "dropped": len(liquid) - n_scored,
                   "top_reasons": [["INCOMPLETE_STAGE1",
                                    len(liquid) - n_scored]]})
    conn.commit()

    # ---------------- Две корзины: тихая (core) vs активная (satellite) -----
    # Тихая = верхние QUIET_BASKET_TOP_PCT по quiet_score (спокойность
    # относительно сектора) И ann_vol < QUIET_BASKET_MAX_ANN_VOL (абсолютный
    # потолок). Без второго условия самый спокойный из бешеного сектора
    # (LCID 80% волы) попадал в "тихие" — секторный перцентиль этого не ловит.
    # ETF вне корзин (basket=None): у них нет бизнеса, а кэш-подобные ETF
    # механически занимали бы верх тихой корзины.
    etf_syms = set()
    if config.QUIET_BASKET_EXCLUDE_ETF and not umap.empty:
        etf_syms = set(umap.index[umap["is_etf"] == 1])
    eligible = [s for s in scored.index
                if pd.notna(scored.loc[s, "quiet_score"]) and s not in etf_syms]
    basket_cut = (scored.loc[eligible, "quiet_score"]
                  .quantile(1.0 - config.QUIET_BASKET_TOP_PCT)
                  if eligible else None)
    basket = {}
    for sym in scored.index:
        qs = scored.loc[sym, "quiet_score"]
        if pd.isna(qs) or sym in etf_syms:
            basket[sym] = None                       # ETF и без score — вне корзин
            continue
        av = stage1.loc[sym, "ann_vol"] if sym in stage1.index else None
        quiet_enough = (qs >= basket_cut
                        and av is not None and pd.notna(av)
                        and av < config.QUIET_BASKET_MAX_ANN_VOL)
        basket[sym] = "quiet" if quiet_enough else "active"
    n_quiet = sum(v == "quiet" for v in basket.values())
    n_active = sum(v == "active" for v in basket.values())
    log.info("Корзины: тихая=%d, активная=%d, вне корзин (ETF/без score)=%d "
             "(порог score=%.4f, потолок ann_vol=%.0f%%)",
             n_quiet, n_active, len(basket) - n_quiet - n_active,
             basket_cut or 0, config.QUIET_BASKET_MAX_ANN_VOL * 100)

    # ---------------- Категория Stage 1: решает Filter Validation ----------
    val = fv.latest_result()
    stage1_selective = bool(val and val.get("verdicts", {}).get("vol_test") == "pass")
    stage1_cat = "selective" if stage1_selective else "descriptive"
    log.info("Stage 1 category=%s (Filter Validation: %s)", stage1_cat,
             val["verdicts"] if val else "ещё не проводилась")

    # ---------------- Диагностика метрик (UI-5, NFR-7) ---------------------
    prev_stage1 = None
    prev_dates = [d for d in facts.feature_dates(conn) if d < str(as_of)]
    if prev_dates:
        prev_feat = facts.get_features(conn, prev_dates[-1])
        if not prev_feat.empty:
            prev_stage1 = prev_feat.pivot_table(
                index="symbol", columns="name", values="value", aggfunc="first")
    diagnostics = metric_diagnostics(stage1, prev_stage1)

    # ---------------- Запись features ---------------------------------------
    feat_records = []
    for sym in stage1.index:
        for m in config.STAGE1_METRICS:
            v = stage1.loc[sym, m]
            feat_records.append((sym, m, None if pd.isna(v) else float(v),
                                 stage1_cat))
        mdv = stage1.loc[sym, "median_dollar_volume_20d"]
        feat_records.append((sym, "median_dollar_volume_20d",
                             None if pd.isna(mdv) else float(mdv),
                             "descriptive"))
        qs = scored.loc[sym, "quiet_score"]
        qr = scored.loc[sym, "quiet_rank"]
        feat_records.append((sym, "quiet_score",
                             None if pd.isna(qs) else float(qs), stage1_cat))
        feat_records.append((sym, "quiet_rank",
                             None if pd.isna(qr) else float(qr), stage1_cat))
    for sym in desc.index:
        for m in config.DESCRIPTIVE_METRICS:
            v = desc.loc[sym, m]
            feat_records.append((sym, m, None if pd.isna(v) else float(v),
                                 "descriptive"))
    facts.replace_features(conn, as_of, feat_records)

    # ---------------- Stage 2a/2b (из того, что есть в БД) ------------------
    if config.FETCH_FUNDAMENTALS:
        try:
            cik_map = edgar.ticker_cik_map()
            for s in liquid:
                if s in no_fund_coverage or (
                        s in umap.index and umap.loc[s, "is_etf"] == 1):
                    continue
                cik = cik_map.get(s)
                if cik is None:
                    continue
                try:
                    rows = edgar.fetch_fundamentals(s, cik, as_of)
                    facts.insert_fundamentals(conn, rows)
                except Exception as e:  # noqa: BLE001
                    facts.add_quarantine(conn, as_of, s, "stage2", "DATA_ERROR",
                                         f"edgar: {e}")
            adapters_status["edgar_fundamentals"] = "fetched"
        except Exception as e:  # noqa: BLE001
            adapters_status["edgar_fundamentals"] = f"fail: {e}"
    else:
        adapters_status["edgar_fundamentals"] = "skipped (FETCH_FUNDAMENTALS=False)"

    last_close = bars_l["close"].groupby(level="symbol").last()

    # ---------------- Stage 3: ручные исключения ---------------------------
    manual = facts.get_manual_exclusions(conn)
    excluded_map = {}
    if not manual.empty:
        for _, r in manual.iterrows():
            excluded_map.setdefault(r["symbol"], r["reason_code"])

    # ---------------- Stage 4: подхватываем последний бэктест --------------
    from run_stage4 import latest_result as latest_stage4
    s4 = latest_stage4()
    s4_by_ticker = {}
    s4_summary = None
    if s4:
        s4_summary = {
            "as_of": s4["as_of"],
            "before_verdict": s4["before_stage3"]["verdict"],
            "after_verdict": s4["after_stage3"]["verdict"],
            "k_times_m": s4["before_stage3"]["k_times_m"],
            "observed_max_abs_t": s4["before_stage3"]["observed_max_abs_t"],
            "noise_median_max_abs_t": s4["before_stage3"]["noise_median_max_abs_t"],
            "n_excluded_by_stage3": s4["hand_contribution"]["n_excluded_by_stage3"],
        }
        # первая стратегия из набора — репрезентативные поля per-ticker
        first_strat = s4["strategies"][0] if s4["strategies"] else None
        for sym, sres in s4["before_stage3"]["per_ticker"].items():
            r0 = sres.get(first_strat, {}) if first_strat else {}
            s4_by_ticker[sym] = {
                "tested": True, "strategy": first_strat,
                "sma_mult": r0.get("strat_mult"), "bh_mult": r0.get("bh_mult"),
                "signal_edge": r0.get("signal_edge"),
                "t_stat": r0.get("t_stat"), "std_ratio": r0.get("std_ratio"),
                "cost_adjusted_mult": r0.get("cost_adjusted_mult"),
            }

    # ---------------- Сборка записей тикеров -------------------------------
    tickers = []
    for sym in sorted(stage1.index):
        srow = stage1.loc[sym]
        qrow = scored.loc[sym]
        fund_df = facts.fundamentals_as_of(conn, sym, as_of)
        fund_block = compute_fundamental_block(
            fund_df, float(last_close.get(sym)) if sym in last_close else None)
        no_cov = (fund_block["fundamentals"] is None
                  and (sym in no_fund_coverage
                       or sectors.get(sym) in ("UNKNOWN", "ETF")))
        rec = {
            "ticker": sym,
            "sector": sectors.get(sym, "UNKNOWN"),
            "exchange": umap.loc[sym, "exchange"] if sym in umap.index else None,
            "is_etf": bool(umap.loc[sym, "is_etf"]) if sym in umap.index else False,
            "financially_deficient": bool(umap.loc[sym, "financially_deficient"])
                if sym in umap.index else False,
            "no_fundamental_coverage": bool(no_cov),
            "stage1_category": stage1_cat,
            "stage1": {
                "quiet_score": qrow["quiet_score"],
                "quiet_rank": qrow["quiet_rank"],
                **{m: srow[m] for m in config.STAGE1_METRICS},
                "median_dollar_volume_20d": srow["median_dollar_volume_20d"],
                "pct": {m: qrow.get(f"pct_{m}") for m in config.STAGE1_METRICS},
            },
            "stage2": {
                "fundamentals": fund_block["fundamentals"],
                "leverage": fund_block["leverage"],
                "descriptive": {m: desc.loc[sym, m] if sym in desc.index else None
                                for m in config.DESCRIPTIVE_METRICS},
                "gates_failed": fund_block["gates_failed"],
            },
            "basket": basket.get(sym),
            "stage3": {"excluded": sym in excluded_map,
                       "reason_code": excluded_map.get(sym)},
            "stage4": s4_by_ticker.get(sym, {"tested": False}),
            "data_completeness": qrow["data_completeness"],
        }
        tickers.append(rec)

    # ---------------- Universe CSV (Stage 0 выход) --------------------------
    config.UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)
    cov = facts.bars_coverage(conn).set_index("symbol")
    month = str(as_of)[:7]
    ucsv = config.UNIVERSE_DIR / f"universe_{month}.csv"
    meta_df = pd.read_sql_query(
        "SELECT symbol, cik, sector FROM security_meta", conn).set_index("symbol")
    with open(ucsv, "w", newline="", encoding="utf-8") as f:
        import csv as _csv
        w = _csv.writer(f)
        w.writerow(["ticker", "cik", "sector", "list_date", "delist_date",
                    "first_bar", "last_bar"])
        for s in sorted(liquid):
            w.writerow([
                s,
                meta_df.loc[s, "cik"] if s in meta_df.index else None,
                meta_df.loc[s, "sector"] if s in meta_df.index else "UNKNOWN",
                snap_date, "",  # архив только начал копиться — см. contaminated
                cov.loc[s, "first_bar"] if s in cov.index else None,
                cov.loc[s, "last_bar"] if s in cov.index else None,
            ])

    # ---------------- Отчёт --------------------------------------------------
    arch_start = ubuild.archive_start_date()
    history_start = (pd.Timestamp(as_of)
                     - pd.Timedelta(days=config.BARS_HISTORY_CALENDAR_DAYS))
    contaminated = (arch_start is None
                    or pd.Timestamp(arch_start) > history_start)

    val_summary = None
    if val:
        val_summary = {"as_of": val["as_of"], **val["verdicts"]}

    quarantine_df = facts.get_quarantine(conn, as_of)
    universe_info = {
        "source": f"nasdaqtrader archive {snap_date}",
        "size_in": int(funnel[0]["in"]),
        "size_after_liquidity": len(liquid),
        "dev_limit": config.DEV_UNIVERSE_LIMIT,
        "quarantine_total": int(len(quarantine_df)),
    }
    report = publish.build_report(
        as_of, universe_info, funnel, tickers, diagnostics, val_summary,
        adapters_status, contaminated, stage4_summary=s4_summary)
    path = publish.write_report(report, as_of)
    publish.write_quarantine_csv(quarantine_df, as_of)
    log.info("Отчёт: %s (%d тикеров, %d в карантине)", path, len(tickers),
             len(quarantine_df))
    conn.close()
    return path


def main():
    from datetime import date, timedelta  # граница NFR-9
    p = argparse.ArgumentParser()
    p.add_argument("--as-of", default=None, help="YYYY-MM-DD; по умолчанию "
                   "последний завершённый торговый день США")
    p.add_argument("--skip-fetch", action="store_true",
                   help="не ходить в API, пересчитать на данных из БД")
    p.add_argument("--no-snapshot", action="store_true")
    p.add_argument("--scope", choices=["basket", "full"], default="basket",
                   help="basket (по умолчанию): качать только текущую корзину, "
                        "быстро; full: пересканировать весь рынок (~1 час), "
                        "новые имена смогут войти в корзину")
    a = p.parse_args()

    if a.as_of:
        as_of = a.as_of
    else:
        d = date.today() - timedelta(days=1)
        while d.weekday() >= 5:          # Сб/Вс -> назад к пятнице
            d -= timedelta(days=1)
        as_of = d.isoformat()

    if not a.no_snapshot and not a.skip_fetch:
        try:
            usnapshot.take_snapshot(date.today().isoformat())
        except Exception as e:  # noqa: BLE001 — прогон важнее архива за сегодня
            logging.getLogger("run_daily").error("Снапшот не скачался: %s", e)

    run(as_of, skip_fetch=a.skip_fetch, scope=a.scope)


if __name__ == "__main__":
    main()
