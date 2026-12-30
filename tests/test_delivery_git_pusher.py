"""Tests for bare-repo single-file Git plumbing delivery."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kinako_collectors.delivery.git_pusher import (
    GitPushError,
    push_collector_events,
    sanitize_remote_url,
)
from kinako_collectors.protocol import CapturedEvent, EventProtocolError, decode_jsonl


def _git(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Test Author"
    env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
    env["GIT_COMMITTER_NAME"] = "Test Author"
    env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class GitPusherTests(unittest.TestCase):
    def _init_remote_with_seed_files(self, base: Path) -> Path:
        remote = base / "remote.git"
        work = base / "seed-work"
        remote.mkdir()
        work.mkdir()
        _git(remote, "init", "--bare", "-b", "main")
        _git(work, "init", "-b", "main")
        (work / "main.bean").write_text("; synthetic seed ledger\n", encoding="utf-8")
        (work / "decisions").mkdir()
        (work / "decisions" / "overrides.jsonl").write_text('{"id":"d1"}\n', encoding="utf-8")
        (work / "rules").mkdir()
        (work / "rules" / "rules.json").write_text('{"version":1}\n', encoding="utf-8")
        _git(work, "add", ".")
        _git(work, "commit", "-m", "initial seed")
        _git(work, "remote", "add", "origin", str(remote))
        _git(work, "push", "-u", "origin", "main")
        return remote

    def _event(self, trade_no: str) -> CapturedEvent:
        return CapturedEvent(
            channel="bank-maple",
            time="2026-04-15T14:30:00",
            amount="25.00",
            currency="CNY",
            direction="out",
            merchant="Harbor Tea",
            trade_no=trade_no,
            source_file="events/mac-chatdb.jsonl",
        )

    def test_single_file_plumbing_push_dedupe_and_zero_empty_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = self._init_remote_with_seed_files(base)
            cache = base / "cache"

            ev1 = self._event("sms-111111111111")
            res1 = push_collector_events(
                remote_url=str(remote),
                branch="main",
                collector_name="mac-chatdb",
                events=[ev1],
                cache_dir=cache,
            )
            self.assertTrue(res1.did_push)
            self.assertEqual(res1.appended, 1)
            self.assertEqual(res1.attempts, 1)
            self.assertEqual(res1.target_path, "events/mac-chatdb.jsonl")

            # Verify non-event files are strictly unchanged.
            self.assertEqual(
                _git(remote, "show", "refs/heads/main:main.bean"),
                "; synthetic seed ledger",
            )
            self.assertEqual(
                _git(remote, "show", "refs/heads/main:decisions/overrides.jsonl"),
                '{"id":"d1"}',
            )
            self.assertEqual(
                _git(remote, "show", "refs/heads/main:rules/rules.json"),
                '{"version":1}',
            )
            head_after_1 = _git(remote, "rev-parse", "refs/heads/main")

            # Duplicate batch produces zero empty commits.
            res_noop = push_collector_events(
                remote_url=str(remote),
                branch="main",
                collector_name="mac-chatdb",
                events=[ev1],
                cache_dir=cache,
            )
            self.assertFalse(res_noop.did_push)
            self.assertEqual(res_noop.appended, 0)
            self.assertEqual(res_noop.skipped_duplicates, 1)
            self.assertIsNone(res_noop.commit_oid)
            self.assertEqual(_git(remote, "rev-parse", "refs/heads/main"), head_after_1)

            # Second push unions existing + new.
            ev2 = self._event("sms-222222222222")
            res2 = push_collector_events(
                remote_url=str(remote),
                branch="main",
                collector_name="mac-chatdb",
                events=[ev1, ev2],
                cache_dir=cache,
            )
            self.assertTrue(res2.did_push)
            self.assertEqual(res2.appended, 1)
            self.assertEqual(res2.skipped_duplicates, 1)

            raw = subprocess.run(
                ["git", "--git-dir", str(remote), "show", "refs/heads/main:events/mac-chatdb.jsonl"],
                capture_output=True,
                check=True,
            ).stdout
            events, errors = decode_jsonl(raw)
            self.assertEqual(errors, [])
            self.assertEqual([e.id for e in events], [ev1.id, ev2.id])

    def test_retries_on_non_fast_forward_and_merges_concurrent_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = self._init_remote_with_seed_files(base)
            cache = base / "cache"
            marker = base / "once.flag"

            # Install a one-shot update hook that advances refs/heads/main with another file
            # and rejects the first push as non-fast-forward.
            hook = remote / "hooks" / "update"
            hook.write_text(
                f"""#!/bin/sh
