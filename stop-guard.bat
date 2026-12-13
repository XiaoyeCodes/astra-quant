@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "RUN=python"
if exist ".venv-studio\Scripts\python.exe" set "RUN=.venv-studio\Scripts\python.exe"
if exist "runtime\python.exe" (
  set "RUN=runtime\python.exe"
  set "ASTRA_DATA=%~dp0data"
)
"%RUN%" -B tools\studio_guard.py --stop %*
if errorlevel 1 (
  if "%~1"=="" pause
  exit /b 1
)
exit /b 0
