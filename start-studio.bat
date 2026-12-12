@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "RUN=python"
if exist ".venv-studio\Scripts\python.exe" set "RUN=.venv-studio\Scripts\python.exe"
if exist "runtime\python.exe" (
  set "RUN=runtime\python.exe"
  set "ASTRA_DATA=%~dp0data"
  set "WEB_DIR=%~dp0web"
)
"%RUN%" -B -c "import sys,starlette,uvicorn,websockets;assert sys.version_info >= (3,11) and int(websockets.__version__.split('.')[0]) >= 15" >nul 2>&1
if errorlevel 1 (
  call install-studio.bat
  if errorlevel 1 goto failed
  set "RUN=.venv-studio\Scripts\python.exe"
)
if /i "%~1"=="--headless" (
  "%RUN%" -B tools\studio.py serve --auto-port
) else (
  "%RUN%" -B tools\studio.py serve --open --auto-port
)
if errorlevel 1 goto failed
exit /b 0
:failed
echo ASTRA startup failed. See docs\STUDIO.md for recovery steps.
pause
exit /b 1
