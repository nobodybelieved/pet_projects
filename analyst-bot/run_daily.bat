@echo off
rem Ежедневный прогон analyst-bot (после закрытия рынка США).
rem Паттерн тот же, что у bot\run_bot.bat: полный путь к python конды.
cd /d "%~dp0"
"C:\Users\rahym\miniconda3\envs\trading\python.exe" run_daily.py >> data\logs\console.log 2>&1
'''cd "C:\Users\rahym\trading agent\analyst-bot"; & "C:\Users\rahym\miniconda3\envs\trading\python.exe" run_daily.py
'''cd "C:\Users\rahym\trading agent\analyst-bot"; & "C:\Users\rahym\miniconda3\envs\trading\python.exe" run_daily.py --skip-fetch