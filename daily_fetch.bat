@echo off
rem Keep this file ASCII-only: cmd re-parses following lines after chcp.
chcp 65001 >nul
cd /d "%~dp0"

set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

if exist ".venv\Scripts\python.exe" (
    set PY=.venv\Scripts\python.exe
) else (
    set PY=python
)

if not exist "logs" mkdir logs

rem Skip weekends (0=Sunday, 6=Saturday)
for /f %%d in ('powershell -NoProfile -Command "(Get-Date).DayOfWeek.value__"') do set DOW=%%d
if "%DOW%"=="0" exit /b 0
if "%DOW%"=="6" exit /b 0

for /f %%m in ('powershell -NoProfile -Command "Get-Date -Format yyyyMM"') do set YM=%%m
set LOG=logs\daily_%YM%.log
echo. >> "%LOG%"
echo ===== %date% %time% ===== >> "%LOG%"
%PY% -m etf_tracker daily >> "%LOG%" 2>&1
set RC=%ERRORLEVEL%
echo [%time%] exit code %RC% >> "%LOG%"

rem Exit code 2 = some fetches failed, 1 = crashed. Either way pop a Windows
rem notification: in Aug 2026 a whole month of data was lost to a failure that
rem only ever showed up in this log. notify.ps1 does not depend on Python.
if not "%RC%"=="0" powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0notify.ps1" -Kind fetch_failed -Log "%~dp0%LOG%"
exit /b %RC%
