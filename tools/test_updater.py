"""Smoke test for the self-update file swap, run after the installer (see release.yml).

  python tools/test_updater.py PACKAGE_DIR    (the unzipped BeatGrab folder)

Loads the installed plugin binary, as a DAW would, then replaces it while it's in use.
"""
import ctypes
import importlib.util
import os
import pathlib
import sys

pkg = os.path.abspath(sys.argv[1])
helper = pathlib.Path(__file__).resolve().parent.parent / "helper" / "beatgrab_helper.py"
spec = importlib.util.spec_from_file_location("beatgrab_helper", helper)
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)

if bg.IS_WIN:
    folder = os.path.join(os.environ["CommonProgramFiles"], "VST3")
    inner, swap = os.path.join("Contents", "x86_64-win", "BeatGrab.vst3"), bg._swap_windows
else:
    folder = os.path.expanduser("~/Library/Audio/Plug-Ins/VST3")
    inner, swap = os.path.join("Contents", "MacOS", "BeatGrab"), bg._swap_mac
binary = pathlib.Path(folder, "BeatGrab.vst3", inner)
fresh = pathlib.Path(pkg, "BeatGrab.vst3", inner).read_bytes()

with open(binary, "ab") as f:  # make the installed copy recognisably "old"
    f.write(b"old")
in_use = ctypes.CDLL(str(binary)) if bg.IS_WIN else open(binary, "rb")
swap(pkg)
assert binary.read_bytes() == fresh, "the plugin on disk is not the new one"
assert in_use
bg._EVENTS.write("updater: ok\n")
