import Darwin
import Foundation
import KinakoEventAppendCore

/// Delivery summary across iCloud, local folder, or bare-repo Git modes.
public struct DeliverySummary: Equatable, Sendable {
    public let mode: DeliveryConfig.Mode
    public let didWrite: Bool
    public let appended: Int
    public let skippedDuplicates: Int
    public let totalIncoming: Int
    public let targetPath: String
    public let commitOID: String?

    public init(
        mode: DeliveryConfig.Mode,
        didWrite: Bool,
        appended: Int,
        skippedDuplicates: Int,
        totalIncoming: Int,
        targetPath: String,
        commitOID: String? = nil
    ) {
        self.mode = mode
        self.didWrite = didWrite
        self.appended = appended
        self.skippedDuplicates = skippedDuplicates
        self.totalIncoming = totalIncoming
        self.targetPath = targetPath
        self.commitOID = commitOID
    }
}

/// Execution summary for one collector run.
public struct CollectorRunResult: Equatable, Sendable {
    public let collectorName: String
    public let collectorType: String
    public let collectedCount: Int
    public let delivery: DeliverySummary
    public let elapsedSeconds: Double

    public init(
        collectorName: String,
        collectorType: String,
        collectedCount: Int,
        delivery: DeliverySummary,
        elapsedSeconds: Double
    ) {
        self.collectorName = collectorName
        self.collectorType = collectorType
        self.collectedCount = collectedCount
        self.delivery = delivery
        self.elapsedSeconds = elapsedSeconds
    }
}

/// One diagnostic check row reported by `kinako-collect doctor`.
public struct DoctorCheck: Equatable, Sendable {
    public let name: String
    public let ok: Bool
    public let detail: String

    public init(name: String, ok: Bool, detail: String) {
        self.name = name
        self.ok = ok
        self.detail = detail
    }
}

/// Top-level coordinator running collectors, delivering events in-process (`EventAppender` / `GitDelivery`),
/// committing post-delivery state (`watermark` / `KnownRowCache`), and dispatching notifications.
public struct CollectorRunner: Sendable {
    public let config: CollectorConfig
    public let eventAppender: EventAppender
    public let notifyEnabled: Bool
    public let spoolDir: URL

    public init(
        config: CollectorConfig,
        eventAppender: EventAppender = EventAppender(),
        notifyEnabled: Bool = true,
        spoolDir: URL = CollectorPaths.defaultStateDir
    ) {
        self.config = config
        self.eventAppender = eventAppender
        self.notifyEnabled = notifyEnabled
        self.spoolDir = spoolDir
    }

    public func deliver(events: [CapturedEvent], collectorName: String) throws -> DeliverySummary {
        let safeName = try EventProtocol.validateCollectorName(collectorName)
        switch config.delivery.mode {
        case .icloud, .folder:
            let dir = URL(fileURLWithPath: CollectorPaths.expandTilde(config.delivery.eventsDir))
            let target = dir.appendingPathComponent("\(safeName).jsonl").path
            let payload = try EventProtocol.encodeJSONL(events)
            let res = try eventAppender.append(
                incomingData: payload,
                to: target,
                timeoutSeconds: config.delivery.timeoutSeconds
            )
            return DeliverySummary(
                mode: config.delivery.mode,
                didWrite: res.didWrite,
                appended: res.appended,
                skippedDuplicates: res.skippedDuplicates,
                totalIncoming: res.totalIncoming,
                targetPath: res.target
            )
        case .git:
            let cacheURL: URL? = config.delivery.cacheDir.isEmpty
                ? nil
                : URL(fileURLWithPath: CollectorPaths.expandTilde(config.delivery.cacheDir))
            let res = try GitDelivery.pushCollectorEvents(
                remoteURL: config.delivery.remoteURL,
                branch: config.delivery.branch,
                collectorName: safeName,
                events: events,
                cacheDir: cacheURL
            )
            return DeliverySummary(
                mode: .git,
                didWrite: res.didPush,
                appended: res.appended,
                skippedDuplicates: res.skippedDuplicates,
                totalIncoming: res.totalIncoming,
                targetPath: res.targetPath,
                commitOID: res.commitOID
            )
        }
    }

