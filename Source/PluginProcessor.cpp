#include "PluginProcessor.h"
#include "PluginEditor.h"

using namespace juce;

namespace
{
    var makeObject() { return var (new DynamicObject()); }

    void set (const var& obj, const Identifier& key, const var& value)
    {
        if (auto* o = obj.getDynamicObject())
            o->setProperty (key, value);
    }
}

//==============================================================================
File BeatGrabProcessor::getAppDir()
{
   #if JUCE_MAC
    return File::getSpecialLocation (File::userApplicationDataDirectory)
             .getChildFile ("Application Support").getChildFile ("BeatGrab");
   #else
    return File::getSpecialLocation (File::userApplicationDataDirectory).getChildFile ("BeatGrab");
   #endif
}

File BeatGrabProcessor::getPythonExe()
{
   #if JUCE_WINDOWS
    return getAppDir().getChildFile ("venv").getChildFile ("Scripts").getChildFile ("python.exe");
   #else
    return getAppDir().getChildFile ("venv").getChildFile ("bin").getChildFile ("python");
   #endif
}

File BeatGrabProcessor::getHelperScript()
{
    return getAppDir().getChildFile ("beatgrab_helper.py");
}

//==============================================================================
BeatGrabProcessor::BeatGrabProcessor()
    : AudioProcessor (BusesProperties().withOutput ("Output", AudioChannelSet::stereo(), true))
{
    formatManager.registerBasicFormats();
    readAheadThread.startThread();

    getAppDir().createDirectory();
    loadSettings();
    reloadHistory();

    if (! history.isEmpty())
        selectedId = history.getReference (0)["id"].toString();

    runCheck();
    loadIgnored();
    syncFolder();
    startTimer (15000);
}

BeatGrabProcessor::~BeatGrabProcessor()
{
    stopTimer();
    onUiEvent = nullptr;
    currentTask.reset();
    utilityTask.reset();
    transport.setSource (nullptr);
    readerSource.reset();
    readAheadThread.stopThread (2000);
}

//==============================================================================
void BeatGrabProcessor::prepareToPlay (double sampleRate, int samplesPerBlock)
{
    transport.prepareToPlay (samplesPerBlock, sampleRate);
}

void BeatGrabProcessor::releaseResources()
{
    transport.releaseResources();
}

bool BeatGrabProcessor::isBusesLayoutSupported (const BusesLayout& layouts) const
{
    const auto out = layouts.getMainOutputChannelSet();
    return out == AudioChannelSet::stereo() || out == AudioChannelSet::mono();
}

void BeatGrabProcessor::processBlock (AudioBuffer<float>& buffer, MidiBuffer&)
{
    ScopedNoDenormals noDenormals;
    buffer.clear();
    AudioSourceChannelInfo info (&buffer, 0, buffer.getNumSamples());
    transport.getNextAudioBlock (info);
}

AudioProcessorEditor* BeatGrabProcessor::createEditor()
{
    return new BeatGrabEditor (*this);
}

void BeatGrabProcessor::getStateInformation (MemoryBlock& dest)
{
    // The project remembers which beat it was built on.
    auto obj = makeObject();
    set (obj, "selectedId", selectedId);
    if (auto entry = getSelectedEntry(); entry.isObject())
    {
        set (obj, "title", entry["title"]);
        set (obj, "file", entry["file"]);
    }
    MemoryOutputStream out (dest, false);
    out.writeString (JSON::toString (obj, true));
}

void BeatGrabProcessor::setStateInformation (const void* data, int size)
{
    MemoryInputStream in (data, (size_t) size, false);
    auto obj = JSON::parse (in.readString());
    if (! obj.isObject())
        return;

    auto id = obj["selectedId"].toString();
    if (findEntry (id).isObject())
    {
        selectedId = id;
        notifyState();
    }
}

