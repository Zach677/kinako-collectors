"""Tests for Kinako Event Protocol v1 codec and normalization."""

from __future__ import annotations

import hashlib
import json
import unittest

from kinako_collectors.protocol import (
    CapturedEvent,
    EventProtocolError,
    NegativeTransactionAmountError,
    assign_id,
    canonical_amount,
    clean,
    clean_preserving_quotes,
    decode_jsonl,
    decode_payload,
    encode_json_envelope,
    encode_jsonl,
    make_fingerprint,
    make_sms_trade_no,
    parse_amount,
    parse_direction,
    parse_status,
    parse_timestamp,
    strip_whitespace,
    validate_collector_name,
)


class EventProtocolTests(unittest.TestCase):
    def test_clean_and_whitespace(self) -> None:
        self.assertEqual(clean('  "Harbor Tea" \t'), "Harbor Tea")
        self.assertEqual(clean("null"), "")
        self.assertEqual(clean(" - "), "")
        self.assertEqual(clean_preserving_quotes('  "Quoted"  '), '"Quoted"')
        self.assertEqual(clean_preserving_quotes("none"), "")
        self.assertEqual(strip_whitespace("Harbor \u3000 Tea\tShop"), "HarborTeaShop")

    def test_timestamp_validation(self) -> None:
        self.assertEqual(parse_timestamp("2026-04-15"), "2026-04-15T00:00:00")
        self.assertEqual(parse_timestamp("2026-04-15 14:30"), "2026-04-15T14:30:00")
        self.assertEqual(parse_timestamp("2026-04-15T14:30:59"), "2026-04-15T14:30:59")
        self.assertEqual(parse_timestamp("2024-02-29 08:15:00"), "2024-02-29T08:15:00")
        with self.assertRaises(EventProtocolError):
            parse_timestamp("2026-02-29T08:15:00")
        with self.assertRaises(EventProtocolError):
            parse_timestamp("2026-04-15T14:30:00Z")

    def test_amount_normalization(self) -> None:
        self.assertEqual(parse_amount("2"), "2.00")
        self.assertEqual(parse_amount("¥ 1,234.500"), "1234.50")
        self.assertEqual(parse_amount("1.2340"), "1.234")
        self.assertEqual(canonical_amount("-0.00"), "0.00")
        self.assertEqual(parse_amount("-42.100", allow_negative=True), "-42.10")
        with self.assertRaises(NegativeTransactionAmountError):
            parse_amount("-5.00", allow_negative=False)

    def test_exact_high_precision_decimal_without_context_rounding(self) -> None:
        self.assertEqual(
            canonical_amount("-1234567890123456789012345678.91"),
            "-1234567890123456789012345678.91",
        )
        self.assertEqual(
            canonical_amount("1234567890123456789012345678.9100"),
            "1234567890123456789012345678.91",
        )
        self.assertEqual(
            canonical_amount("-0.000000000000000000000000000000"),
            "0.00",
        )
        self.assertEqual(
            parse_amount("-1234567890123456789012345678.9100", allow_negative=True),
            "-1234567890123456789012345678.91",
        )
        self.assertEqual(
            parse_amount("1234567890123456789012345678.9100", allow_negative=False),
            "1234567890123456789012345678.91",
        )
        self.assertEqual(
            parse_amount("-0.000000000000000000000000000000", allow_negative=False),
            "0.00",
        )

    def test_direction_and_status_parsing(self) -> None:
        self.assertEqual(parse_direction("支出"), "out")
        self.assertEqual(parse_direction("debit"), "out")
        self.assertEqual(parse_direction("收入"), "in")
        self.assertEqual(parse_direction("退款收款"), "in")
        self.assertEqual(parse_direction("other"), "neutral")

        self.assertEqual(parse_status("支付成功"), "success")
        self.assertEqual(parse_status("交易关闭"), "closed")
        self.assertEqual(parse_status("未支付"), "failed")
        self.assertEqual(parse_status("已全额退款"), "refunded")
        self.assertEqual(parse_status("CustomState"), "CustomState")

    def test_id_derivation_and_fingerprint(self) -> None:
        self.assertEqual(
            assign_id(
                channel="bank-maple",
                kind="snapshot",
                time="2026-04-15T23:59:59",
                amount="-120.50",
                direction="neutral",
                balance_after="-120.50",
            ),
            "bank-maple:snapshot:2026-04-15T23:59:59:-120.50",
        )
        self.assertEqual(
            assign_id(
                channel="bank-maple",
                kind="txn",
                time="2026-04-15T14:30:00",
                amount="38.50",
                direction="out",
                merchant="Harbor Tea",
                trade_no="TX-9001",
            ),
            "bank-maple:TX-9001",
        )
        expected_fp = make_fingerprint(
            "bank-maple", "2026-04-15T14:30:00", "38.5", "out", "Harbor Tea"
        )
        self.assertEqual(expected_fp, "bank-maple|2026-04-15T14:30:00|38.50|out|HarborTea")
        self.assertEqual(
            assign_id(
                channel="bank-maple",
                kind="txn",
                time="2026-04-15T14:30:00",
                amount="38.50",
                direction="out",
                merchant="Harbor Tea",
            ),
            f"bank-maple:{expected_fp}",
        )

    def test_deterministic_sms_trade_no_matches_kinako_formula(self) -> None:
        trade_no = make_sms_trade_no(
            channel="Bank-Maple",
            time="2026-04-15 14:30",
            amount="38.5",
            currency="cny",
            direction="out",
            balance_after="1200.5",
            prefix="sms-",
        )
        canonical = "bank-maple|2026-04-15T14:30:00|38.50|CNY|out|1200.50"
        expected = "sms-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(trade_no, expected)

    def test_jsonl_encoding_omits_empty_optionals_and_preserves_u2028(self) -> None:
        txn = CapturedEvent(
            channel="bank-maple",
            time="2026-04-15T14:30:00",
            amount="38.50",
            currency="CNY",
            direction="out",
            merchant="Harbor\u2028Tea\u2029Shop",
            source_file="events/mac-chatdb.jsonl",
        )
        snap = CapturedEvent(
            channel="bank-maple",
            kind="snapshot",
            time="2026-04-15T15:00:00",
            amount="-50.00",
            currency="CNY",
            source_file="events/mac-chatdb.jsonl",
        )
        encoded = encode_jsonl([txn, snap])
        self.assertTrue(encoded.endswith(b"\n"))
        self.assertNotIn(b"\\/", encoded)

        raw_lines = encoded.decode("utf-8").split("\n")[:-1]
        self.assertEqual(len(raw_lines), 2)
        txn_dict = json.loads(raw_lines[0])
        self.assertEqual(list(txn_dict.keys()), sorted(txn_dict.keys()))
        self.assertEqual(txn_dict["schema_version"], 1)
        for omitted in (
            "alt_ids",
            "listed_at",
            "narration",
            "payment_method",
            "trade_no",
            "source_files",
            "balance_after",
            "complete_day",
            "ingested_at",
        ):
            self.assertNotIn(omitted, txn_dict)

        snap_dict = json.loads(raw_lines[1])
        self.assertEqual(snap_dict["direction"], "neutral")
        self.assertEqual(snap_dict["amount"], "-50.00")
        self.assertEqual(snap_dict["balance_after"], "-50.00")
        self.assertIs(snap_dict["complete_day"], False)

        decoded, errors = decode_jsonl(encoded)
        self.assertEqual(errors, [])
        self.assertEqual(len(decoded), 2)
        self.assertEqual(decoded[0].merchant, "Harbor\u2028Tea\u2029Shop")
        self.assertEqual(decoded[1].id, "bank-maple:snapshot:2026-04-15T15:00:00:-50.00")

    def test_decode_jsonl_reports_line_errors_and_envelope_roundtrip(self) -> None:
        good = encode_jsonl(
            [CapturedEvent(channel="bank-maple", time="2026-04-15T14:30:00", amount="12.00")]
        )
        mixed = good + b"{broken json\n" + good
        events, errors = decode_jsonl(mixed)
        self.assertEqual(len(events), 2)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].line, 2)

        envelope = encode_json_envelope(events[:1])
        parsed = decode_payload(envelope)
        self.assertEqual(parsed, events[:1])

    def test_collector_name_validation(self) -> None:
        self.assertEqual(validate_collector_name("mac-chatdb_1"), "mac-chatdb_1")
        for bad in ("", "../etc", "a/b", ".hidden", "MacChat", "-leading"):
            with self.assertRaises(EventProtocolError):
                validate_collector_name(bad)


if __name__ == "__main__":
    unittest.main()
