import AppKit
import ScreenCaptureKit
import Vision

/// Fallback for anything that doesn't expose a text selection via
/// Accessibility — video subtitles, images, manga readers, games. Grabs a
/// small region of the screen around the cursor and runs on-device Vision
/// OCR over it.
enum OCRCapture {
    /// Half-width/height, in points, of the region captured around the cursor.
    private static let captureRadius: CGFloat = 220
    private static let captureHeight: CGFloat = 70

    static func capture(at appKitPoint: NSPoint) async -> CapturedLine? {
        guard CGPreflightScreenCaptureAccess() else {
            // Prompts the system permission dialog on first use; the user
            // has to retry the lookup after granting it.
            CGRequestScreenCaptureAccess()
            return nil
        }

        let cgPoint = ScreenCoordinates.cgPoint(fromAppKitPoint: appKitPoint)
        guard let screen = NSScreen.screens.first(where: { $0.frame.contains(appKitPoint) }) ?? NSScreen.main,
              let displayID = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? CGDirectDisplayID else {
            return nil
        }

        do {
            let content = try await SCShareableContent.current
            guard let display = content.displays.first(where: { $0.displayID == displayID }) else {
                return nil
            }

            let regionInDisplay = CGRect(
                x: cgPoint.x - display.frame.minX - captureRadius,
                y: cgPoint.y - display.frame.minY - (captureHeight / 2),
                width: captureRadius * 2,
                height: captureHeight
            ).intersection(CGRect(x: 0, y: 0, width: display.width, height: display.height))
            guard !regionInDisplay.isEmpty else { return nil }

            let filter = SCContentFilter(display: display, excludingWindows: [])
            let configuration = SCStreamConfiguration()
            let scale = screen.backingScaleFactor
            configuration.sourceRect = regionInDisplay
            configuration.width = max(1, Int(regionInDisplay.width * scale))
            configuration.height = max(1, Int(regionInDisplay.height * scale))
            configuration.showsCursor = false

            let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration)
            return try await recognize(image: image, cursorXInRegion: cgPoint.x - display.frame.minX - regionInDisplay.minX, regionWidth: regionInDisplay.width)
        } catch {
            return nil
        }
    }

    private static func recognize(image: CGImage, cursorXInRegion: CGFloat, regionWidth: CGFloat) async throws -> CapturedLine? {
        let request = VNRecognizeTextRequest()
        request.recognitionLanguages = ["ja", "ja-JP"]
        request.usesLanguageCorrection = false
        request.recognitionLevel = .accurate

        let handler = VNImageRequestHandler(cgImage: image, options: [:])
        try handler.perform([request])

        guard let observations = request.results, !observations.isEmpty else { return nil }

        // Cursor sits at the horizontal center of the captured region, at
        // normalized y = 0.5 (Vision's origin is bottom-left).
        let cursorNormX = regionWidth > 0 ? Double(cursorXInRegion / regionWidth) : 0.5

        let best = observations
            .filter { $0.boundingBox.minY <= 0.5 && $0.boundingBox.maxY >= 0.5 }
            .max(by: { $0.boundingBox.width < $1.boundingBox.width }) ?? observations.first

        guard let observation = best,
              let candidate = observation.topCandidates(1).first,
              !candidate.string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }

        let box = observation.boundingBox
        let fraction = box.width > 0 ? (cursorNormX - box.minX) / box.width : 0.5

        let sourceApp = NSWorkspace.shared.frontmostApplication?.localizedName ?? "Unknown app"
        return CapturedLine(
            text: candidate.string,
            cursorFraction: CGFloat(min(max(fraction, 0), 1)),
            sourceApp: sourceApp,
            method: .ocr
        )
    }
}
