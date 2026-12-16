import AppKit
import CoreGraphics
import SwiftUI
import UserNotifications

enum JobState: String, CaseIterable {
    case running, queued, failed, completed, stalled, unknown, stale, paused, resolved

    init(value: String) {
        self = Self(rawValue: value) ?? .unknown
    }

    var label: String {
        switch self {
        case .running: "运行中"
        case .queued: "排队中"
        case .failed: "失败"
        case .completed: "已完成"
        case .stalled: "停滞"
        case .unknown: "未知"
        case .stale: "状态过期"
        case .paused: "已暂停"
        case .resolved: "已解决"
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
    let state: String
    let progress: Double?
    let eta: Double?
    let elapsed: Double?
    let note: String?
    let group: String?
    let project: String?
    let purpose: String?
    let resolvedBy: String?
    let retryOf: String?

    var key: [String] { [host, id] }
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
    var schedulerTitle: String { name.isEmpty ? id : name }
    var title: String {
        let parts = [project, purpose ?? schedulerTitle].compactMap { label -> String? in
            guard let label = label?.trimmingCharacters(in: .whitespacesAndNewlines), !label.isEmpty else { return nil }
            return label
        }
        return parts.isEmpty ? schedulerTitle : parts.joined(separator: " · ")
    }
    var fraction: Double? {
        guard let progress, progress.isFinite else { return nil }
        return min(1, max(0, progress))
    }

    var location: String {
        if isSummary { return host }
        return Self.location(host: host, id: id)
    }

    static func location(host: String, id: String) -> String { "\(host) · \(id)" }
}

struct Snapshot: Decodable {
    let updated: Double
    let jobs: [Job]
    let errors: [String]
}

enum CollectorError: LocalizedError {
    case resourceMissing
    case failed(Int32)
    case invalidSnapshot
    case fixtureUnreadable
    case demoUnreadable

    var errorDescription: String? {
        switch self {
        case .resourceMissing: "应用包里缺少 collect.py。"
        case let .failed(code): "采集程序退出（代码 \(code)）。"
        case .invalidSnapshot: "采集结果无法读取。"
        case .fixtureUnreadable: "无法读取离线测试数据。"
        case .demoUnreadable: "无法读取应用包里的演示数据。"
        }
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
        let fixture = ProcessInfo.processInfo.environment["HPC_FIXTURE"]
        let script = Bundle.main.url(forResource: "collect", withExtension: "py")
        return try await Task.detached(priority: .utility) {
            let data: Data
            if let fixture {
                do {
                    data = try Data(contentsOf: URL(fileURLWithPath: fixture))
                } catch {
                    throw CollectorError.fixtureUnreadable
                }
            } else {
                guard let script else { throw CollectorError.resourceMissing }
                let process = Process()
                process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
                process.arguments = ["-B", script.path]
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
    @Published var desktopVisible = false

    private var observedStates: [[String]: JobState] = [:]
    private var alertedTimeouts: Set<[String]> = []
    private let fixture = ProcessInfo.processInfo.environment["HPC_FIXTURE"] != nil
    let isDemo: Bool
    var didChange: (() -> Void)?

    init(isDemo: Bool) {
        self.isDemo = isDemo
    }

    var offersDemo: Bool {
        guard !isDemo, !fixture else { return false }
        let files = FileManager.default
        let data = ProcessInfo.processInfo.environment["HPC_DATA"].map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? files.homeDirectoryForCurrentUser.appendingPathComponent("Projects/HPCMonitorData", isDirectory: true)
        return !files.fileExists(atPath: data.appendingPathComponent("config.json").path)
    }

    var errors: [String] { (refreshError.map { [$0] } ?? []) + (snapshot?.errors ?? []) }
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

    var compactJobs: [Job] { jobs.filter { !$0.isResolvedFailure } }

    var attentionCount: Int {
        snapshot?.jobs.count { !$0.isSummary && $0.requiresAttention } ?? 0
    }

    func count(where includes: (JobState) -> Bool) -> Int {
        snapshot?.jobs.reduce(into: 0) { count, job in
            if !job.isSummary && includes(job.status) { count += 1 }
        } ?? 0
    }

    func refresh() {
        guard !collecting else { return }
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
                    let rows = previous.jobs.map { job in
                        Job(host: job.host, id: job.id, name: job.name, state: "stale",
                            progress: job.progress, eta: nil, elapsed: job.elapsed,
                            note: "刷新失败 · 上次记录", group: job.group,
                            project: job.project, purpose: job.purpose,
                            resolvedBy: job.resolvedBy, retryOf: job.retryOf)
                    }
                    snapshot = Snapshot(updated: previous.updated, jobs: rows, errors: [])
                }
            }
        }
    }

    private func observeTransitions(_ jobs: [Job]) {
        var notices: [(job: Job, label: String)] = []
        for job in jobs where !job.isSummary {
            let status = job.status
            guard status != .stale && status != .unknown else { continue }
            let previous = observedStates.updateValue(status, forKey: job.key)
            if let previous, previous != status, status.isAlert || status == .completed {
                notices.append((job, status.label))
            } else if status == .running, job.note?.contains("可能超时") == true,
                      alertedTimeouts.insert(job.key).inserted {
                notices.append((job, "可能超时"))
            }
        }
        guard !fixture, !notices.isEmpty else { return }
        let center = UNUserNotificationCenter.current()
        if notices.count > 3 {
            let content = UNMutableNotificationContent()
            content.title = "HPC 任务状态更新"
            content.body = notices.prefix(3).map { "\($0.job.title) · \($0.label)" }.joined(separator: "，")
                + "，另有 \(notices.count - 3) 项。"
            center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
        } else {
            for (job, label) in notices {
                let content = UNMutableNotificationContent()
                content.title = "HPC 任务\(label)"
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
    if minutes == 0 { return "<1 分钟" }
    let hours = minutes / 60
    if hours >= 48 { return "\(hours / 24) 天 \(hours % 24) 小时" }
    if hours > 0 { return "\(hours) 小时 \(minutes % 60) 分钟" }
    return "\(minutes) 分钟"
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
                Text(monitor.isDemo ? "正在加载演示数据…" : "正在采集…")
            } else if let date = monitor.updateDate {
                Image(systemName: "clock")
                    .accessibilityHidden(true)
                let time = date.formatted(date: includesDate ? .abbreviated : .omitted, time: .shortened)
                Text(monitor.isDemo ? "演示加载于 \(time)" : "采集于 \(time)")
            } else if monitor.isDemo {
                Text(monitor.errors.isEmpty ? "等待加载演示数据" : "演示数据加载失败")
            } else {
                Text(monitor.errors.isEmpty ? "等待首次采集" : "采集失败")
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
        .lineLimit(1)
    }
}

struct DemoBanner: View {
    var body: some View {
        Label("演示模式 · 模拟数据", systemImage: "play.rectangle")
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
            Text(seconds > 0 ? "约 " + duration(seconds) : "待更新")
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
                Text(job.title == job.schedulerTitle || job.name.isEmpty ? job.location : "\(job.location) · \(job.name)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                if let id = job.resolvedBy, !id.isEmpty {
                    relation("成功补跑", id: id)
                }
                if let id = job.retryOf, !id.isEmpty {
                    relation("补跑自", id: id)
                }
                if let note = job.note, !note.isEmpty {
                    Text(note)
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
                        Text(value.formatted(.percent.precision(.fractionLength(0))))
                            .font(.caption.weight(.semibold))
                            .monospacedDigit()
                    }
                    StatePill(state: job.status)
                }
                if let value = job.fraction {
                    ProgressStrip(value: value, color: job.status.color)
                }
                if let remaining = job.eta, job.status == .running {
                    Remaining(deadline: asOf.addingTimeInterval(remaining))
                    Text("预计 " + asOf.addingTimeInterval(remaining).formatted(.dateTime.month().day().hour().minute()))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                if let elapsed = job.elapsed {
                    Text("已运行 \(duration(elapsed))")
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

enum Filter: String, CaseIterable, Identifiable {
    case all = "全部"
    case active = "运行中"
    case queued = "排队中"
    case attention = "需关注"
    case completed = "已完成"
    case resolved = "已解决"

    var id: Self { self }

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

struct Dashboard: View {
    @ObservedObject var monitor: Monitor
    let toggleDesktop: () -> Void
    let openDemo: () -> Void
    @State private var query = ""
    @State private var filter: Filter = .all

    private var matchingJobs: [Job] {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
        return monitor.jobs.filter { job in
            guard filter.includes(job) else { return false }
            if needle.isEmpty || job.location.localizedCaseInsensitiveCompare(needle) == .orderedSame { return true }
            return [job.title, job.name, job.host, job.id, job.group, job.note, job.resolvedBy, job.retryOf].contains {
                $0?.localizedCaseInsensitiveContains(needle) == true
            }
        }
    }

    var body: some View {
        let jobs = matchingJobs
        let availableJobKeys = Set(monitor.snapshot?.jobs.map(\.key) ?? [])
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 15) {
                HStack(spacing: 11) {
                    Mark()
                    VStack(alignment: .leading, spacing: 3) {
                        Text("集群任务").font(.title2.weight(.semibold))
                        UpdateLabel(monitor: monitor, includesDate: true)
                    }
                    Spacer()
                    Button(action: toggleDesktop) {
                        Label(monitor.desktopVisible ? "隐藏浮窗" : "显示浮窗", systemImage: "macwindow")
                    }
                    Button(action: monitor.refresh) {
                        Label("刷新", systemImage: "arrow.clockwise")
                    }
                    .keyboardShortcut("r", modifiers: .command)
                    .disabled(monitor.collecting)
                }
                if monitor.isDemo {
                    DemoBanner()
                } else if monitor.offersDemo {
                    Button("查看演示", action: openDemo)
                }
                HStack(spacing: 8) {
                    MetricCard(value: monitor.count { $0 == .running }, label: "运行中", symbol: "bolt", color: Palette.teal)
                    MetricCard(value: monitor.count { $0 == .queued }, label: "排队中", symbol: "clock", color: .blue)
                    MetricCard(value: monitor.attentionCount, label: "需关注", symbol: "exclamationmark.circle", color: .orange)
                    MetricCard(value: monitor.count { $0 == .completed }, label: "已完成", symbol: "checkmark.circle", color: .green)
                }
                HStack(spacing: 10) {
                    HStack(spacing: 6) {
                        Image(systemName: "magnifyingglass")
                            .foregroundStyle(.secondary)
                            .accessibilityHidden(true)
                        TextField("搜索项目、用途、任务名或编号", text: $query)
                            .textFieldStyle(.plain)
                        if !query.isEmpty {
                            Button {
                                query = ""
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                            }
                            .buttonStyle(.plain)
                            .foregroundStyle(.secondary)
                            .accessibilityLabel("清除搜索")
                        }
                    }
                    .padding(7)
                    .background(Palette.tile, in: RoundedRectangle(cornerRadius: 7))
                    .overlay {
                        RoundedRectangle(cornerRadius: 7).strokeBorder(Palette.line)
                    }
                    Picker("状态", selection: $filter) {
                        ForEach(Filter.allCases) { Text($0.rawValue).tag($0) }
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
                            Label("采集异常", systemImage: "exclamationmark.triangle.fill")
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
                    if jobs.isEmpty {
                        Text(emptyMessage)
                            .font(.callout)
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 28)
                    }
                    LazyVStack(spacing: 7) {
                        ForEach(jobs, id: \.key) { job in
                            JobDetailRow(asOf: monitor.updateDate ?? Date(), job: job, availableJobKeys: availableJobKeys) { location in
                                filter = .all
                                query = location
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
    }

    private var emptyMessage: String {
        if !query.isEmpty || filter != .all { return "没有符合条件的任务" }
        if monitor.isDemo { return monitor.collecting ? "正在加载演示数据…" : "暂无演示任务" }
        if monitor.collecting { return "正在采集任务状态…" }
        if monitor.snapshot == nil, !monitor.errors.isEmpty { return "暂无成功采集的任务记录" }
        return "暂无任务"
    }
}

struct CompactJob: View {
    let asOf: Date
    let job: Job

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Circle().fill(job.status.color).frame(width: 6, height: 6)
                    .accessibilityHidden(true)
                Text(job.title).lineLimit(1)
                    .help("\(job.title) · \(job.location)")
                Spacer(minLength: 2)
                if let eta = job.eta, job.status == .running {
                    Remaining(deadline: asOf.addingTimeInterval(eta))
                }
                if let progress = job.fraction, job.status == .running {
                    Text(progress.formatted(.percent.precision(.fractionLength(0))))
                        .monospacedDigit()
                        .foregroundStyle(.secondary)
                        .fixedSize()
                        .accessibilityLabel("进度 \(progress.formatted(.percent))")
                } else {
                    Text(job.status.label)
                        .foregroundStyle(.secondary)
                        .fixedSize()
                }
            }
            if let progress = job.fraction {
                ProgressStrip(value: progress, color: job.status.color)
            }
        }
        .font(.caption)
        .accessibilityElement(children: .combine)
    }
}

struct MenuView: View {
    @ObservedObject var monitor: Monitor
    let openDashboard: () -> Void
    let toggleDesktop: () -> Void
    let openDemo: () -> Void
    let quit: () -> Void

    var body: some View {
        let jobs = monitor.compactJobs.prefix(5)
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 9) {
                Mark(size: 32)
                VStack(alignment: .leading, spacing: 2) {
                    Text("集群任务").font(.headline)
                    UpdateLabel(monitor: monitor)
                }
                Spacer()
                Button(action: monitor.refresh) {
                    Image(systemName: "arrow.clockwise").frame(width: 17, height: 17)
                }
                .help("立即刷新")
                .accessibilityLabel("立即刷新")
                .disabled(monitor.collecting)
            }
            if monitor.isDemo {
                DemoBanner()
            } else if monitor.offersDemo {
                Button("查看演示", action: openDemo)
            }
            HStack(spacing: 10) {
                countLabel("运行", monitor.count { $0 == .running }, Palette.teal)
                countLabel("排队", monitor.count { $0 == .queued }, .blue)
                countLabel("需关注", monitor.attentionCount, .orange)
            }
            if !monitor.errors.isEmpty {
                Label("采集异常 · \(monitor.errors.count) 条", systemImage: "exclamationmark.triangle")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .help(monitor.errors.joined(separator: "\n"))
            }
            if !jobs.isEmpty {
                Divider()
                VStack(spacing: 8) {
                    ForEach(jobs, id: \.key) { job in
                        CompactJob(asOf: monitor.updateDate ?? Date(), job: job)
                    }
                }
            }
            Divider()
            HStack(spacing: 6) {
                Button("查看详情", action: openDashboard)
                    .keyboardShortcut(.defaultAction)
                Button(monitor.desktopVisible ? "隐藏浮窗" : "显示浮窗", action: toggleDesktop)
                Spacer(minLength: 0)
                Button("退出", action: quit)
            }
        }
        .frame(width: 320, alignment: .leading)
        .padding(12)
        .tint(Palette.teal)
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
    static func height(isDemo: Bool) -> CGFloat { isDemo ? 237 : 204 }

    private var featuredJobs: [Job] {
        Array(monitor.compactJobs.filter { $0.status != .completed }.prefix(3))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 7) {
                Mark(size: 24)
                Text("集群任务").font(.callout.weight(.semibold))
                Spacer()
                Button(action: openDashboard) {
                    Image(systemName: "arrow.up.right.square")
                }
                .help("查看详情")
                .accessibilityLabel("查看详情")
                Button(action: hide) {
                    Image(systemName: "xmark")
                }
                .help("隐藏浮窗")
                .accessibilityLabel("隐藏浮窗")
            }
            .buttonStyle(.borderless)
            if monitor.isDemo {
                DemoBanner()
            }
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(monitor.count { $0 == .running }.formatted())
                    .font(.system(size: 26, weight: .semibold, design: .rounded))
                    .foregroundStyle(Palette.teal)
                Text("运行中").font(.caption)
                Spacer()
                Text("\(monitor.count { $0 == .queued }) 排队")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .monospacedDigit()
            Divider()
            VStack(spacing: 7) {
                ForEach(featuredJobs, id: \.key) { job in
                    CompactJob(asOf: monitor.updateDate ?? Date(), job: job)
                }
                if featuredJobs.isEmpty {
                    Text(monitor.collecting
                         ? (monitor.isDemo ? "正在加载演示数据…" : "正在采集…")
                         : "暂无进行中的任务")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            Spacer(minLength: 0)
            HStack {
                UpdateLabel(monitor: monitor)
                Spacer()
                if !monitor.errors.isEmpty {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .help(monitor.errors.joined(separator: "\n"))
                        .accessibilityLabel("采集异常")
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
    }
}

final class DesktopHostingView: NSHostingView<DesktopView> {
    override var mouseDownCanMoveWindow: Bool { true }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private let monitor = Monitor(isDemo: ProcessInfo.processInfo.arguments.contains("--demo"))
    private let popover = NSPopover()
    private var statusItem: NSStatusItem?
    private var dashboard: NSWindow?
    private var desktopPanel: NSPanel?
    private var timer: Timer?
    private let defaults = UserDefaults.standard
    private let desktopKey = "HPCDesktopVisible"
    private let launchKey = "HPCDidOpenDashboard"

    func applicationDidFinishLaunching(_ notification: Notification) {
        monitor.didChange = { [weak self] in self?.updateMenuIcon() }
        setupMenu()
        if monitor.isDemo {
            setDesktopVisible(true)
            monitor.refresh()
            openDashboard()
            return
        }
        defaults.register(defaults: [desktopKey: true])
        setDesktopVisible(defaults.bool(forKey: desktopKey))
        if !defaults.bool(forKey: launchKey) {
            openDashboard()
            defaults.set(true, forKey: launchKey)
        }
        if ProcessInfo.processInfo.environment["HPC_FIXTURE"] == nil {
            let center = UNUserNotificationCenter.current()
            center.delegate = self
            center.requestAuthorization(options: [.alert]) { _, _ in }
        }
        monitor.refresh()
        let timer = Timer(timeInterval: 600, repeats: true) { [weak monitor] _ in
            Task { @MainActor in monitor?.refresh() }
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
        completionHandler([.banner, .list])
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
            openDemo: { [weak self] in self?.openDemo() },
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
        let image = NSImage(systemSymbolName: symbol, accessibilityDescription: monitor.isDemo ? "集群任务演示" : "集群任务")
        image?.isTemplate = true
        button.image = image
        button.title = monitor.isDemo ? " 演示" : (active > 0 ? " \(active)" : "")
        if monitor.isDemo {
            button.toolTip = "集群任务演示 · 模拟数据"
        } else {
            button.toolTip = hasIssue ? "集群任务 · 需要关注" : "集群任务 · \(active) 项运行中"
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

    private func openDashboard() {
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
            window.title = monitor.isDemo ? "HPC Monitor · 演示" : "HPC Monitor"
            window.isReleasedWhenClosed = false
            window.contentMinSize = CGSize(width: 570, height: 390)
            window.contentView = NSHostingView(rootView: Dashboard(
                monitor: monitor,
                toggleDesktop: { [weak self] in self?.toggleDesktop() },
                openDemo: { [weak self] in self?.openDemo() }
            ))
            window.center()
            let frameName = monitor.isDemo ? "HPCDemoDashboard" : "HPCDashboard"
            window.setFrameAutosaveName(frameName)
            window.setFrameUsingName(frameName)
            dashboard = window
        }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private func toggleDesktop() {
        setDesktopVisible(!monitor.desktopVisible)
    }

    private func setDesktopVisible(_ show: Bool) {
        monitor.desktopVisible = show
        if !monitor.isDemo {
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
        panel.title = monitor.isDemo ? "集群任务浮窗 · 演示" : "集群任务浮窗"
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
        let frameName = monitor.isDemo ? "HPCDemoDesktopPanel" : "HPCDesktopPanelV2"
        panel.setFrameAutosaveName(frameName)
        panel.setFrameUsingName(frameName)
        desktopPanel = panel
        panel.orderFrontRegardless()
    }
}

@main
struct HPCMonitorApp {
    @MainActor
    static func main() {
        let application = NSApplication.shared
        application.setActivationPolicy(.accessory)
        let delegate = AppDelegate()
        application.delegate = delegate
        withExtendedLifetime(delegate) { application.run() }
    }
}
