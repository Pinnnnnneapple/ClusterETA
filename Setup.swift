import AppKit
import SwiftUI
import UniformTypeIdentifiers
import UserNotifications

private struct SetupHost: Decodable, Identifiable {
    let name: String
    let target: String
    let scheduler: String
    let pattern: String
    let file: String
    let marker: String

    var id: String { name }
}

private struct SetupReply: Decodable {
    let status: String
    let hosts: [SetupHost]?
    let aliases: [String]?
}

private struct SetupTemplate: Codable {
    var version = 1
    let scheduler: String
    let refreshMinutes: Int
    let notifyJobs: Bool
    let uiLanguage: String
}

private enum SetupService {
    enum Failure: Error {
        case missingResource, invalidRequest, invalidResponse, invalidTemplate
    }

    static func request(_ fields: [String: String]) async throws -> SetupReply {
        guard let script = Bundle.main.url(forResource: "setup_host", withExtension: "py"),
              let python = LocalPython.executable else {
            throw Failure.missingResource
        }
        return try await Task.detached(priority: .utility) {
            let payload = try JSONEncoder().encode(fields)
            guard payload.count < 65_536 else { throw Failure.invalidRequest }
            let process = Process()
            let input = Pipe()
            let output = Pipe()
            process.executableURL = python
            process.arguments = LocalPython.arguments(for: script)
            process.standardInput = input
            process.standardOutput = output
            process.standardError = FileHandle.nullDevice
            try process.run()
            input.fileHandleForReading.closeFile()
            output.fileHandleForWriting.closeFile()
            do {
                try input.fileHandleForWriting.write(contentsOf: payload)
                try input.fileHandleForWriting.close()
            } catch {
                try? input.fileHandleForWriting.close()
                process.waitUntilExit()
                throw error
            }
            let result = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            guard let reply = try? JSONDecoder().decode(SetupReply.self, from: result) else {
                throw Failure.invalidResponse
            }
            return reply
        }.value
    }
}

@MainActor
struct SetupView: View {
    let onSaved: () -> Void
    let onDemo: () -> Void

    private static let refreshOptions = [5, 10, 15, 30]
    private static let schedulers = ["auto", "lsf", "pbs", "slurm"]
    private static let languages = ["auto", "zh", "en"]

    @State private var target = ""
    @State private var name = ""
    @State private var scheduler = "auto"
    @State private var pattern = ""
    @State private var file = ""
    @State private var marker = ""
    @State private var refreshMinutes = 10
    @State private var notifyJobs = true
    @State private var language = "auto"
    @State private var alertEvents = Set(AlertEvent.defaults)
    @State private var systemNotifications: UNNotificationSettings?
    @State private var barkEnabled = false
    @State private var barkURL = ""
    @State private var barkSaved = false
    @State private var barkBusy = false
    @State private var barkFeedback: BarkFeedback?

    @State private var existing = ""
    @State private var hosts: [SetupHost] = []
    @State private var aliases: [String] = []
    @State private var showAdvanced = false
    @State private var showAI = false
    @State private var saving = false
    @State private var loading = true
    @State private var listError: String?
    @State private var saveError: String?
    @State private var notice: Notice?

    private enum Notice {
        case imported, exported, copied, preferences
    }

    private enum BarkFeedback {
        case saved, removed, sent, invalidURL, keychainError, testFailed
    }

    private var editing: Bool { !existing.isEmpty }

    private func tr(_ en: String, _ zh: String) -> String {
        let useChinese = language == "zh" ||
            (language == "auto" && Locale.preferredLanguages.first?.hasPrefix("zh") == true)
        return useChinese ? zh : en
    }

