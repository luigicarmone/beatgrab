# BeatGrab installer (Windows).
#   powershell -ExecutionPolicy Bypass -File install.ps1           engine + plugin
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Engine   engine only
#
# Plugin: uses dist\windows\BeatGrab.vst3 if present (e.g. from the GitHub Actions
# build), otherwise compiles it (needs Visual Studio 2022 or newer with "Desktop development with C++").
param([switch]$Engine)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$App = Join-Path $env:APPDATA "BeatGrab"
function Say($m) { Write-Host "`n> $m" -ForegroundColor Yellow }
function Refresh-Path {
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                [Environment]::GetEnvironmentVariable("Path", "User")
}
function Ensure-Winget($id) {
    winget list --id $id -e --accept-source-agreements *> $null
    if ($LASTEXITCODE -ne 0) {
        winget install --id $id -e --silent --accept-package-agreements --accept-source-agreements
    }
}

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    throw "Serve winget: installa 'App Installer' dal Microsoft Store e riprova."
}

Say "Dipendenze di sistema (Python 3.12, ffmpeg, deno)"
Ensure-Winget "Python.Python.3.12"
Ensure-Winget "Gyan.FFmpeg"
Ensure-Winget "DenoLand.Deno"
Refresh-Path

$py = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
if (-not (Test-Path $py)) { $py = (& py -3.12 -c "import sys; print(sys.executable)") }

Say "Motore Python in $App"
New-Item -ItemType Directory -Force $App | Out-Null
$venvPy = Join-Path $App "venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { & $py -m venv (Join-Path $App "venv") }
& $venvPy -m pip install -q -U pip
& $venvPy -m pip install -q -U "yt-dlp[default,curl-cffi]" librosa numpy soundfile pedalboard
Copy-Item "helper\beatgrab_helper.py" (Join-Path $App "beatgrab_helper.py") -Force
& $venvPy -I (Join-Path $App "beatgrab_helper.py") check

if ($Engine) { Say "Motore pronto."; exit 0 }

$vst = Join-Path $PSScriptRoot "dist\windows\BeatGrab.vst3"
if (-not (Test-Path $vst)) {
    Say "Compilazione del plugin"
    Ensure-Winget "Kitware.CMake"
    Ensure-Winget "Git.Git"
    Refresh-Path

    # WebView2 SDK, where JUCE looks for it
    $nuget = Join-Path $env:USERPROFILE "AppData\Local\PackageManagement\NuGet\Packages"
    $wv = Join-Path $nuget "Microsoft.Web.WebView2.1.0.1901.177"
    if (-not (Test-Path $wv)) {
        New-Item -ItemType Directory -Force $wv | Out-Null
        $zip = Join-Path $env:TEMP "webview2.zip"
        Invoke-WebRequest "https://www.nuget.org/api/v2/package/Microsoft.Web.WebView2/1.0.1901.177" -OutFile $zip
        Expand-Archive $zip -DestinationPath $wv -Force
    }

    if (-not (Test-Path "JUCE")) {
        git clone --depth 1 --branch 8.0.10 https://github.com/juce-framework/JUCE.git JUCE
    }
    & $venvPy tools\build_ui.py
    cmake -B build -A x64 "-DJUCE_WEBVIEW2_PACKAGE_LOCATION=$($nuget -replace '\\','/')"
    cmake --build build --config Release
    $vst = Join-Path $PSScriptRoot "build\BeatGrab_artefacts\Release\VST3\BeatGrab.vst3"
}

Say "Installazione del VST3"
$dest = Join-Path $env:CommonProgramFiles "VST3"
$copy = "New-Item -ItemType Directory -Force '$dest' | Out-Null; " +
        "Remove-Item -Recurse -Force '$dest\BeatGrab.vst3' -ErrorAction SilentlyContinue; " +
        "Copy-Item -Recurse -Force '$vst' '$dest\BeatGrab.vst3'"
# Common Files needs administrator rights: ask for them just for the copy.
Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile -Command $copy"

Say "Fatto"
Write-Host "  VST3: $dest\BeatGrab.vst3"
Write-Host ""
Write-Host "In FL Studio: Options > Manage plugins > Find installed plugins,"
Write-Host "poi aggiungi BeatGrab al Channel Rack."
