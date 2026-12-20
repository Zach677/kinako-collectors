"""Fail-closed event file appender for iCloud Drive (via Swift coordinator) and local folders."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from kinako_collectors.protocol import (
    CapturedEvent,
    decode_jsonl,
    encode_jsonl,
)

ICLOUD_MOBILE_DOCS_MARKER = ("Library", "Mobile Documents")


class AppenderError(RuntimeError):
    """Structured fail-closed error from iCloud or local folder append."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AppendSummary:
    """Result summary for an event append operation."""

    appended: int
    skipped_duplicates: int
    total_incoming: int
    did_write: bool
    target: str

    def to_dict(self) -> dict:
        return {
            "appended": self.appended,
            "did_write": self.did_write,
            "skipped_duplicates": self.skipped_duplicates,
            "target": self.target,
            "total_incoming": self.total_incoming,
        }


def _lexical_absolute_path(target: Path) -> str:
    expanded = os.path.expanduser(str(target))
    if not os.path.isabs(expanded):
        expanded = os.path.join(os.getcwd(), expanded)
    normalized = posixpath.normpath(expanded)
    if sys.platform == "darwin":
        for alias in ("/var/", "/tmp/", "/etc/"):
            if normalized.startswith(alias):
                return "/private" + normalized
        if normalized in ("/var", "/tmp", "/etc"):
            return "/private" + normalized
    return normalized


def is_icloud_path(target: Path) -> bool:
    """Returns True if target lies inside iCloud Drive or has a sibling `.icloud` placeholder."""
    normalized = _lexical_absolute_path(target)
    parts = tuple(part for part in normalized.split("/") if part)
    for index in range(len(parts) - 1):
        if (
            parts[index].lower() == ICLOUD_MOBILE_DOCS_MARKER[0].lower()
            and parts[index + 1].lower() == ICLOUD_MOBILE_DOCS_MARKER[1].lower()
        ):
            return True

    parent = posixpath.dirname(normalized)
    basename = posixpath.basename(normalized)
    if basename:
        expected_placeholder = f".{basename}.icloud"
        placeholder = posixpath.join(parent, expected_placeholder)
        try:
            st = os.lstat(placeholder)
            if stat.S_ISREG(st.st_mode):
                return True
        except OSError:
            pass
        if sys.platform == "darwin":
            expected_lower = expected_placeholder.lower()
            try:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        if entry.name.lower() == expected_lower and entry.is_file(follow_symlinks=False):
                            return True
            except OSError:
                pass
    return False


def _repo_swift_package_dir() -> Path:
    # src/kinako_collectors/delivery/appender.py -> repo root -> swift/kinako-event-append
    return Path(__file__).resolve().parents[3] / "swift" / "kinako-event-append"


def _is_executable_file(path: Path) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(path, os.X_OK)


