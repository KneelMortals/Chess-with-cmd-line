@echo off
rem Start Chess on Windows.
rem
rem On first use this creates .\venv, installs the dependencies, and then
rem starts the client. The client asks for a Lichess token once and stores
rem it in Windows Credential Manager.
rem
rem Labels are used instead of parenthesised blocks on purpose: inside a
rem block, %ERRORLEVEL% is expanded before the command runs, which would
rem lose the exit code of the client.

setlocal
set "PROJECT_DIR=%~dp0"
set "RUNNER=%PROJECT_DIR%run.py"

if defined PYTHON goto use_python

rem The Python launcher is installed with Python on Windows and always
rem starts Python 3.
where py >nul 2>nul
if not errorlevel 1 goto use_py

where python >nul 2>nul
if not errorlevel 1 goto use_python_path

echo Error: Python 3.11 or newer was not found.
echo Install it from https://www.python.org/downloads/ and try again.
echo Add it to PATH, or set the PYTHON variable to the full path of the
echo python.exe that should create the virtual environment.
exit /b 1

:use_python
"%PYTHON%" "%RUNNER%" %*
exit /b %ERRORLEVEL%

:use_py
py -3 "%RUNNER%" %*
exit /b %ERRORLEVEL%

:use_python_path
python "%RUNNER%" %*
exit /b %ERRORLEVEL%
