import Foundation

/// NSArchiver `typedstream` `attributedBody` decoder and Python-to-ICU named regex converter.
extension BankSMSCollector {
    /// Decodes UTF-8 string text from macOS NSArchiver `typedstream` `attributedBody` blobs.
    public static func decodeAttributedBody(_ blob: Data?) -> String? {
        guard let blob, !blob.isEmpty else { return nil }
        let raw = [UInt8](blob)
        let markers: [[UInt8]] = [Array("NSMutableString".utf8), Array("NSString".utf8)]
        var starts: [Int] = []
        for marker in markers {
            if let idx = findSubsequence(marker, in: raw, from: 0) {
                starts.append(idx + marker.count)
            }
        }
        guard !starts.isEmpty else { return nil }

        let prefix: [UInt8] = [0x01, 0x2B] // \x01+
        for startPos in starts.sorted() {
            guard let prefixIdx = findSubsequence(prefix, in: raw, from: startPos) else { continue }
            let lenPos = prefixIdx + 2
            guard lenPos < raw.count else { continue }

            let lead = raw[lenPos]
            let byteLen: Int
            let textStart: Int
            if lead < 0x80 {
                byteLen = Int(lead)
                textStart = lenPos + 1
            } else if lead == 0x81 {
                guard lenPos + 3 <= raw.count else { continue }
                byteLen = Int(raw[lenPos + 1]) | (Int(raw[lenPos + 2]) << 8)
                textStart = lenPos + 3
            } else if lead == 0x82 {
                guard lenPos + 5 <= raw.count else { continue }
                byteLen = Int(raw[lenPos + 1])
                    | (Int(raw[lenPos + 2]) << 8)
                    | (Int(raw[lenPos + 3]) << 16)
                    | (Int(raw[lenPos + 4]) << 24)
                textStart = lenPos + 5
            } else if lead == 0x83 {
                guard lenPos + 9 <= raw.count else { continue }
                var val: UInt64 = 0
                for i in 0 ..< 8 {
                    val |= UInt64(raw[lenPos + 1 + i]) << UInt64(i * 8)
                }
                guard val <= UInt64(Int.max) else { continue }
                byteLen = Int(val)
                textStart = lenPos + 9
            } else {
                continue
            }

            guard byteLen > 0, textStart <= raw.count, byteLen <= raw.count - textStart else { continue }
            let textEnd = textStart + byteLen
            let slice = Data(raw[textStart ..< textEnd])
            if let decoded = String(data: slice, encoding: .utf8) {
                return decoded
            }
        }
        return nil
    }

    /// Normalizes Python `(?P<name>...)` definitions, `(?P=name)` backreferences, and underscore-containing
    /// `(?<card_tail>...)` groups into ICU-compliant alphanumeric names (`g0`, `g1`, ...) while preserving escapes
    /// and `[...]` character classes verbatim.
    public static func convertNamedGroupsForICU(_ pattern: String) throws -> (pattern: String, nameMap: [String: String]) {
        let chars = Array(pattern)
        let n = chars.count
        var out = ""
        out.reserveCapacity(n + 16)
        var map: [String: String] = [:]
        var nextIndex = 0
        var inCharClass = false
        var i = 0

        func readIdentifier(from start: Int, terminator: Character) -> (String, Int)? {
            var j = start
            var name = ""
            while j < n && chars[j] != terminator {
                let c = chars[j]
                let valid = c.isASCII && (c.isLetter || c.isNumber || c == "_")
                if !valid { return nil }
                if name.isEmpty && c.isNumber { return nil }
                name.append(c)
                j += 1
            }
            guard !name.isEmpty, j < n, chars[j] == terminator else { return nil }
            return (name, j + 1)
        }

        while i < n {
            let c = chars[i]
            if c == "\\" {
                out.append(c)
                if i + 1 < n {
                    out.append(chars[i + 1])
                    i += 2
                } else {
                    i += 1
                }
                continue
            }
            if inCharClass {
                out.append(c)
                if c == "]" { inCharClass = false }
                i += 1
                continue
            }
            if c == "[" {
                inCharClass = true
                out.append(c)
                i += 1
                if i < n && chars[i] == "^" { out.append(chars[i]); i += 1 }
                if i < n && chars[i] == "]" { out.append(chars[i]); i += 1 }
                continue
            }
            if c == "(", i + 2 < n, chars[i + 1] == "?" {
                if i + 3 < n, chars[i + 2] == "P", chars[i + 3] == "<" {
                    guard let (orig, nextPos) = readIdentifier(from: i + 4, terminator: ">") else {
                        throw BankSMSError.invalidRule("Malformed Python named group in regex")
                    }
                    guard map[orig] == nil else {
                        throw BankSMSError.invalidRule("Duplicate named capture group '\(orig)'")
                    }
                    let safe = "g\(nextIndex)"
                    nextIndex += 1
                    map[orig] = safe
                    out.append("(?<\(safe)>")
                    i = nextPos
                    continue
                }
                if i + 3 < n, chars[i + 2] == "P", chars[i + 3] == "=" {
                    guard let (orig, nextPos) = readIdentifier(from: i + 4, terminator: ")") else {
                        throw BankSMSError.invalidRule("Malformed Python named backreference in regex")
                    }
                    guard let safe = map[orig] else {
                        throw BankSMSError.invalidRule("Backreference to undefined named group '\(orig)'")
                    }
                    out.append("\\k<\(safe)>")
                    i = nextPos
                    continue
                }
                if chars[i + 2] == "<", (i + 3 < n && chars[i + 3] != "=" && chars[i + 3] != "!") {
                    guard let (orig, nextPos) = readIdentifier(from: i + 3, terminator: ">") else {
                        throw BankSMSError.invalidRule("Malformed named group in regex")
                    }
                    guard map[orig] == nil else {
                        throw BankSMSError.invalidRule("Duplicate named capture group '\(orig)'")
                    }
                    let safe = "g\(nextIndex)"
                    nextIndex += 1
                    map[orig] = safe
                    out.append("(?<\(safe)>")
                    i = nextPos
                    continue
                }
            }
            out.append(c)
            i += 1
        }
        return (out, map)
    }

    private static func findSubsequence(_ needle: [UInt8], in haystack: [UInt8], from start: Int) -> Int? {
        guard !needle.isEmpty, start >= 0, haystack.count >= needle.count else { return nil }
        let limit = haystack.count - needle.count
        if start > limit { return nil }
        for i in start ... limit {
            var matched = true
            for j in 0 ..< needle.count {
                if haystack[i + j] != needle[j] {
                    matched = false
                    break
                }
            }
            if matched { return i }
        }
        return nil
    }
}
