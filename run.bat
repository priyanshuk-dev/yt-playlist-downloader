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

echo  Open your browser and go to:  http://localhost:5000
echo.

:: Start Flask app
C:\Users\priya\AppData\Local\Programs\Python\Python313\python.exe app.py

pause
