"""
Broadcast clock scanner.

Samples a video every N seconds, OCRs the broadcast clock and builds a lookup
table  match_seconds → video_seconds  that clip generation and seeking use to
find the exact video position for any StatsBomb event, even when the
recording has replay cuts or the halftime break spliced out.

Pipeline
--------
1. Locate   — in ~24 probe frames, find clock-shaped text in the top strip
              (a colon with digit-height glyphs either side; Tesseract
              word-level OCR as a fallback), cluster the positions, and keep
              the positions the clock can actually be read from. Copes with
              clocks anywhere along the top, at any resolution, and with
              scoreboards that move during the broadcast.
2. Read     — every SAMPLE_INTERVAL seconds, crop just that box, isolate
              the digit glyphs (connected components of digit height,
              nearest group to the box centre) so crowd, flags and team
              names don't leak in, and OCR the clean image in single-line
              digits mode.
3. Clean    — keep readings whose video−match offset agrees with nearby
              readings (true readings share one offset per continuous chunk;
              misreads don't), drop frozen-clock readings and anything that
              runs backwards.

If no clock can be located (no on-screen clock, unreadable footage) the scan
returns an empty list and the frontend falls back to manual per-half kickoff
sync.

Requirements
------------
  python -m pip install pytesseract opencv-python
  Windows : winget install UB-Mannheim.TesseractOCR
  macOS   : brew install tesseract
  Linux   : apt-get install tesseract-ocr
  (or set TESSERACT_CMD to the tesseract executable)
"""

from __future__ import annotations
import contextlib
import logging
import os
import re
import shutil
import statistics
from typing import Callable

log = logging.getLogger(__name__)

# How often to sample the video (seconds).
SAMPLE_INTERVAL = 15.0

# Fraction of frame height searched for the scoreboard clock.
CLOCK_TOP = 0.22

# Probe frames used to locate the clock.
LOCATE_PROBE_FRAMES = 24

# Up-scale the top strip to this width before word-level OCR.
_LOCATE_WIDTH = 1600

# Height (px) the clock crop is scaled to before glyph isolation.
_GLYPH_HEIGHT = 72

# Single-line, digits-and-colon OCR for the isolated clock glyphs.
_PSM7 = "--psm 7 -c tessedit_char_whitelist=0123456789:"

# A time token: optional junk, MM:SS (or MM.SS), optional junk.
_TOKEN_RE = re.compile(r"^\D{0,2}(\d{1,3})[:.](\d{2})\D{0,2}$")

# Readings agree when their video−match offsets differ by at most this much.
_OFFSET_TOLERANCE = 3.0
# How many neighbouring readings (each side) vote on a reading's offset.
_SUPPORT_WINDOW = 6


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

def _import_deps():
    """Import cv2 and pytesseract, raising a clear error if missing."""
    try:
        import cv2
    except ImportError:
        raise ImportError(
            "opencv-python not installed.\n"
            "  Run: python -m pip install opencv-python"
        )
    try:
        import pytesseract
    except ImportError:
        raise ImportError(
            "pytesseract not installed.\n"
            "  Run: python -m pip install pytesseract"
        )
    return cv2, pytesseract


def _tesseract_path() -> str | None:
    env = os.environ.get("TESSERACT_CMD")
    if env and os.path.isfile(env):
        return env
    found = shutil.which("tesseract")
    if found:
        return found
    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.expanduser(r"~\AppData\Local\Programs\Tesseract-OCR\tesseract.exe"),
        os.path.expanduser(r"~\AppData\Local\Microsoft\WinGet\Packages\UB-Mannheim.TesseractOCR_Microsoft.Winget.Source_8wekyb3d8bbwe\tesseract.exe"),
        "/opt/homebrew/bin/tesseract",
        "/usr/local/bin/tesseract",
    ]
    return next((p for p in candidates if os.path.isfile(p)), None)


def _find_tesseract(pytesseract) -> None:
    """Point pytesseract at the tesseract binary if it isn't on PATH."""
    path = _tesseract_path()
    if path:
        pytesseract.pytesseract.tesseract_cmd = path
    else:
        log.warning(
            "tesseract not found on PATH or in common locations. "
            "Install with: winget install UB-Mannheim.TesseractOCR"
        )


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _to_seconds(minutes: int, seconds: int) -> int | None:
    if not (0 <= minutes <= 130 and 0 <= seconds <= 59):
        return None
    return minutes * 60 + seconds


