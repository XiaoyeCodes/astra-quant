@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if exist ".venv-studio\Scripts\pythonw.exe" (
  start "" ".venv-studio\Scripts\pythonw.exe" -B -I -X utf8 "tools\studio_demo_session.py"
) else (
  python -B -I -X utf8 "tools\studio_demo_session.py"
)
