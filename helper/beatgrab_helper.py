#!/usr/bin/env python3
"""BeatGrab helper: downloads a beat from any link yt-dlp supports (YouTube,
SoundCloud, TikTok, Instagram, direct audio files…), reads BPM/key from the title and
description, and detects them from the audio.

Talks to the plugin with one JSON object per line on stdout. Everything else
(yt-dlp logs, warnings) goes to stderr.

Commands:
  download --url URL --out DIR [--format wav|mp3] [--tiktok-browser NAME]
  analyze  --file PATH
  check
  update                          yt-dlp and the other engine packages
  app-check   --current X.Y.Z     is there a newer BeatGrab release on GitHub?
  app-update  --current X.Y.Z     download it and replace the installed plugin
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
# plainly instead of failing. Spotify links are handled separately: their public
# metadata is matched to the same song on YouTube (see the Spotify section).
_BLOCKED_HOSTS = [
    (("music.apple.com", "deezer.com", "deezer.page.link",
      "tidal.com", "listen.tidal.com", "music.amazon."),
     "Apple Music, Deezer, Tidal e Amazon Music sono protetti (DRM): incolla il link YouTube o SoundCloud dello stesso brano."),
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


def _splice_asset_data(page, page_url=""):
    """The sample's embedded JSON object (bpm, key, chord_type...) from a Splice page."""
    if not page:
        return None
    import json
    m = re.search(r"/sounds/sample/([0-9a-f-]{16,})", page_url or "", re.I)
    sample_id = m.group(1).lower() if m else ""
    found = []

    def walk(value, depth=0):
        if depth > 8:
            return
        if isinstance(value, str):
            s = value.strip()
            if s[:1] in ("{", "["):
                try:
                    walk(json.loads(s), depth + 1)
                except (TypeError, ValueError):
                    pass
        elif isinstance(value, dict):
            if value.get("__typename") == "SampleAsset" or (
                "bpm" in value and "key" in value and "chord_type" in value
                and ("uuid" in value or "name" in value)
            ):
                found.append(value)
            for v in value.values():
                walk(v, depth + 1)
        elif isinstance(value, list):
            for v in value:
                walk(v, depth + 1)

    for m in re.finditer(r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
                         page, re.S | re.I):
        try:
            walk(json.loads(m.group(1)))
        except (TypeError, ValueError):
            pass
    if sample_id:
        for asset in found:
            if str(asset.get("uuid", "")).lower() == sample_id:
                return asset
    return found[0] if found else None


def _splice_page_key(asset):
    if not asset:
        return None
    m = re.fullmatch(r"\s*([A-Ga-g])\s*([#♯b♭]?)\s*", str(asset.get("key") or ""))
    if not m:
        return None
    parsed = _parse_key(m.group(1), m.group(2), asset.get("chord_type"))
    return parsed[0] if parsed else None


