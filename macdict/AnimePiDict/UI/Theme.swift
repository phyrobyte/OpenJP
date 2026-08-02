import SwiftUI

/// Colors lifted directly from animepi_deploy/web/styles.css so the native
/// popup reads as the same tool as the website's `.dict-popup`.
enum DictTheme {
    static let background = Color(hex: 0x14161D)
    static let border = Color.white.opacity(0.14)
    static let text = Color(hex: 0xF7F7FB)
    static let muted = Color(hex: 0xA7ABB7)
    static let pink = Color(hex: 0xFF9CCC)

    static let pitchHeiban = Color(hex: 0x6FB7FF)
    static let pitchAtamadaka = Color(hex: 0xFF7A7A)
    static let pitchNakadaka = Color(hex: 0xFFC061)
    static let pitchOdaka = Color(hex: 0x7EE0A2)
}

enum PitchAccentClass {
    case heiban, atamadaka, nakadaka, odaka

    var color: Color {
        switch self {
        case .heiban: return DictTheme.pitchHeiban
        case .atamadaka: return DictTheme.pitchAtamadaka
        case .nakadaka: return DictTheme.pitchNakadaka
        case .odaka: return DictTheme.pitchOdaka
        }
    }

    /// Mirrors `pitchClass()` in animepi_deploy/web/app.js (AJT-style
    /// heiban/atamadaka/nakadaka/odaka classification).
    static func classify(pitch: [Int], reading: String) -> PitchAccentClass? {
        guard let accent = pitch.first else { return nil }
        let mora = moraCount(reading)
        if accent == 0 { return .heiban }
        if accent == 1 { return .atamadaka }
        if accent >= mora { return .odaka }
        return .nakadaka
    }

    private static let smallKana: Set<Character> = ["ゃ", "ゅ", "ょ", "ャ", "ュ", "ョ"]
    private static func moraCount(_ reading: String) -> Int {
        reading.filter { !smallKana.contains($0) }.count
    }
}

extension Color {
    init(hex: UInt32) {
        let r = Double((hex >> 16) & 0xFF) / 255
        let g = Double((hex >> 8) & 0xFF) / 255
        let b = Double(hex & 0xFF) / 255
        self.init(red: r, green: g, blue: b)
    }
}
