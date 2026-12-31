import Darwin
import dnssd
import Foundation

/// One discovered iCTRL endpoint advertised via `_ictrl._tcp` over LAN or Apple AWDL peer-to-peer Wi-Fi.
public struct DiscoveredICtrlDevice: Equatable, Sendable {
    public enum Channel: String, Equatable, Sendable {
        case lan
        case awdl
    }

    public let name: String
    public let id: String
    public let host: String
    public let channel: Channel
    public let paired: Bool

    public init(name: String, id: String, host: String, channel: Channel, paired: Bool = false) {
        self.name = name
        self.id = id
        self.host = host
        self.channel = channel
        self.paired = paired
    }
}

/// Native macOS Bonjour/AWDL `_ictrl._tcp` discovery and `devicectl` runner lifecycle helper.
public enum ICtrlDiscovery {
    private static let dnssdFlags: DNSServiceFlags = DNSServiceFlags(kDNSServiceFlagsIncludeAWDL | kDNSServiceFlagsIncludeP2P)

    private final class PendingEntry {
        let name: String
        let interfaceIndex: UInt32
        let channel: DiscoveredICtrlDevice.Channel
        var id: String = ""
        var port: UInt16 = 0
        var resolvedHost: String?

        init(name: String, interfaceIndex: UInt32, channel: DiscoveredICtrlDevice.Channel) {
            self.name = name
            self.interfaceIndex = interfaceIndex
            self.channel = channel
        }
    }

    private final class ScanState {
        let awdlIndex: UInt32
        var refs: [DNSServiceRef] = []
        var entries: [PendingEntry] = []
        var resolveContexts: [ResolveContext] = []
        var discovered: [DiscoveredICtrlDevice] = []

        init(awdlIndex: UInt32) {
            self.awdlIndex = awdlIndex
        }
    }

    /// Discovers iCTRL devices advertising `_ictrl._tcp` on LAN and AWDL (`awdl0`).
    /// Results are deduplicated and sorted with LAN endpoints before AWDL endpoints.
    public static func scan(
        waitSeconds: Double = 3.0,
        tokenStore: ICtrlTokenStore = ICtrlTokenStore(),
        stopWhen: ((DiscoveredICtrlDevice) -> Bool)? = nil
    ) -> [DiscoveredICtrlDevice] {
        let awdlIndex = if_nametoindex("awdl0")
        let state = ScanState(awdlIndex: awdlIndex)
        let unmanagedState = Unmanaged.passRetained(state)
        defer {
            // Deallocate all DNSServiceRefs FIRST so no further C callbacks can fire, then drop owned contexts.
            for ref in state.refs {
                DNSServiceRefDeallocate(ref)
            }
            state.refs.removeAll()
            state.resolveContexts.removeAll()
            state.entries.removeAll()
            unmanagedState.release()
        }

        let browseCallback: DNSServiceBrowseReply = { _, flags, interfaceIndex, errorCode, serviceName, regtype, replyDomain, context in
            guard errorCode == kDNSServiceErr_NoError,
                  (flags & DNSServiceFlags(kDNSServiceFlagsAdd)) != 0,
                  let context,
                  let serviceName,
                  let regtype,
                  let replyDomain
            else {
                return
            }
            let st = Unmanaged<ScanState>.fromOpaque(context).takeUnretainedValue()
            let name = String(cString: serviceName)
            let channel: DiscoveredICtrlDevice.Channel = (st.awdlIndex != 0 && interfaceIndex == st.awdlIndex) ? .awdl : .lan
            let entry = PendingEntry(name: name, interfaceIndex: interfaceIndex, channel: channel)
            st.entries.append(entry)

            let rctx = ResolveContext(state: st, entry: entry)
            let ctxPtr = Unmanaged.passUnretained(rctx).toOpaque()
            var resolveRef: DNSServiceRef?
            let err = DNSServiceResolve(
                &resolveRef,
                ICtrlDiscovery.dnssdFlags,
                interfaceIndex,
                serviceName,
                regtype,
                replyDomain,
                ICtrlDiscovery.resolveCallback,
                ctxPtr
            )
            if err == kDNSServiceErr_NoError, let resolveRef {
                st.resolveContexts.append(rctx)
                st.refs.append(resolveRef)
            }
        }

        var browseRef: DNSServiceRef?
        let browseErr = DNSServiceBrowse(
            &browseRef,
            dnssdFlags,
            0,
            "_ictrl._tcp",
            nil,
            browseCallback,
            unmanagedState.toOpaque()
        )
        guard browseErr == kDNSServiceErr_NoError, let browseRef else {
            return []
        }
        state.refs.append(browseRef)

        let deadline = Date().addingTimeInterval(max(0.5, waitSeconds))
        while Date() < deadline {
            if let stopWhen, state.discovered.contains(where: stopWhen) {
                break
            }
            let currentRefs = state.refs
            var fds: [pollfd] = []
            fds.reserveCapacity(currentRefs.count)
            for ref in currentRefs {
                let fd = DNSServiceRefSockFD(ref)
                if fd >= 0 {
                    fds.append(pollfd(fd: fd, events: Int16(POLLIN), revents: 0))
                }
            }
            guard !fds.isEmpty else { break }
            let remainingMs = max(1, min(150, Int32(deadline.timeIntervalSinceNow * 1000)))
            let ready = fds.withUnsafeMutableBufferPointer { buf in
                poll(buf.baseAddress, nfds_t(buf.count), remainingMs)
            }
            if ready > 0 {
                for idx in 0 ..< fds.count where (fds[idx].revents & Int16(POLLIN)) != 0 {
                    _ = DNSServiceProcessResult(currentRefs[idx])
                }
            }
        }

        return deduplicate(state.discovered, tokenStore: tokenStore)
    }

