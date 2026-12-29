@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "PYTHON=%~dp0python\python.exe"
set "PTH_FILE=%~dp0python\python313._pth"
set "GET_PIP=%TEMP%\tape_archiver_get_pip.py"

echo ==============================
echo   Installing dependencies...
echo ==============================

if not exist "%PYTHON%" (
    echo ERROR: Embedded Python not found: "%PYTHON%"
    pause
    exit /b 1
)

echo.
echo Using embedded Python:
"%PYTHON%" --version
if errorlevel 1 (
    echo ERROR: Embedded Python could not be started.
    pause
    exit /b 1
)

REM Enable site-packages and project root for the Windows embeddable Python distribution.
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
            echo Enabling site-packages in python313._pth...
            powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=$env:PTH_FILE; $c=Get-Content -LiteralPath $p; $c=$c -replace '^#import site$','import site'; Set-Content -LiteralPath $p -Value $c -Encoding ASCII"
            if errorlevel 1 (
                echo ERROR: Could not update python313._pth.
                pause
                exit /b 1
            )
        ) else (
            echo import site>>"%PTH_FILE%"
        )
    )
) else (
    echo WARNING: python313._pth not found; continuing with current configuration.
)

echo.
echo Checking pip...
"%PYTHON%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo pip is missing. Trying ensurepip...
    "%PYTHON%" -m ensurepip --upgrade
    "%PYTHON%" -m pip --version >nul 2>&1

    if errorlevel 1 (
        echo ensurepip is unavailable. Downloading official get-pip.py...
        where curl.exe >nul 2>&1
        if errorlevel 1 (
            echo ERROR: curl.exe is unavailable; cannot install pip.
            pause
            exit /b 1
        )

        curl.exe -fL --retry 3 "https://bootstrap.pypa.io/get-pip.py" -o "%GET_PIP%"
        if errorlevel 1 (
            echo ERROR: Could not download get-pip.py.
            pause
            exit /b 1
        )

        "%PYTHON%" "%GET_PIP%"
        set "BOOTSTRAP_EXIT=!ERRORLEVEL!"
        del "%GET_PIP%" >nul 2>&1

        if not "!BOOTSTRAP_EXIT!"=="0" (
            echo WARNING: get-pip.py returned exit code !BOOTSTRAP_EXIT!.
            echo Verifying whether pip was installed anyway...
        )
    )
)

REM Verify pip itself instead of relying only on the bootstrap script's exit code.
"%PYTHON%" -m pip --version
if errorlevel 1 (
    echo ERROR: pip is still unavailable after installation attempt.
    pause
    exit /b 1
)

if not exist "requirements.txt" (
    echo ERROR: requirements.txt not found in "%CD%".
    pause
    exit /b 1
)

echo.
echo Installing requirements...
"%PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo ERROR: Dependency installation failed.
    pause
    exit /b 1
)

echo.
echo ==============================
echo   Installation completed!
echo ==============================
pause
exit /b 0
