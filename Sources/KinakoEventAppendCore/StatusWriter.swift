import Foundation

/// Coordinated LWW status writer for `events/_status/<collector>.json`.
extension EventAppender {
    private struct ParsedStatusRecord: Sendable {
        let collector: String
        let status: String
        let updatedAt: String
        let updatedAtEpoch: Int64
        let eventsAppended: Int
        let errorCode: String?
        let lastSuccessAt: String?
        let lastEventAt: String?
        let message: String?
        let canonicalData: Data

        func rebuildingWith(lastSuccessAt: String?, lastEventAt: String?) throws -> ParsedStatusRecord {
            var dict: [String: Any] = [
                "collector": collector,
                "events_appended": eventsAppended,
                "schema_version": 1,
                "status": status,
                "updated_at": updatedAt,
            ]
            if let lastSuccessAt { dict["last_success_at"] = lastSuccessAt }
            if let lastEventAt { dict["last_event_at"] = lastEventAt }
            if let errorCode { dict["error_code"] = errorCode }
            if let message { dict["message"] = message }
            let data: Data
            do {
                data = try JSONSerialization.data(
                    withJSONObject: dict,
                    options: [.sortedKeys, .withoutEscapingSlashes]
                )
            } catch {
                throw EventAppenderError.ioError("Cannot serialize merged status JSON")
            }
            return ParsedStatusRecord(
                collector: collector,
                status: status,
                updatedAt: updatedAt,
                updatedAtEpoch: updatedAtEpoch,
                eventsAppended: eventsAppended,
                errorCode: errorCode,
                lastSuccessAt: lastSuccessAt,
                lastEventAt: lastEventAt,
                message: message,
                canonicalData: data
            )
        }
    }

