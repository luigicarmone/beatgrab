#!/usr/bin/env python3
"""BeatGrab helper: downloads a beat from any link yt-dlp supports (YouTube,
SoundCloud, TikTok, Instagram, direct audio files…), reads BPM/key from the title and
description, and detects them from the audio.

Talks to the plugin with one JSON object per line on stdout. Everything else
(yt-dlp logs, warnings) goes to stderr.

Commands:
  download --url URL --out DIR [--format wav|wav24|aiff|flac|mp3]
  analyze  --file PATH
  grid     --file PATH --bpm N    where bar 1 starts, and a good loop
  expand   --url URL              the tracks of a playlist
  retag    --id ID                name and tags follow a corrected BPM or key
  prints                          sound prints for beats that have none yet
  relink   --folder DIR           finds missing files by name, then by sound
  stems-install                   a separate environment with Demucs, on request
  stems    --file PATH --out DIR  voice, drums, bass, other (run by that environment)
  check
  update                          yt-dlp and the other engine packages
  app-check   --current X.Y.Z     is there a newer BeatGrab release on GitHub?
  app-update  --current X.Y.Z     download it and replace the installed plugin
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse

# ---------------------------------------------------------------- output ----
# yt-dlp and friends like to print to stdout; keep the real stdout for events.
_EVENTS = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
sys.stdout = sys.stderr

APP_DIR = os.path.dirname(os.path.abspath(__file__))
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


def emit(event, /, **data):
    data["type"] = event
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


MIN_ANALYSIS_SECONDS = 5


def analyze_file(path):
    stage("analyzing", "Analisi BPM e tonalità…")
    y, sr = decode_mono(path)
    if not y.size:
        raise RuntimeError("In questo file non c'è audio.")
    if y.size < sr * MIN_ANALYSIS_SECONDS:   # a one-shot: keep the sound, don't guess its values
        return {"bpm": None, "key": None, "short": True,
                "duration": round(y.size / sr, 1), "peaks": waveform_peaks(y)}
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


# ------------------------------------------------- bars, loops, one-shots ----
def _attack_curves(y, sr):
    """Attack curves with a 3 ms step (whole band, kick band) and the level: In Time's analysis."""
    import numpy as np
    from scipy.signal import lfilter

    step = 64
    n = y.size // step
    a = 1 - np.exp(-2 * np.pi * 140 / sr)
    low = lfilter([a], [1, a - 1], lfilter([a], [1, a - 1], y))
    curve = lambda x: np.log1p(200 * np.sqrt((x[: n * step].reshape(n, step) ** 2).mean(axis=1)))

    def rise(v):
        out = np.zeros(n)
        out[4:] = np.maximum(0, v[4:] - v[:-4])
        return out

    level = curve(y)
    return rise(level), rise(curve(low)), level, sr / step


def _fold(curve, rate, period):
    """The curve laid over itself every `period` seconds; the mean is 1."""
    import numpy as np

    bins = max(8, int(round(period * rate)))
    at = ((np.arange(curve.size) / rate / period) % 1 * bins).astype(int) % bins
    out = np.bincount(at, weights=curve, minlength=bins)
    out = (np.roll(out, 1) + 2 * out + np.roll(out, -1)) / 4
    return out * bins / (out.sum() or 1)


