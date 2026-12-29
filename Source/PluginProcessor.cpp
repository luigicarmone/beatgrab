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

    const char* const matchedFolder = "Adattati";   // inside the beats folder, never scanned
    const char* const cutFolder = "Tagli";          // same
    const char* const stemFolder = "Stem";          // same
    const char* const stemIds[] = { "vocals", "drums", "bass", "other" };

    File stemsHome()    { return BeatGrabProcessor::getAppDir().getChildFile ("stems-venv"); }
    bool stemsReady()   { return stemsHome().getChildFile ("ready").existsAsFile(); }

    /** Several files of the same length heard as one: the stems left on. */
    struct MixReader : AudioFormatReader
    {
        explicit MixReader (OwnedArray<AudioFormatReader>&& in) : AudioFormatReader (nullptr, "mix"), parts (std::move (in))
        {
            sampleRate = parts[0]->sampleRate;
            bitsPerSample = 32;
            usesFloatingPointData = true;
            numChannels = 2;
            for (auto* p : parts)
                lengthInSamples = jmax (lengthInSamples, p->lengthInSamples);
        }

        bool readSamples (int* const* dest, int channels, int offset, int64 start, int count) override
        {
            for (int c = 0; c < channels; ++c)
                if (dest[c] != nullptr)
                    FloatVectorOperations::clear (reinterpret_cast<float*> (dest[c]) + offset, count);
            part.setSize (2, count, false, false, true);
            for (auto* p : parts)
            {
                p->read (&part, 0, count, start, true, true);
                for (int c = 0; c < jmin (2, channels); ++c)
                    if (dest[c] != nullptr)
                        FloatVectorOperations::add (reinterpret_cast<float*> (dest[c]) + offset, part.getReadPointer (c), count);
            }
            return true;
        }

        OwnedArray<AudioFormatReader> parts;
        AudioBuffer<float> part;
    };

    /** Held around every read-change-write of history.json: another host may have BeatGrab open too.
        (Instances in the same host already take turns, on the message thread.) */
    struct HistoryLock
    {
        HistoryLock()  { held = lock.enter (2000); }
        ~HistoryLock() { if (held) lock.exit(); }
        InterProcessLock lock { "BeatGrab.history" };
        bool held = false;
    };

    // Every BeatGrab in this host, so two of them don't analyse the same new file.
    CriticalSection instancesLock;
    Array<BeatGrabProcessor*> instances;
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
    {
        const ScopedLock sl (instancesLock);
        instances.add (this);
    }

    formatManager.registerBasicFormats();
    readAheadThread.startThread();

    getAppDir().createDirectory();
    loadSettings();
    reloadHistory();

    if (settings["lastVersion"].toString() != JucePlugin_VersionString)
    {
        justUpdated = settings["onboarded"];   // not on a first install
        set (settings, "lastVersion", JucePlugin_VersionString);
        saveSettings();
    }

    if (! history.isEmpty())
        selectedId = history.getReference (0)["id"].toString();

    runCheck();
    checkForUpdate (false);
    loadIgnored();
    syncFolder();
    startTimer (15000);
}

BeatGrabProcessor::~BeatGrabProcessor()
{
    {
        const ScopedLock sl (instancesLock);
        instances.removeFirstMatchingValue (this);
    }

    stopTimer();
    alive->store (false);
    onUiEvent = nullptr;
    for (auto& j : jobs)   // left for the next BeatGrab to pick up
        set (j, "released", true);
    saveQueue();
    fileTask.reset();
    stemsTask.reset();
    gridTask.reset();
    expandTask.reset();
    currentTask.reset();
    utilityTask.reset();
    updateTask.reset();
    matchTask.reset();
    transport.setSource (nullptr);
    readerSource.reset();
    readAheadThread.stopThread (2000);
}

//==============================================================================
void BeatGrabProcessor::prepareToPlay (double sampleRate, int samplesPerBlock)
{
    hostRate = sampleRate;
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
    if (auto* head = getPlayHead())
        if (auto pos = head->getPosition())
        {
            if (auto bpm = pos->getBpm())
                hostBpm.store (*bpm);

            // "Follow FL": the beat plays when the host does, unless the plugin's own player is on.
            if (syncOn.load() && pos->getIsPlaying() && ! transport.isPlaying())
                if (auto ppq = pos->getPpqPosition())
                    if (const SpinLock::ScopedTryLockType lock (syncLock); lock.isLocked() && syncClip != nullptr)
                        syncClip->render (buffer, *ppq, hostBpm.load(), hostRate);
        }

    if (! transport.isPlaying() && buffer.getMagnitude (0, buffer.getNumSamples()) > 0.0f)
        return;

    AudioSourceChannelInfo info (&buffer, 0, buffer.getNumSamples());
    transport.getNextAudioBlock (info);
}

double SyncClip::tempoRatio (double clipBpm, double host)
{
    for (double r : { 1.0, 2.0, 0.5 })
        if (host > 0.0 && std::abs (clipBpm / (host * r) - 1.0) < 0.0005)
            return r;
    return 0.0;
}

void SyncClip::render (AudioBuffer<float>& out, double ppq, double host, double sampleRate) const
{
    const double ratio = tempoRatio (bpm, host);
    const int size = audio.getNumSamples();
    if (ratio == 0.0 || size < 2 || sampleRate <= 0.0)
        return;

    const double beatsPerSample = host * ratio / 60.0 / sampleRate, perBeat = 60.0 / bpm * rate;
    const double fade = 0.002 * bpm / 60.0;   // 2 ms, in beats, where a loop comes round
    for (int i = 0; i < out.getNumSamples(); ++i)
    {
        double beat = ppq * ratio + i * beatsPerSample;
        float gain = 0.85f;
        if (beat < 0.0)
            continue;
        if (loopBeats > 0.0)
        {
            const double in = std::fmod (beat, loopBeats);
            gain *= (float) jmin (1.0, (loopBeats - in) / fade);
            beat = loopStart + in;
        }
        const double at = first * rate + beat * perBeat;
        const int n = (int) at;
        if (n < 0 || n + 1 >= size)
            continue;
        const float x = (float) (at - n);
        for (int c = 0; c < out.getNumChannels(); ++c)
        {
            const float* in = audio.getReadPointer (jmin (c, audio.getNumChannels() - 1));
            out.addSample (c, i, gain * (in[n] + (in[n + 1] - in[n]) * x));
        }
    }
}

AudioProcessorEditor* BeatGrabProcessor::createEditor()
{
    takeQueue();
    return new BeatGrabEditor (*this);
}