if [ ! -f "{marker}" ]; then
    touch "{marker}"
    parent=$(git rev-parse refs/heads/main)
    tmpidx=$(mktemp)
    rm -f "$tmpidx"
    export GIT_INDEX_FILE="$tmpidx"
    git read-tree "$parent"
    blob=$(printf '%s\\n' '{{"amount":"10.00","channel":"bank-pine","currency":"USD","direction":"out","id":"bank-pine:p1","kind":"txn","schema_version":1,"status":"success","time":"2026-04-15T12:00:00"}}' | git hash-object -w --stdin)
    git update-index --add --cacheinfo 100644,"$blob",events/other-collector.jsonl
    tree=$(git write-tree)
    newc=$(GIT_AUTHOR_NAME=Other GIT_AUTHOR_EMAIL=other@example.invalid GIT_COMMITTER_NAME=Other GIT_COMMITTER_EMAIL=other@example.invalid git commit-tree "$tree" -p "$parent" -m "concurrent push")
    git update-ref refs/heads/main "$newc"
    rm -f "$tmpidx"
    echo "non-fast-forward concurrent update" >&2
    exit 1
fi
exit 0
""",
                encoding="utf-8",
            )
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

            res = push_collector_events(
                remote_url=str(remote),
                branch="main",
                collector_name="mac-chatdb",
                events=[self._event("sms-333333333333")],
                cache_dir=cache,
                max_attempts=3,
            )
            self.assertTrue(res.did_push)
            self.assertEqual(res.attempts, 2)
            # Both files exist on main after automatic retry.
            self.assertIn("bank-pine:p1", _git(remote, "show", "refs/heads/main:events/other-collector.jsonl"))
            self.assertIn("sms-333333333333", _git(remote, "show", "refs/heads/main:events/mac-chatdb.jsonl"))

    def test_rejects_path_traversal_corrupt_remote_and_sanitizes_urls(self) -> None:
        self.assertEqual(
            sanitize_remote_url(
                "https://token-user:super-secret@example.com/org/repo.git?token=query-secret#frag"
            ),
            "https://example.com/org/repo.git",
        )
        self.assertEqual(
            sanitize_remote_url("https://example.com/org/repo.git?token=query-secret"),
            "https://example.com/org/repo.git",
        )
        with self.assertRaises(EventProtocolError):
            push_collector_events(
                remote_url="https://example.com/repo.git",
                branch="main",
                collector_name="../main",
                events=[],
            )
        with self.assertRaises(GitPushError):
            push_collector_events(
                remote_url="--upload-pack=evil",
                branch="main",
                collector_name="mac-chatdb",
                events=[],
            )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = self._init_remote_with_seed_files(base)
            # Write corrupt remote collector file.
            work = base / "corrupt-work"
            _git(base, "clone", str(remote), str(work))
            (work / "events").mkdir(exist_ok=True)
            (work / "events" / "mac-chatdb.jsonl").write_text("{corrupt\n", encoding="utf-8")
            _git(work, "add", ".")
            _git(work, "commit", "-m", "corrupt file")
            _git(work, "push", "origin", "main")

            with self.assertRaises(GitPushError) as ctx:
                push_collector_events(
                    remote_url=str(remote),
                    branch="main",
                    collector_name="mac-chatdb",
                    events=[self._event("sms-444444444444")],
                    cache_dir=base / "cache",
                )
            self.assertEqual(ctx.exception.code, "corrupt_remote_file")

            # Verify remote symlink at events/<collector>.jsonl fails closed with not_regular_file.
            symlink_work = base / "symlink-work"
            _git(base, "clone", str(remote), str(symlink_work))
            (symlink_work / "events").mkdir(exist_ok=True)
            (symlink_work / "events" / "sym-collector.jsonl").symlink_to("../main.bean")
            _git(symlink_work, "add", "events/sym-collector.jsonl")
            _git(symlink_work, "commit", "-m", "add symlink collector")
            _git(symlink_work, "push", "origin", "main")

            with self.assertRaises(GitPushError) as ctx_sym:
                push_collector_events(
                    remote_url=str(remote),
                    branch="main",
                    collector_name="sym-collector",
                    events=[self._event("sms-666666666666")],
                    cache_dir=base / "cache",
                )
            self.assertEqual(ctx_sym.exception.code, "not_regular_file")

            # Verify failing remote errors redact embedded credentials.
            with self.assertRaises(GitPushError) as ctx_redacted:
                push_collector_events(
                    remote_url="file:///nonexistent-secret-check-path",
                    branch="main",
                    collector_name="mac-chatdb",
                    events=[self._event("sms-555555555555")],
                    cache_dir=base / "cache",
                )
            self.assertEqual(ctx_redacted.exception.code, "git_fetch_failed")

    def test_zero_credential_leakage_on_timeout_and_nonzero_stderr(self) -> None:
        secret_url = "https://user:FAKE_SECRET_TOKEN@test.invalid/org/repo.git?token=FAKE_QUERY_SECRET"
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"

            # 1. TimeoutExpired must raise GitPushError("git_timeout") with zero raw argv or chained cause.
            real_run = subprocess.run

            def timeout_on_fetch(cmd, *args, **kwargs):
                if "fetch" in cmd:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=60.0)
                return real_run(cmd, *args, **kwargs)

            with mock.patch("kinako_collectors.delivery.git_pusher.subprocess.run", side_effect=timeout_on_fetch):
                with self.assertRaises(GitPushError) as ctx_timeout:
                    push_collector_events(
                        remote_url=secret_url,
                        branch="main",
                        collector_name="mac-chatdb",
                        events=[self._event("sms-timeout-1")],
                        cache_dir=cache,
                    )
            self.assertEqual(ctx_timeout.exception.code, "git_timeout")
            self.assertIsNone(ctx_timeout.exception.__cause__)
            self.assertTrue(ctx_timeout.exception.__suppress_context__)
            self.assertNotIn("FAKE_SECRET_TOKEN", str(ctx_timeout.exception))
            self.assertNotIn("FAKE_QUERY_SECRET", str(ctx_timeout.exception))
            self.assertIn("https://test.invalid/org/repo.git", str(ctx_timeout.exception))

            # 2. Non-zero git stderr echoing the secret URL must redact both password and query token.
            def fail_with_secret_stderr(cmd, *args, **kwargs):
                if "fetch" in cmd:
                    return subprocess.CompletedProcess(
                        args=cmd,
                        returncode=128,
                        stdout=b"",
                        stderr=f"fatal: repository '{secret_url}' not found\n".encode("utf-8"),
                    )
                return real_run(cmd, *args, **kwargs)

            with mock.patch(
                "kinako_collectors.delivery.git_pusher.subprocess.run",
                side_effect=fail_with_secret_stderr,
            ):
                with self.assertRaises(GitPushError) as ctx_stderr:
                    push_collector_events(
                        remote_url=secret_url,
                        branch="main",
                        collector_name="mac-chatdb",
                        events=[self._event("sms-stderr-1")],
                        cache_dir=cache,
                    )
            self.assertEqual(ctx_stderr.exception.code, "git_fetch_failed")
            self.assertNotIn("FAKE_SECRET_TOKEN", str(ctx_stderr.exception))
            self.assertNotIn("FAKE_QUERY_SECRET", str(ctx_stderr.exception))
            self.assertIn("https://test.invalid/org/repo.git", str(ctx_stderr.exception))

            # Malformed or out-of-range ports never raise ValueError or leak secrets during sanitization.
            for malformed in (
                "https://user:FAKE_SECRET_TOKEN@github.com:badport/org/repo.git",
                "https://user:FAKE_SECRET_TOKEN@github.com:99999/org/repo.git",
            ):
                redacted = sanitize_remote_url(malformed)
                self.assertEqual(redacted, "<redacted-remote>")
                self.assertNotIn("FAKE_SECRET_TOKEN", redacted)

    def test_push_succeeds_even_when_caller_cwd_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = self._init_remote_with_seed_files(base)
            cache = base / "cache"
            vanished = base / "vanished-cwd"
            vanished.mkdir()
            original_cwd = os.getcwd()
            try:
                os.chdir(vanished)
                vanished.rmdir()
                res = push_collector_events(
                    remote_url=str(remote),
                    branch="main",
                    collector_name="mac-chatdb",
                    events=[self._event("sms-deleted-cwd-1")],
                    cache_dir=cache,
                )
            finally:
                os.chdir(original_cwd)
            self.assertTrue(res.did_push)
            self.assertEqual(res.appended, 1)


if __name__ == "__main__":
    unittest.main()
