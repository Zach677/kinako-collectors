import Darwin
import Foundation

/// Transport errors raised by `ICtrlTransport` and `LiveICtrlClient`.
public enum ICtrlTransportError: Error, Equatable, Sendable {
    case discoveryFailed(String)
    case deviceLocked(String)
    case transportFailed(String)
    case rpcError(code: Int?, message: String)
    case blocked(reason: String, message: String)
}

/// Abstract iCTRL client transport so all collector and popup flows are unit-testable with zero network.
public protocol ICtrlTransport: Sendable {
    func deviceInfo() async throws -> JSONValue
    func launchApp(bundleID: String) async throws -> JSONValue
    func pageSource(visibleOnly: Bool, maxChildren: Int, bundleID: String?) async throws -> JSONValue
    func screenText() async throws -> JSONValue
    func tap(x: Double, y: Double) async throws -> JSONValue
    func swipe(direction: String, distance: Int, x: Double, y: Double, velocity: String) async throws -> JSONValue
    func page(direction: String) async throws -> JSONValue
    func home() async throws -> JSONValue
    func screenshot(format: String, quality: Double, scale: Double) async throws -> Data
    func stopServer() async
}

/// Shared hard-stop guard for remote `blocked_by` responses.
public enum ICtrlBlockedGuard {
    private static let hardBlocked = Set([
        "captcha", "rate_limit", "security_challenge", "system_alert",
        "device_locked", "login_required", "account_locked",
    ])

    public static func check(_ payload: JSONValue) throws {
        if let raw = payload["blocked_by"]?.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines),
           !raw.isEmpty
        {
            let norm = raw.lowercased()
            if hardBlocked.contains(norm) {
                throw ICtrlTransportError.blocked(reason: norm, message: "Hard stop on \(norm); never bypass anti-bot or security challenges.")
            }
            throw ICtrlTransportError.blocked(reason: "blocked_by_remote", message: "Blocked by remote helper: \(raw)")
        }
        if payload["system_alert"]?.boolValue == true {
            throw ICtrlTransportError.blocked(reason: "system_alert", message: "Hard stop on system_alert; refusing to tap while a system alert is present.")
        }
    }
}