void BeatGrabProcessor::getStateInformation (MemoryBlock& dest)
{
    // The project remembers which beat it was built on.
    auto obj = makeObject();
    set (obj, "selectedId", selectedId);
    set (obj, "projectKey", projectKey);
    set (obj, "sync", syncOn.load());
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

    projectKey = obj["projectKey"].toString();
    auto id = obj["selectedId"].toString();
    if (findEntry (id).isObject())
        selectedId = id;
    syncOn = (bool) obj["sync"];
    notifyState();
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

    if (s.hasProperty ("tiktokBrowser"))
    {
        auto b = s["tiktokBrowser"].toString();
        if (b.isEmpty() || StringArray { "chrome", "firefox", "brave", "edge" }.contains (b))
            set (settings, "tiktokBrowser", b);
    }

    if (s.hasProperty ("format"))
    {
        auto f = s["format"].toString();
        if (StringArray { "wav", "wav24", "aiff", "flac", "mp3" }.contains (f))
            set (settings, "format", f);
    }
    for (auto* own : { "nameParts", "loginSites" })
        if (s[own].isArray())
            set (settings, own, s[own]);
    for (auto* own : { "writeTags", "writeLoops", "renameFiles", "autoStems" })
        if (s.hasProperty (own))
            set (settings, own, (bool) s[own]);
    saveSettings();
    notifyState();
}

void BeatGrabProcessor::reloadHistory()
{
    const auto file = getAppDir().getChildFile ("history.json");
    historyTime = file.getLastModificationTime();
    historySize = file.getSize();

    history.clear();
    auto parsed = JSON::parse (file);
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
        tmp.replaceFileIn (file);   // in one step: a reader never finds it missing

    historyTime = file.getLastModificationTime();
    historySize = file.getSize();
}

bool BeatGrabProcessor::hasFile (const String& path) const
{
    for (auto& e : history)
        if (e["file"].toString() == path)
            return true;
    return false;
}

/** Which files are gone. Looked up now and then, not at every UI update: the folder can be on a slow disk. */
bool BeatGrabProcessor::refreshMissing()
{
    std::set<String> now;
    for (auto& e : history)
        if (const auto path = e["file"].toString(); ! File (path).existsAsFile())
            now.insert (path);

    const bool changed = now != missingFiles;
    missingFiles = std::move (now);
    return changed;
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
    const HistoryLock lock;
    reloadHistory();
    for (int i = 0; i < history.size(); ++i)
    {
        if (history.getReference (i)["id"].toString() != entryId)
            continue;

        if (previewId == entryId)
            previewStop();

        File f (history.getReference (i)["file"].toString());
        dropMatch (history.getReference (i), deleteFile);
        if (deleteFile)
            for (auto* id : stemIds)
                if (File s (history.getReference (i)["stems"]["files"][id].toString()); s.existsAsFile())
                    s.moveToTrash();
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
    const HistoryLock lock;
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
        if (changes.hasProperty ("bpm") || changes.hasProperty ("key") || changes.hasProperty ("reset"))
            dropMatch (e, false);   // it was made from the old values
        if (changes.hasProperty ("bpm") || changes.hasProperty ("reset"))
            for (auto* gone : { "grid", "cut" })   // bars belong to a tempo
                e.getDynamicObject()->removeProperty (gone);
        for (auto* own : { "star", "userTags", "note", "licensed", "kind", "cut", "dupOf" })
            if (changes.hasProperty (own))
                set (e, own, changes[own]);
        if (changes.hasProperty ("first") && e["grid"].isObject())
        {
            set (e["grid"], "first", jmax (0.0, (double) changes["first"]));
            set (e["grid"], "user", true);
        }
        if (changes.hasProperty ("reset"))
        {
            // back to the detected values, in the helper's order: page, online database, audio
            const auto text = e["text"], db = e["db"], an = e["analysis"];
            const bool inDb = (bool) db["found"];
            set (e, "bpm", (double) text["bpm"] > 0.0 ? text["bpm"]
                         : inDb && (double) db["bpm"] > 0.0 ? db["bpm"] : an["bpm"]);
            set (e, "key", text["key"].isObject() ? text["key"]
                         : inDb && db["key"].isObject() ? db["key"] : an["key"]);
            set (e, "bpmUser", false);
            set (e, "keyUser", false);
        }
        // Its name says the old values. Files the user made, or already used in a project, are left alone.
        if ((changes.hasProperty ("bpm") || changes.hasProperty ("key") || changes.hasProperty ("reset"))
              && ! (bool) e["local"] && ! (bool) e["used"])
            retagWanted.addIfNotAlreadyThere (entryId);
        break;
    }
    saveHistory();
    runFileTasks();
    notifyState();
}