//==============================================================================
void BeatGrabProcessor::loadSettings()
{
    settings = JSON::parse (getAppDir().getChildFile ("settings.json"));
    if (! settings.isObject())
        settings = makeObject();

    if (settings["outputDir"].toString().isEmpty())
        set (settings, "outputDir",
             File::getSpecialLocation (File::userMusicDirectory).getChildFile ("BeatGrab").getFullPathName());
    if (settings["format"].toString().isEmpty())
        set (settings, "format", "wav");
}

void BeatGrabProcessor::saveSettings()
{
    getAppDir().getChildFile ("settings.json").replaceWithText (JSON::toString (settings));
}

bool BeatGrabProcessor::isItalian() const
{
    auto l = settings["lang"].toString();
    if (l == "it") return true;
    if (l == "en") return false;
    return SystemStats::getUserLanguage().startsWithIgnoreCase ("it")
        || SystemStats::getDisplayLanguage().startsWithIgnoreCase ("it");
}

File BeatGrabProcessor::getSettingsOutputDir() const
{
    return File (settings["outputDir"].toString());
}

void BeatGrabProcessor::setSettings (const var& s)
{
    if (s.hasProperty ("outputDir") && s["outputDir"].toString().isNotEmpty())
    {
        set (settings, "outputDir", s["outputDir"].toString());
        saveSettings();
        syncFolder();
    }

    if (s.hasProperty ("onboarded"))
        set (settings, "onboarded", (bool) s["onboarded"]);

    if (s.hasProperty ("lang"))
    {
        auto l = s["lang"].toString();
        if (l == "auto" || l == "it" || l == "en")
            set (settings, "lang", l);
    }

    if (s.hasProperty ("format"))
    {
        auto f = s["format"].toString();
        if (f == "wav" || f == "mp3")
            set (settings, "format", f);
    }
    saveSettings();
    notifyState();
}

void BeatGrabProcessor::reloadHistory()
{
    history.clear();
    auto parsed = JSON::parse (getAppDir().getChildFile ("history.json"));
    if (auto* arr = parsed.getArray())
        for (auto& e : *arr)
            if (e.isObject() && e["id"].toString().isNotEmpty())
                history.add (e);
}

void BeatGrabProcessor::saveHistory()
{
    auto file = getAppDir().getChildFile ("history.json");
    auto tmp = file.getSiblingFile ("history.json.tmp");
    if (tmp.replaceWithText (JSON::toString (var (history), true)))
        tmp.moveFileTo (file);
}

var BeatGrabProcessor::findEntry (const String& entryId) const
{
    if (entryId.isEmpty())
        return {};
    for (auto& e : history)
        if (e["id"].toString() == entryId)
            return e;
    return {};
}

void BeatGrabProcessor::selectEntry (const String& entryId)
{
    reloadHistory(); // pick up beats downloaded by other instances
    if (findEntry (entryId).isObject())
        selectedId = entryId;
    notifyState();
}

void BeatGrabProcessor::removeEntry (const String& entryId, bool deleteFile)
{
    reloadHistory();
    for (int i = 0; i < history.size(); ++i)
    {
        if (history.getReference (i)["id"].toString() != entryId)
            continue;

        if (previewId == entryId)
            previewStop();

        File f (history.getReference (i)["file"].toString());
        if (deleteFile && f.existsAsFile())
            f.moveToTrash();
        else
            ignoredFiles.addIfNotAlreadyThere (f.getFullPathName());
        history.remove (i);
        break;
    }
    saveHistory();
    saveIgnored();

    if (selectedId == entryId)
        selectedId = history.isEmpty() ? String() : history.getReference (0)["id"].toString();

    notifyState();
}

