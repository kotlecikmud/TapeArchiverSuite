@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PYTHON=%~dp0python\python.exe"

echo ==============================
echo   Updating application...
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

"%PYTHON%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: pip is not available.
    echo Run install.bat first to initialize the embedded Python environment.
    pause
    exit /b 1
)

echo.
echo Pulling latest code from Git...
git pull
if errorlevel 1 (
    echo ERROR: git pull failed. Update aborted.
    pause
    exit /b 1
)

if not exist "requirements.txt" (
    echo ERROR: requirements.txt not found in "%CD%".
    pause
    exit /b 1
)

echo.
echo Updating pip...
"%PYTHON%" -m pip install --upgrade pip
if errorlevel 1 (
    echo ERROR: Failed to update pip.
    pause
    exit /b 1
)

echo.
echo Updating dependencies...
"%PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo ERROR: Dependency update failed.
    pause
    exit /b 1
)

echo.
echo ==============================
echo   Update completed!
echo ==============================
pause
exit /b 0
