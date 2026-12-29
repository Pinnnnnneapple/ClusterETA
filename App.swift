import AppKit
import CoreGraphics
import Security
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
    "未核实运行，保留原记录":"Run unverified, original record retained", "已归档":"Archived",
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
    case running, queued, failed, completed, stalled, unknown, stale, paused, resolved, handled
    case pending, review, ended, archived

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
        case .handled: tr("已处理", "Handled")
        case .pending: tr("待启动", "Pending")
        case .review: tr("待验收", "Pending review")
        case .ended: tr("已结束", "Ended")
        case .archived: tr("已归档", "Archived")
        }
    }

    var color: Color {
        switch self {
        case .running: Palette.teal
        case .queued: .blue
        case .failed: .red
        case .completed: .green
        case .stalled, .review: .orange
        case .unknown, .stale, .resolved, .handled, .pending, .ended, .archived: .secondary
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
        case .review: 4
        case .pending, .paused: 5
        case .stale, .unknown: 6
        case .completed, .ended: 7
        case .resolved, .handled: 8
        case .archived: 9
        }
    }
}

enum FailureDisposition: String, Codable {
    case handled, removed

    var label: String {
        switch self {
        case .handled: tr("已处理", "Handled")
        case .removed: tr("已移除", "Removed")
        }
    }
}

struct FailureIdentity: Codable, Hashable {
    let host: String
    let id: String
    let name: String
    let submitted: Double?
    let attempt: String?
    let start: String?
    let finished: Double?
    let generation: Int?
    let stamp: Double?
}

struct FailureHistoryEntry: Codable, Identifiable {
    let id: FailureIdentity
    let job: Job
    let disposition: FailureDisposition
    let changedAt: Date
}

struct Job: Codable {
    let host: String
    let id: String
    let name: String
    private(set) var state: String
    let progress: Double?
    private(set) var eta: Double?
    private(set) var etaSource: String?
    private(set) var etaReason: String?
    private(set) var eta_spread: [Double]?
    let elapsed: Double?
    private(set) var note: String?
    let group: String?
    let project: String?
    let purpose: String?
    private(set) var resolvedBy: String?
    let retryOf: String?
    let recoveringBy: String?
    let recoveringFrom: String?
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
    let submitted: Double?
    let attempt: String?
    let start_hint: String?
    let finished: Double?
    let stamp: Double?
    private(set) var staleFailure: Bool?
    private(set) var localDisposition: FailureDisposition? = nil
    private(set) var isRunningRetry = false

    private enum CodingKeys: String, CodingKey {
        case host, id, name, state, progress, eta, etaSource, etaReason, eta_spread, elapsed, note
        case group, project, purpose, resolvedBy, retryOf, recoveringBy, recoveringFrom
        case parentId, role, unitIndex, progressBasis
        case generation, generations, generationSize, generationDone, accepted, done, total
        case submitted, attempt, start_hint, finished, stamp
        case staleFailure = "_staleFailure"
    }

