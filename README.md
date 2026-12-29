# BeatGrab

**Paste a link, get the beat in FL Studio with its BPM and key, already in time with your project.**
A free VST3 / AU plugin: it downloads WAV or MP3 from YouTube, SoundCloud, TikTok and more, reads BPM and key
from the title and description, checks them against the audio (and an online database for official songs),
fits the track to your project's tempo and key, and lets you drag it straight into the Playlist.

![BeatGrab](docs/screenshot.jpg)

## Download

**[Download and step-by-step install guide](https://luigicarmone.com/beatgrab?lang=en)**, or get the files directly:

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

### Updates

From version 1.1 the plugin updates itself: when a new release is out, a strip appears at the top of the window.
Press **Update now**, then restart FL Studio. On Windows you confirm one permission prompt. Library and settings are kept.
(If you have 1.0, install the new zip once.)

### Logins

Some TikTok, Instagram and YouTube links only open for people who are signed in. Under *Settings > Logins* pick a browser
where you're signed in and switch on the sites you want: the session is read only when a link asks for it. YouTube can block
accounts used this way, so it's off unless you turn it on.

### What it does

- Downloads WAV (16 or 24 bit), AIFF, FLAC or MP3 from almost any link: YouTube, SoundCloud, Spotify (single tracks are matched to the same song on YouTube), TikTok, Instagram, X, Vimeo, Bandcamp, direct audio files and [the other sites yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md). The clipboard link is offered automatically, or drag the link into the window. DRM services (Apple Music, Deezer, Tidal…) can't be downloaded directly: the plugin says so and asks for a YouTube or SoundCloud link instead.
- BPM, key and Camelot code, with where each value came from (title, description, online database, audio analysis) and a warning when they disagree.
- **Fit the track**: a copy at the project's tempo and key (Rubber Band time-stretch), saved in the `Adattati` subfolder; the original is untouched. The tempo is read from FL Studio, the key you pick. When the two tempos are far apart (90 and 140) you choose between half or double time, which alters the sound less, and the exact project tempo.
- **Fit the project**: copies the beat's tempo to paste into FL Studio (right-click the tempo > *Type in value*, which takes a 0–1 position on the 10–522 BPM scale: 134 BPM is 0.2421875), since a plugin can't set the project tempo.
- "Not right?": alternative tempos (half, double, 2:3), relative key, tap tempo.
- A library synced with the beats folder: any audio file you drop there gets analysed. Filter by BPM range, key, Camelot-compatible keys. For Splice samples, pack, loop/one-shot type, genre and tags are read from the sample page and can be used as filters too.
- Preview inside the plugin, drag bar into FL Studio.
- Finds the first downbeat, so the beat you drag lands on the grid; cuts 4, 8 or 16 bars, suggests a loop, writes tempo and loop points into it
- *Play with FL*: press play in FL Studio and hear the beat with the project, without dragging it in
- Separates vocals, drums, bass and melody (optional engine, about 1 GB, installed from *Settings > Stems*)
- Favourites, tags, notes, a licence card with the credits to copy, whole playlists and several links at once
- Writes BPM, key, producer, link, licence and cover into the files, and names them your way
- Notices a beat you already have even under another name, picks up downloads left halfway, finds moved files, exports and imports the library
- English and Italian, following the system language (change it in Settings).

"Free" beats on YouTube are usually free for non-commercial use only: if you release a song,
buy the license from the producer. The plugin shows the license lines it finds in the description.

---

## Italiano

**Incolli un link (YouTube, SoundCloud, Spotify, TikTok…), ti ritrovi il beat in FL Studio con BPM e tonalità, già a tempo con il progetto.**

**[Scarica e guida all'installazione](https://luigicarmone.com/beatgrab?lang=it)**, oppure i file diretti: [Mac](https://github.com/luigicarmone/beatgrab/releases/latest/download/BeatGrab-mac.zip) (Apple Silicon e Intel, VST3 + AU) ·
[Windows](https://github.com/luigicarmone/beatgrab/releases/latest/download/BeatGrab-windows.zip) (64 bit, VST3)

1. Estrai lo zip e fai doppio clic su **Install BeatGrab.command** (Mac) o **Install BeatGrab.bat** (Windows):
   installa il plugin e il motore di download in qualche minuto. Serve solo internet.
2. In FL Studio: *Options > Manage plugins > Find installed plugins* e aggiungi **BeatGrab** dal Channel Rack.

Il plugin non è firmato da Apple o Microsoft. Su Mac, se viene bloccato: *Impostazioni di Sistema >
Privacy e sicurezza > Apri comunque*. Su Windows, a "PC protetto da Windows": *Ulteriori informazioni > Esegui comunque*.

---

Dalla versione 1.1 il plugin si aggiorna da solo: quando esce una nuova versione compare una fascia in alto, premi
**Aggiorna ora** e riavvia FL Studio. (Chi ha la 1.0 deve installare lo zip nuovo un'ultima volta.)
**Adatta la traccia** ne crea una copia al tempo e nella tonalità del progetto; l'originale resta com'è.
Se i due tempi sono lontani (90 e 140) scegli tu: metà o doppio tempo, che altera meno il suono, oppure il tempo esatto.
Se un link TikTok, Instagram o YouTube chiede il login, scegli in *Impostazioni > Accessi* un browser in cui sei già dentro e accendi il sito.
Per i sample Splice, BeatGrab legge dalla pagina anche pack, tipo (loop/one-shot), genere e tag, usabili come filtri in libreria.

---

## Development

    ./install.sh            # macOS: engine + build and install the plugin (needs Xcode and Homebrew)
    ./install.sh --engine   # engine only (after editing helper/)
    ./make_dist.sh          # macOS package in dist/BeatGrab-mac.zip (the Windows one is built by the release workflow)

Windows, building from source: `powershell -ExecutionPolicy Bypass -File install.ps1`
(needs Visual Studio 2022 with "Desktop development with C++").

Releases: push a tag (`git tag v1.0.1 && git push origin v1.0.1`). `.github/workflows/release.yml`
builds both packages, runs their installers on the CI machines and publishes them. The tag becomes the plugin's version, and
every installed copy (1.1 or later) offers the update. Keep `BEATGRAB_VERSION` in `CMakeLists.txt` in step for local builds.

- `helper/beatgrab_helper.py`: the engine (yt-dlp, ffmpeg, librosa, pedalboard). Talks to the plugin over JSON
  lines on stdout. Lives in `~/Library/Application Support/BeatGrab` (`%APPDATA%\BeatGrab` on Windows),
  next to the library (`history.json`), settings and `helper.log`.
- `Source/`: the JUCE plugin. The processor handles queue, library, folder sync and preview;
  the editor hosts the WebView and the native drag bar.
- `ui/src/index.html`: the interface. `./build_ui.sh` writes `ui/index.html`, the file compiled into
  the plugin. Open it in a browser for mock data (`#en`, `#empty`, `#quiet`, `#play`, `#info`, `#news`, `#set`, `#tour`; combine them, as in `#quiet-en`), or run the plugin
  with `BEATGRAB_UI_DIR=$PWD/ui` to load it from disk without rebuilding.
- `tools/test_grid.py`, `tools/test_files.py`: bars and loops, files and library. Run them with the engine's Python.
- `tools/make_fonts.py`: rebuilds the fonts. `tools/test_updater.py`: update test, run by the release workflow.
- `notices/notices.json`: announcements shown inside the plugin (1.2 or later). Every copy reads it from the main branch along with
  the update check, about every 6 hours: a push is enough, no release. Each notice has an `id` (once closed, that id never comes back), `from` and `until` dates,
  an accent colour, an optional strip picture, and its words in `it` and `en`; leave a language out and those users don't see it.
  Pictures sit next to the file (up to 400 KB). Links must go to luigicarmone.com or github.com/luigicarmone.
  Before pushing: `python3 tools/test_notices.py` (Python 3.10 or later).
- `packaging/`: installers and readme files that go into the release zips.

License: MIT.
