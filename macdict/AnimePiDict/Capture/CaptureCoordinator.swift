import AppKit

struct LookupResult {
    let token: Token
    let entries: [DictEntry]
    let sentence: String
    let sourceApp: String
    /// Screen point (AppKit coordinates) to anchor the popup near.
    let anchor: NSPoint
    let method: CapturedLine.Method
}

enum CaptureCoordinatorError: LocalizedError {
    case nothingCaptured
    case noWordFound

    var errorDescription: String? {
        switch self {
        case .nothingCaptured:
            return "Couldn't find any text under the cursor — try selecting the word first, or point more precisely at it."
        case .noWordFound:
            return "AnimePi's tokenizer didn't find a word there."
        }
    }
}

/// Orchestrates capture (Accessibility first, OCR fallback) -> tokenize ->
/// nearest-token selection -> dictionary lookup.
enum CaptureCoordinator {
    static func lookupWordUnderCursor() async throws -> LookupResult {
        let anchor = NSEvent.mouseLocation

        let mode = CaptureMode.current
        var resolved: CapturedLine?

        if mode != .ocrOnly, let ax = AccessibilityCapture.capture(at: anchor) {
            Log.capture.info("accessibility capture ok: \(ax.text.prefix(60), privacy: .public)")
            resolved = ax
        } else if mode != .ocrOnly {
            Log.capture.info("accessibility capture returned nothing")
        }
        if resolved == nil, mode != .accessibilityOnly {
            resolved = await OCRCapture.capture(at: anchor)
            Log.capture.info("OCR capture: \(resolved?.text.prefix(60) ?? "nothing", privacy: .public)")
        }
        guard let captured = resolved else {
            throw CaptureCoordinatorError.nothingCaptured
        }

        let trimmed = captured.text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { throw CaptureCoordinatorError.nothingCaptured }

        let lines = try await AnimePiClient.shared.tokenize(lines: [trimmed])
        let tokens = lines.first ?? []
        guard let token = nearestToken(in: tokens, cursorFraction: captured.cursorFraction) else {
            throw CaptureCoordinatorError.noWordFound
        }

        let entries = try await AnimePiClient.shared.lookup(word: token.lemma)
        return LookupResult(
            token: token, entries: entries, sentence: trimmed,
            sourceApp: captured.sourceApp, anchor: anchor, method: captured.method
        )
    }

    /// Finds the token whose midpoint (by character offset within the
    /// captured line) is closest to the cursor's relative position,
    /// preferring "content" tokens (real words) over particles/punctuation.
    private static func nearestToken(in tokens: [Token], cursorFraction: CGFloat) -> Token? {
        guard !tokens.isEmpty else { return nil }
        let totalLength = max(tokens.reduce(0) { $0 + $1.surface.count }, 1)

        var cumulative = 0
        var best: (token: Token, distance: CGFloat, content: Bool)?
        for token in tokens {
            let length = token.surface.count
            let midpoint = CGFloat(cumulative) + CGFloat(length) / 2
            let fraction = midpoint / CGFloat(totalLength)
            let distance = abs(fraction - cursorFraction)
            cumulative += length

            if let current = best {
                let better = token.content && !current.content
                    || (token.content == current.content && distance < current.distance)
                if better {
                    best = (token, distance, token.content)
                }
            } else {
                best = (token, distance, token.content)
            }
        }
        return best?.token
    }
}
