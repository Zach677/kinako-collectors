import Foundation

/// High-speed, device-independent WeChat & Alipay phone collector using persistent `ictrl-v1` + 4-layer popup dismissal.
public struct ICtrlPhoneCollector: Sendable {
    public static let wechatBundleID = "com.tencent.xin"
    public static let alipayBundleID = "com.alipay.iphoneclient"
    static let backLabels: Set<String> = ["返回", "关闭", "Back"]
    static let detailMaxPagesFloor = 12

    public let collectorName: String
    public let options: ICtrlPhoneOptions
    public let transport: any ICtrlTransport
    public let visionClient: (any PopupVisionClient)?
    public let visualBudget: VisualTapBudget
    public let knownCache: KnownRowCache
    public let debugDir: URL?
    public let sleepHandler: @Sendable (UInt64) async throws -> Void

    public init(
        collectorName: String,
        options: ICtrlPhoneOptions,
        transport: any ICtrlTransport,
        visionClient: (any PopupVisionClient)? = nil,
        maxVisualTaps: Int = 2,
        knownCache: KnownRowCache? = nil,
        debugDir: URL? = CollectorPaths.defaultDebugDir,
        sleepHandler: @escaping @Sendable (UInt64) async throws -> Void = { ms in
            try await Task.sleep(for: .milliseconds(ms))
        }
    ) {
        self.collectorName = collectorName
        self.options = options
        self.transport = transport
        self.visionClient = visionClient
        self.visualBudget = VisualTapBudget(maxTaps: maxVisualTaps)
        if let knownCache {
            self.knownCache = knownCache
        } else {
            let path = options.knownCachePath.trimmingCharacters(in: .whitespacesAndNewlines)
            self.knownCache = KnownRowCache(url: path.isEmpty ? nil : URL(fileURLWithPath: CollectorPaths.expandTilde(path)))
        }
        self.debugDir = debugDir
        self.sleepHandler = sleepHandler
    }

    public func collect(referenceDate: Date = Date()) async throws -> [CapturedEvent] {
        let safeCollector = try EventProtocol.validateCollectorName(collectorName)
        guard options.navigate else {
            throw ICtrlTransportError.blocked(
                reason: "navigation_disabled",
                message: "Automated navigation is disabled by config (navigate: false); refusing to tap."
            )
        }
        let sourceFile = "events/\(safeCollector).jsonl"

        let info: JSONValue
        if let live = transport as? LiveICtrlClient {
            info = try await live.ensureUnlockedAndReady(unlockWaitSeconds: options.unlockWaitSeconds)
        } else {
            info = try await transport.deviceInfo()
            try ICtrlBlockedGuard.check(info)
            if info["system"]?["screen_locked"]?.boolValue != false {
                throw ICtrlTransportError.deviceLocked("Phone screen is locked; unlock before collecting.")
            }
        }
        let initialScreen = ScreenSize.detect(fromPageSource: nil, deviceInfo: info)
        Self.trace("ready screen=\(Int(initialScreen.width))x\(Int(initialScreen.height))")

        let today = CalendarDay.from(date: referenceDate)
        let since = today.addingDays(-max(1, options.lookbackDays))
        let tsStr = Self.localISOTimestamp(referenceDate)

        var events: [CapturedEvent] = []
        do {
            for app in options.apps {
                let appStart = Date()
                switch app.lowercased() {
                case "wechat":
                    let wechatEvents = try await collectWeChat(
                        initialScreen: initialScreen,
                        sourceFile: sourceFile,
                        today: today,
                        since: since,
                        timestamp: tsStr
                    )
                    Self.trace(String(format: "wechat done events=%d elapsed=%.1fs", wechatEvents.count, Date().timeIntervalSince(appStart)))
                    events.append(contentsOf: wechatEvents)
                case "alipay":
                    let alipayEvents = try await collectAlipay(
                        initialScreen: initialScreen,
                        sourceFile: sourceFile,
                        today: today,
                        since: since,
                        timestamp: tsStr
                    )
                    Self.trace(String(format: "alipay done events=%d elapsed=%.1fs", alipayEvents.count, Date().timeIntervalSince(appStart)))
                    events.append(contentsOf: alipayEvents)
                default:
                    continue
                }
            }
        } catch {
            _ = try? await transport.home()
            if options.stopServerAfterRun {
                await transport.stopServer()
            }
            throw error
        }

        _ = try? await transport.home()
        if options.stopServerAfterRun {
            await transport.stopServer()
        }
        return events
    }