def _splice_sample_meta(page_url):
    """Title/description/thumbnail plus page BPM/key for a Splice sample page."""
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

    asset = _splice_asset_data(page, page_url)
    bpm = None
    if asset and not isinstance(asset.get("bpm"), bool):
        try:
            val = float(asset.get("bpm"))
            if 20 <= val <= 400:
                bpm = int(val) if val.is_integer() else round(val, 2)
        except (TypeError, ValueError):
            pass
    if bpm is None and page:
        m = re.search(r'<dt[^>]*>\s*BPM\s*</dt>\s*<dd[^>]*>\s*(\d+(?:[.,]\d+)?)\s*</dd>', page, re.S | re.I)
        if m:
            val = float(m.group(1).replace(",", "."))
            if 20 <= val <= 400:
                bpm = int(val) if val.is_integer() else round(val, 2)

    return {
        "title": title,
        "description": meta("og:description", "description") or "",
        "thumbnail": meta("og:image"),
        "uploader": "Splice",
        "webpage_url": meta("og:url") or page_url,
        "bpm": bpm,
        "key": _splice_page_key(asset),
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


# ---------------------------------------------------------------- Spotify ---
# Spotify's audio is DRM-protected, so it is never fetched. For a public track
# link we read title/artist/cover from Spotify's embed page, then download the
# same song from YouTube through yt-dlp, just like any other link.
_SPOTIFY_URL = re.compile(r"^https?://(?:[\w-]+\.)*spotify\.(?:com|link|app\.link)(?:[/?#]|$)", re.I)
_SPOTIFY_SHORT = re.compile(r"^https?://(?:[\w-]+\.)*spotify\.(?:link|app\.link)(?:[/?#]|$)", re.I)
_SPOTIFY_PATH = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(track|album|playlist|artist|episode)/([A-Za-z0-9]+)", re.I)
_SPOTIFY_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def is_spotify_url(url: str) -> bool:
    u = (url or "").strip()
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return bool(_SPOTIFY_URL.match(u))


def _spotify_canonical(url):
    """Follow spotify.link / spotify.app.link redirects and return (kind, id, canonical URL)."""
    import requests
    from urllib.parse import urljoin, urlparse

    current = (url or "").strip()
    if not re.match(r"^https?://", current, re.I):
        current = "https://" + current
    for _ in range(6):
        if not _SPOTIFY_SHORT.match(current):
            break
        try:
            r = requests.get(current, headers={"User-Agent": _SPOTIFY_UA}, allow_redirects=False, timeout=15)
        except Exception:  # noqa: BLE001
            raise RuntimeError("Non riesco a raggiungere il sito: controlla il link e la connessione.")
        loc = r.headers.get("Location")
        if r.status_code in (301, 302, 303, 307, 308) and loc:
            current = urljoin(current, loc)
        else:
            break

    parsed = urlparse(current)
    host = (parsed.hostname or "").lower()
    if host != "spotify.com" and not host.endswith(".spotify.com"):
        raise RuntimeError("Link Spotify non valido: incolla il link di un brano.")
    m = _SPOTIFY_PATH.match(parsed.path or "")
    if not m:
        raise RuntimeError("Link Spotify non valido: incolla il link di un brano.")
    kind, item_id = m.group(1).lower(), m.group(2)
    if kind != "track":
        raise RuntimeError("Per ora posso scaricare solo singoli brani da Spotify: incolla il link di un brano.")
    return kind, item_id, f"https://open.spotify.com/{kind}/{item_id}"


def _spotify_meta(url):
    """Public metadata for a Spotify track, without using Spotify's audio stream."""
    import requests

    kind, item_id, canonical = _spotify_canonical(url)
    name = artist = thumb = None
    try:
        r = requests.get(f"https://open.spotify.com/embed/{kind}/{item_id}",
                         headers={"User-Agent": _SPOTIFY_UA, "Accept-Language": "en"},
                         timeout=15)
        if r.status_code == 200:
            m = re.search(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', r.text, re.S)
            if m:
                data = json.loads(m.group(1))
                state = (((data.get("props") or {}).get("pageProps") or {}).get("state") or {})
                entity = (state.get("data") or {}).get("entity") or {}
                if isinstance(entity, dict):
                    name = entity.get("name") or entity.get("title")
                    artists = entity.get("artists") or []
                    if isinstance(artists, list):
                        artist = ", ".join(a.get("name") for a in artists
                                           if isinstance(a, dict) and a.get("name")) or None
                    imgs = ((entity.get("visualIdentity") or {}).get("image") or [])
                    if isinstance(imgs, list):
                        best = max((i for i in imgs if isinstance(i, dict) and i.get("url")),
                                   key=lambda i: (i.get("maxWidth") or 0) * (i.get("maxHeight") or 0), default=None)
                        if best:
                            thumb = best.get("url")
            if not name:
                t = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
                if t:
                    import html as _html
                    title = _html.unescape(t.group(1)).strip()
                    mm = re.match(r"(.+?)\s+-\s+(.+?)\s*\|\s*Spotify$", title)
                    if mm:
                        name, artist = mm.group(1).strip(), mm.group(2).strip()
                    else:
                        name = re.sub(r"\s*\|\s*Spotify$", "", title).strip() or None
    except Exception as e:  # noqa: BLE001
        print("[spotify] embed metadata failed:", e, file=sys.stderr)

    if not name:
        try:
            r = requests.get("https://open.spotify.com/oembed", params={"url": canonical},
                             headers={"User-Agent": _SPOTIFY_UA}, timeout=15)
            if r.status_code == 200:
                d = r.json()
                name = d.get("title")
                thumb = thumb or d.get("thumbnail_url")
                artist = artist or d.get("author_name")
        except Exception as e:  # noqa: BLE001
            print("[spotify] oembed failed:", e, file=sys.stderr)

    if not name:
        raise RuntimeError("Non riesco a leggere il link Spotify: controlla il link e la connessione.")
    name = re.sub(r"\s+", " ", str(name)).strip()
    artist = re.sub(r"\s+", " ", str(artist)).strip() if artist else ""
    return {
        "url": canonical,
        "name": name,
        "artist": artist,
        "title": f"{artist} - {name}" if artist else name,
        "query": f"{artist} {name}" if artist else name,
        "thumbnail": thumb,
    }


class HelperError(RuntimeError):
    """An error the interface can offer a specific way out of (see `code`)."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- TikTok ----
# TikTok sends many connections to its login page even for public videos. When the
# user opts in, yt-dlp reads the TikTok session from a browser they're signed in with.
_TIKTOK = re.compile(r"^https?://(?:[\w-]+\.)*tiktok\.com(?:[/?#]|$)", re.I)
_TIKTOK_PLAYER = re.compile(r"^https?://(?:www\.)?tiktok\.com/player/v1/(\d+)", re.I)


def _browsers():
    """Browsers on this computer whose cookies yt-dlp can read."""
    home = os.path.expanduser("~")
    if IS_WIN:
        # Chrome, Edge and Brave encrypt cookies so that only they can read them on Windows.
        roots = {"firefox": os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")}
    else:
        sup = os.path.join(home, "Library", "Application Support")
        roots = {"chrome": os.path.join(sup, "Google", "Chrome"), "firefox": os.path.join(sup, "Firefox", "Profiles"),
                 "brave": os.path.join(sup, "BraveSoftware", "Brave-Browser"), "edge": os.path.join(sup, "Microsoft Edge")}
    return [name for name, path in roots.items() if os.path.isdir(path)]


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


def cmd_download(url, out_dir, fmt, tiktok_browser=None):
    import yt_dlp
    from yt_dlp.cookies import CookieLoadError

    player = _TIKTOK_PLAYER.match(url)
    if player:  # the embeddable player: same video, but yt-dlp only knows its normal address
        url = f"https://www.tiktok.com/@/video/{player.group(1)}"
    tiktok = bool(_TIKTOK.match(url))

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
        if meta.get("bpm") is not None:
            text["bpm"] = meta["bpm"]
            text["bpm_source"] = "page"
            text["bpm_snippet"] = None
        if meta.get("key"):
            text["key"] = meta["key"]
            text["key_source"] = "page"
            text["key_snippet"] = None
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
        if tiktok and tiktok_browser:
            opts["cookiesfrombrowser"] = (tiktok_browser,)

        stage("metadata", "Lettura informazioni dal link…")
        spotify = _spotify_meta(url) if is_spotify_url(url) else None
        fetch_url = "ytsearch1:" + spotify["query"] if spotify else url
        if spotify:
            stage("searching", "Cerco il brano su YouTube…")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(fetch_url, download=False)
                if info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    if not entries:
                        if spotify:
                            raise RuntimeError("Non ho trovato il brano su YouTube: controlla il link Spotify.")
                        raise RuntimeError("Playlist vuota.")
                    info = entries[0]
                if overrides:
                    info.update({k: v for k, v in overrides.items() if v})
                if spotify:
                    info.update({
                        "title": spotify["title"],
                        "uploader": spotify["artist"] or info.get("uploader"),
                        "channel": spotify["artist"] or info.get("channel"),
                        "thumbnail": spotify["thumbnail"] or info.get("thumbnail"),
                        "webpage_url": spotify["url"],
                        "artist": spotify["artist"],
                        "track": spotify["name"],
                    })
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
        except CookieLoadError:
            raise HelperError("Non riesco a leggere il login TikTok dal browser scelto. Provane un altro nelle impostazioni.",
                              "tiktok_login")
        except yt_dlp.utils.DownloadError as e:
            msg = str(e).replace("ERROR: ", "")
            if tiktok and re.search(r"requiring login|log in for access|cookies", msg, re.I):
                if tiktok_browser:
                    raise HelperError("TikTok chiede ancora il login: entra in TikTok dal browser scelto, poi riprova.",
                                      "tiktok_login")
                raise HelperError("TikTok da questa connessione mostra i video solo a chi ha fatto il login.", "tiktok_login")
            raise RuntimeError(_friendly_error(msg, fetch_url))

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
    youtube = bool(re.search(r"(youtube\.com|youtu\.be)", url, re.I)) or url.startswith("ytsearch")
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


# ------------------------------------------------- match to the project ----
def cmd_match(path, out_dir, from_bpm, to_bpm, semitones, key):
    """A copy of the beat at the project's tempo and key. The original is never touched."""
    if not os.path.isfile(path):
        raise RuntimeError("File non trovato: è stato spostato o eliminato?")
    if not (20 <= from_bpm <= 400 and 20 <= to_bpm <= 400 and -12 <= semitones <= 12):
        raise RuntimeError("BPM o tonalità non validi.")
    try:
        from pedalboard import time_stretch
        import soundfile as sf
    except ImportError:
        raise HelperError("Per adattare le tracce serve il motore aggiornato.", "engine_outdated")
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg non trovato. Esegui di nuovo l'installazione (install.sh / install.ps1).")

    rate = to_bpm / from_bpm   # half or double time is the interface's choice
    bpm = round(to_bpm, 2)
    stage("matching", "Adatto la traccia…")
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="beatgrab_")
    try:
        raw = os.path.join(tmp, "in.wav")
        proc = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", path, "-vn", "-ac", "2", "-c:a", "pcm_f32le", raw],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **NO_WINDOW)
        if proc.returncode != 0:
            raise RuntimeError("Impossibile decodificare l'audio: " + proc.stderr.decode(errors="ignore")[-300:])
        y, sr = sf.read(raw, dtype="float32", always_2d=True)
        # formants are left to move with the pitch: this is a whole mix, not a voice
        out = time_stretch(y.T.copy(), float(sr), stretch_factor=rate, pitch_shift_in_semitones=float(semitones),
                           high_quality=True, preserve_formants=False)
        peak = float(abs(out).max()) if out.size else 0.0
        if peak > 0.999:   # stretching can overshoot: turn down instead of clipping
            out = out * (0.999 / peak)
        num = lambda v: f"{v:g}"
        stem = re.sub(r"\s*-\s*\d{2,3}(?:\.\d+)?\s*BPM\b.*$", "", os.path.splitext(os.path.basename(path))[0], flags=re.I)
        name = f"{stem} - {num(bpm)} BPM{' ' + key if key else ''} (da {num(from_bpm)}, {semitones:+d}).wav"
        done = os.path.join(tmp, "out.wav")
        sf.write(done, out.T, sr, subtype="PCM_24")
        dest = os.path.join(out_dir, name)
        if os.path.exists(dest):   # it may be open in FL Studio
            dest = unique_path(dest)
        shutil.move(done, dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    emit("matched", file=dest, bpm=bpm, semitones=semitones)


def cmd_check():
    import yt_dlp
    emit("check", ok=bool(find_ffmpeg()), ytdlp=yt_dlp.version.__version__,
         ffmpeg=find_ffmpeg(), deno=find_tool("deno"), browsers=_browsers(),
         python=sys.version.split()[0])


# Everything the engine needs. The installers list the same packages.
PACKAGES = ["yt-dlp[default,curl-cffi]", "librosa", "numpy", "soundfile", "imageio-ffmpeg", "deno", "pedalboard"]


def cmd_update():
    stage("updating", "Aggiornamento yt-dlp…")
    proc = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U", *PACKAGES],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, **NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError("Aggiornamento fallito: " + proc.stdout.decode(errors="ignore")[-300:])
    out = subprocess.run([sys.executable, "-c", "import yt_dlp;print(yt_dlp.version.__version__)"],
                         stdout=subprocess.PIPE, check=False, **NO_WINDOW).stdout.decode().strip()
    emit("updated", ytdlp=out)


# ------------------------------------------------------- plugin updates ----
REPO = "luigicarmone/beatgrab"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
_CHECK_EVERY = 6 * 3600


def _version(v):
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?$", (v or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _http(url):
    import urllib.request
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "BeatGrab"}), timeout=20)


