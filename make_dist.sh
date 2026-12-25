#!/bin/bash
# Crea dist/BeatGrab-mac.zip (anche la release su GitHub usa questo script): plugin universali (Apple Silicon
# e Intel) già compilati + installer che non richiede Homebrew né Xcode.
set -euo pipefail
cd "$(dirname "$0")"

./build_ui.sh
cmake -B build-universal -UBEATGRAB_VERSION -DCMAKE_BUILD_TYPE=Release -DBEATGRAB_COPY=OFF -DCMAKE_OSX_ARCHITECTURES="arm64;x86_64" \
  ${BEATGRAB_VERSION:+-DBEATGRAB_VERSION="$BEATGRAB_VERSION"} >/dev/null
cmake --build build-universal --config Release -j "$(sysctl -n hw.ncpu)" --target BeatGrab_VST3 BeatGrab_AU

ART=build-universal/BeatGrab_artefacts/Release
OUT=dist/BeatGrab
rm -rf dist && mkdir -p "$OUT/engine"
cp -R "$ART/VST3/BeatGrab.vst3" "$ART/AU/BeatGrab.component" "$OUT/"
codesign --force --deep -s - "$OUT/BeatGrab.vst3" "$OUT/BeatGrab.component"
cp helper/beatgrab_helper.py "$OUT/engine/"
cp "packaging/mac/Install BeatGrab.command" packaging/mac/README.txt packaging/mac/LEGGIMI.txt "$OUT/"

(cd dist && ditto -c -k --norsrc --keepParent BeatGrab BeatGrab-mac.zip)
lipo -archs "$OUT/BeatGrab.vst3/Contents/MacOS/BeatGrab"
du -h dist/BeatGrab-mac.zip
