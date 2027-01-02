import Foundation

/// Parsed metadata for one visible WeChat bill list row.
public struct WeChatListRow: Equatable, Sendable {
    public let day: CalendarDay
    public let minuteString: String
    public let title: String
    public let direction: String
    public let amount: String
    public let key: String
}

/// Simple Gregorian `(year, month, day)` value type avoiding `Date` timezone drift.
public struct CalendarDay: Equatable, Hashable, Comparable, Sendable {
    public let year: Int
    public let month: Int
    public let day: Int

    public init(year: Int, month: Int, day: Int) {
        self.year = year
        self.month = month
        self.day = day
    }

    public var isoString: String {
        String(format: "%04d-%02d-%02d", year, month, day)
    }

    public static func < (lhs: CalendarDay, rhs: CalendarDay) -> Bool {
        if lhs.year != rhs.year { return lhs.year < rhs.year }
        if lhs.month != rhs.month { return lhs.month < rhs.month }
        return lhs.day < rhs.day
    }

    public static func from(date: Date, calendar: Calendar = Calendar(identifier: .gregorian)) -> CalendarDay {
        let comps = calendar.dateComponents([.year, .month, .day], from: date)
        return CalendarDay(year: comps.year ?? 1970, month: comps.month ?? 1, day: comps.day ?? 1)
    }

    public func addingDays(_ delta: Int) -> CalendarDay {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(secondsFromGMT: 0) ?? .current
        var comps = DateComponents()
        comps.year = year
        comps.month = month
        comps.day = day
        guard let base = cal.date(from: comps),
              let shifted = cal.date(byAdding: .day, value: delta, to: base)
        else {
            return self
        }
        return CalendarDay.from(date: shifted, calendar: cal)
    }

    public static func latestOnOrBefore(month: Int, day: Int, today: CalendarDay) -> CalendarDay? {
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = TimeZone(secondsFromGMT: 0) ?? .current
        for y in stride(from: today.year, through: today.year - 5, by: -1) {
            var comps = DateComponents()
            comps.year = y
            comps.month = month
            comps.day = day
            if let d = cal.date(from: comps) {
                let verified = cal.dateComponents([.year, .month, .day], from: d)
                if verified.year == y, verified.month == month, verified.day == day {
                    let candidate = CalendarDay(year: y, month: month, day: day)
                    if candidate <= today {
                        return candidate
                    }
                }
            }
        }
        return nil
    }
}

/// One visible Alipay bill list row with its dynamically anchored paired amount.
public struct AlipayListRow: Equatable, Sendable {
    public let timeItem: OCRItem
    public let day: CalendarDay
    public let clock: String
    public let listAmount: String?

    public var key: String {
        let compactLabel = timeItem.label.replacingOccurrences(of: " ", with: "")
        return "\(compactLabel)|\(listAmount ?? "?")"
    }

    public var fingerprint: String {
        "alipay|\(day.isoString)|\(clock)|\(listAmount ?? "?")"
    }
}

/// Pure, 100% device-independent parsers for WeChat and Alipay bill & wallet screens.
public enum BillParsers {
    public static let alipayListTabs: Set<String> = ["全部", "支出", "转账", "退款", "订单"]
    private static let alipayStatuses: Set<String> = [
        "交易成功", "交易关闭", "已全额退款", "部分退款", "退款成功",
        "等待确认收货", "还款成功", "等待付款",
    ]