    public func run(collectorName: String? = nil) async throws -> [CollectorRunResult] {
        let targets: [CollectorSpec]
        if let collectorName {
            guard let found = config.collectors.first(where: { $0.name == collectorName }) else {
                throw ConfigError.invalidConfig("Unknown collector: \(collectorName)")
            }
            targets = [found]
        } else {
            targets = config.collectors.filter(\.isEnabled)
        }

        var results: [CollectorRunResult] = []
        for spec in targets {
            let started = Date()
            if notifyEnabled {
                let unlockWait: Double = if case let .ictrlPhone(_, _, opts) = spec { opts.unlockWaitSeconds } else { 0 }
                _ = await CollectorNotifications.notifyStarting(
                    config.notifications,
                    collectorName: spec.name,
                    collectorType: spec.typeName,
                    unlockWaitSeconds: unlockWait
                )
            }

            var deliveredAppended = 0
            do {
                let runResult = try await runSingle(spec, started: started) { appended in
                    deliveredAppended = appended
                }
                results.append(runResult)
                writeCollectorStatus(
                    collectorName: spec.name,
                    status: "ok",
                    eventsAppended: runResult.delivery.appended,
                    errorCode: nil,
                    message: nil
                )
                if notifyEnabled {
                    _ = await CollectorNotifications.notifySucceeded(
                        config.notifications,
                        collectorName: spec.name,
                        collectorType: spec.typeName,
                        collected: runResult.collectedCount,
                        appended: runResult.delivery.appended,
                        skipped: runResult.delivery.skippedDuplicates,
                        elapsedSeconds: runResult.elapsedSeconds
                    )
                }
            } catch {
                let (statusKind, code, detail) = classifyError(error)
                writeCollectorStatus(
                    collectorName: spec.name,
                    status: statusKind,
                    eventsAppended: deliveredAppended,
                    errorCode: code,
                    message: detail
                )
                if notifyEnabled {
                    _ = await CollectorNotifications.notifyFailed(
                        config.notifications,
                        collectorName: spec.name,
                        collectorType: spec.typeName,
                        code: code,
                        message: detail
                    )
                }
                throw error
            }
        }
        return results
    }

    /// Persists collected events to a private `0600` pending spool BEFORE delivery, serialized per collector via `flock`
    /// so concurrent `watch` and `flush` processes never lose staged events. Fails closed on corrupt pending JSONL.
    public func deliverWithSpool(events: [CapturedEvent], collectorName: String) throws -> DeliverySummary {
        let safeName = try EventProtocol.validateCollectorName(collectorName)
        return try withSpoolLock(for: safeName) {
            let spoolURL = pendingSpoolURL(for: safeName)
            var merged = try loadPendingSpoolStrict(at: spoolURL)
            var seen = Set(merged.flatMap(\.allIDs))
            for ev in events {
                if ev.allIDs.contains(where: { seen.contains($0) }) { continue }
                for id in ev.allIDs { seen.insert(id) }
                merged.append(ev)
            }
            if !merged.isEmpty {
                let encoded = try EventProtocol.encodeJSONL(merged)
                try CollectorPaths.writePrivateAtomic(encoded, to: spoolURL)
            }
            let summary = try deliver(events: merged, collectorName: safeName)
            if FileManager.default.fileExists(atPath: spoolURL.path) {
                try? FileManager.default.removeItem(at: spoolURL)
            }
            return summary
        }
    }

    /// Re-delivers any locally spooled pending events under the per-collector `flock` without waking the phone.
    public func flush(collectorName: String? = nil) throws -> [CollectorRunResult] {
        let specs: [CollectorSpec]
        if let collectorName {
            guard let found = config.collectors.first(where: { $0.name == collectorName }) else {
                throw ConfigError.invalidConfig("Unknown collector: \(collectorName)")
            }
            specs = [found]
        } else {
            specs = config.collectors
        }
        var results: [CollectorRunResult] = []
        for spec in specs {
            let safeName = try EventProtocol.validateCollectorName(spec.name)
            let maybeResult: CollectorRunResult? = try withSpoolLock(for: safeName) {
                let spoolURL = pendingSpoolURL(for: safeName)
                let pending = try loadPendingSpoolStrict(at: spoolURL)
                guard !pending.isEmpty else { return nil }
                let started = Date()
                let summary = try deliver(events: pending, collectorName: safeName)
                try? FileManager.default.removeItem(at: spoolURL)
                return CollectorRunResult(
                    collectorName: safeName,
                    collectorType: spec.typeName,
                    collectedCount: pending.count,
                    delivery: summary,
                    elapsedSeconds: Date().timeIntervalSince(started)
                )
            }
            if let res = maybeResult {
                results.append(res)
            }
        }
        return results
    }

    public func pendingSpoolURL(for collectorName: String) -> URL {
        spoolDir.appendingPathComponent("\(collectorName).pending.jsonl")
    }

