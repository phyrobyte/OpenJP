import Carbon.HIToolbox
import AppKit

/// Registers a single system-wide hotkey (default Option+Shift+D) via the
/// old but still-supported Carbon Event Manager — this is the standard way
/// to get a global shortcut on macOS without a helper process.
final class HotkeyManager {
    static let shared = HotkeyManager()

    var onTrigger: (() -> Void)?

    private var hotKeyRef: EventHotKeyRef?
    private var eventHandler: EventHandlerRef?
    private let hotKeyID = EventHotKeyID(signature: 0x41445054 /* "ADPT" */, id: 1)

    static let defaultKeyCode = UInt32(kVK_ANSI_D)
    static let defaultModifiers = UInt32(optionKey | shiftKey)

    private init() {}

    var currentKeyCode: UInt32 {
        let stored = UserDefaults.standard.object(forKey: SettingsKeys.hotkeyKeyCode) as? Int
        return stored.map(UInt32.init) ?? Self.defaultKeyCode
    }

    var currentModifiers: UInt32 {
        let stored = UserDefaults.standard.object(forKey: SettingsKeys.hotkeyModifiers) as? Int
        return stored.map(UInt32.init) ?? Self.defaultModifiers
    }

    func registerStored() {
        register(keyCode: currentKeyCode, modifiers: currentModifiers)
    }

    func register(keyCode: UInt32, modifiers: UInt32) {
        unregister()
        installHandlerIfNeeded()

        var ref: EventHotKeyRef?
        let status = RegisterEventHotKey(keyCode, modifiers, hotKeyID, GetApplicationEventTarget(), 0, &ref)
        guard status == noErr else {
            // Most commonly -9878 (eventHotKeyExistsErr): another running app
            // already owns this combination, so we never receive the key and
            // the system beeps at whatever has focus instead.
            Log.hotkey.error("RegisterEventHotKey failed: status=\(status) keyCode=\(keyCode) modifiers=\(modifiers)")
            return
        }
        Log.hotkey.info("registered hotkey keyCode=\(keyCode) modifiers=\(modifiers)")
        hotKeyRef = ref

        UserDefaults.standard.set(Int(keyCode), forKey: SettingsKeys.hotkeyKeyCode)
        UserDefaults.standard.set(Int(modifiers), forKey: SettingsKeys.hotkeyModifiers)
    }

    func unregister() {
        if let hotKeyRef {
            UnregisterEventHotKey(hotKeyRef)
            self.hotKeyRef = nil
        }
    }

    private func installHandlerIfNeeded() {
        guard eventHandler == nil else { return }
        var eventType = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: OSType(kEventHotKeyPressed))
        let selfPointer = Unmanaged.passUnretained(self).toOpaque()

        InstallEventHandler(GetApplicationEventTarget(), { _, _, userData in
            guard let userData else { return noErr }
            let manager = Unmanaged<HotkeyManager>.fromOpaque(userData).takeUnretainedValue()
            Log.hotkey.info("hotkey fired")
            DispatchQueue.main.async { manager.onTrigger?() }
            return noErr
        }, 1, &eventType, selfPointer, &eventHandler)
    }
}
