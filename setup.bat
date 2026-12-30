@echo off
title YouTube Playlist Downloader — Setup
color 0A

echo.
echo ============================================
echo   YouTube Playlist Downloader — Setup
echo ============================================
echo.

:: Check Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python is not installed or not in PATH.
    echo Please install Python 3.9+ from https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during installation.
    pause
    exit /b 1
)

echo [OK] Python found.
echo.

:: Upgrade pip silently
echo [1/4] Upgrading pip...
python -m pip install --upgrade pip --quiet
echo Done.
echo.

:: Install Python requirements
echo [2/4] Installing Python packages (flask, yt-dlp)...
pip install -r requirements.txt --quiet
if %errorlevel% neq 0 (
    echo [ERROR] Failed to install Python packages.
    pause
    exit /b 1
)
echo Done.
echo.

:: Check for ffmpeg
echo [3/4] Checking for ffmpeg...
ffmpeg -version >nul 2>&1
if %errorlevel% neq 0 (
    echo ffmpeg not found. Attempting to install via winget...
    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
    if %errorlevel% neq 0 (
        echo.
        echo [WARNING] Could not auto-install ffmpeg.
        echo Please download ffmpeg manually from: https://ffmpeg.org/download.html
        echo And add it to your system PATH.
        echo.
        echo You can still use the tool but videos may download without merging audio+video.
        echo.
    ) else (
        echo [OK] ffmpeg installed successfully.
    )
) else (
    echo [OK] ffmpeg already installed.
)
echo.

:: Done
echo [4/4] Setup complete!
echo.
echo ============================================
echo   Run "run.bat" to start the downloader!
echo ============================================
echo.
pause
