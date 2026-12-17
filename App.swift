import AppKit
import CoreGraphics
import SwiftUI
import UserNotifications

private let demoLaunch = ProcessInfo.processInfo.arguments.contains("--demo")
private let fixturePath = ProcessInfo.processInfo.environment["HPC_FIXTURE"]

private var languagePreference: String {
    if demoLaunch || fixturePath != nil { return "auto" }
    return UserDefaults.standard.string(forKey: "UILanguage") ?? "auto"
}

func tr(_ zh: String, _ en: String) -> String {
    switch languagePreference {
    case "zh": return zh
    case "en": return en
    default: return Locale.preferredLanguages.first?.hasPrefix("zh") == true ? zh : en
    }
}

// Translate built-in diagnostics only. Display operator-provided names unchanged.
private let diagnostics = [
    "连接超时":"Connection timed out", "SSH 连接失败":"SSH connection failed",
    "找不到 SSH 客户端":"SSH client not found", "采集失败":"Collection failed",
    "简报读取失败":"Summary unavailable", "项目简报":"Project summary",
    "进度记录的时间或数值不一致":"Inconsistent progress timestamps or values",
    "进度记录缺少时间":"Missing progress timestamp", "进度记录晚于当前时间":"Progress timestamp is in the future",
    "进度记录已过期":"Stale progress", "无法核实检查点":"Checkpoint unavailable",
    "检查点估算，未验收":"Checkpoint estimate, pending verification", "轮次记录待核实":"Cycle receipts unverified",
    "计分或验收记录待核实":"Score or acceptance records need verification",
    "部分实时计分记录待核实":"Some live score records need verification",
    "计分进度":"Scoring progress", "科研验收另行核实":"Scientific acceptance tracked separately",
    "调度结束":"Scheduling finished", "结束记录待核实":"Completion record needs verification",
    "最近一轮耗时异常，待核实":"Last cycle unusually slow", "本轮耗时超过近期中位数，等待新记录":"Cycle taking longer than usual. Waiting for an update.",
    "可能超时":"May time out", "预计耗时超过申请时限":"Forecast exceeds the time limit",
    "未检测到新进度":"No new progress", "已恢复并通过验收":"Recovered and verified"
]
private let diagnosticFormats = [
    ("^上次更新 (.+)$","Last update $1"), ("^已发布 ([0-9/]+) 轮$","Published $1 cycles"),
    ("^近 ([0-9]+) 轮中位耗时 ([0-9.]+) 分钟$","Median of last $1 cycles: $2 min"),
    ("^第 ([0-9/]+) 代$","Generation $1"), ("^范围 ([0-9–]+) 分钟$","Range $1 min"),
    ("^已连续 ([0-9]+) 分钟观察到进度未变$","No progress for $1 min"),
    ("^按 ([0-9]+) 次同类成功记录估计$","Based on $1 comparable runs")
]
private func translatedNote(_ message: String) -> String {
    guard tr("zh","en") == "en" else { return message }
    return message.replacingOccurrences(of: "。", with: " · ").components(separatedBy: " · ").map { part in
        if let fixed = diagnostics[part] { return fixed }
        if part.unicodeScalars.allSatisfy({ $0.isASCII }) { return part }
        return diagnosticFormats.reduce(part) { value, rule in
            value.replacingOccurrences(of: rule.0, with: rule.1, options: .regularExpression)
        }
    }.joined(separator: " · ")
}

private func translatedError(_ message: String) -> String {
    guard let separator = message.range(of: " · ", options: .backwards) else {
        return translatedNote(message)
    }
    return String(message[..<separator.upperBound]) + translatedNote(String(message[separator.upperBound...]))
}

enum JobState: String, CaseIterable {
    case running, queued, failed, completed, stalled, unknown, stale, paused, resolved

    init(value: String) {
        self = Self(rawValue: value) ?? .unknown
    }

    var label: String {
        switch self {
        case .running: tr("运行中", "Running")
        case .queued: tr("排队中", "Queued")
        case .failed: tr("失败", "Failed")
        case .completed: tr("已完成", "Completed")
        case .stalled: tr("停滞", "Stalled")
        case .unknown: tr("未知", "Unknown")
        case .stale: tr("状态过期", "Stale")
        case .paused: tr("已暂停", "Paused")
        case .resolved: tr("已解决", "Resolved")
        }
    }

    var color: Color {
        switch self {
        case .running: Palette.teal
        case .queued: .blue
        case .failed: .red
        case .completed: .green
        case .stalled: .orange
        case .unknown, .stale, .resolved: .secondary
        case .paused: .purple
        }
    }

    var isAlert: Bool {
        self == .failed || self == .stalled
    }

    var priority: Int {
        switch self {
        case .failed: 0
        case .stalled: 1
        case .running: 2
        case .queued: 3
        case .paused: 4
        case .stale, .unknown: 5
        case .completed: 6
        case .resolved: 7
        }
    }
}

struct Job: Decodable {
    let host: String
    let id: String
    let name: String
    private(set) var state: String
    let progress: Double?
    private(set) var eta: Double?
    let elapsed: Double?
    private(set) var note: String?
    let group: String?
    let project: String?
    let purpose: String?
    private(set) var resolvedBy: String?
    let retryOf: String?
    let parentId: String?
    let role: String?
    let unitIndex: Int?
    let progressBasis: String?
    let generation: Int?
    let generations: Int?
    let generationSize: Int?
    let generationDone: Int?
    let accepted: Int?
    let done: Double?
    let total: Double?

    var key: [String] { [host, id] }
    var parentKey: [String]? { parentId.map { [host, $0] } }
    var status: JobState {
        let reported = JobState(value: state)
        if reported == .failed && resolvedBy?.isEmpty == false { return .resolved }
        return reported
    }
    var isResolvedFailure: Bool {
        status == .resolved || (status == .stale && resolvedBy?.isEmpty == false)
    }
    var requiresAttention: Bool {
        status.isAlert || status == .unknown || (status == .stale && !isResolvedFailure)
    }
    var isSummary: Bool { id.hasPrefix("@") }
    var isGroup: Bool { isSummary && role == "group" }
    var isController: Bool { role == "controller" }
    var schedulerTitle: String { name.isEmpty ? id : name }
    var title: String {
        if isGroup {
            let name = self.name.trimmingCharacters(in: .whitespacesAndNewlines)
            let project = self.project?.trimmingCharacters(in: .whitespacesAndNewlines)
            let batch: String
            if id.hasPrefix("@array:") {
                let base = id.dropFirst("@array:".count)
                batch = name.isEmpty || name == base ? "#\(base)" : "#\(base) \(name)"
            } else {
                batch = name.isEmpty ? id : name
            }
            if let project, !project.isEmpty, project != name, project != batch {
                return "\(batch) · \(project)"
            }
            return batch
        }
        let parts = [project, purpose ?? schedulerTitle].compactMap { label -> String? in
            guard let label = label?.trimmingCharacters(in: .whitespacesAndNewlines), !label.isEmpty else { return nil }
            return label
        }
        return parts.isEmpty ? schedulerTitle : parts.joined(separator: " · ")
    }
    var fraction: Double? {
        guard !isController, let progress, progress.isFinite else { return nil }
        return min(1, max(0, progress))
    }

