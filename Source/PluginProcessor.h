#pragma once

#include <juce_audio_utils/juce_audio_utils.h>
#include "HelperTask.h"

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

    // preview
    void previewToggle (const juce::String& entryId);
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
    void startNextJob();
    void handleJobEvent (const juce::String& jobId, const juce::var& ev);
    void handleJobDone (const juce::String& jobId, int code, bool cancelled);
    juce::DynamicObject* findJob (const juce::String& jobId);
    juce::var setupInfo() const;
    void notifyState();
    void dropMatch (const juce::var& entry, bool deleteFile);
    void emit (const juce::String& event, const juce::var& payload);
    juce::StringArray helperArgs (const juce::StringArray& extra) const;

    juce::Array<juce::var> history;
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

    // preview player
    juce::AudioFormatManager formatManager;
    juce::TimeSliceThread readAheadThread { "BeatGrab preview" };
    std::unique_ptr<juce::AudioFormatReaderSource> readerSource;
    juce::AudioTransportSource transport;
    juce::String previewId;
    juce::File previewFile;
    double previewLength = 0.0;

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (BeatGrabProcessor)
};
