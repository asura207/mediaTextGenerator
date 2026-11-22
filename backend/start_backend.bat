@echo off
chcp 65001 >nul
title TransM - Backend (FastAPI :8000)
cd /d "%~dp0"
echo ========================================================
echo         TransM - Backend Server (FastAPI :8000)
echo ========================================================
echo.
echo [*] Starting Uvicorn server on 0.0.0.0:8000 (LAN accessible) ...
if exist ".\venv\Scripts\python.exe" (
    .\venv\Scripts\python.exe run.py
) else (
    python run.py
)
pause
