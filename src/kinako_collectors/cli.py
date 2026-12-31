"""Command-line interface (`kinako-collect`) for setup, init, run, append, doctor, schedule, and service."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.cli_parser import build_parser
from kinako_collectors.collectors.bank_sms import BankSMSCollector, BankSMSRule
from kinako_collectors.collectors.csv_bridge import CSVBridgeCollector, CSVMapping
from kinako_collectors.collectors.enable_banking import EnableBankingCollector
from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError
from kinako_collectors.collectors.ictrl_phone import (
    DeviceLockedError,
    ICtrlPhoneCollector,
    SubprocessICtrlClient,
)
from kinako_collectors.collectors.simplefin import SimpleFINCollector
from kinako_collectors.config import (
    CollectorConfig,
    CollectorEntry,
    ConfigError,
    DeliveryConfig,
    default_config_path,
    load_config,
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
from kinako_collectors.delivery.status import (
    notify_macos_blocked,
    record_collector_status,
    sanitize_status_message,
)
from kinako_collectors.notifications import (
    notify_bark_failed,
    notify_collector_starting,
    notify_collector_succeeded,
)
from kinako_collectors.protocol import (
    CapturedEvent,
    EventProtocolError,
    decode_jsonl,
)
from kinako_collectors.service import (
    format_service_status_json,
    format_service_status_text,
    install_service,
    read_service_logs,
    service_status,
    uninstall_service,
)
from kinako_collectors.setup_wizard import run_init_wizard, run_setup_wizard
from kinako_collectors.templates.presets import (
    render_cron_lines,
    render_launchd_plist,
)
from kinako_collectors.watch import (
    DEFAULT_WATCH_INTERVAL_SECONDS,
    MIN_CLI_WATCH_INTERVAL_SECONDS,
    install_stop_signal_handlers,
    parse_daily_slots,
    run_watch_loop,
)

InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]


def _handle_init(args: argparse.Namespace, *, input_fn: InputFn, output_fn: OutputFn) -> int:
    return run_init_wizard(args, input_fn=input_fn, output_fn=output_fn)


def _handle_setup(args: argparse.Namespace, *, input_fn: InputFn, output_fn: OutputFn) -> int:
    cfg = Path(args.config).expanduser() if args.config else None
    types = [item.strip() for item in args.collectors.split(",") if item.strip()] if args.collectors else None
    return run_setup_wizard(
        config_path=cfg,
        non_interactive=bool(args.non_interactive),
        mode=args.mode,
        events_dir=args.events_dir,
        remote_url=args.remote_url,
        branch=args.branch,
        collector_types=types,
        install_launchd=bool(args.install_service),
        interval_seconds=int(args.interval),
        input_fn=input_fn,
        output_fn=output_fn,
    )


def _require_option_str(entry: CollectorEntry, key: str) -> str:
    raw = entry.options.get(key)
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"Collector {entry.name!r} ({entry.type}) missing required option {key!r}.")
    return raw.strip()


def _collect_from_entry(entry: CollectorEntry) -> Tuple[List[CapturedEvent], Optional[Callable[[], None]]]:
    opts = entry.options
    if entry.type == "bank_sms":
        db_path = Path(_require_option_str(entry, "chat_db_path")).expanduser()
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
        raw_max_vis = opts.get("max_visual_taps", 1)
        if type(raw_max_vis) is not int or raw_max_vis not in (0, 1):
            raise ConfigError(
                f"Collector {entry.name!r} option 'max_visual_taps' must be 0 or 1 (got {raw_max_vis!r})."
            )
        nearby_id = str(opts.get("nearby_id") or "").strip() or None
        client = SubprocessICtrlClient(
            command=list(command),
            timeout_seconds=float(opts.get("timeout_seconds", 45.0)),
            nearby_id=nearby_id,
            scan_wait_seconds=float(opts.get("scan_wait_seconds", 3.0)),
        )
        runner_udid = str(opts.get("runner_device_udid") or "").strip() or None
        runner_bundle = str(opts.get("runner_bundle_id") or "").strip() or None
        stop_after = bool(opts.get("stop_server_after_run", bool(runner_udid and runner_bundle)))
        collect_source = str(opts.get("collect_source") or "").strip() or None
        raw_known = opts.get("known_cache_path")
        known_path = Path(str(raw_known)).expanduser() if raw_known else None
        collector = ICtrlPhoneCollector(
            collector_name=entry.name,
            client=client,
            apps=tuple(opts.get("apps") or ("wechat", "alipay")),
            pages=int(opts.get("pages", 3)),
            max_settle_polls=int(opts.get("max_settle_polls", 8)),
            navigate=bool(opts.get("navigate", True)),
            max_visual_taps=raw_max_vis,
            runner_device_udid=runner_udid,
            runner_bundle_id=runner_bundle,
            stop_server_after_run=stop_after,
            collect_source=collect_source,
            auth_wait_seconds=float(opts.get("auth_wait_seconds", 0.0)),
            unlock_wait_seconds=float(opts.get("unlock_wait_seconds", 0.0)),
            read_details=bool(opts.get("read_details", False)),
            read_balances=bool(opts.get("read_balances", False)),
            lookback_days=int(opts.get("lookback_days", 2)),
            known_cache_path=known_path,
        )
        return collector.collect(), collector.commit_known_cache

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
        csv_path = Path(_require_option_str(entry, "csv_path")).expanduser()
        mapping = CSVMapping.from_dict(dict(opts.get("mapping") or {}))
        collector = CSVBridgeCollector(collector_name=entry.name, csv_path=csv_path, mapping=mapping)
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


_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _safe_error_code(raw: str, *, fallback: str) -> str:
    cleaned = (raw or "").strip()
    if _SAFE_ERROR_CODE_RE.match(cleaned):
        return cleaned
    return fallback


def _classify_run_failure(exc: Exception) -> Tuple[str, str]:
    if isinstance(exc, CollectorBlockedError):
        return "blocked", _safe_error_code(exc.reason, fallback="collector_blocked")
    if isinstance(exc, DeviceLockedError):
        return "blocked", "device_locked"
    if isinstance(exc, (AppenderError, GitPushError)):
        return "error", _safe_error_code(exc.code, fallback="delivery_error")
    if isinstance(exc, subprocess.TimeoutExpired):
        return "error", "timeout"
    return "error", _safe_error_code(type(exc).__name__, fallback="collector_error")


def _safe_record_status(
    delivery: DeliveryConfig,
    *,
    collector_name: str,
    status: str,
    events_appended: int = 0,
    error_code: Optional[str] = None,
    message: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    try:
        res = record_collector_status(
            delivery,
            collector_name=collector_name,
            status=status,
            events_appended=events_appended,
            error_code=error_code,
            message=message,
        )
        return res.to_dict()
    except (
        AppenderError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
    ):
        return None


def _handle_run(args: argparse.Namespace, *, output_fn: OutputFn, error_fn: OutputFn) -> int:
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
    any_failed = False

    for entry in selected:
        delivered_report: Optional[Dict[str, Any]] = None
        delivered_appended = 0
        delivery_succeeded = False
        try:
            if not args.dry_run and not args.no_notify:
                unlock_wait = float(entry.options.get("unlock_wait_seconds", 0.0)) if entry.type == "ictrl_phone" else 0.0
                notify_collector_starting(
                    config.notifications,
                    collector_name=entry.name,
                    collector_type=entry.type,
                    unlock_wait_seconds=unlock_wait,
                )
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

            delivered_report = _deliver_events(config.delivery, entry.name, events)
            delivered_appended = int(delivered_report.get("appended", 0))
            delivery_succeeded = True
            if commit_watermark is not None:
                commit_watermark()
            status_report = _safe_record_status(
                config.delivery,
                collector_name=entry.name,
                status="ok",
                events_appended=delivered_appended,
            )
            if not args.no_notify:
                notify_collector_succeeded(
                    config.notifications,
                    collector_name=entry.name,
                    collector_type=entry.type,
                    collected=len(events),
                    appended=delivered_appended,
                    skipped=int(delivered_report.get("skipped_duplicates", 0)),
                )
            item_report: Dict[str, Any] = {
                "collector": entry.name,
                "dry_run": False,
                "events_collected": len(events),
                "delivery": delivered_report,
            }
            if status_report is not None:
                item_report["status"] = status_report
            reports.append(item_report)
        except (
            CollectorBlockedError,
            DeviceLockedError,
            AppenderError,
            GitPushError,
            ConfigError,
            EventProtocolError,
            subprocess.TimeoutExpired,
            RuntimeError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            any_failed = True
            if delivery_succeeded:
                fail_status, fail_code = "error", "watermark_save_failed"
            else:
                fail_status, fail_code = _classify_run_failure(exc)
            raw_msg = (
                f"subprocess timed out after {exc.timeout}s"
                if isinstance(exc, subprocess.TimeoutExpired)
                else str(exc)
            )
            fail_msg = sanitize_status_message(raw_msg)
            error_fn(f"error ({entry.name}): {fail_msg}")
            status_report = None
            if not args.dry_run:
                status_report = _safe_record_status(
                    config.delivery,
                    collector_name=entry.name,
                    status=fail_status,
                    events_appended=delivered_appended,
                    error_code=fail_code,
                    message=fail_msg,
                )
                if not args.no_notify:
                    notify_macos_blocked(entry.name, fail_code, fail_msg)
                    notify_bark_failed(
                        config.notifications,
                        collector_name=entry.name,
                        collector_type=entry.type,
                        code=fail_code,
                        message=fail_msg,
                    )
            fail_item: Dict[str, Any] = {
                "collector": entry.name,
                "dry_run": bool(args.dry_run),
                "error": fail_msg,
                "error_code": fail_code,
                "status": status_report,
            }
            if delivered_report is not None:
                fail_item["delivery"] = delivered_report
            reports.append(fail_item)

    if args.json:
        output_fn(json.dumps({"ok": not any_failed, "results": reports}, ensure_ascii=False, sort_keys=True))
    else:
        for item in reports:
            if "error" in item:
                output_fn(f"[FAILED] {item['collector']}: {item['error_code']}")
            elif item["dry_run"]:
                output_fn(f"[dry-run] {item['collector']}: {item['events_collected']} event(s) ready")
            else:
                delivery = item["delivery"]
                output_fn(
                    f"{item['collector']}: collected={item['events_collected']} "
                    f"appended={delivery.get('appended', 0)} "
                    f"skipped={delivery.get('skipped_duplicates', 0)}"
                )
    return 1 if any_failed else 0


def _handle_watch(args: argparse.Namespace, *, output_fn: OutputFn, error_fn: OutputFn) -> int:
    if args.interval is not None and args.daily_at:
        raise ConfigError("Choose either --interval or --daily-at, not both.")

    daily_slots = parse_daily_slots(args.daily_at) if args.daily_at else None
    interval_seconds: Optional[float] = None
    if daily_slots is None:
        raw_interval = DEFAULT_WATCH_INTERVAL_SECONDS if args.interval is None else int(args.interval)
        if raw_interval < MIN_CLI_WATCH_INTERVAL_SECONDS:
            raise ConfigError(
                f"--interval must be at least {MIN_CLI_WATCH_INTERVAL_SECONDS} seconds (got {raw_interval})."
            )
        interval_seconds = float(raw_interval)

    # Validate config and optional collector target up front so broken supervisor commands fail fast.
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    config = load_config(config_path)
    if args.collector_name:
        if not any(entry.name == args.collector_name for entry in config.collectors):
            raise ConfigError(f"Collector not found in config: {args.collector_name!r}")
    elif not any(entry.enabled for entry in config.collectors):
        raise ConfigError("No enabled collectors found in config.")

    run_immediately = True if daily_slots is None else bool(args.run_now)
    collector_label = args.collector_name or "all-enabled"

    def _run_cycle() -> Tuple[int, List[str]]:
        captured: List[str] = []
        run_args = argparse.Namespace(
            collector_name=args.collector_name,
            config=args.config,
            dry_run=bool(args.dry_run),
            no_notify=bool(args.no_notify),
            json=False,
        )
        code = _handle_run(run_args, output_fn=captured.append, error_fn=captured.append)
        return code, captured

    def _flushed_out(line: str) -> None:
        if output_fn is print:
            print(line, flush=True)
        else:
            output_fn(line)

    stop_event = threading.Event()
    restore = install_stop_signal_handlers(stop_event)
    try:
        return run_watch_loop(
            run_once=_run_cycle,
            collector_label=collector_label,
            interval_seconds=interval_seconds,
            daily_slots=daily_slots,
            run_immediately=run_immediately,
            max_cycles=args.max_cycles,
            stop_event=stop_event,
            output_fn=_flushed_out,
        )
    finally:
        restore()


def _handle_append(args: argparse.Namespace, *, output_fn: OutputFn) -> int:
    raw_bytes = Path(args.input).expanduser().read_bytes() if args.input else sys.stdin.buffer.read()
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
        return False, f"Permission denied reading {path}; grant macOS Full Disk Access to the runner."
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
                "detail": f"Config not found at {config_path}; run 'kinako-collect setup'.",
            }
        )
        ok_all = False

    if config is not None:
        if config.delivery.mode == "icloud":
            events_dir = Path(config.delivery.events_dir).expanduser()
            explicit_bin = (
                Path(config.delivery.appender_binary).expanduser() if config.delivery.appender_binary else None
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
            checks.append({"name": "delivery_git", "ok": git_ok, "detail": git_detail})
            ok_all = ok_all and git_ok

        for entry in config.collectors:
            if entry.enabled and entry.type == "bank_sms":
                raw_db = entry.options.get("chat_db_path")
                if raw_db:
                    fda_ok, detail = _check_sqlite_read_access(Path(str(raw_db)).expanduser())
                    checks.append({"name": f"bank_sms_fda:{entry.name}", "ok": fda_ok, "detail": detail})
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


def _handle_service(args: argparse.Namespace, *, output_fn: OutputFn) -> int:
    cfg_path = Path(args.config).expanduser() if getattr(args, "config", None) else None
    action = args.service_action

    if action == "install":
        info = install_service(
            config_path=cfg_path,
            label=args.label,
            interval_seconds=args.interval,
            collector_name=args.collector,
            executable=args.executable,
        )
        if args.json:
            output_fn(json.dumps(info, ensure_ascii=False, sort_keys=True))
        else:
            output_fn(f"Installed {info['label']} ({info['plist_path']}, interval={info['interval_seconds']}s)")
        return 0

    if action == "uninstall":
        info = uninstall_service(label=args.label)
        if args.json:
            output_fn(json.dumps(info, ensure_ascii=False, sort_keys=True))
        else:
            output_fn(f"Uninstalled {info['label']} (removed_plist={info['removed_plist']})")
        return 0

    if action == "status":
        info = service_status(config_path=cfg_path, label=args.label)
        output_fn(format_service_status_json(info) if args.json else format_service_status_text(info))
        return 0

    if action == "logs":
        logs = read_service_logs(lines=args.lines)
        if args.json:
            output_fn(json.dumps(logs, ensure_ascii=False, sort_keys=True))
        else:
            output_fn(f"=== stdout ({logs['stdout_path'][0]}) ===")
            output_fn("\n".join(logs["stdout"]) if logs["stdout"] else "(empty)")
            output_fn(f"=== stderr ({logs['stderr_path'][0]}) ===")
            output_fn("\n".join(logs["stderr"]) if logs["stderr"] else "(empty)")
        return 0

    return 2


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
        if args.command == "setup":
            return _handle_setup(args, input_fn=input_fn, output_fn=output_fn)
        if args.command == "init":
            return _handle_init(args, input_fn=input_fn, output_fn=output_fn)
        if args.command == "run":
            return _handle_run(args, output_fn=output_fn, error_fn=err_out)
        if args.command == "watch":
            return _handle_watch(args, output_fn=output_fn, error_fn=err_out)
        if args.command == "append":
            return _handle_append(args, output_fn=output_fn)
        if args.command == "doctor":
            return _handle_doctor(args, output_fn=output_fn)
        if args.command == "schedule":
            return _handle_schedule(args, output_fn=output_fn)
        if args.command == "service":
            return _handle_service(args, output_fn=output_fn)
        return 2
    except subprocess.TimeoutExpired as exc:
        err_out(f"error: subprocess timed out after {exc.timeout}s")
        return 1
    except (ConfigError, EventProtocolError, RuntimeError, OSError, ValueError) as exc:
        err_out(f"error: {sanitize_status_message(str(exc))}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
