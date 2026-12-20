#!/bin/bash
# BeatGrab: installa il plugin e il motore di download. Non serve Homebrew.
set -euo pipefail
cd "$(dirname "$0")"

APP="$HOME/Library/Application Support/BeatGrab"
PLUG="$HOME/Library/Audio/Plug-Ins"
step() { printf "\n\033[1m%s\033[0m\n" "$1"; }

step "1/3  Plugin"
mkdir -p "$PLUG/VST3" "$PLUG/Components"
rm -rf "$PLUG/VST3/BeatGrab.vst3" "$PLUG/Components/BeatGrab.component"
cp -R BeatGrab.vst3 "$PLUG/VST3/"
cp -R BeatGrab.component "$PLUG/Components/"
# Non è firmato da uno sviluppatore Apple: togliamo la quarantena, altrimenti macOS lo blocca.
xattr -dr com.apple.quarantine "$PLUG/VST3/BeatGrab.vst3" "$PLUG/Components/BeatGrab.component" 2>/dev/null || true
killall -9 AudioComponentRegistrar 2>/dev/null || true
echo "   installato in $PLUG"

step "2/3  Motore di download (Python, yt-dlp, ffmpeg): qualche minuto la prima volta"
mkdir -p "$APP"
UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  mkdir -p "$APP/uv"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$APP/uv" UV_NO_MODIFY_PATH=1 sh >/dev/null
  UV="$APP/uv/uv"
fi
export UV_PYTHON_INSTALL_DIR="$APP/python"
"$UV" venv -q --seed --allow-existing --python 3.12 "$APP/venv"
"$UV" pip install -q --python "$APP/venv/bin/python" -U "yt-dlp[default]" librosa numpy soundfile imageio-ffmpeg deno
cp engine/beatgrab_helper.py "$APP/beatgrab_helper.py"

step "3/3  Controllo"
if "$APP/venv/bin/python" -I "$APP/beatgrab_helper.py" check | grep -q '"ok": true'; then
  echo "   tutto pronto"
else
  echo "   qualcosa non va: manda questo messaggio a chi ti ha dato BeatGrab"
  exit 1
fi

cat <<'MSG'

Fatto. Ora in FL Studio:
  Options > Manage plugins > Find installed plugins
poi aggiungi BeatGrab dal Channel Rack (è uno strumento).

MSG
read -n 1 -s -r -p "Premi un tasto per chiudere"
