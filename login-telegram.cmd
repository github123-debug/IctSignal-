@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;D:\python3_12\Lib\site-packages"
set "PYTHONIOENCODING=utf-8"
echo === Telegram group/channel listener login ===
echo You will be asked for your phone number (with country code),
echo the login code from Telegram, and the 2FA password if enabled.
echo After login, open http://127.0.0.1:8000 and click "restart listener".
echo.
".venv\Scripts\python.exe" -m ict_signal tg-login
echo.
pause
