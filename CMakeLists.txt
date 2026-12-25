cmake_minimum_required(VERSION 3.22)

# The plugin compares this number with the latest GitHub release to offer updates.
# Release builds pass the tag's version (see .github/workflows/release.yml).
set(BEATGRAB_VERSION "1.1.3" CACHE STRING "Plugin version")
project(BeatGrab VERSION ${BEATGRAB_VERSION})

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_OSX_DEPLOYMENT_TARGET "11.0" CACHE STRING "")

add_subdirectory(JUCE)

if(WIN32)
    set(BEATGRAB_FORMATS VST3 Standalone)
    set(BEATGRAB_COPY FALSE)   # Program Files needs admin: install.ps1 copies it
else()
    set(BEATGRAB_FORMATS VST3 AU Standalone)
    option(BEATGRAB_COPY "Copy the plugin into the user's plugin folders after building" ON)
endif()

juce_add_plugin(BeatGrab
    COMPANY_NAME "BeatGrab"
    BUNDLE_ID "com.beatgrab.plugin"
    PRODUCT_NAME "BeatGrab"
    PLUGIN_MANUFACTURER_CODE Btgb
    PLUGIN_CODE Bgr1
    IS_SYNTH TRUE
    NEEDS_MIDI_INPUT TRUE
    NEEDS_MIDI_OUTPUT FALSE
    IS_MIDI_EFFECT FALSE
    EDITOR_WANTS_KEYBOARD_FOCUS TRUE
    NEEDS_WEB_BROWSER TRUE
    NEEDS_WEBVIEW2 TRUE
    COPY_PLUGIN_AFTER_BUILD ${BEATGRAB_COPY}
    VST3_CATEGORIES Instrument Tools
    AU_MAIN_TYPE kAudioUnitType_MusicDevice
    FORMATS ${BEATGRAB_FORMATS})

juce_add_binary_data(BeatGrabUI SOURCES ui/index.html ui/fonts/InstrumentSans-SemiBold.ttf)

target_sources(BeatGrab PRIVATE
    Source/HelperTask.cpp
    Source/PluginProcessor.cpp
    Source/PluginEditor.cpp)

target_compile_definitions(BeatGrab PUBLIC
    JUCE_WEB_BROWSER=1
    JUCE_USE_CURL=0
    JUCE_USE_MP3AUDIOFORMAT=1
    JUCE_VST3_CAN_REPLACE_VST2=0)

if(WIN32)
    # Embed the WebView2 loader so users don't need an extra DLL next to the plugin.
    target_compile_definitions(BeatGrab PUBLIC JUCE_USE_WIN_WEBVIEW2_WITH_STATIC_LINKING=1)
    # Sources are UTF-8 (Italian UI strings)
    target_compile_options(BeatGrab PRIVATE /utf-8)
endif()

target_link_libraries(BeatGrab
    PRIVATE
        BeatGrabUI
        juce::juce_audio_utils
        juce::juce_gui_extra
    PUBLIC
        juce::juce_recommended_config_flags
        juce::juce_recommended_lto_flags
        juce::juce_recommended_warning_flags)
