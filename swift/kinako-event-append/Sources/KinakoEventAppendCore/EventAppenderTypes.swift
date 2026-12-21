import Foundation

/// Structured fail-closed errors reported by `EventAppender` and the `kinako-event-append` CLI.
public enum EventAppenderError: Error, Equatable, Sendable {
    case invalidArguments(String)
    case symlinkNotAllowed(String)
    case notRegularFile(String)
    case cloudFileNotDownloaded(String)
    case unresolvedCloudConflict(String)
    case corruptExistingFile(String)
    case invalidIncomingPayload(String)
    case coordinationFailed(String)
    case ioError(String)

    public var code: String {
        switch self {
        case .invalidArguments: "invalid_arguments"
        case .symlinkNotAllowed: "symlink_not_allowed"
        case .notRegularFile: "not_regular_file"
        case .cloudFileNotDownloaded: "cloud_file_not_downloaded"
        case .unresolvedCloudConflict: "unresolved_cloud_conflict"
        case .corruptExistingFile: "corrupt_existing_file"
        case .invalidIncomingPayload: "invalid_incoming_payload"
        case .coordinationFailed: "coordination_failed"
        case .ioError: "io_error"
        }
    }

    public var message: String {
        switch self {
        case let .invalidArguments(msg),
             let .symlinkNotAllowed(msg),
             let .notRegularFile(msg),
             let .cloudFileNotDownloaded(msg),
             let .unresolvedCloudConflict(msg),
             let .corruptExistingFile(msg),
             let .invalidIncomingPayload(msg),
             let .coordinationFailed(msg),
             let .ioError(msg):
            msg
        }
    }

    public var exitCode: Int32 {
        switch self {
        case .invalidArguments: 2
        case .symlinkNotAllowed: 3
        case .notRegularFile: 4
        case .cloudFileNotDownloaded: 5
        case .unresolvedCloudConflict: 6
        case .corruptExistingFile: 7
        case .invalidIncomingPayload: 8
        case .coordinationFailed: 9
        case .ioError: 10
        }
    }

    public func jsonString() -> String {
        let payload: [String: String] = [
            "error": code,
            "message": message,
        ]
        if let data = try? JSONSerialization.data(
            withJSONObject: payload,
            options: [.sortedKeys, .withoutEscapingSlashes]
        ),
            let text = String(data: data, encoding: .utf8)
        {
            return text
        }
        return "{\"error\":\"\(code)\",\"message\":\"Unable to encode error message\"}"
    }
}

/// Parsed CLI options for `kinako-event-append`.
public struct CLIOptions: Equatable, Sendable {
    public let targetPath: String
    public let inputPath: String?
    public let timeoutSeconds: TimeInterval
    public let minIntervalSeconds: TimeInterval?

    public init(
        targetPath: String,
        inputPath: String? = nil,
        timeoutSeconds: TimeInterval = 10.0,
        minIntervalSeconds: TimeInterval? = nil
    ) {
        self.targetPath = targetPath
        self.inputPath = inputPath
        self.timeoutSeconds = timeoutSeconds
        self.minIntervalSeconds = minIntervalSeconds
    }
}

/// Action selected from CLI argument parsing.
public enum CLIAction: Equatable, Sendable {
    case help
    case append(CLIOptions)
    case writeStatus(CLIOptions)

