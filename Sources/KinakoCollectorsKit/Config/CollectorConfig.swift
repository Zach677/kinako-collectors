import Darwin
import Foundation

/// Errors raised when loading or validating collector configuration.
public enum ConfigError: Error, Equatable, Sendable {
    case missingConfig(String)
    case invalidConfig(String)
}

/// Delivery destination configuration.
public struct DeliveryConfig: Equatable, Sendable {
    public enum Mode: String, Equatable, Sendable {
        case icloud
        case folder
        case git
    }

    public var mode: Mode
    public var eventsDir: String
    public var timeoutSeconds: Double
    public var remoteURL: String
    public var branch: String
    public var cacheDir: String
    public var statusDir: String

    public init(
        mode: Mode,
        eventsDir: String = "",
        timeoutSeconds: Double = 10.0,
        remoteURL: String = "",
        branch: String = "main",
        cacheDir: String = "",
        statusDir: String = ""
    ) {
        self.mode = mode
        self.eventsDir = eventsDir
        self.timeoutSeconds = timeoutSeconds
        self.remoteURL = remoteURL
        self.branch = branch
        self.cacheDir = cacheDir
        self.statusDir = statusDir
    }
}

/// Optional notification settings (macOS local alerts + optional Bark HTTP push).
public struct NotificationsConfig: Equatable, Sendable {
    public var barkURL: String
    public var barkURLFile: String
    public var barkGroup: String
    public var barkOnStartTypes: [String]
    public var barkOnSuccessTypes: [String]
    public var barkOnFailure: Bool

    public init(
        barkURL: String = "",
        barkURLFile: String = "",
        barkGroup: String = "Kinako",
        barkOnStartTypes: [String] = ["ictrl_phone"],
        barkOnSuccessTypes: [String] = ["ictrl_phone"],
        barkOnFailure: Bool = true
    ) {
        self.barkURL = barkURL
        self.barkURLFile = barkURLFile
        self.barkGroup = barkGroup
        self.barkOnStartTypes = barkOnStartTypes
        self.barkOnSuccessTypes = barkOnSuccessTypes
        self.barkOnFailure = barkOnFailure
    }
}

/// Optional Layer-3 VLM popup-dismissal adapter configuration (disabled by default for zero-cloud privacy).
public struct VisionConfig: Equatable, Sendable {
    public enum Provider: String, Equatable, Sendable {
        case disabled
        case openAICompatible = "openai_compatible"
        case gemini
    }

    public var provider: Provider
    public var baseURL: String
    public var model: String
    public var apiKey: String
    public var apiKeyEnv: String
    public var apiKeyFile: String
    public var maxVisualTapsPerRun: Int
    public var debugDir: String

    public init(
        provider: Provider = .disabled,
        baseURL: String = "",
        model: String = "",
        apiKey: String = "",
        apiKeyEnv: String = "",
        apiKeyFile: String = "",
        maxVisualTapsPerRun: Int = 2,
        debugDir: String = ""
    ) {
        self.provider = provider
        self.baseURL = baseURL
        self.model = model
        self.apiKey = apiKey
        self.apiKeyEnv = apiKeyEnv
        self.apiKeyFile = apiKeyFile
        self.maxVisualTapsPerRun = maxVisualTapsPerRun
        self.debugDir = debugDir
    }

