extension AppDelegate {
    func checkWindows() async {
        setupMenu()
        monitor.refresh()
        while monitor.collecting { await Task.yield() }
        guard let button = statusItem?.button else {
            fatalError("The status button does not have an attached display")
        }
        await withCheckedContinuation { continuation in
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { continuation.resume() }
        }
        button.performClick(nil)
        await withCheckedContinuation { continuation in
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.20) { continuation.resume() }
        }
        precondition(popover.isShown, "Status button did not show popover \(String(describing: button.window?.frame)) \(String(describing: button.window?.screen)) \(String(describing: NSScreen.screens.count))")
        guard let window = popover.contentViewController?.view.window,
              let screen = menuScreen(for: button), let bounds = menuBounds(for: button) else {
            fatalError("Popover has no AppKit window")
        }
        let actual = window.frame
        let visible = screen.visibleFrame
        print("status-button frame: \(actual), bounds: \(bounds), screen: \(visible), content: \(popover.contentSize)")
        precondition(actual.width > 300 && actual.height > 200, "Popover content did not size correctly")
        precondition(actual.height <= floor(visible.height * 0.8))
        precondition(actual.height > floor(visible.height * 0.8) - 10, "Dense menu did not exercise height cap")
        precondition(actual.minY >= visible.minY && actual.maxY <= bounds.maxY)
        let constrained = CGRect(x: bounds.minX, y: bounds.maxY - 190, width: bounds.width, height: 190)
        sizeMenu(within: constrained)
        popover.contentViewController?.view.layoutSubtreeIfNeeded()
        let clipped = window.frame
        print("constrained frame: \(clipped), content: \(popover.contentSize)")
        precondition(clipped.height <= constrained.height)
        guard let content = popover.contentViewController?.view else { fatalError("Missing popover content") }
        func scrollingList(_ view: NSView) -> NSScrollView? {
            if let scroll = view as? NSScrollView { return scroll }
            return view.subviews.lazy.compactMap(scrollingList).first
        }
        guard let scroll = scrollingList(content), let document = scroll.documentView else {
            fatalError("The job list must scroll when constrained")
        }
        precondition(document.frame.height > scroll.contentView.bounds.height)
        popover.performClose(nil)

        openDashboard()
        setDesktopVisible(true)
        guard let dashboard, let desktopPanel else { fatalError("Missing test floating windows") }
        let displaced = CGPoint(x: visible.maxX + 4000, y: visible.maxY + 4000)
        dashboard.setFrameOrigin(displaced)
        desktopPanel.setFrameOrigin(displaced)
        screenParametersChanged()
        precondition((dashboard.screen ?? screen).visibleFrame.contains(dashboard.frame))
        precondition((desktopPanel.screen ?? screen).visibleFrame.contains(desktopPanel.frame))
        precondition(desktopPanel.isMovableByWindowBackground)
        dashboard.close()
        desktopPanel.orderOut(nil)
        print("PASS actual button popover, content scroll, screen clamping, and panel dragging flag")
    }
}

