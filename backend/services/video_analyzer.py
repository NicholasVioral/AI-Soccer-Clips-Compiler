"""
Video analyzer — identifies the soccer match in a video.

  * analyze_video()           — instant, filename-based ("Team A vs Team B",
                                dates); returned with the upload/register
                                response so the video opens immediately.
  * detect_from_scoreboard()  — reads the on-screen scoreboard
                                (services.team_detector, a few seconds to a
                                minute); the frontend calls it separately via
                                /api/video/detect-match.

Both return the `match_info` shape the frontend MatchSelector consumes.
"""

from __future__ import annotations

import logging
import os
import re

log = logging.getLogger(__name__)


# ── Public entry points ──────────────────────────────────────────────────────

def analyze_video(file_path: str, filename: str) -> dict:
    """
    Filename-based match_info::

        {
            "raw_filename":    str,
            "confidence":      "ocr_high" | "ocr_medium" | "ocr_low"
                               | "filename" | "none",
            "detected_teams":  [home, away] | [],
            "detected_date":   "YYYY-MM-DD" | null,
            "ocr_raw_text":    str | null,
            "ocr_backend":     "tesseract" | "none",
            "note":            str,
        }
    """
    fn = _analyze_filename(filename)
    confidence = "filename" if fn["teams"] else "none"
    return {
        "raw_filename":   filename,
        "confidence":     confidence,
        "detected_teams": fn["teams"],
        "detected_date":  fn["date"],
        "ocr_raw_text":   None,
        "ocr_backend":    "none",
        "note":           _build_note(confidence),
    }


def detect_from_scoreboard(source: str, filename: str) -> dict:
    """
    match_info from the on-screen scoreboard of *source* (local path or URL),
    falling back to the filename result when the scoreboard can't be matched.
    Team names are StatsBomb's own, so searching for them finds the fixture.
    """
    base = analyze_video(source, filename)
    try:
        from services.team_detector import detect_match
        result = detect_match(source)
    except Exception as exc:
        log.warning("Scoreboard detection failed: %s", exc)
        return base

    base["ocr_raw_text"] = result.get("raw_text")
    base["ocr_backend"] = "tesseract"
    if not result.get("teams"):
        return base

    votes = result.get("votes", 0)
    confidence = "ocr_high" if votes >= 3 else "ocr_medium" if votes == 2 else "ocr_low"
    base.update({
        "confidence":     confidence,
        "detected_teams": result["teams"],
        "note":           _build_note(confidence),
        "ocr_votes":      votes,
        "ocr_frames":     result.get("frames", 0),
    })
    return base


# ── Filename detection ───────────────────────────────────────────────────────

def _analyze_filename(filename: str) -> dict:
    name = os.path.splitext(filename)[0]
    clean = re.sub(r"[_\-]", " ", name)
    return {
        "teams": _filename_teams(clean),
        "date":  _filename_date(clean),
    }


def _filename_teams(text: str) -> list[str]:
    """Return [home, away] if a 'vs'/'versus' separator is found."""
    pattern = re.compile(
        r"([A-Za-z][A-Za-z\s]{1,30}?)\s+(?:vs\.?|versus)\s+"
        r"([A-Za-z][A-Za-z\s]{1,30}?)(?:\s+\d{4}|$)",
        re.IGNORECASE,
    )
    m = pattern.search(text)
    if m:
        return [m.group(1).strip(), m.group(2).strip()]
    return []


def _filename_date(text: str) -> str | None:
    m = re.search(r"(\d{4})[.\-](\d{2})[.\-](\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


# ── Note builder ─────────────────────────────────────────────────────────────

def _build_note(confidence: str) -> str:
    if confidence == "ocr_high":
        return "Teams read from the on-screen scoreboard in several frames."
    if confidence == "ocr_medium":
        return "Teams read from the scoreboard in two frames — please verify the match."
    if confidence == "ocr_low":
        return "Teams read from the scoreboard in one frame only — please verify."
    if confidence == "filename":
        return "Teams inferred from the filename."
    return "Could not detect teams automatically. Search manually using team or competition name."
