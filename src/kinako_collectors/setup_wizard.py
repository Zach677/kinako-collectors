"""Zero-hand-edit guided setup wizard (`kinako-collect setup`) with environment probes and live SMS testing."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from kinako_collectors.collectors.bank_sms import (
    APPLE_EPOCH_UNIX,
    BankSMSCollector,
    BankSMSRule,
    ChatMessage,
)
from kinako_collectors.config import (
    CONFIG_VERSION,
    CollectorConfig,
    CollectorEntry,
    ConfigError,
    DeliveryConfig,
    default_config_path,
    default_icloud_documents_dir,
    save_config,
)
from kinako_collectors.delivery.appender import find_swift_appender
from kinako_collectors.protocol import validate_collector_name
from kinako_collectors.service import DEFAULT_SERVICE_LABEL, install_service
from kinako_collectors.templates.presets import (
    get_csv_preset_names,
    get_sms_rule_preset,
    render_cron_lines,
    render_launchd_plist,
)

InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]


def _prompt(prompt: str, default: str, input_fn: InputFn) -> str:
    suffix = f" [{default}]" if default else ""
    answer = input_fn(f"{prompt}{suffix}: ").strip()
    return answer if answer else default


def _prompt_yes_no(prompt: str, default: bool, input_fn: InputFn) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = input_fn(f"{prompt} [{hint}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true")


def _probe_sqlite_header(path: Path) -> Tuple[bool, str]:
    if not path.exists():
        return False, "not found"
    try:
        with open(path, "rb") as handle:
            header = handle.read(16)
        if header.startswith(b"SQLite format 3\x00"):
            return True, "readable"
        return False, "not a SQLite file"
    except PermissionError:
        return False, "permission denied (grant macOS Full Disk Access)"
    except OSError as exc:
        return False, str(exc)


def _slugify(raw: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    if not slug or not slug[0].isalnum():
        return fallback
    return slug[:48]


def _build_bank_sms_rule_interactive(
    index: int,
    *,
    input_fn: InputFn,
    output_fn: OutputFn,
) -> Optional[Dict[str, Any]]:
    while True:
        template_key = _prompt(
            f"Bank SMS rule #{index} template (cn_card_generic/en_card_generic)",
            "cn_card_generic",
            input_fn,
        ).lower()
        if template_key in ("cn_card_generic", "en_card_generic"):
            break
        output_fn(f"  Unknown template {template_key!r}; choose 'cn_card_generic' or 'en_card_generic'.")

    rule = get_sms_rule_preset(template_key)

    bank_label = _prompt("Bank display name (for example Maple Bank)", "Maple Bank", input_fn)
    default_channel = f"bank-{_slugify(bank_label, 'custom')}"
    channel = _prompt("Channel identifier (for example bank-maple)", default_channel, input_fn)
    validate_collector_name(channel)

    raw_senders = _prompt("Sender keyword or short code (comma-separated)", bank_label, input_fn)
    senders = [item.strip() for item in raw_senders.split(",") if item.strip()]
    if not senders:
        senders = [bank_label]

    default_currency = "CNY" if template_key == "cn_card_generic" else "USD"
    currency = _prompt("Default currency (ISO code)", default_currency, input_fn).upper()

    rule["name"] = f"{_slugify(channel, 'bank')}-sms-{index}"
    rule["channel"] = channel
    rule["sender_contains"] = senders
    rule["currency"] = currency
    rule["payment_method_template"] = f"{bank_label} Card ({{card_tail}})"

    # Optional live dry-run test against a pasted sample SMS before saving.
    sample_body = input_fn("Paste one sample SMS to test now (leave blank to skip): ").strip()
    if sample_body:
        parsed_rule = BankSMSRule.from_dict(rule)
        preview_collector = BankSMSCollector(
            collector_name="preview",
            chat_db_path=Path("/dev/null"),
            rules=[parsed_rule],
        )
        now_ns = int((datetime.now(timezone.utc).timestamp() - APPLE_EPOCH_UNIX) * 1_000_000_000)
        event = preview_collector.parse_message(
            ChatMessage(rowid=1, date_raw=now_ns, sender=senders[0], body=sample_body)
        )
        if event is not None:
            output_fn(
                f"  Matched: amount={event.amount} {event.currency} direction={event.direction} "
                f"merchant={event.merchant or '-'} balance={event.balance_after or '-'} id={event.id}"
            )
        else:
            output_fn("  Warning: sample SMS did not match the selected template regex.")
            if not _prompt_yes_no("Save this unmatched rule anyway?", False, input_fn):
                return None

    return rule


def probe_environment(
    *,
    icloud_docs: Optional[Path] = None,
    chat_db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Probes local Kinako iCloud Drive container, Swift appender, Messages DB, and iCTRL."""
    icloud_dir = icloud_docs if icloud_docs is not None else default_icloud_documents_dir()
    chat_db = chat_db_path if chat_db_path is not None else (Path.home() / "Library" / "Messages" / "chat.db")
    chat_ok, chat_detail = _probe_sqlite_header(chat_db)
    swift_bin = find_swift_appender(build_if_missing=False)
    ictrl_bin = shutil.which("ictrl")
    ictrl_py = Path.home() / ".ictrl" / "py" / "ictrl_rpc.py"
    ictrl_default_cmd = ictrl_bin or (f"python3 {ictrl_py}" if ictrl_py.is_file() else None)
    return {
        "icloud_dir": icloud_dir,
        "icloud_exists": icloud_dir.is_dir(),
        "swift_appender": swift_bin,
        "chat_db_path": chat_db,
        "chat_db_ok": chat_ok,
        "chat_db_detail": chat_detail,
        "ictrl_bin": ictrl_default_cmd,
    }


