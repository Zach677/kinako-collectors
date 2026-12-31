import CryptoKit
import Foundation
import KinakoEventAppendCore

/// Errors raised when validating or encoding Event Protocol v1 records.
public enum EventProtocolError: Error, Equatable, Sendable {
    case invalidCollectorName(String)
    case invalidAmount(String)
    case invalidTimestamp(String)
    case invalidPayload(String)
}

/// Canonical Event Protocol v1 observation emitted by collectors and consumed by Kinako.
public struct CapturedEvent: Equatable, Hashable, Sendable {
    public var schemaVersion: Int
    public var id: String
    public var altIDs: [String]
    public var channel: String
    public var kind: String
    public var time: String
    public var amount: String
    public var currency: String
    public var direction: String
    public var merchant: String
    public var narration: String
    public var paymentMethod: String
    public var status: String
    public var tradeNo: String
    public var sourceFile: String
    public var balanceAfter: String?
    public var completeDay: Bool?

    public init(
        channel: String,
        kind: String = "txn",
        time: String,
        amount: String,
        currency: String = "CNY",
        direction: String = "out",
        merchant: String = "",
        narration: String = "",
        paymentMethod: String = "",
        status: String = "success",
        tradeNo: String = "",
        sourceFile: String = "",
        balanceAfter: String? = nil,
        completeDay: Bool? = nil,
        id: String? = nil,
        altIDs: [String] = []
    ) {
        self.schemaVersion = 1
        self.channel = channel
        self.kind = kind
        self.time = time
        self.amount = amount
        self.currency = currency.uppercased()
        self.direction = direction
        self.merchant = merchant
        self.narration = narration
        self.paymentMethod = paymentMethod
        self.status = status
        self.tradeNo = tradeNo
        self.sourceFile = sourceFile
        self.balanceAfter = balanceAfter
        self.completeDay = completeDay
        self.altIDs = altIDs
        if let id, !id.isEmpty {
            self.id = id
        } else {
            self.id = EventProtocol.assignID(
                channel: channel,
                kind: kind,
                time: time,
                amount: amount,
                direction: direction,
                merchant: merchant,
                tradeNo: tradeNo,
                balanceAfter: balanceAfter
            )
        }
    }

    public var allIDs: [String] {
        var result: [String] = [id]
        for alt in altIDs where !alt.isEmpty && !result.contains(alt) {
            result.append(alt)
        }
        return result
    }

    public func jsonObject() -> [String: Any] {
        var obj: [String: Any] = [
            "amount": amount,
            "channel": channel,
            "currency": currency,
            "direction": direction,
            "id": id,
            "kind": kind,
            "schema_version": schemaVersion,
            "status": status,
            "time": time,
        ]
        if !altIDs.isEmpty {
            obj["alt_ids"] = altIDs
        }
        if !merchant.isEmpty {
            obj["merchant"] = merchant
        }
        if !narration.isEmpty {
            obj["narration"] = narration
        }
        if !paymentMethod.isEmpty {
            obj["payment_method"] = paymentMethod
        }
        if !tradeNo.isEmpty {
            obj["trade_no"] = tradeNo
        }
        if !sourceFile.isEmpty {
            obj["source_file"] = sourceFile
        }
        if let balanceAfter, !balanceAfter.isEmpty {
            obj["balance_after"] = balanceAfter
        }
        if let completeDay {
            obj["complete_day"] = completeDay
        }
        return obj
    }

    public static func fromJSONObject(_ obj: [String: Any]) throws -> CapturedEvent {
        let validated: (id: String, altIDs: [String])
        do {
            validated = try EventProtocolValidator.validateEventObject(obj)
        } catch {
            throw EventProtocolError.invalidPayload("Invalid Event Protocol v1 record: \(error)")
        }
        guard let channel = obj["channel"] as? String,
              let time = obj["time"] as? String
        else {
            throw EventProtocolError.invalidPayload("Missing required event fields (channel, time)")
        }
        let kind = (obj["kind"] as? String) ?? "txn"
        let rawAmount: String = {
            if let s = obj["amount"] as? String, !s.isEmpty { return s }
            if let n = obj["amount"] as? NSNumber { return NSDecimalNumber(decimal: n.decimalValue).stringValue }
            if kind == "snapshot", let b = obj["balance_after"] as? String { return b }
            return ""
        }()
        let amount = try EventProtocol.parseAmount(rawAmount, allowNegative: kind == "snapshot")
        let currency = (obj["currency"] as? String) ?? "CNY"
        let direction = (obj["direction"] as? String) ?? (kind == "snapshot" ? "neutral" : "out")
        let merchant = (obj["merchant"] as? String) ?? ""
        let narration = (obj["narration"] as? String) ?? ""
        let paymentMethod = (obj["payment_method"] as? String) ?? ""
        let status = (obj["status"] as? String) ?? "success"
        let tradeNo = (obj["trade_no"] as? String) ?? ""
        let sourceFile = (obj["source_file"] as? String) ?? ""
        let balanceAfter: String? = {
            if let s = obj["balance_after"] as? String, !s.isEmpty {
                return try? EventProtocol.parseAmount(s, allowNegative: true)
            }
            return nil
        }()
        let completeDay = obj["complete_day"] as? Bool
        return CapturedEvent(
            channel: channel,
            kind: kind,
            time: time,
            amount: amount,
            currency: currency,
            direction: direction,
            merchant: merchant,
            narration: narration,
            paymentMethod: paymentMethod,
            status: status,
            tradeNo: tradeNo,
            sourceFile: sourceFile,
            balanceAfter: balanceAfter,
            completeDay: completeDay,
            id: validated.id,
            altIDs: validated.altIDs
        )
    }
}

