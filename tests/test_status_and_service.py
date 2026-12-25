"""Tests for transport-aware collector status, macOS notifications, setup wizard, and launchd service."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest import mock

from kinako_collectors.cli import main
from kinako_collectors.collectors.bank_sms import APPLE_EPOCH_UNIX
from kinako_collectors.config import (
    CollectorConfig,
    CollectorEntry,
    ConfigError,
    DeliveryConfig,
    load_config,
    save_config,
)
from kinako_collectors.delivery import status as status_mod
from kinako_collectors.delivery.appender import AppenderError, find_swift_appender
from kinako_collectors.delivery.status import (
    UF_DATALESS,
    CollectorStatus,
    notify_macos_blocked,
    read_collector_statuses,
    record_collector_status,
    should_write_shared_status,
)
from kinako_collectors.service import (
    format_service_status_text,
    install_service,
    read_service_logs,
    service_status,
    uninstall_service,
)
from kinako_collectors.setup_wizard import run_setup_wizard
from kinako_collectors.templates.presets import get_sms_rule_preset


class TransportAwareStatusTests(unittest.TestCase):
    def test_shared_status_coarse_throttle_rules(self) -> None:
        t0 = "2026-04-15T10:00:00Z"
        prev = CollectorStatus(collector="mac-chatdb", status="ok", updated_at=t0, events_appended=1)

        # First write always passes.
        self.assertTrue(should_write_shared_status(None, prev))

        # Same ok status with 0 new events after 15 min -> throttled.
        same_15m = CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T10:15:00Z", events_appended=0)
        self.assertFalse(should_write_shared_status(prev, same_15m))

        # Same ok status with 0 new events after 5h59m59s -> still throttled.
        almost_6h = CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T15:59:59Z", events_appended=0)
        self.assertFalse(should_write_shared_status(prev, almost_6h))

        # Exactly 6h elapsed -> writes.
        at_6h = CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T16:00:00Z", events_appended=0)
        self.assertTrue(should_write_shared_status(prev, at_6h))

        # New events appended within 15 min -> writes immediately.
        with_events = CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T10:05:00Z", events_appended=1)
        self.assertTrue(should_write_shared_status(prev, with_events))

        # State transition ok -> blocked -> writes immediately.
        blocked = CollectorStatus(
            collector="mac-chatdb",
            status="blocked",
            updated_at="2026-04-15T10:05:00Z",
            error_code="security_challenge",
        )
        self.assertTrue(should_write_shared_status(prev, blocked))

        # Same blocked status with same error_code after 10 min -> throttled.
        blocked_same = CollectorStatus(
            collector="mac-chatdb",
            status="blocked",
            updated_at="2026-04-15T10:15:00Z",
            error_code="security_challenge",
        )
        self.assertFalse(should_write_shared_status(blocked, blocked_same))

        # Error code change -> writes immediately.
        blocked_new_code = CollectorStatus(
            collector="mac-chatdb",
            status="blocked",
            updated_at="2026-04-15T10:15:00Z",
            error_code="rate_limit",
        )
        self.assertTrue(should_write_shared_status(blocked, blocked_new_code))

    def test_folder_status_writes_throttles_preserves_timestamps_and_enforces_lww(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events_dir = Path(tmp) / "events"
            delivery = DeliveryConfig(mode="folder", events_dir=str(events_dir))
            t0 = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)

            r1 = record_collector_status(delivery, collector_name="mac-chatdb", status="ok", events_appended=2, now=t0)
            self.assertTrue(r1.did_write)
            self.assertEqual(r1.scope, "folder")

            # 15m later with 0 events -> throttled.
            r2 = record_collector_status(
                delivery,
                collector_name="mac-chatdb",
                status="ok",
                events_appended=0,
                now=t0 + timedelta(minutes=15),
            )
            self.assertFalse(r2.did_write)
            self.assertEqual(r2.skipped_reason, "throttled_6h")

            # Blocked transition writes immediately and preserves prior last_success_at & last_event_at.
            r3 = record_collector_status(
                delivery,
                collector_name="mac-chatdb",
                status="blocked",
                error_code="captcha",
                message="https://u:SECRET_PASS@test.invalid/r?t=XYZ blocked",
                now=t0 + timedelta(minutes=20),
            )
            self.assertTrue(r3.did_write)
            raw = json.loads((events_dir / "_status" / "mac-chatdb.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["last_success_at"], "2026-04-15T10:00:00Z")
            self.assertEqual(raw["last_event_at"], "2026-04-15T10:00:00Z")
            self.assertNotIn("SECRET_PASS", raw["message"])
            self.assertNotIn("XYZ", raw["message"])

            # Stale earlier timestamp with state transition must not overwrite newer disk status (LWW).
            r4 = record_collector_status(
                delivery,
                collector_name="mac-chatdb",
                status="ok",
                events_appended=1,
                now=t0 + timedelta(minutes=5),
            )
            self.assertFalse(r4.did_write)
            self.assertEqual(r4.skipped_reason, "lww_kept_existing")

            # Lazy read returns current snapshot cleanly.
            statuses = read_collector_statuses(delivery, ["mac-chatdb", "missing-col"])
            self.assertEqual(statuses[0]["status"], "blocked")
            self.assertEqual(statuses[1]["status"], "unknown")

    def test_git_mode_never_commits_status_to_git_branch_and_writes_local_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "remote.git"
            work = base / "work"
            status_dir = base / "local-status"
            cfg_path = base / "config.json"
            csv_path = base / "empty.csv"
            csv_path.write_text("Date,Amount,Currency,Description,TransferWise ID\n", encoding="utf-8")

            git_env = dict(os.environ)
            git_env["GIT_AUTHOR_NAME"] = "Test"
            git_env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
            git_env["GIT_COMMITTER_NAME"] = "Test"
            git_env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
            (work / "main.bean").write_text('option "operating_currency" "CNY"\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "seed"], env=git_env, check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "push", str(remote), "main:refs/heads/main"], check=True, capture_output=True)

            seed_head = subprocess.check_output(
                ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/main"], text=True
            ).strip()

            cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(
                    mode="git",
                    remote_url=str(remote),
                    branch="main",
                    cache_dir=str(base / "git-cache"),
                    status_dir=str(status_dir),
                ),
                collectors=(
                    CollectorEntry(
                        name="csv-wise",
                        type="csv_bridge",
                        enabled=True,
                        options={"csv_path": str(csv_path), "mapping": {"preset": "wise"}},
                    ),
                ),
            )
            save_config(cfg_path, cfg)

            out: List[str] = []
            rc = main(["run", "--config", str(cfg_path), "--json", "--no-notify"], output_fn=out.append)
            self.assertEqual(rc, 0)
            after_head = subprocess.check_output(
                ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/main"], text=True
            ).strip()
            # Zero commits added to Git branch!
            self.assertEqual(after_head, seed_head)
            tree_files = subprocess.check_output(
                ["git", "--git-dir", str(remote), "ls-tree", "-r", "--name-only", after_head], text=True
            ).splitlines()
            self.assertFalse(any("_status" in p for p in tree_files))
            # Local status file WAS written.
            local_status = json.loads((status_dir / "csv-wise.json").read_text(encoding="utf-8"))
            self.assertEqual(local_status["status"], "ok")

    def test_icloud_status_routes_exclusively_via_swift_coordinator_and_rejects_raw_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_icloud = Path(tmp) / "Library" / "Mobile Documents" / "iCloud~org~zaxh~kinako" / "Documents" / "events"
            delivery_folder = DeliveryConfig(mode="folder", events_dir=str(fake_icloud))
            with self.assertRaises(AppenderError) as ctx:
                record_collector_status(delivery_folder, collector_name="mac-chatdb", status="ok")
            self.assertEqual(ctx.exception.code, "icloud_requires_coordinator")

            # Missing binary in icloud mode fails closed without raw writes (platform-aware for Linux CI).
            delivery_missing = DeliveryConfig(
                mode="icloud",
                events_dir=str(fake_icloud),
                appender_binary=str(Path(tmp) / "missing-bin"),
            )
            with self.assertRaises(AppenderError) as ctx2:
                record_collector_status(delivery_missing, collector_name="mac-chatdb", status="ok")
            expected_code = "missing_swift_appender" if sys.platform == "darwin" else "icloud_unsupported_platform"
            self.assertEqual(ctx2.exception.code, expected_code)
            self.assertFalse((fake_icloud / "_status" / "mac-chatdb.json").exists())

            # Explicitly test non-darwin Linux branch as well (B16).
            with mock.patch.object(status_mod.sys, "platform", "linux"):
                with self.assertRaises(AppenderError) as ctx_linux:
                    record_collector_status(delivery_missing, collector_name="mac-chatdb", status="ok")
                self.assertEqual(ctx_linux.exception.code, "icloud_unsupported_platform")

            # B8: Simulated macOS FPFS UF_DATALESS flag must NOT invoke _read_regular_nofollow.
            status_path = fake_icloud / "_status" / "mac-chatdb.json"
            status_path.parent.mkdir(parents=True, exist_ok=True)
            status_path.write_text('{"collector":"mac-chatdb","schema_version":1,"status":"ok","updated_at":"2026-04-15T10:00:00Z"}\n', encoding="utf-8")
            real_lstat = status_mod.os.lstat
            norm_status = str(status_path.resolve())

            def fake_dataless_lstat(p):
                st = real_lstat(p)
                if str(Path(p).resolve()) == norm_status:
                    return SimpleNamespace(st_mode=st.st_mode, st_flags=UF_DATALESS)
                return st

            with mock.patch.object(status_mod.os, "lstat", side_effect=fake_dataless_lstat), mock.patch.object(
                status_mod, "_read_regular_nofollow", wraps=status_mod._read_regular_nofollow
            ) as mock_read:
                lazy = read_collector_statuses(delivery_missing, ["mac-chatdb"])
                self.assertEqual(lazy[0]["status"], "not_downloaded")
                self.assertEqual(mock_read.call_count, 0)
            status_path.unlink()

            # B7 + Real compiled Swift binary: overlapping concurrent first writes respect 6h throttle inside Swift lock.
            swift_bin = find_swift_appender()
            if sys.platform == "darwin" and swift_bin is not None:
                delivery_real = DeliveryConfig(
                    mode="icloud",
                    events_dir=str(fake_icloud),
                    appender_binary=str(swift_bin),
                )
                t0 = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
                real_writer = status_mod._write_status_via_swift_coordinator
                first_results: List[Any] = []

                def interleaved_writer(*args, **kwargs):
                    # First writer lands inside the coordinator right before second writer executes.
                    first_results.append(
                        real_writer(
                            fake_icloud / "_status" / "mac-chatdb.json",
                            CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T10:00:00Z"),
                            timeout_seconds=10.0,
                            appender_binary=swift_bin,
                            min_interval_seconds=21600,
                        )
                    )
                    return real_writer(*args, **kwargs)

                with mock.patch.object(status_mod, "_write_status_via_swift_coordinator", side_effect=interleaved_writer):
                    second = record_collector_status(
                        delivery_real,
                        collector_name="mac-chatdb",
                        status="ok",
                        events_appended=0,
                        now=t0 + timedelta(seconds=1),
                    )
                self.assertTrue(first_results[0].did_write)
                self.assertFalse(second.did_write)
                self.assertEqual(second.skipped_reason, "throttled_6h")

            # S1: Float schema_version / events_appended must be rejected.
            with self.assertRaises(ValueError):
                CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T10:00:00Z", schema_version=1.0)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                CollectorStatus(collector="mac-chatdb", status="ok", updated_at="2026-04-15T10:00:00Z", events_appended=1.0)  # type: ignore[arg-type]

    def test_macos_notification_uses_safe_argv_and_redacts_secrets(self) -> None:
        captured: List[List[str]] = []

        def fake_runner(cmd):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        ok = notify_macos_blocked(
            "mac-ictrl",
            "security_challenge",
            'Prompt "quoted" \\ https://user:TOP_SECRET@test.invalid/p?tok=999\nline2',
            runner=fake_runner,
            platform_name="darwin",
        )
        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        cmd = captured[0]
        self.assertEqual(cmd[0], "osascript")
        sep_idx = cmd.index("--")
        script_args = cmd[:sep_idx]
        argv_values = cmd[sep_idx + 1 :]
        # AppleScript body must never interpolate user text.
        self.assertNotIn("TOP_SECRET", " ".join(script_args))
        self.assertNotIn("quoted", " ".join(script_args))
        self.assertEqual(len(argv_values), 3)
        self.assertNotIn("TOP_SECRET", argv_values[0])
        self.assertNotIn("tok=999", argv_values[0])
        self.assertNotIn("\n", argv_values[0])

        # Non-darwin returns False without calling osascript.
        self.assertFalse(notify_macos_blocked("mac-ictrl", "captcha", "msg", runner=fake_runner, platform_name="linux"))
        self.assertEqual(len(captured), 1)

        # B9: Uncontrolled iCTRL subprocess stderr with Bearer token & URL credentials must never leak.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "cfg.json"
            events_dir = base / "events"
            csv_path = base / "ok.csv"
            csv_path.write_text("Date,Amount,Currency,Description,TransferWise ID\n", encoding="utf-8")
            cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="folder", events_dir=str(events_dir)),
                collectors=(
                    CollectorEntry(
                        name="phone",
                        type="ictrl_phone",
                        enabled=True,
                        options={
                            "command": [
                                sys.executable,
                                "-c",
                                "import sys; sys.exit('Authorization: Bearer FAKE_BEARER_999 https://u:FAKE_PW@test.invalid/r?t=SECRET_Q')",
                            ]
                        },
                    ),
                    CollectorEntry(
                        name="missing-opt",
                        type="csv_bridge",
                        enabled=True,
                        options={},
                    ),
                    CollectorEntry(
                        name="good-csv",
                        type="csv_bridge",
                        enabled=True,
                        options={"csv_path": str(csv_path), "mapping": {"preset": "wise"}},
                    ),
                ),
            )
            save_config(cfg_path, cfg)

            out: List[str] = []
            errs: List[str] = []
            notified: List[str] = []

            def cap_notify(name, code, msg):
                notified.append(f"{name}:{code}:{msg}")
                return True

            with mock.patch("kinako_collectors.cli.notify_macos_blocked", side_effect=cap_notify):
                rc = main(["run", "--config", str(cfg_path), "--json"], output_fn=out.append, error_fn=errs.append)

            self.assertEqual(rc, 1)
            combined = "\n".join(out + errs + notified) + (events_dir / "_status" / "phone.json").read_text(encoding="utf-8")
            self.assertNotIn("FAKE_BEARER_999", combined)
            self.assertNotIn("FAKE_PW", combined)
            self.assertNotIn("SECRET_Q", combined)
            # B12: Missing csv_path did not abort remaining collector `good-csv`.
            parsed_out = json.loads(out[0])
            self.assertEqual([r["collector"] for r in parsed_out["results"]], ["phone", "missing-opt", "good-csv"])
            self.assertEqual(parsed_out["results"][2]["delivery"]["appended"], 0)

            # B9 + S6: Arbitrary blocked_by credential must map to fixed error_code + redacted message,
            # and malformed status writer JSON (`{}`) must convert cleanly without leaking KeyError.
            cfg_b9 = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="folder", events_dir=str(events_dir)),
                collectors=(
                    CollectorEntry(
                        name="phone-b9",
                        type="ictrl_phone",
                        enabled=True,
                        options={
                            "command": [
                                sys.executable,
                                "-c",
                                'import json; print(json.dumps({"blocked_by": \'auth failed token=FAKE_TOK_77 {"api_key":"FAKE_KEY_88"}\'}))',
                            ]
                        },
                    ),
                ),
            )
            cfg_b9_path = base / "config-b9.json"
            save_config(cfg_b9_path, cfg_b9)
            out_b9: List[str] = []
            errs_b9: List[str] = []
            with mock.patch("kinako_collectors.cli.notify_macos_blocked"):
                rc_b9 = main(["run", "--config", str(cfg_b9_path), "--json"], output_fn=out_b9.append, error_fn=errs_b9.append)
            self.assertEqual(rc_b9, 1)
            res_b9 = json.loads(out_b9[0])["results"][0]
            self.assertEqual(res_b9["error_code"], "blocked_by_remote")
            disk_b9 = (events_dir / "_status" / "phone-b9.json").read_text(encoding="utf-8")
            combined_b9 = "\n".join(out_b9 + errs_b9) + disk_b9
            self.assertNotIn("FAKE_TOK_77", combined_b9)
            self.assertNotIn("FAKE_KEY_88", combined_b9)

            cfg_s6 = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="icloud", events_dir=str(events_dir)),
                collectors=(
                    CollectorEntry(name="bad-opt", type="ictrl_phone", enabled=True, options={"max_visual_taps": True}),
                ),
            )
            cfg_s6_path = base / "config-s6.json"
            save_config(cfg_s6_path, cfg_s6)
            out_s6: List[str] = []
            with mock.patch("kinako_collectors.delivery.status.find_swift_appender", return_value=Path("/bin/echo")), mock.patch(
                "kinako_collectors.delivery.status.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout=b"{}", stderr=b""),
            ), mock.patch("kinako_collectors.cli.notify_macos_blocked") as mock_s6_n:
                rc_s6 = main(["run", "--config", str(cfg_s6_path), "--json"], output_fn=out_s6.append, error_fn=lambda _: None)
            self.assertEqual(rc_s6, 1)
            self.assertEqual(mock_s6_n.call_count, 1)
            self.assertIsNone(json.loads(out_s6[0])["results"][0]["status"])

            # B12: Status write TimeoutExpired does not skip notification or remaining collector.
            with mock.patch("kinako_collectors.cli.record_collector_status", side_effect=subprocess.TimeoutExpired("s", 10)), mock.patch(
                "kinako_collectors.cli.notify_macos_blocked"
            ) as mock_n:
                out2: List[str] = []
                rc2 = main(["run", "--config", str(cfg_path), "--json"], output_fn=out2.append, error_fn=lambda _: None)
            self.assertEqual(rc2, 1)
            self.assertEqual(mock_n.call_count, 2)
            self.assertEqual(len(json.loads(out2[0])["results"]), 3)

    def test_watermark_save_failure_preserves_delivered_count_in_status(self) -> None:
        # B13: Delivered events count must NOT be zeroed when commit_watermark() fails.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "chat.db"
            wm_path = base / "wm.json"
            events_dir = base / "events"
            cfg_path = base / "config.json"

            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute("CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);")
            conn.execute("INSERT INTO handle (ROWID, id) VALUES (1, 'MapleBank95000');")
            ts_ns = int((datetime(2026, 4, 15, 6, 30, tzinfo=timezone.utc).timestamp() - APPLE_EPOCH_UNIX) * 1_000_000_000)
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (12, ?, 1, ?, NULL);",
                (ts_ns, "【MapleBank】尾号4321 4月15日 14:30消费人民币18.00元，商户：Harbor Tea，可用余额500.00元。"),
            )
            conn.commit()
            conn.close()

            save_config(
                cfg_path,
                CollectorConfig(
                    version=1,
                    delivery=DeliveryConfig(mode="folder", events_dir=str(events_dir)),
                    collectors=(
                        CollectorEntry(
                            name="mac-chatdb",
                            type="bank_sms",
                            enabled=True,
                            options={
                                "chat_db_path": str(db_path),
                                "watermark_path": str(wm_path),
                                "rules": [get_sms_rule_preset("cn_card_generic")],
                            },
                        ),
                    ),
                ),
            )

            out: List[str] = []
            with mock.patch("kinako_collectors.cli.notify_macos_blocked"), mock.patch(
                "kinako_collectors.collectors.bank_sms.WatermarkStore.save_last_rowid",
                side_effect=OSError("disk full"),
            ):
                rc = main(["run", "--config", str(cfg_path), "--json"], output_fn=out.append, error_fn=lambda _: None)

            self.assertEqual(rc, 1)
            st = json.loads((events_dir / "_status" / "mac-chatdb.json").read_text(encoding="utf-8"))
            self.assertEqual(st["status"], "error")
            self.assertEqual(st["error_code"], "watermark_save_failed")
            self.assertEqual(st["events_appended"], 1)
            self.assertIn("last_event_at", st)

    def test_multi_collector_run_isolates_failure_records_status_and_continues_remaining(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "chat.db"
            wm_path = base / "wm.json"
            events_dir = base / "events"
            cfg_path = base / "config.json"
            fake_ictrl = base / "locked_ictrl.py"
            fake_ictrl.write_text(
                'import json; print(json.dumps({"system": {"screen_locked": True}}))\n',
                encoding="utf-8",
            )

            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);"
            )
            conn.execute("INSERT INTO handle (ROWID, id) VALUES (1, 'MapleBank95000');")
            ts_ns = int((datetime(2026, 4, 15, 6, 30, tzinfo=timezone.utc).timestamp() - APPLE_EPOCH_UNIX) * 1_000_000_000)
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (12, ?, 1, ?, NULL);",
                (ts_ns, "【MapleBank】尾号4321 4月15日 14:30消费人民币18.00元，商户：Harbor Tea，可用余额500.00元。"),
            )
            conn.commit()
            conn.close()

            cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="folder", events_dir=str(events_dir)),
                collectors=(
                    CollectorEntry(
                        name="mac-ictrl",
                        type="ictrl_phone",
                        enabled=True,
                        options={"command": [sys.executable, str(fake_ictrl)], "apps": ["wechat"]},
                    ),
                    CollectorEntry(
                        name="mac-chatdb",
                        type="bank_sms",
                        enabled=True,
                        options={
                            "chat_db_path": str(db_path),
                            "watermark_path": str(wm_path),
                            "rules": [get_sms_rule_preset("cn_card_generic")],
                        },
                    ),
                ),
            )
            save_config(cfg_path, cfg)

            out: List[str] = []
            errs: List[str] = []
            with mock.patch("kinako_collectors.cli.notify_macos_blocked") as mock_notify:
                rc = main(["run", "--config", str(cfg_path), "--json"], output_fn=out.append, error_fn=errs.append)

            self.assertEqual(rc, 1)
            payload = json.loads(out[0])
            self.assertFalse(payload["ok"])
            self.assertEqual(len(payload["results"]), 2)
            self.assertEqual(payload["results"][0]["error_code"], "device_locked")
            self.assertEqual(payload["results"][1]["delivery"]["appended"], 1)
            mock_notify.assert_called_once()

            # Both status files reflect exact outcomes, and bank_sms watermark committed.
            ictrl_st = json.loads((events_dir / "_status" / "mac-ictrl.json").read_text(encoding="utf-8"))
            sms_st = json.loads((events_dir / "_status" / "mac-chatdb.json").read_text(encoding="utf-8"))
            self.assertEqual((ictrl_st["status"], ictrl_st["error_code"]), ("blocked", "device_locked"))
            self.assertEqual((sms_st["status"], sms_st["events_appended"]), ("ok", 1))
            self.assertTrue(wm_path.is_file())


class SetupWizardAndServiceTests(unittest.TestCase):
    def test_setup_wizard_interactive_multi_collector_and_live_sms_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.json"
            events_dir = base / "events"
            fake_chat_db = base / "chat.db"
            sqlite3.connect(str(fake_chat_db)).close()

            answers = iter([
                "folder",  # delivery mode
                str(events_dir),  # events dir
                "y",  # enable bank_sms
                "mac-chatdb",  # collector name
                "cn_card_generic",  # rule template
                "Maple Bank",  # display name
                "bank-maple",  # channel
                "MapleBank,95000",  # senders
                "CNY",  # currency
                "【MapleBank】尾号4321 4月15日 14:30消费人民币25.00元，商户：Harbor Tea，可用余额800.00元。",  # sample SMS
                "n",  # add another bank rule?
                "y",  # enable ictrl_phone
                "mac-ictrl",  # ictrl name
                "wechat,alipay",  # apps
                "/usr/local/bin/ictrl",  # ictrl path
                "n",  # install launchd?
            ])
            outputs: List[str] = []
            rc = run_setup_wizard(
                config_path=cfg_path,
                input_fn=lambda _p: next(answers),
                output_fn=outputs.append,
                icloud_docs=base / "missing-icloud",
                chat_db_path=fake_chat_db,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(cfg_path.stat().st_mode & 0o777, 0o600)
            joined = "\n".join(outputs)
            self.assertIn("Matched: amount=25.00 CNY direction=out merchant=Harbor Tea balance=800.00", joined)
            loaded = load_config(cfg_path)
            self.assertEqual([c.name for c in loaded.collectors], ["mac-chatdb", "mac-ictrl"])
            self.assertEqual(loaded.collectors[0].options["rules"][0]["sender_contains"], ["MapleBank", "95000"])

            # B15: Unknown collector type in non-interactive setup fails closed instead of falling back to csv_bridge.
            with self.assertRaises(ConfigError):
                run_setup_wizard(
                    config_path=base / "bad-setup.json",
                    non_interactive=True,
                    mode="folder",
                    events_dir=str(events_dir),
                    collector_types=["bank_sm"],
                    icloud_docs=base / "missing-icloud",
                    chat_db_path=fake_chat_db,
                    output_fn=lambda _: None,
                )

    def test_service_install_status_logs_uninstall_and_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.json"
            events_dir = base / "events"
            agents_dir = base / "LaunchAgents"
            out_log = base / "logs" / "out.log"
            err_log = base / "logs" / "err.log"

            cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="folder", events_dir=str(events_dir)),
                collectors=(
                    CollectorEntry(
                        name="mac-chatdb",
                        type="bank_sms",
                        enabled=True,
                        options={"chat_db_path": str(base / "chat.db"), "rules": []},
                    ),
                ),
            )
            save_config(cfg_path, cfg)
            record_collector_status(cfg.delivery, collector_name="mac-chatdb", status="ok", events_appended=3)

            calls: List[List[str]] = []

            def fake_runner(cmd):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="loaded\n", stderr="")

            installed = install_service(
                config_path=cfg_path,
                label="org.zaxh.kinako.testsvc",
                interval_seconds=600,
                executable="/usr/local/bin/kinako-collect",
                launch_agents_dir=agents_dir,
                stdout_path=out_log,
                stderr_path=err_log,
                runner=fake_runner,
                platform_name="darwin",
                uid=501,
            )
            self.assertTrue(installed["installed"])
            plist_path = Path(installed["plist_path"])
            self.assertTrue(plist_path.is_file())
            parsed = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(parsed["StartInterval"], 600)
            self.assertEqual(calls[-1][:3], ["launchctl", "bootstrap", "gui/501"])

            status = service_status(
                config_path=cfg_path,
                label="org.zaxh.kinako.testsvc",
                launch_agents_dir=agents_dir,
                runner=fake_runner,
                platform_name="darwin",
                uid=501,
            )
            self.assertTrue(status["loaded"])
            self.assertEqual(status["collectors"][0]["status"], "ok")
            text = format_service_status_text(status)
            self.assertIn("mac-chatdb: ok [folder]", text)

            out_log.write_text("line1\nline2\nline3\n", encoding="utf-8")
            err_log.write_text("err1\n", encoding="utf-8")
            logs = read_service_logs(lines=2, stdout_path=out_log, stderr_path=err_log)
            self.assertEqual(logs["stdout"], ["line2", "line3"])
            self.assertEqual(logs["stderr"], ["err1"])

            uninstalled = uninstall_service(
                label="org.zaxh.kinako.testsvc",
                launch_agents_dir=agents_dir,
                runner=fake_runner,
                platform_name="darwin",
                uid=501,
            )
            self.assertTrue(uninstalled["removed_plist"])
            self.assertFalse(plist_path.exists())

            # B10: Path-traversal label MUST fail closed without touching parent files.
            outside_plist = base / "other.plist"
            outside_plist.write_text("keep-me", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_service(
                    config_path=cfg_path,
                    label="../other",
                    executable="/usr/local/bin/kinako-collect",
                    launch_agents_dir=agents_dir,
                    stdout_path=out_log,
                    stderr_path=err_log,
                    runner=fake_runner,
                    platform_name="darwin",
                    uid=501,
                )
            with self.assertRaises(ValueError):
                uninstall_service(
                    label="../other",
                    launch_agents_dir=agents_dir,
                    runner=fake_runner,
                    platform_name="darwin",
                    uid=501,
                )
            self.assertEqual(outside_plist.read_text(encoding="utf-8"), "keep-me")

            # B14: Missing installed `kinako-collect` executable MUST fail closed (never write `python3 run`).
            with mock.patch("kinako_collectors.service.shutil.which", return_value=None):
                with self.assertRaises(RuntimeError):
                    install_service(
                        config_path=cfg_path,
                        label="org.zaxh.kinako.testsvc",
                        launch_agents_dir=agents_dir,
                        stdout_path=out_log,
                        stderr_path=err_log,
                        runner=fake_runner,
                        platform_name="darwin",
                        uid=501,
                    )

            # B11: bootout permission failure & unrelated code 37 ("Boot-out failed: 37") MUST preserve plist.
            install_service(
                config_path=cfg_path,
                label="org.zaxh.kinako.testsvc",
                executable="/usr/local/bin/kinako-collect",
                launch_agents_dir=agents_dir,
                stdout_path=out_log,
                stderr_path=err_log,
                runner=fake_runner,
                platform_name="darwin",
                uid=501,
            )
            for fail_rc, fail_err in (
                (1, "Operation not permitted"),
                (37, "Boot-out failed: 37: Operation already in progress"),
            ):
                with self.assertRaises(RuntimeError):
                    uninstall_service(
                        label="org.zaxh.kinako.testsvc",
                        launch_agents_dir=agents_dir,
                        runner=lambda cmd, r=fail_rc, e=fail_err: subprocess.CompletedProcess(cmd, r, stdout="", stderr=e),
                        platform_name="darwin",
                        uid=501,
                    )
                self.assertTrue(plist_path.is_file())
            # Clean uninstall succeeds when bootout returns "No such process" (already unloaded).
            res_un = uninstall_service(
                label="org.zaxh.kinako.testsvc",
                launch_agents_dir=agents_dir,
                runner=lambda cmd: subprocess.CompletedProcess(cmd, 3, stdout="", stderr="Boot-out failed: 3: No such process"),
                platform_name="darwin",
                uid=501,
            )
            self.assertTrue(res_un["removed_plist"])
            self.assertFalse(plist_path.exists())

            # Symlink plist destination must fail closed.
            real_other = base / "other-link-target.plist"
            real_other.write_text("keep", encoding="utf-8")
            os.symlink(real_other, plist_path)
            with self.assertRaises(RuntimeError):
                install_service(
                    config_path=cfg_path,
                    label="org.zaxh.kinako.testsvc",
                    executable="/usr/local/bin/kinako-collect",
                    launch_agents_dir=agents_dir,
                    stdout_path=out_log,
                    stderr_path=err_log,
                    runner=fake_runner,
                    platform_name="darwin",
                    uid=501,
                )
            self.assertEqual(real_other.read_text(encoding="utf-8"), "keep")

    def test_service_install_collector_filter_and_cli_passthrough(self) -> None:
        from unittest import mock
        from kinako_collectors.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.json"
            events_dir = base / "events"
            agents_dir = base / "LaunchAgents"
            out_log = base / "logs" / "out.log"
            err_log = base / "logs" / "err.log"

            cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="folder", events_dir=str(events_dir)),
                collectors=(
                    CollectorEntry(
                        name="mac-chatdb",
                        type="bank_sms",
                        enabled=True,
                        options={"chat_db_path": str(base / "chat.db"), "rules": []},
                    ),
                    CollectorEntry(
                        name="mac-ictrl",
                        type="ictrl_phone",
                        enabled=True,
                        options={"command": ["ictrl"], "apps": ["wechat"]},
                    ),
                ),
            )
            save_config(cfg_path, cfg)

            calls: List[List[str]] = []

            def fake_runner(cmd):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

            installed = install_service(
                config_path=cfg_path,
                label="org.zaxh.kinako.sms",
                interval_seconds=600,
                collector_name="mac-chatdb",
                executable="/usr/local/bin/kinako-collect",
                launch_agents_dir=agents_dir,
                stdout_path=out_log,
                stderr_path=err_log,
                runner=fake_runner,
                platform_name="darwin",
                uid=501,
            )
            self.assertEqual(installed["collector_name"], "mac-chatdb")
            parsed = plistlib.loads(Path(installed["plist_path"]).read_bytes())
            self.assertEqual(
                parsed["ProgramArguments"],
                ["/usr/local/bin/kinako-collect", "run", "--config", str(cfg_path), "mac-chatdb"],
            )

            with self.assertRaises(ValueError):
                install_service(
                    config_path=cfg_path,
                    label="org.zaxh.kinako.sms",
                    collector_name="unknown-collector",
                    executable="/usr/local/bin/kinako-collect",
                    launch_agents_dir=agents_dir,
                    stdout_path=out_log,
                    stderr_path=err_log,
                    runner=fake_runner,
                    platform_name="darwin",
                    uid=501,
                )

            captured: Dict[str, Any] = {}

            def fake_install(**kwargs):
                captured.update(kwargs)
                return {
                    "installed": True,
                    "label": kwargs["label"],
                    "plist_path": str(agents_dir / f"{kwargs['label']}.plist"),
                    "interval_seconds": kwargs["interval_seconds"],
                    "collector_name": kwargs["collector_name"],
                    "stdout_path": str(out_log),
                    "stderr_path": str(err_log),
                }

            cli_out: List[str] = []
            with mock.patch("kinako_collectors.cli.install_service", side_effect=fake_install):
                rc = cli_main(
                    [
                        "service",
                        "install",
                        "--config",
                        str(cfg_path),
                        "--label",
                        "org.zaxh.kinako.sms",
                        "--interval",
                        "600",
                        "--collector",
                        "mac-chatdb",
                        "--executable",
                        "/usr/local/bin/kinako-collect",
                        "--json",
                    ],
                    output_fn=cli_out.append,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(captured["collector_name"], "mac-chatdb")
            self.assertEqual(captured["interval_seconds"], 600)
            self.assertEqual(json.loads(cli_out[0])["collector_name"], "mac-chatdb")


if __name__ == "__main__":
    unittest.main()
