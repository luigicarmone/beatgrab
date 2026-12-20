#include "HelperTask.h"

HelperTask::HelperTask (juce::StringArray a, EventFn e, DoneFn d)
    : juce::Thread ("BeatGrab helper"), args (std::move (a)), onEvent (std::move (e)), onDone (std::move (d))
{
}

HelperTask::~HelperTask()
{
    alive->store (false);
    cancelled = true;
    process.kill();
    stopThread (5000);
}

void HelperTask::start()
{
    startThread();
}

void HelperTask::cancel()
{
    cancelled = true;
    process.kill();
}

void HelperTask::post (std::function<void()> callback)
{
    auto flag = alive;
    juce::MessageManager::callAsync ([flag, fn = std::move (callback)]
    {
        if (flag->load())
            fn();
    });
}

void HelperTask::run()
{
    if (! process.start (args, juce::ChildProcess::wantStdOut))
    {
        juce::DynamicObject::Ptr err = new juce::DynamicObject();
        err->setProperty ("type", "error");
        err->setProperty ("message", "Impossibile avviare il motore Python (" + args[0] + ").");
        juce::var ev (err.get());
        post ([this, ev] { onEvent (ev); });
        post ([this] { onDone (-1, false); });
        return;
    }

    std::string pending;
    char ch = 0;

    // JUCE's ChildProcess::readProcessOutput only returns once the whole buffer is
    // filled (or the process ends), so read byte by byte to get events live.
    // Output is tiny (a few KB per download) so this costs nothing.
    for (;;)
    {
        const int n = process.readProcessOutput (&ch, 1);

        if (n <= 0)
            break;

        if (ch != '\n')
        {
            pending.push_back (ch);
            continue;
        }

        pending.push_back ('\n');

        for (auto pos = pending.find ('\n'); pos != std::string::npos; pos = pending.find ('\n'))
        {
            auto line = juce::String::fromUTF8 (pending.data(), (int) pos).trim();
            pending.erase (0, pos + 1);

            if (line.isEmpty())
                continue;

            auto ev = juce::JSON::parse (line);

            if (ev.isObject())
                post ([this, ev] { onEvent (ev); });
        }

        if (threadShouldExit())
            break;
    }

    process.waitForProcessToFinish (2000);
    const int code = (int) process.getExitCode();
    const bool wasCancelled = cancelled.load();
    post ([this, code, wasCancelled] { onDone (code, wasCancelled); });
}