/// Deterministic Event Protocol v1 utilities matching Kinako's `Core.EventProtocol`.
public enum EventProtocol {
    private static let emptySentinels: Set<String> = ["/", "-", "--", "none", "null", "n/a", "无"]
    private static let closedTokens = ["交易关闭", "已关闭", "关闭", "失败", "未支付"]
    private static let refundTokens = ["已全额退款", "已退款", "退款成功", "退款完成", "退款已完成", "部分退款"]
    private static let successTokens = [
        "支付成功", "交易成功", "交易完成", "充值完成", "已完成",
        "已转账", "对方已收钱", "已存入零钱", "已收钱", "已到账", "成功",
    ]

    public static func validateCollectorName(_ raw: String) throws -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              trimmed.count <= 64,
              trimmed.unicodeScalars.allSatisfy({ scalar in
                  let v = scalar.value
                  return (v >= 0x30 && v <= 0x39)
                      || (v >= 0x41 && v <= 0x5A)
                      || (v >= 0x61 && v <= 0x7A)
                      || v == 0x2D || v == 0x5F
              }),
              !trimmed.hasPrefix("-"),
              !trimmed.hasPrefix("_")
        else {
            throw EventProtocolError.invalidCollectorName("Invalid collector name: \(raw)")
        }
        return trimmed
    }

    public static func clean(_ raw: String?) -> String {
        guard let raw else { return "" }
        let stripped = raw.replacingOccurrences(of: "\u{FEFF}", with: "")
            .replacingOccurrences(of: "\u{200B}", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if emptySentinels.contains(stripped.lowercased()) {
            return ""
        }
        return collapseSpaces(stripped)
    }

    public static func cleanPreservingQuotes(_ raw: String?) -> String {
        guard let raw else { return "" }
        let stripped = raw.replacingOccurrences(of: "\u{FEFF}", with: "")
            .replacingOccurrences(of: "\u{200B}", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if emptySentinels.contains(stripped.lowercased()) {
            return ""
        }
        return collapseSpaces(stripped)
    }

    public static func collapseSpaces(_ raw: String) -> String {
        raw.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    public static func stripWhitespace(_ raw: String) -> String {
        String(raw.unicodeScalars.filter { !CharacterSet.whitespacesAndNewlines.contains($0) })
    }

    /// Parses an exact decimal string into canonical ASCII decimal form with at least 2 fraction digits.
    public static func parseAmount(_ raw: String, allowNegative: Bool = false) throws -> String {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: ",", with: "")
            .replacingOccurrences(of: "¥", with: "")
            .replacingOccurrences(of: "￥", with: "")
            .replacingOccurrences(of: "$", with: "")
            .replacingOccurrences(of: "元", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if text.hasPrefix("+") {
            text.removeFirst()
        }
        guard !text.isEmpty else {
            throw EventProtocolError.invalidAmount("Empty amount: \(raw)")
        }
        let negative = text.hasPrefix("-")
        if negative {
            if !allowNegative {
                throw EventProtocolError.invalidAmount("Negative amount not allowed: \(raw)")
            }
            text.removeFirst()
        }
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 1 || parts.count == 2 else {
            throw EventProtocolError.invalidAmount("Invalid decimal format: \(raw)")
        }
        let intPartRaw = String(parts[0])
        let fracPartRaw = parts.count == 2 ? String(parts[1]) : ""
        guard !intPartRaw.isEmpty,
              intPartRaw.allSatisfy(\.isASCII),
              intPartRaw.allSatisfy(\.isNumber),
              fracPartRaw.allSatisfy(\.isASCII),
              fracPartRaw.allSatisfy(\.isNumber)
        else {
            throw EventProtocolError.invalidAmount("Non-numeric amount: \(raw)")
        }
        let trimmedInt = String(intPartRaw.drop(while: { $0 == "0" }))
        let intPart = trimmedInt.isEmpty ? "0" : trimmedInt
        var fracPart = fracPartRaw
        while fracPart.count > 2, fracPart.last == "0" {
            fracPart.removeLast()
        }
        while fracPart.count < 2 {
            fracPart.append("0")
        }
        let isZero = intPart == "0" && fracPart.allSatisfy({ $0 == "0" })
        let sign = (negative && !isZero) ? "-" : ""
        return "\(sign)\(intPart).\(fracPart)"
    }

    public static func parseDirection(_ raw: String) -> String {
        let text = clean(raw)
        let lowered = text.lowercased()
        if text == "支出" || text == "出" || lowered == "out" || lowered == "debit" {
            return "out"
        }
        if text == "收入" || text == "入" || lowered == "in" || lowered == "credit"
            || (text.contains("退") && text.contains("收"))
        {
            return "in"
        }
        return "neutral"
    }

    public static func parseStatus(_ raw: String) -> String {
        let text = clean(raw)
        let lowered = text.lowercased()
        if text.isEmpty || lowered == "success" {
            return "success"
        }
        if lowered == "closed" || lowered == "failed" || lowered == "refunded" {
            return lowered
        }
        if closedTokens.contains(where: { text.contains($0) }) {
            return (text.contains("失败") || text.contains("未支付")) ? "failed" : "closed"
        }
        if refundTokens.contains(where: { text.contains($0) }) {
            return "refunded"
        }
        if successTokens.contains(where: { text.contains($0) }) {
            return "success"
        }
        return text
    }

    public static func assignID(
        channel: String,
        kind: String,
        time: String,
        amount: String,
        direction: String,
        merchant: String,
        tradeNo: String,
        balanceAfter: String?
    ) -> String {
        if kind == "snapshot" {
            let bal = balanceAfter ?? amount
            return "\(channel):snapshot:\(time):\(bal)"
        }
        let cleanedTradeNo = clean(tradeNo)
        if !cleanedTradeNo.isEmpty {
            return "\(channel):\(cleanedTradeNo)"
        }
        let strippedMerchant = stripWhitespace(merchant)
        return "\(channel):\(channel)|\(time)|\(amount)|\(direction)|\(strippedMerchant)"
    }

    /// Computes the bit-for-bit Kinako deterministic SMS `trade_no`.
    public static func makeSMSTradeNo(
        prefix: String = "sms-",
        channel: String,
        time: String,
        amount: String,
        currency: String = "CNY",
        direction: String,
        balanceAfter: String
    ) -> String {
        let canonicalAmt = (try? parseAmount(amount, allowNegative: false)) ?? amount
        let canonicalBal = (try? parseAmount(balanceAfter, allowNegative: true)) ?? balanceAfter
        let normalizedCurrency = clean(currency).isEmpty ? "CNY" : clean(currency).uppercased()
        let canonical = "\(channel.lowercased())|\(time)|\(canonicalAmt)|\(normalizedCurrency)|\(direction)|\(canonicalBal)"
        let digest = SHA256.hash(data: Data(canonical.utf8))
        let hex = digest.prefix(6).map { String(format: "%02x", $0) }.joined()
        return "\(prefix)\(hex)"
    }

    public static func encodeJSONL(_ events: [CapturedEvent]) throws -> Data {
        var output = Data()
        for event in events {
            let line = try JSONSerialization.data(
                withJSONObject: event.jsonObject(),
                options: [.sortedKeys, .withoutEscapingSlashes]
            )
            output.append(line)
            output.append(0x0A)
        }
        return output
    }

    public static func decodeJSONL(_ data: Data) throws -> [CapturedEvent] {
        guard let text = String(data: data, encoding: .utf8) else {
            throw EventProtocolError.invalidPayload("JSONL payload is not valid UTF-8")
        }
        var result: [CapturedEvent] = []
        for rawLine in text.split(separator: "\n", omittingEmptySubsequences: true) {
            let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            let parsedAny: Any
            do {
                parsedAny = try JSONSerialization.jsonObject(with: Data(trimmed.utf8))
            } catch {
                throw EventProtocolError.invalidPayload("Malformed JSONL line: \(error.localizedDescription)")
            }
            guard let obj = parsedAny as? [String: Any] else {
                throw EventProtocolError.invalidPayload("JSONL line is not a JSON object")
            }
            result.append(try CapturedEvent.fromJSONObject(obj))
        }
        return result
    }
}
