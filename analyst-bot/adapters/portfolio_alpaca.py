# -*- coding: utf-8 -*-
"""
Чтение РЕАЛЬНОГО портфеля с Alpaca (paper). Только чтение позиций —
никаких ордеров (NFR-8: ордерных клиентов в проекте нет).

Используется в UI-8 Portfolio overlay вместо статичного config.PORTFOLIO_WEIGHTS:
веса берутся из фактических позиций счёта, а не выдумываются.
"""
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config

log = logging.getLogger("portfolio")

_client = None


def _get_client():
    global _client
    if _client is None:
        from dotenv import load_dotenv
        from alpaca.trading.client import TradingClient
        load_dotenv(config.ALPACA_ENV_FILE)
        _client = TradingClient(os.getenv("ALPACA_API_KEY"),
                                os.getenv("ALPACA_SECRET_KEY"), paper=True)
    return _client


def live_positions() -> tuple[list, dict]:
    """-> (positions, meta). positions: [{ticker, qty, market_value, weight,
    unrealized_plpc, avg_entry_price}], веса от суммы market_value.
    meta: {equity, source, error}. При недоступности API -> ([], {error}).
    """
    try:
        client = _get_client()
        raw = client.get_all_positions()
    except Exception as e:  # noqa: BLE001 — оффлайн/нет ключей: не падаем
        log.warning("Alpaca позиции недоступны: %s", e)
        return [], {"source": "alpaca_paper", "error": str(e)}

    total = sum(abs(float(p.market_value)) for p in raw) or 1.0
    positions = []
    for p in raw:
        mv = float(p.market_value)
        positions.append({
            "ticker": p.symbol,
            "qty": float(p.qty),
            "market_value": mv,
            "weight": mv / total,
            "unrealized_plpc": (float(p.unrealized_plpc)
                                if p.unrealized_plpc is not None else None),
            "avg_entry_price": (float(p.avg_entry_price)
                                if p.avg_entry_price is not None else None),
        })
    positions.sort(key=lambda x: -x["weight"])
    equity = None
    try:
        equity = float(client.get_account().equity)
    except Exception:  # noqa: BLE001
        pass
    return positions, {"source": "alpaca_paper", "equity": equity, "error": None}