def _parse_clock(text: str) -> int | None:
    """Extract MM:SS from OCR text → total match seconds, or None.

    Accepts a missing colon ("1754" → 17:54) because the crop being read is
    already known to be the clock and Tesseract often drops the colon dots.
    """
    text = re.sub(r"\s+", "", text)
    m = re.search(r"(\d{1,3}):(\d{2})", text)
    if not m:
        m = re.fullmatch(r":?(\d{1,3})(\d{2}):?", text)
    if not m:
        return None
    return _to_seconds(int(m.group(1)), int(m.group(2)))


# ---------------------------------------------------------------------------
# Locate the clock
# ---------------------------------------------------------------------------

def _strip_gray(frame, cv2):
    """Top strip of *frame*, grayscale, upscaled to _LOCATE_WIDTH. Returns (img, scale)."""
    h, w = frame.shape[:2]
    strip = frame[: int(h * CLOCK_TOP)]
    scale = max(1.0, _LOCATE_WIDTH / w)
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return gray, scale


def _colon_candidates(frame, cv2, np) -> list[tuple[int, int, int, int]]:
    """
    Find clock-shaped text in the top strip without OCR: a colon (two small
    dots stacked vertically) with 1–3 digit-height glyphs to its left and
    exactly two to its right. Returns boxes (x, y, w, h) in frame coordinates
    tight around the digits.
    """
    gray, scale = _strip_gray(frame, cv2)
    fh = frame.shape[0] * scale
    # Broadcast clock digits are ~1.5–7% of the frame height.
    dmin, dmax = fh * 0.015, fh * 0.07
    block = int(dmax * 2) | 1

    boxes = []
    for img in (gray, 255 - gray):   # light-on-dark, then dark-on-light text
        mask = cv2.adaptiveThreshold(
            img, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, block, -12
        )
        n, _labels, st, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        st = st.tolist()
        digits = [
            i for i in range(1, n)
            if dmin <= st[i][3] <= dmax and st[i][3] * 0.15 <= st[i][2] <= st[i][3] * 1.1
        ]
        dots = sorted(
            (i for i in range(1, n)
             if 2 <= st[i][3] <= dmax * 0.4 and 2 <= st[i][2] <= dmax * 0.4
             and st[i][4] >= 0.4 * st[i][2] * st[i][3]),
            key=lambda i: st[i][0],
        )

        for a_idx, a in enumerate(dots):
            xa, ya, wa, ha, _ = st[a]
            for b in dots[a_idx + 1:]:
                xb, yb, wb, hb, _ = st[b]
                if xb - xa > max(wa, wb):
                    break
                top, bot = (st[a], st[b]) if ya < yb else (st[b], st[a])
                if bot[1] - (top[1] + top[3]) <= 0:
                    continue
                span = bot[1] + bot[3] - top[1]
                cx = (min(xa, xb) + max(xa + wa, xb + wb)) / 2
                cy = top[1] + span / 2

                ds = [
                    i for i in digits
                    if abs(st[i][1] + st[i][3] / 2 - cy) < st[i][3] * 0.25
                    and span * 0.9 <= st[i][3] <= span * 2.5
                ]
                if not ds:
                    continue
                dh = statistics.median(st[i][3] for i in ds)
                ds = [i for i in ds if abs(st[i][3] - dh) <= dh * 0.2]

                def chain(cands, edge, leftward):
                    run = []
                    for i in cands:
                        x0, x1 = st[i][0], st[i][0] + st[i][2]
                        gap = (edge - x1) if leftward else (x0 - edge)
                        if gap > dh * 0.6:
                            break
                        run.append(i)
                        edge = x0 if leftward else x1
                    return run

                left = chain(sorted((i for i in ds if st[i][0] + st[i][2] <= cx),
                                    key=lambda i: -st[i][0]),
                             min(xa, xb), True)
                right = chain(sorted((i for i in ds if st[i][0] >= cx),
                                     key=lambda i: st[i][0]),
                              max(xa + wa, xb + wb), False)
                # The last seconds digit often touches the scoreboard's edge,
                # a flag or a border and fuses into one larger blob. Accept a
                # taller blob starting right after the first seconds digit
                # and take a digit's width of it.
                fused_x1 = None
                if len(right) == 1:
                    r0 = right[0]
                    edge = st[r0][0] + st[r0][2]
                    for i in range(1, n):
                        x, y, w, h, _a = st[i]
                        if (i not in ds and 0 <= x - edge <= dh * 0.6
                                and dh * 0.9 <= h <= dh * 3 and w >= st[r0][2] * 0.6
                                and y <= st[r0][1] + dh * 0.3
                                and y + h >= st[r0][1] + st[r0][3] - dh * 0.3):
                            fused_x1 = x + st[r0][2]
                            break
                if not (1 <= len(left) <= 3 and (len(right) == 2 or fused_x1)):
                    continue
                comps = left + right
                x0 = min(st[i][0] for i in comps)
                x1 = max(st[i][0] + st[i][2] for i in comps)
                if fused_x1:
                    x1 = max(x1, fused_x1)
                y0 = min(st[i][1] for i in comps)
                y1 = max(st[i][1] + st[i][3] for i in comps)
                boxes.append(tuple(int(v / scale) for v in (x0, y0, x1 - x0, y1 - y0)))
    return list(set(boxes))


