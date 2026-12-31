import Foundation

/// Zero-blind-tap physical safety guards shared across all 4 popup-dismissal layers.
public enum PopupSafety {
    public static let minForbiddenClearance: Double = 24.0
    public static let maxPreTapShift: Double = 2.0
    public static let minCloseIconSize: Double = 16.0
    public static let maxCloseIconSize: Double = 56.0
    public static let minAspectRatio: Double = 0.5
    public static let maxAspectRatio: Double = 2.0

    public static let safeDismissExact: Set<String> = Set([
        "关闭", "取消", "跳过", "跳过广告", "暂不", "暂不需要", "稍后再说", "以后再说",
        "下次再说", "不再提示", "知道了", "我知道了", "残忍拒绝",
        "dismiss", "close", "not now", "cancel", "skip",
    ])

    public static let forbiddenActionTokens: [String] = [
        "立即领取", "领取", "确认支付", "去支付", "付款", "开通",
        "同意并开通", "立即开通", "确认", "先享后付", "免密", "刷脸",
        "去转入", "立即转入", "立即购买", "立即升级",
        "pay", "confirm", "claim", "allow", "buy", "upgrade", "submit",
    ]

    public static let hardStopSecurityTokens: [String] = [
        "验证码", "图形验证码", "安全验证", "安全校验", "滑块验证", "拖动滑块",
        "拼图验证", "图形验证", "人脸验证", "刷脸验证", "面容id", "面容 id",
        "指纹验证", "输入密码", "请输入密码", "支付密码",
        "确认付款", "立即支付", "确认支付", "身份验证",
        "captcha", "verification code", "security verification", "security check",
        "enter passcode", "passcode", "enter password", "face id", "touch id", "confirm payment",
    ]

    /// Tokens shown strictly by iOS/WeChat passive Face ID / Touch ID prompts when `auth_wait_seconds > 0`.
    /// Non-biometric prompts (CAPTCHA, slider, password entry, payment confirmation) ALWAYS hard-stop even during passive wait.
    public static let passiveBiometricTokens: Set<String> = [
        "面容id", "面容 id", "面容", "face id", "touch id", "指纹验证", "刷脸验证", "人脸验证",
    ]

    public static let overlaySecurityTokens: [String] = ["滑块", "密码", "面容"]

    public static let iconOnlyCloseLabels: Set<String> = [
        "", "×", "✕", "✖", "x", "close", "icon_close", "ic_close", "btn_close", "close_icon", "关闭图标",
    ]

    public static func isForbiddenLabel(_ raw: String) -> Bool {
        let lowered = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lowered.isEmpty else { return false }
        return forbiddenActionTokens.contains { lowered.contains($0) }
    }

    public static func isSafeDismissLabel(_ raw: String) -> Bool {
        let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty, !isForbiddenLabel(cleaned) else { return false }
        return safeDismissExact.contains(cleaned.lowercased())
    }

    public static func detectSecurityChallenge(in texts: [String], inOverlay: Bool) -> String? {
        let tokens = inOverlay ? (hardStopSecurityTokens + overlaySecurityTokens) : hardStopSecurityTokens
        for text in texts {
            let lowered = text.lowercased()
            for token in tokens where lowered.contains(token) {
                return token
            }
        }
        return nil
    }

    /// Non-biometric prompts that ALWAYS hard-stop even if biometric text appears alongside them.
    public static let unconditionalHardStopTokens: Set<String> = [
        "验证码", "图形验证码", "安全验证", "安全校验", "滑块验证", "拖动滑块", "滑块",
        "拼图验证", "图形验证", "确认付款", "立即支付", "确认支付",
        "captcha", "verification code", "security verification", "security check", "confirm payment",
    ]

    /// Evaluates security prompts during passive biometric wait:
    /// - Always throws `.blocked(reason: "security_challenge")` on CAPTCHA/slider/payment-confirmation prompts.
    /// - Returns `true` (wait passively, zero taps) when a Face ID / Touch ID prompt is visible, even if the same
    ///   lock screen also shows a fallback button such as "验证支付密码" or "使用支付密码".
    /// - Throws `.blocked(reason: "security_challenge")` on standalone password prompts (e.g. "请输入登录密码")
    ///   when no biometric prompt is present.
    /// - Returns `false` when the screen is clear of all auth/security prompts.
    public static func checkPassiveBiometricOrThrow(
        nodes: [AccessibilityNode],
        ocrItems: [OCRItem],
        rawSource: String = ""
    ) throws -> Bool {
        var texts: [String] = []
        if !rawSource.isEmpty { texts.append(rawSource) }
        texts.append(contentsOf: nodes.map(\.label))
        texts.append(contentsOf: ocrItems.map(\.label))

        let allTokens = hardStopSecurityTokens + overlaySecurityTokens
        var sawBiometric = false
        var firstFallbackToken: String?
        for text in texts {
            let lowered = text.lowercased()
            for token in allTokens where lowered.contains(token) {
                if unconditionalHardStopTokens.contains(token) {
                    throw ICtrlTransportError.blocked(
                        reason: "security_challenge",
                        message: "Hard stop on non-biometric security/payment prompt matching '\(token)' during auth wait."
                    )
                } else if passiveBiometricTokens.contains(token) {
                    sawBiometric = true
                } else if firstFallbackToken == nil {
                    firstFallbackToken = token
                }
            }
        }
        if sawBiometric {
            return true
        }
        if let firstFallbackToken {
            throw ICtrlTransportError.blocked(
                reason: "security_challenge",
                message: "Hard stop on non-biometric security/password prompt matching '\(firstFallbackToken)' during auth wait."
            )
        }
        return false
    }

