import CoreGraphics
import Foundation
import ImageIO
import Vision

/// Parsed vision-model proposal for dismissing an unfamiliar promo popup.
public struct VisionDismissProposal: Equatable, Sendable {
    public let isPromoPopup: Bool
    /// Normalized horizontal coordinate in `[0, 1000]`.
    public let closeX: Double?
    /// Normalized vertical coordinate in `[0, 1000]`.
    public let closeY: Double?
    public let reason: String

    public init(isPromoPopup: Bool, closeX: Double?, closeY: Double?, reason: String = "") {
        self.isPromoPopup = isPromoPopup
        self.closeX = closeX
        self.closeY = closeY
        self.reason = reason
    }

    public func logicalPoint(in screen: ScreenSize) -> (x: Double, y: Double)? {
        guard isPromoPopup, let cx = closeX, let cy = closeY,
              cx >= 0, cx <= 1000, cy >= 0, cy <= 1000
        else {
            return nil
        }
        return (cx / 1000.0 * screen.width, cy / 1000.0 * screen.height)
    }
}

/// Protocol for Layer-3 VLM popup close-button locators (OpenAI-compatible & Gemini native).
public protocol PopupVisionClient: Sendable {
    func locatePromoCloseButton(jpegData: Data, screen: ScreenSize, contextLabel: String) async throws -> VisionDismissProposal
}

/// Errors raised when local macOS `Vision.framework` OCR cannot decode or analyze a screenshot.
public enum LocalVisionOCRError: Error, Equatable, Sendable {
    case invalidImageData
    case recognitionFailed(String)
}

/// Native macOS `Vision.framework` local OCR helper for zero-network safety verification and text extraction.
public enum LocalVisionOCR {
    public static func recognizeText(in imageData: Data, screen: ScreenSize) throws -> [OCRItem] {
        guard let source = CGImageSourceCreateWithData(imageData as CFData, nil),
              let cgImage = CGImageSourceCreateImageAtIndex(source, 0, nil)
        else {
            throw LocalVisionOCRError.invalidImageData
        }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        request.usesLanguageCorrection = false

        let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
        do {
            try handler.perform([request])
        } catch {
            throw LocalVisionOCRError.recognitionFailed(error.localizedDescription)
        }
        guard let observations = request.results else { return [] }
        var items: [OCRItem] = []
        items.reserveCapacity(observations.count)
        for obs in observations {
            guard let candidate = obs.topCandidates(1).first else { continue }
            let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !text.isEmpty else { continue }
            // Vision boundingBox uses bottom-left normalized origin; flip Y to iOS top-left points.
            let bb = obs.boundingBox
            let x = Double(bb.origin.x) * screen.width
            let y = (1.0 - Double(bb.origin.y + bb.size.height)) * screen.height
            let w = Double(bb.size.width) * screen.width
            let h = Double(bb.size.height) * screen.height
            let rect = PointRect(x: x, y: y, width: max(w, 1.0), height: max(h, 1.0))
            items.append(OCRItem(label: text, centerX: rect.centerX, centerY: rect.centerY, frame: rect))
        }
        return items
    }
}

/// Shared prompt and strict JSON parser for VLM popup close-button detection.
public enum VisionPopupPrompt {
    public static func makePrompt(contextLabel: String) -> String {
        """
        Inspect this mobile app screenshot (context: \(contextLabel)).
        Determine whether a dismissible promotional/marketing/announcement popup modal is blocking the main screen.
        NEVER mark login, Face ID, password, CAPTCHA, security check, or payment confirmation prompts as promo popups (return is_promo_popup=false for all of them).
        If and only if there is a clearly visible dismiss/close button (such as an "X" / "×" circle below or at the corner of the modal, "关闭", "我知道了", "跳过", "暂不", "以后再说", "残忍拒绝"), return its exact center in normalized 0..1000 image coordinates (0,0 = top-left, 1000,1000 = bottom-right).
        Respond with ONLY one JSON object, no markdown fences:
        {"is_promo_popup": true, "close_x": 500, "close_y": 760, "reason": "bottom center X button"}
        or:
        {"is_promo_popup": false, "close_x": null, "close_y": null, "reason": "no promo popup"}
        """
    }

