import Darwin
import Foundation
import SQLite3

/// Errors raised when reading, snapshotting, or parsing macOS Messages `chat.db`.
public enum BankSMSError: Error, Equatable, Sendable {
    case fileNotFound(String)
    case unsafeFile(String)
    case sqliteError(String)
    case invalidRule(String)
}

/// One message row extracted from an atomic in-memory `chat.db` snapshot.
public struct ChatMessage: Equatable, Sendable {
    public let rowID: Int64
    public let dateRaw: Int64
    public let sender: String
    public let body: String

    public init(rowID: Int64, dateRaw: Int64, sender: String, body: String) {
        self.rowID = rowID
        self.dateRaw = dateRaw
        self.sender = sender
        self.body = body
    }
}

/// Atomic `0o600` JSON watermark store tracking the highest committed `chat.db` ROWID.
public struct SMSWatermarkStore: Sendable {
    public let url: URL

    public init(url: URL) {
        self.url = url
    }

    public func loadLastRowID() -> Int64 {
        guard let text = CollectorPaths.readRegularSmallFile(path: url.path, maxBytes: 16384),
              let data = text.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else {
            return 0
        }
        if let n = obj["last_rowid"] as? Int64 { return max(0, n) }
        if let n = obj["last_rowid"] as? Int { return max(0, Int64(n)) }
        if let n = obj["last_rowid"] as? NSNumber { return max(0, n.int64Value) }
        return 0
    }

    public func saveLastRowID(_ rowID: Int64) throws {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        let payload: [String: Any] = [
            "last_rowid": max(0, rowID),
            "updated_at": formatter.string(from: Date()),
        ]
        let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys, .withoutEscapingSlashes])
        try CollectorPaths.writePrivateAtomic(data + Data([0x0A]), to: url)
    }
}

/// Staged result of a `bank_sms` collection run whose watermark commits only after delivery succeeds.
public struct SMSCollectionBatch: Sendable {
    public let events: [CapturedEvent]
    public let previousRowID: Int64
    public let nextRowID: Int64
    public let watermarkStore: SMSWatermarkStore?

    public func commitWatermark() throws {
        guard let watermarkStore, nextRowID > previousRowID else { return }
        try watermarkStore.saveLastRowID(nextRowID)
    }
}

/// Native macOS Messages `chat.db` bank SMS collector using SQLite `sqlite3_backup` into RAM.
public struct BankSMSCollector: Sendable {
    private static let appleEpochUnix: Double = 978_307_200.0
    private static let nsThreshold: Int64 = 1_000_000_000_000

