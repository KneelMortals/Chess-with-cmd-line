@echo off
rem Start Chess on Windows.
rem
rem On first use this creates .\venv, installs the dependencies, and then
rem starts the client. The client asks for a Lichess token once and stores
rem it in Windows Credential Manager.

setlocal
set "PROJECT_DIR=%~dp0"
if defined PYTHON (
  "%PYTHON%" "%PROJECT_DIR%run.py" %*
) else (
  python "%PROJECT_DIR%run.py" %*
)
exit /b %ERRORLEVEL%
