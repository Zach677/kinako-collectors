import Foundation
import KinakoEventAppendCore
import SQLite3
import Testing
@testable import KinakoCollectorsKit

@Suite("Bank SMS SQLite WAL Snapshot, Git Plumbing Delivery, and Config")
struct BankSMSAndDeliveryTests {
    private func makeAttributedBodyBlob(_ text: String) -> Data {
        let utf8 = Array(text.utf8)
        var blob = Data()
        blob.append(contentsOf: [0x04, 0x0B])
        blob.append(contentsOf: "streamtyped".utf8)
        blob.append(contentsOf: "NSString".utf8)
        blob.append(contentsOf: [0x01, 0x2B])
        if utf8.count < 0x80 {
            blob.append(UInt8(utf8.count))
        } else {
            blob.append(0x81)
            blob.append(UInt8(utf8.count & 0xFF))
            blob.append(UInt8((utf8.count >> 8) & 0xFF))
        }
        blob.append(contentsOf: utf8)
        blob.append(contentsOf: [0x86, 0x84])
        return blob
    }

    @Test("BankSMSCollector snapshots active WAL chat.db, decodes attributedBody, and converts Python named groups")
    func bankSMSWALSnapshotAndAttributedBody() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-sms-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let dbURL = dir.appendingPathComponent("chat.db")
        let wmURL = dir.appendingPathComponent("wm.json")

        var db: OpaquePointer?
        #expect(sqlite3_open(dbURL.path, &db) == SQLITE_OK)
        defer { sqlite3_close(db) }

        let schema = """
        PRAGMA journal_mode = WAL;
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
        CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);
        INSERT INTO handle (ROWID, id) VALUES (1, '95588');
        """
        #expect(sqlite3_exec(db, schema, nil, nil, nil) == SQLITE_OK)

        // Row 1: plain text SMS; Row 2: NULL text with macOS Ventura+ attributedBody blob.
        let appleNS: Int64 = Int64((Date(timeIntervalSince1970: 1_767_168_000).timeIntervalSince1970 - 978_307_200.0) * 1_000_000_000.0)
        let sms1 = "您尾号1234卡12月31日10:20消费(餐饮)25.50元，余额500.00元。【模拟银行】"
        let sms2 = "您尾号1234卡12月31日11:05收入(退款)10.00元，余额510.00元。【模拟银行】"
        let blob2 = makeAttributedBodyBlob(sms2)

        var stmt: OpaquePointer?
        #expect(sqlite3_prepare_v2(db, "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (?, ?, 1, ?, ?)", -1, &stmt, nil) == SQLITE_OK)
        defer { sqlite3_finalize(stmt) }

