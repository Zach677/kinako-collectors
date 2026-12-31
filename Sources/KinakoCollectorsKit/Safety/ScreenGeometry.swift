import Foundation

/// Logical point rectangle in iOS screen coordinates.
public struct PointRect: Equatable, Hashable, Sendable {
    public let x: Double
    public let y: Double
    public let width: Double
    public let height: Double

    public init(x: Double, y: Double, width: Double, height: Double) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    public var right: Double { x + width }
    public var bottom: Double { y + height }
    public var centerX: Double { x + width / 2.0 }
    public var centerY: Double { y + height / 2.0 }

    public func edgeDistance(to other: PointRect) -> Double {
        let dx = max(0.0, other.x - right, x - other.right)
        let dy = max(0.0, other.y - bottom, y - other.bottom)
        return hypot(dx, dy)
    }

    public func pointDistance(x px: Double, y py: Double) -> Double {
        let dx = max(0.0, x - px, px - right)
        let dy = max(0.0, y - py, py - bottom)
        return hypot(dx, dy)
    }

    public func maxDelta(to other: PointRect) -> Double {
        max(
            abs(x - other.x),
            abs(y - other.y),
            abs(width - other.width),
            abs(height - other.height)
        )
    }
}

/// Device-independent logical iPhone screen dimensions derived dynamically from `device_info` or `Application` node.
public struct ScreenSize: Equatable, Sendable {
    public let width: Double
    public let height: Double

    public init(width: Double, height: Double) {
        self.width = width
        self.height = height
    }

    public static let fallback = ScreenSize(width: 393.0, height: 852.0)

    /// Top status bar / Dynamic Island / nav-bar safety margin (relative to screen height).
    public var topSystemBarHeight: Double { max(48.0, height * 0.095) }

    /// Bottom home-indicator / tab-bar safety margin (relative to screen height).
    public var bottomSystemBarHeight: Double { max(64.0, height * 0.09) }

    /// Bottom safe edge of scrollable list content.
    public var listBottomLimit: Double { height - max(72.0, height * 0.085) }

    /// Left-column key cutoff for two-column bill detail screens (`0.18 * W`).
    public var detailKeyMaxX: Double { width * 0.18 }

    /// Right-column value start for two-column bill detail screens (`0.25 * W`).
    public var detailValueMinX: Double { width * 0.25 }

    /// Vertical alignment tolerance for same-row key/value pairing (`max(6pt, 0.008 * H)`).
    public var detailRowTolerance: Double { max(6.0, height * 0.008) }

    /// Default estimated bill list row height before measuring actual OCR timestamp gaps.
    public var fallbackRowPitch: Double { height * 0.095 }

    /// Swipe vector for smooth Alipay web-view scroll down (starts above bottom floating cards).
    public var alipayScrollSwipe: (x: Double, y: Double, distance: Int) {
        (width * 0.50, height * 0.62, Int((height * 0.32).rounded()))
    }

    /// Swipe vector for Alipay bill pull-to-refresh.
    public var alipayRefreshSwipe: (x: Double, y: Double, distance: Int) {
        (width * 0.50, height * 0.36, Int((height * 0.32).rounded()))
    }

    /// Swipe vector for WeChat right-edge back gesture.
    public var backGestureSwipe: (x: Double, y: Double, distance: Int) {
        (2.0, height * 0.52, Int((width * 0.70).rounded()))
    }

    /// Extracts logical `(width, height)` from `device_info` or XCTest `page_source` root `Application` frame.
    public static func detect(fromPageSource source: String?, deviceInfo: JSONValue? = nil) -> ScreenSize {
        if let info = deviceInfo {
            let containers: [JSONValue?] = [info, info["screen"], info["system"], info["system"]?["screen"]]
            for container in containers {
                if let w = container?["point_width"]?.doubleValue ?? container?["width"]?.doubleValue ?? container?["screen_width"]?.doubleValue,
                   let h = container?["point_height"]?.doubleValue ?? container?["height"]?.doubleValue ?? container?["screen_height"]?.doubleValue,
                   w > 100, h > 100
                {
                    return ScreenSize(width: w, height: h)
                }
            }
        }
        if let source, let appRect = ScreenGeometry.parseApplicationFrame(from: source), appRect.width > 100, appRect.height > 100 {
            return ScreenSize(width: appRect.width, height: appRect.height)
        }
        return .fallback
    }
}

/// One parsed accessibility node from an XCTest `page_source` dump.
public struct AccessibilityNode: Equatable, Sendable {
    public let type: String
    public let label: String
    public let value: String
    public let frame: PointRect

    public init(type: String, label: String, value: String = "", frame: PointRect) {
        self.type = type
        self.label = label
        self.value = value
        self.frame = frame
    }
}

/// One OCR text detection item in logical iOS point coordinates.
public struct OCRItem: Equatable, Sendable {
    public let label: String
    public let centerX: Double
    public let centerY: Double
    public let frame: PointRect?

    public init(label: String, centerX: Double, centerY: Double, frame: PointRect? = nil) {
        self.label = label
        self.centerX = centerX
        self.centerY = centerY
        self.frame = frame
    }

    public var boundingBox: PointRect {
        if let frame { return frame }
        return PointRect(x: centerX - 24.0, y: centerY - 12.0, width: 48.0, height: 24.0)
    }
}

