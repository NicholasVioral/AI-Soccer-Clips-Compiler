"""
Identify the match in a video from its on-screen scoreboard.

Broadcast scoreboards put the team names on the same row as the match clock
("BAY 0-0 INT 22:54", "24:19 RMA 0-1 FCB", "DORTMUND 0-0 FC BAYERN 19:48").
So for a handful of frames we:

1. find the clock with the clock scanner's colon detector,
2. OCR the horizontal band through it (where the team names are), and
3. collect the letter tokens Tesseract returns.

Raw scoreboard OCR is noisy and mostly abbreviations, so rather than parse it
we work backwards from StatsBomb's fixture list: for every fixture we know
the scoreboard codes either team could be shown as (POR/Portugal, ESP/Spain,
RMA/Real Madrid, BAY/Bayern Munich, …) and a fixture counts for a frame when
both of its teams appear in that frame's tokens. The fixture found in the
most frames wins. Requiring both teams of a real fixture filters out
nearly all OCR noise.

Works for local files and URLs alike: frames are decoded by ffmpeg, which
seeks over HTTP range requests, so a remote 1 GB match is never downloaded.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections import Counter, defaultdict

log = logging.getLogger(__name__)

# Fractions of the video to sample. Avoid the very start (pre-match, no
# scoreboard) and the end (post-match).
_SAMPLE_FRACTIONS = [0.12, 0.22, 0.32, 0.42, 0.58, 0.68, 0.78, 0.88]
# Stop sampling once the leading fixture has this many frame votes and leads
# the runner-up by at least _EARLY_STOP_LEAD.
_EARLY_STOP_VOTES = 3
_EARLY_STOP_LEAD = 2

# Band through the clock row: this many clock-digit heights either side.
_BAND_REACH = 28
# Height (px) the band is scaled to before OCR.
_BAND_HEIGHT = 110

# Scoreboard codes that aren't derivable from the team name (FIFA country
# codes and well-known club abbreviations). Keys: code, values: normalized
# StatsBomb team names it can stand for.
_CODE_ALIASES: dict[str, set[str]] = {
    "esp": {"spain"}, "ger": {"germany"}, "ned": {"netherlands"},
    "hol": {"netherlands"}, "sui": {"switzerland"}, "cro": {"croatia"},
    "den": {"denmark"}, "ksa": {"saudi arabia"}, "irn": {"iran"},
    "rsa": {"south africa"}, "kor": {"south korea", "korea republic"},
    "jpn": {"japan"}, "par": {"paraguay"}, "crc": {"costa rica"},
    "mar": {"morocco"}, "nga": {"nigeria"}, "civ": {"cote d ivoire", "ivory coast"},
    "usa": {"united states"}, "chi": {"chile"}, "srb": {"serbia"},
    "svn": {"slovenia"}, "svk": {"slovakia"}, "cze": {"czech republic", "czechia"},
    "isl": {"iceland"}, "rou": {"romania"}, "uru": {"uruguay"},
    "cmr": {"cameroon"}, "gre": {"greece"}, "nir": {"northern ireland"},
    "irl": {"republic of ireland", "ireland"}, "wal": {"wales"},
    "sco": {"scotland"}, "eng": {"england"}, "tun": {"tunisia"},
    "mkd": {"north macedonia"}, "can": {"canada"}, "qat": {"qatar"},
    "ecu": {"ecuador"}, "uae": {"united arab emirates"},
    "fcb": {"barcelona", "bayern munich"}, "bar": {"barcelona"},
    "barca": {"barcelona"}, "bvb": {"borussia dortmund"},
    "fcbayern": {"bayern munich"}, "bayern": {"bayern munich"},
    "atm": {"atletico madrid"}, "atl": {"atletico madrid"},
    "rma": {"real madrid"}, "mun": {"manchester united"}, "mci": {"manchester city"},
    "mnc": {"manchester city"}, "mnu": {"manchester united"},
    "tot": {"tottenham hotspur"}, "spu": {"tottenham hotspur"},
    "ars": {"arsenal"}, "che": {"chelsea"}, "liv": {"liverpool"},
    "juv": {"juventus"}, "acm": {"ac milan", "milan"}, "mil": {"ac milan", "milan"},
    "int": {"inter milan", "inter"}, "psg": {"paris saint germain"},
    "ath": {"athletic club"}, "rso": {"real sociedad"}, "rbe": {"real betis"},
    "bet": {"real betis"}, "sev": {"sevilla"}, "val": {"valencia"},
    "vil": {"villarreal"}, "dep": {"deportivo la coruna"},
}

# Name words that are never shown on their own on a scoreboard.
_STOP_WORDS = {"fc", "cf", "afc", "sc", "ac", "cd", "club", "de", "the", "and",
               "of", "real", "united", "city", "women", "wfc", "ud", "rcd"}


def _norm(name: str) -> str:
    from services.statsbomb_index import _ascii
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", _ascii(name).lower()).split())


def _team_codes(name: str) -> set[str]:
    """Scoreboard codes that could stand for StatsBomb team *name*."""
    n = _norm(name)
    words = n.split()
    codes: set[str] = set()
    if not words:
        return codes
    codes.add(n.replace(" ", ""))
    sig = [w for w in words if w not in _STOP_WORDS] or words
    for w in sig:
        if len(w) >= 4:
            codes.add(w)              # "dortmund", "bayern", "portugal"
        if len(w) >= 3:
            codes.add(w[:3])          # "dor", "bay", "por", "int"
    # Initial + prefix of the next word: "rma" (Real MAdrid), "mci", "atm".
    for i in range(len(words) - 1):
        a, b = words[i], words[i + 1]
        codes.add(a[0] + b[:2])
        codes.add(a[:2] + b[0])
    for code, names in _CODE_ALIASES.items():
        if n in names:
            codes.add(code)
    return {c for c in codes if len(c) >= 3}


def _hit_quality(code: str, token: str) -> float:
    """How well *token* (OCR) matches scoreboard *code*: 1.0 exact, less when
    OCR glued extra characters on ('RMAO', 'GEOINT', 'FCBAYERN'), 0 if not."""
    if token == code:
        return 1.0
    if len(token) <= len(code) + 3 and (token.startswith(code) or token.endswith(code)):
        return len(code) / len(token)
    if len(code) >= 5 and code in token:
        return 0.9 * len(code) / len(token)
    return 0.0


def _team_hits(codes: set[str], tokens: set[str]) -> dict[str, float]:
    """Best match quality per token for a team, tokens that don't match left out."""
    hits: dict[str, float] = {}
    for t in tokens:
        q = max((_hit_quality(c, t) for c in codes), default=0.0)
        if q > 0:
            hits[t] = q
    return hits


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def _duration(source: str) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "json", source],
            capture_output=True, timeout=60,
        )
        return float(json.loads(out.stdout)["format"]["duration"])
    except Exception as exc:
        log.info("ffprobe failed for %s: %s", source, exc)
        return None


