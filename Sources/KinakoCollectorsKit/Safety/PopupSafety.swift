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

    /// Evaluates security prompts during passive biometric wait:
    /// - Throws `.blocked(reason: "security_challenge")` immediately for ANY non-biometric prompt (including password/slider variants like "请输入登录密码").
    /// - Returns `true` if a passive biometric prompt is currently visible (caller must keep waiting without tapping).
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
        for text in texts {
            let lowered = text.lowercased()
            for token in allTokens where lowered.contains(token) {
                if passiveBiometricTokens.contains(token) {
                    sawBiometric = true
                } else {
                    throw ICtrlTransportError.blocked(
                        reason: "security_challenge",
                        message: "Hard stop on non-biometric security/password prompt matching '\(token)' during auth wait."
                    )
                }
            }
        }
        return sawBiometric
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
