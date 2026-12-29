@echo off
setlocal
TITLE Tape_Data_Encoder_and_Decoder

REM Always run from the project root (the folder this file is in)
cd /d "%~dp0"

set "PYTHON=%~dp0python\\python.exe"
set "PTH_FILE=%~dp0python\\python313._pth"

if not exist "%PYTHON%" (
    echo ERROR: Embedded Python was not found.
    echo Expected: "%PYTHON%"
    echo Please ensure the python/ folder is present or run install.bat.
    pause
    exit /b 1
)

REM Ensure python313._pth includes '..' and 'import site' for module resolution
if exist "%PTH_FILE%" (
    findstr /x /c:".." "%PTH_FILE%" >nul
    if errorlevel 1 (
        echo Adding project root to python313._pth...
        echo ..>>"%PTH_FILE%"
    )
    findstr /x /c:"import site" "%PTH_FILE%" >nul
    if errorlevel 1 (
        findstr /x /c:"#import site" "%PTH_FILE%" >nul
        if not errorlevel 1 (
            powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=$env:PTH_FILE; $c=Get-Content -LiteralPath $p; $c=$c -replace '^#import site$','import site'; Set-Content -LiteralPath $p -Value $c -Encoding ASCII" >nul 2>&1
        ) else (
            echo import site>>"%PTH_FILE%"
        )
    )
)

echo Starting Unified Tape Data Encoder and Decoder App...
"%PYTHON%" main.py
set "APP_EXIT=%ERRORLEVEL%"

if not "%APP_EXIT%"=="0" (
    echo.
    echo Application exited with code %APP_EXIT%.
)
pause
exit /b %APP_EXIT%
