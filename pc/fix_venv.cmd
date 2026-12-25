@REM  icacls ".venv" /setintegritylevel M /T /C
@echo off
cd /d "%~dp0"
if not exist ".venv" (
    echo 当前目录下没有 .venv：%CD%
    echo.
    pause
    exit /b 1
)
icacls ".venv" /setintegritylevel "(OI)(CI)M" /C
echo.
pause