/// Native persistent-connection Swift `ictrl-v1` client (zero subprocess forks, bypasses system proxies on LAN/AWDL).
public actor LiveICtrlClient: ICtrlTransport {
    private static let ipv6BoundIF: Int32 = 125
    private static let soRecvAnyIF: Int32 = 0x1104

    private let tokenStore: ICtrlTokenStore
    private let session: URLSession
    private var activeHost: String
    private var activeDeviceID: String?
    private let nearbyID: String
    private let runnerDeviceUDID: String
    private let runnerBundleID: String
    private var rpcCounter: Int = 0
    private var useNCRelayForAWDL = false

    public init(
        host: String = "",
        nearbyID: String = "auto",
        runnerDeviceUDID: String = "",
        runnerBundleID: String = "",
        tokenStore: ICtrlTokenStore = ICtrlTokenStore(),
        timeoutSeconds: TimeInterval = 30.0
    ) {
        self.activeHost = host.trimmingCharacters(in: .whitespacesAndNewlines)
        self.nearbyID = nearbyID.trimmingCharacters(in: .whitespacesAndNewlines)
        self.runnerDeviceUDID = runnerDeviceUDID.trimmingCharacters(in: .whitespacesAndNewlines)
        self.runnerBundleID = runnerBundleID.trimmingCharacters(in: .whitespacesAndNewlines)
        self.tokenStore = tokenStore

        let cfg = URLSessionConfiguration.ephemeral
        // Bypass system proxies (such as Surge) so LAN iCTRL calls go directly over local Wi-Fi.
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = timeoutSeconds
        cfg.timeoutIntervalForResource = timeoutSeconds + 15.0
        cfg.httpMaximumConnectionsPerHost = 2
        self.session = URLSession(configuration: cfg)
    }

    /// Ensures the iCTRL server is reachable and unlocked, auto-launching via `devicectl` and waiting up to
    /// `unlockWaitSeconds` for the user to unlock the iPhone when configured.
    public func ensureUnlockedAndReady(unlockWaitSeconds: Double = 0.0) async throws -> JSONValue {
        let deadline = Date().addingTimeInterval(max(0.0, unlockWaitSeconds))
        var launched = false
        var lastError: Error = ICtrlTransportError.deviceLocked("Phone is locked or unreachable.")

        while true {
            do {
                let info = try await probeAndSelectEndpoint()
                try ICtrlBlockedGuard.check(info)
                if info["system"]?["screen_locked"]?.boolValue == false {
                    return info
                }
                lastError = ICtrlTransportError.deviceLocked("Phone screen is locked; unlock the iPhone to continue.")
            } catch let err as ICtrlTransportError {
                lastError = err
                if !launched, !runnerDeviceUDID.isEmpty, !runnerBundleID.isEmpty {
                    do {
                        try ICtrlDiscovery.launchRunnerViaDevicectl(deviceUDID: runnerDeviceUDID, bundleID: runnerBundleID)
                        launched = true
                        try await Task.sleep(for: .milliseconds(1200))
                        continue
                    } catch {
                        lastError = error
                    }
                }
            } catch {
                lastError = error
            }

            let remaining = deadline.timeIntervalSinceNow
            if remaining <= 0 {
                throw lastError
            }
            try await Task.sleep(for: .milliseconds(Int(min(2500.0, max(200.0, remaining * 1000.0)))))
        }
    }

    /// Discovers LAN/AWDL endpoints (LAN preferred) and probes `device_info`.
    public func probeAndSelectEndpoint(scanWaitSeconds: Double = 2.5) async throws -> JSONValue {
        if !activeHost.isEmpty {
            do {
                return try await deviceInfo()
            } catch {
                if nearbyID.isEmpty { throw error }
                activeHost = ""
            }
        }
        let discovered = ICtrlDiscovery.scan(waitSeconds: scanWaitSeconds, tokenStore: tokenStore) { dev in
            dev.channel == .lan && dev.paired
        }
        let candidates = try ICtrlDiscovery.selectEndpoints(from: discovered, nearbyID: nearbyID)
        guard !candidates.isEmpty else {
            throw ICtrlTransportError.discoveryFailed("No matching iCTRL device found on LAN or AWDL.")
        }
        var lastError: Error = ICtrlTransportError.discoveryFailed("Discovered iCTRL endpoints did not answer.")
        for cand in candidates {
            activeHost = cand.host
            activeDeviceID = cand.id.isEmpty ? nil : cand.id
            do {
                return try await deviceInfo()
            } catch {
                lastError = error
            }
        }
        activeHost = ""
        throw lastError
    }

    public func deviceInfo() async throws -> JSONValue {
        try await call("device_info", params: [:])
    }

    public func launchApp(bundleID: String) async throws -> JSONValue {
        try await call("launch_app", params: ["bundle_id": .string(bundleID)])
    }

    public func pageSource(visibleOnly: Bool = true, maxChildren: Int = 180, bundleID: String? = nil) async throws -> JSONValue {
        var params: [String: JSONValue] = [
            "visible_only": .bool(visibleOnly),
            "max_children": .int(Int64(maxChildren)),
        ]
        if let bundleID, !bundleID.isEmpty {
            params["bundle_id"] = .string(bundleID)
        }
        return try await call("page_source", params: params)
    }

    public func screenText() async throws -> JSONValue {
        try await call("screen_text", params: [:])
    }

    public func tap(x: Double, y: Double) async throws -> JSONValue {
        try await call("tap", params: ["x": .double(x), "y": .double(y)])
    }

    public func swipe(direction: String, distance: Int, x: Double, y: Double, velocity: String = "precise") async throws -> JSONValue {
        try await call("swipe", params: [
            "direction": .string(direction),
            "distance": .int(Int64(distance)),
            "x": .double(x),
            "y": .double(y),
            "velocity": .string(velocity),
        ])
    }

    public func page(direction: String = "down") async throws -> JSONValue {
        try await call("page", params: ["direction": .string(direction)])
    }

    public func home() async throws -> JSONValue {
        try await call("home", params: [:])
    }

    public func screenshot(format: String = "jpeg", quality: Double = 0.55, scale: Double = 1.5) async throws -> Data {
        var params: [String: JSONValue] = [
            "format": .string(format),
            "scale": .double(scale),
        ]
        if format == "jpeg" {
            params["quality"] = .double(quality)
        }
        let payload = try await call("screenshot", params: params)
        try ICtrlBlockedGuard.check(payload)
        guard let b64 = payload["data"]?.stringValue ?? payload["png_base64"]?.stringValue,
              let bytes = Data(base64Encoded: b64),
              !bytes.isEmpty
        else {
            throw ICtrlTransportError.transportFailed("iCTRL screenshot response missing image data")
        }
        return bytes
    }

    public func stopServer() async {
        _ = try? await call("config", params: ["stop_server": .bool(true)])
    }

    // MARK: - Native ictrl-v1 JSON-RPC Wire Call

    private func call(_ method: String, params: [String: JSONValue]) async throws -> JSONValue {
        guard !activeHost.isEmpty else {
            throw ICtrlTransportError.discoveryFailed("iCTRL host not resolved; call probeAndSelectEndpoint() first.")
        }
        let host = activeHost
        var did = activeDeviceID ?? tokenStore.cachedDeviceID(forHost: host)
        if did == nil {
            did = await fetchWhoamiDeviceID(host: host)
            if let did {
                activeDeviceID = did
                tokenStore.cacheDeviceID(did, forHost: host)
            }
        }

        for attempt in 0 ..< 2 {
            guard let record = tokenStore.lookup(host: host, deviceID: did) else {
                throw ICtrlTransportError.transportFailed("No paired iCTRL key found in ~/.ictrl/token.json for \(host)")
            }
            rpcCounter += 1
            let rpcReq: [String: Any] = [
                "jsonrpc": "2.0",
                "method": method,
                "params": JSONValue.object(params).toAny(),
                "id": rpcCounter,
            ]
            let bodyData = try JSONSerialization.data(withJSONObject: rpcReq, options: [.withoutEscapingSlashes])
            let (envelope, nonce, kMac) = try ICtrlCrypto.sealRequest(record: record, body: bodyData)
            let envBytes = try JSONSerialization.data(withJSONObject: envelope, options: [.withoutEscapingSlashes])

            let (status, respBytes, answeredDevice) = try await postHTTP(host: host, path: "/rpc", body: envBytes)
            if let answeredDevice, !answeredDevice.isEmpty, answeredDevice != did {
                did = answeredDevice
                activeDeviceID = answeredDevice
                tokenStore.cacheDeviceID(answeredDevice, forHost: host)
                if status == 401, attempt == 0 {
                    continue
                }
            }
            guard status == 200 else {
                let msg = String(data: respBytes, encoding: .utf8) ?? "HTTP \(status)"
                throw ICtrlTransportError.transportFailed("iCTRL \(method) HTTP \(status): \(msg.prefix(200))")
            }
            guard let respEnv = try JSONSerialization.jsonObject(with: respBytes) as? [String: Any] else {
                throw ICtrlTransportError.transportFailed("iCTRL \(method) returned non-object envelope")
            }
            let plaintext = try ICtrlCrypto.openResponse(record: record, envelope: respEnv, nonce: nonce, kMac: kMac)
            let decoded = try JSONValue.decode(from: plaintext)
            if let err = decoded["error"], err != .null {
                let code = err["code"]?.intValue
                let msg = err["message"]?.stringValue ?? "RPC error"
                throw ICtrlTransportError.rpcError(code: code, message: msg)
            }
            return decoded["result"] ?? .object([:])
        }
        throw ICtrlTransportError.transportFailed("iCTRL device changed identity repeatedly at \(host)")
    }

    private func fetchWhoamiDeviceID(host: String) async -> String? {
        guard !host.contains("%"), let url = URL(string: "http://\(host)/whoami") else {
            return nil
        }
        var req = URLRequest(url: url)
        req.timeoutInterval = 4.0
        guard let (data, resp) = try? await session.data(for: req),
              let http = resp as? HTTPURLResponse,
              http.statusCode == 200,
              let json = try? JSONValue.decode(from: data),
              let did = json["device_id"]?.stringValue,
              !did.isEmpty
        else {
            return nil
        }
        return did
    }

    private func postHTTP(host: String, path: String, body: Data) async throws -> (Int, Data, String?) {
        if host.contains("%") {
            return try postZonedIPv6HTTP(host: host, path: path, body: body)
        }
        guard let url = URL(string: "http://\(host)\(path)") else {
            throw ICtrlTransportError.transportFailed("Invalid iCTRL URL host: \(host)")
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.httpBody = body
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("keep-alive", forHTTPHeaderField: "Connection")
        let (data, response) = try await session.data(for: req)
        guard let http = response as? HTTPURLResponse else {
            throw ICtrlTransportError.transportFailed("Non-HTTP response from \(host)")
        }
        return (http.statusCode, data, http.value(forHTTPHeaderField: "X-ICTRL-Device"))
    }

    // MARK: - AWDL Zoned IPv6 Direct Socket + /usr/bin/nc Fallback

    private func postZonedIPv6HTTP(host: String, path: String, body: Data) throws -> (Int, Data, String?) {
        guard let parsed = Self.parseZonedHostPort(host) else {
            throw ICtrlTransportError.transportFailed("Malformed zoned IPv6 host: \(host)")
        }
        let requestText = "POST \(path) HTTP/1.1\r\nHost: \(host)\r\nContent-Type: application/json\r\nContent-Length: \(body.count)\r\nConnection: close\r\n\r\n"
        var wire = Data(requestText.utf8)
        wire.append(body)

        let rawResponse: Data
        if !useNCRelayForAWDL {
            do {
                rawResponse = try sendDirectAWDL(address: parsed.address, zone: parsed.zone, port: parsed.port, payload: wire)
            } catch let posixErr as NSError where [Int(EHOSTUNREACH), Int(ENETUNREACH), Int(EPERM), Int(EACCES)].contains(posixErr.code) {
                useNCRelayForAWDL = true
                rawResponse = try sendViaNCRelay(host: "\(parsed.address)%\(parsed.zone)", port: parsed.port, payload: wire)
            }
        } else {
            rawResponse = try sendViaNCRelay(host: "\(parsed.address)%\(parsed.zone)", port: parsed.port, payload: wire)
        }
        return try Self.parseRawHTTPResponse(rawResponse)
    }

    private func sendDirectAWDL(address: String, zone: String, port: UInt16, payload: Data) throws -> Data {
        let ifIndex = if_nametoindex(zone)
        guard ifIndex != 0 else {
            throw ICtrlTransportError.transportFailed("Unknown network interface: \(zone)")
        }
        let sock = socket(AF_INET6, SOCK_STREAM, 0)
        guard sock >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer { close(sock) }

        var idx = ifIndex
        setsockopt(sock, IPPROTO_IPV6, Self.ipv6BoundIF, &idx, socklen_t(MemoryLayout<UInt32>.size))
        var one: Int32 = 1
        setsockopt(sock, SOL_SOCKET, Self.soRecvAnyIF, &one, socklen_t(MemoryLayout<Int32>.size))
        var tv = timeval(tv_sec: 15, tv_usec: 0)
        setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        var sin6 = sockaddr_in6()
        sin6.sin6_len = UInt8(MemoryLayout<sockaddr_in6>.size)
        sin6.sin6_family = sa_family_t(AF_INET6)
        sin6.sin6_port = port.bigEndian
        sin6.sin6_scope_id = ifIndex
        guard inet_pton(AF_INET6, address, &sin6.sin6_addr) == 1 else {
            throw ICtrlTransportError.transportFailed("Invalid IPv6 address: \(address)")
        }
        let connRes = withUnsafePointer(to: &sin6) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                connect(sock, sa, socklen_t(MemoryLayout<sockaddr_in6>.size))
            }
        }
        guard connRes == 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }

        try payload.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var sent = 0
            while sent < raw.count {
                let n = send(sock, base.advanced(by: sent), raw.count - sent, 0)
                if n <= 0 { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
                sent += n
            }
        }
        var resp = Data()
        var buf = [UInt8](repeating: 0, count: 16384)
        while true {
            let n = recv(sock, &buf, buf.count, 0)
            if n > 0 {
                resp.append(buf, count: n)
            } else if n == 0 {
                break
            } else {
                if errno == EINTR { continue }
                throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
            }
        }
        return resp
    }

    private func sendViaNCRelay(host: String, port: UInt16, payload: Data) throws -> Data {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/nc")
        proc.arguments = ["-6", "-A", "-G", "15", "-w", "15", host, String(port)]
        let inPipe = Pipe()
        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = errPipe
        try proc.run()

        final class DataBox: @unchecked Sendable { var data = Data() }
        let outBox = DataBox()
        let errBox = DataBox()
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            outBox.data = outPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            errBox.data = errPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }

        inPipe.fileHandleForWriting.write(payload)
        try? inPipe.fileHandleForWriting.close()
        proc.waitUntilExit()
        group.wait()

        guard proc.terminationStatus == 0 else {
            let errText = String(data: errBox.data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            throw ICtrlTransportError.transportFailed("AWDL nc relay failed (\(proc.terminationStatus)): \(errText)")
        }
        return outBox.data
    }

    private static func parseZonedHostPort(_ raw: String) -> (address: String, zone: String, port: UInt16)? {
        guard raw.hasPrefix("["),
              let closeIdx = raw.firstIndex(of: "]"),
              let colonAfter = raw.index(closeIdx, offsetBy: 1, limitedBy: raw.endIndex),
              colonAfter < raw.endIndex,
              raw[colonAfter] == ":"
        else {
            return nil
        }
        let inside = String(raw[raw.index(after: raw.startIndex) ..< closeIdx])
        let portStr = String(raw[raw.index(after: colonAfter)...])
        guard let pct = inside.firstIndex(of: "%"),
              let port = UInt16(portStr)
        else {
            return nil
        }
        return (String(inside[..<pct]), String(inside[inside.index(after: pct)...]), port)
    }

    static func parseRawHTTPResponse(_ data: Data) throws -> (Int, Data, String?) {
        let sep = Data("\r\n\r\n".utf8)
        guard let range = data.range(of: sep) else {
            throw ICtrlTransportError.transportFailed("Incomplete HTTP response over AWDL")
        }
        let headerText = String(decoding: data[..<range.lowerBound], as: UTF8.self)
        let rawBody = Data(data[range.upperBound...])
        let lines = headerText.split(separator: "\r\n", omittingEmptySubsequences: false)
        guard let statusLine = lines.first else {
            throw ICtrlTransportError.transportFailed("Missing HTTP status line")
        }
        let statusParts = statusLine.split(separator: " ")
        guard statusParts.count >= 2, let status = Int(statusParts[1]) else {
            throw ICtrlTransportError.transportFailed("Malformed HTTP status line: \(statusLine)")
        }
        var deviceHeader: String?
        var transferEncoding: String?
        var contentLength: Int?
        for line in lines.dropFirst() {
            if let colon = line.firstIndex(of: ":") {
                let k = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
                let v = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
                if k == "x-ictrl-device" {
                    deviceHeader = v
                } else if k == "transfer-encoding" {
                    transferEncoding = v.lowercased()
                } else if k == "content-length" {
                    guard let len = Int(v), len >= 0 else {
                        throw ICtrlTransportError.transportFailed("Invalid Content-Length header: \(v)")
                    }
                    contentLength = len
                }
            }
        }
        let decodedBody: Data
        if let te = transferEncoding {
            guard te == "chunked" else {
                throw ICtrlTransportError.transportFailed("Unsupported Transfer-Encoding over AWDL: \(te)")
            }
            decodedBody = try decodeChunkedBody(rawBody)
        } else if let expectedLen = contentLength {
            guard rawBody.count >= expectedLen else {
                throw ICtrlTransportError.transportFailed("Truncated HTTP body over AWDL: got \(rawBody.count), expected \(expectedLen)")
            }
            decodedBody = Data(rawBody.prefix(expectedLen))
        } else {
            decodedBody = rawBody
        }
        return (status, decodedBody, deviceHeader)
    }

    private static func decodeChunkedBody(_ raw: Data) throws -> Data {
        let crlf = Data("\r\n".utf8)
        var out = Data()
        var pos = raw.startIndex
        while true {
            guard let lineEnd = raw.range(of: crlf, in: pos ..< raw.endIndex) else {
                throw ICtrlTransportError.transportFailed("Malformed chunked HTTP body (missing size CRLF)")
            }
            let sizeToken = String(decoding: raw[pos ..< lineEnd.lowerBound], as: UTF8.self)
                .split(separator: ";", maxSplits: 1).first
                .map { $0.trimmingCharacters(in: .whitespaces) } ?? ""
            guard let chunkSize = Int(sizeToken, radix: 16), chunkSize >= 0 else {
                throw ICtrlTransportError.transportFailed("Invalid chunk size in HTTP body: \(sizeToken)")
            }
            pos = lineEnd.upperBound
            if chunkSize == 0 {
                // Consume zero or more optional trailer header lines until an empty CRLF terminates the body.
                while true {
                    guard let trailerEnd = raw.range(of: crlf, in: pos ..< raw.endIndex) else {
                        throw ICtrlTransportError.transportFailed("Truncated chunked trailer or terminating CRLF in HTTP body")
                    }
                    if trailerEnd.lowerBound == pos {
                        return out
                    }
                    pos = trailerEnd.upperBound
                }
            }
            guard chunkSize <= raw.endIndex - pos,
                  pos + chunkSize + 2 <= raw.endIndex
            else {
                throw ICtrlTransportError.transportFailed("Truncated chunk payload in HTTP body")
            }
            out.append(raw[pos ..< (pos + chunkSize)])
            pos += chunkSize
            guard raw[pos] == 0x0D, raw[pos + 1] == 0x0A else {
                throw ICtrlTransportError.transportFailed("Missing CRLF after chunk payload")
            }
            pos += 2
        }
    }
}
