@echo off
REM ── S1 看门狗：检查 GitHub 上的每日扫描完成没有，没完成就触发补扫 ──
REM 由 Windows 计划任务 S1Watchdog 调用（北京时间 11:30 / 15:30 / 19:30，错过可补跑）。
REM 注册：schtasks /create /tn "S1Watchdog" /xml watchdog_task.xml /f
REM 卸载：schtasks /delete /tn "S1Watchdog" /f
setlocal

cd /d "%~dp0"
set "PYTHONUTF8=1"

REM 优先用实际的 Python 解释器（任务计划下 WindowsApps 别名可能失效）
set "PY=C:\Users\shuyongzhang\AppData\Local\Python\pythoncore-3.14-64\python.exe"
if not exist "%PY%" set "PY=python"

echo [%date% %time%] watchdog 开始 >> "%~dp0watchdog.log"
"%PY%" "%~dp0watchdog.py" >> "%~dp0watchdog.log" 2>&1
set RC=%ERRORLEVEL%
echo [%date% %time%] watchdog 结束 (exit=%RC%) >> "%~dp0watchdog.log"

endlocal
exit /b %RC%
