import AppKit

/// A line/selection of text captured from wherever the user pointed, plus
/// where within that line the cursor was — used to pick the nearest token
/// once the line comes back segmented from `/api/jp/tokenize`.
struct CapturedLine {
    let text: String
    /// 0...1 horizontal position of the cursor within `text`.
    let cursorFraction: CGFloat
    let sourceApp: String
    let method: Method

    enum Method: String {
        case accessibility
        case ocr
    }
}

/// Converts an AppKit global point (origin bottom-left of the primary screen,
/// y-up) into a Quartz/CoreGraphics global point (origin top-left, y-down),
/// which is what the Accessibility and ScreenCaptureKit APIs expect.
enum ScreenCoordinates {
    static func cgPoint(fromAppKitPoint point: NSPoint) -> CGPoint {
        guard let primary = NSScreen.screens.first else { return point }
        return CGPoint(x: point.x, y: primary.frame.maxY - point.y)
    }
}
