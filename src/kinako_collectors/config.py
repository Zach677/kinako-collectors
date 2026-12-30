"""Configuration schema, validation, and 0600 atomic persistence for kinako-collectors."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from kinako_collectors.protocol import EventProtocolError, validate_collector_name

CONFIG_VERSION = 1
VALID_DELIVERY_MODES = ("icloud", "folder", "git")
VALID_COLLECTOR_TYPES = (
    "bank_sms",
    "ictrl_phone",
    "simplefin",
    "enable_banking",
    "csv_bridge",
)
DEFAULT_BARK_GROUP = "Kinako"
DEFAULT_BARK_START_TYPES = ("ictrl_phone",)
DEFAULT_BARK_SUCCESS_TYPES = ("ictrl_phone",)


class ConfigError(ValueError):
    """Error raised when collector configuration is missing or invalid."""


@dataclass(frozen=True)
class DeliveryConfig:
    """Delivery target settings."""

    mode: str
    events_dir: str = ""
    timeout_seconds: float = 10.0
    appender_binary: str = ""
    remote_url: str = ""
    branch: str = "main"
    cache_dir: str = ""
    status_dir: str = ""

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"mode": self.mode}
        if self.mode in ("icloud", "folder"):
            payload["events_dir"] = self.events_dir
            payload["timeout_seconds"] = self.timeout_seconds
            if self.appender_binary:
                payload["appender_binary"] = self.appender_binary
        elif self.mode == "git":
            payload["remote_url"] = self.remote_url
            payload["branch"] = self.branch
            if self.cache_dir:
                payload["cache_dir"] = self.cache_dir
        if self.status_dir:
            payload["status_dir"] = self.status_dir
        return payload


@dataclass(frozen=True)
class CollectorEntry:
    """Single configured collector instance."""

    name: str
    type: str
    enabled: bool = True
    options: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "enabled": self.enabled,
            "options": self.options,
        }


@dataclass(frozen=True)
class NotificationsConfig:
    """Optional notification settings (macOS local alerts stay enabled; Bark is opt-in)."""

    bark_url: str = ""
    bark_url_file: str = ""
    bark_group: str = DEFAULT_BARK_GROUP
    bark_on_start_types: Tuple[str, ...] = DEFAULT_BARK_START_TYPES
    bark_on_success_types: Tuple[str, ...] = DEFAULT_BARK_SUCCESS_TYPES
    bark_on_failure: bool = True

    def is_default(self) -> bool:
        return (
            not self.bark_url
            and not self.bark_url_file
            and self.bark_group == DEFAULT_BARK_GROUP
            and self.bark_on_start_types == DEFAULT_BARK_START_TYPES
            and self.bark_on_success_types == DEFAULT_BARK_SUCCESS_TYPES
            and self.bark_on_failure is True
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "bark_group": self.bark_group,
            "bark_on_failure": self.bark_on_failure,
            "bark_on_start_types": list(self.bark_on_start_types),
            "bark_on_success_types": list(self.bark_on_success_types),
        }
        if self.bark_url:
            payload["bark_url"] = self.bark_url
        if self.bark_url_file:
            payload["bark_url_file"] = self.bark_url_file
        return payload


@dataclass(frozen=True)
class CollectorConfig:
    """Top-level configuration file (`version: 1`)."""

    version: int
    delivery: DeliveryConfig
    collectors: Tuple[CollectorEntry, ...] = field(default_factory=tuple)
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "version": self.version,
            "delivery": self.delivery.to_dict(),
            "collectors": [entry.to_dict() for entry in self.collectors],
        }
        if not self.notifications.is_default():
            payload["notifications"] = self.notifications.to_dict()
        return payload


def default_config_path() -> Path:
    return Path.home() / ".config" / "kinako-collectors" / "config.json"


def default_icloud_documents_dir() -> Path:
    return (
        Path.home()
        / "Library"
        / "Mobile Documents"
        / "iCloud~org~zaxh~kinako"
        / "Documents"
    )


def validate_config_dict(raw: Any) -> CollectorConfig:
    """Validates a raw JSON config object into a typed CollectorConfig."""
    if not isinstance(raw, dict):
        raise ConfigError("Config root must be a JSON object.")

    version = raw.get("version")
    if isinstance(version, bool) or version != CONFIG_VERSION:
        raise ConfigError(f"Unsupported config version: {version!r} (expected {CONFIG_VERSION}).")

    raw_delivery = raw.get("delivery")
    if not isinstance(raw_delivery, dict):
        raise ConfigError("Missing required 'delivery' object.")

    mode = str(raw_delivery.get("mode") or "").strip().lower()
    if mode not in VALID_DELIVERY_MODES:
        raise ConfigError(f"Invalid delivery.mode {mode!r}; expected one of {VALID_DELIVERY_MODES}.")

    events_dir = str(raw_delivery.get("events_dir") or "").strip()
    remote_url = str(raw_delivery.get("remote_url") or "").strip()
    branch = str(raw_delivery.get("branch") or "main").strip()
    cache_dir = str(raw_delivery.get("cache_dir") or "").strip()
    appender_binary = str(raw_delivery.get("appender_binary") or "").strip()
    status_dir = str(raw_delivery.get("status_dir") or "").strip()

    raw_timeout = raw_delivery.get("timeout_seconds", 10.0)
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or raw_timeout <= 0:
        raise ConfigError("delivery.timeout_seconds must be a positive number.")

    if mode in ("icloud", "folder") and not events_dir:
        raise ConfigError(f"delivery.events_dir is required for mode '{mode}'.")
    if mode == "git":
        if not remote_url:
            raise ConfigError("delivery.remote_url is required for mode 'git'.")
        if not branch:
            raise ConfigError("delivery.branch is required for mode 'git'.")

    delivery = DeliveryConfig(
        mode=mode,
        events_dir=events_dir,
        timeout_seconds=float(raw_timeout),
        appender_binary=appender_binary,
        remote_url=remote_url,
        branch=branch,
        cache_dir=cache_dir,
        status_dir=status_dir,
    )

    raw_collectors = raw.get("collectors")
    if raw_collectors is None:
        raw_collectors = []
    if not isinstance(raw_collectors, list):
        raise ConfigError("'collectors' must be a JSON array.")

    seen_names = set()
    entries: List[CollectorEntry] = []
    for index, item in enumerate(raw_collectors):
        if not isinstance(item, dict):
            raise ConfigError(f"collectors[{index}] must be a JSON object.")
        raw_name = str(item.get("name") or "")
        try:
            name = validate_collector_name(raw_name)
        except EventProtocolError as exc:
            raise ConfigError(f"collectors[{index}].name invalid: {exc}") from exc
        if name in seen_names:
            raise ConfigError(f"Duplicate collector name: {name!r}")
        seen_names.add(name)

        ctype = str(item.get("type") or "").strip()
        if ctype not in VALID_COLLECTOR_TYPES:
            raise ConfigError(
                f"collectors[{index}].type invalid {ctype!r}; expected one of {VALID_COLLECTOR_TYPES}."
            )

        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"collectors[{index}].enabled must be a boolean.")

        options = item.get("options", {})
        if not isinstance(options, dict):
            raise ConfigError(f"collectors[{index}].options must be a JSON object.")

        entries.append(CollectorEntry(name=name, type=ctype, enabled=enabled, options=dict(options)))

    notifications = _validate_notifications_dict(raw.get("notifications"))
    return CollectorConfig(
        version=CONFIG_VERSION,
        delivery=delivery,
        collectors=tuple(entries),
        notifications=notifications,
    )


def _validate_collector_type_list(raw_list: Any, field_name: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
    if raw_list is None:
        return default
    if not isinstance(raw_list, list):
        raise ConfigError(f"{field_name} must be a JSON array.")
    cleaned: List[str] = []
    for item in raw_list:
        val = str(item or "").strip()
        if val not in VALID_COLLECTOR_TYPES:
            raise ConfigError(f"{field_name} contains invalid collector type {val!r}.")
        if val not in cleaned:
            cleaned.append(val)
    return tuple(cleaned)


def _validate_notifications_dict(raw_notif: Any) -> NotificationsConfig:
    if raw_notif is None:
        return NotificationsConfig()
    if not isinstance(raw_notif, dict):
        raise ConfigError("'notifications' must be a JSON object.")

    bark_url = str(raw_notif.get("bark_url") or "").strip()
    if bark_url:
        try:
            parts = urlsplit(bark_url)
            _ = parts.port
        except ValueError as exc:
            raise ConfigError(f"notifications.bark_url is malformed: {exc}") from exc
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ConfigError("notifications.bark_url must be an http(s) URL with a valid hostname.")

    bark_url_file = str(raw_notif.get("bark_url_file") or "").strip()
    bark_group = str(raw_notif.get("bark_group") or DEFAULT_BARK_GROUP).strip() or DEFAULT_BARK_GROUP

    bark_on_failure = raw_notif.get("bark_on_failure", True)
    if not isinstance(bark_on_failure, bool):
        raise ConfigError("notifications.bark_on_failure must be a boolean.")

    start_types = _validate_collector_type_list(
        raw_notif.get("bark_on_start_types"),
        "notifications.bark_on_start_types",
        DEFAULT_BARK_START_TYPES,
    )
    success_types = _validate_collector_type_list(
        raw_notif.get("bark_on_success_types"),
        "notifications.bark_on_success_types",
        DEFAULT_BARK_SUCCESS_TYPES,
    )
    return NotificationsConfig(
        bark_url=bark_url,
        bark_url_file=bark_url_file,
        bark_group=bark_group,
        bark_on_start_types=start_types,
        bark_on_success_types=success_types,
        bark_on_failure=bark_on_failure,
    )


def load_config(path: Path) -> CollectorConfig:
    """Loads and validates a JSON configuration file."""
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in config file {path}: {exc}") from exc
    return validate_config_dict(raw)


def save_config(path: Path, config: CollectorConfig) -> None:
    """Validates and writes a configuration file atomically with `0600` permissions."""
    validated = validate_config_dict(config.to_dict())
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(validated.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.tmp.",
        )
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
