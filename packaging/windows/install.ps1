# BeatGrab installer for Windows: plugin + download engine. Nothing to compile.
# Installer di BeatGrab per Windows: plugin + motore di download. Niente da compilare.
param([switch]$NoPause)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$App = Join-Path $env:APPDATA "BeatGrab"
function Step($m) { Write-Host "`n$m" -ForegroundColor Yellow }
function Done($code) { if (-not $NoPause) { Read-Host "`nPress Enter to close / Premi Invio per chiudere" | Out-Null }; exit $code }

try {
    Step "1/3  Download engine / Motore di download (Python, yt-dlp, ffmpeg): a few minutes the first time / qualche minuto la prima volta"
    New-Item -ItemType Directory -Force $App | Out-Null
    $uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
    if (-not $uv) {
        $env:UV_INSTALL_DIR = Join-Path $App "uv"
        $env:UV_NO_MODIFY_PATH = "1"
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression | Out-Null
        $uv = Join-Path $App "uv\uv.exe"
    }
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $App "python"
    & $uv venv -q --seed --allow-existing --python 3.12 (Join-Path $App "venv")
    if ($LASTEXITCODE -ne 0) { throw "uv venv failed ($LASTEXITCODE)" }
    $py = Join-Path $App "venv\Scripts\python.exe"
    & $uv pip install -q --python $py -U "yt-dlp[default,curl-cffi]" librosa numpy soundfile pedalboard imageio-ffmpeg deno
    if ($LASTEXITCODE -ne 0) { throw "pip install failed ($LASTEXITCODE)" }
    Copy-Item "engine\beatgrab_helper.py" (Join-Path $App "beatgrab_helper.py") -Force

    Step "2/3  Plugin (VST3)"
    $src = Join-Path $PSScriptRoot "BeatGrab.vst3"
    $dest = Join-Path $env:CommonProgramFiles "VST3"
    $copy = "New-Item -ItemType Directory -Force '$dest' | Out-Null; " +
            "Remove-Item -Recurse -Force '$dest\BeatGrab.vst3' -ErrorAction SilentlyContinue; " +
            "Copy-Item -Recurse -Force '$src' '$dest\BeatGrab.vst3'"
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if ($admin) { Invoke-Expression $copy }
    else {
        Write-Host "   Windows will ask for permission to copy into $dest"
        Write-Host "   Windows chiederà il permesso di copiare in $dest"
        Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile -Command $copy"
    }
    if (-not (Test-Path (Join-Path $dest "BeatGrab.vst3"))) { throw "VST3 not copied to $dest" }
    Write-Host "   -> $dest\BeatGrab.vst3"

    Step "3/3  Check / Controllo"
    $out = & $py -I (Join-Path $App "beatgrab_helper.py") check | Out-String
    if ($out -notmatch '"ok": true') { Write-Host $out; throw "engine check failed" }
    Write-Host "   all set / tutto pronto"
    Write-Host ""
    Write-Host "Done. In FL Studio: Options > Manage plugins > Find installed plugins, then add BeatGrab from the Channel Rack."
    Write-Host "Fatto. In FL Studio: Options > Manage plugins > Find installed plugins, poi aggiungi BeatGrab dal Channel Rack."
    Done 0
}
catch {
    Write-Host "`n$($_.Exception.Message)" -ForegroundColor Red
    Write-Host "Something went wrong: send this window to whoever gave you BeatGrab."
    Write-Host "Qualcosa non va: manda questa finestra a chi ti ha dato BeatGrab."
    Done 1
}