def _grab(source: str, ts: float):
    import cv2
    import numpy as np
    try:
        proc = subprocess.run(
            # -skip_frame nokey: return the nearest keyframe without decoding
            # the frames after it — any frame showing the scoreboard will do,
            # and it's much cheaper on the small hosted CPU.
            ["ffmpeg", "-v", "error", "-skip_frame", "nokey", "-ss", f"{ts:.2f}", "-i", source,
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
            capture_output=True, timeout=60,
        )
    except Exception as exc:
        log.info("ffmpeg frame grab failed at %.0fs: %s", ts, exc)
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return cv2.imdecode(np.frombuffer(proc.stdout, np.uint8), cv2.IMREAD_COLOR)


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------

def _frame_text(frame) -> str:
    """OCR text of the scoreboard row (the band through the clock), or of the
    top strip if no clock is found in this frame."""
    import cv2
    import numpy as np
    from services import clock_scanner as cs
    cv2_, pytesseract = cs._import_deps()
    cs._find_tesseract(pytesseract)

    fh, fw = frame.shape[:2]
    box = next(
        (b for b in cs._colon_candidates(frame, cv2, np)
         if cs._read_clock(frame, b, cv2, np, pytesseract) is not None),
        None,
    )
    texts = []
    if box:
        x, y, w, h = box
        y0, y1 = max(0, int(y - 0.5 * h)), min(fh, int(y + 1.5 * h))
        x0, x1 = max(0, int(x - _BAND_REACH * h)), min(fw, int(x + w + _BAND_REACH * h))
        crop = frame[y0:y1, x0:x1]
        s = _BAND_HEIGHT / max(1, y1 - y0)
        gray = cv2.cvtColor(cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC),
                            cv2.COLOR_BGR2GRAY)
        _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        for img in (gray, bw):
            try:
                texts.append(pytesseract.image_to_string(img, config="--psm 7"))
            except Exception as exc:
                log.debug("band OCR failed: %s", exc)
    else:
        gray, _scale = cs._strip_gray(frame, cv2)
        for img in (gray, 255 - gray):
            try:
                texts.append(pytesseract.image_to_string(img, config="--psm 11"))
            except Exception as exc:
                log.debug("strip OCR failed: %s", exc)
    return " ".join(texts)


