#!/usr/bin/env python3
"""BeatGrab helper: downloads a beat from any link yt-dlp supports (YouTube,
SoundCloud, TikTok, Instagram, direct audio files…), reads BPM/key from the title and
description, and detects them from the audio.

Talks to the plugin with one JSON object per line on stdout. Everything else
(yt-dlp logs, warnings) goes to stderr.

Commands:
  download --url URL --out DIR [--format wav|mp3]
  analyze  --file PATH
  check
  update
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback

# ---------------------------------------------------------------- output ----
# yt-dlp and friends like to print to stdout; keep the real stdout for events.
_EVENTS = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
sys.stdout = sys.stderr

IS_WIN = os.name == "nt"
if IS_WIN:
    _local = os.environ.get("LOCALAPPDATA", "")
    EXTRA_PATHS = [p for p in (
        os.path.join(_local, "Microsoft", "WinGet", "Links"),
        os.path.join(os.environ.get("APPDATA", ""), "BeatGrab", "bin"),
        os.path.join(os.environ.get("USERPROFILE", ""), ".deno", "bin"),
        r"C:\ffmpeg\bin",
    ) if p]
else:
    EXTRA_PATHS = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
# Never flash a console window when FL Studio runs us on Windows.
NO_WINDOW = {"creationflags": 0x08000000} if IS_WIN else {}
# The venv's own bin dir first: deno can come from the "deno" pip package.
EXTRA_PATHS = [os.path.dirname(sys.executable)] + EXTRA_PATHS
os.environ["PATH"] = os.pathsep.join(
    EXTRA_PATHS + [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p not in EXTRA_PATHS]
)


def emit(kind, **data):
    data["type"] = kind
    _EVENTS.write(json.dumps(data, ensure_ascii=False) + "\n")
    _EVENTS.flush()


def stage(name, label):
    emit("stage", stage=name, label=label)


def find_tool(name):
    return shutil.which(name)


def find_ffmpeg():
    """System ffmpeg if present, otherwise the one shipped by the imageio-ffmpeg package."""
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------- key names ----
NOTE_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
NOTE_INDEX = {
    "C": 0, "B#": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3, "E": 4, "FB": 4,
    "F": 5, "E#": 5, "F#": 6, "GB": 6, "G": 7, "G#": 8, "AB": 8, "A": 9,
    "A#": 10, "BB": 10, "B": 11, "CB": 11,
}
# Camelot wheel: (pitch class, is_minor) -> code
CAMELOT = {}
for _i, _pc in enumerate([11, 6, 1, 8, 3, 10, 5, 0, 7, 2, 9, 4]):  # 1B..12B majors
    CAMELOT[(_pc, False)] = f"{_i + 1}B"
for _i, _pc in enumerate([8, 3, 10, 5, 0, 7, 2, 9, 4, 11, 6, 1]):  # 1A..12A minors
    CAMELOT[(_pc, True)] = f"{_i + 1}A"


def key_info(pc, minor):
    name = NOTE_NAMES[pc] + ("m" if minor else "")
    long = NOTE_NAMES[pc] + (" minor" if minor else " major")
    return {"key": name, "key_long": long, "camelot": CAMELOT[(pc, minor)], "pc": pc, "minor": minor}


# ------------------------------------------------- text (title/description) -
BPM_PATTERNS = [
    re.compile(r"(?<![\d.])(\d{2,3}(?:[.,]\d{1,2})?)\s*-?\s*b\.?p\.?m\b", re.I),
    re.compile(r"\b(?:bpm|tempo)\s*(?:[:=\-–|@]|is)?\s*(\d{2,3}(?:[.,]\d{1,2})?)(?!\d)", re.I),
]
_NOTE = r"([A-G])[\s-]*(#|♯|b|♭|sharp|flat|diesis|bemolle)?"
_QUALITY = r"(major|minor|maj|min|maggiore|minore|moll|dur|m(?![a-z]))?"
KEY_LABELED = re.compile(
    r"\b(?:key|scale|tonalit[aà]|chiave|tonalidad|tonart)\s*(?:[:=\-–|]|is|in)?\s*" + _NOTE + r"\s*-?\s*" + _QUALITY,
    re.I,
)
# Unlabeled key token, e.g. "F#m", "C minor", "Ab maj". Needs a quality to avoid
# matching plain words. Note letter must be uppercase.
KEY_TOKEN = re.compile(
    r"(?<![A-Za-z0-9#])((?-i:[A-G]))[\s-]?(#|♯|b|♭|sharp|flat|diesis|bemolle)?\s?-?\s?"
    r"(major|minor|maj|min|maggiore|minore|m)(?![A-Za-z])",
    re.I,
)


def _parse_key(note, accidental, quality):
    base = note.upper()
    acc = (accidental or "").lower()
    if acc in ("#", "♯", "sharp", "diesis"):
        base += "#"
    elif acc in ("b", "♭", "flat", "bemolle"):
        base += "B"
    pc = NOTE_INDEX.get(base)
    if pc is None:
        return None
    q = (quality or "").lower()
    minor = q in ("m", "min", "minor", "minore", "moll")
    return key_info(pc, minor), bool(q)


SOLFEGE = {"do": "C", "re": "D", "mi": "E", "fa": "F", "sol": "G", "la": "A", "si": "B"}
SOLFEGE_KEY = re.compile(
    r"\b(do|re|mi|fa|sol|la|si)[\s-]*(diesis|bemolle|#|b)?[\s-]*(maggiore|minore|magg\.?|min\.?)(?![a-z])", re.I)


def _solfege_to_letters(text):
    """'Fa diesis minore' -> 'F# minor' (only with an explicit major/minor)."""
    def sub(m):
        acc = {"diesis": "#", "#": "#", "bemolle": "b", "b": "b"}.get((m.group(2) or "").lower(), "")
        minor = m.group(3).lower().startswith("min")
        return SOLFEGE[m.group(1).lower()] + acc + (" minor" if minor else " major")
    return SOLFEGE_KEY.sub(sub, text or "")


def parse_text(title, description):
    """Return {'bpm': float|None, 'key': dict|None, 'bpm_source': str, 'key_source': str}."""
    title, description = _solfege_to_letters(title), _solfege_to_letters(description)
    found = {"bpm": None, "key": None, "bpm_snippet": None, "key_snippet": None}
    sources = [("title", title or ""), ("description", description or "")]

    for src, text in sources:
        if found["bpm"]:
            break
        for pat in BPM_PATTERNS:
            for m in pat.finditer(text):
                val = float(m.group(1).replace(",", "."))
                if 50 <= val <= 220:
                    found["bpm"] = int(val) if float(val).is_integer() else round(val, 2)
                    found["bpm_source"] = src
                    found["bpm_snippet"] = _snippet(text, m)
                    break
            if found["bpm"]:
                break

    for src, text in sources:
        if found["key"]:
            break
        m = KEY_LABELED.search(text)
        if m:
            parsed = _parse_key(m.group(1), m.group(2), m.group(3))
            if parsed:
                found["key"] = parsed[0]
                found["key_source"] = src
                found["key_snippet"] = _snippet(text, m)
                break
        # Unlabeled: only trust tokens on short lines that also talk about BPM /
        # musical info, or in the title.
        lines = text.splitlines()
        bpm_rows = {i for i, ln in enumerate(lines) if re.search(r"bpm|tempo", ln, re.I)}
        for i, line in enumerate(lines):
            near_bpm = any(abs(i - j) <= 2 for j in bpm_rows)
            short = len(line.strip()) <= 32
            if src == "description" and not (near_bpm or short or re.search(r"key|scale|\|", line, re.I)):
                continue
            if len(line) > 160:
                continue
            m = KEY_TOKEN.search(line)
            if m:
                parsed = _parse_key(m.group(1), m.group(2), m.group(3))
                if parsed:
                    found["key"] = parsed[0]
                    found["key_source"] = src
                    found["key_snippet"] = line.strip()[:120]
                    break
    return found


def _snippet(text, m):
    start = text.rfind("\n", 0, m.start()) + 1
    end = text.find("\n", m.end())
    end = len(text) if end == -1 else end
    return text[start:end].strip()[:120]


# ------------------------------------------------------------ audio --------
KK_MAJOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
KK_MINOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]
TP_MAJOR = [5.0, 2.0, 3.5, 2.0, 4.5, 4.0, 2.0, 4.5, 2.0, 3.5, 1.5, 4.0]
TP_MINOR = [5.0, 2.0, 3.5, 4.5, 2.0, 4.0, 2.0, 4.5, 3.5, 2.0, 1.5, 4.0]


def decode_mono(path, sr=22050):
    import numpy as np

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg non trovato. Esegui di nuovo l'installazione (install.sh / install.ps1).")
    proc = subprocess.run(
        [ffmpeg, "-v", "error", "-i", path, "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError("Impossibile decodificare l'audio: " + proc.stderr.decode(errors="ignore")[-300:])
    return np.frombuffer(proc.stdout, dtype=np.float32).copy(), sr


def detect_key(y, sr):
    import numpy as np
    import librosa

    y_h = librosa.effects.harmonic(y, margin=3.0)
    chroma = librosa.feature.chroma_cqt(y=y_h, sr=sr, bins_per_octave=36, n_octaves=6)
    # weight frames by energy so silent intros/outros count less
    energy = chroma.sum(axis=0)
    prof = (chroma * energy).sum(axis=1)
    prof = prof / (prof.sum() + 1e-9)

    scores = []
    for pc in range(12):
        for minor, profiles in ((False, (KK_MAJOR, TP_MAJOR)), (True, (KK_MINOR, TP_MINOR))):
            s = 0.0
            for p in profiles:
                s += np.corrcoef(prof, np.roll(p, pc))[0, 1]
            scores.append((s / len(profiles), pc, minor))
    scores.sort(reverse=True)
    best = scores[0]
    # confidence: margin to the best candidate that is not the relative key
    rel_pc = (best[1] + 3) % 12 if best[2] else (best[1] - 3) % 12
    runner = next(s for s in scores[1:] if not (s[1] == rel_pc and s[2] != best[2]))
    margin = best[0] - runner[0]
    confidence = float(max(0.0, min(1.0, margin * 6 + 0.35)))
    info = key_info(best[1], best[2])
    info["confidence"] = round(confidence, 2)
    rel = scores[[i for i, s in enumerate(scores) if s[1] == rel_pc and s[2] != best[2]][0]]
    info["relative"] = key_info(rel[1], rel[2])["key"]
    return info


def detect_bpm(y, sr):
    """Global autocorrelation search over 70-180 BPM, rewarding periodicity at
    the beat, half bar, bar and two bars (robust against 2:3 errors)."""
    import numpy as np
    import librosa

    hop = 256
    onset = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop, aggregate=np.median)
    ac = librosa.autocorrelate(onset - onset.mean(), max_size=int(sr / hop * 8))
    ac = ac / (ac[0] + 1e-9)

    def val(lag):
        i0 = int(lag)
        if i0 + 1 >= ac.size:
            return 0.0
        fr = lag - i0
        return ac[i0] * (1 - fr) + ac[i0 + 1] * fr

    def score(b):
        lag = 60.0 * sr / (hop * b)
        return val(lag) + val(2 * lag) + val(4 * lag) + 0.5 * val(8 * lag) + 0.5 * val(lag / 2)

    coarse = max(np.arange(70.0, 180.0, 0.25), key=score)
    bpm = float(max(np.arange(coarse - 0.5, coarse + 0.5, 0.02), key=score))
    while bpm < 75:
        bpm *= 2
    while bpm >= 178:
        bpm /= 2
    bpm_r = round(bpm)
    bpm = float(bpm_r) if abs(bpm - bpm_r) < 0.35 else round(bpm, 1)
    alt = bpm / 2 if bpm >= 120 else bpm * 2
    alt = round(alt, 1)

    # Other plausible readings (triplet 2:3 / 3:2, half, double), best first.
    # Detection can't tell these apart reliably, so the UI offers them.
    def tidy(v):
        r = round(v)
        return int(r) if abs(v - r) < 0.35 else round(v, 1)

    best_score = score(bpm) if 70 <= bpm <= 180 else score(bpm / 2 if bpm > 180 else bpm * 2)
    candidates = []
    for ratio in (1.5, 2 / 3, 2, 0.5):
        v = bpm * ratio
        if not 60 <= v <= 200:
            continue
        probe = v
        while probe < 70:
            probe *= 2
        while probe > 180:
            probe /= 2
        refined = float(max(np.arange(probe - 0.6, probe + 0.6, 0.05), key=score))
        rel = max(0.0, min(1.0, score(refined) / (best_score + 1e-9)))
        candidates.append({"bpm": tidy(refined * v / probe), "strength": round(float(rel), 2)})
    candidates.sort(key=lambda c: -c["strength"])

    return {"bpm": int(bpm) if bpm.is_integer() else bpm, "bpm_alt": int(alt) if alt.is_integer() else alt,
            "bpm_candidates": candidates}


def analyze_file(path):
    stage("analyzing", "Analisi BPM e tonalità…")
    y, sr = decode_mono(path)
    if y.size < sr * 5:
        raise RuntimeError("Audio troppo corto per l'analisi.")
    # cap at ~4 minutes for speed
    y_a = y[: sr * 240]
    out = detect_bpm(y_a, sr)
    stage("analyzing_key", "Rilevamento tonalità…")
    out["key"] = detect_key(y_a, sr)
    out["duration"] = round(y.size / sr, 1)
    out["peaks"] = waveform_peaks(y)
    return out


def waveform_peaks(y, n=360):
    import numpy as np

    chunk = max(1, y.size // n)
    trimmed = np.abs(y[: chunk * n]).reshape(n, chunk) if y.size >= n else np.abs(y).reshape(-1, 1)
    peaks = trimmed.max(axis=1)
    peaks = peaks / (peaks.max() + 1e-9)
    return [round(float(p), 3) for p in peaks]


# ------------------------------------------------------- online database ---
# Official songs (not "type beats") are often in public catalogues. Deezer finds
# the track and its ISRC; ReccoBeats (an open replacement for Spotify's audio
# features) gives tempo and key for that exact ISRC. Coverage is partial.
UA = {"Accept": "application/json", "User-Agent": "BeatGrab/1.0"}
BEAT_WORDS = re.compile(r"type\s*beat|instrumental|\bbeat\b|free for|\binstru\b", re.I)
JUNK = re.compile(r"[\(\[](?:official|video|audio|lyrics?|visualizer|prod|explicit|clip|testo)[^\)\]]*[\)\]]", re.I)


def _get_json(url, timeout=8):
    import urllib.request
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _norm(s):
    import unicodedata
    s = (s or "").lower().replace("ø", "o").replace("º", "").replace("°", "")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s)


def song_query(title, artist=None, track=None):
    """Best-effort 'artist title' query from YouTube metadata, or None for beats."""
    if not title or BEAT_WORDS.search(title):
        return None
    if artist and track:
        return f"{artist.split(',')[0]} {track}"
    t = JUNK.sub("", title)
    t = re.sub(r"\s*-\s*\d{2,3}(?:\.\d)?\s*BPM.*$", "", t, flags=re.I)   # our own file names
    t = re.sub(r"[\"“”«»|]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -")
    return t or None


def db_lookup(title, artist=None, track=None):
    from urllib.parse import urlencode

    q = song_query(title, artist, track)
    if not q:
        return None
    try:
        hits = _get_json("https://api.deezer.com/search?" + urlencode({"q": q, "limit": 5})).get("data") or []
        qn = _norm(q)
        hit = next((h for h in hits if _norm(h["artist"]["name"]) in qn and _norm(h["title"])[:6] in qn), None)
        if not hit:
            return {"found": False, "query": q}
        dz = _get_json(f"https://api.deezer.com/track/{hit['id']}")
        isrc, dz_artist, dz_title = dz.get("isrc"), dz["artist"]["name"], dz["title"]
        out = {"found": False, "query": q, "artist": dz_artist, "track": dz_title, "isrc": isrc,
               "deezer": dz.get("link")}
        if dz.get("bpm"):
            out.update(found=True, bpm=round(float(dz["bpm"]), 1), source="Deezer")
        artists = _get_json("https://api.reccobeats.com/v1/artist/search?" +
                            urlencode({"searchText": dz_artist, "size": 8})).get("content") or []
        for a in artists:
            if _norm(a["name"]) != _norm(dz_artist):
                continue
            for page in range(4):
                tr = _get_json(f"https://api.reccobeats.com/v1/artist/{a['id']}/track?size=50&page={page}")
                for t in tr.get("content") or []:
                    if (isrc and t.get("isrc") == isrc) or _norm(t.get("trackTitle")) == _norm(dz_title):
                        f = (_get_json("https://api.reccobeats.com/v1/audio-features?ids=" + t["id"]).get("content") or [None])[0]
                        if f and f.get("tempo"):
                            bpm = float(f["tempo"])
                            r = round(bpm)
                            out.update(found=True, bpm=int(r) if abs(bpm - r) < 0.35 else round(bpm, 1),
                                       source="Spotify via ReccoBeats")
                            if f.get("key", -1) >= 0:
                                out["key"] = key_info(int(f["key"]), f.get("mode") == 0)
                        return out
                if page + 1 >= (tr.get("totalPages") or 1):
                    break
        return out
    except Exception as e:  # noqa: BLE001  (network is optional)
        print("[db] lookup failed:", e, file=sys.stderr)
        return None


# ------------------------------------------------------------ download -----
CLEAN_TAGS = re.compile(r"[\[\(【](?:free|free for profit|free download|sold|\d{2,3}\s*bpm)[^\]\)】]*[\]\)】]", re.I)


def clean_title(title, uploader=None):
    """'[FREE] Gunna Type Beat "HARDER" | 150 BPM' -> 'HARDER (Gunna Type Beat)'."""
    title = title or "beat"
    q = re.search(r"[\"“”'‘’«]([^\"“”‘’«»]{2,40})[\"“”'‘’»]", title)
    t = CLEAN_TAGS.sub("", title)
    t = re.sub(r"\d{2,3}(?:[.,]\d+)?\s*bpm", "", t, flags=re.I)
    t = KEY_TOKEN.sub("", t)
    if q:
        name = q.group(1).strip()
        rest = t.replace(q.group(0), " ")
        rest = re.split(r"[|•·\-–—]", rest)[0]
        rest = re.sub(r"\s+", " ", rest).strip(" -_.,x")
        t = f"{name} ({rest})" if rest and len(rest) < 60 else name
    t = re.sub(r"[|•·]+", " ", t)
    t = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -_.")
    return (t or "beat")[:110]


def unique_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 2
    while os.path.exists(f"{base} ({i}){ext}"):
        i += 1
    return f"{base} ({i}){ext}"


class _Log:
    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        print("[yt-dlp warning]", msg, file=sys.stderr)

    def error(self, msg):
        print("[yt-dlp error]", msg, file=sys.stderr)


# Services whose audio is DRM-protected: yt-dlp can't fetch them, so say so
# plainly instead of failing.
_BLOCKED_HOSTS = [
    (("open.spotify.com", "spotify.link", "music.apple.com", "deezer.com", "deezer.page.link",
      "tidal.com", "listen.tidal.com", "music.amazon."),
     "Spotify, Apple Music, Deezer, Tidal e Amazon Music sono protetti (DRM): incolla il link YouTube o SoundCloud dello stesso brano."),
]


# Splice. yt-dlp has no Splice extractor (pages give "Unsupported URL"), so the
# page is read here. What a public page serves (checked 2026-12):
# - a pack's demo track: a plain MP3 at a public, unsigned URL ("preview_mp3"
#   asset of the pack). That is what gets downloaded.
# - a single sample's preview: the page JSON carries a "preview_mp3" asset
#   (a signed S3 URL valid for 6 hours). It is fetched right away and passed
#   to the same conversion/analysis pipeline as every other download.
_SPLICE_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_SPLICE_PACK = re.compile(r"^https?://(?:www\.)?splice\.com/sounds/packs/([^/?#]+)/([^/?#]+)", re.I)
_SPLICE_PREVIEW_MSG = "Impossibile estrarre l'anteprima da questo link Splice"
_SPLICE_PAGE_CACHE = {"url": None, "html": None}


def is_splice_url(url: str) -> bool:
    return "splice.com" in url and "/sounds/" in url


def _splice_host(url):
    host = re.sub(r"^[a-z]+://", "", url.lower()).split("/")[0].split(":")[0]
    return host == "splice.com" or host.endswith(".splice.com")


def _splice_get_page(page_url):
    """Fetch a Splice page (HTML) once; None on any network/HTTP error."""
    if _SPLICE_PAGE_CACHE["url"] == page_url and _SPLICE_PAGE_CACHE["html"] is not None:
        return _SPLICE_PAGE_CACHE["html"]
    import requests
    try:
        resp = requests.get(page_url, headers={"User-Agent": _SPLICE_UA}, timeout=15)
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code != 200 or not resp.text:
        return None
    _SPLICE_PAGE_CACHE["url"] = page_url
    _SPLICE_PAGE_CACHE["html"] = resp.text
    return resp.text


def _splice_clean_url(u):
    u = u.replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
    return u.strip().rstrip("\\")


def _extract_splice_preview(html):
    """Pull the preview_mp3 URL out of a Splice page's HTML/JSON."""
    if not html:
        return None
    # Splice embeds JSON as a JS string, so quotes are often escaped (\").
    text = html
    for _ in range(2):
        text = text.replace('\\"', '"').replace("\\/", "/")
    text = text.replace("\\u0026", "&")
    # Preferred: the file object whose asset_file_type_slug is preview_mp3.
    # The fields can come in either order ("slug", "url" or "url", "slug").
    for m in re.finditer(r'"asset_file_type_slug"\s*:\s*"preview_mp3"', text):
        start = text.rfind("{", 0, m.start())
        end = text.find("}", m.end())
        obj = text[max(start, 0):end if end != -1 else len(text)]
        u = re.search(r'"url"\s*:\s*"([^"]+)"', obj)
        if u:
            return _splice_clean_url(u.group(1))
    # Fallback: any signed audio_samples MP3 URL on the page.
    m = re.search(
        r'https://spliceproduction\.s3\.us-west-1\.amazonaws\.com/audio_samples/[^"\'\s]+?\.mp3(?:\?[^"\'\s]*)?',
        text,
    )
    if m:
        return _splice_clean_url(m.group(0))
    return None


