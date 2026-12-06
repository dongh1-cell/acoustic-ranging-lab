@echo off
setlocal
cd /d "%~dp0"
set "RANGE_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%RANGE_PY%" (
    python -m venv ".venv"
    if errorlevel 1 goto failed
)
"%RANGE_PY%" -c "import numpy, scipy, sounddevice, matplotlib, PySide6; from PySide6 import QtQuick, QtQml; assert PySide6.__version_info__[:2] >= (6, 8)" >nul 2>nul
if errorlevel 1 (
    "%RANGE_PY%" -m pip install -r "pc\requirements.txt"
    if errorlevel 1 goto failed
)
"%RANGE_PY%" "pc\anchor.py"
if errorlevel 1 goto failed
exit /b 0
:failed
echo Could not start the anchor. See README.md and the message above.
pause
exit /b 1
