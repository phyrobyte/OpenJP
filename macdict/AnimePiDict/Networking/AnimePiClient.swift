import Foundation

enum AnimePiError: LocalizedError {
    case noBaseURL
    case invalidURL
    case http(Int, String)
    case decoding(Error)
    case transport(Error)

    var errorDescription: String? {
        switch self {
        case .noBaseURL:
            return "Set your AnimePi server address in Settings first."
        case .invalidURL:
            return "That AnimePi server address doesn't look like a valid URL."
        case .http(let status, let message):
            return message.isEmpty ? "AnimePi server returned HTTP \(status)." : message
        case .decoding(let error):
            return "Couldn't parse the AnimePi server's response: \(error.localizedDescription)"
        case .transport(let error):
            return error.localizedDescription
        }
    }
}

/// Talks to the same `/api/jp/*`, `/api/auth/*`, and `/api/learning/anki-queue`
/// endpoints the AnimePi web player already uses — see animepi_deploy/animepi_web.py.
/// Session auth is a cookie (`animepi_session`) set by `/api/auth/login`; URLSession's
/// shared HTTPCookieStorage stores and replays it automatically, same as a browser.
final class AnimePiClient {
    static let shared = AnimePiClient()

    private let session: URLSession
    private let decoder = JSONDecoder()
    private let encoder = JSONEncoder()

    private init() {
        let config = URLSessionConfiguration.default
        config.httpCookieStorage = HTTPCookieStorage.shared
        config.httpCookieAcceptPolicy = .always
        config.httpShouldSetCookies = true
        config.timeoutIntervalForRequest = 12
        self.session = URLSession(configuration: config)
    }

    var baseURL: URL? {
        guard let raw = UserDefaults.standard.string(forKey: SettingsKeys.baseURL), !raw.isEmpty else {
            return nil
        }
        return URL(string: raw)
    }

    private func url(_ path: String, query: [String: String] = [:]) throws -> URL {
        guard let base = baseURL else { throw AnimePiError.noBaseURL }
        guard var components = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false) else {
            throw AnimePiError.invalidURL
        }
        if !query.isEmpty {
            components.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) }
        }
        guard let resolved = components.url else { throw AnimePiError.invalidURL }
        return resolved
    }

    private func send<T: Decodable>(_ request: URLRequest, allowReauth: Bool = true) async throws -> T {
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw AnimePiError.transport(error)
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0

        // A dropped session is the normal failure mode for a long-running
        // menu bar app, so recover from it silently rather than making the
        // user notice and re-login by hand. `allowReauth: false` on the retry
        // (and on /api/auth/* itself) keeps this from recursing.
        if status == 401, allowReauth, let host = baseURL?.host,
           let stored = CredentialStore.load(host: host) {
            Log.network.info("session rejected, re-authenticating as \(stored.username, privacy: .public)")
            do {
                _ = try await login(username: stored.username, password: stored.password, persist: false)
            } catch {
                Log.network.error("re-authentication failed: \(error.localizedDescription, privacy: .public)")
                throw AnimePiError.http(401, "Session expired and automatic sign-in failed. Log in again in Settings.")
            }
            return try await send(request, allowReauth: false)
        }

        if status < 200 || status >= 300 {
            let message = (try? decoder.decode(APIErrorPayload.self, from: data))?.error ?? ""
            throw AnimePiError.http(status, message)
        }
        do {
            return try decoder.decode(T.self, from: data)
        } catch {
            throw AnimePiError.decoding(error)
        }
    }

    private func jsonRequest(_ url: URL, method: String, body: Encodable? = nil) throws -> URLRequest {
        var request = URLRequest(url: url)
        request.httpMethod = method
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try encoder.encode(AnyEncodable(body))
        }
        return request
    }

    // MARK: Auth

    @discardableResult
    func login(username: String, password: String, persist: Bool = true) async throws -> AuthUser? {
        let request = try jsonRequest(try url("/api/auth/login"), method: "POST", body: [
            "username": username, "password": password,
        ])
        let result: AuthLoginResponse = try await send(request, allowReauth: false)
        if let error = result.error, result.ok != true {
            throw AnimePiError.http(401, error)
        }
        if persist, let host = baseURL?.host {
            CredentialStore.save(username: username, password: password, host: host)
        }
        return result.user
    }

    func authStatus() async throws -> AuthUser? {
        let request = URLRequest(url: try url("/api/auth/status"))
        let result: AuthStatusResponse = try await send(request, allowReauth: false)
        return result.user
    }

    // MARK: Dictionary

    /// Sends raw captured lines to the Pi's SudachiPy tokenizer — do not
    /// reimplement Japanese word segmentation client-side.
    func tokenize(lines: [String]) async throws -> [[Token]] {
        let request = try jsonRequest(try url("/api/jp/tokenize"), method: "POST", body: ["texts": lines])
        let result: TokenizeResponse = try await send(request)
        if let error = result.error {
            throw AnimePiError.http(503, error)
        }
        return result.results ?? []
    }

    func lookup(word: String, sources: [String] = ["local"]) async throws -> [DictEntry] {
        let request = URLRequest(url: try url("/api/jp/lookup", query: [
            "q": word, "sources": sources.joined(separator: ","),
        ]))
        let result: LookupResponse = try await send(request)
        return result.entries
    }

    // MARK: Mining
    // Reuses the site's existing anki-queue endpoint (same payload createDictCard()
    // builds in app.js) — this is the natural drop-in point once the in-progress
    // AnimePi built-in SRS gets its own endpoint; only this call needs to move.

    func mine(_ payload: MineCardPayload) async throws {
        let request = try jsonRequest(try url("/api/learning/anki-queue"), method: "POST", body: payload)
        struct Ack: Decodable {}
        let _: Ack = try await send(request)
    }
}

struct MineCardPayload: Encodable {
    var lemma: String
    var expression: String
    var reading: String
    var pos: String
    var deck: String
    var model: String
    var fields: [String: String]
    var video: String = ""
    var title: String = ""
}

/// Type-erasing wrapper so `jsonRequest` can accept either a Codable payload
/// or an inline `[String: String]` dictionary literal.
private struct AnyEncodable: Encodable {
    private let encodeClosure: (Encoder) throws -> Void
    init(_ wrapped: Encodable) {
        encodeClosure = wrapped.encode
    }
    func encode(to encoder: Encoder) throws { try encodeClosure(encoder) }
}

enum SettingsKeys {
    static let baseURL = "animepi.baseURL"
    static let dictionarySources = "animepi.dictionarySources"
    static let hotkeyKeyCode = "animepi.hotkey.keyCode"
    static let hotkeyModifiers = "animepi.hotkey.modifiers"
    static let captureMode = "animepi.captureMode"
    static let username = "animepi.username"
}
