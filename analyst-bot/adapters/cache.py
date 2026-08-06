# -*- coding: utf-8 -*-
"""
FR-5. Трёхуровневый кэш: fresh -> live download -> stale fallback -> RuntimeError.

Тот же принцип, что в bot/bot.py (fetch_daily_closes), но обобщённый.
ЕДИНЫЙ путь записи и чтения (баг Дня 23 — расходящиеся пути; не повторять):
и запись, и чтение идут через _path(); никакой второй точки записи нет.

Замечание к NFR-9: возраст файла сравнивается с текущим временем ОС — это
слой ввода-вывода (свежесть кэша), а не вычислительный код; в расчёты метрик
время отсюда не попадает.
"""
import logging
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

log = logging.getLogger("cache")

FRESH, LIVE, STALE = "fresh", "live", "stale"


class Cache:
    def __init__(self, subdir: str):
        self.dir = config.CACHE_DIR / subdir
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", key)
        return self.dir / safe

    def fetch(self, key: str, downloader, ttl_hours: float):
        """-> (bytes, status). downloader() -> bytes, зовётся только при
        отсутствии свежего файла. Статус: fresh | live | stale."""
        path = self._path(key)
        if path.exists() and path.stat().st_size > 0:
            age_h = (time.time() - path.stat().st_mtime) / 3600.0
            if age_h < ttl_hours:
                return path.read_bytes(), FRESH
        try:
            body = downloader()
            if not body:
                raise IOError("пустой ответ")
            path.write_bytes(body)
            return body, LIVE
        except Exception as e:  # noqa: BLE001 — далее stale-fallback
            if path.exists() and path.stat().st_size > 0:
                log.warning("Live-загрузка %s не удалась (%s) — отдаю stale", key, e)
                return path.read_bytes(), STALE
            raise RuntimeError(
                f"Нет ни свежих данных, ни кэша для {key}: {e}") from e
