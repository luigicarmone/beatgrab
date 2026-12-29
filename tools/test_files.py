"""Formats, tags, names, twins, moved files, resumed work folders. Run with the engine's Python. Offline."""
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile

import numpy as np
import soundfile as sf

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "helper"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import beatgrab_helper as h  # noqa: E402
from test_grid import SR, beat  # noqa: E402

bad = 0


def ok(cond, name):
    global bad
    bad += not cond
    print("ok  " if cond else "FAIL", name)


def chunks(path):
    data, at, out = open(path, "rb").read(), 12, {}
    ok(struct.unpack("<I", data[4:8])[0] == len(data) - 8, "RIFF size " + os.path.basename(path))
    while at + 8 <= len(data):
        name, size = struct.unpack("<4sI", data[at: at + 8])
        out[name] = data[at + 8: at + 8 + size]
        at += 8 + size + (size & 1)
    return out


def main():
    import mutagen
    events = []
    h.emit = lambda event, /, **d: events.append({"type": event, **d})
    tmp = tempfile.mkdtemp()
    h.APP_DIR = tmp
    ffmpeg = h.find_ffmpeg()
    y = beat(120, .5, (0, 2.5), (1, 3), bars=16)
    src = os.path.join(tmp, "src.wav")
    sf.write(src, y / abs(y).max() * .8, SR)
    entry = {"id": "a", "title": '[FREE] Gunna Type Beat "HARDER" | 150 BPM', "uploader": "kever", "bpm": 120, "kind": "loop",
             "key": h.key_info(6, True), "url": "https://youtu.be/x", "description": "hi\nFree for non-profit only\nbye"}
    for fmt, (ext, _) in h.FORMATS.items():
        out = h._convert_audio(src, tmp, fmt, ffmpeg)
        dest = os.path.join(tmp, f"{fmt}.{ext}")
        shutil.move(out, dest)
        before = sf.info(dest).frames
        h.write_file_data(dest, entry, {})
        h.write_file_data(dest, entry, {})   # a second correction must not pile up
        info, tags = sf.info(dest), mutagen.File(dest).tags
        ok(info.frames == before and info.samplerate == SR, f"{fmt}: audio untouched, {info.subtype}")
        text = str(dict(tags))
        ok(all(v in text for v in ("HARDER", "kever", "120", "F#m", "non-profit", "youtu.be")), f"{fmt}: tags")
        if ext == "wav":
            c = chunks(dest)
            ok(len(c[b"acid"]) == 24 and abs(struct.unpack("<f", c[b"acid"][20:])[0] - 120) < 1e-3 and len(c[b"smpl"]) == 60, f"{fmt}: tempo and loop")
    sub = {f: sf.info(os.path.join(tmp, f)).subtype for f in ("wav.wav", "wav24.wav", "flac.flac", "aiff.aiff")}
    ok(list(sub.values()) == ["PCM_16", "PCM_24", "PCM_24", "PCM_24"], f"bit depths {sub}")

    ok(h.file_name(entry, {}) == "HARDER (Gunna Type Beat) - 120 BPM F#m", "name: " + h.file_name(entry, {}))
    full = h.file_name(entry, {"nameParts": ["title", "producer", "bpm", "key", "camelot"]})
    ok(full == "HARDER (Gunna Type Beat) - kever - 120 BPM F#m 11A", "full name: " + full)
    ok(h.file_name({"title": "x/y", "bpm": None}, {}) == "x y", "name without values")

    # twins: another format, quieter, later start; and different beats at the same tempo
    twin = os.path.join(tmp, "twin.mp3")
    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", src, "-af", "adelay=2300:all=1,volume=0.4", "-b:a", "96k", twin], check=True)
    other = os.path.join(tmp, "other.wav")
    z = beat(120, .5, (0, 1.5), (2,), bars=16)
    sf.write(other, z / abs(z).max() * .8, SR)
    a, b, c = h.sound_print(src), h.sound_print(twin), h.sound_print(other)
    d1, d2 = h.print_distance(h._print_bits(a), h._print_bits(b)), h.print_distance(h._print_bits(a), h._print_bits(c))
    ok(d1 < .2 < .3 < d2, f"same beat {d1:.2f}, same chords and tempo but other drums {d2:.2f}")
    ok(h.find_twin(b, [{"id": "a", "file": src, "print": a}]) == "a" and h.find_twin(c, [{"id": "a", "file": src, "print": a}]) is None, "twin found")

    # correction: the file follows
    f = os.path.join(tmp, "HARDER (Gunna Type Beat) - 150 BPM F#m.wav")
    shutil.copy(src, f)
    json.dump([{**entry, "file": f}], open(os.path.join(tmp, "history.json"), "w"))
    h.cmd_retag("a")
    ok(events[-1]["type"] == "retagged" and events[-1]["file"].endswith("- 120 BPM F#m.wav") and os.path.isfile(events[-1]["file"]) and not os.path.exists(f), "renamed after a correction")

    # moved: one by name, one renamed (by sound), one gone
    new = os.path.join(tmp, "new")
    os.makedirs(os.path.join(new, "Tagli"))
    shutil.copy(src, os.path.join(new, "beat one.wav"))
    shutil.copy(other, os.path.join(new, "renamed.wav"))
    shutil.copy(other, os.path.join(new, "Tagli", "cut.wav"))
    json.dump([{"id": "1", "file": "C:\\Beats\\beat one.wav", "print": a}, {"id": "2", "file": "/gone/two.wav", "print": c},
               {"id": "3", "file": "/gone/three.wav"}], open(os.path.join(tmp, "history.json"), "w"))
    events.clear()
    h.cmd_relink(new)
    got = {e["id"]: os.path.basename(e["file"]) for e in events if e["type"] == "relinked"}
    ok(got == {"1": "beat one.wav", "2": "renamed.wav"} and events[-1] == {"type": "relink_done", "found": 2, "missing": 1}, f"relinked {got}")

    # a broken download finds its work folder again; a finished one leaves nothing
    try:
        with h.resumable_dir("https://x") as d:
            open(os.path.join(d, "a.part"), "w").write("half")
            with h.resumable_dir("https://x") as d2:
                ok(d2 != d, "same link in two hosts: separate folders")
            raise RuntimeError
    except RuntimeError:
        pass
    with h.resumable_dir("https://x") as d:
        ok(os.path.exists(os.path.join(d, "a.part")), "half-finished file is there")
    ok(not os.path.exists(d), "work folder gone when done")

    # logins: only for sites switched on
    w = lambda **s: json.dump(s, open(os.path.join(tmp, "settings.json"), "w"))  # noqa: E731
    w(tiktokBrowser="firefox")
    ok(h._login_browser("https://vm.tiktok.com/x") == "firefox" and not h._login_browser("https://youtube.com/x"), "old setting: TikTok only")
    w(tiktokBrowser="firefox", loginSites=["youtube"])
    ok(h._login_browser("https://youtu.be/x") == "firefox" and not h._login_browser("https://tiktok.com/x") and not h._login_browser("https://notyoutube.com/x"), "per site")
    shutil.rmtree(tmp)
    print("files:", "ok" if not bad else f"{bad} wrong")
    return bad


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