    public static func parseProposal(from rawText: String) -> VisionDismissProposal? {
        let trimmed = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let start = trimmed.firstIndex(of: "{"),
              let end = trimmed.lastIndex(of: "}")
        else {
            return nil
        }
        let jsonSlice = String(trimmed[start ... end])
        guard let data = jsonSlice.data(using: .utf8),
              let obj = try? JSONValue.decode(from: data)
        else {
            return nil
        }
        guard let isPromo = obj["is_promo_popup"]?.boolValue else { return nil }
        let cx = obj["close_x"]?.doubleValue
        let cy = obj["close_y"]?.doubleValue
        let reason = obj["reason"]?.stringValue ?? ""
        return VisionDismissProposal(isPromoPopup: isPromo, closeX: cx, closeY: cy, reason: reason)
    }
}

/// OpenAI-compatible Vision client supporting DeepSeek (`deepseek-flash`), Qwen-VL, GPT-4.1-mini, OpenRouter, and local Ollama.
public struct OpenAICompatibleVisionClient: PopupVisionClient {
    public typealias HTTPTransport = @Sendable (URLRequest) async throws -> (Data, URLResponse)

    public let endpointURL: URL
    public let model: String
    public let apiKey: String?
    private let transport: HTTPTransport

    public init(
        baseURL: String,
        model: String,
        apiKey: String?,
        transport: HTTPTransport? = nil
    ) throws {
        var trimmedBase = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        while trimmedBase.hasSuffix("/") { trimmedBase.removeLast() }
        let fullString = trimmedBase.hasSuffix("/chat/completions") ? trimmedBase : "\(trimmedBase)/chat/completions"
        guard let url = Self.validatedEndpointURL(fullString) else {
            throw ConfigError.invalidConfig("Vision base_url must be a valid https:// or local http://127.0.0.1/localhost URL without credentials: \(baseURL)")
        }
        let trimmedModel = model.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedModel.isEmpty else {
            throw ConfigError.invalidConfig("Vision model must not be empty")
        }
        self.endpointURL = url
        self.model = trimmedModel
        self.apiKey = apiKey?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.transport = transport ?? { request in
            try await URLSession.shared.data(for: request)
        }
    }

    static func validatedEndpointURL(_ raw: String) -> URL? {
        guard let comps = URLComponents(string: raw),
              let scheme = comps.scheme?.lowercased(),
              let host = comps.host, !host.isEmpty,
              comps.user == nil, comps.password == nil,
              scheme == "https" || (scheme == "http" && isLoopback(host)),
              let url = comps.url
        else {
            return nil
        }
        if let port = comps.port, !(1 ... 65535).contains(port) {
            return nil
        }
        // Reject explicit out-of-range or malformed port tokens in the authority string.
        let afterScheme = raw.components(separatedBy: "://").dropFirst().joined(separator: "://")
        let authority = afterScheme.split(separator: "/", maxSplits: 1).first.map(String.init) ?? ""
        if let colon = authority.lastIndex(of: ":"), !authority[colon...].contains("]") {
            let portStr = String(authority[authority.index(after: colon)...])
            guard let portNum = Int(portStr), (1 ... 65535).contains(portNum) else {
                return nil
            }
        }
        return url
    }

    public func locatePromoCloseButton(
        jpegData: Data,
        screen: ScreenSize,
        contextLabel: String
    ) async throws -> VisionDismissProposal {
        let b64 = jpegData.base64EncodedString()
        let payload: [String: Any] = [
            "model": model,
            "temperature": 0.0,
            "max_tokens": 1536,
            "messages": [
                [
                    "role": "user",
                    "content": [
                        ["type": "text", "text": VisionPopupPrompt.makePrompt(contextLabel: contextLabel)],
                        ["type": "image_url", "image_url": ["url": "data:image/jpeg;base64,\(b64)"]],
                    ],
                ],
            ],
        ]
        var req = URLRequest(url: endpointURL)
        req.httpMethod = "POST"
        req.timeoutInterval = 20.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let apiKey, !apiKey.isEmpty {
            req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        }
        req.httpBody = try JSONSerialization.data(withJSONObject: payload, options: [.withoutEscapingSlashes])

        let (data, response) = try await Self.sendWithRetry(req, transport: transport)
        guard let http = response as? HTTPURLResponse, (200 ..< 300).contains(http.statusCode) else {
            let code = (response as? HTTPURLResponse)?.statusCode ?? -1
            throw ICtrlTransportError.transportFailed("Vision endpoint HTTP \(code)")
        }
        let decoded = try JSONValue.decode(from: data)
        let text = decoded["choices"]?.arrayValue?.first?["message"]?["content"]?.stringValue ?? ""
        return VisionPopupPrompt.parseProposal(from: text)
            ?? VisionDismissProposal(isPromoPopup: false, closeX: nil, closeY: nil, reason: "unparseable_response")
    }

