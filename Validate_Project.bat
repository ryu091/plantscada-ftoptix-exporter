@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -B PlantScadaOffline.py --choose
set "result=%errorlevel%"
pause
exit /b %result%