void BeatGrabProcessor::updateEntry (const String& entryId, const var& changes)
{
    reloadHistory();
    for (auto& e : history)
    {
        if (e["id"].toString() != entryId)
            continue;

        if (changes.hasProperty ("bpm") && (double) changes["bpm"] > 20.0)
        {
            set (e, "bpm", changes["bpm"]);
            set (e, "bpmUser", true);
        }
        if (changes.hasProperty ("key") && changes["key"].isObject())
        {
            set (e, "key", changes["key"]);
            set (e, "keyUser", true);
        }
        if (changes.hasProperty ("reset"))
        {
            // back to what the video / analysis said
            auto text = e["text"];
            auto an = e["analysis"];
            set (e, "bpm", text.isObject() && ! text["bpm"].isVoid() ? text["bpm"] : an["bpm"]);
            set (e, "key", text.isObject() && text["key"].isObject() ? text["key"] : an["key"]);
            set (e, "bpmUser", false);
            set (e, "keyUser", false);
        }
        break;
    }
    saveHistory();
    notifyState();
}

void BeatGrabProcessor::clearLibrary (bool deleteFiles)
{
    previewStop();
    transport.setSource (nullptr);
    readerSource.reset();
    previewId = {};

    reloadHistory();
    int trashed = 0;
    for (auto& e : history)
    {
        File f (e["file"].toString());
        if (deleteFiles && f.existsAsFile())
            trashed += f.moveToTrash() ? 1 : 0;
        else
            ignoredFiles.addIfNotAlreadyThere (f.getFullPathName());
    }
    history.clear();
    saveHistory();
    saveIgnored();
    selectedId = {};

    // drop queued folder analyses too
    for (int i = jobs.size(); --i >= 0;)
        if (jobs.getReference (i)["kind"].toString() == "analyze" && jobs.getReference (i)["status"].toString() == "queued")
            jobs.remove (i);

    auto toast = makeObject();
    set (toast, "kind", "ok");
    set (toast, "text", deleteFiles ? String::fromUTF8 ("Libreria svuotata, ") + String (trashed) + " file nel Cestino"
                                    : String ("Libreria svuotata (i file restano nella cartella)"));
    emit ("toast", toast);
    notifyState();
}

void BeatGrabProcessor::loadIgnored()
{
    ignoredFiles.clear();
    if (auto* arr = JSON::parse (getAppDir().getChildFile ("ignored.json")).getArray())
        for (auto& v : *arr)
            ignoredFiles.add (v.toString());
}

void BeatGrabProcessor::saveIgnored()
{
    Array<var> arr;
    for (auto& s : ignoredFiles)
        arr.add (s);
    getAppDir().getChildFile ("ignored.json").replaceWithText (JSON::toString (var (arr)));
}

void BeatGrabProcessor::syncFolder()
{
    if (! setupInfo()["ok"])
        return;

    auto dir = getSettingsOutputDir();
    if (! dir.isDirectory())
        return;

    reloadHistory();
    StringArray known;
    for (auto& e : history)
        known.add (e["file"].toString());
    for (auto& j : jobs)
        if (j["kind"].toString() == "analyze")
            known.add (j["file"].toString());

    bool added = false;
    const auto now = Time::getCurrentTime();
    for (const auto& entry : RangedDirectoryIterator (dir, true, "*.wav;*.mp3;*.aif;*.aiff;*.flac;*.m4a;*.ogg",
                                                      File::findFiles))
    {
        const auto f = entry.getFile();
        const auto path = f.getFullPathName();
        if (known.contains (path) || ignoredFiles.contains (path) || f.getFileName().startsWithChar ('.'))
            continue;
        if ((now - f.getLastModificationTime()).inSeconds() < 5)   // still being copied
            continue;

        auto job = makeObject();
        set (job, "id", Uuid().toDashedString());
        set (job, "kind", "analyze");
        set (job, "file", path);
        set (job, "title", f.getFileNameWithoutExtension());
        set (job, "status", "queued");
        set (job, "label", "In coda per l'analisi");
        set (job, "pct", 0);
        jobs.add (job);
        added = true;
    }

    if (added)
    {
        startNextJob();
        notifyState();
    }
}

//==============================================================================
StringArray BeatGrabProcessor::helperArgs (const StringArray& extra) const
{
    StringArray args { getPythonExe().getFullPathName(), "-I",
                       getHelperScript().getFullPathName(),
                       "--log", getAppDir().getChildFile ("helper.log").getFullPathName() };
    args.addArray (extra);
    return args;
}