    private static func isLoopback(_ host: String?) -> Bool {
        guard let host = host?.lowercased() else { return false }
        return host == "127.0.0.1" || host == "localhost" || host == "::1"
    }

    static func sendWithRetry(_ req: URLRequest, transport: HTTPTransport) async throws -> (Data, URLResponse) {
        var lastResult: (Data, URLResponse)?
        for attempt in 0 ..< 2 {
            let (data, response) = try await transport(req)
            lastResult = (data, response)
            if let http = response as? HTTPURLResponse,
               [429, 500, 502, 503, 504].contains(http.statusCode),
               attempt == 0
            {
                try? await Task.sleep(for: .milliseconds(700))
                continue
            }
            return (data, response)
        }
        return lastResult!
    }
}

/// Google Gemini native `:generateContent` Vision client (`gemini-3.5-flash-lite`, `gemini-3.5-flash`, etc.).
public struct GeminiVisionClient: PopupVisionClient {
    public typealias HTTPTransport = @Sendable (URLRequest) async throws -> (Data, URLResponse)

    public let endpointURL: URL
    public let apiKey: String
    private let transport: HTTPTransport

    public init(
        model: String = "gemini-3.5-flash-lite",
        apiKey: String,
        transport: HTTPTransport? = nil
    ) throws {
        let trimmedModel = model.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedModel.isEmpty,
              trimmedModel.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "." || $0 == "_") })
        else {
            throw ConfigError.invalidConfig("Invalid Gemini model identifier: \(model)")
        }
        let trimmedKey = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedKey.isEmpty else {
            throw ConfigError.invalidConfig("Missing Gemini API key (set vision.api_key or GEMINI_API_KEY)")
        }
        guard let url = URL(string: "https://generativelanguage.googleapis.com/v1beta/models/\(trimmedModel):generateContent") else {
            throw ConfigError.invalidConfig("Invalid Gemini endpoint URL")
        }
        self.endpointURL = url
        self.apiKey = trimmedKey
        self.transport = transport ?? { request in
            try await URLSession.shared.data(for: request)
        }
    }

    public func locatePromoCloseButton(
        jpegData: Data,
        screen: ScreenSize,
        contextLabel: String
    ) async throws -> VisionDismissProposal {
        let payload: [String: Any] = [
            "contents": [
                [
                    "role": "user",
                    "parts": [
                        ["text": VisionPopupPrompt.makePrompt(contextLabel: contextLabel)],
                        [
                            "inline_data": [
                                "mime_type": "image/jpeg",
                                "data": jpegData.base64EncodedString(),
                            ],
                        ],
                    ],
                ],
            ],
            "generationConfig": [
                "temperature": 0.0,
                "maxOutputTokens": 1024,
                "responseMimeType": "application/json",
            ],
        ]
        var req = URLRequest(url: endpointURL)
        req.httpMethod = "POST"
        req.timeoutInterval = 20.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue(apiKey, forHTTPHeaderField: "x-goog-api-key")
        req.httpBody = try JSONSerialization.data(withJSONObject: payload, options: [.withoutEscapingSlashes])

        var (data, response) = try await OpenAICompatibleVisionClient.sendWithRetry(req, transport: transport)
        // If flash-lite still returns transient 503/429, try gemini-3.5-flash once before failing soft.
        if let http = response as? HTTPURLResponse,
           [429, 503].contains(http.statusCode),
           endpointURL.absoluteString.contains("/gemini-3.5-flash-lite:generateContent"),
           let fallbackURL = URL(string: endpointURL.absoluteString.replacingOccurrences(of: "/gemini-3.5-flash-lite:generateContent", with: "/gemini-3.5-flash:generateContent"))
        {
            var fallbackReq = req
            fallbackReq.url = fallbackURL
            (data, response) = try await transport(fallbackReq)
        }
        guard let http = response as? HTTPURLResponse, (200 ..< 300).contains(http.statusCode) else {
            let code = (response as? HTTPURLResponse)?.statusCode ?? -1
            throw ICtrlTransportError.transportFailed("Gemini Vision HTTP \(code)")
        }
        let decoded = try JSONValue.decode(from: data)
        let parts = decoded["candidates"]?.arrayValue?.first?["content"]?["parts"]?.arrayValue ?? []
        let text = parts
            .filter { $0["thought"]?.boolValue != true }
            .compactMap { $0["text"]?.stringValue }
            .joined(separator: "\n")
        return VisionPopupPrompt.parseProposal(from: text)
            ?? VisionDismissProposal(isPromoPopup: false, closeX: nil, closeY: nil, reason: "unparseable_response")
    }
}

