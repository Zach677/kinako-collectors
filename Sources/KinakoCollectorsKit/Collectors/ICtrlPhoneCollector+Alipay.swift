import Foundation

/// Alipay balance snapshots and device-independent bill-list + detail drill-in flows.
extension ICtrlPhoneCollector {
    func collectAlipay(
        initialScreen: ScreenSize,
        sourceFile: String,
        today: CalendarDay,
        since: CalendarDay,
        timestamp: String
    ) async throws -> [CapturedEvent] {
        let dismisser = makeDismisser(bundleID: Self.alipayBundleID)
        let (rootNodes, screen) = try await openRoot(bundleID: Self.alipayBundleID, rootTab: "我的", initialScreen: initialScreen, dismisser: dismisser)
        guard let mineBtn = ScreenGeometry.findNode(in: rootNodes, label: "我的", type: "Button") else {
            throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "Alipay '我的' tab not found.")
        }
        try await tapNode(mineBtn)
        try await sleepHandler(300)

        var events: [CapturedEvent] = []
        if options.readBalances {
            let balanceSnaps = try await readAlipayBalances(screen: screen, dismisser: dismisser, timestamp: timestamp, sourceFile: sourceFile)
            events.append(contentsOf: balanceSnaps)
        }

        let (mineNodes, activeScreen) = try await backToAlipayMine(screen: screen, dismisser: dismisser)
        guard let billBtn = ScreenGeometry.findNode(in: mineNodes, label: "账单, ", type: "Button", prefix: true)
            ?? ScreenGeometry.findNode(in: mineNodes, label: "账单", type: "Button")
        else {
            throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "Alipay 账单 button not found.")
        }
        try await tapNode(billBtn)

        var tracker = ListTracker()
        var misses: [ListTracker.RowID: Int] = [:]
        var stagedFingerprintByEventID: [String: String] = [:]
        var refreshed = false
        var pagesScrolled = 0
        var seenIDs = Set(events.map(\.id))
        var skippedKnownOnCurrentPage = 0
        var drilledOnCurrentPage = 0
        let maxPages = options.readDetails ? max(options.pages, Self.detailMaxPagesFloor) : max(1, options.pages)

        while true {
            var items: [OCRItem] = []
            for attempt in 0 ..< 16 {
                let ocrRaw = try await transport.screenText()
                try ICtrlBlockedGuard.check(ocrRaw)
                items = ScreenGeometry.parseOCRItems(from: ocrRaw)
                try PopupSafety.checkSecurityOrThrow(nodes: [], ocrItems: items, inOverlay: false)
                if BillParsers.alipayListReady(items),
                   items.contains(where: { BillParsers.parseAlipayListTime($0.label, today: today) != nil })
                {
                    break
                }
                if items.contains(where: { $0.label.contains("账单详情") }) {
                    let backSwipe = activeScreen.backGestureSwipe
                    let swipeRes = try await transport.swipe(
                        direction: "right",
                        distance: backSwipe.distance,
                        x: backSwipe.x,
                        y: backSwipe.y,
                        velocity: "precise"
                    )
                    try ICtrlBlockedGuard.check(swipeRes)
                } else if attempt == 2 || attempt == 6 {
                    _ = try await dismisser.dismissVisiblePopup(screen: activeScreen, cachedOCR: items, contextLabel: "alipay-bill-list")
                }
                try await sleepHandler(adaptiveDelayMs(attempt: attempt, base: 140, cap: 350))
            }
            guard BillParsers.alipayListReady(items) else {
                throw ICtrlTransportError.blocked(reason: "unrecognized_screen", message: "Alipay bill list did not settle.")
            }
            if !refreshed {
                let refSwipe = activeScreen.alipayRefreshSwipe
                _ = try await transport.swipe(direction: "down", distance: refSwipe.distance, x: refSwipe.x, y: refSwipe.y, velocity: "precise")
                refreshed = true
                try await sleepHandler(950)
                continue
            }

            tracker.read(
                items
                    .filter { $0.centerY > activeScreen.topSystemBarHeight && $0.centerY < activeScreen.listBottomLimit }
                    .map { ($0.label, $0.centerY) }
            )
            let rows = BillParsers.alipayListRows(items: items, screen: activeScreen, today: today)

            if let pending = rows.first(where: { !tracker.isHandled(tracker.rowID(key: $0.key, y: $0.timeItem.centerY)) }) {
                let rid = tracker.rowID(key: pending.key, y: pending.timeItem.centerY)
                if pending.day < since || pending.day > today {
                    tracker.handled.append(rid)
                    continue
                }
                let twins = rows.filter { $0.key == pending.key }.count
                if options.readDetails, pending.listAmount != nil, twins == 1, await knownCache.contains(pending.fingerprint) {
                    tracker.handled.append(rid)
                    skippedKnownOnCurrentPage += 1
                    continue
                }
                if !options.readDetails {
                    if let listEv = BillParsers.makeAlipayListOnlyEvent(row: pending, items: items, screen: activeScreen, sourceFile: sourceFile) {
                        if seenIDs.insert(listEv.id).inserted { events.append(listEv) }
                    }
                    tracker.handled.append(rid)
                    continue
                }

                _ = try await transport.tap(x: pending.timeItem.centerX, y: pending.timeItem.centerY)
                let detailEvent = try await readAlipayDetail(
                    screen: activeScreen,
                    dismisser: dismisser,
                    sourceFile: sourceFile,
                    listAmountHint: pending.listAmount
                )

                // Prefer mid-screen left-edge swipe back (y = 52%) to avoid top notification banners;
                // fall back to banner-guarded top-left 返回 only if 账单详情 is still visible.
                let backSwipe = activeScreen.backGestureSwipe
                let swipeRes = try await transport.swipe(
                    direction: "right",
                    distance: backSwipe.distance,
                    x: backSwipe.x,
                    y: backSwipe.y,
                    velocity: "precise"
                )
                try ICtrlBlockedGuard.check(swipeRes)
                try await sleepHandler(220)
                let afterBack = try await readNodes(bundleID: Self.alipayBundleID, fallbackScreen: activeScreen)
                if ScreenGeometry.findNode(in: afterBack.nodes, label: "账单详情") != nil,
                   let back = ScreenGeometry.findNode(in: afterBack.nodes, label: "返回", type: "Button")
                {
                    try await safeTapNode(back, bundleID: Self.alipayBundleID, screen: afterBack.screen, currentSource: afterBack.rawSource)
                }

                guard let ev = detailEvent else {
                    tracker.handled.append(rid)
                    continue
                }
                // Verify row-detail match BEFORE calling side-effecting `claim` so a mistapped row never revokes
                // an already-verified earlier transaction's owner, event, or staged cache fingerprint.
                guard BillParsers.rowMatchesAlipayDetail(row: pending, event: ev) else {
                    misses[rid, default: 0] += 1
                    if misses[rid, default: 0] >= 3 { tracker.handled.append(rid) }
                    continue
                }
                let claimResult = tracker.claim(eventID: ev.id, row: rid)
                if !claimResult.accepted {
                    if tracker.owner[ev.id] == nil {
                        if let revokedFP = stagedFingerprintByEventID.removeValue(forKey: ev.id) {
                            await knownCache.unstage(revokedFP)
                        }
                        events.removeAll { $0.id == ev.id }
                        seenIDs.remove(ev.id)
                    }
                    misses[rid, default: 0] += 1
                    if misses[rid, default: 0] >= 3 { tracker.handled.append(rid) }
                    continue
                }
                tracker.handled.append(rid)
                await knownCache.stage(pending.fingerprint)
                stagedFingerprintByEventID[ev.id] = pending.fingerprint
                drilledOnCurrentPage += 1
                if seenIDs.insert(ev.id).inserted { events.append(ev) }
                continue
            }

            if rows.contains(where: { $0.day < since }) || pagesScrolled >= maxPages {
                break
            }
            if pagesScrolled >= 1, drilledOnCurrentPage == 0, skippedKnownOnCurrentPage >= 3 {
                break
            }
            let scrollSwipe = activeScreen.alipayScrollSwipe
            _ = try await transport.swipe(direction: "up", distance: scrollSwipe.distance, x: scrollSwipe.x, y: scrollSwipe.y, velocity: "precise")
            pagesScrolled += 1
            skippedKnownOnCurrentPage = 0
            drilledOnCurrentPage = 0
            try await sleepHandler(280)
        }
        return events
    }

    private func readAlipayBalances(
        screen: ScreenSize,
        dismisser: PopupDismisser,
        timestamp: String,
        sourceFile: String
    ) async throws -> [CapturedEvent] {
        var snapshots: [CapturedEvent] = []
        var (mineNodes, activeScreen) = try await backToAlipayMine(screen: screen, dismisser: dismisser)
        var cash: String?
        var usable: String?
        var saved: String?

        if let balBtn = ScreenGeometry.findNode(in: mineNodes, label: "余额, ", type: "Button", prefix: true)
            ?? ScreenGeometry.findNode(in: mineNodes, label: "余额", type: "Button")
        {
            try await tapNode(balBtn)
            let screenSnapshot = activeScreen
            cash = try await readAlipayBalancePage(screen: screenSnapshot, dismisser: dismisser, contextLabel: "alipay-balance") { items in
                BillParsers.ocrAmountBelow(items, anchor: "可用余额", screen: screenSnapshot)
            }
            (mineNodes, activeScreen) = try await backToAlipayMine(screen: activeScreen, dismisser: dismisser)
        }

        if let ybBtn = ScreenGeometry.findNode(in: mineNodes, label: "余额宝, ", type: "Button", prefix: true)
            ?? ScreenGeometry.findNode(in: mineNodes, label: "余额宝", type: "Button")
        {
            try await tapNode(ybBtn)
            let screenSnapshot = activeScreen
            if let pair = try await readAlipayBalancePage(screen: screenSnapshot, dismisser: dismisser, contextLabel: "alipay-yuebao", reader: { items -> (String, String)? in
                let parsed = BillParsers.parseYueBaoAmounts(items, screen: screenSnapshot)
                if let u = parsed.usable, let s = parsed.saved { return (u, s) }
                return nil
            }) {
                usable = pair.0
                saved = pair.1
            }
            (mineNodes, activeScreen) = try await backToAlipayMine(screen: activeScreen, dismisser: dismisser)
        }

        if let cash, let usable, let cDec = Decimal(string: cash), let uDec = Decimal(string: usable) {
            if let totalWallet = BillParsers.formatDecimalAmount(cDec + uDec, allowNegative: false) {
                snapshots.append(BillParsers.makeWalletSnapshot(channel: "alipay-balance", timestamp: timestamp, balance: totalWallet, sourceFile: sourceFile))
            }
        } else if let cash {
            snapshots.append(BillParsers.makeWalletSnapshot(channel: "alipay-balance", timestamp: timestamp, balance: cash, sourceFile: sourceFile))
        }
        if let saved {
            snapshots.append(BillParsers.makeWalletSnapshot(channel: "alipay-yuebao", timestamp: timestamp, balance: saved, sourceFile: sourceFile))
        }

        var hbBtn = ScreenGeometry.findNode(in: mineNodes, label: "花呗, ", type: "Button", prefix: true)
            ?? ScreenGeometry.findNode(in: mineNodes, label: "花呗", type: "Button")
        if hbBtn == nil {
            let s = activeScreen.alipayScrollSwipe
            _ = try await transport.swipe(direction: "up", distance: Int((activeScreen.height * 0.24).rounded()), x: s.x, y: activeScreen.height * 0.72, velocity: "precise")
            try await sleepHandler(250)
            let res = try await readNodes(bundleID: Self.alipayBundleID, fallbackScreen: activeScreen)
            mineNodes = res.nodes
            activeScreen = res.screen
            hbBtn = ScreenGeometry.findNode(in: mineNodes, label: "花呗, ", type: "Button", prefix: true)
                ?? ScreenGeometry.findNode(in: mineNodes, label: "花呗", type: "Button")
        }
        if let hbBtn {
            try await tapNode(hbBtn)
            try await sleepHandler(300)
            let screenSnapshot = activeScreen
            if let limitItem = try await readAlipayBalancePage(screen: screenSnapshot, dismisser: dismisser, contextLabel: "alipay-huabei", reader: { items in
                BillParsers.ocrItemBelow(items, anchor: "我的额度", screen: screenSnapshot)
            }) {
                _ = try await transport.tap(x: limitItem.centerX, y: limitItem.centerY)
                try await sleepHandler(300)
                if let credit = try await readAlipayBalancePage(screen: screenSnapshot, dismisser: dismisser, contextLabel: "alipay-huabei-limit", reader: { items -> (String, String)? in
                    guard let avail = BillParsers.ocrAmountBelow(items, anchor: "可用额度", screen: screenSnapshot),
                          let total = BillParsers.ocrTaggedAmount(items, tag: "总计额度")
                    else {
                        return nil
                    }
                    return (avail, total)
                }) {
                    if let snap = BillParsers.makeHuabeiSnapshot(available: credit.0, total: credit.1, timestamp: timestamp, sourceFile: sourceFile) {
                        snapshots.append(snap)
                    }
                }
            }
            _ = try await backToAlipayMine(screen: activeScreen, dismisser: dismisser)
        }
        return snapshots
    }

    private func readAlipayBalancePage<T: Sendable>(
        screen: ScreenSize,
        dismisser: PopupDismisser,
        contextLabel: String,
        tries: Int = 10,
        reader: @Sendable ([OCRItem]) -> T?
    ) async throws -> T? {
        for attempt in 0 ..< max(1, tries) {
            let ocrRaw = try await transport.screenText()
            try ICtrlBlockedGuard.check(ocrRaw)
            let items = ScreenGeometry.parseOCRItems(from: ocrRaw)
            try PopupSafety.checkSecurityOrThrow(nodes: [], ocrItems: items, inOverlay: false)
            if let value = reader(items) {
                return value
            }
            if attempt == 1 || attempt == 4 {
                let outcome = try await dismisser.dismissVisiblePopup(
                    screen: screen,
                    cachedOCR: items,
                    contextLabel: contextLabel,
                    allowVisionFallback: true
                )
                if case .dismissed = outcome {
                    continue
                }
            }
            try await sleepHandler(adaptiveDelayMs(attempt: attempt, base: 140, cap: 320))
        }
        return nil
    }

    private func readAlipayDetail(
        screen: ScreenSize,
        dismisser: PopupDismisser,
        sourceFile: String,
        listAmountHint: String? = nil
    ) async throws -> CapturedEvent? {
        do {
            let (topNodes, detailScreen, _) = try await waitFor(
                bundleID: Self.alipayBundleID,
                initialScreen: screen,
                dismisser: dismisser,
                tries: 14,
                label: "Alipay 账单详情"
            ) { ns in
                ScreenGeometry.findNode(in: ns, label: "账单详情") != nil
                    && (ScreenGeometry.findNode(in: ns, label: "支付时间") != nil || ScreenGeometry.findNode(in: ns, label: "创建时间") != nil)
            }
            var nodes = topNodes
            for _ in 0 ..< 3 {
                let moreBtn = nodes.first { $0.type == "Button" && $0.label == "更多" && $0.frame.width > detailScreen.width * 0.65 }
                if ScreenGeometry.findNode(in: nodes, label: "订单号") != nil || moreBtn == nil {
                    break
                }
                if let moreBtn {
                    try await tapNode(moreBtn)
                    try await sleepHandler(220)
                    nodes = try await readNodes(bundleID: Self.alipayBundleID, fallbackScreen: detailScreen).nodes
                }
            }
            var ocrItems: [OCRItem] = []
            if ScreenGeometry.findNode(in: nodes, label: "订单号") == nil {
                let ocrRaw = try await transport.screenText()
                try ICtrlBlockedGuard.check(ocrRaw)
                ocrItems = ScreenGeometry.parseOCRItems(from: ocrRaw)
                try PopupSafety.checkSecurityOrThrow(nodes: nodes, ocrItems: ocrItems, inOverlay: false)
                if BillParsers.ocrTradeNo(in: ocrItems, screen: detailScreen).isEmpty {
                    let s = detailScreen.alipayScrollSwipe
                    _ = try await transport.swipe(direction: "up", distance: Int((detailScreen.height * 0.26).rounded()), x: s.x, y: detailScreen.height * 0.72, velocity: "precise")
                    try await sleepHandler(250)
                    nodes = try await readNodes(bundleID: Self.alipayBundleID, fallbackScreen: detailScreen).nodes
                    if ScreenGeometry.findNode(in: nodes, label: "订单号") == nil {
                        let ocrRaw2 = try await transport.screenText()
                        try ICtrlBlockedGuard.check(ocrRaw2)
                        ocrItems = ScreenGeometry.parseOCRItems(from: ocrRaw2)
                        try PopupSafety.checkSecurityOrThrow(nodes: nodes, ocrItems: ocrItems, inOverlay: false)
                    }
                }
            }
            return BillParsers.parseAlipayDetailEvent(
                topNodes: topNodes,
                nodes: nodes,
                ocrItems: ocrItems,
                screen: detailScreen,
                sourceFile: sourceFile,
                listAmountHint: listAmountHint
            )
        } catch let err as ICtrlTransportError where Self.isHardStop(err) {
            throw err
        } catch {
            return nil
        }
    }

    private func backToAlipayMine(screen: ScreenSize, dismisser: PopupDismisser) async throws -> ([AccessibilityNode], ScreenSize) {
        var stuckWithoutBack = 0
        var lastSwipeSig = ""
        for _ in 0 ..< 8 {
            let res = try await readNodes(bundleID: Self.alipayBundleID, fallbackScreen: screen)
            let ns = res.nodes
            let activeScreen = res.screen
            if ScreenGeometry.findNode(in: ns, label: "账单, ", type: "Button", prefix: true) != nil
                || ScreenGeometry.findNode(in: ns, label: "账单", type: "Button") != nil
            {
                return (ns, activeScreen)
            }
            if let mine = ScreenGeometry.findNode(in: ns, label: "我的", type: "Button"),
               mine.frame.centerY >= activeScreen.height * 0.80
            {
                stuckWithoutBack = 0
                try await tapNode(mine)
            } else if let back = ScreenGeometry.findNode(in: ns, label: "返回", type: "Button")
                ?? ScreenGeometry.findNode(in: ns, label: "我的", type: "Button")
            {
                stuckWithoutBack = 0
                let sig = Self.nodeSignature(ns)
                if back.label == "返回", sig != lastSwipeSig {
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
                    try await safeTapNode(back, bundleID: Self.alipayBundleID, screen: activeScreen, currentSource: res.rawSource)
                }
            } else {
                stuckWithoutBack += 1
                if stuckWithoutBack == 1 || stuckWithoutBack == 3 {
                    if case .dismissed = try await dismisser.dismissVisiblePopup(screen: activeScreen, contextLabel: "alipay-back-to-mine") {
                        stuckWithoutBack = 0
                        continue
                    }
                }
            }
            try await sleepHandler(280)
        }
        throw ICtrlTransportError.blocked(reason: "navigation_failed", message: "Could not return to Alipay 我的 tab.")
    }
}
