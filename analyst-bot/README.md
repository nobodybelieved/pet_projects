# analyst-bot v1.0

Бот-аналитик: ежедневный скрин вселенной US-акций, метрики тишины и качества,
ранжирование, версионированный отчёт, локальный веб-интерфейс.
Построен по `analyst_bot_TZ.md` / `analyst_bot_architecture.md` /
`analysis_stages_spec.md` / `fundamental_analysis_spec.md`.

**Жёсткие границы:** не отправляет ордера (никакие, включая paper), не пишет в
файлы торгового бота, не выдаёт классов «80/20» до прохождения Filter
Validation, `descriptive`-поля не участвуют в отборе.

## Запуск

```bat
run_daily.bat        :: полный дневной прогон -> data/reports/analysis_*.json
start_web.bat        :: http://127.0.0.1:8899
```

Вручную (python из conda env `trading`):

```
python run_daily.py [--as-of YYYY-MM-DD] [--skip-fetch]
python run_validation.py [--t-date YYYY-MM-DD]      # Filter Validation (квартал)
python -m validation.rule_gate --rule X --hypothesis-file hyp.md --k 8 \
    --tested-at YYYY-MM-DD [--observed 1.54] [--results-file res.csv]
python -m universe.snapshot                          # только архив списков (M0)
```

## Планировщик (проверенный паттерн AlpacaPaperBot)

Зарегистрировать самому (однократно, от своего пользователя):

```bat
schtasks /Create /TN AnalystBotDaily /TR "\"C:\Users\rahym\trading agent\analyst-bot\run_daily.bat\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 07:30
```

07:30 UTC+5 = после закрытия США (01:00) с запасом; прогон возьмёт as_of =
последний завершённый торговый день и заодно скачает дневной снапшот списков
(FR-1 — критично, чтобы копился каждый день).

## Состояние

- Stage 1 сейчас **descriptive**: Filter Validation ещё не пройдена. Ранжирование
  читается, но не отбирает. После `run_validation.py` с vol_test=pass следующий
  прогон повысит Stage 1 до selective автоматически.
- `survivorship_contaminated: true` до созревания архива списков (архив начат
  2026-07-24; всё, что считается на истории до этой даты, помечено).
- `DEV_UNIVERSE_LIMIT = 120` в `config.py` — dev-подвыборка. Поставить `None`
  для полной вселенной (~5-7 тыс. тикеров, дольше по времени и данным).
- `FETCH_FUNDAMENTALS = False` — M6 (EDGAR-фундаментал по всей вселенной)
  включается флагом; сектора по SIC уже качаются и кэшируются.
- KASE (HSBK, CCBN, ...) не покрыт Alpaca/EDGAR: Stage 1 возможен только при
  появлении источника OHLCV; помечается `no_fundamental_coverage`, не выброс.

## Структура

По разделу 3 ТЗ: `universe/` (FR-1/2), `adapters/` (FR-3/4/5), `store/` (FR-6/7),
`features/` (FR-8/9/10), `scoring/` (FR-11/12), `validation/` (FR-13/14),
`report/` (FR-15), `web/` (FR-16, UI-1..UI-8). Данные — в `data/` (в .gitignore).