    private func withSpoolLock<T>(for collectorName: String, body: () throws -> T) throws -> T {
        try FileManager.default.createDirectory(at: spoolDir, withIntermediateDirectories: true)
        let lockURL = spoolDir.appendingPathComponent(".\(collectorName).spool.lock")
        let fd = open(lockURL.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw EventProtocolError.invalidPayload("Failed to open pending spool lock: errno \(errno)")
        }
        defer {
            flock(fd, LOCK_UN)
            close(fd)
        }
        guard flock(fd, LOCK_EX) == 0 else {
            throw EventProtocolError.invalidPayload("Failed to lock pending spool: errno \(errno)")
        }
        return try body()
    }

    private func loadPendingSpoolStrict(at url: URL) throws -> [CapturedEvent] {
        var st = stat()
        if lstat(url.path, &st) != 0 {
            if errno == ENOENT { return [] }
            throw EventProtocolError.invalidPayload("Cannot inspect pending spool \(url.lastPathComponent): errno \(errno)")
        }
        guard (st.st_mode & S_IFMT) == S_IFREG else {
            throw EventProtocolError.invalidPayload("Pending spool is not a regular file: \(url.lastPathComponent)")
        }
        let data = try Data(contentsOf: url)
        if data.isEmpty { return [] }
        return try EventProtocol.decodeJSONL(data)
    }

    private func runSingle(
        _ spec: CollectorSpec,
        started: Date,
        onDelivered: (Int) -> Void
    ) async throws -> CollectorRunResult {
        switch spec {
        case let .bankSMS(name, _, options):
            let collector = try BankSMSCollector(collectorName: name, options: options)
            let batch = try collector.collect()
            let summary = try deliverWithSpool(events: batch.events, collectorName: name)
            onDelivered(summary.appended)
            try batch.commitWatermark()
            return CollectorRunResult(
                collectorName: name,
                collectorType: spec.typeName,
                collectedCount: batch.events.count,
                delivery: summary,
                elapsedSeconds: Date().timeIntervalSince(started)
            )
        case let .ictrlPhone(name, _, options):
            let transport = LiveICtrlClient(
                host: options.host,
                nearbyID: options.nearbyID,
                runnerDeviceUDID: options.runnerDeviceUDID,
                runnerBundleID: options.runnerBundleID
            )
            let visionClient = VisionClientFactory.makeClient(from: config.vision)
            let debugDir: URL? = config.vision.debugDir.isEmpty
                ? CollectorPaths.defaultDebugDir
                : URL(fileURLWithPath: CollectorPaths.expandTilde(config.vision.debugDir))
            let collector = ICtrlPhoneCollector(
                collectorName: name,
                options: options,
                transport: transport,
                visionClient: visionClient,
                maxVisualTaps: config.vision.maxVisualTapsPerRun,
                debugDir: debugDir
            )
            let events = try await collector.collect()
            let summary = try deliverWithSpool(events: events, collectorName: name)
            onDelivered(summary.appended)
            try await collector.commitKnownCache()
            return CollectorRunResult(
                collectorName: name,
                collectorType: spec.typeName,
                collectedCount: events.count,
                delivery: summary,
                elapsedSeconds: Date().timeIntervalSince(started)
            )
        }
    }