    public func commitKnownCache() async throws {
        try await knownCache.commit()
    }

    // MARK: - WeChat Collection

    private func collectWeChat(
        initialScreen: ScreenSize,
        sourceFile: String,
        today: CalendarDay,
        since: CalendarDay,
        timestamp: String
    ) async throws -> [CapturedEvent] {
        let dismisser = makeDismisser(bundleID: Self.wechatBundleID)
        let (rootNodes, screen) = try await openRoot(bundleID: Self.wechatBundleID, rootTab: "我", initialScreen: initialScreen, dismisser: dismisser)
        guard let meBtn = ScreenGeometry.findNode(in: rootNodes, label: "我", type: "Button") else {
            throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "WeChat '我' tab not found.")
        }
        try await tapNode(meBtn)

        let (svcNodes, _, _) = try await waitFor(
            bundleID: Self.wechatBundleID,
            initialScreen: screen,
            dismisser: dismisser,
            label: "WeChat 支付与服务"
        ) { ns in
            ["支付与服务", "服务", "支付"].contains { ScreenGeometry.findNode(in: ns, label: $0, prefix: true) != nil }
        }
        guard let svcBtn = ["支付与服务", "服务", "支付"].compactMap({ ScreenGeometry.findNode(in: svcNodes, label: $0, prefix: true) }).first else {
            throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "WeChat 支付与服务 button not found.")
        }
        try await tapNode(svcBtn)

        // Passively wait for Face ID unlock (zero taps, never triggers password hard-stop during authWaitSeconds).
        let faceTries = options.authWaitSeconds > 0 ? max(16, Int(options.authWaitSeconds / 1.2) + 4) : 16
        let (walletEntryNodes, activeScreen, _) = try await waitFor(
            bundleID: Self.wechatBundleID,
            initialScreen: screen,
            dismisser: dismisser,
            tries: faceTries,
            basePauseMs: options.authWaitSeconds > 0 ? 900 : 120,
            maxPauseMs: options.authWaitSeconds > 0 ? 1200 : 300,
            label: "WeChat 钱包 (Face ID)",
            passiveAuthWait: options.authWaitSeconds > 0
        ) { ns in
            ScreenGeometry.findNode(in: ns, label: "钱包", prefix: true) != nil
        }
        guard let walletBtn = ScreenGeometry.findNode(in: walletEntryNodes, label: "钱包", prefix: true) else {
            throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "WeChat 钱包 button not found.")
        }
        try await tapNode(walletBtn)

        var (walletNodes, walletScreen, walletSource) = try await waitFor(
            bundleID: Self.wechatBundleID,
            initialScreen: activeScreen,
            dismisser: dismisser,
            label: "WeChat 钱包页"
        ) { ns in
            ScreenGeometry.findNode(in: ns, label: "账单", type: "Button") != nil
        }

        var events: [CapturedEvent] = []
        if options.readBalances {
            if let lqBal = walletNodes.first(where: {
                $0.label.hasPrefix("零钱") && !$0.label.hasPrefix("零钱通") && BillParsers.parseVoiceOverAmount($0.label) != nil
            }).flatMap({ BillParsers.parseVoiceOverAmount($0.label) }) {
                events.append(BillParsers.makeWalletSnapshot(channel: "wechat-wallet", timestamp: timestamp, balance: lqBal, sourceFile: sourceFile))
            }
            if let lqtBal = walletNodes.first(where: {
                $0.label.hasPrefix("零钱通") && BillParsers.parseVoiceOverAmount($0.label) != nil
            }).flatMap({ BillParsers.parseVoiceOverAmount($0.label) }) {
                events.append(BillParsers.makeWalletSnapshot(channel: "wechat-lingqiantong", timestamp: timestamp, balance: lqtBal, sourceFile: sourceFile))
            }
            let (lqtEvents, refreshedWallet, refreshedSource) = try await readWeChatLQTEarnings(
                walletNodes: walletNodes,
                walletSource: walletSource,
                screen: walletScreen,
                dismisser: dismisser,
                sourceFile: sourceFile,
                since: since,
                until: today
            )
            events.append(contentsOf: lqtEvents)
            walletNodes = refreshedWallet
            walletSource = refreshedSource
        }

        guard let billBtn = ScreenGeometry.findNode(in: walletNodes, label: "账单", type: "Button") else {
            throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "WeChat 账单 button not found.")
        }
        try await safeTapNode(billBtn, bundleID: Self.wechatBundleID, screen: walletScreen, currentSource: walletSource)

        let isList: @Sendable ([AccessibilityNode]) -> Bool = { ns in
            ns.contains { BillParsers.parseWeChatListRow($0.label, today: today) != nil }
        }
        var (nodes, listScreen, _) = try await waitFor(
            bundleID: Self.wechatBundleID,
            initialScreen: walletScreen,
            dismisser: dismisser,
            tries: 20,
            label: "WeChat 账单列表",
            predicate: isList
        )

        var tracker = ListTracker()
        var misses: [ListTracker.RowID: Int] = [:]
        var stagedFingerprintByEventID: [String: String] = [:]
        var pagesScrolled = 0
        var seenIDs = Set(events.map(\.id))
        var skippedKnownOnCurrentPage = 0
        var drilledOnCurrentPage = 0
        let maxPages = options.readDetails ? max(options.pages, Self.detailMaxPagesFloor) : max(1, options.pages)
        let minRowY = listScreen.topSystemBarHeight
        let maxRowBottom = listScreen.height - 6.0

        while true {
            let visibleRows: [(node: AccessibilityNode, row: WeChatListRow)] = nodes.compactMap { n in
                guard n.type == "Button",
                      n.frame.y >= minRowY,
                      n.frame.bottom <= maxRowBottom,
                      let row = BillParsers.parseWeChatListRow(n.label, today: today)
                else {
                    return nil
                }
                return (n, row)
            }
            tracker.read(visibleRows.map { ($0.row.key, $0.node.frame.y) })

            if let pending = visibleRows.first(where: { !tracker.isHandled(tracker.rowID(key: $0.row.key, y: $0.node.frame.y)) }) {
                let rid = tracker.rowID(key: pending.row.key, y: pending.node.frame.y)
                if pending.row.day < since || pending.row.day > today {
                    tracker.handled.append(rid)
                    continue
                }
                let fp = "wechat|\(pending.row.key)"
                let twins = visibleRows.filter { $0.row.key == pending.row.key }.count
                if options.readDetails, twins == 1, await knownCache.contains(fp) {
                    tracker.handled.append(rid)
                    skippedKnownOnCurrentPage += 1
                    continue
                }
                if !options.readDetails {
                    let ev = CapturedEvent(
                        channel: "wechat",
                        kind: "txn",
                        time: pending.row.minuteString,
                        amount: pending.row.amount,
                        currency: "CNY",
                        direction: pending.row.direction,
                        merchant: pending.row.title,
                        status: "success",
                        sourceFile: sourceFile
                    )
                    tracker.handled.append(rid)
                    if seenIDs.insert(ev.id).inserted { events.append(ev) }
                    continue
                }

                try await tapNode(pending.node)
                let detailEvent: CapturedEvent?
                do {
                    let (detailNodes, detailScreen, _) = try await waitFor(
                        bundleID: Self.wechatBundleID,
                        initialScreen: listScreen,
                        dismisser: dismisser,
                        tries: 14,
                        label: "WeChat 账单详情"
                    ) { BillParsers.wechatDetailReady($0) }
                    let fields = ScreenGeometry.pairDetailFields(in: detailNodes, screen: detailScreen)
                    detailEvent = BillParsers.parseWeChatDetailEvent(row: pending.row, fields: fields, sourceFile: sourceFile)
                } catch let err as ICtrlTransportError where Self.isHardStop(err) {
                    throw err
                } catch {
                    detailEvent = nil
                }

                let backSwipe = listScreen.backGestureSwipe
                _ = try await transport.swipe(direction: "right", distance: backSwipe.distance, x: backSwipe.x, y: backSwipe.y, velocity: "precise")
                (nodes, listScreen, _) = try await waitFor(
                    bundleID: Self.wechatBundleID,
                    initialScreen: listScreen,
                    dismisser: dismisser,
                    tries: 16,
                    label: "WeChat 账单列表",
                    predicate: isList
                )
                guard let ev = detailEvent else {
                    tracker.handled.append(rid)
                    continue
                }
                let claimResult = tracker.claim(eventID: ev.id, row: rid)
                if !claimResult.accepted {
                    if let revokedFP = stagedFingerprintByEventID.removeValue(forKey: ev.id) {
                        await knownCache.unstage(revokedFP)
                    }
                    events.removeAll { $0.id == ev.id }
                    seenIDs.remove(ev.id)
                    misses[rid, default: 0] += 1
                    if misses[rid, default: 0] >= 3 { tracker.handled.append(rid) }
                    continue
                }
                tracker.handled.append(rid)
                await knownCache.stage(fp)
                stagedFingerprintByEventID[ev.id] = fp
                drilledOnCurrentPage += 1
                if seenIDs.insert(ev.id).inserted { events.append(ev) }
                continue
            }

            // Early stop when we passed `since`, hit `maxPages`, OR an entire scrolled screen was already cached!
            if visibleRows.contains(where: { $0.row.day < since }) || pagesScrolled >= maxPages {
                break
            }
            if pagesScrolled >= 1, drilledOnCurrentPage == 0, skippedKnownOnCurrentPage >= 3 {
                break
            }
            let pageRes = try await transport.page(direction: "down")
            try ICtrlBlockedGuard.check(pageRes)
            pagesScrolled += 1
            skippedKnownOnCurrentPage = 0
            drilledOnCurrentPage = 0
            if pageRes["moved"]?.boolValue == false || pageRes["at_end"]?.boolValue == true {
                break
            }
            (nodes, listScreen, _) = try await waitFor(
                bundleID: Self.wechatBundleID,
                initialScreen: listScreen,
                dismisser: dismisser,
                tries: 14,
                label: "WeChat 账单下一页",
                predicate: isList
            )
        }
        return events
    }

    private func readWeChatLQTEarnings(
        walletNodes: [AccessibilityNode],
        walletSource: String,
        screen: ScreenSize,
        dismisser: PopupDismisser,
        sourceFile: String,
        since: CalendarDay,
        until: CalendarDay
    ) async throws -> ([CapturedEvent], [AccessibilityNode], String) {
        guard let lqtBtn = ScreenGeometry.findNode(in: walletNodes, label: "零钱通", prefix: true) else {
            return ([], walletNodes, walletSource)
        }
        try await tapNode(lqtBtn)
        var earnings: [CapturedEvent] = []
        do {
            let (lqtNodes, _, _) = try await waitFor(
                bundleID: Self.wechatBundleID,
                initialScreen: screen,
                dismisser: dismisser,
                tries: 10,
                label: "零钱通 资金明细"
            ) { ScreenGeometry.findNode(in: $0, label: "资金明细") != nil }
            if let detailBtn = ScreenGeometry.findNode(in: lqtNodes, label: "资金明细") {
                try await tapNode(detailBtn)
                try await sleepHandler(450)
                let detailNodes = try await readNodes(bundleID: Self.wechatBundleID, fallbackScreen: screen).nodes
                let ocrRaw = try await transport.screenText()
                try ICtrlBlockedGuard.check(ocrRaw)
                let ocrItems = ScreenGeometry.parseOCRItems(from: ocrRaw)
                try PopupSafety.checkSecurityOrThrow(nodes: detailNodes, ocrItems: ocrItems, inOverlay: false)
                earnings = BillParsers.parseLingQianTongEarnings(
                    nodes: detailNodes,
                    ocrItems: ocrItems,
                    sourceFile: sourceFile,
                    since: since,
                    until: until
                )
            }
        } catch let err as ICtrlTransportError where Self.isHardStop(err) {
            throw err
        } catch {
            earnings = []
        }
        // Prefer mid-screen left-edge swipe back (y = 52%) to completely avoid top notification banners;
        // only fall back to tapping top-bar 关闭/返回 (with top-banner guard) if the screen did not change.
        var lastSwipeSig = ""
        for _ in 0 ..< 6 {
            let res = try await readNodes(bundleID: Self.wechatBundleID, fallbackScreen: screen)
            if ScreenGeometry.findNode(in: res.nodes, label: "账单", type: "Button") != nil {
                return (earnings, res.nodes, res.rawSource)
            }
            let sig = Self.nodeSignature(res.nodes)
            if sig != lastSwipeSig {
                lastSwipeSig = sig
                let backSwipe = res.screen.backGestureSwipe
                let swipeRes = try await transport.swipe(
                    direction: "right",
                    distance: backSwipe.distance,
                    x: backSwipe.x,
                    y: backSwipe.y,
                    velocity: "precise"
                )
                try ICtrlBlockedGuard.check(swipeRes)
            } else if let back = ScreenGeometry.findNode(in: res.nodes, label: "关闭", type: "Button")
                ?? ScreenGeometry.findNode(in: res.nodes, label: "返回", type: "Button")
            {
                try await safeTapNode(back, bundleID: Self.wechatBundleID, screen: res.screen, currentSource: res.rawSource)
            }
            try await sleepHandler(280)
        }
        let (finalWallet, _, finalSource) = try await waitFor(
            bundleID: Self.wechatBundleID,
            initialScreen: screen,
            dismisser: dismisser,
            label: "WeChat 钱包"
        ) { ScreenGeometry.findNode(in: $0, label: "账单", type: "Button") != nil }
        return (earnings, finalWallet, finalSource)
    }

    // MARK: - Adaptive Low-Latency Driver Primitives

    func makeDismisser(bundleID: String) -> PopupDismisser {
        PopupDismisser(
            transport: transport,
            bundleID: bundleID,
            visionClient: visionClient,
            visualBudget: visualBudget,
            debugDir: debugDir,
            sleepHandler: sleepHandler
        )
    }

    static func isHardStop(_ err: ICtrlTransportError) -> Bool {
        switch err {
        case let .blocked(reason, _):
            return reason != "ui_not_settled"
        case .deviceLocked:
            return true
        case .discoveryFailed, .transportFailed, .rpcError:
            return false
        }
    }

    func readNodes(
        bundleID: String,
        fallbackScreen: ScreenSize,
        maxChildren: Int = 180,
        passiveAuthWait: Bool = false
    ) async throws -> (nodes: [AccessibilityNode], screen: ScreenSize, biometricPending: Bool, rawSource: String) {
        var lastSource = ""
        var lastBiometric = false
        for _ in 0 ..< 6 {
            let state = try await transport.pageSource(visibleOnly: true, maxChildren: maxChildren, bundleID: bundleID)
            try ICtrlBlockedGuard.check(state)
            let source = state["source"]?.stringValue ?? ""
            let nodes = ScreenGeometry.parseSourceNodes(source, includeUnlabeled: false)
            let biometricPending: Bool
            if passiveAuthWait {
                // Non-biometric prompts (CAPTCHA, password, payment) STILL hard-stop immediately;
                // only genuine Face ID / Touch ID holds passively without tapping.
                biometricPending = try PopupSafety.checkPassiveBiometricOrThrow(nodes: nodes, ocrItems: [], rawSource: source)
            } else {
                try PopupSafety.checkSecurityOrThrow(nodes: nodes, ocrItems: [], rawSource: source, inOverlay: false)
                biometricPending = false
            }
            lastSource = source
            lastBiometric = biometricPending
            let loading = state["loading"]?.boolValue == true || source.contains("加载中")
            if !loading {
                let detected = ScreenSize.detect(fromPageSource: source, deviceInfo: nil)
                return (nodes, detected == .fallback ? fallbackScreen : detected, biometricPending, source)
            }
            try await sleepHandler(150)
        }
        let detected = ScreenSize.detect(fromPageSource: lastSource, deviceInfo: nil)
        return (ScreenGeometry.parseSourceNodes(lastSource, includeUnlabeled: false), detected == .fallback ? fallbackScreen : detected, lastBiometric, lastSource)
    }

    func waitFor(
        bundleID: String,
        initialScreen: ScreenSize,
        dismisser: PopupDismisser,
        tries: Int = 16,
        basePauseMs: UInt64 = 90,
        maxPauseMs: UInt64 = 260,
        label: String,
        passiveAuthWait: Bool = false,
        predicate: @Sendable ([AccessibilityNode]) -> Bool
    ) async throws -> ([AccessibilityNode], ScreenSize, String) {
        var screen = initialScreen
        for attempt in 0 ..< max(1, tries) {
            let result = try await readNodes(bundleID: bundleID, fallbackScreen: screen, passiveAuthWait: passiveAuthWait)
            screen = result.screen
            // Never declare the target page ready or tap while a biometric prompt is still on screen.
            if !result.biometricPending, predicate(result.nodes) {
                return (result.nodes, screen, result.rawSource)
            }
            if !passiveAuthWait, (attempt == 2 || attempt == 6) {
                _ = try await dismisser.dismissVisiblePopup(screen: screen, contextLabel: label)
            }
            try await sleepHandler(adaptiveDelayMs(attempt: attempt, base: basePauseMs, cap: maxPauseMs))
        }
        throw ICtrlTransportError.blocked(reason: "ui_not_settled", message: "Timed out waiting for \(label).")
    }

    func openRoot(
        bundleID: String,
        rootTab: String,
        initialScreen: ScreenSize,
        dismisser: PopupDismisser
    ) async throws -> ([AccessibilityNode], ScreenSize) {
        let launchRes = try await transport.launchApp(bundleID: bundleID)
        try ICtrlBlockedGuard.check(launchRes)
        // Allow iOS time to transition the app to foreground before calling page_source (prevents -32004 race).
        try await sleepHandler(400)
        var screen = initialScreen
        var stuckWithoutBack = 0
        var foregroundRetries = 0
        var lastSwipeSig = ""
        for attempt in 0 ..< 20 {
            let ns: [AccessibilityNode]
            let activeScreen: ScreenSize
            let rawSource: String
            do {
                let res = try await readNodes(bundleID: bundleID, fallbackScreen: screen)
                ns = res.nodes
                activeScreen = res.screen
                rawSource = res.rawSource
            } catch let ICtrlTransportError.rpcError(code, _) where code == -32004 && foregroundRetries < 3 {
                foregroundRetries += 1
                let relaunch = try await transport.launchApp(bundleID: bundleID)
                try ICtrlBlockedGuard.check(relaunch)
                try await sleepHandler(500)
                continue
            }
            screen = activeScreen
            if ScreenGeometry.findNode(in: ns, label: rootTab, type: "Button") != nil {
                return (ns, screen)
            }
            if let back = ns.first(where: { $0.type == "Button" && Self.backLabels.contains($0.label) }) {
                stuckWithoutBack = 0
                let sig = Self.nodeSignature(ns)
                if back.label != "关闭", sig != lastSwipeSig {
                    lastSwipeSig = sig
                    let backSwipe = activeScreen.backGestureSwipe
                    let swipeRes = try await transport.swipe(
                        direction: "right",
                        distance: backSwipe.distance,
                        x: backSwipe.x,
                        y: backSwipe.y,
                        velocity: "precise"
                    )
                    try ICtrlBlockedGuard.check(swipeRes)
                } else {
                    try await safeTapNode(back, bundleID: bundleID, screen: activeScreen, currentSource: rawSource)
                }
            } else {
                stuckWithoutBack += 1
                // Only invoke popup dismissal when genuinely blocked (no root tab and no back button),
                // avoiding false VLM calls on normal nested pages such as Wallet or Huabei.
                if stuckWithoutBack == 2 || stuckWithoutBack == 5 {
                    if case .dismissed = try await dismisser.dismissVisiblePopup(screen: screen, contextLabel: "\(bundleID)-root") {
                        stuckWithoutBack = 0
                        continue
                    }
                }
            }
            try await sleepHandler(adaptiveDelayMs(attempt: attempt, base: 140, cap: 300))
        }
        throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "Could not reach '\(rootTab)' tab in \(bundleID).")
    }

    func tapNode(_ node: AccessibilityNode) async throws {
        let res = try await transport.tap(x: node.frame.centerX, y: node.frame.centerY)
        try ICtrlBlockedGuard.check(res)
    }

    /// Taps `node` with a passive top-notification-banner guard whenever `node` sits in the top 18% banner zone
    /// (such as WeChat Wallet's top-right 账单 or a modal 关闭 button), waiting up to ~6.5s for any banner to vanish.
    func safeTapNode(
        _ node: AccessibilityNode,
        bundleID: String,
        screen: ScreenSize,
        currentSource: String = ""
    ) async throws {
        guard node.frame.centerY < screen.height * 0.18 else {
            try await tapNode(node)
            return
        }
        var appSource = currentSource
        var activeNode = node
        var activeScreen = screen
        var loggedWait = false
        for waitAttempt in 0 ..< 10 {
            let sbSource: String
            if let sbPayload = try? await transport.pageSource(visibleOnly: true, maxChildren: 40, bundleID: "com.apple.springboard") {
                try ICtrlBlockedGuard.check(sbPayload)
                sbSource = sbPayload["source"]?.stringValue ?? ""
            } else {
                sbSource = ""
            }
            let covered = PopupSafety.hasTopNotificationBanner(
                springboardSource: sbSource,
                appSource: appSource,
                target: activeNode.frame,
                screen: activeScreen
            )
            if !covered {
                try await tapNode(activeNode)
                return
            }
            if !loggedWait {
                Self.trace("top notification banner detected; waiting passively before tapping '\(activeNode.label)'")
                loggedWait = true
            }
            if waitAttempt == 9 {
                throw ICtrlTransportError.blocked(
                    reason: "ui_not_settled",
                    message: "Top notification banner remained over '\(activeNode.label)' after waiting; refusing unsafe tap."
                )
            }
            try await sleepHandler(650)
            let refreshed = try await readNodes(bundleID: bundleID, fallbackScreen: activeScreen)
            activeScreen = refreshed.screen
            appSource = refreshed.rawSource
            if let updated = ScreenGeometry.findNode(in: refreshed.nodes, label: activeNode.label, type: activeNode.type) {
                activeNode = updated
            }
        }
    }

    static func nodeSignature(_ nodes: [AccessibilityNode]) -> String {
        nodes.prefix(16).map { "\($0.type):\($0.label)" }.joined(separator: "|")
    }

    func adaptiveDelayMs(attempt: Int, base: UInt64, cap: UInt64) -> UInt64 {
        let factor = UInt64(min(attempt + 1, 4))
        return min(cap, base * factor)
    }

    static func trace(_ message: String) {
        if let data = "[ictrl] \(message)\n".data(using: .utf8) {
            FileHandle.standardError.write(data)
        }
    }

    private static func localISOTimestamp(_ date: Date) -> String {
        let fmt = DateFormatter()
        fmt.calendar = Calendar(identifier: .gregorian)
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = .current
        fmt.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        return fmt.string(from: date)
    }
}