def get_splice_preview_url(page_url: str) -> str | None:
    page = _splice_get_page(page_url)
    if page is None:
        return None
    return _extract_splice_preview(page)


def _splice_descramble(data):
    """Undo Splice's preview scrambling, the same way its web player does.

    The file is a header ("sp", 8-byte little-endian block size, 18-byte key)
    followed by four blocks: blocks 0 and 2 are XORed with the repeating key,
    blocks 1 and 3 are plain MP3. Without this, ffmpeg only decodes half the
    audio. Plain files are returned untouched.
    """
    if len(data) < 28 or data[:2] != b"sp":
        return data
    block = int.from_bytes(data[2:10], "little")
    if not block or block > len(data):
        return data
    key = data[10:28]
    buf = bytearray(data)
    total = len(buf)
    for start in (28, 28 + 2 * block):
        end = min(start + block, total)
        for i in range(start, end):
            buf[i] ^= key[(i - start) % len(key)]
    return bytes(buf)


def download_splice_preview(page_url: str, save_path: str) -> bool:
    preview_url = get_splice_preview_url(page_url)
    if not preview_url:
        return False
    import requests
    try:
        resp = requests.get(preview_url, headers={"User-Agent": _SPLICE_UA}, timeout=30)
    except Exception:  # noqa: BLE001
        return False
    if resp.status_code != 200 or not resp.content:
        return False
    data = _splice_descramble(resp.content)
    try:
        with open(save_path, "wb") as f:
            f.write(data)
    except OSError:
        return False
    return True