        sqlite3_bind_int64(stmt, 1, 10)
        sqlite3_bind_int64(stmt, 2, appleNS)
        sqlite3_bind_text(stmt, 3, sms1, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self))
        sqlite3_bind_null(stmt, 4)
        #expect(sqlite3_step(stmt) == SQLITE_DONE)

        sqlite3_reset(stmt)
        sqlite3_clear_bindings(stmt)
        sqlite3_bind_int64(stmt, 1, 11)
        sqlite3_bind_int64(stmt, 2, appleNS)
        sqlite3_bind_null(stmt, 3)
        _ = blob2.withUnsafeBytes { raw in
            sqlite3_bind_blob(stmt, 4, raw.baseAddress, Int32(blob2.count), unsafeBitCast(-1, to: sqlite3_destructor_type.self))
        }
        #expect(sqlite3_step(stmt) == SQLITE_DONE)

        // Intentionally keep WAL uncheckpointed while BankSMSCollector reads via sqlite3_backup!
        let rule = BankSMSRule(
            name: "demo_bank",
            channel: "bank-{card_tail}",
            bodyRegex: #"尾号(?P<card_tail>\d{4})卡(?P<month>\d{1,2})月(?P<day>\d{1,2})日(?P<hour>\d{1,2}):(?P<minute>\d{2})(?P<direction>消费|收入)\((?P<merchant>[^)]+)\)(?P<amount>[\d,]+\.\d{2})元，余额(?P<balance_after>[\d,]+\.\d{2})元"#,
            senderContains: ["95588"],
            paymentMethodTemplate: "模拟银行储蓄卡({card_tail})"
        )
        let collector = try BankSMSCollector(
            collectorName: "mac-sms",
            options: BankSMSOptions(chatDBPath: dbURL.path, watermarkPath: wmURL.path, rules: [rule])
        )

        let tz = TimeZone(identifier: "Asia/Shanghai") ?? .current
        let batch = try collector.collect(timeZone: tz)
        #expect(batch.events.count == 2)
        #expect(batch.events[0].channel == "bank-1234")
        #expect(batch.events[0].amount == "25.50")
        #expect(batch.events[0].direction == "out")
        #expect(batch.events[0].balanceAfter == "500.00")
        #expect(batch.events[0].tradeNo.hasPrefix("sms-"))
        #expect(batch.events[1].amount == "10.00")
        #expect(batch.events[1].direction == "in")
        #expect(batch.events[1].balanceAfter == "510.00")

        // Watermark must not advance until commitWatermark() runs.
        #expect(FileManager.default.fileExists(atPath: wmURL.path) == false)
        try batch.commitWatermark()
        let second = try collector.collect(timeZone: tz)
        #expect(second.events.isEmpty)
        #expect(second.previousRowID == 11)
    }

    @Test("GitDelivery pushes single JSONL file via bare plumbing, deduplicates, preserves sibling files, and redacts credentials")
    func gitPlumbingPushAndRedaction() throws {
        #expect(GitDelivery.sanitizeRemoteURL("https://alice:super-secret@github.com/org/repo.git?token=1#frag") == "https://github.com/org/repo.git")
        #expect(GitDelivery.sanitizeText("fatal: auth failed for https://u:pw@example.com/r.git", remoteURL: "https://u:pw@example.com/r.git") == "fatal: auth failed for https://example.com/r.git")

        let root = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-git-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let remoteBare = root.appendingPathComponent("remote.git")
        let workDir = root.appendingPathComponent("seed")
        let cacheDir = root.appendingPathComponent("cache")

        func runGit(_ args: [String], cwd: URL) throws {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/git")
            p.arguments = ["-c", "commit.gpgsign=false"] + args
            p.currentDirectoryURL = cwd
            p.environment = ProcessInfo.processInfo.environment.merging([
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@localhost",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@localhost",
            ]) { _, new in new }
            try p.run()
            p.waitUntilExit()
            #expect(p.terminationStatus == 0)
        }

        try runGit(["init", "--bare", remoteBare.path], cwd: root)
        try runGit(["clone", remoteBare.path, workDir.path], cwd: root)
        try runGit(["checkout", "-b", "main"], cwd: workDir)
        try Data("2026-01-01 open Assets:Cash\n".utf8).write(to: workDir.appendingPathComponent("main.bean"))
        try runGit(["add", "main.bean"], cwd: workDir)
        try runGit(["commit", "-m", "initial ledger"], cwd: workDir)
        try runGit(["push", "-u", "origin", "main"], cwd: workDir)

        let ev = CapturedEvent(
            channel: "wechat",
            time: "2026-12-31T12:00:00",
            amount: "18.00",
            direction: "out",
            merchant: "Tea Shop",
            tradeNo: "42000099998888777766"
        )
        // Empty event batch must return immediately without touching network or creating a bare repo.
        let emptyRes = try GitDelivery.pushCollectorEvents(
            remoteURL: "https://nonexistent.invalid/org/repo.git",
            branch: "main",
            collectorName: "mac-ictrl",
            events: [],
            cacheDir: cacheDir
        )
        #expect(emptyRes.didPush == false)
        #expect(emptyRes.attempts == 0)

        let first = try GitDelivery.pushCollectorEvents(
            remoteURL: remoteBare.path,
            branch: "main",
            collectorName: "mac-ictrl",
            events: [ev],
            cacheDir: cacheDir
        )
        #expect(first.didPush == true)
        #expect(first.appended == 1)
        #expect(first.skippedDuplicates == 0)
        #expect(first.commitOID != nil)

        // Second push of the exact same event must be a zero-commit no-op.
        let second = try GitDelivery.pushCollectorEvents(
            remoteURL: remoteBare.path,
            branch: "main",
            collectorName: "mac-ictrl",
            events: [ev],
            cacheDir: cacheDir
        )
        #expect(second.didPush == false)
        #expect(second.appended == 0)
        #expect(second.skippedDuplicates == 1)

        // Verify sibling main.bean is still intact in remote.
        try runGit(["pull", "--ff-only"], cwd: workDir)
        let mainBean = try String(contentsOf: workDir.appendingPathComponent("main.bean"), encoding: .utf8)
        #expect(mainBean.contains("Assets:Cash"))
        let jsonl = try Data(contentsOf: workDir.appendingPathComponent("events/mac-ictrl.jsonl"))
        let decoded = try EventProtocol.decodeJSONL(jsonl)
        #expect(decoded.count == 1)
        #expect(decoded[0].id == ev.id)
    }

    @Test("CollectorConfig decodes v1/v2 config with Vision and Bark settings and delivers in-process to folder")
    func configDecodeAndInProcessFolderDelivery() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-folder-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let rawJSON = """
        {
          "version": 1,
          "delivery": {
            "mode": "folder",
            "events_dir": "\(dir.path)"
          },
          "notifications": {
            "bark_url": "https://api.day.app/demo-key",
            "bark_group": "Kinako"
          },
          "vision": {
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "api_key_env": "DEMO_GEMINI_KEY",
            "max_visual_taps_per_run": 2
          },
          "collectors": [
            {
              "name": "mac-ictrl",
              "type": "ictrl_phone",
              "enabled": true,
              "options": {
                "apps": ["wechat", "alipay"],
                "nearby_id": "auto",
                "lookback_days": 2
              }
            }
          ]
        }
        """
        let cfg = try CollectorConfig.decode(data: Data(rawJSON.utf8))
        #expect(cfg.vision.provider == .gemini)
        #expect(cfg.vision.resolvedAPIKey(env: ["DEMO_GEMINI_KEY": "gm-live-123"]) == "gm-live-123")
        #expect(CollectorNotifications.resolveBarkURL(cfg.notifications)?.absoluteString == "https://api.day.app/demo-key")

        let runner = CollectorRunner(config: cfg, notifyEnabled: false)
        let ev = CapturedEvent(channel: "alipay", time: "2026-12-31T09:00:00", amount: "42.00", merchant: "Bookstore", tradeNo: "20261231000000000001")
        let delivery = try runner.deliver(events: [ev], collectorName: "mac-ictrl")
        #expect(delivery.didWrite == true)
        #expect(delivery.appended == 1)

        let repeatDelivery = try runner.deliver(events: [ev], collectorName: "mac-ictrl")
        #expect(repeatDelivery.didWrite == false)
        #expect(repeatDelivery.skippedDuplicates == 1)
    }

    @Test("CollectorRunner pending spool preserves collected events across failed delivery and flushes cleanly")
    func pendingSpoolPreservesEventsAcrossFailureAndFlushes() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-spool-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let spoolDir = dir.appendingPathComponent("spool")
        let eventsDir = dir.appendingPathComponent("events")

        // First delivery fails (unreachable git remote), leaving events safely persisted in pending spool.
        let failingCfg = CollectorConfig(
            delivery: DeliveryConfig(mode: .git, remoteURL: "file:///nonexistent/kinako-missing.git", branch: "main"),
            collectors: [.ictrlPhone(name: "mac-ictrl", enabled: true, options: ICtrlPhoneOptions())]
        )
        let failingRunner = CollectorRunner(config: failingCfg, notifyEnabled: false, spoolDir: spoolDir)
        let ev = CapturedEvent(channel: "alipay", time: "2026-12-31T17:00:00", amount: "88.00", merchant: "Harbor Tea", tradeNo: "20261231000000000088")
        #expect(throws: GitPushError.self) {
            try failingRunner.deliverWithSpool(events: [ev], collectorName: "mac-ictrl")
        }
        let spoolFile = failingRunner.pendingSpoolURL(for: "mac-ictrl")
        #expect(FileManager.default.fileExists(atPath: spoolFile.path) == true)

        // Once delivery recovers, flush() delivers the spooled event and removes the pending file.
        try FileManager.default.createDirectory(at: eventsDir, withIntermediateDirectories: true)
        let okCfg = CollectorConfig(
            delivery: DeliveryConfig(mode: .folder, eventsDir: eventsDir.path),
            collectors: [.ictrlPhone(name: "mac-ictrl", enabled: true, options: ICtrlPhoneOptions())]
        )
        let okRunner = CollectorRunner(config: okCfg, notifyEnabled: false, spoolDir: spoolDir)
        let flushed = try okRunner.flush(collectorName: "mac-ictrl")
        #expect(flushed.count == 1)
        #expect(flushed[0].delivery.appended == 1)
        #expect(FileManager.default.fileExists(atPath: spoolFile.path) == false)

        // B7: Corrupt pending.jsonl MUST throw and preserve raw bytes (never silently delete!).
        let validBytes = try EventProtocol.encodeJSONL([ev])
        try CollectorPaths.writePrivateAtomic(validBytes + Data("{corrupt".utf8), to: spoolFile)
        #expect(throws: EventProtocolError.self) {
            try okRunner.flush(collectorName: "mac-ictrl")
        }
        #expect(throws: EventProtocolError.self) {
            try okRunner.deliverWithSpool(events: [], collectorName: "mac-ictrl")
        }
        #expect(FileManager.default.fileExists(atPath: spoolFile.path) == true)

        // B8: Serialized per-collector flock prevents concurrent flush + deliverWithSpool from losing newly staged events.
        try? FileManager.default.removeItem(at: spoolFile)
        let ev1 = CapturedEvent(channel: "alipay", time: "2026-12-31T17:01:00", amount: "11.00", merchant: "Shop A", tradeNo: "20261231000000000011")
        let ev2 = CapturedEvent(channel: "alipay", time: "2026-12-31T17:02:00", amount: "22.00", merchant: "Shop B", tradeNo: "20261231000000000022")
        try CollectorPaths.writePrivateAtomic(try EventProtocol.encodeJSONL([ev1]), to: spoolFile)

        let group = DispatchGroup()
        let startedA = DispatchSemaphore(value: 0)
        let slowDriver = CoordinationDriver { target, _, access in
            startedA.signal()
            Thread.sleep(forTimeInterval: 0.12)
            try access(target)
        }
        let slowFlushRunner = CollectorRunner(
            config: okCfg,
            eventAppender: EventAppender(environment: EventAppenderEnvironment(coordinationDriver: slowDriver)),
            notifyEnabled: false,
            spoolDir: spoolDir
        )
        let concurrentFailCfg = CollectorConfig(
            delivery: DeliveryConfig(mode: .git, remoteURL: "file:///nonexistent/kinako-missing.git", branch: "main"),
            collectors: okCfg.collectors
        )
        let concurrentFailRunner = CollectorRunner(config: concurrentFailCfg, notifyEnabled: false, spoolDir: spoolDir)

        group.enter()
        DispatchQueue.global().async {
            _ = try? slowFlushRunner.flush(collectorName: "mac-ictrl")
            group.leave()
        }
        _ = startedA.wait(timeout: .now() + 2.0)
        group.enter()
        DispatchQueue.global().async {
            _ = try? concurrentFailRunner.deliverWithSpool(events: [ev2], collectorName: "mac-ictrl")
            group.leave()
        }
        group.wait()

        // ev1 was delivered by flush; ev2 MUST remain safely preserved in pending spool (NOT deleted by flush!).
        #expect(FileManager.default.fileExists(atPath: spoolFile.path) == true)
        let stillPending = try EventProtocol.decodeJSONL(Data(contentsOf: spoolFile))
        #expect(stillPending.map(\.id).contains(ev2.id))
        let flushedFinal = try okRunner.flush(collectorName: "mac-ictrl")
        #expect(flushedFinal.count == 1)
        #expect(flushedFinal[0].delivery.appended == 1)
    }

    @Test("Round 1 parsing & config regressions: B9 v1 defaults, B12 Python backrefs & char classes, S1 overflow, S4 Bark port & no-fallback")
    func round1ParsingAndConfigRegressions() throws {
        // B9: version 1 config preserves conservative defaults (read_details=false, read_balances=false, navigate=true).
        let v1JSON = #"{"version":1,"delivery":{"mode":"folder","events_dir":"/tmp"},"collectors":[{"name":"test","type":"ictrl_phone","options":{"navigate":false,"apps":["wechat"]}}]}"#
        let v1Cfg = try CollectorConfig.decode(data: Data(v1JSON.utf8))
        guard case let .ictrlPhone(_, _, v1Opts) = v1Cfg.collectors[0] else {
            Issue.record("Expected ictrlPhone")
            return
        }
        #expect(v1Opts.navigate == false)
        #expect(v1Opts.readDetails == false)
        #expect(v1Opts.readBalances == false)
        #expect(v1Opts.stopServerAfterRun == false)
        #expect(v1Opts.pages == 3)

        // B12: Python named backreference (?P=name) converts cleanly and [...] character class literals stay untouched.
        let (backrefICU, _) = try BankSMSCollector.convertNamedGroupsForICU(#"(?P<card_tail>\d{4})-(?P=card_tail)"#)
        let backrefRx = try NSRegularExpression(pattern: backrefICU)
        #expect(backrefRx.firstMatch(in: "4321-4321", range: NSRange(location: 0, length: 9)) != nil)
        #expect(backrefRx.firstMatch(in: "4321-9999", range: NSRange(location: 0, length: 9)) == nil)

        let (charClassICU, charClassMap) = try BankSMSCollector.convertNamedGroupsForICU(#"[a(?P<x>)](?P<amount>\d+)"#)
        #expect(charClassICU.hasPrefix("[a(?P<x>)]"))
        #expect(charClassMap["x"] == nil)
        #expect(charClassMap["amount"] == "g0")

        // S1: 64-bit Int.max length in attributedBody returns nil safely without integer overflow crash.
        var malicious = Data("NSString".utf8)
        malicious.append(contentsOf: [0x01, 0x2B, 0x83, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x7F])
        #expect(BankSMSCollector.decodeAttributedBody(malicious) == nil)

        // S4: invalid Bark port rejected AND explicit invalid bark_url MUST NOT fall back to env var.
        let badBark = NotificationsConfig(barkURL: "https://example.invalid:99999/key")
        #expect(CollectorNotifications.resolveBarkURL(badBark, env: ["KINAKO_BARK_URL": "https://fallback.example/ok"]) == nil)
    }
}