    public static func checkSecurityOrThrow(
        nodes: [AccessibilityNode],
        ocrItems: [OCRItem],
        rawSource: String = "",
        inOverlay: Bool
    ) throws {
        var texts: [String] = []
        if !rawSource.isEmpty { texts.append(rawSource) }
        texts.append(contentsOf: nodes.map(\.label))
        texts.append(contentsOf: ocrItems.map(\.label))
        if let hit = detectSecurityChallenge(in: texts, inOverlay: inOverlay) {
            throw ICtrlTransportError.blocked(
                reason: "security_challenge",
                message: "Hard stop on security/auth/payment prompt matching '\(hit)'; refusing automated tap."
            )
        }
    }

    public static func forbiddenFrames(
        nodes: [AccessibilityNode],
        ocrItems: [OCRItem]
    ) -> [(String, PointRect)] {
        var out: [(String, PointRect)] = []
        for node in nodes where isForbiddenLabel(node.label) {
            out.append((node.label, node.frame))
        }
        for item in ocrItems where isForbiddenLabel(item.label) {
            out.append((item.label, item.boundingBox))
        }
        return out
    }

    public static func passesFrameSafety(
        _ frame: PointRect,
        screen: ScreenSize,
        forbiddenFrames: [(String, PointRect)]
    ) -> Bool {
        guard frame.x >= 0.0, frame.right <= screen.width else { return false }
        guard frame.y >= screen.topSystemBarHeight,
              frame.bottom <= (screen.height - screen.bottomSystemBarHeight)
        else {
            return false
        }
        for (_, bad) in forbiddenFrames where frame.edgeDistance(to: bad) < minForbiddenClearance {
            return false
        }
        return true
    }

    public static func passesPointSafety(
        x: Double,
        y: Double,
        screen: ScreenSize,
        forbiddenFrames: [(String, PointRect)]
    ) -> Bool {
        guard x >= 0.0, x <= screen.width else { return false }
        guard y >= screen.topSystemBarHeight,
              y <= (screen.height - screen.bottomSystemBarHeight)
        else {
            return false
        }
        for (_, bad) in forbiddenFrames where bad.pointDistance(x: x, y: y) < minForbiddenClearance {
            return false
        }
        return true
    }

    private static let springboardBannerMarkers: [String] = [
        "notificationshortlook", "ncnotification", "notificationbanner", "bannercontent", "bannerwindow",
    ]
    private static let nonBannerTypes: Set<String> = [
        "Application", "Window", "StatusBar", "NavigationBar",
    ]

    /// Detects an active top notification banner (either an iOS SpringBoard push banner or an in-app
    /// floating message banner such as WeChat's top banner) that could hijack a tap in the top bar zone.
    public static func hasTopNotificationBanner(
        springboardSource: String,
        appSource: String,
        target: PointRect,
        screen: ScreenSize
    ) -> Bool {
        let sbLower = springboardSource.lowercased()
        if springboardBannerMarkers.contains(where: { sbLower.contains($0) }) {
            return true
        }
        if !springboardSource.isEmpty {
            let sbNodes = ScreenGeometry.parseSourceNodes(springboardSource, includeUnlabeled: true)
            for node in sbNodes where !nonBannerTypes.contains(node.type) {
                let f = node.frame
                if f.width >= screen.width * 0.65,
                   f.height >= 54.0, f.height <= 185.0,
                   f.y >= 4.0, f.y <= screen.height * 0.14,
                   f.bottom >= target.y
                {
                    return true
                }
            }
        }

        // Check in-app overlay windows (`windowIndex >= 2`) or full-width floating banner buttons overlapping `target`.
        guard !appSource.isEmpty else { return false }
        var windowIndex = 0
        for rawLine in appSource.split(separator: "\n", omittingEmptySubsequences: true) {
            let line = String(rawLine)
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("Window,") || trimmed == "Window" {
                windowIndex += 1
                continue
            }
            let lower = trimmed.lowercased()
            if lower.contains("notificationbanner") || lower.contains("messagebanner") || lower.contains("pushbanner") {
                return true
            }
            guard let node = ScreenGeometry.parseSourceNodes(line, includeUnlabeled: true).first,
                  !nonBannerTypes.contains(node.type)
            else {
                continue
            }
            let f = node.frame
            guard f != target,
                  f.width >= screen.width * 0.68,
                  f.height >= 52.0, f.height <= 180.0,
                  f.y >= 0.0, f.y <= screen.height * 0.14,
                  f.edgeDistance(to: target) <= 8.0
            else {
                continue
            }
            if windowIndex >= 2 {
                return true
            }
            if (node.type == "Button" || node.type == "Cell"),
               f.width >= screen.width * 0.75,
               f.height >= 56.0, f.height <= 160.0,
               !node.label.isEmpty
            {
                return true
            }
        }
        return false
    }
}

/// Hard per-run cap on VLM-assisted popup taps.
public actor VisualTapBudget {
    public let maxTaps: Int
    private var used: Int = 0

    public init(maxTaps: Int = 2) {
        self.maxTaps = min(max(maxTaps, 0), 4)
    }

    public var remaining: Int {
        max(0, maxTaps - used)
    }

    public func tryConsume() -> Bool {
        guard used < maxTaps else { return false }
        used += 1
        return true
    }
}