void BeatGrabProcessor::clearLibrary (bool deleteFiles)
{
    previewStop();
    transport.setSource (nullptr);
    readerSource.reset();
    previewId = {};

    const HistoryLock lock;
    reloadHistory();
    int trashed = 0;
    for (auto& e : history)
    {
        File f (e["file"].toString());
        dropMatch (e, deleteFiles);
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

    toast (deleteFiles ? String::fromUTF8 ("Libreria svuotata, ") + String (trashed) + " file nel Cestino"
                       : String ("Libreria svuotata (i file restano nella cartella)"));
    notifyState();
}

void BeatGrabProcessor::loadIgnored()
{
    ignoredFiles.clear();
    const auto saved = JSON::parse (getAppDir().getChildFile ("ignored.json"));   // keep it alive while reading
    if (auto* arr = saved.getArray())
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

    const auto historyFile = getAppDir().getChildFile ("history.json");
    if (historyFile.getLastModificationTime() != historyTime || historyFile.getSize() != historySize)
        reloadHistory();

    const bool missingChanged = refreshMissing();
    if (fileTask != nullptr)   // a file may be changing name right now
    {
        if (missingChanged)
            notifyState();
        return;
    }

    auto dir = getSettingsOutputDir();
    if (! dir.isDirectory())   // an unplugged disk, for instance
    {
        if (missingChanged)
            notifyState();
        return;
    }

    std::set<String> known;
    for (auto& e : history)
        known.insert (e["file"].toString());
    for (auto& path : ignoredFiles)
        known.insert (path);
    {
        const ScopedLock sl (instancesLock);
        for (auto* other : instances)
            for (auto& j : other->jobs)
                if (j["kind"].toString() == "analyze")
                    known.insert (j["file"].toString());
    }

    bool added = false;
    const auto now = Time::getCurrentTime();
    for (const auto& entry : RangedDirectoryIterator (dir, true, "*.wav;*.mp3;*.aif;*.aiff;*.flac;*.m4a;*.ogg",
                                                      File::findFiles))
    {
        const auto f = entry.getFile();
        const auto path = f.getFullPathName();
        if (f.isAChildOf (dir.getChildFile (matchedFolder)) || f.isAChildOf (dir.getChildFile (cutFolder))
              || f.isAChildOf (dir.getChildFile (stemFolder)))
            continue;
        if (known.count (path) > 0 || f.getFileName().startsWithChar ('.'))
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
        startNextJob();
    if (added || missingChanged)
        notifyState();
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
    if (! setupInfo()["ok"] || engineBusy)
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
    if (engineBusy || updateInstalling || ! getPythonExe().existsAsFile())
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
                toast ("Motore aggiornato (yt-dlp " + ev["ytdlp"].toString() + ")");
            }
            else if (type == "error")
            {
                engineMessage = {};
                toast (ev["message"].toString(), true);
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
void BeatGrabProcessor::timerCallback()
{
    takeQueue();
    syncFolder();
    runFileTasks();
    if (Time::getMillisecondCounter() - lastUpdateCheck > 6u * 3600u * 1000u)
        checkForUpdate (false);
}

void BeatGrabProcessor::checkForUpdate (bool force)
{
    if (updateChecking || updateInstalling || ! setupInfo()["ok"])
        return;

    lastUpdateCheck = Time::getMillisecondCounter();
    updateChecking = true;
    updateError = {};

    StringArray args { "app-check", "--current", JucePlugin_VersionString };
    if (force)
        args.add ("--force");

    updateTask = std::make_unique<HelperTask> (
        helperArgs (args),
        [this, force] (const var& ev)
        {
            const auto type = ev["type"].toString();
            if (type == "app")
                updateInfo = ev;
            else if (type == "notices")
                emit ("notices", getNotices());
            else if (type == "error" && force)   // a silent check that fails (offline) stays silent
                updateError = ev["code"].toString() == "github_busy" ? ev["message"].toString()
                                : String::fromUTF8 ("Non riesco a controllare gli aggiornamenti: verifica la connessione.");
        },
        [this] (int, bool)
        {
            updateChecking = false;
            notifyState();
        });
    updateTask->start();
    if (force)
        notifyState();
}

void BeatGrabProcessor::installUpdate()
{
    if (updateInstalling || updateChecking || ! setupInfo()["ok"])
        return;

    if (currentTask != nullptr || matchTask != nullptr || fileTask != nullptr || stemsTask != nullptr || engineBusy)   // the update replaces packages those are using
    {
        updateError = String::fromUTF8 ("Aspetta la fine dei lavori in corso, poi aggiorna.");
        notifyState();
        return;
    }

    updateInstalling = true;
    updateError = {};
    updateLabel = {};
    updatePct = -1;

    updateTask = std::make_unique<HelperTask> (
        helperArgs ({ "app-update", "--current", JucePlugin_VersionString }),
        [this] (const var& ev)
        {
            const auto type = ev["type"].toString();
            if (type == "stage")         { updateLabel = ev["label"].toString(); updatePct = -1; }
            else if (type == "progress")   updatePct = (int) ev["pct"];
            else if (type == "app")        updateInfo = ev;
            else if (type == "error")      updateError = ev["message"].toString();
            emit ("update", updateState());
        },
        [this] (int code, bool)
        {
            updateInstalling = false;
            if (code != 0 && updateError.isEmpty())
                updateError = String::fromUTF8 ("Aggiornamento interrotto: riprova.");
            startNextJob();   // links added meanwhile
            runCheck();
            notifyState();
        });
    updateTask->start();
    notifyState();
}

void BeatGrabProcessor::dismissUpdateNotice()
{
    if (updateInfo["available"])
    {
        set (settings, "updateDismissed", updateInfo["version"]);
        saveSettings();
        updateError = {};
    }
    justUpdated = false;
    notifyState();
}

var BeatGrabProcessor::getNotices() const
{
    return JSON::parse (getAppDir().getChildFile ("notices.json"))["notices"];
}

void BeatGrabProcessor::closeNotice (const String& noticeId)
{
    Array<var> closed;
    if (auto* list = settings["closedNotices"].getArray())
        closed = *list;

    if (noticeId.isEmpty() || closed.contains (noticeId))
        return;

    closed.add (noticeId);
    set (settings, "closedNotices", closed);
    saveSettings();
    notifyState();
}

var BeatGrabProcessor::updateState() const
{
    auto obj = makeObject();
    set (obj, "current", JucePlugin_VersionString);
    set (obj, "version", updateInfo["version"]);
    set (obj, "page", updateInfo["page"]);
    set (obj, "notes", updateInfo["notes"]);
    set (obj, "available", (bool) updateInfo["available"]);
    set (obj, "restart", (bool) updateInfo["restart"]);
    set (obj, "dismissed", settings["updateDismissed"]);
    set (obj, "justUpdated", justUpdated);
    set (obj, "checking", updateChecking);
    set (obj, "installing", updateInstalling);
    set (obj, "label", updateLabel);
    set (obj, "pct", updatePct);
    set (obj, "error", updateError);
    return obj;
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
    saveQueue();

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
    if (currentTask != nullptr || updateInstalling)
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
        StringArray args { "analyze", "--file", j["file"].toString() };
        if (! analyze)
        {
            args = { "download", "--url", j["url"].toString(),
                     "--out", outDir.getFullPathName(),
                     "--format", j["format"].toString() };
        }

        currentTask = std::make_unique<HelperTask> (
            helperArgs (args),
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

    if (type == "workdir")
    {
        job->setProperty ("workdir", ev["path"]);
    }
    else if (type == "stage")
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

        job->setProperty ("status", "done");
        const bool analyze = job->getProperty ("kind").toString() == "analyze";
        ignoredFiles.removeString (entry["file"].toString());
        {
            const HistoryLock lock;
            reloadHistory();
            if (analyze && hasFile (entry["file"].toString()))   // BeatGrab in another host got there first
                return;
            history.insert (0, entry);
            saveHistory();
        }
        missingFiles.erase (entry["file"].toString());

        if (! analyze)
        {
            selectedId = entry["id"].toString();
            toast ("Pronto: " + entry["title"].toString());
            if ((bool) settings["autoStems"] && stemsReady() && entry["kind"].toString() != "one-shot")
                separate (selectedId);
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
        job->setProperty ("errorCode", ev["code"]);
        notifyState();
    }
}

void BeatGrabProcessor::handleJobDone (const String& jobId, int code, bool cancelled)
{
    if (auto* job = findJob (jobId))
    {
        const auto status = job->getProperty ("status").toString();

        // A cancelled helper is killed before it can remove its own work folder.
        // One that failed stays for a second try, unless it's only a temporary one.
        if (const auto path = job->getProperty ("workdir").toString();
              File::isAbsolutePath (path) && (cancelled || File (path).getParentDirectory().getFileName() != "partial"))
            if (const File dir (path); dir.getFileName().startsWith ("beatgrab_") && dir.isDirectory())
                dir.deleteRecursively();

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

    saveQueue();
    startNextJob();
    notifyState();
}

/** queue.json is shared: every instance keeps its own downloads there, with the time it last looked after them. */
void BeatGrabProcessor::saveQueue()
{
    const HistoryLock lock;
    const auto file = getAppDir().getChildFile ("queue.json");
    Array<var> all;
    const auto saved = JSON::parse (file);
    if (auto* old = saved.getArray())
        for (auto& q : *old)
            if (q["owner"].toString() != queueOwner)
                all.add (q);

    const bool others = ! all.isEmpty();
    for (auto& j : jobs)
    {
        const auto status = j["status"].toString();
        if (j["kind"].toString() == "analyze" || (status != "queued" && status != "running"))
            continue;
        auto q = makeObject();
        for (auto* p : { "url", "format", "title", "uploader", "thumbnail" })
            set (q, p, j[p]);
        set (q, "owner", queueOwner);
        set (q, "seen", (bool) j["released"] ? 0.0 : (double) Time::currentTimeMillis());
        all.add (q);
    }
    if (others || ! all.isEmpty() || file.existsAsFile())
        file.replaceWithText (JSON::toString (var (all), true));
}

void BeatGrabProcessor::takeQueue()
{
    if (! setupInfo()["ok"])
        return;

    int found = 0;
    {
        const HistoryLock lock;
        const auto file = getAppDir().getChildFile ("queue.json");
        Array<var> left;
        const auto saved = JSON::parse (file);
        if (auto* all = saved.getArray())
            for (auto& q : *all)
            {
                const auto age = (double) Time::currentTimeMillis() - (double) q["seen"];
                if (q["owner"].toString() == queueOwner)
                    continue;
                if (age < 60000.0)   // its owner is alive
                {
                    left.add (q);
                    continue;
                }
                auto job = makeObject();
                for (auto* p : { "url", "format", "title", "uploader", "thumbnail" })
                    set (job, p, q[p]);
                set (job, "id", Uuid().toDashedString());
                set (job, "status", "queued");
                set (job, "label", String::fromUTF8 ("In coda…"));
                set (job, "pct", 0);
                set (job, "resumed", true);
                jobs.add (job);
                ++found;
            }
        if (found > 0)
            file.replaceWithText (JSON::toString (var (left), true));
    }

    if (found > 0 || ! jobs.isEmpty())
        saveQueue();
    if (found > 0)
    {
        startNextJob();
        notifyState();
    }
}

//==============================================================================
void BeatGrabProcessor::runFileTasks()
{
    if (fileTask != nullptr || updateInstalling || engineBusy || ! setupInfo()["ok"])
        return;

    StringArray args;
    if (! retagWanted.isEmpty())
    {
        args = { "retag", "--id", retagWanted[0] };
        retagWanted.remove (0);
    }
    else if (relinkWanted != File())
    {
        args = { "relink", "--folder", relinkWanted.getFullPathName() };
        relinkWanted = File();
    }
    else if (! printsDone && currentTask == nullptr)
    {
        printsDone = true;
        bool any = false;
        for (auto& e : history)
            any = any || ! e.hasProperty ("print");
        if (! any)
            return;
        args = { "prints" };
    }
    else
        return;

    const bool asked = args[0] == "relink";
    fileTask = std::make_unique<HelperTask> (
        helperArgs (args),
        [this, asked] (const var& ev)
        {
            const auto type = ev["type"].toString();
            if (type == "retagged" || type == "relinked" || type == "print")
            {
                const HistoryLock lock;
                reloadHistory();
                auto e = findEntry (ev["id"].toString());
                if (! e.isObject())
                    return;
                if (type == "print")
                    set (e, "print", ev["value"]);
                else
                {
                    const auto before = e["file"].toString(), now = ev["file"].toString();
                    for (int i = history.size(); --i >= 0;)   // the folder scan may have listed the moved file as a new one
                        if (auto& other = history.getReference (i); other["file"].toString() == now && other["id"] != e["id"])
                        {
                            if (selectedId == other["id"].toString())
                                selectedId = e["id"].toString();
                            history.remove (i);
                        }
                    set (e, "file", now);
                    if (e["stems"]["source"].toString() == before)
                        set (e["stems"], "source", now);
                    if (previewId == e["id"].toString())
                        previewKey = previewKey.replace (before, now);
                    ignoredFiles.removeString (now);
                }
                saveHistory();
            }
            else if (type == "relink_done")
            {
                const int found = ev["found"], missing = ev["missing"];
                toast ("Ricollegati " + String (found) + " beat" + (missing > 0 ? ", " + String (missing) + " ancora mancanti" : String()));
            }
            else if (type == "error" && asked)
                toast (ev["message"].toString(), true);
        },
        [this] (int, bool)
        {
            auto* finished = fileTask.release();
            MessageManager::callAsync ([finished] { delete finished; });
            saveIgnored();
            refreshMissing();
            runFileTasks();
            notifyState();
        });
    fileTask->start();
}

void BeatGrabProcessor::relink (const File& folder)
{
    relinkWanted = folder;
    toast (String::fromUTF8 ("Cerco i beat in questa cartella…"));
    runFileTasks();
}

void BeatGrabProcessor::toast (const String& text, bool error)
{
    auto obj = makeObject();
    set (obj, "kind", error ? "error" : "ok");
    set (obj, "text", text);
    emit ("toast", obj);
}

bool BeatGrabProcessor::exportLibrary (const File& dest) const
{
    Array<var> beats;
    for (auto& e : history)
    {
        auto copy = e.clone();
        for (auto* here : { "match", "cuts", "stems", "stemsOff", "used", "dupOf" })   // files and facts of this computer
            copy.getDynamicObject()->removeProperty (here);
        beats.add (copy);
    }
    auto out = makeObject();
    set (out, "app", "BeatGrab");
    set (out, "version", JucePlugin_VersionString);
    set (out, "beats", beats);
    return dest.replaceWithText (JSON::toString (out));
}

int BeatGrabProcessor::importLibrary (const File& source)
{
    const auto in = JSON::parse (source);
    auto* beats = in["beats"].getArray();
    if (in["app"].toString() != "BeatGrab" || beats == nullptr)
        return -1;

    int added = 0;
    const HistoryLock lock;
    reloadHistory();
    for (auto& b : *beats)
    {
        if (! b.isObject() || b["id"].toString().isEmpty() || b["title"].toString().isEmpty())
            continue;
        const auto name = b["file"].toString().replaceCharacter ('\\', '/').fromLastOccurrenceOf ("/", false, false);
        var mine;
        for (auto& e : history)
            if (e["id"] == b["id"] || (b["url"].toString().isNotEmpty() && e["url"] == b["url"])
                  || (name.isNotEmpty() && File (e["file"].toString()).getFileName() == name))
                mine = e;

        if (mine.isObject())   // already here: only what's missing is taken
        {
            for (auto* own : { "star", "userTags", "note", "licensed" })
                if (const auto v = mine[own]; v.isVoid() || v == var (false) || v.toString().isEmpty() || (v.isArray() && v.size() == 0))
                    if (b.hasProperty (own))
                        set (mine, own, b[own]);
            continue;
        }
        auto copy = b.clone();
        if (const auto here = getSettingsOutputDir().getChildFile (name); name.isNotEmpty() && ! File::isAbsolutePath (b["file"].toString()))
            set (copy, "file", here.getFullPathName());
        else if (name.isNotEmpty() && ! File (b["file"].toString()).existsAsFile() && here.existsAsFile())
            set (copy, "file", here.getFullPathName());
        history.add (copy);
        ++added;
    }
    saveHistory();
    refreshMissing();
    notifyState();
    return added;
}

var BeatGrabProcessor::diagnostics() const
{
    auto obj = makeObject();
    set (obj, "version", JucePlugin_VersionString);
    set (obj, "system", SystemStats::getOperatingSystemName() + (SystemStats::isOperatingSystem64Bit() ? " 64 bit, " : ", ") + SystemStats::getCpuModel());
    set (obj, "host", PluginHostType().getHostDescription());
    set (obj, "wrapper", String (getWrapperTypeDescription (wrapperType)));
    set (obj, "engine", engineInfo);
    set (obj, "stems", stemsReady());
    set (obj, "format", settings["format"]);
    set (obj, "beats", history.size());

    FileInputStream log (getAppDir().getChildFile ("helper.log"));
    if (log.openedOk())
    {
        log.setPosition (jmax ((int64) 0, log.getTotalLength() - 200000));
        MemoryBlock tail;
        log.readIntoMemoryBlock (tail);
        set (obj, "log", String::fromUTF8 (static_cast<const char*> (tail.getData()), (int) tail.getSize()));
    }
    return obj;
}

//==============================================================================
var BeatGrabProcessor::stemsOf (const var& entry)
{
    const auto stems = entry["stems"];
    if (! stems.isObject() || stems["source"].toString() != activeFile (entry).getFullPathName())
        return {};
    for (auto* id : stemIds)
        if (! File (stems["files"][id].toString()).existsAsFile())
            return {};
    return stems;
}

Array<File> BeatGrabProcessor::audibleFiles (const var& entry)
{
    Array<File> on;
    const auto stems = stemsOf (entry);
    if (const auto* off = entry["stemsOff"].getArray(); stems.isObject() && off != nullptr && ! off->isEmpty())
        for (auto* id : stemIds)
            if (! off->contains (var (id)))
                on.add (File (stems["files"][id].toString()));
    if (on.isEmpty())
        on.add (activeFile (entry));
    return on;
}

String BeatGrabProcessor::stemNames (const var& entry, bool italian)
{
    StringArray names;
    if (const auto files = audibleFiles (entry); files[0] != activeFile (entry))
    {
        const char* const it[] = { "Voce", "Batteria", "Basso", "Melodia" };
        const char* const en[] = { "Vocals", "Drums", "Bass", "Melody" };
        for (int i = 0; i < 4; ++i)
            if (files.contains (File (entry["stems"]["files"][stemIds[i]].toString())))
                names.add (italian ? it[i] : en[i]);
    }
    return names.joinIntoString (" + ");
}

String BeatGrabProcessor::keyOf (const Array<File>& files)
{
    StringArray paths;
    for (auto& f : files)
        paths.add (f.getFullPathName());
    return paths.joinIntoString ("\n");
}

AudioFormatReader* BeatGrabProcessor::openFiles (AudioFormatManager& formats, const Array<File>& files)
{
    if (files.size() == 1)
        return formats.createReaderFor (files[0]);
    OwnedArray<AudioFormatReader> parts;
    for (auto& f : files)
    {
        auto* r = formats.createReaderFor (f);
        if (r == nullptr)
            return nullptr;
        parts.add (r);
    }
    return parts.isEmpty() ? nullptr : new MixReader (std::move (parts));
}

void BeatGrabProcessor::setStemsOff (const String& entryId, const var& names)
{
    const HistoryLock lock;
    reloadHistory();
    auto e = findEntry (entryId);
    if (! e.isObject() || ! names.isArray() || names.size() > 3)   // at least one stays on
        return;

    const bool live = previewId == entryId && transport.isPlaying(), looping = previewLooping;
    const double at = transport.getCurrentPosition();
    set (e, "stemsOff", names);
    saveHistory();
    if (live && looping)
        previewLoop (entryId);
    else if (live)
        previewToggle (entryId);
    if (live && transport.isPlaying())
        transport.setPosition (at);   // same spot, other instruments
    notifyState();
}

void BeatGrabProcessor::installStems()
{
    if (stemsTask != nullptr || updateInstalling || engineBusy || ! setupInfo()["ok"])
        return;

    stemsInstalling = true;
    stemsError = {};
    stemsTask = std::make_unique<HelperTask> (
        helperArgs ({ "stems-install" }),
        [this] (const var& ev)
        {
            if (ev["type"].toString() == "stage")
                stemsLabel = ev["label"].toString();
            else if (ev["type"].toString() == "error")
                stemsError = ev["message"].toString();
            emit ("stems", stemsState());
        },
        [this] (int code, bool)
        {
            if (code != 0 && stemsError.isEmpty())
                stemsError = String::fromUTF8 ("Non sono riuscito a preparare il motore per gli stem: riprova.");
            stemsInstalling = false;
            stemsLabel = {};
            auto* finished = stemsTask.release();
            MessageManager::callAsync ([finished] { delete finished; });
            notifyState();
        });
    stemsTask->start();
    notifyState();
}

void BeatGrabProcessor::separate (const String& entryId)
{
    const auto entry = findEntry (entryId);
    const auto source = activeFile (entry);
    if (stemsTask != nullptr || updateInstalling || ! stemsReady() || ! source.existsAsFile())
        return;

    stemsId = entryId;
    stemsError = {};
    stemsPct = -1;
    auto args = helperArgs ({ "stems", "--file", source.getFullPathName(),
                              "--out", getSettingsOutputDir().getChildFile (stemFolder).getFullPathName(),
                              "--ffmpeg", engineInfo["ffmpeg"].toString() });
   #if JUCE_WINDOWS
    args.set (0, stemsHome().getChildFile ("Scripts/python.exe").getFullPathName());
   #else
    args.set (0, stemsHome().getChildFile ("bin/python").getFullPathName());
   #endif
    stemsTask = std::make_unique<HelperTask> (
        args,
        [this, entryId, source] (const var& ev)
        {
            const auto type = ev["type"].toString();
            if (type == "stage")          stemsLabel = ev["label"].toString();
            else if (type == "progress")  stemsPct = ev["pct"];
            else if (type == "error")     stemsError = ev["message"].toString();
            else if (type == "stems")
            {
                const HistoryLock lock;
                reloadHistory();
                if (auto e = findEntry (entryId); e.isObject())
                {
                    auto stems = makeObject();
                    set (stems, "source", source.getFullPathName());
                    set (stems, "files", ev["files"]);
                    set (stems, "peaks", ev["peaks"]);
                    set (e, "stems", stems);
                    set (e, "stemsOff", Array<var>());
                    saveHistory();
                }
            }
            emit ("stems", stemsState());
        },
        [this] (int code, bool cancelled)
        {
            if (code != 0 && ! cancelled && stemsError.isEmpty())
                stemsError = String::fromUTF8 ("Non sono riuscito a separare la traccia: riprova.");
            stemsLabel = {};
            auto* finished = stemsTask.release();
            MessageManager::callAsync ([finished] { delete finished; });
            notifyState();
        });
    stemsTask->start();
    notifyState();
}

void BeatGrabProcessor::cancelStems()
{
    if (stemsTask != nullptr && ! stemsInstalling)
        stemsTask->cancel();
}

var BeatGrabProcessor::stemsState() const
{
    auto obj = makeObject();
    set (obj, "installed", stemsReady());
    set (obj, "installing", stemsInstalling);
    set (obj, "running", stemsTask != nullptr && ! stemsInstalling);
    set (obj, "id", stemsId);
    set (obj, "label", stemsLabel);
    set (obj, "pct", stemsPct);
    set (obj, "error", stemsError);
    return obj;
}

void BeatGrabProcessor::markUsed (const String& entryId)
{
    const HistoryLock lock;
    reloadHistory();
    if (auto e = findEntry (entryId); e.isObject() && ! (bool) e["used"])
    {
        set (e, "used", true);
        saveHistory();
    }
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
    saveQueue();
    notifyState();
}

//==============================================================================
File BeatGrabProcessor::activeFile (const var& entry)
{
    auto m = entry["match"];
    if (m.isObject() && (bool) m["on"])
        if (File f (m["file"].toString()); f.existsAsFile())
            return f;
    return File (entry["file"].toString());
}

void BeatGrabProcessor::dropMatch (const var& entry, bool deleteFile)
{
    auto m = entry["match"];
    if (! m.isObject())
        return;
    if (previewId == entry["id"].toString())
        previewStop();
    // The copy may be in use in a project, so it is only trashed when asked to delete files.
    if (File f (m["file"].toString()); deleteFile && f.existsAsFile())
        f.moveToTrash();
    entry.getDynamicObject()->removeProperty ("match");
}

void BeatGrabProcessor::matchEntry (const String& entryId, double bpm, int semitones, const var& key)
{
    auto entry = findEntry (entryId);
    const double from = entry["bpm"];
    if (matchTask != nullptr || updateInstalling || engineBusy || ! entry.isObject() || from <= 0.0 || bpm <= 0.0)
        return;

    matchId = entryId;
    matchError = matchErrorCode = {};
    const auto source = entry["file"].toString();

    matchTask = std::make_unique<HelperTask> (
        helperArgs ({ "match", "--file", source,
                      "--out", getSettingsOutputDir().getChildFile (matchedFolder).getFullPathName(),
                      "--from-bpm", String (from), "--to-bpm", String (bpm),
                      "--semitones=" + String (semitones), "--key", key["key"].toString() }),
        [this, entryId, from, bpm, semitones, key] (const var& ev)
        {
            const auto type = ev["type"].toString();
            if (type == "error")
            {
                matchError = ev["message"].toString();
                matchErrorCode = ev["code"].toString();
            }
            else if (type == "matched")
            {
                const HistoryLock lock;
                reloadHistory();
                auto e = findEntry (entryId);
                if (! e.isObject() || std::abs ((double) e["bpm"] - from) > 0.01)   // removed or corrected meanwhile
                    return;
                auto m = makeObject();
                set (m, "file", ev["file"]);
                set (m, "bpm", ev["bpm"]);
                set (m, "target", bpm);
                set (m, "semitones", semitones);
                set (m, "key", key);
                set (m, "on", false);
                set (e, "match", m);
                saveHistory();
                setMatchOn (entryId, true);
            }
        },
        [this] (int code, bool)
        {
            if (code != 0 && matchError.isEmpty())   // argparse: an older helper doesn't know this command
                matchError = code == 2 ? String::fromUTF8 ("Il motore installato è di una versione precedente: reinstalla BeatGrab.")
                                       : String::fromUTF8 ("Non sono riuscito ad adattare la traccia: riprova.");
            auto* finished = matchTask.release();   // we're inside its callback
            MessageManager::callAsync ([finished] { delete finished; });
            notifyState();
        });
    matchTask->start();
    notifyState();
}

void BeatGrabProcessor::setMatchOn (const String& entryId, bool on)
{
    const HistoryLock lock;
    reloadHistory();   // saving an old copy would drop beats another instance added
    auto entry = findEntry (entryId);
    if (! entry["match"].isObject())
        return;

    // Switching while it plays keeps the same spot in the music.
    if (previewLooping && previewId == entryId)
        previewStop();   // the loop was cut from the other version
    const bool live = previewId == entryId && transport.isPlaying();
    const double fraction = live && previewLength > 0 ? transport.getCurrentPosition() / previewLength : 0.0;

    set (entry["match"], "on", on);
    saveHistory();
    if (live)
        previewSeek (entryId, fraction);
    notifyState();
}

//==============================================================================
void BeatGrabProcessor::findGrid (const String& entryId)
{
    const auto entry = findEntry (entryId);
    const double bpm = entry["bpm"];
    if (! entry.isObject() || bpm <= 0.0 || ! setupInfo()["ok"])
        return;
    if (gridTask != nullptr || updateInstalling || engineBusy)
    {
        if (gridTask == nullptr || gridId != entryId)
            gridWanted = entryId;
        return;
    }

    gridId = entryId;
    gridError = {};
    gridTask = std::make_unique<HelperTask> (
        helperArgs ({ "grid", "--file", entry["file"].toString(), "--bpm", String (bpm) }),
        [this, entryId, bpm] (const var& ev)
        {
            if (ev["type"].toString() == "error")
                gridError = ev["message"].toString();
            if (ev["type"].toString() != "grid")
                return;
            if (! ev["grid"].isObject())
            {
                gridError = String::fromUTF8 ("È più corto di una battuta: non c'è niente da tagliare.");
                return;
            }
            const HistoryLock lock;
            reloadHistory();
            auto e = findEntry (entryId);
            if (! e.isObject() || std::abs ((double) e["bpm"] - bpm) > 0.01)   // corrected meanwhile
                return;
            set (e, "grid", ev["grid"]);
            saveHistory();
        },
        [this] (int code, bool)
        {
            if (code != 0 && gridError.isEmpty())
                gridError = String::fromUTF8 ("Non sono riuscito a trovare le battute: riprova.");
            auto* finished = gridTask.release();   // we're inside its callback
            MessageManager::callAsync ([finished] { delete finished; });
            notifyState();
        });
    gridTask->start();
    notifyState();
}

BeatGrabProcessor::Cut BeatGrabProcessor::cutOf (const var& entry)
{
    Cut cut;
    const auto grid = entry["grid"], wanted = entry["cut"], m = entry["match"];
    const double own = entry["bpm"];
    if (! grid.isObject() || own <= 0.0)
        return cut;

    // Everything is stored in the original's time; the matched copy runs at another speed.
    const bool matched = activeFile (entry) != File (entry["file"].toString());
    cut.bpm = matched ? (double) m["bpm"] : own;
    const double bar = 240.0 / cut.bpm, first = (double) grid["first"] * own / cut.bpm;

    if ((int) wanted["len"] > 0)
    {
        cut.any = cut.bars = true;
        cut.from = jmax (1, (int) wanted["start"]);
        cut.count = (int) wanted["len"];
        cut.start = first + (cut.from - 1) * bar;
        cut.end = cut.start + cut.count * bar;
    }
    else if ((wanted.hasProperty ("align") ? (bool) wanted["align"] : (bool) grid["empty"]) && first > 0.004)
    {
        cut.any = true;
        cut.start = first;   // to the end of the file
    }
    return cut;
}

bool BeatGrabProcessor::renderCut (AudioFormatReader& in, const Cut& cut, const File& dest, bool loopData)
{
    auto* reader = &in;
    const double sr = reader->sampleRate;
    if (sr <= 0)
        return false;

    const auto from = jlimit ((int64) 0, reader->lengthInSamples, (int64) std::llround (cut.start * sr));
    const auto length = cut.bars ? (int64) std::llround (cut.end * sr) - (int64) std::llround (cut.start * sr)
                                 : reader->lengthInSamples - from;
    if (length < 64 || length > (int64) (sr * 3600))
        return false;

    AudioBuffer<float> audio ((int) reader->numChannels, (int) length);
    audio.clear();
    // Past the end of the file the last bar is completed with silence: a loop has to be whole.
    if (! reader->read (&audio, 0, (int) jmin (length, reader->lengthInSamples - from), from, true, true))
        return false;
    if (cut.bars)
        audio.applyGainRamp ((int) length - jmin ((int) length, roundToInt (sr * 0.002)), jmin ((int) length, roundToInt (sr * 0.002)), 1.0f, 0.0f);

    auto options = AudioFormatWriterOptions{}.withSampleRate (sr).withNumChannels (audio.getNumChannels()).withBitsPerSample (24);
    if (cut.bars && loopData)
        options = options.withMetadata (WavAudioFormat::acidStretch, "1")
                         .withMetadata (WavAudioFormat::acidBeats, String (cut.count * 4))
                         .withMetadata (WavAudioFormat::acidNumerator, "4")
                         .withMetadata (WavAudioFormat::acidDenominator, "4")
                         .withMetadata (WavAudioFormat::acidTempo, String (cut.bpm))
                         .withMetadata ("NumSampleLoops", "1")
                         .withMetadata ("MidiUnityNote", "60")
                         .withMetadata ("SamplePeriod", String (roundToInt (1.0e9 / sr)))
                         .withMetadata ("Loop0Type", "0")
                         .withMetadata ("Loop0Start", "0")
                         .withMetadata ("Loop0End", String (length - 1));

    dest.getParentDirectory().createDirectory();
    TemporaryFile temp (dest);
    {
        std::unique_ptr<OutputStream> stream (temp.getFile().createOutputStream());
        if (stream == nullptr)
            return false;
        auto writer = WavAudioFormat().createWriterFor (stream, options);
        if (writer == nullptr || ! writer->writeFromAudioSampleBuffer (audio, 0, (int) length))
            return false;
    }
    return temp.overwriteTargetFileWithTemporary();
}

File BeatGrabProcessor::fileToDrag (const String& entryId)
{
    const auto entry = findEntry (entryId);
    const auto source = activeFile (entry);
    const auto cut = cutOf (entry);
    const auto files = audibleFiles (entry);
    if ((! cut.any && files[0] == source) || ! source.existsAsFile())
        return source;

    // The same cut is written once: the file may already be in a project.
    const auto stems = stemNames (entry, isItalian());
    const bool loopData = ! settings.hasProperty ("writeLoops") || (bool) settings["writeLoops"];
    const auto key = source.getFileName() + "|" + String (cut.start, 4) + "|" + String (cut.end, 4)
                       + (stems.isEmpty() ? String() : "|" + stems) + (loopData ? "" : "|plain");
    if (const File done (entry["cuts"][Identifier (String::toHexString (key.hashCode64()))].toString()); done.existsAsFile())
        return done;

    const auto label = (stems.isEmpty() ? String() : " (" + stems + ")")
                       + (cut.bars ? " (battute " + String (cut.from) + "-" + String (cut.from + cut.count - 1) + ")"
                          : cut.any ? String (" (dal primo battere)") : String());
    const auto dest = getSettingsOutputDir().getChildFile (cutFolder)
                        .getChildFile (source.getFileNameWithoutExtension() + label + ".wav").getNonexistentSibling();
    const std::unique_ptr<AudioFormatReader> reader (openFiles (formatManager, files));
    if (reader == nullptr || ! renderCut (*reader, cut, dest, loopData))
    {
        toast (String::fromUTF8 ("Non sono riuscito a tagliare il file: trascino quello intero."), true);
        return source;
    }

    const HistoryLock lock;
    reloadHistory();
    if (auto e = findEntry (entryId); e.isObject())
    {
        if (! e["cuts"].isObject())
            set (e, "cuts", makeObject());
        set (e["cuts"], Identifier (String::toHexString (key.hashCode64())), dest.getFullPathName());
        saveHistory();
    }
    return dest;
}

var BeatGrabProcessor::peaks (const String& entryId, double from, double to, int count)
{
    Array<var> out;
    std::unique_ptr<AudioFormatReader> reader (formatManager.createReaderFor (File (findEntry (entryId)["file"].toString())));
    count = jlimit (1, 2000, count);
    if (reader == nullptr || to <= from || to - from > 600.0)
        return out;

    const double sr = reader->sampleRate;
    const auto first = (int64) (from * sr);
    AudioBuffer<float> audio (1, (int) ((to - from) * sr) + 1);
    reader->read (&audio, 0, audio.getNumSamples(), first, true, false);
    for (int i = 0; i < count; ++i)
    {
        const int a = (int) ((int64) i * audio.getNumSamples() / count), b = (int) ((int64) (i + 1) * audio.getNumSamples() / count);
        out.add (std::round (audio.getMagnitude (0, a, jmax (1, b - a)) * 1000.0) / 1000.0);
    }
    return out;
}

//==============================================================================
void BeatGrabProcessor::setSync (bool on)
{
    syncOn = on;
    notifyState();
}

String BeatGrabProcessor::syncState() const
{
    if (! syncOn.load())
        return "off";
    const auto e = getSelectedEntry();
    if (! e.isObject() || (double) e["bpm"] <= 0.0 || e["kind"].toString() == "one-shot")
        return "none";
    if (! e["grid"].isObject())
        return gridTask != nullptr ? "loading" : "nogrid";
    if (hostBpm.load() > 0.0 && SyncClip::tempoRatio (cutOf (e).bpm, hostBpm.load()) == 0.0)
        return "tempo";
    return syncWanted.isNotEmpty() ? "loading" : "ready";
}

/** Keeps the in-memory clip in step with the selected beat, its version and its cut. */
void BeatGrabProcessor::refreshSync()
{
    auto swapIn = [this] (std::shared_ptr<SyncClip> next)
    {
        const SpinLock::ScopedLockType lock (syncLock);
        std::swap (syncClip, next);
        return next;   // the old one is freed by the caller, here on the message thread
    };

    const auto e = getSelectedEntry();
    const auto file = activeFile (e);
    if (syncOn.load() && e.isObject() && ! e["grid"].isObject() && e["kind"].toString() != "one-shot"
          && file.existsAsFile() && ! (gridId == e["id"].toString() && gridError.isNotEmpty()))
        findGrid (e["id"].toString());   // another beat was picked while following
    if (! syncOn.load() || ! e["grid"].isObject() || (double) e["bpm"] <= 0.0 || ! file.existsAsFile())
    {
        syncWanted = {};
        if (syncClip != nullptr)
            swapIn (nullptr);
        return;
    }

    const auto cut = cutOf (e);
    const double first = (double) e["grid"]["first"] * (double) e["bpm"] / cut.bpm;
    const auto files = audibleFiles (e);
    const auto path = keyOf (files);
    auto place = [cut, first] (SyncClip& c)
    {
        c.bpm = cut.bpm;
        c.first = first;
        c.loopStart = cut.bars ? (cut.from - 1) * 4.0 : 0.0;
        c.loopBeats = cut.bars ? cut.count * 4.0 : 0.0;
    };

    if (syncClip != nullptr && syncClip->key == path)
    {
        const SpinLock::ScopedLockType lock (syncLock);
        place (*syncClip);
        return;
    }
    if (syncWanted == path)
        return;

    syncWanted = path;
    swapIn (nullptr);
    auto flag = alive;
    Thread::launch ([this, flag, files, path]
    {
        AudioFormatManager formats;
        formats.registerBasicFormats();
        auto clip = std::make_shared<SyncClip>();
        if (std::unique_ptr<AudioFormatReader> reader { openFiles (formats, files) }; reader != nullptr)
        {
            const auto length = (int) jmin (reader->lengthInSamples, (int64) (reader->sampleRate * 600));
            clip->key = path;
            clip->rate = reader->sampleRate;
            clip->audio.setSize (jmin (2, (int) reader->numChannels), length);
            reader->read (&clip->audio, 0, length, 0, true, true);
        }
        MessageManager::callAsync ([this, flag, clip, path]
        {
            if (! flag->load() || syncWanted != path)
                return;
            syncWanted = {};
            if (clip->key.isEmpty())
                return;
            {
                const SpinLock::ScopedLockType lock (syncLock);
                syncClip = clip;
            }
            notifyState();   // places the bars, then tells the UI
        });
    });
}

void BeatGrabProcessor::expandUrl (const String& url)
{
    if (expandTask != nullptr || updateInstalling)
        return;

    auto heard = std::make_shared<bool> (false);
    auto fail = [this] (const String& message)
    {
        auto obj = makeObject();
        set (obj, "error", message);
        emit ("playlist", obj);
    };
    expandTask = std::make_unique<HelperTask> (
        helperArgs ({ "expand", "--url", url }),
        [this, heard, fail] (const var& ev)
        {
            const auto type = ev["type"].toString();
            *heard = *heard || type == "playlist" || type == "error";
            if (type == "playlist")
                emit ("playlist", ev);
            else if (type == "error")
                fail (ev["message"].toString());
        },
        [this, heard, fail] (int, bool)
        {
            if (! *heard)
                fail (String::fromUTF8 ("Non sono riuscito a leggere la playlist: riprova."));
            auto* finished = expandTask.release();
            MessageManager::callAsync ([finished] { delete finished; });
        });
    expandTask->start();
}

//==============================================================================
bool BeatGrabProcessor::openPreview (const Array<File>& files, bool loop)
{
    transport.stop();
    transport.setSource (nullptr);
    readerSource.reset();
    previewId = {};
    previewLength = previewOffset = previewWhole = 0;
    previewLooping = loop;

    auto* reader = openFiles (formatManager, files);
    if (reader == nullptr)
        return false;

    const double sr = reader->sampleRate;
    previewLength = previewWhole = (double) reader->lengthInSamples / sr;
    readerSource = std::make_unique<AudioFormatReaderSource> (reader, true);
    readerSource->setLooping (loop);
    transport.setSource (readerSource.get(), 32768, &readAheadThread, sr, 2);
    transport.setGain (0.85f);
    return true;
}

void BeatGrabProcessor::previewLoop (const String& entryId)
{
    const auto entry = findEntry (entryId);
    const auto cut = cutOf (entry);
    if (! cut.bars)
        return previewToggle (entryId);

    const double whole = (double) entry["analysis"]["duration"] * (double) entry["bpm"] / cut.bpm;
    const auto f = fileToDrag (entryId);   // what you hear is the file you'll drag
    if (previewLooping && previewId == entryId && previewKey == f.getFullPathName() && transport.isPlaying())
    {
        previewStop();
        return;
    }
    if (openPreview ({ f }, true))
    {
        previewId = entryId;
        previewKey = f.getFullPathName();
        previewOffset = cut.start;
        previewWhole = jmax (whole, cut.end);
        transport.start();
    }
    emit ("preview", getPreviewState());
}

void BeatGrabProcessor::previewToggle (const String& entryId)
{
    const auto files = audibleFiles (findEntry (entryId));
    const auto wanted = keyOf (files);
    if (previewLooping && previewId == entryId && transport.isPlaying())
        transport.stop();
    else if (previewId != entryId || readerSource == nullptr || previewKey != wanted)
    {
        if (openPreview (files, false))
        {
            previewId = entryId;
            previewKey = wanted;
            transport.start();
        }
        else
        {
            toast (String::fromUTF8 ("File non trovato: è stato spostato o eliminato?"), true);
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
    const auto files = audibleFiles (findEntry (entryId));
    if (previewLooping)
        openPreview (files, false);
    if (previewId != entryId || previewKey != keyOf (files))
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
    set (obj, "position", previewOffset + transport.getCurrentPosition());
    set (obj, "length", previewWhole);
    set (obj, "loop", previewLooping);
    set (obj, "loopStart", previewOffset);
    set (obj, "loopLength", previewLength);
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
    set (obj, "update", updateState());
    set (obj, "jobs", var (jobs));
    // The list needs a few fields per beat; descriptions and waveforms go only with the selected one.
    Array<var> list;
    list.ensureStorageAllocated (history.size());
    for (auto& e : history)
    {
        auto item = makeObject();
        const bool full = e["id"].toString() == selectedId;
        if (auto* from = e.getDynamicObject())
            for (auto& p : from->getProperties())
                if (p.name != Identifier ("print")
                      && (full || ! StringArray { "description", "analysis", "stems", "cuts" }.contains (p.name.toString())))
                    set (item, p.name, p.value);
        if (full)
            set (item, "stemsReady", stemsOf (e).isObject());
        if (! full)
        {
            auto brief = makeObject();
            set (brief, "duration", e["analysis"]["duration"]);
            set (item, "analysis", brief);
        }
        const auto path = e["file"].toString();
        set (item, "missing", full ? ! File (path).existsAsFile() : missingFiles.count (path) > 0);
        list.add (item);
    }
    set (obj, "history", var (list));
    set (obj, "selectedId", selectedId);
    set (obj, "hostBpm", hostBpm.load());
    set (obj, "projectKey", projectKey);
    set (obj, "sync", syncState());
    auto grid = makeObject();
    set (grid, "id", gridId);
    set (grid, "running", gridTask != nullptr);
    set (grid, "error", gridError);
    set (obj, "grid", grid);
    set (obj, "stems", stemsState());
    set (obj, "filesBusy", fileTask != nullptr);
    auto match = makeObject();
    set (match, "id", matchId);
    set (match, "running", matchTask != nullptr);
    set (match, "error", matchError);
    set (match, "code", matchErrorCode);
    set (obj, "match", match);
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
    if (gridWanted.isNotEmpty() && gridTask == nullptr && ! engineBusy && ! updateInstalling)
        findGrid (std::exchange (gridWanted, String()));
    refreshSync();
    emit ("state", getUiState());
}

//==============================================================================
AudioProcessor* JUCE_CALLTYPE createPluginFilter()
{
    return new BeatGrabProcessor();
}
