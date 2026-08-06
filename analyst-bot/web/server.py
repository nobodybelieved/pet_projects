# -*- coding: utf-8 -*-
"""
FR-16. Веб-интерфейс analyst-bot. Flask + Jinja2 + Chart.js (локальный).

- bind 127.0.0.1 (не 0.0.0.0), без аутентификации;
- read-only ВЕЗДЕ, кроме UI-7 (ручные исключения) — единственная запись;
- НИЧЕГО не пересчитывает: метрики, ранги, диагностика и вердикты читаются
  из analysis_*.json и SQLite (NFR-7). Графики UI-4 — визуализация сырых
  баров, не пересчёт метрик;
- кнопок покупки/продажи не существует физически.

Запуск: python -m web.server  ->  http://127.0.0.1:8899
"""
import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   url_for)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from store import facts
from report import publish
from validation import filter_validation as fv

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True   # перечитывать шаблоны без рестарта


# ----------------------------------------------------------------------------
# Данные (только чтение)
# ----------------------------------------------------------------------------

def _report():
    rep = publish.latest_report()
    return rep


def _conn():
    return facts.get_conn()


# Диапазон баров: скан по 12M строк (~2с), меняется только после прогона —
# кэшируем по mtime базы, чтобы Health открывался мгновенно.
_bars_range_cache = {"key": None, "value": None}


def _bars_range():
    try:
        key = Path(config.DB_PATH).stat().st_mtime
    except OSError:
        return None
    if _bars_range_cache["key"] == key:
        return _bars_range_cache["value"]
    conn = _conn()
    try:
        val = conn.execute(
            "SELECT (SELECT MIN(date) FROM bars), (SELECT MAX(date) FROM bars),"
            " (SELECT COUNT(*) FROM (SELECT DISTINCT symbol FROM bars))"
        ).fetchone()
    finally:
        conn.close()
    _bars_range_cache.update({"key": key, "value": val})
    return val


def _report_age_trading_days(data_as_of: str) -> int:
    """Возраст отчёта в торговых днях (UI-слой, не вычислительный код)."""
    return int(np.busday_count(data_as_of, date.today().isoformat()))


def _health(rep):
    if rep is None:
        return {"color": "red", "age_days": None,
                "reason": "нет ни одного отчёта — запусти run_daily.py"}
    age = _report_age_trading_days(rep["data_as_of"])
    if age > config.REPORT_STALE_RED_TRADING_DAYS:
        return {"color": "red", "age_days": age,
                "reason": f"data_as_of старше {config.REPORT_STALE_RED_TRADING_DAYS} "
                          "торговых дней"}
    adapters = rep.get("adapters", {})
    fails = [k for k, v in adapters.items() if str(v).startswith("fail")]
    if fails or age > 1:
        return {"color": "yellow", "age_days": age,
                "reason": "; ".join(f"{k}: {adapters[k]}" for k in fails)
                          or "отчёт не сегодняшний"}
    return {"color": "green", "age_days": age, "reason": ""}


@app.context_processor
def _globals():
    return {"cfg": config}


# ----------------------------------------------------------------------------
# UI-1. Health
# ----------------------------------------------------------------------------

@app.route("/")
def health():
    rep = _report()
    quarantine_by_code = {}
    if rep:
        conn = _conn()
        qdf = facts.get_quarantine(conn, rep["data_as_of"])
        conn.close()
        if not qdf.empty:
            quarantine_by_code = (qdf.groupby("reason_code").size()
                                  .sort_values(ascending=False).to_dict())
    return render_template("health.html", rep=rep, health=_health(rep),
                           quarantine_by_code=quarantine_by_code,
                           bars_range=_bars_range())


# ----------------------------------------------------------------------------
# Запуск прогона из UI. Не считает сам — запускает run_daily.py (тот же, что
# в терминале). Ордеров не шлёт; единственное действие — пересчёт отчёта.
# ----------------------------------------------------------------------------

@app.route("/refresh", methods=["POST"])
def refresh():
    from web import runner
    as_of = (request.form.get("as_of") or "").strip() or None
    skip_fetch = request.form.get("skip_fetch") == "1"
    scope = request.form.get("scope") or "basket"
    res = runner.start(as_of=as_of, skip_fetch=skip_fetch, scope=scope)
    return jsonify(res)