def _time_tokens(frame, cv2, pytesseract) -> list[tuple[int, tuple[int, int, int, int]]]:
    """All MM:SS tokens Tesseract finds in the top strip as (match_seconds, box)."""
    gray, scale = _strip_gray(frame, cv2)
    found: dict[tuple, tuple] = {}
    for img in (gray, 255 - gray):
        try:
            d = pytesseract.image_to_data(
                img, config="--psm 11", output_type=pytesseract.Output.DICT
            )
        except Exception as exc:
            log.debug("image_to_data failed: %s", exc)
            continue
        for i, text in enumerate(d["text"]):
            m = _TOKEN_RE.match((text or "").strip())
            if not m:
                continue
            ms = _to_seconds(int(m.group(1)), int(m.group(2)))
            if ms is None:
                continue
            box = tuple(int(d[k][i] / scale) for k in ("left", "top", "width", "height"))
            found[box] = (ms, box)
    return list(found.values())


def _cluster_boxes(boxes: list[tuple[int, int, int, int]]) -> list[list[tuple]]:
    """Group boxes whose centres are close; biggest group first."""
    clusters: list[list[tuple]] = []
    for b in boxes:
        cx, cy = b[0] + b[2] / 2, b[1] + b[3] / 2
        for cl in clusters:
            ref = cl[0]
            rcx, rcy = ref[0] + ref[2] / 2, ref[1] + ref[3] / 2
            if (abs(cx - rcx) <= max(ref[2], b[2]) * 0.75
                    and abs(cy - rcy) <= max(ref[3], b[3]) * 0.75):
                cl.append(b)
                break
        else:
            clusters.append([b])
    clusters.sort(key=len, reverse=True)
    return clusters


def _merge_cluster(cl: list[tuple]) -> tuple[int, int, int, int]:
    """Representative clock box for a cluster of detections."""
    med_h = statistics.median(b[3] for b in cl)
    # Word-level OCR sometimes returns a box much taller than the glyphs.
    good = [b for b in cl if b[3] <= med_h * 1.4] or cl
    h = int(statistics.median(b[3] for b in good))
    cy = statistics.median(b[1] + b[3] / 2 for b in good)
    cx = statistics.median(b[0] + b[2] / 2 for b in good)
    widths = sorted(b[2] for b in good)
    w = widths[min(len(widths) - 1, int(len(widths) * 0.8))]
    return (int(cx - w / 2), int(cy - h / 2), int(w), h)