/// Factory building the optional L3 Vision client from `VisionConfig` plus Layer-4 debug snapshot saver.
public enum VisionClientFactory {
    public static func makeClient(from config: VisionConfig) -> (any PopupVisionClient)? {
        switch config.provider {
        case .disabled:
            return nil
        case .openAICompatible:
            let baseURL = config.baseURL.isEmpty ? "https://api.deepseek.com/v1" : config.baseURL
            let model = config.model.isEmpty ? "deepseek-flash" : config.model
            return try? OpenAICompatibleVisionClient(
                baseURL: baseURL,
                model: model,
                apiKey: config.resolvedAPIKey()
            )
        case .gemini:
            guard let apiKey = config.resolvedAPIKey(), !apiKey.isEmpty else { return nil }
            let model = config.model.isEmpty ? "gemini-3.5-flash-lite" : config.model
            return try? GeminiVisionClient(model: model, apiKey: apiKey)
        }
    }

    /// Saves a Layer-4 diagnostic bundle (JPEG + `page_source` + OCR) when a popup blocks collection,
    /// retaining at most the 10 most recent owned snapshot groups (never touching unrelated files or directories).
    public static func saveDebugSnapshot(
        label: String,
        jpegData: Data?,
        pageSource: String,
        ocrItems: [OCRItem],
        debugDir: URL
    ) {
        try? FileManager.default.createDirectory(at: debugDir, withIntermediateDirectories: true)
        let stamp = ISO8601DateFormatter().string(from: Date()).replacingOccurrences(of: ":", with: "-")
        let asciiLabel = String(
            label.map { ($0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-")) ? $0 : "_" }
                .prefix(32)
        )
        let safeLabel = asciiLabel.isEmpty ? "snap" : asciiLabel
        let stem = "kinako-debug-\(stamp)-\(safeLabel)"
        if let jpegData, !jpegData.isEmpty {
            try? CollectorPaths.writePrivateAtomic(jpegData, to: debugDir.appendingPathComponent("\(stem).jpg"))
        }
        let meta: [String: Any] = [
            "label": label,
            "page_source": pageSource,
            "ocr_items": ocrItems.map { ["label": $0.label, "x": $0.centerX, "y": $0.centerY] },
        ]
        if let json = try? JSONSerialization.data(withJSONObject: meta, options: [.prettyPrinted, .sortedKeys]) {
            try? CollectorPaths.writePrivateAtomic(json, to: debugDir.appendingPathComponent("\(stem).json"))
        }
        pruneOldDebugFiles(in: debugDir, maxSnapshots: 10)
    }

    private static let snapshotNameRegex = try! NSRegularExpression(
        pattern: #"^kinako-debug-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z-[A-Za-z0-9_-]{1,32}\.(jpg|json)$"#
    )

    private static func pruneOldDebugFiles(in dir: URL, maxSnapshots: Int) {
        guard let urls = try? FileManager.default.contentsOfDirectory(
            at: dir,
            includingPropertiesForKeys: [.contentModificationDateKey, .isRegularFileKey, .isSymbolicLinkKey],
            options: [.skipsHiddenFiles]
        ) else {
            return
        }
        // Group strictly owned regular non-symlink snapshot files by stem; NEVER touch directories or unrelated files.
        var groups: [String: (date: Date, files: [URL])] = [:]
        for url in urls {
            let name = url.lastPathComponent
            let ns = name as NSString
            guard snapshotNameRegex.firstMatch(in: name, range: NSRange(location: 0, length: ns.length)) != nil else {
                continue
            }
            guard let vals = try? url.resourceValues(forKeys: [.contentModificationDateKey, .isRegularFileKey, .isSymbolicLinkKey]),
                  vals.isRegularFile == true,
                  vals.isSymbolicLink != true
            else {
                continue
            }
            let stem = url.deletingPathExtension().lastPathComponent
            let mtime = vals.contentModificationDate ?? .distantPast
            if var existing = groups[stem] {
                if mtime > existing.date { existing.date = mtime }
                existing.files.append(url)
                groups[stem] = existing
            } else {
                groups[stem] = (mtime, [url])
            }
        }
        guard groups.count > maxSnapshots else { return }
        let sortedStems = groups.sorted { $0.value.date > $1.value.date }
        for (_, group) in sortedStems.dropFirst(maxSnapshots) {
            for file in group.files {
                try? FileManager.default.removeItem(at: file)
            }
        }
    }
}
