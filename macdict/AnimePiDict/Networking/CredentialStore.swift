import Foundation
import Security

/// Stores the AnimePi login in the user's Keychain so the app can silently
/// re-authenticate when its session cookie expires or is lost.
///
/// The cookie alone is not enough to rely on: it is per-host (so it stops
/// applying the moment the Pi's DHCP address changes), and HTTPCookieStorage
/// only flushes to disk on a clean exit. Without stored credentials, every
/// such event surfaces to the user as an opaque "Authentication required."
enum CredentialStore {
    private static let service = "com.animepi.dict.credentials"

    static func save(username: String, password: String, host: String) {
        guard let data = password.data(using: .utf8) else { return }
        let account = "\(username)@\(host)"
        // Delete first: SecItemAdd fails with errSecDuplicateItem otherwise.
        SecItemDelete([
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: account,
        ] as CFDictionary)
        SecItemAdd([
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: account,
            kSecValueData: data,
        ] as CFDictionary, nil)
        UserDefaults.standard.set(username, forKey: SettingsKeys.username)
    }

    static func load(host: String) -> (username: String, password: String)? {
        guard let username = UserDefaults.standard.string(forKey: SettingsKeys.username),
              !username.isEmpty else { return nil }
        var item: CFTypeRef?
        let status = SecItemCopyMatching([
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: "\(username)@\(host)",
            kSecReturnData: true,
            kSecMatchLimit: kSecMatchLimitOne,
        ] as CFDictionary, &item)
        guard status == errSecSuccess,
              let data = item as? Data,
              let password = String(data: data, encoding: .utf8) else { return nil }
        return (username, password)
    }

    static func clear(host: String) {
        guard let username = UserDefaults.standard.string(forKey: SettingsKeys.username) else { return }
        SecItemDelete([
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: "\(username)@\(host)",
        ] as CFDictionary)
        UserDefaults.standard.removeObject(forKey: SettingsKeys.username)
    }
}