var BeatGrabProcessor::setupInfo() const
{
    auto obj = makeObject();
    const bool pyOk = getPythonExe().existsAsFile();
    const bool helperOk = getHelperScript().existsAsFile();
    set (obj, "ok", pyOk && helperOk);
    set (obj, "python", getPythonExe().getFullPathName());
    set (obj, "helper", getHelperScript().getFullPathName());
    set (obj, "appDir", getAppDir().getFullPathName());
    return obj;
}

void BeatGrabProcessor::runCheck()
{
    if (! getPythonExe().existsAsFile() || ! getHelperScript().existsAsFile() || engineBusy)
        return;

    engineBusy = true;
    utilityTask = std::make_unique<HelperTask> (
        helperArgs ({ "check" }),
        [this] (const var& ev)
        {
            if (ev["type"].toString() == "check")
                engineInfo = ev;
            else if (ev["type"].toString() == "error")
                engineMessage = ev["message"].toString();
        },
        [this] (int, bool)
        {
            engineBusy = false;
            notifyState();
        });
    utilityTask->start();
}

void BeatGrabProcessor::updateEngine()
{
    if (engineBusy || ! getPythonExe().existsAsFile())
        return;

    engineBusy = true;
    engineMessage = String::fromUTF8 ("Aggiornamento del motore in corso…");
    notifyState();

    utilityTask = std::make_unique<HelperTask> (
        helperArgs ({ "update" }),
        [this] (const var& ev)
        {
            const auto type = ev["type"].toString();
            if (type == "updated")
            {
                engineMessage = {};
                if (! engineInfo.isObject())
                    engineInfo = makeObject();
                set (engineInfo, "ytdlp", ev["ytdlp"]);
                auto toast = makeObject();
                set (toast, "kind", "ok");
                set (toast, "text", "Motore aggiornato (yt-dlp " + ev["ytdlp"].toString() + ")");
                emit ("toast", toast);
            }
            else if (type == "error")
            {
                engineMessage = {};
                auto toast = makeObject();
                set (toast, "kind", "error");
                set (toast, "text", ev["message"].toString());
                emit ("toast", toast);
            }
        },
        [this] (int, bool)
        {
            engineBusy = false;
            engineMessage = {};
            notifyState();
        });
    utilityTask->start();
}

//==============================================================================
String BeatGrabProcessor::addUrl (const String& rawUrl)
{
    auto url = rawUrl.trim();
    if (! (url.startsWithIgnoreCase ("http://") || url.startsWithIgnoreCase ("https://")))
    {
        // "soundcloud.com/x/y", "youtu.be/abc": a host with a dot and no spaces.
        auto host = url.upToFirstOccurrenceOf ("/", false, false);
        if (url.isNotEmpty() && ! url.containsAnyOf (" \t\r\n") && host.contains (".")
              && ! host.startsWith (".") && ! host.endsWith ("."))
            url = "https://" + url;
        else
            return String::fromUTF8 ("Incolla un link valido (es. https://soundcloud.com/… o https://youtube.com/watch?v=…)");
    }

    if (! setupInfo()["ok"])
        return String::fromUTF8 ("Il motore non è installato: esegui lo script di installazione (install.sh su Mac, install.ps1 su Windows).");

    for (auto& j : jobs)
        if (j["url"].toString() == url && j["status"].toString() != "error")
            return String::fromUTF8 ("Questo link è già in coda.");

    auto job = makeObject();
    set (job, "id", Uuid().toDashedString());
    set (job, "url", url);
    set (job, "status", "queued");
    set (job, "label", String::fromUTF8 ("In coda…"));
    set (job, "pct", 0);
    set (job, "format", settings["format"]);
    jobs.add (job);

    startNextJob();
    notifyState();
    return {};
}

DynamicObject* BeatGrabProcessor::findJob (const String& jobId)
{
    for (auto& j : jobs)
        if (j["id"].toString() == jobId)
            return j.getDynamicObject();
    return nullptr;
}

