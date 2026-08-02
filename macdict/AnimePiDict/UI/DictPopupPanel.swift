import AppKit
import SwiftUI

/// Hosts `DictPopupView` in a borderless, non-activating floating panel
/// positioned next to the cursor — the native equivalent of `#dictPopup`
/// being appended to `<body>` and positioned by `positionDict()` in app.js.
@MainActor
final class DictPopupPanel {
    static let shared = DictPopupPanel()

    private var panel: NSPanel?
    private var viewModel: PopupViewModel?

    private init() {}

    func show(_ result: LookupResult) {
        let viewModel = PopupViewModel(result: result)
        self.viewModel = viewModel

        let content = DictPopupView(
            viewModel: viewModel,
            onClose: { [weak self] in self?.close() },
            onMine: { [weak self] entry in self?.mine(entry) }
        )
        let hostingView = NSHostingView(rootView: content)
        hostingView.frame = NSRect(x: 0, y: 0, width: 340, height: 10)
        let fitting = hostingView.fittingSize
        hostingView.frame = NSRect(x: 0, y: 0, width: 340, height: fitting.height)

        let panel = self.panel ?? makePanel()
        panel.contentView = hostingView
        panel.setContentSize(NSSize(width: 340, height: fitting.height))
        position(panel, near: result.anchor)
        panel.orderFrontRegardless()
        self.panel = panel
    }

    func close() {
        panel?.orderOut(nil)
        viewModel = nil
    }

    private func makePanel() -> NSPanel {
        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 340, height: 10),
            styleMask: [.nonactivatingPanel, .borderless],
            backing: .buffered,
            defer: false
        )
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.hasShadow = true
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.hidesOnDeactivate = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        return panel
    }

    /// Mirrors `positionDict()` in app.js: offset below-right of the cursor,
    /// clamped to the screen, flipping above the cursor if it would overflow.
    private func position(_ panel: NSPanel, near anchor: NSPoint) {
        let pad: CGFloat = 12
        let size = panel.frame.size
        guard let screen = NSScreen.screens.first(where: { $0.frame.contains(anchor) }) ?? NSScreen.main else {
            panel.setFrameOrigin(anchor)
            return
        }
        let bounds = screen.visibleFrame

        var originX = anchor.x + 8
        var originTopY = anchor.y - 14 // top edge of panel, 14pt below the cursor (y-up)

        if originX + size.width + pad > bounds.maxX {
            originX = bounds.maxX - size.width - pad
        }
        originX = max(originX, bounds.minX + pad)

        var originY = originTopY - size.height
        if originY < bounds.minY + pad {
            // Would overflow the bottom of the screen — show above the cursor instead.
            originTopY = anchor.y + 14 + size.height
            originY = originTopY - size.height
        }
        originY = min(originY, bounds.maxY - size.height - pad)

        panel.setFrameOrigin(NSPoint(x: originX, y: originY))
    }

    private func mine(_ entry: DictEntry) {
        guard let viewModel else { return }
        let result = viewModel.result
        viewModel.miningEntryIDs.insert(entry.id)
        viewModel.errorMessage = nil

        let payload = MineCardPayload(
            lemma: result.token.lemma,
            expression: entry.kanji.first ?? entry.kana.first ?? result.token.lemma,
            reading: entry.kana.first ?? result.token.reading,
            pos: result.token.pos,
            deck: "AnimePi Immersion",
            model: "AnimePi Immersion",
            fields: [
                "Front": entry.kanji.first ?? entry.kana.first ?? result.token.lemma,
                "Back": entry.senses.map { $0.gloss.joined(separator: "; ") }.joined(separator: " / "),
                "Sentence": result.sentence,
                "Source": "AnimePiDict (\(result.sourceApp))",
            ]
        )

        Task {
            do {
                try await AnimePiClient.shared.mine(payload)
                viewModel.miningEntryIDs.remove(entry.id)
                viewModel.minedEntryIDs.insert(entry.id)
            } catch {
                viewModel.miningEntryIDs.remove(entry.id)
                viewModel.errorMessage = error.localizedDescription
            }
        }
    }
}
