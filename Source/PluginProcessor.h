#pragma once

#include <juce_audio_utils/juce_audio_utils.h>
#include <set>
#include "HelperTask.h"

/** The selected beat, in memory, played on the host's own clock ("Follow FL"). */
struct SyncClip
{
    juce::String key;
    juce::AudioBuffer<float> audio;
    double rate = 44100.0, bpm = 0.0, first = 0.0;   // first: seconds where bar 1 starts
    double loopStart = 0.0, loopBeats = 0.0;         // in beats from bar 1; loopBeats 0 = whole track

    /** Adds one block. ppq: host position in quarter notes at its first sample. Silent if the tempos don't meet. */
    void render (juce::AudioBuffer<float>& out, double ppq, double hostBpm, double hostRate) const;
    /** 1, 2 or 0.5 when the clip can run on the host's tempo, otherwise 0. */
    static double tempoRatio (double clipBpm, double hostBpm);
};

/** Owns the beat library (shared on disk between instances), the download
    queue and a small preview player whose audio goes to the plugin output. */
class BeatGrabProcessor : public juce::AudioProcessor,
                          private juce::Timer
{
public:
    BeatGrabProcessor();
    ~BeatGrabProcessor() override;

    //==============================================================================
    void prepareToPlay (double sampleRate, int samplesPerBlock) override;
    void releaseResources() override;
    bool isBusesLayoutSupported (const BusesLayout&) const override;
    void processBlock (juce::AudioBuffer<float>&, juce::MidiBuffer&) override;

    juce::AudioProcessorEditor* createEditor() override;
    bool hasEditor() const override { return true; }

    const juce::String getName() const override { return "BeatGrab"; }
    bool acceptsMidi() const override { return true; }
    bool producesMidi() const override { return false; }
    bool isMidiEffect() const override { return false; }
    double getTailLengthSeconds() const override { return 0.0; }

    int getNumPrograms() override { return 1; }
    int getCurrentProgram() override { return 0; }
    void setCurrentProgram (int) override {}
    const juce::String getProgramName (int) override { return {}; }
    void changeProgramName (int, const juce::String&) override {}

    void getStateInformation (juce::MemoryBlock&) override;
    void setStateInformation (const void*, int) override;

    //==============================================================================
    // Everything below is called on the message thread.

    /** The editor sets this to forward events ("state", "job", "preview", "notices", "toast") to the UI. */
    std::function<void (const juce::String& event, const juce::var& payload)> onUiEvent;

    juce::var getUiState();
    juce::String addUrl (const juce::String& url);          // returns an error message, or empty
    void dismissJob (const juce::String& jobId);
    void selectEntry (const juce::String& entryId);
    void removeEntry (const juce::String& entryId, bool deleteFile);
    void clearLibrary (bool deleteFiles);
    void syncFolder();   // adds audio files found in the beats folder
    void updateEntry (const juce::String& entryId, const juce::var& changes);   // manual BPM / key
    void setSettings (const juce::var& settings);
    void takeQueue();   // downloads left halfway by a BeatGrab that is gone
    void updateEngine();
    void runCheck();
    void checkForUpdate (bool force);   // newer BeatGrab on GitHub?
    void installUpdate();
    void dismissUpdateNotice();
    juce::var getNotices() const;       // announcements left on disk by the helper
    void closeNotice (const juce::String& noticeId);

    juce::var findEntry (const juce::String& entryId) const;
    juce::var getSelectedEntry() const { return findEntry (selectedId); }
    juce::File getSettingsOutputDir() const;
    bool isItalian() const;   // effective UI language (settings "lang": auto / it / en)

    // match a beat to the project (a stretched copy; the original stays as it is)
    void matchEntry (const juce::String& entryId, double bpm, int semitones, const juce::var& key);
    void setMatchOn (const juce::String& entryId, bool on);
    void setProjectKey (const juce::String& key) { projectKey = key; notifyState(); }
    double getHostBpm() const { return hostBpm.load(); }
    static juce::File activeFile (const juce::var& entry);   // the matched copy when it's in use

    // bars and cuts
    void findGrid (const juce::String& entryId);             // asks the helper where the bars are
    juce::File fileToDrag (const juce::String& entryId);     // renders the chosen bars when there's a cut
    struct Cut { bool any = false, bars = false; double start = 0, end = 0, bpm = 0; int from = 0, count = 0; };
    static Cut cutOf (const juce::var& entry);               // seconds in the active file
    static bool renderCut (juce::AudioFormatReader&, const Cut&, const juce::File& dest, bool loopData);
    static juce::Array<juce::File> audibleFiles (const juce::var& entry);   // the active file, or the stems left on
    static juce::String stemNames (const juce::var& entry, bool italian);   // "Batteria + Basso", empty when all are on
    void markUsed (const juce::String& entryId);             // dragged into a project: its file keeps its name
    void setSync (bool on);
    juce::String syncState() const;                          // off, none, nogrid, loading, tempo, ready
    juce::var peaks (const juce::String& entryId, double from, double to, int count);   // original file, seconds
    void expandUrl (const juce::String& url);                // a playlist's tracks, sent as "playlist"

    // stems
    void installStems();
    void separate (const juce::String& entryId);
    void cancelStems();
    void setStemsOff (const juce::String& entryId, const juce::var& names);
    static juce::var stemsOf (const juce::var& entry);       // only when made from the active file

    // library in and out
    bool exportLibrary (const juce::File& dest) const;
    int importLibrary (const juce::File& source);            // how many were added, -1 when it isn't a library
    void relink (const juce::File& folder);
    juce::var diagnostics() const;                           // the page removes links and names before copying

    // preview
    void previewToggle (const juce::String& entryId);
    void previewLoop (const juce::String& entryId);          // the chosen bars, round and round
    void previewSeek (const juce::String& entryId, double fraction);
    void previewStop();
    juce::var getPreviewState();

    static juce::File getAppDir();
    static juce::File getPythonExe();
    static juce::File getHelperScript();

private:
    void timerCallback() override;
    juce::var updateState() const;
    void loadIgnored();
    void saveIgnored();
    juce::StringArray ignoredFiles;   // removed from the library on purpose: sync skips them
    void loadSettings();
    void saveSettings();
    void reloadHistory();
    void saveHistory();
    bool hasFile (const juce::String& path) const;
    bool refreshMissing();   // true when something changed
    void startNextJob();
    void saveQueue();                        // downloads survive a closed host: queue.json
    void runFileTasks();                     // renames, sound prints, moved files: one at a time
    juce::var stemsState() const;
    void toast (const juce::String& text, bool error = false);
    static juce::AudioFormatReader* openFiles (juce::AudioFormatManager&, const juce::Array<juce::File>&);
    static juce::String keyOf (const juce::Array<juce::File>&);
    void handleJobEvent (const juce::String& jobId, const juce::var& ev);
    void handleJobDone (const juce::String& jobId, int code, bool cancelled);
    juce::DynamicObject* findJob (const juce::String& jobId);
    juce::var setupInfo() const;
    void notifyState();
    void dropMatch (const juce::var& entry, bool deleteFile);
    void emit (const juce::String& event, const juce::var& payload);
    juce::StringArray helperArgs (const juce::StringArray& extra) const;

    juce::Array<juce::var> history;
    juce::Time historyTime;                  // history.json as last read or written here
    juce::int64 historySize = -1;
    std::set<juce::String> missingFiles;
    juce::Array<juce::var> jobs;
    juce::String selectedId;
    juce::var settings;
    juce::var engineInfo;
    juce::String engineMessage;
    bool engineBusy = false;

    std::unique_ptr<HelperTask> currentTask;
    juce::String currentJobId;
    std::unique_ptr<HelperTask> utilityTask;

    // plugin updates
    std::unique_ptr<HelperTask> updateTask;
    juce::var updateInfo;            // last "app" event: version, available, restart, page
    juce::String updateLabel, updateError;
    int updatePct = -1;
    bool justUpdated = false;        // first run of a new version: say so once
    bool updateChecking = false, updateInstalling = false;
    juce::uint32 lastUpdateCheck = 0;

    // matching
    std::unique_ptr<HelperTask> matchTask;
    juce::String matchId, matchError, matchErrorCode;
    juce::String projectKey;                 // saved with the project: hosts don't tell it
    std::atomic<double> hostBpm { 0.0 };

    std::unique_ptr<HelperTask> gridTask, expandTask, fileTask, stemsTask;
    const juce::String queueOwner { juce::Uuid().toString() };
    juce::StringArray retagWanted;
    juce::File relinkWanted;
    bool printsDone = false;
    juce::String stemsId, stemsLabel, stemsError;
    int stemsPct = -1;
    bool stemsInstalling = false;
    juce::String gridId, gridError, gridWanted;   // gridWanted: asked while the engine was busy

    // follow the host
    void refreshSync();
    std::atomic<bool> syncOn { false };
    std::shared_ptr<SyncClip> syncClip;      // swapped on the message thread, under syncLock
    juce::SpinLock syncLock;
    juce::String syncWanted;                 // file being loaded
    double hostRate = 44100.0;
    std::shared_ptr<std::atomic<bool>> alive { std::make_shared<std::atomic<bool>> (true) };

    // preview player
    double previewOffset = 0.0, previewWhole = 0.0;   // while looping: where the cut sits in the track
    bool previewLooping = false;
    bool openPreview (const juce::Array<juce::File>&, bool loop);
    juce::AudioFormatManager formatManager;
    juce::TimeSliceThread readAheadThread { "BeatGrab preview" };
    std::unique_ptr<juce::AudioFormatReaderSource> readerSource;
    juce::AudioTransportSource transport;
    juce::String previewId;
    juce::String previewKey;   // the files being played
    double previewLength = 0.0;

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (BeatGrabProcessor)
};
