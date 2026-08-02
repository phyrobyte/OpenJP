import os

/// Unified-log channel for the app. `print` is useless here: a GUI app
/// launched from Finder/`open` has nowhere for stdout to go, and even when
/// redirected to a file it is block-buffered, so short diagnostics never
/// appear. os.Logger writes straight to the unified log, readable live with:
///
///     log stream --predicate 'subsystem == "com.animepi.dict"'
enum Log {
    static let capture = Logger(subsystem: "com.animepi.dict", category: "capture")
    static let hotkey = Logger(subsystem: "com.animepi.dict", category: "hotkey")
    static let network = Logger(subsystem: "com.animepi.dict", category: "network")
}
