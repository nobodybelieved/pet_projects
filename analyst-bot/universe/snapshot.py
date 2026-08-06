# -*- coding: utf-8 -*-
"""
FR-1. Ежедневный архив списков тикеров NasdaqTrader.

Скачивает nasdaqlisted.txt и otherlisted.txt и складывает БЕЗ изменений в
data/universe/raw/YYYY-MM-DD_<имя>.txt. Без парсинга, без дедупликации,
без "улучшений": сырой архив — единственный способ построить point-in-time
вселенную вперёд.

Запуск: python -m universe.snapshot [--date YYYY-MM-DD]
Дата по умолчанию определяется в main() (граница NFR-9).
"""
import argparse
import logging
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

log = logging.getLogger("snapshot")


def download_with_retries(url: str) -> bytes:
    """Скачивание с повторами: соединение у пользователя нестабильное."""
    last_err = None
    for attempt in range(1, config.DOWNLOAD_RETRIES + 1):
        try:
            resp = requests.get(url, timeout=config.DOWNLOAD_TIMEOUT_SEC)
            resp.raise_for_status()
            body = resp.content
            # Файлы NasdaqTrader заканчиваются строкой "File Creation Time".
            # Обрыв посреди передачи -> строки нет -> файл неполный.
            if b"File Creation Time" not in body:
                raise IOError("файл неполный (нет 'File Creation Time')")
            return body
        except Exception as e:  # noqa: BLE001 — повторяем на любой сетевой сбой
            last_err = e
            log.warning("Попытка %d/%d не удалась (%s): %s",
                        attempt, config.DOWNLOAD_RETRIES, url, e)
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"Не удалось скачать {url}: {last_err}")


def take_snapshot(snapshot_date: str) -> dict:
    """Скачивает оба списка на указанную дату. Возвращает {имя: путь}.

    Идемпотентность: если файл на эту дату уже есть и непустой — не перекачиваем
    (сырой архив append-only, перезапись уничтожила бы PIT-историю дня).
    """
    config.UNIVERSE_RAW_DIR.mkdir(parents=True, exist_ok=True)
    saved = {}
    for name, url in config.LISTING_SOURCES.items():
        dest = config.UNIVERSE_RAW_DIR / f"{snapshot_date}_{name}.txt"
        if dest.exists() and dest.stat().st_size > 0:
            log.info("Уже есть: %s (%d байт) — пропускаю", dest.name, dest.stat().st_size)
            saved[name] = dest
            continue
        body = download_with_retries(url)
        dest.write_bytes(body)
        log.info("Сохранён %s (%d байт)", dest.name, len(body))
        saved[name] = dest
    return saved


def main():
    from datetime import date  # граница NFR-9: только точка входа знает "сегодня"
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=date.today().isoformat())
    args = parser.parse_args()
    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    take_snapshot(args.date)


if __name__ == "__main__":
    main()
