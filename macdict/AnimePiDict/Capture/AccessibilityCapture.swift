import AppKit
import ApplicationServices

/// Reads the current text selection under the cursor via the Accessibility
/// API. Deliberately only fires when there IS a live selection — most apps
/// (Safari, Notes, Mail, Xcode, etc.) expose `kAXSelectedTextAttribute` on
/// whatever element the mouse is over, and a real selection is a far more
/// reliable signal than guessing a character offset from element geometry.
/// If nothing is selected, `CaptureCoordinator` falls back to OCR.
enum AccessibilityCapture {
    static func capture(at appKitPoint: NSPoint) -> CapturedLine? {
        guard AXIsProcessTrusted() else { return nil }

        let cgPoint = ScreenCoordinates.cgPoint(fromAppKitPoint: appKitPoint)
        let systemWide = AXUIElementCreateSystemWide()

        var element: AXUIElement?
        let hitResult = AXUIElementCopyElementAtPosition(
            systemWide, Float(cgPoint.x), Float(cgPoint.y), &element
        )
        guard hitResult == .success, let element else { return nil }

        guard let selected = selectedText(of: element), !selected.isEmpty else {
            return nil
        }

        let sourceApp = NSWorkspace.shared.frontmostApplication?.localizedName ?? "Unknown app"
        return CapturedLine(text: selected, cursorFraction: 0.5, sourceApp: sourceApp, method: .accessibility)
    }

    private static func selectedText(of element: AXUIElement) -> String? {
        var value: AnyObject?
        let result = AXUIElementCopyAttributeValue(element, kAXSelectedTextAttribute as CFString, &value)
        if result == .success, let text = value as? String, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return text
        }

        // Some apps only expose selection on a child (e.g. a web area inside
        // a browser chrome element) — walk one level of focused UI element.
        var focused: AnyObject?
        guard AXUIElementCopyAttributeValue(element, kAXFocusedUIElementAttribute as CFString, &focused) == .success,
              let focusedElement = focused else {
            return nil
        }
        var childValue: AnyObject?
        let childResult = AXUIElementCopyAttributeValue(
            focusedElement as! AXUIElement, kAXSelectedTextAttribute as CFString, &childValue
        )
        if childResult == .success, let text = childValue as? String, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return text
        }
        return nil
    }
}
