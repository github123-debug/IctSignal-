@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "APP_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "APP_PYTHON=.venv\Scripts\python.exe"
echo === Telegram group/channel listener login ===
echo You will be asked for your phone number (with country code),
echo the login code from Telegram, and the 2FA password if enabled.
echo After login, open http://127.0.0.1:8000 and click "restart listener".
echo.
"%APP_PYTHON%" main.py tg-login %*
echo.
pause
