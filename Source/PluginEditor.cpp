#include "PluginEditor.h"
#include "BinaryData.h"

using namespace juce;

namespace Palette
{
    const Colour silver { 0xffc9ced2 };
    const Colour groove { 0xffa4abb1 };
    const Colour grey   { 0xff454c53 };
    const Colour ink    { 0xff14171a };
    const Colour marker { 0xff1b2fd6 };
}

static constexpr int dragBarHeight = 72;

static Font barFont (float height)
{
    static const auto face = Typeface::createSystemTypefaceFor (BinaryData::InstrumentSansSemiBold_ttf,
                                                                BinaryData::InstrumentSansSemiBold_ttfSize);
    return Font (FontOptions (face).withHeight (height));
}

//==============================================================================
DragBar::DragBar()
{
    setMouseCursor (MouseCursor::DraggingHandCursor);
}

void DragBar::setEntry (const var& entry)
{
    const auto before = file;
    file = File();
    name = info = what = {};

    if (entry.isObject())
    {
        file = BeatGrabProcessor::activeFile (entry);
        const bool matched = file != File (entry["file"].toString());
        const auto source = matched ? entry["match"] : entry;
        const auto k = source["key"];
        StringArray values;
        if ((double) source["bpm"] > 0.0)
            values.add (String ((double) source["bpm"]) + " BPM");
        if (k.isObject())
            values.add (k["key"].toString());
        info = values.joinIntoString (", ");

        name = file.getFileNameWithoutExtension();
        if (! values.isEmpty())   // the values close the file name; a one-shot has none
            name = name.upToLastOccurrenceOf (" - ", false, false);
        if (matched)
            info = (italian ? "adattato: " : "matched: ") + info;

        if (const auto stems = BeatGrabProcessor::stemNames (entry, italian); stems.isNotEmpty())
            what = stems + (italian ? " di " : " of ");
        const auto cut = BeatGrabProcessor::cutOf (entry);
        if (cut.bars)
            what = String (cut.count) + (italian ? " battute di " : cut.count == 1 ? " bar of " : " bars of ") + what;
        else if (cut.any)
            info = (italian ? "dal primo battere, " : "from the first downbeat, ") + info;
    }

    ready = file.existsAsFile();
    setMouseCursor (ready ? MouseCursor::DraggingHandCursor : MouseCursor::NormalCursor);

    if (file != before && ready)   // another beat or version: the bar inks itself in again
    {
        fill = 0.0f;
        startTimerHz (60);
    }
    repaint();
}

void DragBar::timerCallback()
{
    fill += (1.0f - fill) * 0.2f;
    if (fill > 0.995f)
    {
        fill = 1.0f;
        stopTimer();
    }
    repaint();
}

void DragBar::paint (Graphics& g)
{
    g.fillAll (Palette::silver);
    const auto bar = getLocalBounds().withTrimmedTop (4).withTrimmedBottom (12).reduced (12, 0);

    if (! ready)
    {
        g.setColour (Palette::groove);
        g.drawRoundedRectangle (bar.toFloat().reduced (0.5f), 14.0f, 1.0f);
        g.setColour (Palette::grey);
        g.setFont (barFont (16.0f));
        g.drawText (italian ? "Scarica o scegli un beat, poi trascinalo da qui nella Playlist"
                            : "Download or pick a beat, then drag it from here into the Playlist",
                    bar.reduced (18, 0), Justification::centredLeft, true);
        return;
    }

    Path shape;
    shape.addRoundedRectangle (bar.toFloat(), 14.0f);
    g.setColour (Palette::ink);
    g.fillPath (shape);
    {
        Graphics::ScopedSaveState state (g);
        g.reduceClipRegion (bar.withWidth (roundToInt (fill * (float) bar.getWidth())));
        g.setColour (hover || dragging ? Palette::marker.brighter (0.18f) : Palette::marker);
        g.fillPath (shape);
    }

    auto area = bar.reduced (18, 0);
    g.setColour (Colours::white);

    auto grip = area.removeFromLeft (12).toFloat();
    const float spread = hover || dragging ? 8.0f : 6.0f;
    for (int row = -1; row <= 1; ++row)
        for (int col = 0; col < 2; ++col)
            g.fillEllipse (grip.getX() + (float) col * 7.0f, grip.getCentreY() + (float) row * spread - 1.5f, 3.0f, 3.0f);
    area.removeFromLeft (14);

    g.setFont (barFont (16.0f));
    const int w = jmin (area.getWidth() / 2, GlyphArrangement::getStringWidthInt (g.getCurrentFont(), info) + 4);
    g.drawText (info, area.removeFromRight (w), Justification::centredRight, true);
    area.removeFromRight (16);
    g.drawText (dragging ? (italian ? String::fromUTF8 ("Rilascia nella Playlist…") : String::fromUTF8 ("Drop it in the Playlist…"))
                         : (italian ? "Trascina " + what + name + " in FL Studio" : "Drag " + what + name + " into FL Studio"),
                area, Justification::centredLeft, true);
}