def _splice_sample_meta(page_url):
    """Title/description/thumbnail for a Splice sample page."""
    import html as _html
    page = _splice_get_page(page_url)

    def meta(*names):
        if not page:
            return None
        for name in names:
            m = re.search(r'<meta[^>]+(?:property|name)="' + re.escape(name) + r'"[^>]+content="([^"]*)"', page)
            if m:
                return _html.unescape(m.group(1))
        return None

    title = meta("og:title", "twitter:title")
    if not title and page:
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        if m:
            title = _html.unescape(m.group(1)).strip()
    if title:
        title = re.sub(r"\s*\|\s*Splice(?: Sounds)?\s*$", "", title).strip()
    if not title:
        path = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/]+", "", page_url).split("?")[0].strip("/")
        slug = path.split("/")[-1] if path else ""
        if not slug or re.fullmatch(r"[0-9a-f-]{16,}", slug, re.I):
            slug = "Splice sample"
        title = re.sub(r"[-_]+", " ", slug).strip().title() or "Splice sample"
    return {
        "title": title,
        "description": meta("og:description", "description") or "",
        "thumbnail": meta("og:image"),
        "uploader": "Splice",
        "webpage_url": meta("og:url") or page_url,
    }


def _splice_pack_demo(page):
    """(demo_url, title, description, thumbnail) from a Splice pack page's HTML."""
    import html as _html

    def meta(prop):
        m = re.search(r'<meta[^>]+property="og:' + prop + r'"[^>]+content="([^"]*)"', page)
        return _html.unescape(m.group(1)) if m else None

    title = meta("title") or "Splice pack"
    title = re.sub(r"\s*\|\s*Splice(?: Sounds)?\s*$", "", title)
    m = re.match(r"(.+?):\s.*?\bby\s+(.+)$", title)  # pack: "Name: Hip Hop Sample Pack by Vendor"
    if m:
        title = f"{m.group(1)} - {m.group(2)} (Splice demo)"
    thumb = meta("image")

    demo_re = r'https://[^"\\\s]+/sample_pack_demos/[^"\\\s]+?\.mp3'
    demo = None
    # The pack's own demo sits in the same asset list as its cover image; the
    # page also lists related packs, each with their own demo.
    cover = "/".join(thumb.split("/")[-2:]) if thumb else None
    if cover:
        for block in re.finditer(r'asset_files\\?"\s*:\s*\[(.*?)\]', page, re.S):
            if cover in block.group(1):
                d = re.search(demo_re, block.group(1))
                if d:
                    demo = d.group(0)
                    break
    if not demo:
        from collections import Counter
        found = Counter(re.findall(demo_re, page)).most_common(1)
        demo = found[0][0] if found else None
    return demo, title, meta("description") or "", thumb


