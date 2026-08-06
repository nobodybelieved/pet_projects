# -*- coding: utf-8 -*-
"""Отчёт: сколько заработал бот. Запуск: python report.py"""
import os
import sys
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from alpaca.trading.client import TradingClient

BOT_DIR = Path(__file__).resolve().parent
sys.stdout.reconfigure(encoding="utf-8")

load_dotenv(BOT_DIR.parent / "alpaca.env")
trading = TradingClient(os.getenv("ALPACA_API_KEY"),
                        os.getenv("ALPACA_SECRET_KEY"), paper=True)

account = trading.get_account()
equity = float(account.equity)

print("=" * 62)
print("ОТЧЁТ ПО ТОРГОВОМУ АГЕНТУ (Alpaca paper)")
print("=" * 62)

equity_csv = BOT_DIR / "logs" / "equity.csv"
if equity_csv.exists():
    hist = pd.read_csv(equity_csv)
    start_equity = float(hist["equity"].iloc[0])
    start_date = hist["run_date"].iloc[0]
    pnl = equity - start_equity
    print(f"Старт бота:      {start_date},  equity ${start_equity:,.2f}")
    print(f"Сейчас:          equity ${equity:,.2f},  cash ${float(account.cash):,.2f}")
    print(f"P&L бота:        ${pnl:+,.2f}  ({pnl / start_equity:+.2%})")
    spy = hist["spy_close"].dropna()
    if len(spy) >= 2 and float(spy.iloc[0]) > 0:
        spy_ret = float(spy.iloc[-1]) / float(spy.iloc[0]) - 1
        print(f"Бенчмарк SPY:    {spy_ret:+.2%} за тот же период")
else:
    print(f"Equity сейчас:   ${equity:,.2f} (истории пока нет — бот ещё не торговал)")

print("-" * 62)
print("ПОЗИЦИИ:")
positions = trading.get_all_positions()
if positions:
    print(f"{'Тикер':<7}{'Кол-во':>10}{'Вход':>10}{'Цена':>10}"
          f"{'Стоимость':>12}{'P&L':>10}")
    for p in sorted(positions, key=lambda x: -float(x.market_value)):
        print(f"{p.symbol:<7}{float(p.qty):>10.3f}{float(p.avg_entry_price):>10.2f}"
              f"{float(p.current_price):>10.2f}{float(p.market_value):>12.2f}"
              f"{float(p.unrealized_pl):>+10.2f}")
else:
    print("  нет открытых позиций")

trades_csv = BOT_DIR / "logs" / "trades.csv"
if trades_csv.exists():
    trades = pd.read_csv(trades_csv)
    print("-" * 62)
    print(f"СДЕЛКИ (всего {len(trades)}), последние 15:")
    cols = ["run_date", "symbol", "side", "kind", "amount", "reason", "status"]
    print(trades[cols].tail(15).to_string(index=False))

print("=" * 62)