def _locate_clock(cap, fps, duration, cv2, np, pytesseract,
                  n_probes: int = LOCATE_PROBE_FRAMES) -> list[tuple[int, int, int, int]]:
    """
    Return verified clock boxes (best first, at most two), or [] if no clock
    could be found. Two boxes cover broadcasts whose scoreboard moves (e.g. a
    different graphic or framing in the second half).

    Candidate boxes come from the colon detector, falling back to Tesseract
    word-level OCR; each candidate is then verified by reading the clock from
    it in the probe frames.
    """
    start, end = duration * 0.03, duration * 0.97
    probes = [start + (end - start) * i / max(1, n_probes - 1) for i in range(n_probes)]
    frames = [f for f in (_read_frame(cap, ts, fps, cv2) for ts in probes) if f is not None]
    if not frames:
        return []

    def verified(boxes):
        scored = []
        for cl in _cluster_boxes(boxes)[:6]:
            box = _merge_cluster(cl)
            reads = sum(
                1 for f in frames if _read_clock(f, box, cv2, np, pytesseract) is not None
            )
            if reads >= 2:
                scored.append((reads, box))
        scored.sort(key=lambda s: s[0], reverse=True)
        return scored

    scored = verified([b for f in frames for b in _colon_candidates(f, cv2, np)])
    if not scored:
        log.info("Colon detector found no clock; trying word-level OCR")
        scored = verified([b for f in frames for _, b in _time_tokens(f, cv2, pytesseract)])

    for reads, box in scored[:2]:
        log.info("Clock at x=%d y=%d w=%d h=%d (read in %d/%d probe frames)",
                 *box, reads, len(frames))
    return [box for _, box in scored[:2]]


# ---------------------------------------------------------------------------
# Read the clock
# ---------------------------------------------------------------------------

def _crop(frame, box):
    """Crop *box* with margin. Returns (roi, digit_height_in_roi) or (None, 0)."""
    x, y, w, h = box
    fh, fw = frame.shape[:2]
    px, py = int(h * 0.6), max(3, int(h * 0.6))
    x0, y0 = max(0, x - px), max(0, y - py)
    x1, y1 = min(fw, x + w + px), min(fh, y + h + py)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None, 0
    return frame[y0:y1, x0:x1], h


def _glyph_images(roi, digit_h, cv2, np) -> list:
    """
    Binarise the crop both ways round (light-on-dark and dark-on-light) and
    keep only glyph-like components: blobs about the expected digit height
    and colon dots, not touching the crop edge, restricted to the horizontal
    run nearest the centre. Returns black-on-white images for Tesseract.
    """
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    scale = _GLYPH_HEIGHT / gray.shape[0]
    gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    hh, ww = bw.shape
    exp_h = digit_h * scale

    def masks():
        # Global Otsu first; local (adaptive) thresholds second, for
        # scoreboards whose shading or border merges with the digits.
        yield bw
        yield 255 - bw
        block = int(exp_h * 1.5) | 1
        for img in (gray, 255 - gray):
            yield cv2.adaptiveThreshold(
                img, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, block, -10
            )

    # Long horizontal strokes are scoreboard borders/underlines, never digits;
    # removing them detaches digits that touch the box edge.
    line_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(exp_h * 1.5)), 1))

    images = []
    for mask in masks():
        mask = cv2.subtract(mask, cv2.morphologyEx(mask, cv2.MORPH_OPEN, line_kernel))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        stats = stats.tolist()
        digits, dots = [], []
        for i in range(1, n):
            x, y, w, h, _a = stats[i]
            if x == 0 or y == 0 or x + w >= ww or y + h >= hh:
                continue
            if 0.6 * exp_h <= h <= 1.6 * exp_h and w <= h * 1.1:
                digits.append(i)
            elif h < 0.45 * exp_h and w < 0.45 * exp_h and 0.15 * hh < y + h / 2 < 0.85 * hh:
                dots.append(i)
        if len(digits) < 3:
            continue

        # Split glyphs (digits and colon dots, so the colon bridges the gap
        # between minutes and seconds) into horizontal runs; keep the run
        # nearest the centre.
        digit_set = set(digits)
        med_h = statistics.median(stats[i][3] for i in digits)
        glyphs = sorted(digits + dots, key=lambda i: stats[i][0])
        runs = [[glyphs[0]]]
        right_edge = stats[glyphs[0]][0] + stats[glyphs[0]][2]
        for i in glyphs[1:]:
            if stats[i][0] - right_edge > med_h * 0.7:
                runs.append([])
            runs[-1].append(i)
            right_edge = max(right_edge, stats[i][0] + stats[i][2])
        runs = [r for r in runs if sum(1 for i in r if i in digit_set) >= 3]
        if not runs:
            continue

        def extent(run):
            return (min(stats[i][0] for i in run),
                    max(stats[i][0] + stats[i][2] for i in run))

        def centre_dist(run):
            left, right = extent(run)
            if left <= ww / 2 <= right:
                return 0
            return min(abs(left - ww / 2), abs(right - ww / 2))

        keep = min(runs, key=centre_dist)
        left, right = extent(keep)

        out = np.full_like(mask, 255)
        out[np.isin(labels, list(keep))] = 0
        out = out[:, max(0, left - 8): min(ww, right + 8)]
        out = cv2.copyMakeBorder(out, 16, 16, 16, 16, cv2.BORDER_CONSTANT, value=255)
        images.append(out)
    return images