    var remainingSeconds: Double? {
        guard !isController, status == .running, let eta, eta.isFinite, eta >= 0 else { return nil }
        return eta
    }

    var unitLabel: String? {
        unitIndex.map { tr("单元 #\($0)", "Unit #\($0)") }
    }

    var roleLabel: String? {
        switch role {
        case "worker": tr("计算作业", "Worker")
        case "controller": tr("控制器", "Controller")
        default: nil
        }
    }

    func cumulativeCount(_ value: Double) -> String {
        let format = FloatingPointFormatStyle<Double>.number.precision(.fractionLength(0...2))
        let count = value.formatted(format)
        return total.map { "\(count)/\($0.formatted(format))" } ?? count
    }

    var computedCount: String? {
        guard let done else { return nil }
        let count = cumulativeCount(done)
        guard let fraction else { return count }
        let percentage = fraction.formatted(.percent.precision(.fractionLength(1)))
        return "\(count) · \(percentage)"
    }

    var location: String {
        if isSummary { return host }
        return Self.location(host: host, id: id)
    }

    static func location(host: String, id: String) -> String { "\(host) · \(id)" }

    func markedStale() -> Self {
        var job = self
        job.state = "stale"
        job.eta = nil
        job.note = tr("刷新失败 · 上次记录", "Refresh failed · Last known data")
        if id.hasPrefix("bg-"), resolvedBy?.hasPrefix("bg-") == true {
            job.resolvedBy = nil
        }
        return job
    }
}

struct JobSection: Identifiable {
    let job: Job
    let children: [Job]

    var id: [String] { job.key }
    var workers: [Job] { children.filter { $0.role == "worker" } }
    var controllers: [Job] { children.filter(\.isController) }
    var alertCount: Int { children.count { $0.requiresAttention } }
    var activeUnits: [Job] {
        workers
            .filter { $0.status == .running && $0.unitIndex != nil }
            .sorted { first, second in
                if first.unitIndex != second.unitIndex {
                    return (first.unitIndex ?? 0) < (second.unitIndex ?? 0)
                }
                return first.id.localizedStandardCompare(second.id) == .orderedAscending
            }
    }

    static func partition(_ jobs: [Job]) -> [Self] {
        let parents = Set(jobs.filter(\.isGroup).map(\.key))
        var children: [[String]: [Job]] = [:]
        var roots: [Job] = []
        for job in jobs {
            if !job.isGroup, let parent = job.parentKey, parents.contains(parent) {
                children[parent, default: []].append(job)
            } else {
                roots.append(job)
            }
        }
        return roots.map { Self(job: $0, children: children[$0.key] ?? []) }
    }
}

struct Snapshot: Decodable {
    let updated: Double
    let jobs: [Job]
    let errors: [String]
}

enum CollectorError: LocalizedError {
    case resourceMissing
    case pythonMissing
    case failed(Int32)
    case invalidSnapshot
    case fixtureUnreadable
    case demoUnreadable

    var errorDescription: String? {
        switch self {
        case .resourceMissing: tr("应用包里缺少 collect.py。", "The app bundle is missing collect.py.")
        case .pythonMissing: tr("应用缺少 Python 运行环境。请重新安装 ClusterETA。", "The Python runtime is unavailable. Reinstall ClusterETA.")
        case let .failed(code): tr("采集程序退出（代码 \(code)）。", "The collector exited with code \(code).")
        case .invalidSnapshot: tr("采集结果无法读取。", "The collected data could not be read.")
        case .fixtureUnreadable: tr("无法读取离线测试数据。", "The offline test data could not be read.")
        case .demoUnreadable: tr("无法读取应用包里的演示数据。", "The bundled demo data could not be read.")
        }
    }
}

enum LocalPython {
    static var executable: URL? {
        #if CLUSTERETA_BUNDLED_PYTHON
        #if arch(arm64)
        let architecture = "arm64"
        #elseif arch(x86_64)
        let architecture = "x86_64"
        #endif
        guard let url = Bundle.main.resourceURL?.appendingPathComponent("Python/\(architecture)/bin/python3"),
              FileManager.default.isExecutableFile(atPath: url.path) else { return nil }
        return url
        #else
        return URL(fileURLWithPath: "/usr/bin/python3")
        #endif
    }

    static func arguments(for script: URL) -> [String] {
        ["-E", "-S", "-B", script.path]
    }
}

enum Collector {
    static func readDemo() throws -> Snapshot {
        guard let url = Bundle.main.url(forResource: "demo", withExtension: "json"),
              let data = try? Data(contentsOf: url),
              let sample = try? JSONDecoder().decode(Snapshot.self, from: data) else {
            throw CollectorError.demoUnreadable
        }
        return Snapshot(updated: Date().timeIntervalSince1970, jobs: sample.jobs, errors: sample.errors)
    }

    static func read() async throws -> Snapshot {
        let script = Bundle.main.url(forResource: "collect", withExtension: "py")
        return try await Task.detached(priority: .utility) {
            let data: Data
            if let fixture = fixturePath {
                do {
                    data = try Data(contentsOf: URL(fileURLWithPath: fixture))
                } catch {
                    throw CollectorError.fixtureUnreadable
                }
            } else {
                guard let script else { throw CollectorError.resourceMissing }
                guard let python = LocalPython.executable else { throw CollectorError.pythonMissing }
                let process = Process()
                process.executableURL = python
                process.arguments = LocalPython.arguments(for: script)
                process.standardInput = FileHandle.nullDevice
                process.standardError = FileHandle.nullDevice
                let output = Pipe()
                process.standardOutput = output
                try process.run()
                output.fileHandleForWriting.closeFile()
                data = output.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                guard process.terminationStatus == 0 else {
                    throw CollectorError.failed(process.terminationStatus)
                }
            }
            do {
                return try JSONDecoder().decode(Snapshot.self, from: data)
            } catch {
                throw CollectorError.invalidSnapshot
            }
        }.value
    }
}

@MainActor
final class Monitor: ObservableObject {
    @Published private(set) var snapshot: Snapshot?
    @Published private(set) var collecting = false
    @Published private(set) var refreshError: String?
    @Published private(set) var interfaceLanguage = languagePreference
    @Published var desktopVisible = false

    private var observedStates: [[String]: JobState] = [:]
    private var alertedTimeouts: Set<[String]> = []
    let isDemo: Bool
    var didChange: (() -> Void)?

    init(isDemo: Bool) {
        self.isDemo = isDemo
    }

    var isOffline: Bool { isDemo || fixturePath != nil }

    func updateInterfaceLanguage() {
        let language = languagePreference
        guard interfaceLanguage != language else { return }
        interfaceLanguage = language
        didChange?()
    }

