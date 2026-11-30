@echo off
rem ai-gitgen desktop app launcher (double-click). ASCII only: cmd reads .bat files in the OEM code page.
setlocal
cd /d "%~dp0"

set "PY="
for %%P in (py python) do (
  if not defined PY (
    %%P -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul && set "PY=%%P"
  )
)
if not defined PY (
  echo [ERROR] Python 3.10 or later was not found. Install it from https://www.python.org/downloads/
  pause
  exit /b 1
)

%PY% -c "import requests, dotenv" >nul 2>nul
if errorlevel 1 (
  echo Required packages are missing: requests, python-dotenv
  choice /c YN /m "Install them now with pip"
  if errorlevel 2 exit /b 1
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 (
    pause
    exit /b 1
  )
)

rem Run with pythonw.exe of the same Python so that no console window stays open.
for /f "delims=" %%I in ('%PY% -c "import os, sys; p = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'); print(p if os.path.isfile(p) else sys.executable)"') do set "PYW=%%I"
start "" "%PYW%" main.py app %*
