#pragma once

#include <juce_core/juce_core.h>
#include <juce_events/juce_events.h>

#include <atomic>
#include <functional>
#include <memory>

/** Runs the Python helper in a child process, parses its JSON-lines output and
    delivers every event on the message thread. */
class HelperTask : private juce::Thread
{
public:
    using EventFn = std::function<void (const juce::var&)>;
    using DoneFn  = std::function<void (int exitCode, bool cancelled)>;

    HelperTask (juce::StringArray args, EventFn onEvent, DoneFn onDone);
    ~HelperTask() override;

    void start();
    void cancel();

private:
    void run() override;
    void post (std::function<void()> fn);

    juce::StringArray args;
    EventFn onEvent;
    DoneFn onDone;
    juce::ChildProcess process;
    std::atomic<bool> cancelled { false };
    std::shared_ptr<std::atomic<bool>> alive = std::make_shared<std::atomic<bool>> (true);

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (HelperTask)
};
