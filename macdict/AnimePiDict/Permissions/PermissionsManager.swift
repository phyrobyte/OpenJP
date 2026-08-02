import AppKit
import ApplicationServices

/// Wraps the two OS permissions AnimePiDict needs: Accessibility (to read
/// selected text) and Screen Recording (to OCR anything that isn't
/// selectable, e.g. video subtitles). Both are per-app TCC grants the user
/// approves in System Settings — we can only prompt/deep-link, not force it.
enum PermissionsManager {
    static var isAccessibilityTrusted: Bool {
        AXIsProcessTrusted()
    }

    /// Shows the system's own "AnimePiDict wants to control this computer"
    /// prompt if not already trusted.
    @discardableResult
    static func promptAccessibilityIfNeeded() -> Bool {
        let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        let options = [promptKey: true] as CFDictionary
        return AXIsProcessTrustedWithOptions(options)
    }

    static var isScreenRecordingGranted: Bool {
        CGPreflightScreenCaptureAccess()
    }

    @discardableResult
    static func requestScreenRecording() -> Bool {
        CGRequestScreenCaptureAccess()
    }

    static func openAccessibilitySettings() {
        open("x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")
    }

    static func openScreenRecordingSettings() {
        open("x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture")
    }

    private static func open(_ urlString: String) {
        guard let url = URL(string: urlString) else { return }
        NSWorkspace.shared.open(url)
    }
}