void BeatGrabProcessor::startNextJob()
{
    if (currentTask != nullptr)
        return;

    var* next = nullptr;
    for (auto& j : jobs)
        if (j["status"].toString() == "queued" && (next == nullptr || ((*next)["kind"].toString() == "analyze" && j["kind"].toString() != "analyze")))
            next = &j;

    if (next != nullptr)
    {
        auto& j = *next;
        auto* job = j.getDynamicObject();
        job->setProperty ("status", "running");
        job->setProperty ("label", String::fromUTF8 ("Avvio…"));

        const auto jobId = j["id"].toString();
        currentJobId = jobId;

        auto outDir = getSettingsOutputDir();
        outDir.createDirectory();

        const bool analyze = j["kind"].toString() == "analyze";
        currentTask = std::make_unique<HelperTask> (
            analyze ? helperArgs ({ "analyze", "--file", j["file"].toString() })
                    : helperArgs ({ "download", "--url", j["url"].toString(),
                                    "--out", outDir.getFullPathName(),
                                    "--format", j["format"].toString() }),
            [this, jobId] (const var& ev) { handleJobEvent (jobId, ev); },
            [this, jobId] (int code, bool cancelled) { handleJobDone (jobId, code, cancelled); });
        currentTask->start();
        return;
    }
}

void BeatGrabProcessor::handleJobEvent (const String& jobId, const var& ev)
{
    auto* job = findJob (jobId);
    if (job == nullptr)
        return;

    const auto type = ev["type"].toString();

    if (type == "stage")
    {
        job->setProperty ("stage", ev["stage"]);
        job->setProperty ("label", ev["label"]);
        emit ("job", var (job));
    }
    else if (type == "progress")
    {
        job->setProperty ("pct", ev["pct"]);
        job->setProperty ("eta", ev["eta"]);
        emit ("job", var (job));
    }
    else if (type == "meta")
    {
        job->setProperty ("title", ev["title"]);
        job->setProperty ("uploader", ev["uploader"]);
        job->setProperty ("thumbnail", ev["thumbnail"]);
        job->setProperty ("duration", ev["duration"]);
        notifyState();
    }
    else if (type == "db_info")
    {
        job->setProperty ("db", ev);
        notifyState();
    }
    else if (type == "text_info")
    {
        job->setProperty ("text", ev);
        notifyState();
    }
    else if (type == "result")
    {
        auto entry = ev.clone();
        set (entry, "id", Uuid().toDashedString());
        set (entry, "addedAt", (double) Time::currentTimeMillis());
        set (entry, "sourceUrl", job->getProperty ("url"));
        if (auto* o = entry.getDynamicObject())
            o->removeProperty ("type");

        reloadHistory();
        history.insert (0, entry);
        saveHistory();

        job->setProperty ("status", "done");
        if (job->getProperty ("kind").toString() != "analyze")
        {
            selectedId = entry["id"].toString();
            auto toast = makeObject();
            set (toast, "kind", "ok");
            set (toast, "text", "Pronto: " + entry["title"].toString());
            emit ("toast", toast);
        }
        else if (selectedId.isEmpty())
        {
            selectedId = entry["id"].toString();
        }
        notifyState();
    }
    else if (type == "error")
    {
        job->setProperty ("status", "error");
        job->setProperty ("error", ev["message"]);
        notifyState();
    }
}

void BeatGrabProcessor::handleJobDone (const String& jobId, int code, bool cancelled)
{
    if (auto* job = findJob (jobId))
    {
        const auto status = job->getProperty ("status").toString();

        if (cancelled || status == "done")
        {
            for (int i = jobs.size(); --i >= 0;)
                if (jobs.getReference (i)["id"].toString() == jobId)
                    jobs.remove (i);
        }
        else if (status != "error")
        {
            job->setProperty ("status", "error");
            job->setProperty ("error", String::fromUTF8 ("Il motore si è chiuso in modo inatteso (codice ") + String (code)
                                         + "). Dettagli in helper.log.");
        }
    }

    // Defer the deletion: we're inside a callback owned by the task.
    if (currentJobId == jobId)
    {
        currentJobId = {};
        auto* finished = currentTask.release();
        MessageManager::callAsync ([finished] { delete finished; });
    }

    startNextJob();
    notifyState();
}

