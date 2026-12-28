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
    name = info = {};

    if (entry.isObject())
    {
        file = BeatGrabProcessor::activeFile (entry);
        const bool matched = file != File (entry["file"].toString());
        const auto source = matched ? entry["match"] : entry;
        name = file.getFileNameWithoutExtension().upToLastOccurrenceOf (" - ", false, false);
        const auto k = source["key"];
        info = String ((double) source["bpm"]) + " BPM";
        if (k.isObject())
            info << ", " << k["key"].toString();
        if (matched)
            info = (italian ? "adattato: " : "matched: ") + info;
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
                         : (italian ? "Trascina " + name + " in FL Studio" : "Drag " + name + " into FL Studio"),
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
    DragAndDropContainer::performExternalDragDropOfFiles ({ file.getFullPathName() }, false, this,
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
            done (SystemClipboard::getTextFromClipboard().trim().substring (0, 500));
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

        .withNativeFunction ("previewSeek", [this, str] (const Array<var>& a, NF done)
        {
            proc.previewSeek (str (a, 0), a.size() > 1 ? (double) a[1] : 0.0);
            done (proc.getPreviewState());
        });
}