@app.route("/backfill", methods=["POST"])
def backfill():
    """Докачка исторических цен за интервал. Сначала сообщает, что уже есть."""
    from web import runner
    start = (request.form.get("start") or "").strip()
    end = (request.form.get("end") or "").strip()
    scope = request.form.get("scope") or "basket"
    try:
        s, e = pd.Timestamp(start), pd.Timestamp(end)
    except Exception:  # noqa: BLE001
        return jsonify({"ok": False, "reason": "неверный формат дат (ГГГГ-ММ-ДД)"})
    if s >= e:
        return jsonify({"ok": False, "reason": "начало должно быть раньше конца"})
    return jsonify(runner.start_backfill(start, end, scope))


@app.route("/backfill/check")
def backfill_check():
    """Что уже есть в базе за интервал — до запуска закачки."""
    start = (request.args.get("start") or "").strip()
    end = (request.args.get("end") or "").strip()
    try:
        pd.Timestamp(start), pd.Timestamp(end)
    except Exception:  # noqa: BLE001
        return jsonify({"ok": False, "reason": "неверный формат дат"})
    conn = _conn()
    row = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(date), MAX(date) "
        "FROM bars WHERE date >= ? AND date <= ?", (start, end)).fetchone()
    conn.close()
    return jsonify({"ok": True, "rows": row[0], "symbols": row[1],
                    "first": row[2][:10] if row[2] else None,
                    "last": row[3][:10] if row[3] else None})


@app.route("/refresh/status")
def refresh_status():
    from web import runner
    return jsonify(runner.status())


# ----------------------------------------------------------------------------
# UI-2. Funnel
# ----------------------------------------------------------------------------

@app.route("/funnel")
def funnel():
    rep = _report()
    if rep is None:
        return redirect(url_for("health"))
    step = request.args.get("step")
    dropped_rows = []
    if step:
        code_by_step = {"test_issue": "TEST_ISSUE",
                        "instrument_type": "INSTRUMENT_TYPE",
                        "bars_available": "NO_BARS",
                        "min_history": "INSUFFICIENT_HISTORY",
                        "liquidity": "ILLIQUID",
                        "scored": "INCOMPLETE_STAGE1"}
        conn = _conn()
        qdf = facts.get_quarantine(conn, rep["data_as_of"])
        conn.close()
        code = code_by_step.get(step)
        if code is not None and not qdf.empty:
            dropped_rows = qdf[qdf["reason_code"] == code].to_dict("records")
    # Ловушка UI-2: шаг, съедающий > 40%, — скорее баг, чем фильтр
    warn_steps = [s["step"] for s in rep["funnel"]
                  if s["in"] and s["dropped"] / max(s["in"], 1) > 0.4]
    return render_template("funnel.html", rep=rep, step=step,
                           dropped_rows=dropped_rows, warn_steps=warn_steps)


# ----------------------------------------------------------------------------
# UI-3. Ranking
# ----------------------------------------------------------------------------

@app.route("/ranking")
def ranking():
    rep = _report()
    if rep is None:
        return redirect(url_for("health"))
    sectors = sorted({t["sector"] or "UNKNOWN" for t in rep["tickers"]})
    return render_template("ranking.html", rep=rep, sectors=sectors)


# ----------------------------------------------------------------------------
# UI-4. Ticker detail
# ----------------------------------------------------------------------------

