@echo off
rem Starts VC Control for this Windows user. No admin rights are needed.
setlocal
cd /d "%~dp0"
title VC Control
if not defined VCC_DATA_DIR set "VCC_DATA_DIR=%LOCALAPPDATA%\VCControl"
set "VENV=%VCC_DATA_DIR%\program"
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python 3.11 or newer is needed. Get it free from https://www.python.org/downloads/windows/
  echo In the installer, leave "Use admin privileges" unticked, then run this file again.
  goto :stop
)
"%VENV%\Scripts\python.exe" -c "" >nul 2>&1 && fc /b requirements.txt "%VENV%\installed.txt" >nul 2>&1 && goto :run
echo Preparing VC Control. This happens on the first start and after updates.
%PY% -m venv --clear "%VENV%" || goto :failed
"%VENV%\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check --only-binary :all: -r requirements.txt || goto :failed
copy /y requirements.txt "%VENV%\installed.txt" >nul
:run
"%VENV%\Scripts\python.exe" -m vccontrol --open %*
if errorlevel 1 goto :stop
exit /b 0
:failed
echo The setup did not finish. Check the internet connection and run this file again.
:stop
if not defined VCC_NO_PAUSE pause
exit /b 1
