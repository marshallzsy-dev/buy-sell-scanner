@echo off
REM -- S1 watchdog: check today's GitHub scan; trigger dispatch if missing.
REM Called by Windows Task Scheduler "S1Watchdog" (Beijing 11:30 / 15:30 / 19:30, catch-up if missed).
REM Register: schtasks /create /tn "S1Watchdog" /xml watchdog_task.xml /f
REM Remove:   schtasks /delete /tn "S1Watchdog" /f
REM (Chinese docs: DEPLOY.md / watchdog.py)
setlocal

cd /d "%~dp0"
set "PYTHONUTF8=1"

REM prefer the real python.exe (WindowsApps alias may fail under Task Scheduler)
set "PY=C:\Users\shuyongzhang\AppData\Local\Python\pythoncore-3.14-64\python.exe"
if not exist "%PY%" set "PY=python"

echo [%date% %time%] watchdog start >> "%~dp0watchdog.log"
"%PY%" "%~dp0watchdog.py" >> "%~dp0watchdog.log" 2>&1
set RC=%ERRORLEVEL%
echo [%date% %time%] watchdog end (exit=%RC%) >> "%~dp0watchdog.log"

endlocal
exit /b %RC%