    var requiresSetup: Bool {
        guard !isOffline else { return false }
        let files = FileManager.default
        let data: URL
        if let override = ProcessInfo.processInfo.environment["HPC_DATA"] {
            guard !override.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return true }
            data = URL(fileURLWithPath: (override as NSString).expandingTildeInPath, isDirectory: true)
        } else {
            data = files.homeDirectoryForCurrentUser.appendingPathComponent("Projects/HPCMonitorData", isDirectory: true)
        }
        return !files.fileExists(atPath: data.appendingPathComponent("config.json").path)
    }

    var errors: [String] { (refreshError.map { [$0] } ?? []) + (snapshot?.errors ?? []).map(translatedError) }
    var updateDate: Date? { snapshot.map { Date(timeIntervalSince1970: $0.updated) } }

    var jobs: [Job] {
        snapshot?.jobs.sorted { first, second in
            if (first.eta != nil) != (second.eta != nil) { return first.eta != nil }
            if let a = first.eta, let b = second.eta, a != b { return a < b }
            if first.status.priority != second.status.priority {
                return first.status.priority < second.status.priority
            }
            if first.host != second.host { return first.host < second.host }
            return first.title.localizedStandardCompare(second.title) == .orderedAscending
        } ?? []
    }

    var sections: [JobSection] { JobSection.partition(jobs) }

    var compactJobs: [JobSection] {
        let visible = sections.filter { !$0.job.isResolvedFailure }
        return visible.filter { $0.alertCount > 0 } + visible.filter { $0.alertCount == 0 }
    }

    var attentionCount: Int {
        snapshot?.jobs.count { !$0.isSummary && $0.requiresAttention } ?? 0
    }

    func count(where includes: (JobState) -> Bool) -> Int {
        snapshot?.jobs.reduce(into: 0) { count, job in
            if !job.isSummary && includes(job.status) { count += 1 }
        } ?? 0
    }

    func refresh() {
        guard !collecting, !requiresSetup else { return }
        collecting = true
        didChange?()
        Task {
            defer {
                collecting = false
                didChange?()
            }
            do {
                if isDemo {
                    snapshot = try Collector.readDemo()
                    refreshError = nil
                    return
                }
                let result = try await Collector.read()
                refreshError = nil
                snapshot = result
                observeTransitions(result.jobs)
            } catch {
                refreshError = error.localizedDescription
                if !isDemo, let previous = snapshot {
                    let rows = previous.jobs.map { $0.markedStale() }
                    snapshot = Snapshot(updated: previous.updated, jobs: rows, errors: [])
                }
            }
        }
    }

    private func observeTransitions(_ jobs: [Job]) {
        guard !isOffline else { return }
        let notificationsEnabled = UserDefaults.standard.bool(forKey: "NotifyJobs")
        var notices: [(job: Job, label: String)] = []
        for job in jobs where !job.isSummary {
            let status = job.status
            guard status != .stale && status != .unknown else { continue }
            let previous = observedStates.updateValue(status, forKey: job.key)
            guard notificationsEnabled else { continue }
            if let previous, previous != status, status.isAlert || status == .completed {
                notices.append((job, status.label))
            } else if status == .running, job.note?.contains("可能超时") == true,
                      alertedTimeouts.insert(job.key).inserted {
                notices.append((job, tr("可能超时", "May time out")))
            }
        }
        guard !notices.isEmpty else { return }
        let center = UNUserNotificationCenter.current()
        if notices.count > 3 {
            let content = UNMutableNotificationContent()
            content.title = tr("集群任务状态更新", "Cluster job updates")
            content.body = notices.prefix(3).map { "\($0.job.title) · \($0.label)" }
                .joined(separator: tr("，", ", "))
                + tr("，另有 \(notices.count - 3) 项。", ", and \(notices.count - 3) more.")
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
        } else {
            for (job, label) in notices {
                let content = UNMutableNotificationContent()
                content.title = tr("集群任务 · \(label)", "Cluster job · \(label)")
                content.body = "\(job.title) · \(job.location)"
                center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
            }
        }
    }
}

enum Palette {
    static let teal = Color(nsColor: .systemTeal)
    static let canvas = Color(nsColor: .windowBackgroundColor)
    static let tile = Color(nsColor: .controlBackgroundColor)
    static let line = Color.primary.opacity(0.10)
    static let shade = Color.primary.opacity(0.045)
}

func duration(_ seconds: Double) -> String {
    guard seconds.isFinite, seconds >= 0, seconds < 1_000_000_000 else { return "—" }
    let minutes = Int(seconds / 60)
    if minutes == 0 { return tr("<1 分钟", "<1 min") }
    let hours = minutes / 60
    if hours >= 48 { return tr("\(hours / 24) 天 \(hours % 24) 小时", "\(hours / 24)d \(hours % 24)h") }
    if hours > 0 { return tr("\(hours) 小时 \(minutes % 60) 分钟", "\(hours)h \(minutes % 60)m") }
    return tr("\(minutes) 分钟", "\(minutes)m")
}

struct Mark: View {
    var size: CGFloat = 36

    var body: some View {
        Image(systemName: "waveform.path.ecg")
            .font(.system(size: size * 0.52, weight: .semibold))
            .foregroundStyle(Palette.teal)
            .frame(width: size, height: size)
            .background(Palette.teal.opacity(0.13), in: RoundedRectangle(cornerRadius: size * 0.26))
            .accessibilityHidden(true)
    }
}

struct StatePill: View {
    let state: JobState

    var body: some View {
        HStack(spacing: 5) {
            Circle().fill(state.color).frame(width: 5, height: 5)
                .accessibilityHidden(true)
            Text(state.label)
                .font(.caption.weight(.medium))
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(state.color.opacity(0.13), in: Capsule())
        .fixedSize()
    }
}

struct ProgressStrip: View {
    let value: Double
    let color: Color

    var body: some View {
        GeometryReader { bounds in
            Capsule().fill(color.opacity(0.14))
                .overlay(alignment: .leading) {
                    Capsule().fill(color).frame(width: bounds.size.width * value)
                }
        }
        .frame(height: 4)
        .accessibilityHidden(true)
    }
}

struct UpdateLabel: View {
    @ObservedObject var monitor: Monitor
    var includesDate = false

