@echo off
title PW Engine Pro - Bulk & Direct Downloader
cd /d "%~dp0"

echo =======================================================
echo          PW Engine Pro - Localhost Launcher
echo =======================================================
echo.
echo Starting Server at http://localhost:5000 ...
echo Browser automatically khul jayega...
echo (Band karne ke liye ye window band karein ya Ctrl+C dabayein)
echo.

:: Automatically open browser after 2 seconds in background
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://localhost:5000"

:: Run the Flask App
python app.py

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] Application band ho gayi with error code: %ERRORLEVEL%
    pause
)
