"""
app.py — Flask web server for YouTube Playlist Downloader.
"""

import os
import json
import time
import threading
from flask import Flask, render_template, request, jsonify, Response, stream_with_context
from flask_cors import CORS
import downloader

app = Flask(__name__)

_raw_origins = os.environ.get("ALLOWED_ORIGINS", "").strip()
_allowed_origins = (
    [o.strip() for o in _raw_origins.split(",") if o.strip()]
    if _raw_origins
    else ["http://localhost:5000", "http://127.0.0.1:5000"]
)
CORS(app, resources={r"/api/*": {"origins": _allowed_origins}})


@app.after_request
def _add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

# Simple per-IP rate limiter for download endpoint
_rate_limit: dict[str, list] = {}
_rate_lock = threading.Lock()
RATE_LIMIT_WINDOW = 60   # seconds
RATE_LIMIT_MAX = 10      # max requests per window


def _check_rate_limit(ip: str) -> bool:
    """Returns True if the request is allowed, False if rate-limited."""
    now = time.time()
    with _rate_lock:
        times = _rate_limit.get(ip, [])
        times = [t for t in times if now - t < RATE_LIMIT_WINDOW]
        if len(times) >= RATE_LIMIT_MAX:
            _rate_limit[ip] = times
            return False
        times.append(now)
        _rate_limit[ip] = times
        return True


# ─── Routes ────────────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/fetch-info", methods=["POST"])
def fetch_info():
    ip = request.remote_addr or "unknown"
    if not _check_rate_limit(ip):
        return jsonify({"error": "Too many requests. Please wait a moment."}), 429

    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()

    valid, result = downloader.validate_youtube_url(url)
    if not valid:
        return jsonify({"error": result}), 400

    info = downloader.get_playlist_info(result)
    if "error" in info:
        return jsonify(info), 400

    return jsonify(info)


@app.route("/api/download", methods=["POST"])
def start_download():
    ip = request.remote_addr or "unknown"
    if not _check_rate_limit(ip):
        return jsonify({"error": "Too many requests. Please wait a moment."}), 429

    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    save_path = str(data.get("save_path", "")).strip()
    videos = data.get("videos", [])

    # Validate URL
    url_valid, url_result = downloader.validate_youtube_url(url)
    if not url_valid:
        return jsonify({"error": url_result}), 400

    # Validate save path
    path_valid, path_result = downloader.validate_save_path(save_path)
    if not path_valid:
        return jsonify({"error": path_result}), 400

    # Ensure save directory exists
    try:
        os.makedirs(path_result, exist_ok=True)
    except Exception as e:
        return jsonify({"error": f"Cannot create directory: {str(e)[:100]}"}), 400

    # Sanitize videos list
    if not isinstance(videos, list) or len(videos) == 0:
        return jsonify({"error": "No videos provided."}), 400

    safe_videos = []
    for v in videos[:500]:  # cap at 500 videos
        if isinstance(v, dict):
            vid_url = str(v.get("url", "")).strip()
            # Each video URL must also be YouTube
            vid_valid, _ = downloader.validate_youtube_url(vid_url)
            if vid_valid:
                safe_videos.append({
                    "id": str(v.get("id", ""))[:64],
                    "title": str(v.get("title", "Unknown"))[:200],
                    "url": vid_url,
                    "thumbnail": str(v.get("thumbnail", ""))[:500],
                })

    if not safe_videos:
        return jsonify({"error": "No valid YouTube video URLs found in the playlist."}), 400

    job_id = downloader.create_job(url_result, path_result, safe_videos)
    return jsonify({"job_id": job_id})


@app.route("/api/progress/<job_id>")
def progress_stream(job_id: str):
    """Server-Sent Events stream for real-time download progress."""
    # Sanitize job_id
    job_id = job_id.strip()[:36]
    if not job_id:
        return jsonify({"error": "Invalid job ID"}), 400

    def generate():
        last_state = None
        timeout = 3600  # max 1 hour stream
        start = time.time()

        while time.time() - start < timeout:
            job = downloader.get_job(job_id)
            if not job:
                yield f"data: {json.dumps({'error': 'Job not found'})}\n\n"
                break

            state = json.dumps({
                "status": job["status"],
                "overall_percent": job["overall_percent"],
                "completed_count": job["completed_count"],
                "total_count": len(job["videos"]),
                "current_index": job.get("current_index", 0),
                "videos": job["videos"],
            })

            if state != last_state:
                yield f"data: {state}\n\n"
                last_state = state

            if job["status"] in ("done", "cancelled", "error"):
                break

            time.sleep(1.0)  # 1 s polling — halves CPU vs 0.5 s

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/cancel/<job_id>", methods=["POST"])
def cancel_job(job_id: str):
    job_id = job_id.strip()[:36]
    success = downloader.cancel_job(job_id)
    if success:
        return jsonify({"message": "Download cancellation requested."})
    return jsonify({"error": "Job not found or already finished."}), 404


@app.route("/api/jobs")
def list_jobs():
    return jsonify(downloader.list_jobs())


@app.route("/api/job/<job_id>")
def get_job_snapshot(job_id: str):
    """Lightweight REST endpoint: returns current job state for reconnect catch-up.
    Used by the frontend SSE reconnect logic to instantly restore progress UI
    without waiting for the next SSE event.
    """
    job_id = job_id.strip()[:36]
    summary = downloader.get_job_summary(job_id)
    if not summary:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(summary)


@app.route("/api/retry/<job_id>/<int:video_index>", methods=["POST"])
def retry_video(job_id: str, video_index: int):
    """Retry a single failed video within an existing job."""
    job_id = job_id.strip()[:36]
    success, err = downloader.retry_video(job_id, video_index)
    if success:
        return jsonify({"message": "Retry started."})
    return jsonify({"error": err}), 400


@app.route("/api/check-archive", methods=["POST"])
def check_archive():
    """Check if a download folder already has a yt-dlp archive (i.e. can be resumed)."""
    data = request.get_json(silent=True) or {}
    save_path = str(data.get("save_path", "")).strip()
    if not save_path:
        return jsonify({"exists": False, "count": 0})
    result = downloader.check_archive(save_path)
    return jsonify(result)


@app.route("/api/cookie-status")
def cookie_status():
    """Returns sanitized cookie authentication status without exposing local paths."""
    src = downloader._COOKIE_SOURCE
    return jsonify({
        "enabled": bool(src),
        "mode": src[0] if src else None,
    })


@app.route("/api/browse", methods=["POST"])
def browse_folder():
    """Opens a native desktop folder picker when running locally with GUI support."""
    if downloader.DOWNLOAD_ROOT:
        return jsonify({"error": "Folder browsing is disabled in server deployment mode."}), 403
    try:
        import tkinter
        import tkinter.filedialog
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        folder = tkinter.filedialog.askdirectory(title="Select Download Folder")
        root.destroy()
        if folder:
            valid, result = downloader.validate_save_path(folder)
            if valid:
                return jsonify({"path": result})
            return jsonify({"error": result}), 400
        return jsonify({"path": ""})
    except ImportError:
        return jsonify({"error": "Folder picker is unavailable in this headless environment."}), 501
    except Exception as e:
        return jsonify({"error": f"Could not open folder dialog: {str(e)[:100]}"}), 500


# ─── Main ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    print("\n" + "=" * 50)
    print("  YouTube Playlist Downloader")
    print(f"  Running at http://{host}:{port}")
    print("  Press Ctrl+C to stop.")
    print("=" * 50 + "\n")
    app.run(host=host, port=port, debug=False, threaded=True)
