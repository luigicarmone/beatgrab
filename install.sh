#!/bin/bash
# BeatGrab installer (macOS).
#   ./install.sh            install / update the engine and build + install the plugin
#   ./install.sh --engine   only install / update the engine (Python, yt-dlp, ffmpeg)
set -euo pipefail
cd "$(dirname "$0")"

APP="$HOME/Library/Application Support/BeatGrab"
say() { printf "\n\033[1;33m▸ %s\033[0m\n" "$1"; }

if ! command -v brew >/dev/null 2>&1; then
  echo "Serve Homebrew: https://brew.sh"
  exit 1
fi

say "Dipendenze di sistema (ffmpeg, deno, python 3.12)"
for pkg in ffmpeg deno python@3.12; do
  brew list "$pkg" >/dev/null 2>&1 || brew install "$pkg"
done

PY="$(brew --prefix python@3.12)/bin/python3.12"

say "Motore Python in $APP"
mkdir -p "$APP"
[ -x "$APP/venv/bin/python" ] || "$PY" -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q -U pip
"$APP/venv/bin/pip" install -q --only-binary numba --only-binary llvmlite -U "yt-dlp[default,curl-cffi]" librosa numpy soundfile pedalboard
cp helper/beatgrab_helper.py "$APP/beatgrab_helper.py"
"$APP/venv/bin/python" -I "$APP/beatgrab_helper.py" check

if [ "${1:-}" = "--engine" ]; then
  say "Motore pronto."
  exit 0
fi

say "Compilazione del plugin (VST3, AU, Standalone)"
command -v cmake >/dev/null 2>&1 || brew install cmake
[ -d JUCE ] || git clone --depth 1 --branch 8.0.10 https://github.com/juce-framework/JUCE.git JUCE
./build_ui.sh
cmake -B build -UBEATGRAB_VERSION -DCMAKE_BUILD_TYPE=Release >/dev/null
cmake --build build --config Release -j "$(sysctl -n hw.ncpu)"

say "Fatto"
echo "  VST3:       ~/Library/Audio/Plug-Ins/VST3/BeatGrab.vst3"
echo "  AU:         ~/Library/Audio/Plug-Ins/Components/BeatGrab.component"
echo "  Standalone: build/BeatGrab_artefacts/Release/Standalone/BeatGrab.app"
echo
echo "In FL Studio: Options > Manage plugins > Find installed plugins,"
echo "poi aggiungi BeatGrab al Channel Rack."
