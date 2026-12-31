import Foundation

/// Sendable JSON value tree used across `ictrl-v1` RPC calls and configuration payloads under Swift 6 concurrency.
public enum JSONValue: Equatable, Sendable {
    case null
    case bool(Bool)
    case int(Int64)
    case double(Double)
    case string(String)
    case array([JSONValue])
    case object([String: JSONValue])

    public var stringValue: String? {
        if case let .string(v) = self { return v }
        return nil
    }

    public var boolValue: Bool? {
        if case let .bool(v) = self { return v }
        return nil
    }

    public var intValue: Int? {
        switch self {
        case let .int(v): Int(v)
        case let .double(v) where v.isFinite && v.rounded() == v: Int(v)
        default: nil
        }
    }

    public var doubleValue: Double? {
        switch self {
        case let .double(v): v
        case let .int(v): Double(v)
        default: nil
        }
    }

    public var arrayValue: [JSONValue]? {
        if case let .array(v) = self { return v }
        return nil
    }

    public var objectValue: [String: JSONValue]? {
        if case let .object(v) = self { return v }
        return nil
    }

    public subscript(_ key: String) -> JSONValue? {
        if case let .object(dict) = self { return dict[key] }
        return nil
    }

    public static func fromAny(_ raw: Any) -> JSONValue {
        if raw is NSNull {
            return .null
        }
        if let num = raw as? NSNumber {
            if CFGetTypeID(num) == CFBooleanGetTypeID() {
                return .bool(num.boolValue)
            }
            let d = num.doubleValue
            if d.isFinite, d.rounded() == d, d >= Double(Int64.min), d <= Double(Int64.max) {
                let rawType = String(cString: num.objCType)
                if rawType != "d", rawType != "f" {
                    return .int(num.int64Value)
                }
            }
            return .double(d)
        }
        if let str = raw as? String {
            return .string(str)
        }
        if let arr = raw as? [Any] {
            return .array(arr.map(fromAny))
        }
        if let dict = raw as? [String: Any] {
            var out: [String: JSONValue] = [:]
            out.reserveCapacity(dict.count)
            for (k, v) in dict {
                out[k] = fromAny(v)
            }
            return .object(out)
        }
        return .string(String(describing: raw))
    }

    public func toAny() -> Any {
        switch self {
        case .null: NSNull()
        case let .bool(v): v
        case let .int(v): v
        case let .double(v): v
        case let .string(v): v
        case let .array(arr): arr.map { $0.toAny() }
        case let .object(dict):
            dict.mapValues { $0.toAny() }
        }
    }

    public static func decode(from data: Data) throws -> JSONValue {
        let obj = try JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])
        return fromAny(obj)
    }

    public func encode(sortedKeys: Bool = true) throws -> Data {
        let opts: JSONSerialization.WritingOptions = sortedKeys
            ? [.sortedKeys, .withoutEscapingSlashes]
            : [.withoutEscapingSlashes]
        return try JSONSerialization.data(withJSONObject: toAny(), options: opts)
    }
}
