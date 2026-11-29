@echo off
cd /d "%~dp0"
python -m venv .venv
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
if errorlevel 1 exit /b 1
set "PLAYWRIGHT_BROWSERS_PATH=%~dp0data\browsers"
.venv\Scripts\python.exe -m playwright install chromium
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe -c "from clearprice.extraction.ocr import engine; engine()"
if errorlevel 1 exit /b 1
echo Setup complete. Double-click run.bat to open Clearprice.
pause
