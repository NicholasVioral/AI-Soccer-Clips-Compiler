import hashlib
import json
import logging
import os
import threading
import time
from flask import Blueprint, request, jsonify, current_app
from services.clock_scanner import scan_video_clock, scan_available, debug_frames, test_frame
from services.video_sources import resolve_source, is_url

log = logging.getLogger(__name__)

video_bp = Blueprint("video", __name__)

# Bump when the scanner changes in a way that invalidates cached clock maps.
_SCAN_CACHE_VERSION = 2


def _cache_path(video_path: str) -> str | None:
    """
    Cache file for *video_path*'s clock map. Local files are keyed by path,
    size and mtime so a replaced upload is rescanned; remote URLs by URL.
    """
    if is_url(video_path):
        key = video_path
    else:
        try:
            st = os.stat(video_path)
        except OSError:
            return None
        key = f"{os.path.abspath(video_path)}|{st.st_size}|{int(st.st_mtime)}"
    digest = hashlib.sha1(f"v{_SCAN_CACHE_VERSION}|{key}".encode()).hexdigest()[:20]
    folder = os.path.join(current_app.root_path, "clock_cache")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f"{digest}.json")


def _load_cached(path: str | None) -> list | None:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else None
    except (OSError, ValueError):
        return None


def _save_cached(path: str | None, clock_map: list) -> None:
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(clock_map, f)
    except OSError as exc:
        log.warning("Could not cache clock map: %s", exc)


def _load_prebuilt(filename: str) -> list | None:
    """
    Clock map committed in backend/clock_maps/ for a hosted match video.
    Scanning a full match on the free hosting tier takes minutes, so the maps
    for the videos in remote_videos.json are generated offline and shipped.
    """
    name = os.path.basename(filename)
    if not name:
        return None
    return _load_cached(os.path.join(current_app.root_path, "clock_maps", f"{name}.json")) or None


@video_bp.route("/video/scan-clock", methods=["POST"])
def scan_clock():
    """
    POST /api/video/scan-clock
    Body: {"filename": "barcelona_juventus.mp4", "force": false}

    Results are cached per video (backend/clock_cache/); pass "force": true
    to rescan.

    Scans the video, OCRs the broadcast clock from sampled frames, and returns
    a lookup table used by the frontend to convert match time → video position.

    Returns:
        {"clock_map": [{"video_seconds": float, "match_seconds": int}, ...],
         "frame_count": int, "cached": bool}

    An empty clock_map means no readable clock was found; the frontend then
    falls back to manual per-half kickoff sync.
    """
    if not scan_available():
        return jsonify({
            "error": (
                "Clock scanning requires opencv-python, pytesseract and the Tesseract binary.\n"
                "Run: python -m pip install opencv-python pytesseract\n"
                "Then install Tesseract: winget install UB-Mannheim.TesseractOCR"
            )
        }), 503

    data     = request.get_json(force=True)
    filename = data.get("filename", "")
    if not filename:
        return jsonify({"error": "filename is required"}), 400

    # Local path or hosting URL (the scanner downloads URLs OpenCV can't open).
    video_path = resolve_source(current_app.config["UPLOAD_FOLDER"], filename)
    if video_path is None:
        return jsonify({"error": f"Video not found: {filename}"}), 404

    force      = bool(data.get("force"))
    cache_file = _cache_path(video_path)
    clock_map  = None if force else (_load_cached(cache_file) or _load_prebuilt(filename))
    cached     = clock_map is not None

    if clock_map is None:
        try:
            clock_map = scan_video_clock(video_path)
        except Exception as exc:
            log.exception("Clock scan failed for %s", filename)
            return jsonify({"error": str(exc)}), 500
        _save_cached(cache_file, clock_map)

    return jsonify({
        "clock_map":   clock_map,
        "frame_count": len(clock_map),
        "cached":      cached,
    }), 200


@video_bp.route("/video/scan-check", methods=["GET"])
def scan_check():
    """Returns whether clock scanning dependencies are available."""
    return jsonify({"available": scan_available()}), 200


@video_bp.route("/video/scan-debug", methods=["POST"])
def scan_debug():
    """
    POST /api/video/scan-debug
    Body: {"filename": "...", "timestamps": [10, 30, 60, 120, 300]}

    Returns raw OCR text from each region at each timestamp so we can
    diagnose why the clock isn't being detected.
    """
    data       = request.get_json(force=True)
    filename   = data.get("filename", "")
    timestamps = data.get("timestamps", [10, 30, 60, 120, 300, 600, 900, 1200])

    video_path = resolve_source(current_app.config["UPLOAD_FOLDER"], filename)
    if video_path is None:
        return jsonify({"error": f"Video not found: {filename}"}), 404

    try:
        results = debug_frames(video_path, timestamps)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    return jsonify({"results": results}), 200


