@echo off
setlocal
cd /d "%~dp0"
py -3 -c "import sys, tkinter; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 (
    start "" pyw -3 -B "%~dp0monitor.py"
    exit /b 0
)
python -c "import sys, tkinter; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 (
    start "" pythonw -B "%~dp0monitor.py"
    exit /b 0
)
echo Install Python 3.11 or newer with Tcl/Tk from https://www.python.org/downloads/windows/
pause
exit /b 1
