import Foundation
import Testing
@testable import KinakoCollectorsKit

@Suite("ICtrl Crypto and Event Protocol")
struct ICtrlCryptoAndProtocolTests {
    @Test("ictrl-v1 sealRequest and openResponse round-trip and reject MAC tamper")
    func ictrlEnvelopeRoundTripAndTamperRejection() throws {
        let keyHex = String(repeating: "1a", count: 32)
        let record = ICtrlTokenRecord(tok: "a1b2c3d4", keyHex: keyHex, deviceID: "dev-1", deviceName: "Test iPhone")
        let requestBody = Data(#"{"jsonrpc":"2.0","id":1,"method":"device_info","params":{}}"#.utf8)
        let fixedNonce = Data((0 ..< 16).map { UInt8($0) })

        let (reqEnv, nonce, kMac) = try ICtrlCrypto.sealRequest(
            record: record,
            body: requestBody,
            nonce: fixedNonce,
            timestamp: 1_750_000_000
        )
        #expect(reqEnv["v"] as? Int == 1)
        #expect(reqEnv["tok"] as? String == "a1b2c3d4")
        #expect(reqEnv["nonce"] as? String == ICtrlCrypto.hexEncode(fixedNonce))
        // Cross-checked golden ciphertext & HMAC tag for ictrl-v1 wire compatibility.
        #expect(reqEnv["ct"] as? String == "GAZT0RFvAwgedScO3d/DixadSv0AxD8IF+LUGkT+RO7TauteHeq8FGDcDl4bebmEHX2vnC3C+Cod7uQ=")
        #expect(reqEnv["tag"] as? String == "c70f142d44ba633a4cc0996db3f86b92aa1a238e97479688ab4eccdb3536db86")

        // Simulate iPhone server encrypting the response with `ictrl-v1|enc-resp`.
        let respPlain = Data(#"{"jsonrpc":"2.0","id":1,"result":{"screen_locked":false}}"#.utf8)
        let key = try record.keyBytes()
        var encRespInput = Data()
        encRespInput.append(ICtrlCrypto.labelEncResp)
        encRespInput.append(nonce)
        let kResp = ICtrlCrypto.hmacSHA256(key: key, data: encRespInput)
        let ct = ICtrlCrypto.keystreamXOR(key: kResp, nonce: nonce, data: respPlain)

        var signed = Data("resp".utf8)
        signed.append(nonce)
        signed.append(ct)
        let tag = ICtrlCrypto.hmacSHA256(key: kMac, data: signed)

        let respEnvelope: [String: Any] = [
            "v": 1,
            "ct": ct.base64EncodedString(),
            "tag": ICtrlCrypto.hexEncode(tag),
        ]
        let decrypted = try ICtrlCrypto.openResponse(record: record, envelope: respEnvelope, nonce: nonce, kMac: kMac)
        #expect(decrypted == respPlain)

        // Tampering with a single hex nibble in tag must fail closed.
        var tampered = respEnvelope
        let badTag = (ICtrlCrypto.hexEncode(tag).hasPrefix("0") ? "f" : "0") + ICtrlCrypto.hexEncode(tag).dropFirst()
        tampered["tag"] = badTag
        #expect(throws: ICtrlCryptoError.responseMACMismatch) {
            try ICtrlCrypto.openResponse(record: record, envelope: tampered, nonce: nonce, kMac: kMac)
        }
    }

    @Test("ICtrlDiscovery TXT record parser decodes id and device fields")
    func txtRecordParsing() {
        var raw = Data()
        for kv in ["id=iphone-test-01", "v=1", "name=TestPhone"] {
            let bytes = Data(kv.utf8)
            raw.append(UInt8(bytes.count))
            raw.append(bytes)
        }
        let parsed = ICtrlDiscovery.parseTXTRecord(raw)
        #expect(parsed["id"] == "iphone-test-01")
        #expect(parsed["v"] == "1")
        #expect(parsed["name"] == "TestPhone")
    }

    @Test("EventProtocol parses exact amounts, validates collector names, and computes deterministic SMS trade_no")
    func eventProtocolCanonicalBehavior() throws {
        #expect(try EventProtocol.parseAmount("¥1,234.5") == "1234.50")
        #expect(try EventProtocol.parseAmount("-766.00", allowNegative: true) == "-766.00")
        #expect(try EventProtocol.parseAmount("-0.00", allowNegative: true) == "0.00")
        #expect(try EventProtocol.parseAmount("70.070") == "70.07")
        #expect(throws: EventProtocolError.self) {
            try EventProtocol.parseAmount("-10.00", allowNegative: false)
        }
        #expect(throws: EventProtocolError.self) {
            try EventProtocol.validateCollectorName("../bad")
        }
        #expect(try EventProtocol.validateCollectorName("mac-ictrl_01") == "mac-ictrl_01")

