@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "MODE=--desktop"
if /i "%~1"=="--codex" set "MODE=--codex"
if /i "%~1"=="--check" set "MODE=--check"
if /i "%~1"=="--enable-local-daily" set "MODE=--enable-local-daily"
if /i "%~1"=="--claim-task" set "MODE=--claim-task"
if not "%~1"=="" if /i not "%~1"=="%MODE%" exit /b 2
set "PYTHON=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%PYTHON%" (
    "%PYTHON%" -I -B -X utf8 -c "import sys,tomllib;sys.exit(sys.version_info[:2] < (3,11))" >nul 2>nul
    if not errorlevel 1 goto bundled
)
rem Use PATH explicitly. Do not search the unpacked folder for a launcher.
for %%I in (py.exe) do set "LAUNCHER=%%~$PATH:I"
if defined LAUNCHER (
    "%LAUNCHER%" -3 -I -B -X utf8 -c "import tomllib" >nul 2>nul
    if not errorlevel 1 goto launcher
)
for %%I in (python.exe) do set "SYSTEM_PYTHON=%%~$PATH:I"
if defined SYSTEM_PYTHON (
    "%SYSTEM_PYTHON%" -I -B -X utf8 -c "import tomllib" >nul 2>nul
    if not errorlevel 1 goto system
)
echo Python 3.11+ with pythonw.exe is required. Please open Codex Desktop or install Python.
set "RESULT=1"
goto done
:bundled
"%PYTHON%" -I -B -X utf8 "%~dp0install.py" %MODE%
goto result
:launcher
"%LAUNCHER%" -3 -I -B -X utf8 "%~dp0install.py" %MODE%
goto result
:system
"%SYSTEM_PYTHON%" -I -B -X utf8 "%~dp0install.py" %MODE%
:result
set "RESULT=%ERRORLEVEL%"
:done
if /i "%MODE%"=="--desktop" if not "%RESULT%"=="0" pause
exit /b %RESULT%