def run_setup_wizard(
    *,
    config_path: Optional[Path] = None,
    non_interactive: bool = False,
    mode: Optional[str] = None,
    events_dir: Optional[str] = None,
    remote_url: Optional[str] = None,
    branch: str = "main",
    collector_types: Optional[List[str]] = None,
    install_launchd: bool = False,
    interval_seconds: int = 900,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
    icloud_docs: Optional[Path] = None,
    chat_db_path: Optional[Path] = None,
    service_installer: Optional[Callable[..., Dict[str, Any]]] = None,
) -> int:
    """Runs the zero-hand-edit Kinako collector setup flow and saves a validated `0600` config."""
    cfg_path = config_path.expanduser() if config_path else default_config_path()
    probe = probe_environment(icloud_docs=icloud_docs, chat_db_path=chat_db_path)

    if non_interactive:
        chosen_mode = (mode or ("icloud" if probe["icloud_exists"] else "folder")).lower()
        chosen_events_dir = events_dir or (
            str(probe["icloud_dir"] / "events") if chosen_mode == "icloud" else str(Path.cwd() / "events")
        )
        chosen_remote = remote_url or ""
        chosen_branch = branch or "main"
        selected_types = collector_types or ["bank_sms"]
        entries: List[CollectorEntry] = []
        for ctype in selected_types:
            cname = f"mac-{ctype.replace('_', '-')}"
            entries.append(_non_interactive_entry(ctype, cname, probe["chat_db_path"]))
        should_install = install_launchd
    else:
        output_fn("Kinako Collectors Zero-Config Setup")
        output_fn(
            f"  [1] iCloud Drive/Kinako: {'found' if probe['icloud_exists'] else 'not found'} ({probe['icloud_dir']})"
        )
        output_fn(
            f"  [2] kinako-event-append: {probe['swift_appender'] or 'not built yet'}"
        )
        output_fn(
            f"  [3] Messages chat.db: {probe['chat_db_detail']} ({probe['chat_db_path']})"
        )
        output_fn(
            f"  [4] iCTRL CLI: {probe['ictrl_bin'] or 'not found on PATH'}"
        )

        default_mode = (mode or ("icloud" if probe["icloud_exists"] else "folder")).lower()
        chosen_mode = _prompt("Delivery mode (icloud/folder/git)", default_mode, input_fn).lower()
        chosen_events_dir = ""
        chosen_remote = ""
        chosen_branch = branch or "main"

        if chosen_mode in ("icloud", "folder"):
            default_dir = events_dir or (
                str(probe["icloud_dir"] / "events") if chosen_mode == "icloud" else str(Path.cwd() / "events")
            )
            chosen_events_dir = _prompt("Events directory", default_dir, input_fn)
        elif chosen_mode == "git":
            chosen_remote = _prompt("Git remote URL", remote_url or "", input_fn)
            chosen_branch = _prompt("Git branch", chosen_branch, input_fn)

        if chosen_mode == "icloud" and probe["swift_appender"] is None and sys.platform == "darwin":
            if _prompt_yes_no("Build macOS kinako-event-append coordinator now?", True, input_fn):
                built = find_swift_appender(build_if_missing=True)
                if built is not None:
                    output_fn(f"  Built kinako-event-append: {built}")
                else:
                    output_fn("  Warning: failed to build kinako-event-append automatically.")

        entries = []
        if _prompt_yes_no("Enable Mac Messages bank SMS collector (bank_sms)?", probe["chat_db_ok"], input_fn):
            cname = _prompt("Bank SMS collector name", "mac-chatdb", input_fn)
            validate_collector_name(cname)
            rules: List[Dict[str, Any]] = []
            rule_idx = 1
            while True:
                built_rule = _build_bank_sms_rule_interactive(rule_idx, input_fn=input_fn, output_fn=output_fn)
                if built_rule is not None:
                    rules.append(built_rule)
                    rule_idx += 1
                if not _prompt_yes_no("Add another bank SMS rule?", False, input_fn):
                    break
            if rules:
                entries.append(
                    CollectorEntry(
                        name=cname,
                        type="bank_sms",
                        enabled=True,
                        options={
                            "chat_db_path": str(probe["chat_db_path"]),
                            "watermark_path": f"~/.local/state/kinako-collectors/{cname}.watermark.json",
                            "rules": rules,
                        },
                    )
                )

        if _prompt_yes_no("Enable WeChat / Alipay iCTRL phone collector (ictrl_phone)?", probe["ictrl_bin"] is not None, input_fn):
            cname = _prompt("iCTRL collector name", "mac-ictrl", input_fn)
            validate_collector_name(cname)
            apps_raw = _prompt("Apps to collect (comma-separated: wechat,alipay)", "wechat,alipay", input_fn)
            apps = [a.strip().lower() for a in apps_raw.split(",") if a.strip()] or ["wechat", "alipay"]
            cmd_raw = _prompt("iCTRL command", probe["ictrl_bin"] or "ictrl", input_fn)
            cmd_tokens = shlex.split(cmd_raw) or ["ictrl"]
            ictrl_opts: Dict[str, Any] = {
                "command": cmd_tokens,
                "apps": apps,
                "pages": 3,
            }
            if any("ictrl_rpc.py" in tok for tok in cmd_tokens) and not any(
                tok == "--host" or tok.startswith("--host=") for tok in cmd_tokens
            ):
                ictrl_opts["nearby_id"] = "auto"
            entries.append(
                CollectorEntry(
                    name=cname,
                    type="ictrl_phone",
                    enabled=True,
                    options=ictrl_opts,
                )
            )

        if not entries:
            csv_presets = "/".join(get_csv_preset_names())
            preset = _prompt(f"No live Mac collectors chosen. Starter CSV preset ({csv_presets})", "wise", input_fn)
            entries.append(
                CollectorEntry(
                    name="local-csv",
                    type="csv_bridge",
                    enabled=True,
                    options={
                        "csv_path": "./statement.csv",
                        "mapping": {"preset": preset},
                    },
                )
            )

        should_install = (
            install_launchd
            or (
                sys.platform == "darwin"
                and _prompt_yes_no("Install background macOS launchd schedule now (every 15 min)?", False, input_fn)
            )
        )

    delivery = DeliveryConfig(
        mode=chosen_mode,
        events_dir=chosen_events_dir if chosen_mode in ("icloud", "folder") else "",
        remote_url=chosen_remote if chosen_mode == "git" else "",
        branch=chosen_branch if chosen_mode == "git" else "main",
    )
    config = CollectorConfig(version=CONFIG_VERSION, delivery=delivery, collectors=tuple(entries))
    save_config(cfg_path, config)
    output_fn(f"Saved config (0600): {cfg_path}")

    if should_install:
        installer = service_installer or install_service
        info = installer(
            config_path=cfg_path,
            label=DEFAULT_SERVICE_LABEL,
            interval_seconds=interval_seconds,
        )
        output_fn(f"Installed launchd service: {info['label']} ({info['plist_path']})")

    output_fn(f"Next: run `kinako-collect doctor --config {cfg_path}` and `kinako-collect run --dry-run`.")
    return 0