def _resolve_splice(url):
    """For a Splice pack link: (direct audio URL, metadata overrides). Other
    links pass through untouched. Sample pages are handled before this in
    cmd_download via download_splice_preview()."""
    if "-scrambled/" in url.lower() and "splice" in url.lower():
        raise RuntimeError(_SPLICE_PREVIEW_MSG)
    if not _splice_host(url):
        return url, None
    m = _SPLICE_PACK.match(url)
    if not m:
        raise RuntimeError(_SPLICE_PREVIEW_MSG)
    import urllib.request
    page_url = f"https://splice.com/sounds/packs/{m.group(1)}/{m.group(2)}"
    req = urllib.request.Request(page_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            page = r.read().decode("utf-8", "replace")
    except Exception as e:
        if getattr(e, "code", None) == 404:
            raise RuntimeError("Pack Splice non trovato: controlla il link.")
        raise RuntimeError("Non riesco a raggiungere il sito: controlla il link e la connessione.")
    demo, title, description, thumb = _splice_pack_demo(page)
    if not demo:
        raise RuntimeError("Questo pack Splice non ha una demo pubblica da scaricare.")
    return demo, {"title": title, "description": description, "thumbnail": thumb,
                  "uploader": m.group(1).replace("-", " ").title(), "webpage_url": page_url}


def _blocked(url):
    low = url.lower()
    host = re.sub(r"^[a-z]+://", "", low).split("/")[0]
    for hosts, msg in _BLOCKED_HOSTS:
        if any(host == h or host.endswith("." + h) or (h.endswith(".") and h in host) for h in hosts):
            return msg
    return None


def _convert_audio(src, tmp, fmt, ffmpeg):
    """Convert a local audio file to fmt (wav/mp3) with ffmpeg."""
    dest = os.path.join(tmp, "converted." + fmt)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vn"]
    if fmt == "mp3":
        cmd += ["-acodec", "libmp3lame", "-b:a", "320k"]
    else:
        cmd += ["-acodec", "pcm_s16le"]
    cmd.append(dest)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **NO_WINDOW)
    if proc.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        detail = proc.stderr.decode(errors="ignore").strip()
        if detail:
            print("[ffmpeg]", detail, file=sys.stderr)
        raise RuntimeError("Download riuscito ma conversione fallita.")
    return dest


