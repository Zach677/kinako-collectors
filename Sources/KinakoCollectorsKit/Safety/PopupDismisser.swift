import Foundation

/// Outcome of a 4-layer popup dismissal attempt.
public enum PopupDismissOutcome: Equatable, Sendable {
    case dismissed(layer: String, x: Double, y: Double)
    case noSafeTarget
}

/// Unified 4-layer universal popup dismisser (L1 XCTest tree -> L2 OCR -> L3 VLM + local Vision OCR -> L4 debug dump).
public struct PopupDismisser: Sendable {
    public let transport: any ICtrlTransport
    public let bundleID: String
    public let visionClient: (any PopupVisionClient)?
    public let visualBudget: VisualTapBudget
    public let debugDir: URL?
    public let sleepHandler: @Sendable (UInt64) async throws -> Void

    public init(
        transport: any ICtrlTransport,
        bundleID: String,
        visionClient: (any PopupVisionClient)? = nil,
        visualBudget: VisualTapBudget = VisualTapBudget(maxTaps: 2),
        debugDir: URL? = nil,
        sleepHandler: @escaping @Sendable (UInt64) async throws -> Void = { ms in
            try await Task.sleep(for: .milliseconds(ms))
        }
    ) {
        self.transport = transport
        self.bundleID = bundleID
        self.visionClient = visionClient
        self.visualBudget = visualBudget
        self.debugDir = debugDir
        self.sleepHandler = sleepHandler
    }

