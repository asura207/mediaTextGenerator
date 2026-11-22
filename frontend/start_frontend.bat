@echo off
chcp 65001 >nul
title TransM - Frontend (Vite :5173)
cd /d "%~dp0"
echo ========================================================
echo         TransM - Frontend Dev Server (Vite :5173)
echo ========================================================
echo.
if exist "d:\dev\tools\nodejs" (
    set "PATH=d:\dev\tools\nodejs;%PATH%"
)
echo [*] Starting Vite development server on 0.0.0.0:5173 (LAN accessible) ...
call npm run dev -- --host 0.0.0.0
pause
