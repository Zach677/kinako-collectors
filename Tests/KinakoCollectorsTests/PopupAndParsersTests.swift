import CoreGraphics
import Foundation
import ImageIO
import Testing
@testable import KinakoCollectorsKit

private func makeValidTestJPEG() -> Data {
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let ctx = CGContext(
        data: nil,
        width: 32,
        height: 32,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    )!
    ctx.setFillColor(CGColor(red: 0.2, green: 0.2, blue: 0.2, alpha: 1.0))
    ctx.fill(CGRect(x: 0, y: 0, width: 32, height: 32))
    let cgImage = ctx.makeImage()!
    let data = NSMutableData()
    let dest = CGImageDestinationCreateWithData(data as CFMutableData, "public.jpeg" as CFString, 1, nil)!
    CGImageDestinationAddImage(dest, cgImage, nil)
    CGImageDestinationFinalize(dest)
    return data as Data
}

private actor MockICtrlTransport: ICtrlTransport {
    var pageSources: [JSONValue]
    var springboardSources: [JSONValue]
    var screenTexts: [JSONValue]
    var screenshotBytes: Data
    var taps: [(Double, Double)] = []
    var swipes: [String] = []
    var launchedBundles: [String] = []
    var stopServerCalls = 0
    var deviceInfoPayload: JSONValue
    var failFirstPageSourceWithBackgroundError = false

    init(
        pageSources: [JSONValue] = [],
        springboardSources: [JSONValue] = [],
        screenTexts: [JSONValue] = [],
        screenshotBytes: Data = makeValidTestJPEG(),
        deviceInfo: JSONValue = .object(["system": .object(["screen_locked": .bool(false)])])
    ) {
        self.pageSources = pageSources
        self.springboardSources = springboardSources
        self.screenTexts = screenTexts
        self.screenshotBytes = screenshotBytes
        self.deviceInfoPayload = deviceInfo
    }

    func deviceInfo() async throws -> JSONValue { deviceInfoPayload }

    func launchApp(bundleID: String) async throws -> JSONValue {
        launchedBundles.append(bundleID)
        return .object(["ok": .bool(true)])
    }

    func pageSource(visibleOnly: Bool, maxChildren: Int, bundleID: String?) async throws -> JSONValue {
        if bundleID == "com.apple.springboard" {
            if springboardSources.count > 1 {
                return springboardSources.removeFirst()
            }
            return springboardSources.first ?? .object(["source": .string("")])
        }
        if failFirstPageSourceWithBackgroundError {
            failFirstPageSourceWithBackgroundError = false
            throw ICtrlTransportError.rpcError(code: -32004, message: "app is in the background")
        }
        if pageSources.count > 1 {
            return pageSources.removeFirst()
        }
        return pageSources.first ?? .object(["source": .string("")])
    }

    func screenText() async throws -> JSONValue {
        if screenTexts.count > 1 {
            return screenTexts.removeFirst()
        }
        return screenTexts.first ?? .object(["items": .array([])])
    }

    func tap(x: Double, y: Double) async throws -> JSONValue {
        taps.append((x, y))
        return .object(["ok": .bool(true)])
    }

    func swipe(direction: String, distance: Int, x: Double, y: Double, velocity: String) async throws -> JSONValue {
        swipes.append(direction)
        return .object(["ok": .bool(true)])
    }

    func page(direction: String) async throws -> JSONValue {
        swipes.append("page-\(direction)")
        return .object(["ok": .bool(true)])
    }

    func home() async throws -> JSONValue { .object(["ok": .bool(true)]) }

    func screenshot(format: String, quality: Double, scale: Double) async throws -> Data {
        screenshotBytes
    }

    func stopServer() async {
        stopServerCalls += 1
    }
}

private struct MockVisionClient: PopupVisionClient {
    let proposal: VisionDismissProposal
    func locatePromoCloseButton(jpegData: Data, screen: ScreenSize, contextLabel: String) async throws -> VisionDismissProposal {
        proposal
    }
}

@Suite("Device-Independent Parsers and 4-Layer Popup Dismisser")
struct PopupAndParsersTests {
    @Test("Alipay bill list captures Row #1 immediately below summary bar across iPhone SE, 15, and 16 Pro Max")
    func multiDeviceAlipayRowOneCapture() {
        let devices: [(name: String, screen: ScreenSize)] = [
            ("iPhone SE", ScreenSize(width: 375, height: 667)),
            ("iPhone 15", ScreenSize(width: 393, height: 852)),
            ("iPhone 16 Pro Max", ScreenSize(width: 440, height: 956)),
        ]
        let today = CalendarDay(year: 2026, month: 12, day: 31)

        for (_, screen) in devices {
            // Simulate realistic proportional vertical coordinates on every iPhone size:
            // Tabs at ~14% H, summary bar ("支出 ¥2,400.00") at ~21% H,
            // Row #1 ("nuphy") at ~26.5% H (only ~5.5% H below summary!), Row #2 at ~34.5% H,
            // and a bottom promo banner with a stray number at ~94% H.
            let tabY = screen.height * 0.14
            let summaryY = screen.height * 0.21
            let row1Y = screen.height * 0.265
            let row2Y = screen.height * 0.345
            let bottomPromoY = screen.height * 0.94

            let items: [OCRItem] = [
                OCRItem(label: "全部", centerX: screen.width * 0.12, centerY: tabY),
                OCRItem(label: "支出", centerX: screen.width * 0.28, centerY: tabY),
                OCRItem(label: "2026年12月", centerX: screen.width * 0.16, centerY: summaryY),
                OCRItem(label: "支出 ¥2,400.00", centerX: screen.width * 0.72, centerY: summaryY),
                // Row #1: merchant + timestamp + amount
                OCRItem(label: "nuphy官方旗舰店", centerX: screen.width * 0.32, centerY: row1Y - 12),
                OCRItem(label: "今天 10:15", centerX: screen.width * 0.25, centerY: row1Y + 10),
                OCRItem(label: "-599.00", centerX: screen.width * 0.86, centerY: row1Y - 6),
                // Row #2
                OCRItem(label: "便利店", centerX: screen.width * 0.24, centerY: row2Y - 12),
                OCRItem(label: "昨天 19:20", centerX: screen.width * 0.25, centerY: row2Y + 10),
                OCRItem(label: "-18.50", centerX: screen.width * 0.86, centerY: row2Y - 6),
                // Bottom floating promo banner (must be ignored)
                OCRItem(label: "昨天 08:00", centerX: screen.width * 0.25, centerY: bottomPromoY),
                OCRItem(label: "-99.00", centerX: screen.width * 0.86, centerY: bottomPromoY),
            ]

            let rows = BillParsers.alipayListRows(items: items, screen: screen, today: today)
            #expect(rows.count == 2)
            #expect(rows[0].clock == "10:15")
            #expect(rows[0].listAmount == "-599.00")
            #expect(rows[1].clock == "19:20")
            #expect(rows[1].listAmount == "-18.50")
        }
    }