    public func resolvedAPIKey(env: [String: String] = ProcessInfo.processInfo.environment) -> String? {
        let direct = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        if !direct.isEmpty { return direct }

        // If an explicit key file or env var was specified, honor ONLY that source (never fall back to unrelated provider keys).
        let explicitFile = apiKeyFile.trimmingCharacters(in: .whitespacesAndNewlines)
        if !explicitFile.isEmpty {
            let expanded = CollectorPaths.expandTilde(explicitFile)
            guard let text = CollectorPaths.readRegularSmallFile(path: expanded) else { return nil }
            return text.split(separator: "\n")
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .first(where: { !$0.isEmpty })
        }
        let explicitEnv = apiKeyEnv.trimmingCharacters(in: .whitespacesAndNewlines)
        if !explicitEnv.isEmpty {
            let value = env[explicitEnv]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return value.isEmpty ? nil : value
        }

        switch provider {
        case .gemini:
            let value = env["GEMINI_API_KEY"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return value.isEmpty ? nil : value
        case .openAICompatible:
            // Only auto-pick a vendor env var when base_url is truly omitted (default DeepSeek) or parses
            // via the exact same strict endpoint validator to an owned vendor host (never on malformed URLs).
            let rawBase = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
            if rawBase.isEmpty {
                let v = env["DEEPSEEK_API_KEY"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                return v.isEmpty ? nil : v
            }
            guard let validated = OpenAICompatibleVisionClient.validatedEndpointURL(rawBase),
                  let host = validated.host?.lowercased()
            else {
                return nil
            }
            if host == "api.deepseek.com" {
                let v = env["DEEPSEEK_API_KEY"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                return v.isEmpty ? nil : v
            }
            if host == "api.openai.com" {
                let v = env["OPENAI_API_KEY"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                return v.isEmpty ? nil : v
            }
            // Local loopback or custom endpoints require explicit api_key / api_key_file / api_key_env.
            return nil
        case .disabled:
            return nil
        }
    }
}

/// Declarative rule matching one bank SMS format in `chat.db`.
public struct BankSMSRule: Equatable, Sendable {
    public var name: String
    public var channel: String
    public var bodyRegex: String
    public var senderContains: [String]
    public var currency: String
    public var smsTradeNoPrefix: String
    public var paymentMethodTemplate: String
    public var defaultDirection: String
    public var inCues: [String]
    public var outCues: [String]

    public static let defaultInCues = ["收入", "入账", "退款", "转入", "收款", "存入", "credit", "deposit", "refund", "received"]
    public static let defaultOutCues = ["支出", "支取", "消费", "扣款", "转出", "汇出", "付款", "支付", "debit", "spent", "charged", "paid"]

    public init(
        name: String,
        channel: String,
        bodyRegex: String,
        senderContains: [String] = [],
        currency: String = "CNY",
        smsTradeNoPrefix: String = "sms-",
        paymentMethodTemplate: String = "",
        defaultDirection: String = "out",
        inCues: [String] = defaultInCues,
        outCues: [String] = defaultOutCues
    ) {
        self.name = name
        self.channel = channel
        self.bodyRegex = bodyRegex
        self.senderContains = senderContains
        self.currency = currency
        self.smsTradeNoPrefix = smsTradeNoPrefix
        self.paymentMethodTemplate = paymentMethodTemplate
        self.defaultDirection = defaultDirection
        self.inCues = inCues
        self.outCues = outCues
    }
}

/// Typed options for a `bank_sms` collector.
public struct BankSMSOptions: Equatable, Sendable {
    public var chatDBPath: String
    public var watermarkPath: String
    public var rules: [BankSMSRule]

    public init(chatDBPath: String, watermarkPath: String, rules: [BankSMSRule]) {
        self.chatDBPath = chatDBPath
        self.watermarkPath = watermarkPath
        self.rules = rules
    }
}

/// Typed options for an `ictrl_phone` collector.
public struct ICtrlPhoneOptions: Equatable, Sendable {
    public var apps: [String]
    public var host: String
    public var nearbyID: String
    public var runnerDeviceUDID: String
    public var runnerBundleID: String
    public var navigate: Bool
    public var pages: Int
    public var lookbackDays: Int
    public var readDetails: Bool
    public var readBalances: Bool
    public var knownCachePath: String
    public var unlockWaitSeconds: Double
    public var authWaitSeconds: Double
    public var stopServerAfterRun: Bool

    public init(
        apps: [String] = ["wechat", "alipay"],
        host: String = "",
        nearbyID: String = "auto",
        runnerDeviceUDID: String = "",
        runnerBundleID: String = "",
        navigate: Bool = true,
        pages: Int = 3,
        lookbackDays: Int = 2,
        readDetails: Bool = false,
        readBalances: Bool = false,
        knownCachePath: String = "",
        unlockWaitSeconds: Double = 0.0,
        authWaitSeconds: Double = 0.0,
        stopServerAfterRun: Bool = false
    ) {
        self.apps = apps
        self.host = host
        self.nearbyID = nearbyID
        self.runnerDeviceUDID = runnerDeviceUDID
        self.runnerBundleID = runnerBundleID
        self.navigate = navigate
        self.pages = pages
        self.lookbackDays = lookbackDays
        self.readDetails = readDetails
        self.readBalances = readBalances
        self.knownCachePath = knownCachePath
        self.unlockWaitSeconds = unlockWaitSeconds
        self.authWaitSeconds = authWaitSeconds
        self.stopServerAfterRun = stopServerAfterRun
    }
}

/// One configured collector entry in `config.json`.
public enum CollectorSpec: Equatable, Sendable {
    case bankSMS(name: String, enabled: Bool, options: BankSMSOptions)
    case ictrlPhone(name: String, enabled: Bool, options: ICtrlPhoneOptions)

    public var name: String {
        switch self {
        case let .bankSMS(name, _, _), let .ictrlPhone(name, _, _):
            name
        }
    }

    public var typeName: String {
        switch self {
        case .bankSMS: "bank_sms"
        case .ictrlPhone: "ictrl_phone"
        }
    }

    public var isEnabled: Bool {
        switch self {
        case let .bankSMS(_, enabled, _), let .ictrlPhone(_, enabled, _):
            enabled
        }
    }
}

/// Top-level `kinako-collect` configuration file (compatible with `version: 1` and `version: 2`).
public struct CollectorConfig: Equatable, Sendable {
    public var version: Int
    public var delivery: DeliveryConfig
    public var notifications: NotificationsConfig
    public var vision: VisionConfig
    public var collectors: [CollectorSpec]

    public init(
        version: Int = 1,
        delivery: DeliveryConfig,
        notifications: NotificationsConfig = NotificationsConfig(),
        vision: VisionConfig = VisionConfig(),
        collectors: [CollectorSpec] = []
    ) {
        self.version = version
        self.delivery = delivery
        self.notifications = notifications
        self.vision = vision
        self.collectors = collectors
    }

    public static func load(from url: URL) throws -> CollectorConfig {
        guard FileManager.default.fileExists(atPath: url.path) else {
            throw ConfigError.missingConfig("Config file not found: \(url.path)")
        }
        let data = try Data(contentsOf: url)
        return try decode(data: data)
    }

    public static func decode(data: Data) throws -> CollectorConfig {
        guard let root = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ConfigError.invalidConfig("Config root must be a JSON object")
        }
        let version = (root["version"] as? Int) ?? 1
        guard version == 1 || version == 2 else {
            throw ConfigError.invalidConfig("Unsupported config version: \(version)")
        }
        guard let deliveryObj = root["delivery"] as? [String: Any],
              let modeRaw = deliveryObj["mode"] as? String,
              let mode = DeliveryConfig.Mode(rawValue: modeRaw)
        else {
            throw ConfigError.invalidConfig("Missing or invalid delivery.mode")
        }
        let delivery = DeliveryConfig(
            mode: mode,
            eventsDir: (deliveryObj["events_dir"] as? String) ?? "",
            timeoutSeconds: (deliveryObj["timeout_seconds"] as? Double) ?? 10.0,
            remoteURL: (deliveryObj["remote_url"] as? String) ?? "",
            branch: (deliveryObj["branch"] as? String) ?? "main",
            cacheDir: (deliveryObj["cache_dir"] as? String) ?? "",
            statusDir: (deliveryObj["status_dir"] as? String) ?? ""
        )
        if mode == .git, delivery.remoteURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            throw ConfigError.invalidConfig("delivery.remote_url is required when delivery.mode == git")
        }
        if (mode == .icloud || mode == .folder), delivery.eventsDir.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            throw ConfigError.invalidConfig("delivery.events_dir is required for icloud/folder mode")
        }

        let notifObj = root["notifications"] as? [String: Any] ?? [:]
        let notifications = NotificationsConfig(
            barkURL: (notifObj["bark_url"] as? String) ?? "",
            barkURLFile: (notifObj["bark_url_file"] as? String) ?? "",
            barkGroup: (notifObj["bark_group"] as? String) ?? "Kinako",
            barkOnStartTypes: (notifObj["bark_on_start_types"] as? [String]) ?? ["ictrl_phone"],
            barkOnSuccessTypes: (notifObj["bark_on_success_types"] as? [String]) ?? ["ictrl_phone"],
            barkOnFailure: (notifObj["bark_on_failure"] as? Bool) ?? true
        )

        let visionObj = root["vision"] as? [String: Any] ?? [:]
        let providerRaw = (visionObj["provider"] as? String) ?? "disabled"
        let provider = VisionConfig.Provider(rawValue: providerRaw) ?? .disabled
        let vision = VisionConfig(
            provider: provider,
            baseURL: (visionObj["base_url"] as? String) ?? "",
            model: (visionObj["model"] as? String) ?? "",
            apiKey: (visionObj["api_key"] as? String) ?? "",
            apiKeyEnv: (visionObj["api_key_env"] as? String) ?? "",
            apiKeyFile: (visionObj["api_key_file"] as? String) ?? "",
            maxVisualTapsPerRun: min(max((visionObj["max_visual_taps_per_run"] as? Int) ?? 2, 0), 4),
            debugDir: (visionObj["debug_dir"] as? String) ?? ""
        )

        let rawCollectors = (root["collectors"] as? [[String: Any]]) ?? []
        var specs: [CollectorSpec] = []
        var seenNames: Set<String> = []
        for entry in rawCollectors {
            guard let rawName = entry["name"] as? String,
                  let type = entry["type"] as? String
            else {
                throw ConfigError.invalidConfig("Each collector requires name and type")
            }
            let name = try EventProtocol.validateCollectorName(rawName)
            guard seenNames.insert(name).inserted else {
                throw ConfigError.invalidConfig("Duplicate collector name: \(name)")
            }
            let enabled = (entry["enabled"] as? Bool) ?? true
            let opts = (entry["options"] as? [String: Any]) ?? [:]
            switch type {
            case "bank_sms":
                let rawRules = (opts["rules"] as? [[String: Any]]) ?? []
                let rules: [BankSMSRule] = try rawRules.map { r in
                    guard let rName = r["name"] as? String,
                          let rChannel = r["channel"] as? String,
                          let rRegex = r["body_regex"] as? String
                    else {
                        throw ConfigError.invalidConfig("bank_sms rule requires name, channel, body_regex")
                    }
                    return BankSMSRule(
                        name: rName,
                        channel: rChannel,
                        bodyRegex: rRegex,
                        senderContains: (r["sender_contains"] as? [String]) ?? [],
                        currency: (r["currency"] as? String) ?? "CNY",
                        smsTradeNoPrefix: (r["sms_trade_no_prefix"] as? String) ?? "sms-",
                        paymentMethodTemplate: (r["payment_method_template"] as? String) ?? "",
                        defaultDirection: (r["default_direction"] as? String) ?? "out",
                        inCues: (r["in_cues"] as? [String]) ?? BankSMSRule.defaultInCues,
                        outCues: (r["out_cues"] as? [String]) ?? BankSMSRule.defaultOutCues
                    )
                }
                let chatPath = (opts["chat_db_path"] as? String) ?? CollectorPaths.defaultChatDBPath
                let defaultWM = version >= 2
                    ? CollectorPaths.defaultStateDir.appendingPathComponent("\(name).watermark.json").path
                    : ""
                let wmPath = (opts["watermark_path"] as? String) ?? defaultWM
                specs.append(.bankSMS(name: name, enabled: enabled, options: BankSMSOptions(chatDBPath: chatPath, watermarkPath: wmPath, rules: rules)))
            case "ictrl_phone":
                let runnerUDID = (opts["runner_device_udid"] as? String) ?? ""
                let runnerBundle = (opts["runner_bundle_id"] as? String) ?? ""
                let isV2 = version >= 2
                let defaultStopServer = isV2 ? true : (!runnerUDID.isEmpty && !runnerBundle.isEmpty)
                let defaultKnownCache = isV2
                    ? CollectorPaths.defaultStateDir.appendingPathComponent("\(name).known.json").path
                    : ""
                let options = ICtrlPhoneOptions(
                    apps: (opts["apps"] as? [String]) ?? ["wechat", "alipay"],
                    host: (opts["host"] as? String) ?? "",
                    nearbyID: (opts["nearby_id"] as? String) ?? "auto",
                    runnerDeviceUDID: runnerUDID,
                    runnerBundleID: runnerBundle,
                    navigate: (opts["navigate"] as? Bool) ?? true,
                    pages: (opts["pages"] as? Int) ?? (isV2 ? 8 : 3),
                    lookbackDays: (opts["lookback_days"] as? Int) ?? 2,
                    readDetails: (opts["read_details"] as? Bool) ?? isV2,
                    readBalances: (opts["read_balances"] as? Bool) ?? isV2,
                    knownCachePath: (opts["known_cache_path"] as? String) ?? defaultKnownCache,
                    unlockWaitSeconds: Self.doubleValue(opts["unlock_wait_seconds"]) ?? (isV2 ? 180.0 : 0.0),
                    authWaitSeconds: Self.doubleValue(opts["auth_wait_seconds"]) ?? (isV2 ? 45.0 : 0.0),
                    stopServerAfterRun: (opts["stop_server_after_run"] as? Bool) ?? defaultStopServer
                )
                specs.append(.ictrlPhone(name: name, enabled: enabled, options: options))
            default:
                throw ConfigError.invalidConfig("Unsupported collector type: \(type)")
            }
        }
        return CollectorConfig(
            version: version,
            delivery: delivery,
            notifications: notifications,
            vision: vision,
            collectors: specs
        )
    }

    private static func doubleValue(_ raw: Any?) -> Double? {
        if let d = raw as? Double { return d }
        if let i = raw as? Int { return Double(i) }
        return nil
    }
}

/// Shared default filesystem paths and safe small-file helpers.
public enum CollectorPaths {
    public static var homeDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser
    }

