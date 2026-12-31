import CryptoKit
import Foundation

/// Errors raised by `ictrl-v1` envelope encryption, token storage, or MAC verification.
public enum ICtrlCryptoError: Error, Equatable, Sendable {
    case invalidHex(String)
    case missingToken(String)
    case responseMACMismatch
    case invalidEnvelope(String)
}

/// One paired device record stored in `~/.ictrl/token.json` (100% compatible with `ictrl_rpc.py`).
public struct ICtrlTokenRecord: Equatable, Sendable {
    public var tok: String
    public var keyHex: String
    public var deviceID: String?
    public var deviceName: String?
    public var clientName: String?
    public var addresses: [String]

    public init(
        tok: String,
        keyHex: String,
        deviceID: String? = nil,
        deviceName: String? = nil,
        clientName: String? = nil,
        addresses: [String] = []
    ) {
        self.tok = tok
        self.keyHex = keyHex
        self.deviceID = deviceID
        self.deviceName = deviceName
        self.clientName = clientName
        self.addresses = addresses
    }

    public func keyBytes() throws -> Data {
        guard let bytes = ICtrlCrypto.hexDecode(keyHex), bytes.count == 32 else {
            throw ICtrlCryptoError.invalidHex("Invalid 32-byte iCTRL key hex")
        }
        return bytes
    }

    public func tokBytes() throws -> Data {
        guard let bytes = ICtrlCrypto.hexDecode(tok), bytes.count == 4 else {
            throw ICtrlCryptoError.invalidHex("Invalid 4-byte iCTRL tok hex")
        }
        return bytes
    }
}

/// Native hardware-accelerated Swift implementation of the `ictrl-v1` HMAC-SHA256 + PRF-CTR envelope protocol.
public enum ICtrlCrypto {
    public static let labelMAC = Data("ictrl-v1|mac".utf8)
    public static let labelEncReq = Data("ictrl-v1|enc-req".utf8)
    public static let labelEncResp = Data("ictrl-v1|enc-resp".utf8)

    public static func hmacSHA256(key: Data, data: Data) -> Data {
        let sym = SymmetricKey(data: key)
        let mac = HMAC<SHA256>.authenticationCode(for: data, using: sym)
        return Data(mac)
    }

    /// PRF-CTR keystream XOR matching `ictrl_rpc.py`: `keystream_i = HMAC(key, nonce || be32(i))`.
    public static func keystreamXOR(key: Data, nonce: Data, data: Data) -> Data {
        guard !data.isEmpty else { return Data() }
        let sym = SymmetricKey(data: key)
        var output = Data(count: data.count)
        let total = data.count

        output.withUnsafeMutableBytes { outBuf in
            data.withUnsafeBytes { inBuf in
                let outPtr = outBuf.bindMemory(to: UInt8.self)
                let inPtr = inBuf.bindMemory(to: UInt8.self)
                var counter: UInt32 = 0
                var offset = 0
                var blockInput = Data(capacity: nonce.count + 4)

                while offset < total {
                    blockInput.removeAll(keepingCapacity: true)
                    blockInput.append(nonce)
                    var beCounter = counter.bigEndian
                    withUnsafeBytes(of: &beCounter) { blockInput.append(contentsOf: $0) }

                    let digest = HMAC<SHA256>.authenticationCode(for: blockInput, using: sym)
                    digest.withUnsafeBytes { macBuf in
                        let macPtr = macBuf.bindMemory(to: UInt8.self)
                        let chunk = min(32, total - offset)
                        for idx in 0 ..< chunk {
                            outPtr[offset + idx] = inPtr[offset + idx] ^ macPtr[idx]
                        }
                    }
                    offset += 32
                    counter &+= 1
                }
            }
        }
        return output
    }