def cmd_download(url, out_dir, fmt):
    import yt_dlp

    blocked = _blocked(url)
    if blocked:
        raise RuntimeError(blocked)

    # Splice sample pages: extract the signed preview MP3 URL and download it
    # right away (the URL expires), then run the usual conversion/analysis.
    splice_preview = is_splice_url(url) and _splice_host(url) and not _SPLICE_PACK.match(url)
    overrides = None
    if not splice_preview:
        url, overrides = _resolve_splice(url)

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg non trovato. Esegui di nuovo l'installazione (install.sh / install.ps1).")
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="beatgrab_")

    if splice_preview:
        stage("downloading", "Download anteprima Splice…")
        preview_path = os.path.join(tmp, "splice_preview.mp3")
        if not download_splice_preview(url, preview_path):
            raise RuntimeError(_SPLICE_PREVIEW_MSG)
        meta = _splice_sample_meta(url)
        title = meta["title"]
        description = meta["description"]
        uploader = meta["uploader"]
        webpage_url = meta["webpage_url"]
        info = {
            "id": None, "title": title, "uploader": uploader, "channel": uploader,
            "description": description, "thumbnail": meta["thumbnail"],
            "webpage_url": webpage_url,
        }
        emit("meta", id=None, title=title, uploader=uploader, description=description,
             thumbnail=info.get("thumbnail"), duration=None, webpage_url=webpage_url)
        text = parse_text(title, description)
        emit("text_info", **{k: v for k, v in text.items() if v is not None})
        db = None
        if not (text.get("bpm") and text.get("key")) and song_query(title, info.get("artist"), info.get("track")):
            stage("database", "Cerco il brano nel database online…")
            db = db_lookup(title, info.get("artist"), info.get("track"))
            if db:
                emit("db_info", **db)
        stage("converting", "Conversione in " + fmt.upper() + "…")
        src = _convert_audio(preview_path, tmp, fmt, ffmpeg)
    else:
        last_pct = [-1]

        def hook(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                if total:
                    pct = int(done * 100 / total)
                    if pct != last_pct[0]:
                        last_pct[0] = pct
                        emit("progress", pct=pct, speed=d.get("speed"), eta=d.get("eta"))
            elif d.get("status") == "finished":
                stage("converting", "Conversione in " + fmt.upper() + "…")

        pp = {"key": "FFmpegExtractAudio", "preferredcodec": fmt}
        if fmt == "mp3":
            pp["preferredquality"] = "320"
        opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": _Log(),
            "progress_hooks": [hook],
            "postprocessors": [pp],
            "ffmpeg_location": ffmpeg,
            "retries": 3,
        }

        stage("metadata", "Lettura informazioni dal link…")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        raise RuntimeError("Playlist vuota.")
                    info = entries[0]
                if overrides:
                    info.update({k: v for k, v in overrides.items() if v})
                title = info.get("title") or "beat"
                description = info.get("description") or ""
                if re.search(r"<(a|br|p|div)\b", description, re.I):  # SoundCloud & co. send HTML
                    import html
                    description = re.sub(r"<br\s*/?>|</p>", "\n", description, flags=re.I)
                    description = html.unescape(re.sub(r"<[^>]+>", "", description)).strip()
                emit("meta",
                     id=info.get("id"), title=title, uploader=info.get("uploader") or info.get("channel"),
                     description=description, thumbnail=info.get("thumbnail"),
                     duration=info.get("duration"), webpage_url=info.get("webpage_url") or url)
                text = parse_text(title, description)
                emit("text_info", **{k: v for k, v in text.items() if v is not None})
                db = None
                if not (text.get("bpm") and text.get("key")) and song_query(title, info.get("artist"), info.get("track")):
                    stage("database", "Cerco il brano nel database online…")
                    db = db_lookup(title, info.get("artist"), info.get("track"))
                    if db:
                        emit("db_info", **db)

                stage("downloading", "Download audio…")
                ydl.process_ie_result(info, download=True)
        except yt_dlp.utils.DownloadError as e:
            msg = str(e).replace("ERROR: ", "")
            raise RuntimeError(_friendly_error(msg, url))

        files = [f for f in os.listdir(tmp) if f.lower().endswith("." + fmt)]
        if not files:
            raise RuntimeError("Download riuscito ma conversione fallita.")
        src = os.path.join(tmp, files[0])

    analysis = analyze_file(src)

    dbf = db if db and db.get("found") else {}
    bpm = text.get("bpm") or dbf.get("bpm") or analysis["bpm"]
    key_obj = text.get("key") or dbf.get("key") or analysis["key"]
    key = key_obj["key"]
    bpm_s = (str(int(bpm)) if float(bpm).is_integer() else str(bpm))
    name = f"{clean_title(title)} - {bpm_s} BPM {key}.{fmt}"
    dest = unique_path(os.path.join(out_dir, name))
    shutil.move(src, dest)
    shutil.rmtree(tmp, ignore_errors=True)

    emit("result",
         file=dest, title=title, uploader=info.get("uploader") or info.get("channel"),
         url=info.get("webpage_url") or url, thumbnail=info.get("thumbnail"),
         description=description, format=fmt,
         text=text, analysis=analysis, db=db,
         bpm=bpm, key=key_obj)


