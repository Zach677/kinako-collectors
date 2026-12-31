import Foundation

/// Strict Event Protocol v1 semantic validator matching Kinako's `EventProtocol` contract.
public enum EventProtocolValidator {
    /// Validates an Event Protocol v1 JSON dictionary and throws `EventAppenderError.corruptExistingFile` on any schema error.
    public static func validateEventObject(_ dict: [String: Any]) throws -> (id: String, altIDs: [String]) {
        switch validateEventDictionary(dict) {
        case let .success(ok):
            return ok
        case let .failure(err):
            throw EventAppenderError.corruptExistingFile(err.detail)
        }
    }
    private static let blankSentinels: Set<String> = ["", "/", "-", "nan", "none", "null", "\\"]

    static func clean(_ raw: String?) -> String {
        guard let raw else { return "" }
        var scalars = raw.unicodeScalars[...]
        let shouldTrim: (Unicode.Scalar) -> Bool = { scalar in
            scalar.properties.isWhitespace || scalar == "\"" || scalar == "'" || scalar == "\t"
        }
        while let first = scalars.first, shouldTrim(first) {
            scalars.removeFirst()
        }
        while let last = scalars.last, shouldTrim(last) {
            scalars.removeLast()
        }
        let text = String(scalars)
        if blankSentinels.contains(text.lowercased()) {
            return ""
        }
        return text
    }

    static func stripWhitespace(_ text: String) -> String {
        String(text.unicodeScalars.filter { !$0.properties.isWhitespace })
    }

    static func isValidCalendarTimestamp(_ raw: String) -> Bool {
        let text = clean(raw)
        guard let match = text.wholeMatch(
            of: /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?$/
        ) else {
            return false
        }
        guard let year = Int(match.1),
              let month = Int(match.2),
              let day = Int(match.3)
        else {
            return false
        }
        let hour = match.4.flatMap { Int($0) } ?? 0
        let minute = match.5.flatMap { Int($0) } ?? 0
        let second = match.6.flatMap { Int($0) } ?? 0
        guard (1 ... 9999).contains(year),
              (1 ... 12).contains(month),
              (1 ... daysInMonth(year: year, month: month)).contains(day),
              (0 ... 23).contains(hour),
              (0 ... 59).contains(minute),
              (0 ... 59).contains(second)
        else {
            return false
        }
        return true
    }

    static func isValidDecimalValue(_ raw: Any?, allowNegative: Bool) -> Bool {
        guard let stringValue = rawDecimalString(raw) else {
            return false
        }
        let cleaned = clean(stringValue)
        let stripped = stripWhitespace(
            cleaned
                .replacingOccurrences(of: ",", with: "")
                .replacingOccurrences(of: "¥", with: "")
                .replacingOccurrences(of: "￥", with: "")
                .replacingOccurrences(of: "$", with: "")
        )
        guard !stripped.isEmpty,
              stripped.wholeMatch(of: /^[+-]?[0-9]+(\.[0-9]+)?$/) != nil
        else {
            return false
        }
        if !allowNegative, stripped.hasPrefix("-") {
            let hasNonZeroDigit = stripped.utf8.contains { byte in
                byte >= UInt8(ascii: "1") && byte <= UInt8(ascii: "9")
            }
            if hasNonZeroDigit {
                return false
            }
        }
        return true
    }

    static func exactIntField(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else {
            return nil
        }
        guard number.doubleValue.isFinite else { return nil }
        let decimal = number.decimalValue
        guard !decimal.isNaN else { return nil }
        let text = NSDecimalNumber(decimal: decimal).stringValue
        guard !text.contains("."), !text.contains("e"), !text.contains("E") else { return nil }
        return Int(text)
    }

