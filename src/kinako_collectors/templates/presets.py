"""Opt-in starter templates (neutral SMS regexes, CSV presets, launchd, and cron)."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape

from kinako_collectors.collectors.csv_bridge import CSV_PRESETS

_LAUNCHD_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

SMS_RULE_PRESETS: Dict[str, Dict[str, Any]] = {
    "cn_card_generic": {
        "description": "Generic Chinese bank card SMS template (customize sender_contains and channel).",
        "name": "maple-bank-cn-sms",
        "channel": "bank-maple",
        "sender_contains": ["MapleBank", "95000"],
        "currency": "CNY",
        "sms_trade_no_prefix": "sms-",
        "payment_method_template": "Maple Bank Card ({card_tail})",
        "default_direction": "out",
        "body_regex": (
            r"尾号(?P<card_tail>\d{4}).*?"
            r"(?P<month>\d{1,2})月(?P<day>\d{1,2})日\s*(?P<hour>\d{1,2}):(?P<minute>\d{2})"
            r"(?::(?P<second>\d{2}))?.*?"
            r"(?P<direction>消费|支出|扣款|转出|收入|入账|退款|转入)"
            r"(?:人民币|CNY|RMB)?\s*(?P<amount>[0-9,]+(?:\.[0-9]+)?)\s*元?"
            r"(?:.*?(?:商户|对方|在)\s*[:：]?\s*(?P<merchant>[^，。,；;\n]+))?"
            r"(?:.*?(?:余额|可用余额|活期余额)[为是:：]?\s*(?:人民币|CNY|RMB)?\s*"
            r"(?P<balance_after>-?[0-9,]+(?:\.[0-9]+)?)\s*元?)?"
        ),
    },
    "en_card_generic": {
        "description": "Generic English bank card alert template (customize sender_contains and channel).",
        "name": "pine-bank-en-sms",
        "channel": "bank-pine",
        "sender_contains": ["PineBank"],
        "currency": "USD",
        "sms_trade_no_prefix": "sms-",
        "payment_method_template": "Pine Card ({card_tail})",
        "default_direction": "out",
        "body_regex": (
            r"(?i:card\s+ending)\s+(?P<card_tail>\d{4}).*?"
            r"(?P<direction>(?i:spent|charged|paid|debit|credited|refunded|received))\s+"
            r"(?:(?P<currency>[A-Z]{3})\s*)?(?P<sym>[$€£¥￥])?\s*"
            r"(?P<amount>[0-9,]+(?:\.[0-9]+)?)"
            r"(?(sym)|(?(currency)|(?:\s+(?P<currency_suffix>[A-Z]{3})(?=\s|$|[.,;]))?))"
            r"(?:\s+(?i:at)\s+(?P<merchant>[^.,;\n]+))?"
            r"(?:.*?(?i:avail(?:able)?\s*bal(?:ance)?|balance)(?:\s*(?:[:=]|(?i:is))\s*)*"
            r"(?:[A-Z]{3}\s*)?(?:[$€£¥￥]\s*)?(?P<balance_after>-?[0-9,]+(?:\.[0-9]+)?))?"
        ),
    },
}


def get_sms_rule_preset(name: str) -> Dict[str, Any]:
    """Returns a copy of a starter SMS rule dictionary without the description metadata."""
    if name not in SMS_RULE_PRESETS:
        raise KeyError(f"Unknown SMS preset: {name!r}")
    rule = dict(SMS_RULE_PRESETS[name])
    rule.pop("description", None)
    return rule


def get_csv_preset_names() -> List[str]:
    """Returns sorted built-in public CSV preset names."""
    return sorted(CSV_PRESETS.keys())


def render_launchd_plist(
    *,
    executable: str,
    config_path: str,
    label: str = "org.zaxh.kinako.collectors",
    interval_seconds: int = 900,
    collector_name: Optional[str] = None,
    stdout_path: Optional[str] = None,
    stderr_path: Optional[str] = None,
) -> str:
    """Renders a macOS launchd LaunchAgent `.plist` XML document."""
    if interval_seconds < 60:
        raise ValueError("interval_seconds must be at least 60.")
    clean_label = (label or "").strip()
    if not clean_label or ".." in clean_label or "/" in clean_label or "\\" in clean_label or not _LAUNCHD_LABEL_RE.match(clean_label):
        raise ValueError(f"Invalid launchd label: {label!r}")

    args = [executable, "run", "--config", config_path]
    if collector_name:
        args.append(collector_name)

    args_xml = "\n".join(f"        <string>{escape(arg)}</string>" for arg in args)
    out_log = (
        str(Path(stdout_path).expanduser())
        if stdout_path
        else str(Path.home() / "Library" / "Logs" / "kinako-collectors.out.log")
    )
    err_log = (
        str(Path(stderr_path).expanduser())
        if stderr_path
        else str(Path.home() / "Library" / "Logs" / "kinako-collectors.err.log")
    )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>Label</key>\n"
        f"    <string>{escape(clean_label)}</string>\n"
        "    <key>ProgramArguments</key>\n"
        "    <array>\n"
        f"{args_xml}\n"
        "    </array>\n"
        "    <key>StartInterval</key>\n"
        f"    <integer>{int(interval_seconds)}</integer>\n"
        "    <key>RunAtLoad</key>\n"
        "    <false/>\n"
        "    <key>StandardOutPath</key>\n"
        f"    <string>{escape(out_log)}</string>\n"
        "    <key>StandardErrorPath</key>\n"
        f"    <string>{escape(err_log)}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def render_cron_lines(
    *,
    executable: str,
    config_path: str,
    schedule: str = "*/15 * * * *",
    collector_name: Optional[str] = None,
) -> str:
    """Renders a crontab entry invoking `kinako-collect run`."""
    parts = [shlex.quote(executable), "run", "--config", shlex.quote(config_path)]
    if collector_name:
        parts.append(shlex.quote(collector_name))
    cmd = " ".join(parts)
    return f"# Kinako external collectors\n{schedule.strip()} {cmd}\n"
