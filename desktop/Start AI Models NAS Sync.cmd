@echo off
rem AI Models NAS Sync on this PC (no NAS needed). Double-click to start; the app opens in your browser.
rem First start: sets up Python for the app in %LOCALAPPDATA%\AI Models NAS Sync\venv (about a minute).
setlocal
title AI Models NAS Sync
set "START_FILE=%~f0"
set "VENV=%LOCALAPPDATA%\AI Models NAS Sync\venv"
if exist "%VENV%\Scripts\python.exe" goto run

echo First start: setting up Python for the app (one time, about a minute)...
set "PY="
where py >nul 2>nul && set "PY=py -3"
if defined PY goto check
where python >nul 2>nul && set "PY=python"
if defined PY goto check
goto nopython

:check
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 goto nopython
%PY% -m venv "%VENV%"
if errorlevel 1 (
  echo Could not create "%VENV%".
  pause
  exit /b 1
)

:run
"%VENV%\Scripts\python.exe" "%~dp0launcher.py" %*
if errorlevel 1 pause
exit /b

:nopython
echo.
echo Python 3.10 or newer is needed and wasn't found.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo or open PowerShell and run:   winget install Python.Python.3.12
echo Then double-click this file again.
pause
exit /b 1
