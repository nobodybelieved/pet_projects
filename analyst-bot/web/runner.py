# -*- coding: utf-8 -*-
"""
Запуск дневного прогона из веб-интерфейса + отслеживание прогресса.

Осознанное исключение из «UI read-only»: кнопка не меняет данные руками и не
шлёт ордера — она запускает тот же run_daily.py, что и терминал/планировщик.
Расчёт по-прежнему живёт в пайплайне, а не в вебе (NFR-7 не нарушен).

Один прогон за раз (_LOCK): параллельные записи в SQLite ломали бы отчёт.
"""
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

ROOT = Path(__file__).resolve().parent.parent
LIVE_LOG = config.LOGS_DIR / "refresh_current.log"

_LOCK = threading.Lock()
_state = {
    "running": False, "started_at": None, "finished_at": None,
    "returncode": None, "phase": "не запускался", "percent": 0,
    "detail": "", "error": None, "as_of": None, "label": "",
}
_proc = None


# Фазы прогона и их вес в общем прогрессе (по наблюдённым таймингам).
# Скачивание баров — самая долгая часть, поэтому у неё половина шкалы.
_PHASES = [
    ("snapshot",    2,  "Скачиваю список тикеров"),
    ("universe",    5,  "Собираю вселенную"),
    ("bars",       55,  "Качаю цены"),
    ("sectors",    62,  "Определяю секторы (SEC)"),
    ("stage1",     70,  "Считаю метрики тишины"),
    ("fundament",  93,  "Качаю фундаментал (SEC EDGAR)"),
    ("report",    100,  "Пишу отчёт"),
]


def _parse_progress(text: str) -> tuple[str, int, str]:
    """Хвост лога -> (фаза, процент, деталь). Чистое чтение, без побочек."""
    if not text:
        return "Запускаюсь…", 1, ""

    # Отчёт записан — прогон закончен
    if "Отчёт:" in text:
        return "Готово", 100, text.split("Отчёт:")[-1].strip()[:120]

    # --- Докачка истории (backfill.py) ---
    if "Докачка истории" in text:
        if "Записано строк" in text:
            d = re.findall(r"Записано строк.*", text)
            return "Готово", 100, d[-1][:140] if d else ""
        if "не вернул данных" in text:
            return "Нет данных за период", 100, "источник не отдал этот интервал"
        batches = re.findall(r"в батче (\d+)/(\d+)", text)
        if batches:
            i, n = int(batches[-1][0]), int(batches[-1][1])
            return ("Качаю историю", int(10 + 85 * i / max(n, 1)),
                    f"пачка {i} из {n}")
        if "Уже в базе за этот период" in text:
            d = re.findall(r"Уже в базе за этот период.*", text)
            return "Проверил, что уже есть", 8, d[-1][:140] if d else ""
        return "Готовлюсь качать историю", 5, ""

    # Фундаментал: считаем обработанные тикеры EDGAR
    edgar_done = len(re.findall(r"INFO edgar EDGAR \S+: \d+ строк", text))
    universe_n = None
    m = re.findall(r"Ликвидность: (\d+)", text) or re.findall(r"ликвидн\w*[:\s]+(\d+)", text)
    if m:
        universe_n = int(m[-1])
    if edgar_done > 0 and "Корзины" not in text:
        total = universe_n or 4400
        frac = min(edgar_done / max(total, 1), 1.0)
        return (f"Качаю фундаментал (SEC EDGAR)", int(70 + 23 * frac),
                f"{edgar_done} компаний обработано")

    if "Корзины:" in text or "Stage 1 category" in text:
        return "Пишу отчёт", 95, ""
    if "quiet_score" in text or "Stage 1" in text:
        return "Считаю метрики тишины", 68, ""

    # Бары: "в батче i/N"
    batches = re.findall(r"в батче (\d+)/(\d+)", text)
    if batches:
        i, n = int(batches[-1][0]), int(batches[-1][1])
        frac = i / max(n, 1)
        return ("Качаю цены", int(5 + 50 * frac), f"пачка {i} из {n}")

    if "Докачка:" in text:
        d = re.findall(r"Докачка: .*", text)
        return "Готовлюсь качать цены", 5, d[-1][:120] if d else ""
    if "Вселенная из снапшота" in text:
        return "Собираю вселенную", 4, ""
    if "snapshot" in text.lower():
        return "Скачиваю список тикеров", 2, ""
    return "Запускаюсь…", 1, ""


