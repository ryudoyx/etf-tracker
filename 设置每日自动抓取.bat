@echo off
rem Keep this file ASCII-only: cmd re-parses following lines after chcp.
chcp 65001 >nul
cd /d "%~dp0"

echo ================================================
echo   Register daily fetch (weekdays 15:30)
echo ================================================
echo.
echo Minute data is only kept for a few days at the
echo source. A missed day is lost permanently.
echo.

schtasks /create /tn "ETF_volume_daily_fetch" /tr "\"%~dp0daily_fetch.bat\"" /sc weekly /d MON,TUE,WED,THU,FRI /st 15:30 /f

if errorlevel 1 (
    echo.
    echo [x] Failed. Try running as administrator.
) else (
    echo.
    echo [v] Registered.
    echo     Check:  schtasks /query /tn "ETF_volume_daily_fetch"
    echo     Remove: schtasks /delete /tn "ETF_volume_daily_fetch" /f
    echo.
    echo     Note: it will NOT catch up if the PC is off or
    echo     asleep at 15:30. Check the dates shown in the
    echo     web UI every few days.
)
echo.
pause
