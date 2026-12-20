#include "PluginEditor.h"
#include "BinaryData.h"

using namespace juce;

namespace Palette
{
    const Colour bg      { 0xff0b0c10 };
    const Colour panel   { 0xff17181d };
    const Colour border  { 0xff2c2d34 };
    const Colour text    { 0xfff4f2ee };
    const Colour muted   { 0xffa3a39f };
    const Colour accent  { 0xffffb547 };
}

static constexpr int dragBarHeight = 64;

//==============================================================================
DragBar::DragBar()
{
    setMouseCursor (MouseCursor::DraggingHandCursor);
}

void DragBar::setEntry (const var& entry)
{
    if (entry.isObject())
    {
        file = File (entry["file"].toString());
        title = file.getFileName();
        auto k = entry["key"];
        bpm = entry["bpm"].toString();
        key = k.isObject() ? k["key"].toString() : String();
        camelot = k.isObject() ? k["camelot"].toString() : String();
    }
    else
    {
        file = File();
        title = bpm = key = camelot = {};
    }
    setMouseCursor (file.existsAsFile() ? MouseCursor::DraggingHandCursor : MouseCursor::NormalCursor);
    repaint();
}

void DragBar::paint (Graphics& g)
{
    g.fillAll (Palette::bg);

    auto area = getLocalBounds().toFloat().reduced (14.0f, 9.0f);
    const bool active = file.existsAsFile();
    const bool lit = active && (hover || dragging);

    g.setColour (lit ? Palette::accent.withAlpha (0.10f) : Palette::panel);
    g.fillRoundedRectangle (area, 14.0f);

    Path outline;
    outline.addRoundedRectangle (area.reduced (0.5f), 10.0f);
    const float dashes[] = { 5.0f, 4.0f };
    PathStrokeType stroke (1.2f);
    Path dashed;
    stroke.createDashedStroke (dashed, outline, dashes, 2);
    g.setColour (lit ? Palette::accent : (active ? Palette::accent.withAlpha (0.45f) : Palette::border));
    g.fillPath (dashed);

    auto inner = area.reduced (16.0f, 0.0f);

    // grip dots
    auto grip = inner.removeFromLeft (18.0f);
    g.setColour (active ? Palette::accent : Palette::muted.withAlpha (0.4f));
    for (int r = 0; r < 3; ++r)
        for (int c = 0; c < 2; ++c)
            g.fillEllipse (grip.getX() + 2.0f + (float) c * 7.0f, grip.getCentreY() - 9.0f + (float) r * 7.0f, 3.5f, 3.5f);
    inner.removeFromLeft (12.0f);

    if (! active)
    {
        g.setColour (Palette::muted);
        g.setFont (FontOptions().withHeight (14.0f));
        g.drawText (italian ? "Scarica o seleziona un beat: poi trascinalo da qui nella Playlist di FL Studio"
                            : "Download or pick a beat, then drag it from here into the FL Studio Playlist",
                    inner, Justification::centredLeft, true);
        return;
    }

    // right side chips
    auto drawChip = [&] (const String& txt, Colour c)
    {
        if (txt.isEmpty())
            return;
        Font f (FontOptions().withHeight (13.0f).withStyle ("Bold"));
        const float w = GlyphArrangement::getStringWidth (f, txt) + 20.0f;
        auto chip = inner.removeFromRight (w).withSizeKeepingCentre (w, 26.0f);
        inner.removeFromRight (8.0f);
        g.setColour (c.withAlpha (0.14f));
        g.fillRoundedRectangle (chip, 7.0f);
        g.setColour (c);
        g.setFont (f);
        g.drawText (txt, chip, Justification::centred);
    };
    drawChip (camelot, Palette::muted);
    drawChip (key, Colour (0xffffd28a));
    drawChip (bpm.isNotEmpty() ? bpm + " BPM" : String(), Palette::accent);

    auto top = inner.removeFromTop (inner.getHeight() * 0.5f);
    g.setColour (Palette::text);
    g.setFont (FontOptions().withHeight (14.5f).withStyle ("Bold"));
    g.drawText (dragging ? (italian ? String::fromUTF8 ("Rilascia nella Playlist…") : String::fromUTF8 ("Drop it in the Playlist…"))
                         : (italian ? "Trascina in FL Studio" : "Drag into FL Studio"),
                top, Justification::bottomLeft, true);
    g.setColour (Palette::muted);
    g.setFont (FontOptions().withHeight (12.5f));
    g.drawText (title, inner.withTrimmedTop (2.0f), Justification::topLeft, true);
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
    g.fillAll (Palette::bg);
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
                                     .withBackgroundColour (Palette::bg)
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
            File f (proc.findEntry (str (a, 0))["file"].toString());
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
