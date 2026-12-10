@echo off
chcp 65001 >nul
title BLISTER AI SYSTEM LAUNCHER
cd /d "%~dp0"

set "NEED_SETUP=0"
if not exist ".\venv\Scripts\pythonw.exe" set "NEED_SETUP=1"
if not exist ".\yolo_basler_env\Scripts\python.exe" set "NEED_SETUP=1"
if not exist ".\.env" set "NEED_SETUP=1"

if "%NEED_SETUP%"=="1" (
    echo =====================================================================
    echo  BLISTER AI SYSTEM - CAI DAT TU DONG LAN DAU TREN MAY MOI
    echo =====================================================================
    echo  Phat hien may chua cai moi truong chay ^(venv / yolo_basler_env / .env^).
    echo  He thong se tu dong cai dat 1 lan duy nhat ^(co the mat 3-8 phut^)...
    echo  Yeu cau: May da cai Python 3.10/3.11+ va co ket noi Internet.
    echo =====================================================================
    echo.
    powershell -NoProfile -ExecutionPolicy Bypass -File ".\INSTALL_NEW_PC.ps1"
    if errorlevel 1 (
        echo.
        echo [LOI] Cai dat chua thanh cong. Vui long kiem tra Python 3.10+ / mang Internet roi chay lai.
        pause
        exit /b 1
    )
)

set "BLISTER_DISABLE_SESSION_LOGS=1"
start "" ".\venv\Scripts\pythonw.exe" -B "RUN_BLISTER_SYSTEM.py"
exit /b 0