    /// Seals a JSON-RPC request body into an `ictrl-v1` HTTP envelope and returns `(envelopeJSON, nonce, kMac)`.
    public static func sealRequest(
        record: ICtrlTokenRecord,
        body: Data,
        nonce explicitNonce: Data? = nil,
        timestamp explicitTimestamp: Int64? = nil
    ) throws -> (envelope: [String: Any], nonce: Data, kMac: Data) {
        let key = try record.keyBytes()
        let tokBytes = try record.tokBytes()
        let nonce: Data
        if let explicitNonce {
            nonce = explicitNonce
        } else {
            var bytes = [UInt8](repeating: 0, count: 16)
            for idx in 0 ..< 16 {
                bytes[idx] = UInt8.random(in: 0 ... 255)
            }
            nonce = Data(bytes)
        }
        let ts = explicitTimestamp ?? Int64(Date().timeIntervalSince1970)

        var encReqInput = Data(capacity: labelEncReq.count + nonce.count)
        encReqInput.append(labelEncReq)
        encReqInput.append(nonce)
        let kEnc = hmacSHA256(key: key, data: encReqInput)

        var macInput = Data(capacity: labelMAC.count + nonce.count)
        macInput.append(labelMAC)
        macInput.append(nonce)
        let kMac = hmacSHA256(key: key, data: macInput)

        let ct = keystreamXOR(key: kEnc, nonce: nonce, data: body)

        var signed = Data(capacity: 2 + tokBytes.count + 8 + nonce.count + ct.count)
        signed.append(contentsOf: "v1".utf8)
        signed.append(tokBytes)
        var beTS = ts.bigEndian
        withUnsafeBytes(of: &beTS) { signed.append(contentsOf: $0) }
        signed.append(nonce)
        signed.append(ct)
        let tag = hmacSHA256(key: kMac, data: signed)

        let envelope: [String: Any] = [
            "v": 1,
            "tok": record.tok,
            "ts": ts,
            "nonce": hexEncode(nonce),
            "ct": ct.base64EncodedString(),
            "tag": hexEncode(tag),
        ]
        return (envelope, nonce, kMac)
    }

    /// Verifies and decrypts an `ictrl-v1` response envelope using constant-time MAC verification.
    public static func openResponse(
        record: ICtrlTokenRecord,
        envelope: [String: Any],
        nonce: Data,
        kMac: Data
    ) throws -> Data {
        guard let ctB64 = envelope["ct"] as? String,
              let respCT = Data(base64Encoded: ctB64),
              let tagHex = envelope["tag"] as? String,
              let respTag = hexDecode(tagHex)
        else {
            throw ICtrlCryptoError.invalidEnvelope("Response envelope missing ct or tag")
        }
        var macInput = Data(capacity: 4 + nonce.count + respCT.count)
        macInput.append(contentsOf: "resp".utf8)
        macInput.append(nonce)
        macInput.append(respCT)
        let expected = hmacSHA256(key: kMac, data: macInput)
        guard constantTimeEqual(expected, respTag) else {
            throw ICtrlCryptoError.responseMACMismatch
        }
        let key = try record.keyBytes()
        var encRespInput = Data(capacity: labelEncResp.count + nonce.count)
        encRespInput.append(labelEncResp)
        encRespInput.append(nonce)
        let kEncResp = hmacSHA256(key: key, data: encRespInput)
        return keystreamXOR(key: kEncResp, nonce: nonce, data: respCT)
    }

    public static func constantTimeEqual(_ lhs: Data, _ rhs: Data) -> Bool {
        guard lhs.count == rhs.count else { return false }
        var diff: UInt8 = 0
        for (a, b) in zip(lhs, rhs) {
            diff |= (a ^ b)
        }
        return diff == 0
    }

    public static func hexEncode(_ data: Data) -> String {
        data.map { String(format: "%02x", $0) }.joined()
    }