        let t1 = EventProtocol.makeSMSTradeNo(
            channel: "bank-1234",
            time: "2026-12-30T14:22:00",
            amount: "38.50",
            currency: "CNY",
            direction: "out",
            balanceAfter: "500.00"
        )
        let t2 = EventProtocol.makeSMSTradeNo(
            channel: "BANK-1234",
            time: "2026-12-30T14:22:00",
            amount: "38.5",
            currency: "cny",
            direction: "out",
            balanceAfter: "500"
        )
        #expect(t1 == t2)
        #expect(t1.hasPrefix("sms-"))
        #expect(t1.count == 16)

        let ev = CapturedEvent(
            channel: "wechat",
            time: "2026-12-31T10:00:00",
            amount: "13.10",
            direction: "out",
            merchant: "Coffee Shop",
            tradeNo: "42000012345678901234"
        )
        let jsonl = try EventProtocol.encodeJSONL([ev])
        let decoded = try EventProtocol.decodeJSONL(jsonl)
        #expect(decoded == [ev])

        // B14: Strict Event Protocol v1 validation must reject wrong schema_version, missing id, invalid time, or negative txn amount.
        let invalidLine = Data(#"{"schema_version":2,"channel":"wechat","time":"bad","amount":"-2"}"#.utf8)
        #expect(throws: EventProtocolError.self) {
            try EventProtocol.decodeJSONL(invalidLine)
        }
        let missingID = Data(#"{"schema_version":1,"channel":"wechat","time":"2026-12-31T10:00:00","amount":"10.00"}"#.utf8)
        #expect(throws: EventProtocolError.self) {
            try EventProtocol.decodeJSONL(missingID)
        }
    }

    @Test("AWDL raw HTTP parser decodes chunked transfer-encoding and rejects truncated Content-Length")
    func awdlHTTPFraming() throws {
        // B11: chunked transfer-encoding (mixed-case header)
        let chunkedRaw = Data("HTTP/1.1 200 OK\r\nX-IcTrL-DeViCe: dev-9\r\ntRaNsFeR-EnCoDiNg: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n".utf8)
        let (code, body, devID) = try LiveICtrlClient.parseRawHTTPResponse(chunkedRaw)
        #expect(code == 200)
        #expect(body == Data("{}".utf8))
        #expect(devID == "dev-9")

        // B11: truncated Content-Length must throw instead of returning partial JSON.
        let truncRaw = Data("HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{}".utf8)
        #expect(throws: ICtrlTransportError.self) {
            try LiveICtrlClient.parseRawHTTPResponse(truncRaw)
        }

        // R2-S2: truncated chunked trailer must throw instead of succeeding.
        let truncTrailer = Data("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\nX-Partial:".utf8)
        #expect(throws: ICtrlTransportError.self) {
            try LiveICtrlClient.parseRawHTTPResponse(truncTrailer)
        }
        // Complete chunked trailer with terminating CRLF succeeds.
        let validTrailer = Data("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\nX-Check: ok\r\n\r\n".utf8)
        let (tCode, tBody, _) = try LiveICtrlClient.parseRawHTTPResponse(validTrailer)
        #expect(tCode == 200)
        #expect(tBody == Data("{}".utf8))
    }
}
