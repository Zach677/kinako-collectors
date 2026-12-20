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
