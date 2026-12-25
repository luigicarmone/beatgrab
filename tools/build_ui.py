"""Inline the fonts into ui/index.html (the file compiled into the plugin)."""
import base64
import pathlib

root = pathlib.Path(__file__).resolve().parent.parent
src = (root / "ui/src/index.html").read_text(encoding="utf-8")
for marker, font in (("/*FONT_SANS*/", "InstrumentSans.woff2"), ("/*FONT_MARKER*/", "Marker.woff2")):
    assert marker in src, marker
    src = src.replace(marker, base64.b64encode((root / "ui/fonts" / font).read_bytes()).decode())
(root / "ui/index.html").write_text(src, encoding="utf-8")
print("ui/index.html built")
