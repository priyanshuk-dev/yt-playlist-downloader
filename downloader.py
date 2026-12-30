"""
downloader.py — yt-dlp wrapper for the YouTube Playlist Downloader.
Handles URL validation, path sanitization, progress tracking, and download management.

Bug fixes applied:
  - Auto-detects ffmpeg path even when not in system PATH
  - Correct format string with audio-only fallback (bestaudio → .mp4 container)
  - Removed conflicting FFmpegVideoConvertor postprocessor
  - Deep-copy job videos on read to avoid race conditions
  - Uses per-video index (not playlist_index) for output filename
  - Sanitizes illegal Windows filename characters
  - Builds thumbnail URLs manually when flat extract omits them
  - Cancellation now raises DownloadError via a custom hook to stop current video
"""

import re
import os
import copy
import uuid
import shutil
import threading
import time
from pathlib import Path
import yt_dlp

# ─── Security: allowed URL patterns ────────────────────────────────────────────
YOUTUBE_URL_PATTERN = re.compile(
    r'^https://(www\.)?(youtube\.com/(playlist\?|watch\?|shorts/|@)|youtu\.be/)',
    re.IGNORECASE
)

# System paths that should never be used as download destinations
BLOCKED_PATHS = [
    "C:\\Windows",
    "C:\\Program Files",
    "C:\\Program Files (x86)",
    "C:\\ProgramData",
    "C:\\System",
    "C:\\Users\\Default",
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/var",
    "/root",
    "/proc",
    "/sys",
    "/boot",
    "/lib",
    "/lib64",
    "/dev",
    "/opt",
]

# Optional sandbox root for server/cloud deployments
DOWNLOAD_ROOT = os.environ.get("YT_DOWNLOAD_ROOT", "").strip()

# Windows reserved filename characters (includes Unicode fullwidth lookalikes)
_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65]')
_RESERVED_NAMES = re.compile(
    r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)', re.IGNORECASE
)

