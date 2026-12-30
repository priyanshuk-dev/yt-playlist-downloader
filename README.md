# PlaylistDL — YouTube Playlist Downloader

PlaylistDL is a local web application for downloading entire YouTube playlists or individual videos at the highest available quality (up to 4K/8K). It pairs a clean browser UI with a local Flask server and `yt-dlp` + `ffmpeg` pipeline to fetch, merge, and archive videos with real-time Server-Sent Events (SSE) progress tracking.

## Architecture

Here is an overview of the PlaylistDL system architecture:

![PlaylistDL Architecture](docs/architecture.svg)

## Key Features

- **Full Playlist & Single Video Support**: Paste any YouTube playlist, video, Shorts, or channel URL to preview entries and select all or specific videos to download.
- **Highest Quality Stream Merging**: Automatically selects `bestvideo+bestaudio` (VP9/AV1/H.264 + Opus/M4A) and muxes them with `ffmpeg` into clean `.mp4` files, with automatic `ffmpeg.exe` path discovery.
- **Real-Time SSE Progress**: Streams per-video percentage, download speed, ETA, and overall playlist progress over `/api/progress/<job_id>` with automatic reconnect recovery.
- **Resumable Download Archive**: Tracks completed video IDs in `.ytdl-archive.txt` inside the destination folder so interrupted playlists resume without re-downloading finished videos.
- **Per-Video Retry, Cancellation & Folder Picker**: Cancel active jobs mid-stream, retry individual failed items, and choose destination folders via a native Windows dialog (`/api/browse`).
- **Built-in Guards**: Per-IP rate limiting, strict YouTube URL regex validation, blocked system-directory checks, and Windows-safe filename sanitization.

## Tech Stack

- **Backend**: Python 3, Flask, Flask-CORS, `yt-dlp`
- **Media Processing**: `ffmpeg` (auto-detected from `PATH` or local folders)
- **Frontend**: HTML5, CSS3, Vanilla JavaScript (`EventSource` SSE)

## Getting Started

1. **Install dependencies**

   ```bash
   pip install -r requirements.txt
   ```

   *(On Windows, you can also run `setup.bat` to install Python packages and `ffmpeg` via `winget`.)*

2. **Start the local server**

   ```bash
   python app.py
   ```

   Or double-click `run.bat` on Windows.

3. **Open the app**

   Visit `http://localhost:5000` in your browser, paste a YouTube playlist URL, choose your destination folder, and start downloading.
