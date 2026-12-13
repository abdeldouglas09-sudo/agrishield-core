@echo off
REM AgriShield launcher (Windows). First run installs everything.
cd /d "%~dp0"
if not exist .venv (
  echo ^>^> creating Python environment ^(first run only^)...
  python -m venv .venv || goto :error
  .venv\Scripts\python -m pip install --upgrade pip
  .venv\Scripts\pip install -r requirements.txt || goto :error
)
if not exist config.yaml (
  copy config.example.yaml config.yaml >nul
  echo ^>^> created config.yaml: edit it ^(camera IP/user/password, location^), then run start.bat again
  pause
  exit /b 1
)
.venv\Scripts\python -m agrishield --config config.yaml %*
pause
exit /b 0
:error
echo Installation failed. Install Python 3.10+ from python.org ^(tick "Add to PATH"^).
pause
exit /b 1