# ─── ffmpeg auto-detection ──────────────────────────────────────────────────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def _find_ffmpeg() -> str | None:
    """
    Exhaustive search for ffmpeg.exe on Windows.
    Returns the directory containing ffmpeg.exe, or None if not found.
    When None is returned, yt-dlp will NOT attempt to call ffmpeg
    (we do this deliberately to avoid [Errno 22] from calling a missing binary).
    """
    import subprocess

    def _test_ffmpeg(folder: str) -> bool:
        """Verify ffmpeg.exe in folder actually runs without error."""
        exe = os.path.join(folder, "ffmpeg.exe")
        if not os.path.isfile(exe):
            return False
        try:
            result = subprocess.run(
                [exe, "-version"],
                capture_output=True, timeout=5
            )
            return result.returncode == 0
        except Exception:
            return False

    # 1. Check PATH first
    found = shutil.which("ffmpeg")
    if found:
        folder = os.path.dirname(found)
        if _test_ffmpeg(folder):
            print(f"[ffmpeg] Found in PATH: {folder}")
            return None  # None = use PATH, yt-dlp default

    # 2. Check next to this script (user may have placed ffmpeg.exe here)
    candidates = [
        _SCRIPT_DIR,
        os.path.join(_SCRIPT_DIR, "ffmpeg"),
        os.path.join(_SCRIPT_DIR, "ffmpeg", "bin"),
    ]

    # 3. Common Windows install locations
    candidates += [
        r"C:\ffmpeg\bin",
        r"C:\ffmpeg",
        r"C:\Program Files\ffmpeg\bin",
        r"C:\Program Files\ffmpeg",
        r"C:\ProgramData\chocolatey\bin",
        r"C:\tools\ffmpeg\bin",
        r"C:\tools\ffmpeg",
        r"C:\Program Files\ffmpeg-gyan\bin",
    ]

    # 4. WinGet installs
    localappdata = os.environ.get("LOCALAPPDATA", "")
    if localappdata:
        winget_base = os.path.join(localappdata, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(winget_base):
            for entry in os.listdir(winget_base):
                if "ffmpeg" in entry.lower() or "gyan" in entry.lower():
                    for root, dirs, files in os.walk(
                        os.path.join(winget_base, entry)
                    ):
                        if "ffmpeg.exe" in files:
                            candidates.append(root)
                            break

    # 5. User-level AppData\Local paths
    if localappdata:
        for sub in ["ffmpeg\\bin", "ffmpeg"]:
            candidates.append(os.path.join(localappdata, sub))

    for folder in candidates:
        if _test_ffmpeg(folder):
            print(f"[ffmpeg] Found at: {folder}")
            return folder

    print("[ffmpeg] NOT FOUND — will use pre-merged format (no ffmpeg needed)")
    return "NOT_FOUND"   # sentinel: tells download worker to skip merge formats


FFMPEG_LOCATION = _find_ffmpeg()


def _auto_download_ffmpeg():
    """
    Downloads ffmpeg binaries automatically using yt-dlp's built-in downloader.
    Saves them next to this script in a 'ffmpeg' subdirectory.
    Called in a background thread when ffmpeg is not found on the system.
    Updates the global FFMPEG_LOCATION once done.
    """
    global FFMPEG_LOCATION
    ffmpeg_dir = os.path.join(_SCRIPT_DIR, "ffmpeg")
    os.makedirs(ffmpeg_dir, exist_ok=True)
    print("[ffmpeg] Attempting auto-download of ffmpeg binaries...")
    try:
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
        pp = FFmpegPostProcessor.__new__(FFmpegPostProcessor)
        pp.get_ffmpeg_exe = lambda: None
        # Use yt-dlp's FFmpegFixupM3u8PP or similar to trigger download
        # Actually use the simpler approach via yt_dlp's _ffmpeg_subprocess
        pass
    except Exception:
        pass

    # Real approach: use yt-dlp's network downloader to grab a static ffmpeg build
    try:
        import urllib.request
        import zipfile
        import io

        # Use the yt-dlp project's recommended static ffmpeg build for Windows x64
        FFMPEG_URL = (
            "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/"
            "ffmpeg-master-latest-win64-gpl.zip"
        )
        print(f"[ffmpeg] Downloading from {FFMPEG_URL} ...")
        with urllib.request.urlopen(FFMPEG_URL, timeout=120) as resp:
            data = resp.read()

        print("[ffmpeg] Extracting ffmpeg.exe and ffprobe.exe ...")
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                # Extract only ffmpeg.exe and ffprobe.exe from any subfolder
                basename = os.path.basename(name)
                if basename in ("ffmpeg.exe", "ffprobe.exe"):
                    target = os.path.join(ffmpeg_dir, basename)
                    with zf.open(name) as src, open(target, "wb") as dst:
                        dst.write(src.read())
                    print(f"[ffmpeg] Extracted: {target}")

        # Verify it works
        import subprocess
        result = subprocess.run(
            [os.path.join(ffmpeg_dir, "ffmpeg.exe"), "-version"],
            capture_output=True, timeout=10
        )
        if result.returncode == 0:
            FFMPEG_LOCATION = ffmpeg_dir
            print(f"[ffmpeg] Auto-download SUCCESS. Path: {ffmpeg_dir}")
            print("[ffmpeg] Future downloads will now use best quality (HD merge).")
        else:
            print("[ffmpeg] Auto-download: ffmpeg.exe extracted but test failed.")
    except Exception as e:
        print(f"[ffmpeg] Auto-download FAILED: {e}")
        print("[ffmpeg] Videos will still download using pre-merged format.")


# If ffmpeg wasn't found, try to download it automatically in the background
if FFMPEG_LOCATION == "NOT_FOUND":
    _ffmpeg_dl_thread = threading.Thread(target=_auto_download_ffmpeg, daemon=True)
    _ffmpeg_dl_thread.start()


# ─── Browser cookie detection (for age-restricted videos) ───────────────────────

def _is_cloud_env() -> bool:
    """Detect if running in a hosted/cloud server environment."""
    return bool(
        DOWNLOAD_ROOT
        or os.environ.get("PORT")
        or os.environ.get("RENDER")
        or os.environ.get("RAILWAY_ENVIRONMENT")
        or os.environ.get("FLY_APP_NAME")
        or os.environ.get("DYNO")
    )


def _detect_cookies() -> tuple[str, str] | None:
    """
    Detect the best available cookie source for yt-dlp.
    Returns a tuple:
      ('file',    '/path/to/cookies.txt')   — cookie file takes top priority
      ('browser', 'firefox')                — browser name for cookiesfrombrowser

    In hosted/cloud environments, local browser profile scanning is disabled
    unless YT_ALLOW_BROWSER_COOKIES=1 is explicitly set.
    """
    LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "")
    APPDATA      = os.environ.get("APPDATA", "")

    # 1. Explicit YT_COOKIES_PATH env var or local cookies.txt file
    env_cookies = os.environ.get("YT_COOKIES_PATH", "").strip()
    if env_cookies and os.path.isfile(env_cookies):
        print("[cookies] Loaded cookie file from YT_COOKIES_PATH.")
        return ("file", env_cookies)

    cookies_file = os.path.join(_SCRIPT_DIR, "cookies.txt")
    if os.path.isfile(cookies_file):
        print("[cookies] Loaded local cookies.txt.")
        return ("file", cookies_file)

    allow_browser = os.environ.get("YT_ALLOW_BROWSER_COOKIES", "").strip()
    if allow_browser == "0" or (_is_cloud_env() and allow_browser != "1"):
        print("[cookies] Browser cookie scanning disabled in server mode.")
        return None

    # 2–5. Browser profiles — Firefox first, then Chromium-based
    candidates = [
        ("firefox", [
            os.path.join(APPDATA, "Mozilla", "Firefox", "Profiles"),
        ]),
        ("brave", [
            os.path.join(LOCALAPPDATA, "BraveSoftware", "Brave-Browser", "User Data", "Default"),
        ]),
        ("vivaldi", [
            os.path.join(LOCALAPPDATA, "Vivaldi", "User Data", "Default"),
        ]),
        ("chromium", [
            os.path.join(LOCALAPPDATA, "Chromium", "User Data", "Default"),
        ]),
        ("edge", [
            os.path.join(LOCALAPPDATA, "Microsoft", "Edge", "User Data", "Default"),
            os.path.join(LOCALAPPDATA, "Microsoft", "Edge", "User Data"),
        ]),
        ("chrome", [
            os.path.join(LOCALAPPDATA, "Google", "Chrome", "User Data", "Default"),
            os.path.join(LOCALAPPDATA, "Google", "Chrome", "User Data"),
        ]),
    ]

    for browser_name, paths in candidates:
        if any(os.path.isdir(p) for p in paths):
            print(f"[cookies] Detected browser for cookies: {browser_name}")
            return ("browser", browser_name)

    print("[cookies] No cookie source found — age-restricted videos may fail.")
    print(f"[cookies] TIP: Export cookies.txt from YouTube (logged-in) and place it at: {cookies_file}")
    return None


