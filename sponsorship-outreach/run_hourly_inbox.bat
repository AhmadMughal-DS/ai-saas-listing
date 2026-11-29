@echo off
chcp 65001 > nul
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1
call "d:\company page\ai-saas-listing\sponsorship-outreach\ensure_env.bat"
cd /d "d:\company page\ai-saas-listing"

rem One log file per day: sponsorship-outreach\logs\inbox-YYYY-MM-DD.log
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "TODAY=%%d"
if not exist "sponsorship-outreach\logs" mkdir "sponsorship-outreach\logs"
set "LOG=sponsorship-outreach\logs\inbox-%TODAY%.log"

echo --- Inbox check started %date% %time% --- >> "%LOG%"
"C:\Users\HP\AppData\Local\Python\bin\python.exe" -u "sponsorship-outreach\hourly_inbox_runner.py" >> "%LOG%" 2>&1
echo --- Finished %date% %time% (exit code %errorlevel%) --- >> "%LOG%"
