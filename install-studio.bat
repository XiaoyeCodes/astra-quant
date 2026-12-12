@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
python -B -c "import sys;assert sys.version_info >= (3,11)" >nul 2>&1
if errorlevel 1 (
  echo Python 3.11 or newer is required on PATH.
  exit /b 1
)
if not exist ".venv-studio\Scripts\python.exe" python -m venv ".venv-studio"
if errorlevel 1 exit /b 1
".venv-studio\Scripts\python.exe" -m pip install --disable-pip-version-check -r bridge\requirements-studio.txt
if errorlevel 1 exit /b 1
".venv-studio\Scripts\python.exe" -m pip check
exit /b %ERRORLEVEL%