    /// Attempts to safely dismiss a blocking promo modal using Layers 1 -> 2 -> 3, dumping Layer 4 diagnostics on miss.
    public func dismissVisiblePopup(
        screen fallbackScreen: ScreenSize,
        cachedOCR: [OCRItem]? = nil,
        contextLabel: String,
        allowVisionFallback: Bool = true
    ) async throws -> PopupDismissOutcome {
        let state1 = try await transport.pageSource(visibleOnly: true, maxChildren: 240, bundleID: bundleID)
        try ICtrlBlockedGuard.check(state1)
        let source1 = state1["source"]?.stringValue ?? ""
        let screen = ScreenSize.detect(fromPageSource: source1, deviceInfo: nil)
        let activeScreen = (screen == .fallback) ? fallbackScreen : screen

        let nodes1 = ScreenGeometry.parseSourceNodes(source1, includeUnlabeled: true)
        let ocr1: [OCRItem]
        if let cachedOCR {
            ocr1 = cachedOCR
        } else {
            let ocrRaw = try await transport.screenText()
            try ICtrlBlockedGuard.check(ocrRaw)
            ocr1 = ScreenGeometry.parseOCRItems(from: ocrRaw)
        }

        // L0: Security challenge hard stop before any dismissal logic runs.
        try PopupSafety.checkSecurityOrThrow(nodes: nodes1, ocrItems: ocr1, rawSource: source1, inOverlay: true)
        let badFrames1 = PopupSafety.forbiddenFrames(nodes: nodes1, ocrItems: ocr1)

        // L1A: Safe-label XCTest node (exact whitelist) with mandatory stability re-fetch.
        if let hit = findSafeLabelNode(in: nodes1, screen: activeScreen, forbidden: badFrames1) {
            if let verified = try await verifyStableNode(matchingLabel: hit.label, original: hit.frame, screen: activeScreen, ocr: ocr1) {
                _ = try await transport.tap(x: verified.centerX, y: verified.centerY)
                try await sleepHandler(350)
                if let line = "[ictrl] L1A-label dismissed \(contextLabel) ('\(hit.label)')\n".data(using: .utf8) {
                    FileHandle.standardError.write(line)
                }
                return .dismissed(layer: "L1A-label", x: verified.centerX, y: verified.centerY)
            }
            return .noSafeTarget
        }

        // L1B: Standalone icon-only / unlabeled close button (`Button`, `Image`, or `Other` sized 16..56pt)
        // positioned at bottom-center or modal top-right. Handles H5/AntUI modals (such as Yu'e Bao & Huabei).
        let iconCands1 = findStandaloneCloseIcons(in: nodes1, screen: activeScreen, forbidden: badFrames1)
        if iconCands1.count == 1, let icon1 = iconCands1.first {
            let state2 = try await transport.pageSource(visibleOnly: true, maxChildren: 240, bundleID: bundleID)
            try ICtrlBlockedGuard.check(state2)
            let source2 = state2["source"]?.stringValue ?? ""
            let nodes2 = ScreenGeometry.parseSourceNodes(source2, includeUnlabeled: true)
            try PopupSafety.checkSecurityOrThrow(nodes: nodes2, ocrItems: ocr1, rawSource: source2, inOverlay: true)
            let badFrames2 = PopupSafety.forbiddenFrames(nodes: nodes2, ocrItems: ocr1)
            let iconCands2 = findStandaloneCloseIcons(in: nodes2, screen: activeScreen, forbidden: badFrames2)
            if iconCands2.count == 1, icon1.maxDelta(to: iconCands2[0]) <= PopupSafety.maxPreTapShift {
                let target = iconCands2[0]
                _ = try await transport.tap(x: target.centerX, y: target.centerY)
                try await sleepHandler(350)
                if let line = "[ictrl] L1B-icon dismissed \(contextLabel) at (\(Int(target.centerX)), \(Int(target.centerY)))\n".data(using: .utf8) {
                    FileHandle.standardError.write(line)
                }
                return .dismissed(layer: "L1B-icon", x: target.centerX, y: target.centerY)
            }
            return .noSafeTarget
        }

        // L2: OCR safe-dismiss text for Canvas/WebView modals lacking XCTest labels.
        if let ocrHit = findSafeLabelOCR(in: ocr1, screen: activeScreen, forbidden: badFrames1) {
            let ocrRaw2 = try await transport.screenText()
            try ICtrlBlockedGuard.check(ocrRaw2)
            let ocr2 = ScreenGeometry.parseOCRItems(from: ocrRaw2)
            try PopupSafety.checkSecurityOrThrow(nodes: nodes1, ocrItems: ocr2, inOverlay: true)
            let badFrames2 = PopupSafety.forbiddenFrames(nodes: nodes1, ocrItems: ocr2)
            if let match2 = ocr2.first(where: {
                $0.label == ocrHit.label
                    && abs($0.centerX - ocrHit.centerX) <= PopupSafety.maxPreTapShift
                    && abs($0.centerY - ocrHit.centerY) <= PopupSafety.maxPreTapShift
                    && PopupSafety.passesPointSafety(x: $0.centerX, y: $0.centerY, screen: activeScreen, forbiddenFrames: badFrames2)
            }) {
                _ = try await transport.tap(x: match2.centerX, y: match2.centerY)
                try await sleepHandler(350)
                if let line = "[ictrl] L2-ocr dismissed \(contextLabel) ('\(match2.label)')\n".data(using: .utf8) {
                    FileHandle.standardError.write(line)
                }
                return .dismissed(layer: "L2-ocr", x: match2.centerX, y: match2.centerY)
            }
            return .noSafeTarget
        }

        // L3: Optional VLM close-button locator on fast JPEG screenshot + fail-closed local macOS Vision OCR safety gate.
        var lastJPEG: Data?
        if allowVisionFallback, let visionClient {
            let hasBudget = await visualBudget.remaining > 0
            if hasBudget {
                let jpeg = try await transport.screenshot(format: "jpeg", quality: 0.55, scale: 1.5)
                lastJPEG = jpeg
                // Local macOS Vision OCR MUST succeed before L3 can proceed (fail closed on undecodable image/OCR error).
                let localOCR: [OCRItem]?
                do {
                    localOCR = try LocalVisionOCR.recognizeText(in: jpeg, screen: activeScreen)
                } catch {
                    if let line = "[ictrl] L3 local Vision OCR failed on \(contextLabel): \(error)\n".data(using: .utf8) {
                        FileHandle.standardError.write(line)
                    }
                    localOCR = nil
                }
                if let localOCR {
                    let combinedOCR = ocr1 + localOCR
                    try PopupSafety.checkSecurityOrThrow(nodes: nodes1, ocrItems: combinedOCR, rawSource: source1, inOverlay: true)
                    let combinedForbidden = PopupSafety.forbiddenFrames(nodes: nodes1, ocrItems: combinedOCR)

                    let proposal: VisionDismissProposal?
                    do {
                        proposal = try await visionClient.locatePromoCloseButton(
                            jpegData: jpeg,
                            screen: activeScreen,
                            contextLabel: contextLabel
                        )
                    } catch {
                        // Optional L3 VLM transport/5xx errors degrade gracefully to Layer-4 debug dump
                        // rather than aborting the entire bill collection run.
                        if let line = "[ictrl] L3 vision degraded on \(contextLabel): \(error)\n".data(using: .utf8) {
                            FileHandle.standardError.write(line)
                        }
                        proposal = nil
                    }
                    if let proposal,
                       let pt = proposal.logicalPoint(in: activeScreen),
                       PopupSafety.passesPointSafety(x: pt.x, y: pt.y, screen: activeScreen, forbiddenFrames: combinedForbidden)
                    {
                        // Mandatory pre-tap re-fetch: re-read BOTH page_source AND screen_text, require an explicit
                        // non-empty Application frame matching activeScreen (never accept .fallback on missing/changed screens),
                        // recompute forbidden boxes, and verify point safety before consuming budget or tapping.
                        let freshState = try await transport.pageSource(visibleOnly: true, maxChildren: 240, bundleID: bundleID)
                        try ICtrlBlockedGuard.check(freshState)
                        let freshSource = freshState["source"]?.stringValue ?? ""
                        if let freshAppFrame = ScreenGeometry.parseApplicationFrame(from: freshSource),
                           freshAppFrame.width >= 300.0, freshAppFrame.height >= 400.0
                        {
                            let freshScreen = ScreenSize(width: freshAppFrame.width, height: freshAppFrame.height)
                            let freshNodes = ScreenGeometry.parseSourceNodes(freshSource, includeUnlabeled: true)

                            let freshOCRRaw = try await transport.screenText()
                            try ICtrlBlockedGuard.check(freshOCRRaw)
                            let freshOCR = ScreenGeometry.parseOCRItems(from: freshOCRRaw)
                            let allFreshOCR = freshOCR + localOCR

                            try PopupSafety.checkSecurityOrThrow(nodes: freshNodes, ocrItems: allFreshOCR, rawSource: freshSource, inOverlay: true)
                            let freshForbidden = PopupSafety.forbiddenFrames(nodes: freshNodes, ocrItems: allFreshOCR)

                            let screenUnchanged = abs(freshScreen.width - activeScreen.width) <= 1.0
                                && abs(freshScreen.height - activeScreen.height) <= 1.0
                            if screenUnchanged,
                               PopupSafety.passesPointSafety(x: pt.x, y: pt.y, screen: freshScreen, forbiddenFrames: freshForbidden),
                               await visualBudget.tryConsume()
                            {
                                _ = try await transport.tap(x: pt.x, y: pt.y)
                                try await sleepHandler(450)
                                if let line = "[ictrl] L3 vision dismissed \(contextLabel) at (\(Int(pt.x)), \(Int(pt.y))): \(proposal.reason)\n".data(using: .utf8) {
                                    FileHandle.standardError.write(line)
                                }
                                return .dismissed(layer: "L3-vision", x: pt.x, y: pt.y)
                            }
                        }
                    }
                }
            }
        }

        // L4: Auto diagnostic dump so unrecognized popups can be inspected immediately.
        if let debugDir {
            if lastJPEG == nil {
                lastJPEG = try? await transport.screenshot(format: "jpeg", quality: 0.5, scale: 1.5)
            }
            VisionClientFactory.saveDebugSnapshot(
                label: contextLabel,
                jpegData: lastJPEG,
                pageSource: source1,
                ocrItems: ocr1,
                debugDir: debugDir
            )
        }
        return .noSafeTarget
    }

