@echo off
set PYTHONUTF8=1
cd /d "C:\Users\rahym\trading agent\bot\dashboard"
"C:\Users\rahym\miniconda3\envs\trading\python.exe" server.py >> ..\logs\dashboard_console.log 2>&1