void DragBar::mouseEnter (const MouseEvent&) { hover = true; repaint(); }
void DragBar::mouseExit (const MouseEvent&)  { hover = false; repaint(); }

void DragBar::mouseDrag (const MouseEvent& e)
{
    if (dragging || e.getDistanceFromDragStart() < 4 || ! file.existsAsFile())
        return;

    dragging = true;
    repaint();
    const auto handed = prepareFile ? prepareFile() : file;
    if (onDragged)
        onDragged();
    DragAndDropContainer::performExternalDragDropOfFiles ({ handed.getFullPathName() }, false, this,
                                                          [safe = SafePointer<DragBar> (this)]
                                                          {
                                                              if (safe != nullptr)
                                                              {
                                                                  safe->dragging = false;
                                                                  safe->repaint();
                                                              }
                                                          });
}

void DragBar::mouseUp (const MouseEvent&)
{
    dragging = false;
    repaint();
}

//==============================================================================
BeatGrabEditor::BeatGrabEditor (BeatGrabProcessor& p)
    : AudioProcessorEditor (p), proc (p), web (makeOptions())
{
    addAndMakeVisible (web);
    addAndMakeVisible (dragBar);

    proc.onUiEvent = [this] (const String& event, const var& payload)
    {
        web.emitEventIfBrowserIsVisible (event, payload);
        if (event == "state")
            refreshDragBar();
    };

    dragBar.prepareFile = [this] { return proc.fileToDrag (proc.getSelectedEntry()["id"].toString()); };
    dragBar.onDragged = [this] { proc.markUsed (proc.getSelectedEntry()["id"].toString()); };
    refreshDragBar();
    web.goToURL (WebBrowserComponent::getResourceProviderRoot());

    setResizable (true, true);
    setResizeLimits (780, 560, 1800, 1300);
    setSize (980, 680);
    startTimerHz (15);
}

BeatGrabEditor::~BeatGrabEditor()
{
    stopTimer();
    proc.onUiEvent = nullptr;
}

void BeatGrabEditor::paint (Graphics& g)
{
    g.fillAll (Palette::silver);
}

void BeatGrabEditor::resized()
{
    auto b = getLocalBounds();
    dragBar.setBounds (b.removeFromBottom (dragBarHeight));
    web.setBounds (b);
}

void BeatGrabEditor::refreshDragBar()
{
    dragBar.setItalian (proc.isItalian());
    dragBar.setEntry (proc.getSelectedEntry());
}

void BeatGrabEditor::timerCallback()
{
    auto st = proc.getPreviewState();
    const bool playing = st["playing"];
    if (playing || wasPlaying)
        web.emitEventIfBrowserIsVisible ("preview", st);
    wasPlaying = playing;

    if (const auto bpm = proc.getHostBpm(); std::abs (bpm - lastHostBpm) > 0.005)
    {
        lastHostBpm = bpm;
        web.emitEventIfBrowserIsVisible ("host", bpm);
        web.emitEventIfBrowserIsVisible ("sync", proc.syncState());
    }
}

