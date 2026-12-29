"""Tests for `kinako-collect watch` foreground scheduling loop (Rex/tmux hosting)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from kinako_collectors.cli import main
from kinako_collectors.config import ConfigError
from kinako_collectors.watch import (
    next_daily_run,
    parse_daily_slots,
    run_watch_loop,
    wait_until,
)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class WatchSchedulingTests(unittest.TestCase):
    def test_parse_daily_slots_sorts_deduplicates_and_validates(self) -> None:
        self.assertEqual(parse_daily_slots("21:30"), ((21, 30),))
        self.assertEqual(parse_daily_slots("21:30, 9:05, 21:30"), ((9, 5), (21, 30)))

        for bad in ("", "  ", "24:00", "12:60", "21:5", "noon", "99:99"):
            with self.assertRaises(ConfigError, msg=f"expected error for {bad!r}"):
                parse_daily_slots(bad)

    def test_next_daily_run_same_day_next_day_and_exact_boundary(self) -> None:
        slots = ((9, 0), (21, 30))
        self.assertEqual(
            next_daily_run(datetime(2026, 12, 29, 8, 59, 59), slots),
            datetime(2026, 12, 29, 9, 0, 0),
        )
        # Exact slot timestamp must advance to the strictly next slot to avoid double-firing.
        self.assertEqual(
            next_daily_run(datetime(2026, 12, 29, 9, 0, 0), slots),
            datetime(2026, 12, 29, 21, 30, 0),
        )
        self.assertEqual(
            next_daily_run(datetime(2026, 12, 29, 21, 30, 0), slots),
            datetime(2026, 12, 30, 9, 0, 0),
        )

    def test_wait_until_handles_sleep_wake_jump_and_stop_event(self) -> None:
        clock = FakeClock(datetime(2026, 12, 29, 21, 0, 0))
        target = datetime(2026, 12, 29, 21, 30, 0)
        stop = threading.Event()
        wait_timeouts = []

        orig_wait = stop.wait

        def fake_wait(timeout=None):
            wait_timeouts.append(timeout)
            # Simulate laptop waking up past 21:30 on the second poll chunk.
            if len(wait_timeouts) == 1:
                clock.advance(30)
            else:
                clock.current = datetime(2026, 12, 29, 22, 5, 0)
            return orig_wait(0)

        stop.wait = fake_wait  # type: ignore[method-assign]
        reached = wait_until(target, stop_event=stop, now_fn=clock.now, poll_cap_seconds=30.0)
        self.assertTrue(reached)
        self.assertEqual(wait_timeouts, [30.0, 30.0])

        # Stop event aborts wait immediately with False.
        stop2 = threading.Event()
        stop2.set()
        self.assertFalse(
            wait_until(
                datetime(2026, 12, 30, 21, 30, 0),
                stop_event=stop2,
                now_fn=lambda: datetime(2026, 12, 29, 21, 0, 0),
            )
        )

    def test_run_watch_loop_interval_resilience_and_max_cycles(self) -> None:
        clock = FakeClock(datetime(2026, 12, 29, 12, 0, 0))
        stop = threading.Event()
        lines = []
        calls = []

        def fake_wait(timeout=None):
            clock.advance(timeout or 0)
            return False

        stop.wait = fake_wait  # type: ignore[method-assign]

        def run_once():
            calls.append(clock.now())
            if len(calls) == 1:
                return 1, ["error (mac-ictrl): device_locked", "[FAILED] mac-ictrl: device_locked"]
            return 0, ["mac-ictrl: collected=2 appended=2 skipped=0"]

        code = run_watch_loop(
            run_once=run_once,
            collector_label="mac-ictrl",
            interval_seconds=60.0,
            run_immediately=True,
            max_cycles=2,
            stop_event=stop,
            now_fn=clock.now,
            poll_cap_seconds=60.0,
            output_fn=lines.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], datetime(2026, 12, 29, 12, 0, 0))
        self.assertEqual(calls[1], datetime(2026, 12, 29, 12, 1, 0))
        self.assertTrue(any("warn | error (mac-ictrl): device_locked" in line for line in lines))
        self.assertTrue(any("ok | mac-ictrl: collected=2 appended=2 skipped=0 | done (2/2)" in line for line in lines))

    def test_run_watch_loop_daily_waits_for_slot_unless_run_now(self) -> None:
        clock = FakeClock(datetime(2026, 12, 29, 21, 29, 0))
        stop = threading.Event()
        lines = []
        calls = []

        def fake_wait(timeout=None):
            clock.advance(timeout or 0)
            return False

        stop.wait = fake_wait  # type: ignore[method-assign]

        code = run_watch_loop(
            run_once=lambda: (calls.append(clock.now()) or 0, ["mac-ictrl: collected=0 appended=0 skipped=0"]),
            collector_label="mac-ictrl",
            daily_slots=((21, 30),),
            run_immediately=False,
            max_cycles=1,
            stop_event=stop,
            now_fn=clock.now,
            poll_cap_seconds=30.0,
            output_fn=lines.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, [datetime(2026, 12, 29, 21, 30, 0)])
        self.assertTrue(any("waiting for first run | next=2026-12-29 21:30:00" in line for line in lines))

    def test_cli_watch_rejects_conflicting_flags_and_missing_collector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = tmp_dir / "config.json"
            csv_file = tmp_dir / "sample.csv"
            csv_file.write_text("time,amount,merchant\n2026-12-29T10:00:00,12.50,Tea\n", encoding="utf-8")
            cfg.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "delivery": {"mode": "folder", "events_dir": str(tmp_dir / "events")},
                        "collectors": [
                            {
                                "name": "csv-demo",
                                "type": "csv_bridge",
                                "enabled": True,
                                "options": {
                                    "csv_path": str(csv_file),
                                    "mapping": {
                                        "channel": "demo",
                                        "time_column": "time",
                                        "amount_column": "amount",
                                        "merchant_column": "merchant",
                                    },
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            err_lines = []
            code_both = main(
                ["watch", "--config", str(cfg), "--interval", "120", "--daily-at", "21:30"],
                output_fn=lambda _: None,
                error_fn=err_lines.append,
            )
            self.assertEqual(code_both, 1)
            self.assertTrue(any("either --interval or --daily-at" in e for e in err_lines))

            err_small = []
            code_small = main(
                ["watch", "--config", str(cfg), "--interval", "10"],
                output_fn=lambda _: None,
                error_fn=err_small.append,
            )
            self.assertEqual(code_small, 1)
            self.assertTrue(any("at least 60" in e for e in err_small))

            err_missing = []
            code_missing = main(
                ["watch", "does-not-exist", "--config", str(cfg)],
                output_fn=lambda _: None,
                error_fn=err_missing.append,
            )
            self.assertEqual(code_missing, 1)
            self.assertTrue(any("does-not-exist" in e for e in err_missing))

            out_lines = []
            err_ok = []
            code_ok = main(
                ["watch", "csv-demo", "--config", str(cfg), "--dry-run", "--max-cycles", "1"],
                output_fn=out_lines.append,
                error_fn=err_ok.append,
            )
            self.assertEqual(code_ok, 0)
            self.assertEqual(err_ok, [])
            self.assertTrue(any("[dry-run] csv-demo: 1 event(s) ready" in line for line in out_lines))

            # Verify --daily-at with --run-now executes immediately for 1 cycle without waiting.
            out_daily = []
            with mock.patch("kinako_collectors.watch.wait_until", side_effect=AssertionError("should not wait")):
                code_daily = main(
                    ["watch", "csv-demo", "--config", str(cfg), "--daily-at", "21:30", "--run-now", "--dry-run", "--max-cycles", "1"],
                    output_fn=out_daily.append,
                    error_fn=err_ok.append,
                )
            self.assertEqual(code_daily, 0)
            self.assertTrue(any("daily@21:30" in line for line in out_daily))


if __name__ == "__main__":
    unittest.main()