    public func writeStatus(
        incomingData: Data,
        to targetPath: String,
        timeoutSeconds: TimeInterval = 10.0,
        minIntervalSeconds: TimeInterval? = nil
    ) throws -> StatusWriteResult {
        guard timeoutSeconds.isFinite, timeoutSeconds > 0 else {
            throw EventAppenderError.invalidArguments("Timeout must be positive and finite")
        }
        if let minIntervalSeconds, !minIntervalSeconds.isFinite || minIntervalSeconds < 0 {
            throw EventAppenderError.invalidArguments("minIntervalSeconds must be non-negative and finite")
        }

        let normalizedPath = try Self.normalizeTargetPath(targetPath)
        guard normalizedPath.hasSuffix(".json") else {
            throw EventAppenderError.invalidArguments("Status target path must end with '.json'")
        }
        let incoming = try Self.parseStatusRecord(incomingData, isIncoming: true)

        _ = try inspectPath(normalizedPath, allowUnresolvedConflicts: true)
        try ensureParentDirectoriesSafe(for: normalizedPath)

        let targetURL = URL(fileURLWithPath: normalizedPath)
        let resultBox = StatusResultBox()

        try coordinateWithTimeout(
            url: targetURL,
            expectedNormalizedPath: normalizedPath,
            timeoutSeconds: timeoutSeconds
        ) { givenURL, givenPath in
            let existsInside = try inspectPath(givenPath, allowUnresolvedConflicts: true)

            var currentRecord: ParsedStatusRecord?
            var currentRawData: Data?
            if existsInside {
                let existingData = try Self.readRegularFileNoFollow(path: givenPath)
                let parsed = try Self.parseStatusRecord(existingData, isIncoming: false)
                guard parsed.collector == incoming.collector else {
                    throw EventAppenderError.corruptExistingFile(
                        "Existing status file collector '\(parsed.collector)' does not match '\(incoming.collector)'"
                    )
                }
                currentRecord = parsed
                currentRawData = existingData
            }

            let conflicts: [StatusConflictSnapshot]
            do {
                conflicts = try environment.loadStatusConflicts(givenURL)
            } catch {
                throw EventAppenderError.ioError("Failed to read status conflicts: \(error.localizedDescription)")
            }

            // Fail closed BEFORE any write or conflict removal if any conflict version is invalid or foreign.
            var parsedConflicts: [ParsedStatusRecord] = []
            for conflict in conflicts {
                let parsedConflict = try Self.parseStatusRecord(conflict.data, isIncoming: false)
                guard parsedConflict.collector == incoming.collector else {
                    throw EventAppenderError.unresolvedCloudConflict(
                        "Conflict status collector '\(parsedConflict.collector)' does not match '\(incoming.collector)'"
                    )
                }
                parsedConflicts.append(parsedConflict)
            }

            // Determine authoritative existing baseline across current + valid conflicts,
            // merging monotonic history timestamps across ALL valid existing versions.
            var existingBaseline: ParsedStatusRecord? = currentRecord
            var existingLastSuccess: String? = currentRecord?.lastSuccessAt
            var existingLastEvent: String? = currentRecord?.lastEventAt
            for candidate in parsedConflicts {
                existingLastSuccess = Self.maxTimestamp(existingLastSuccess, candidate.lastSuccessAt)
                existingLastEvent = Self.maxTimestamp(existingLastEvent, candidate.lastEventAt)
                if let existing = existingBaseline {
                    if Self.isRecordNewer(candidate, than: existing) {
                        existingBaseline = candidate
                    }
                } else {
                    existingBaseline = candidate
                }
            }
            let mergedExistingBaseline: ParsedStatusRecord? = try existingBaseline?.rebuildingWith(
                lastSuccessAt: existingLastSuccess,
                lastEventAt: existingLastEvent
            )

            // Preserve monotonic last_success_at / last_event_at across ALL versions (current, conflicts, incoming).
            let mergedLastSuccess = Self.maxTimestamp(incoming.lastSuccessAt, existingLastSuccess)
            let mergedLastEvent = Self.maxTimestamp(incoming.lastEventAt, existingLastEvent)
            let effectiveIncoming = try incoming.rebuildingWith(
                lastSuccessAt: mergedLastSuccess,
                lastEventAt: mergedLastEvent
            )

            // Apply authoritative coarse throttle inside the coordination lock.
            // When throttled, incoming does not advance updated_at; any valid conflicts still resolve safely.
            let incomingThrottled: Bool
            if let minIntervalSeconds, let existing = mergedExistingBaseline {
                incomingThrottled = !Self.shouldWriteComparedTo(
                    existing: existing,
                    incoming: effectiveIncoming,
                    minIntervalSeconds: minIntervalSeconds
                )
            } else {
                incomingThrottled = false
            }

            let winner: ParsedStatusRecord
            let lwwKeptExisting: Bool
            if incomingThrottled, let existing = mergedExistingBaseline {
                winner = existing
                lwwKeptExisting = false
            } else if let existing = mergedExistingBaseline, Self.isRecordNewer(existing, than: effectiveIncoming) {
                winner = existing
                lwwKeptExisting = true
            } else {
                winner = effectiveIncoming
                lwwKeptExisting = false
            }

            var outputBytes = winner.canonicalData
            outputBytes.append(0x0A)

            let shouldWriteFile: Bool
            if let currentRawData, currentRawData == outputBytes {
                shouldWriteFile = false
            } else {
                shouldWriteFile = true
            }

            if shouldWriteFile {
                do {
                    try outputBytes.write(to: givenURL, options: .atomic)
                } catch {
                    throw EventAppenderError.ioError(
                        "Failed to write status file: \(error.localizedDescription)"
                    )
                }
            }

            var resolvedCount = 0
            for conflict in conflicts {
                do {
                    try conflict.resolveAndRemove()
                    resolvedCount += 1
                } catch {
                    throw EventAppenderError.ioError(
                        "Failed to remove resolved status conflict: \(error.localizedDescription)"
                    )
                }
            }

            let skippedReason: String?
            if shouldWriteFile {
                skippedReason = nil
            } else if incomingThrottled {
                skippedReason = "throttled_6h"
            } else if lwwKeptExisting {
                skippedReason = "lww_kept_existing"
            } else {
                skippedReason = "unchanged"
            }
            resultBox.store(StatusWriteResult(
                didWrite: shouldWriteFile,
                target: givenPath,
                collector: winner.collector,
                status: winner.status,
                updatedAt: winner.updatedAt,
                resolvedConflicts: resolvedCount,
                skippedReason: skippedReason
            ))
        }

        guard let result = resultBox.load() else {
            throw EventAppenderError.coordinationFailed("Coordinated status write did not execute")
        }
        return result
    }

