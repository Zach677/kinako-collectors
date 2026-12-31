import Darwin
import Foundation
import KinakoEventAppendCore
import Testing

@Suite("EventAppender Tests")
struct EventAppenderTests {
    private func makeTempDir() throws -> URL {
        let base = FileManager.default.temporaryDirectory
            .appendingPathComponent("kinako-append-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        return base
    }

    private func sampleLine(
        id: String,
        channel: String = "bank-maple",
        time: String = "2026-04-15T14:30:00",
        amount: String = "38.50",
        altIDs: [String] = []
    ) -> String {
        var dict: [String: Any] = [
            "schema_version": 1,
            "id": id,
            "channel": channel,
            "kind": "txn",
            "time": time,
            "amount": amount,
            "currency": "CNY",
            "direction": "out",
            "status": "success",
            "merchant": "Harbor Tea",
        ]
        if !altIDs.isEmpty {
            dict["alt_ids"] = altIDs
        }
        let data = try! JSONSerialization.data(
            withJSONObject: dict,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
        return String(data: data, encoding: .utf8)!
    }

    @Test("Live NSFileCoordinator append creates file, deduplicates existing/alt_ids/batch, and appends missing newline")
    func liveCoordinatedAppendAndDedupe() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("events/mac-chatdb.jsonl")
        let appender = EventAppender()

        let batch1 = Data((sampleLine(id: "bank-maple:sms-111111111111", altIDs: ["bank-maple:alias-1"]) + "\n").utf8)
        let first = try appender.append(incomingData: batch1, to: target.path)
        #expect(first.appended == 1)
        #expect(first.skippedDuplicates == 0)
        #expect(first.totalIncoming == 1)
        #expect(first.didWrite == true)

        // Strip trailing newline to test safe concatenation when existing file lacks trailing LF.
        var existingBytes = try Data(contentsOf: target)
        #expect(existingBytes.last == 0x0A)
        existingBytes.removeLast()
        try existingBytes.write(to: target)

        let batch2Lines = [
            sampleLine(id: "bank-maple:sms-111111111111"),
            sampleLine(id: "bank-maple:alias-1"),
            sampleLine(id: "bank-maple:sms-222222222222"),
            sampleLine(id: "bank-maple:sms-222222222222"),
        ].joined(separator: "\n") + "\n"

        let second = try appender.append(incomingData: Data(batch2Lines.utf8), to: target.path)
        #expect(second.appended == 1)
        #expect(second.skippedDuplicates == 3)
        #expect(second.totalIncoming == 4)
        #expect(second.didWrite == true)

        let finalContent = try String(contentsOf: target, encoding: .utf8)
        let finalLines = finalContent.split(separator: "\n")
        #expect(finalLines.count == 2)
        #expect(finalContent.hasSuffix("\n"))
    }

    @Test("No-op duplicate batch skips disk write and preserves exact mtime")
    func duplicateBatchPreservesMtime() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("events/mac-chatdb.jsonl")
        let appender = EventAppender()
        let line = Data((sampleLine(id: "bank-maple:sms-aaaaaaaaaaaa") + "\n").utf8)

        _ = try appender.append(incomingData: line, to: target.path)
        let fixedDate = Date(timeIntervalSince1970: 1_700_000_000)
        try FileManager.default.setAttributes([.modificationDate: fixedDate], ofItemAtPath: target.path)
        let beforeMtime = try FileManager.default.attributesOfItem(atPath: target.path)[.modificationDate] as? Date

        let noop = try appender.append(incomingData: line, to: target.path)
        #expect(noop.appended == 0)
        #expect(noop.skippedDuplicates == 1)
        #expect(noop.didWrite == false)

        let afterMtime = try FileManager.default.attributesOfItem(atPath: target.path)[.modificationDate] as? Date
        #expect(beforeMtime == afterMtime)
    }

