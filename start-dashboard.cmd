@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;D:\python3_12\Lib\site-packages"
set "PYTHONIOENCODING=utf-8"
echo Starting ICT Signal dashboard on http://127.0.0.1:8000 ...
echo Keep this window open. Press Ctrl+C to stop.
echo.
".venv\Scripts\python.exe" -m ict_signal dashboard --host 127.0.0.1 --port 8000
pause