    @Test("PopupDismisser L1B dismisses unlabeled Yu'e Bao close Image while L0 hard-stops on CAPTCHA")
    func popupDismisserUnlabeledIconAndSecurityHardStop() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        // Replicate an H5 Yu'e Bao promo popup whose close X is an unlabeled `Image` at bottom center (204, 710, 32x32).
        let promoSource = """
        Application, {{0, 0}, {440, 956}}
          Other, {{40, 220}, {360, 460}}
          StaticText, {{90, 260}, {260, 40}}, label: '升级余利宝享更高收益'
          Button, {{80, 580}, {280, 48}}, label: '立即领取'
          Image, {{204, 710}, {32, 32}}
        """
        let transport = MockICtrlTransport(
            pageSources: [.object(["source": .string(promoSource)]), .object(["source": .string(promoSource)])],
            screenTexts: [.object(["items": .array([])])]
        )
        let dismisser = PopupDismisser(
            transport: transport,
            bundleID: ICtrlPhoneCollector.alipayBundleID,
            sleepHandler: { _ in }
        )

        let outcome = try await dismisser.dismissVisiblePopup(screen: screen, contextLabel: "alipay-yuebao")
        #expect(outcome == .dismissed(layer: "L1B-icon", x: 220, y: 726))
        let taps = await transport.taps
        #expect(taps.count == 1)

