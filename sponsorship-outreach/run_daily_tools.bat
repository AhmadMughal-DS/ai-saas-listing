@echo off
chcp 65001 > nul
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1
call "d:\company page\ai-saas-listing\sponsorship-outreach\ensure_env.bat"
set PYTHONUTF8=1
cd /d "d:\company page\ai-saas-listing\sponsorship-outreach"

rem One log file per day: sponsorship-outreach\logs\tools-YYYY-MM-DD.log
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set "TODAY=%%d"
if not exist "logs" mkdir "logs"
set "LOG=logs\tools-%TODAY%.log"

echo ===================================================  >> "%LOG%"
echo ToolverAI Daily Tools Pipeline  >> "%LOG%"
echo Started at: %date% %time%  >> "%LOG%"
echo ===================================================  >> "%LOG%"

".venv-scraper\Scripts\python.exe" -u "daily_tools_pipeline.py" --limit 30 --sheet --db >> "%LOG%" 2>&1

rem Self-heal: any tool the Sheet/outreach lists as live but the website does not serve
rem is re-imported here, so a listing URL can never stay a 404 for more than a day.
echo --- Listing self-heal (restore_missing_tools) ---  >> "%LOG%"
".venv-scraper\Scripts\python.exe" -u "restore_missing_tools.py" --db --limit 40 >> "%LOG%" 2>&1

echo Finished at: %date% %time%  >> "%LOG%"