//==============================================================================
std::optional<WebBrowserComponent::Resource> BeatGrabEditor::getResource (const String& url)
{
    auto path = url.fromFirstOccurrenceOf ("/", false, false);
    if (path.isEmpty() || path == "/")
        path = "index.html";
    if (path.startsWithChar ('/'))
        path = path.substring (1);

    if (path != "index.html")
        return std::nullopt;

    std::vector<std::byte> bytes;

    // Development: BEATGRAB_UI_DIR=/path/to/ui loads the page from disk.
    auto devDir = SystemStats::getEnvironmentVariable ("BEATGRAB_UI_DIR", {});
    if (devDir.isNotEmpty() && File (devDir).getChildFile (path).existsAsFile())
    {
        MemoryBlock mb;
        File (devDir).getChildFile (path).loadFileAsData (mb);
        auto* d = static_cast<const std::byte*> (mb.getData());
        bytes.assign (d, d + mb.getSize());
    }
    else
    {
        auto* d = reinterpret_cast<const std::byte*> (BinaryData::index_html);
        bytes.assign (d, d + BinaryData::index_htmlSize);
    }

    return WebBrowserComponent::Resource { std::move (bytes), "text/html" };
}

WebBrowserComponent::Options BeatGrabEditor::makeOptions()
{
    using NF = WebBrowserComponent::NativeFunctionCompletion;
    auto str = [] (const Array<var>& a, int i) { return i < a.size() ? a[i].toString() : String(); };

    return WebBrowserComponent::Options {}
        .withBackend (WebBrowserComponent::Options::Backend::webview2)
        .withWinWebView2Options (WebBrowserComponent::Options::WinWebView2 {}
                                     .withUserDataFolder (BeatGrabProcessor::getAppDir().getChildFile ("webview"))
                                     .withBackgroundColour (Palette::silver)
                                     .withStatusBarDisabled())
        .withNativeIntegrationEnabled()
        .withKeepPageLoadedWhenBrowserIsHidden()
        .withResourceProvider ([this] (const String& url) { return getResource (url); })

        .withNativeFunction ("getState", [this] (const Array<var>&, NF done) { done (proc.getUiState()); })

        .withNativeFunction ("addUrl", [this, str] (const Array<var>& a, NF done)
        {
            done (proc.addUrl (str (a, 0)));
        })

        .withNativeFunction ("dismissJob", [this, str] (const Array<var>& a, NF done)
        {
            proc.dismissJob (str (a, 0));
            done ({});
        })

        .withNativeFunction ("select", [this, str] (const Array<var>& a, NF done)
        {
            proc.selectEntry (str (a, 0));
            done ({});
        })

        .withNativeFunction ("remove", [this, str] (const Array<var>& a, NF done)
        {
            proc.removeEntry (str (a, 0), a.size() > 1 && (bool) a[1]);
            done ({});
        })

        .withNativeFunction ("updateEntry", [this, str] (const Array<var>& a, NF done)
        {
            if (a.size() > 1)
                proc.updateEntry (str (a, 0), a[1]);
            done ({});
        })

        .withNativeFunction ("match", [this, str] (const Array<var>& a, NF done)
        {
            if (a.size() > 3)
                proc.matchEntry (str (a, 0), (double) a[1], (int) a[2], a[3]);
            done ({});
        })

        .withNativeFunction ("setMatchOn", [this, str] (const Array<var>& a, NF done)
        {
            proc.setMatchOn (str (a, 0), a.size() > 1 && (bool) a[1]);
            done ({});
        })

        .withNativeFunction ("setProjectKey", [this, str] (const Array<var>& a, NF done)
        {
            proc.setProjectKey (str (a, 0));
            done ({});
        })

        .withNativeFunction ("clearLibrary", [this] (const Array<var>& a, NF done)
        {
            proc.clearLibrary (! a.isEmpty() && (bool) a[0]);
            done ({});
        })

        .withNativeFunction ("sync", [this] (const Array<var>&, NF done)
        {
            proc.syncFolder();
            done ({});
        })

        .withNativeFunction ("reveal", [this, str] (const Array<var>& a, NF done)
        {
            auto f = BeatGrabProcessor::activeFile (proc.findEntry (str (a, 0)));
            if (f.exists())
                f.revealToUser();
            done (f.exists());
        })

        .withNativeFunction ("revealFolder", [this] (const Array<var>&, NF done)
        {
            auto dir = proc.getSettingsOutputDir();
            dir.createDirectory();
            dir.startAsProcess();
            done ({});
        })

        .withNativeFunction ("openLog", [] (const Array<var>&, NF done)
        {
            auto log = BeatGrabProcessor::getAppDir().getChildFile ("helper.log");
            if (log.existsAsFile())
                log.revealToUser();
            done ({});
        })

        .withNativeFunction ("openUrl", [str] (const Array<var>& a, NF done)
        {
            URL (str (a, 0)).launchInDefaultBrowser();
            done ({});
        })

        .withNativeFunction ("copyText", [str] (const Array<var>& a, NF done)
        {
            SystemClipboard::copyTextToClipboard (str (a, 0));
            done ({});
        })

        .withNativeFunction ("readClipboard", [] (const Array<var>&, NF done)
        {
            done (SystemClipboard::getTextFromClipboard().trim().substring (0, 20000));   // may hold a list of links
        })

        .withNativeFunction ("chooseFolder", [this] (const Array<var>&, NF done)
        {
            chooser = std::make_unique<FileChooser> (proc.isItalian() ? "Cartella dove salvare i beat" : "Folder to save beats in",
                                                     proc.getSettingsOutputDir());
            chooser->launchAsync (FileBrowserComponent::openMode | FileBrowserComponent::canSelectDirectories,
                                  [this, done] (const FileChooser& fc)
                                  {
                                      auto result = fc.getResult();
                                      if (result != File())
                                      {
                                          auto s = var (new DynamicObject());
                                          s.getDynamicObject()->setProperty ("outputDir", result.getFullPathName());
                                          proc.setSettings (s);
                                      }
                                      done (result.getFullPathName());
                                  });
        })

        .withNativeFunction ("relink", [this] (const Array<var>&, NF done)
        {
            chooser = std::make_unique<FileChooser> (proc.isItalian() ? "Dove sono finiti i beat?" : "Where are the beats now?",
                                                     proc.getSettingsOutputDir());
            chooser->launchAsync (FileBrowserComponent::openMode | FileBrowserComponent::canSelectDirectories,
                                  [this, done] (const FileChooser& fc)
                                  {
                                      if (fc.getResult() != File())
                                          proc.relink (fc.getResult());
                                      done ({});
                                  });
        })

        .withNativeFunction ("exportLibrary", [this] (const Array<var>&, NF done)
        {
            chooser = std::make_unique<FileChooser> (proc.isItalian() ? "Esporta la libreria" : "Export the library",
                                                     File::getSpecialLocation (File::userDesktopDirectory).getChildFile ("BeatGrab.beatgrab"), "*.beatgrab");
            chooser->launchAsync (FileBrowserComponent::saveMode | FileBrowserComponent::canSelectFiles | FileBrowserComponent::warnAboutOverwriting,
                                  [this, done] (const FileChooser& fc)
                                  {
                                      const auto f = fc.getResult();
                                      done (f == File() ? "" : proc.exportLibrary (f.withFileExtension ("beatgrab")) ? "ok" : "error");
                                  });
        })

        .withNativeFunction ("importLibrary", [this] (const Array<var>&, NF done)
        {
            chooser = std::make_unique<FileChooser> (proc.isItalian() ? "Importa una libreria" : "Import a library",
                                                     File::getSpecialLocation (File::userDesktopDirectory), "*.beatgrab");
            chooser->launchAsync (FileBrowserComponent::openMode | FileBrowserComponent::canSelectFiles,
                                  [this, done] (const FileChooser& fc)
                                  {
                                      done (fc.getResult() == File() ? var() : var (proc.importLibrary (fc.getResult())));
                                  });
        })

        .withNativeFunction ("diagnostics", [this] (const Array<var>&, NF done) { done (proc.diagnostics()); })

        .withNativeFunction ("installStems", [this] (const Array<var>&, NF done)
        {
            proc.installStems();
            done ({});
        })

        .withNativeFunction ("separate", [this, str] (const Array<var>& a, NF done)
        {
            proc.separate (str (a, 0));
            done ({});
        })

        .withNativeFunction ("cancelStems", [this] (const Array<var>&, NF done)
        {
            proc.cancelStems();
            done ({});
        })

        .withNativeFunction ("setStemsOff", [this, str] (const Array<var>& a, NF done)
        {
            if (a.size() > 1)
                proc.setStemsOff (str (a, 0), a[1]);
            done ({});
        })

        .withNativeFunction ("revealStems", [this, str] (const Array<var>& a, NF done)
        {
            const File f (BeatGrabProcessor::stemsOf (proc.findEntry (str (a, 0)))["files"]["vocals"].toString());
            if (f.existsAsFile())
                f.revealToUser();
            done ({});
        })

        .withNativeFunction ("setSettings", [this] (const Array<var>& a, NF done)
        {
            if (! a.isEmpty())
                proc.setSettings (a[0]);
            done ({});
        })

        .withNativeFunction ("updateEngine", [this] (const Array<var>&, NF done)
        {
            proc.updateEngine();
            done ({});
        })

        .withNativeFunction ("checkUpdate", [this] (const Array<var>&, NF done)
        {
            proc.checkForUpdate (true);
            done ({});
        })

        .withNativeFunction ("installUpdate", [this] (const Array<var>&, NF done)
        {
            proc.installUpdate();
            done ({});
        })

        .withNativeFunction ("dismissUpdate", [this] (const Array<var>&, NF done)
        {
            proc.dismissUpdateNotice();
            done ({});
        })

        .withNativeFunction ("getNotices", [this] (const Array<var>&, NF done)
        {
            done (proc.getNotices());
        })

        .withNativeFunction ("closeNotice", [this, str] (const Array<var>& a, NF done)
        {
            proc.closeNotice (str (a, 0));
            done ({});
        })

        .withNativeFunction ("recheck", [this] (const Array<var>&, NF done)
        {
            proc.runCheck();
            done (proc.getUiState());
        })

        .withNativeFunction ("previewToggle", [this, str] (const Array<var>& a, NF done)
        {
            proc.previewToggle (str (a, 0));
            done (proc.getPreviewState());
        })

        .withNativeFunction ("previewLoop", [this, str] (const Array<var>& a, NF done)
        {
            proc.previewLoop (str (a, 0));
            done (proc.getPreviewState());
        })

        .withNativeFunction ("peaks", [this, str] (const Array<var>& a, NF done)
        {
            done (a.size() > 3 ? proc.peaks (str (a, 0), a[1], a[2], a[3]) : var (Array<var>()));
        })

        .withNativeFunction ("findGrid", [this, str] (const Array<var>& a, NF done)
        {
            proc.findGrid (str (a, 0));
            done ({});
        })

        .withNativeFunction ("setSync", [this] (const Array<var>& a, NF done)
        {
            proc.setSync (! a.isEmpty() && (bool) a[0]);
            done ({});
        })

        .withNativeFunction ("expand", [this, str] (const Array<var>& a, NF done)
        {
            proc.expandUrl (str (a, 0));
            done ({});
        })

        .withNativeFunction ("previewSeek", [this, str] (const Array<var>& a, NF done)
        {
            proc.previewSeek (str (a, 0), a.size() > 1 ? (double) a[1] : 0.0);
            done (proc.getPreviewState());
        });
}
