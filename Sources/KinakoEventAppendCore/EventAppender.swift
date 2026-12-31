import Darwin
import Foundation

/// Fail-closed macOS coordinated JSONL appender for Kinako Event Protocol v1 files.
public struct EventAppender: Sendable {
    let environment: EventAppenderEnvironment

    public init(environment: EventAppenderEnvironment = .live) {
        self.environment = environment
    }

    public func append(
        incomingData: Data,
        to targetPath: String,
        timeoutSeconds: TimeInterval = 10.0
    ) throws -> AppendResult {
        guard timeoutSeconds.isFinite, timeoutSeconds > 0 else {
            throw EventAppenderError.invalidArguments("Timeout must be positive and finite")
        }

        let normalizedPath = try Self.normalizeTargetPath(targetPath)
        let incomingRecords = try Self.parseEventLines(incomingData, isIncoming: true)

        // Preflight check before coordination (lstat symlinks, Form A/B iCloud placeholders, conflicts).
        let preflightExists = try inspectPath(normalizedPath)
        if incomingRecords.isEmpty {
            if preflightExists {
                let targetURL = URL(fileURLWithPath: normalizedPath)
                try coordinateWithTimeout(
                    url: targetURL,
                    expectedNormalizedPath: normalizedPath,
                    timeoutSeconds: timeoutSeconds
                ) { _, givenPath in
                    let existsInside = try inspectPath(givenPath)
                    if existsInside {
                        let existingData = try Self.readRegularFileNoFollow(path: givenPath)
                        _ = try Self.parseEventLines(existingData, isIncoming: false)
                    }
                }
            }
            return AppendResult(
                appended: 0,
                skippedDuplicates: 0,
                totalIncoming: 0,
                didWrite: false,
                target: normalizedPath
            )
        }

        // Create missing parent directories safely component-by-component with symlink checks.
        try ensureParentDirectoriesSafe(for: normalizedPath)

        let targetURL = URL(fileURLWithPath: normalizedPath)
        let resultBox = ResultBox()

        try coordinateWithTimeout(
            url: targetURL,
            expectedNormalizedPath: normalizedPath,
            timeoutSeconds: timeoutSeconds
        ) { givenURL, givenPath in
            let existsInside = try inspectPath(givenPath)

            var existingData = Data()
            var seenIDs: Set<String> = []
            if existsInside {
                existingData = try Self.readRegularFileNoFollow(path: givenPath)
                let existingRecords = try Self.parseEventLines(existingData, isIncoming: false)
                for record in existingRecords {
                    seenIDs.insert(record.id)
                    for alt in record.altIDs {
                        seenIDs.insert(alt)
                    }
                }
            }

            var newLines: [Data] = []
            var skippedDuplicates = 0
            for record in incomingRecords {
                if seenIDs.contains(record.id) || record.altIDs.contains(where: { seenIDs.contains($0) }) {
                    skippedDuplicates += 1
                    continue
                }
                seenIDs.insert(record.id)
                for alt in record.altIDs {
                    seenIDs.insert(alt)
                }
                newLines.append(record.canonicalLineData)
            }

            if newLines.isEmpty {
                resultBox.store(AppendResult(
                    appended: 0,
                    skippedDuplicates: skippedDuplicates,
                    totalIncoming: incomingRecords.count,
                    didWrite: false,
                    target: givenPath
                ))
                return
            }

            var merged = existingData
            if !merged.isEmpty, merged.last != 0x0A {
                merged.append(0x0A)
            }
            for line in newLines {
                merged.append(line)
                merged.append(0x0A)
            }

            do {
                try merged.write(to: givenURL, options: .atomic)
            } catch {
                throw EventAppenderError.ioError("Failed to write target file: \(error.localizedDescription)")
            }

            resultBox.store(AppendResult(
                appended: newLines.count,
                skippedDuplicates: skippedDuplicates,
                totalIncoming: incomingRecords.count,
                didWrite: true,
                target: givenPath
            ))
        }

        guard let result = resultBox.load() else {
            throw EventAppenderError.coordinationFailed("Coordinated write did not execute")
        }
        return result
    }