    var body: some View {
        HStack(spacing: 5) {
            if monitor.collecting {
                ProgressView().controlSize(.mini)
                Text(monitor.isDemo ? tr("正在加载演示数据…", "Loading demo data…") : tr("正在采集…", "Collecting…"))
            } else if let date = monitor.updateDate {
                Image(systemName: "clock")
                    .accessibilityHidden(true)
                let time = date.formatted(date: includesDate ? .abbreviated : .omitted, time: .shortened)
                Text(monitor.isDemo ? tr("演示加载于 \(time)", "Demo loaded at \(time)") : tr("采集于 \(time)", "Updated at \(time)"))
            } else if monitor.isDemo {
                Text(monitor.errors.isEmpty ? tr("等待加载演示数据", "Waiting for demo data") : tr("演示数据加载失败", "Could not load demo data"))
            } else {
                Text(monitor.errors.isEmpty ? tr("等待首次采集", "Waiting for first refresh") : tr("采集失败", "Collection failed"))
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
        .lineLimit(1)
    }
}

struct DemoBanner: View {
    var body: some View {
        Label(tr("演示模式 · 模拟数据", "Demo mode · Sample data"), systemImage: "play.rectangle")
            .font(.caption.weight(.semibold))
            .foregroundStyle(.primary)
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(.orange.opacity(0.18), in: RoundedRectangle(cornerRadius: 6))
    }
}

struct MetricCard: View {
    let value: Int
    let label: String
    let symbol: String
    let color: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label(label, systemImage: symbol)
                .font(.caption.weight(.medium))
                .foregroundStyle(.secondary)
            Text(value.formatted())
                .font(.system(size: 27, weight: .semibold, design: .rounded))
                .monospacedDigit()
                .foregroundStyle(color)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(13)
        .background(Palette.tile, in: RoundedRectangle(cornerRadius: 12))
        .overlay {
            RoundedRectangle(cornerRadius: 12).strokeBorder(Palette.line)
        }
        .accessibilityElement(children: .combine)
    }
}

struct Remaining: View {
    let deadline: Date
    var body: some View {
        TimelineView(.periodic(from: .now, by: 60)) { context in
            let seconds = deadline.timeIntervalSince(context.date)
            let remaining = duration(seconds)
            Text(seconds > 0 ? tr("约 \(remaining)", "About \(remaining)") : tr("待更新", "Pending update"))
                .foregroundStyle(Palette.teal).monospacedDigit().fixedSize()
        }
    }
}

struct JobDetailRow: View {
    let asOf: Date
    let job: Job
    let availableJobKeys: Set<[String]>
    let showRelatedJob: (String) -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: job.isSummary ? "square.stack.3d.up" : "terminal")
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(job.isSummary ? Palette.teal : Color.secondary)
                .frame(width: 27, height: 28)
                .background(Palette.shade, in: RoundedRectangle(cornerRadius: 7))
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 5) {
                Text(job.title)
                    .font(.callout.weight(.semibold))
                    .lineLimit(1)
                    .help(job.title)
                let identity = [job.roleLabel, job.unitLabel, job.location,
                                job.title == job.schedulerTitle || job.name.isEmpty ? nil : job.name]
                Text(identity.compactMap { $0 }.joined(separator: " · "))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                if let id = job.resolvedBy, !id.isEmpty {
                    relation(job.state == "resolved" && job.id.hasPrefix("bg-") && id.hasPrefix("bg-") ? tr("验收任务", "Verified by") : tr("成功补跑", "Resolved by retry"), id: id)
                }
                if let id = job.retryOf, !id.isEmpty {
                    relation(tr("补跑自", "Retry of"), id: id)
                }
                if let note = job.note, !note.isEmpty {
                    Text(translatedNote(note))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 0)
            VStack(alignment: .trailing, spacing: 6) {
                HStack(spacing: 7) {
                    if let value = job.fraction {
                        let percent = value.formatted(.percent.precision(.fractionLength(0)))
                        Text(job.progressBasis == "wrf" ? "WRF \(percent)" : percent)
                            .font(.caption.weight(.semibold))
                            .monospacedDigit()
                    }
                    StatePill(state: job.status)
                }
                if let value = job.fraction {
                    ProgressStrip(value: value, color: job.status.color)
                }
                if let remaining = job.remainingSeconds {
                    Remaining(deadline: asOf.addingTimeInterval(remaining))
                    let finish = asOf.addingTimeInterval(remaining).formatted(.dateTime.month().day().hour().minute())
                    Text(tr("预计 \(finish)", "ETA \(finish)"))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                if let elapsed = job.elapsed {
                    Text(tr("已运行 \(duration(elapsed))", "Elapsed \(duration(elapsed))"))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }
            .frame(width: 146, alignment: .trailing)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .background(Palette.tile, in: RoundedRectangle(cornerRadius: 10))
        .overlay {
            RoundedRectangle(cornerRadius: 10).strokeBorder(Palette.line)
        }
    }

    @ViewBuilder
    private func relation(_ label: String, id: String) -> some View {
        let text = "\(label) · \(id)"
        Group {
            if availableJobKeys.contains([job.host, id]) {
                Button {
                    showRelatedJob(Job.location(host: job.host, id: id))
                } label: {
                    Text(text).underline()
                }
                .buttonStyle(.plain)
            } else {
                Text(text).textSelection(.enabled)
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
    }
}

struct JobGroupRow: View {
    let asOf: Date
    let section: JobSection
    let visibleChildren: [Job]
    let availableJobKeys: Set<[String]>
    @Binding var isExpanded: Bool
    let showRelatedJob: (String) -> Void

    private var job: Job { section.job }

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .center, spacing: 8) {
                if visibleChildren.isEmpty {
                    groupTitle
                } else {
                    Button {
                        isExpanded.toggle()
                    } label: {
                        HStack(spacing: 8) {
                            Image(systemName: isExpanded ? "chevron.down" : "chevron.right")
                                .font(.caption2.weight(.semibold))
                                .frame(width: 10)
                                .foregroundStyle(.secondary)
                                .accessibilityHidden(true)
                            groupTitle
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityHint(isExpanded ? tr("收起作业", "Collapse jobs") : tr("展开作业", "Expand jobs"))
                }
                Spacer(minLength: 0)
                StatePill(state: job.status)
            }
            groupProgress
            groupActivity
            if let note = job.note, !note.isEmpty {
                Text(translatedNote(note))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            if isExpanded {
                ForEach(visibleChildren, id: \.key) { child in
                    JobDetailRow(asOf: asOf, job: child, availableJobKeys: availableJobKeys, showRelatedJob: showRelatedJob)
                }
            }
        }
        .padding(12)
        .background(Palette.tile, in: RoundedRectangle(cornerRadius: 10))
        .overlay {
            RoundedRectangle(cornerRadius: 10).strokeBorder(Palette.line)
        }
    }

    private var groupTitle: some View {
        HStack(spacing: 8) {
            Image(systemName: "square.stack.3d.up")
                .foregroundStyle(Palette.teal)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(job.title)
                    .font(.callout.weight(.semibold))
                    .lineLimit(1)
                    .help(job.title)
                Text(job.host)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var groupProgress: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                if let generation = job.generation {
                    let position = job.generations.map { "\(generation)/\($0)" } ?? "\(generation)"
                    Text(tr("第 \(position) 代", "Gen \(position)"))
                }
                if let done = job.generationDone, let size = job.generationSize {
                    Text(tr("本代 \(done)/\(size)", "This gen \(done)/\(size)"))
                }
                if let count = job.computedCount {
                    Text(tr("已计算 \(count)", "Computed \(count)"))
                }
                if let accepted = job.accepted {
                    let count = job.cumulativeCount(Double(accepted))
                    Text(tr("已验收 \(count)", "Accepted \(count)"))
                }
            }
            .font(.caption)
            .monospacedDigit()
            .foregroundStyle(.secondary)
            if let value = job.fraction {
                ProgressStrip(value: value, color: job.status.color)
            }
            if let eta = job.remainingSeconds {
                HStack(spacing: 6) {
                    Text(tr("整组剩余", "Group remaining")).foregroundStyle(.secondary)
                    Remaining(deadline: asOf.addingTimeInterval(eta))
                }
                .font(.caption)
            }
        }
    }

    private var groupActivity: some View {
        VStack(alignment: .leading, spacing: 6) {
            let workers = section.workers
            if !workers.isEmpty {
                let running = workers.count { $0.status == .running }
                let queued = workers.count { $0.status == .queued }
                let failed = workers.count { $0.status == .failed }
                let attention = workers.count { $0.status != .failed && $0.requiresAttention }
                HStack(spacing: 8) {
                    Text(tr("计算作业", "Workers"))
                        .foregroundStyle(.secondary)
                    Text(tr("\(running) 运行", "\(running) running"))
                    Text(tr("\(queued) 排队", "\(queued) queued"))
                    Text(tr("\(failed) 失败", "\(failed) failed"))
                        .foregroundStyle(failed > 0 ? .red : .secondary)
                    if attention > 0 {
                        Label(tr("\(attention) 需关注", "\(attention) need attention"), systemImage: "exclamationmark.circle")
                            .foregroundStyle(.orange)
                    }
                }
            }
            ForEach(section.controllers, id: \.key) { controller in
                HStack(spacing: 6) {
                    Text(tr("控制器", "Controller"))
                        .foregroundStyle(.secondary)
                    Text(controller.status.label)
                        .foregroundStyle(controller.status.color)
                }
            }
            let units = section.activeUnits
            ForEach(units.prefix(2), id: \.key) { unit in
                HStack(spacing: 6) {
                    Text(unit.unitLabel ?? unit.location)
                    if unit.progressBasis == "wrf" {
                        Text("WRF").foregroundStyle(.secondary)
                        if let value = unit.fraction {
                            Text(value.formatted(.percent.precision(.fractionLength(0))))
                        } else {
                            Text(tr("进度未知", "Progress unknown")).foregroundStyle(.secondary)
                        }
                        if let eta = unit.remainingSeconds {
                            Remaining(deadline: asOf.addingTimeInterval(eta))
                        }
                    } else {
                        Text(tr("进度未知", "Progress unknown")).foregroundStyle(.secondary)
                    }
                }
                .monospacedDigit()
            }
            if units.count > 2 {
                Text(tr("另有 \(units.count - 2) 个单元运行中", "\(units.count - 2) more units running"))
                    .foregroundStyle(.secondary)
            }
        }
        .font(.caption)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

enum Filter: CaseIterable, Identifiable {
    case all, active, queued, attention, completed, resolved

    var id: Self { self }

    var label: String {
        switch self {
        case .all: tr("全部", "All")
        case .active: JobState.running.label
        case .queued: JobState.queued.label
        case .attention: tr("需关注", "Needs attention")
        case .completed: JobState.completed.label
        case .resolved: JobState.resolved.label
        }
    }

    func includes(_ job: Job) -> Bool {
        switch self {
        case .all: true
        case .active: job.status == .running
        case .queued: job.status == .queued
        case .attention: job.requiresAttention
        case .completed: job.status == .completed
        case .resolved: job.isResolvedFailure
        }
    }
}

extension JobSection {
    func matchingChildren(needle: String, filter: Filter) -> [Job]? {
        func matches(_ job: Job) -> Bool {
            if needle.isEmpty { return true }
            return [job.title, job.name, job.location, job.id, job.group, job.purpose, job.note,
                    job.isGroup ? tr("作业组", "Job group") : nil,
                    job.resolvedBy, job.retryOf, job.unitLabel, job.roleLabel, job.status.label].contains {
                $0?.localizedCaseInsensitiveContains(needle) == true
            }
        }

        let parentMatches = matches(job)
        let visible = children.filter { filter.includes($0) && (parentMatches || matches($0)) }
        return (parentMatches && filter.includes(job)) || !visible.isEmpty ? visible : nil
    }
}

struct Dashboard: View {
    @ObservedObject var monitor: Monitor
    let toggleDesktop: () -> Void
    let openSettings: () -> Void
    let refresh: () -> Void
    @State private var query = ""
    @State private var filter: Filter = .all
    @State private var groupExpansion: [[String]: Bool] = [:]

    private var needle: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var isFiltering: Bool { !needle.isEmpty || filter != .all }

    private var matchingSections: [(section: JobSection, children: [Job])] {
        monitor.sections.compactMap { section in
            section.matchingChildren(needle: needle, filter: filter).map { children in
                (section, children)
            }
        }
    }

    private func revealJob(_ location: String) {
        filter = .all
        query = location
    }

    var body: some View {
        let sections = matchingSections
        let asOf = monitor.updateDate ?? Date()
        let availableJobKeys = Set(monitor.snapshot?.jobs.map(\.key) ?? [])
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 15) {
                HStack(spacing: 11) {
                    Mark()
                    VStack(alignment: .leading, spacing: 3) {
                        Text(tr("集群任务", "Cluster Jobs")).font(.title2.weight(.semibold))
                        UpdateLabel(monitor: monitor, includesDate: true)
                    }
                    Spacer()
                    if !monitor.isOffline {
                        Button(action: openSettings) {
                            Label(tr("设置", "Settings"), systemImage: "gearshape")
                                .labelStyle(.iconOnly)
                        }
                        .help(tr("设置", "Settings"))
                        .keyboardShortcut(",", modifiers: .command)
                    }
                    Button(action: toggleDesktop) {
                        Label(monitor.desktopVisible ? tr("隐藏浮窗", "Hide Panel") : tr("显示浮窗", "Show Panel"), systemImage: "macwindow")
                    }
                    Button(action: refresh) {
                        Label(tr("刷新", "Refresh"), systemImage: "arrow.clockwise")
                    }
                    .keyboardShortcut("r", modifiers: .command)
                    .disabled(monitor.collecting)
                }
                if monitor.isDemo {
                    DemoBanner()
                }
                HStack(spacing: 8) {
                    MetricCard(value: monitor.count { $0 == .running }, label: JobState.running.label, symbol: "bolt", color: Palette.teal)
                    MetricCard(value: monitor.count { $0 == .queued }, label: JobState.queued.label, symbol: "clock", color: .blue)
                    MetricCard(value: monitor.attentionCount, label: Filter.attention.label, symbol: "exclamationmark.circle", color: .orange)
                    MetricCard(value: monitor.count { $0 == .completed }, label: JobState.completed.label, symbol: "checkmark.circle", color: .green)
                }
                HStack(spacing: 10) {
                    HStack(spacing: 6) {
                        Image(systemName: "magnifyingglass")
                            .foregroundStyle(.secondary)
                            .accessibilityHidden(true)
                        TextField(tr("搜索项目、用途、任务名或编号", "Search jobs by project, purpose, name, or ID"), text: $query)
                            .textFieldStyle(.plain)
                        if !query.isEmpty {
                            Button {
                                query = ""
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                            }
                            .buttonStyle(.plain)
                            .foregroundStyle(.secondary)
                            .accessibilityLabel(tr("清除搜索", "Clear search"))
                        }
                    }
                    .padding(7)
                    .background(Palette.tile, in: RoundedRectangle(cornerRadius: 7))
                    .overlay {
                        RoundedRectangle(cornerRadius: 7).strokeBorder(Palette.line)
                    }
                    Picker(tr("状态", "Status"), selection: $filter) {
                        ForEach(Filter.allCases) { Text($0.label).tag($0) }
                    }
                    .labelsHidden()
                    .fixedSize()
                }
            }
            .padding(17)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 9) {
                    if !monitor.errors.isEmpty {
                        VStack(alignment: .leading, spacing: 5) {
                            Label(tr("采集异常", "Collection errors"), systemImage: "exclamationmark.triangle.fill")
                                .font(.callout.weight(.semibold))
                            ForEach(Array(monitor.errors.enumerated()), id: \.offset) { _, error in
                                Text(error)
                                    .font(.caption)
                                    .textSelection(.enabled)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(10)
                        .background(.orange.opacity(0.13), in: RoundedRectangle(cornerRadius: 8))
                    }
                    if sections.isEmpty {
                        Text(emptyMessage)
                            .font(.callout)
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 28)
                    }
                    LazyVStack(spacing: 7) {
                        ForEach(sections, id: \.section.id) { section, children in
                            if section.job.isGroup {
                                JobGroupRow(
                                    asOf: asOf, section: section, visibleChildren: children,
                                    availableJobKeys: availableJobKeys,
                                    isExpanded: Binding(
                                        get: { groupExpansion[section.id] ?? isFiltering },
                                        set: { groupExpansion[section.id] = $0 }
                                    ),
                                    showRelatedJob: revealJob
                                )
                            } else {
                                JobDetailRow(asOf: asOf, job: section.job, availableJobKeys: availableJobKeys, showRelatedJob: revealJob)
                            }
                        }
                    }
                }
                .padding(17)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
        .background(Palette.canvas)
        .frame(minWidth: 570, minHeight: 390)
        .tint(Palette.teal)
        .id(monitor.interfaceLanguage)
        .onChange(of: query) { groupExpansion.removeAll() }
        .onChange(of: filter) { groupExpansion.removeAll() }
    }

    private var emptyMessage: String {
        if !query.isEmpty || filter != .all { return tr("没有符合条件的任务", "No matching jobs") }
        if monitor.isDemo { return monitor.collecting ? tr("正在加载演示数据…", "Loading demo data…") : tr("暂无演示任务", "No demo jobs") }
        if monitor.collecting { return tr("正在采集任务状态…", "Collecting job status…") }
        if monitor.snapshot == nil, !monitor.errors.isEmpty { return tr("暂无成功采集的任务记录", "No jobs collected yet") }
        return tr("暂无任务", "No jobs")
    }
}

struct CompactJob: View {
    let asOf: Date
    let section: JobSection

    private var job: Job { section.job }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Circle().fill(job.status.color).frame(width: 6, height: 6)
                    .accessibilityHidden(true)
                Text(job.title).lineLimit(1).truncationMode(.middle)
                    .help("\(job.title) · \(job.location)")
                Spacer(minLength: 2)
                if section.alertCount > 0 {
                    Label("\(section.alertCount)", systemImage: "exclamationmark.circle.fill")
                        .foregroundStyle(.orange)
                        .help(tr("\(section.alertCount) 个作业需关注", "\(section.alertCount) jobs need attention"))
                        .accessibilityLabel(tr("\(section.alertCount) 个作业需关注", "\(section.alertCount) jobs need attention"))
                        .fixedSize()
                }
                if let eta = job.remainingSeconds, !job.isGroup {
                    Remaining(deadline: asOf.addingTimeInterval(eta))
                }
                if job.isGroup, let count = job.computedCount {
                    let label = tr("已计算 \(count)", "Computed \(count)")
                    Text(count)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                        .fixedSize()
                        .help(label)
                        .accessibilityLabel(label)
                } else if let progress = job.fraction, job.status == .running {
                    Text(progress.formatted(.percent.precision(.fractionLength(0))))
                        .monospacedDigit()
                        .foregroundStyle(.secondary)
                        .fixedSize()
                        .accessibilityLabel(tr("进度 \(progress.formatted(.percent))", "Progress \(progress.formatted(.percent))"))
                } else {
                    Text(job.status.label)
                        .foregroundStyle(.secondary)
                        .fixedSize()
                }
            }
            if job.isGroup {
                groupActivity
            }
            if let progress = job.fraction {
                ProgressStrip(value: progress, color: job.status.color)
            }
        }
        .font(.caption)
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder
    private var groupActivity: some View {
        let units = section.activeUnits
        if let unit = units.first, let label = unit.unitLabel {
            HStack(spacing: 6) {
                Text(label)
                if unit.progressBasis == "wrf", let fraction = unit.fraction {
                    Text("WRF \(fraction.formatted(.percent.precision(.fractionLength(0))))")
                    if let eta = unit.remainingSeconds {
                        Remaining(deadline: asOf.addingTimeInterval(eta))
                    }
                }
                if units.count > 1 {
                    Text("+\(units.count - 1)")
                }
            }
            .monospacedDigit()
            .foregroundStyle(.secondary)
        } else if let eta = job.remainingSeconds {
            Remaining(deadline: asOf.addingTimeInterval(eta))
        } else if job.status == .stale, job.computedCount != nil {
            Text(job.status.label)
                .foregroundStyle(.secondary)
        }
    }
}

struct MenuView: View {
    @ObservedObject var monitor: Monitor
    let openDashboard: () -> Void
    let toggleDesktop: () -> Void
    let openSettings: () -> Void
    let refresh: () -> Void
    let quit: () -> Void

    var body: some View {
        let jobs = monitor.compactJobs.prefix(5)
        let needsSetup = monitor.requiresSetup
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 9) {
                Mark(size: 32)
                VStack(alignment: .leading, spacing: 2) {
                    Text(tr("集群任务", "Cluster Jobs")).font(.headline)
                    if needsSetup {
                        Text(tr("等待设置", "Setup required"))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        UpdateLabel(monitor: monitor)
                    }
                }
                Spacer()
                if !needsSetup {
                    Button(action: refresh) {
                        Image(systemName: "arrow.clockwise").frame(width: 17, height: 17)
                    }
                    .help(tr("立即刷新", "Refresh now"))
                    .accessibilityLabel(tr("立即刷新", "Refresh now"))
                    .disabled(monitor.collecting)
                }
            }
            if !needsSetup {
                if monitor.isDemo {
                    DemoBanner()
                }
                HStack(spacing: 10) {
                    countLabel(tr("运行", "Running"), monitor.count { $0 == .running }, Palette.teal)
                    countLabel(tr("排队", "Queued"), monitor.count { $0 == .queued }, .blue)
                    countLabel(Filter.attention.label, monitor.attentionCount, .orange)
                }
                if !monitor.errors.isEmpty {
                    Label(tr("采集异常 · \(monitor.errors.count) 条", "Collection errors · \(monitor.errors.count)"), systemImage: "exclamationmark.triangle")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .help(monitor.errors.joined(separator: "\n"))
                }
                if !jobs.isEmpty {
                    Divider()
                    VStack(spacing: 8) {
                        ForEach(jobs) { section in
                            CompactJob(asOf: monitor.updateDate ?? Date(), section: section)
                        }
                    }
                }
            }
            Divider()
            HStack(spacing: 6) {
                if !needsSetup {
                    Button(tr("查看详情", "Details"), action: openDashboard)
                        .keyboardShortcut(.defaultAction)
                    Button(monitor.desktopVisible ? tr("隐藏浮窗", "Hide Panel") : tr("显示浮窗", "Show Panel"), action: toggleDesktop)
                }
                if !monitor.isOffline {
                    Button(tr("设置", "Settings"), action: openSettings)
                        .keyboardShortcut(",", modifiers: .command)
                }
                Spacer(minLength: 0)
                Button(tr("退出", "Quit"), action: quit)
            }
        }
        .frame(width: 320, alignment: .leading)
        .padding(12)
        .tint(Palette.teal)
        .id(monitor.interfaceLanguage)
    }