def _friendly_error(msg, url=""):
    low = msg.lower()
    youtube = bool(re.search(r"(youtube\.com|youtu\.be)", url, re.I))
    if "failed to resolve" in low or "name or service not known" in low or "getaddrinfo" in low or "timed out" in low:
        return "Non riesco a raggiungere il sito: controlla il link e la connessione."
    if "private" in low:
        return "Il contenuto è privato."
    if "unsupported url" in low or "is not a valid url" in low:
        return "Da questo link non riesco a scaricare audio: il sito non è supportato o la pagina non contiene audio."
    if "no video formats" in low or "requested format is not available" in low or "no media" in low:
        return "In questo link non c'è audio da scaricare."
    if "sign in" in low and "age" in low:
        return "Video con limite di età: non scaricabile senza login."
    if "login" in low or "log in" in low or "cookies" in low or "sign in" in low:
        return "Questo contenuto richiede il login sul sito: non posso scaricarlo."
    if "unavailable" in low or "not available" in low or "http error 404" in low:
        return "Contenuto non disponibile (rimosso o bloccato nel tuo paese)."
    if "http error 403" in low or "signature" in low or "nsig" in low or "challenge" in low:
        site = "YouTube" if youtube else "Il sito"
        return site + " ha bloccato il download. Prova 'Aggiorna motore' nelle impostazioni. (" + msg[:160] + ")"
    return msg[:300]