def _read_clock(frame, box, cv2, np, pytesseract) -> int | None:
    roi, digit_h = _crop(frame, box)
    if roi is None:
        return None
    for img in _glyph_images(roi, digit_h, cv2, np):
        try:
            text = pytesseract.image_to_string(img, config=_PSM7)
        except Exception as exc:
            log.debug("OCR failed: %s", exc)
            continue
        ms = _parse_clock(text)
        if ms is not None:
            return ms
    return None


def _read_frame(cap, ts, fps, cv2):
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(ts * fps))
    ret, frame = cap.read()
    return frame if ret else None


def _added_time_counter(frame, clock_box, cv2, np, pytesseract) -> int | None:
    """
    When the main clock is frozen at 45:00 / 90:00 some broadcasts show an
    added-time counter (e.g. "3:54") next to it. Return that counter's value
    in seconds, or None.
    """
    cx = clock_box[0] + clock_box[2] / 2
    cy = clock_box[1] + clock_box[3] / 2
    best = None
    for box in _colon_candidates(frame, cv2, np):
        x, y, w, h = box
        if abs(x + w / 2 - cx) < clock_box[2] * 0.5 and abs(y + h / 2 - cy) < clock_box[3] * 0.5:
            continue  # the main clock itself
        ms = _read_clock(frame, box, cv2, np, pytesseract)
        if ms is not None and ms < 20 * 60 and (best is None or ms < best):
            best = ms
    return best


# ---------------------------------------------------------------------------
# Cleaning
# ---------------------------------------------------------------------------

def _clean(results: list[dict]) -> list[dict]:
    """
    Remove readings inconsistent with a forward-running clock.

    1. Consensus — true readings within one continuous chunk all share the
       same video−match offset; an OCR misread (dropped or swapped digit)
       produces an offset nothing nearby agrees with. A reading is kept if
       at least one of its neighbouring readings agrees within
       _OFFSET_TOLERANCE.
    2. Frozen clock — during stoppage some broadcasts freeze the clock at
       45:00 / 90:00; those readings would drag the map, so repeated values
       over ≥10 s of video are dropped.
    3. Monotonic — the match clock never runs backwards within the video.
    """
    if not results:
        return []
    rs = sorted(results, key=lambda r: r["video_seconds"])
    offsets = [r["video_seconds"] - r["match_seconds"] for r in rs]

    supported = []
    for i, r in enumerate(rs):
        lo, hi = max(0, i - _SUPPORT_WINDOW), min(len(rs), i + _SUPPORT_WINDOW + 1)
        votes = sum(
            1 for j in range(lo, hi)
            if j != i and abs(offsets[j] - offsets[i]) <= _OFFSET_TOLERANCE
        )
        if votes >= 1 or len(rs) < 3:
            supported.append(r)
        else:
            log.debug("Dropped unsupported reading at %.1fs (match %d s)",
                      r["video_seconds"], r["match_seconds"])

    monotonic = _longest_non_decreasing(supported)
    if len(monotonic) < len(supported):
        log.debug("Dropped %d backwards readings", len(supported) - len(monotonic))

    out: list[dict] = []
    for r in monotonic:
        if out:
            prev = out[-1]
            if (r["match_seconds"] == prev["match_seconds"]
                    and r["video_seconds"] - prev["video_seconds"] >= 10):
                log.debug("Dropped frozen clock at %.1fs (%d s)",
                          r["video_seconds"], r["match_seconds"])
                continue
        out.append(r)
    return out


