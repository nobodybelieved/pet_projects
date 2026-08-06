@echo off
rem Веб-интерфейс analyst-bot: http://127.0.0.1:8899 (read-only кроме UI-7).
cd /d "%~dp0"
"C:\Users\rahym\miniconda3\envs\trading\python.exe" -m web.server

'''cd "C:\Users\rahym\trading agent\analyst-bot"; & "C:\Users\rahym\miniconda3\envs\trading\python.exe" -m web.server
