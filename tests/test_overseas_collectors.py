"""Tests for overseas baseline collectors (SimpleFIN, Enable Banking, CSV bridge)."""

from __future__ import annotations

import codecs
import tempfile
import unittest
from datetime import timezone
from pathlib import Path
from typing import Any, Dict, Tuple

from kinako_collectors.collectors.csv_bridge import (
    AmbiguousCSVRowError,
    CSVBridgeCollector,
    CSVMapping,
    decode_csv_bytes,
)
from kinako_collectors.collectors.enable_banking import (
    EnableBankingCollector,
    parse_enable_banking_payload,
)
from kinako_collectors.collectors.simplefin import SimpleFINCollector, parse_simplefin_payload


class OverseasCollectorsTests(unittest.TestCase):
    def test_simplefin_offline_fetch_snapshots_and_transactions(self) -> None:
        captured_request: Dict[str, Any] = {}

        def fake_fetcher(url: str, headers: Dict[str, str]) -> Dict[str, Any]:
            captured_request["url"] = url
            captured_request["headers"] = headers
            return {
                "accounts": [
                    {
                        "id": "acct_checking_01",
                        "currency": "USD",
                        "balance": "1420.75",
                        "balance-date": 1776259200,
                        "transactions": [
                            {
                                "id": "sf-tx-100",
                                "posted": 1776254400,
                                "amount": "-18.40",
                                "payee": "Harbor Tea",
                                "memo": "Matcha latte",
                                "pending": False,
                            },
                            {
                                "id": "sf-tx-101",
                                "posted": 1776255000,
                                "amount": "250.00",
                                "description": "Cedar Payroll",
                                "pending": False,
                            },
                            {
                                "id": "sf-tx-pending",
                                "posted": 1776256000,
                                "amount": "-9.99",
                                "payee": "Pending Shop",
                                "pending": True,
                            },
                        ],
                    }
                ]
            }

        collector = SimpleFINCollector(
            collector_name="us-simplefin",
            access_url="https://user123:pass456@bridge.example.invalid/simplefin",
            channel_map={"acct_checking_01": "bank-pine"},
            tz=timezone.utc,
            fetcher=fake_fetcher,
        )
        events = collector.collect()
        self.assertEqual(captured_request["url"], "https://bridge.example.invalid/simplefin/accounts")
        self.assertTrue(captured_request["headers"]["Authorization"].startswith("Basic "))

        self.assertEqual(len(events), 3)
        snap, tx1, tx2 = events
        self.assertEqual(snap.kind, "snapshot")
        self.assertEqual(snap.channel, "bank-pine")
        self.assertEqual(snap.balance_after, "1420.75")
        self.assertIs(snap.complete_day, False)
        self.assertEqual(snap.source_file, "events/us-simplefin.jsonl")

        self.assertEqual(tx1.id, "bank-pine:sf-tx-100")
        self.assertEqual(tx1.amount, "18.40")
        self.assertEqual(tx1.direction, "out")
        self.assertEqual(tx1.merchant, "Harbor Tea")
        self.assertEqual(tx1.narration, "Matcha latte")

        self.assertEqual(tx2.id, "bank-pine:sf-tx-101")
        self.assertEqual(tx2.direction, "in")
        self.assertEqual(tx2.amount, "250.00")

    def test_enable_banking_psd2_balances_and_booked_transactions(self) -> None:
        payload = {
            "balances": [
                {
                    "balance_amount": {"amount": "3200.50", "currency": "EUR"},
                    "last_change_date_time": "2026-04-15T12:00:00Z",
                }
            ],
            "transactions": [
                {
                    "entry_reference": "EB-001",
                    "status": "BOOK",
                    "credit_debit_indicator": "DBIT",
                    "booking_date": "2026-04-15",
                    "transaction_amount": {"amount": "44.90", "currency": "EUR"},
                    "creditor": {"name": "Northwind Market"},
                    "remittance_information": ["Groceries"],
                },
                {
                    "transaction_id": "EB-002",
                    "status": "BOOK",
                    "credit_debit_indicator": "CRDT",
                    "booking_date": "2026-04-14",
                    "transaction_amount": {"amount": "120.00", "currency": "EUR"},
                    "debtor": {"name": "Cedar Books"},
                    "remittance_information": ["Reimbursement"],
                },
                {
                    "transaction_id": "EB-PENDING",
                    "status": "PDNG",
                    "credit_debit_indicator": "DBIT",
                    "booking_date": "2026-04-15",
                    "transaction_amount": {"amount": "5.00", "currency": "EUR"},
                },
            ],
        }

        events = parse_enable_banking_payload(
            payload,
            channel="bank-nordic",
            collector_name="eu-psd2",
            tz=timezone.utc,
        )
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0].kind, "snapshot")
        self.assertEqual(events[0].balance_after, "3200.50")
        self.assertEqual(events[0].time, "2026-04-15T12:00:00")
        self.assertEqual(events[1].id, "bank-nordic:EB-001")
        self.assertEqual(events[1].direction, "out")
        self.assertEqual(events[1].merchant, "Northwind Market")
        self.assertEqual(events[2].id, "bank-nordic:EB-002")
        self.assertEqual(events[2].direction, "in")
        self.assertEqual(events[2].merchant, "Cedar Books")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "eb.json"
            import json

            p.write_text(json.dumps(payload), encoding="utf-8")
            via_file = EnableBankingCollector(
                collector_name="eu-psd2",
                channel="bank-nordic",
                payload_path=p,
                tz=timezone.utc,
            ).collect()
            self.assertEqual(len(via_file), 3)

    def test_csv_bridge_encodings_and_all_public_presets(self) -> None:
        # Encoding auto-detection: UTF-8-BOM, UTF-16, GB18030
        sample_cn = "日期,金额,商户\n2026-04-15,-18.50,港口茶室\n"
        self.assertIn("港口茶室", decode_csv_bytes(codecs.BOM_UTF8 + sample_cn.encode("utf-8")))
        self.assertIn("港口茶室", decode_csv_bytes(sample_cn.encode("utf-16")))
        self.assertIn("港口茶室", decode_csv_bytes(sample_cn.encode("gb18030")))

        # Apple Card preset (positive = out, negative = in/payment)
        apple_csv = (
            "Transaction Date,Clearing Date,Description,Merchant,Category,Type,Amount (USD),Purchased By\n"
            "04/15/2026,04/16/2026,HARBOR TEA #12,Harbor Tea,Food,Purchase,6.75,Alex\n"
            "04/16/2026,04/16/2026,ACH PAYMENT,ACH Payment,Payment,Payment,-100.00,Alex\n"
        ).encode("utf-8-sig")
        apple_events = CSVBridgeCollector(
            collector_name="csv-apple",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "apple_card"}),
        ).collect_bytes(apple_csv)
        self.assertEqual(len(apple_events), 2)
        self.assertEqual(apple_events[0].direction, "out")
        self.assertEqual(apple_events[0].amount, "6.75")
        self.assertEqual(apple_events[1].direction, "in")
        self.assertEqual(apple_events[1].amount, "100.00")

        # Chase preset (negative = out)
        chase_csv = (
            "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
            "04/15/2026,04/16/2026,Cedar Books,Shopping,Sale,-24.99,Paperback\n"
        ).encode("utf-8")
        chase_events = CSVBridgeCollector(
            collector_name="csv-chase",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "chase"}),
        ).collect_bytes(chase_csv)
        self.assertEqual(len(chase_events), 1)
        self.assertEqual(chase_events[0].direction, "out")
        self.assertEqual(chase_events[0].merchant, "Cedar Books")

        # Wise preset (multi-currency + trade_no + running balance)
        wise_csv = (
            "TransferWise ID,Date,Date Time,Amount,Currency,Description,Payment Reference,Running Balance,Merchant\n"
            "CARD-991,15-04-2026,15-04-2026 14:22:10,-14.50,GBP,Card payment,,412.30,Northwind Market\n"
        ).encode("utf-8")
        wise_events = CSVBridgeCollector(
            collector_name="csv-wise",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "wise"}),
        ).collect_bytes(wise_csv)
        self.assertEqual(len(wise_events), 1)
        self.assertEqual(wise_events[0].id, "wise:CARD-991")
        self.assertEqual(wise_events[0].currency, "GBP")
        self.assertEqual(wise_events[0].balance_after, "412.30")

        # Revolut preset (skips REVERTED, keeps COMPLETED)
        revolut_csv = (
            "Type,Product,Started Date,Completed Date,Description,Amount,Fee,Currency,State,Balance\n"
            "CARD_PAYMENT,Current,2026-04-15 10:00:00,2026-04-15 10:01:00,Harbor Tea,-4.20,0.00,EUR,COMPLETED,200.00\n"
            "CARD_PAYMENT,Current,2026-04-15 10:05:00,2026-04-15 10:06:00,Void Shop,-9.00,0.00,EUR,REVERTED,200.00\n"
        ).encode("utf-8")
        revolut_events = CSVBridgeCollector(
            collector_name="csv-revolut",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "revolut"}),
        ).collect_bytes(revolut_csv)
        self.assertEqual(len(revolut_events), 1)
        self.assertEqual(revolut_events[0].currency, "EUR")
        self.assertEqual(revolut_events[0].balance_after, "200.00")

        # TSV with split debit/credit columns + GB18030
        tsv_gb = (
            "日期\t支出\t收入\t商户\n"
            "2026-04-15\t32.00\t\t港口茶室\n"
            "2026-04-16\t\t88.00\t枫叶退税\n"
        ).encode("gb18030")
        tsv_events = CSVBridgeCollector(
            collector_name="tsv-maple",
            csv_path=Path("unused.tsv"),
            mapping=CSVMapping(
                channel="bank-maple",
                time_column="日期",
                debit_column="支出",
                credit_column="收入",
                merchant_column="商户",
                default_currency="CNY",
            ),
        ).collect_bytes(tsv_gb)
        self.assertEqual(len(tsv_events), 2)
        self.assertEqual((tsv_events[0].direction, tsv_events[0].amount), ("out", "32.00"))
        self.assertEqual((tsv_events[1].direction, tsv_events[1].amount), ("in", "88.00"))

    def test_csv_bridge_fails_closed_on_ambiguous_duplicate_fallback_ids(self) -> None:
        chase_dup_csv = (
            "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
            "04/15/2026,04/16/2026,Harbor Tea,Food,Sale,-8.00,AM\n"
            "04/15/2026,04/16/2026,Harbor Tea,Food,Sale,-8.00,PM\n"
        ).encode("utf-8")

        collector = CSVBridgeCollector(
            collector_name="csv-chase",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "chase"}),
        )
        with self.assertRaises(AmbiguousCSVRowError):
            collector.collect_bytes(chase_dup_csv)

        # Explicit opt-in allows duplicate fallback IDs when requested by caller.
        opted_in = CSVBridgeCollector(
            collector_name="csv-chase",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "chase"}),
            allow_duplicate_fallback_ids=True,
        )
        self.assertEqual(len(opted_in.collect_bytes(chase_dup_csv)), 2)

        # Distinct trade_no values (e.g. Wise) on same timestamp/merchant/amount succeed cleanly.
        wise_two = (
            "TransferWise ID,Date,Date Time,Amount,Currency,Description,Payment Reference,Running Balance,Merchant\n"
            "CARD-101,15-04-2026,15-04-2026 09:00:00,-8.00,USD,Card payment,,100.00,Harbor Tea\n"
            "CARD-102,15-04-2026,15-04-2026 09:00:00,-8.00,USD,Card payment,,92.00,Harbor Tea\n"
        ).encode("utf-8")
        wise_events = CSVBridgeCollector(
            collector_name="csv-wise",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "wise"}),
        ).collect_bytes(wise_two)
        self.assertEqual([e.id for e in wise_events], ["wise:CARD-101", "wise:CARD-102"])

        # Distinct merchants or amounts without trade_no succeed cleanly.
        chase_distinct = (
            "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
            "04/15/2026,04/16/2026,Harbor Tea,Food,Sale,-8.00,AM\n"
            "04/15/2026,04/16/2026,Harbor Tea,Food,Sale,-9.50,PM\n"
            "04/15/2026,04/16/2026,Cedar Books,Shopping,Sale,-8.00,Book\n"
        ).encode("utf-8")
        distinct_events = collector.collect_bytes(chase_distinct)
        self.assertEqual(len(distinct_events), 3)

    def test_overseas_collectors_preserve_30_digit_exact_decimals(self) -> None:
        huge = "1234567890123456789012345678.91"
        neg_huge = f"-{huge}"

        sf_events = parse_simplefin_payload(
            {
                "accounts": [
                    {
                        "id": "acct_huge",
                        "currency": "USD",
                        "balance": neg_huge,
                        "balance-date": 1776259200,
                        "transactions": [
                            {
                                "id": "sf-huge-out",
                                "posted": 1776254400,
                                "amount": neg_huge,
                                "payee": "Harbor Tea",
                                "pending": False,
                            },
                            {
                                "id": "sf-huge-in",
                                "posted": 1776254500,
                                "amount": f"{huge}00",
                                "payee": "Cedar Payroll",
                                "pending": False,
                            },
                        ],
                    }
                ]
            },
            tz=timezone.utc,
        )
        self.assertEqual(sf_events[0].balance_after, neg_huge)
        self.assertEqual((sf_events[1].direction, sf_events[1].amount), ("out", huge))
        self.assertEqual((sf_events[2].direction, sf_events[2].amount), ("in", huge))

        eb_events = parse_enable_banking_payload(
            {
                "balances": [
                    {
                        "balance_amount": {"amount": neg_huge, "currency": "EUR"},
                        "last_change_date_time": "2026-04-15T12:00:00Z",
                    }
                ],
                "transactions": [
                    {
                        "entry_reference": "EB-HUGE",
                        "status": "BOOK",
                        "credit_debit_indicator": "DBIT",
                        "booking_date": "2026-04-15",
                        "transaction_amount": {"amount": neg_huge, "currency": "EUR"},
                        "creditor": {"name": "Northwind Market"},
                    }
                ],
            },
            channel="bank-nordic",
            tz=timezone.utc,
        )
        self.assertEqual(eb_events[0].balance_after, neg_huge)
        self.assertEqual((eb_events[1].direction, eb_events[1].amount), ("out", huge))

        csv_huge = (
            "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
            f"04/15/2026,04/16/2026,Harbor Tea,Food,Sale,{neg_huge},Huge\n"
        ).encode("utf-8")
        csv_events = CSVBridgeCollector(
            collector_name="csv-chase",
            csv_path=Path("unused.csv"),
            mapping=CSVMapping.from_dict({"preset": "chase"}),
        ).collect_bytes(csv_huge)
        self.assertEqual((csv_events[0].direction, csv_events[0].amount), ("out", huge))


if __name__ == "__main__":
    unittest.main()
