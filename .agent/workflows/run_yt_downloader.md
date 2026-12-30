---
description: How to set up and run the YouTube Playlist Downloader
---

# YouTube Playlist Downloader Workflow

## First-time Setup (run once)

1. Open a terminal in `c:\Users\priya\Music\YT`
2. Run:
```
setup.bat
```
This installs Python packages (`flask`, `yt-dlp`) and ffmpeg.

## Running the App

// turbo
3. Double-click `run.bat` OR run in terminal:
```
cd c:\Users\priya\Music\YT && python app.py
```
The browser will open at http://localhost:5000 automatically.

## Using the App

4. Paste a YouTube playlist URL into the input box and click **Fetch Playlist**.
5. Verify the playlist preview (thumbnails + video count).
6. Click **Browse** to pick your save folder, or type a path manually.
7. Click **Start Download** — real-time progress bars will appear for every video.
8. Once finished, a ✅ banner confirms completion. Files are saved as `.mp4` at highest HD quality.

## Stopping the App

9. Press `Ctrl+C` in the terminal window where the server is running.
