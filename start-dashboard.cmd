@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;D:\python3_12\Lib\site-packages"
set "PYTHONIOENCODING=utf-8"
".venv\Scripts\python.exe" -c "from pathlib import Path; import ict_signal; package = Path(ict_signal.__file__).resolve(); assert package.parent == Path('src/ict_signal').resolve(), 'Dashboard must load the current src directory'; print('Loading source:', package)"
if errorlevel 1 (
    echo Dashboard source verification failed.
    pause
    exit /b 1
)
echo Starting ICT Signal dashboard on http://127.0.0.1:8000 ...
echo Keep this window open. Press Ctrl+C to stop.
echo.
".venv\Scripts\python.exe" -m ict_signal dashboard --host 127.0.0.1 --port 8000
pause
