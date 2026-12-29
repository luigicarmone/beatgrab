"""Bars, loops and one-shots on synthetic beats. Run with the engine's Python (needs numpy, scipy, librosa)."""
import pathlib
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "helper"))
import beatgrab_helper as h  # noqa: E402

SR = 22050


def beat(bpm, lead, kicks, snares, bars=24, chords=True, quiet_intro=0):
    rng = np.random.default_rng(1)
    b = 60 / bpm
    y = np.zeros(int(SR * (lead + b * 4 * bars + 1)), np.float32)

    def put(at, s):
        i = int(round(at * SR))
        s = s[: max(0, y.size - i)]
        y[i: i + s.size] += s

    t = np.arange(int(.25 * SR)) / SR
    kick = np.sin(2 * np.pi * (45 * t + 7 * (1 - np.exp(-t * 30)))) * np.exp(-t * 14)
    n = np.arange(int(.12 * SR))
    snare = rng.normal(size=n.size) * np.exp(-n / 600) * .5
    hat = (rng.normal(size=n.size) * np.exp(-n / 200) * .25)[: int(.03 * SR)]
    for bar in range(bars):
        at = lead + bar * 4 * b
        if bar >= quiet_intro:
            for k in kicks:
                put(at + k * b, kick)
            for s in snares:
                put(at + s * b, snare)
            for e in range(8):
                put(at + e * b / 2, hat)
        if chords:
            m = np.arange(int(4 * b * SR)) / SR
            f = (220, 174.6, 261.6, 196)[bar % 4]
            put(at, sum(np.sin(2 * np.pi * f * r * m) for r in (1, 1.2, 1.5)) * .08 * np.exp(-m * .5))
    return y


def main():
    bad = 0
    patterns = {"boom bap": ((0, 2.5), (1, 3)), "trap": ((0, 1.5, 2.75), (2,)), "four": ((0, 1, 2, 3), (1, 3))}
    for name, (kicks, snares) in patterns.items():
        for bpm in (87, 120, 140, 150, 163.5):
            for lead in (0, .37, 1.21, 2.9):
                for intro in (0, 4):
                    g = h.detect_grid(beat(bpm, lead, kicks, snares, quiet_intro=intro), SR, bpm)
                    if abs(g["first"] - lead) > .004 or not g["empty"]:
                        bad += 1
                        print("MISS", name, bpm, lead, "intro", intro, g)
    y = beat(120, .5, (0,), (2,), chords=False)
    if abs(h.detect_grid(y, SR, 120)["first"] - .5) > .004:
        bad += 1
        print("MISS drums only", h.detect_grid(y, SR, 120))

    t = np.arange(int(1.2 * SR)) / SR
    boom = (np.sin(2 * np.pi * 50 * t) * np.exp(-t * 4)).astype(np.float32)
    loop = beat(90, 0, (0, 2.5), (1, 3), bars=4)[: int(SR * 16 * 60 / 90)]
    for want, got in (("one-shot", h.sound_kind(boom, SR)), ("loop", h.sound_kind(loop, SR, 90)), ("loop", h.sound_kind(loop, SR)),
                      (None, h.sound_kind(beat(120, 0, (0,), (2,)), SR, 120))):
        if want != got:
            bad += 1
            print("MISS kind", want, got)
    print("grid:", "ok" if not bad else f"{bad} wrong")
    return bad


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