def _non_interactive_entry(ctype: str, cname: str, chat_db_path: Path) -> CollectorEntry:
    validate_collector_name(cname)
    if ctype == "bank_sms":
        return CollectorEntry(
            name=cname,
            type="bank_sms",
            enabled=True,
            options={
                "chat_db_path": str(chat_db_path),
                "watermark_path": f"~/.local/state/kinako-collectors/{cname}.watermark.json",
                "rules": [get_sms_rule_preset("cn_card_generic")],
            },
        )
    if ctype == "ictrl_phone":
        return CollectorEntry(
            name=cname,
            type="ictrl_phone",
            enabled=True,
            options={"command": ["ictrl"], "apps": ["wechat", "alipay"], "pages": 3},
        )
    if ctype == "simplefin":
        return CollectorEntry(
            name=cname,
            type="simplefin",
            enabled=True,
            options={"access_url_env": "SIMPLEFIN_ACCESS_URL", "channel_prefix": "simplefin-", "skip_pending": True},
        )
    if ctype == "enable_banking":
        return CollectorEntry(
            name=cname,
            type="enable_banking",
            enabled=True,
            options={"channel": "bank-eu", "payload_path": "./enable-banking-export.json", "include_pending": False},
        )
    if ctype == "csv_bridge":
        return CollectorEntry(
            name=cname,
            type="csv_bridge",
            enabled=True,
            options={"csv_path": "./statement.csv", "mapping": {"preset": "wise"}},
        )
    raise ConfigError(f"Unsupported collector type: {ctype!r}")


