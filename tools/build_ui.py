"""Inline the segment-display fonts into ui/index.html (the file compiled into the plugin)."""
import base64
import pathlib

root = pathlib.Path(__file__).resolve().parent.parent
src = (root / "ui/src/index.html").read_text(encoding="utf-8")
for marker, font in (("/*FONT_DSEG7*/", "DSEG7Classic-Bold.woff2"), ("/*FONT_DSEG14*/", "DSEG14Classic-Bold.woff2")):
    src = src.replace(marker, base64.b64encode((root / "ui/fonts" / font).read_bytes()).decode())
(root / "ui/index.html").write_text(src, encoding="utf-8")
print("ui/index.html built")
