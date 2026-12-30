"""Plumbing-only single-file Git pusher using a dedicated bare cache repository."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit, urlunsplit

from kinako_collectors.protocol import (
    CapturedEvent,
    decode_jsonl,
    encode_jsonl,
    validate_collector_name,
)

_BRANCH_BAD_RE = re.compile(r"[\s~^:?*\[\]\\]|\.\.|@{")
_URL_IN_TEXT_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+")
_NON_FF_TOKENS = (
    "non-fast-forward",
    "fetch first",
    "failed to push some refs",
    "[rejected]",
    "cannot lock ref",
)


class GitPushError(RuntimeError):
    """Structured error raised when single-file Git plumbing delivery fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class GitPushResult:
    """Summary returned after a plumbing-only single-file Git push."""

    did_push: bool
    appended: int
    skipped_duplicates: int
    total_incoming: int
    commit_oid: Optional[str]
    attempts: int
    target_path: str

    def to_dict(self) -> dict:
        return {
            "appended": self.appended,
            "attempts": self.attempts,
            "commit_oid": self.commit_oid,
            "did_push": self.did_push,
            "skipped_duplicates": self.skipped_duplicates,
            "target_path": self.target_path,
            "total_incoming": self.total_incoming,
        }


def sanitize_remote_url(url: str) -> str:
    """Strips embedded credentials, query parameters, and fragments from URLs before logging."""
    try:
        parts = urlsplit(url)
        if parts.scheme and (parts.netloc or parts.query or parts.fragment):
            host = parts.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            if parts.port is not None:
                host = f"{host}:{parts.port}"
            return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return "<redacted-remote>"
    if "?" in url or "#" in url:
        return url.split("#", 1)[0].split("?", 1)[0]
    return url


def _validate_branch(branch: str) -> str:
    if (
        not branch
        or branch.startswith("-")
        or branch.startswith("/")
        or branch.endswith("/")
        or branch.endswith(".")
        or branch.endswith(".lock")
        or _BRANCH_BAD_RE.search(branch)
    ):
        raise GitPushError("invalid_branch", f"Invalid Git branch name: {branch!r}")
    return branch


def _validate_remote_url(remote_url: str) -> str:
    cleaned = remote_url.strip()
    if not cleaned or cleaned.startswith("-"):
        raise GitPushError("invalid_remote", "Git remote URL must be non-empty and not start with '-'.")
    return cleaned


