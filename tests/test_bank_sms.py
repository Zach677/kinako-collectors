"""Tests for macOS Messages `chat.db` bank SMS collector."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kinako_collectors.collectors.bank_sms import (
    APPLE_EPOCH_UNIX,
    BankSMSCollector,
    BankSMSError,
    BankSMSRule,
    ChatMessage,
    apple_date_to_datetime,
    decode_attributed_body,
    resolve_yearless_timestamp,
)
from kinako_collectors.protocol import make_sms_trade_no
from kinako_collectors.templates.presets import get_sms_rule_preset


def _build_typedstream(text: str, *, class_name: bytes = b"NSString", force_width: int = 0) -> bytes:
    payload = text.encode("utf-8")
    length = len(payload)
    if force_width == 2 or (force_width == 0 and 0x80 <= length <= 0xFFFF):
        len_bytes = b"\x81" + length.to_bytes(2, "little")
    elif force_width == 4 or (force_width == 0 and length > 0xFFFF):
        len_bytes = b"\x82" + length.to_bytes(4, "little")
    elif force_width == 8:
        len_bytes = b"\x83" + length.to_bytes(8, "little")
    else:
        len_bytes = bytes([length])
    return b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84" + class_name + b"\x01\x94\x84\x01+" + len_bytes + payload + b"\x86"


def _to_apple_ns(dt: datetime) -> int:
    return int((dt.timestamp() - APPLE_EPOCH_UNIX) * 1_000_000_000)


class BankSMSTests(unittest.TestCase):
    def test_decode_attributed_body_all_length_encodings(self) -> None:
        short_msg = "【MapleBank】尾号4321 4月15日 14:30消费38.50元"
        self.assertEqual(decode_attributed_body(_build_typedstream(short_msg)), short_msg)

        long_msg = "Harbor Tea " * 20 + "尾号4321消费128.00元，可用余额2500.00元。"
        self.assertGreater(len(long_msg.encode("utf-8")), 128)
        self.assertEqual(
            decode_attributed_body(_build_typedstream(long_msg, class_name=b"NSMutableString")),
            long_msg,
        )

        self.assertEqual(
            decode_attributed_body(_build_typedstream("width-4 test", force_width=4)),
            "width-4 test",
        )
        self.assertEqual(
            decode_attributed_body(_build_typedstream("width-8 test", force_width=8)),
            "width-8 test",
        )
        self.assertIsNone(decode_attributed_body(b"random binary data"))
        self.assertIsNone(decode_attributed_body(None))

    def test_apple_timestamp_and_year_boundary_resolution(self) -> None:
        tz_utc8 = timezone(timedelta(hours=8))
        dt_utc = datetime(2026, 4, 15, 6, 30, 0, tzinfo=timezone.utc)
        ns_val = _to_apple_ns(dt_utc)
        sec_val = int(dt_utc.timestamp() - APPLE_EPOCH_UNIX)

        self.assertEqual(
            apple_date_to_datetime(ns_val, tz=tz_utc8).strftime("%Y-%m-%dT%H:%M:%S"),
            "2026-04-15T14:30:00",
        )
        self.assertEqual(
            apple_date_to_datetime(sec_val, tz=tz_utc8).strftime("%Y-%m-%dT%H:%M:%S"),
            "2026-04-15T14:30:00",
        )

        # Dec 31 SMS arriving on Jan 1 resolves to previous year.
        jan1 = datetime(2027, 1, 1, 0, 2, 0, tzinfo=tz_utc8)
        self.assertEqual(
            resolve_yearless_timestamp(12, 31, 23, 58, 0, reference_dt=jan1),
            "2026-12-31T23:58:00",
        )
        # 3-minute clock skew stays in current year.
        self.assertEqual(
            resolve_yearless_timestamp(1, 1, 0, 5, 0, reference_dt=jan1),
            "2027-01-01T00:05:00",
        )
        # Leap-day Feb 29 resolves back to 2024 from 2026.
        mar2026 = datetime(2026, 3, 1, 10, 0, 0, tzinfo=tz_utc8)
        self.assertEqual(
            resolve_yearless_timestamp(2, 29, 9, 0, 0, reference_dt=mar2026),
            "2024-02-29T09:00:00",
        )

    def test_wal_snapshot_copy_parses_text_and_attributed_body_with_deferred_watermark(self) -> None:
        tz_utc8 = timezone(timedelta(hours=8))
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "chat.db"
            wm_path = base / "state" / "watermark.json"

            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA wal_autocheckpoint=0;")
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);"
            )
            conn.execute("INSERT INTO handle (ROWID, id) VALUES (1, 'MapleBank95000');")
            conn.execute("INSERT INTO handle (ROWID, id) VALUES (2, 'UnrelatedSender');")

            ts1 = datetime(2026, 4, 15, 6, 30, 0, tzinfo=timezone.utc)
            msg1 = "【MapleBank】您尾号4321储蓄卡4月15日 14:30消费人民币38.50元，商户：Harbor Tea，可用余额1,200.50元。"
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (10, ?, 1, ?, NULL);",
                (_to_apple_ns(ts1), msg1),
            )

            ts2 = datetime(2026, 4, 15, 7, 45, 0, tzinfo=timezone.utc)
            msg2 = "【MapleBank】您尾号4321储蓄卡4月15日 15:45收入人民币500.00元，商户：Cedar Payroll，可用余额1,700.50元。"
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (11, ?, 1, NULL, ?);",
                (_to_apple_ns(ts2), _build_typedstream(msg2)),
            )

            # Unrelated message should be ignored while still advancing max ROWID.
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (12, ?, 2, 'Hello', NULL);",
                (_to_apple_ns(ts2),),
            )
            conn.commit()
            # Keep WAL uncheckpointed while collector reads via snapshot copy!
            self.assertTrue(Path(f"{db_path}-wal").is_file())

            rule = BankSMSRule.from_dict(get_sms_rule_preset("cn_card_generic"))
            collector = BankSMSCollector(
                collector_name="mac-chatdb",
                chat_db_path=db_path,
                rules=[rule],
                watermark_path=wm_path,
                tz=tz_utc8,
            )

            batch = collector.collect()
            self.assertEqual(len(batch.events), 2)
            self.assertEqual(batch.next_rowid, 12)
            # Watermark is NOT persisted until commit_watermark() is called after delivery.
            self.assertFalse(wm_path.exists())

            ev1, ev2 = batch.events
            expected_trade_no = make_sms_trade_no(
                channel="bank-maple",
                time="2026-04-15T14:30:00",
                amount="38.50",
                currency="CNY",
                direction="out",
                balance_after="1200.50",
                prefix="sms-",
            )
            self.assertEqual(ev1.trade_no, expected_trade_no)
            self.assertEqual(ev1.id, f"bank-maple:{expected_trade_no}")
            self.assertEqual(ev1.merchant, "Harbor Tea")
            self.assertEqual(ev1.payment_method, "Maple Bank Card (4321)")
            self.assertEqual(ev1.source_file, "events/mac-chatdb.jsonl")
            self.assertEqual(ev1.balance_after, "1200.50")

            self.assertEqual(ev2.direction, "in")
            self.assertEqual(ev2.amount, "500.00")
            self.assertEqual(ev2.balance_after, "1700.50")
            self.assertEqual(ev2.source_file, "events/mac-chatdb.jsonl")

            # After committing watermark, subsequent collect returns 0 rows.
            batch.commit_watermark()
            self.assertTrue(wm_path.is_file())
            self.assertEqual(wm_path.stat().st_mode & 0o777, 0o600)

            batch2 = collector.collect()
            self.assertEqual(batch2.events, [])
            self.assertEqual(batch2.previous_rowid, 12)
            conn.close()

    def test_rejects_symlinked_chat_db_and_wal_shm_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real.db"
            conn = sqlite3.connect(str(real))
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);"
            )
            conn.commit()
            conn.close()

            link = base / "chat.db"
            link.symlink_to(real)
            with self.assertRaises(BankSMSError):
                BankSMSCollector(collector_name="mac-chatdb", chat_db_path=link, rules=[]).collect()

            # Symlinked -wal sibling must be rejected.
            db_wal_test = base / "waltest.db"
            db_wal_test.write_bytes(real.read_bytes())
            decoy_wal = base / "decoy.wal"
            decoy_wal.write_bytes(b"")
            Path(f"{db_wal_test}-wal").symlink_to(decoy_wal)
            with self.assertRaises(BankSMSError):
                BankSMSCollector(collector_name="mac-chatdb", chat_db_path=db_wal_test, rules=[]).collect()

            # Symlinked -shm sibling must be rejected.
            db_shm_test = base / "shmtest.db"
            db_shm_test.write_bytes(real.read_bytes())
            decoy_shm = base / "decoy.shm"
            decoy_shm.write_bytes(b"")
            Path(f"{db_shm_test}-shm").symlink_to(decoy_shm)
            with self.assertRaises(BankSMSError):
                BankSMSCollector(collector_name="mac-chatdb", chat_db_path=db_shm_test, rules=[]).collect()

            # Non-regular directory target must be rejected.
            dir_target = base / "dir.db"
            dir_target.mkdir()
            with self.assertRaises(BankSMSError):
                BankSMSCollector(collector_name="mac-chatdb", chat_db_path=dir_target, rules=[]).collect()

    def test_sqlite_backup_snapshot_consistent_across_wal_checkpoints(self) -> None:
        tz_utc8 = timezone(timedelta(hours=8))
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "chat.db"
            wm_path = base / "watermark.json"

            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA wal_autocheckpoint=0;")
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);"
            )
            conn.commit()

            rule = BankSMSRule.from_dict(get_sms_rule_preset("cn_card_generic"))
            collector = BankSMSCollector(
                collector_name="mac-chatdb",
                chat_db_path=db_path,
                rules=[rule],
                watermark_path=wm_path,
                tz=tz_utc8,
            )

            ts_base = datetime(2026, 4, 15, 6, 0, 0, tzinfo=timezone.utc)
            stop_event = threading.Event()
            writer_errors = []
            total_inserted = 24

            def writer() -> None:
                try:
                    for idx in range(1, total_inserted + 1):
                        ts = ts_base + timedelta(minutes=idx)
                        msg = (
                            f"【MapleBank】您尾号4321储蓄卡4月15日 14:{idx:02d}"
                            f"消费人民币{idx}.50元，商户：Harbor Tea，可用余额{2000 - idx}.50元。"
                        )
                        conn.execute("INSERT INTO handle (ROWID, id) VALUES (?, 'MapleBank95000');", (idx,))
                        conn.execute(
                            "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (?, ?, ?, ?, NULL);",
                            (idx, _to_apple_ns(ts), idx, msg),
                        )
                        conn.commit()
                        if idx % 4 == 0:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception as exc:  # pragma: no cover
                    writer_errors.append(exc)
                finally:
                    stop_event.set()

            thread = threading.Thread(target=writer)
            thread.start()

            collected_ids = []
            while not stop_event.is_set():
                batch = collector.collect()
                # Every row observed in an atomic snapshot MUST have its matching handle intact,
                # so the event count equals the number of new ROWIDs seen.
                expected_new_rows = batch.next_rowid - batch.previous_rowid
                self.assertEqual(len(batch.events), expected_new_rows)
                collected_ids.extend(ev.id for ev in batch.events)
                batch.commit_watermark()

            thread.join()
            self.assertEqual(writer_errors, [])

            # Final drain after writer finishes collects every remaining row without loss.
            final_batch = collector.collect()
            self.assertEqual(len(final_batch.events), final_batch.next_rowid - final_batch.previous_rowid)
            collected_ids.extend(ev.id for ev in final_batch.events)
            final_batch.commit_watermark()

            self.assertEqual(len(collected_ids), total_inserted)
            self.assertEqual(len(set(collected_ids)), total_inserted)
            conn.close()

    def test_en_card_generic_currency_emits_iso_codes_never_symbols(self) -> None:
        rule = BankSMSRule.from_dict(get_sms_rule_preset("en_card_generic"))
        collector = BankSMSCollector(
            collector_name="mac-chatdb",
            chat_db_path=Path("unused.db"),
            rules=[rule],
            tz=timezone.utc,
        )
        raw_ts = _to_apple_ns(datetime(2026, 4, 15, 14, 30, 0, tzinfo=timezone.utc))

        cases = [
            ("Card ending 4321 spent $8.50 at Harbor Tea. Available balance: $120.00", "8.50", "USD"),
            ("Card ending 4321 spent USD 8.50 at Harbor Tea. Balance: USD 120.00", "8.50", "USD"),
            ("Card ending 4321 spent 8.50 EUR at Harbor Tea. Balance: 120.00", "8.50", "EUR"),
            ("Card ending 4321 spent 8.50 at Harbor Tea.", "8.50", "USD"),
        ]
        for idx, (body, expected_amount, expected_currency) in enumerate(cases, start=1):
            event = collector.parse_message(
                ChatMessage(rowid=idx, date_raw=raw_ts, sender="PineBank", body=body)
            )
            self.assertIsNotNone(event, f"Failed to parse: {body}")
            assert event is not None
            self.assertEqual((event.amount, event.currency), (expected_amount, expected_currency))
            self.assertEqual(event.merchant, "Harbor Tea")

        # Prefix currency symbol must not let a trailing uppercase word (e.g. 'FOR') become the ISO currency code.
        for_event = collector.parse_message(
            ChatMessage(
                rowid=50,
                date_raw=raw_ts,
                sender="PineBank",
                body="Card ending 4321 spent $18.50 FOR COFFEE at Harbor Tea.",
            )
        )
        self.assertIsNotNone(for_event)
        assert for_event is not None
        self.assertEqual((for_event.amount, for_event.currency), ("18.50", "USD"))

        # Even a custom rule regex that captures '$' in (?P<currency>...) must fall back to rule.currency.
        custom_rule = BankSMSRule(
            name="custom-symbol",
            channel="bank-pine",
            currency="USD",
            body_regex=r"spent\s+(?P<currency>[$€£])\s*(?P<amount>[0-9.]+)",
        )
        custom_collector = BankSMSCollector(
            collector_name="mac-chatdb",
            chat_db_path=Path("unused.db"),
            rules=[custom_rule],
            tz=timezone.utc,
        )
        event = custom_collector.parse_message(
            ChatMessage(rowid=99, date_raw=raw_ts, sender="PineBank", body="You spent $8.50 today")
        )
        self.assertIsNotNone(event)
        assert event is not None

        # Dynamic {card_tail} channel interpolation & date-only SMS using receive clock.
        dyn_rule = BankSMSRule(
            name="maple-date-only",
            channel="bank-maple-{card_tail}",
            currency="CNY",
            body_regex=(
                r"账户(?P<card_tail>\d{4})[,，]于(?P<month>\d{1,2})月(?P<day>\d{1,2})日"
                r"(?P<direction>消费|支出|收入)(?P<amount>[0-9,]+(?:\.[0-9]+)?)元"
                r"[,，]交易后余额(?P<balance_after>-?[0-9,]+(?:\.[0-9]+)?)"
            ),
        )
        dyn_collector = BankSMSCollector(
            collector_name="mac-chatdb",
            chat_db_path=Path("unused.db"),
            rules=[dyn_rule],
            tz=timezone.utc,
        )
        dyn_event = dyn_collector.parse_message(
            ChatMessage(
                rowid=100,
                date_raw=raw_ts,
                sender="MapleBank",
                body="您的账户4321，于4月15日消费18.50元，交易后余额300.00。",
            )
        )
        self.assertIsNotNone(dyn_event)
        assert dyn_event is not None
        self.assertEqual(dyn_event.channel, "bank-maple-4321")
        self.assertEqual(dyn_event.time, "2026-04-15T14:30:00")
        self.assertEqual((dyn_event.amount, dyn_event.balance_after), ("18.50", "300.00"))
        self.assertEqual((event.amount, event.currency), ("8.50", "USD"))


if __name__ == "__main__":
    unittest.main()