    // MARK: - Coordination & Timeout

    func coordinateWithTimeout(
        url: URL,
        expectedNormalizedPath: String,
        timeoutSeconds: TimeInterval,
        accessor: @escaping @Sendable (URL, String) throws -> Void
    ) throws {
        let timeoutState = TimeoutState()
        let queue = DispatchQueue(label: "org.zaxh.kinako.event-append.timeout")
        let timer = DispatchSource.makeTimerSource(queue: queue)
        let deadlineNanos = Int(max(1.0, timeoutSeconds * 1_000_000_000.0))
        timer.schedule(deadline: .now() + .nanoseconds(deadlineNanos))
        timer.setEventHandler {
            timeoutState.triggerTimeout()
        }
        timer.resume()
        defer {
            timer.cancel()
            timeoutState.finish()
        }

        do {
            try environment.coordinationDriver.execute(
                url,
                { cancelAction in
                    timeoutState.registerCancel(cancelAction)
                },
                { givenURL in
                    guard timeoutState.tryBeginAccessor() else {
                        throw EventAppenderError.cloudFileNotDownloaded(
                            "Timed out after \(timeoutSeconds)s waiting for file coordination: \(url.path)"
                        )
                    }
                    let givenPath = try Self.normalizeTargetPath(givenURL.path)
                    guard givenPath == expectedNormalizedPath else {
                        throw EventAppenderError.coordinationFailed(
                            "Coordinated path moved from \(expectedNormalizedPath) to \(givenPath)"
                        )
                    }
                    try accessor(givenURL, givenPath)
                }
            )
            if timeoutState.didTimeOut {
                throw EventAppenderError.cloudFileNotDownloaded(
                    "Timed out after \(timeoutSeconds)s waiting for file coordination: \(url.path)"
                )
            }
        } catch let appenderError as EventAppenderError {
            throw appenderError
        } catch {
            if timeoutState.didTimeOut {
                throw EventAppenderError.cloudFileNotDownloaded(
                    "Timed out after \(timeoutSeconds)s waiting for file coordination: \(url.path)"
                )
            }
            throw Self.mapCoordinationError(error, path: url.path)
        }
    }

    private static func mapCoordinationError(_ error: Error, path: String) -> EventAppenderError {
        let nsError = error as NSError
        if nsError.domain == NSCocoaErrorDomain {
            if nsError.code == NSUserCancelledError
                || nsError.code == NSUbiquitousFileUnavailableError
                || nsError.code == NSUbiquitousFileNotUploadedDueToQuotaError
            {
                return .cloudFileNotDownloaded(
                    "Cloud file unavailable during coordination (\(nsError.code)): \(path)"
                )
            }
        }
        return .coordinationFailed("File coordination failed for \(path): \(nsError.localizedDescription)")
    }

    // MARK: - Fail-Closed Filesystem & Cloud Inspection

