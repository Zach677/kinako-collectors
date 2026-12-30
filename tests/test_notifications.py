"""Tests for optional Bark push notifications and iCTRL unlock-wait polling."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional

from kinako_collectors.collectors.ictrl_client import (
    DeviceLockedError,
    ICtrlTransportError,
    wait_for_unlocked_device,
)
from kinako_collectors.config import (
    CollectorConfig,
    ConfigError,
    DeliveryConfig,
    NotificationsConfig,
    load_config,
    save_config,
    validate_config_dict,
)
from kinako_collectors.notifications import (
    ICTRL_START_URL,
    notify_bark_failed,
    notify_collector_starting,
    notify_collector_succeeded,
    resolve_bark_url,
    send_bark_notification,
    validate_bark_url,
)


class _FakeHTTPResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class _RecordingOpener:
    def __init__(self, *, status: int = 200, error: Optional[Exception] = None) -> None:
        self.status = status
        self.error = error
        self.requests: List[Dict[str, Any]] = []

    def open(self, request: Any, timeout: float = 10.0) -> _FakeHTTPResponse:
        self.requests.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "timeout": timeout,
                "payload": json.loads(request.data.decode("utf-8")),
            }
        )
        if self.error is not None:
            raise self.error
        return _FakeHTTPResponse(status=self.status)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _SequenceICtrlClient:
    def __init__(self, responses: List[Any]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def device_info(self) -> Dict[str, Any]:
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        item = self._responses[idx]
        if isinstance(item, Exception):
            raise item
        return item


class NotificationsTests(unittest.TestCase):
    def test_notifications_config_validation_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = CollectorConfig(
                version=1,
                delivery=DeliveryConfig(mode="folder", events_dir=tmp),
                notifications=NotificationsConfig(
                    bark_url_file="~/.config/example/bark_url",
                    bark_group="KinakoTest",
                    bark_on_start_types=("ictrl_phone",),
                    bark_on_success_types=("ictrl_phone",),
                    bark_on_failure=True,
                ),
            )
            save_config(cfg_path, cfg)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.notifications.bark_url_file, "~/.config/example/bark_url")
            self.assertEqual(loaded.notifications.bark_group, "KinakoTest")
            self.assertEqual(loaded.notifications.bark_on_start_types, ("ictrl_phone",))
            self.assertTrue(loaded.notifications.bark_on_failure)

        # Default config omits optional `notifications` key cleanly.
        default_cfg = CollectorConfig(
            version=1,
            delivery=DeliveryConfig(mode="folder", events_dir="/tmp/events"),
        )
        self.assertNotIn("notifications", default_cfg.to_dict())

        # Invalid URL scheme and unknown collector types fail closed.
        with self.assertRaises(ConfigError):
            validate_config_dict(
                {
                    "version": 1,
                    "delivery": {"mode": "folder", "events_dir": "/tmp/events"},
                    "notifications": {"bark_url": "file:///etc/passwd"},
                }
            )
        with self.assertRaises(ConfigError):
            validate_config_dict(
                {
                    "version": 1,
                    "delivery": {"mode": "folder", "events_dir": "/tmp/events"},
                    "notifications": {"bark_on_start_types": ["unknown_type"]},
                }
            )

    def test_resolve_bark_url_priority_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_file = base / "bark_url"
            real_file.write_text("https://api.example.invalid/KEY_FROM_FILE\n", encoding="utf-8")
            sym_file = base / "bark_symlink"
            sym_file.symlink_to(real_file)

            # Inline bark_url wins over file and env.
            self.assertEqual(
                resolve_bark_url(
                    NotificationsConfig(
                        bark_url="https://api.example.invalid/KEY_INLINE",
                        bark_url_file=str(real_file),
                    ),
                    env={"KINAKO_BARK_URL": "https://api.example.invalid/KEY_ENV"},
                ),
                "https://api.example.invalid/KEY_INLINE",
            )
            # File wins over env when inline is empty.
            self.assertEqual(
                resolve_bark_url(
                    NotificationsConfig(bark_url_file=str(real_file)),
                    env={"KINAKO_BARK_URL": "https://api.example.invalid/KEY_ENV"},
                ),
                "https://api.example.invalid/KEY_FROM_FILE",
            )
            # Symlinked bark_url_file is rejected fail-closed.
            self.assertIsNone(resolve_bark_url(NotificationsConfig(bark_url_file=str(sym_file)), env={}))
            # Env fallback works when config is empty.
            self.assertEqual(
                resolve_bark_url(
                    NotificationsConfig(),
                    env={"KINAKO_BARK_URL": "https://api.example.invalid/KEY_ENV"},
                ),
                "https://api.example.invalid/KEY_ENV",
            )
            # Control chars and bad schemes rejected.
            self.assertIsNone(validate_bark_url("https://api.example.invalid/key\nnext"))
            self.assertIsNone(validate_bark_url("ftp://api.example.invalid/key"))

    def test_bark_dispatch_filtering_sanitization_and_best_effort_failure(self) -> None:
        notif = NotificationsConfig(bark_url="https://api.example.invalid/FAKE_DEVICE_KEY", bark_group="Kinako")
        opener = _RecordingOpener()

        # Start: ictrl_phone fires with ictrl://start + timeSensitive; bank_sms stays silent.
        self.assertTrue(
            notify_collector_starting(
                notif,
                collector_name="mac-ictrl",
                collector_type="ictrl_phone",
                unlock_wait_seconds=180,
                opener=opener,
            )
        )
        self.assertFalse(
            notify_collector_starting(
                notif,
                collector_name="mac-chatdb",
                collector_type="bank_sms",
                opener=opener,
            )
        )
        self.assertEqual(len(opener.requests), 1)
        start_payload = opener.requests[0]["payload"]
        self.assertEqual(start_payload["url"], ICTRL_START_URL)
        self.assertEqual(start_payload["level"], "timeSensitive")
        self.assertEqual(start_payload["group"], "Kinako")
        self.assertIn("180s", start_payload["body"])

        # Success: ictrl_phone sends summary; bank_sms stays silent.
        self.assertTrue(
            notify_collector_succeeded(
                notif,
                collector_name="mac-ictrl",
                collector_type="ictrl_phone",
                collected=5,
                appended=3,
                skipped=2,
                opener=opener,
            )
        )
        self.assertFalse(
            notify_collector_succeeded(
                notif,
                collector_name="mac-chatdb",
                collector_type="bank_sms",
                collected=1,
                appended=1,
                skipped=0,
                opener=opener,
            )
        )
        self.assertEqual(len(opener.requests), 2)
        self.assertIn("collected 5, appended 3, skipped 2", opener.requests[1]["payload"]["body"])

        # Failure: redacts embedded secrets and includes ictrl://start for device_locked.
        self.assertTrue(
            notify_bark_failed(
                notif,
                collector_name="mac-ictrl",
                collector_type="ictrl_phone",
                code="device_locked",
                message="failed https://u:SECRET_PASS@host.invalid/repo.git token=SECRET_TOK",
                opener=opener,
            )
        )
        fail_payload = opener.requests[2]["payload"]
        self.assertEqual(fail_payload["url"], ICTRL_START_URL)
        self.assertEqual(fail_payload["level"], "timeSensitive")
        self.assertNotIn("SECRET_PASS", fail_payload["body"])
        self.assertNotIn("SECRET_TOK", fail_payload["body"])

        # Network errors return False cleanly without raising.
        err_opener = _RecordingOpener(error=urllib.error.URLError("offline"))
        self.assertFalse(
            send_bark_notification(notif, title="Test", body="Offline", opener=err_opener)
        )

    def test_wait_for_unlocked_device_polls_until_unlocked_or_raises_on_timeout(self) -> None:
        clock = _FakeClock()
        client = _SequenceICtrlClient(
            [
                ICtrlTransportError("starting"),
                {"system": {"screen_locked": True}},
                {"system": {"screen_locked": False}},
            ]
        )
        info = wait_for_unlocked_device(
            client,  # type: ignore[arg-type]
            unlock_wait_seconds=10.0,
            poll_interval_seconds=2.0,
            sleep_fn=clock.sleep,
            monotonic_fn=clock.monotonic,
        )
        self.assertFalse(info["system"]["screen_locked"])
        self.assertEqual(client.calls, 3)
        self.assertEqual(clock.sleeps, [2.0, 2.0])

        # Timeout raises DeviceLockedError when device remains locked.
        locked_clock = _FakeClock()
        locked_client = _SequenceICtrlClient([{"system": {"screen_locked": True}}])
        with self.assertRaises(DeviceLockedError):
            wait_for_unlocked_device(
                locked_client,  # type: ignore[arg-type]
                unlock_wait_seconds=5.0,
                poll_interval_seconds=2.0,
                sleep_fn=locked_clock.sleep,
                monotonic_fn=locked_clock.monotonic,
            )
        self.assertEqual(locked_clock.now, 5.0)


if __name__ == "__main__":
    unittest.main()
