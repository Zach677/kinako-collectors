"""Optional Bark push notifications and unified collector alert dispatch (stdlib only)."""

from __future__ import annotations

import json
import os
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from kinako_collectors.config import NotificationsConfig
from kinako_collectors.delivery.status import (
    NotificationRunner,
    notify_macos_blocked,
    sanitize_status_message,
)

BARK_URL_ENV = "KINAKO_BARK_URL"
ICTRL_START_URL = "ictrl://start"
MAX_BARK_FILE_BYTES = 4096


def validate_bark_url(raw: str) -> Optional[str]:
    """Validates an HTTP(S) Bark push endpoint URL; returns stripped URL or None."""
    cleaned = (raw or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    if parts.scheme not in ("https", "http"):
        return None
    if not parts.hostname:
        return None
    try:
        _ = parts.port
    except ValueError:
        return None
    return cleaned


def _read_regular_text_nofollow(path: Path) -> Optional[str]:
    """Reads a small UTF-8 secret file without following symlinks on the final component."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BARK_FILE_BYTES:
            return None
        chunks = []
        remaining = MAX_BARK_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(4096, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > MAX_BARK_FILE_BYTES:
            return None
        return data.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(fd)


def resolve_bark_url(
    notifications: NotificationsConfig,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Resolves the configured Bark URL (`bark_url` > `bark_url_file` > `KINAKO_BARK_URL`)."""
    if notifications.bark_url:
        return validate_bark_url(notifications.bark_url)
    if notifications.bark_url_file:
        text = _read_regular_text_nofollow(Path(notifications.bark_url_file).expanduser())
        if text is None:
            return None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                return validate_bark_url(stripped)
        return None
    source_env = env if env is not None else os.environ
    env_url = source_env.get(BARK_URL_ENV, "")
    if env_url:
        return validate_bark_url(env_url)
    return None


def send_bark_notification(
    notifications: NotificationsConfig,
    *,
    title: str,
    body: str,
    level: Optional[str] = None,
    url: Optional[str] = None,
    group: Optional[str] = None,
    opener: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: float = 10.0,
) -> bool:
    """Sends a best-effort sanitized JSON push to Bark; never raises or leaks endpoint keys."""
    endpoint = resolve_bark_url(notifications, env=env)
    if not endpoint:
        return False

    safe_title = sanitize_status_message(title, max_length=120) or "Kinako Collector"
    safe_body = sanitize_status_message(body, max_length=320) or safe_title
    payload_dict = {
        "title": safe_title,
        "body": safe_body,
        "group": (group if group is not None else notifications.bark_group) or "Kinako",
    }
    if level:
        payload_dict["level"] = level
    if url:
        payload_dict["url"] = url

    payload = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "kinako-collectors",
        },
        method="POST",
    )
    active_opener = opener if opener is not None else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with active_opener.open(request, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None and hasattr(resp, "getcode"):
                status = resp.getcode()
            return status is None or 200 <= int(status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def notify_collector_starting(
    notifications: NotificationsConfig,
    *,
    collector_name: str,
    collector_type: str,
    unlock_wait_seconds: float = 0.0,
    opener: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Sends an optional Bark start/unlock prompt for interactive collectors such as `ictrl_phone`."""
    if collector_type not in notifications.bark_on_start_types:
        return False
    if collector_type == "ictrl_phone":
        if unlock_wait_seconds > 0:
            wait_sec = int(round(unlock_wait_seconds))
            body = (
                f"{collector_name}: unlock iPhone within {wait_sec}s to read bills "
                "(Face ID may be needed for WeChat). Tap this alert if iCTRL does not start."
            )
        else:
            body = (
                f"{collector_name}: starting phone bill capture "
                "(unlock iPhone and watch for WeChat Face ID). Tap if iCTRL needs a kickstart."
            )
        return send_bark_notification(
            notifications,
            title="Kinako Bill Capture",
            body=body,
            level="timeSensitive",
            url=ICTRL_START_URL,
            opener=opener,
            env=env,
        )
    return send_bark_notification(
        notifications,
        title="Kinako Collector Starting",
        body=f"{collector_name} ({collector_type}) is starting.",
        opener=opener,
        env=env,
    )


def notify_collector_succeeded(
    notifications: NotificationsConfig,
    *,
    collector_name: str,
    collector_type: str,
    collected: int,
    appended: int,
    skipped: int,
    opener: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Sends an optional Bark completion summary for opted-in collector types."""
    if collector_type not in notifications.bark_on_success_types:
        return False
    body = f"{collector_name}: collected {collected}, appended {appended}, skipped {skipped}."
    return send_bark_notification(
        notifications,
        title="Kinako Capture Complete",
        body=body,
        opener=opener,
        env=env,
    )


def notify_bark_failed(
    notifications: NotificationsConfig,
    *,
    collector_name: str,
    collector_type: str,
    code: str,
    message: str,
    opener: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Sends an optional Bark `timeSensitive` failure/blocked alert; never raises."""
    if not notifications.bark_on_failure:
        return False
    action_url = (
        ICTRL_START_URL
        if collector_type == "ictrl_phone" and code in ("device_locked", "ICtrlTransportError")
        else None
    )
    return send_bark_notification(
        notifications,
        title="Kinako Collector Needs Attention",
        body=f"{collector_name} ({code}): {message}",
        level="timeSensitive",
        url=action_url,
        opener=opener,
        env=env,
    )


def notify_collector_failed(
    notifications: NotificationsConfig,
    *,
    collector_name: str,
    collector_type: str,
    code: str,
    message: str,
    runner: Optional[NotificationRunner] = None,
    platform_name: Optional[str] = None,
    opener: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[bool, bool]:
    """Dispatches macOS notification + optional Bark failure alert; returns `(macos_ok, bark_ok)`."""
    macos_ok = notify_macos_blocked(
        collector_name,
        code,
        message,
        runner=runner,
        platform_name=platform_name if platform_name is not None else sys.platform,
    )
    bark_ok = notify_bark_failed(
        notifications,
        collector_name=collector_name,
        collector_type=collector_type,
        code=code,
        message=message,
        opener=opener,
        env=env,
    )
    return macos_ok, bark_ok