_COOKIE_SOURCE: tuple[str, str] | None = _detect_cookies()

# Backwards-compat alias used by /api/cookie-status
_COOKIE_BROWSER: str | None = _COOKIE_SOURCE[1] if _COOKIE_SOURCE and _COOKIE_SOURCE[0] == "browser" else (
    "file:cookies.txt" if _COOKIE_SOURCE and _COOKIE_SOURCE[0] == "file" else None
)



def _is_cookie_error(err: str) -> bool:
    """
    Returns True if the error message indicates a browser-cookie loading failure.
    Wide net: yt-dlp cookie error messages vary by version and OS.
    """
    COOKIE_HINTS = (
        "unable to load cookies",
        "failed to load cookies",
        "cannot open database",
        "database is locked",
        "failed to decrypt",
        "cookiesfrombrowser",
        "couldn't read",
        "keyring",
        "secretstorage",
        "no such table",
    )
    low = err.lower()
    return any(hint in low for hint in COOKIE_HINTS)


def _apply_cookie_opts(opts: dict) -> dict:
    """
    Inject the best available cookie option into a yt-dlp options dict.
    Uses _COOKIE_SOURCE which is set once at startup.
    Modifies opts IN PLACE and also returns it for convenience.
    """
    if not _COOKIE_SOURCE:
        return opts
    kind, value = _COOKIE_SOURCE
    if kind == "file":
        opts["cookiefile"] = value
    elif kind == "browser":
        opts["cookiesfrombrowser"] = (value,)
    return opts


def _remove_cookie_opts(opts: dict) -> dict:
    """Remove all cookie-related keys from opts (used for fallback retry)."""
    opts.pop("cookiesfrombrowser", None)
    opts.pop("cookiefile", None)
    return opts



_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()

# Name of the archive file stored alongside downloaded videos.
# yt-dlp writes every downloaded video's ID here so restarts skip them.
ARCHIVE_FILENAME = "yt_dlp_archive.txt"


