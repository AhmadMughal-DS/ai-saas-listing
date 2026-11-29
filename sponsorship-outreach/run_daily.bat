@echo off
chcp 65001 > nul
set PYTHONIOENCODING=utf-8
rem Unbuffered: every line reaches the log at once. Buffered output was lost when a run was stopped.
set PYTHONUNBUFFERED=1
call "d:\company page\ai-saas-listing\sponsorship-outreach\ensure_env.bat"
cd /d "d:\company page\ai-saas-listing"

rem One log file per run day: sponsorship-outreach\logs\outreach-YYYY-MM-DD.log
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "TODAY=%%d"
if not exist "sponsorship-outreach\logs" mkdir "sponsorship-outreach\logs"
set "LOG=sponsorship-outreach\logs\outreach-%TODAY%.log"

echo =================================================== >> "%LOG%"
echo ToolverAI Daily 10 PM Outreach Runner >> "%LOG%"
echo Started at: %date% %time% >> "%LOG%"
echo =================================================== >> "%LOG%"

"C:\Users\HP\AppData\Local\Python\bin\python.exe" -u "sponsorship-outreach\daily_runner.py" --live >> "%LOG%" 2>&1

echo Finished at: %date% %time% (exit code %errorlevel%) >> "%LOG%"
