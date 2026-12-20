"""Command-line interface (`kinako-collect`) for setup, run, append, doctor, and schedule."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.collectors.bank_sms import BankSMSCollector, BankSMSRule
from kinako_collectors.collectors.csv_bridge import CSVBridgeCollector, CSVMapping
from kinako_collectors.collectors.enable_banking import EnableBankingCollector
from kinako_collectors.collectors.ictrl_phone import ICtrlPhoneCollector, SubprocessICtrlClient
from kinako_collectors.collectors.simplefin import SimpleFINCollector
from kinako_collectors.config import (
    CONFIG_VERSION,
    CollectorConfig,
    CollectorEntry,
    ConfigError,
    DeliveryConfig,
    default_config_path,
    default_icloud_documents_dir,
    load_config,
    save_config,
)
from kinako_collectors.delivery.appender import (
    AppenderError,
    append_events,
    find_swift_appender,
    is_icloud_path,
)
from kinako_collectors.delivery.git_pusher import (
    GitPushError,
    push_collector_events,
    sanitize_remote_url,
)
from kinako_collectors.protocol import (
    CapturedEvent,
    EventProtocolError,
    decode_jsonl,
    validate_collector_name,
)
from kinako_collectors.templates.presets import (
    get_sms_rule_preset,
    render_cron_lines,
    render_launchd_plist,
)

InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]


def _default_collector_options(collector_type: str, collector_name: str) -> Dict[str, Any]:
    if collector_type == "bank_sms":
        return {
            "chat_db_path": "~/Library/Messages/chat.db",
            "watermark_path": f"~/.local/state/kinako-collectors/{collector_name}.watermark.json",
            "rules": [get_sms_rule_preset("cn_card_generic")],
        }
    if collector_type == "ictrl_phone":
        return {
            "command": ["ictrl"],
            "apps": ["wechat", "alipay"],
            "pages": 3,
        }
    if collector_type == "simplefin":
        return {
            "access_url_env": "SIMPLEFIN_ACCESS_URL",
            "channel_prefix": "simplefin-",
            "skip_pending": True,
        }
    if collector_type == "enable_banking":
        return {
            "channel": "bank-eu",
            "payload_path": "./enable-banking-export.json",
            "include_pending": False,
        }
    if collector_type == "csv_bridge":
        return {
            "csv_path": "./statement.csv",
            "mapping": {"preset": "wise"},
        }
    return {}


def _prompt_with_default(
    prompt: str,
    default: str,
    input_fn: InputFn,
) -> str:
    suffix = f" [{default}]" if default else ""
    answer = input_fn(f"{prompt}{suffix}: ").strip()
    return answer if answer else default


def _handle_init(
    args: argparse.Namespace,
    *,
    input_fn: InputFn,
    output_fn: OutputFn,
) -> int:
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    icloud_docs = default_icloud_documents_dir()
    detected_icloud_events = icloud_docs / "events"
    icloud_exists = icloud_docs.is_dir()

    if args.non_interactive:
        mode = args.mode or ("icloud" if icloud_exists else "folder")
        events_dir = args.events_dir or (
            str(detected_icloud_events) if mode == "icloud" else str(Path.cwd() / "events")
        )
        remote_url = args.remote_url or ""
        branch = args.branch or "main"
        collector_type = args.collector_type or "csv_bridge"
        collector_name = args.collector_name or f"local-{collector_type.replace('_', '-')}"
    else:
        output_fn("Kinako Collectors Guided Setup")
        if icloud_exists:
            output_fn(f"Detected Kinako iCloud Drive container: {icloud_docs}")
        default_mode = args.mode or ("icloud" if icloud_exists else "folder")
        mode = _prompt_with_default(
            "Delivery mode (icloud/folder/git)", default_mode, input_fn
        ).lower()
        events_dir = ""
        remote_url = ""
        branch = "main"
        if mode in ("icloud", "folder"):
            default_dir = args.events_dir or (
                str(detected_icloud_events) if mode == "icloud" else str(Path.cwd() / "events")
            )
            events_dir = _prompt_with_default("Events directory path", default_dir, input_fn)
        elif mode == "git":
            remote_url = _prompt_with_default("Git remote URL", args.remote_url or "", input_fn)
            branch = _prompt_with_default("Git branch", args.branch or "main", input_fn)

        collector_type = _prompt_with_default(
            "Starter collector type (bank_sms/ictrl_phone/simplefin/enable_banking/csv_bridge)",
            args.collector_type or "bank_sms",
            input_fn,
        )
        default_name = args.collector_name or f"mac-{collector_type.replace('_', '-')}"
        collector_name = _prompt_with_default("Collector name", default_name, input_fn)

    validate_collector_name(collector_name)
    delivery = DeliveryConfig(
        mode=mode,
        events_dir=events_dir if mode in ("icloud", "folder") else "",
        remote_url=remote_url if mode == "git" else "",
        branch=branch if mode == "git" else "main",
    )
    entry = CollectorEntry(
        name=collector_name,
        type=collector_type,
        enabled=True,
        options=_default_collector_options(collector_type, collector_name),
    )
    config = CollectorConfig(
        version=CONFIG_VERSION,
        delivery=delivery,
        collectors=(entry,),
    )
    save_config(config_path, config)
    output_fn(f"Saved config (0600): {config_path}")

    if mode == "icloud":
        binary = find_swift_appender()
        if binary is not None:
            output_fn(f"Verified macOS coordinated appender: {binary}")
        else:
            output_fn(
                "Warning: kinako-event-append binary not found. Build it before running iCloud mode:\n"
                "  swift build -c release --package-path swift/kinako-event-append"
            )

    if args.print_schedule == "launchd":
        output_fn(
            render_launchd_plist(
                executable=shutil.which("kinako-collect") or "kinako-collect",
                config_path=str(config_path),
            )
        )
    elif args.print_schedule == "cron":
        output_fn(
            render_cron_lines(
                executable=shutil.which("kinako-collect") or "kinako-collect",
                config_path=str(config_path),
            )
        )
    return 0


def _collect_from_entry(entry: CollectorEntry) -> Tuple[List[CapturedEvent], Optional[Callable[[], None]]]:
    opts = entry.options
    if entry.type == "bank_sms":
        db_path = Path(str(opts["chat_db_path"])).expanduser()
        raw_wm = opts.get("watermark_path")
        wm_path = Path(str(raw_wm)).expanduser() if raw_wm else None
        rules = [BankSMSRule.from_dict(r) for r in opts.get("rules", [])]
        collector = BankSMSCollector(
            collector_name=entry.name,
            chat_db_path=db_path,
            rules=rules,
            watermark_path=wm_path,
            reject_symlinks=bool(opts.get("reject_symlinks", True)),
        )
        batch = collector.collect()
        return batch.events, batch.commit_watermark

    if entry.type == "ictrl_phone":
        command = opts.get("command") or ["ictrl"]
        client = SubprocessICtrlClient(
            command=list(command),
            timeout_seconds=float(opts.get("timeout_seconds", 30.0)),
        )
        collector = ICtrlPhoneCollector(
            collector_name=entry.name,
            client=client,
            apps=tuple(opts.get("apps") or ("wechat", "alipay")),
            pages=int(opts.get("pages", 3)),
            max_settle_polls=int(opts.get("max_settle_polls", 8)),
            navigate=bool(opts.get("navigate", True)),
        )
        return collector.collect(), None

    if entry.type == "simplefin":
        access_url = str(opts.get("access_url") or "").strip()
        if not access_url and opts.get("access_url_env"):
            access_url = os.environ.get(str(opts["access_url_env"]), "").strip()
        collector = SimpleFINCollector(
            collector_name=entry.name,
            access_url=access_url,
            channel_map=dict(opts.get("channel_map") or {}),
            channel_prefix=str(opts.get("channel_prefix", "simplefin-")),
            skip_pending=bool(opts.get("skip_pending", True)),
        )
        return collector.collect(), None

    if entry.type == "enable_banking":
        payload_path = Path(str(opts["payload_path"])).expanduser() if opts.get("payload_path") else None
        token = str(opts.get("bearer_token") or "").strip()
        if not token and opts.get("bearer_token_env"):
            token = os.environ.get(str(opts["bearer_token_env"]), "").strip()
        collector = EnableBankingCollector(
            collector_name=entry.name,
            channel=str(opts.get("channel") or "enable-banking"),
            payload_path=payload_path,
            endpoint_url=opts.get("endpoint_url"),
            bearer_token=token or None,
            include_pending=bool(opts.get("include_pending", False)),
        )
        return collector.collect(), None

    if entry.type == "csv_bridge":
        csv_path = Path(str(opts["csv_path"])).expanduser()
        mapping = CSVMapping.from_dict(dict(opts.get("mapping") or {}))
        collector = CSVBridgeCollector(
            collector_name=entry.name,
            csv_path=csv_path,
            mapping=mapping,
        )
        return collector.collect(), None

    raise ConfigError(f"Unsupported collector type: {entry.type!r}")


def _deliver_events(
    delivery: DeliveryConfig,
    collector_name: str,
    events: Sequence[CapturedEvent],
) -> Dict[str, Any]:
    if delivery.mode in ("icloud", "folder"):
        events_dir = Path(delivery.events_dir).expanduser()
        target = events_dir / f"{collector_name}.jsonl"
        appender_bin = Path(delivery.appender_binary).expanduser() if delivery.appender_binary else None
        summary = append_events(
            target,
            events,
            mode=delivery.mode,
            timeout_seconds=delivery.timeout_seconds,
            appender_binary=appender_bin,
        )
        return summary.to_dict()

    if delivery.mode == "git":
        cache_dir = Path(delivery.cache_dir).expanduser() if delivery.cache_dir else None
        result = push_collector_events(
            remote_url=delivery.remote_url,
            branch=delivery.branch,
            collector_name=collector_name,
            events=events,
            cache_dir=cache_dir,
        )
        return result.to_dict()

    raise ConfigError(f"Unsupported delivery mode: {delivery.mode!r}")


def _handle_run(args: argparse.Namespace, *, output_fn: OutputFn) -> int:
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    config = load_config(config_path)

    selected: List[CollectorEntry] = []
    if args.collector_name:
        for entry in config.collectors:
            if entry.name == args.collector_name:
                selected.append(entry)
                break
        if not selected:
            raise ConfigError(f"Collector not found in config: {args.collector_name!r}")
    else:
        selected = [entry for entry in config.collectors if entry.enabled]

    reports: List[Dict[str, Any]] = []
    for entry in selected:
        events, commit_watermark = _collect_from_entry(entry)
        if args.dry_run:
            reports.append(
                {
                    "collector": entry.name,
                    "dry_run": True,
                    "events_collected": len(events),
                    "sample_ids": [e.id for e in events[:5]],
                }
            )
            continue

        delivery_report = _deliver_events(config.delivery, entry.name, events)
        if commit_watermark is not None:
            commit_watermark()
        reports.append(
            {
                "collector": entry.name,
                "dry_run": False,
                "events_collected": len(events),
                "delivery": delivery_report,
            }
        )

    if args.json:
        output_fn(json.dumps({"results": reports}, ensure_ascii=False, sort_keys=True))
    else:
        for item in reports:
            if item["dry_run"]:
                output_fn(
                    f"[dry-run] {item['collector']}: {item['events_collected']} event(s) ready"
                )
            else:
                delivery = item["delivery"]
                output_fn(
                    f"{item['collector']}: collected={item['events_collected']} "
                    f"appended={delivery.get('appended', 0)} "
                    f"skipped={delivery.get('skipped_duplicates', 0)}"
                )
    return 0


def _handle_append(args: argparse.Namespace, *, output_fn: OutputFn) -> int:
    if args.input:
        raw_bytes = Path(args.input).expanduser().read_bytes()
    else:
        raw_bytes = sys.stdin.buffer.read()

    events, errors = decode_jsonl(raw_bytes)
    if errors:
        first = errors[0]
        raise EventProtocolError(f"Invalid incoming JSONL at line {first.line}: {first.error}")

    appender_bin = Path(args.appender_binary).expanduser() if args.appender_binary else None
    summary = append_events(
        Path(args.target).expanduser(),
        events,
        mode=args.mode,
        timeout_seconds=args.timeout,
        appender_binary=appender_bin,
    )
    output_fn(json.dumps(summary.to_dict(), ensure_ascii=False, sort_keys=True))
    return 0


def _check_sqlite_read_access(path: Path) -> Tuple[bool, str]:
    if not path.exists():
        return False, f"File does not exist: {path}"
    try:
        with open(path, "rb") as handle:
            header = handle.read(16)
        if header.startswith(b"SQLite format 3\x00"):
            return True, f"Readable SQLite database: {path}"
        return False, f"File exists but is not a SQLite database: {path}"
    except PermissionError:
        return (
            False,
            f"Permission denied reading {path}; grant macOS Full Disk Access to the runner.",
        )
    except OSError as exc:
        return False, f"Unable to open {path}: {exc}"


def _handle_doctor(args: argparse.Namespace, *, output_fn: OutputFn) -> int:
    checks: List[Dict[str, Any]] = []
    ok_all = True

    py_ok = sys.version_info >= (3, 9)
    checks.append(
        {
            "name": "python_version",
            "ok": py_ok,
            "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        }
    )
    ok_all = ok_all and py_ok

    swift_bin = find_swift_appender()
    checks.append(
        {
            "name": "swift_appender",
            "ok": swift_bin is not None or sys.platform != "darwin",
            "detail": str(swift_bin) if swift_bin else "not built/installed",
        }
    )

    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    config: Optional[CollectorConfig] = None
    if config_path.is_file():
        try:
            config = load_config(config_path)
            checks.append({"name": "config", "ok": True, "detail": str(config_path)})
        except ConfigError as exc:
            checks.append({"name": "config", "ok": False, "detail": str(exc)})
            ok_all = False
    else:
        checks.append(
            {
                "name": "config",
                "ok": False,
                "detail": f"Config not found at {config_path}; run 'kinako-collect init'.",
            }
        )
        ok_all = False

    if config is not None:
        if config.delivery.mode == "icloud":
            events_dir = Path(config.delivery.events_dir).expanduser()
            explicit_bin = (
                Path(config.delivery.appender_binary).expanduser()
                if config.delivery.appender_binary
                else None
            )
            resolved_bin = find_swift_appender(explicit_binary=explicit_bin)
            icloud_ok = (sys.platform == "darwin") and (resolved_bin is not None)
            checks.append(
                {
                    "name": "delivery_icloud",
                    "ok": icloud_ok,
                    "detail": (
                        f"events_dir={events_dir} icloud_detected={is_icloud_path(events_dir)} "
                        f"appender={resolved_bin}"
                    ),
                }
            )
            ok_all = ok_all and icloud_ok
        elif config.delivery.mode == "folder":
            events_dir = Path(config.delivery.events_dir).expanduser()
            folder_ok = not is_icloud_path(events_dir)
            checks.append(
                {
                    "name": "delivery_folder",
                    "ok": folder_ok,
                    "detail": f"events_dir={events_dir} exists={events_dir.is_dir()}",
                }
            )
            ok_all = ok_all and folder_ok
        elif config.delivery.mode == "git":
            env = dict(os.environ)
            env["GIT_TERMINAL_PROMPT"] = "0"
            safe_url = sanitize_remote_url(config.delivery.remote_url)
            expected_ref = f"refs/heads/{config.delivery.branch}"
            try:
                proc = subprocess.run(
                    [
                        "git",
                        "ls-remote",
                        "--exit-code",
                        "--heads",
                        "--",
                        config.delivery.remote_url,
                        expected_ref,
                    ],
                    capture_output=True,
                    env=env,
                    timeout=20,
                    check=False,
                )
                stdout_text = proc.stdout.decode("utf-8", errors="replace")
                ref_found = any(
                    line.split("\t", 1)[-1].strip() == expected_ref
                    for line in stdout_text.splitlines()
                    if "\t" in line
                )
                git_ok = (proc.returncode == 0) and ref_found
                if git_ok:
                    git_detail = f"remote={safe_url} branch={config.delivery.branch}"
                elif proc.returncode == 2 or not ref_found:
                    git_detail = f"remote={safe_url} branch={config.delivery.branch} ref not found"
                else:
                    git_detail = f"remote={safe_url} branch={config.delivery.branch} ls-remote failed (exit {proc.returncode})"
            except subprocess.TimeoutExpired:
                git_ok = False
                git_detail = f"remote={safe_url} branch={config.delivery.branch} timed out after 20s"
            checks.append(
                {
                    "name": "delivery_git",
                    "ok": git_ok,
                    "detail": git_detail,
                }
            )
            ok_all = ok_all and git_ok

        for entry in config.collectors:
            if entry.enabled and entry.type == "bank_sms":
                raw_db = entry.options.get("chat_db_path")
                if raw_db:
                    fda_ok, detail = _check_sqlite_read_access(Path(str(raw_db)).expanduser())
                    checks.append(
                        {
                            "name": f"bank_sms_fda:{entry.name}",
                            "ok": fda_ok,
                            "detail": detail,
                        }
                    )
                    ok_all = ok_all and fda_ok

    if args.json:
        output_fn(json.dumps({"ok": ok_all, "checks": checks}, ensure_ascii=False, sort_keys=True))
    else:
        for item in checks:
            mark = "OK" if item["ok"] else "FAIL"
            output_fn(f"[{mark}] {item['name']}: {item['detail']}")
    return 0 if ok_all else 1


def _handle_schedule(args: argparse.Namespace, *, output_fn: OutputFn) -> int:
    config_path = str(Path(args.config).expanduser() if args.config else default_config_path())
    executable = args.executable or shutil.which("kinako-collect") or "kinako-collect"

    if args.format == "launchd":
        output_fn(
            render_launchd_plist(
                executable=executable,
                config_path=config_path,
                label=args.label,
                interval_seconds=args.interval,
                collector_name=args.collector,
            )
        )
    else:
        output_fn(
            render_cron_lines(
                executable=executable,
                config_path=config_path,
                schedule=args.cron,
                collector_name=args.collector,
            )
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kinako-collect",
        description="Standalone external event collectors for Kinako Event Protocol v1.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_p = subparsers.add_parser("init", help="Create a collector configuration file.")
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
    run_p.add_argument("--json", action="store_true", help="Print JSON output.")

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
    sched_p.add_argument("--label", default="org.zaxh.kinako.collectors", help="launchd label.")
    sched_p.add_argument("--executable", help="Executable path for schedule.")

    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
    error_fn: Optional[OutputFn] = None,
) -> int:
    err_out = error_fn or (lambda msg: print(msg, file=sys.stderr))
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "init":
            return _handle_init(args, input_fn=input_fn, output_fn=output_fn)
        if args.command == "run":
            return _handle_run(args, output_fn=output_fn)
        if args.command == "append":
            return _handle_append(args, output_fn=output_fn)
        if args.command == "doctor":
            return _handle_doctor(args, output_fn=output_fn)
        if args.command == "schedule":
            return _handle_schedule(args, output_fn=output_fn)
        return 2
    except subprocess.TimeoutExpired as exc:
        err_out(f"error: subprocess timed out after {exc.timeout}s")
        return 1
    except (ConfigError, EventProtocolError, RuntimeError, OSError, ValueError) as exc:
        err_out(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
