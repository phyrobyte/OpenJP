import SwiftUI
import AppKit

@main
struct AnimePiDictApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate

    var body: some Scene {
        // The window is built in AppDelegate rather than declared here as a
        // WindowGroup: SwiftUI would restore/duplicate it on relaunch, and we
        // want exactly one window whose lifetime we control from the Dock-icon
        // reopen handler.
        Settings {
            EmptyView()
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem?
    private var settingsWindow: NSWindow?
    private var hasPromptedForAccessibility = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Regular (Dock-visible) app: the menu bar status item is unreliable
        // on notched Macs — macOS silently parks it behind the notch when the
        // bar is crowded, with no API to detect it — so the window is the
        // dependable way in. The status item is still created as a bonus for
        // anyone whose menu bar has room.
        NSApp.setActivationPolicy(.regular)
        setUpStatusItem()

        HotkeyManager.shared.onTrigger = { [weak self] in
            self?.performLookup()
        }
        HotkeyManager.shared.registerStored()

        showSettings()
        NSApp.activate(ignoringOtherApps: true)
    }

    /// Clicking the Dock icon when no window is open reopens the main window.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if !hasVisibleWindows {
            showSettings()
        }
        return true
    }

    /// Quitting from the Dock/⌘Q should actually quit, but closing the window
    /// should not — the global hotkey is meant to keep working with the
    /// window dismissed.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    private func setUpStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        let symbol = NSImage(systemSymbolName: "text.magnifyingglass", accessibilityDescription: "AnimePiDict")
        if let button = item.button {
            if let image = symbol {
                image.isTemplate = true
                button.image = image
            } else {
                // Fallback so the button always has visible content — a
                // status item with neither an image nor a title collapses
                // to zero width and is effectively invisible.
                button.title = "字"
            }
        } else {
            Log.hotkey.error("status item has no button")
        }
        item.isVisible = true
        Log.hotkey.info("""
            status item: button=\(item.button != nil) symbolLoaded=\(symbol != nil) \
            visible=\(item.isVisible) length=\(item.length) \
            buttonFrame=\(String(describing: item.button?.frame), privacy: .public) \
            window=\(String(describing: item.button?.window?.frame), privacy: .public)
            """)
        // The window frame is not final at creation time; re-read it once the
        // menu bar has laid out so we can tell "never placed" from "placed
        // offscreen / behind the notch".
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak item] in
            guard let item else { return }
            Log.hotkey.info("""
                status item (settled): visible=\(item.isVisible) \
                buttonFrame=\(String(describing: item.button?.frame), privacy: .public) \
                window=\(String(describing: item.button?.window?.frame), privacy: .public) \
                screens=\(NSScreen.screens.count) \
                menuBarHeight=\(NSStatusBar.system.thickness)
                """)
        }

        let menu = NSMenu()
        menu.addItem(withTitle: "Look Up Under Cursor", action: #selector(lookUpMenuAction), keyEquivalent: "")
            .target = self
        menu.addItem(.separator())
        menu.addItem(withTitle: "Settings…", action: #selector(showSettings), keyEquivalent: ",")
            .target = self
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit AnimePiDict", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        item.menu = menu
        statusItem = item
    }

    @objc private func lookUpMenuAction() {
        performLookup()
    }

    private func performLookup() {
        guard AnimePiClient.shared.baseURL != nil else {
            showSettings()
            return
        }

        // Prompt at most once per launch. Re-prompting on every hotkey press
        // is useless when the grant is stale: macOS shows the same dialog
        // forever because the *entry* exists while the cdhash no longer
        // matches (see showStaleAccessibilityGrantAlert).
        if !PermissionsManager.isAccessibilityTrusted {
            if hasPromptedForAccessibility {
                showStaleAccessibilityGrantAlert()
                return
            }
            hasPromptedForAccessibility = true
            PermissionsManager.promptAccessibilityIfNeeded()
            return
        }

        Task {
            do {
                let result = try await CaptureCoordinator.lookupWordUnderCursor()
                Log.capture.info("""
                    lookup ok: token=\(result.token.surface, privacy: .public) \
                    entries=\(result.entries.count) method=\(String(describing: result.method), privacy: .public)
                    """)
                DictPopupPanel.shared.show(result)
            } catch {
                NSSound.beep()
                Log.capture.error("lookup failed: \(error.localizedDescription, privacy: .public)")
            }
        }
    }

    /// Ad-hoc-signed builds (no Apple Development certificate) get a fresh
    /// code-signing hash on every rebuild, and macOS ties the Accessibility
    /// grant to that hash. The old System Settings entry survives the
    /// rebuild and still looks enabled, so re-toggling it does nothing —
    /// the entry has to be removed and re-added, which the user can only
    /// do themselves.
    private func showStaleAccessibilityGrantAlert() {
        let alert = NSAlert()
        alert.messageText = "AnimePiDict still isn't trusted for Accessibility"
        alert.informativeText = """
            macOS ties this permission to the app's code signature, which \
            changes every time AnimePiDict is rebuilt. An existing \
            AnimePiDict entry in the Accessibility list can look enabled \
            while no longer matching this build.

            Fix: in Accessibility settings, select AnimePiDict, remove it \
            with the "−" button, then trigger a lookup again and approve \
            the fresh prompt.
            """
        alert.addButton(withTitle: "Open Accessibility Settings")
        alert.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        if alert.runModal() == .alertFirstButtonReturn {
            PermissionsManager.openAccessibilitySettings()
            // Next lookup should prompt fresh once they've removed the entry.
            hasPromptedForAccessibility = false
        }
    }

    @objc private func showSettings() {
        Log.hotkey.info("showSettings called, existing=\(self.settingsWindow != nil)")
        NSApp.activate(ignoringOtherApps: true)
        if let settingsWindow {
            settingsWindow.makeKeyAndOrderFront(nil)
            return
        }
        // NSHostingController (not a bare NSHostingView dropped into
        // window.contentView) is required here — a bare NSHostingView
        // skips the window's normal layout negotiation entirely. But even
        // with NSHostingController, leaving `sizingOptions` at its default
        // makes it continuously re-fit the window to the view's intrinsic
        // size — and our Settings view mutates itself (async permission +
        // auth-status checks) right as the window first appears, which
        // recurses inside AppKit's constraint system and hard-crashes.
        // Disabling sizingOptions and fixing the view's frame instead
        // means the window size is set once, up front, and never
        // renegotiated as content changes underneath it.
        let hostingController = NSHostingController(rootView: SettingsView().frame(width: 420, height: 520))
        hostingController.sizingOptions = []
        let window = NSWindow(contentViewController: hostingController)
        window.title = "AnimePiDict"
        window.styleMask = [.titled, .closable, .miniaturizable]
        window.setContentSize(NSSize(width: 420, height: 520))
        window.center()
        window.isReleasedWhenClosed = false
        settingsWindow = window
        window.makeKeyAndOrderFront(nil)
        Log.hotkey.info("""
            window created: visible=\(window.isVisible) \
            frame=\(String(describing: window.frame), privacy: .public) \
            level=\(window.level.rawValue)
            """)
    }
}

