"""Tests for fail-closed local folder and macOS iCloud Drive appender delivery."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kinako_collectors.delivery.appender import (
    AppenderError,
    append_events,
    find_swift_appender,
    is_icloud_path,
)
from kinako_collectors.protocol import CapturedEvent, decode_jsonl


class AppenderTests(unittest.TestCase):
    def _sample_event(self, trade_no: str, alt_ids: tuple = ()) -> CapturedEvent:
        return CapturedEvent(
            channel="bank-maple",
            time="2026-04-15T14:30:00",
            amount="38.50",
            currency="CNY",
            direction="out",
            merchant="Harbor Tea",
            trade_no=trade_no,
            alt_ids=alt_ids,
            source_file="events/mac-chatdb.jsonl",
        )

    def test_local_folder_append_dedupe_and_mtime_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "events" / "mac-chatdb.jsonl"
            ev1 = self._sample_event("sms-111111111111", alt_ids=("bank-maple:alias-1",))
            res1 = append_events(target, [ev1], mode="folder")
            self.assertEqual(res1.appended, 1)
            self.assertTrue(res1.did_write)

            # Set a fixed mtime and confirm duplicate batch does not rewrite the file.
            os.utime(target, (1_700_000_000, 1_700_000_000))
            before_mtime = target.stat().st_mtime_ns
            res_dup = append_events(target, [ev1], mode="folder")
            self.assertEqual(res_dup.appended, 0)
            self.assertEqual(res_dup.skipped_duplicates, 1)
            self.assertFalse(res_dup.did_write)
            self.assertEqual(target.stat().st_mtime_ns, before_mtime)

            # Alias match and intra-batch duplicate are skipped; unseen event appends.
            alias_dup = self._sample_event("alias-1")
            ev2 = self._sample_event("sms-222222222222")
            res2 = append_events(target, [alias_dup, ev2, ev2], mode="folder")
            self.assertEqual(res2.appended, 1)
            self.assertEqual(res2.skipped_duplicates, 2)
            self.assertTrue(res2.did_write)

            stored, errors = decode_jsonl(target.read_bytes())
            self.assertEqual(errors, [])
            self.assertEqual([e.id for e in stored], [ev1.id, ev2.id])

    def test_local_folder_rejects_symlinks_and_corrupt_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_file = base / "real.jsonl"
            real_file.write_bytes(b"")
            linked = base / "linked.jsonl"
            linked.symlink_to(real_file)

            with self.assertRaises(AppenderError) as ctx:
                append_events(linked, [self._sample_event("sms-1")], mode="folder")
            self.assertEqual(ctx.exception.code, "symlink_not_allowed")

            real_dir = base / "real-dir"
            real_dir.mkdir()
            linked_dir = base / "linked-dir"
            linked_dir.symlink_to(real_dir)
            with self.assertRaises(AppenderError) as ctx_dir:
                append_events(linked_dir / "a.jsonl", [self._sample_event("sms-1")], mode="folder")
            self.assertEqual(ctx_dir.exception.code, "symlink_not_allowed")

            corrupt = base / "corrupt.jsonl"
            corrupt.write_bytes(b"{corrupt\n")
            with self.assertRaises(AppenderError) as ctx_corrupt:
                append_events(corrupt, [self._sample_event("sms-1")], mode="folder")
            self.assertEqual(ctx_corrupt.exception.code, "corrupt_existing_file")
            self.assertEqual(corrupt.read_bytes(), b"{corrupt\n")

    def test_icloud_detection_and_fail_closed_without_swift_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_icloud = (
                base
                / "Library"
                / "Mobile Documents"
                / "iCloud~org~zaxh~kinako"
                / "Documents"
                / "events"
                / "mac-chatdb.jsonl"
            )
            self.assertTrue(is_icloud_path(fake_icloud))

            # Explicit mode='folder' on an iCloud path must still fail closed.
            with self.assertRaises(AppenderError) as ctx_folder:
                append_events(fake_icloud, [self._sample_event("sms-1")], mode="folder")
            self.assertEqual(ctx_folder.exception.code, "icloud_requires_coordinator")

            # Missing Swift binary on mode='icloud' must fail closed and never create the file.
            with mock.patch(
                "kinako_collectors.delivery.appender.find_swift_appender",
                return_value=None,
            ):
                with self.assertRaises(AppenderError) as ctx_missing:
                    append_events(fake_icloud, [self._sample_event("sms-1")], mode="auto")
                if sys.platform == "darwin":
                    self.assertEqual(ctx_missing.exception.code, "missing_swift_appender")
                else:
                    self.assertEqual(ctx_missing.exception.code, "icloud_unsupported_platform")
            self.assertFalse(fake_icloud.exists())

            # Sibling Form A .icloud placeholder marks path as iCloud.
            plain_dir = base / "plain"
            plain_dir.mkdir()
            (plain_dir / ".mac-chatdb.jsonl.icloud").write_bytes(b"placeholder")
            self.assertTrue(is_icloud_path(plain_dir / "mac-chatdb.jsonl"))

            # Nonexistent explicit appender binary must fail closed (never silently fall back).
            self.assertIsNone(find_swift_appender(explicit_binary=base / "no-such-binary"))

    def test_case_insensitive_icloud_path_and_placeholder_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upper_dir = base / "Library" / "Mobile Documents"
            upper_dir.mkdir(parents=True)
            lower_dir = base / "library" / "mobile documents"
            lower_target = lower_dir / "c.jsonl"

            if lower_dir.exists():
                self.assertTrue(os.path.samefile(upper_dir, lower_dir))
            self.assertTrue(is_icloud_path(lower_target))

            with mock.patch(
                "kinako_collectors.delivery.appender.find_swift_appender",
                return_value=None,
            ):
                with self.assertRaises(AppenderError) as ctx:
                    append_events(lower_target, [self._sample_event("sms-case")], mode="auto")
                if sys.platform == "darwin":
                    self.assertEqual(ctx.exception.code, "missing_swift_appender")
                else:
                    self.assertEqual(ctx.exception.code, "icloud_unsupported_platform")
            self.assertFalse((upper_dir / "c.jsonl").exists())
            self.assertFalse(lower_target.exists())

            if sys.platform == "darwin":
                ph_dir = base / "case-ph"
                ph_dir.mkdir()
                (ph_dir / ".C.JSONL.icloud").write_bytes(b"placeholder")
                self.assertTrue(is_icloud_path(ph_dir / "c.jsonl"))

    @unittest.skipUnless(sys.platform == "darwin", "Swift NSFileCoordinator appender runs on macOS")
    def test_real_swift_appender_binary_integration(self) -> None:
        binary = find_swift_appender()
        self.assertIsNotNone(binary, "Expected compiled kinako-event-append binary on macOS")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "events" / "mac-chatdb.jsonl"
            ev1 = self._sample_event("sms-aaaaaaaaaaaa")
            ev2 = self._sample_event("sms-bbbbbbbbbbbb")

            res1 = append_events(target, [ev1], mode="icloud", appender_binary=binary)
            self.assertEqual(res1.appended, 1)
            self.assertTrue(res1.did_write)

            os.utime(target, (1_700_000_000, 1_700_000_000))
            before_mtime = target.stat().st_mtime_ns
            res_noop = append_events(target, [ev1], mode="icloud", appender_binary=binary)
            self.assertFalse(res_noop.did_write)
            self.assertEqual(res_noop.skipped_duplicates, 1)
            self.assertEqual(target.stat().st_mtime_ns, before_mtime)

            res2 = append_events(target, [ev1, ev2], mode="icloud", appender_binary=binary)
            self.assertEqual(res2.appended, 1)
            self.assertEqual(res2.skipped_duplicates, 1)
            self.assertTrue(res2.did_write)

            # Form A .icloud placeholder must fail closed through the real binary.
            placeholder_dir = base / "cloud-sim"
            placeholder_dir.mkdir()
            (placeholder_dir / ".mac-chatdb.jsonl.icloud").write_bytes(b"placeholder")
            with self.assertRaises(AppenderError) as ctx:
                append_events(
                    placeholder_dir / "mac-chatdb.jsonl",
                    [ev1],
                    mode="icloud",
                    appender_binary=binary,
                )
            self.assertEqual(ctx.exception.code, "cloud_file_not_downloaded")


if __name__ == "__main__":
    unittest.main()
