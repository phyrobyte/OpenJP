import Foundation

/// Mirrors the token dicts returned by `POST /api/jp/tokenize` in animepi_app/japanese.py.
struct Token: Codable, Identifiable {
    var id: String { "\(surface)-\(reading)-\(lemma)" }
    let surface: String
    let reading: String
    let lemma: String
    let pos: String
    let content: Bool
    let furigana: [[String]]
    let pitch: [Int]
}

struct TokenizeResponse: Codable {
    let results: [[Token]]?
    let tokens: [Token]?
    let error: String?
}

/// Mirrors an entry dict returned by `GET /api/jp/lookup` (built from JMdict + Kanjium pitch data).
struct DictSense: Codable {
    let pos: [String]
    let gloss: [String]
}

struct DictPitch: Codable {
    let reading: String
    let accents: [Int]
}

struct DictEntry: Codable, Identifiable {
    var id: String { rawId ?? UUID().uuidString }
    let rawId: String?
    let kanji: [String]
    let kana: [String]
    let senses: [DictSense]
    let pitch: [DictPitch]
    let source: String?

    enum CodingKeys: String, CodingKey {
        case rawId = "id"
        case kanji, kana, senses, pitch, source
    }

    // jmdict-simplified's "id" is normally a numeric string, but decode
    // leniently in case it ever comes through as a raw JSON number.
    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        if let idString = try? container.decode(String.self, forKey: .rawId) {
            rawId = idString
        } else if let idInt = try? container.decode(Int.self, forKey: .rawId) {
            rawId = String(idInt)
        } else {
            rawId = nil
        }
        kanji = try container.decodeIfPresent([String].self, forKey: .kanji) ?? []
        kana = try container.decodeIfPresent([String].self, forKey: .kana) ?? []
        senses = try container.decodeIfPresent([DictSense].self, forKey: .senses) ?? []
        pitch = try container.decodeIfPresent([DictPitch].self, forKey: .pitch) ?? []
        source = try container.decodeIfPresent(String.self, forKey: .source)
    }
}

struct LookupResponse: Codable {
    let entries: [DictEntry]
    let errors: [String]?
}

struct AuthUser: Codable {
    let id: String
    let username: String
    let displayName: String?
    let role: String?

    enum CodingKeys: String, CodingKey {
        case id, username, role
        case displayName = "display_name"
    }
}

struct AuthStatusResponse: Codable {
    let user: AuthUser?
}

struct AuthLoginResponse: Codable {
    let ok: Bool?
    let user: AuthUser?
    let error: String?
}

struct APIErrorPayload: Codable {
    let error: String?
}

enum CaptureMode: String, CaseIterable, Identifiable {
    case automatic
    case accessibilityOnly
    case ocrOnly

    var id: String { rawValue }

    var label: String {
        switch self {
        case .automatic: return "Automatic (Accessibility, then OCR)"
        case .accessibilityOnly: return "Accessibility only"
        case .ocrOnly: return "OCR only"
        }
    }

    static var current: CaptureMode {
        CaptureMode(rawValue: UserDefaults.standard.string(forKey: SettingsKeys.captureMode) ?? "") ?? .automatic
    }
}
