@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Python virtual environment was not found.
    echo Follow the installation steps in README.md, then run this launcher again.
    pause
    exit /b 1
)
if not exist "NodeXmlExporterOptix.py" (
    echo NodeXmlExporterOptix.py was not found beside this launcher.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" NodeXmlExporterOptix.py gui
if errorlevel 1 (
    echo.
    echo The exporter stopped with an error. See the details above.
    pause
    exit /b 1
)
exit /b 0