def cmd_analyze(path):
    """A file the user put in the beats folder: BPM/key from its name if present,
    the online database for official songs, then the audio analysis."""
    stem = os.path.splitext(os.path.basename(path))[0]
    text = parse_text(stem, "")
    for k in ("bpm_source", "key_source"):
        if k in text:
            text[k] = "filename"
    db = None
    if not (text.get("bpm") and text.get("key")) and song_query(stem):
        stage("database", "Cerco il brano nel database online…")
        db = db_lookup(stem)
    analysis = analyze_file(path)
    dbf = db if db and db.get("found") else {}
    title = re.sub(r"\s*-\s*\d{2,3}(?:\.\d)?\s*BPM\b.*$", "", stem, flags=re.I).strip() or stem
    emit("result", file=path, title=title, uploader=None, url=None, thumbnail=None, description="",
         format=os.path.splitext(path)[1].lstrip(".").lower(), local=True,
         text={k: v for k, v in text.items() if v is not None}, analysis=analysis, db=db,
         bpm=text.get("bpm") or dbf.get("bpm") or analysis["bpm"],
         key=text.get("key") or dbf.get("key") or analysis["key"])


def cmd_check():
    import yt_dlp
    emit("check", ok=bool(find_ffmpeg()), ytdlp=yt_dlp.version.__version__,
         ffmpeg=find_ffmpeg(), deno=find_tool("deno"),
         python=sys.version.split()[0])