    /// Inspects every parent component and the target file using `lstat` plus iCloud Form A/B and conflict checks.
    /// Returns `true` if the target currently exists as a regular downloaded file, or `false` if absent.
    func inspectPath(_ normalizedPath: String, allowUnresolvedConflicts: Bool = false) throws -> Bool {
        let components = Self.pathComponents(of: normalizedPath)
        guard !components.isEmpty else {
            throw EventAppenderError.invalidArguments("Target path cannot be root")
        }

        var current = ""
        for (index, component) in components.enumerated() {
            current += "/" + component
            let isTarget = (index == components.count - 1)

            var st = stat()
            if lstat(current, &st) == 0 {
                let fileType = st.st_mode & S_IFMT
                if fileType == S_IFLNK {
                    throw EventAppenderError.symlinkNotAllowed("Symlink is not allowed: \(current)")
                }
                if isTarget {
                    if fileType != S_IFREG {
                        throw EventAppenderError.notRegularFile("Target is not a regular file: \(current)")
                    }
                    let targetURL = URL(fileURLWithPath: current)
                    let downloadState: UbiquityDownloadState
                    do {
                        downloadState = try environment.ubiquityStatus(targetURL)
                    } catch {
                        throw EventAppenderError.ioError("Failed to inspect cloud status for \(current): \(error.localizedDescription)")
                    }
                    if downloadState == .notDownloaded {
                        environment.startDownloading(targetURL)
                        throw EventAppenderError.cloudFileNotDownloaded(
                            "iCloud dataless file is not downloaded: \(current)"
                        )
                    }
                    if !allowUnresolvedConflicts, environment.unresolvedConflictCount(targetURL) > 0 {
                        throw EventAppenderError.unresolvedCloudConflict(
                            "Unresolved iCloud conflict versions exist for \(current)"
                        )
                    }
                    return true
                } else if fileType != S_IFDIR {
                    throw EventAppenderError.notRegularFile("Parent path is not a directory: \(current)")
                }
            } else {
                let err = errno
                if err == ENOENT {
                    if isTarget {
                        try checkFormAPlaceholder(for: normalizedPath)
                        return false
                    }
                    // Missing parent directory; stop walking further components.
                    return false
                }
                if err == ELOOP {
                    throw EventAppenderError.symlinkNotAllowed("Symlink loop encountered: \(current)")
                }
                throw EventAppenderError.ioError("lstat failed for \(current): \(String(cString: strerror(err)))")
            }
        }
        return false
    }

    private func checkFormAPlaceholder(for normalizedPath: String) throws {
        let targetURL = URL(fileURLWithPath: normalizedPath)
        let parentURL = targetURL.deletingLastPathComponent()
        let placeholderName = ".\(targetURL.lastPathComponent).icloud"
        let placeholderURL = parentURL.appendingPathComponent(placeholderName)

        var st = stat()
        if lstat(placeholderURL.path, &st) == 0 {
            let fileType = st.st_mode & S_IFMT
            if fileType == S_IFLNK {
                throw EventAppenderError.symlinkNotAllowed("Placeholder symlink is not allowed: \(placeholderURL.path)")
            }
            if fileType == S_IFREG {
                environment.startDownloading(targetURL)
                throw EventAppenderError.cloudFileNotDownloaded(
                    "iCloud placeholder detected (.icloud): \(placeholderURL.path)"
                )
            }
        }
    }

    func ensureParentDirectoriesSafe(for normalizedPath: String) throws {
        let components = Self.pathComponents(of: normalizedPath)
        guard components.count >= 2 else { return }

        var current = ""
        for component in components.dropLast() {
            current += "/" + component
            var st = stat()
            if lstat(current, &st) == 0 {
                let fileType = st.st_mode & S_IFMT
                if fileType == S_IFLNK {
                    throw EventAppenderError.symlinkNotAllowed("Parent symlink is not allowed: \(current)")
                }
                if fileType != S_IFDIR {
                    throw EventAppenderError.notRegularFile("Parent path is not a directory: \(current)")
                }
                continue
            }
            if errno != ENOENT {
                throw EventAppenderError.ioError("Failed to inspect parent directory \(current): \(String(cString: strerror(errno)))")
            }
            if mkdir(current, 0o755) != 0, errno != EEXIST {
                throw EventAppenderError.ioError("Failed to create parent directory \(current): \(String(cString: strerror(errno)))")
            }
            // Re-verify newly created component is a real directory, not a symlink.
            if lstat(current, &st) != 0 {
                throw EventAppenderError.ioError("Failed to verify parent directory \(current): \(String(cString: strerror(errno)))")
            }
            let createdType = st.st_mode & S_IFMT
            if createdType == S_IFLNK {
                throw EventAppenderError.symlinkNotAllowed("Parent symlink appeared during creation: \(current)")
            }
            if createdType != S_IFDIR {
                throw EventAppenderError.notRegularFile("Parent path is not a directory: \(current)")
            }
        }
    }

