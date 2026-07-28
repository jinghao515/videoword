@echo off
setlocal

if "%~1"=="" (
    set /p "PROJECT=Input project folder name, for example zrsy7: "
) else (
    set "PROJECT=%~1"
)

if "%PROJECT%"=="" (
    echo Project name is required.
    exit /b 2
)

set "MODE=%~2"
if "%MODE%"=="" set "MODE=Once"

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0prepare_videoword.ps1" -Project "%PROJECT%" -Mode "%MODE%"
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" pause
exit /b %EXIT_CODE%
