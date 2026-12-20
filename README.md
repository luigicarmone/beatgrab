# BeatGrab

Plugin (VST3 / AU / Standalone) per FL Studio: incolli il link di un beat su YouTube,
lui scarica WAV o MP3, legge BPM e tonalità da titolo e descrizione, li verifica
analizzando l'audio e ti fa trascinare il file nella Playlist.

## Installazione (macOS)

    ./install.sh            # motore + compilazione e installazione del plugin
    ./install.sh --engine   # solo il motore (dopo aver modificato helper/)

## Installazione (Windows)

    powershell -ExecutionPolicy Bypass -File install.ps1

Installa Python, ffmpeg e deno con winget, prepara il motore in `%APPDATA%\BeatGrab` e
installa il VST3 (chiede i permessi di amministratore solo per copiarlo in
`C:\Program Files\Common Files\VST3`). Se in `dist\windows\` c'è già `BeatGrab.vst3`
(scaricato dalla build GitHub Actions in `.github/workflows/build.yml`) usa quello, altrimenti
lo compila: in quel caso serve Visual Studio 2022 con "Sviluppo di applicazioni desktop C++".

Poi in FL Studio: *Options > Manage plugins > Find installed plugins* e aggiungi
**BeatGrab** al Channel Rack.

## Struttura

- `helper/beatgrab_helper.py`: motore (yt-dlp, ffmpeg, librosa). Comunica col plugin
  tramite righe JSON su stdout. Si installa in `~/Library/Application Support/BeatGrab`,
  dove stanno anche libreria (`history.json`), impostazioni e `helper.log`.
- `Source/`: plugin JUCE. Il processor gestisce coda, libreria e anteprima audio;
  l'editor ospita la WebView e la barra nativa di trascinamento.
- `ui/src/index.html`: interfaccia. `./build_ui.sh` incorpora i font in `ui/index.html`,
  il file che viene compilato nel plugin.

Sviluppo dell'interfaccia: apri `ui/index.html` nel browser (dati di prova), oppure avvia
il plugin con `BEATGRAB_UI_DIR=$PWD/ui` per caricarla dal disco senza ricompilare.

Font del display: DSEG di keshikan (SIL Open Font License, vedi `ui/fonts/`).