    /// Runs health checks across delivery targets, Bark config, Vision config, and each configured collector.
    public func doctor() -> [DoctorCheck] {
        var checks: [DoctorCheck] = []
        switch config.delivery.mode {
        case .icloud, .folder:
            let expanded = CollectorPaths.expandTilde(config.delivery.eventsDir)
            var isDir: ObjCBool = false
            let exists = FileManager.default.fileExists(atPath: expanded, isDirectory: &isDir) && isDir.boolValue
            checks.append(DoctorCheck(name: "delivery.\(config.delivery.mode.rawValue)", ok: exists, detail: exists ? expanded : "Missing directory: \(expanded)"))
        case .git:
            let (ok, detail) = GitDelivery.checkRemoteReachable(remoteURL: config.delivery.remoteURL, branch: config.delivery.branch)
            checks.append(DoctorCheck(name: "delivery.git", ok: ok, detail: "\(GitDelivery.sanitizeRemoteURL(config.delivery.remoteURL)) (\(detail))"))
        }

        if let barkURL = CollectorNotifications.resolveBarkURL(config.notifications) {
            checks.append(DoctorCheck(name: "notifications.bark", ok: true, detail: "Configured (\(barkURL.host ?? "bark"))"))
        } else {
            checks.append(DoctorCheck(name: "notifications.bark", ok: true, detail: "Disabled (optional)"))
        }

        switch config.vision.provider {
        case .disabled:
            checks.append(DoctorCheck(name: "vision.layer3", ok: true, detail: "Disabled (L0–L2 local-only mode)"))
        case .gemini:
            let hasKey = config.vision.resolvedAPIKey() != nil
            let model = config.vision.model.isEmpty ? "gemini-3.5-flash-lite" : config.vision.model
            checks.append(DoctorCheck(name: "vision.gemini", ok: hasKey, detail: hasKey ? "Ready (model=\(model))" : "Missing GEMINI_API_KEY / vision.api_key"))
        case .openAICompatible:
            let hasClient = VisionClientFactory.makeClient(from: config.vision) != nil
            let model = config.vision.model.isEmpty ? "deepseek-flash" : config.vision.model
            checks.append(DoctorCheck(name: "vision.openai_compatible", ok: hasClient, detail: hasClient ? "Ready (model=\(model))" : "Missing base_url or API key"))
        }

        for spec in config.collectors {
            switch spec {
            case let .bankSMS(name, enabled, options):
                let dbPath = CollectorPaths.expandTilde(options.chatDBPath)
                let readable = FileManager.default.isReadableFile(atPath: dbPath)
                checks.append(DoctorCheck(
                    name: "collector.\(name)",
                    ok: !enabled || readable,
                    detail: readable ? "bank_sms readable (\(options.rules.count) rule(s))" : "Cannot read \(dbPath) (grant Full Disk Access)"
                ))
            case let .ictrlPhone(name, _, options):
                let tokenStore = ICtrlTokenStore()
                let records = tokenStore.allRecords()
                let hasDevice = !records.isEmpty || !options.host.isEmpty
                checks.append(DoctorCheck(
                    name: "collector.\(name)",
                    ok: hasDevice,
                    detail: hasDevice
                        ? "ictrl_phone apps=\(options.apps.joined(separator: ",")) nearby=\(options.nearbyID) paired=\(records.count)"
                        : "No ~/.ictrl/token.json paired devices found"
                ))
            }
        }
        return checks
    }

    private func writeCollectorStatus(
        collectorName: String,
        status: String,
        eventsAppended: Int,
        errorCode: String?,
        message: String?
    ) {
        // Transport-aware health status per Event Protocol v1:
        // - icloud / folder: <events_dir>/_status/<collector>.json (or explicit status_dir)
        // - git: NEVER commits status to Git; writes locally to status_dir (default ~/Library/Application Support/Kinako/CollectorStatus)
        let baseDir: URL
        if !config.delivery.statusDir.isEmpty {
            baseDir = URL(fileURLWithPath: CollectorPaths.expandTilde(config.delivery.statusDir))
        } else {
            switch config.delivery.mode {
            case .icloud, .folder:
                baseDir = URL(fileURLWithPath: CollectorPaths.expandTilde(config.delivery.eventsDir)).appendingPathComponent("_status")
            case .git:
                baseDir = CollectorPaths.homeDirectory.appendingPathComponent("Library/Application Support/Kinako/CollectorStatus")
            }
        }
        let target = baseDir.appendingPathComponent("\(collectorName).json").path

        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        let now = formatter.string(from: Date())
        var payload: [String: Any] = [
            "collector": collectorName,
            "events_appended": eventsAppended,
            "schema_version": 1,
            "status": status,
            "updated_at": now,
        ]
        if status == "ok" {
            payload["last_success_at"] = now
        }
        if eventsAppended > 0 {
            payload["last_event_at"] = now
        }
        if let errorCode { payload["error_code"] = errorCode }
        if let message { payload["message"] = String(message.prefix(200)) }
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys, .withoutEscapingSlashes]) else {
            return
        }
        // StatusWriter enforces first-write, state/error transition, events_appended > 0, and 6h steady-state throttle.
        _ = try? eventAppender.writeStatus(
            incomingData: data,
            to: target,
            timeoutSeconds: config.delivery.timeoutSeconds,
            minIntervalSeconds: 21600.0
        )
    }

    private func classifyError(_ error: Error) -> (status: String, code: String, message: String) {
        if let e = error as? ICtrlTransportError {
            switch e {
            case let .blocked(reason, msg): return ("blocked", reason, msg)
            case let .deviceLocked(msg): return ("blocked", "device_locked", msg)
            case let .discoveryFailed(msg): return ("error", "discovery_failed", msg)
            case let .transportFailed(msg): return ("error", "transport_failed", msg)
            case let .rpcError(_, msg): return ("error", "rpc_error", msg)
            }
        }
        if let e = error as? GitPushError {
            return ("error", e.code, e.message)
        }
        if let e = error as? BankSMSError {
            return ("error", "bank_sms_error", "\(e)")
        }
        return ("error", "collector_error", error.localizedDescription)
    }
}