    // MARK: - Candidate Finders (100% Device-Independent Relative Geometry)

    private func findSafeLabelNode(
        in nodes: [AccessibilityNode],
        screen: ScreenSize,
        forbidden: [(String, PointRect)]
    ) -> AccessibilityNode? {
        for node in nodes {
            guard PopupSafety.isSafeDismissLabel(node.label) else { continue }
            if PopupSafety.passesFrameSafety(node.frame, screen: screen, forbiddenFrames: forbidden) {
                return node
            }
        }
        return nil
    }

    private func verifyStableNode(
        matchingLabel label: String,
        original: PointRect,
        screen: ScreenSize,
        ocr: [OCRItem]
    ) async throws -> PointRect? {
        let state2 = try await transport.pageSource(visibleOnly: true, maxChildren: 240, bundleID: bundleID)
        try ICtrlBlockedGuard.check(state2)
        let source2 = state2["source"]?.stringValue ?? ""
        let nodes2 = ScreenGeometry.parseSourceNodes(source2, includeUnlabeled: true)
        try PopupSafety.checkSecurityOrThrow(nodes: nodes2, ocrItems: ocr, rawSource: source2, inOverlay: true)
        let bad2 = PopupSafety.forbiddenFrames(nodes: nodes2, ocrItems: ocr)
        for node in nodes2 where node.label.trimmingCharacters(in: .whitespacesAndNewlines) == label.trimmingCharacters(in: .whitespacesAndNewlines) {
            if original.maxDelta(to: node.frame) <= PopupSafety.maxPreTapShift,
               PopupSafety.passesFrameSafety(node.frame, screen: screen, forbiddenFrames: bad2)
            {
                return node.frame
            }
        }
        return nil
    }