@app.route("/ticker/<symbol>")
def ticker(symbol):
    rep = _report()
    if rep is None:
        return redirect(url_for("health"))
    rec = next((t for t in rep["tickers"] if t["ticker"] == symbol), None)
    if rec is None:
        abort(404)
    as_of = rep["data_as_of"]
    conn = _conn()
    bars = facts.get_bars(conn, [symbol], as_of=as_of)
    nvda = facts.get_bars(conn, [config.DOWNSIDE_ANCHOR], as_of=as_of)
    fund = facts.fundamentals_as_of(conn, symbol, as_of)
    conn.close()

    price_series, gap_marks, qvol, scatter = [], [], [], []
    if not bars.empty:
        b = bars.xs(symbol, level="symbol").sort_index()
        close = b["close"]
        r = np.log(close).diff()
        sigma = r.tail(config.ANN_VOL_WINDOW).std(ddof=1)
        price_series = [{"x": d.strftime("%Y-%m-%d"), "y": float(v)}
                        for d, v in close.items()]
        if np.isfinite(sigma) and sigma > 0:
            gaps = r[r.abs() > config.TAIL_SIGMA * sigma]
            gap_marks = [{"x": d.strftime("%Y-%m-%d"), "y": float(close[d])}
                         for d in gaps.index]
        q = r.groupby(pd.PeriodIndex(r.index, freq="Q"))
        qv = q.agg(lambda x: x.std(ddof=1) * np.sqrt(252)).dropna()
        qvol = [{"x": str(p), "y": float(v)} for p, v in qv.tail(12).items()]
        if not nvda.empty and symbol != config.DOWNSIDE_ANCHOR:
            rn = np.log(nvda.xs(config.DOWNSIDE_ANCHOR, level="symbol")["close"]).diff()
            joint = pd.concat([r, rn], axis=1, keys=["sym", "nvda"]).dropna() \
                      .tail(config.DOWNSIDE_CORR_WINDOW)
            if len(joint) > 20:
                thr = joint["nvda"].quantile(config.DOWNSIDE_DECILE)
                scatter = [{"x": float(row["nvda"]), "y": float(row["sym"]),
                            "worst": bool(row["nvda"] <= thr)}
                           for _, row in joint.iterrows()]

    fund_rows = fund.to_dict("records") if not fund.empty else []
    summary = _ticker_summary(rec, rep)
    return render_template("ticker.html", rep=rep, t=rec, summary=summary,
                           price_series=json.dumps(price_series),
                           gap_marks=json.dumps(gap_marks),
                           qvol=json.dumps(qvol),
                           scatter=json.dumps(scatter),
                           fund_rows=fund_rows[-40:])


def _ticker_summary(t, rep) -> str:
    """Описательный абзац простыми словами (правило-основанный, не LLM).
    Собирается из уже посчитанных полей — ничего не пересчитывает (NFR-7)."""
    s1 = t["stage1"]
    n = sum(1 for x in rep["tickers"] if x["stage1"]["quiet_rank"] is not None)
    parts = []
    sect = t["sector"] if t["sector"] != "UNKNOWN" else "неизвестный сектор"
    lead = f"{t['ticker']} — {sect}"
    if t.get("is_etf"):
        lead += " (ETF)"
    parts.append(lead + ".")
    if s1.get("quiet_rank") is not None:
        # перцентиль тишины: доля имён с БОЛЬШИМ рангом (тише которых эта бумага)
        pctile = round(100.0 * (n - s1["quiet_rank"]) / n) if n else None
        basket = {"quiet": "тихую (core)", "active": "активную (satellite)"}.get(
            t.get("basket"), "—")
        parts.append(
            f"По тишине занимает {int(s1['quiet_rank'])}-е место из {n} "
            f"(тише ~{pctile}% рынка), попадает в {basket} корзину.")
    av = s1.get("ann_vol")
    if av is not None:
        lvl = ("очень низкая" if av < 0.20 else "умеренная" if av < 0.40
               else "высокая")
        parts.append(f"Годовая волатильность {av:.0%} — {lvl}.")
    desc = t["stage2"].get("descriptive") or {}
    if desc.get("max_dd_3y") is not None:
        parts.append(f"Худшая просадка за 3 года: {desc['max_dd_3y']:.0%}.")
    f = t["stage2"].get("fundamentals")
    if f and f.get("rev_ttm") is not None:
        bits = [f"выручка TTM ${f['rev_ttm']/1e9:.1f}млрд" if f.get("rev_ttm") else None,
                f"маржа {f['net_margin']:.0%}" if f.get("net_margin") is not None else None,
                f"ROIC {f['roic']:.0%}" if f.get("roic") is not None else None,
                f"P/E {f['pe_ttm']:.0f}" if f.get("pe_ttm") is not None else None]
        bits = [b for b in bits if b]
        if bits:
            parts.append("Фундаментал: " + ", ".join(bits) + ".")
    elif t.get("no_fundamental_coverage"):
        parts.append("Фундаментал недоступен (нет покрытия SEC/EDGAR).")
    if t["stage2"].get("gates_failed"):
        parts.append("Внимание по качеству: "
                     + ", ".join(t["stage2"]["gates_failed"]) + ".")
    return " ".join(parts)


