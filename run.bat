@echo off
title YouTube Playlist Downloader
color 0A

echo.
echo ============================================
echo   YouTube Playlist Downloader
echo ============================================
echo.
echo Starting server at http://localhost:5000
echo Press Ctrl+C to stop.
echo.

python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python is not installed or not in PATH.
    echo Please run setup.bat or install Python 3.10+ and add it to PATH.
    pause
    exit /b 1
)

echo  Open your browser and go to:  http://localhost:5000
echo.

:: Start Flask app
python app.py

pause