_DONE_MARKERS = ("Отчёт:", "Записано строк", "не вернул данных")
_LOG_STALE_SEC = 180        # лог не пишется дольше -> процесс мёртв


def _looks_alive(tail: str) -> bool:
    """Идёт ли задача, судя по логу. Нужно после рестарта веб-сервера:
    процесс run_daily переживает рестарт, а память состояния — нет.
    Без этой проверки можно было бы запустить второй прогон поверх первого
    (две записи в SQLite одновременно)."""
    if not LIVE_LOG.exists() or not tail:
        return False
    if any(m in tail for m in _DONE_MARKERS):
        return False
    try:
        age = time.time() - LIVE_LOG.stat().st_mtime
    except OSError:
        return False
    return age < _LOG_STALE_SEC


def status() -> dict:
    """Текущее состояние + прогресс, распарсенный из живого лога."""
    st = dict(_state)
    if LIVE_LOG.exists():
        try:
            tail = LIVE_LOG.read_text(encoding="utf-8", errors="replace")[-20000:]
        except OSError:
            tail = ""
        # Состояние потеряно (рестарт сервера), но лог активно пишется —
        # значит задача жива, подхватываем её.
        if not st["running"] and _looks_alive(tail):
            st["running"] = True
            st["label"] = st.get("label") or "задача запущена ранее"
        if st["running"]:
            phase, pct, detail = _parse_progress(tail)
            st["phase"], st["percent"], st["detail"] = phase, pct, detail
        st["log_tail"] = "\n".join(tail.strip().splitlines()[-12:])
    else:
        st["log_tail"] = ""
    return st


def _watch(proc):
    """Ждёт завершения подпроцесса и фиксирует итог."""
    global _proc
    rc = proc.wait()
    _state["running"] = False
    _state["returncode"] = rc
    _state["finished_at"] = datetime.now().isoformat(timespec="seconds")
    if rc == 0:
        _state["phase"], _state["percent"] = "Готово", 100
    else:
        _state["phase"], _state["percent"] = "Ошибка", 100
        _state["error"] = f"процесс завершился с кодом {rc} — смотри лог"
    _proc = None


def start(as_of: str | None = None, skip_fetch: bool = False,
          scope: str = "basket") -> dict:
    """Запускает run_daily.py в отдельном процессе. Возвращает состояние."""
    cmd = [sys.executable, str(ROOT / "run_daily.py"), "--scope", scope]
    if as_of:
        cmd += ["--as-of", as_of]
    if skip_fetch:
        cmd.append("--skip-fetch")
    label = ("пересчёт без докачки" if skip_fetch else
             ("обновление корзины" if scope == "basket" else "полный скан рынка"))
    return _spawn(cmd, label, as_of or "авто (последний торговый день)")


def start_backfill(start_date: str, end_date: str,
                   scope: str = "basket") -> dict:
    """Докачка исторических цен за интервал (backfill.py)."""
    cmd = [sys.executable, str(ROOT / "backfill.py"),
           "--start", start_date, "--end", end_date, "--scope", scope]
    return _spawn(cmd, f"докачка истории {start_date}..{end_date}",
                  f"{start_date}..{end_date}")


def _spawn(cmd: list, label: str, as_of_label: str) -> dict:
    global _proc
    with _LOCK:
        # status() учитывает и «живой лог» — защита от второго запуска
        # поверх прогона, пережившего рестарт сервера.
        if status()["running"]:
            return {"ok": False, "reason": "задача уже идёт", **status()}

        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        logf = open(LIVE_LOG, "w", encoding="utf-8")
        env = {"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        import os
        full_env = {**os.environ, **env}
        _proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT,
            env=full_env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _state.update({
            "running": True,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": None, "returncode": None, "error": None,
            "phase": "Запускаюсь…", "percent": 1, "detail": "",
            "as_of": as_of_label, "label": label,
        })
        threading.Thread(target=_watch, args=(_proc,), daemon=True).start()
        time.sleep(0.4)      # дать процессу стартовать до первого опроса
        return {"ok": True, **status()}