@main struct Checks {
    @MainActor static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task {
            do {
                try await checkHistory()
                try await checkRetries()
                try await checkStatusViews()
                await AppDelegate().checkWindows()
                exit(0)
            } catch {
                print(error)
                exit(1)
            }
        }
        app.run()
    }

    @MainActor static func checkStatusViews() async throws {
        let fixture = URL(fileURLWithPath: fixturePath!)
        let original = try Data(contentsOf: fixture)
        defer { try? original.write(to: fixture) }
        var snapshot = try JSONSerialization.jsonObject(with: original) as! [String: Any]
        func row(_ id: String, _ state: String, group: Bool = false, parent: String? = nil) -> [String: Any] {
            var job: [String: Any] = ["host": "test", "id": id, "name": id, "state": state,
                                      "eta": 60, "etaReason": "inactive"]
            if group { job["role"] = "group" }
            if let parent {
                job["parentId"] = parent
                job["role"] = "worker"
            }
            return job
        }
        snapshot["jobs"] = [
            row("@active", "running", group: true), row("@ended-parent", "ended", group: true),
            row("child-failed", "failed", parent: "@ended-parent"), row("child-unknown", "unknown", parent: "@active"),
            row("orphan-stalled", "stalled", parent: "@missing"), row("standalone-failed", "failed"),
            row("@standalone-stale", "stale"), row("@standalone-unknown", "unknown"),
            row("@archive", "archived"), row("@review", "review", group: true), row("@finished", "ended", group: true),
            row("@pending", "pending", parent: "@active"), row("queued", "queued"), row("paused", "paused"),
            row("done", "completed"), row("handled", "handled"), row("resolved", "resolved"),
        ]
        try JSONSerialization.data(withJSONObject: snapshot).write(to: fixture)
        let monitor = Monitor(isDemo: false)
        monitor.refresh()
        while monitor.collecting { await Task.yield() }
        let all = Dictionary(uniqueKeysWithValues: monitor.jobs.map { ($0.id, $0) })
        let sections = Dictionary(uniqueKeysWithValues: monitor.sections.map { ($0.job.id, $0) })
        let archive = sections["@archive"]!
        precondition(archive.matchingChildren(needle: "", filter: .all) == nil)
        precondition(archive.matchingChildren(needle: "archive", filter: .all) != nil)
        precondition(archive.matchingChildren(needle: "", filter: .archived) != nil)
        precondition(archive.matchingChildren(needle: "missing", filter: .archived) == nil)
        for (id, state, zh, en) in [
            ("@archive", JobState.archived, "已归档", "Archived"),
            ("@review", .review, "待验收", "Pending review"),
            ("@finished", .ended, "已结束", "Ended"),
            ("@pending", .pending, "待启动", "Pending"),
        ] {
            let job = all[id]!
            precondition(job.status == state && job.stateLabel == tr(zh, en))
            precondition(job.remainingSeconds == nil && job.estimateUnavailable == nil)
            precondition(job.markedStale().status == state && !Filter.attention.includes(job))
            precondition(!Filter.completed.includes(job) && Filter.all.includes(job) == (state != .archived))
        }
        let compact = monitor.compactJobs
        precondition(Set(compact.prefix(2).map(\.job.id)) == ["@ended-parent", "standalone-failed"])
        precondition(compact.dropFirst(2).map(\.job.id) == ["orphan-stalled", "@active", "queued", "@review"])
        precondition(sections["@ended-parent"]?.compactAlertCount == 1)
        precondition(sections["@active"]?.compactAlertCount == 0)
        precondition(sections["@active"]?.matchingChildren(needle: "", filter: .all)?.contains { $0.status == .pending } == true)
        var incident = row("@incident:123", "failed")
        incident["name"] = "MP2 · #292605 · EXIT · 5 项指标"
        incident["purpose"] = incident["name"]
        incident["project"] = "MP2"
        incident["note"] = "EXIT · 5 项指标"
        snapshot["jobs"] = [incident, row("running", "running"), row("failed", "failed"), row("@old-summary", "failed")]
        snapshot["errors"] = ["host · 连接超时"]
        try JSONSerialization.data(withJSONObject: snapshot).write(to: fixture)
        monitor.refresh()
        while monitor.collecting { await Task.yield() }
        let displayed = monitor.jobs.first { $0.isIncident }!
        precondition(displayed.title == "MP2 · #292605 · EXIT · 5 项指标")
        precondition(displayed.note == "EXIT · 5 项指标" && monitor.attentionCount == 2)
        precondition(monitor.hasConnectionError && monitor.errorLabel == tr("连接异常", "Connection error"))
        let ordered = monitor.compactJobs.map(\.job.id)
        precondition(ordered.firstIndex(of: "failed")! < ordered.firstIndex(of: "running")!)
        precondition(ordered.firstIndex(of: "@old-summary")! < ordered.firstIndex(of: "running")!)
        precondition(ordered.firstIndex(of: "running")! < ordered.firstIndex(of: "@incident:123")!)
        let stale = displayed.markedStale()
        precondition(stale.status == .stale && !stale.requiresAttention && stale.note!.contains("5 项指标"))
        let notice = try JSONDecoder().decode(AlertNotice.self, from: Data(#"{"title":"t","body":"b","level":"warning","localBody":"local"}"#.utf8))
        precondition(notice.localBody == "local")
        let legacy = try JSONDecoder().decode(AlertNotice.self, from: Data(#"{"title":"t","body":"b","level":"warning"}"#.utf8))
        precondition(legacy.localBody == nil)
        print("PASS incident ordering, counts, stale handling, connection label, and notification decoding")
        print("PASS archive filter and search, distinct inactive states, and compact issue ordering")
    }

    @MainActor static func checkRetries() async throws {
        let fixture = URL(fileURLWithPath: fixturePath!)
        let original = try Data(contentsOf: fixture)
        defer { try? original.write(to: fixture) }
        var snapshot = try JSONSerialization.jsonObject(with: original) as! [String: Any]
        let fixtureJobs = snapshot["jobs"] as! [[String: Any]]
        let group = fixtureJobs[0], sibling = fixtureJobs[2]
        var oldest = fixtureJobs[1]
        oldest["id"] = "bg-original"
        oldest["attempt"] = "initial"
        oldest["recoveringBy"] = "bg-current"
        var previous = oldest
        previous["id"] = "bg-intermediate"
        previous["attempt"] = "retry-1"
        previous["retryOf"] = "bg-original"
        var current = previous
        current["id"] = "bg-current"
        current["attempt"] = "retry-2"
        current["state"] = "running"
        current["finished"] = nil
        current["recoveringBy"] = nil
        current["recoveringFrom"] = "bg-intermediate"
        current["retryOf"] = "bg-intermediate"
        current["progress"] = 0.42
        current["eta"] = 600
        current["etaSource"] = "live"
        let monitor = Monitor(isDemo: false)

        func refresh(_ jobs: [[String: Any]]) async throws {
            snapshot["jobs"] = jobs
            try JSONSerialization.data(withJSONObject: snapshot).write(to: fixture)
            monitor.refresh()
            while monitor.collecting { await Task.yield() }
        }

        try await refresh([group, oldest, previous, current, sibling])
        let chain = Set(["bg-original", "bg-intermediate"])
        precondition(Set(monitor.recoveringFailures.map(\.id)) == chain)
        precondition(monitor.recoveringFailures.allSatisfy { $0.state == "failed" && $0.status == .failed })
        precondition(!monitor.jobs.contains { chain.contains($0.id) })
        precondition(monitor.count { $0 == .running } == 1 && monitor.attentionCount == 1)
        let section = monitor.compactJobs.first { $0.job.id == "@campaign" }!
        precondition(section.runningCount == 1 && section.alertCount == 1)
        precondition(Set(section.children.map(\.id)) == Set(["bg-current", "11_02"]))
        let retry = section.runningRetries.first!
        precondition(retry.status == .running && Filter.active.includes(retry) && !Filter.attention.includes(retry))
        precondition(retry.fraction == 0.42 && retry.remainingSeconds == 600 && retry.etaSource == "live")
        precondition(retry.stateLabel == tr("已恢复运行", "Running again"))
        precondition(!retry.markedStale().isRunningRetry && retry.markedStale().remainingSeconds == nil)
        precondition(!monitor.canManageFailure(monitor.recoveringFailures[0]))

        let recoveryRows = [group, oldest, previous, current, sibling]
        for offset in [-1801.0, 60.0] {
            snapshot["updated"] = Date().timeIntervalSince1970 + offset
            try await refresh(recoveryRows)
            precondition(monitor.recoveringFailures.isEmpty && !monitor.jobs.contains(where: \.isRunningRetry))
            precondition(monitor.attentionCount == 3)
        }

        let nearExpiry = Date().timeIntervalSince1970 - 1799
        snapshot["updated"] = nearExpiry
        try await refresh(recoveryRows)
        precondition(monitor.jobs.contains(where: \.isRunningRetry))
        var expiryChanges = 0
        monitor.didChange = { expiryChanges += 1 }
        try await Task.sleep(for: .milliseconds(1250))
        precondition(expiryChanges == 1 && monitor.snapshot?.updated == nearExpiry && !monitor.collecting)
        precondition(monitor.recoveringFailures.isEmpty && !monitor.jobs.contains(where: \.isRunningRetry))
        precondition(monitor.attentionCount == 3)
        monitor.didChange = nil
        snapshot["updated"] = Date().timeIntervalSince1970

        for state in ["stale", "unknown", "failed", "stalled", "queued"] {
            var changed = current
            changed["state"] = state
            try await refresh([group, oldest, previous, changed, sibling])
            precondition(monitor.recoveringFailures.isEmpty && !monitor.jobs.contains(where: \.isRunningRetry))
            precondition(monitor.jobs.count { chain.contains($0.id) && $0.requiresAttention } == 2)
            if state == "failed" {
                precondition(monitor.jobs.contains { $0.id == "bg-current" && $0.status == .failed && $0.retryOf == "bg-intermediate" })
            }
        }

        for reason in ["stale_progress", "invalid_progress"] {
            var unverified = current
            unverified["etaReason"] = reason
            unverified["eta"] = nil
            try await refresh([group, oldest, previous, unverified, sibling])
            precondition(monitor.recoveringFailures.isEmpty && !monitor.jobs.contains(where: \.isRunningRetry))
            precondition(monitor.count { $0 == .running } == 1 && monitor.attentionCount == 3)
        }

        var otherHost = current
        otherHost["host"] = "other-host"
        for rows in [[group, previous, otherHost], [group, current], [group, previous, current, current]] {
            try await refresh(rows)
            precondition(monitor.recoveringFailures.isEmpty && !monitor.jobs.contains(where: \.isRunningRetry))
        }

        previous["recoveringBy"] = nil
        previous["resolvedBy"] = "bg-current"
        current["recoveringFrom"] = nil
        current["state"] = "completed"
        var verified = previous
        verified["id"] = "bg-verification-primary"
        verified["state"] = "resolved"
        try await refresh([group, previous, current, verified, sibling])
        let completedRetry = monitor.jobs.first { $0.id == "bg-current" }!
        let resolvedFailure = monitor.jobs.first { $0.id == "bg-intermediate" }!
        let verifiedFailure = monitor.jobs.first { $0.id == "bg-verification-primary" }!
        precondition(completedRetry.status == .completed && completedRetry.retryOf == resolvedFailure.id)
        precondition(resolvedFailure.status == .resolved
                     && resolvedFailure.resolutionLabel == tr("成功补跑", "Resolved by retry"))
        precondition(verifiedFailure.status == .resolved && verifiedFailure.resolutionLabel == tr("验收任务", "Verified by"))
        precondition(monitor.attentionCount == 1 && monitor.count { $0 == .completed } == 1)
        print("PASS retry chain, compact progress, expired and future snapshots, stale and failed retry, and completed resolution")
    }

    @MainActor static func checkHistory() async throws {
        let suite = "io.github.hpcmonitor.mac071checks." + UUID().uuidString
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let first = Monitor(isDemo: false, failureDefaults: defaults)
        first.refresh()
        while first.collecting { await Task.yield() }
        guard let raw = first.snapshot else { fatalError("Fixture failed") }
        let jobs = raw.jobs
        let child = jobs[1], sibling = jobs[2], verified = jobs[3]
        precondition(first.attentionCount == 2 && first.sections.first(where: { $0.job.id == "@campaign" })?.alertCount == 2)
        precondition(!first.canManageFailure(verified) && verified.status == .resolved)
        first.manageFailure(child, as: .handled)
        precondition(first.jobs.first(where: { $0.id == child.id })?.status == .handled)
        precondition(first.attentionCount == 1 && first.sections.first(where: { $0.job.id == "@campaign" })?.alertCount == 1)
        first.manageFailure(child, as: .removed)
        precondition(!first.jobs.contains { $0.id == child.id })
        precondition(first.jobs.contains { $0.id == sibling.id && $0.status == .failed })
        precondition(first.failureHistory.count == 1 && first.failureHistory[0].disposition == .removed)

        let restart = Monitor(isDemo: false, failureDefaults: defaults)
        precondition(restart.failureHistory.count == 1)
        restart.refresh()
        while restart.collecting { await Task.yield() }
        precondition(!restart.jobs.contains { $0.id == child.id })
        let payload = try Data(contentsOf: URL(fileURLWithPath: fixturePath!))
        let revised = try Monitor.alertSnapshot(payload, jobs: jobs, history: restart.failureHistory)
        var object = try JSONSerialization.jsonObject(with: revised) as! [String: Any]
        let marked = object["jobs"] as! [[String: Any]]
        precondition(marked[1]["locallyHandled"] as? Bool == true && marked[1]["state"] as? String == "failed")
        precondition(marked[2]["locallyHandled"] == nil && marked[3]["locallyHandled"] == nil)

        let expired = Monitor(isDemo: false, failureDefaults: defaults)
        object["jobs"] = marked.filter { $0["id"] as? String != child.id }
        defer { try? payload.write(to: URL(fileURLWithPath: fixturePath!)) }
        try JSONSerialization.data(withJSONObject: object).write(to: URL(fileURLWithPath: fixturePath!))
        expired.refresh()
        while expired.collecting { await Task.yield() }
        precondition(expired.failureHistory.count == 1 && expired.reportedFailures.contains(sibling.failureIdentity!))
        precondition(!expired.reportedFailures.contains(child.failureIdentity!))
        expired.restoreFailure(child.failureIdentity!)
        precondition(expired.failureHistory.isEmpty && !expired.jobs.contains { $0.id == child.id })

        restart.restoreFailure(child.failureIdentity!)
        precondition(restart.jobs.contains { $0.id == child.id && $0.status == .failed })
        precondition(restart.attentionCount == 2 && restart.failureHistory.isEmpty)

        var later = marked
        later[1].removeValue(forKey: "locallyHandled")
        later[1]["finished"] = child.finished! + 1
        object["jobs"] = later
        let laterData = try JSONSerialization.data(withJSONObject: object)
        let laterJobs = try JSONDecoder().decode(Snapshot.self, from: laterData).jobs
        precondition(laterJobs[1].failureIdentity != child.failureIdentity)
        let unaffected = try Monitor.alertSnapshot(laterData, jobs: laterJobs, history: first.failureHistory)
        precondition(unaffected == laterData)

        var duplicates = object
        duplicates["jobs"] = later + [marked[1].filter { $0.key != "locallyHandled" }]
        let duplicateData = try JSONSerialization.data(withJSONObject: duplicates)
        let duplicateJobs = try JSONDecoder().decode(Snapshot.self, from: duplicateData).jobs
        let unmarked = try Monitor.alertSnapshot(duplicateData, jobs: duplicateJobs, history: first.failureHistory)
        precondition(unmarked == duplicateData)
        try duplicateData.write(to: URL(fileURLWithPath: fixturePath!))
        first.refresh()
        while first.collecting { await Task.yield() }
        precondition(first.jobs.count { $0.id == child.id && $0.status == .failed } == 2)
        precondition(!first.canManageFailure(child))
        first.manageFailure(child, as: .handled)
        precondition(first.failureHistory[0].disposition == .removed)
        try payload.write(to: URL(fileURLWithPath: fixturePath!))

        var stale = later
        stale[1] = marked[1].filter { $0.key != "locallyHandled" }
        stale[1]["state"] = "stale"
        object["jobs"] = stale
        try JSONSerialization.data(withJSONObject: object).write(to: URL(fileURLWithPath: fixturePath!))
        first.refresh()
        while first.collecting { await Task.yield() }
        precondition(first.jobs.contains { $0.id == child.id && $0.status == .stale && $0.requiresAttention })
        precondition(child.markedStale().acceptsStoredFailureAction)
        stale[1]["_staleFailure"] = true
        object["jobs"] = stale
        try JSONSerialization.data(withJSONObject: object).write(to: URL(fileURLWithPath: fixturePath!))
        first.refresh()
        while first.collecting { await Task.yield() }
        precondition(!first.jobs.contains { $0.id == child.id })

        var running = marked
        running[1].removeValue(forKey: "locallyHandled")
        running[1]["state"] = "running"
        running[1].removeValue(forKey: "finished")
        running[2]["state"] = "running"
        running[2].removeValue(forKey: "finished")
        let earlier = child.finished! - 1
        object["jobs"] = running
        object["updated"] = earlier
        let baselineData = try JSONSerialization.data(withJSONObject: object)
        let runningJobs = try JSONDecoder().decode(Snapshot.self, from: baselineData).jobs
        precondition(!runningJobs[1].markedStale().acceptsStoredFailureAction)
        let (baseline, firstNotices) = try await JobAlerts.observe(
            snapshot: baselineData, previous: Data("{}".utf8), events: AlertEvent.defaults, zh: false
        )
        precondition(firstNotices.isEmpty)
        let (_, pending) = try await JobAlerts.observe(
            snapshot: revised, previous: baseline, events: AlertEvent.defaults, zh: false
        )
        precondition(pending.count == 1 && pending[0].body == "Failed")
        print("PASS per-attempt persistence, group count and sibling isolation, restore, raw failure and alert handoff")
    }
}
