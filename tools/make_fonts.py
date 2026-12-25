"""Rebuild the fonts in ui/fonts (needs: pip install fonttools brotli).

  python tools/make_fonts.py InstrumentSans[wdth,wght].ttf CoveredByYourGrace.ttf

Instrument Sans is the interface; Covered By Your Grace is the marker on the discs.
Both come from github.com/google/fonts (SIL Open Font License).
"""
import pathlib
import sys

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

out = pathlib.Path(__file__).resolve().parent.parent / "ui" / "fonts"


def cut(font):
    s = subset.Subsetter(subset.Options(hinting=False, name_IDs=[0, 1, 2, 4, 6, 13, 14], notdef_outline=True))
    s.populate(unicodes=[*range(0x20, 0x180), 0x2013, 0x2014, 0x2018, 0x2019, 0x201C, 0x201D, 0x2026])
    s.subset(font)
    return font


def web(font, name):
    font.flavor = "woff2"
    font.save(out / name)


web(cut(instancer.instantiateVariableFont(TTFont(sys.argv[1]), {"wdth": 100, "wght": (400, 700)})), "InstrumentSans.woff2")
web(cut(TTFont(sys.argv[2])), "Marker.woff2")
# the drag bar is drawn natively and needs one fixed weight, with a name of its own
bar = cut(instancer.instantiateVariableFont(TTFont(sys.argv[1]), {"wdth": 100, "wght": 600}))
for rec in bar["name"].names:
    if rec.nameID in (1, 4, 6):
        rec.string = "BeatGrabSans-SemiBold" if rec.nameID == 6 else "BeatGrab Sans SemiBold"
bar.save(out / "InstrumentSans-SemiBold.ttf")