    private func countLabel(_ label: String, _ value: Int, _ color: Color) -> some View {
        HStack(spacing: 4) {
            Text(value.formatted()).fontWeight(.semibold).foregroundStyle(color)
            Text(label).foregroundStyle(.secondary)
        }
        .font(.caption)
    }
}

struct DesktopView: View {
    @ObservedObject var monitor: Monitor
    let openDashboard: () -> Void
    let hide: () -> Void

    static let width: CGFloat = 310
    static func height(isDemo: Bool) -> CGFloat { isDemo ? 307 : 274 }

    private var featuredJobs: [JobSection] {
        Array(monitor.compactJobs.filter { $0.job.status != .completed || $0.alertCount > 0 }.prefix(3))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 7) {
                Mark(size: 24)
                Text(tr("集群任务", "Cluster Jobs")).font(.callout.weight(.semibold))
                Spacer()
                Button(action: openDashboard) {
                    Image(systemName: "arrow.up.right.square")
                }
                .help(tr("查看详情", "Details"))
                .accessibilityLabel(tr("查看详情", "Details"))
                Button(action: hide) {
                    Image(systemName: "xmark")
                }
                .help(tr("隐藏浮窗", "Hide Panel"))
                .accessibilityLabel(tr("隐藏浮窗", "Hide Panel"))
            }
            .buttonStyle(.borderless)
            if monitor.isDemo {
                DemoBanner()
            }
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(monitor.count { $0 == .running }.formatted())
                    .font(.system(size: 26, weight: .semibold, design: .rounded))
                    .foregroundStyle(Palette.teal)
                Text(JobState.running.label).font(.caption)
                Spacer()
                let queued = monitor.count { $0 == .queued }
                Text(tr("\(queued) 排队", "\(queued) queued"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .monospacedDigit()
            Divider()
            ScrollView {
                VStack(spacing: 7) {
                    ForEach(featuredJobs) { section in
                        CompactJob(asOf: monitor.updateDate ?? Date(), section: section)
                    }
                    if featuredJobs.isEmpty {
                        Text(monitor.collecting
                             ? (monitor.isDemo ? tr("正在加载演示数据…", "Loading demo data…") : tr("正在采集…", "Collecting…"))
                             : tr("暂无进行中的任务", "No active jobs"))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                .padding(.trailing, 4)
            }
            .scrollBounceBehavior(.basedOnSize)
            HStack {
                UpdateLabel(monitor: monitor)
                Spacer()
                if !monitor.errors.isEmpty {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .help(monitor.errors.joined(separator: "\n"))
                        .accessibilityLabel(tr("采集异常", "Collection errors"))
                }
            }
        }
        .padding(12)
        .frame(width: Self.width, height: Self.height(isDemo: monitor.isDemo), alignment: .topLeading)
        .background {
            RoundedRectangle(cornerRadius: 14).fill(Palette.canvas)
        }
        .overlay {
            RoundedRectangle(cornerRadius: 14).strokeBorder(Palette.line)
        }
        .id(monitor.interfaceLanguage)
    }
}

final class DesktopHostingView: NSHostingView<DesktopView> {
    override var mouseDownCanMoveWindow: Bool { true }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private let monitor = Monitor(isDemo: demoLaunch)
    private let popover = NSPopover()
    private var statusItem: NSStatusItem?
    private var dashboard: NSWindow?
    private var desktopPanel: NSPanel?
    private var settingsWindow: NSWindow?
    private var timer: Timer?
    private var requestedNotifications = false
    private var defaults: UserDefaults { .standard }
    private let desktopKey = "HPCDesktopVisible"
    private let launchKey = "HPCDidOpenDashboard"

    func applicationDidFinishLaunching(_ notification: Notification) {
        monitor.didChange = { [weak self] in self?.updateMenuIcon() }
        setupMenu()
        if monitor.isOffline {
            setDesktopVisible(true)
            monitor.refresh()
            openDashboard()
            return
        }
        defaults.register(defaults: [desktopKey: true, "RefreshMinutes": 10, "NotifyJobs": true])
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(setupPreferencesChanged),
            name: Notification.Name("ClusterETASetupPreferencesChanged"),
            object: nil
        )
        if monitor.requiresSetup {
            openSettings()
            return
        }
        startLiveMonitoring()
        if !defaults.bool(forKey: launchKey) {
            openDashboard()
            defaults.set(true, forKey: launchKey)
        }
    }

    private func startLiveMonitoring() {
        guard !monitor.isOffline, !monitor.requiresSetup else { return }
        updateInterfaceLanguage()
        setDesktopVisible(defaults.bool(forKey: desktopKey))
        applyLivePreferences()
        monitor.refresh()
    }

    @objc private func setupPreferencesChanged(_ notification: Notification) {
        updateInterfaceLanguage()
        if timer != nil { applyLivePreferences() }
    }

    private func updateInterfaceLanguage() {
        monitor.updateInterfaceLanguage()
        desktopPanel?.title = tr("集群任务浮窗", "Cluster Jobs Panel")
        settingsWindow?.title = settingsTitle
    }

    private func applyLivePreferences() {
        guard !monitor.isOffline, !monitor.requiresSetup else { return }
        if defaults.bool(forKey: "NotifyJobs"), !requestedNotifications {
            requestedNotifications = true
            let center = UNUserNotificationCenter.current()
            center.delegate = self
            center.requestAuthorization(options: [.alert]) { _, _ in }
        }
        timer?.invalidate()
        let minutes = min(30, max(5, defaults.integer(forKey: "RefreshMinutes")))
        let timer = Timer(timeInterval: TimeInterval(minutes * 60), repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh(showSetup: false) }
        }
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        openDashboard()
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler(UserDefaults.standard.bool(forKey: "NotifyJobs") ? [.banner, .list] : [])
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        Task { @MainActor in
            if response.actionIdentifier == UNNotificationDefaultActionIdentifier {
                openDashboard()
            }
            completionHandler()
        }
    }