    private static func maxTimestamp(_ lhs: String?, _ rhs: String?) -> String? {
        switch (lhs, rhs) {
        case let (a?, b?): a >= b ? a : b
        case let (a?, nil): a
        case let (nil, b?): b
        case (nil, nil): nil
        }
    }

    private static func shouldWriteComparedTo(
        existing: ParsedStatusRecord,
        incoming: ParsedStatusRecord,
        minIntervalSeconds: TimeInterval
    ) -> Bool {
        if incoming.status != existing.status { return true }
        if incoming.errorCode != existing.errorCode { return true }
        if incoming.eventsAppended > 0 { return true }
        let elapsed = TimeInterval(incoming.updatedAtEpoch - existing.updatedAtEpoch)
        return elapsed >= minIntervalSeconds
    }

    /// Strict deterministic LWW ordering: newer UTC `updated_at` wins; ties break by canonical UTF-8 bytes.
    private static func isRecordNewer(_ candidate: ParsedStatusRecord, than baseline: ParsedStatusRecord) -> Bool {
        if candidate.updatedAt != baseline.updatedAt {
            return candidate.updatedAt > baseline.updatedAt
        }
        return candidate.canonicalData.lexicographicallyPrecedes(baseline.canonicalData) == false
            && candidate.canonicalData != baseline.canonicalData
    }

    private static func exactInt(_ value: Any) -> Int? {
        guard let num = value as? NSNumber else { return nil }
        if CFGetTypeID(num) == CFBooleanGetTypeID() { return nil }
        if CFNumberIsFloatType(num as CFNumber) { return nil }
        return num.intValue
    }

    private static func parseStatusRecord(_ data: Data, isIncoming: Bool) throws -> ParsedStatusRecord {
        func makeError(_ detail: String) -> EventAppenderError {
            isIncoming ? .invalidIncomingPayload(detail) : .corruptExistingFile(detail)
        }

        guard String(data: data, encoding: .utf8) != nil else {
            throw makeError("Status payload is not valid UTF-8")
        }
        let jsonObject: Any
        do {
            jsonObject = try JSONSerialization.jsonObject(with: data)
        } catch {
            throw makeError("Invalid JSON: \(error.localizedDescription)")
        }
        guard let dict = jsonObject as? [String: Any] else {
            throw makeError("Status payload must be a JSON object")
        }

        guard let rawVersion = dict["schema_version"], exactInt(rawVersion) == 1 else {
            throw makeError("schema_version must be exact integer 1")
        }

        guard let collector = dict["collector"] as? String, isValidCollectorIdentifier(collector) else {
            throw makeError("collector must match ^[a-z0-9][a-z0-9_-]*$")
        }

        guard let status = dict["status"] as? String,
              status == "ok" || status == "blocked" || status == "error"
        else {
            throw makeError("status must be 'ok', 'blocked', or 'error'")
        }

        guard let updatedAt = dict["updated_at"] as? String,
              let updatedAtEpoch = parseUTCTimestampEpoch(updatedAt)
        else {
            throw makeError("updated_at must be UTC YYYY-MM-DDTHH:MM:SSZ")
        }

        var lastSuccessAt: String?
        if let lastSuccess = dict["last_success_at"] {
            guard let text = lastSuccess as? String, parseUTCTimestampEpoch(text) != nil else {
                throw makeError("last_success_at must be UTC YYYY-MM-DDTHH:MM:SSZ")
            }
            lastSuccessAt = text
        }
        var lastEventAt: String?
        if let lastEvent = dict["last_event_at"] {
            guard let text = lastEvent as? String, parseUTCTimestampEpoch(text) != nil else {
                throw makeError("last_event_at must be UTC YYYY-MM-DDTHH:MM:SSZ")
            }
            lastEventAt = text
        }
        var eventsAppended = 0
        if let rawAppended = dict["events_appended"] {
            guard let intVal = exactInt(rawAppended), intVal >= 0 else {
                throw makeError("events_appended must be a non-negative integer")
            }
            eventsAppended = intVal
        }
        var errorCode: String?
        if let errCode = dict["error_code"] {
            guard let text = errCode as? String, !text.isEmpty, text.count <= 128 else {
                throw makeError("error_code must be a non-empty string (<= 128 chars)")
            }
            errorCode = text
        }
        var message: String?
        if let rawMessage = dict["message"] {
            guard let text = rawMessage as? String, text.count <= 500 else {
                throw makeError("message must be a string (<= 500 chars)")
            }
            message = text
        }

        let canonicalData: Data
        do {
            canonicalData = try JSONSerialization.data(
                withJSONObject: dict,
                options: [.sortedKeys, .withoutEscapingSlashes]
            )
        } catch {
            throw makeError("Cannot serialize canonical status JSON")
        }

        return ParsedStatusRecord(
            collector: collector,
            status: status,
            updatedAt: updatedAt,
            updatedAtEpoch: updatedAtEpoch,
            eventsAppended: eventsAppended,
            errorCode: errorCode,
            lastSuccessAt: lastSuccessAt,
            lastEventAt: lastEventAt,
            message: message,
            canonicalData: canonicalData
        )
    }