    static func readRegularFileNoFollow(path: String) throws -> Data {
        let fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        if fd < 0 {
            let err = errno
            if err == ELOOP {
                throw EventAppenderError.symlinkNotAllowed("Symlink rejected on open: \(path)")
            }
            throw EventAppenderError.ioError("Failed to open \(path): \(String(cString: strerror(err)))")
        }
        defer { close(fd) }

        var st = stat()
        if fstat(fd, &st) != 0 {
            throw EventAppenderError.ioError("fstat failed on \(path): \(String(cString: strerror(errno)))")
        }
        if (st.st_mode & S_IFMT) != S_IFREG {
            throw EventAppenderError.notRegularFile("Opened target is not a regular file: \(path)")
        }

        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
        do {
            return try handle.readToEnd() ?? Data()
        } catch {
            throw EventAppenderError.ioError("Failed to read \(path): \(error.localizedDescription)")
        }
    }

    // MARK: - Path Normalization

    static func normalizeTargetPath(_ rawPath: String) throws(EventAppenderError) -> String {
        let trimmed = rawPath.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw .invalidArguments("Target path is empty")
        }
        let expanded = (trimmed as NSString).expandingTildeInPath
        let combined: String
        if expanded.hasPrefix("/") {
            combined = expanded
        } else {
            combined = FileManager.default.currentDirectoryPath + "/" + expanded
        }

        // Lexical normalization without following symlinks.
        var stack: [String] = []
        for part in combined.split(separator: "/", omittingEmptySubsequences: true) {
            if part == "." {
                continue
            }
            if part == ".." {
                if !stack.isEmpty {
                    stack.removeLast()
                }
                continue
            }
            stack.append(String(part))
        }
        guard !stack.isEmpty else {
            throw .invalidArguments("Target path cannot be root")
        }

        // Normalize only macOS root-level system aliases (/var, /tmp, /etc -> /private/*)
        // so user-space symlinks inside temporary or iCloud folders are always caught.
        if let first = stack.first, first == "var" || first == "tmp" || first == "etc" {
            stack.insert("private", at: 0)
        }
        return "/" + stack.joined(separator: "/")
    }

    private static func pathComponents(of normalizedPath: String) -> [String] {
        normalizedPath.split(separator: "/", omittingEmptySubsequences: true).map(String.init)
    }

    // MARK: - JSONL Parsing & Validation

    private struct ParsedEventLine {
        let id: String
        let altIDs: [String]
        let canonicalLineData: Data
    }

    private static func parseEventLines(_ data: Data, isIncoming: Bool) throws -> [ParsedEventLine] {
        guard String(data: data, encoding: .utf8) != nil else {
            throw isIncoming
                ? EventAppenderError.invalidIncomingPayload("Incoming payload is not valid UTF-8")
                : EventAppenderError.corruptExistingFile("Existing file is not valid UTF-8")
        }

        var results: [ParsedEventLine] = []
        let lines = splitASCIILines(data)
        for (index, lineData) in lines.enumerated() {
            let lineNumber = index + 1
            guard let rawLine = String(data: lineData, encoding: .utf8) else {
                throw lineError(isIncoming: isIncoming, line: lineNumber, detail: "invalid UTF-8")
            }
            let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty {
                continue
            }
            guard let trimmedData = trimmed.data(using: .utf8) else {
                throw lineError(isIncoming: isIncoming, line: lineNumber, detail: "invalid UTF-8")
            }

            let jsonObject: Any
            do {
                jsonObject = try JSONSerialization.jsonObject(with: trimmedData)
            } catch {
                throw lineError(isIncoming: isIncoming, line: lineNumber, detail: "invalid JSON: \(error.localizedDescription)")
            }

            guard let dict = jsonObject as? [String: Any] else {
                throw lineError(isIncoming: isIncoming, line: lineNumber, detail: "expected JSON object")
            }

            let validated: (id: String, altIDs: [String])
            switch EventProtocolValidator.validateEventDictionary(dict) {
            case let .success(info):
                validated = info
            case let .failure(failure):
                throw lineError(isIncoming: isIncoming, line: lineNumber, detail: failure.detail)
            }

            let canonical: Data
            do {
                canonical = try JSONSerialization.data(
                    withJSONObject: dict,
                    options: [.sortedKeys, .withoutEscapingSlashes]
                )
            } catch {
                throw lineError(isIncoming: isIncoming, line: lineNumber, detail: "cannot serialize JSON object")
            }
            results.append(ParsedEventLine(
                id: validated.id,
                altIDs: validated.altIDs,
                canonicalLineData: canonical
            ))
        }
        return results
    }

    private static func lineError(isIncoming: Bool, line: Int, detail: String) -> EventAppenderError {
        let message = "Line \(line): \(detail)"
        return isIncoming ? .invalidIncomingPayload(message) : .corruptExistingFile(message)
    }

    /// Splits UTF-8 JSONL data strictly on ASCII LF/CR boundaries so U+2028/U+2029 stay intact.
    static func splitASCIILines(_ data: Data) -> [Data] {
        var lines: [Data] = []
        let bytes = Array(data)
        var start = 0
        var i = 0
        while i < bytes.count {
            let byte = bytes[i]
            if byte == 0x0A || byte == 0x0D {
                lines.append(Data(bytes[start ..< i]))
                if byte == 0x0D, i + 1 < bytes.count, bytes[i + 1] == 0x0A {
                    i += 2
                } else {
                    i += 1
                }
                start = i
            } else {
                i += 1
            }
        }
        if start <= bytes.count {
            lines.append(Data(bytes[start ..< bytes.count]))
        }
        return lines
    }
}

