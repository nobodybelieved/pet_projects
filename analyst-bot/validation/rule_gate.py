# -*- coding: utf-8 -*-
"""
FR-13. Rule Admission Gate — шлюз допуска правил (протокол Дня 23).

Ни одна метрика не переходит из descriptive в selective без шести шагов.
Этот модуль механизирует шаги 2-6:
- требует непустой файл гипотезы/предсказания, записанный ДО расчёта
  (mtime гипотезы < mtime файла результатов);
- считает медиану max|t| при шуме для заявленного k: решение
  (2*Phi(c) - 1)^k = 0.5  =>  c = Phi^{-1}((1 + 0.5^(1/k)) / 2);
- пишет вердикт в rule_admission и в validation/rule_admission_log.md,
  включая провалы — особенно провалы.

CLI:
  python -m validation.rule_gate --rule ann_vol --hypothesis-file hyp.md \
      --k 8 --observed 1.54 --statistic "t-stat signal_edge" \
      --tested-at 2026-07-24 [--results-file res.csv] [--pass-threshold 2.5]
"""
import argparse
import sys
from pathlib import Path

from scipy.stats import norm

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config
from store import facts


def noise_percentile_max_abs_t(k: int, p: float) -> float:
    """p-й перцентиль max|t| для k независимых шумовых тестов.
    P(max|t| <= c) = (2Φ(c) − 1)^k = p  =>  c = Φ^{-1}((1 + p^(1/k)) / 2).
    p=0.5 даёт медиану; p=0.95 — верхний барьер для честного pass."""
    if k < 1:
        raise ValueError("k >= 1")
    if not 0 < p < 1:
        raise ValueError("0 < p < 1")
    return float(norm.ppf((1.0 + p ** (1.0 / k)) / 2.0))


def noise_median_max_abs_t(k: int) -> float:
    """Медиана max|t| для k независимых шумовых тестов.
    k=8 -> ~1.73, k=20 -> ~2.13, k=100 -> ~2.63. Это «типичный шум»:
    результат НИЖЕ неё — точно шум. Результат ВЫШЕ неё сам по себе НЕ pass
    (медиана = 50-й перцентиль); для pass см. noise_percentile_max_abs_t(k, 0.95)."""
    return noise_percentile_max_abs_t(k, 0.5)


def check_hypothesis_file(hyp_path: Path, results_path: Path | None):
    """Гипотеза: непустая и записана до расчёта. Объявление порога после
    просмотра результата — это не тест."""
    if not hyp_path.exists() or hyp_path.stat().st_size == 0:
        raise SystemExit(f"ОТКАЗ: файл гипотезы пуст или отсутствует: {hyp_path}")
    lines = [ln for ln in hyp_path.read_text(encoding="utf-8").splitlines()
             if ln.strip()]
    if len(lines) < 2:
        raise SystemExit("ОТКАЗ: в файле гипотезы меньше двух непустых строк "
                         "(нужны гипотеза И числовое предсказание)")
    if results_path is not None:
        if not results_path.exists():
            raise SystemExit(f"ОТКАЗ: файл результатов не найден: {results_path}")
        if hyp_path.stat().st_mtime >= results_path.stat().st_mtime:
            raise SystemExit(
                "ОТКАЗ: гипотеза записана ПОСЛЕ расчёта "
                f"(mtime {hyp_path.name} >= mtime {results_path.name}). "
                "Это та клетка, которую нельзя заполнять задним числом.")
    return "\n".join(lines)


def decide_verdict(observed, noise_median, pass_threshold) -> str:
    if observed is None:
        return "undetermined"
    if observed <= noise_median:
        return "fail"          # лучший результат ниже типичного шумового максимума
    if pass_threshold is not None and observed >= pass_threshold:
        return "pass"
    return "undetermined"      # законный и самый частый исход


def run_gate(rule, hypothesis_file, k, tested_at, statistic="",
             observed=None, results_file=None, pass_threshold=None) -> dict:
    hyp_text = check_hypothesis_file(
        Path(hypothesis_file),
        Path(results_file) if results_file else None)
    nm = noise_median_max_abs_t(k)
    verdict = decide_verdict(observed, nm, pass_threshold)
    row = {
        "rule_name": rule, "tested_at": str(tested_at),
        "hypothesis": hyp_text[:2000], "prediction": "",
        "statistic": statistic, "k_tests": k,
        "observed": observed, "noise_median": round(nm, 4),
        "verdict": verdict,
    }
    conn = facts.get_conn()
    facts.add_rule_admission(conn, row)
    conn.close()

    config.VALIDATION_DIR.mkdir(parents=True, exist_ok=True)
    log_md = config.VALIDATION_DIR / "rule_admission_log.md"
    with open(log_md, "a", encoding="utf-8") as f:
        f.write(
            f"\n## {tested_at} — `{rule}` -> **{verdict}**\n\n"
            f"- статистика: {statistic or '—'}; k = {k}\n"
            f"- наблюдённое: {observed if observed is not None else '—'}; "
            f"медиана max|t| при шуме: {nm:.4f}"
            + (f"; порог pass: {pass_threshold}" if pass_threshold else "")
            + "\n- гипотеза:\n\n```\n" + hyp_text + "\n```\n")
    return row


def main():
    p = argparse.ArgumentParser(description="Rule Admission Gate")
    p.add_argument("--rule", required=True)
    p.add_argument("--hypothesis-file", required=True)
    p.add_argument("--k", type=int, required=True,
                   help="число тестов в НЕЗАВИСИМЫХ наблюдениях, не в строках")
    p.add_argument("--tested-at", required=True, help="YYYY-MM-DD (as_of)")
    p.add_argument("--statistic", default="")
    p.add_argument("--observed", type=float, default=None,
                   help="наблюдённый max|t|; без него вердикт undetermined")
    p.add_argument("--results-file", default=None,
                   help="файл результатов расчёта: проверяется mtime гипотезы "
                        "< mtime результатов")
    p.add_argument("--pass-threshold", type=float, default=None,
                   help="порог pass, объявленный в гипотезе ДО расчёта")
    a = p.parse_args()
    row = run_gate(a.rule, a.hypothesis_file, a.k, a.tested_at, a.statistic,
                   a.observed, a.results_file, a.pass_threshold)
    print(f"{row['rule_name']}: verdict={row['verdict']} "
          f"observed={row['observed']} noise_median={row['noise_median']} "
          f"(k={row['k_tests']})")


if __name__ == "__main__":
    main()
