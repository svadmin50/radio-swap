@echo off
title RadioSwap
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo Python is not installed.
    echo Install it with:  winget install Python.Python.3.12
    echo or from https://www.python.org/downloads/  then run this again.
    pause
    exit /b 1
)
python -I "%~dp0engine\radioswap.py" replace
echo.
pause
