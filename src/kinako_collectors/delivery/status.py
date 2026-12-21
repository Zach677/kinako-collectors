"""Transport-aware collector health status persistence and macOS blocked notifications."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.config import DeliveryConfig
from kinako_collectors.delivery.appender import (
    AppenderError,
    _ensure_local_parents_safe,
    _inspect_local_path,
    _lexical_absolute_path,
    _read_regular_nofollow,
    find_swift_appender,
    is_icloud_path,
)
from kinako_collectors.delivery.git_pusher import sanitize_remote_url
from kinako_collectors.protocol import validate_collector_name

STATUS_SCHEMA_VERSION = 1
VALID_STATUS_VALUES = ("ok", "blocked", "error")
DEFAULT_SHARED_STATUS_INTERVAL_SECONDS = 6 * 3600  # 6 hours
UF_DATALESS = 0x40000000  # macOS APFS/FPFS dataless file flag (sys/stat.h)

_UTC_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_URL_IN_TEXT_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+")
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)?(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{4,}"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|token)\s*[:=]\s*[^\s,;\"']+"
)
_SECRET_JSON_KV_RE = re.compile(
    r'(?i)"(api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|token|authorization)"\s*:\s*"[^"]*"'
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

NotificationRunner = Callable[[Sequence[str]], subprocess.CompletedProcess]


def format_utc_timestamp(dt: Optional[datetime] = None) -> str:
    """Formats a datetime as canonical UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    target = dt if dt is not None else datetime.now(timezone.utc)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    else:
        target = target.astimezone(timezone.utc)
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_timestamp(raw: str) -> datetime:
    """Parses strict canonical UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    if not isinstance(raw, str) or not _UTC_TIMESTAMP_RE.match(raw):
        raise ValueError(f"Invalid UTC timestamp (expected YYYY-MM-DDTHH:MM:SSZ): {raw!r}")
    return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def sanitize_status_message(raw: str, *, max_length: int = 500) -> str:
    """Redacts URL credentials, Bearer/token/key secrets, and control characters."""
    cleaned = _URL_IN_TEXT_RE.sub(lambda m: sanitize_remote_url(m.group(0)), raw or "")
    cleaned = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1) or ''}{m.group(2)} <redacted>", cleaned)
    cleaned = _SECRET_JSON_KV_RE.sub(lambda m: f'"{m.group(1)}":"<redacted>"', cleaned)
    cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=<redacted>", cleaned)
    cleaned = _CONTROL_CHAR_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_length:
        return cleaned[: max_length - 3].rstrip() + "..."
    return cleaned


def default_local_status_dir() -> Path:
    """Returns the default machine-local status directory used by Git delivery mode."""
    override = os.environ.get("KINAKO_COLLECTOR_STATUS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Kinako" / "CollectorStatus"
    return Path.home() / ".local" / "state" / "kinako-collectors" / "status"


@dataclass(frozen=True)
class CollectorStatus:
    """Canonical `schema_version: 1` collector health status record."""

    collector: str
    status: str
    updated_at: str
    events_appended: int = 0
    last_success_at: Optional[str] = None
    last_event_at: Optional[str] = None
    error_code: Optional[str] = None
    message: Optional[str] = None
    schema_version: int = STATUS_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != STATUS_SCHEMA_VERSION:
            raise ValueError(f"schema_version must be exact integer {STATUS_SCHEMA_VERSION}")
        validate_collector_name(self.collector)
        if self.status not in VALID_STATUS_VALUES:
            raise ValueError(f"Invalid status {self.status!r}; expected one of {VALID_STATUS_VALUES}")
        parse_utc_timestamp(self.updated_at)
        if self.last_success_at is not None:
            parse_utc_timestamp(self.last_success_at)
        if self.last_event_at is not None:
            parse_utc_timestamp(self.last_event_at)
        if type(self.events_appended) is not int or self.events_appended < 0:
            raise ValueError("events_appended must be a non-negative exact integer")
        if self.error_code is not None:
            if not isinstance(self.error_code, str) or not self.error_code.strip() or len(self.error_code) > 128:
                raise ValueError("error_code must be a non-empty string (<= 128 chars)")
        if self.message is not None:
            if not isinstance(self.message, str) or len(self.message) > 500:
                raise ValueError("message must be a string (<= 500 chars)")

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "collector": self.collector,
            "events_appended": self.events_appended,
            "schema_version": STATUS_SCHEMA_VERSION,
            "status": self.status,
            "updated_at": self.updated_at,
        }
        if self.last_success_at:
            payload["last_success_at"] = self.last_success_at
        if self.last_event_at:
            payload["last_event_at"] = self.last_event_at
        if self.error_code:
            payload["error_code"] = self.error_code
        if self.message:
            payload["message"] = self.message
        return payload

    def encode(self) -> bytes:
        text = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return (text + "\n").encode("utf-8")

    @classmethod
    def from_dict(cls, raw: Any) -> CollectorStatus:
        if not isinstance(raw, dict):
            raise ValueError("CollectorStatus payload must be a JSON object")
        return cls(
            schema_version=raw.get("schema_version"),
            collector=str(raw.get("collector") or ""),
            status=str(raw.get("status") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            events_appended=raw.get("events_appended", 0),
            last_success_at=raw.get("last_success_at"),
            last_event_at=raw.get("last_event_at"),
            error_code=raw.get("error_code"),
            message=raw.get("message"),
        )


@dataclass(frozen=True)
class StatusRecordResult:
    """Result returned by `record_collector_status`."""

    collector: str
    scope: str
    target: str
    did_write: bool
    skipped_reason: Optional[str]
    status: str
    updated_at: str
    resolved_conflicts: int = 0

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "collector": self.collector,
            "did_write": self.did_write,
            "resolved_conflicts": self.resolved_conflicts,
            "scope": self.scope,
            "status": self.status,
            "target": self.target,
            "updated_at": self.updated_at,
        }
        if self.skipped_reason:
            payload["skipped_reason"] = self.skipped_reason
        return payload


def should_write_shared_status(
    previous: Optional[CollectorStatus],
    current: CollectorStatus,
    *,
    min_interval_seconds: int = DEFAULT_SHARED_STATUS_INTERVAL_SECONDS,
) -> bool:
    """Coarse-throttle predicate for iCloud and shared-folder status files."""
    if previous is None:
        return True
    if current.status != previous.status:
        return True
    if current.error_code != previous.error_code:
        return True
    if current.events_appended > 0:
        return True
    prev_dt = parse_utc_timestamp(previous.updated_at)
    curr_dt = parse_utc_timestamp(current.updated_at)
    elapsed = (curr_dt - prev_dt).total_seconds()
    return elapsed >= float(min_interval_seconds)


def resolve_status_target(delivery: DeliveryConfig, collector_name: str) -> Tuple[str, Path]:
    """Resolves `(scope, path)` per Invariant #4 (Git never writes into ledger branches)."""
    safe_name = validate_collector_name(collector_name)
    if delivery.mode == "git":
        base = Path(delivery.status_dir).expanduser() if delivery.status_dir else default_local_status_dir()
        return "local_git", base / f"{safe_name}.json"
    if delivery.mode == "icloud":
        events_dir = Path(delivery.events_dir).expanduser()
        return "icloud", events_dir / "_status" / f"{safe_name}.json"
    if delivery.mode == "folder":
        events_dir = Path(delivery.events_dir).expanduser()
        return "folder", events_dir / "_status" / f"{safe_name}.json"
    raise ValueError(f"Unsupported delivery mode: {delivery.mode!r}")


