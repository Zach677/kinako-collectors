import Foundation

/// Optional macOS local notifications (`osascript`) and Bark HTTP push alerts (never raises, never leaks credentials).
public enum CollectorNotifications {
    public static let ictrlStartURL = "ictrl://start"

    public typealias HTTPTransport = @Sendable (URLRequest) async throws -> (Data, URLResponse)

    public static func resolveBarkURL(
        _ config: NotificationsConfig,
        env: [String: String] = ProcessInfo.processInfo.environment
    ) -> URL? {
        let explicitURL = config.barkURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !explicitURL.isEmpty {
            return validatedHTTPURL(explicitURL)
        }
        let explicitFile = config.barkURLFile.trimmingCharacters(in: .whitespacesAndNewlines)
        if !explicitFile.isEmpty {
            guard let fromFile = resolveBarkURLFromFile(explicitFile) else { return nil }
            return validatedHTTPURL(fromFile)
        }
        guard let fromEnv = env["KINAKO_BARK_URL"]?.trimmingCharacters(in: .whitespacesAndNewlines),
              !fromEnv.isEmpty
        else {
            return nil
        }
        return validatedHTTPURL(fromEnv)
    }

    private static func validatedHTTPURL(_ text: String) -> URL? {
        guard let comps = URLComponents(string: text),
              let scheme = comps.scheme?.lowercased(),
              (scheme == "https" || scheme == "http"),
              let host = comps.host, !host.isEmpty,
              comps.user == nil, comps.password == nil,
              let url = comps.url
        else {
            return nil
        }
        if let port = comps.port, !(1 ... 65535).contains(port) {
            return nil
        }
        // Reject explicit malformed/out-of-range port tokens that URLComponents drops or misparses.
        if text.contains("://") {
            let afterScheme = text.components(separatedBy: "://").dropFirst().joined(separator: "://")
            let authority = afterScheme.split(separator: "/", maxSplits: 1).first.map(String.init) ?? ""
            if let colon = authority.lastIndex(of: ":"), !authority[colon...].contains("]") {
                let portStr = String(authority[authority.index(after: colon)...])
                guard let portNum = Int(portStr), (1 ... 65535).contains(portNum) else {
                    return nil
                }
            }
        }
        return url
    }

    private static func resolveBarkURLFromFile(_ path: String) -> String? {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let expanded = CollectorPaths.expandTilde(trimmed)
        guard let content = CollectorPaths.readRegularSmallFile(path: expanded) else { return nil }
        return content
            .split(separator: "\n")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first(where: { !$0.isEmpty })
    }

    @discardableResult
    public static func sendBark(
        _ config: NotificationsConfig,
        title: String,
        body: String,
        level: String? = nil,
        url: String? = nil,
        env: [String: String] = ProcessInfo.processInfo.environment,
        transport: HTTPTransport? = nil
    ) async -> Bool {
        guard let endpoint = resolveBarkURL(config, env: env) else { return false }
        var payload: [String: Any] = [
            "title": sanitizeMessage(title, maxLength: 100),
            "body": sanitizeMessage(body, maxLength: 280),
        ]
        let group = config.barkGroup.trimmingCharacters(in: .whitespacesAndNewlines)
        if !group.isEmpty { payload["group"] = group }
        if let level, !level.isEmpty { payload["level"] = level }
        if let url, !url.isEmpty { payload["url"] = url }

        guard let bodyData = try? JSONSerialization.data(withJSONObject: payload, options: [.withoutEscapingSlashes]) else {
            return false
        }
        var request = URLRequest(url: endpoint)
        request.httpMethod = "POST"
        request.setValue("application/json; charset=utf-8", forHTTPHeaderField: "Content-Type")
        request.setValue("kinako-collectors", forHTTPHeaderField: "User-Agent")
        request.httpBody = bodyData
        request.timeoutInterval = 10.0

        do {
            let (_, resp): (Data, URLResponse)
            if let transport {
                (_, resp) = try await transport(request)
            } else {
                let cfg = URLSessionConfiguration.ephemeral
                cfg.connectionProxyDictionary = [:]
                cfg.timeoutIntervalForRequest = 10.0
                let session = URLSession(configuration: cfg)
                (_, resp) = try await session.data(for: request)
            }
            if let http = resp as? HTTPURLResponse {
                return (200 ..< 300).contains(http.statusCode)
            }
            return true
        } catch {
            return false
        }
    }