    public static func parse(_ arguments: [String]) throws(EventAppenderError) -> CLIAction {
        var targetPath: String?
        var inputPath: String?
        var timeoutSeconds: TimeInterval = 10.0
        var minIntervalSeconds: TimeInterval?
        var isStatusMode = false

        var index = 0
        while index < arguments.count {
            let arg = arguments[index]
            switch arg {
            case "-h", "--help":
                return .help
            case "--write-status":
                isStatusMode = true
            case "--target":
                index += 1
                guard index < arguments.count else {
                    throw .invalidArguments("Missing value for --target")
                }
                targetPath = arguments[index]
            case "--input":
                index += 1
                guard index < arguments.count else {
                    throw .invalidArguments("Missing value for --input")
                }
                inputPath = arguments[index]
            case "--timeout":
                index += 1
                guard index < arguments.count else {
                    throw .invalidArguments("Missing value for --timeout")
                }
                guard let parsed = TimeInterval(arguments[index]), parsed.isFinite, parsed > 0 else {
                    throw .invalidArguments("Invalid --timeout value: \(arguments[index])")
                }
                timeoutSeconds = parsed
            case "--min-interval":
                index += 1
                guard index < arguments.count else {
                    throw .invalidArguments("Missing value for --min-interval")
                }
                guard let parsed = TimeInterval(arguments[index]), parsed.isFinite, parsed >= 0 else {
                    throw .invalidArguments("Invalid --min-interval value: \(arguments[index])")
                }
                minIntervalSeconds = parsed
            default:
                throw .invalidArguments("Unknown argument: \(arg)")
            }
            index += 1
        }

        guard let targetPath, !targetPath.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw .invalidArguments("Missing required --target <path>")
        }
        if !isStatusMode, minIntervalSeconds != nil {
            throw .invalidArguments("--min-interval is only valid with --write-status")
        }
        let options = CLIOptions(
            targetPath: targetPath,
            inputPath: inputPath,
            timeoutSeconds: timeoutSeconds,
            minIntervalSeconds: minIntervalSeconds
        )
        return isStatusMode ? .writeStatus(options) : .append(options)
    }

    public static let usageText = """
    Usage: kinako-event-append [--write-status [--min-interval <seconds>]] --target <path> [--input <path>] [--timeout <seconds>]
    """
}

/// Structured result emitted on stdout after a coordinated status write completes.
public struct StatusWriteResult: Equatable, Sendable {
    public let didWrite: Bool
    public let target: String
    public let collector: String
    public let status: String
    public let updatedAt: String
    public let resolvedConflicts: Int
    public let skippedReason: String?

    public init(
        didWrite: Bool,
        target: String,
        collector: String,
        status: String,
        updatedAt: String,
        resolvedConflicts: Int,
        skippedReason: String? = nil
    ) {
        self.didWrite = didWrite
        self.target = target
        self.collector = collector
        self.status = status
        self.updatedAt = updatedAt
        self.resolvedConflicts = resolvedConflicts
        self.skippedReason = skippedReason
    }

    public func jsonString() throws -> String {
        var payload: [String: Any] = [
            "collector": collector,
            "did_write": didWrite,
            "resolved_conflicts": resolvedConflicts,
            "status": status,
            "target": target,
            "updated_at": updatedAt,
        ]
        if let skippedReason {
            payload["skipped_reason"] = skippedReason
        }
        let data = try JSONSerialization.data(
            withJSONObject: payload,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
        guard let text = String(data: data, encoding: .utf8) else {
            throw EventAppenderError.ioError("Failed to encode status JSON summary as UTF-8")
        }
        return text
    }
}

/// Snapshot of an unresolved `NSFileVersion` conflict on a collector status file.
public struct StatusConflictSnapshot: Sendable {
    public let data: Data
    public let resolveAndRemove: @Sendable () throws -> Void

    public init(data: Data, resolveAndRemove: @escaping @Sendable () throws -> Void) {
        self.data = data
        self.resolveAndRemove = resolveAndRemove
    }
}

/// Structured result emitted on stdout after a coordinated append completes.
public struct AppendResult: Equatable, Sendable {
    public let appended: Int
    public let skippedDuplicates: Int
    public let totalIncoming: Int
    public let didWrite: Bool
    public let target: String

    public init(
        appended: Int,
        skippedDuplicates: Int,
        totalIncoming: Int,
        didWrite: Bool,
        target: String
    ) {
        self.appended = appended
        self.skippedDuplicates = skippedDuplicates
        self.totalIncoming = totalIncoming
        self.didWrite = didWrite
        self.target = target
    }

    public func jsonString() throws -> String {
        let payload: [String: Any] = [
            "appended": appended,
            "did_write": didWrite,
            "skipped_duplicates": skippedDuplicates,
            "target": target,
            "total_incoming": totalIncoming,
        ]
        let data = try JSONSerialization.data(
            withJSONObject: payload,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
        guard let text = String(data: data, encoding: .utf8) else {
            throw EventAppenderError.ioError("Failed to encode JSON summary as UTF-8")
        }
        return text
    }
}

/// Download status for a ubiquitous iCloud file (Form B FPFS check).
public enum UbiquityDownloadState: Equatable, Sendable {
    case available
    case notDownloaded
}

/// Coordination driver allowing tests to exercise timeout cancellation deterministically.
public struct CoordinationDriver: Sendable {
    public let execute: @Sendable (
        _ url: URL,
        _ registerCancel: @escaping @Sendable (@escaping @Sendable () -> Void) -> Void,
        _ accessor: @escaping @Sendable (URL) throws -> Void
    ) throws -> Void