def _tokens(text: str) -> set[str]:
    """Lower-case letter runs, plus adjacent pairs joined ('fc bayern' → 'fcbayern')."""
    runs = re.findall(r"[A-Za-z]+", text)
    toks = {r.lower() for r in runs if len(r) >= 2}
    toks |= {(a + b).lower() for a, b in zip(runs, runs[1:])}
    return toks


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def detect_match(source: str) -> dict:
    """
    Identify the fixture in *source* (local path or URL).

    Returns {"teams": [home, away] | [], "votes": int, "frames": int,
             "raw_text": str | None}. teams are StatsBomb's names.
    """
    from services.clock_scanner import scan_available
    from services.statsbomb_index import get_index

    empty = {"teams": [], "votes": 0, "frames": 0, "raw_text": None}
    if not scan_available():
        log.info("Team detection skipped: OCR dependencies missing")
        return empty

    duration = _duration(source)
    if not duration or duration < 60:
        return empty

    try:
        index = get_index()
    except Exception as exc:
        log.warning("StatsBomb index unavailable for team detection: %s", exc)
        return empty

    fixtures = {tuple(p) for pairs in index.values() for p in pairs}
    code_cache: dict[str, set[str]] = {}

    def codes(name):
        if name not in code_cache:
            code_cache[name] = _team_codes(name)
        return code_cache[name]

    votes: Counter = Counter()
    raw_samples: list[str] = []
    frames = 0
    for frac in _SAMPLE_FRACTIONS:
        frame = _grab(source, duration * frac)
        if frame is None:
            continue
        frames += 1
        text = _frame_text(frame)
        raw_samples.append(" ".join(text.split()))
        toks = _tokens(text)
        if not toks:
            continue

        # Each fixture scores the best pair of *different* tokens naming its
        # two teams; only this frame's best-scoring fixtures get its vote, so
        # 'BAYERN' votes for Bayern Munich, not Bayer Leverkusen.
        team_hits: dict[str, dict[str, float]] = {}

        def hits(name):
            if name not in team_hits:
                team_hits[name] = _team_hits(codes(name), toks)
            return team_hits[name]

        scores: dict[tuple, float] = {}
        for home, away in fixtures:
            hh, ha = hits(home), hits(away)
            if not hh or not ha:
                continue
            best = max(
                (qh + qa for th, qh in hh.items() for ta, qa in ha.items() if th != ta),
                default=0.0,
            )
            if best > 0:
                key = tuple(sorted((home, away)))
                scores[key] = max(scores.get(key, 0.0), best)
        if scores:
            top_score = max(scores.values())
            for pair, sc in scores.items():
                if sc >= top_score - 1e-6:
                    votes[pair] += 1

        top = votes.most_common(2)
        lead = top[0][1] - (top[1][1] if len(top) > 1 else 0) if top else 0
        if top and top[0][1] >= _EARLY_STOP_VOTES and lead >= _EARLY_STOP_LEAD:
            break

    raw = " | ".join(s for s in raw_samples if s)[:400] or None
    if not votes:
        return {**empty, "frames": frames, "raw_text": raw}

    ranked = votes.most_common()
    best_pair, best_votes = ranked[0]
    # Ambiguous: another fixture tied with the best one.
    if len(ranked) > 1 and ranked[1][1] == best_votes:
        log.info("Team detection ambiguous: %s", ranked[:4])
        return {**empty, "frames": frames, "raw_text": raw}

    # Report in StatsBomb's home/away order for the most common orientation.
    orient = defaultdict(int)
    for pairs in index.values():
        for h, a in pairs:
            if tuple(sorted((h, a))) == best_pair:
                orient[(h, a)] += 1
    home, away = max(orient, key=orient.get) if orient else best_pair
    log.info("Team detection: %s vs %s (%d/%d frames)", home, away, best_votes, frames)
    return {"teams": [home, away], "votes": best_votes, "frames": frames, "raw_text": raw}
