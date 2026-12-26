@echo off
title Altcoin Radar V2.6
cd /d "%~dp0altcoin_radar" || (
    echo [ERROR] Cannot enter altcoin_radar folder.
    pause
    exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Python venv not found: .venv\Scripts\python.exe
    pause
    exit /b 1
)
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" -u main.py %*
echo.
echo [INFO] Process exited.
pause