    private func setupMenu() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem = item
        item.button?.target = self
        item.button?.action = #selector(toggleMenu)
        item.button?.imagePosition = .imageLeading
        popover.behavior = .transient
        popover.contentViewController = NSHostingController(rootView: MenuView(
            monitor: monitor,
            openDashboard: { [weak self] in self?.openDashboard() },
            toggleDesktop: { [weak self] in self?.toggleDesktop() },
            openSettings: { [weak self] in self?.openSettings() },
            refresh: { [weak self] in self?.refresh() },
            quit: { NSApp.terminate(nil) }
        ))
        updateMenuIcon()
    }

    private func updateMenuIcon() {
        guard let button = statusItem?.button else { return }
        let alerts = monitor.count { $0.isAlert }
        let active = monitor.count { $0 == .running }
        let hasIssue = alerts > 0 || !monitor.errors.isEmpty
        let symbol = hasIssue ? "exclamationmark.circle" : "waveform.path.ecg"
        let image = NSImage(systemSymbolName: symbol, accessibilityDescription: monitor.isDemo ? tr("集群任务演示", "Cluster Jobs Demo") : "ClusterETA")
        image?.isTemplate = true
        button.image = image
        button.title = monitor.isDemo ? tr(" 演示", " Demo") : (active > 0 ? " \(active)" : "")
        if monitor.isDemo {
            button.toolTip = tr("集群任务演示 · 模拟数据", "Cluster Jobs Demo · Sample data")
        } else if monitor.requiresSetup {
            button.toolTip = tr("ClusterETA · 等待设置", "ClusterETA · Setup required")
        } else {
            button.toolTip = hasIssue ? tr("ClusterETA · 需要关注", "ClusterETA · Needs attention")
                : tr("ClusterETA · \(active) 项运行中", "ClusterETA · \(active) running")
        }
    }

    @objc private func toggleMenu() {
        guard let button = statusItem?.button else { return }
        if popover.isShown {
            popover.performClose(nil)
        } else {
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        }
    }

    private func openDemo() {
        guard !monitor.isOffline else { return }
        popover.performClose(nil)
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.createsNewApplicationInstance = true
        configuration.arguments = ["--demo"]
        Task { @MainActor in
            do {
                _ = try await NSWorkspace.shared.openApplication(at: Bundle.main.bundleURL, configuration: configuration)
            } catch {
                NSAlert(error: error).runModal()
            }
        }
    }

    private func refresh(showSetup: Bool = true) {
        if monitor.requiresSetup {
            timer?.invalidate()
            timer = nil
            setDesktopVisible(false)
            updateMenuIcon()
            if showSetup { openSettings() }
            return
        }
        monitor.refresh()
    }

    private func openSettings() {
        guard !monitor.isOffline else { return }
        popover.performClose(nil)
        let window: NSWindow
        if let settingsWindow, settingsWindow.isVisible {
            window = settingsWindow
        } else {
            window = NSWindow(
                contentRect: CGRect(x: 0, y: 0, width: 550, height: 610),
                styleMask: [.titled, .closable, .miniaturizable, .resizable],
                backing: .buffered,
                defer: false
            )
            window.isReleasedWhenClosed = false
            window.contentMinSize = CGSize(width: 490, height: 500)
            window.contentView = NSHostingView(rootView: SetupView(
                onSaved: { [weak self] in self?.settingsSaved() },
                onDemo: { [weak self] in self?.openDemo() }
            ))
            window.center()
            settingsWindow = window
        }
        window.title = settingsTitle
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private var settingsTitle: String {
        monitor.requiresSetup ? tr("设置 ClusterETA", "Set Up ClusterETA") : tr("ClusterETA 设置", "ClusterETA Settings")
    }

    private func settingsSaved() {
        guard !monitor.requiresSetup else { return }
        let needsDashboard = timer == nil
        settingsWindow?.close()
        settingsWindow = nil
        startLiveMonitoring()
        if needsDashboard {
            openDashboard()
            defaults.set(true, forKey: launchKey)
        }
    }

    private func openDashboard() {
        if monitor.requiresSetup {
            openSettings()
            return
        }
        if !monitor.isOffline, timer == nil { startLiveMonitoring() }
        popover.performClose(nil)
        let window: NSWindow
        if let dashboard {
            window = dashboard
        } else {
            window = NSWindow(
                contentRect: CGRect(x: 0, y: 0, width: 720, height: 545),
                styleMask: [.titled, .closable, .miniaturizable, .resizable],
                backing: .buffered,
                defer: false
            )
            window.title = monitor.isDemo ? tr("ClusterETA · 演示", "ClusterETA · Demo") : "ClusterETA"
            window.isReleasedWhenClosed = false
            window.contentMinSize = CGSize(width: 570, height: 390)
            window.contentView = NSHostingView(rootView: Dashboard(
                monitor: monitor,
                toggleDesktop: { [weak self] in self?.toggleDesktop() },
                openSettings: { [weak self] in self?.openSettings() },
                refresh: { [weak self] in self?.refresh() }
            ))
            window.center()
            if !monitor.isOffline {
                window.setFrameAutosaveName("HPCDashboard")
                window.setFrameUsingName("HPCDashboard")
            }
            dashboard = window
        }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private func toggleDesktop() {
        if monitor.requiresSetup {
            openSettings()
            return
        }
        setDesktopVisible(!monitor.desktopVisible)
    }

    private func setDesktopVisible(_ show: Bool) {
        monitor.desktopVisible = show
        if !monitor.isOffline, !monitor.requiresSetup {
            defaults.set(show, forKey: desktopKey)
        }
        guard show else {
            desktopPanel?.orderOut(nil)
            return
        }
        if let desktopPanel {
            desktopPanel.orderFrontRegardless()
            return
        }

        let panel = NSPanel(
            contentRect: CGRect(x: 0, y: 0, width: DesktopView.width, height: DesktopView.height(isDemo: monitor.isDemo)),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.title = monitor.isDemo ? tr("集群任务浮窗 · 演示", "Cluster Jobs Panel · Demo") : tr("集群任务浮窗", "Cluster Jobs Panel")
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.isMovableByWindowBackground = true
        panel.collectionBehavior = [.canJoinAllSpaces, .ignoresCycle, .stationary]
        panel.level = .init(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
        panel.contentView = DesktopHostingView(rootView: DesktopView(
            monitor: monitor,
            openDashboard: { [weak self] in self?.openDashboard() },
            hide: { [weak self] in self?.setDesktopVisible(false) }
        ))
        if let screen = NSScreen.main {
            let frame = screen.visibleFrame
            panel.setFrameOrigin(CGPoint(x: frame.maxX - panel.frame.width - 18, y: frame.maxY - panel.frame.height - 18))
        }
        if !monitor.isOffline {
            panel.setFrameAutosaveName("HPCDesktopPanelV2")
            panel.setFrameUsingName("HPCDesktopPanelV2")
        }
        desktopPanel = panel
        panel.orderFrontRegardless()
    }
}

@main
struct ClusterETAApp {
    @MainActor
    static func main() {
        let application = NSApplication.shared
        application.setActivationPolicy(.accessory)
        let delegate = AppDelegate()
        application.delegate = delegate
        withExtendedLifetime(delegate) { application.run() }
    }
}
