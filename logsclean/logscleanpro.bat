@echo off
setlocal
set "TARGET=%~1"
if "%TARGET%"=="" set /p "TARGET=Input forced project/article/level or project/level: "
if "%TARGET%"=="" (
    echo Target is required.
    pause
    exit /b 2
)
set "DRY_RUN="
if /I "%~2"=="--dry-run" set "DRY_RUN=-DryRun"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0logscleanpro.ps1" -Target "%TARGET%" %DRY_RUN%
exit /b %ERRORLEVEL%