def run_init_wizard(
    args: Any,
    *,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
) -> int:
    """Single-collector `kinako-collect init` flow preserving concise CLI flags."""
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
        mode = _prompt("Delivery mode (icloud/folder/git)", default_mode, input_fn).lower()
        events_dir = ""
        remote_url = ""
        branch = "main"
        if mode in ("icloud", "folder"):
            default_dir = args.events_dir or (
                str(detected_icloud_events) if mode == "icloud" else str(Path.cwd() / "events")
            )
            events_dir = _prompt("Events directory path", default_dir, input_fn)
        elif mode == "git":
            remote_url = _prompt("Git remote URL", args.remote_url or "", input_fn)
            branch = _prompt("Git branch", args.branch or "main", input_fn)

        collector_type = _prompt(
            "Starter collector type (bank_sms/ictrl_phone/simplefin/enable_banking/csv_bridge)",
            args.collector_type or "bank_sms",
            input_fn,
        )
        default_name = args.collector_name or f"mac-{collector_type.replace('_', '-')}"
        collector_name = _prompt("Collector name", default_name, input_fn)

    validate_collector_name(collector_name)
    delivery = DeliveryConfig(
        mode=mode,
        events_dir=events_dir if mode in ("icloud", "folder") else "",
        remote_url=remote_url if mode == "git" else "",
        branch=branch if mode == "git" else "main",
    )
    entry = _non_interactive_entry(
        collector_type,
        collector_name,
        Path("~/Library/Messages/chat.db"),
    )
    save_config(config_path, CollectorConfig(version=CONFIG_VERSION, delivery=delivery, collectors=(entry,)))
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