def _wander(full, rate, bpm):
    """How far the beat strays from a rigid grid, in seconds: a live or changing tempo."""
    import numpy as np

    half = 30 / bpm
    parts = min(12, int(full.size / rate / 8))
    prev, pos, low, high = None, 0.0, 0.0, 0.0
    size = full.size // parts if parts else 0
    for p in range(parts):
        # each part is folded on the song's own clock, so the phases compare
        masked = np.zeros(full.size)
        masked[p * size: (p + 1) * size] = full[p * size: (p + 1) * size]
        v = _fold(masked, rate, half)
        if v.max() < 1.8:   # no clear beat here: an intro, a pause
            continue
        if prev is not None:
            n = v.size
            shift = max(range(-(n // 4), n // 4 + 1), key=lambda k: float(prev @ np.roll(v, -k)))
            pos += shift / n * half
            low, high = min(low, pos), max(high, pos)
        prev = v
    return high - low


def _attack(y, sr, at, reach=.03):
    """The moment the sound near `at` begins, to the millisecond."""
    import numpy as np

    n = max(1, sr // 1000)
    a = max(0, int((at - reach) * sr))
    part = y[a: int((at + reach + .03) * sr)]
    part = part[: part.size // n * n]
    if part.size < n * 10:
        return at
    e = np.sqrt((part.reshape(-1, n) ** 2).mean(axis=1))
    ahead = np.array([e[i: i + 15].mean() for i in range(e.size)])
    behind = np.array([e[max(0, i - 8): i].mean() if i else 0.0 for i in range(e.size)])
    if a == 0 and e[:3].max() > e.max() * .1:
        return 0.0
    gain = (ahead - behind)[: int(reach * 2000) + 1]
    i = int(gain.argmax())
    if gain[i] < e.max() * .15:   # nothing starts here: trust the grid
        return at
    return (a + i * n) / sr


def detect_grid(y, sr, bpm):
    """Where bar 1 starts, for a steady tempo, and the best stretch to loop."""
    import numpy as np
    import librosa

    beat, dur = 60.0 / bpm, y.size / sr
    if dur < beat * 4 - .1:
        return None
    full, low, level, rate = _attack_curves(y, sr)
    if not full.any():
        return None

    pulse = _fold(full, rate, beat) + _fold(low, rate, beat)
    phase = (int(pulse.argmax()) + .5) / pulse.size * beat - .004   # the curve peaks 4 ms after the hit
    if phase > beat - .03:   # the file opens right on the beat
        phase -= beat

    # Which of the four beats opens the bar: kick, new chord and new level land there.
    count = int((dur - phase) / beat + .02)
    at = phase + np.arange(count) * beat
    span = lambda v, a, z, r: v[..., max(0, int(round(a * r))): max(int(round(a * r)) + 1, int(round(z * r)), 1)]
    kick = np.array([low[max(0, int(a * rate) - 6): max(1, int(a * rate) + 10)].max(initial=0) for a in at])
    loud = np.array([span(level, a, a + beat, rate).mean() for a in at])
    hop = 512
    chroma = librosa.feature.chroma_stft(y=y, sr=sr, hop_length=hop, n_fft=2048)
    seg = np.array([span(chroma, a, a + beat, sr / hop).mean(axis=1) for a in at])
    seg /= np.linalg.norm(seg, axis=1, keepdims=True) + 1e-9
    chord, section = np.zeros(count), np.zeros(count)
    for i in range(2, count - 1):   # two beats against two: a snare every other beat cancels out
        a, b = seg[i - 2] + seg[i - 1], seg[i] + seg[i + 1]
        chord[i] = 1 - float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))
    for i in range(4, count - 3):
        section[i] = (loud[i: i + 4].mean() - loud[i - 4: i].mean()) ** 2
    score = np.zeros(4)
    for votes, floor in ((kick, 0), (chord, .03), (section, .02)):   # floor: no chords or no sections, no say
        each = np.array([votes[k::4].mean() if votes[k::4].size else 0 for k in range(4)])
        score += each * 4 / ((each.sum() + floor) or 1)
    heard = np.flatnonzero(loud > loud.max() * .1)
    opening = int(heard[0]) if heard.size else 0
    score[opening % 4] += .7   # music made in a DAW usually opens on bar 1
    k = int(score.argmax())
    ranked = np.sort(score)
    while k < opening:
        k += 4

    first = _attack(y, sr, max(0.0, phase + k * beat))
    drift = _wander(full, rate, bpm)
    clear = min(1.0, max(0.0, (float(pulse.max()) - 2.5) / 3)) * min(1.0, float(ranked[-1] - ranked[-2]) / .8)
    bars = int((dur - first + .05) / (4 * beat))
    lead = y[: max(0, int((first - .004) * sr))]   # nothing to lose before bar 1? Then the file can simply start there
    empty = not lead.size or float(np.sqrt((lead ** 2).mean())) < float(np.sqrt((y ** 2).mean())) * .03
    return {"empty": empty, "bpm": bpm, "first": round(float(first), 4), "bars": bars, "drift": round(float(drift), 3),
            "sure": round(0.0 if drift > .05 else clear, 2),
            "suggest": suggest_loop(y, sr, first, beat * 4, bars)}


def suggest_loop(y, sr, first, bar, bars):
    """The 8 (or 4) bars that come round best: full level, and what follows sounds like how they begin."""
    import numpy as np
    import librosa

    if bars < 4:
        return None
    hop = 512
    mel = librosa.power_to_db(librosa.feature.melspectrogram(y=y, sr=sr, n_mels=32, hop_length=hop), ref=np.max)
    feats, level = [], []
    for b in range(bars):
        a, z = int((first + b * bar) * sr / hop), int((first + (b + 1) * bar) * sr / hop)
        part = mel[:, a:max(z, a + 8)]
        cells = [c.mean(axis=1) for c in np.array_split(part, 8, axis=1) if c.shape[1]]
        v = np.concatenate(cells + [np.full(32, -80.)] * (8 - len(cells)))
        feats.append(v)
        level.append(part.mean())
    f = np.array(feats)
    level = np.array(level)
    top = np.percentile(level, 90)
    dist = lambda a, b: float(np.sqrt(((f[a] - f[b]) ** 2).mean()))
    best = None
    for size in (8, 4):
        if bars < size:
            continue
        for s in range(0, bars - size + 1, 4 if bars >= 16 else 1):
            wrap = dist(s, s + size) if s + size < bars else 6.0       # the bar after should sound like the first
            quiet = max(0.0, float(top - level[s: s + size].min()))    # breaks and fades make poor loops
            cost = wrap + 1.2 * quiet + .01 * s + (2.0 if size == 4 else 0)
            if best is None or cost < best[0]:
                best = (cost, s, size)
    return {"start": best[1] + 1, "len": best[2]}


def sound_kind(y, sr, bpm=None):
    """'one-shot' or 'loop' for short sounds, None for whole tracks."""
    import numpy as np

    dur = y.size / sr
    if dur > 40:
        return None
    if bpm:
        bars = dur * bpm / 240
        near = min((1, 2, 4, 8, 16), key=lambda n: abs(bars - n))
        if abs(bars - near) / near < .03:
            return "loop"
    n = max(1, y.size // 24)
    level = np.sqrt((y[: n * 24].reshape(-1, n) ** 2).mean(axis=1)) if y.size >= 24 else np.array([1.])
    full, _, _, rate = _attack_curves(y, sr)
    step = 1 / rate
    hits = np.flatnonzero(full > full.max(initial=0) * .4) * step if full.size else np.array([])
    separate = 1 + int((np.diff(hits) > .09).sum()) if hits.size else 0
    fades = level[-4:].mean() < level.max() * .25
    if dur < 5:
        return "one-shot" if separate <= 2 or (fades and dur < 1.5) else "loop"
    return "one-shot" if separate <= 1 and fades else "loop"


def structure(path, bpm):
    """Bars and kind of sound for a file whose BPM is settled. Never fails a download: it's an extra."""
    try:
        y, sr = decode_mono(path)
        kind = sound_kind(y, sr, bpm)
        grid = detect_grid(y[: sr * 600], sr, float(bpm)) if bpm and kind != "one-shot" else None
        return {k: v for k, v in (("kind", kind), ("grid", grid)) if v}
    except Exception as e:  # noqa: BLE001
        print("structure:", repr(e), file=sys.stderr)
        return {}


def cmd_grid(path, bpm):
    if not os.path.isfile(path):
        raise RuntimeError("File non trovato: è stato spostato o eliminato?")
    y, sr = decode_mono(path)
    emit("grid", grid=detect_grid(y[: sr * 600], sr, bpm))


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


def _splice_meta_list(values):
    """Trimmed, unique labels, keeping their original order."""
    out, seen = [], set()
    for value in values or []:
        if not isinstance(value, str):
            continue
        text = " ".join(value.split()).strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return out


def _splice_pack_and_tags(asset):
    """(pack, pack_url, provider, category, genres, tags) from a sample's page JSON."""
    if not isinstance(asset, dict):
        return None, None, None, None, [], []

    parents = asset.get("parents")
    items = parents.get("items") if isinstance(parents, dict) else None
    items = [p for p in (items or []) if isinstance(p, dict)]
    parent = next((p for p in items if p.get("__typename") == "PackAsset"), items[0] if items else {})

    pack = parent.get("name")
    pack = (" ".join(pack.split()).strip() or None) if isinstance(pack, str) else None

    provider_obj = parent.get("provider")
    provider = provider_obj.get("name") if isinstance(provider_obj, dict) else None
    provider = (" ".join(provider.split()).strip() or None) if isinstance(provider, str) else None

    pack_url = None
    slug = parent.get("permalink_slug")
    base = parent.get("permalink_base_url")
    if isinstance(base, str) and isinstance(slug, str) and base.strip() and slug.strip():
        url = base.strip().rstrip("/") + "/" + slug.strip().strip("/")
        if url.lower().startswith(("http://", "https://")):
            pack_url = url
    if not pack_url and isinstance(slug, str) and slug.strip() and isinstance(provider_obj, dict):
        provider_slug = provider_obj.get("permalink_slug")
        if isinstance(provider_slug, str) and provider_slug.strip():
            # Splice's own pack URLs: /sounds/packs/<provider>/<pack>
            pack_url = f"https://splice.com/sounds/packs/{provider_slug.strip().strip('/')}/{slug.strip().strip('/')}"

    raw_category = str(asset.get("asset_category_slug") or "").strip().lower()
    category = {
        "oneshot": "one-shot", "one_shot": "one-shot", "one-shot": "one-shot", "one shot": "one-shot",
        "loop": "loop", "loops": "loop",
    }.get(raw_category, raw_category or None)

    raw_tags = asset.get("tags")
    tag_labels, genre_labels = [], []
    for tag in raw_tags if isinstance(raw_tags, list) else []:
        if isinstance(tag, dict):
            label = tag.get("label") or tag.get("name")
            taxonomy = tag.get("taxonomy")
            taxonomy_name = str(taxonomy.get("name") or "").strip().lower() if isinstance(taxonomy, dict) else ""
        else:
            label, taxonomy_name = tag, ""
        if not isinstance(label, str):
            continue
        label = " ".join(label.split()).strip()
        if not label:
            continue
        tag_labels.append(label)
        if taxonomy_name == "genre":
            genre_labels.append(label)

    main_genre = parent.get("main_genre")
    genres = _splice_meta_list(([main_genre] if isinstance(main_genre, str) else []) + genre_labels)
    return pack, pack_url, provider, category, genres, _splice_meta_list(tag_labels)


def _splice_sample_meta(page_url):
    """Title, thumbnail, page BPM/key and pack/genre/tag metadata for a Splice sample page."""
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

    pack, pack_url, provider, category, genres, tags = _splice_pack_and_tags(asset)
    return {
        "title": title,
        "description": meta("og:description", "description") or "",
        "thumbnail": meta("og:image"),
        "uploader": provider or "Splice",
        "webpage_url": meta("og:url") or page_url,
        "bpm": bpm,
        "key": _splice_page_key(asset),
        "provider": provider,
        "pack": pack,
        "packUrl": pack_url,
        "category": category,
        "genres": genres,
        "tags": tags,
    }


def _splice_pack_demo(page):
    """(demo_url, title, description, thumbnail, pack_name) from a Splice pack page's HTML."""
    import html as _html

    def meta(prop):
        m = re.search(r'<meta[^>]+property="og:' + prop + r'"[^>]+content="([^"]*)"', page)
        return _html.unescape(m.group(1)) if m else None

    title = meta("title") or "Splice pack"
    title = re.sub(r"\s*\|\s*Splice(?: Sounds)?\s*$", "", title)
    pack = None
    m = re.match(r"(.+?):\s.*?\bby\s+(.+)$", title)  # pack: "Name: Hip Hop Sample Pack by Vendor"
    if m:
        pack = m.group(1).strip() or None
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
    return demo, title, meta("description") or "", thumb, pack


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
    demo, title, description, thumb, pack = _splice_pack_demo(page)
    if not demo:
        raise RuntimeError("Questo pack Splice non ha una demo pubblica da scaricare.")
    pack = pack or re.sub(r"[-_]+", " ", m.group(2)).strip().title() or None
    splice = {"packUrl": page_url}
    if pack:
        splice["pack"] = pack
    return demo, {"title": title, "description": description, "thumbnail": thumb,
                  "uploader": m.group(1).replace("-", " ").title(), "webpage_url": page_url,
                  "splice": splice}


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


_WORK_PREFIX = "beatgrab_"
_WORK_STALE_SECONDS = 3600


def _sweep_work_dirs(root=None, stale=_WORK_STALE_SECONDS):
    """Remove work folders left by a helper that was killed. One still in use has files being written."""
    root = root or tempfile.gettempdir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        path = os.path.join(root, name)
        if not name.startswith(_WORK_PREFIX) or os.path.islink(path) or not os.path.isdir(path):
            continue
        try:
            newest = max([os.path.getmtime(path)]
                         + [os.path.getmtime(os.path.join(d, f)) for d, _, files in os.walk(path) for f in files])
        except OSError:   # changing right now
            continue
        if time.time() - newest > stale:
            shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def work_dir():
    """A temporary folder that goes away on success and on failure. The plugin hears its
    path too: when it cancels, this process is killed and can't clean up after itself."""
    _sweep_work_dirs()
    tmp = tempfile.mkdtemp(prefix=_WORK_PREFIX)
    emit("workdir", path=tmp)
    try:
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def resumable_dir(key):
    """A work folder that outlives a closed FL Studio or a dropped connection: the same link finds
    its half-finished file there. It goes away once the download is done (or a week later)."""
    root = os.path.join(APP_DIR, "partial")
    path = os.path.join(root, _WORK_PREFIX + hashlib.sha1(key.encode()).hexdigest()[:16])
    os.makedirs(path, exist_ok=True)
    _sweep_work_dirs(root, 7 * 24 * 3600)
    os.makedirs(path, exist_ok=True)
    lock = open(os.path.join(path, "lock"), "w")
    try:
        if IS_WIN:
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:   # the same link is downloading in another host
        lock.close()
        with work_dir() as tmp:
            yield tmp
        return
    emit("workdir", path=path)
    try:
        yield path
    except BaseException:
        lock.close()
        raise
    lock.close()
    shutil.rmtree(path, ignore_errors=True)


# What the user can choose in the settings: extension and ffmpeg options.
FORMATS = {
    "wav": ("wav", ["-c:a", "pcm_s16le"]),
    "wav24": ("wav", ["-c:a", "pcm_s24le"]),
    "aiff": ("aiff", ["-c:a", "pcm_s24be"]),
    "flac": ("flac", ["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"]),
    "mp3": ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]),
}


def _convert_audio(src, tmp, fmt, ffmpeg):
    """Convert a local audio file to one of FORMATS with ffmpeg."""
    ext, codec = FORMATS[fmt]
    dest = os.path.join(tmp, "converted." + ext)
    if ext == "mp3" and src.lower().endswith(".mp3"):
        codec = ["-c:a", "copy"]   # encoding it again would only lose quality
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vn", "-map_metadata", "-1", *codec, dest]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **NO_WINDOW)
    if proc.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        detail = proc.stderr.decode(errors="ignore").strip()
        if detail:
            print("[ffmpeg]", detail, file=sys.stderr)
        raise RuntimeError("Download riuscito ma conversione fallita.")
    return dest


def cmd_download(url, out_dir, fmt):
    with resumable_dir(url + "|" + fmt) as tmp:
        try:
            _download(url, out_dir, fmt, None, tmp)
        except HelperError as e:
            # The session is only read when the site asks for it, and only for sites switched on.
            site, browser = _login_site(url), _login_browser(url)
            if not (browser and e.code == f"{site}_login"):
                raise
            _download(url, out_dir, fmt, browser, tmp)


def _login_site(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    for site, names in {"tiktok": ("tiktok.com",), "instagram": ("instagram.com",), "youtube": ("youtube.com", "youtu.be")}.items():
        if any(host == n or host.endswith("." + n) for n in names):
            return site
    return None


def _login_browser(url):
    """The browser to read the session from, when the user allowed it for this site."""
    s = app_settings()
    browser = s.get("tiktokBrowser") or ""
    sites = s.get("loginSites", ["tiktok"])
    return browser if browser in ("chrome", "firefox", "brave", "edge") and _login_site(url) in sites else None


SITE_NAMES = {"tiktok": "TikTok", "instagram": "Instagram", "youtube": "YouTube"}
_ASKS_LOGIN = re.compile(r"requiring login|log ?in (?:for access|required|page)|login.required|cookies|sign in to confirm|empty media response|"
                         r"rate-limit reached|account credentials", re.I)


def _download(url, out_dir, fmt, browser, tmp):
    import yt_dlp
    from yt_dlp.cookies import CookieLoadError

    player = _TIKTOK_PLAYER.match(url)
    if player:  # the embeddable player: same video, but yt-dlp only knows its normal address
        url = f"https://www.tiktok.com/@/video/{player.group(1)}"
    site = _login_site(url)

    blocked = _blocked(url)
    if blocked:
        raise RuntimeError(blocked)

    # Splice sample pages: extract the signed preview MP3 URL and download it
    # right away (the URL expires), then run the usual conversion/analysis.
    splice_preview = is_splice_url(url) and _splice_host(url) and not _SPLICE_PACK.match(url)
    overrides = None
    details = {}
    if not splice_preview:
        url, overrides = _resolve_splice(url)

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg non trovato. Esegui di nuovo l'installazione (install.sh / install.ps1).")
    os.makedirs(out_dir, exist_ok=True)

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
        splice = {k: meta[k] for k in ("pack", "packUrl", "category", "genres", "tags") if meta.get(k)}
        details = {"splice": splice} if splice else {}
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

        opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmp, "%(id)s.%(format_id)s.%(ext)s"),   # resuming needs the same format
            "noplaylist": True,
            "quiet": True,
            "no_warnings": False,
            "noprogress": True,
            "logger": _Log(),
            "progress_hooks": [hook],
            "ffmpeg_location": ffmpeg,
            "retries": 3,
        }
        if browser:
            opts["cookiesfrombrowser"] = (browser,)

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
                    info.update({k: v for k, v in overrides.items() if v and k != "splice"})
                    if overrides.get("splice"):
                        details = {"splice": overrides["splice"]}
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
                got = ydl.process_ie_result(info, download=True)
        except CookieLoadError:
            raise HelperError(f"Non riesco a leggere il login {SITE_NAMES[site]} dal browser scelto. Provane un altro nelle impostazioni.",
                              f"{site}_login")
        except yt_dlp.utils.DownloadError as e:
            msg = str(e).replace("ERROR: ", "")
            if site and _ASKS_LOGIN.search(msg):
                name = SITE_NAMES[site]
                raise HelperError(f"{name} chiede ancora il login: entra in {name} dal browser scelto, poi riprova." if browser
                                  else f"{name} mostra questo contenuto solo a chi ha fatto il login.", f"{site}_login")
            raise RuntimeError(_friendly_error(msg, fetch_url))

        raw = ((got or {}).get("requested_downloads") or [{}])[0].get("filepath")
        if not raw or not os.path.isfile(raw):
            raise RuntimeError("Download riuscito ma conversione fallita.")
        src = _convert_audio(raw, tmp, fmt, ffmpeg)

    analysis = analyze_file(src)

    dbf = db if db and db.get("found") else {}
    bpm = text.get("bpm") or dbf.get("bpm") or analysis["bpm"]
    key_obj = text.get("key") or dbf.get("key") or analysis["key"]
    details.update(structure(src, bpm))
    entry = dict(title=title, uploader=info.get("uploader") or info.get("channel"),
                 url=info.get("webpage_url") or url, thumbnail=info.get("thumbnail"),
                 description=description, format=fmt,
                 text=text, analysis=analysis, db=db,
                 bpm=bpm, key=key_obj, **details)
    write_file_data(src, entry, app_settings(), ffmpeg)
    entry["print"] = sound_print(src)
    entry["dupOf"] = find_twin(entry["print"], app_library())
    dest = unique_path(os.path.join(out_dir, file_name(entry, app_settings()) + os.path.splitext(src)[1]))
    shutil.move(src, dest)
    emit("result", file=dest, **entry)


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
    bpm = text.get("bpm") or dbf.get("bpm") or analysis["bpm"]
    emit("result", file=path, title=title, uploader=None, url=None, thumbnail=None, description="",
         format=os.path.splitext(path)[1].lstrip(".").lower(), local=True,
         text={k: v for k, v in text.items() if v is not None}, analysis=analysis, db=db,
         bpm=bpm, key=text.get("key") or dbf.get("key") or analysis["key"], **structure(path, bpm),
         print=(mark := sound_print(path)), dupOf=find_twin(mark, app_library(), path))


# ------------------------------------------- names, tags, twins, moved files ----
def _app_json(name, empty):
    try:
        with open(os.path.join(APP_DIR, name), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(empty)) else empty
    except (OSError, ValueError):
        return empty


def app_settings():
    return _app_json("settings.json", {})


def app_library():
    return [e for e in _app_json("history.json", []) if isinstance(e, dict)]


def file_name(entry, settings):
    """The name of a new file, without extension, from the parts chosen in the settings."""
    parts = settings.get("nameParts") or ["title", "bpm", "key"]
    key = entry.get("key") or {}
    title = clean_title(entry.get("title") or "beat", entry.get("uploader") if "producer" in parts else None)
    who = clean_title(entry["uploader"]) if "producer" in parts and entry.get("uploader") else ""
    values = [f"{float(entry['bpm']):g} BPM" if "bpm" in parts and entry.get("bpm") else "",
              key.get("key") or "" if "key" in parts else "", key.get("camelot") or "" if "camelot" in parts else ""]
    return " - ".join(p for p in (title, who, " ".join(v for v in values if v)) if p)


LICENSE_LINE = re.compile(r"non[\s-]?profit|non[\s-]?commercial|for profit|free for|purchase|lease|licen[sc]e|licenza|buy|acquist|credit|uso commerciale", re.I)


def write_file_data(path, entry, settings, ffmpeg=None):
    """Title, producer, BPM, key, link, licence and cover inside the file, plus tempo and loop points
    for WAV loops. A file that can't take them is still a good file: errors only go to the log."""
    try:
        if settings.get("writeTags", True):
            _write_tags(path, entry, ffmpeg)
        if settings.get("writeLoops", True) and path.lower().endswith(".wav") and entry.get("kind") == "loop" and entry.get("bpm"):
            write_loop_chunks(path, float(entry["bpm"]))
    except Exception as e:  # noqa: BLE001
        print("tags:", repr(e), file=sys.stderr)


def _cover(url, ffmpeg):
    if not ffmpeg or not re.match(r"https?://", url or ""):
        return None
    try:
        with _http(url) as r:
            data = r.read(8 << 20)
        out = subprocess.run([ffmpeg, "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-vf", "scale='min(600,iw)':-2",
                              "-f", "mjpeg", "-q:v", "3", "pipe:1"], input=data, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, check=False, timeout=30, **NO_WINDOW).stdout
        return out if out[:2] == b"\xff\xd8" else None
    except Exception as e:  # noqa: BLE001
        print("cover:", repr(e), file=sys.stderr)
        return None


def _write_tags(path, entry, ffmpeg):
    import mutagen
    from mutagen import id3
    from mutagen.flac import FLAC, Picture

    audio = mutagen.File(path)
    if audio is None:
        return
    if audio.tags is None:
        audio.add_tags()
    key = entry.get("key") or {}
    bpm = f"{float(entry['bpm']):g}" if entry.get("bpm") else ""
    licence = "\n".join([ln.strip() for ln in (entry.get("description") or "").splitlines() if LICENSE_LINE.search(ln)][:3])
    title, who, url = clean_title(entry.get("title") or ""), entry.get("uploader") or "", entry.get("url") or ""
    cover = _cover(entry.get("thumbnail"), ffmpeg) if ffmpeg else None
    if isinstance(audio, FLAC):
        for name, value in {"TITLE": title, "ARTIST": who, "BPM": bpm, "INITIALKEY": key.get("key") or "", "WEBSITE": url, "LICENSE": licence}.items():
            if value:
                audio[name] = value
            elif name in audio:
                del audio[name]
        if cover:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, "image/jpeg", cover
            audio.clear_pictures()
            audio.add_picture(pic)
    elif isinstance(audio.tags, id3.ID3):
        t = audio.tags
        for frame, value in ((id3.TIT2, title), (id3.TPE1, who), (id3.TBPM, bpm.split(".")[0]), (id3.TKEY, (key.get("key") or "")[:3])):
            t.delall(frame.__name__)
            if value:
                t.add(frame(encoding=1, text=value))
        t.delall("WOAS")
        t.delall("TXXX:LICENSE")
        if url:
            t.add(id3.WOAS(url=url))
        if licence:
            t.add(id3.TXXX(encoding=1, desc="LICENSE", text=licence))
        if cover:
            t.delall("APIC")
            t.add(id3.APIC(encoding=0, mime="image/jpeg", type=3, desc="Cover", data=cover))
    else:
        return   # another kind of tag: a file of the user's, left alone
    audio.save()


def write_loop_chunks(path, bpm):
    """ACID tempo and one loop over the whole file, the way samplers expect them."""
    import struct
    with open(path, "r+b") as f:
        if f.read(4) != b"RIFF":
            return
        f.seek(8)
        if f.read(4) != b"WAVE":
            return
        found, rate, block, frames, at = {}, 0, 0, 0, 12
        end = os.path.getsize(path)
        while at + 8 <= end:
            f.seek(at)
            name, size = struct.unpack("<4sI", f.read(8))
            found[name] = (at, size)
            if name == b"fmt ":
                _, _, rate, _, block = struct.unpack("<HHIIH", f.read(14))
            if name == b"data" and block:
                frames = size // block
            at += 8 + size + (size & 1)
        if not rate or not frames:
            return
        beats = max(1, round(frames / rate * bpm / 60))
        chunks = {b"acid": struct.pack("<IHHfIHHf", 4, 60, 0x8000, 0.0, beats, 4, 4, bpm),
                  b"smpl": struct.pack("<9I6I", 0, 0, round(1e9 / rate), 60, 0, 0, 0, 1, 0, 0, 0, 0, frames - 1, 0, 0)}
        for name, body in chunks.items():
            if name in found and found[name][1] == len(body):
                f.seek(found[name][0] + 8)
                f.write(body)
            elif name not in found:
                f.seek(0, 2)
                if f.tell() & 1:
                    f.write(b"\0")
                f.write(struct.pack("<4sI", name, len(body)) + body)
        f.seek(0, 2)
        size = f.tell() - 8
        f.seek(4)
        f.write(struct.pack("<I", size))


def cmd_retag(entry_id):
    """After a correction: the file's name and tags follow. The plugin skips files already used in a project."""
    entry = next((e for e in app_library() if e.get("id") == entry_id), None)
    if not entry or not os.path.isfile(entry.get("file") or ""):
        raise RuntimeError("File non trovato: è stato spostato o eliminato?")
    settings, path = app_settings(), entry["file"]
    write_file_data(path, entry, settings)   # the cover is already there
    if settings.get("renameFiles", True):
        folder, ext = os.path.dirname(path), os.path.splitext(path)[1]
        want = os.path.join(folder, file_name(entry, settings) + ext)
        if os.path.normcase(want) != os.path.normcase(path):
            want = unique_path(want)
            os.rename(path, want)
            path = want
    emit("retagged", id=entry_id, file=path)


_PRINT_SR, _PRINT_FPS, _PRINT_SECONDS = 11025, 8, 90


def sound_print(path):
    """A short description of how the first 90 seconds sound: 16 bits, 8 times a second. It survives
    another format, another volume and a different start, so the same beat is found under another name."""
    import numpy as np
    try:
        ffmpeg = find_ffmpeg()
        proc = subprocess.run([ffmpeg, "-v", "error", "-t", str(_PRINT_SECONDS), "-i", path, "-vn", "-ac", "1", "-ar", str(_PRINT_SR), "-f", "f32le", "-"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **NO_WINDOW)
        y = np.frombuffer(proc.stdout, np.float32)
        size, hop = 8192, _PRINT_SR / _PRINT_FPS
        count = int((y.size - size) / hop)
        if count < 2 * _PRINT_FPS:
            return None
        freqs = np.fft.rfftfreq(size, 1 / _PRINT_SR)
        edges = np.searchsorted(freqs, np.geomspace(120, 4000, 18))
        window = np.hanning(size)
        bands = np.empty((count, 17))
        for i in range(count):
            at = int(i * hop)
            power = np.abs(np.fft.rfft(y[at: at + size] * window)) ** 2
            bands[i] = np.add.reduceat(power, edges[:-1])[:17]
        loud = np.log(bands + bands.mean() * 1e-4 + 1e-12)
        d = np.diff(loud, axis=1)
        bits = (d[1:] - d[:-1]) > 0
        return np.packbits(bits, axis=1).tobytes().hex()
    except Exception as e:  # noqa: BLE001  (a missing print only means twins aren't noticed)
        print("print:", repr(e), file=sys.stderr)
        return None


def _print_bits(mark):
    import numpy as np
    return np.unpackbits(np.frombuffer(bytes.fromhex(mark), np.uint8)).reshape(-1, 16).astype(np.int8)


def print_distance(a, b, slack=12):
    """Share of different bits at the best alignment, within some seconds. The same sound: under 0.2; two beats: about 0.5."""
    best = 1.0
    for shift in range(-slack * _PRINT_FPS, slack * _PRINT_FPS + 1):
        x, y = (a[shift:], b) if shift >= 0 else (a, b[-shift:])
        n = min(len(x), len(y))
        if n >= max(2 * _PRINT_FPS - 1, .6 * min(len(a), len(b))):
            best = min(best, float((x[:n] != y[:n]).mean()))
    return best


SAME_SOUND = .27


def find_twin(mark, library, path=None):
    """The library's beat with the same sound, if there is one."""
    if not mark:
        return None
    mine = _print_bits(mark)
    best = (SAME_SOUND, None)
    for e in library:
        if e.get("print") and e.get("file") != path and os.path.isfile(e.get("file") or ""):
            other = _print_bits(e["print"])
            if not .5 < len(other) / len(mine) < 2:
                continue
            best = min(best, (print_distance(mine, other), e["id"]), key=lambda v: v[0])
    return best[1]


def cmd_prints():
    """Beats added by an older version have no print yet."""
    for e in app_library():
        if "print" not in e and os.path.isfile(e.get("file") or ""):
            emit("print", id=e["id"], value=sound_print(e["file"]))


AUDIO_EXT = (".wav", ".mp3", ".aif", ".aiff", ".flac", ".m4a", ".ogg")


def cmd_relink(folder):
    """Finds the library's missing files in another folder: by name, then by sound."""
    library = app_library()
    lost = [e for e in library if not os.path.isfile(e.get("file") or "")]
    kept = {e.get("file") for e in library if e not in lost}
    files = [os.path.join(d, f) for d, _, names in os.walk(folder) for f in names
             if f.lower().endswith(AUDIO_EXT) and not f.startswith(".")]
    own = {"Adattati", "Tagli", "Stem"}   # BeatGrab's own copies
    files = [f for f in files if not own & set(os.path.relpath(f, folder).split(os.sep)[:-1])]
    by_name = {}
    for f in files:
        by_name.setdefault(os.path.basename(f).lower(), []).append(f)
    found, rest = 0, []
    for e in lost:
        # the library may come from another system: both kinds of slash
        same = by_name.get(re.split(r"[\\/]", e.get("file") or "")[-1].lower(), [])
        if len(same) == 1:
            found += 1
            emit("relinked", id=e["id"], file=same[0])
            files.remove(same[0]) if same[0] in files else None
        elif e.get("print"):
            rest.append(e)
    fresh = [f for f in files if f not in kept] if rest else []
    for i, f in enumerate(fresh):
        emit("progress", pct=int(100 * i / len(fresh)))
        mark = sound_print(f)
        if not mark or not rest:
            continue
        bits = _print_bits(mark)
        d, e = min(((print_distance(bits, _print_bits(x["print"])), x) for x in rest), key=lambda v: v[0])
        if d < SAME_SOUND:
            rest.remove(e)
            found += 1
            emit("relinked", id=e["id"], file=f)
    emit("relink_done", found=found, missing=len(lost) - found)


# --------------------------------------------------------------- stems ----
# Demucs needs PyTorch: hundreds of MB. It lives in its own environment, installed only on request
# and removed by deleting the folder, so it can never break the download engine.
STEMS_DIR = os.path.join(APP_DIR, "stems-venv")
STEMS = {"vocals": "Voce", "drums": "Batteria", "bass": "Basso", "other": "Melodia"}


def _stems_python():
    return os.path.join(STEMS_DIR, *(("Scripts", "python.exe") if IS_WIN else ("bin", "python")))


def cmd_stems_install():
    ready = os.path.join(STEMS_DIR, "ready")
    with contextlib.suppress(OSError):
        os.remove(ready)
    if shutil.disk_usage(APP_DIR).free < 3 << 30:
        raise RuntimeError("Per gli stem servono 3 GB liberi sul disco: fai spazio e riprova.")
    stage("stems", "Preparo il motore per gli stem…")
    run = lambda *cmd: subprocess.run(cmd, stdout=sys.stderr, stderr=sys.stderr, check=False, **NO_WINDOW).returncode  # noqa: E731
    if run(sys.executable, "-m", "venv", "--clear", STEMS_DIR):
        raise RuntimeError("Non sono riuscito a preparare il motore per gli stem: riprova.")
    stage("stems", "Scarico il motore per gli stem…")
    if run(_stems_python(), "-m", "pip", "install", "-q", "demucs", "soundfile", "numpy"):
        raise RuntimeError("Non sono riuscito a scaricare il motore per gli stem: controlla la connessione e riprova.")
    stage("stems", "Scarico il modello…")
    if run(_stems_python(), "-I", os.path.abspath(__file__), "stems-model"):
        raise RuntimeError("Non sono riuscito a scaricare il modello per gli stem: controlla la connessione e riprova.")
    open(ready, "w").close()
    emit("stems_ready")


def _stems_model():
    """Runs inside the stems environment."""
    os.environ["HF_HOME"] = os.environ["TORCH_HOME"] = os.path.join(os.path.dirname(os.path.dirname(sys.executable)), "models")
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if os.path.exists(os.path.join(os.path.dirname(os.path.dirname(sys.executable)), "ready")):
        os.environ["HF_HUB_OFFLINE"] = "1"   # everything is on disk
    from demucs.pretrained import get_model
    return get_model("htdemucs")


def cmd_stems(path, out_dir, ffmpeg):
    """Voice, drums, bass and the rest as four files, sample for sample as long as the original.
    Runs inside the stems environment."""
    import numpy as np
    import soundfile as sf
    import torch
    from demucs.apply import apply_model

    stage("stems", "Preparo la separazione…")
    model = _stems_model()
    rate = model.samplerate
    ffmpeg = ffmpeg or find_ffmpeg()
    proc = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-vn", "-ac", "2", "-ar", str(rate), "-f", "f32le", "-"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **NO_WINDOW)
    if proc.returncode:
        raise RuntimeError("Impossibile decodificare l'audio: " + proc.stderr.decode(errors="ignore")[-300:])
    mix = torch.from_numpy(np.frombuffer(proc.stdout, np.float32).reshape(-1, 2).T.copy())
    mean, std = mix.mean(), mix.std() + 1e-8
    device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
    last = [-1]
    total = max(1, mix.shape[1])

    def heard(d):
        if d.get("state") == "end":
            pct = min(99, int(100 * (d.get("segment_offset", 0) + 1) / total))
            if pct > last[0]:
                last[0] = pct
                emit("progress", pct=pct)

    stage("stems", "Separo voce, batteria, basso e melodia…")

    def separate(where):
        last[0] = -1
        with torch.no_grad():
            return apply_model(model, ((mix - mean) / std)[None], device=where, shifts=0, split=True, overlap=.25, callback=heard)[0]
    try:
        out = separate(device)
    except (RuntimeError, NotImplementedError) as e:   # not every graphics card can do it
        if device == "cpu":
            raise
        print("stems on", device, repr(e), file=sys.stderr)
        out = separate("cpu")
    out = (out * std + mean).cpu().numpy()

    base = os.path.splitext(os.path.basename(path))[0]
    folder = unique_path(os.path.join(out_dir, base))
    os.makedirs(folder)
    files, peaks = {}, {}
    for name, audio in zip(model.sources, out):
        files[name] = os.path.join(folder, f"{base} - {STEMS[name]}.wav")
        sf.write(files[name], np.clip(audio.T, -1, 1), rate, subtype="PCM_24")
        level = np.abs(audio).max(axis=0)
        peaks[name] = [round(float(p.max()), 3) if p.size else 0 for p in np.array_split(level, 240)]
    emit("stems", files=files, peaks=peaks)


# ------------------------------------------------------------ playlists ----
def cmd_expand(url):
    """The tracks of a playlist, to choose from. Nothing is downloaded."""
    import yt_dlp

    blocked = _blocked(url)
    if blocked:
        raise RuntimeError(blocked)
    opts = {"extract_flat": "in_playlist", "quiet": True, "logger": _Log(), "playlistend": 200, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise RuntimeError(_friendly_error(str(e).replace("ERROR: ", ""), url))
    tracks = []
    for e in info.get("entries") or []:
        link = e and (e.get("webpage_url") or e.get("url"))
        if not link or not re.match(r"https?://", link) or e.get("title") in ("[Private video]", "[Deleted video]"):
            continue
        name = e.get("title") or re.sub(r"[-_]+", " ", link.rstrip("/").split("/")[-1])   # SoundCloud leaves titles out
        tracks.append({"url": link, "title": name, "uploader": e.get("uploader") or e.get("channel"),
                       "duration": e.get("duration")})
    if not tracks:
        raise RuntimeError("In questa playlist non ho trovato brani da scaricare.")
    emit("playlist", title=info.get("title") or "Playlist", tracks=tracks)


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
    with work_dir() as tmp:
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
    proc = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U",
                           # Intel Macs: never compile these, take the last ready-made build.
                           "--only-binary", "numba,llvmlite", *PACKAGES],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, **NO_WINDOW)
    if proc.returncode != 0:
        raise RuntimeError("Aggiornamento fallito: " + proc.stdout.decode(errors="ignore")[-300:])
    out = subprocess.run([sys.executable, "-c", "import yt_dlp;print(yt_dlp.version.__version__)"],
                         stdout=subprocess.PIPE, check=False, **NO_WINDOW).stdout.decode().strip()
    emit("updated", ytdlp=out)


# ------------------------------------------------------- plugin updates ----
REPO = "luigicarmone/beatgrab"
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
    d.add_argument("--format", default="wav", choices=list(FORMATS))
    a = sub.add_parser("analyze")
    a.add_argument("--file", required=True)
    g = sub.add_parser("grid")
    g.add_argument("--file", required=True)
    g.add_argument("--bpm", type=float, required=True)
    x = sub.add_parser("expand")
    x.add_argument("--url", required=True)
    m = sub.add_parser("match")
    m.add_argument("--file", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--from-bpm", type=float, required=True)
    m.add_argument("--to-bpm", type=float, required=True)
    m.add_argument("--semitones", type=int, default=0)
    m.add_argument("--key", default="")
    r = sub.add_parser("retag")
    r.add_argument("--id", required=True)
    sub.add_parser("prints")
    rl = sub.add_parser("relink")
    rl.add_argument("--folder", required=True)
    sub.add_parser("stems-install")
    sub.add_parser("stems-model")
    st = sub.add_parser("stems")
    st.add_argument("--file", required=True)
    st.add_argument("--out", required=True)
    st.add_argument("--ffmpeg", default="")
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
            cmd_download(args.url, args.out, args.format)
        elif args.cmd == "analyze":
            cmd_analyze(args.file)
        elif args.cmd == "grid":
            cmd_grid(args.file, args.bpm)
        elif args.cmd == "expand":
            cmd_expand(args.url)
        elif args.cmd == "match":
            cmd_match(args.file, args.out, args.from_bpm, args.to_bpm, args.semitones, args.key)
        elif args.cmd == "retag":
            cmd_retag(args.id)
        elif args.cmd == "prints":
            cmd_prints()
        elif args.cmd == "relink":
            cmd_relink(args.folder)
        elif args.cmd == "stems-install":
            cmd_stems_install()
        elif args.cmd == "stems-model":
            _stems_model()
        elif args.cmd == "stems":
            cmd_stems(args.file, args.out, args.ffmpeg)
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