def _longest_non_decreasing(rs: list[dict]) -> list[dict]:
    """
    Longest subsequence of video-ordered readings whose match time never
    decreases. Unlike comparing each reading with the last one kept, a
    single high misread can't knock out every correct reading after it.
    """
    import bisect

    tails: list[int] = []      # match_seconds at the end of each best run length
    tail_idx: list[int] = []   # index into rs of that run's last element
    prev = [-1] * len(rs)
    for i, r in enumerate(rs):
        pos = bisect.bisect_right(tails, r["match_seconds"])
        if pos > 0:
            prev[i] = tail_idx[pos - 1]
        if pos == len(tails):
            tails.append(r["match_seconds"])
            tail_idx.append(i)
        else:
            tails[pos] = r["match_seconds"]
            tail_idx[pos] = i
    out = []
    i = tail_idx[-1] if tail_idx else -1
    while i != -1:
        out.append(rs[i])
        i = prev[i]
    return out[::-1]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Opening the video
# ---------------------------------------------------------------------------

def _download(url: str) -> str:
    """Stream *url* to a temp file and return its path (caller deletes it)."""
    import tempfile
    import urllib.request

    fd, path = tempfile.mkstemp(suffix=os.path.splitext(url.split("?")[0])[1] or ".mp4")
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=60) as resp:
            shutil.copyfileobj(resp, out, length=4 * 1024 * 1024)
    except Exception:
        os.remove(path)
        raise
    return path


@contextlib.contextmanager
def _open_capture(video_path: str, cv2):
    """
    Yield an opened cv2.VideoCapture for *video_path*.

    The Linux opencv-python(-headless) wheels bundle an FFmpeg built without
    TLS, so they cannot open https:// URLs (e.g. GitHub release assets) even
    though the Windows wheels can. When a URL won't open directly, download
    it to a temp file, scan that, and delete it afterwards.
    """
    cap = cv2.VideoCapture(video_path)
    tmp = None
    if not cap.isOpened() and video_path.startswith(("http://", "https://")):
        cap.release()
        log.info("OpenCV cannot open %s directly; downloading it for the scan", video_path)
        try:
            tmp = _download(video_path)
        except Exception as exc:
            raise RuntimeError(f"Cannot download video: {video_path} ({exc})") from exc
        cap = cv2.VideoCapture(tmp)
    if not cap.isOpened():
        cap.release()
        if tmp:
            os.remove(tmp)
        raise RuntimeError(f"Cannot open video: {video_path}")
    try:
        yield cap
    finally:
        cap.release()
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def scan_available() -> bool:
    """Return True if OpenCV, pytesseract and the tesseract binary are present."""
    try:
        _import_deps()
    except ImportError:
        return False
    return _tesseract_path() is not None


def scan_video_clock(
    video_path: str,
    sample_interval: float = SAMPLE_INTERVAL,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[dict]:
    """
    Scan *video_path*, OCR the broadcast clock every *sample_interval*
    seconds, and return a sorted list of::

        [{"video_seconds": float, "match_seconds": int}, ...]

    Returns [] when no on-screen clock can be located.
    Raises ImportError if opencv / pytesseract are not installed.
    Raises RuntimeError if the video file cannot be opened.
    """
    cv2, pytesseract = _import_deps()
    import numpy as np
    _find_tesseract(pytesseract)

    with _open_capture(video_path, cv2) as cap:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        duration = total_frames / fps
        if duration <= 0:
            raise RuntimeError(f"Could not read video duration: {video_path}")

        boxes = _locate_clock(cap, fps, duration, cv2, np, pytesseract)
        if not boxes:
            log.info("Clock scan: no broadcast clock located in %s", video_path)
            return []

        sample_times: list[float] = []
        t = 0.0
        while t < duration:
            sample_times.append(t)
            t += sample_interval
        n = len(sample_times)

        raw: list[dict] = []
        for i, ts in enumerate(sample_times):
            frame = _read_frame(cap, ts, fps, cv2)
            if frame is not None:
                ms, used_box = None, None
                for box in boxes:
                    ms = _read_clock(frame, box, cv2, np, pytesseract)
                    if ms is not None:
                        used_box = box
                        break

                # Clock frozen at the end of a half while an added-time
                # counter runs beside it: true time = 45:00/90:00 + counter.
                if ms in (2700, 5400):
                    extra = _added_time_counter(frame, used_box, cv2, np, pytesseract)
                    if extra:
                        ms += extra

                if ms is not None:
                    raw.append({"video_seconds": ts, "match_seconds": ms})

            if on_progress:
                on_progress(i + 1, n)

    cleaned = _clean(raw)
    log.info(
        "Clock scan: %d valid readings (%d raw) from %d sampled frames (%.0f s video)",
        len(cleaned), len(raw), n, duration,
    )
    return cleaned


def debug_frames(video_path: str, timestamps: list) -> list[dict]:
    """
    Diagnose clock detection: the located clock box(es), every MM:SS token
    the colon detector finds at each timestamp, and what the clock reader returns.
    """
    cv2, pytesseract = _import_deps()
    import numpy as np
    _find_tesseract(pytesseract)

    with _open_capture(video_path, cv2) as cap:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        duration = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) / fps
        boxes = _locate_clock(cap, fps, duration, cv2, np, pytesseract)
        results = []
        for ts in timestamps:
            frame = _read_frame(cap, float(ts), fps, cv2)
            if frame is None:
                results.append({"ts": ts, "error": "no frame"})
                continue
            h, w = frame.shape[:2]
            results.append({
                "ts": ts,
                "frame_size": f"{w}x{h}",
                "clock_boxes": [list(b) for b in boxes],
                "candidates": [
                    {"box": list(b), "reading": _read_clock(frame, b, cv2, np, pytesseract)}
                    for b in _colon_candidates(frame, cv2, np)
                ],
                "readings": [
                    _read_clock(frame, b, cv2, np, pytesseract) for b in boxes
                ],
            })
    return results