# ----------------------------------------------------------------------------
# UI-5. Metric diagnostics
# ----------------------------------------------------------------------------

@app.route("/diagnostics")
def diagnostics():
    rep = _report()
    if rep is None:
        return redirect(url_for("health"))
    return render_template("diagnostics.html", rep=rep,
                           diag=rep.get("diagnostics") or {})


# ----------------------------------------------------------------------------
# UI-6. Validation
# ----------------------------------------------------------------------------

@app.route("/validation")
def validation():
    rep = _report()
    val = fv.latest_result()
    from run_stage4 import latest_result as latest_stage4
    s4 = latest_stage4()
    conn = _conn()
    rules = facts.get_rule_admissions(conn).to_dict("records")
    conn.close()
    show_all = request.args.get("all") == "1"
    if not show_all:  # провалы должны быть виднее успехов
        rules_shown = [r for r in rules if r["verdict"] in ("fail", "undetermined")]
    else:
        rules_shown = rules
    return render_template("validation.html", rep=rep, val=val, s4=s4,
                           rules=rules_shown, n_rules_total=len(rules),
                           show_all=show_all,
                           val_json=json.dumps(val) if val else "null")


# ----------------------------------------------------------------------------
# UI-7. Manual review — единственный записывающий экран
# ----------------------------------------------------------------------------

@app.route("/review", methods=["GET", "POST"])
def review():
    rep = _report()
    if rep is None:
        return redirect(url_for("health"))
    conn = _conn()
    error = None
    if request.method == "POST":
        symbol = request.form.get("symbol", "").strip().upper()
        reason = request.form.get("reason_code", "")
        note = request.form.get("note", "").strip()
        known = {t["ticker"] for t in rep["tickers"]}
        # Кнопки "добавить тикер" нет по конструкции: писать можно только
        # исключение, и только для тикера из выхода скрина (раздел 7 ТЗ).
        if symbol not in known:
            error = f"{symbol}: не в текущем выходе скрина"
        elif reason not in config.MANUAL_REASON_CODES:
            error = "Код причины вне закрытого списка"
        else:
            facts.add_manual_exclusion(conn, symbol, rep["data_as_of"],
                                       reason, note)
            conn.close()
            return redirect(url_for("review"))

    excluded = facts.get_manual_exclusions(conn)
    excluded_set = set(excluded["symbol"]) if not excluded.empty else set()
    conn.close()
    ranked = [t for t in rep["tickers"]
              if t["stage1"]["quiet_rank"] is not None
              and t["ticker"] not in excluded_set]
    ranked.sort(key=lambda t: t["stage1"]["quiet_rank"])
    queue = ranked[:config.UI_REVIEW_QUEUE_SIZE]
    return render_template("review.html", rep=rep, queue=queue,
                           excluded=excluded.to_dict("records")
                           if not excluded.empty else [],
                           reason_codes=config.MANUAL_REASON_CODES,
                           error=error)


# ----------------------------------------------------------------------------
# UI-8. Portfolio overlay
# ----------------------------------------------------------------------------

@app.route("/portfolio")
def portfolio():
    rep = _report()
    if rep is None:
        return redirect(url_for("health"))
    from adapters import portfolio_alpaca
    by_ticker = {t["ticker"]: t for t in rep["tickers"]}
    scores = sorted([t["stage1"]["quiet_score"] for t in rep["tickers"]
                     if t["stage1"]["quiet_score"] is not None])

    live, meta = portfolio_alpaca.live_positions()
    # Фолбэк на config-веса, если Alpaca недоступна (оффлайн/нет ключей)
    if not live and meta.get("error"):
        live = [{"ticker": s, "weight": w, "market_value": None,
                 "unrealized_plpc": None} for s, w in config.PORTFOLIO_WEIGHTS.items()]
        meta["fallback"] = "config.PORTFOLIO_WEIGHTS (Alpaca недоступна)"

    positions = []
    for p in live:
        sym = p["ticker"]
        t = by_ticker.get(sym)
        qs = t["stage1"]["quiet_score"] if t else None
        pctile = None
        if qs is not None and scores:
            pctile = round(100.0 * sum(s <= qs for s in scores) / len(scores), 1)
        positions.append({
            "ticker": sym, "weight": p["weight"],
            "market_value": p.get("market_value"),
            "unrealized_plpc": p.get("unrealized_plpc"),
            "in_report": t is not None,
            "basket": t.get("basket") if t else None,
            "quiet_score": qs, "quiet_rank": t["stage1"]["quiet_rank"] if t else None,
            "score_percentile": pctile,
            "downside_corr_nvda": t["stage1"]["downside_corr_nvda"] if t else None,
            "no_fundamental_coverage": t["no_fundamental_coverage"] if t else True,
        })
    return render_template("portfolio.html", rep=rep, positions=positions,
                           meta=meta, scores_json=json.dumps(scores))


