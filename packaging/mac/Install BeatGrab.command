#!/bin/bash
# BeatGrab: installs the plugin and the download engine. No Homebrew needed.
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
# Not signed by an Apple developer: remove the quarantine flag or macOS blocks it.
xattr -dr com.apple.quarantine "$PLUG/VST3/BeatGrab.vst3" "$PLUG/Components/BeatGrab.component" 2>/dev/null || true
killall -9 AudioComponentRegistrar 2>/dev/null || true
echo "   -> $PLUG"

step "2/3  Download engine / Motore di download (Python, yt-dlp, ffmpeg): a few minutes the first time / qualche minuto la prima volta"
mkdir -p "$APP"
UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  mkdir -p "$APP/uv"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$APP/uv" UV_NO_MODIFY_PATH=1 sh >/dev/null
  UV="$APP/uv/uv"
fi
export UV_PYTHON_INSTALL_DIR="$APP/python"
"$UV" venv -q --seed --allow-existing --python 3.12 "$APP/venv"
# Intel Macs: the newest numba has no ready-made build. Take the last one that does, instead of compiling it.
"$UV" pip install -q --python "$APP/venv/bin/python" --only-binary numba --only-binary llvmlite -U "yt-dlp[default,curl-cffi]" librosa numpy soundfile pedalboard imageio-ffmpeg deno
cp engine/beatgrab_helper.py "$APP/beatgrab_helper.py"

step "3/3  Check / Controllo"
if "$APP/venv/bin/python" -I "$APP/beatgrab_helper.py" check | grep -q '"ok": true'; then
  echo "   all set / tutto pronto"
else
  echo "   something went wrong: send this window to whoever gave you BeatGrab"
  echo "   qualcosa non va: manda questa finestra a chi ti ha dato BeatGrab"
  exit 1
fi

cat <<'MSG'

Done. In FL Studio: Options > Manage plugins > Find installed plugins,
then add BeatGrab from the Channel Rack (it's an instrument).

Fatto. In FL Studio: Options > Manage plugins > Find installed plugins,
poi aggiungi BeatGrab dal Channel Rack (è uno strumento).

MSG
[ -n "${BEATGRAB_NOPAUSE:-}" ] || read -n 1 -s -r -p "Press any key to close / Premi un tasto per chiudere"
