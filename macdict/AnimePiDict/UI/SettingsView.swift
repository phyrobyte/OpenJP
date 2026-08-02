import SwiftUI

@MainActor
final class SettingsViewModel: ObservableObject {
    @Published var baseURL: String = UserDefaults.standard.string(forKey: SettingsKeys.baseURL) ?? ""
    @Published var username: String = ""
    @Published var password: String = ""
    @Published var captureMode: CaptureMode = .current
    @Published var statusMessage: String = ""
    @Published var isBusy: Bool = false
    @Published var loggedInAs: String?

    @Published var accessibilityTrusted: Bool = PermissionsManager.isAccessibilityTrusted
    @Published var screenRecordingGranted: Bool = PermissionsManager.isScreenRecordingGranted

    func saveBaseURL() {
        UserDefaults.standard.set(baseURL.trimmingCharacters(in: .whitespaces), forKey: SettingsKeys.baseURL)
        statusMessage = "Saved server address."
    }

    func saveCaptureMode() {
        UserDefaults.standard.set(captureMode.rawValue, forKey: SettingsKeys.captureMode)
    }

    func refreshPermissions() {
        accessibilityTrusted = PermissionsManager.isAccessibilityTrusted
        screenRecordingGranted = PermissionsManager.isScreenRecordingGranted
    }

    func checkAuthStatus() {
        Task {
            do {
                let user = try await AnimePiClient.shared.authStatus()
                loggedInAs = user?.displayName ?? user?.username
            } catch {
                loggedInAs = nil
            }
        }
    }

    func login() {
        guard !username.isEmpty, !password.isEmpty else {
            statusMessage = "Enter your AnimePi username and password."
            return
        }
        isBusy = true
        statusMessage = ""
        Task {
            do {
                let user = try await AnimePiClient.shared.login(username: username, password: password)
                loggedInAs = user?.displayName ?? user?.username
                statusMessage = "Logged in."
                password = ""
            } catch {
                statusMessage = error.localizedDescription
            }
            isBusy = false
        }
    }
}

struct SettingsView: View {
    @StateObject private var viewModel = SettingsViewModel()

    var body: some View {
        // ScrollView, not a bare Form, because the window's size is now
        // fixed (see AnimePiDictApp.showSettings) — content that grows
        // taller than the window needs to scroll instead of trying to
        // resize the window, which is what caused the layout crash.
        ScrollView {
        Form {
            Section("AnimePi server") {
                TextField("Server URL", text: $viewModel.baseURL)
                    .onSubmit { viewModel.saveBaseURL() }
                // Prefer the mDNS name over a literal IP: the Pi is on DHCP and
                // its address does change, which silently breaks every stored
                // URL. `.local` resolves by name and survives that.
                Text("e.g. http://raspberrypi.local:8090")
                    .font(.caption)
                    .foregroundColor(.secondary)
                Button("Save address") { viewModel.saveBaseURL() }

                if let loggedInAs = viewModel.loggedInAs {
                    Text("Logged in as \(loggedInAs)").foregroundColor(.secondary)
                } else {
                    TextField("Username", text: $viewModel.username)
                    SecureField("Password", text: $viewModel.password)
                    Button(viewModel.isBusy ? "Logging in…" : "Log in") { viewModel.login() }
                        .disabled(viewModel.isBusy)
                }
                if !viewModel.statusMessage.isEmpty {
                    Text(viewModel.statusMessage).font(.caption).foregroundColor(.secondary)
                }
            }

            Section("Lookup") {
                Picker("Text capture", selection: $viewModel.captureMode) {
                    ForEach(CaptureMode.allCases) { mode in
                        Text(mode.label).tag(mode)
                    }
                }
                .onChange(of: viewModel.captureMode) { _, _ in viewModel.saveCaptureMode() }

                HStack {
                    Text("Hotkey")
                    Spacer()
                    Text("⌥⇧D").foregroundColor(.secondary)
                }
            }

            Section("Permissions") {
                permissionRow(
                    title: "Accessibility",
                    detail: "Reads selected text under the cursor.",
                    granted: viewModel.accessibilityTrusted,
                    grant: { PermissionsManager.promptAccessibilityIfNeeded() },
                    openSettings: PermissionsManager.openAccessibilitySettings
                )
                permissionRow(
                    title: "Screen Recording",
                    detail: "Needed for OCR fallback (video subtitles, images).",
                    granted: viewModel.screenRecordingGranted,
                    grant: { PermissionsManager.requestScreenRecording() },
                    openSettings: PermissionsManager.openScreenRecordingSettings
                )
                Button("Refresh permission status") { viewModel.refreshPermissions() }
            }
        }
        .padding(20)
        }
        .frame(width: 420, height: 520)
        .onAppear {
            viewModel.checkAuthStatus()
            viewModel.refreshPermissions()
        }
    }

    private func permissionRow(title: String, detail: String, granted: Bool, grant: @escaping () -> Void, openSettings: @escaping () -> Void) -> some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Image(systemName: granted ? "checkmark.circle.fill" : "exclamationmark.circle.fill")
                        .foregroundColor(granted ? .green : .orange)
                    Text(title).fontWeight(.medium)
                }
                Text(detail).font(.caption).foregroundColor(.secondary)
            }
            Spacer()
            Button("Grant…") { grant(); openSettings() }
                .disabled(granted)
                .opacity(granted ? 0 : 1)
        }
    }
}