    @discardableResult
    public static func notifyStarting(
        _ config: NotificationsConfig,
        collectorName: String,
        collectorType: String,
        unlockWaitSeconds: Double = 0.0,
        env: [String: String] = ProcessInfo.processInfo.environment,
        transport: HTTPTransport? = nil
    ) async -> Bool {
        guard config.barkOnStartTypes.contains(collectorType) else { return false }
        if collectorType == "ictrl_phone" {
            let body = unlockWaitSeconds > 0
                ? "\(collectorName): unlock iPhone within \(Int(unlockWaitSeconds.rounded()))s to read bills (Face ID may be needed for WeChat). Tap if iCTRL does not start."
                : "\(collectorName): starting phone bill capture (unlock iPhone and watch for WeChat Face ID)."
            return await sendBark(
                config,
                title: "Kinako Bill Capture",
                body: body,
                level: "timeSensitive",
                url: ictrlStartURL,
                env: env,
                transport: transport
            )
        }
        return await sendBark(
            config,
            title: "Kinako Collector Starting",
            body: "\(collectorName) (\(collectorType)) is starting.",
            env: env,
            transport: transport
        )
    }

    @discardableResult
    public static func notifySucceeded(
        _ config: NotificationsConfig,
        collectorName: String,
        collectorType: String,
        collected: Int,
        appended: Int,
        skipped: Int,
        elapsedSeconds: Double,
        env: [String: String] = ProcessInfo.processInfo.environment,
        transport: HTTPTransport? = nil
    ) async -> Bool {
        guard config.barkOnSuccessTypes.contains(collectorType) else { return false }
        let elapsed = String(format: "%.1fs", elapsedSeconds)
        return await sendBark(
            config,
            title: "Kinako Capture Complete",
            body: "\(collectorName): collected \(collected), appended \(appended), skipped \(skipped) in \(elapsed).",
            env: env,
            transport: transport
        )
    }

    @discardableResult
    public static func notifyFailed(
        _ config: NotificationsConfig,
        collectorName: String,
        collectorType: String,
        code: String,
        message: String,
        sendMacOSAlert: Bool = true,
        env: [String: String] = ProcessInfo.processInfo.environment,
        transport: HTTPTransport? = nil
    ) async -> (macosOK: Bool, barkOK: Bool) {
        let macOK = sendMacOSAlert ? sendMacOSNotification(collectorName: collectorName, code: code, message: message) : false
        guard config.barkOnFailure else { return (macOK, false) }
        let actionURL = (collectorType == "ictrl_phone" && (code == "device_locked" || code == "transport_failed" || code == "discovery_failed"))
            ? ictrlStartURL
            : nil
        let barkOK = await sendBark(
            config,
            title: "Kinako Collector Needs Attention",
            body: "\(collectorName) (\(code)): \(message)",
            level: "timeSensitive",
            url: actionURL,
            env: env,
            transport: transport
        )
        return (macOK, barkOK)
    }

    @discardableResult
    public static func sendMacOSNotification(collectorName: String, code: String, message: String) -> Bool {
        let title = sanitizeAppleScript("Kinako Collector (\(collectorName))")
        let body = sanitizeAppleScript("\(code): \(sanitizeMessage(message, maxLength: 160))")
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        proc.arguments = ["-e", "display notification \"\(body)\" with title \"\(title)\""]
        proc.standardOutput = Pipe()
        proc.standardError = Pipe()
        do {
            try proc.run()
            proc.waitUntilExit()
            return proc.terminationStatus == 0
        } catch {
            return false
        }
    }

    private static func sanitizeMessage(_ raw: String, maxLength: Int) -> String {
        let cleaned = raw
            .replacingOccurrences(of: "\r", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .split(whereSeparator: \.isWhitespace)
            .joined(separator: " ")
        if cleaned.count <= maxLength { return cleaned }
        return String(cleaned.prefix(maxLength - 1)) + "…"
    }

    private static func sanitizeAppleScript(_ raw: String) -> String {
        raw.replacingOccurrences(of: "\\", with: "\\\\")
            .replacingOccurrences(of: "\"", with: "\\\"")
    }
}