def _run_git(
    args: Sequence[str],
    *,
    env: Dict[str, str],
    remote_url: str = "",
    input_bytes: Optional[bytes] = None,
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            input=input_bytes,
            capture_output=True,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        target = sanitize_remote_url(remote_url) if remote_url else "<git-remote>"
        raise GitPushError(
            "git_timeout",
            f"Git command timed out after {timeout}s for {target}",
        ) from None


def _sanitized_stderr(stderr_bytes: bytes, remote_url: str) -> str:
    text = stderr_bytes.decode("utf-8", errors="replace").strip()
    safe_url = sanitize_remote_url(remote_url)
    if remote_url and remote_url != safe_url:
        text = text.replace(remote_url, safe_url)
    text = _URL_IN_TEXT_RE.sub(lambda m: sanitize_remote_url(m.group(0)), text)
    return text


def _ensure_bare_cache(remote_url: str, cache_dir: Optional[Path], env: Dict[str, str]) -> Path:
    root = cache_dir if cache_dir is not None else Path.home() / ".cache" / "kinako-collectors" / "git"
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(sanitize_remote_url(remote_url).encode("utf-8")).hexdigest()[:16]
    bare_repo = root / f"{digest}.git"
    if not (bare_repo / "HEAD").is_file():
        proc = _run_git(["init", "--bare", str(bare_repo)], env=env, remote_url=remote_url, cwd=root)
        if proc.returncode != 0:
            raise GitPushError(
                "git_init_failed",
                _sanitized_stderr(proc.stderr, remote_url) or "git init --bare failed",
            )
    return bare_repo


def _dedupe_incoming(
    existing_ids: Set[str],
    events: Sequence[CapturedEvent],
) -> Tuple[List[CapturedEvent], int]:
    seen = set(existing_ids)
    accepted: List[CapturedEvent] = []
    skipped = 0
    for event in events:
        if any(candidate in seen for candidate in event.all_ids):
            skipped += 1
            continue
        seen.update(event.all_ids)
        accepted.append(event)
    return accepted, skipped


def _is_non_fast_forward(stderr_text: str) -> bool:
    lowered = stderr_text.lower()
    return any(token in lowered for token in _NON_FF_TOKENS)


def push_collector_events(
    remote_url: str,
    branch: str,
    collector_name: str,
    events: Sequence[CapturedEvent],
    *,
    cache_dir: Optional[Path] = None,
    max_attempts: int = 3,
    commit_author_name: str = "Kinako Collector",
    commit_author_email: str = "collector@localhost",
    git_env: Optional[Dict[str, str]] = None,
) -> GitPushResult:
    """Updates only `events/<collector>.jsonl` on a remote Git branch via bare-repo plumbing."""
    safe_collector = validate_collector_name(collector_name)
    safe_branch = _validate_branch(branch)
    safe_remote = _validate_remote_url(remote_url)
    if max_attempts < 1:
        raise GitPushError("invalid_attempts", "max_attempts must be >= 1")

    rel_path = f"events/{safe_collector}.jsonl"
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_AUTHOR_NAME", commit_author_name)
    env.setdefault("GIT_AUTHOR_EMAIL", commit_author_email)
    env.setdefault("GIT_COMMITTER_NAME", commit_author_name)
    env.setdefault("GIT_COMMITTER_EMAIL", commit_author_email)
    if git_env:
        env.update(git_env)

    bare_repo = _ensure_bare_cache(safe_remote, cache_dir, env)
    lock_path = bare_repo / ".kinako-push.lock"
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        lock_fd = os.open(str(lock_path), lock_flags, 0o600)
    except OSError as exc:
        raise GitPushError("git_lock_failed", f"Failed to open cache lock {lock_path}: {exc}") from exc

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return _push_collector_events_locked(
            bare_repo=bare_repo,
            safe_remote=safe_remote,
            safe_branch=safe_branch,
            safe_collector=safe_collector,
            rel_path=rel_path,
            events=events,
            max_attempts=max_attempts,
            env=env,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _push_collector_events_locked(
    *,
    bare_repo: Path,
    safe_remote: str,
    safe_branch: str,
    safe_collector: str,
    rel_path: str,
    events: Sequence[CapturedEvent],
    max_attempts: int,
    env: Dict[str, str],
) -> GitPushResult:
    git_dir_args = ["--git-dir", str(bare_repo)]

    last_push_err = ""
    for attempt in range(1, max_attempts + 1):
        fetch_proc = _run_git(
            [*git_dir_args, "fetch", "--no-tags", "--", safe_remote, f"refs/heads/{safe_branch}"],
            env=env,
            remote_url=safe_remote,
            cwd=bare_repo,
        )
        if fetch_proc.returncode != 0:
            raise GitPushError(
                "git_fetch_failed",
                _sanitized_stderr(fetch_proc.stderr, safe_remote) or "git fetch failed",
            )

        rev_proc = _run_git([*git_dir_args, "rev-parse", "FETCH_HEAD"], env=env, remote_url=safe_remote, cwd=bare_repo)
        if rev_proc.returncode != 0:
            raise GitPushError(
                "git_rev_parse_failed",
                _sanitized_stderr(rev_proc.stderr, safe_remote) or "Failed to resolve FETCH_HEAD",
            )
        parent_oid = rev_proc.stdout.decode("utf-8").strip()

        existing_bytes = b""
        existing_ids: Set[str] = set()
        ls_proc = _run_git(
            [*git_dir_args, "ls-tree", parent_oid, "--", rel_path],
            env=env,
            remote_url=safe_remote,
            cwd=bare_repo,
        )
        if ls_proc.returncode != 0:
            raise GitPushError(
                "git_ls_tree_failed",
                _sanitized_stderr(ls_proc.stderr, safe_remote) or f"Failed to inspect {rel_path}",
            )
        ls_line = ls_proc.stdout.decode("utf-8", errors="replace").strip()
        if ls_line:
            mode = ls_line.split(" ", 1)[0]
            if mode not in ("100644", "100755"):
                raise GitPushError(
                    "not_regular_file",
                    f"Remote path {rel_path} has non-regular Git mode {mode}",
                )
            show_proc = _run_git(
                [*git_dir_args, "show", f"{parent_oid}:{rel_path}"],
                env=env,
                remote_url=safe_remote,
                cwd=bare_repo,
            )
            if show_proc.returncode != 0:
                raise GitPushError(
                    "git_show_failed",
                    _sanitized_stderr(show_proc.stderr, safe_remote) or f"Failed to read {rel_path}",
                )
            existing_bytes = show_proc.stdout
            existing_events, errors = decode_jsonl(existing_bytes)
            if errors:
                raise GitPushError(
                    "corrupt_remote_file",
                    f"{rel_path} line {errors[0].line}: {errors[0].error}",
                )
            for item in existing_events:
                existing_ids.update(item.all_ids)

        new_events, skipped = _dedupe_incoming(existing_ids, events)
        if not new_events:
            return GitPushResult(
                did_push=False,
                appended=0,
                skipped_duplicates=skipped,
                total_incoming=len(events),
                commit_oid=None,
                attempts=attempt,
                target_path=rel_path,
            )

        addition = encode_jsonl(new_events)
        if existing_bytes and not existing_bytes.endswith(b"\n"):
            merged = existing_bytes + b"\n" + addition
        else:
            merged = existing_bytes + addition

        with tempfile.TemporaryDirectory(prefix="kinako-git-index-") as tmp_dir:
            index_env = dict(env)
            index_env["GIT_INDEX_FILE"] = os.path.join(tmp_dir, "index")

            read_tree = _run_git(
                [*git_dir_args, "read-tree", parent_oid],
                env=index_env,
                remote_url=safe_remote,
                cwd=bare_repo,
            )
            if read_tree.returncode != 0:
                raise GitPushError(
                    "git_read_tree_failed",
                    _sanitized_stderr(read_tree.stderr, safe_remote),
                )

            hash_proc = _run_git(
                [*git_dir_args, "hash-object", "-w", "--stdin"],
                env=index_env,
                remote_url=safe_remote,
                input_bytes=merged,
                cwd=bare_repo,
            )
            if hash_proc.returncode != 0:
                raise GitPushError(
                    "git_hash_object_failed",
                    _sanitized_stderr(hash_proc.stderr, safe_remote),
                )
            blob_oid = hash_proc.stdout.decode("utf-8").strip()

            update_proc = _run_git(
                [
                    *git_dir_args,
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"100644,{blob_oid},{rel_path}",
                ],
                env=index_env,
                remote_url=safe_remote,
                cwd=bare_repo,
            )
            if update_proc.returncode != 0:
                raise GitPushError(
                    "git_update_index_failed",
                    _sanitized_stderr(update_proc.stderr, safe_remote),
                )

            write_tree = _run_git(
                [*git_dir_args, "write-tree"],
                env=index_env,
                remote_url=safe_remote,
                cwd=bare_repo,
            )
            if write_tree.returncode != 0:
                raise GitPushError(
                    "git_write_tree_failed",
                    _sanitized_stderr(write_tree.stderr, safe_remote),
                )
            tree_oid = write_tree.stdout.decode("utf-8").strip()

        message = f"events({safe_collector}): append {len(new_events)} event(s)"
        commit_proc = _run_git(
            [*git_dir_args, "commit-tree", tree_oid, "-p", parent_oid, "-m", message],
            env=env,
            remote_url=safe_remote,
            cwd=bare_repo,
        )
        if commit_proc.returncode != 0:
            raise GitPushError(
                "git_commit_tree_failed",
                _sanitized_stderr(commit_proc.stderr, safe_remote),
            )
        commit_oid = commit_proc.stdout.decode("utf-8").strip()

        push_proc = _run_git(
            [*git_dir_args, "push", "--", safe_remote, f"{commit_oid}:refs/heads/{safe_branch}"],
            env=env,
            remote_url=safe_remote,
            cwd=bare_repo,
        )
        if push_proc.returncode == 0:
            return GitPushResult(
                did_push=True,
                appended=len(new_events),
                skipped_duplicates=skipped,
                total_incoming=len(events),
                commit_oid=commit_oid,
                attempts=attempt,
                target_path=rel_path,
            )

        last_push_err = _sanitized_stderr(push_proc.stderr, safe_remote)
        if _is_non_fast_forward(last_push_err) and attempt < max_attempts:
            continue
        if _is_non_fast_forward(last_push_err):
            raise GitPushError(
                "non_fast_forward",
                f"Push rejected after {max_attempts} attempts: {last_push_err}",
            )
        raise GitPushError("git_push_failed", last_push_err or "git push failed")

    raise GitPushError("non_fast_forward", last_push_err or "Push retries exhausted")