    static func validateEventDictionary(
        _ dict: [String: Any]
    ) -> Result<(id: String, altIDs: [String]), ValidationFailure> {
        guard let version = exactIntField(dict["schema_version"]), version == 1 else {
            return .failure(ValidationFailure("schema_version must be integer 1"))
        }

        let kind: String
        if let rawKind = dict["kind"], !(rawKind is NSNull) {
            guard let kindString = rawKind as? String, kindString == "txn" || kindString == "snapshot" else {
                return .failure(ValidationFailure("field 'kind' must be 'txn' or 'snapshot'"))
            }
            kind = kindString
        } else {
            kind = "txn"
        }

        guard let rawID = dict["id"] as? String else {
            return .failure(ValidationFailure("missing non-empty string field 'id'"))
        }
        let eventID = rawID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !eventID.isEmpty else {
            return .failure(ValidationFailure("missing non-empty string field 'id'"))
        }

        guard let rawChannel = dict["channel"] as? String, !clean(rawChannel).isEmpty else {
            return .failure(ValidationFailure("missing non-empty string field 'channel'"))
        }

        guard let rawTime = dict["time"] as? String, isValidCalendarTimestamp(rawTime) else {
            return .failure(ValidationFailure("invalid calendar timestamp in field 'time'"))
        }

        if let rawListedAt = dict["listed_at"], !(rawListedAt is NSNull) {
            guard let listedAtString = rawListedAt as? String else {
                return .failure(ValidationFailure("field 'listed_at' must be a timestamp string"))
            }
            if !clean(listedAtString).isEmpty, !isValidCalendarTimestamp(listedAtString) {
                return .failure(ValidationFailure("invalid calendar timestamp in field 'listed_at'"))
            }
        }

        var altIDs: [String] = []
        if let rawAltIDs = dict["alt_ids"], !(rawAltIDs is NSNull) {
            guard let list = rawAltIDs as? [Any] else {
                return .failure(ValidationFailure("'alt_ids' must be an array of strings"))
            }
            for item in list {
                guard let value = item as? String else {
                    return .failure(ValidationFailure("'alt_ids' entries must be strings"))
                }
                let cleaned = value.trimmingCharacters(in: .whitespacesAndNewlines)
                if !cleaned.isEmpty {
                    altIDs.append(cleaned)
                }
            }
        }

        if kind == "snapshot" {
            let balancePresent = hasNonEmptyField(dict["balance_after"])
            let amountPresent = hasNonEmptyField(dict["amount"])

            if let rawBalance = dict["balance_after"], !(rawBalance is NSNull), balancePresent {
                guard isValidDecimalValue(rawBalance, allowNegative: true) else {
                    return .failure(ValidationFailure("invalid decimal in snapshot 'balance_after'"))
                }
            }
            if let rawAmount = dict["amount"], !(rawAmount is NSNull), amountPresent {
                guard isValidDecimalValue(rawAmount, allowNegative: true) else {
                    return .failure(ValidationFailure("invalid decimal in snapshot 'amount'"))
                }
            }
            if !balancePresent, !amountPresent {
                return .failure(ValidationFailure("snapshot requires valid 'balance_after' or 'amount'"))
            }
        } else {
            guard isValidDecimalValue(dict["amount"], allowNegative: false) else {
                return .failure(ValidationFailure("transaction requires valid non-negative decimal 'amount'"))
            }
            if let rawBalance = dict["balance_after"], !(rawBalance is NSNull) {
                if let strBalance = rawBalance as? String {
                    if !clean(strBalance).isEmpty, !isValidDecimalValue(strBalance, allowNegative: true) {
                        return .failure(ValidationFailure("invalid decimal in field 'balance_after'"))
                    }
                } else if !isValidDecimalValue(rawBalance, allowNegative: true) {
                    return .failure(ValidationFailure("invalid decimal in field 'balance_after'"))
                }
            }
        }

        return .success((id: eventID, altIDs: altIDs))
    }

    struct ValidationFailure: Error {
        let detail: String
        init(_ detail: String) {
            self.detail = detail
        }
    }

    private static func hasNonEmptyField(_ value: Any?) -> Bool {
        guard let value, !(value is NSNull) else {
            return false
        }
        if let text = value as? String {
            return !clean(text).isEmpty
        }
        return true
    }

    private static func rawDecimalString(_ value: Any?) -> String? {
        if let text = value as? String {
            return text
        }
        if let number = value as? NSNumber {
            guard CFGetTypeID(number) != CFBooleanGetTypeID() else {
                return nil
            }
            guard number.doubleValue.isFinite else {
                return nil
            }
            let decimal = number.decimalValue
            guard !decimal.isNaN else {
                return nil
            }
            return NSDecimalNumber(decimal: decimal).stringValue
        }
        return nil
    }

    private static func isLeapYear(_ year: Int) -> Bool {
        (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
    }

    private static func daysInMonth(year: Int, month: Int) -> Int {
        switch month {
        case 1, 3, 5, 7, 8, 10, 12: 31
        case 4, 6, 9, 11: 30
        case 2: isLeapYear(year) ? 29 : 28
        default: 0
        }
    }
}