    private static func isValidCollectorIdentifier(_ value: String) -> Bool {
        let bytes = Array(value.utf8)
        guard let first = bytes.first, bytes.count <= 64 else { return false }
        let firstOK = (first >= 0x61 && first <= 0x7A) || (first >= 0x30 && first <= 0x39)
        guard firstOK else { return false }
        return bytes.allSatisfy { b in
            (b >= 0x61 && b <= 0x7A) || (b >= 0x30 && b <= 0x39) || b == 0x2D || b == 0x5F
        }
    }

    /// Parses strict UTC `YYYY-MM-DDTHH:MM:SSZ` to Unix epoch seconds using civil calendar arithmetic.
    static func parseUTCTimestampEpoch(_ value: String) -> Int64? {
        let bytes = Array(value.utf8)
        guard bytes.count == 20,
              bytes[4] == 0x2D, bytes[7] == 0x2D,
              bytes[10] == 0x54, bytes[13] == 0x3A, bytes[16] == 0x3A,
              bytes[19] == 0x5A
        else {
            return nil
        }
        func parseDigits(_ range: Range<Int>) -> Int? {
            var acc = 0
            for idx in range {
                let b = bytes[idx]
                guard b >= 0x30, b <= 0x39 else { return nil }
                acc = acc * 10 + Int(b - 0x30)
            }
            return acc
        }
        guard let year = parseDigits(0 ..< 4),
              let month = parseDigits(5 ..< 7),
              let day = parseDigits(8 ..< 10),
              let hour = parseDigits(11 ..< 13),
              let minute = parseDigits(14 ..< 16),
              let second = parseDigits(17 ..< 19),
              year >= 1, month >= 1, month <= 12,
              hour <= 23, minute <= 59, second <= 59
        else {
            return nil
        }
        let isLeap = (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
        let daysInMonth: [Int] = [0, 31, isLeap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        guard day >= 1, day <= daysInMonth[month] else { return nil }

        // Howard Hinnant's civil-from-days formula (exact Gregorian days since 1970-01-01).
        let y = Int64(month <= 2 ? year - 1 : year)
        let era = (y >= 0 ? y : y - 399) / 400
        let yoe = y - era * 400
        let m = Int64(month)
        let doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + Int64(day) - 1
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy
        let days = era * 146_097 + doe - 719_468
        return days * 86_400 + Int64(hour) * 3_600 + Int64(minute) * 60 + Int64(second)
    }
}

private final class StatusResultBox: @unchecked Sendable {
    private let lock = NSLock()
    private var value: StatusWriteResult?

    func store(_ result: StatusWriteResult) {
        lock.lock()
        value = result
        lock.unlock()
    }

    func load() -> StatusWriteResult? {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}
