import SwiftUI

/// Holds the mutable "Mine" button state for one popup presentation, so
/// `DictPopupPanel` can update it in place without recreating the view.
final class PopupViewModel: ObservableObject {
    let result: LookupResult
    @Published var minedEntryIDs: Set<String> = []
    @Published var miningEntryIDs: Set<String> = []
    @Published var errorMessage: String?

    init(result: LookupResult) {
        self.result = result
    }
}

/// SwiftUI port of `.dict-popup` / `renderDict()` in animepi_deploy/web/app.js
/// and styles.css — same layout, same colors, same "Add to Anki" affordance
/// (wired to the same `/api/learning/anki-queue` endpoint).
struct DictPopupView: View {
    @ObservedObject var viewModel: PopupViewModel
    var onClose: () -> Void
    var onMine: (DictEntry) -> Void

    private var result: LookupResult { viewModel.result }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            header
            if let errorMessage = viewModel.errorMessage {
                Text(errorMessage).foregroundColor(DictTheme.muted).font(.system(size: 13))
            }
            if result.entries.isEmpty {
                Text("No dictionary entry.")
                    .foregroundColor(DictTheme.muted)
                    .font(.system(size: 13))
            } else {
                ForEach(Array(result.entries.prefix(12))) { entry in
                    DictEntryRow(
                        entry: entry,
                        fallbackTerm: result.token.lemma,
                        isMined: viewModel.minedEntryIDs.contains(entry.id),
                        isMining: viewModel.miningEntryIDs.contains(entry.id),
                        onMine: { onMine(entry) }
                    )
                    Divider().overlay(DictTheme.border)
                }
            }
            dictionaryLinks
        }
        .padding(13)
        .frame(width: 340, alignment: .leading)
        .fixedSize(horizontal: false, vertical: true)
        .background(DictTheme.background)
        .clipShape(RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(DictTheme.border, lineWidth: 1))
        .shadow(color: .black.opacity(0.6), radius: 25, x: 0, y: 9)
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline) {
            let pitchClass = PitchAccentClass.classify(pitch: result.token.pitch, reading: result.token.reading)
            Text(result.token.lemma)
                .font(.system(size: 20, weight: .bold))
                .foregroundColor(pitchClass?.color ?? DictTheme.text)
                .underline(pitchClass != nil, color: pitchClass?.color)
            if !result.token.reading.isEmpty {
                Text(result.token.reading)
                    .font(.system(size: 13))
                    .foregroundColor(DictTheme.pink)
            }
            Spacer()
            Button(action: onClose) {
                Text("Close")
                    .font(.system(size: 12))
                    .foregroundColor(DictTheme.muted)
            }
            .buttonStyle(.plain)
        }
    }

    private var dictionaryLinks: some View {
        let word = result.token.lemma
        let providers: [(String, String)] = [
            ("Jisho", "https://jisho.org/search/\(word)"),
            ("Weblio", "https://www.weblio.jp/content/\(word)"),
            ("Kotobank", "https://kotobank.jp/word/\(word)"),
            ("JPDB", "https://jpdb.io/search?q=\(word)"),
        ]
        return HStack(spacing: 12) {
            ForEach(providers, id: \.0) { name, urlString in
                if let url = URL(string: urlString.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? urlString) {
                    Link(name, destination: url)
                        .font(.system(size: 12))
                        .foregroundColor(DictTheme.pink)
                }
            }
        }
        .padding(.top, 2)
    }
}

private struct DictEntryRow: View {
    let entry: DictEntry
    let fallbackTerm: String
    let isMined: Bool
    let isMining: Bool
    var onMine: () -> Void

    private var term: String { entry.kanji.first ?? entry.kana.first ?? fallbackTerm }
    private var reading: String { entry.kana.first ?? "" }
    private var pitchText: String {
        entry.pitch.map { "\($0.reading)[\($0.accents.map(String.init).joined(separator: ","))]" }.joined(separator: " ")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(term).font(.system(size: 16, weight: .bold)).foregroundColor(DictTheme.text)
                if !reading.isEmpty {
                    Text(reading).font(.system(size: 13)).foregroundColor(DictTheme.pink)
                }
                if !pitchText.isEmpty {
                    Text(pitchText).font(.system(size: 11)).foregroundColor(DictTheme.muted)
                }
                if let source = entry.source {
                    Text(source).font(.system(size: 10)).foregroundColor(DictTheme.muted)
                }
                Spacer()
                mineButton
            }
            VStack(alignment: .leading, spacing: 2) {
                ForEach(Array(entry.senses.enumerated()), id: \.offset) { _, sense in
                    HStack(alignment: .top, spacing: 4) {
                        Text("\u{2022}").foregroundColor(DictTheme.muted)
                        (
                            Text(sense.pos.joined(separator: ", ")).italic().foregroundColor(DictTheme.muted).font(.system(size: 11))
                            + Text("  " + sense.gloss.joined(separator: "; ")).foregroundColor(DictTheme.text).font(.system(size: 13))
                        )
                    }
                }
            }
        }
        .padding(.vertical, 6)
    }

    private var mineButton: some View {
        Button(action: onMine) {
            Text(isMined ? "Added" : (isMining ? "..." : "Mine"))
                .font(.system(size: 11, weight: .bold))
                .padding(.horizontal, 10)
                .padding(.vertical, 2)
                .foregroundColor(DictTheme.pink)
                .background(DictTheme.pink.opacity(0.14))
                .clipShape(RoundedRectangle(cornerRadius: 6))
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(DictTheme.pink, lineWidth: 1))
        }
        .buttonStyle(.plain)
        .disabled(isMined || isMining)
        .opacity(isMined ? 0.6 : 1)
    }
}