def _grab_frame(source: str, ts: float):
    """Decode the frame at *ts* seconds with ffmpeg (works on local files and URLs)."""
    import subprocess
    import cv2
    import numpy as np

    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{max(0.0, ts):.3f}", "-i", source,
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=90)
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(
            "ffmpeg could not read a frame at %.1f s: %s"
            % (ts, proc.stderr.decode(errors="replace").strip()[-300:] or "no output")
        )
    return cv2.imdecode(np.frombuffer(proc.stdout, np.uint8), cv2.IMREAD_COLOR)


@video_bp.route("/video/ocr-test", methods=["POST"])
def ocr_test():
    """
    POST /api/video/ocr-test
    Either multipart with an "image" file (a broadcast screenshot), or JSON
    {"filename": "...", "timestamp": 1234.5} to test a frame of a loaded video.

    Runs the clock locator + reader on that single frame and returns every
    step (boxes, raw OCR text, cleaned glyph images) — see
    services.clock_scanner.test_frame.
    """
    if not scan_available():
        return jsonify({"error": "OCR unavailable: opencv-python, pytesseract or the Tesseract binary is missing on the server."}), 503

    import cv2
    import numpy as np

    try:
        upload = request.files.get("image")
        if upload:
            frame = cv2.imdecode(np.frombuffer(upload.read(), np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                return jsonify({"error": "Could not decode that image."}), 400
            source = upload.filename or "upload"
        else:
            data     = request.get_json(force=True, silent=True) or {}
            filename = data.get("filename", "")
            if not filename:
                return jsonify({"error": "Send an image file or a filename + timestamp."}), 400
            video_path = resolve_source(current_app.config["UPLOAD_FOLDER"], filename)
            if video_path is None:
                return jsonify({"error": f"Video not found: {filename}"}), 404
            ts = float(data.get("timestamp", 0))
            frame = _grab_frame(video_path, ts)
            if frame is None:
                return jsonify({"error": "Could not decode the video frame."}), 500
            source = f"{filename} @ {ts:.1f}s"

        result = test_frame(frame)
    except Exception as exc:
        log.exception("OCR test failed")
        return jsonify({"error": str(exc)}), 500

    result["source"] = source
    return jsonify(result), 200


# Scoreboard detection runs as a background job: it can take minutes on the
# hosted server, longer than a request should stay open. Results and the
# in-progress marker live on disk so both gunicorn workers see them.
_DETECT_STALE = 15 * 60  # seconds before an unfinished job is restarted


def _detect_paths(source: str) -> tuple[str, str]:
    base = _cache_path(source)
    if base is None:
        digest = hashlib.sha1(source.encode()).hexdigest()[:20]
        base = os.path.join(current_app.root_path, "clock_cache", f"{digest}.json")
    stem = base[:-len(".json")]
    return f"{stem}.detect.json", f"{stem}.detect.pending"


def _run_detection(source: str, filename: str, result_path: str, pending_path: str) -> None:
    from services.video_analyzer import detect_from_scoreboard
    try:
        try:
            result = detect_from_scoreboard(source, filename)
        except Exception as exc:
            log.exception("Match detection failed for %s", filename)
            result = {"confidence": "none", "detected_teams": [], "error": str(exc)}
        tmp = f"{result_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f)
        os.replace(tmp, result_path)
    finally:
        try:
            os.remove(pending_path)
        except OSError:
            pass


def _claim_job(pending_path: str) -> bool:
    """True if this call should start the job (none running, or it went stale)."""
    try:
        if time.time() - os.path.getmtime(pending_path) > _DETECT_STALE:
            os.remove(pending_path)
    except OSError:
        pass
    try:
        os.close(os.open(pending_path, os.O_CREAT | os.O_EXCL))
        return True
    except OSError:
        return False


@video_bp.route("/video/detect-match", methods=["POST"])
def detect_match_route():
    """
    POST /api/video/detect-match   Body: {"filename": "..."}

    Reads the on-screen scoreboard in a few frames and matches it against
    StatsBomb's fixtures. Starts the job on the first call and answers
    202 {"status": "pending"} until it finishes; call again to poll. The
    finished result is a match_info dict (see services.video_analyzer) with
    status 200; confidence "none"/"filename" when the scoreboard couldn't be
    matched.
    """
    data     = request.get_json(force=True, silent=True) or {}
    filename = data.get("filename", "")
    if not filename:
        return jsonify({"error": "filename is required"}), 400
    source = resolve_source(current_app.config["UPLOAD_FOLDER"], filename)
    if source is None:
        return jsonify({"error": f"Video not found: {filename}"}), 404

    result_path, pending_path = _detect_paths(source)
    try:
        with open(result_path, encoding="utf-8") as f:
            return jsonify(json.load(f)), 200
    except (OSError, ValueError):
        pass

    if _claim_job(pending_path):
        threading.Thread(
            target=_run_detection,
            args=(source, filename, result_path, pending_path),
            name=f"detect-match-{filename}",
            daemon=True,
        ).start()
    return jsonify({"status": "pending"}), 202