def cmd_update():
    stage("updating", "Aggiornamento yt-dlp…")
    proc = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U", "yt-dlp[default]", "deno"],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, **NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError("Aggiornamento fallito: " + proc.stdout.decode(errors="ignore")[-300:])
    out = subprocess.run([sys.executable, "-c", "import yt_dlp;print(yt_dlp.version.__version__)"],
                         stdout=subprocess.PIPE, check=False, **NO_WINDOW).stdout.decode().strip()
    emit("updated", ytdlp=out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", help="append stderr to this file")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download")
    d.add_argument("--url", required=True)
    d.add_argument("--out", required=True)
    d.add_argument("--format", default="wav", choices=["wav", "mp3"])
    a = sub.add_parser("analyze")
    a.add_argument("--file", required=True)
    sub.add_parser("check")
    sub.add_parser("update")
    args = ap.parse_args()
    if args.log:
        try:
            sys.stderr = open(args.log, "a", encoding="utf-8", buffering=1)
            sys.stdout = sys.stderr
            import datetime
            print("\n==== " + datetime.datetime.now().isoformat() + " " + " ".join(sys.argv[1:]), file=sys.stderr)
        except OSError:
            pass
    try:
        if args.cmd == "download":
            cmd_download(args.url, args.out, args.format)
        elif args.cmd == "analyze":
            cmd_analyze(args.file)
        elif args.cmd == "check":
            cmd_check()
        elif args.cmd == "update":
            cmd_update()
    except Exception as e:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        emit("error", message=str(e) or e.__class__.__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