def _update_state(**changes):
    """update.json: last answer from GitHub, plus the version already put on disk."""
    path = os.path.join(APP_DIR, "update.json")
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    if changes:
        state.update(changes)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(path + ".tmp", path)
    return state


def _busy_message(headers):
    """GitHub allows 60 anonymous API calls an hour per connection, shared by everyone on it."""
    import time
    try:
        wait = int(headers.get("Retry-After") or 0) or int(headers.get("X-RateLimit-Reset") or 0) - time.time()
    except ValueError:
        wait = 0
    minutes = -(-int(wait) // 60)
    if not 1 <= minutes <= 60:
        return "GitHub è occupato: riprova più tardi."
    return f"GitHub è occupato: riprova tra {minutes} minut{'o' if minutes == 1 else 'i'}."


def _release_from_page(want):
    """The latest release as the API describes it, read from the public pages, which don't count
    towards the API limit. They show the same SHA-256; the release notes are left out."""
    with _http(f"https://github.com/{REPO}/releases/latest") as r:
        page = r.geturl()
    m = re.fullmatch(re.escape(f"https://github.com/{REPO}/releases/tag/") + r"(v?\d+\.\d+(?:\.\d+)?)", page)
    if not m:
        raise RuntimeError("unexpected release page: " + page)
    with _http(f"https://github.com/{REPO}/releases/expanded_assets/{m[1]}") as r:
        html = r.read(1 << 20).decode("utf-8", "replace")
    assets, path = [], f"/{REPO}/releases/download/{m[1]}/{want}"
    if f'href="{path}"' in html:
        row = html.split(f'href="{path}"', 1)[1].split("/releases/download/", 1)[0]   # up to the next file
        sha = re.search(r"sha256:[0-9a-f]{64}\b", row)
        assets = [{"name": want, "browser_download_url": "https://github.com" + path, "digest": sha[0] if sha else ""}]
    return {"tag_name": m[1], "html_url": page, "assets": assets}


def _latest_release(force=False):
    import time
    import urllib.error
    state = _update_state()
    if not force and state.get("version") and 0 <= time.time() - state.get("checkedAt", 0) < _CHECK_EVERY:
        return state
    want = "BeatGrab-windows.zip" if IS_WIN else "BeatGrab-mac.zip"
    try:
        with _http(f"https://api.github.com/repos/{REPO}/releases/latest") as r:
            rel = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code not in (403, 429):
            raise
        try:
            rel = _release_from_page(want)
        except Exception as e2:  # noqa: BLE001
            print("release page:", e2, file=sys.stderr)
            raise HelperError(_busy_message(e.headers), "github_busy") from e
    asset = next((a for a in rel.get("assets", []) if a.get("name") == want), None)
    version = _version(rel.get("tag_name"))
    if not asset or not version:
        raise RuntimeError("L'ultima versione su GitHub non ha un pacchetto per questo computer.")
    return _update_state(checkedAt=time.time(), version=".".join(map(str, version)),
                         url=asset["browser_download_url"], digest=asset.get("digest") or "",
                         page=rel.get("html_url") or "", notes=(rel.get("body") or "")[:4000])


def _emit_app(state, current):
    latest, cur, done = _version(state.get("version")), _version(current), _version(state.get("installed"))
    newer = bool(latest and cur and latest > cur)
    emit("app", version=state.get("version"), page=state.get("page"), notes=state.get("notes"),
         available=newer and done != latest, restart=bool(done and cur and done > cur and done == latest))


# ---------------------------------------------------------------- notices
# Announcements shown in the plugin, written in notices/notices.json on the main branch (see README).
NOTICES = f"https://raw.githubusercontent.com/{REPO}/main/notices/"
_NOTICE_LINKS = ("https://luigicarmone.com/", f"https://github.com/{REPO.split('/')[0]}/")


def _notice_image(name):
    """A picture next to notices.json, as a data URI: the interface never loads anything from the network."""
    import base64
    if not re.fullmatch(r"[\w-]+\.(svg|png|jpg)", name or ""):
        return ""
    with _http(NOTICES + name) as r:
        data = r.read((400 << 10) + 1)
    if len(data) > 400 << 10:
        raise ValueError("picture too big: " + name)
    kind = {"svg": "svg+xml", "jpg": "jpeg"}.get(name.rsplit(".", 1)[1], "png")
    return f"data:image/{kind};base64," + base64.b64encode(data).decode()


def _read_notices(raw):
    """Only what the interface needs, checked: text as text, links only to our own pages."""
    out = []
    for n in raw["notices"][:5]:
        try:
            item = {"id": str(n["id"])[:60], "from": str(n.get("from") or ""), "until": str(n.get("until") or ""),
                    "accent": n["accent"] if re.fullmatch(r"#[0-9a-fA-F]{6}", str(n.get("accent"))) else "",
                    "strip": _notice_image(n.get("strip"))}
            for lang in ("it", "en"):
                w = n.get(lang)
                if not w:
                    continue   # written in one language only: the others don't see it
                if not str(w["url"]).startswith(_NOTICE_LINKS):
                    raise ValueError("link not allowed: " + str(w["url"]))
                item[lang] = {k: str(w.get(k) or "")[:400] for k in ("title", "text", "open", "name", "go", "url", "small")}
                item[lang]["body"] = [str(p)[:600] for p in (w.get("body") or [])[:4]]
                item[lang]["image"] = _notice_image(w.get("image"))
            out.append(item)
        except Exception as e:  # noqa: BLE001  (one bad notice doesn't hide the others)
            print("notice:", repr(e), file=sys.stderr)
    return out


def _fetch_notices(force=False):
    """Leaves them in notices.json, which the plugin reads. Offline, the last ones stay."""
    import time
    path = os.path.join(APP_DIR, "notices.json")
    try:
        with open(path, encoding="utf-8") as f:
            if not force and 0 <= time.time() - json.load(f)["checkedAt"] < _CHECK_EVERY:
                return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        with _http(NOTICES + "notices.json") as r:
            raw = json.loads(r.read(64 << 10).decode("utf-8"))
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"checkedAt": time.time(), "notices": _read_notices(raw)}, f)
        os.replace(path + ".tmp", path)
        emit("notices")
    except Exception as e:  # noqa: BLE001
        print("notices:", repr(e), file=sys.stderr)


