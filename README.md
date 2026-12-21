# BeatGrab

**Paste a YouTube link, get the beat in FL Studio with its BPM and key.**
A free VST3 / AU plugin: it downloads WAV or MP3, reads BPM and key from the video's title
and description, checks them against the audio (and an online database for official songs),
and lets you drag the file straight into the Playlist.

![BeatGrab](docs/screenshot.jpg)

## Download

| | |
|---|---|
| **macOS** (Apple Silicon and Intel, VST3 + AU) | [BeatGrab-mac.zip](https://github.com/luigicarmone/beatgrab/releases/latest/download/BeatGrab-mac.zip) |
| **Windows** (64-bit, VST3) | [BeatGrab-windows.zip](https://github.com/luigicarmone/beatgrab/releases/latest/download/BeatGrab-windows.zip) |

All versions: [Releases](https://github.com/luigicarmone/beatgrab/releases).

### Install

1. Unzip, then double-click **Install BeatGrab.command** (Mac) or **Install BeatGrab.bat** (Windows).
   It installs the plugin and the download engine (Python, yt-dlp, ffmpeg) in a few minutes. Internet needed, nothing else.
2. In FL Studio: *Options > Manage plugins > Find installed plugins*, then add **BeatGrab** from the Channel Rack.

The plugin isn't signed by Apple or Microsoft, so the first time you open the installer:

- **Mac**: if macOS blocks it, *System Settings > Privacy & Security > Open Anyway*.
- **Windows**: on "Windows protected your PC", *More info > Run anyway*, then allow it to copy the plugin into `C:\Program Files\Common Files\VST3`.

### What it does

- Downloads WAV or MP3 from almost any link: YouTube, SoundCloud, TikTok, Instagram, X, Vimeo, Bandcamp, direct audio files and [the other sites yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md). The clipboard link is offered automatically, or drag the link into the window. DRM services (Spotify, Apple Music…) can't be downloaded: the plugin says so and asks for a YouTube or SoundCloud link instead.
- BPM, key and Camelot code, with where each value came from (title, description, online database, audio analysis) and a warning when they disagree.
- "Not right?": alternative tempos (half, double, 2:3), relative key, tap tempo.
- A library synced with the beats folder: any audio file you drop there gets analysed. Filter by BPM range, key, Camelot-compatible keys.
- Preview inside the plugin, drag bar into FL Studio.
- English and Italian, following the system language (change it in Settings).

"Free" beats on YouTube are usually free for non-commercial use only: if you release a song,
buy the license from the producer. The plugin shows the license lines it finds in the description.

---

## Italiano

**Incolli il link di YouTube, ti ritrovi il beat in FL Studio con BPM e tonalità.**

**Download:** [Mac](https://github.com/luigicarmone/beatgrab/releases/latest/download/BeatGrab-mac.zip) (Apple Silicon e Intel, VST3 + AU) ·
[Windows](https://github.com/luigicarmone/beatgrab/releases/latest/download/BeatGrab-windows.zip) (64 bit, VST3)

1. Estrai lo zip e fai doppio clic su **Install BeatGrab.command** (Mac) o **Install BeatGrab.bat** (Windows):
   installa il plugin e il motore di download in qualche minuto. Serve solo internet.
2. In FL Studio: *Options > Manage plugins > Find installed plugins* e aggiungi **BeatGrab** dal Channel Rack.

Il plugin non è firmato da Apple o Microsoft. Su Mac, se viene bloccato: *Impostazioni di Sistema >
Privacy e sicurezza > Apri comunque*. Su Windows, a "PC protetto da Windows": *Ulteriori informazioni > Esegui comunque*.

---

## Development

    ./install.sh            # macOS: engine + build and install the plugin (needs Xcode and Homebrew)
    ./install.sh --engine   # engine only (after editing helper/)
    ./make_dist.sh          # macOS package in dist/BeatGrab-mac.zip

Windows, building from source: `powershell -ExecutionPolicy Bypass -File install.ps1`
(needs Visual Studio 2022 with "Desktop development with C++").

Releases: push a tag (`git tag v1.0.1 && git push origin v1.0.1`). `.github/workflows/release.yml`
builds both packages, runs their installers on the CI machines and publishes them.

- `helper/beatgrab_helper.py`: the engine (yt-dlp, ffmpeg, librosa). Talks to the plugin over JSON
  lines on stdout. Lives in `~/Library/Application Support/BeatGrab` (`%APPDATA%\BeatGrab` on Windows),
  next to the library (`history.json`), settings and `helper.log`.
- `Source/`: the JUCE plugin. The processor handles queue, library, folder sync and preview;
  the editor hosts the WebView and the native drag bar.
- `ui/src/index.html`: the interface. `./build_ui.sh` writes `ui/index.html`, the file compiled into
  the plugin. Open it in a browser for mock data (`#en`, `#lib`, `#empty`, `#tour`), or run the plugin
  with `BEATGRAB_UI_DIR=$PWD/ui` to load it from disk without rebuilding.
- `packaging/`: installers and readme files that go into the release zips.

License: MIT.
