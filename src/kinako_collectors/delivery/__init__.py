"""Delivery adapters for iCloud Drive, local folders, and Git single-file plumbing."""

from __future__ import annotations

from .appender import (
    AppenderError,
    AppendSummary,
    append_events,
    find_swift_appender,
    is_icloud_path,
)
from .git_pusher import GitPushError, GitPushResult, push_collector_events

__all__ = [
    "AppenderError",
    "AppendSummary",
    "GitPushError",
    "GitPushResult",
    "append_events",
    "find_swift_appender",
    "is_icloud_path",
    "push_collector_events",
]
