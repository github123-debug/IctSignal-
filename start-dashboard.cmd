@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "APP_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "APP_PYTHON=.venv\Scripts\python.exe"
echo Starting Telegram Auto Trade dashboard on http://127.0.0.1:8000 ...
echo Keep this window open. Press Ctrl+C to stop.
echo.
"%APP_PYTHON%" main.py %*
pause