    private static let isoOrSlashTSRegex = try! NSRegularExpression(
        pattern: #"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?"#
    )
    private static let cjkFullTSRegex = try! NSRegularExpression(
        pattern: #"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：时](\d{2})(?:[:：分](\d{2})秒?)?"#
    )
    private static let cjkYearlessTSRegex = try! NSRegularExpression(
        pattern: #"(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：时](\d{2})(?:[:：分](\d{2})秒?)?"#
    )
    private static let isoCurrencyRegex = try! NSRegularExpression(pattern: #"^[A-Za-z]{3,5}$"#)

    private struct CompiledRule: @unchecked Sendable {
        let rule: BankSMSRule
        let regex: NSRegularExpression
        let groupNameMap: [String: String]
    }

    public let collectorName: String
    public let chatDBPath: URL
    public let watermarkStore: SMSWatermarkStore?
    public let rejectSymlinks: Bool
    private let compiledRules: [CompiledRule]

    public init(
        collectorName: String,
        options: BankSMSOptions,
        rejectSymlinks: Bool = true
    ) throws {
        self.collectorName = try EventProtocol.validateCollectorName(collectorName)
        self.chatDBPath = URL(fileURLWithPath: CollectorPaths.expandTilde(options.chatDBPath))
        let wm = options.watermarkPath.trimmingCharacters(in: .whitespacesAndNewlines)
        self.watermarkStore = wm.isEmpty ? nil : SMSWatermarkStore(url: URL(fileURLWithPath: CollectorPaths.expandTilde(wm)))
        self.rejectSymlinks = rejectSymlinks
        self.compiledRules = try options.rules.map { rule in
            let (icuPattern, nameMap) = try Self.convertNamedGroupsForICU(rule.bodyRegex)
            do {
                let rx = try NSRegularExpression(pattern: icuPattern, options: [])
                return CompiledRule(rule: rule, regex: rx, groupNameMap: nameMap)
            } catch {
                throw BankSMSError.invalidRule("Invalid body_regex in rule '\(rule.name)': \(error.localizedDescription)")
            }
        }
    }

    /// Reads new messages since the stored watermark without advancing the watermark yet.
    public func collect(timeZone: TimeZone = .current) throws -> SMSCollectionBatch {
        let prevRowID = watermarkStore?.loadLastRowID() ?? 0
        let messages = try Self.readChatDBMessages(
            chatDBPath: chatDBPath,
            afterRowID: prevRowID,
            rejectSymlinks: rejectSymlinks
        )
        var events: [CapturedEvent] = []
        var maxRowID = prevRowID
        for msg in messages {
            if msg.rowID > maxRowID { maxRowID = msg.rowID }
            if let event = try parseMessage(msg, timeZone: timeZone) {
                events.append(event)
            }
        }
        return SMSCollectionBatch(
            events: events,
            previousRowID: prevRowID,
            nextRowID: maxRowID,
            watermarkStore: watermarkStore
        )
    }

    /// Parses one `ChatMessage` against configured bank SMS rules.
    public func parseMessage(_ message: ChatMessage, timeZone: TimeZone = .current) throws -> CapturedEvent? {
        let senderLower = message.sender.lowercased()
        let refDate = Self.appleDateToDate(message.dateRaw)
        let sourceFile = "events/\(collectorName).jsonl"
        let bodyNS = message.body as NSString
        let fullRange = NSRange(location: 0, length: bodyNS.length)

        for entry in compiledRules {
            let rule = entry.rule
            if !rule.senderContains.isEmpty {
                if !rule.senderContains.contains(where: { senderLower.contains($0.lowercased()) }) {
                    continue
                }
            }
            guard let match = entry.regex.firstMatch(in: message.body, options: [], range: fullRange) else {
                continue
            }
            func group(_ name: String) -> String? {
                guard let icuName = entry.groupNameMap[name] else { return nil }
                let r = match.range(withName: icuName)
                guard r.location != NSNotFound, r.length >= 0 else { return nil }
                return bodyNS.substring(with: r)
            }

            guard let rawAmount = group("amount"), !rawAmount.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                continue
            }
            let amount = try EventProtocol.parseAmount(rawAmount, allowNegative: false)

            var currency = ""
            for candidate in [group("currency"), group("currency_suffix")] {
                let cleaned = EventProtocol.clean(candidate)
                if !cleaned.isEmpty, Self.matchesISOCurrency(cleaned) {
                    currency = cleaned.uppercased()
                    break
                }
            }
            if currency.isEmpty {
                let fallback = EventProtocol.clean(rule.currency)
                currency = (!fallback.isEmpty && Self.matchesISOCurrency(fallback)) ? fallback.uppercased() : "CNY"
            }

            let timestamp = Self.extractRuleTimestamp(group: group, referenceDate: refDate, timeZone: timeZone)
            let direction = Self.detectDirection(rule: rule, rawDirection: group("direction"), body: message.body)

            let balanceAfter: String? = {
                guard let rawBal = group("balance_after"), !EventProtocol.clean(rawBal).isEmpty else { return nil }
                return try? EventProtocol.parseAmount(rawBal, allowNegative: true)
            }()

            let cardTail = EventProtocol.clean(group("card_tail"))
            let channelRaw = rule.channel.replacingOccurrences(of: "{card_tail}", with: cardTail)
            let resolvedChannel = try EventProtocol.validateCollectorName(channelRaw)

            var tradeNo = EventProtocol.clean(group("trade_no"))
            if tradeNo.isEmpty, let balanceAfter {
                tradeNo = EventProtocol.makeSMSTradeNo(
                    prefix: rule.smsTradeNoPrefix,
                    channel: resolvedChannel,
                    time: timestamp,
                    amount: amount,
                    currency: currency,
                    direction: direction,
                    balanceAfter: balanceAfter
                )
            }

            var paymentMethod = EventProtocol.cleanPreservingQuotes(group("payment_method"))
            if paymentMethod.isEmpty, !rule.paymentMethodTemplate.isEmpty {
                let rendered = rule.paymentMethodTemplate
                    .replacingOccurrences(of: "{card_tail}", with: cardTail)
                    .replacingOccurrences(of: "{channel}", with: resolvedChannel)
                paymentMethod = EventProtocol.cleanPreservingQuotes(rendered)
            }

            let merchant = EventProtocol.cleanPreservingQuotes(group("merchant"))
            let narration = EventProtocol.cleanPreservingQuotes(group("narration"))

            return CapturedEvent(
                channel: resolvedChannel,
                kind: "txn",
                time: timestamp,
                amount: amount,
                currency: currency,
                direction: direction,
                merchant: merchant,
                narration: narration,
                paymentMethod: paymentMethod,
                status: "success",
                tradeNo: tradeNo,
                sourceFile: sourceFile,
                balanceAfter: balanceAfter
            )
        }
        return nil
    }