def _read_archive_ids(save_path: str) -> set:
    """Read the yt-dlp archive file and return a set of already-downloaded IDs.
    This is the raw reader — does NOT check whether files actually exist.
    """
    archive_path = os.path.join(save_path, ARCHIVE_FILENAME)
    downloaded: set = set()
    if not os.path.isfile(archive_path):
        return downloaded
    try:
        with open(archive_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    parts = line.split()
                    if len(parts) >= 2:
                        downloaded.add(parts[1])
                    elif len(parts) == 1:
                        downloaded.add(parts[0])
    except Exception:
        pass
    return downloaded


# Keep _read_archive as alias so check_archive() still works
_read_archive = _read_archive_ids


def _verify_and_clean_archive(save_path: str, videos: list) -> set:
    """
    Cross-check the archive against files actually present on disk.

    Algorithm:
      1. Read all IDs from the archive file.
      2. For each video in the playlist, if its ID is in the archive, look for
         a file matching the numbered-prefix pattern  "NNN - *.*"  in save_path.
      3. If NO such file exists the archive entry is stale (file was deleted,
         download was interrupted before the merge, etc.).
         → Remove that ID from the archive file so yt-dlp will also re-download.
      4. Return a set containing ONLY the IDs whose file is confirmed present.

    This is intentionally fast: fnmatch globbing on a local folder is O(files)
    and runs once at job-creation time, not per-video.
    """
    import glob as _glob

    archive_ids = _read_archive_ids(save_path)
    if not archive_ids:
        return set()

    # Build a set of all filenames (lowercase) in save_path for quick matching
    try:
        all_files_lower = {
            f.lower() for f in os.listdir(save_path)
            if os.path.isfile(os.path.join(save_path, f))
        }
    except Exception:
        all_files_lower = set()

    confirmed: set = set()
    stale_ids: set = set()   # IDs whose file is gone → must re-download

    for i, v in enumerate(videos):
        vid_id = v.get("id", "")
        if not vid_id or vid_id not in archive_ids:
            continue

        # Expected filename prefix: "001 - ", "002 - ", etc.
        prefix = f"{i+1:03d} - ".lower()

        # Look for ANY file in save_path that starts with this prefix and has a
        # video-like extension (mp4, mkv, webm, m4v, mov, avi, ts)
        VIDEO_EXTS = ('.mp4', '.mkv', '.webm', '.m4v', '.mov', '.avi', '.ts')
        found = any(
            fname.startswith(prefix) and fname.endswith(VIDEO_EXTS)
            for fname in all_files_lower
        )

        if found:
            confirmed.add(vid_id)
        else:
            stale_ids.add(vid_id)
            print(f"[archive] File missing for '{v.get('title', vid_id)}' (index {i+1}) — will re-download.")

    # Purge stale IDs from the archive file so yt-dlp also re-downloads them
    if stale_ids:
        archive_path = os.path.join(save_path, ARCHIVE_FILENAME)
        try:
            with open(archive_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            kept = []
            for line in lines:
                parts = line.strip().split()
                vid_id_in_line = parts[1] if len(parts) >= 2 else (parts[0] if parts else "")
                if vid_id_in_line not in stale_ids:
                    kept.append(line)
            with open(archive_path, "w", encoding="utf-8") as f:
                f.writelines(kept)
            print(f"[archive] Removed {len(stale_ids)} stale entries from archive.")
        except Exception as e:
            print(f"[archive] Could not clean archive: {e}")

    return confirmed


# ─── Helpers ───────────────────────────────────────────────────────────────────

def _sanitize_filename(name: str) -> str:
    """Remove / replace illegal Windows filename characters.
    
    Handles both ASCII illegal chars and Unicode fullwidth lookalikes
    (e.g. \uff1a = \u2018full-width colon\u2019 which looks like : but is not stripped
    by yt-dlp\u2019s windowsfilenames on some versions).
    """
    if not name:
        return "video"
    # Normalize: replace common Unicode substitutes for illegal chars
    _unicode_replacements = {
        '\uff1a': '_',  # fullwidth colon \uff1a
        '\uff1f': '_',  # fullwidth question mark
        '\uff0a': '_',  # fullwidth asterisk
        '\uff02': '_',  # fullwidth quotation mark
        '\uff1c': '_',  # fullwidth less-than
        '\uff1e': '_',  # fullwidth greater-than
        '\uff5c': '_',  # fullwidth vertical line
        '\u2019': "'",  # right single quotation mark (safe)
        '\u2018': "'",  # left single quotation mark (safe)
        '\u201c': '"',  # left double quotation mark -> will be stripped below
        '\u201d': '"',  # right double quotation mark -> will be stripped below
    }
    for char, replacement in _unicode_replacements.items():
        name = name.replace(char, replacement)
    name = _ILLEGAL_CHARS.sub("_", name)
    name = name.strip(". ")  # Windows dislikes leading/trailing dots or spaces
    if not name:
        name = "video"
    if _RESERVED_NAMES.match(name):
        name = "_" + name
    # Collapse multiple consecutive underscores
    name = re.sub(r'_+', '_', name)
    return name[:180]  # cap length well below MAX_PATH limit


def validate_youtube_url(url: str) -> tuple[bool, str]:
    """Validates that a URL is a legitimate YouTube URL."""
    if not url or not isinstance(url, str):
        return False, "URL must be a non-empty string."
    url = url.strip()
    if not url.startswith("https://"):
        return False, "Only HTTPS URLs are allowed."
    if not YOUTUBE_URL_PATTERN.match(url):
        return False, "Only YouTube URLs (youtube.com or youtu.be) are allowed."
    return True, url.strip()


def validate_save_path(path: str) -> tuple[bool, str]:
    """Validates and sanitizes the download destination path."""
    if not path or not isinstance(path, str):
        return False, "Save path must be a non-empty string."

    if ".." in str(path):
        return False, "Path traversal sequences (..) are not allowed."

    try:
        resolved = Path(path).resolve()
    except Exception:
        return False, "Invalid path format."

    path_str = str(resolved)

    if DOWNLOAD_ROOT:
        try:
            root_resolved = Path(DOWNLOAD_ROOT).resolve()
            if not resolved.is_relative_to(root_resolved):
                return False, "Save path must stay inside the configured download directory."
        except Exception:
            return False, "Invalid download root configuration."

    for blocked in BLOCKED_PATHS:
        if path_str == blocked or path_str.lower().startswith(blocked.lower().rstrip("\\/") + os.sep) or path_str.lower() == blocked.lower():
            return False, "Saving to system directories is not allowed."

    return True, path_str


def get_playlist_info(url: str) -> dict:
    """
    Fetches playlist metadata without downloading.
    Returns title, video count, and list of video info dicts.
    """
    valid, result = validate_youtube_url(url)
    if not valid:
        return {"error": result}

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
        # Required for solving YouTube's JS anti-bot challenge (n-sig) on older clients / age-gates
        "remote_components": ["ejs:github"],
        "js_runtimes": {"node": {}},
    }
    if FFMPEG_LOCATION and FFMPEG_LOCATION != "NOT_FOUND":
        ydl_opts["ffmpeg_location"] = FFMPEG_LOCATION
    _apply_cookie_opts(ydl_opts)

    def _do_fetch(opts: dict) -> dict:
        """Inner helper that actually calls yt-dlp and parses playlist info."""
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(result, download=False)

        if not info:
            return {"error": "Could not fetch playlist info. Check the URL and try again."}

        videos = []
        entries = info.get("entries") or []
        for entry in entries:
            if not entry:
                continue
            vid_id = entry.get("id", "")
            thumbnail = (
                entry.get("thumbnail")
                or (entry.get("thumbnails") or [{}])[-1].get("url", "")
                or (f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else "")
            )
            videos.append({
                "id": vid_id,
                "title": entry.get("title", "Unknown"),
                "url": (
                    entry.get("url")
                    or entry.get("webpage_url")
                    or f"https://www.youtube.com/watch?v={vid_id}"
                ),
                "thumbnail": thumbnail,
                "duration": entry.get("duration"),
            })

        seen: set[str] = set()
        unique_videos = []
        for v in videos:
            key = v["id"] or v["url"]
            if key not in seen:
                seen.add(key)
                unique_videos.append(v)

        return {
            "title": info.get("title", "YouTube Playlist"),
            "playlist_id": info.get("id", ""),
            "uploader": info.get("uploader", ""),
            "count": len(unique_videos),
            "videos": unique_videos,
        }

    try:
        return _do_fetch(ydl_opts)
    except (yt_dlp.utils.DownloadError, Exception) as e:
        err_str = str(e)
        # If the error is cookie-related and we were using browser cookies,
        # retry transparently without cookies instead of showing a confusing error.
        if _COOKIE_SOURCE and _is_cookie_error(err_str):
            print(f"[cookies] Cookie load failed ({err_str[:120]}). Retrying without cookies…")
            _remove_cookie_opts(ydl_opts)
            try:
                return _do_fetch(ydl_opts)
            except yt_dlp.utils.DownloadError as e2:
                return {"error": f"yt-dlp error: {str(e2)[:200]}"}
            except Exception as e2:
                return {"error": f"Unexpected error: {str(e2)[:200]}"}
        if isinstance(e, yt_dlp.utils.DownloadError):
            return {"error": f"yt-dlp error: {err_str[:200]}"}
        return {"error": f"Unexpected error: {err_str[:200]}"}


# ─── Progress hooks ─────────────────────────────────────────────────────────────

def _make_progress_hook(job_id: str, video_index: int, cancel_flag: list):
    """
    Creates a yt-dlp progress hook that:
      - Updates per-video status in the job store
      - Raises DownloadError if the cancel flag is set (stops current download)
    """
    def hook(d: dict):
        # Check cancellation first — raises to abort current yt-dlp download
        if cancel_flag[0]:
            raise yt_dlp.utils.DownloadError("Download cancelled by user.")

        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return

            status = d.get("status")
            video_entry = job["videos"][video_index]

            if status == "downloading":
                downloaded = d.get("downloaded_bytes", 0) or 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 1
                percent = round((downloaded / total) * 100, 1) if total else 0
                speed = d.get("speed")
                eta = d.get("eta")

                video_entry.update({
                    "status": "downloading",
                    "percent": percent,
                    "speed": _format_speed(speed),
                    "eta": _format_eta(eta),
                })

            elif status == "finished":
                # File downloaded; ffmpeg merge/postprocess now starting
                video_entry.update({
                    "status": "merging",
                    "percent": 100,
                    "speed": "",
                    "eta": "",
                })

            elif status == "error":
                error_msg = d.get("error")
                if error_msg:
                    video_entry.update({
                        "status": "error",
                        "error": str(error_msg)[:200],
                    })

            _update_overall_progress(job)

    return hook


def _make_pp_hook(job_id: str, video_index: int):
    """
    Postprocessor hook: called by yt-dlp when ffmpeg merge / conversion starts/ends.
    Updates the video status from 'merging' → 'done' once postprocessing is complete.
    """
    def hook(d: dict):
        status = d.get("status")
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            video_entry = job["videos"][video_index]
            if status == "started":
                # postprocessor started (e.g. ffmpeg merge)
                video_entry.update({"status": "merging", "percent": 100})
            elif status == "finished":
                # postprocessor done
                video_entry.update({"status": "done", "percent": 100, "speed": "", "eta": ""})
                _update_overall_progress(job)
            elif status == "error":
                err = d.get("postprocessor", "postprocessor")
                video_entry.update({
                    "status": "error",
                    "error": f"{err} failed during post-processing",
                })
                _update_overall_progress(job)
    return hook


def _update_overall_progress(job: dict):
    videos = job["videos"]
    total = len(videos)
    if total == 0:
        return
    completed = sum(1 for v in videos if v["status"] in ("done", "error", "skipped"))
    job["overall_percent"] = round((completed / total) * 100, 1)
    job["completed_count"] = completed


def _format_speed(speed) -> str:
    if not speed:
        return ""
    if speed >= 1_048_576:
        return f"{speed / 1_048_576:.1f} MB/s"
    elif speed >= 1024:
        return f"{speed / 1024:.1f} KB/s"
    return f"{speed:.0f} B/s"


def _format_eta(eta) -> str:
    if eta is None:
        return ""
    eta = int(eta)
    if eta >= 3600:
        h, rem = divmod(eta, 3600)
        m = rem // 60
        return f"{h}h {m}m"
    elif eta >= 60:
        m, s = divmod(eta, 60)
        return f"{m}m {s}s"
    return f"{eta}s"


# ─── Download worker ────────────────────────────────────────────────────────────

def _build_ydl_opts(save_path: str, video_index: int, job_id: str, cancel_flag: list) -> dict:
    """Build yt-dlp options dict for a single video download."""
    outtmpl_template = f"{video_index+1:03d} - %(title)s.%(ext)s"
    ffmpeg_ok = (FFMPEG_LOCATION != "NOT_FOUND")

    if ffmpeg_ok:
        # With ffmpeg: always get separate best video + best audio streams, merge to mp4.
        # Priority order:
        #   1.  VP9/AV1 video up to 4K + opus/m4a audio  (best quality, any container)
        #   2.  H.264 mp4 video + m4a audio              (widest compatibility)
        #   3.  Any separate streams                      (fallback)
        #   4.  Best single pre-merged stream             (last resort)
        dl_format = (
            "bestvideo+bestaudio"
            "/bestvideo[ext=mp4]+bestaudio[ext=m4a]"
            "/bestvideo[ext=mp4]+bestaudio"
            "/best"
        )
    else:
        # No ffmpeg — can only use pre-merged streams.
        # YouTube caps these at 720p so quality will be limited.
        dl_format = (
            "best[height>=1080][ext=mp4][vcodec!=none][acodec!=none]"
            "/best[height>=720][ext=mp4][vcodec!=none][acodec!=none]"
            "/best[ext=mp4][vcodec!=none][acodec!=none]"
            "/best[ext=mp4]"
            "/best[vcodec!=none][acodec!=none]"
            "/best"
        )

    archive_path = os.path.join(save_path, ARCHIVE_FILENAME)
    opts = {
        "format": dl_format,
        "merge_output_format": "mp4",
        "outtmpl": outtmpl_template,
        "paths": {"home": save_path},
        "windowsfilenames": True,
        "quiet": False,
        "verbose": False,
        "no_warnings": False,
        "ignoreerrors": False,
        "noplaylist": True,
        "progress_hooks": [_make_progress_hook(job_id, video_index, cancel_flag)],
        "postprocessor_hooks": [_make_pp_hook(job_id, video_index)],
        "no_color": True,
        "retries": 6,
        "fragment_retries": 15,
        "file_access_retries": 5,
        "extractor_retries": 5,
        "format_sort": ["res:4320", "res:2160", "res:1440", "res:1080", "res:720", "ext:mp4:m4a"],
        "download_archive": archive_path,
        "continuedl": True,
        "check_formats": "selected",
        # Required for solving YouTube's JS anti-bot challenge (n-sig)
        "remote_components": ["ejs:github"],
        "js_runtimes": {"node": {}},
        
        # Humanize requests to prevent YouTube from soft-blocking the IP
        "sleep_interval": 2,
        "max_sleep_interval": 5,
        "sleep_requests": 1,
    }

    if FFMPEG_LOCATION and FFMPEG_LOCATION != "NOT_FOUND":
        opts["ffmpeg_location"] = FFMPEG_LOCATION
    _apply_cookie_opts(opts)
    return opts


def _download_single_video(job_id: str, video_index: int) -> None:
    """
    Download one video by index within a job.
    Marks it downloading→done or error.  Does NOT change overall job status.
    """
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        video = job["videos"][video_index]
        video_url = video["url"]
        save_path = job["save_path"]
        cancel_flag = job["_cancel_flag"]
        job["videos"][video_index].update({
            "status": "downloading",
            "percent": 0,
            "speed": "",
            "eta": "",
            "error": "",
        })
        job["current_index"] = video_index

    ydl_opts = _build_ydl_opts(save_path, video_index, job_id, cancel_flag)

    def _attempt_download(opts: dict) -> None:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([video_url])

    try:
        _attempt_download(ydl_opts)

    except (yt_dlp.utils.DownloadError, Exception) as e:
        err_str = str(e)
        is_cancelled = "cancelled by user" in err_str.lower()

        # If it's a cookie error and we had cookies enabled, retry without cookies
        if not is_cancelled and _COOKIE_SOURCE and _is_cookie_error(err_str):
            print(f"[cookies] Cookie load failed for video {video_index}. Retrying without cookies…")
            opts_no_cookies = dict(ydl_opts)
            opts_no_cookies.pop("cookiesfrombrowser", None)
            try:
                _attempt_download(opts_no_cookies)
                with _jobs_lock:
                    _jobs[job_id]["videos"][video_index].update({
                        "status": "done", "percent": 100,
                        "speed": "", "eta": "", "error": "",
                    })
                    _update_overall_progress(_jobs[job_id])
                return
            except (yt_dlp.utils.DownloadError, Exception) as e2:
                err_str = str(e2)
                is_cancelled = "cancelled by user" in err_str.lower()

        if is_cancelled:
            print(f"[INFO] Video {video_index} cancelled.")
            with _jobs_lock:
                _jobs[job_id]["videos"][video_index].update({
                    "status": "skipped", "error": "Cancelled", "percent": 0,
                })
                _update_overall_progress(_jobs[job_id])
        else:
            print(f"[ERROR] Download failed for video {video_index}: {err_str}")
            with _jobs_lock:
                _jobs[job_id]["videos"][video_index].update({
                    "status": "error", "error": err_str[:500], "percent": 0,
                })
                _update_overall_progress(_jobs[job_id])
        return

    with _jobs_lock:
        _jobs[job_id]["videos"][video_index].update({
            "status": "done", "percent": 100,
            "speed": "", "eta": "", "error": "",
        })
        _update_overall_progress(_jobs[job_id])


def start_download(job_id: str):
    """Background thread: downloads all videos in the job sequentially."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        job["status"] = "running"
        cancel_flag = job.setdefault("_cancel_flag", [False])

    save_path = job["save_path"]
    videos = job["videos"]

    os.makedirs(save_path, exist_ok=True)

    for i, video in enumerate(videos):
        with _jobs_lock:
            j = _jobs.get(job_id)
            if not j or j["_cancel_flag"][0]:
                break
            if j["videos"][i]["status"] in ("skipped", "done"):
                continue

        _download_single_video(job_id, i)

        # Check if cancelled after each video
        with _jobs_lock:
            j = _jobs.get(job_id)
            if j and j["_cancel_flag"][0]:
                break

    with _jobs_lock:
        j = _jobs.get(job_id)
        if j:
            # Only mark done if not already set to something else (e.g. cancelled)
            if j["status"] not in ("cancelled",):
                j["status"] = "cancelled" if j["_cancel_flag"][0] else "done"
            j["finished_at"] = time.time()


# ─── Public API ────────────────────────────────────────────────────────────────

def create_job(url: str, save_path: str, videos: list) -> str:
    """Creates a new download job and starts it in a background thread.

    Uses _verify_and_clean_archive() to check the archive against files that
    actually exist on disk.  Any archive entry whose file is missing is purged
    so the video is re-downloaded, not silently skipped.
    """
    job_id = str(uuid.uuid4())

    # Verify archive: only mark as skipped if the file is REALLY there
    already_done = _verify_and_clean_archive(save_path, videos)

    job_videos = []
    for i, v in enumerate(videos):
        vid_id = v.get("id", "")
        is_done = bool(vid_id and vid_id in already_done)
        job_videos.append({
            "index": i,
            "id": vid_id,
            "title": v.get("title", f"Video {i+1}"),
            "url": v.get("url", ""),
            "thumbnail": v.get("thumbnail", ""),
            "status": "skipped" if is_done else "queued",
            "percent": 100 if is_done else 0,
            "speed": "",
            "eta": "",
            "error": "",
            "resumed": is_done,
        })

    skipped_count = sum(1 for v in job_videos if v["status"] == "skipped")

    with _jobs_lock:
        _jobs[job_id] = {
            "id": job_id,
            "url": url,
            "save_path": save_path,
            "status": "queued",
            "videos": job_videos,
            "overall_percent": round((skipped_count / len(job_videos)) * 100, 1) if job_videos else 0,
            "completed_count": skipped_count,
            "current_index": skipped_count,
            "_cancel_flag": [False],
            "created_at": time.time(),
            "finished_at": None,
            "resumed": skipped_count > 0,
            "skipped_count": skipped_count,
        }

    thread = threading.Thread(target=start_download, args=(job_id,), daemon=True)
    thread.start()
    return job_id


def get_job(job_id: str) -> dict | None:
    """Returns a deep copy of the job so reads don't race with writes."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job:
            j = dict(job)
            j["videos"] = copy.deepcopy(job["videos"])
            j.pop("_cancel_flag", None)  # don't expose internal flag
            return j
    return None


def cancel_job(job_id: str) -> bool:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job and job["status"] == "running":
            job["_cancel_flag"][0] = True  # triggers hook exception in yt-dlp
            return True
    return False


def list_jobs() -> list:
    with _jobs_lock:
        return [
            {
                "id": j["id"],
                "status": j["status"],
                "overall_percent": j["overall_percent"],
                "completed_count": j["completed_count"],
                "total_count": len(j["videos"]),
                "folder_name": os.path.basename(j["save_path"].rstrip("\\/")) or "downloads",
            }
            for j in _jobs.values()
        ]


def check_archive(save_path: str) -> dict:
    """
    Returns info about the download archive for a given save folder.
    Used by the UI to detect if a resume is possible.
    """
    valid, resolved = validate_save_path(save_path)
    if not valid:
        return {"exists": False, "count": 0}
    already_done = _read_archive(resolved)
    return {
        "exists": bool(already_done),
        "count": len(already_done),
    }


def retry_video(job_id: str, video_index: int) -> tuple[bool, str]:
    """
    Retry a single video that previously failed.
    Resets its status to 'queued', resets the job status to 'running',
    and spawns a background thread to download just that video.
    Returns (success, error_message).
    """
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return False, "Job not found."

        videos = job["videos"]
        if video_index < 0 or video_index >= len(videos):
            return False, "Invalid video index."

        if videos[video_index]["status"] not in ("error", "queued"):
            return False, "Video is not in a retryable state."

        # Reset this video
        videos[video_index].update({
            "status": "queued",
            "percent": 0,
            "speed": "",
            "eta": "",
            "error": "",
        })

        # Re-open the job if it was finished so SSE stream picks it up again
        if job["status"] in ("done", "cancelled", "error"):
            job["status"] = "running"
            job["finished_at"] = None
            # Reset cancel flag so the new thread isn't immediately cancelled
            job["_cancel_flag"] = [False]

        _update_overall_progress(job)

    def _retry_worker():
        _download_single_video(job_id, video_index)
        with _jobs_lock:
            j = _jobs.get(job_id)
            if not j:
                return
            # Only mark job done if every video is in a terminal state
            all_done = all(
                v["status"] in ("done", "skipped", "error")
                for v in j["videos"]
            )
            if all_done and j["status"] == "running":
                j["status"] = "done"
                j["finished_at"] = time.time()

    thread = threading.Thread(target=_retry_worker, daemon=True)
    thread.start()
    return True, ""


def get_job_summary(job_id: str) -> dict | None:
    """
    Returns a lightweight dict snapshot of a job for REST polling.
    Uses a shallow copy + shallow video list copy — much cheaper than deep-copy
    when the client just needs current status/percent for reconnect catch-up.
    """
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        return {
            "id": job["id"],
            "status": job["status"],
            "overall_percent": job["overall_percent"],
            "completed_count": job["completed_count"],
            "current_index": job.get("current_index", 0),
            "total_count": len(job["videos"]),
            "videos": [
                {
                    "index": v["index"],
                    "title": v["title"],
                    "status": v["status"],
                    "percent": v["percent"],
                    "speed": v.get("speed", ""),
                    "eta": v.get("eta", ""),
                    "error": v.get("error", ""),
                    "resumed": v.get("resumed", False),
                }
                for v in job["videos"]
            ],
        }