def find_swift_appender(
    explicit_binary: Optional[Path] = None,
    *,
    build_if_missing: bool = False,
) -> Optional[Path]:
    """Locates the compiled macOS `kinako-event-append` binary, optionally building on demand."""
    if explicit_binary is not None:
        return explicit_binary if _is_executable_file(explicit_binary) else None

    candidates: List[Path] = []
    env_bin = os.environ.get("KINAKO_EVENT_APPEND_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))

    on_path = shutil.which("kinako-event-append")
    if on_path:
        candidates.append(Path(on_path))

    package_dir = _repo_swift_package_dir()
    candidates.append(package_dir / ".build" / "release" / "kinako-event-append")
    candidates.append(package_dir / ".build" / "debug" / "kinako-event-append")

    cache_bin = Path.home() / ".cache" / "kinako-collectors" / "bin" / "kinako-event-append"
    candidates.append(cache_bin)

    for candidate in candidates:
        if _is_executable_file(candidate):
            return candidate

    if build_if_missing and sys.platform == "darwin" and (package_dir / "Package.swift").is_file():
        scratch_dir = Path.home() / ".cache" / "kinako-collectors" / "swift-build"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [
                "swift",
                "build",
                "-c",
                "release",
                "--package-path",
                str(package_dir),
                "--scratch-path",
                str(scratch_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return None
        built = scratch_dir / "release" / "kinako-event-append"
        if _is_executable_file(built):
            cache_bin.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(built, cache_bin)
            return cache_bin
    return None


def _append_via_swift_coordinator(
    target: Path,
    events: Sequence[CapturedEvent],
    *,
    timeout_seconds: float,
    appender_binary: Optional[Path],
    build_if_missing: bool,
) -> AppendSummary:
    if sys.platform != "darwin":
        raise AppenderError(
            "icloud_unsupported_platform",
            "iCloud Drive coordinated appends require macOS with kinako-event-append.",
        )

    binary = find_swift_appender(explicit_binary=appender_binary, build_if_missing=build_if_missing)
    if binary is None:
        raise AppenderError(
            "missing_swift_appender",
            "kinako-event-append binary not found; refusing raw write to iCloud Drive.",
        )

    payload = encode_jsonl(events)
    cmd = [
        str(binary),
        "--target",
        str(target),
        "--timeout",
        str(timeout_seconds),
    ]
    proc = subprocess.run(
        cmd,
        input=payload,
        capture_output=True,
        check=False,
        timeout=max(timeout_seconds + 15.0, 20.0),
    )
    if proc.returncode != 0:
        err_text = proc.stderr.decode("utf-8", errors="replace").strip()
        try:
            err_obj = json.loads(err_text)
            if isinstance(err_obj, dict) and "error" in err_obj:
                raise AppenderError(
                    str(err_obj.get("error", "appender_failed")),
                    str(err_obj.get("message", err_text)),
                )
        except json.JSONDecodeError:
            pass
        raise AppenderError(
            "appender_failed",
            err_text or f"kinako-event-append exited with status {proc.returncode}",
        )

    out_text = proc.stdout.decode("utf-8", errors="replace").strip()
    try:
        summary_obj = json.loads(out_text)
    except json.JSONDecodeError as exc:
        raise AppenderError("invalid_appender_output", f"Non-JSON output: {out_text}") from exc

    return AppendSummary(
        appended=int(summary_obj["appended"]),
        skipped_duplicates=int(summary_obj["skipped_duplicates"]),
        total_incoming=int(summary_obj["total_incoming"]),
        did_write=bool(summary_obj["did_write"]),
        target=str(summary_obj["target"]),
    )


def _inspect_local_path(normalized_path: str) -> bool:
    """Checks all parent components and target with lstat; returns True if target exists."""
    parts = [part for part in normalized_path.split("/") if part]
    if not parts:
        raise AppenderError("invalid_target", "Target path cannot be root.")

    current = ""
    for index, part in enumerate(parts):
        current += "/" + part
        is_target = index == len(parts) - 1
        try:
            st = os.lstat(current)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return False
            if exc.errno == errno.ELOOP:
                raise AppenderError("symlink_not_allowed", f"Symlink loop: {current}") from exc
            raise AppenderError("io_error", f"lstat failed for {current}: {exc}") from exc

        if stat.S_ISLNK(st.st_mode):
            raise AppenderError("symlink_not_allowed", f"Symlink is not allowed: {current}")
        if is_target:
            if not stat.S_ISREG(st.st_mode):
                raise AppenderError("not_regular_file", f"Target is not a regular file: {current}")
            return True
        if not stat.S_ISDIR(st.st_mode):
            raise AppenderError("not_regular_file", f"Parent path is not a directory: {current}")
    return False


def _ensure_local_parents_safe(normalized_path: str) -> None:
    parts = [part for part in normalized_path.split("/") if part]
    if len(parts) < 2:
        return
    current = ""
    for part in parts[:-1]:
        current += "/" + part
        try:
            st = os.lstat(current)
            if stat.S_ISLNK(st.st_mode):
                raise AppenderError("symlink_not_allowed", f"Parent symlink is not allowed: {current}")
            if not stat.S_ISDIR(st.st_mode):
                raise AppenderError("not_regular_file", f"Parent path is not a directory: {current}")
            continue
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                raise AppenderError("io_error", f"Failed to inspect {current}: {exc}") from exc

        try:
            os.mkdir(current, 0o755)
        except FileExistsError:
            pass
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode):
            raise AppenderError("symlink_not_allowed", f"Parent symlink appeared: {current}")
        if not stat.S_ISDIR(st.st_mode):
            raise AppenderError("not_regular_file", f"Parent path is not a directory: {current}")


def _read_regular_nofollow(path: str) -> bytes:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AppenderError("symlink_not_allowed", f"Symlink rejected on open: {path}") from exc
        raise AppenderError("io_error", f"Failed to open {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AppenderError("not_regular_file", f"Target is not a regular file: {path}")
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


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


def _append_local_folder(
    target: Path,
    events: Sequence[CapturedEvent],
) -> AppendSummary:
    if is_icloud_path(target):
        raise AppenderError(
            "icloud_requires_coordinator",
            "Refusing raw local-folder write inside iCloud Drive; use mode='icloud' or 'auto'.",
        )

    normalized_path = _lexical_absolute_path(target)
    exists = _inspect_local_path(normalized_path)
    if not events:
        if exists:
            raw = _read_regular_nofollow(normalized_path)
            _, errors = decode_jsonl(raw)
            if errors:
                raise AppenderError(
                    "corrupt_existing_file",
                    f"Line {errors[0].line}: {errors[0].error}",
                )
        return AppendSummary(
            appended=0,
            skipped_duplicates=0,
            total_incoming=0,
            did_write=False,
            target=normalized_path,
        )

    _ensure_local_parents_safe(normalized_path)
    parent_dir = posixpath.dirname(normalized_path)
    basename = posixpath.basename(normalized_path)
    lock_path = posixpath.join(parent_dir, f".kinako-append-{basename}.lock")
    lock_flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        lock_fd = os.open(lock_path, lock_flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AppenderError("symlink_not_allowed", f"Lockfile is a symlink: {lock_path}") from exc
        raise AppenderError("io_error", f"Failed to open lockfile {lock_path}: {exc}") from exc

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        exists_inside = _inspect_local_path(normalized_path)
        existing_bytes = b""
        existing_ids: Set[str] = set()
        if exists_inside:
            existing_bytes = _read_regular_nofollow(normalized_path)
            existing_events, errors = decode_jsonl(existing_bytes)
            if errors:
                raise AppenderError(
                    "corrupt_existing_file",
                    f"Line {errors[0].line}: {errors[0].error}",
                )
            for item in existing_events:
                existing_ids.update(item.all_ids)

        new_events, skipped = _dedupe_incoming(existing_ids, events)
        if not new_events:
            return AppendSummary(
                appended=0,
                skipped_duplicates=skipped,
                total_incoming=len(events),
                did_write=False,
                target=normalized_path,
            )

        addition = encode_jsonl(new_events)
        if existing_bytes and not existing_bytes.endswith(b"\n"):
            merged = existing_bytes + b"\n" + addition
        else:
            merged = existing_bytes + addition

        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=parent_dir,
                prefix=f".{basename}.tmp.",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(merged)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, normalized_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        return AppendSummary(
            appended=len(new_events),
            skipped_duplicates=skipped,
            total_incoming=len(events),
            did_write=True,
            target=normalized_path,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def append_events(
    target: Path,
    events: Sequence[CapturedEvent],
    *,
    mode: str = "auto",
    timeout_seconds: float = 10.0,
    appender_binary: Optional[Path] = None,
    build_if_missing: bool = False,
) -> AppendSummary:
    """Appends Event Protocol v1 records to target using iCloud coordinator or locked local replace."""
    if mode not in ("auto", "icloud", "folder"):
        raise AppenderError("invalid_mode", f"Unsupported delivery mode: {mode!r}")

    effective_mode = mode
    if mode == "auto":
        effective_mode = "icloud" if is_icloud_path(target) else "folder"

    if effective_mode == "icloud":
        return _append_via_swift_coordinator(
            target,
            events,
            timeout_seconds=timeout_seconds,
            appender_binary=appender_binary,
            build_if_missing=build_if_missing,
        )
    return _append_local_folder(target, events)