    public static var defaultConfigURL: URL {
        homeDirectory.appendingPathComponent(".config/kinako-collectors/config.json")
    }

    public static var defaultStateDir: URL {
        homeDirectory.appendingPathComponent(".local/state/kinako-collectors")
    }

    public static var defaultDebugDir: URL {
        defaultStateDir.appendingPathComponent("debug")
    }

    public static var defaultGitCacheDir: URL {
        homeDirectory.appendingPathComponent(".cache/kinako-collectors/git")
    }

    public static var defaultChatDBPath: String {
        homeDirectory.appendingPathComponent("Library/Messages/chat.db").path
    }

    public static func expandTilde(_ path: String) -> String {
        if path == "~" { return homeDirectory.path }
        if path.hasPrefix("~/") {
            return homeDirectory.path + "/" + String(path.dropFirst(2))
        }
        return path
    }

    /// Reads a small UTF-8 secret file safely with `O_NOFOLLOW` and `<= maxBytes`.
    public static func readRegularSmallFile(path: String, maxBytes: Int = 4096) -> String? {
        let fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG,
              st.st_size >= 0,
              Int(st.st_size) <= maxBytes
        else {
            return nil
        }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while data.count <= maxBytes {
            let n = read(fd, &buffer, buffer.count)
            if n <= 0 { break }
            data.append(buffer, count: n)
        }
        guard data.count <= maxBytes else { return nil }
        return String(data: data, encoding: .utf8)
    }

    /// Writes `data` atomically with `0o600` permissions (never leaves partial files on crash).
    public static func writePrivateAtomic(_ data: Data, to url: URL) throws {
        let parent = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)
        let tmp = parent.appendingPathComponent(".\(url.lastPathComponent).\(UUID().uuidString).tmp")
        let fd = open(tmp.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        var wrote = false
        defer {
            close(fd)
            if !wrote { try? FileManager.default.removeItem(at: tmp) }
        }
        try data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var remaining = raw.count
            var offset = 0
            while remaining > 0 {
                let n = write(fd, base.advanced(by: offset), remaining)
                if n < 0 {
                    throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
                }
                remaining -= n
                offset += n
            }
        }
        fsync(fd)
        guard rename(tmp.path, url.path) == 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        wrote = true
    }
}
