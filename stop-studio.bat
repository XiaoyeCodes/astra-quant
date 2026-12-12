@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "RUN=python"
if exist ".venv-studio\Scripts\python.exe" set "RUN=.venv-studio\Scripts\python.exe"
"%RUN%" -B tools\studio.py stop
if errorlevel 1 pause