    var key: [String] { [host, id] }
    var parentKey: [String]? { parentId.map { [host, $0] } }
    var status: JobState {
        let reported = JobState(value: state)
        if reported == .failed && resolvedBy?.isEmpty == false { return .resolved }
        if localDisposition == .handled { return .handled }
        return reported
    }
    var stateLabel: String { isRunningRetry ? tr("已恢复运行", "Running again") : status.label }
    var stateColor: Color { isRunningRetry ? .yellow : status.color }
    var resolutionLabel: String {
        if state == "resolved", id.hasPrefix("bg-"), resolvedBy?.hasPrefix("bg-") == true {
            return tr("验收任务", "Verified by")
        }
        return tr("成功补跑", "Resolved by retry")
    }
    var failureIdentity: FailureIdentity? {
        guard !host.isEmpty, !id.isEmpty, !name.isEmpty else { return nil }
        let isRecordedAttempt = isSummary || id.hasPrefix("bg-")
        if isRecordedAttempt {
            guard let attempt, !attempt.isEmpty else { return nil }
            // Campaign rows can fail more than once under the same run ID.
            if isSummary && stamp == nil { return nil }
        } else {
            guard let submitted, submitted > 0 else { return nil }
        }
        return FailureIdentity(host: host, id: id, name: name, submitted: isRecordedAttempt ? nil : submitted,
                               attempt: attempt?.isEmpty == false ? attempt : nil, start: start_hint, finished: finished,
                               generation: isSummary ? generation : nil, stamp: isSummary ? stamp : nil)
    }
    var acceptsFailureAction: Bool {
        state == "failed" && resolvedBy?.isEmpty != false
    }
    var acceptsStoredFailureAction: Bool {
        acceptsFailureAction || (state == "stale" && staleFailure == true && resolvedBy?.isEmpty != false)
    }
    func applying(_ disposition: FailureDisposition) -> Self {
        var job = self
        job.localDisposition = disposition
        return job
    }
    func markingRunningRetry() -> Self {
        var job = self
        job.isRunningRetry = true
        return job
    }
    var isResolvedFailure: Bool {
        status == .resolved || (status == .stale && resolvedBy?.isEmpty == false)
    }
    var requiresAttention: Bool {
        if isIncident && status == .stale { return false }
        return status.isAlert || status == .unknown || (status == .stale && !isResolvedFailure)
    }
    var compactPriority: Int? {
        switch status {
        case .failed, .stalled, .running, .queued, .review: status.priority
        case .stale where acceptsStoredFailureAction: JobState.failed.priority
        default: nil
        }
    }
    var isIncident: Bool { id.hasPrefix("@incident:") }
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
        if isIncident, let purpose, !purpose.isEmpty {
            if let project, !project.isEmpty, !purpose.hasPrefix(project + " ·") { return "\(project) · \(purpose)" }
            return purpose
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

    var estimateSourceLabel: String? {
        switch etaSource {
        case "live": tr("实时进度", "Live progress")
        case "history": tr("历史记录", "Past runs")
        case "combined": tr("实时进度和历史记录", "Live progress and past runs")
        default: nil
        }
    }

    var estimateRange: ClosedRange<Double>? {
        guard remainingSeconds != nil, let values = eta_spread, values.count == 2,
              values.allSatisfy(\.isFinite), values[0] >= 0, values[0] < values[1] else { return nil }
        return values[0]...values[1]
    }

    var estimateUnavailable: String? {
        guard remainingSeconds == nil else { return nil }
        switch status {
        case .pending, .review, .ended, .archived: return nil
        default: break
        }
        switch etaReason {
        case "queued": return tr("开始运行后才能估算", "Estimate available after the job starts")
        case "paused": return tr("作业已暂停", "The job is paused")
        case "stalled": return tr("进度停滞", "Progress has stalled")
        case "stale": return tr("作业状态已过期", "The job status is out of date")
        case "inactive": return tr("当前作业状态无法估算", "The current job state does not support an estimate")
        case "controller": return tr("主控任务没有独立计算进度", "The controller has no separate compute progress")
        case "invalid_progress": return tr("进度记录不一致", "Progress records are inconsistent")
        case "stale_progress": return tr("进度记录已过期", "The progress record is out of date")
        case "insufficient_samples":
            if isGroup { return tr("可比的整组历史记录不足", "Too few comparable runs for the whole group") }
            if progressBasis == "wrf" {
                return tr("实时估算需最近 30 分钟内至少 3 条进度记录",
                          "Live estimates need at least 3 progress records within the past 30 minutes")
            }
            return tr("可比的作业历史记录不足", "Too few comparable past runs")
        case "beyond_history": return tr("已运行时间超出可比历史记录", "Elapsed time exceeds comparable past runs")
        case "missing_progress": return tr("缺少可用的进度记录", "No usable progress record")
        case "completed", "failed": return nil
        default: return status == .running && !isController
            ? tr("缺少估算所需的数据", "Not enough data for an estimate") : nil
        }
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

    static func uniqueKeys(in jobs: [Job]) -> Set<[String]> {
        var seen: Set<[String]> = []
        var duplicates: Set<[String]> = []
        for job in jobs where !seen.insert(job.key).inserted {
            duplicates.insert(job.key)
        }
        return seen.subtracting(duplicates)
    }

    func markedStale() -> Self {
        switch status {
        case .pending, .review, .ended, .archived: return self
        default: break
        }
        var job = self
        job.staleFailure = acceptsStoredFailureAction
        job.state = "stale"
        job.isRunningRetry = false
        job.eta = nil
        job.etaSource = nil
        job.etaReason = "stale"
        job.eta_spread = nil
        let staleNote = tr("刷新失败 · 上次记录", "Refresh failed · Last known data")
        job.note = isIncident && note?.isEmpty == false ? "\(staleNote) · \(note!)" : staleNote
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
    var runningRetries: [Job] { children.filter(\.isRunningRetry) }
    var alertCount: Int { children.count { $0.requiresAttention } }
    var compactAlertCount: Int {
        children.count { child in
            child.compactPriority.map { $0 <= JobState.stalled.priority } ?? false
        }
    }
    var runningCount: Int { children.count { !$0.isSummary && $0.status == .running } }
    var runningBreakdown: String? {
        let controllerCount = controllers.count { $0.status == .running }
        guard controllerCount > 0 else { return nil }
        let workerCount = workers.count { $0.status == .running }
        let otherCount = runningCount - controllerCount - workerCount
        let controllersLabel = controllerCount == 1 ? "controller" : "controllers"
        var roles = [tr("\(controllerCount) 主控", "\(controllerCount) \(controllersLabel)")]
        if workerCount > 0 {
            let workersLabel = workerCount == 1 ? "worker" : "workers"
            roles.append(tr("\(workerCount) 计算", "\(workerCount) \(workersLabel)"))
        }
        if otherCount > 0 {
            roles.append(tr("\(otherCount) 其他", "\(otherCount) other"))
        }
        return roles.joined(separator: " · ")
    }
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

enum AlertEvent: String, CaseIterable, Identifiable {
    case completed, failed, stalled, timeout, resolved, queued

    static let preferencesKey = "AlertEvents"
    static let defaults = allCases.filter { $0 != .queued }.map(\.rawValue)
    var id: Self { self }

    var label: (zh: String, en: String) {
        switch self {
        case .completed: ("完成", "Completed")
        case .failed: ("失败或中断", "Failed or interrupted")
        case .stalled: ("停滞", "Stalled")
        case .timeout: ("可能超时", "May time out")
        case .resolved: ("恢复并验收", "Recovered and verified")
        case .queued: ("排队至少 1 小时", "Queued for at least 1 hour")
        }
    }
}

enum BarkCredential {
    static let enabledKey = "BarkEnabled"

    private static var item: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "io.github.hpcmonitor.desktop.bark",
         kSecAttrAccount as String: "push-url"]
    }

    static func isSaved() -> Bool {
        SecItemCopyMatching(item as CFDictionary, nil) == errSecSuccess
    }

    static func read() -> String? {
        var query = item
        query[kSecReturnData as String] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func save(_ url: String) -> Bool {
        let value = Data(url.utf8)
        var entry = item
        entry[kSecValueData as String] = value
        let status = SecItemAdd(entry as CFDictionary, nil)
        if status == errSecDuplicateItem {
            return SecItemUpdate(item as CFDictionary, [kSecValueData as String: value] as CFDictionary) == errSecSuccess
        }
        return status == errSecSuccess
    }

    static func remove() -> Bool {
        let status = SecItemDelete(item as CFDictionary)
        return status == errSecSuccess || status == errSecItemNotFound
    }
}

struct AlertNotice: Codable {
    let title: String
    let body: String
    let level: String
    var localBody: String? = nil
}

enum JobAlerts {
    private struct Reply: Decodable { let ok: Bool }
    private enum Failure: Error { case unavailable, invalidResponse }

    static func observe(snapshot: Data, previous: Data, events: [String], zh: Bool) async throws -> (Data, [AlertNotice]) {
        try await Task.detached(priority: .utility) {
            let body = try JSONSerialization.data(withJSONObject: [
                "op": "observe", "snapshot": JSONSerialization.jsonObject(with: snapshot),
                "previous": JSONSerialization.jsonObject(with: previous), "events": events, "zh": zh
            ])
            let result = try run(body)
            guard let response = try JSONSerialization.jsonObject(with: result) as? [String: Any],
                  let next = response["previous"] as? [String: Any], let notices = response["notices"] else {
                throw Failure.invalidResponse
            }
            return (try JSONSerialization.data(withJSONObject: next),
                    try JSONDecoder().decode([AlertNotice].self, from: JSONSerialization.data(withJSONObject: notices)))
        }.value
    }

    static func validate(_ url: String, zh: Bool) async -> Bool {
        await Task.detached(priority: .utility) { request(["op": "validate", "url": url, "zh": zh]) }.value
    }

    static func test(zh: Bool) async -> Bool {
        await Task.detached(priority: .utility) {
            guard let url = BarkCredential.read() else { return false }
            return request(["op": "test", "url": url, "zh": zh])
        }.value
    }

    static func send(_ notices: [AlertNotice]) async {
        await Task.detached(priority: .utility) {
            guard UserDefaults.standard.bool(forKey: BarkCredential.enabledKey),
                  let url = BarkCredential.read(),
                  let items = try? JSONSerialization.jsonObject(with: JSONEncoder().encode(notices)) else { return }
            _ = request(["op": "send", "url": url, "notices": items])
        }.value
    }

    private static func request(_ fields: [String: Any]) -> Bool {
        guard let payload = try? JSONSerialization.data(withJSONObject: fields),
              let result = try? run(payload), let reply = try? JSONDecoder().decode(Reply.self, from: result) else { return false }
        return reply.ok
    }

    private static func run(_ payload: Data) throws -> Data {
        guard let script = Bundle.main.url(forResource: "alerts", withExtension: "py"),
              let python = LocalPython.executable else { throw Failure.unavailable }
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
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw Failure.invalidResponse }
        return data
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

    static func read() async throws -> (snapshot: Snapshot, data: Data) {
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
                return (try JSONDecoder().decode(Snapshot.self, from: data), data)
            } catch {
                throw CollectorError.invalidSnapshot
            }
        }.value
    }
}

@MainActor
final class Monitor: ObservableObject {
    static let failureHistoryKey = "HPCFailureHistory"
    private static let recoveryFreshness: TimeInterval = 30 * 60
    @Published private(set) var snapshot: Snapshot? {
        didSet {
            let jobs = snapshot?.jobs ?? []
            uniqueJobKeys = Job.uniqueKeys(in: jobs)
            updateRecoveries()
        }
    }
    @Published private(set) var collecting = false
    @Published private(set) var refreshError: String?
    @Published private(set) var alertObservationError: String?
    @Published private(set) var interfaceLanguage = languagePreference
    @Published private(set) var failureHistory: [FailureHistoryEntry]
    @Published var desktopVisible = false