    @Test("Rejects symlink target and symlink parent directory with symlinkNotAllowed")
    func rejectsSymlinks() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let realFile = dir.appendingPathComponent("real.jsonl")
        try Data().write(to: realFile)
        let symlinkTarget = dir.appendingPathComponent("linked.jsonl")
        try FileManager.default.createSymbolicLink(at: symlinkTarget, withDestinationURL: realFile)

        let realSubdir = dir.appendingPathComponent("real-events", isDirectory: true)
        try FileManager.default.createDirectory(at: realSubdir, withIntermediateDirectories: true)
        let symlinkDir = dir.appendingPathComponent("linked-events")
        try FileManager.default.createSymbolicLink(at: symlinkDir, withDestinationURL: realSubdir)

        let appender = EventAppender()
        let payload = Data((sampleLine(id: "bank-maple:sms-1") + "\n").utf8)

        let targetError = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: symlinkTarget.path)
        }
        #expect(targetError?.code == "symlink_not_allowed")

        let parentError = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(
                incomingData: payload,
                to: symlinkDir.appendingPathComponent("collector.jsonl").path
            )
        }
        #expect(parentError?.code == "symlink_not_allowed")
    }

    @Test("Rejects non-regular target file such as a directory")
    func rejectsDirectoryTarget() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let sub = dir.appendingPathComponent("not-a-file.jsonl", isDirectory: true)
        try FileManager.default.createDirectory(at: sub, withIntermediateDirectories: true)

        let appender = EventAppender()
        let payload = Data((sampleLine(id: "bank-maple:sms-1") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: sub.path)
        }
        #expect(error?.code == "not_regular_file")
    }

    @Test("Detects Form A .icloud placeholder, starts download, and fails closed")
    func detectsFormAPlaceholder() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let eventsDir = dir.appendingPathComponent("events", isDirectory: true)
        try FileManager.default.createDirectory(at: eventsDir, withIntermediateDirectories: true)
        let placeholder = eventsDir.appendingPathComponent(".mac-chatdb.jsonl.icloud")
        try Data("placeholder".utf8).write(to: placeholder)

        let recorder = DownloadRecorder()
        let env = EventAppenderEnvironment(
            startDownloading: { url in recorder.record(url) }
        )
        let appender = EventAppender(environment: env)
        let target = eventsDir.appendingPathComponent("mac-chatdb.jsonl")
        let payload = Data((sampleLine(id: "bank-maple:sms-1") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path)
        }
        #expect(error?.code == "cloud_file_not_downloaded")
        #expect(recorder.urls.count == 1)
        #expect(FileManager.default.fileExists(atPath: target.path) == false)
    }

    @Test("Detects Form B FPFS dataless file, starts download, and fails closed")
    func detectsFormBDatalessFile() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("mac-chatdb.jsonl")
        let original = Data((sampleLine(id: "bank-maple:sms-1") + "\n").utf8)
        try original.write(to: target)

        let recorder = DownloadRecorder()
        let env = EventAppenderEnvironment(
            ubiquityStatus: { _ in .notDownloaded },
            startDownloading: { url in recorder.record(url) }
        )
        let appender = EventAppender(environment: env)
        let payload = Data((sampleLine(id: "bank-maple:sms-2") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path)
        }
        #expect(error?.code == "cloud_file_not_downloaded")
        #expect(recorder.urls.count == 1)
        #expect(try Data(contentsOf: target) == original)
    }

    @Test("Detects unresolved NSFileVersion conflict and fails closed")
    func detectsUnresolvedCloudConflict() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("mac-chatdb.jsonl")
        let original = Data((sampleLine(id: "bank-maple:sms-1") + "\n").utf8)
        try original.write(to: target)

        let env = EventAppenderEnvironment(
            unresolvedConflictCount: { _ in 2 }
        )
        let appender = EventAppender(environment: env)
        let payload = Data((sampleLine(id: "bank-maple:sms-2") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path)
        }
        #expect(error?.code == "unresolved_cloud_conflict")
        #expect(try Data(contentsOf: target) == original)
    }

    @Test("Fails closed on corrupt existing JSONL file without overwriting bytes")
    func failsClosedOnCorruptExistingFile() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("mac-chatdb.jsonl")
        let corrupt = Data("{not valid json\n".utf8)
        try corrupt.write(to: target)

        let appender = EventAppender()
        let payload = Data((sampleLine(id: "bank-maple:sms-2") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path)
        }
        #expect(error?.code == "corrupt_existing_file")
        #expect(try Data(contentsOf: target) == corrupt)
    }

    @Test("Fails closed on invalid incoming payload")
    func failsClosedOnInvalidIncoming() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("mac-chatdb.jsonl")
        let appender = EventAppender()

        let badVersion = Data("{\"schema_version\":2,\"id\":\"a\",\"channel\":\"c\",\"time\":\"2026-04-15T10:00:00\",\"amount\":\"10.00\"}\n".utf8)
        let err1 = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: badVersion, to: target.path)
        }
        #expect(err1?.code == "invalid_incoming_payload")

        let boolVersion = Data("{\"schema_version\":true,\"id\":\"a\",\"channel\":\"c\",\"time\":\"2026-04-15T10:00:00\",\"amount\":\"10.00\"}\n".utf8)
        let err2 = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: boolVersion, to: target.path)
        }
        #expect(err2?.code == "invalid_incoming_payload")
    }

    @Test("Validates Event Protocol v1 semantics on both existing and incoming lines")
    func validatesSemanticEventProtocolOnExistingAndIncoming() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let appender = EventAppender()
        let validIncoming = Data((sampleLine(id: "bank-maple:same-id") + "\n").utf8)

        // 1. Valid JSON existing line with "amount": "oops" and same id fails closed with corruptExistingFile.
        let corruptAmountTarget = dir.appendingPathComponent("corrupt-amount.jsonl")
        let corruptExisting = Data(
            "{\"schema_version\":1,\"id\":\"bank-maple:same-id\",\"channel\":\"bank-maple\",\"kind\":\"txn\",\"time\":\"2026-04-15T14:30:00\",\"amount\":\"oops\"}\n"
                .utf8
        )
        try corruptExisting.write(to: corruptAmountTarget)
        let corruptAmountErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: validIncoming, to: corruptAmountTarget.path)
        }
        #expect(corruptAmountErr?.code == "corrupt_existing_file")
        #expect(try Data(contentsOf: corruptAmountTarget) == corruptExisting)

        // 2. Semantic invalidity cases fail closed on BOTH incoming and existing lines.
        let invalidPayloads: [String] = [
            // Invalid kind
            "{\"schema_version\":1,\"id\":\"e1\",\"channel\":\"bank-maple\",\"kind\":\"bogus\",\"time\":\"2026-04-15T14:30:00\",\"amount\":\"10.00\"}\n",
            // Invalid calendar date (Feb 30)
            "{\"schema_version\":1,\"id\":\"e2\",\"channel\":\"bank-maple\",\"kind\":\"txn\",\"time\":\"2026-02-30T14:30:00\",\"amount\":\"10.00\"}\n",
            // Negative txn amount
            "{\"schema_version\":1,\"id\":\"e3\",\"channel\":\"bank-maple\",\"kind\":\"txn\",\"time\":\"2026-04-15T14:30:00\",\"amount\":\"-5.00\"}\n",
            // Boolean txn amount
            "{\"schema_version\":1,\"id\":\"e4\",\"channel\":\"bank-maple\",\"kind\":\"txn\",\"time\":\"2026-04-15T14:30:00\",\"amount\":true}\n",
            // Invalid balance_after on txn
            "{\"schema_version\":1,\"id\":\"e5\",\"channel\":\"bank-maple\",\"kind\":\"txn\",\"time\":\"2026-04-15T14:30:00\",\"amount\":\"10.00\",\"balance_after\":\"not-a-num\"}\n",
            // Invalid listed_at calendar date
            "{\"schema_version\":1,\"id\":\"e6\",\"channel\":\"bank-maple\",\"kind\":\"txn\",\"time\":\"2026-04-15T14:30:00\",\"listed_at\":\"2026-02-29T10:00:00\",\"amount\":\"10.00\"}\n",
            // Blank sentinel channel
            "{\"schema_version\":1,\"id\":\"e7\",\"channel\":\"null\",\"kind\":\"txn\",\"time\":\"2026-04-15T14:30:00\",\"amount\":\"10.00\"}\n",
            // Snapshot with missing/invalid balance_after and amount
            "{\"schema_version\":1,\"id\":\"e8\",\"channel\":\"bank-maple\",\"kind\":\"snapshot\",\"time\":\"2026-04-15T14:30:00\",\"balance_after\":\"NaN\"}\n",
        ]

        for (idx, line) in invalidPayloads.enumerated() {
            let incomingTarget = dir.appendingPathComponent("in-\(idx).jsonl")
            let inErr = #expect(throws: EventAppenderError.self) {
                _ = try appender.append(incomingData: Data(line.utf8), to: incomingTarget.path)
            }
            #expect(inErr?.code == "invalid_incoming_payload")

            let existingTarget = dir.appendingPathComponent("ex-\(idx).jsonl")
            try Data(line.utf8).write(to: existingTarget)
            let exErr = #expect(throws: EventAppenderError.self) {
                _ = try appender.append(incomingData: validIncoming, to: existingTarget.path)
            }
            #expect(exErr?.code == "corrupt_existing_file")
        }

        // Valid snapshot with negative balance_after and valid txn with listed_at succeed.
        let validSnapTarget = dir.appendingPathComponent("valid-snap.jsonl")
        let validSnap = Data(
            "{\"schema_version\":1,\"id\":\"bank-maple:snapshot:2026-04-15T14:30:00:-120.50\",\"channel\":\"bank-maple\",\"kind\":\"snapshot\",\"time\":\"2026-04-15T14:30:00\",\"balance_after\":\"-120.50\"}\n"
                .utf8
        )
        let snapResult = try appender.append(incomingData: validSnap, to: validSnapTarget.path)
        #expect(snapResult.appended == 1)
    }

    @Test("Timeout pulse retries cancel when first cancel is ignored")
    func timeoutPulseRetriesCancel() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("pulse.jsonl")
        let counter = CancelCounter()
        let pulseDriver = CoordinationDriver { _, registerCancel, _ in
            let sem = DispatchSemaphore(value: 0)
            registerCancel {
                let count = counter.increment()
                if count >= 2 {
                    sem.signal()
                }
            }
            _ = sem.wait(timeout: .now() + 5.0)
            throw NSError(domain: NSCocoaErrorDomain, code: NSUserCancelledError)
        }

        let appender = EventAppender(environment: EventAppenderEnvironment(coordinationDriver: pulseDriver))
        let payload = Data((sampleLine(id: "bank-maple:pulse-1") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path, timeoutSeconds: 0.03)
        }
        #expect(error?.code == "cloud_file_not_downloaded")
        #expect(counter.value >= 2)
    }

    @Test("Late accessor firing after timeout fails closed without writing to disk")
    func lateAccessorAfterTimeoutDoesNotWrite() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("late.jsonl")
        let lateDriver = CoordinationDriver { url, registerCancel, accessor in
            let sem = DispatchSemaphore(value: 0)
            registerCancel {
                sem.signal()
            }
            _ = sem.wait(timeout: .now() + 5.0)
            // Simulate a coordinator that invokes the accessor after timeout fired.
            try accessor(url)
        }

        let appender = EventAppender(environment: EventAppenderEnvironment(coordinationDriver: lateDriver))
        let payload = Data((sampleLine(id: "bank-maple:late-1") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path, timeoutSeconds: 0.03)
        }
        #expect(error?.code == "cloud_file_not_downloaded")
        #expect(FileManager.default.fileExists(atPath: target.path) == false)
    }

    @Test("Moved coordinated path fails closed on both empty-batch and non-empty-batch appends")
    func movedPathFailsClosedOnEmptyAndNonEmptyBatch() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("original.jsonl")
        let moved = dir.appendingPathComponent("moved.jsonl")
        try Data((sampleLine(id: "bank-maple:seed-1") + "\n").utf8).write(to: target)

        let movedDriver = CoordinationDriver { _, _, accessor in
            try accessor(moved)
        }
        let appender = EventAppender(environment: EventAppenderEnvironment(coordinationDriver: movedDriver))

        let emptyErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: Data(), to: target.path)
        }
        #expect(emptyErr?.code == "coordination_failed")

        let nonEmptyPayload = Data((sampleLine(id: "bank-maple:new-1") + "\n").utf8)
        let nonEmptyErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: nonEmptyPayload, to: target.path)
        }
        #expect(nonEmptyErr?.code == "coordination_failed")
        #expect(FileManager.default.fileExists(atPath: moved.path) == false)
    }

    @Test("Bounded coordination timeout cancels coordinator and maps to cloudFileNotDownloaded")
    func coordinationTimeoutFailsClosed() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("mac-chatdb.jsonl")
        let cancelFlag = CancelFlag()
        let blockingDriver = CoordinationDriver { _, registerCancel, _ in
            let sem = DispatchSemaphore(value: 0)
            registerCancel {
                cancelFlag.markCancelled()
                sem.signal()
            }
            _ = sem.wait(timeout: .now() + 5.0)
            throw NSError(domain: NSCocoaErrorDomain, code: NSUserCancelledError)
        }

        let env = EventAppenderEnvironment(coordinationDriver: blockingDriver)
        let appender = EventAppender(environment: env)
        let payload = Data((sampleLine(id: "bank-maple:sms-1") + "\n").utf8)

        let error = #expect(throws: EventAppenderError.self) {
            _ = try appender.append(incomingData: payload, to: target.path, timeoutSeconds: 0.05)
        }
        #expect(cancelFlag.wasCancelled == true)
        #expect(error?.code == "cloud_file_not_downloaded")
    }

    @Test("Preserves U+2028 and U+2029 inside JSONL string values")
    func preservesUnicodeLineSeparators() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("mac-chatdb.jsonl")
        let raw = "{\"amount\":\"10.00\",\"channel\":\"bank-maple\",\"currency\":\"CNY\",\"direction\":\"out\",\"id\":\"bank-maple:u2028\",\"kind\":\"txn\",\"merchant\":\"Harbor\u{2028}Tea\u{2029}Shop\",\"schema_version\":1,\"status\":\"success\",\"time\":\"2026-04-15T14:30:00\"}\n"

        let appender = EventAppender()
        let first = try appender.append(incomingData: Data(raw.utf8), to: target.path)
        #expect(first.appended == 1)

        // Second pass must parse existing line cleanly despite U+2028 / U+2029.
        let second = try appender.append(incomingData: Data(raw.utf8), to: target.path)
        #expect(second.appended == 0)
        #expect(second.skippedDuplicates == 1)
    }

    @Test("CLI argument parser handles valid options, help, and invalid arguments")
    func cliArgumentParsing() throws {
        #expect(try CLIAction.parse(["--help"]) == .help)
        #expect(try CLIAction.parse(["-h"]) == .help)

        let parsed = try CLIAction.parse([
            "--target", "/tmp/events/mac.jsonl",
            "--input", "/tmp/in.jsonl",
            "--timeout", "12.5",
        ])
        #expect(parsed == .append(CLIOptions(
            targetPath: "/tmp/events/mac.jsonl",
            inputPath: "/tmp/in.jsonl",
            timeoutSeconds: 12.5
        )))

        let parsedStatus = try CLIAction.parse([
            "--write-status",
            "--min-interval", "21600",
            "--target", "/tmp/events/_status/mac-chatdb.json",
            "--timeout", "8",
        ])
        #expect(parsedStatus == .writeStatus(CLIOptions(
            targetPath: "/tmp/events/_status/mac-chatdb.json",
            inputPath: nil,
            timeoutSeconds: 8.0,
            minIntervalSeconds: 21600.0
        )))

        let minIntervalWithoutStatus = #expect(throws: EventAppenderError.self) {
            _ = try CLIAction.parse(["--target", "/tmp/a.jsonl", "--min-interval", "60"])
        }
        #expect(minIntervalWithoutStatus?.code == "invalid_arguments")

        let missingTarget = #expect(throws: EventAppenderError.self) {
            _ = try CLIAction.parse(["--timeout", "5"])
        }
        #expect(missingTarget?.code == "invalid_arguments")

        let badTimeout = #expect(throws: EventAppenderError.self) {
            _ = try CLIAction.parse(["--target", "/tmp/a.jsonl", "--timeout", "0"])
        }
        #expect(badTimeout?.code == "invalid_arguments")

        let unknownFlag = #expect(throws: EventAppenderError.self) {
            _ = try CLIAction.parse(["--target", "/tmp/a.jsonl", "--bogus"])
        }
        #expect(unknownFlag?.code == "invalid_arguments")
    }

    @Test("writeStatus persists canonical JSON, enforces coordinator-side throttle and LWW, and resolves valid conflicts")
    func writeStatusLWWAndConflictResolution() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let target = dir.appendingPathComponent("events/_status/mac-chatdb.json")
        let appender = EventAppender()

        let firstPayload = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":2,\"last_event_at\":\"2026-04-15T10:00:00Z\",\"last_success_at\":\"2026-04-15T10:00:00Z\",\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00Z\"}\n".utf8)
        let r1 = try appender.writeStatus(incomingData: firstPayload, to: target.path, minIntervalSeconds: 21600)
        #expect(r1.didWrite == true)
        #expect(r1.status == "ok")
        #expect(r1.updatedAt == "2026-04-15T10:00:00Z")

        // Authoritative 6h throttle inside coordinator blocks an ok/0-event write 1 second later.
        let oneSecLater = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":0,\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:01Z\"}\n".utf8)
        let rThrottled = try appender.writeStatus(incomingData: oneSecLater, to: target.path, minIntervalSeconds: 21600)
        #expect(rThrottled.didWrite == false)
        #expect(rThrottled.skippedReason == "throttled_6h")
        #expect(rThrottled.updatedAt == "2026-04-15T10:00:00Z")

        // Stale incoming status must not overwrite newer disk status.
        let stalePayload = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":0,\"schema_version\":1,\"status\":\"error\",\"updated_at\":\"2026-04-15T09:00:00Z\"}\n".utf8)
        let r2 = try appender.writeStatus(incomingData: stalePayload, to: target.path)
        #expect(r2.didWrite == false)
        #expect(r2.status == "ok")
        #expect(r2.updatedAt == "2026-04-15T10:00:00Z")

        // Conflict version with newer updated_at wins over both current and incoming, and gets resolved.
        let resolvedFlag = CancelFlag()
        let conflictPayload = Data("{\"collector\":\"mac-chatdb\",\"error_code\":\"captcha\",\"events_appended\":0,\"schema_version\":1,\"status\":\"blocked\",\"updated_at\":\"2026-04-15T12:00:00Z\"}\n".utf8)
        let conflictEnv = EventAppenderEnvironment(
            unresolvedConflictCount: { _ in 1 },
            loadStatusConflicts: { _ in
                [StatusConflictSnapshot(data: conflictPayload) {
                    resolvedFlag.markCancelled()
                }]
            }
        )
        let conflictAppender = EventAppender(environment: conflictEnv)
        let midPayload = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":1,\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T11:00:00Z\"}\n".utf8)
        let r3 = try conflictAppender.writeStatus(incomingData: midPayload, to: target.path)
        #expect(r3.didWrite == true)
        #expect(r3.status == "blocked")
        #expect(r3.updatedAt == "2026-04-15T12:00:00Z")
        #expect(r3.resolvedConflicts == 1)
        #expect(resolvedFlag.wasCancelled == true)
        let persistedR3 = try JSONSerialization.jsonObject(with: Data(contentsOf: target)) as? [String: Any]
        #expect(persistedR3?["last_event_at"] as? String == "2026-04-15T10:00:00Z")
        #expect(persistedR3?["last_success_at"] as? String == "2026-04-15T10:00:00Z")

        // B7: Conflict with newer ok (no last_event_at) + throttled incoming must preserve current's last_event_at
        // and keep conflict baseline's updated_at instead of bypassing the 6h coarse throttle.
        let b7Target = dir.appendingPathComponent("events/_status/b7-col.json")
        let b7Current = Data("{\"collector\":\"b7-col\",\"error_code\":\"watermark_save_failed\",\"events_appended\":1,\"last_event_at\":\"2026-04-15T10:01:00Z\",\"schema_version\":1,\"status\":\"error\",\"updated_at\":\"2026-04-15T10:01:00Z\"}\n".utf8)
        _ = try appender.writeStatus(incomingData: b7Current, to: b7Target.path)
        let b7Conflict = Data("{\"collector\":\"b7-col\",\"events_appended\":0,\"last_success_at\":\"2026-04-15T10:02:00Z\",\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:02:00Z\"}\n".utf8)
        let b7Incoming = Data("{\"collector\":\"b7-col\",\"events_appended\":0,\"last_success_at\":\"2026-04-15T10:03:00Z\",\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:03:00Z\"}\n".utf8)
        let b7Resolved = CancelFlag()
        let b7Appender = EventAppender(environment: EventAppenderEnvironment(
            unresolvedConflictCount: { _ in 1 },
            loadStatusConflicts: { _ in [StatusConflictSnapshot(data: b7Conflict) { b7Resolved.markCancelled() }] }
        ))
        let rB7 = try b7Appender.writeStatus(incomingData: b7Incoming, to: b7Target.path, minIntervalSeconds: 21600)
        #expect(rB7.didWrite == true)
        #expect(rB7.status == "ok")
        #expect(rB7.updatedAt == "2026-04-15T10:02:00Z")
        #expect(rB7.resolvedConflicts == 1)
        #expect(b7Resolved.wasCancelled == true)
        let persistedB7 = try JSONSerialization.jsonObject(with: Data(contentsOf: b7Target)) as? [String: Any]
        #expect(persistedB7?["last_event_at"] as? String == "2026-04-15T10:01:00Z")
        #expect(persistedB7?["last_success_at"] as? String == "2026-04-15T10:02:00Z")
    }

    @Test("writeStatus fails closed on corrupt/foreign/non-UTC conflicts, floats, symlinks, and placeholders")
    func writeStatusFailClosedGuards() throws {
        let dir = try makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let validPayload = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":0,\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00Z\"}\n".utf8)
        let appender = EventAppender()

        // 1. Reject float schema_version (1.0) and float events_appended (2.0).
        let floatVersion = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":0,\"schema_version\":1.0,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00Z\"}\n".utf8)
        let floatTarget = dir.appendingPathComponent("float.json")
        let floatErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.writeStatus(incomingData: floatVersion, to: floatTarget.path)
        }
        #expect(floatErr?.code == "invalid_incoming_payload")

        let floatEvents = Data("{\"collector\":\"mac-chatdb\",\"events_appended\":2.0,\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00Z\"}\n".utf8)
        let floatEventsErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.writeStatus(incomingData: floatEvents, to: floatTarget.path)
        }
        #expect(floatEventsErr?.code == "invalid_incoming_payload")

        // 2. Reject invalid, foreign-collector, and non-UTC conflict versions without calling resolveAndRemove.
        let invalidConflicts: [(Data, String)] = [
            (Data("broken-json".utf8), "corrupt_existing_file"),
            (Data("{\"collector\":\"other-col\",\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00Z\"}".utf8), "unresolved_cloud_conflict"),
            (Data("{\"collector\":\"mac-chatdb\",\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00+08:00\"}".utf8), "corrupt_existing_file"),
        ]
        for (badConflictData, expectedCode) in invalidConflicts {
            let removedFlag = CancelFlag()
            let badEnv = EventAppenderEnvironment(
                unresolvedConflictCount: { _ in 1 },
                loadStatusConflicts: { _ in
                    [StatusConflictSnapshot(data: badConflictData) {
                        removedFlag.markCancelled()
                    }]
                }
            )
            let badTarget = dir.appendingPathComponent("conflict-\(expectedCode).json")
            let err = #expect(throws: EventAppenderError.self) {
                _ = try EventAppender(environment: badEnv).writeStatus(incomingData: validPayload, to: badTarget.path)
            }
            #expect(err?.code == expectedCode)
            #expect(removedFlag.wasCancelled == false)
            #expect(FileManager.default.fileExists(atPath: badTarget.path) == false)
        }

        // 3. Reject non-.json targets (prevents clobbering .bean files).
        let beanPath = dir.appendingPathComponent("main.bean")
        let nonJsonErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.writeStatus(incomingData: validPayload, to: beanPath.path)
        }
        #expect(nonJsonErr?.code == "invalid_arguments")

        // 4. Reject .icloud Form A placeholder.
        let statusDir = dir.appendingPathComponent("_status")
        try FileManager.default.createDirectory(at: statusDir, withIntermediateDirectories: true)
        let placeholder = statusDir.appendingPathComponent(".mac-chatdb.json.icloud")
        try Data("placeholder".utf8).write(to: placeholder)
        let placeholderTarget = statusDir.appendingPathComponent("mac-chatdb.json")
        let phErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.writeStatus(incomingData: validPayload, to: placeholderTarget.path)
        }
        #expect(phErr?.code == "cloud_file_not_downloaded")

        // 5. Reject mismatched collector on existing disk file.
        let badTarget = dir.appendingPathComponent("other.json")
        try Data("{\"collector\":\"other-collector\",\"events_appended\":0,\"schema_version\":1,\"status\":\"ok\",\"updated_at\":\"2026-04-15T10:00:00Z\"}\n".utf8).write(to: badTarget)
        let mismatchErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.writeStatus(incomingData: validPayload, to: badTarget.path)
        }
        #expect(mismatchErr?.code == "corrupt_existing_file")

        // 6. Reject symlink target.
        let symlinkTarget = dir.appendingPathComponent("link.json")
        try FileManager.default.createSymbolicLink(atPath: symlinkTarget.path, withDestinationPath: badTarget.path)
        let symErr = #expect(throws: EventAppenderError.self) {
            _ = try appender.writeStatus(incomingData: validPayload, to: symlinkTarget.path)
        }
        #expect(symErr?.code == "symlink_not_allowed")
    }
}

private final class DownloadRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var recorded: [URL] = []

    func record(_ url: URL) {
        lock.lock()
        recorded.append(url)
        lock.unlock()
    }

    var urls: [URL] {
        lock.lock()
        defer { lock.unlock() }
        return recorded
    }
}

private final class CancelFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var cancelled = false

    func markCancelled() {
        lock.lock()
        cancelled = true
        lock.unlock()
    }

    var wasCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }
}

private final class CancelCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0

    func increment() -> Int {
        lock.lock()
        defer { lock.unlock() }
        count += 1
        return count
    }

    var value: Int {
        lock.lock()
        defer { lock.unlock() }
        return count
    }
}