    public init(
        execute: @escaping @Sendable (
            _ url: URL,
            _ registerCancel: @escaping @Sendable (@escaping @Sendable () -> Void) -> Void,
            _ accessor: @escaping @Sendable (URL) throws -> Void
        ) throws -> Void
    ) {
        self.execute = execute
    }

    /// Production driver backed by `NSFileCoordinator` with `options: []` (never `.forReplacing`).
    public static let live = CoordinationDriver { url, registerCancel, accessor in
        let coordinator = NSFileCoordinator(filePresenter: nil)
        let box = FileCoordinatorCancelBox(coordinator)
        registerCancel {
            box.cancel()
        }

        var coordinatorError: NSError?
        var accessorError: Error?
        coordinator.coordinate(writingItemAt: url, options: [], error: &coordinatorError) { givenURL in
            do {
                try accessor(givenURL)
            } catch {
                accessorError = error
            }
        }
        if let accessorError {
            throw accessorError
        }
        if let coordinatorError {
            throw coordinatorError
        }
    }
}

/// External filesystem and cloud hooks with live Foundation defaults for unit testing.
public struct EventAppenderEnvironment: Sendable {
    public let ubiquityStatus: @Sendable (URL) throws -> UbiquityDownloadState
    public let startDownloading: @Sendable (URL) -> Void
    public let unresolvedConflictCount: @Sendable (URL) -> Int
    public let loadStatusConflicts: @Sendable (URL) throws -> [StatusConflictSnapshot]
    public let coordinationDriver: CoordinationDriver

    public init(
        ubiquityStatus: @escaping @Sendable (URL) throws -> UbiquityDownloadState = Self.liveUbiquityStatus,
        startDownloading: @escaping @Sendable (URL) -> Void = Self.liveStartDownloading,
        unresolvedConflictCount: @escaping @Sendable (URL) -> Int = Self.liveUnresolvedConflictCount,
        loadStatusConflicts: @escaping @Sendable (URL) throws -> [StatusConflictSnapshot] = Self.liveLoadStatusConflicts,
        coordinationDriver: CoordinationDriver = .live
    ) {
        self.ubiquityStatus = ubiquityStatus
        self.startDownloading = startDownloading
        self.unresolvedConflictCount = unresolvedConflictCount
        self.loadStatusConflicts = loadStatusConflicts
        self.coordinationDriver = coordinationDriver
    }

    public static let live = EventAppenderEnvironment()

    public static func liveUbiquityStatus(for url: URL) throws -> UbiquityDownloadState {
        let freshURL = URL(fileURLWithPath: url.path)
        let keys: Set<URLResourceKey> = [
            .isUbiquitousItemKey,
            .ubiquitousItemDownloadingStatusKey,
        ]
        let values = try freshURL.resourceValues(forKeys: keys)
        if values.isUbiquitousItem == true,
           values.ubiquitousItemDownloadingStatus == .notDownloaded
        {
            return .notDownloaded
        }
        return .available
    }

    public static func liveStartDownloading(url: URL) {
        try? FileManager.default.startDownloadingUbiquitousItem(at: url)
    }

    public static func liveUnresolvedConflictCount(for url: URL) -> Int {
        NSFileVersion.unresolvedConflictVersionsOfItem(at: url)?.count ?? 0
    }

    public static func liveLoadStatusConflicts(for url: URL) throws -> [StatusConflictSnapshot] {
        guard let versions = NSFileVersion.unresolvedConflictVersionsOfItem(at: url), !versions.isEmpty else {
            return []
        }
        var snapshots: [StatusConflictSnapshot] = []
        for version in versions {
            let box = FileVersionBox(version)
            let data = try Data(contentsOf: version.url)
            snapshots.append(StatusConflictSnapshot(data: data) {
                try box.resolveAndRemove()
            })
        }
        return snapshots
    }
}

private final class FileVersionBox: @unchecked Sendable {
    private let version: NSFileVersion

    init(_ version: NSFileVersion) {
        self.version = version
    }

    func resolveAndRemove() throws {
        version.isResolved = true
        try version.remove()
    }
}

private final class FileCoordinatorCancelBox: @unchecked Sendable {
    private let coordinator: NSFileCoordinator

    init(_ coordinator: NSFileCoordinator) {
        self.coordinator = coordinator
    }

    func cancel() {
        coordinator.cancel()
    }
}
