#!/usr/bin/env python3
"""BeatGrab helper: downloads a YouTube beat, reads BPM/key from the title and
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


def cmd_download(url, out_dir, fmt):
    import yt_dlp

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg non trovato. Esegui di nuovo l'installazione (install.sh / install.ps1).")
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="beatgrab_")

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

    stage("metadata", "Lettura informazioni del video…")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    raise RuntimeError("Playlist vuota.")
                info = entries[0]
            title = info.get("title") or "beat"
            description = info.get("description") or ""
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
        raise RuntimeError(_friendly_error(msg))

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


def _friendly_error(msg):
    low = msg.lower()
    if "private" in low:
        return "Il video è privato."
    if "unavailable" in low or "not available" in low:
        return "Video non disponibile (rimosso o bloccato nel tuo paese)."
    if "sign in" in low and "age" in low:
        return "Video con limite di età: non scaricabile senza login."
    if "unsupported url" in low or "is not a valid url" in low:
        return "Link non valido: incolla un link di YouTube."
    if "http error 403" in low or "signature" in low or "nsig" in low or "challenge" in low:
        return "YouTube ha bloccato il download. Prova 'Aggiorna motore' nelle impostazioni. (" + msg[:160] + ")"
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