    private var observedAlerts = Data("{}".utf8)
    private var uniqueJobKeys: Set<[String]> = []
    private var recoveries: [[String]: [String]] = [:]
    private var recoveryExpiryTimer: Timer?
    private var failureHistoryRevision = 0
    private let failureDefaults: UserDefaults?
    let isDemo: Bool
    var didChange: (() -> Void)?

    init(isDemo: Bool, failureDefaults: UserDefaults? = nil) {
        self.isDemo = isDemo
        let store = failureDefaults ?? (isDemo || fixturePath != nil ? nil : UserDefaults.standard)
        self.failureDefaults = store
        self.failureHistory = store?.data(forKey: Self.failureHistoryKey).flatMap {
            try? JSONDecoder().decode([FailureHistoryEntry].self, from: $0)
        } ?? []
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

    var errors: [String] {
        [refreshError, alertObservationError].compactMap { $0 } + (snapshot?.errors ?? []).map(translatedError)
    }
    var hasConnectionError: Bool {
        (snapshot?.errors ?? []).contains { $0.contains("找不到 SSH 客户端") || $0.contains("连接超时") || $0.contains("SSH 连接失败") || $0.contains("Connection timed out") || $0.contains("SSH connection failed") }
    }
    var errorLabel: String { hasConnectionError ? tr("连接异常", "Connection error") : tr("采集异常", "Collection errors") }
    var updateDate: Date? { snapshot.map { Date(timeIntervalSince1970: $0.updated) } }

    private static func recoveryIsFresh(_ updated: TimeInterval) -> Bool {
        let age = Date().timeIntervalSince1970 - updated
        return age >= 0 && age < recoveryFreshness
    }

    private func updateRecoveries() {
        recoveryExpiryTimer?.invalidate()
        recoveryExpiryTimer = nil
        guard let snapshot, Self.recoveryIsFresh(snapshot.updated) else {
            recoveries = [:]
            return
        }
        recoveries = Self.activeRecoveries(in: snapshot.jobs, uniqueKeys: uniqueJobKeys)
        guard !recoveries.isEmpty else { return }
        let expiration = Date(timeIntervalSince1970: snapshot.updated + Self.recoveryFreshness)
        let timer = Timer(fire: expiration, interval: 0, repeats: false) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.objectWillChange.send()
                self.recoveries = [:]
                self.recoveryExpiryTimer = nil
                self.didChange?()
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        recoveryExpiryTimer = timer
    }

    private var freshRecoveries: [[String]: [String]] {
        guard !recoveries.isEmpty, let snapshot, Self.recoveryIsFresh(snapshot.updated) else { return [:] }
        return recoveries
    }

    // Confirm both sides of the retry link. An earlier failure in the same
    // chain can also point to the current run through its immediate successor.
    private static func activeRecoveries(in jobs: [Job], uniqueKeys: Set<[String]>) -> [[String]: [String]] {
        let failures = Dictionary(uniqueKeysWithValues: jobs.filter {
            $0.acceptsFailureAction && $0.recoveringBy?.isEmpty == false && uniqueKeys.contains($0.key)
        }.map { ($0.key, $0) })
        var links: [[String]: [String]] = [:]
        for job in jobs where job.status == .running && uniqueKeys.contains(job.key) {
            guard job.etaReason != "stale_progress", job.etaReason != "invalid_progress",
                  let previous = job.recoveringFrom, !previous.isEmpty, previous == job.retryOf else { continue }
            var next: String? = previous
            var chain: Set<[String]> = []
            while let id = next, let failure = failures[[job.host, id]], failure.recoveringBy == job.id {
                guard chain.insert(failure.key).inserted else {
                    chain.removeAll()
                    break
                }
                next = failure.retryOf
            }
            for key in chain { links[key] = job.key }
        }
        return links
    }

    func isRecoveringFailure(_ key: [String]) -> Bool { freshRecoveries[key] != nil }

    var recoveringFailures: [Job] {
        let links = freshRecoveries
        return snapshot?.jobs.filter { links[$0.key] != nil } ?? []
    }

    private var displayedJobs: [Job] {
        let dispositions = Dictionary(failureHistory.map { ($0.id, $0.disposition) },
                                      uniquingKeysWith: { first, _ in first })
        let links = freshRecoveries
        let runningRetryKeys = Set(links.values)
        return snapshot?.jobs.compactMap { job in
            if links[job.key] != nil { return nil }
            if runningRetryKeys.contains(job.key) { return job.markingRunningRetry() }
            guard uniqueJobKeys.contains(job.key), job.acceptsStoredFailureAction, let id = job.failureIdentity,
                  let disposition = dispositions[id] else { return job }
            return disposition == .removed ? nil : job.applying(disposition)
        } ?? []
    }

    var jobs: [Job] {
        displayedJobs.sorted { first, second in
            let firstETA = first.remainingSeconds, secondETA = second.remainingSeconds
            if (firstETA != nil) != (secondETA != nil) { return firstETA != nil }
            if let a = firstETA, let b = secondETA, a != b { return a < b }
            if first.status.priority != second.status.priority {
                return first.status.priority < second.status.priority
            }
            if first.host != second.host { return first.host < second.host }
            return first.title.localizedStandardCompare(second.title) == .orderedAscending
        }
    }

    var sections: [JobSection] { JobSection.partition(jobs) }

    var compactJobs: [JobSection] {
        sections.compactMap { section -> (section: JobSection, priority: Int)? in
            let priorities = ([section.job] + section.children).compactMap { job -> Int? in
                if job.isIncident { return job.status == .failed ? 5 : nil }
                return job.compactPriority.map { $0 * 2 }
            }
            return priorities.min().map { (section, $0) }
        }.sorted { $0.priority < $1.priority }.map(\.section)
    }

    var attentionCount: Int {
        displayedJobs.count { (!$0.isSummary && $0.requiresAttention) || ($0.isIncident && $0.status.isAlert) }
    }

    func count(where includes: (JobState) -> Bool) -> Int {
        displayedJobs.reduce(into: 0) { count, job in
            if !job.isSummary && includes(job.status) { count += 1 }
        }
    }

    func canManageFailure(_ job: Job) -> Bool {
        job.acceptsFailureAction && job.failureIdentity != nil && uniqueJobKeys.contains(job.key)
            && !isRecoveringFailure(job.key)
    }

    var reportedFailures: Set<FailureIdentity> {
        Set(snapshot?.jobs.filter {
            uniqueJobKeys.contains($0.key) && $0.acceptsStoredFailureAction
        }.compactMap(\.failureIdentity) ?? [])
    }

    func manageFailure(_ job: Job, as disposition: FailureDisposition) {
        guard let id = job.failureIdentity, canManageFailure(job),
              let current = snapshot?.jobs.first(where: {
                  $0.acceptsFailureAction && $0.failureIdentity == id
              }) else { return }
        saveFailureHistory([FailureHistoryEntry(id: id, job: current, disposition: disposition, changedAt: Date())]
                           + failureHistory.filter { $0.id != id })
    }

    func restoreFailure(_ id: FailureIdentity) {
        saveFailureHistory(failureHistory.filter { $0.id != id })
    }

    private func saveFailureHistory(_ entries: [FailureHistoryEntry]) {
        guard let data = try? JSONEncoder().encode(entries) else { return }
        failureDefaults?.set(data, forKey: Self.failureHistoryKey)
        failureHistory = entries
        failureHistoryRevision += 1
        didChange?()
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
                snapshot = result.snapshot
                await observeTransitions(result.data, jobs: result.snapshot.jobs)
            } catch {
                refreshError = error.localizedDescription
                if !isDemo, let previous = snapshot {
                    let rows = previous.jobs.map { $0.markedStale() }
                    snapshot = Snapshot(updated: previous.updated, jobs: rows, errors: [])
                }
            }
        }
    }