    private final class ResolveContext {
        unowned let state: ScanState
        let entry: PendingEntry
        var didScheduleAddr = false
        init(state: ScanState, entry: PendingEntry) {
            self.state = state
            self.entry = entry
        }
    }

    private static let resolveCallback: DNSServiceResolveReply = { _, _, _, errorCode, _, hosttarget, port, txtLen, txtRecord, context in
        guard let context else { return }
        let rctx = Unmanaged<ResolveContext>.fromOpaque(context).takeUnretainedValue()
        guard errorCode == kDNSServiceErr_NoError,
              !rctx.didScheduleAddr,
              let hosttarget
        else {
            return
        }
        rctx.didScheduleAddr = true
        rctx.entry.port = UInt16(bigEndian: port)
        if let txtRecord, txtLen > 0 {
            let txt = parseTXTRecord(Data(bytes: txtRecord, count: Int(txtLen)))
            rctx.entry.id = txt["id"] ?? ""
        }
        let proto: DNSServiceProtocol = rctx.entry.channel == .awdl
            ? DNSServiceProtocol(kDNSServiceProtocol_IPv6)
            : DNSServiceProtocol(kDNSServiceProtocol_IPv4)
        var addrRef: DNSServiceRef?
        let err = DNSServiceGetAddrInfo(
            &addrRef,
            ICtrlDiscovery.dnssdFlags,
            rctx.entry.interfaceIndex,
            proto,
            hosttarget,
            ICtrlDiscovery.addrCallback,
            context
        )
        if err == kDNSServiceErr_NoError, let addrRef {
            rctx.state.refs.append(addrRef)
        }
    }

    private static let addrCallback: DNSServiceGetAddrInfoReply = { _, _, _, errorCode, _, address, _, context in
        guard errorCode == kDNSServiceErr_NoError,
              let context,
              let address
        else {
            return
        }
        let rctx = Unmanaged<ResolveContext>.fromOpaque(context).takeUnretainedValue()
        guard rctx.entry.resolvedHost == nil else { return }
        let family = address.pointee.sa_family
        if rctx.entry.channel == .awdl, family == sa_family_t(AF_INET6) {
            var sin6 = sockaddr_in6()
            memcpy(&sin6, address, MemoryLayout<sockaddr_in6>.size)
            var addrCopy = sin6.sin6_addr
            var buf = [CChar](repeating: 0, count: Int(INET6_ADDRSTRLEN))
            if inet_ntop(AF_INET6, &addrCopy, &buf, socklen_t(buf.count)) != nil {
                let ip = Self.decodeCStringBuffer(buf)
                let host = "[\(ip)%awdl0]:\(rctx.entry.port)"
                rctx.entry.resolvedHost = host
                rctx.state.discovered.append(
                    DiscoveredICtrlDevice(name: rctx.entry.name, id: rctx.entry.id, host: host, channel: .awdl)
                )
            }
        } else if rctx.entry.channel == .lan, family == sa_family_t(AF_INET) {
            var sin = sockaddr_in()
            memcpy(&sin, address, MemoryLayout<sockaddr_in>.size)
            var addrCopy = sin.sin_addr
            var buf = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
            if inet_ntop(AF_INET, &addrCopy, &buf, socklen_t(buf.count)) != nil {
                let ip = Self.decodeCStringBuffer(buf)
                guard !ip.hasPrefix("169.254.") else { return }
                let host = "\(ip):\(rctx.entry.port)"
                rctx.entry.resolvedHost = host
                rctx.state.discovered.append(
                    DiscoveredICtrlDevice(name: rctx.entry.name, id: rctx.entry.id, host: host, channel: .lan)
                )
            }
        }
    }

