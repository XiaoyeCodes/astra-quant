@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "RUN=python"
if exist ".venv-studio\Scripts\python.exe" set "RUN=.venv-studio\Scripts\python.exe"
"%RUN%" -B -c "import sys,starlette,uvicorn;assert sys.version_info >= (3,11)" >nul 2>&1
if errorlevel 1 (
  call install-studio.bat
  if errorlevel 1 goto failed
  set "RUN=.venv-studio\Scripts\python.exe"
)
"%RUN%" -B tools\studio.py serve --open
if errorlevel 1 goto failed
exit /b 0
:failed
echo ASTRA startup failed. See docs\STUDIO.md for recovery steps.
pause
exit /b 1
