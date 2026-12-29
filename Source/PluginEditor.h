#pragma once

#include <juce_gui_extra/juce_gui_extra.h>
#include "PluginProcessor.h"

/** Native strip at the bottom of the window: the user drags the selected beat
    from here straight into the FL Studio Playlist (or any DAW / Finder). */
class DragBar : public juce::Component, private juce::Timer
{
public:
    DragBar();
    void setEntry (const juce::var& entry);
    std::function<void()> onDragged;           // the file went somewhere
    std::function<juce::File()> prepareFile;   // the file to hand over, cut if needed: called as the drag starts
    void setItalian (bool shouldBeItalian) { if (italian != shouldBeItalian) { italian = shouldBeItalian; repaint(); } }

    void paint (juce::Graphics&) override;
    void mouseEnter (const juce::MouseEvent&) override;
    void mouseExit (const juce::MouseEvent&) override;
    void mouseDrag (const juce::MouseEvent&) override;
    void mouseUp (const juce::MouseEvent&) override;

private:
    void timerCallback() override;

    juce::File file;
    juce::String name, info, what;
    float fill = 1.0f;
    bool ready = false;
    bool hover = false, dragging = false, italian = true;
};

//==============================================================================
class BeatGrabEditor : public juce::AudioProcessorEditor, private juce::Timer
{
public:
    explicit BeatGrabEditor (BeatGrabProcessor&);
    ~BeatGrabEditor() override;

    void paint (juce::Graphics&) override;
    void resized() override;

private:
    void timerCallback() override;
    juce::WebBrowserComponent::Options makeOptions();
    std::optional<juce::WebBrowserComponent::Resource> getResource (const juce::String& url);
    void refreshDragBar();

    BeatGrabProcessor& proc;
    DragBar dragBar;
    std::unique_ptr<juce::FileChooser> chooser;
    bool wasPlaying = false;
    double lastHostBpm = 0.0;

    // Declared last so it is destroyed first: its callbacks capture `this`.
    juce::WebBrowserComponent web;

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (BeatGrabEditor)
};