    private static func decodeCStringBuffer(_ buf: [CChar]) -> String {
        let bytes = buf.prefix(while: { $0 != 0 }).map { UInt8(bitPattern: $0) }
        return String(decoding: bytes, as: UTF8.self)
    }

    public static func parseTXTRecord(_ raw: Data) -> [String: String] {
        var out: [String: String] = [:]
        let bytes = [UInt8](raw)
        var i = 0
        while i < bytes.count {
            let n = Int(bytes[i])
            i += 1
            guard i + n <= bytes.count else { break }
            let slice = Data(bytes[i ..< (i + n)])
            if let entry = String(data: slice, encoding: .utf8) {
                if let eq = entry.firstIndex(of: "=") {
                    let key = String(entry[..<eq])
                    let val = String(entry[entry.index(after: eq)...])
                    out[key] = val
                } else {
                    out[entry] = ""
                }
            }
            i += n
        }
        return out
    }

    public static func deduplicate(
        _ devices: [DiscoveredICtrlDevice],
        tokenStore: ICtrlTokenStore
    ) -> [DiscoveredICtrlDevice] {
        var seen: Set<String> = []
        var unique: [DiscoveredICtrlDevice] = []
        for dev in devices {
            let key = "\(dev.id.isEmpty ? dev.name : dev.id)|\(dev.channel.rawValue)"
            guard seen.insert(key).inserted else { continue }
            let isPaired = tokenStore.lookup(host: dev.host, deviceID: dev.id.isEmpty ? nil : dev.id) != nil
            unique.append(DiscoveredICtrlDevice(name: dev.name, id: dev.id, host: dev.host, channel: dev.channel, paired: isPaired))
        }
        return unique.sorted { lhs, rhs in
            if lhs.name.lowercased() != rhs.name.lowercased() {
                return lhs.name.lowercased() < rhs.name.lowercased()
            }
            return lhs.channel == .lan && rhs.channel != .lan
        }
    }

    /// Selects ordered endpoints for `nearbyID` (`"auto"` picks the single paired device, LAN before AWDL).
    public static func selectEndpoints(
        from devices: [DiscoveredICtrlDevice],
        nearbyID: String
    ) throws -> [DiscoveredICtrlDevice] {
        let query = nearbyID.trimmingCharacters(in: .whitespacesAndNewlines)
        let matching: [DiscoveredICtrlDevice]
        if query.isEmpty || query.lowercased() == "auto" {
            let paired = devices.filter(\.paired)
            let pairedIDs = Set(paired.map { $0.id.isEmpty ? $0.name : $0.id })
            if pairedIDs.count == 1 {
                matching = paired
            } else if pairedIDs.count > 1 {
                throw ICtrlTransportError.discoveryFailed("Multiple paired iCTRL devices found; set nearby_id explicitly.")
            } else {
                let allIDs = Set(devices.map { $0.id.isEmpty ? $0.name : $0.id })
                matching = allIDs.count == 1 ? devices : []
            }
        } else {
            let q = query.lowercased()
            matching = devices.filter { dev in
                dev.name.lowercased() == q || (q.count >= 4 && dev.id.lowercased().hasPrefix(q))
            }
            let distinct = Set(matching.map { $0.id.lowercased() })
            if distinct.count > 1 {
                throw ICtrlTransportError.discoveryFailed("nearby_id '\(query)' matched multiple devices.")
            }
        }
        return matching.sorted { $0.channel == .lan && $1.channel != .lan }
    }

    /// Launches an already-installed iCTRL runner on a paired iPhone via macOS `devicectl`.
    public static func launchRunnerViaDevicectl(deviceUDID: String, bundleID: String) throws {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/xcrun")
        proc.arguments = ["devicectl", "device", "process", "launch", "--device", deviceUDID, bundleID]
        let stdout = Pipe()
        let stderr = Pipe()
        proc.standardOutput = stdout
        proc.standardError = stderr
        try proc.run()
        proc.waitUntilExit()
        if proc.terminationStatus == 0 {
            return
        }
        let errText = (
            (String(data: stderr.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? "")
                + " "
                + (String(data: stdout.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? "")
        ).lowercased()
        if errText.contains("locked") || errText.contains("passcode") || errText.contains("unlock") {
            throw ICtrlTransportError.deviceLocked("Phone is locked; unlock the device so devicectl can launch iCTRL.")
        }
        throw ICtrlTransportError.transportFailed("devicectl launch failed (exit \(proc.terminationStatus))")
    }
}