def cmd_app_check(current, force):
    _fetch_notices(force)
    _emit_app(_latest_release(force), current)


def _download_release(state, tmp):
    """The release zip, checked against the SHA-256 GitHub publishes for it."""
    import hashlib
    url, digest = state["url"], state["digest"]
    if not url.startswith(f"https://github.com/{REPO}/releases/download/") or not digest.startswith("sha256:"):
        raise RuntimeError("Aggiornamento non verificabile: scaricalo da luigicarmone.com/beatgrab.")
    path, sha, done, last = os.path.join(tmp, "update.zip"), hashlib.sha256(), 0, -1
    with _http(url) as r, open(path, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        while chunk := r.read(1 << 16):
            f.write(chunk)
            sha.update(chunk)
            done += len(chunk)
            pct = int(done * 100 / total) if total else 0
            if pct != last:
                last = pct
                emit("progress", pct=pct)
    if sha.hexdigest() != digest.split(":", 1)[1].lower():
        raise RuntimeError("Il file scaricato è danneggiato: riprova.")
    return path


def _unpack(zip_path, tmp):
    out = os.path.join(tmp, "x")
    os.makedirs(out)
    if IS_WIN:
        import zipfile
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(out)
    else:  # ditto keeps the executable bits and the signature
        subprocess.run(["/usr/bin/ditto", "-x", "-k", zip_path, out], check=True)
    root = os.path.join(out, "BeatGrab")
    needed = ["BeatGrab.vst3", os.path.join("engine", "beatgrab_helper.py")] + ([] if IS_WIN else ["BeatGrab.component"])
    if not all(os.path.exists(os.path.join(root, n)) for n in needed):
        raise RuntimeError("Il pacchetto di aggiornamento è incompleto.")
    if not IS_WIN:
        for b in ("BeatGrab.vst3", "BeatGrab.component"):
            if subprocess.run(["/usr/bin/codesign", "--verify", "--deep", os.path.join(root, b)],
                              stdout=subprocess.DEVNULL, stderr=sys.stderr, check=False).returncode:
                raise RuntimeError("Il file scaricato è danneggiato: riprova.")
    return root


def _swap_mac(root):
    """Renames, never overwrites: the DAW still has the old binary mapped in memory."""
    base = os.path.expanduser("~/Library/Audio/Plug-Ins")
    staged = []
    for folder, bundle in (("VST3", "BeatGrab.vst3"), ("Components", "BeatGrab.component")):
        dest_dir = os.path.join(base, folder)
        os.makedirs(dest_dir, exist_ok=True)
        new, old = os.path.join(dest_dir, ".beatgrab-new"), os.path.join(dest_dir, ".beatgrab-old")
        for leftover in (new, old):
            shutil.rmtree(leftover, ignore_errors=True)
        subprocess.run(["/usr/bin/ditto", os.path.join(root, bundle), new], check=True)
        staged.append((new, old, os.path.join(dest_dir, bundle)))
    swapped = []
    try:
        for new, old, dest in staged:
            had_old = os.path.exists(dest)
            if had_old:
                os.rename(dest, old)
            swapped.append((old, dest, had_old))
            os.rename(new, dest)
    except OSError:
        for old, dest, had_old in swapped:  # put the previous version back
            if had_old:
                shutil.rmtree(dest, ignore_errors=True)
                os.rename(old, dest)
        for new, _, _ in staged:
            shutil.rmtree(new, ignore_errors=True)
        raise
    for _, old, _ in staged:
        shutil.rmtree(old, ignore_errors=True)


def _swap_windows(root):
    """Program Files needs admin rights (one Windows prompt). A loaded DLL can't be
    overwritten but can be renamed, so the DAW may stay open."""
    import base64
    q = lambda s: "'" + s.replace("'", "''") + "'"  # noqa: E731
    src = os.path.join(root, "BeatGrab.vst3")
    dest = os.path.join(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files"), "VST3", "BeatGrab.vst3")
    script = f"""
$ErrorActionPreference = 'Stop'
$src = {q(src)}; $dest = {q(dest)}
$dll = Join-Path $dest 'Contents\\x86_64-win\\BeatGrab.vst3'
$old = $null
try {{
  Get-ChildItem $dest -Recurse -Filter '*.old' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  if (Test-Path $dll) {{ $old = "$dll." + [guid]::NewGuid().ToString('N') + '.old'; Move-Item $dll $old }}
  New-Item -ItemType Directory -Force $dest | Out-Null
  Copy-Item -Recurse -Force (Join-Path $src '*') $dest
  exit 0
}} catch {{
  if ($old -and (Test-Path $old)) {{ Remove-Item -Force $dll -ErrorAction SilentlyContinue; Move-Item $old $dll }}
  exit 1
}}"""
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    # A refused prompt makes Start-Process throw, so the outer PowerShell exits with 2.
    outer = ("try { $p = Start-Process powershell -Verb RunAs -WindowStyle Hidden -Wait -PassThru -ArgumentList "
             f"'-NoProfile -ExecutionPolicy Bypass -EncodedCommand {enc}'; exit $p.ExitCode }} catch {{ exit 2 }}")
    code = subprocess.run(["powershell", "-NoProfile", "-Command", outer], stdout=subprocess.DEVNULL,
                          stderr=sys.stderr, check=False, **NO_WINDOW).returncode
    if code == 2:
        raise RuntimeError("Per aggiornare serve il permesso di Windows: riprova e scegli Sì.")
    if code:
        raise RuntimeError("Windows non ha permesso di sostituire il plugin: chiudi FL Studio e riprova.")


def cmd_app_update(current):
    stage("checking", "Controllo l'ultima versione…")
    state = _latest_release(force=True)
    if not (_version(state["version"]) > (_version(current) or (0, 0, 0))):
        return _emit_app(state, current)
    tmp = tempfile.mkdtemp(prefix="beatgrab_update_")
    try:
        stage("downloading", "Scarico la nuova versione…")
        root = _unpack(_download_release(state, tmp), tmp)
        helper = os.path.join(root, "engine", "beatgrab_helper.py")
        # The new engine installs its own packages, before anything is replaced.
        stage("engine", "Aggiorno il motore…")
        out = subprocess.run([sys.executable, "-I", helper, "update"], stdout=subprocess.PIPE, stderr=sys.stderr,
                             check=False, **NO_WINDOW)
        if out.returncode:
            raise RuntimeError("Non sono riuscito ad aggiornare il motore: controlla la connessione e riprova.")
        stage("installing", "Installo il plugin…")
        (_swap_windows if IS_WIN else _swap_mac)(root)
        me = os.path.join(APP_DIR, "beatgrab_helper.py")
        shutil.copyfile(helper, me + ".new")
        os.replace(me + ".new", me)
        _emit_app(_update_state(installed=state["version"]), current)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", help="append stderr to this file")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download")
    d.add_argument("--url", required=True)
    d.add_argument("--out", required=True)
    d.add_argument("--format", default="wav", choices=["wav", "mp3"])
    d.add_argument("--tiktok-browser", choices=["chrome", "firefox", "brave", "edge"])
    a = sub.add_parser("analyze")
    a.add_argument("--file", required=True)
    m = sub.add_parser("match")
    m.add_argument("--file", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--from-bpm", type=float, required=True)
    m.add_argument("--to-bpm", type=float, required=True)
    m.add_argument("--semitones", type=int, default=0)
    m.add_argument("--key", default="")
    sub.add_parser("check")
    sub.add_parser("update")
    ac = sub.add_parser("app-check")
    ac.add_argument("--current", required=True)
    ac.add_argument("--force", action="store_true")
    au = sub.add_parser("app-update")
    au.add_argument("--current", required=True)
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
            cmd_download(args.url, args.out, args.format, args.tiktok_browser)
        elif args.cmd == "analyze":
            cmd_analyze(args.file)
        elif args.cmd == "match":
            cmd_match(args.file, args.out, args.from_bpm, args.to_bpm, args.semitones, args.key)
        elif args.cmd == "check":
            cmd_check()
        elif args.cmd == "update":
            cmd_update()
        elif args.cmd == "app-check":
            cmd_app_check(args.current, args.force)
        elif args.cmd == "app-update":
            cmd_app_update(args.current)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        emit("error", message=str(e) or e.__class__.__name__, code=getattr(e, "code", None))
        sys.exit(1)


if __name__ == "__main__":
    main()