    private func findStandaloneCloseIcons(
        in nodes: [AccessibilityNode],
        screen: ScreenSize,
        forbidden: [(String, PointRect)]
    ) -> [PointRect] {
        let centerBand = max(48.0, screen.width * 0.13)
        let minTopY = max(screen.topSystemBarHeight, screen.height * 0.115)
        let maxBottomY = screen.height - screen.bottomSystemBarHeight

        var found: [PointRect] = []
        for node in nodes {
            guard node.type == "Button" || node.type == "Image" || node.type == "Other" else { continue }
            let lowered = node.label.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            guard PopupSafety.iconOnlyCloseLabels.contains(lowered) else { continue }
            let f = node.frame
            guard f.width >= PopupSafety.minCloseIconSize, f.width <= PopupSafety.maxCloseIconSize,
                  f.height >= PopupSafety.minCloseIconSize, f.height <= PopupSafety.maxCloseIconSize
            else {
                continue
            }
            let aspect = f.width / f.height
            guard aspect >= PopupSafety.minAspectRatio, aspect <= PopupSafety.maxAspectRatio else { continue }
            guard PopupSafety.passesFrameSafety(f, screen: screen, forbiddenFrames: forbidden) else { continue }

            let inBottomCenter = abs(f.centerX - screen.width * 0.50) <= centerBand
                && f.centerY >= screen.height * 0.52
                && f.centerY <= maxBottomY
            let inTopRight = f.centerX >= screen.width * 0.62
                && f.centerY >= minTopY
                && f.centerY <= screen.height * 0.42
            // Unlabeled `Other` nodes are restricted strictly to bottom-center circular close buttons.
            if node.type == "Other", lowered.isEmpty, !inBottomCenter {
                continue
            }
            if inBottomCenter || inTopRight {
                let duplicate = found.contains { existing in
                    abs(existing.centerX - f.centerX) < 8.0 && abs(existing.centerY - f.centerY) < 8.0
                }
                if !duplicate {
                    found.append(f)
                }
            }
        }
        return found
    }

    private func findSafeLabelOCR(
        in items: [OCRItem],
        screen: ScreenSize,
        forbidden: [(String, PointRect)]
    ) -> OCRItem? {
        let minY = max(screen.topSystemBarHeight, screen.height * 0.115)
        for item in items {
            guard PopupSafety.isSafeDismissLabel(item.label),
                  item.centerY >= minY
            else {
                continue
            }
            if PopupSafety.passesPointSafety(x: item.centerX, y: item.centerY, screen: screen, forbiddenFrames: forbidden) {
                return item
            }
        }
        return nil
    }
}
