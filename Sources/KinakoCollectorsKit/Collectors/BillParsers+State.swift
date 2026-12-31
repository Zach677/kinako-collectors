import Foundation

/// Scroll-offset & mistap tracker for list-detail collection loops.
public struct ListTracker: Sendable {
    public struct RowID: Equatable, Hashable, Sendable {
        public let key: String
        public let pos: Double
    }

    public private(set) var offset: Double = 0.0
    private var marks: [(String, Double)]?
    public var handled: [RowID] = []
    public var owner: [String: RowID] = [:]

    public init() {}

    @discardableResult
    public mutating func read(_ current: [(String, Double)]) -> Double {
        var shift = 0.0
        if let prev = marks {
            if let measured = Self.estimateScrollShift(before: prev, after: current) {
                shift = measured
                offset += shift
            } else {
                return 0.0
            }
        }
        marks = current
        return shift
    }

    public func rowID(key: String, y: Double) -> RowID {
        RowID(key: key, pos: y + offset)
    }

    public func isHandled(_ rid: RowID) -> Bool {
        handled.contains { $0.key == rid.key && abs($0.pos - rid.pos) < 40.0 }
    }

    public mutating func claim(eventID: String, row: RowID) -> (accepted: Bool, revoked: RowID?) {
        if let other = owner[eventID], (other.key != row.key || abs(other.pos - row.pos) >= 40.0) {
            handled.removeAll { $0.key == other.key && abs($0.pos - other.pos) < 40.0 }
            owner.removeValue(forKey: eventID)
            return (false, other)
        }
        owner[eventID] = row
        return (true, nil)
    }

    private static func estimateScrollShift(before: [(String, Double)], after: [(String, Double)]) -> Double? {
        var countBefore: [String: Int] = [:]
        var countAfter: [String: Int] = [:]
        for (k, _) in before { countBefore[k, default: 0] += 1 }
        for (k, _) in after { countAfter[k, default: 0] += 1 }
        let onceBefore = Dictionary(uniqueKeysWithValues: before.filter { countBefore[$0.0] == 1 })
        let shifts: [Double] = after.compactMap { k, y in
            guard countAfter[k] == 1, let by = onceBefore[k] else { return nil }
            return ((by - y) / 5.0).rounded() * 5.0
        }
        guard !shifts.isEmpty else { return nil }
        let moving = shifts.filter { $0 != 0 }
        let pool = moving.isEmpty ? shifts : moving
        var freq: [Double: Int] = [:]
        for s in pool { freq[s, default: 0] += 1 }
        return freq.max(by: { $0.value < $1.value })?.key ?? 0.0
    }
}

/// Atomic local fingerprint cache skipping already-drilled bills; commits ONLY after successful delivery.
public actor KnownRowCache {
    public let url: URL?
    public let maxEntries: Int
    private var committed: [String] = []
    private var committedSet: Set<String> = []
    private var pending: [String] = []

    public init(url: URL?, maxEntries: Int = 2000) {
        self.url = url
        self.maxEntries = max(100, maxEntries)
        if let url,
           let data = try? Data(contentsOf: url),
           let arr = try? JSONSerialization.jsonObject(with: data) as? [String]
        {
            var seen: Set<String> = []
            for entry in arr where seen.insert(entry).inserted {
                committed.append(entry)
            }
            committedSet = seen
        }
    }

    public func contains(_ fingerprint: String) -> Bool {
        committedSet.contains(fingerprint)
    }

    public func stage(_ fingerprint: String) {
        guard !fingerprint.isEmpty, !committedSet.contains(fingerprint), !pending.contains(fingerprint) else {
            return
        }
        pending.append(fingerprint)
    }

    public func unstage(_ fingerprint: String) {
        pending.removeAll { $0 == fingerprint }
    }

    public func commit() throws {
        guard let url, !pending.isEmpty else { return }
        let merged = Array((committed + pending).suffix(maxEntries))
        let data = try JSONSerialization.data(withJSONObject: merged, options: [.prettyPrinted, .withoutEscapingSlashes])
        try CollectorPaths.writePrivateAtomic(data + Data([0x0A]), to: url)
        committed = merged
        committedSet = Set(merged)
        pending.removeAll()
    }
}