void BeatGrabProcessor::dismissJob (const String& jobId)
{
    if (jobId == currentJobId && currentTask != nullptr)
    {
        currentTask->cancel(); // handleJobDone removes it
        return;
    }

    for (int i = jobs.size(); --i >= 0;)
        if (jobs.getReference (i)["id"].toString() == jobId)
            jobs.remove (i);
    notifyState();
}

//==============================================================================
void BeatGrabProcessor::previewToggle (const String& entryId)
{
    if (previewId != entryId || readerSource == nullptr)
    {
        auto entry = findEntry (entryId);
        File f (entry["file"].toString());
        transport.stop();
        transport.setSource (nullptr);
        readerSource.reset();
        previewId = {};
        previewLength = 0;

        if (auto* reader = formatManager.createReaderFor (f))
        {
            const double sr = reader->sampleRate;
            previewLength = (double) reader->lengthInSamples / sr;
            readerSource = std::make_unique<AudioFormatReaderSource> (reader, true);
            transport.setSource (readerSource.get(), 32768, &readAheadThread, sr, 2);
            transport.setGain (0.85f);
            previewId = entryId;
            transport.start();
        }
        else
        {
            auto toast = makeObject();
            set (toast, "kind", "error");
            set (toast, "text", String::fromUTF8 ("File non trovato: è stato spostato o eliminato?"));
            emit ("toast", toast);
        }
    }
    else if (transport.isPlaying())
    {
        transport.stop();
    }
    else
    {
        if (transport.getCurrentPosition() >= previewLength - 0.05)
            transport.setPosition (0);
        transport.start();
    }
    emit ("preview", getPreviewState());
}

void BeatGrabProcessor::previewSeek (const String& entryId, double fraction)
{
    if (previewId != entryId)
        previewToggle (entryId);
    if (previewId == entryId)
    {
        transport.setPosition (jlimit (0.0, 1.0, fraction) * previewLength);
        if (! transport.isPlaying())
            transport.start();
    }
    emit ("preview", getPreviewState());
}

void BeatGrabProcessor::previewStop()
{
    transport.stop();
    emit ("preview", getPreviewState());
}

var BeatGrabProcessor::getPreviewState()
{
    auto obj = makeObject();
    set (obj, "id", previewId);
    set (obj, "playing", transport.isPlaying());
    set (obj, "position", transport.getCurrentPosition());
    set (obj, "length", previewLength);
    return obj;
}

//==============================================================================
var BeatGrabProcessor::getUiState()
{
    auto obj = makeObject();
    set (obj, "setup", setupInfo());
    set (obj, "settings", settings.clone());
    set (obj, "engine", engineInfo.isObject() ? engineInfo.clone() : var());
    set (obj, "engineBusy", engineBusy);
    set (obj, "engineMessage", engineMessage);
    set (obj, "jobs", var (jobs));
    for (auto& e : history)
        set (e, "missing", ! File (e["file"].toString()).existsAsFile());
    set (obj, "history", var (history));
    set (obj, "selectedId", selectedId);
    set (obj, "preview", getPreviewState());
    set (obj, "wrapper", String (getWrapperTypeDescription (wrapperType)));
    set (obj, "lang", isItalian() ? "it" : "en");
   #if JUCE_WINDOWS
    set (obj, "platform", "windows");
   #else
    set (obj, "platform", "mac");
   #endif
    return obj;
}

void BeatGrabProcessor::emit (const String& event, const var& payload)
{
    if (onUiEvent)
        onUiEvent (event, payload);
}

void BeatGrabProcessor::notifyState()
{
    emit ("state", getUiState());
}

//==============================================================================
AudioProcessor* JUCE_CALLTYPE createPluginFilter()
{
    return new BeatGrabProcessor();
}