    public static func hexDecode(_ hex: String) -> Data? {
        let chars = Array(hex.utf8)
        guard chars.count % 2 == 0 else { return nil }
        var out = Data(capacity: chars.count / 2)
        var idx = 0
        while idx < chars.count {
            guard let hi = hexNibble(chars[idx]), let lo = hexNibble(chars[idx + 1]) else {
                return nil
            }
            out.append((hi << 4) | lo)
            idx += 2
        }
        return out
    }

    private static func hexNibble(_ byte: UInt8) -> UInt8? {
        switch byte {
        case 0x30 ... 0x39: byte - 0x30
        case 0x61 ... 0x66: byte - 0x61 + 10
        case 0x41 ... 0x46: byte - 0x41 + 10
        default: nil
        }
    }
}

/// Reads and updates `~/.ictrl/token.json` and `~/.ictrl/devices.json` with 100% `ictrl_rpc.py` compatibility.
public struct ICtrlTokenStore: Sendable {
    public let tokenFileURL: URL
    public let addressCacheURL: URL

    public init(
        tokenFileURL: URL = CollectorPaths.homeDirectory.appendingPathComponent(".ictrl/token.json"),
        addressCacheURL: URL = CollectorPaths.homeDirectory.appendingPathComponent(".ictrl/devices.json")
    ) {
        self.tokenFileURL = tokenFileURL
        self.addressCacheURL = addressCacheURL
    }

    public func allRecords() -> [String: ICtrlTokenRecord] {
        guard let data = try? Data(contentsOf: tokenFileURL),
              let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else {
            return [:]
        }
        var out: [String: ICtrlTokenRecord] = [:]
        for (name, raw) in dict {
            guard let entry = raw as? [String: Any],
                  let tok = entry["tok"] as? String,
                  let key = entry["key"] as? String
            else {
                continue
            }
            let rawAddrs = (entry["addresses"] as? [String]) ?? (entry["hosts"] as? [String]) ?? []
            let cleanedAddrs = rawAddrs.map { $0.hasPrefix("@") ? String($0.dropFirst()) : $0 }
            out[name] = ICtrlTokenRecord(
                tok: tok,
                keyHex: key,
                deviceID: entry["device_id"] as? String,
                deviceName: entry["device_name"] as? String,
                clientName: entry["client_name"] as? String,
                addresses: cleanedAddrs
            )
        }
        return out
    }

    public func lookup(host: String, deviceID: String?) -> ICtrlTokenRecord? {
        let records = allRecords()
        if let deviceID, !deviceID.isEmpty {
            if let rec = records["device:\(deviceID)"] { return rec }
            if let rec = records["nearby:\(deviceID)"] { return rec }
            if let rec = records[host] { return rec }
            // Match by prefix when scan reported an 8-char or full device ID.
            for (k, rec) in records where k.hasPrefix("device:") {
                let storedID = String(k.dropFirst("device:".count))
                if storedID.hasPrefix(deviceID) || deviceID.hasPrefix(storedID) {
                    return rec
                }
            }
        }
        if let rec = records[host] { return rec }
        if let cachedID = cachedDeviceID(forHost: host),
           let rec = records["device:\(cachedID)"]
        {
            return rec
        }
        return nil
    }

    public func cachedDeviceID(forHost host: String) -> String? {
        guard let data = try? Data(contentsOf: addressCacheURL),
              let dict = try? JSONSerialization.jsonObject(with: data) as? [String: String]
        else {
            return nil
        }
        return dict[host]
    }

    public func cacheDeviceID(_ deviceID: String, forHost host: String) {
        var dict: [String: String] = [:]
        if let data = try? Data(contentsOf: addressCacheURL),
           let existing = try? JSONSerialization.jsonObject(with: data) as? [String: String]
        {
            dict = existing
        }
        dict[host] = deviceID
        if let encoded = try? JSONSerialization.data(withJSONObject: dict, options: [.prettyPrinted, .sortedKeys]) {
            try? CollectorPaths.writePrivateAtomic(encoded, to: addressCacheURL)
        }
    }
}