    private static let wechatRowRegex = try! NSRegularExpression(
        pattern: #"^(.*),(\d{1,2})月(\d{1,2})日(\d{1,2})点(\d{1,2})分,(支出|收入|不计收支)?([\d,]+\.\d{2})元"#
    )
    private static let wechatMerchantPrefixRegex = try! NSRegularExpression(
        pattern: #"^(扫二维码付款-给|转账-来自|转账-转给|付款-给)"#
    )
    private static let cnTimeRegex = try! NSRegularExpression(
        pattern: #"(\d{4})[年-](\d{1,2})[月-](\d{1,2})日?\s*(\d{1,2}):(\d{2}):(\d{2})"#
    )
    private static let voiceAmountRegex = try! NSRegularExpression(
        pattern: #"([\d,]+)点(\d)\s?(\d)元"#
    )
    private static let lqtRowRegex = try! NSRegularExpression(
        pattern: #"^(.+?)。(\d{2})点(\d{2})分(\d{2})秒\.(收入|支出)¥([\d,]+\.\d{2})\.余额¥([\d,]+\.\d{2})\.$"#
    )
    private static let ocrDatetimeRegex = try! NSRegularExpression(
        pattern: #"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})$"#
    )
    private static let alipayListTimeRegex = try! NSRegularExpression(
        pattern: #"^(今天|昨天|(\d{1,2})-(\d{1,2}))(\d{1,2}):(\d{2})$"#
    )
    private static let alipayListAmountRegex = try! NSRegularExpression(
        pattern: #"([+-]?[\d,]+\.\d\d)\s*$"#
    )
    private static let alipayDetailAmountRegex = try! NSRegularExpression(
        pattern: #"^(支出|收入|[+-]|)([\d,]+(?:\.\d+)?)元$"#
    )
    private static let plainDecimalRegex = try! NSRegularExpression(
        pattern: #"^[\d,]+\.\d\d$"#
    )
    private static let tradeNoRegex = try! NSRegularExpression(pattern: #"^\d{20,}$"#)
    private static let alphaNumRegex = try! NSRegularExpression(pattern: #"^[A-Za-z0-9]+$"#)
    private static let yuebaoLineRegex = try! NSRegularExpression(
        pattern: #"可用\s*([\d,]+\.\d\d)(?:\D+([\d,]+\.\d\d))?"#
    )

    public static func parseVoiceOverAmount(_ label: String) -> String? {
        let ns = label as NSString
        let matches = voiceAmountRegex.matches(in: label, range: NSRange(location: 0, length: ns.length))
        guard let last = matches.last else { return nil }
        let whole = ns.substring(with: last.range(at: 1)).replacingOccurrences(of: ",", with: "")
        let d1 = ns.substring(with: last.range(at: 2))
        let d2 = ns.substring(with: last.range(at: 3))
        return try? EventProtocol.parseAmount("\(whole).\(d1)\(d2)", allowNegative: false)
    }

    public static func parseCNTimestamp(_ raw: String) -> String? {
        let ns = raw as NSString
        guard let m = cnTimeRegex.firstMatch(in: raw, range: NSRange(location: 0, length: ns.length)),
              let y = Int(ns.substring(with: m.range(at: 1))),
              let mo = Int(ns.substring(with: m.range(at: 2))),
              let d = Int(ns.substring(with: m.range(at: 3))),
              let h = Int(ns.substring(with: m.range(at: 4))),
              let mi = Int(ns.substring(with: m.range(at: 5))),
              let s = Int(ns.substring(with: m.range(at: 6)))
        else {
            return nil
        }
        return String(format: "%04d-%02d-%02dT%02d:%02d:%02d", y, mo, d, h, mi, s)
    }

    public static func parseWeChatListRow(_ label: String, today: CalendarDay) -> WeChatListRow? {
        let ns = label as NSString
        guard let m = wechatRowRegex.firstMatch(in: label, range: NSRange(location: 0, length: ns.length)),
              let month = Int(ns.substring(with: m.range(at: 2))),
              let day = Int(ns.substring(with: m.range(at: 3))),
              let hour = Int(ns.substring(with: m.range(at: 4))),
              let minute = Int(ns.substring(with: m.range(at: 5))),
              let rowDay = CalendarDay.latestOnOrBefore(month: month, day: day, today: today)
        else {
            return nil
        }
        let title = ns.substring(with: m.range(at: 1))
        let dirRange = m.range(at: 6)
        let rawDir = dirRange.location != NSNotFound ? ns.substring(with: dirRange) : ""
        let direction = rawDir == "支出" ? "out" : (rawDir == "收入" ? "in" : "neutral")
        guard let amount = try? EventProtocol.parseAmount(ns.substring(with: m.range(at: 7)), allowNegative: false) else {
            return nil
        }
        let key = label.components(separatedBy: ",按钮").first ?? label
        let minuteStr = String(format: "%@T%02d:%02d:00", rowDay.isoString, hour, minute)
        return WeChatListRow(day: rowDay, minuteString: minuteStr, title: title, direction: direction, amount: amount, key: key)
    }

    public static func wechatDetailReady(_ nodes: [AccessibilityNode]) -> Bool {
        nodes.contains { $0.label.hasSuffix("单号") || $0.label == "当前状态" }
    }

    public static func parseWeChatDetailEvent(
        row: WeChatListRow,
        fields: [String: String],
        sourceFile: String
    ) -> CapturedEvent? {
        guard let timeText = fields["收款时间"] ?? fields["支付时间"] ?? fields["转账时间"] ?? fields["退款时间"] ?? fields["申请时间"],
              let isoTime = parseCNTimestamp(timeText)
        else {
            return nil
        }
        var narration = fields["商品"] ?? ""
        if narration.isEmpty, let v = fields["收款方备注"], !v.isEmpty {
            narration = "收款方备注:\(v)"
        }
        if narration.isEmpty, let v = fields["转账说明"], !v.isEmpty {
            narration = "转账备注:\(v)"
        }
        if narration.isEmpty, let v = fields["服务费"], !v.isEmpty {
            narration = "服务费\(v)"
        }
        let paymentMethod = fields["支付方式"]
            ?? fields["退款方式"]
            ?? fields["提现银行"]
            ?? ((fields["当前状态"] ?? "").contains("零钱") ? "零钱" : "")
        let tradeNo = (row.direction == "in" ? fields["退款单号"] : nil)
            ?? fields["交易单号"]
            ?? fields["转账单号"]
            ?? fields["提现单号"]
            ?? ""
        let nsTitle = row.title as NSString
        let strippedMerchant = wechatMerchantPrefixRegex.stringByReplacingMatches(
            in: row.title,
            range: NSRange(location: 0, length: nsTitle.length),
            withTemplate: ""
        )
        return CapturedEvent(
            channel: "wechat",
            kind: "txn",
            time: isoTime,
            amount: row.amount,
            currency: "CNY",
            direction: row.direction,
            merchant: EventProtocol.cleanPreservingQuotes(strippedMerchant),
            narration: EventProtocol.cleanPreservingQuotes(narration),
            paymentMethod: EventProtocol.cleanPreservingQuotes(paymentMethod),
            status: EventProtocol.parseStatus(fields["当前状态"] ?? "success"),
            tradeNo: EventProtocol.clean(tradeNo),
            sourceFile: sourceFile
        )
    }

    public static func parseLingQianTongEarnings(
        nodes: [AccessibilityNode],
        ocrItems: [OCRItem],
        sourceFile: String,
        since: CalendarDay,
        until: CalendarDay
    ) -> [CapturedEvent] {
        var datesByClock: [String: Set<String>] = [:]
        for item in ocrItems {
            let ns = item.label as NSString
            if let m = ocrDatetimeRegex.firstMatch(in: item.label, range: NSRange(location: 0, length: ns.length)) {
                let dayStr = ns.substring(with: m.range(at: 1))
                let clock = ns.substring(with: m.range(at: 2))
                datesByClock[clock, default: []].insert(dayStr)
            }
        }
        var out: [CapturedEvent] = []
        for node in nodes where node.type == "Button" {
            let ns = node.label as NSString
            guard let m = lqtRowRegex.firstMatch(in: node.label, range: NSRange(location: 0, length: ns.length)) else {
                continue
            }
            let title = ns.substring(with: m.range(at: 1))
            let sign = ns.substring(with: m.range(at: 5))
            guard title == "收益入账", sign == "收入" else { continue }
            let clock = "\(ns.substring(with: m.range(at: 2))):\(ns.substring(with: m.range(at: 3))):\(ns.substring(with: m.range(at: 4)))"
            guard let days = datesByClock[clock], days.count == 1, let dayStr = days.first else { continue }
            let parts = dayStr.split(separator: "-").compactMap { Int($0) }
            guard parts.count == 3 else { continue }
            let rowDay = CalendarDay(year: parts[0], month: parts[1], day: parts[2])
            guard rowDay >= since, rowDay <= until,
                  let amount = try? EventProtocol.parseAmount(ns.substring(with: m.range(at: 6)), allowNegative: false),
                  let balance = try? EventProtocol.parseAmount(ns.substring(with: m.range(at: 7)), allowNegative: false)
            else {
                continue
            }
            out.append(
                CapturedEvent(
                    channel: "wechat-lingqiantong",
                    kind: "txn",
                    time: "\(dayStr)T\(clock)",
                    amount: amount,
                    currency: "CNY",
                    direction: "in",
                    merchant: "零钱通",
                    narration: "收益入账",
                    paymentMethod: "零钱通",
                    status: "success",
                    sourceFile: sourceFile,
                    balanceAfter: balance
                )
            )
        }
        return out
    }

    // MARK: - Device-Independent Alipay Bill List & Detail Parsers

    public static func alipayListReady(_ items: [OCRItem]) -> Bool {
        let labels = Set(items.map(\.label))
        if labels.contains("搜索交易记录") { return true }
        return alipayListTabs.filter { labels.contains($0) }.count >= 3
    }

    public static func parseAlipayListTime(_ raw: String, today: CalendarDay) -> (day: CalendarDay, clock: String)? {
        let compact = raw.replacingOccurrences(of: " ", with: "")
        let ns = compact as NSString
        guard let m = alipayListTimeRegex.firstMatch(in: compact, range: NSRange(location: 0, length: ns.length)) else {
            return nil
        }
        let word = ns.substring(with: m.range(at: 1))
        guard let hour = Int(ns.substring(with: m.range(at: 4))),
              let minute = Int(ns.substring(with: m.range(at: 5)))
        else {
            return nil
        }
        let clock = String(format: "%02d:%02d", hour, minute)
        if word == "今天" { return (today, clock) }
        if word == "昨天" { return (today.addingDays(-1), clock) }
        guard let month = Int(ns.substring(with: m.range(at: 2))),
              let day = Int(ns.substring(with: m.range(at: 3))),
              let resolved = CalendarDay.latestOnOrBefore(month: month, day: day, today: today)
        else {
            return nil
        }
        return (resolved, clock)
    }

    /// Device-independent Alipay bill row extractor anchored dynamically on the tabs bar, sticky month summary,
    /// and measured OCR row pitch. Never clips Row #1 (`nuphy`) on any iPhone screen size or Dynamic Type scale!
    public static func alipayListRows(
        items: [OCRItem],
        screen: ScreenSize,
        today: CalendarDay
    ) -> [AlipayListRow] {
        // 1. Anchor on the tabs bar (`全部/支出/转账/退款/订单`) in the upper 35% of the screen.
        let tabYs = items
            .filter { alipayListTabs.contains($0.label) && $0.centerY < screen.height * 0.35 }
            .map(\.centerY)
        let tabY = tabYs.max() ?? (screen.height * 0.16)

        // 2. Find the sticky month summary strictly in the narrow band below the tabs bar (`tabY + 8 .. tabY + 0.16 * H`).
        let summaryYs = items
            .filter { item in
                item.centerY > (tabY + 8.0)
                    && item.centerY < (tabY + screen.height * 0.16)
                    && (item.label.hasPrefix("支出") || item.label.hasPrefix("收入"))
            }
            .map(\.centerY)
        let summaryY = summaryYs.max() ?? (tabY + screen.height * 0.06)

        // 3. Collect candidate timestamp items below `summaryY` and above the bottom safe limit.
        let rawTimes: [(item: OCRItem, day: CalendarDay, clock: String)] = items.compactMap { item in
            guard item.centerY > (summaryY + 20.0),
                  item.centerY < screen.listBottomLimit,
                  let parsed = parseAlipayListTime(item.label, today: today)
            else {
                return nil
            }
            return (item, parsed.day, parsed.clock)
        }.sorted { $0.item.centerY < $1.item.centerY }

        // 4. Measure actual row pitch on this device/font scale from adjacent timestamp gaps.
        let gaps: [Double] = zip(rawTimes, rawTimes.dropFirst()).compactMap { a, b in
            let g = b.item.centerY - a.item.centerY
            return (g >= screen.height * 0.055 && g <= screen.height * 0.18) ? g : nil
        }.sorted()
        let rowPitch: Double = gaps.isEmpty ? screen.fallbackRowPitch : gaps[gaps.count / 2]

        // 5. Pair each timestamp with its rightmost amount strictly BELOW `summaryY + 6`,
        //    proving the row is fully visible (never clipped under the sticky month header!).
        var rows: [AlipayListRow] = []
        for entry in rawTimes {
            let ty = entry.item.centerY
            let bandMinY = max(summaryY + 6.0, ty - rowPitch * 0.85)
            let bandMaxY = ty - rowPitch * 0.20
            var amountCandidates: [(cx: Double, amount: String)] = []
            for item in items {
                guard !item.label.hasPrefix("支出"), !item.label.hasPrefix("收入") else { continue }
                guard item.centerY >= bandMinY, item.centerY <= bandMaxY else { continue }
                let ns = item.label as NSString
                if let m = alipayListAmountRegex.firstMatch(in: item.label, range: NSRange(location: 0, length: ns.length)) {
                    amountCandidates.append((item.centerX, ns.substring(with: m.range(at: 1))))
                }
            }
            // Accept if either a clear amount sits below `summaryY + 6`, OR the timestamp itself clears a full row below `summaryY`.
            let pairedAmount = amountCandidates.max(by: { $0.cx < $1.cx })?.amount
            if pairedAmount != nil || ty >= (summaryY + rowPitch * 0.60) {
                rows.append(AlipayListRow(timeItem: entry.item, day: entry.day, clock: entry.clock, listAmount: pairedAmount))
            }
        }
        return rows
    }

    public static func ocrTradeNo(in items: [OCRItem], screen: ScreenSize) -> String {
        let tol = max(12.0, screen.height * 0.015)
        for key in items where key.label.replacingOccurrences(of: " ", with: "") == "订单号" {
            for item in items where abs(item.centerY - key.centerY) < tol {
                let digits = item.label.replacingOccurrences(of: " ", with: "")
                let ns = digits as NSString
                if tradeNoRegex.firstMatch(in: digits, range: NSRange(location: 0, length: ns.length)) != nil {
                    return digits
                }
            }
        }
        return ""
    }

    public static func parseAlipayDetailEvent(
        topNodes: [AccessibilityNode],
        nodes: [AccessibilityNode],
        ocrItems: [OCRItem],
        screen: ScreenSize,
        sourceFile: String,
        listAmountHint: String? = nil
    ) -> CapturedEvent? {
        var fields = ScreenGeometry.pairDetailFields(in: topNodes, screen: screen)
        for (k, v) in ScreenGeometry.pairDetailFields(in: nodes, screen: screen) {
            fields[k] = v
        }
        guard let amountNode = topNodes.first(where: {
            let ns = $0.label as NSString
            return alipayDetailAmountRegex.firstMatch(in: $0.label, range: NSRange(location: 0, length: ns.length)) != nil
        }) else {
            return nil
        }
        let nsAmt = amountNode.label as NSString
        guard let amtMatch = alipayDetailAmountRegex.firstMatch(in: amountNode.label, range: NSRange(location: 0, length: nsAmt.length)),
              let amount = try? EventProtocol.parseAmount(nsAmt.substring(with: amtMatch.range(at: 2)), allowNegative: false)
        else {
            return nil
        }
        let sign = nsAmt.substring(with: amtMatch.range(at: 1))
        let statusRaw = topNodes.first(where: { alipayStatuses.contains($0.label) })?.label ?? "交易成功"
        let headerY = ScreenGeometry.findNode(in: topNodes, label: "账单详情")?.frame.y ?? 0.0
        var title = topNodes.first(where: {
            $0.type == "StaticText" && $0.frame.y > headerY + 20.0 && !$0.label.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        })?.label.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if alipayStatuses.contains(title) {
            title = ""
        }
        if (fields["商品说明"] ?? "").isEmpty {
            if let fc = (topNodes + nodes).first(where: { $0.label.hasPrefix("亲情卡") }) {
                fields["商品说明"] = fc.label.trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
        var tradeNo = fields["订单号"] ?? ocrTradeNo(in: ocrItems, screen: screen)
        let isRefund = fields["退款方式"] != nil || fields["账单分类"] == "退款"
        let narration = fields["商品说明"] ?? fields["还款到"] ?? fields["转出说明"] ?? fields["交易说明"] ?? ""
        let direction = resolveAlipayDirection(
            detailSign: sign,
            amount: amount,
            title: title,
            narration: narration,
            fields: fields,
            listAmountHint: listAmountHint
        )
        if isRefund, !tradeNo.isEmpty, let merchantOrder = fields["商家订单号"] {
            let suffix = merchantOrder.hasPrefix("T200P") ? String(merchantOrder.dropFirst(5)) : merchantOrder
            let nsSuf = suffix as NSString
            if !suffix.isEmpty, alphaNumRegex.firstMatch(in: suffix, range: NSRange(location: 0, length: nsSuf.length)) != nil {
                tradeNo = "\(tradeNo)_\(suffix)"
            }
        }
        guard let timeRaw = fields["支付时间"] ?? fields["创建时间"],
              let isoTime = parseCNTimestamp(timeRaw)
        else {
            return nil
        }
        let paymentMethod = resolveAlipayPaymentMethod(fields: fields)
        return CapturedEvent(
            channel: "alipay",
            kind: "txn",
            time: isoTime,
            amount: amount,
            currency: "CNY",
            direction: direction,
            merchant: EventProtocol.cleanPreservingQuotes(title),
            narration: EventProtocol.cleanPreservingQuotes(narration),
            paymentMethod: EventProtocol.cleanPreservingQuotes(paymentMethod),
            status: EventProtocol.parseStatus(statusRaw),
            tradeNo: EventProtocol.clean(tradeNo),
            sourceFile: sourceFile
        )
    }

    public static func rowMatchesAlipayDetail(row: AlipayListRow, event: CapturedEvent) -> Bool {
        guard let listed = parseNaiveSeconds("\(row.day.isoString)T\(row.clock):00"),
              let paid = parseNaiveSeconds(event.time)
        else {
            return true
        }
        let diff = paid - listed
        guard let listAmt = row.listAmount else {
            return diff >= -60 && diff <= 3600
        }
        let expectedDirs: Set<String> = listAmt.hasPrefix("-") ? ["out", "neutral"] : ["in", "neutral"]
        guard let expectedAmt = try? EventProtocol.parseAmount(listAmt.trimmingCharacters(in: CharacterSet(charactersIn: "+-")), allowNegative: false) else {
            return false
        }
        return expectedAmt == event.amount && expectedDirs.contains(event.direction) && diff >= -60 && diff <= 86400
    }

    public static func ocrItemBelow(_ items: [OCRItem], anchor: String, screen: ScreenSize) -> OCRItem? {
        let maxDY = max(80.0, screen.height * 0.11)
        let maxDX = max(100.0, screen.width * 0.30)
        for key in items where key.label.contains(anchor) {
            let below = items.filter { item in
                let dy = item.centerY - key.centerY
                guard dy > 0, dy < maxDY, abs(item.centerX - key.centerX) < maxDX else { return false }
                let ns = item.label as NSString
                return plainDecimalRegex.firstMatch(in: item.label, range: NSRange(location: 0, length: ns.length)) != nil
            }
            if let closest = below.min(by: { $0.centerY < $1.centerY }) {
                return closest
            }
        }
        return nil
    }

    public static func ocrAmountBelow(_ items: [OCRItem], anchor: String, screen: ScreenSize) -> String? {
        guard let item = ocrItemBelow(items, anchor: anchor, screen: screen) else { return nil }
        return try? EventProtocol.parseAmount(item.label, allowNegative: false)
    }

    public static func ocrTaggedAmount(_ items: [OCRItem], tag: String) -> String? {
        guard let regex = try? NSRegularExpression(pattern: tag + #"\s*([\d,]+\.\d\d)"#) else { return nil }
        for item in items {
            let ns = item.label as NSString
            if let m = regex.firstMatch(in: item.label, range: NSRange(location: 0, length: ns.length)) {
                return try? EventProtocol.parseAmount(ns.substring(with: m.range(at: 1)), allowNegative: false)
            }
        }
        return nil
    }

    public static func parseYueBaoAmounts(_ items: [OCRItem], screen: ScreenSize) -> (usable: String?, saved: String?) {
        let tol = max(14.0, screen.height * 0.018)
        guard let key = items.first(where: { item in
            let ns = item.label as NSString
            return yuebaoLineRegex.firstMatch(in: item.label, range: NSRange(location: 0, length: ns.length)) != nil
        }) else {
            return (nil, nil)
        }
        let joined = items
            .filter { abs($0.centerY - key.centerY) < tol }
            .sorted { $0.centerX < $1.centerX }
            .map(\.label)
            .joined(separator: " ")
        let ns = joined as NSString
        guard let m = yuebaoLineRegex.firstMatch(in: joined, range: NSRange(location: 0, length: ns.length)) else {
            return (nil, nil)
        }
        let usable = try? EventProtocol.parseAmount(ns.substring(with: m.range(at: 1)), allowNegative: false)
        let savedRange = m.range(at: 2)
        let saved = savedRange.location != NSNotFound
            ? (try? EventProtocol.parseAmount(ns.substring(with: savedRange), allowNegative: false))
            : nil
        return (usable, saved)
    }

    public static func makeHuabeiSnapshot(
        available: String,
        total: String,
        timestamp: String,
        sourceFile: String
    ) -> CapturedEvent? {
        guard let availDec = Decimal(string: available),
              let totalDec = Decimal(string: total)
        else {
            return nil
        }
        let owed = max(Decimal(0), totalDec - availDec)
        guard let signed = formatDecimalAmount(owed > 0 ? -owed : Decimal(0), allowNegative: true) else {
            return nil
        }
        return CapturedEvent(
            channel: "alipay-huabei",
            kind: "snapshot",
            time: timestamp,
            amount: signed,
            currency: "CNY",
            direction: "neutral",
            status: "success",
            sourceFile: sourceFile,
            balanceAfter: signed,
            completeDay: false
        )
    }

    /// Formats an exact `Decimal` value into canonical ASCII Event Protocol v1 decimal form without `Double` conversion.
    public static func formatDecimalAmount(_ value: Decimal, allowNegative: Bool) -> String? {
        let formatter = NumberFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.numberStyle = .decimal
        formatter.usesGroupingSeparator = false
        formatter.minimumFractionDigits = 2
        formatter.maximumFractionDigits = 8
        guard let formatted = formatter.string(from: NSDecimalNumber(decimal: value)) else {
            return nil
        }
        return try? EventProtocol.parseAmount(formatted, allowNegative: allowNegative)
    }

    /// Builds a list-level Alipay transaction event when `read_details == false`.
    public static func makeAlipayListOnlyEvent(
        row: AlipayListRow,
        items: [OCRItem],
        screen: ScreenSize,
        sourceFile: String
    ) -> CapturedEvent? {
        guard let listAmount = row.listAmount else { return nil }
        // Match Alipay detail verification and legacy parser: leading '-' is expense ("out"); '+' or unsigned is inflow ("in").
        let direction = listAmount.hasPrefix("-") ? "out" : "in"
        let unsignedRaw: String = (listAmount.hasPrefix("+") || listAmount.hasPrefix("-"))
            ? String(listAmount.dropFirst())
            : listAmount
        guard let amount = try? EventProtocol.parseAmount(unsignedRaw, allowNegative: false) else {
            return nil
        }
        // Pick the closest left-column merchant label within the full vertical row span above the timestamp (up to 76pt).
        let titleItem = items
            .filter {
                $0.centerX < screen.width * 0.65
                    && $0.centerY >= row.timeItem.centerY - 76.0
                    && $0.centerY < row.timeItem.centerY - 4.0
                    && !alipayListTabs.contains($0.label)
                    && !$0.label.contains("支出 ")
                    && !$0.label.contains("收入 ")
                    && parseAlipayListTime($0.label, today: row.day) == nil
            }
            .min(by: { abs($0.centerY - (row.timeItem.centerY - 38.0)) < abs($1.centerY - (row.timeItem.centerY - 38.0)) })
        let merchant = EventProtocol.cleanPreservingQuotes(titleItem?.label)
        return CapturedEvent(
            channel: "alipay",
            kind: "txn",
            time: "\(row.day.isoString)T\(row.clock):00",
            amount: amount,
            currency: "CNY",
            direction: direction,
            merchant: merchant,
            status: "success",
            sourceFile: sourceFile
        )
    }

    public static func makeWalletSnapshot(
        channel: String,
        timestamp: String,
        balance: String,
        sourceFile: String
    ) -> CapturedEvent {
        CapturedEvent(
            channel: channel,
            kind: "snapshot",
            time: timestamp,
            amount: balance,
            currency: "CNY",
            direction: "neutral",
            status: "success",
            sourceFile: sourceFile,
            balanceAfter: balance,
            completeDay: false
        )
    }

    private static func parseNaiveSeconds(_ iso: String) -> Int64? {
        let fmt = DateFormatter()
        fmt.calendar = Calendar(identifier: .gregorian)
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = TimeZone(secondsFromGMT: 0)
        fmt.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        guard let date = fmt.date(from: iso) else { return nil }
        return Int64(date.timeIntervalSince1970)
    }
}