/// Pure parsers turning raw XCTest `page_source` strings and `screen_text` JSON into typed geometry models.
public enum ScreenGeometry {
    private static let frameRegex = try! NSRegularExpression(
        pattern: #"\{\{([\d.-]+),\s*([\d.-]+)\},\s*\{([\d.]+),\s*([\d.]+)\}\}"#
    )
    private static let typeRegex = try! NSRegularExpression(pattern: #"^\s*([A-Za-z_][A-Za-z0-9_]*)\b"#)
    private static let labelRegex = try! NSRegularExpression(pattern: #"\blabel:\s*'((?:[^'\\]|\\.)*)'"#)
    private static let valueRegex = try! NSRegularExpression(pattern: #"\bvalue:\s*'((?:[^'\\]|\\.)*)'"#)
    private static let appFrameRegex = try! NSRegularExpression(
        pattern: #"^\s*Application,.*\{\{([\d.-]+),\s*([\d.-]+)\},\s*\{([\d.]+),\s*([\d.]+)\}\}"#,
        options: [.anchorsMatchLines]
    )

    public static func parseApplicationFrame(from source: String) -> PointRect? {
        let ns = source as NSString
        guard let m = appFrameRegex.firstMatch(in: source, range: NSRange(location: 0, length: ns.length)),
              let x = Double(ns.substring(with: m.range(at: 1))),
              let y = Double(ns.substring(with: m.range(at: 2))),
              let w = Double(ns.substring(with: m.range(at: 3))),
              let h = Double(ns.substring(with: m.range(at: 4)))
        else {
            return nil
        }
        return PointRect(x: x, y: y, width: w, height: h)
    }

    /// Parses visible XCTest lines into `AccessibilityNode` values regardless of field order
    /// (`type, label, {{x, y}, {w, h}}` or `type, {{x, y}, {w, h}}, label`).
    public static func parseSourceNodes(_ source: String, includeUnlabeled: Bool = false) -> [AccessibilityNode] {
        var nodes: [AccessibilityNode] = []
        for rawLine in source.split(separator: "\n", omittingEmptySubsequences: true) {
            let line = String(rawLine)
            let ns = line as NSString
            let fullRange = NSRange(location: 0, length: ns.length)
            guard let frameMatch = frameRegex.firstMatch(in: line, range: fullRange),
                  let x = Double(ns.substring(with: frameMatch.range(at: 1))),
                  let y = Double(ns.substring(with: frameMatch.range(at: 2))),
                  let w = Double(ns.substring(with: frameMatch.range(at: 3))),
                  let h = Double(ns.substring(with: frameMatch.range(at: 4))),
                  w > 0, h > 0,
                  let typeMatch = typeRegex.firstMatch(in: line, range: fullRange)
            else {
                continue
            }
            let type = ns.substring(with: typeMatch.range(at: 1))
            let label = labelRegex.firstMatch(in: line, range: fullRange)
                .map { ns.substring(with: $0.range(at: 1)).replacingOccurrences(of: "\\'", with: "'") } ?? ""
            let value = valueRegex.firstMatch(in: line, range: fullRange)
                .map { ns.substring(with: $0.range(at: 1)).replacingOccurrences(of: "\\'", with: "'") } ?? ""
            // Fail closed if a line declares a label field we failed to parse (avoid misclassifying as unlabeled close icon).
            let hasUnparsedLabelToken = label.isEmpty && line.contains("label:")
            if hasUnparsedLabelToken {
                continue
            }
            if !includeUnlabeled, label.isEmpty, value.isEmpty {
                continue
            }
            nodes.append(AccessibilityNode(type: type, label: label, value: value, frame: PointRect(x: x, y: y, width: w, height: h)))
        }
        return nodes
    }

    public static func parseOCRItems(from payload: JSONValue) -> [OCRItem] {
        guard let rawItems = payload["items"]?.arrayValue else { return [] }
        var out: [OCRItem] = []
        out.reserveCapacity(rawItems.count)
        for item in rawItems {
            let label = item["label"]?.stringValue ?? item["text"]?.stringValue ?? ""
            let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { continue }
            let cx = item["center_x"]?.doubleValue ?? item["x"]?.doubleValue ?? 0.0
            let cy = item["center_y"]?.doubleValue ?? item["y"]?.doubleValue ?? 0.0
            let frame: PointRect? = if let w = item["w"]?.doubleValue ?? item["width"]?.doubleValue,
                                       let h = item["h"]?.doubleValue ?? item["height"]?.doubleValue,
                                       w > 0, h > 0
            {
                PointRect(x: cx - w / 2.0, y: cy - h / 2.0, width: w, height: h)
            } else {
                nil
            }
            out.append(OCRItem(label: trimmed, centerX: cx, centerY: cy, frame: frame))
        }
        return out
    }

    public static func findNode(
        in nodes: [AccessibilityNode],
        label: String,
        type: String? = nil,
        prefix: Bool = false
    ) -> AccessibilityNode? {
        for node in nodes {
            if let type, node.type != type { continue }
            if node.label == label || (prefix && node.label.hasPrefix(label)) {
                return node
            }
        }
        return nil
    }

    /// Pairs left-column keys with right-column values using relative screen fractions (device-independent).
    public static func pairDetailFields(in nodes: [AccessibilityNode], screen: ScreenSize) -> [String: String] {
        var fields: [String: String] = [:]
        let keyMaxX = screen.detailKeyMaxX
        let valMinX = screen.detailValueMinX
        let rowTol = screen.detailRowTolerance

        for keyNode in nodes where keyNode.type == "StaticText" && keyNode.frame.x <= keyMaxX {
            let keyLabel = keyNode.label.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !keyLabel.isEmpty, fields[keyLabel] == nil else { continue }
            let sameRow = nodes.filter { other in
                other.frame != keyNode.frame
                    && other.frame.x >= valMinX
                    && abs(other.frame.y - keyNode.frame.y) < rowTol
                    && !other.label.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }
            if let leftmost = sameRow.min(by: { $0.frame.x < $1.frame.x }) {
                fields[keyLabel] = leftmost.label.trimmingCharacters(in: .whitespacesAndNewlines)
            }
        }
        return fields
    }
}