def _is_dataless_stat(st: os.stat_result) -> bool:
    flags = getattr(st, "st_flags", 0)
    return isinstance(flags, int) and bool(flags & UF_DATALESS)


def _has_form_a_placeholder(normalized_path: str) -> bool:
    parent = posixpath.dirname(normalized_path)
    basename = posixpath.basename(normalized_path)
    expected = f".{basename}.icloud"
    placeholder = posixpath.join(parent, expected)
    try:
        st_ph = os.lstat(placeholder)
        if stat.S_ISREG(st_ph.st_mode):
            return True
    except OSError:
        pass
    if sys.platform == "darwin":
        expected_lower = expected.lower()
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if entry.name.lower() == expected_lower and entry.is_file(follow_symlinks=False):
                        return True
        except OSError:
            pass
    return False


def _inspect_status_for_non_materializing_read(target: Path, collector_name: str) -> Tuple[str, Optional[CollectorStatus]]:
    """Inspects a status file without following symlinks or materializing Form A/B iCloud files.

    Returns `("ok", record)`, `("not_downloaded", None)`, or `("missing_or_invalid", None)`.
    """
    normalized = _lexical_absolute_path(target)
    if _has_form_a_placeholder(normalized):
        return "not_downloaded", None

    try:
        exists = _inspect_local_path(normalized)
    except AppenderError:
        return "missing_or_invalid", None
    if not exists:
        return "missing_or_invalid", None

    try:
        st = os.lstat(normalized)
    except OSError:
        return "missing_or_invalid", None
    if _is_dataless_stat(st):
        return "not_downloaded", None

    try:
        raw_bytes = _read_regular_nofollow(normalized)
        parsed = CollectorStatus.from_dict(json.loads(raw_bytes.decode("utf-8")))
        if parsed.collector == collector_name:
            return "ok", parsed
        return "missing_or_invalid", None
    except (AppenderError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return "missing_or_invalid", None


def _max_ts(lhs: Optional[str], rhs: Optional[str]) -> Optional[str]:
    if lhs and rhs:
        return lhs if lhs >= rhs else rhs
    return lhs or rhs


def _write_status_via_swift_coordinator(
    target: Path,
    record: CollectorStatus,
    *,
    timeout_seconds: float,
    appender_binary: Optional[Path],
    min_interval_seconds: Optional[int] = None,
) -> StatusRecordResult:
    if sys.platform != "darwin":
        raise AppenderError(
            "icloud_unsupported_platform",
            "iCloud Drive coordinated status writes require macOS with kinako-event-append.",
        )
    binary = find_swift_appender(explicit_binary=appender_binary, build_if_missing=False)
    if binary is None:
        raise AppenderError(
            "missing_swift_appender",
            "kinako-event-append binary not found; refusing raw status write to iCloud Drive.",
        )

    cmd = [str(binary), "--write-status", "--target", str(target), "--timeout", str(timeout_seconds)]
    if min_interval_seconds is not None:
        cmd.extend(["--min-interval", str(int(min_interval_seconds))])

    proc = subprocess.run(
        cmd,
        input=record.encode(),
        capture_output=True,
        check=False,
        timeout=max(timeout_seconds + 15.0, 20.0),
    )
    if proc.returncode != 0:
        err_text = proc.stderr.decode("utf-8", errors="replace").strip()
        try:
            err_obj = json.loads(err_text)
            if isinstance(err_obj, dict) and "error" in err_obj:
                raise AppenderError(str(err_obj["error"]), str(err_obj.get("message", err_text)))
        except json.JSONDecodeError:
            pass
        raise AppenderError("status_write_failed", err_text or f"exit {proc.returncode}")

    try:
        summary = json.loads(proc.stdout.decode("utf-8", errors="replace").strip())
    except json.JSONDecodeError as exc:
        raise AppenderError("invalid_appender_output", f"Invalid status writer JSON: {exc}") from exc
    if not isinstance(summary, dict):
        raise AppenderError("invalid_appender_output", "Status writer JSON must be an object.")
    for required_key in ("collector", "target", "did_write", "status", "updated_at"):
        if required_key not in summary:
            raise AppenderError(
                "invalid_appender_output",
                f"Status writer JSON missing required field {required_key!r}.",
            )
    resolved_raw = summary.get("resolved_conflicts", 0)
    if type(resolved_raw) is not int or resolved_raw < 0:
        raise AppenderError("invalid_appender_output", "Status writer resolved_conflicts must be an integer.")
    return StatusRecordResult(
        collector=str(summary["collector"]),
        scope="icloud",
        target=str(summary["target"]),
        did_write=bool(summary["did_write"]),
        skipped_reason=summary.get("skipped_reason"),
        status=str(summary["status"]),
        updated_at=str(summary["updated_at"]),
        resolved_conflicts=resolved_raw,
    )


def _write_status_local_atomic(
    target: Path,
    record: CollectorStatus,
    *,
    scope: str,
    min_interval_seconds: Optional[int] = None,
    allow_icloud: bool = False,
) -> StatusRecordResult:
    if not allow_icloud and is_icloud_path(target):
        raise AppenderError(
            "icloud_requires_coordinator",
            "Refusing raw local status write inside iCloud Drive.",
        )

    normalized = _lexical_absolute_path(target)
    _inspect_local_path(normalized)
    _ensure_local_parents_safe(normalized)

    parent_dir = posixpath.dirname(normalized)
    basename = posixpath.basename(normalized)
    lock_path = posixpath.join(parent_dir, f".kinako-status-{basename}.lock")
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        lock_fd = os.open(lock_path, lock_flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AppenderError("symlink_not_allowed", f"Status lockfile is a symlink: {lock_path}") from exc
        raise AppenderError("io_error", f"Failed to open status lockfile {lock_path}: {exc}") from exc

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        exists = _inspect_local_path(normalized)
        existing_record: Optional[CollectorStatus] = None
        existing_bytes: Optional[bytes] = None
        if exists:
            existing_bytes = _read_regular_nofollow(normalized)
            try:
                existing_record = CollectorStatus.from_dict(json.loads(existing_bytes.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                raise AppenderError("corrupt_existing_file", f"Invalid existing status file: {exc}") from exc
            if existing_record.collector != record.collector:
                raise AppenderError(
                    "corrupt_existing_file",
                    f"Existing status collector {existing_record.collector!r} != {record.collector!r}",
                )

        merged_record = CollectorStatus(
            collector=record.collector,
            status=record.status,
            updated_at=record.updated_at,
            events_appended=record.events_appended,
            last_success_at=_max_ts(record.last_success_at, existing_record.last_success_at if existing_record else None),
            last_event_at=_max_ts(record.last_event_at, existing_record.last_event_at if existing_record else None),
            error_code=record.error_code,
            message=record.message,
        )

        # Enforce coarse throttle inside the flock critical section (prevents concurrent bypass).
        if min_interval_seconds is not None and existing_record is not None:
            if not should_write_shared_status(
                existing_record,
                merged_record,
                min_interval_seconds=min_interval_seconds,
            ):
                return StatusRecordResult(
                    collector=existing_record.collector,
                    scope=scope,
                    target=normalized,
                    did_write=False,
                    skipped_reason="throttled_6h",
                    status=existing_record.status,
                    updated_at=existing_record.updated_at,
                )

        winner = merged_record
        lww_kept_existing = False
        if existing_record is not None and existing_record.updated_at > merged_record.updated_at:
            winner = existing_record
            lww_kept_existing = True

        output_bytes = winner.encode()
        if existing_bytes == output_bytes:
            return StatusRecordResult(
                collector=winner.collector,
                scope=scope,
                target=normalized,
                did_write=False,
                skipped_reason="lww_kept_existing" if lww_kept_existing else "unchanged",
                status=winner.status,
                updated_at=winner.updated_at,
            )

        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=parent_dir,
                prefix=f".{basename}.tmp.",
                delete=False,
            ) as handle:
                tmp_path = handle.name
                handle.write(output_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, normalized)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        return StatusRecordResult(
            collector=winner.collector,
            scope=scope,
            target=normalized,
            did_write=True,
            skipped_reason=None,
            status=winner.status,
            updated_at=winner.updated_at,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def record_collector_status(
    delivery: DeliveryConfig,
    *,
    collector_name: str,
    status: str,
    events_appended: int = 0,
    error_code: Optional[str] = None,
    message: Optional[str] = None,
    now: Optional[datetime] = None,
    min_shared_interval_seconds: int = DEFAULT_SHARED_STATUS_INTERVAL_SECONDS,
) -> StatusRecordResult:
    """Persists collector health status according to the delivery transport contract."""
    safe_name = validate_collector_name(collector_name)
    scope, target = resolve_status_target(delivery, safe_name)
    now_iso = format_utc_timestamp(now)
    appended = max(0, int(events_appended))
    clean_message = sanitize_status_message(message) if message else None

    record = CollectorStatus(
        collector=safe_name,
        status=status,
        updated_at=now_iso,
        events_appended=appended,
        last_success_at=now_iso if status == "ok" else None,
        last_event_at=now_iso if appended > 0 else None,
        error_code=error_code.strip() if error_code else None,
        message=clean_message or None,
    )

    if scope == "local_git":
        return _write_status_local_atomic(target, record, scope="local_git")

    if scope == "icloud":
        # Non-materializing fast-path throttle check; Swift coordinator re-checks authoritatively inside lock.
        read_state, previous = _inspect_status_for_non_materializing_read(target, safe_name)
        if read_state == "ok" and previous is not None:
            if not should_write_shared_status(
                previous,
                record,
                min_interval_seconds=min_shared_interval_seconds,
            ):
                return StatusRecordResult(
                    collector=safe_name,
                    scope="icloud",
                    target=_lexical_absolute_path(target),
                    did_write=False,
                    skipped_reason="throttled_6h",
                    status=previous.status,
                    updated_at=previous.updated_at,
                )
        explicit_bin = Path(delivery.appender_binary).expanduser() if delivery.appender_binary else None
        return _write_status_via_swift_coordinator(
            target,
            record,
            timeout_seconds=delivery.timeout_seconds,
            appender_binary=explicit_bin,
            min_interval_seconds=min_shared_interval_seconds,
        )

    return _write_status_local_atomic(
        target,
        record,
        scope="folder",
        min_interval_seconds=min_shared_interval_seconds,
    )


def read_collector_statuses(
    delivery: DeliveryConfig,
    collector_names: Sequence[str],
) -> List[Dict[str, Any]]:
    """Lazy-reads status snapshots without materializing Form A/B iCloud placeholders."""
    results: List[Dict[str, Any]] = []
    for name in collector_names:
        scope, target = resolve_status_target(delivery, name)
        read_state, record = _inspect_status_for_non_materializing_read(target, name)
        if read_state == "not_downloaded":
            results.append(
                {
                    "collector": name,
                    "scope": scope,
                    "status": "not_downloaded",
                    "target": _lexical_absolute_path(target),
                }
            )
        elif record is None:
            results.append(
                {
                    "collector": name,
                    "scope": scope,
                    "status": "unknown",
                    "target": _lexical_absolute_path(target),
                }
            )
        else:
            item = record.to_dict()
            item["scope"] = scope
            item["target"] = _lexical_absolute_path(target)
            results.append(item)
    return results


def notify_macos_blocked(
    collector_name: str,
    code: str,
    message: str,
    *,
    runner: Optional[NotificationRunner] = None,
    platform_name: Optional[str] = None,
) -> bool:
    """Sends a best-effort macOS notification via argv-only osascript (zero shell/AppleScript injection)."""
    active_platform = platform_name if platform_name is not None else sys.platform
    if active_platform != "darwin":
        return False

    title = "Kinako Collector Needs Attention"
    subtitle = sanitize_status_message(f"{collector_name} ({code})", max_length=120)
    body = sanitize_status_message(message, max_length=240) or code

    cmd = [
        "osascript",
        "-e",
        "on run argv",
        "-e",
        "display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv)",
        "-e",
        "end run",
        "--",
        body,
        title,
        subtitle,
    ]
    exec_fn = runner or (lambda args: subprocess.run(args, capture_output=True, timeout=5, check=False))
    try:
        proc = exec_fn(cmd)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
