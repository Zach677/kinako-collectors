"""Tests for configuration validation, templates, and the `kinako-collect` CLI."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import List
from unittest import mock

from kinako_collectors.cli import main
from kinako_collectors.collectors.bank_sms import APPLE_EPOCH_UNIX
from kinako_collectors.config import (
    CONFIG_VERSION,
    CollectorConfig,
    CollectorEntry,
    ConfigError,
    DeliveryConfig,
    load_config,
    save_config,
    validate_config_dict,
)
from kinako_collectors.protocol import CapturedEvent, decode_jsonl, encode_jsonl
from kinako_collectors.templates.presets import (
    get_csv_preset_names,
    get_sms_rule_preset,
    render_launchd_plist,
)


class ConfigAndCLITests(unittest.TestCase):
    def test_config_validation_and_0600_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = CollectorConfig(
                version=CONFIG_VERSION,
                delivery=DeliveryConfig(mode="folder", events_dir=str(Path(tmp) / "events")),
                collectors=(
                    CollectorEntry(
                        name="csv-wise",
                        type="csv_bridge",
                        enabled=True,
                        options={"csv_path": "./in.csv", "mapping": {"preset": "wise"}},
                    ),
                ),
            )
            save_config(cfg_path, cfg)
            self.assertEqual(cfg_path.stat().st_mode & 0o777, 0o600)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.delivery.mode, "folder")
            self.assertEqual(loaded.collectors[0].name, "csv-wise")

        # Reject invalid version, path traversal collector name, duplicate names, missing git remote.
        with self.assertRaises(ConfigError):
            validate_config_dict({"version": 2, "delivery": {"mode": "folder", "events_dir": "/tmp"}})
        with self.assertRaises(ConfigError):
            validate_config_dict(
                {
                    "version": 1,
                    "delivery": {"mode": "folder", "events_dir": "/tmp"},
                    "collectors": [{"name": "../escape", "type": "csv_bridge"}],
                }
            )
        with self.assertRaises(ConfigError):
            validate_config_dict(
                {
                    "version": 1,
                    "delivery": {"mode": "git", "branch": "main"},
                    "collectors": [],
                }
            )

    def test_cli_init_interactive_and_non_interactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_non = base / "non-interactive.json"
            out_non: List[str] = []
            rc = main(
                [
                    "init",
                    "--non-interactive",
                    "--config",
                    str(cfg_non),
                    "--mode",
                    "folder",
                    "--events-dir",
                    str(base / "events"),
                    "--collector-type",
                    "csv_bridge",
                    "--collector-name",
                    "local-csv",
                ],
                output_fn=out_non.append,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(cfg_non.stat().st_mode & 0o777, 0o600)
            loaded = load_config(cfg_non)
            self.assertEqual(loaded.collectors[0].name, "local-csv")

            # Interactive prompts with injected input_fn
            cfg_int = base / "interactive.json"
            answers = iter(["folder", str(base / "events"), "bank_sms", "mac-chatdb"])
            out_int: List[str] = []
            rc_int = main(
                ["init", "--config", str(cfg_int)],
                input_fn=lambda _prompt: next(answers),
                output_fn=out_int.append,
            )
            self.assertEqual(rc_int, 0)
            loaded_int = load_config(cfg_int)
            self.assertEqual(loaded_int.collectors[0].type, "bank_sms")

    def test_cli_run_dry_run_and_live_bank_sms_delivery_plus_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "chat.db"
            wm_path = base / "watermark.json"
            events_dir = base / "events"
            cfg_path = base / "config.json"

            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);"
            )
            conn.execute("INSERT INTO handle (ROWID, id) VALUES (1, 'MapleBank95000');")
            ts_ns = int((datetime(2026, 4, 15, 6, 30, tzinfo=timezone.utc).timestamp() - APPLE_EPOCH_UNIX) * 1_000_000_000)
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (7, ?, 1, ?, NULL);",
                (
                    ts_ns,
                    "【MapleBank】尾号4321 4月15日 14:30消费人民币22.00元，商户：Harbor Tea，可用余额900.00元。",
                ),
            )
            conn.commit()
            conn.close()

            cfg = CollectorConfig(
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
            )
            save_config(cfg_path, cfg)

            # Doctor passes against synthetic folder + readable SQLite chat.db
            doc_out: List[str] = []
            rc_doc = main(["doctor", "--config", str(cfg_path), "--json"], output_fn=doc_out.append)
            self.assertEqual(rc_doc, 0)
            doc_json = json.loads(doc_out[0])
            self.assertTrue(doc_json["ok"])

            # Dry run collects 1 event without writing file or watermark
            dry_out: List[str] = []
            rc_dry = main(
                ["run", "--config", str(cfg_path), "--dry-run", "--json"],
                output_fn=dry_out.append,
            )
            self.assertEqual(rc_dry, 0)
            self.assertEqual(json.loads(dry_out[0])["results"][0]["events_collected"], 1)
            self.assertFalse((events_dir / "mac-chatdb.jsonl").exists())
            self.assertFalse(wm_path.exists())

            # Real run writes events/mac-chatdb.jsonl and commits watermark
            run_out: List[str] = []
            rc_run = main(
                ["run", "--config", str(cfg_path), "--json"],
                output_fn=run_out.append,
            )
            self.assertEqual(rc_run, 0)
            res = json.loads(run_out[0])["results"][0]
            self.assertEqual(res["delivery"]["appended"], 1)
            self.assertTrue(wm_path.is_file())
            stored, errors = decode_jsonl((events_dir / "mac-chatdb.jsonl").read_bytes())
            self.assertEqual(errors, [])
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].merchant, "Harbor Tea")

    def test_cli_append_and_schedule_generators(self) -> None:
        self.assertEqual(get_csv_preset_names(), ["apple_card", "chase", "revolut", "wise"])
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            in_file = base / "incoming.jsonl"
            target = base / "events" / "manual.jsonl"
            ev = CapturedEvent(
                channel="bank-maple",
                time="2026-04-15T14:30:00",
                amount="15.00",
                trade_no="M-1",
            )
            in_file.write_bytes(encode_jsonl([ev]))

            out_lines: List[str] = []
            rc = main(
                ["append", "--target", str(target), "--mode", "folder", "--input", str(in_file)],
                output_fn=out_lines.append,
            )
            self.assertEqual(rc, 0)
            summary = json.loads(out_lines[0])
            self.assertEqual(summary["appended"], 1)
            self.assertTrue(summary["did_write"])

            # Invalid JSONL fails closed
            bad_file = base / "bad.jsonl"
            bad_file.write_bytes(b"{invalid\n")
            errs: List[str] = []
            rc_bad = main(
                ["append", "--target", str(target), "--mode", "folder", "--input", str(bad_file)],
                error_fn=errs.append,
            )
            self.assertEqual(rc_bad, 1)
            self.assertTrue(errs)

            # Schedule launchd XML parses cleanly via plistlib with expanded absolute log paths
            plist_out: List[str] = []
            rc_plist = main(
                ["schedule", "--config", str(base / "config.json"), "--format", "launchd"],
                output_fn=plist_out.append,
            )
            self.assertEqual(rc_plist, 0)
            parsed_plist = plistlib.loads(plist_out[0].encode("utf-8"))
            self.assertEqual(parsed_plist["Label"], "org.zaxh.kinako.collectors")
            self.assertTrue(os.path.isabs(parsed_plist["StandardOutPath"]))
            self.assertTrue(os.path.isabs(parsed_plist["StandardErrorPath"]))
            self.assertFalse(parsed_plist["StandardOutPath"].startswith("~"))
            self.assertFalse(parsed_plist["StandardErrorPath"].startswith("~"))
            self.assertEqual(
                parsed_plist["StandardOutPath"],
                str(Path.home() / "Library" / "Logs" / "kinako-collectors.out.log"),
            )
            self.assertEqual(
                parsed_plist["StandardErrorPath"],
                str(Path.home() / "Library" / "Logs" / "kinako-collectors.err.log"),
            )

            # Caller-supplied ~/ paths in render_launchd_plist also expand to absolute paths
            custom_plist = plistlib.loads(
                render_launchd_plist(
                    executable="/usr/local/bin/kinako-collect",
                    config_path=str(base / "config.json"),
                    stdout_path="~/custom/out.log",
                    stderr_path="~/custom/err.log",
                ).encode("utf-8")
            )
            self.assertEqual(custom_plist["StandardOutPath"], str(Path.home() / "custom" / "out.log"))
            self.assertEqual(custom_plist["StandardErrorPath"], str(Path.home() / "custom" / "err.log"))

            cron_out: List[str] = []
            rc_cron = main(
                [
                    "schedule",
                    "--config",
                    str(base / "config.json"),
                    "--format",
                    "cron",
                    "--collector",
                    "mac-chatdb",
                ],
                output_fn=cron_out.append,
            )
            self.assertEqual(rc_cron, 0)
            self.assertIn("*/15 * * * *", cron_out[0])
            self.assertIn("mac-chatdb", cron_out[0])

    def test_failed_delivery_leaves_bank_sms_watermark_uncommitted_and_stdin_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "chat.db"
            wm_path = base / "watermark.json"
            events_dir = base / "events"
            events_dir.mkdir()
            # Pre-seed corrupt target so delivery fails closed.
            (events_dir / "mac-chatdb.jsonl").write_bytes(b"{corrupt\n")
            cfg_path = base / "config.json"

            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);")
            conn.execute(
                "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, date INTEGER, handle_id INTEGER, text TEXT, attributedBody BLOB);"
            )
            conn.execute("INSERT INTO handle (ROWID, id) VALUES (1, 'MapleBank95000');")
            ts_ns = int(
                (datetime(2026, 4, 15, 6, 30, tzinfo=timezone.utc).timestamp() - APPLE_EPOCH_UNIX)
                * 1_000_000_000
            )
            conn.execute(
                "INSERT INTO message (ROWID, date, handle_id, text, attributedBody) VALUES (9, ?, 1, ?, NULL);",
                (
                    ts_ns,
                    "【MapleBank】尾号4321 4月15日 14:30消费人民币22.00元，商户：Harbor Tea，可用余额900.00元。",
                ),
            )
            conn.commit()
            conn.close()

            cfg = CollectorConfig(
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
            )
            save_config(cfg_path, cfg)

            errs: List[str] = []
            rc = main(["run", "--config", str(cfg_path)], error_fn=errs.append)
            self.assertEqual(rc, 1)
            self.assertTrue(errs)
            # Watermark must NOT be written when delivery fails!
            self.assertFalse(wm_path.exists())

            # Subprocess stdin test for `kinako-collect append`
            stdin_target = base / "events" / "stdin-test.jsonl"
            ev = CapturedEvent(
                channel="bank-maple",
                time="2026-04-15T14:30:00",
                amount="11.00",
                trade_no="STDIN-1",
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "kinako_collectors.cli",
                    "append",
                    "--target",
                    str(stdin_target),
                    "--mode",
                    "folder",
                ],
                input=encode_jsonl([ev]),
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            summary = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(summary["appended"], 1)

    def test_doctor_icloud_nonexistent_binary_and_git_branch_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Nonexistent explicit appender_binary must fail doctor in icloud mode.
            icloud_cfg_path = base / "icloud-config.json"
            icloud_cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(
                    mode="icloud",
                    events_dir=str(base / "Library" / "Mobile Documents" / "events"),
                    appender_binary=str(base / "does-not-exist-appender"),
                ),
                collectors=(),
            )
            save_config(icloud_cfg_path, icloud_cfg)

            ic_out: List[str] = []
            rc_ic = main(["doctor", "--config", str(icloud_cfg_path), "--json"], output_fn=ic_out.append)
            self.assertEqual(rc_ic, 1)
            ic_payload = json.loads(ic_out[0])
            self.assertFalse(ic_payload["ok"])
            ic_check = next(c for c in ic_payload["checks"] if c["name"] == "delivery_icloud")
            self.assertFalse(ic_check["ok"])

            # 2. Local bare repo: existing branch passes doctor, missing target branch fails doctor.
            remote = base / "remote.git"
            work = base / "work"
            remote.mkdir()
            work.mkdir()
            git_env = dict(os.environ)
            git_env["GIT_AUTHOR_NAME"] = "Test Author"
            git_env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
            git_env["GIT_COMMITTER_NAME"] = "Test Author"
            git_env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
            (work / "README.md").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(work), "commit", "-m", "seed"],
                env=git_env,
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(work), "push", str(remote), "main:refs/heads/main"],
                check=True,
                capture_output=True,
            )

            git_ok_cfg = base / "git-ok.json"
            save_config(
                git_ok_cfg,
                CollectorConfig(
                    version=1,
                    delivery=DeliveryConfig(mode="git", remote_url=str(remote), branch="main"),
                    collectors=(),
                ),
            )
            ok_out: List[str] = []
            self.assertEqual(
                main(["doctor", "--config", str(git_ok_cfg), "--json"], output_fn=ok_out.append),
                0,
            )
            self.assertTrue(json.loads(ok_out[0])["ok"])

            git_missing_cfg = base / "git-missing-branch.json"
            save_config(
                git_missing_cfg,
                CollectorConfig(
                    version=1,
                    delivery=DeliveryConfig(mode="git", remote_url=str(remote), branch="missing-branch"),
                    collectors=(),
                ),
            )
            miss_out: List[str] = []
            rc_miss = main(
                ["doctor", "--config", str(git_missing_cfg), "--json"],
                output_fn=miss_out.append,
            )
            self.assertEqual(rc_miss, 1)
            miss_payload = json.loads(miss_out[0])
            self.assertFalse(miss_payload["ok"])
            git_check = next(c for c in miss_payload["checks"] if c["name"] == "delivery_git")
            self.assertFalse(git_check["ok"])

            # 3. Timeout and non-zero stderr in doctor must never leak credentials or query tokens.
            secret_url = "https://user:FAKE_SECRET_TOKEN@test.invalid/org/repo.git?token=FAKE_QUERY_SECRET"
            secret_cfg = base / "git-secret.json"
            save_config(
                secret_cfg,
                CollectorConfig(
                    version=1,
                    delivery=DeliveryConfig(mode="git", remote_url=secret_url, branch="main"),
                    collectors=(),
                ),
            )

            def raise_timeout(cmd, *args, **kwargs):
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=20)

            to_out: List[str] = []
            to_err: List[str] = []
            with mock.patch("kinako_collectors.cli.subprocess.run", side_effect=raise_timeout):
                rc_to = main(
                    ["doctor", "--config", str(secret_cfg), "--json"],
                    output_fn=to_out.append,
                    error_fn=to_err.append,
                )
            self.assertEqual(rc_to, 1)
            combined_to = "\n".join(to_out + to_err)
            self.assertNotIn("FAKE_SECRET_TOKEN", combined_to)
            self.assertNotIn("FAKE_QUERY_SECRET", combined_to)
            self.assertIn("https://test.invalid/org/repo.git", combined_to)

            def fail_stderr(cmd, *args, **kwargs):
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=128,
                    stdout=b"",
                    stderr=f"fatal: could not read from '{secret_url}'\n".encode("utf-8"),
                )

            err_out: List[str] = []
            err_err: List[str] = []
            with mock.patch("kinako_collectors.cli.subprocess.run", side_effect=fail_stderr):
                rc_err = main(
                    ["doctor", "--config", str(secret_cfg), "--json"],
                    output_fn=err_out.append,
                    error_fn=err_err.append,
                )
            self.assertEqual(rc_err, 1)
            combined_err = "\n".join(err_out + err_err)
            self.assertNotIn("FAKE_SECRET_TOKEN", combined_err)
            self.assertNotIn("FAKE_QUERY_SECRET", combined_err)

            # 4. Top-level main() catches subprocess.TimeoutExpired cleanly without leaking cmd secrets.
            top_err: List[str] = []
            with mock.patch(
                "kinako_collectors.cli._handle_run",
                side_effect=subprocess.TimeoutExpired(cmd=["git", "fetch", secret_url], timeout=30),
            ):
                rc_top = main(["run", "--config", str(secret_cfg)], error_fn=top_err.append)
            self.assertEqual(rc_top, 1)
            self.assertTrue(top_err)
            self.assertNotIn("FAKE_SECRET_TOKEN", top_err[0])
            self.assertNotIn("FAKE_QUERY_SECRET", top_err[0])


if __name__ == "__main__":
    unittest.main()