    static func alertSnapshot(_ data: Data, jobs: [Job], history: [FailureHistoryEntry]) throws -> Data {
        let managed = Set(history.map(\.id))
        guard !managed.isEmpty,
              var snapshot = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              var rows = snapshot["jobs"] as? [[String: Any]], rows.count == jobs.count else { return data }
        let uniqueKeys = Job.uniqueKeys(in: jobs)
        var changed = false
        for (index, job) in jobs.enumerated() where uniqueKeys.contains(job.key) && job.acceptsFailureAction {
            if let id = job.failureIdentity, managed.contains(id) {
                rows[index]["locallyHandled"] = true
                changed = true
            }
        }
        guard changed else { return data }
        snapshot["jobs"] = rows
        return try JSONSerialization.data(withJSONObject: snapshot)
    }

    private func observeTransitions(_ data: Data, jobs: [Job]) async {
        guard !isOffline else { return }
        let defaults = UserDefaults.standard
        let events = defaults.stringArray(forKey: AlertEvent.preferencesKey) ?? AlertEvent.defaults
        var notices: [AlertNotice]
        do {
            while true {
                let revision = failureHistoryRevision
                let payload = try Self.alertSnapshot(data, jobs: jobs, history: failureHistory)
                let (next, pending) = try await JobAlerts.observe(
                    snapshot: payload, previous: observedAlerts, events: events, zh: tr("zh", "en") == "zh"
                )
                guard revision == failureHistoryRevision else { continue }
                (observedAlerts, notices) = (next, pending)
                break
            }
            alertObservationError = nil
        } catch {
            observedAlerts = Data("{}".utf8)
            alertObservationError = tr("无法检查作业通知", "Job alerts could not be checked")
            return
        }
        guard !notices.isEmpty else { return }
        if defaults.bool(forKey: BarkCredential.enabledKey) {
            Task { await JobAlerts.send(notices) }
        }
        guard defaults.bool(forKey: "NotifyJobs") else { return }
        let center = UNUserNotificationCenter.current()
        let authorization = await center.notificationSettings().authorizationStatus
        guard authorization == .authorized || authorization == .provisional else { return }
        for notice in notices {
            let content = UNMutableNotificationContent()
            content.title = notice.title
            content.body = notice.localBody ?? notice.body
            content.threadIdentifier = "ClusterETA.jobs"
            try? await center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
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
    let job: Job

    var body: some View {
        HStack(spacing: 5) {
            Circle().fill(job.stateColor).frame(width: 5, height: 5)
                .accessibilityHidden(true)
            Text(job.stateLabel)
                .font(.caption.weight(.medium))
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(job.stateColor.opacity(job.isRunningRetry ? 0.24 : 0.13), in: Capsule())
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

struct EstimateDetails: View {
    let asOf: Date
    let job: Job

    var body: some View {
        if job.remainingSeconds != nil {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 5) { estimateLabels }
                VStack(alignment: .leading, spacing: 2) { estimateLabels }
            }
            .font(.caption2)
            .foregroundStyle(.secondary)
        } else if let reason = job.estimateUnavailable {
            Text(tr("剩余未知 · \(reason)", "ETA unknown · \(reason)"))
                .font(.caption2)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    @ViewBuilder private var estimateLabels: some View {
        if let source = job.estimateSourceLabel {
            Text(source)
        }
        if let limits = job.estimateRange {
            TimelineView(.periodic(from: .now, by: 60)) { context in
                let elapsed = max(0, context.date.timeIntervalSince(asOf))
                if elapsed < limits.upperBound {
                    let lower = elapsed >= limits.lowerBound ? "0" : duration(limits.lowerBound - elapsed)
                    let upper = duration(limits.upperBound - elapsed)
                    Text(tr("范围 \(lower)–\(upper)", "Range \(lower)–\(upper)"))
                        .monospacedDigit()
                }
            }
        }
    }
}

struct JobDetailRow: View {
    let asOf: Date
    let job: Job
    let monitor: Monitor
    let availableJobKeys: Set<[String]>
    let showRelatedJob: (String, String) -> Void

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
                    .foregroundStyle(job.status == .handled ? .secondary : .primary)
                    .lineLimit(1)
                    .help(job.title)
                let identity = [job.roleLabel, job.unitLabel, job.location,
                                job.title == job.schedulerTitle || job.name.isEmpty ? nil : job.name]
                Text(identity.compactMap { $0 }.joined(separator: " · "))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                if let id = job.resolvedBy, !id.isEmpty {
                    relation(job.resolutionLabel, id: id)
                }
                if let id = job.retryOf, !id.isEmpty {
                    relation(tr("补跑自", "Retry of"), id: id)
                }
                if let id = job.recoveringBy, monitor.isRecoveringFailure(job.key) {
                    relation(tr("当前补跑", "Current retry"), id: id)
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
                    StatePill(job: job)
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
                EstimateDetails(asOf: asOf, job: job)
                    .multilineTextAlignment(.trailing)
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
        .contextMenu {
            FailureJobActions(job: job, monitor: monitor)
        }
    }

    @ViewBuilder
    private func relation(_ label: String, id: String) -> some View {
        let text = "\(label) · \(id)"
        Group {
            let key = [job.host, id]
            if availableJobKeys.contains(key) || monitor.isRecoveringFailure(key) {
                Button {
                    showRelatedJob(job.host, id)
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

struct FailureJobActions: View {
    let job: Job
    let monitor: Monitor

    var body: some View {
        if monitor.canManageFailure(job), let id = job.failureIdentity {
            if job.localDisposition == .handled {
                Button(tr("恢复关注", "Restore to Attention")) {
                    monitor.restoreFailure(id)
                }
            } else {
                Button(tr("标记为已处理", "Mark as Handled")) {
                    monitor.manageFailure(job, as: .handled)
                }
            }
            Button(tr("从列表移除", "Remove from List")) {
                monitor.manageFailure(job, as: .removed)
            }
        }
    }
}

struct JobGroupRow: View {
    let asOf: Date
    let section: JobSection
    let visibleChildren: [Job]
    let monitor: Monitor
    let availableJobKeys: Set<[String]>
    @Binding var isExpanded: Bool
    let showRelatedJob: (String, String) -> Void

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
                StatePill(job: job)
            }
            .contextMenu {
                FailureJobActions(job: job, monitor: monitor)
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
                    JobDetailRow(asOf: asOf, job: child, monitor: monitor,
                                 availableJobKeys: availableJobKeys, showRelatedJob: showRelatedJob)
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
                    .foregroundStyle(job.status == .handled ? .secondary : .primary)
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
            EstimateDetails(asOf: asOf, job: job)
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
    case all, active, queued, attention, completed, resolved, archived, history

    var id: Self { self }

    var label: String {
        switch self {
        case .all: tr("全部", "All")
        case .active: JobState.running.label
        case .queued: JobState.queued.label
        case .attention: tr("需关注", "Needs attention")
        case .completed: JobState.completed.label
        case .resolved: JobState.resolved.label
        case .archived: JobState.archived.label
        case .history: tr("处理记录", "Failure History")
        }
    }

    func includes(_ job: Job, searching: Bool = false) -> Bool {
        switch self {
        case .all: searching || job.status != .archived
        case .active: job.status == .running
        case .queued: job.status == .queued
        case .attention: job.requiresAttention
        case .completed: job.status == .completed
        case .resolved: job.isResolvedFailure
        case .archived: job.status == .archived
        case .history: false
        }
    }
}

extension Job {
    func matchesSearch(_ needle: String) -> Bool {
        if needle.isEmpty { return true }
        return [title, name, location, id, group, purpose, note, isGroup ? tr("作业组", "Job group") : nil,
                resolvedBy, retryOf, unitLabel, roleLabel, status.label, stateLabel].contains {
            $0?.localizedCaseInsensitiveContains(needle) == true
        }
    }
}

extension JobSection {
    func matchingChildren(needle: String, filter: Filter) -> [Job]? {
        let parentMatches = job.matchesSearch(needle)
        let searching = !needle.isEmpty
        let visible = children.filter { filter.includes($0, searching: searching) && (parentMatches || $0.matchesSearch(needle)) }
        return (parentMatches && filter.includes(job, searching: searching)) || !visible.isEmpty ? visible : nil
    }
}

struct FailureHistoryRow: View {
    let entry: FailureHistoryEntry
    let isReported: Bool
    let restore: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            VStack(alignment: .leading, spacing: 5) {
                Text(entry.job.title).font(.callout.weight(.semibold))
                Text(entry.job.location)
                if let finished = entry.job.finished {
                    let time = Date(timeIntervalSince1970: finished).formatted(.dateTime.year().month().day().hour().minute())
                    Text(tr("失败时间 \(time)", "Failed at \(time)"))
                }
                if !isReported {
                    Text(tr("目前未采集到这次失败。恢复后，系统若再次采集到这次失败，列表会重新显示它。",
                            "This failure is absent from the latest collection. After restoring it, it appears in the list if collected again."))
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 4)
            VStack(alignment: .trailing, spacing: 5) {
                Text(entry.disposition.label).fontWeight(.semibold)
                Text(entry.changedAt.formatted(.dateTime.year().month().day().hour().minute()))
                Button(tr("恢复", "Restore"), action: restore)
            }
        }
        .font(.caption)
        .foregroundStyle(.secondary)
        .padding(12)
        .background(Palette.tile, in: RoundedRectangle(cornerRadius: 10))
        .overlay {
            RoundedRectangle(cornerRadius: 10).strokeBorder(Palette.line)
        }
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
        guard filter != .history else { return [] }
        return monitor.sections.compactMap { section in
            section.matchingChildren(needle: needle, filter: filter).map { children in
                (section, children)
            }
        }
    }

    private func revealJob(host: String, id: String) {
        filter = monitor.isRecoveringFailure([host, id]) ? .history : .all
        query = Job.location(host: host, id: id)
    }

    var body: some View {
        let sections = matchingSections
        let asOf = monitor.updateDate ?? Date()
        let availableJobKeys = Set(monitor.jobs.map(\.key))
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
                            Label(monitor.errorLabel, systemImage: "exclamationmark.triangle.fill")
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
                    if filter == .history {
                        failureHistory(asOf: asOf, availableJobKeys: availableJobKeys)
                    } else if sections.isEmpty {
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
                                    monitor: monitor,
                                    availableJobKeys: availableJobKeys,
                                    isExpanded: Binding(
                                        get: { groupExpansion[section.id] ?? (isFiltering || children.contains(where: \.isRunningRetry)) },
                                        set: { groupExpansion[section.id] = $0 }
                                    ),
                                    showRelatedJob: revealJob
                                )
                            } else {
                                JobDetailRow(asOf: asOf, job: section.job, monitor: monitor,
                                             availableJobKeys: availableJobKeys, showRelatedJob: revealJob)
                            }
                        }
                    }
                }
                .padding(17)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
        .background(Palette.canvas)
        .tint(Palette.teal)
        .id(monitor.interfaceLanguage)
        .onChange(of: query) { groupExpansion.removeAll() }
        .onChange(of: filter) { groupExpansion.removeAll() }
    }

    @ViewBuilder private func failureHistory(asOf: Date, availableJobKeys: Set<[String]>) -> some View {
        let history = monitor.failureHistory.filter { $0.job.matchesSearch(needle) }
        let recorded = Set(history.map(\.id))
        let priorFailures = monitor.recoveringFailures.filter {
            $0.matchesSearch(needle) && $0.failureIdentity.map(recorded.contains) != true
        }
        let reported = monitor.reportedFailures
        if history.isEmpty && priorFailures.isEmpty {
            Text(needle.isEmpty ? tr("暂无处理记录", "No failure history") : emptyMessage)
                .font(.callout)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 28)
        } else {
            LazyVStack(spacing: 7) {
                ForEach(history) { entry in
                    FailureHistoryRow(entry: entry, isReported: reported.contains(entry.id)) {
                        monitor.restoreFailure(entry.id)
                    }
                }
                ForEach(priorFailures, id: \.key) { job in
                    JobDetailRow(asOf: asOf, job: job, monitor: monitor,
                                 availableJobKeys: availableJobKeys, showRelatedJob: revealJob)
                }
            }
        }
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

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            summary(section)
            ForEach(section.runningRetries, id: \.key) { job in
                summary(JobSection(job: job, children: []))
                    .padding(.leading, 12)
            }
        }
        .font(.caption)
    }

    private func summary(_ section: JobSection) -> some View {
        let job = section.job
        let alerts = section.compactAlertCount
        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Circle().fill(job.stateColor).frame(width: 6, height: 6)
                    .accessibilityHidden(true)
                Text(job.title).lineLimit(1).truncationMode(.middle)
                    .help("\(job.title) · \(job.location)")
                Spacer(minLength: 2)
                if job.isGroup, section.runningCount > 0 {
                    Text(tr("运行 ×\(section.runningCount)", "Running ×\(section.runningCount)"))
                        .foregroundStyle(Palette.teal)
                        .fixedSize()
                        .accessibilityLabel(tr("\(section.runningCount) 个作业运行中", "\(section.runningCount) jobs running"))
                }
                if alerts > 0 {
                    Label("\(alerts)", systemImage: "exclamationmark.circle.fill")
                        .foregroundStyle(.orange)
                        .help(tr("\(alerts) 个作业需关注", "\(alerts) jobs need attention"))
                        .accessibilityLabel(tr("\(alerts) 个作业需关注", "\(alerts) jobs need attention"))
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
                } else if !job.isRunningRetry && (!job.isGroup || section.runningCount == 0) {
                    Text(job.status.label)
                        .foregroundStyle(.secondary)
                        .fixedSize()
                }
            }
            if job.isRunningRetry {
                StatePill(job: job)
            }
            if job.isGroup {
                groupActivity(section)
                if let eta = job.remainingSeconds {
                    HStack(spacing: 5) {
                        Text(tr("整组剩余", "Group remaining")).foregroundStyle(.secondary)
                        Remaining(deadline: asOf.addingTimeInterval(eta))
                    }
                }
                if (job.status.isAlert || job.status == .review || job.status == .stale)
                    && (job.computedCount != nil || section.runningCount > 0) {
                    Text(job.status.label).foregroundStyle(job.stateColor)
                }
            }
            EstimateDetails(asOf: asOf, job: job)
            if let progress = job.fraction {
                ProgressStrip(value: progress, color: job.status.color)
            }
        }
        .accessibilityElement(children: .combine)
    }

    @ViewBuilder
    private func groupActivity(_ section: JobSection) -> some View {
        if let roles = section.runningBreakdown {
            Text(roles).foregroundStyle(.secondary)
        }
        if let unit = section.activeUnits.first(where: { !$0.isRunningRetry }), let label = unit.unitLabel {
            HStack(spacing: 6) {
                Text(label)
                if unit.progressBasis == "wrf", let fraction = unit.fraction {
                    Text("WRF \(fraction.formatted(.percent.precision(.fractionLength(0))))")
                    if section.job.remainingSeconds == nil, let eta = unit.remainingSeconds {
                        Remaining(deadline: asOf.addingTimeInterval(eta))
                    }
                }
            }
            .monospacedDigit()
            .foregroundStyle(.secondary)
            if section.job.remainingSeconds == nil, unit.remainingSeconds != nil {
                EstimateDetails(asOf: asOf, job: unit)
            }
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
    var measurementLimit: Int? = nil

    var body: some View {
        let jobs = monitor.compactJobs
        let needsSetup = monitor.requiresSetup
        VStack(alignment: .leading, spacing: 12) {
            header(needsSetup: needsSetup)
                .fixedSize(horizontal: false, vertical: true)
                .layoutPriority(1)
            if !needsSetup, !jobs.isEmpty {
                Divider()
                if let measurementLimit {
                    VStack(spacing: 8) {
                        jobRows(jobs.prefix(measurementLimit))
                    }
                } else {
                    ScrollView {
                        LazyVStack(spacing: 8) {
                            jobRows(jobs[...])
                        }
                    }
                    .scrollBounceBehavior(.basedOnSize)
                }
            }
            Divider()
            footer(needsSetup: needsSetup)
                .fixedSize(horizontal: false, vertical: true)
                .layoutPriority(1)
        }
        .frame(width: 320, alignment: .leading)
        .padding(12)
        .tint(Palette.teal)
        .id(monitor.interfaceLanguage)
    }

    private func header(needsSetup: Bool) -> some View {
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
                    Label("\(monitor.errorLabel) · \(monitor.errors.count)", systemImage: "exclamationmark.triangle")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .help(monitor.errors.joined(separator: "\n"))
                }
            }
        }
    }

