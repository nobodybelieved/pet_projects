@echo off
set PYTHONUTF8=1
cd /d "C:\Users\rahym\trading agent\bot"
if not exist logs mkdir logs
"C:\Users\rahym\miniconda3\envs\trading\python.exe" bot.py >> logs\console.log 2>&1