    var body: some View {
        VStack(spacing: 0) {
            header
                .padding(.horizontal, 30)
                .padding(.vertical, 23)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    connection
                    DisclosureGroup(isExpanded: $showAdvanced) {
                        advanced
                            .padding(.top, 13)
                    } label: {
                        Text(tr("Advanced options", "高级选项"))
                            .font(.callout.weight(.medium))
                    }
                    notifications
                    if let listError {
                        HStack(alignment: .top, spacing: 8) {
                            message(errorText(listError), icon: "exclamationmark.circle", color: .orange)
                            Spacer(minLength: 8)
                            Button(tr("Retry", "重试")) { Task { await loadHosts() } }
                                .buttonStyle(.link)
                                .disabled(loading)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 30)
                .padding(.vertical, 22)
                .disabled(saving)
            }
            if let saveError {
                message(errorText(saveError), icon: "exclamationmark.circle", color: .orange)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 30)
                    .padding(.bottom, 12)
            } else if let notice {
                message(noticeText(notice), icon: "checkmark.circle", color: .green)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 30)
                    .padding(.bottom, 12)
            }
            Divider()
            footer
                .padding(.horizontal, 30)
                .padding(.vertical, 16)
        }
        .frame(minWidth: 490, idealWidth: 550, minHeight: 500, idealHeight: 610)
        .background(Color(nsColor: .windowBackgroundColor))
        .task {
            loadPreferences()
            barkSaved = await Task.detached(priority: .utility) { BarkCredential.isSaved() }.value
            await checkNotificationPermission()
            await loadHosts()
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            Task { await checkNotificationPermission() }
        }
    }

    private var header: some View {
        HStack(spacing: 15) {
            Image(systemName: "waveform.path.ecg")
                .font(.system(size: 26, weight: .medium))
                .foregroundStyle(Color.accentColor)
                .frame(width: 53, height: 53)
                .background(Color.accentColor.opacity(0.12), in: RoundedRectangle(cornerRadius: 14))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 5) {
                Text("ClusterETA")
                    .font(.system(size: 29, weight: .semibold))
                Text(tr("See your cluster jobs and when they’ll finish.", "查看集群作业状态和预计完成时间。"))
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
    }

    private var connection: some View {
        VStack(alignment: .leading, spacing: 9) {
            if !hosts.isEmpty {
                Picker(tr("Connection", "连接"), selection: $existing) {
                    Text(tr("Add a cluster", "添加集群")).tag("")
                    ForEach(hosts) { host in
                        Text(verbatim: host.name).tag(host.name)
                    }
                }
                .onChange(of: existing) { _, selection in
                    applyHost(selection)
                }
                .padding(.bottom, 4)
            }
            Text(tr("Server address", "服务器地址"))
                .font(.headline)
            HStack(spacing: 8) {
                TextField("cluster / user@host", text: $target)
                    .accessibilityLabel(tr("Server address", "服务器地址"))
                    .font(.system(.body, design: .monospaced))
                    .textFieldStyle(.roundedBorder)
                    .disabled(editing)
                    .onSubmit {
                        if canSave { saveHost() }
                    }
                if !aliases.isEmpty && !editing {
                    Menu {
                        ForEach(aliases, id: \.self) { alias in
                            Button { target = alias } label: { Text(verbatim: alias) }
                        }
                    } label: {
                        Label(tr("SSH aliases", "SSH 别名"), systemImage: "list.bullet")
                            .labelStyle(.iconOnly)
                    }
                    .fixedSize()
                }
            }
            Text(editing
                 ? tr("Change the progress rule or app preferences below.", "可在下方修改进度规则或应用偏好。")
                 : tr("Use an SSH alias or user@host that already works without a password prompt.",
                      "填写已能免密登录的 SSH 别名或 用户名@服务器地址。"))
                .font(.callout)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var advanced: some View {
        VStack(alignment: .leading, spacing: 16) {
            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 9) {
                field(tr("Display name", "显示名称"), placeholder: tr("Optional", "可留空"), value: $name)
                    .disabled(editing)
                GridRow {
                    Text(tr("Scheduler", "调度器"))
                    Picker(tr("Scheduler", "调度器"), selection: $scheduler) {
                        Text(tr("Auto-detect", "自动检测")).tag("auto")
                        Text("LSF").tag("lsf")
                        Text("PBS").tag("pbs")
                        Text("Slurm").tag("slurm")
                        if !Self.schedulers.contains(scheduler) {
                            Text(verbatim: scheduler).tag(scheduler)
                        }
                    }
                    .labelsHidden()
                    .disabled(editing)
                }
                GridRow {
                    Text(tr("Refresh", "刷新"))
                    Picker(tr("Refresh", "刷新"), selection: $refreshMinutes) {
                        ForEach(Self.refreshOptions, id: \.self) { minutes in
                            Text(tr("Every \(minutes) minutes", "每 \(minutes) 分钟")).tag(minutes)
                        }
                    }
                    .labelsHidden()
                }
                GridRow {
                    Text(tr("Language", "语言"))
                    Picker(tr("Language", "语言"), selection: $language) {
                        Text(tr("System", "跟随系统")).tag("auto")
                        Text("简体中文").tag("zh")
                        Text("English").tag("en")
                    }
                    .labelsHidden()
                }
            }
            Button(tr("Save preferences only", "仅保存应用偏好"), action: savePreferencesOnly)
            Divider()
            progressRule
            Divider()
            templates
            DisclosureGroup(isExpanded: $showAI) {
                aiSnippets
                    .padding(.top, 8)
            } label: {
                Text(tr("AI client setup for demo data", "AI 客户端配置（演示数据）"))
            }
        }
        .font(.callout)
        .padding(15)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 12))
    }

    private var notifications: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(tr("Job alerts", "作业通知")).font(.headline)
            Toggle(tr("macOS notifications", "macOS 通知"), isOn: $notifyJobs)
                .toggleStyle(.switch)
            HStack(spacing: 8) {
                Text(notificationPermissionLabel).foregroundStyle(.secondary)
                if systemNotifications != nil {
                    Button(systemNotifications?.authorizationStatus == .notDetermined
                           ? tr("Allow notifications", "允许通知")
                           : tr("System Settings", "系统设置"), action: manageNotificationPermission)
                        .buttonStyle(.link)
                }
            }
            Divider()
            Toggle(tr("Send to iPhone with Bark", "用 Bark 发送到 iPhone"), isOn: $barkEnabled)
                .toggleStyle(.switch)
                .disabled(!barkSaved || barkBusy)
            Text(tr("Bark receives the job alert text. ClusterETA stores the push URL in your Mac’s Keychain.",
                    "Bark 会收到作业通知正文。ClusterETA 将推送网址存到 Mac 的钥匙串。"))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            SecureField(barkSaved ? tr("Saved in Keychain · paste to replace", "已存入钥匙串 · 粘贴可替换")
                        : tr("Paste Bark push URL", "粘贴 Bark 推送网址"), text: $barkURL)
                .accessibilityLabel(tr("Bark push URL", "Bark 推送网址"))
                .textFieldStyle(.roundedBorder)
                .privacySensitive()
                .disabled(barkBusy)
            HStack {
                Button(tr("Save URL", "保存网址"), action: saveBarkURL)
                    .disabled(trimmed(barkURL).isEmpty || barkBusy)
                Button(tr("Remove URL", "删除网址"), action: removeBarkURL)
                    .disabled(!barkSaved || barkBusy)
                Button(tr("Test Bark", "测试 Bark"), action: testBark)
                    .disabled(!barkSaved || barkBusy || !trimmed(barkURL).isEmpty)
                if barkBusy { ProgressView().controlSize(.small) }
            }
            if let barkFeedback {
                barkResult(barkFeedback)
            }
            Divider()
            Text(tr("Events for both channels", "两种通知渠道的事件")).fontWeight(.medium)
            LazyVGrid(columns: [GridItem(.flexible(), alignment: .leading), GridItem(.flexible(), alignment: .leading)], spacing: 7) {
                ForEach(AlertEvent.allCases) { event in
                    Toggle(tr(event.label.en, event.label.zh), isOn: Binding(
                        get: { alertEvents.contains(event.rawValue) },
                        set: { if $0 { alertEvents.insert(event.rawValue) } else { alertEvents.remove(event.rawValue) } }
                    ))
                    .toggleStyle(.checkbox)
                }
            }
            Button(tr("Save notification preferences", "保存通知偏好"), action: savePreferencesOnly)
                .disabled(barkBusy)
        }
        .font(.callout)
        .padding(15)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 12))
    }

    private var notificationPermissionLabel: String {
        guard let systemNotifications else { return tr("Checking macOS permission…", "正在检查 macOS 权限…") }
        switch systemNotifications.authorizationStatus {
        case .notDetermined: return tr("macOS permission has never been requested.", "尚未向 macOS 申请权限。")
        case .denied: return tr("Notifications are off in macOS System Settings.", "macOS 系统设置中已关闭通知。")
        case .provisional: return tr("macOS delivers notifications quietly.", "macOS 会静默发送通知。")
        case .authorized:
            return systemNotifications.alertSetting == .enabled
                ? tr("macOS allows alert banners.", "macOS 已允许通知横幅。")
                : tr("macOS allows notifications. Banners are off.", "macOS 已允许通知，横幅已关闭。")
        default: return tr("macOS permission is unavailable.", "无法核实 macOS 通知权限。")
        }
    }

    private func checkNotificationPermission() async {
        systemNotifications = await UNUserNotificationCenter.current().notificationSettings()
    }

    private func manageNotificationPermission() {
        if systemNotifications?.authorizationStatus == .notDetermined {
            Task {
                _ = try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert])
                await checkNotificationPermission()
            }
        } else if let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension") {
            NSWorkspace.shared.open(url)
        }
    }

    private func saveBarkURL() {
        let url = trimmed(barkURL)
        let zh = tr("en", "zh") == "zh"
        barkBusy = true
        barkFeedback = nil
        Task {
            defer { barkBusy = false }
            guard await JobAlerts.validate(url, zh: zh) else {
                barkFeedback = .invalidURL
                return
            }
            guard await Task.detached(priority: .utility, operation: { BarkCredential.save(url) }).value else {
                barkFeedback = .keychainError
                return
            }
            barkURL = ""
            barkSaved = true
            barkFeedback = .saved
        }
    }

    private func removeBarkURL() {
        barkBusy = true
        barkFeedback = nil
        Task {
            defer { barkBusy = false }
            guard await Task.detached(priority: .utility, operation: { BarkCredential.remove() }).value else {
                barkFeedback = .keychainError
                return
            }
            barkURL = ""
            barkSaved = false
            barkEnabled = false
            UserDefaults.standard.set(false, forKey: BarkCredential.enabledKey)
            barkFeedback = .removed
        }
    }

    private func testBark() {
        barkBusy = true
        barkFeedback = nil
        Task {
            defer { barkBusy = false }
            barkFeedback = await JobAlerts.test(zh: tr("en", "zh") == "zh") ? .sent : .testFailed
        }
    }

    private func barkResult(_ feedback: BarkFeedback) -> some View {
        let result: (text: String, success: Bool)
        switch feedback {
        case .saved: result = (tr("Bark URL saved in Keychain.", "Bark 网址已存入钥匙串。"), true)
        case .removed: result = (tr("Bark URL removed.", "Bark 网址已删除。"), true)
        case .sent: result = (tr("Bark accepted the test. Check your iPhone.", "Bark 已接收测试请求，请查看 iPhone。"), true)
        case .invalidURL: result = (tr("Check that you pasted the full HTTPS push URL from Bark.", "请检查是否粘贴了 Bark 中完整的 HTTPS 推送网址。"), false)
        case .keychainError: result = (tr("ClusterETA could not update the Keychain.", "ClusterETA 无法更新钥匙串。"), false)
        case .testFailed: result = (tr("Could not send the Bark test. Check the saved URL and try again.", "Bark 测试发送失败，请检查已保存的网址后重试。"), false)
        }
        return message(result.text, icon: result.success ? "checkmark.circle" : "exclamationmark.circle",
                       color: result.success ? .green : .orange)
    }

    private func field(_ label: String, placeholder: String, value: Binding<String>) -> some View {
        GridRow {
            Text(label)
            TextField(placeholder, text: value)
                .accessibilityLabel(label)
                .textFieldStyle(.roundedBorder)
        }
    }

    private var progressRule: some View {
        VStack(alignment: .leading, spacing: 9) {
            Text(tr("Log-based progress", "从日志读取进度"))
                .font(.callout.weight(.semibold))
            Text(tr("Use a new log for each run. End the last line with a counter and a newline. Clear all three fields to remove this rule.",
                    "每次运行使用新日志，最后一行以计数和换行符结尾。只填工作目录里的文件名。清空三项可移除规则。"))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 8) {
                field(tr("Job name pattern", "作业名模式"), placeholder: "train*", value: $pattern)
                field(tr("Log file", "日志文件"), placeholder: "run.log", value: $file)
                field(tr("Line marker", "行标记"), placeholder: "Step", value: $marker)
            }
            let exampleMarker = trimmed(marker).isEmpty ? "Step" : trimmed(marker)
            HStack(spacing: 8) {
                Text(tr("Example", "示例"))
                Text(verbatim: "\(exampleMarker) 3/10")
                    .font(.system(.caption, design: .monospaced))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Image(systemName: "arrow.right")
                    .accessibilityHidden(true)
                Text("30%")
                    .monospacedDigit()
                ProgressView(value: 0.3)
                    .frame(maxWidth: 92)
                    .accessibilityHidden(true)
            }
            .font(.caption)
            .foregroundStyle(.secondary)
        }
    }

    private var templates: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(tr("Settings template", "设置模板"))
                .font(.callout.weight(.semibold))
            Text(tr("Share the scheduler, refresh interval, notification setting, and language.",
                    "可共享调度器、刷新间隔、通知选项和语言。"))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Button(tr("Import JSON…", "导入 JSON…"), action: importTemplate)
                Button(tr("Export JSON…", "导出 JSON…"), action: exportTemplate)
            }
        }
    }

    private var aiSnippets: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(tr("Copy a snippet and add it to your AI client. It uses the sample jobs from this app.",
                    "复制配置并添加到 AI 客户端。配置使用应用内的示例作业。"))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            Menu {
                ForEach(["Codex", "Antigravity", "Claude Code", "Cursor"], id: \.self) { client in
                    Button { copySnippet(client) } label: { Text(verbatim: client) }
                }
            } label: {
                Label(tr("Copy demo snippet", "复制演示配置"), systemImage: "doc.on.doc")
            }
            .fixedSize()
        }
    }

    private var footer: some View {
        HStack(spacing: 12) {
            Button {
                onDemo()
            } label: {
                Label(tr("Try demo", "试用演示"), systemImage: "play.circle")
            }
            .disabled(saving)
            Spacer(minLength: 8)
            if saving {
                ProgressView()
                    .controlSize(.small)
                    .accessibilityLabel(tr("Saving connection", "正在保存连接"))
            }
            Button(editing ? tr("Save changes", "保存更改") : tr("Test & save", "测试并保存")) {
                saveHost()
            }
            .buttonStyle(.borderedProminent)
            .keyboardShortcut(.defaultAction)
            .disabled(!canSave)
        }
    }

    private var canSave: Bool { !saving && !loading && !trimmed(target).isEmpty }

    private func message(_ text: String, icon: String, color: Color) -> some View {
        Label {
            Text(text)
                .fixedSize(horizontal: false, vertical: true)
        } icon: {
            Image(systemName: icon)
                .foregroundStyle(color)
        }
        .font(.callout)
    }

    private func trimmed(_ value: String) -> String {
        value.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func loadPreferences() {
        let defaults = UserDefaults.standard
        let minutes = defaults.integer(forKey: "RefreshMinutes")
        if Self.refreshOptions.contains(minutes) { refreshMinutes = minutes }
        if let stored = defaults.object(forKey: "NotifyJobs") as? Bool { notifyJobs = stored }
        alertEvents = Set(defaults.stringArray(forKey: AlertEvent.preferencesKey) ?? AlertEvent.defaults)
        barkEnabled = defaults.bool(forKey: BarkCredential.enabledKey)
        if let stored = defaults.string(forKey: "UILanguage"), Self.languages.contains(stored) { language = stored }
    }

    private func loadHosts() async {
        loading = true
        defer { loading = false }
        do {
            let reply = try await SetupService.request(["action": "list"])
            guard reply.status == "ok" else {
                listError = reply.status
                return
            }
            hosts = reply.hosts ?? []
            aliases = Array(Set(reply.aliases ?? [])).sorted()
            listError = nil
        } catch {
            listError = helperError(error)
        }
    }

    private func applyHost(_ selection: String) {
        let host = hosts.first { $0.name == selection }
        target = host?.target ?? ""
        name = host?.name ?? ""
        scheduler = host?.scheduler ?? "auto"
        pattern = host?.pattern ?? ""
        file = host?.file ?? ""
        marker = host?.marker ?? ""
        saveError = nil
        notice = nil
    }

    private func saveHost() {
        guard canSave else { return }
        saveError = nil
        notice = nil
        let rules = [trimmed(pattern), trimmed(file), trimmed(marker)]
        guard rules.allSatisfy(\.isEmpty) || rules.allSatisfy({ !$0.isEmpty }) else {
            showAdvanced = true
            saveError = "rule"
            return
        }
        let fields = [
            "action": "save",
            "target": editing ? target : trimmed(target),
            "name": editing ? name : trimmed(name),
            "scheduler": scheduler,
            "pattern": rules[0],
            "file": rules[1],
            "marker": rules[2],
            "existing": existing,
        ]
        saving = true
        Task {
            defer { saving = false }
            do {
                let reply = try await SetupService.request(fields)
                guard reply.status == "ok" else {
                    if reply.status == "ambiguous" || reply.status == "invalid" { showAdvanced = true }
                    saveError = reply.status
                    return
                }
                storePreferences()
                onSaved()
            } catch {
                saveError = helperError(error)
            }
        }
    }

    private func storePreferences() {
        let defaults = UserDefaults.standard
        defaults.set(refreshMinutes, forKey: "RefreshMinutes")
        defaults.set(notifyJobs, forKey: "NotifyJobs")
        defaults.set(AlertEvent.allCases.map(\.rawValue).filter { alertEvents.contains($0) }, forKey: AlertEvent.preferencesKey)
        defaults.set(barkEnabled && barkSaved, forKey: BarkCredential.enabledKey)
        defaults.set(language, forKey: "UILanguage")
    }

    private func savePreferencesOnly() {
        storePreferences()
        saveError = nil
        notice = .preferences
        NotificationCenter.default.post(name: Notification.Name("ClusterETASetupPreferencesChanged"), object: nil)
    }

    private func importTemplate() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.json]
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.begin { response in
            if response == .OK, let url = panel.url { readTemplate(url) }
        }
    }

    private func readTemplate(_ url: URL) {
        do {
            let handle = try FileHandle(forReadingFrom: url)
            defer { try? handle.close() }
            let limit = 16_384
            let data = try handle.read(upToCount: limit + 1) ?? Data()
            guard data.count <= limit else { throw SetupService.Failure.invalidTemplate }
            let template = try JSONDecoder().decode(SetupTemplate.self, from: data)
            guard template.version == 1, Self.schedulers.contains(template.scheduler),
                  Self.refreshOptions.contains(template.refreshMinutes), Self.languages.contains(template.uiLanguage) else {
                throw SetupService.Failure.invalidTemplate
            }
            if !editing { scheduler = template.scheduler }
            refreshMinutes = template.refreshMinutes
            notifyJobs = template.notifyJobs
            language = template.uiLanguage
            saveError = nil
            notice = .imported
        } catch {
            notice = nil
            saveError = "templateImport"
        }
    }

    private func exportTemplate() {
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.json]
        panel.nameFieldStringValue = "clustereta-settings.json"
        panel.begin { response in
            if response == .OK, let url = panel.url { writeTemplate(url) }
        }
    }

    private func writeTemplate(_ url: URL) {
        do {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
            let template = SetupTemplate(
                scheduler: Self.schedulers.contains(scheduler) ? scheduler : "auto",
                refreshMinutes: refreshMinutes,
                notifyJobs: notifyJobs,
                uiLanguage: language
            )
            try encoder.encode(template).write(to: url, options: .atomic)
            saveError = nil
            notice = .exported
        } catch {
            notice = nil
            saveError = "templateExport"
        }
    }

    private func copySnippet(_ client: String) {
        guard let script = Bundle.main.url(forResource: "mcp_server", withExtension: "py"),
              let python = LocalPython.executable else {
            notice = nil
            saveError = "missingResource"
            return
        }
        let command = python.path
        let args = LocalPython.arguments(for: script) + ["--demo"]
        let snippet: String
        switch client {
        case "Codex":
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.withoutEscapingSlashes]
            guard let commandData = try? encoder.encode(command),
                  let commandLiteral = String(data: commandData, encoding: .utf8),
                  let argumentsData = try? encoder.encode(args),
                  let arguments = String(data: argumentsData, encoding: .utf8) else {
                return
            }
            snippet = "[mcp_servers.clustereta]\ncommand = \(commandLiteral)\nargs = \(arguments)\n"
        default:
            var server: [String: Any] = ["command": command, "args": args]
            if client == "Claude Code" { server["type"] = "stdio" }
            let config = ["mcpServers": ["clustereta": server]]
            guard let data = try? JSONSerialization.data(withJSONObject: config, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]),
                  let json = String(data: data, encoding: .utf8) else { return }
            snippet = json
        }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(snippet, forType: .string)
        saveError = nil
        notice = .copied
    }

    private func helperError(_ error: Error) -> String {
        switch error {
        case SetupService.Failure.missingResource: "missingResource"
        case SetupService.Failure.invalidRequest: "invalid"
        default: "helper"
        }
    }

    private func errorText(_ status: String) -> String {
        switch status {
        case "ssh":
            tr("SSH could not connect without prompting. Confirm you can connect in Terminal, then check the network or VPN and SSH key.",
               "SSH 无法免交互连接。请在终端验证连接，并检查网络或 VPN 及 SSH 密钥。")
        case "ambiguous":
            tr("Several schedulers responded. Choose your scheduler in Advanced options, then retry.",
               "检测到多个调度器。请在高级选项中选择正确的调度器后重试。")
        case "unsupported":
            tr("No supported scheduler responded. Check that LSF, PBS, or Slurm is available to your SSH session.",
               "未检测到支持的调度器。请确认 SSH 会话可访问 LSF、PBS 或 Slurm。")
        case "queue":
            tr("The scheduler’s queue query failed. Check your scheduler selection and access to its queue.",
               "查询队列失败。请检查调度器选项及队列访问权限。")
        case "invalid":
            tr("Check the SSH target, display name, and any progress rule, then try again.",
               "请检查 SSH 目标、显示名称及进度规则后重试。")
        case "exists":
            tr("This name or SSH target is already configured. Select the connection above or use a different name.",
               "该名称或 SSH 目标已有配置。请选择上方已有连接，或换一个名称。")
        case "busy":
            tr("Another setup operation is saving. Wait a moment and try again.",
               "另一项设置正在保存。请稍后重试。")
        case "config":
            tr("The cluster configuration could not be read or saved. Check config.json and its folder permissions.",
               "无法读取或保存集群配置。请检查 config.json 及其文件夹权限。")
        case "rule":
            tr("Enter a job name pattern, log file, and line marker, or clear all three fields.",
               "请填写作业名模式、日志文件和行标记，或全部清空。")
        case "missingResource":
            tr("A setup component is missing from the app. Build or reinstall ClusterETA and retry.",
               "应用缺少设置组件。请重新构建或安装 ClusterETA 后重试。")
        case "templateImport":
            tr("This JSON template could not be read. Select a settings template exported by ClusterETA.",
               "无法读取此 JSON 模板。请选择由 ClusterETA 导出的设置模板。")
        case "templateExport":
            tr("The template could not be saved. Choose a folder you can write to and try again.",
               "无法保存模板。请选择有写入权限的文件夹后重试。")
        default:
            tr("The setup helper could not respond. Reopen ClusterETA and try again.",
               "设置助手未能响应。请重新打开 ClusterETA 后重试。")
        }
    }

    private func noticeText(_ notice: Notice) -> String {
        switch notice {
        case .imported:
            editing ? tr("App preferences loaded. Save to apply them.", "已载入应用偏好。保存后生效。")
                : tr("Template loaded. Save to apply its settings.", "已载入模板。保存后生效。")
        case .exported:
            tr("Settings template exported.", "已导出设置模板。")
        case .copied:
            tr("Demo configuration copied.", "已复制演示配置。")
        case .preferences:
            tr("App preferences saved.", "已保存应用偏好。")
        }
    }
}