def _png_b64(img, cv2, ext=".png", params=None) -> str:
    import base64
    ok, buf = cv2.imencode(ext, img, params or [])
    return base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""


def test_frame(frame) -> dict:
    """
    Run the clock locator and reader on one BGR frame and report every step,
    for the on-site OCR test panel:

      frame_size, clock_box, reading (match seconds or None), clock (MM:SS),
      candidates  — every box the colon detector / word OCR proposed and
                    what the reader returns for it,
      ocr_text    — raw Tesseract output for each isolated-glyph image,
      annotated   — JPEG (base64) of the frame with the boxes drawn,
      crop        — PNG (base64) of the clock crop,
      glyphs      — PNGs (base64) of the cleaned images sent to Tesseract.
    """
    cv2, pytesseract = _import_deps()
    import numpy as np
    _find_tesseract(pytesseract)

    h, w = frame.shape[:2]
    method = "colon"
    boxes = _colon_candidates(frame, cv2, np)
    if not boxes:
        method = "word-ocr"
        boxes = [b for _, b in _time_tokens(frame, cv2, pytesseract)]

    candidates = [
        {"box": list(b), "reading": _read_clock(frame, b, cv2, np, pytesseract)}
        for b in boxes
    ]
    hits = [c for c in candidates if c["reading"] is not None]
    best = hits[0] if hits else (candidates[0] if candidates else None)

    annotated = frame.copy()
    lw = max(2, w // 640)
    for c in candidates:
        x, y, bw, bh = c["box"]
        colour = (80, 220, 120) if c["reading"] is not None else (60, 60, 230)
        cv2.rectangle(annotated, (x, y), (x + bw, y + bh), colour, lw)
    cv2.line(annotated, (0, int(h * CLOCK_TOP)), (w, int(h * CLOCK_TOP)), (200, 160, 60), 1)
    if annotated.shape[1] > 1280:
        f = 1280 / annotated.shape[1]
        annotated = cv2.resize(annotated, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)

    crop_b64, glyphs, ocr_text = "", [], []
    if best:
        roi, digit_h = _crop(frame, tuple(best["box"]))
        if roi is not None:
            crop_b64 = _png_b64(roi, cv2)
            for img in _glyph_images(roi, digit_h, cv2, np):
                glyphs.append(_png_b64(img, cv2))
                try:
                    ocr_text.append(pytesseract.image_to_string(img, config=_PSM7).strip())
                except Exception as exc:
                    ocr_text.append(f"<error: {exc}>")

    reading = best["reading"] if best else None
    return {
        "frame_size": f"{w}x{h}",
        "method": method if boxes else None,
        "clock_box": best["box"] if best else None,
        "reading": reading,
        "clock": f"{reading // 60}:{reading % 60:02d}" if reading is not None else None,
        "candidates": candidates,
        "ocr_text": ocr_text,
        "annotated": _png_b64(annotated, cv2, ".jpg", [cv2.IMWRITE_JPEG_QUALITY, 80]),
        "crop": crop_b64,
        "glyphs": glyphs,
    }


# A splice in the recording (halftime cut out, missing footage) shows up as
# adjacent clock readings whose video gap and match gap disagree by more than
# this many seconds. Within one continuous broadcast chunk the two always move
# 1:1 (the match clock never stops while the camera rolls).
_SPLICE_TOLERANCE = 45.0

# Don't map match times further than this beyond a chunk's scanned clock range
# — extrapolating a long way past the last reading risks crossing an unseen
# splice.
_MAX_EXTRAPOLATION = 600.0

# Readings inside one continuous chunk should share a constant video−match
# offset; spread beyond this means hidden cuts between readings, in which case
# per-pair interpolation is safer than a single offset.
_MAX_OFFSET_SPREAD = 6.0


def _split_segments(readings: list[dict]) -> list[list[dict]]:
    """Split video-ordered clock readings into continuous 1:1 chunks."""
    segments = [[readings[0]]]
    for prev, cur in zip(readings, readings[1:]):
        d_video = cur["video_seconds"] - prev["video_seconds"]
        d_match = cur["match_seconds"] - prev["match_seconds"]
        if abs(d_video - d_match) > _SPLICE_TOLERANCE:
            segments.append([])
        segments[-1].append(cur)
    return segments


def interpolate_video_time(
    match_seconds: float,
    clock_map: list[dict],
    period: int | None = None,
) -> float | None:
    """
    Return the video position (seconds) for *match_seconds*.

    The readings are first split into continuous chunks at splice points
    (halftime jumps, cut footage). Match times around such a jump are ambiguous
    — first-half stoppage and the start of the second half share the same
    clock values — so *period* picks the chunk when the chunks line up with
    halves. Within a continuous chunk the broadcast clock runs 1:1 with the
    video, so a single median offset maps exactly (and cancels per-reading OCR
    jitter) and extends to match times before the first or after the last
    reading, e.g. events earlier than the first successful clock read.

    Returns None if the map is empty or the match time is out of reach of
    every chunk.
    """
    if not clock_map:
        return None

    import statistics

    s = sorted(clock_map, key=lambda x: x["video_seconds"])
    segments = _split_segments(s)

    def in_reach(seg: list[dict]) -> bool:
        lo, hi = seg[0]["match_seconds"], seg[-1]["match_seconds"]
        return lo - _MAX_EXTRAPOLATION <= match_seconds <= hi + _MAX_EXTRAPOLATION

    candidates = [seg for seg in segments if in_reach(seg)]
    if not candidates:
        return None

    # Prefer the period-th chunk (splices normally sit at half boundaries);
    # otherwise take the chunk whose scanned range is closest.
    seg = None
    if period is not None and 1 <= period <= len(segments):
        by_period = segments[period - 1]
        if any(by_period is c for c in candidates):
            seg = by_period
    if seg is None:
        def dist(sg: list[dict]) -> float:
            lo, hi = sg[0]["match_seconds"], sg[-1]["match_seconds"]
            if match_seconds < lo:
                return lo - match_seconds
            if match_seconds > hi:
                return match_seconds - hi
            return 0.0
        seg = min(candidates, key=dist)

    offsets = [e["video_seconds"] - e["match_seconds"] for e in seg]
    if max(offsets) - min(offsets) <= _MAX_OFFSET_SPREAD:
        return match_seconds + statistics.median(offsets)

    # Jittery chunk (possible hidden cuts): interpolate between the two
    # surrounding readings, extending 1:1 beyond the ends.
    lo, hi = seg[0], seg[-1]
    if match_seconds <= lo["match_seconds"]:
        return lo["video_seconds"] - (lo["match_seconds"] - match_seconds)
    if match_seconds >= hi["match_seconds"]:
        return hi["video_seconds"] + (match_seconds - hi["match_seconds"])
    for a, b in zip(seg, seg[1:]):
        if a["match_seconds"] <= match_seconds <= b["match_seconds"]:
            span = b["match_seconds"] - a["match_seconds"]
            if span == 0:
                return float(a["video_seconds"])
            frac = (match_seconds - a["match_seconds"]) / span
            return a["video_seconds"] + frac * (b["video_seconds"] - a["video_seconds"])
    return float(hi["video_seconds"])
