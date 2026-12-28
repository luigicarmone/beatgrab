"""Checks notices/ as the plugin will receive them:  python3 tools/test_notices.py

Run it before pushing a change to notices/: every open copy of BeatGrab reads them from the main branch.
"""
import functools
import http.server
import importlib.util
import json
import pathlib
import tempfile
import threading

root = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("beatgrab_helper", root / "helper" / "beatgrab_helper.py")
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def fetch(folder):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(folder)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bg.NOTICES = f"http://127.0.0.1:{server.server_port}/"
    bg._fetch_notices(force=True)
    server.shutdown()
    server.server_close()
    out = pathlib.Path(bg.APP_DIR, "notices.json")
    return json.loads(out.read_text(encoding="utf-8"))["notices"] if out.exists() else None


with tempfile.TemporaryDirectory() as app, tempfile.TemporaryDirectory() as fake:
    bg.APP_DIR = app
    written = json.loads((root / "notices" / "notices.json").read_text(encoding="utf-8"))["notices"]
    real = fetch(root / "notices")
    assert [n["id"] for n in real] == [n["id"] for n in written], "a notice was refused: see the message above"
    for n, w in zip(real, written):
        assert bool(n["strip"]) == bool(w.get("strip"))
        for lang in ("it", "en"):
            assert lang not in n or (n[lang]["title"] and n[lang]["open"] and n[lang]["go"] and n[lang]["image"].startswith("data:image/"))
    # A link elsewhere is refused without hiding the others; a broken file or no connection leaves what was there.
    good = {"id": "ok", "en": {"title": "t", "url": "https://luigicarmone.com/x"}}
    bad = {"id": "bad", "en": {"title": "t", "url": "https://luigicarmone.com.example.org/"}}
    pathlib.Path(fake, "notices.json").write_text(json.dumps({"notices": [bad, good]}), encoding="utf-8")
    assert [n["id"] for n in fetch(fake)] == ["ok"]
    pathlib.Path(fake, "notices.json").write_text("{broken", encoding="utf-8")
    assert [n["id"] for n in fetch(fake)] == ["ok"]
    bg.NOTICES = "http://127.0.0.1:9/"
    bg._fetch_notices(force=True)
    assert json.loads(pathlib.Path(app, "notices.json").read_text(encoding="utf-8"))["notices"][0]["id"] == "ok"
bg._EVENTS.write("notices: ok\n")