    private func jobRows(_ jobs: ArraySlice<JobSection>) -> some View {
        ForEach(jobs) { section in
            CompactJob(asOf: monitor.updateDate ?? Date(), section: section)
        }
    }

    private func footer(needsSetup: Bool) -> some View {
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
        Array(monitor.compactJobs.prefix(3))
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
                    Label(monitor.errorLabel, systemImage: "exclamationmark.triangle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .help(monitor.errors.joined(separator: "\n"))
                        .accessibilityLabel(monitor.errorLabel)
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

enum WindowPlacement {
    static func fittedFrame(_ frame: CGRect, within visible: CGRect) -> CGRect {
        let width = min(visible.width, frame.width)
        let height = min(visible.height, frame.height)
        return CGRect(x: min(visible.maxX - width, max(visible.minX, frame.minX)),
                      y: min(visible.maxY - height, max(visible.minY, frame.minY)),
                      width: width, height: height)
    }

    static func popoverBounds(visible: CGRect, anchorBottom: CGFloat) -> CGRect {
        let top = min(visible.maxY, anchorBottom)
        let height = max(0, min(floor(visible.height * 0.8), top - visible.minY))
        return CGRect(x: visible.minX, y: top - height, width: visible.width, height: height)
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private let monitor = Monitor(isDemo: demoLaunch)
    private let popover = NSPopover()
    private var menuDisplay: NSNumber?
    private var menuPointerX: CGFloat?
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
        monitor.didChange = { [weak self] in
            self?.updateMenuIcon()
            self?.resizeOpenMenu()
        }
        NotificationCenter.default.addObserver(
            self, selector: #selector(screenParametersChanged),
            name: NSApplication.didChangeScreenParametersNotification, object: nil
        )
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
            Task {
                if await center.notificationSettings().authorizationStatus == .notDetermined {
                    _ = try? await center.requestAuthorization(options: [.alert])
                }
            }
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
        popover.animates = false
        let controller = NSHostingController(rootView: menuView())
        controller.sizingOptions = []
        popover.contentViewController = controller
        updateMenuIcon()
    }

    private func menuView(measurementLimit: Int? = nil) -> MenuView {
        MenuView(
            monitor: monitor,
            openDashboard: { [weak self] in self?.openDashboard() },
            toggleDesktop: { [weak self] in self?.toggleDesktop() },
            openSettings: { [weak self] in self?.openSettings() },
            refresh: { [weak self] in self?.refresh() },
            quit: { NSApp.terminate(nil) },
            measurementLimit: measurementLimit
        )
    }

    private func updateMenuIcon() {
        guard let button = statusItem?.button else { return }
        let alerts = monitor.attentionCount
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
            let pointer = NSEvent.mouseLocation
            let clicked = NSApp.currentEvent?.type == .leftMouseUp || NSApp.currentEvent?.type == .leftMouseDown
            let screen = (clicked ? NSScreen.screens.first { $0.frame.contains(pointer) } : nil) ?? button.window?.screen
            menuDisplay = screen.map(displayNumber)
            menuPointerX = clicked ? pointer.x : nil
            guard let bounds = menuBounds(for: button) else { return }
            sizeMenu(within: bounds)
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            settleMenuFrame()
        }
    }

    private func displayNumber(_ screen: NSScreen) -> NSNumber {
        screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber ?? 0
    }

    private func menuScreen(for button: NSStatusBarButton) -> NSScreen? {
        NSScreen.screens.first { displayNumber($0) == menuDisplay } ?? button.window?.screen ?? NSScreen.main
    }

    private func menuAnchor(for button: NSStatusBarButton, on screen: NSScreen) -> CGRect? {
        guard let window = button.window else { return nil }
        let anchor = window.convertToScreen(button.convert(button.bounds, to: nil))
        return screen.frame.intersects(anchor) && anchor.minY > screen.visibleFrame.midY ? anchor : nil
    }

    private func menuBounds(for button: NSStatusBarButton) -> CGRect? {
        let screen = menuScreen(for: button)
        guard let screen else { return nil }
        let bottom = menuAnchor(for: button, on: screen)?.minY
        return WindowPlacement.popoverBounds(visible: screen.visibleFrame, anchorBottom: bottom ?? screen.visibleFrame.maxY)
    }

    private func sizeMenu(within bounds: CGRect, chrome: CGFloat = 28) {
        let available = max(1, bounds.height - chrome)
        // A job row plus its spacing always takes more than ten points.
        let rowLimit = Int(available / 10) + 1
        let natural = NSHostingView(rootView: menuView(measurementLimit: rowLimit)).fittingSize
        let height = min(ceil(natural.height), available)
        popover.contentSize = CGSize(width: ceil(natural.width), height: height)
    }

    private func resizeOpenMenu() {
        guard popover.isShown, let button = statusItem?.button, let bounds = menuBounds(for: button) else { return }
        sizeMenu(within: bounds)
        settleMenuFrame()
    }

    private func settleMenuFrame() {
        DispatchQueue.main.async { [weak self] in
            guard let self, self.popover.isShown, let button = self.statusItem?.button,
                  let screen = self.menuScreen(for: button),
                  let bounds = self.menuBounds(for: button),
                  let window = self.popover.contentViewController?.view.window else { return }
            if window.frame.height > bounds.height {
                let chrome = max(28, window.frame.height - self.popover.contentSize.height)
                self.sizeMenu(within: bounds, chrome: chrome)
            }
            var proposed = window.frame
            if self.menuAnchor(for: button, on: screen) == nil, let pointerX = self.menuPointerX {
                proposed.origin.x = pointerX - proposed.width / 2
            }
            let fitted = WindowPlacement.fittedFrame(proposed, within: bounds)
            if window.frame.origin != fitted.origin {
                window.setFrameOrigin(fitted.origin)
            }
        }
    }

    @objc private func screenParametersChanged() {
        if let dashboard, dashboard.isVisible { fitOnScreen(dashboard) }
        if let desktopPanel, desktopPanel.isVisible { fitOnScreen(desktopPanel) }
        resizeOpenMenu()
    }

    private func fitOnScreen(_ window: NSWindow) {
        let originalFrame = window.frame
        let best = NSScreen.screens.max { first, second in
            func overlap(_ screen: NSScreen) -> CGFloat {
                let intersection = screen.frame.intersection(originalFrame)
                return intersection.isNull ? 0 : intersection.width * intersection.height
            }
            return overlap(first) < overlap(second)
        }
        let screen = best.flatMap { $0.frame.intersects(originalFrame) ? $0 : nil } ?? NSScreen.main
        guard let screen else { return }
        let fitted = WindowPlacement.fittedFrame(originalFrame, within: screen.visibleFrame)
        if window === dashboard {
            let maxContent = window.contentRect(forFrameRect: screen.visibleFrame)
            window.contentMinSize = CGSize(width: min(570, maxContent.width), height: min(390, maxContent.height))
        }
        if originalFrame != fitted { window.setFrame(fitted, display: true) }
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
            let view = NSHostingView(rootView: Dashboard(
                monitor: monitor,
                toggleDesktop: { [weak self] in self?.toggleDesktop() },
                openSettings: { [weak self] in self?.openSettings() },
                refresh: { [weak self] in self?.refresh() }
            ))
            view.sizingOptions = []
            window.contentView = view
            window.center()
            if !monitor.isOffline {
                window.setFrameAutosaveName("HPCDashboard")
                window.setFrameUsingName("HPCDashboard")
            }
            dashboard = window
        }
        fitOnScreen(window)
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    private func toggleDesktop() {
        if monitor.requiresSetup {
            openSettings()
            return
        }
        setDesktopVisible(!monitor.desktopVisible)
        resizeOpenMenu()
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
            fitOnScreen(desktopPanel)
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
        fitOnScreen(panel)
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
