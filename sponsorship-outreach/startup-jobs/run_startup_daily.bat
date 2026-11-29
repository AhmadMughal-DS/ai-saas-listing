@echo off
rem Daily startup job outreach: inbox pass, then find + email today's startups (DAILY_LIMIT in .env).
chcp 65001 > nul
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1
cd /d "d:\company page\ai-saas-listing\sponsorship-outreach\startup-jobs"

for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "TODAY=%%d"
if not exist "logs" mkdir "logs"
set "LOG=logs\startups-%TODAY%.log"

echo ==== Startup outreach started %date% %time% ==== >> "%LOG%"
"C:\Users\HP\AppData\Local\Python\bin\python.exe" -u startup_outreach.py monitor >> "%LOG%" 2>&1
"C:\Users\HP\AppData\Local\Python\bin\python.exe" -u startup_outreach.py run --live >> "%LOG%" 2>&1
echo ==== Finished %date% %time% (exit code %errorlevel%) ==== >> "%LOG%"