# ----------------------------------------------------------------------------
# Backtest — интерактивный инструмент (SMA vs benchmark).
# ИСКЛЮЧЕНИЕ из NFR-7: это не дневной отчёт, а анализатор по запросу — считает
# на лету по барам из БД. Ордеров нет, только расчёт.
# ----------------------------------------------------------------------------

@app.route("/backtest")
def backtest():
    rep = _report()
    from strategy import backtest as bt

    # Дефолтные тикеры: верх активной корзины (кандидаты под SMA), иначе книга
    default_syms = []
    if rep:
        active = [t for t in rep["tickers"] if t.get("basket") == "active"
                  and t["stage1"]["quiet_rank"] is not None]
        active.sort(key=lambda t: t["stage1"]["quiet_rank"])
        default_syms = [t["ticker"] for t in active[:4]]
    if not default_syms:
        default_syms = ["NVDA", "AMD", "TSLA"]

    raw = request.args.get("tickers", ",".join(default_syms))
    tickers = [s.strip().upper() for s in raw.split(",") if s.strip()][:12]
    fast = int(request.args.get("fast", config.STAGE4_STRATEGIES[0]["fast"]))
    slow = int(request.args.get("slow", config.STAGE4_STRATEGIES[0]["slow"]))
    show_bh = request.args.get("benchmark", "1") == "1"
    start = request.args.get("start") or None
    end = request.args.get("end") or None

    conn = _conn()
    bars = facts.get_bars(conn, tickers, as_of=end) if tickers else None
    conn.close()

    series, table, errors = [], [], []
    strat = {"kind": "sma", "fast": fast, "slow": slow}
    for sym in tickers:
        if bars is None or sym not in bars.index.get_level_values("symbol"):
            errors.append(f"{sym}: нет баров в БД")
            continue
        close = bars.xs(sym, level="symbol")["close"].sort_index()
        if start:
            close = close[close.index >= pd.Timestamp(start)]
        if len(close) < slow + 5:
            errors.append(f"{sym}: слишком короткое окно ({len(close)} баров)")
            continue
        r = close.pct_change()
        pos = bt.position_for(close, strat)
        res = bt.backtest(r, pos)
        strat_eq = (1 + (r * pos).fillna(0)).cumprod()
        bh_eq = (1 + r.fillna(0)).cumprod()
        series.append({
            "ticker": sym,
            "strat": [{"x": d.strftime("%Y-%m-%d"), "y": round(float(v), 4)}
                      for d, v in strat_eq.items()],
            "bh": [{"x": d.strftime("%Y-%m-%d"), "y": round(float(v), 4)}
                   for d, v in bh_eq.items()] if show_bh else [],
        })
        table.append({
            "ticker": sym,
            "bh_mult": res.get("bh_mult"), "strat_mult": res.get("strat_mult"),
            "cost_adjusted_mult": res.get("cost_adjusted_mult"),
            "share_in_market": res.get("share_in_market"),
            "signal_edge": res.get("signal_edge"), "t_stat": res.get("t_stat"),
            "std_ratio": res.get("std_ratio"), "n": res.get("n"),
        })

    return render_template("backtest.html", rep=rep, tickers=",".join(tickers),
                           fast=fast, slow=slow, show_bh=show_bh,
                           start=start or "", end=end or "",
                           series_json=json.dumps(series), table=table,
                           errors=errors)


def main():
    # Только localhost. Экран покупки/продажи не существует.
    app.run(host=config.WEB_HOST, port=config.WEB_PORT, debug=False)


if __name__ == "__main__":
    main()