    // MARK: - SQLite Atomic In-Memory Backup

    public static func readChatDBMessages(
        chatDBPath: URL,
        afterRowID: Int64 = 0,
        rejectSymlinks: Bool = true
    ) throws -> [ChatMessage] {
        try validateSQLiteFile(chatDBPath, required: true, rejectSymlinks: rejectSymlinks)
        for suffix in ["-wal", "-shm"] {
            let sibling = URL(fileURLWithPath: chatDBPath.path + suffix)
            try validateSQLiteFile(sibling, required: false, rejectSymlinks: rejectSymlinks)
        }

        let absPath = chatDBPath.standardizedFileURL.path
        let encodedPath = absPath.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? absPath
        let uri = "file:\(encodedPath)?mode=ro"

        var srcDB: OpaquePointer?
        let openFlags = SQLITE_OPEN_READONLY | SQLITE_OPEN_URI
        guard sqlite3_open_v2(uri, &srcDB, openFlags, nil) == SQLITE_OK, let src = srcDB else {
            let msg = srcDB.flatMap { String(cString: sqlite3_errmsg($0)) } ?? "open failed"
            if let srcDB { sqlite3_close(srcDB) }
            throw BankSMSError.sqliteError("Failed to open chat.db read-only: \(msg)")
        }
        sqlite3_busy_timeout(src, 5000)

        var memDB: OpaquePointer?
        guard sqlite3_open_v2(":memory:", &memDB, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nil) == SQLITE_OK,
              let dst = memDB
        else {
            sqlite3_close(src)
            if let memDB { sqlite3_close(memDB) }
            throw BankSMSError.sqliteError("Failed to create in-memory SQLite snapshot database")
        }
        defer { sqlite3_close(dst) }

        do {
            defer { sqlite3_close(src) }
            guard let backup = sqlite3_backup_init(dst, "main", src, "main") else {
                let msg = String(cString: sqlite3_errmsg(dst))
                throw BankSMSError.sqliteError("sqlite3_backup_init failed: \(msg)")
            }
            defer { sqlite3_backup_finish(backup) }
            var stepRC: Int32 = SQLITE_OK
            let backupDeadline = Date().addingTimeInterval(10.0)
            repeat {
                stepRC = sqlite3_backup_step(backup, -1)
                if stepRC == SQLITE_BUSY || stepRC == SQLITE_LOCKED {
                    if Date() >= backupDeadline {
                        throw BankSMSError.sqliteError("Timed out snapshotting chat.db while database was busy")
                    }
                    sqlite3_sleep(25)
                }
            } while stepRC == SQLITE_OK || stepRC == SQLITE_BUSY || stepRC == SQLITE_LOCKED

            guard stepRC == SQLITE_DONE else {
                let msg = String(cString: sqlite3_errmsg(dst))
                throw BankSMSError.sqliteError("sqlite3_backup_step failed (\(stepRC)): \(msg)")
            }
        }

        _ = sqlite3_exec(dst, "PRAGMA query_only = ON;", nil, nil, nil)

        let sql = """
            SELECT m.ROWID, m.date, COALESCE(h.id, ''), m.text, m.attributedBody
            FROM message AS m
            LEFT JOIN handle AS h ON m.handle_id = h.ROWID
            WHERE m.ROWID > ?
            ORDER BY m.ROWID ASC
            """
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(dst, sql, -1, &stmt, nil) == SQLITE_OK, let query = stmt else {
            let msg = String(cString: sqlite3_errmsg(dst))
            throw BankSMSError.sqliteError("Failed to prepare chat.db query: \(msg)")
        }
        defer { sqlite3_finalize(query) }

        sqlite3_bind_int64(query, 1, afterRowID)

        var messages: [ChatMessage] = []
        var queryRC = sqlite3_step(query)
        while queryRC == SQLITE_ROW {
            let rowID = sqlite3_column_int64(query, 0)
            let dateRaw = sqlite3_column_int64(query, 1)
            let sender = sqlite3_column_text(query, 2).map { String(cString: $0) } ?? ""
            var body = sqlite3_column_text(query, 3).map { String(cString: $0) } ?? ""
            if body.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                if let blobPtr = sqlite3_column_blob(query, 4) {
                    let blobLen = Int(sqlite3_column_bytes(query, 4))
                    if blobLen > 0 {
                        let blob = Data(bytes: blobPtr, count: blobLen)
                        body = decodeAttributedBody(blob) ?? ""
                    }
                }
            }
            if !body.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                messages.append(ChatMessage(rowID: rowID, dateRaw: dateRaw, sender: sender, body: body))
            }
            queryRC = sqlite3_step(query)
        }
        guard queryRC == SQLITE_DONE else {
            let msg = String(cString: sqlite3_errmsg(dst))
            throw BankSMSError.sqliteError("chat.db query terminated abnormally (\(queryRC)): \(msg)")
        }
        return messages
    }

    // MARK: - Timestamp & Helper Utilities

    public static func appleDateToDate(_ rawDate: Int64) -> Date {
        let seconds: Double = abs(rawDate) > nsThreshold ? Double(rawDate) / 1_000_000_000.0 : Double(rawDate)
        return Date(timeIntervalSince1970: seconds + appleEpochUnix)
    }

    public static func resolveYearlessTimestamp(
        month: Int,
        day: Int,
        hour: Int,
        minute: Int,
        second: Int,
        referenceDate: Date,
        timeZone: TimeZone = .current
    ) -> String? {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = timeZone
        let refComps = cal.dateComponents([.year, .month, .day, .hour, .minute, .second], from: referenceDate)
        guard let refYear = refComps.year,
              let refCivil = civilEpochSeconds(
                  year: refYear,
                  month: refComps.month ?? 1,
                  day: refComps.day ?? 1,
                  hour: refComps.hour ?? 0,
                  minute: refComps.minute ?? 0,
                  second: refComps.second ?? 0
              )
        else {
            return nil
        }
        let maxAllowed = refCivil + 300
        for offset in 0 ..< 9 {
            let year = refYear - offset
            if year < 1 { break }
            guard let cand = civilEpochSeconds(year: year, month: month, day: day, hour: hour, minute: minute, second: second) else {
                continue
            }
            if cand <= maxAllowed {
                return String(format: "%04d-%02d-%02dT%02d:%02d:%02d", year, month, day, hour, minute, second)
            }
        }
        return nil
    }

    private static func civilEpochSeconds(year: Int, month: Int, day: Int, hour: Int, minute: Int, second: Int) -> Int64? {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(secondsFromGMT: 0)!
        var comps = DateComponents()
        comps.year = year
        comps.month = month
        comps.day = day
        comps.hour = hour
        comps.minute = minute
        comps.second = second
        guard let date = cal.date(from: comps) else { return nil }
        let check = cal.dateComponents([.year, .month, .day, .hour, .minute, .second], from: date)
        guard check.year == year, check.month == month, check.day == day,
              check.hour == hour, check.minute == minute, check.second == second
        else {
            return nil
        }
        return Int64(date.timeIntervalSince1970)
    }

    private static func extractRuleTimestamp(
        group: (String) -> String?,
        referenceDate: Date,
        timeZone: TimeZone
    ) -> String {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = timeZone
        let ref = cal.dateComponents([.year, .month, .day, .hour, .minute, .second], from: referenceDate)

        if let rawTime = group("time") {
            let cleaned = EventProtocol.clean(rawTime)
            let ns = cleaned as NSString
            let full = NSRange(location: 0, length: ns.length)
            if let m = isoOrSlashTSRegex.firstMatch(in: cleaned, range: full) {
                let y = Int(ns.substring(with: m.range(at: 1))) ?? (ref.year ?? 2026)
                let mo = Int(ns.substring(with: m.range(at: 2))) ?? 1
                let d = Int(ns.substring(with: m.range(at: 3))) ?? 1
                let h = Int(ns.substring(with: m.range(at: 4))) ?? 0
                let mi = Int(ns.substring(with: m.range(at: 5))) ?? 0
                let s = m.range(at: 6).location != NSNotFound ? (Int(ns.substring(with: m.range(at: 6))) ?? 0) : 0
                return String(format: "%04d-%02d-%02dT%02d:%02d:%02d", y, mo, d, h, mi, s)
            }
            if let m = cjkFullTSRegex.firstMatch(in: cleaned, range: full) {
                let y = Int(ns.substring(with: m.range(at: 1))) ?? (ref.year ?? 2026)
                let mo = Int(ns.substring(with: m.range(at: 2))) ?? 1
                let d = Int(ns.substring(with: m.range(at: 3))) ?? 1
                let h = Int(ns.substring(with: m.range(at: 4))) ?? 0
                let mi = Int(ns.substring(with: m.range(at: 5))) ?? 0
                let s = m.range(at: 6).location != NSNotFound ? (Int(ns.substring(with: m.range(at: 6))) ?? 0) : 0
                return String(format: "%04d-%02d-%02dT%02d:%02d:%02d", y, mo, d, h, mi, s)
            }
            if let m = cjkYearlessTSRegex.firstMatch(in: cleaned, range: full) {
                let mo = Int(ns.substring(with: m.range(at: 1))) ?? 1
                let d = Int(ns.substring(with: m.range(at: 2))) ?? 1
                let h = Int(ns.substring(with: m.range(at: 3))) ?? 0
                let mi = Int(ns.substring(with: m.range(at: 4))) ?? 0
                let s = m.range(at: 5).location != NSNotFound ? (Int(ns.substring(with: m.range(at: 5))) ?? 0) : 0
                if let resolved = resolveYearlessTimestamp(month: mo, day: d, hour: h, minute: mi, second: s, referenceDate: referenceDate, timeZone: timeZone) {
                    return resolved
                }
            }
        }

        if let moStr = group("month"), let dStr = group("day"),
           let mo = Int(moStr), let d = Int(dStr)
        {
            let h: Int
            let mi: Int
            let s: Int
            if let hStr = group("hour"), let miStr = group("minute"),
               let ph = Int(hStr), let pmi = Int(miStr)
            {
                h = ph
                mi = pmi
                s = group("second").flatMap(Int.init) ?? 0
            } else if mo == ref.month && d == ref.day {
                h = ref.hour ?? 0
                mi = ref.minute ?? 0
                s = ref.second ?? 0
            } else {
                h = 23
                mi = 59
                s = 59
            }
            if let yStr = group("year"), let y = Int(yStr) {
                return String(format: "%04d-%02d-%02dT%02d:%02d:%02d", y, mo, d, h, mi, s)
            }
            if let resolved = resolveYearlessTimestamp(month: mo, day: d, hour: h, minute: mi, second: s, referenceDate: referenceDate, timeZone: timeZone) {
                return resolved
            }
        }

        return String(
            format: "%04d-%02d-%02dT%02d:%02d:%02d",
            ref.year ?? 2026,
            ref.month ?? 1,
            ref.day ?? 1,
            ref.hour ?? 0,
            ref.minute ?? 0,
            ref.second ?? 0
        )
    }

    private static func detectDirection(rule: BankSMSRule, rawDirection: String?, body: String) -> String {
        if let rawDirection, !rawDirection.isEmpty {
            let lowered = rawDirection.lowercased()
            if rule.inCues.contains(where: { lowered.contains($0.lowercased()) }) { return "in" }
            if rule.outCues.contains(where: { lowered.contains($0.lowercased()) }) { return "out" }
            let parsed = EventProtocol.parseDirection(rawDirection)
            if parsed != "neutral" { return parsed }
        }
        let loweredBody = body.lowercased()
        if rule.inCues.contains(where: { loweredBody.contains($0.lowercased()) }) { return "in" }
        if rule.outCues.contains(where: { loweredBody.contains($0.lowercased()) }) { return "out" }
        return rule.defaultDirection
    }

    private static func validateSQLiteFile(_ url: URL, required: Bool, rejectSymlinks: Bool) throws {
        var st = stat()
        if lstat(url.path, &st) != 0 {
            let code = errno
            if code == ENOENT {
                if required {
                    throw BankSMSError.fileNotFound("chat.db not found: \(url.path)")
                }
                return
            }
            if rejectSymlinks && code == ELOOP {
                throw BankSMSError.unsafeFile("Refusing symlinked SQLite file: \(url.path)")
            }
            throw BankSMSError.unsafeFile("Cannot inspect \(url.path): errno \(code)")
        }
        if (st.st_mode & S_IFMT) == S_IFLNK {
            if rejectSymlinks {
                throw BankSMSError.unsafeFile("Refusing symlinked SQLite file: \(url.path)")
            }
            if stat(url.path, &st) != 0 {
                throw BankSMSError.unsafeFile("Failed to resolve symlink \(url.path)")
            }
        }
        guard (st.st_mode & S_IFMT) == S_IFREG else {
            throw BankSMSError.unsafeFile("Refusing non-regular SQLite file: \(url.path)")
        }
    }

    private static func matchesISOCurrency(_ text: String) -> Bool {
        let ns = text as NSString
        return isoCurrencyRegex.firstMatch(in: text, range: NSRange(location: 0, length: ns.length)) != nil
    }
}
