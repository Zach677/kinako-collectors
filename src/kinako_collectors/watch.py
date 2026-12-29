"""Foreground watch loop (`kinako-collect watch`) for Rex, tmux, and terminal supervisors."""

from __future__ import annotations

import re
import signal
import sys
import threading
from datetime import datetime, timedelta
from typing import Callable, List, Optional, Sequence, Tuple

from kinako_collectors.config import ConfigError

_DAILY_SLOT_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
DEFAULT_WATCH_INTERVAL_SECONDS = 900
MIN_CLI_WATCH_INTERVAL_SECONDS = 60

OutputFn = Callable[[str], None]
NowFn = Callable[[], datetime]
RunOnceFn = Callable[[], Tuple[int, List[str]]]


def parse_daily_slots(spec: str) -> Tuple[Tuple[int, int], ...]:
    """Parses comma-separated 24-hour local HH:MM schedule slots into a sorted deduplicated tuple."""
    raw_items = [part.strip() for part in (spec or "").split(",") if part.strip()]
    if not raw_items:
        raise ConfigError("--daily-at requires at least one HH:MM time (for example '21:30').")

    seen = set()
    slots: List[Tuple[int, int]] = []
    for item in raw_items:
        match = _DAILY_SLOT_RE.match(item)
        if not match:
            raise ConfigError(f"Invalid --daily-at time {item!r}: expected 24-hour HH:MM.")
        hour = int(match.group(1))
        minute = int(match.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ConfigError(f"Invalid --daily-at time {item!r}: hour must be 00-23 and minute 00-59.")
        slot = (hour, minute)
        if slot not in seen:
            seen.add(slot)
            slots.append(slot)
    slots.sort()
    return tuple(slots)


def format_daily_slots(slots: Sequence[Tuple[int, int]]) -> str:
    return ",".join(f"{hour:02d}:{minute:02d}" for hour, minute in slots)


def next_daily_run(now: datetime, slots: Sequence[Tuple[int, int]]) -> datetime:
    """Returns the earliest local datetime strictly after `now` matching one of `slots`."""
    if not slots:
        raise ValueError("slots must not be empty.")
    base_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for day_offset in (0, 1):
        day = base_day + timedelta(days=day_offset)
        for hour, minute in sorted(slots):
            candidate = day.replace(hour=hour, minute=minute)
            if candidate > now:
                return candidate
    raise RuntimeError("Failed to compute next daily schedule slot.")


def wait_until(
    target: datetime,
    *,
    stop_event: threading.Event,
    now_fn: NowFn = datetime.now,
    poll_cap_seconds: float = 30.0,
) -> bool:
    """Sleeps in bounded wall-clock chunks until `target`, staying accurate across macOS sleep/wake.

    Returns True when `target` is reached, or False if `stop_event` was signaled first.
    """
    cap = max(0.01, float(poll_cap_seconds))
    while not stop_event.is_set():
        remaining = (target - now_fn()).total_seconds()
        if remaining <= 0:
            return True
        if stop_event.wait(timeout=min(remaining, cap)):
            return False
    return False


def _fmt_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _default_flushed_output(line: str) -> None:
    print(line, flush=True)


def run_watch_loop(
    *,
    run_once: RunOnceFn,
    collector_label: str,
    interval_seconds: Optional[float] = None,
    daily_slots: Optional[Sequence[Tuple[int, int]]] = None,
    run_immediately: bool = True,
    max_cycles: Optional[int] = None,
    stop_event: Optional[threading.Event] = None,
    now_fn: NowFn = datetime.now,
    poll_cap_seconds: float = 30.0,
    output_fn: OutputFn = _default_flushed_output,
) -> int:
    """Runs `run_once` repeatedly on a fixed interval or daily wall-clock schedule until stopped."""
    if interval_seconds is not None and daily_slots:
        raise ConfigError("Choose either --interval or --daily-at, not both.")
    if interval_seconds is None and not daily_slots:
        interval_seconds = float(DEFAULT_WATCH_INTERVAL_SECONDS)
    if interval_seconds is not None and interval_seconds <= 0:
        raise ConfigError("Watch interval must be greater than 0 seconds.")
    if max_cycles is not None and max_cycles < 1:
        raise ConfigError("--max-cycles must be at least 1.")

    event = stop_event or threading.Event()
    normalized_slots = tuple(sorted(daily_slots)) if daily_slots else None

    schedule_desc = (
        f"daily@{format_daily_slots(normalized_slots)}"
        if normalized_slots is not None
        else f"every {int(interval_seconds) if float(interval_seconds).is_integer() else interval_seconds}s"
    )
    start_now = now_fn()
    output_fn(f"[{_fmt_ts(start_now)}] watch started | target={collector_label} | schedule={schedule_desc}")

    cycles_completed = 0

    def _compute_next(reference: datetime) -> datetime:
        if normalized_slots is not None:
            return next_daily_run(reference, normalized_slots)
        assert interval_seconds is not None
        return reference + timedelta(seconds=float(interval_seconds))

    if not run_immediately:
        first_target = _compute_next(start_now)
        output_fn(f"[{_fmt_ts(start_now)}] waiting for first run | next={_fmt_ts(first_target)}")
        if not wait_until(first_target, stop_event=event, now_fn=now_fn, poll_cap_seconds=poll_cap_seconds):
            output_fn(f"[{_fmt_ts(now_fn())}] watch stopped cleanly")
            return 0

    while not event.is_set():
        cycle_start = now_fn()
        try:
            exit_code, lines = run_once()
        except Exception as exc:
            exit_code = 1
            lines = [f"error: {exc}"]

        cycle_end = now_fn()
        cycles_completed += 1
        status_tag = "ok" if exit_code == 0 else "warn"
        summary = " ; ".join(line.strip() for line in lines if line and line.strip()) or f"exit={exit_code}"

        if max_cycles is not None and cycles_completed >= max_cycles:
            output_fn(f"[{_fmt_ts(cycle_end)}] {status_tag} | {summary} | done ({cycles_completed}/{max_cycles})")
            return 0

        next_target = _compute_next(cycle_end)
        # Ensure fixed-interval targets advance cleanly even if a fast mock clock stands still.
        if normalized_slots is None and next_target <= cycle_start:
            assert interval_seconds is not None
            next_target = cycle_start + timedelta(seconds=float(interval_seconds))

        output_fn(f"[{_fmt_ts(cycle_end)}] {status_tag} | {summary} | next={_fmt_ts(next_target)}")
        if not wait_until(next_target, stop_event=event, now_fn=now_fn, poll_cap_seconds=poll_cap_seconds):
            break

    output_fn(f"[{_fmt_ts(now_fn())}] watch stopped cleanly")
    return 0


def install_stop_signal_handlers(stop_event: threading.Event) -> Callable[[], None]:
    """Installs SIGINT/SIGTERM handlers setting `stop_event` when on the main thread; returns a restore closure."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    previous = {}

    def _on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            continue

    def _restore() -> None:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                continue

    return _restore


__all__ = [
    "DEFAULT_WATCH_INTERVAL_SECONDS",
    "MIN_CLI_WATCH_INTERVAL_SECONDS",
    "format_daily_slots",
    "install_stop_signal_handlers",
    "next_daily_run",
    "parse_daily_slots",
    "run_watch_loop",
    "wait_until",
]