        // Now verify security challenge causes hard stop with ZERO taps.
        let captchaSource = """
        Application, {{0, 0}, {440, 956}}
          StaticText, {{80, 300}, {280, 40}}, label: '请完成安全验证'
          Button, {{200, 720}, {40, 40}}, label: '关闭'
        """
        let secTransport = MockICtrlTransport(
            pageSources: [.object(["source": .string(captchaSource)])],
            screenTexts: [.object(["items": .array([])])]
        )
        let secDismisser = PopupDismisser(
            transport: secTransport,
            bundleID: ICtrlPhoneCollector.alipayBundleID,
            sleepHandler: { _ in }
        )
        await #expect(throws: ICtrlTransportError.self) {
            try await secDismisser.dismissVisiblePopup(screen: screen, contextLabel: "security-test")
        }
        let secTaps = await secTransport.taps
        #expect(secTaps.isEmpty)
    }

    @Test("PopupDismisser L3 Vision taps safe close point, blocks points near forbidden button, and dumps L4 on miss")
    func popupDismisserLayer3VisionAndSafetyGuard() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        let canvasSource = """
        Application, {{0, 0}, {440, 956}}
          Other, {{0, 0}, {440, 956}}
        """
        let ocrItems: [JSONValue] = [
            .object(["text": .string("立即升级"), "x": .double(220), "y": .double(600), "w": .double(240), "h": .double(48)]),
        ]

        // Case 1: Vision suggests a coordinate overlapping/within 24pt of forbidden button "立即升级" -> MUST REFUSE & dump L4!
        let tmpDebug = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-debug-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: tmpDebug) }

        let unsafeVision = MockVisionClient(
            proposal: VisionDismissProposal(isPromoPopup: true, closeX: 500, closeY: 628, reason: "near forbidden")
        )
        let t1 = MockICtrlTransport(
            pageSources: [.object(["source": .string(canvasSource)])],
            screenTexts: [.object(["items": .array(ocrItems)])]
        )
        let d1 = PopupDismisser(
            transport: t1,
            bundleID: ICtrlPhoneCollector.alipayBundleID,
            visionClient: unsafeVision,
            visualBudget: VisualTapBudget(maxTaps: 2),
            debugDir: tmpDebug,
            sleepHandler: { _ in }
        )
        let out1 = try await d1.dismissVisiblePopup(screen: screen, contextLabel: "unsafe-vlm")
        #expect(out1 == .noSafeTarget)
        #expect((await t1.taps).isEmpty)
        let dumped = (try? FileManager.default.contentsOfDirectory(atPath: tmpDebug.path)) ?? []
        #expect(dumped.contains(where: { $0.hasSuffix(".jpg") }))
        #expect(dumped.contains(where: { $0.hasSuffix(".json") }))

        // Case 2: Vision suggests safe X below the card (500, 760 -> y=726.56, well clear of y=600+24+24=648) -> MUST TAP & consume 1 budget!
        let safeVision = MockVisionClient(
            proposal: VisionDismissProposal(isPromoPopup: true, closeX: 500, closeY: 760, reason: "bottom X")
        )
        let budget = VisualTapBudget(maxTaps: 2)
        let t2 = MockICtrlTransport(
            pageSources: [.object(["source": .string(canvasSource)]), .object(["source": .string(canvasSource)])],
            screenTexts: [.object(["items": .array(ocrItems)])]
        )
        let d2 = PopupDismisser(
            transport: t2,
            bundleID: ICtrlPhoneCollector.alipayBundleID,
            visionClient: safeVision,
            visualBudget: budget,
            sleepHandler: { _ in }
        )
        let out2 = try await d2.dismissVisiblePopup(screen: screen, contextLabel: "safe-vlm")
        if case let .dismissed(layer, x, y) = out2 {
            #expect(layer == "L3-vision")
            #expect(abs(x - 220.0) < 1.0)
            #expect(abs(y - 726.56) < 1.0)
        } else {
            Issue.record("Expected L3-vision dismissal, got \(out2)")
        }
        #expect(await budget.remaining == 1)
    }

    @Test("OpenAI-compatible (deepseek-flash) and Gemini (gemini-3.5-flash-lite) Vision clients encode requests and parse JSON")
    func visionClientHTTPPayloads() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        let sampleJPEG = Data([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10])

        final class RequestBox: @unchecked Sendable { var request: URLRequest? }
        let dsBox = RequestBox()
        let dsClient = try OpenAICompatibleVisionClient(
            baseURL: "https://api.deepseek.com/v1",
            model: "deepseek-flash",
            apiKey: "sk-test-key"
        ) { req in
            dsBox.request = req
            let body = Data(#"{"choices":[{"message":{"content":"{\"is_promo_popup\":true,\"close_x\":500,\"close_y\":780,\"reason\":\"bottom X\"}"}}]}"#.utf8)
            let resp = HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (body, resp)
        }
        let dsProp = try await dsClient.locatePromoCloseButton(jpegData: sampleJPEG, screen: screen, contextLabel: "yuebao")
        #expect(dsProp.isPromoPopup == true)
        #expect(dsProp.closeX == 500)
        #expect(dsProp.closeY == 780)
        #expect(dsBox.request?.value(forHTTPHeaderField: "Authorization") == "Bearer sk-test-key")
        let dsBodyStr = String(data: dsBox.request?.httpBody ?? Data(), encoding: .utf8) ?? ""
        #expect(dsBodyStr.contains("deepseek-flash"))
        #expect(dsBodyStr.contains("data:image/jpeg;base64,"))

        let gmBox = RequestBox()
        let gmClient = try GeminiVisionClient(model: "gemini-3.5-flash-lite", apiKey: "gm-test-key") { req in
            gmBox.request = req
            let body = Data(#"{"candidates":[{"content":{"parts":[{"text":"{\"is_promo_popup\":true,\"close_x\":880,\"close_y\":190,\"reason\":\"top-right X\"}"}]}}]}"#.utf8)
            let resp = HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (body, resp)
        }
        let gmProp = try await gmClient.locatePromoCloseButton(jpegData: sampleJPEG, screen: screen, contextLabel: "huabei")
        #expect(gmProp.isPromoPopup == true)
        #expect(gmProp.closeX == 880)
        #expect(gmProp.closeY == 190)
        #expect(gmBox.request?.value(forHTTPHeaderField: "x-goog-api-key") == "gm-test-key")
        #expect(gmBox.request?.url?.absoluteString.contains("gemini-3.5-flash-lite:generateContent") == true)
    }

    @Test("KnownRowCache stages rows without persisting until commit is called")
    func knownRowCacheCommitContract() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-known-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: url) }

        let cache1 = KnownRowCache(url: url)
        await cache1.stage("alipay|2026-12-31|10:15|-599.00")
        #expect(await cache1.contains("alipay|2026-12-31|10:15|-599.00") == false)
        #expect(FileManager.default.fileExists(atPath: url.path) == false)

        try await cache1.commit()
        #expect(await cache1.contains("alipay|2026-12-31|10:15|-599.00") == true)

        let cache2 = KnownRowCache(url: url)
        #expect(await cache2.contains("alipay|2026-12-31|10:15|-599.00") == true)
    }

    @Test("PopupDismisser degrades gracefully on L3 Vision 503 and Gemini retries onto fallback model")
    func popupDismisserDegradesGracefullyOnVision503AndRetries() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        // Verify Gemini 503 retry + fallback from flash-lite to flash.
        final class CounterBox: @unchecked Sendable { var urls: [String] = [] }
        let counter = CounterBox()
        let gm = try GeminiVisionClient(model: "gemini-3.5-flash-lite", apiKey: "gm-test-key") { req in
            let urlStr = req.url?.absoluteString ?? ""
            counter.urls.append(urlStr)
            if urlStr.contains("gemini-3.5-flash-lite") {
                let resp = HTTPURLResponse(url: req.url!, statusCode: 503, httpVersion: nil, headerFields: nil)!
                return (Data(), resp)
            }
            let body = Data(#"{"candidates":[{"content":{"parts":[{"text":"{\"is_promo_popup\":true,\"close_x\":500,\"close_y\":780,\"reason\":\"fallback ok\"}"}]}}]}"#.utf8)
            let resp = HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
            return (body, resp)
        }
        let prop = try await gm.locatePromoCloseButton(jpegData: Data([0xFF, 0xD8, 0xFF, 0xD9]), screen: screen, contextLabel: "yuebao")
        #expect(prop.isPromoPopup == true)
        #expect(counter.urls.count == 3) // 2 attempts on flash-lite + 1 fallback on flash
        #expect(counter.urls.last?.contains("gemini-3.5-flash:generateContent") == true)

        // Verify persistent 503 degrades gracefully to Layer-4 debug dump + .noSafeTarget without throwing!
        struct FailingVision: PopupVisionClient {
            func locatePromoCloseButton(jpegData: Data, screen: ScreenSize, contextLabel: String) async throws -> VisionDismissProposal {
                throw ICtrlTransportError.transportFailed("Gemini Vision HTTP 503")
            }
        }
        let tmpDebug = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-503-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: tmpDebug) }
        let t = MockICtrlTransport(
            pageSources: [.object(["source": .string("Application, {{0, 0}, {440, 956}}")])],
            screenTexts: [.object(["items": .array([])])]
        )
        let dismisser = PopupDismisser(
            transport: t,
            bundleID: ICtrlPhoneCollector.alipayBundleID,
            visionClient: FailingVision(),
            debugDir: tmpDebug,
            sleepHandler: { _ in }
        )
        let outcome = try await dismisser.dismissVisiblePopup(screen: screen, contextLabel: "yuebao-503")
        #expect(outcome == .noSafeTarget)
        let files = (try? FileManager.default.contentsOfDirectory(atPath: tmpDebug.path)) ?? []
        #expect(files.contains(where: { $0.hasSuffix(".jpg") }))
    }

    @Test("Round 1 safety regressions: B1 debug prune preserves unrelated files, B2 hard-stop, B3 order-independent labels, B4 system_alert, B5 L3 fresh forbidden + invalid JPEG, B6/S3 credential & URL scoping, S2 Decimal precision")
    func round1SafetyAndPrecisionRegressions() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        let base = "Application, {{0, 0}, {440, 956}}\n"

        // B1: debug snapshot pruning MUST NOT delete unrelated files or subdirectories.
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-b1-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: tmpDir) }
        let unrelated = tmpDir.appendingPathComponent("unrelated/keep.txt")
        try FileManager.default.createDirectory(at: unrelated.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data("keep".utf8).write(to: unrelated)
        for i in 0 ..< 25 {
            try Data("x".utf8).write(to: tmpDir.appendingPathComponent("other-\(i).txt"))
        }
        VisionClientFactory.saveDebugSnapshot(label: "test", jpegData: makeValidTestJPEG(), pageSource: "", ocrItems: [], debugDir: tmpDir)
        #expect(FileManager.default.fileExists(atPath: unrelated.path) == true)

        // B3: frame-before-label order MUST parse label so forbidden button is NEVER mistaken for unlabeled L1B close icon.
        let frameFirstForbidden = base + "  Button, {{200, 700}, {40, 40}}, label: '立即领取'"
        let parsedB3 = ScreenGeometry.parseSourceNodes(frameFirstForbidden, includeUnlabeled: true)
        #expect(parsedB3.first(where: { $0.type == "Button" })?.label == "立即领取")
        let tB3 = MockICtrlTransport(pageSources: [.object(["source": .string(frameFirstForbidden)])])
        let dB3 = PopupDismisser(transport: tB3, bundleID: "test", sleepHandler: { _ in })
        #expect(try await dB3.dismissVisiblePopup(screen: screen, contextLabel: "b3") == .noSafeTarget)
        #expect((await tB3.taps).isEmpty)

        // B4: standalone system_alert: true MUST hard-stop with zero taps.
        let alertPayload = JSONValue.object([
            "source": .string(base + "  Button, label: '关闭', {{200, 700}, {40, 40}}"),
            "system_alert": .bool(true),
        ])
        let tB4 = MockICtrlTransport(pageSources: [alertPayload])
        let dB4 = PopupDismisser(transport: tB4, bundleID: "test", sleepHandler: { _ in })
        await #expect(throws: ICtrlTransportError.self) {
            try await dB4.dismissVisiblePopup(screen: screen, contextLabel: "b4")
        }
        #expect((await tB4.taps).isEmpty)

        // B5: L3 MUST fail closed when (a) JPEG cannot decode for local OCR, and (b) forbidden button appears on fresh pre-tap read.
        let safeVLM = MockVisionClient(proposal: VisionDismissProposal(isPromoPopup: true, closeX: 500, closeY: 760, reason: "X"))
        let tBadJPEG = MockICtrlTransport(
            pageSources: [.object(["source": .string(base)])],
            screenshotBytes: Data([0xFF, 0xD8, 0xFF, 0xD9])
        )
        let dBadJPEG = PopupDismisser(transport: tBadJPEG, bundleID: "test", visionClient: safeVLM, sleepHandler: { _ in })
        #expect(try await dBadJPEG.dismissVisiblePopup(screen: screen, contextLabel: "b5-badjpeg") == .noSafeTarget)
        #expect((await tBadJPEG.taps).isEmpty)

        let freshForbidden = base + "  Button, label: '立即领取', {{120, 700}, {200, 50}}"
        let tShifted = MockICtrlTransport(
            pageSources: [.object(["source": .string(base)]), .object(["source": .string(freshForbidden)])],
            screenTexts: [.object(["items": .array([])]), .object(["items": .array([])])]
        )
        let dShifted = PopupDismisser(transport: tShifted, bundleID: "test", visionClient: safeVLM, sleepHandler: { _ in })
        #expect(try await dShifted.dismissVisiblePopup(screen: screen, contextLabel: "b5-shifted") == .noSafeTarget)
        #expect((await tShifted.taps).isEmpty)

        // B2: password prompt alongside 钱包 during passiveAuthWait MUST hard-stop with zero taps after prompt;
        // CAPTCHA during WeChat detail MUST rethrow immediately with ZERO back swipes!
        let srcPass = [
            base + "  Button, label: '我', {{120, 300}, {200, 40}}",
            base + "  Button, label: '服务', {{120, 300}, {200, 40}}",
            base + "  Button, label: '钱包', {{120, 300}, {200, 40}}\n  StaticText, {{30, 200}, {200, 30}}, label: '请输入密码'",
        ].map { JSONValue.object(["source": .string($0)]) }
        let tPass = MockICtrlTransport(pageSources: srcPass)
        let optsAuth = ICtrlPhoneOptions(apps: ["wechat"], navigate: true, readDetails: true, readBalances: false, authWaitSeconds: 10.0)
        let cPass = ICtrlPhoneCollector(collectorName: "test", options: optsAuth, transport: tPass, knownCache: .init(url: nil), debugDir: nil, sleepHandler: { _ in })
        await #expect(throws: ICtrlTransportError.self) {
            _ = try await cPass.collect()
        }
        // Only 2 taps ('我' and '服务') before password prompt stopped it; '钱包' MUST NOT be tapped!
        #expect((await tPass.taps).count == 2)

        let srcDetailCaptcha: [JSONValue] = [
            .object(["source": .string(base + "  Button, label: '我', {{120, 300}, {200, 40}}")]),
            .object(["source": .string(base + "  Button, label: '服务', {{120, 300}, {200, 40}}")]),
            .object(["source": .string(base + "  Button, label: '钱包', {{120, 300}, {200, 40}}")]),
            .object(["source": .string(base + "  Button, label: '账单', {{120, 300}, {200, 40}}")]),
            .object(["source": .string(base + "  Button, label: 'Harbor Tea,12月30日12点10分,支出38.00元,按钮', {{16, 240}, {360, 60}}")]),
            .object(["blocked_by": .string("captcha")]),
        ]
        let tCap = MockICtrlTransport(pageSources: srcDetailCaptcha)
        let cCap = ICtrlPhoneCollector(collectorName: "test", options: optsAuth, transport: tCap, knownCache: .init(url: nil), debugDir: nil, sleepHandler: { _ in })
        await #expect(throws: ICtrlTransportError.self) {
            _ = try await cCap.collect(referenceDate: Date(timeIntervalSince1970: 1_798_711_200))
        }
        #expect((await tCap.swipes).isEmpty)

        // B9: navigate: false MUST refuse with zero taps.
        let tNoNav = MockICtrlTransport(pageSources: [.object(["source": .string(base)])])
        let cNoNav = ICtrlPhoneCollector(
            collectorName: "test",
            options: ICtrlPhoneOptions(apps: ["wechat"], navigate: false),
            transport: tNoNav,
            knownCache: .init(url: nil),
            debugDir: nil,
            sleepHandler: { _ in }
        )
        await #expect(throws: ICtrlTransportError.self) {
            _ = try await cNoNav.collect()
        }
        #expect((await tNoNav.taps).isEmpty)

        // B6 + S3: custom Vision endpoint MUST NOT receive unrelated OPENAI_API_KEY, and invalid URLs MUST be rejected.
        let vcCustom = VisionConfig(provider: .openAICompatible, baseURL: "https://custom.invalid/v1", apiKeyEnv: "MISSING_CUSTOM_KEY")
        #expect(vcCustom.resolvedAPIKey(env: ["OPENAI_API_KEY": "unrelated-secret", "DEEPSEEK_API_KEY": "other-secret"]) == nil)
        let vcLocal = VisionConfig(provider: .openAICompatible, baseURL: "http://127.0.0.1:11434/v1")
        #expect(vcLocal.resolvedAPIKey(env: ["OPENAI_API_KEY": "unrelated-secret"]) == nil)
        #expect((try? OpenAICompatibleVisionClient(baseURL: "https://user@example.invalid:99999/v1", model: "x", apiKey: nil)) == nil)
        #expect((try? OpenAICompatibleVisionClient(baseURL: "https:///v1", model: "x", apiKey: nil)) == nil)
        #expect((try? OpenAICompatibleVisionClient(baseURL: "http://example.invalid/v1", model: "x", apiKey: nil)) == nil)

        // S2: exact Decimal precision without Double rounding loss.
        let hugeHuabei = BillParsers.makeHuabeiSnapshot(available: "0.00", total: "90071992547409.93", timestamp: "2026-12-31T00:00:00", sourceFile: "test")
        #expect(hugeHuabei?.amount == "-90071992547409.93")
    }

    @Test("Round 2 regressions: R2-B1 login-password hard-stop, R2-B2 L3 empty/resized frame refusal, R2-B3 leading-slash URL isolation, R2-B4 Alipay list direction & 56pt merchant, R2-B5 Alipay mistap preserves earlier txn, R2-S1 Chinese debug snapshot pruning")
    func round2Regressions() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        let base = "Application, {{0, 0}, {440, 956}}\n"

        // R2-B1: "请输入登录密码" during passiveAuthWait MUST hard-stop immediately before tapping 钱包,
        // while a genuine WeChat Face ID lock screen showing BOTH "使用面容ID解锁" and fallback "验证支付密码"
        // MUST wait passively (zero taps) until cleared, and CAPTCHA alongside Face ID MUST still hard-stop.
        #expect(try PopupSafety.checkPassiveBiometricOrThrow(
            nodes: [
                AccessibilityNode(type: "StaticText", label: "使用面容ID解锁", frame: PointRect(x: 100, y: 300, width: 240, height: 30)),
                AccessibilityNode(type: "Button", label: "验证支付密码", frame: PointRect(x: 120, y: 480, width: 200, height: 44)),
            ],
            ocrItems: []
        ) == true)
        #expect(throws: ICtrlTransportError.self) {
            _ = try PopupSafety.checkPassiveBiometricOrThrow(
                nodes: [
                    AccessibilityNode(type: "StaticText", label: "使用面容ID解锁", frame: PointRect(x: 100, y: 300, width: 240, height: 30)),
                    AccessibilityNode(type: "StaticText", label: "请完成图形验证码", frame: PointRect(x: 100, y: 360, width: 240, height: 30)),
                ],
                ocrItems: []
            )
        }
        let loginPassSrc = [
            base + "  Button, label: '我', {{120, 300}, {200, 40}}",
            base + "  Button, label: '服务', {{120, 300}, {200, 40}}",
            base + "  Button, label: '钱包', {{120, 300}, {200, 40}}\n  StaticText, {{30, 200}, {200, 30}}, label: '请输入登录密码'",
        ].map { JSONValue.object(["source": .string($0)]) }
        let tLoginPass = MockICtrlTransport(pageSources: loginPassSrc)
        let cLoginPass = ICtrlPhoneCollector(
            collectorName: "test",
            options: ICtrlPhoneOptions(apps: ["wechat"], navigate: true, readDetails: true, readBalances: false, authWaitSeconds: 10.0),
            transport: tLoginPass,
            knownCache: .init(url: nil),
            debugDir: nil,
            sleepHandler: { _ in }
        )
        await #expect(throws: ICtrlTransportError.self) {
            _ = try await cLoginPass.collect()
        }
        #expect((await tLoginPass.taps).count == 2)

        // R2-B2: L3 MUST refuse to tap if fresh pre-tap page is empty `{}` OR resized to 393x852 (.fallback size).
        let vlm = MockVisionClient(proposal: VisionDismissProposal(isPromoPopup: true, closeX: 500, closeY: 760, reason: "X"))
        let tResized = MockICtrlTransport(
            pageSources: [
                .object(["source": .string(base)]),
                .object(["source": .string("Application, {{0, 0}, {393, 852}}\n")]),
            ],
            screenTexts: [.object(["items": .array([])]), .object(["items": .array([])])]
        )
        let dResized = PopupDismisser(transport: tResized, bundleID: "test", visionClient: vlm, sleepHandler: { _ in })
        #expect(try await dResized.dismissVisiblePopup(screen: screen, contextLabel: "r2-b2-resize") == .noSafeTarget)
        #expect((await tResized.taps).isEmpty)

        let tEmpty = MockICtrlTransport(
            pageSources: [.object(["source": .string(base)]), .object([:])],
            screenTexts: [.object(["items": .array([])]), .object(["items": .array([])])]
        )
        let dEmpty = PopupDismisser(transport: tEmpty, bundleID: "test", visionClient: vlm, sleepHandler: { _ in })
        #expect(try await dEmpty.dismissVisiblePopup(screen: screen, contextLabel: "r2-b2-empty") == .noSafeTarget)
        #expect((await tEmpty.taps).isEmpty)

        // R2-B3: leading-slash malformed base_url MUST reject in BOTH resolvedAPIKey and OpenAICompatibleVisionClient.
        let slashVC = VisionConfig(provider: .openAICompatible, baseURL: "/https://example.invalid/v1")
        #expect(slashVC.resolvedAPIKey(env: ["DEEPSEEK_API_KEY": "fixture", "OPENAI_API_KEY": "fixture"]) == nil)
        #expect((try? OpenAICompatibleVisionClient(baseURL: "/https://example.invalid/v1", model: "x", apiKey: nil)) == nil)

        // R2-B4: Alipay list-only mode treats unsigned amount as "in", captures 56pt-above merchant, and agrees with rowMatchesAlipayDetail.
        let listItems: [OCRItem] = [
            OCRItem(label: "全部", centerX: 60, centerY: 140),
            OCRItem(label: "支出 30.00", centerX: 300, centerY: 200),
            OCRItem(label: "Harbor Tea", centerX: 60, centerY: 254),
            OCRItem(label: "10.00", centerX: 360, centerY: 254),
            OCRItem(label: "今天 12:10", centerX: 100, centerY: 310),
        ]
        let listRows = BillParsers.alipayListRows(items: listItems, screen: screen, today: CalendarDay(year: 2026, month: 12, day: 31))
        #expect(listRows.count == 1)
        let listEv = BillParsers.makeAlipayListOnlyEvent(row: listRows[0], items: listItems, screen: screen, sourceFile: "test")
        #expect(listEv?.direction == "in")
        #expect(listEv?.amount == "10.00")
        #expect(listEv?.merchant == "Harbor Tea")
        if let listEv {
            #expect(BillParsers.rowMatchesAlipayDetail(row: listRows[0], event: listEv) == true)
        }

        // R2-B5: Mistapping Row B and landing on Row A's detail MUST NOT revoke already-collected Row A!
        func alipayDetail(_ id: String, _ amount: String) -> JSONValue {
            .object(["source": .string(base + """
            StaticText, label: '账单详情', {{10, 90}, {100, 30}}
            StaticText, label: 'Harbor Tea', {{100, 160}, {100, 30}}
            StaticText, label: '支出\(amount)元', {{110, 200}, {100, 30}}
            StaticText, label: '支付时间', {{10, 300}, {90, 30}}
            StaticText, label: '2026-12-31 12:10:05', {{150, 300}, {210, 30}}
            StaticText, label: '订单号', {{10, 400}, {90, 30}}
            StaticText, label: '\(id)', {{150, 400}, {210, 30}}
            """)])
        }
        let minePage = JSONValue.object(["source": .string(base + "  Button, label: '我的', {{120, 860}, {80, 40}}")])
        let billBtnPage = JSONValue.object(["source": .string(base + "  Button, label: '账单', {{120, 300}, {100, 40}}")])
        let backPage = JSONValue.object(["source": .string(base + "  Button, label: '返回', {{20, 60}, {40, 40}}")])
        let ocrList = JSONValue.object(["items": .array([
            .object(["label": .string("搜索交易记录"), "x": .int(80), "y": .int(100)]),
            .object(["label": .string("全部"), "x": .int(60), "y": .int(140)]),
            .object(["label": .string("支出 30.00"), "x": .int(300), "y": .int(200)]),
            .object(["label": .string("Harbor Tea"), "x": .int(60), "y": .int(254)]),
            .object(["label": .string("-10.00"), "x": .int(360), "y": .int(254)]),
            .object(["label": .string("今天 12:10"), "x": .int(100), "y": .int(310)]),
            .object(["label": .string("-20.00"), "x": .int(360), "y": .int(354)]),
            .object(["label": .string("今天 12:09"), "x": .int(100), "y": .int(410)]),
            .object(["label": .string("12-20 12:10"), "x": .int(100), "y": .int(510)]),
        ])])
        let tMistap = MockICtrlTransport(
            pageSources: [
                minePage, billBtnPage,
                alipayDetail("A", "10.00"), backPage,
                // Row B mistaps and shows Row A's detail (10.00 != 20.00), then retries and shows Row B cleanly:
                alipayDetail("A", "10.00"), backPage,
                alipayDetail("B", "20.00"), backPage,
            ],
            screenTexts: [ocrList]
        )
        let cMistap = ICtrlPhoneCollector(
            collectorName: "test",
            options: ICtrlPhoneOptions(apps: ["alipay"], navigate: true, readDetails: true, readBalances: false),
            transport: tMistap,
            knownCache: .init(url: nil),
            debugDir: nil,
            sleepHandler: { _ in }
        )
        let collectedMistap = try await cMistap.collectAlipay(
            initialScreen: screen,
            sourceFile: "test",
            today: CalendarDay(year: 2026, month: 12, day: 31),
            since: CalendarDay(year: 2026, month: 12, day: 29),
            timestamp: "2026-12-31T12:11:00"
        )
        #expect(collectedMistap.map(\.tradeNo) == ["A", "B"])

        // R2-S1: Chinese context labels produce ASCII snapshot filenames that get properly pruned to <= 10 groups.
        let pruneDir = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-r2s1-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: pruneDir) }
        for i in 0 ..< 12 {
            // Distinct label suffix per call ensures 12 unique stems even within the same second.
            VisionClientFactory.saveDebugSnapshot(label: "WeChat 钱包-\(i)", jpegData: nil, pageSource: "", ocrItems: [], debugDir: pruneDir)
        }
        let remainingJSONs = ((try? FileManager.default.contentsOfDirectory(atPath: pruneDir.path)) ?? []).filter { $0.hasSuffix(".json") }
        #expect(remainingJSONs.count == 10)
    }

    @Test("Top notification banner guard waits passively for SpringBoard/in-app banners and refuses persistent banners")
    func topNotificationBannerGuard() async throws {
        let screen = ScreenSize(width: 440, height: 956)
        let target = PointRect(x: 370, y: 62, width: 52, height: 40)

        // Normal NavigationBar (44pt) does NOT trigger a false positive.
        let normalApp = """
        Application, label: 'WeChat', {{0, 0}, {440, 956}}
          Window, {{0, 0}, {440, 956}}
            NavigationBar, {{0, 59}, {440, 44}}
              Button, label: '账单', {{370, 62}, {52, 40}}
        """
        #expect(PopupSafety.hasTopNotificationBanner(springboardSource: "", appSource: normalApp, target: target, screen: screen) == false)

        // SpringBoard push banner triggers detection.
        let sbBanner = """
        Application, label: 'SpringBoard', {{0, 0}, {440, 956}}
          Window, {{0, 0}, {440, 956}}
            Other, label: 'NotificationShortLookView', {{12, 54}, {416, 86}}
        """
        #expect(PopupSafety.hasTopNotificationBanner(springboardSource: sbBanner, appSource: normalApp, target: target, screen: screen) == true)

        // In-app secondary overlay window (WeChat top message banner) triggers detection.
        let inAppBanner = normalApp + "\n" + """
          Window, {{0, 0}, {440, 956}}
            Other, {{12, 50}, {416, 82}}
              StaticText, label: 'Friend: hello', {{72, 68}, {280, 24}}
        """
        #expect(PopupSafety.hasTopNotificationBanner(springboardSource: "", appSource: inAppBanner, target: target, screen: screen) == true)

        // safeTapNode waits passively until the SpringBoard banner disappears, then taps the top-bar button once.
        let tWait = MockICtrlTransport(
            pageSources: [
                .object(["source": .string(normalApp)]),
                .object(["source": .string(normalApp)]),
            ],
            springboardSources: [
                .object(["source": .string(sbBanner)]),
                .object(["source": .string(sbBanner)]),
                .object(["source": .string("Application, label: 'SpringBoard', {{0, 0}, {440, 956}}")]),
            ]
        )
        let collector = ICtrlPhoneCollector(
            collectorName: "test",
            options: ICtrlPhoneOptions(apps: ["wechat"], navigate: true),
            transport: tWait,
            knownCache: .init(url: nil),
            debugDir: nil,
            sleepHandler: { _ in }
        )
        let billBtn = AccessibilityNode(type: "Button", label: "账单", frame: target)
        try await collector.safeTapNode(billBtn, bundleID: ICtrlPhoneCollector.wechatBundleID, screen: screen, currentSource: normalApp)
        #expect((await tWait.taps).count == 1)

        // Persistent banner that never disappears fails closed with zero taps.
        let tPersistent = MockICtrlTransport(
            pageSources: [.object(["source": .string(normalApp)])],
            springboardSources: [.object(["source": .string(sbBanner)])]
        )
        let collector2 = ICtrlPhoneCollector(
            collectorName: "test",
            options: ICtrlPhoneOptions(apps: ["wechat"], navigate: true),
            transport: tPersistent,
            knownCache: .init(url: nil),
            debugDir: nil,
            sleepHandler: { _ in }
        )
        await #expect(throws: ICtrlTransportError.self) {
            try await collector2.safeTapNode(billBtn, bundleID: ICtrlPhoneCollector.wechatBundleID, screen: screen, currentSource: normalApp)
        }
        #expect((await tPersistent.taps).isEmpty)
    }

    @Test("Alipay detail parser classifies QR receipts, marketplace payouts, and bank withdrawals accurately")
    func alipayDetailDirectionAndPaymentMethods() throws {
        let screen = ScreenSize(width: 440, height: 956)
        func parseNodes(_ body: String, listHint: String? = nil) -> CapturedEvent? {
            let src = "Application, {{0, 0}, {440, 956}}\n" + body
            let nodes = ScreenGeometry.parseSourceNodes(src, includeUnlabeled: false)
            return BillParsers.parseAlipayDetailEvent(
                topNodes: nodes,
                nodes: nodes,
                ocrItems: [],
                screen: screen,
                sourceFile: "events/test.jsonl",
                listAmountHint: listHint
            )
        }

        // 1. QR code receipt without "收入" prefix on amount still resolves as "in" + captures 收款到.
        let qrEv = parseNodes("""
        StaticText, label: '账单详情', {{10, 90}, {100, 30}}
        StaticText, label: 'Atlas Peer', {{100, 160}, {120, 30}}
        StaticText, label: '49.90元', {{110, 200}, {100, 30}}
        StaticText, label: '商品说明', {{10, 260}, {90, 30}}
        StaticText, label: '收钱码收款', {{150, 260}, {160, 30}}
        StaticText, label: '收款到', {{10, 300}, {90, 30}}
        StaticText, label: '账户余额', {{150, 300}, {120, 30}}
        StaticText, label: '创建时间', {{10, 340}, {90, 30}}
        StaticText, label: '2026-12-31 19:10:05', {{150, 340}, {210, 30}}
        StaticText, label: '订单号', {{10, 380}, {90, 30}}
        StaticText, label: '2026123122001439011678000001', {{150, 380}, {240, 30}}
        """)
        #expect(qrEv?.direction == "in")
        #expect(qrEv?.paymentMethod == "账户余额")

        // 2. Second-hand sale payout with unsigned detail amount uses matching "+240.00" list hint + captures 入账账户.
        let payoutEv = parseNodes("""
        StaticText, label: '账单详情', {{10, 90}, {100, 30}}
        StaticText, label: 'Buyer A', {{100, 160}, {120, 30}}
        StaticText, label: '240.00元', {{110, 200}, {100, 30}}
        StaticText, label: '商品说明', {{10, 260}, {90, 30}}
        StaticText, label: 'Mechanical Keyboard', {{150, 260}, {180, 30}}
        StaticText, label: '入账账户', {{10, 300}, {90, 30}}
        StaticText, label: '账户余额', {{150, 300}, {120, 30}}
        StaticText, label: '创建时间', {{10, 340}, {90, 30}}
        StaticText, label: '2026-12-31 18:10:05', {{150, 340}, {210, 30}}
        StaticText, label: '订单号', {{10, 380}, {90, 30}}
        StaticText, label: '2026123122001439011678000002', {{150, 380}, {240, 30}}
        """, listHint: "+240.00")
        #expect(payoutEv?.direction == "in")
        #expect(payoutEv?.paymentMethod == "账户余额")

        // 3. Bank withdrawal stays "neutral" (even if list hint had +) and captures 到账银行.
        let withdrawEv = parseNodes("""
        StaticText, label: '账单详情', {{10, 90}, {100, 30}}
        StaticText, label: 'Example Bank', {{100, 160}, {120, 30}}
        StaticText, label: '640.46元', {{110, 200}, {100, 30}}
        StaticText, label: '到账银行', {{10, 300}, {90, 30}}
        StaticText, label: 'Example Bank(1111)', {{150, 300}, {180, 30}}
        StaticText, label: '创建时间', {{10, 340}, {90, 30}}
        StaticText, label: '2026-12-29 23:52:29', {{150, 340}, {210, 30}}
        StaticText, label: '订单号', {{10, 380}, {90, 30}}
        StaticText, label: '2026122922001439011678000003', {{150, 380}, {240, 30}}
        """, listHint: "+640.46")
        #expect(withdrawEv?.direction == "neutral")
        #expect(withdrawEv?.paymentMethod == "Example Bank(1111)")

        // 4. S3 regression: silent detail (no sign, no incoming/refund/transfer cues) exercises listAmountHint directly:
        //    matching "+240.00" -> "in", matching "-240.00" -> "out", mismatched "+999.00" -> stays "neutral".
        let silentBody = """
        StaticText, label: '账单详情', {{10, 90}, {100, 30}}
        StaticText, label: 'Buyer B', {{100, 160}, {120, 30}}
        StaticText, label: '240.00元', {{110, 200}, {100, 30}}
        StaticText, label: '商品说明', {{10, 260}, {90, 30}}
        StaticText, label: 'Desk Lamp', {{150, 260}, {140, 30}}
        StaticText, label: '创建时间', {{10, 340}, {90, 30}}
        StaticText, label: '2026-12-31 18:10:05', {{150, 340}, {210, 30}}
        StaticText, label: '订单号', {{10, 380}, {90, 30}}
        StaticText, label: '2026123122001439011678000005', {{150, 380}, {240, 30}}
        """
        #expect(parseNodes(silentBody, listHint: "+240.00")?.direction == "in")
        #expect(parseNodes(silentBody, listHint: "-240.00")?.direction == "out")
        #expect(parseNodes(silentBody, listHint: "+999.00")?.direction == "neutral")
        #expect(parseNodes(silentBody, listHint: nil)?.direction == "neutral")

        // 5. Explicit outflow detail is NEVER flipped by an opposite-sign list hint, and rowMatchesAlipayDetail rejects the mismatch.
        let conflictEv = try #require(parseNodes("""
        StaticText, label: '账单详情', {{10, 90}, {100, 30}}
        StaticText, label: 'Corner Cafe', {{100, 160}, {120, 30}}
        StaticText, label: '支出18.00元', {{110, 200}, {100, 30}}
        StaticText, label: '创建时间', {{10, 340}, {90, 30}}
        StaticText, label: '2026-12-31 12:00:00', {{150, 340}, {210, 30}}
        StaticText, label: '订单号', {{10, 380}, {90, 30}}
        StaticText, label: '2026123122001439011678000004', {{150, 380}, {240, 30}}
        """, listHint: "+18.00"))
        #expect(conflictEv.direction == "out")
        let inflowRow = AlipayListRow(
            timeItem: OCRItem(label: "今天 12:00", centerX: 100, centerY: 300),
            day: CalendarDay(year: 2026, month: 12, day: 31),
            clock: "12:00",
            listAmount: "+18.00"
        )
        #expect(BillParsers.rowMatchesAlipayDetail(row: inflowRow, event: conflictEv) == false)
    }
}