private final class TimeoutState: @unchecked Sendable {
    private let lock = NSLock()
    private var isFinished = false
    private var timedOut = false
    private var accessorEntered = false
    private var cancelAction: (@Sendable () -> Void)?
    private var pulseTimer: DispatchSourceTimer?

    func registerCancel(_ action: @escaping @Sendable () -> Void) {
        let alreadyTimedOut: Bool
        lock.lock()
        cancelAction = action
        alreadyTimedOut = timedOut && !isFinished && !accessorEntered
        lock.unlock()
        if alreadyTimedOut {
            action()
        }
    }

    func tryBeginAccessor() -> Bool {
        lock.lock()
        if timedOut {
            lock.unlock()
            return false
        }
        accessorEntered = true
        let pulse = pulseTimer
        pulseTimer = nil
        lock.unlock()
        pulse?.cancel()
        return true
    }

    func triggerTimeout() {
        let action: (@Sendable () -> Void)?
        lock.lock()
        guard !isFinished, !accessorEntered else {
            lock.unlock()
            return
        }
        timedOut = true
        action = cancelAction
        if pulseTimer == nil {
            let pulse = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .userInitiated))
            pulse.schedule(
                deadline: .now() + .milliseconds(50),
                repeating: .milliseconds(50),
                leeway: .milliseconds(10)
            )
            pulse.setEventHandler { [weak self] in
                guard let self else { return }
                self.lock.lock()
                let current = (self.isFinished || self.accessorEntered) ? nil : self.cancelAction
                self.lock.unlock()
                current?()
            }
            pulse.resume()
            pulseTimer = pulse
        }
        lock.unlock()
        action?()
    }

    func finish() {
        lock.lock()
        isFinished = true
        let pulse = pulseTimer
        pulseTimer = nil
        cancelAction = nil
        lock.unlock()
        pulse?.cancel()
    }

    var didTimeOut: Bool {
        lock.lock()
        defer { lock.unlock() }
        return timedOut
    }
}

private final class ResultBox: @unchecked Sendable {
    private let lock = NSLock()
    private var value: AppendResult?

    func store(_ result: AppendResult) {
        lock.lock()
        value = result
        lock.unlock()
    }

    func load() -> AppendResult? {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}
