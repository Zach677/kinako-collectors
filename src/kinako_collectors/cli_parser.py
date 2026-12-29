"""Argument parser builder for the `kinako-collect` CLI."""

from __future__ import annotations

import argparse

from kinako_collectors.service import DEFAULT_SERVICE_LABEL


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kinako-collect",
        description="Standalone external event collectors for Kinako Event Protocol v1.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    setup_p = subparsers.add_parser("setup", help="Zero-hand-edit guided setup with environment probes.")
    setup_p.add_argument("--config", help="Path to write config JSON.")
    setup_p.add_argument("--non-interactive", action="store_true", help="Skip prompts.")
    setup_p.add_argument("--mode", choices=["icloud", "folder", "git"])
    setup_p.add_argument("--events-dir", help="Events directory for icloud or folder delivery.")
    setup_p.add_argument("--remote-url", help="Git remote URL for git delivery.")
    setup_p.add_argument("--branch", default="main", help="Git branch name.")
    setup_p.add_argument("--collectors", help="Comma-separated collector types in non-interactive mode.")
    setup_p.add_argument("--install-service", action="store_true", help="Install macOS launchd service.")
    setup_p.add_argument("--interval", type=int, default=900, help="launchd interval seconds.")

    init_p = subparsers.add_parser("init", help="Create a single-collector configuration file.")
    init_p.add_argument("--config", help="Path to write config JSON.")
    init_p.add_argument("--non-interactive", action="store_true", help="Skip prompts.")
    init_p.add_argument("--mode", choices=["icloud", "folder", "git"])
    init_p.add_argument("--events-dir", help="Events directory for icloud or folder delivery.")
    init_p.add_argument("--remote-url", help="Git remote URL for git delivery.")
    init_p.add_argument("--branch", default="main", help="Git branch name.")
    init_p.add_argument(
        "--collector-type",
        choices=["bank_sms", "ictrl_phone", "simplefin", "enable_banking", "csv_bridge"],
    )
    init_p.add_argument("--collector-name", help="Collector identifier.")
    init_p.add_argument("--print-schedule", choices=["launchd", "cron"])

    run_p = subparsers.add_parser("run", help="Run enabled collectors and deliver events.")
    run_p.add_argument("collector_name", nargs="?", help="Optional single collector name.")
    run_p.add_argument("--config", help="Path to config JSON.")
    run_p.add_argument("--dry-run", action="store_true", help="Collect without writing or advancing watermarks.")
    run_p.add_argument("--no-notify", action="store_true", help="Disable macOS failure notifications.")
    run_p.add_argument("--json", action="store_true", help="Print JSON output.")

    watch_p = subparsers.add_parser(
        "watch",
        help="Run collectors on a foreground loop for Rex, tmux, or terminal supervisors (no launchd plist).",
    )
    watch_p.add_argument("collector_name", nargs="?", help="Optional single collector name.")
    watch_p.add_argument("--config", help="Path to config JSON.")
    watch_p.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Repeat interval in seconds (default 900 when --daily-at is omitted; minimum 60).",
    )
    watch_p.add_argument(
        "--daily-at",
        default=None,
        help="Comma-separated local 24-hour wall-clock times HH:MM (for example 21:30 or 12:30,21:30).",
    )
    watch_p.add_argument(
        "--run-now",
        action="store_true",
        help="Run one cycle immediately before waiting (default for --interval; opt-in for --daily-at).",
    )
    watch_p.add_argument("--dry-run", action="store_true", help="Collect without writing or advancing watermarks.")
    watch_p.add_argument("--no-notify", action="store_true", help="Disable macOS failure notifications.")
    watch_p.add_argument("--max-cycles", type=int, default=None, help="Optional maximum number of cycles to execute.")

    append_p = subparsers.add_parser("append", help="Validate and append Event Protocol v1 JSONL.")
    append_p.add_argument("--target", required=True, help="Target events/<collector>.jsonl file.")
    append_p.add_argument("--mode", choices=["auto", "icloud", "folder"], default="auto")
    append_p.add_argument("--input", help="Input JSONL file (defaults to stdin).")
    append_p.add_argument("--timeout", type=float, default=10.0, help="Coordination timeout in seconds.")
    append_p.add_argument("--appender-binary", help="Optional path to kinako-event-append binary.")

    doctor_p = subparsers.add_parser("doctor", help="Check runtime, appender, target, and permissions.")
    doctor_p.add_argument("--config", help="Path to config JSON.")
    doctor_p.add_argument("--json", action="store_true", help="Print JSON output.")

    sched_p = subparsers.add_parser("schedule", help="Generate launchd plist or cron snippet.")
    sched_p.add_argument("--config", help="Path to config JSON.")
    sched_p.add_argument("--format", choices=["launchd", "cron"], default="launchd")
    sched_p.add_argument("--interval", type=int, default=900, help="launchd StartInterval seconds.")
    sched_p.add_argument("--cron", default="*/15 * * * *", help="Cron expression.")
    sched_p.add_argument("--collector", help="Optional single collector name.")
    sched_p.add_argument("--label", default=DEFAULT_SERVICE_LABEL, help="launchd label.")
    sched_p.add_argument("--executable", help="Executable path for schedule.")

    svc_p = subparsers.add_parser("service", help="Manage the macOS launchd background service.")
    svc_sub = svc_p.add_subparsers(dest="service_action", required=True)

    svc_install = svc_sub.add_parser("install", help="Install and load launchd LaunchAgent.")
    svc_install.add_argument("--config", help="Path to config JSON.")
    svc_install.add_argument("--label", default=DEFAULT_SERVICE_LABEL)
    svc_install.add_argument("--interval", type=int, default=900)
    svc_install.add_argument("--collector", help="Optional single collector name.")
    svc_install.add_argument("--executable", help="Executable path for launchd.")
    svc_install.add_argument("--json", action="store_true")

    svc_status = svc_sub.add_parser("status", help="Show launchd and collector health status.")
    svc_status.add_argument("--config", help="Path to config JSON.")
    svc_status.add_argument("--label", default=DEFAULT_SERVICE_LABEL)
    svc_status.add_argument("--json", action="store_true")

    svc_logs = svc_sub.add_parser("logs", help="Show recent launchd stdout/stderr logs.")
    svc_logs.add_argument("--lines", type=int, default=50)
    svc_logs.add_argument("--json", action="store_true")

    svc_uninstall = svc_sub.add_parser("uninstall", help="Unload and remove LaunchAgent plist.")
    svc_uninstall.add_argument("--label", default=DEFAULT_SERVICE_LABEL)
    svc_uninstall.add_argument("--json", action="store_true")

    return parser
