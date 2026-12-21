"""macOS Messages `chat.db` bank SMS collector with atomic SQLite snapshot and watermark tracking."""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from kinako_collectors.protocol import (
    CapturedEvent,
    clean,
    clean_preserving_quotes,
    make_sms_trade_no,
    parse_amount,
    parse_direction,
    parse_timestamp,
    validate_collector_name,
)

APPLE_EPOCH_UNIX = 978307200
_NS_THRESHOLD = 1_000_000_000_000
_DEFAULT_IN_CUES = ("收入", "入账", "退款", "转入", "收款", "credit", "deposit", "refund", "received")
_DEFAULT_OUT_CUES = ("支出", "消费", "扣款", "转出", "付款", "支付", "debit", "spent", "charged", "paid")
_ISO_OR_SLASH_TS_RE = re.compile(
    r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?"
)
_CJK_FULL_TS_RE = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：时](\d{2})(?:[:：分](\d{2})秒?)?"
)
_CJK_YEARLESS_TS_RE = re.compile(
    r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：时](\d{2})(?:[:：分](\d{2})秒?)?"
)
_ISO_CURRENCY_RE = re.compile(r"^[A-Za-z]{3,5}$")


class BankSMSError(RuntimeError):
    """Error raised when reading or copying `chat.db` fails safely."""


@dataclass(frozen=True)
class ChatMessage:
    """Single message row extracted from a `chat.db` snapshot."""

    rowid: int
    date_raw: int
    sender: str
    body: str


@dataclass(frozen=True)
class BankSMSRule:
    """Declarative rule mapping a bank SMS pattern to Event Protocol v1 fields."""

    name: str
    channel: str
    body_regex: str
    sender_contains: Tuple[str, ...] = field(default_factory=tuple)
    currency: str = "CNY"
    sms_trade_no_prefix: str = "sms-"
    payment_method_template: str = ""
    default_direction: str = "out"
    in_cues: Tuple[str, ...] = _DEFAULT_IN_CUES
    out_cues: Tuple[str, ...] = _DEFAULT_OUT_CUES

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BankSMSRule":
        return cls(
            name=str(data["name"]),
            channel=str(data["channel"]),
            body_regex=str(data["body_regex"]),
            sender_contains=tuple(str(item) for item in data.get("sender_contains", [])),
            currency=str(data.get("currency", "CNY")),
            sms_trade_no_prefix=str(data.get("sms_trade_no_prefix", "sms-")),
            payment_method_template=str(data.get("payment_method_template", "")),
            default_direction=str(data.get("default_direction", "out")),
            in_cues=tuple(str(item) for item in data.get("in_cues", _DEFAULT_IN_CUES)),
            out_cues=tuple(str(item) for item in data.get("out_cues", _DEFAULT_OUT_CUES)),
        )


def decode_attributed_body(blob: Optional[bytes]) -> Optional[str]:
    """Decodes UTF-8 string text from macOS NSArchiver `typedstream` `attributedBody` blobs."""
    if not blob or not isinstance(blob, (bytes, bytearray)):
        return None
    raw = bytes(blob)

    search_positions: List[int] = []
    for marker in (b"NSMutableString", b"NSString"):
        idx = raw.find(marker)
        if idx != -1:
            search_positions.append(idx + len(marker))

    if not search_positions:
        return None

    for start_pos in sorted(search_positions):
        prefix_idx = raw.find(b"\x01+", start_pos)
        if prefix_idx == -1:
            continue
        len_pos = prefix_idx + 2
        if len_pos >= len(raw):
            continue

        lead = raw[len_pos]
        if lead < 0x80:
            byte_len = lead
            text_start = len_pos + 1
        elif lead == 0x81:
            if len_pos + 3 > len(raw):
                continue
            byte_len = int.from_bytes(raw[len_pos + 1 : len_pos + 3], "little")
            text_start = len_pos + 3
        elif lead == 0x82:
            if len_pos + 5 > len(raw):
                continue
            byte_len = int.from_bytes(raw[len_pos + 1 : len_pos + 5], "little")
            text_start = len_pos + 5
        elif lead == 0x83:
            if len_pos + 9 > len(raw):
                continue
            byte_len = int.from_bytes(raw[len_pos + 1 : len_pos + 9], "little")
            text_start = len_pos + 9
        else:
            continue

        text_end = text_start + byte_len
        if byte_len == 0 or text_end > len(raw):
            continue
        try:
            return raw[text_start:text_end].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return None


def apple_date_to_datetime(raw_date: int, *, tz: Optional[tzinfo] = None) -> datetime:
    """Converts an Apple epoch timestamp (nanoseconds or seconds since 2001-01-01Z) to local datetime."""
    if abs(raw_date) > _NS_THRESHOLD:
        seconds = raw_date / 1_000_000_000.0
    else:
        seconds = float(raw_date)
    unix_ts = seconds + APPLE_EPOCH_UNIX
    utc_dt = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
    return utc_dt.astimezone(tz)


def _civil_epoch_seconds(dt: datetime) -> int:
    naive = datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, tzinfo=timezone.utc)
    return int(naive.timestamp())


def resolve_yearless_timestamp(
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
    *,
    reference_dt: datetime,
) -> Optional[str]:
    """Resolves a yearless civil timestamp matching Kinako `ShareCaptureParser` year-boundary rules."""
    max_allowed = _civil_epoch_seconds(reference_dt) + 300
    for offset in range(0, 9):
        year = reference_dt.year - offset
        if year < 1:
            break
        try:
            candidate = datetime(year, month, day, hour, minute, second)
        except ValueError:
            continue
        if _civil_epoch_seconds(candidate) <= max_allowed:
            return candidate.strftime("%Y-%m-%dT%H:%M:%S")
    return None


def _extract_rule_timestamp(
    match: re.Match,
    *,
    reference_dt: datetime,
) -> str:
    groups = match.groupdict()
    raw_time = groups.get("time")
    if raw_time:
        cleaned = clean(raw_time)
        iso_m = _ISO_OR_SLASH_TS_RE.search(cleaned)
        if iso_m:
            return datetime(
                int(iso_m.group(1)),
                int(iso_m.group(2)),
                int(iso_m.group(3)),
                int(iso_m.group(4)),
                int(iso_m.group(5)),
                int(iso_m.group(6) or 0),
            ).strftime("%Y-%m-%dT%H:%M:%S")
        cjk_full = _CJK_FULL_TS_RE.search(cleaned)
        if cjk_full:
            return datetime(
                int(cjk_full.group(1)),
                int(cjk_full.group(2)),
                int(cjk_full.group(3)),
                int(cjk_full.group(4)),
                int(cjk_full.group(5)),
                int(cjk_full.group(6) or 0),
            ).strftime("%Y-%m-%dT%H:%M:%S")
        cjk_yearless = _CJK_YEARLESS_TS_RE.search(cleaned)
        if cjk_yearless:
            resolved = resolve_yearless_timestamp(
                int(cjk_yearless.group(1)),
                int(cjk_yearless.group(2)),
                int(cjk_yearless.group(3)),
                int(cjk_yearless.group(4)),
                int(cjk_yearless.group(5) or 0),
                reference_dt=reference_dt,
            )
            if resolved:
                return resolved
        return parse_timestamp(cleaned)

    if groups.get("month") and groups.get("day"):
        month = int(groups["month"])
        day = int(groups["day"])
        if groups.get("hour") is not None and groups.get("minute") is not None:
            hour = int(groups["hour"])
            minute = int(groups["minute"])
            second = int(groups.get("second") or 0)
        elif (month, day) == (reference_dt.month, reference_dt.day):
            hour, minute, second = reference_dt.hour, reference_dt.minute, reference_dt.second
        else:
            hour, minute, second = 23, 59, 59
        if groups.get("year"):
            return datetime(int(groups["year"]), month, day, hour, minute, second).strftime(
                "%Y-%m-%dT%H:%M:%S"
            )
        resolved = resolve_yearless_timestamp(
            month, day, hour, minute, second, reference_dt=reference_dt
        )
        if resolved:
            return resolved

    return reference_dt.strftime("%Y-%m-%dT%H:%M:%S")


def _detect_rule_direction(rule: BankSMSRule, match: re.Match, body: str) -> str:
    raw_dir = match.groupdict().get("direction")
    if raw_dir:
        lowered = raw_dir.lower()
        if any(cue.lower() in lowered for cue in rule.in_cues):
            return "in"
        if any(cue.lower() in lowered for cue in rule.out_cues):
            return "out"
        parsed = parse_direction(raw_dir)
        if parsed != "neutral":
            return parsed

    lowered_body = body.lower()
    if any(cue.lower() in lowered_body for cue in rule.in_cues):
        return "in"
    if any(cue.lower() in lowered_body for cue in rule.out_cues):
        return "out"
    return rule.default_direction


def _validate_sqlite_file(path: Path, *, required: bool, reject_symlinks: bool) -> None:
    """Validates a SQLite file or WAL/SHM sibling with lstat, rejecting symlinks and non-regular files."""
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        if required:
            raise BankSMSError(f"chat.db not found: {path}") from exc
        return
    except OSError as exc:
        if reject_symlinks and exc.errno == errno.ELOOP:
            raise BankSMSError(f"Refusing symlinked chat.db file: {path}") from exc
        raise BankSMSError(f"Failed to inspect {path}: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        if reject_symlinks:
            raise BankSMSError(f"Refusing symlinked chat.db file: {path}")
        try:
            st = os.stat(path)
        except OSError as exc:
            raise BankSMSError(f"Failed to resolve {path}: {exc}") from exc

    if not stat.S_ISREG(st.st_mode):
        raise BankSMSError(f"Refusing non-regular chat.db file: {path}")


def read_chat_db_messages(
    chat_db_path: Path,
    *,
    after_rowid: int = 0,
    reject_symlinks: bool = True,
) -> List[ChatMessage]:
    """Snapshots `chat.db` atomically via SQLite backup API into memory and reads rows safely."""
    _validate_sqlite_file(chat_db_path, required=True, reject_symlinks=reject_symlinks)
    for suffix in ("-wal", "-shm"):
        _validate_sqlite_file(
            Path(f"{chat_db_path}{suffix}"),
            required=False,
            reject_symlinks=reject_symlinks,
        )

    abs_db_path = os.path.abspath(str(chat_db_path))
    uri = f"file:{quote(abs_db_path)}?mode=ro"

    dst = sqlite3.connect(":memory:")
    try:
        try:
            src = sqlite3.connect(uri, uri=True, timeout=5.0)
        except sqlite3.Error as exc:
            raise BankSMSError(f"Failed to open chat.db read-only ({chat_db_path}): {exc}") from exc
        try:
            src.backup(dst)
        except sqlite3.Error as exc:
            raise BankSMSError(f"Failed to snapshot chat.db ({chat_db_path}): {exc}") from exc
        finally:
            src.close()

        dst.execute("PRAGMA query_only = ON;")
        cursor = dst.execute(
            """
            SELECT m.ROWID, m.date, COALESCE(h.id, ''), m.text, m.attributedBody
            FROM message AS m
            LEFT JOIN handle AS h ON m.handle_id = h.ROWID
            WHERE m.ROWID > ?
            ORDER BY m.ROWID ASC
            """,
            (int(after_rowid),),
        )
        messages: List[ChatMessage] = []
        for rowid, raw_date, sender, text, attributed_body in cursor.fetchall():
            body = text if isinstance(text, str) and text.strip() else ""
            if not body and attributed_body is not None:
                decoded = decode_attributed_body(bytes(attributed_body))
                body = decoded or ""
            if not body:
                continue
            messages.append(
                ChatMessage(
                    rowid=int(rowid),
                    date_raw=int(raw_date or 0),
                    sender=str(sender or ""),
                    body=body,
                )
            )
        return messages
    except sqlite3.Error as exc:
        raise BankSMSError(f"Failed to query chat.db snapshot ({chat_db_path}): {exc}") from exc
    finally:
        dst.close()


class WatermarkStore:
    """Atomic 0600 JSON watermark persistence for `chat.db` `last_rowid`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load_last_rowid(self) -> int:
        if not self.path.is_file():
            return 0
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return max(0, int(data.get("last_rowid", 0)))

    def save_last_rowid(self, last_rowid: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "last_rowid": int(last_rowid),
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            sort_keys=True,
            indent=2,
        ) + "\n"
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=str(self.path.parent),
                prefix=f".{self.path.name}.tmp.",
            )
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, str(self.path))
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


@dataclass
class SMSCollectionBatch:
    """Collected SMS events paired with an uncommitted watermark."""

    events: List[CapturedEvent]
    previous_rowid: int
    next_rowid: int
    watermark_store: Optional[WatermarkStore] = None

    def commit_watermark(self) -> None:
        """Persists the new watermark; call only after delivery succeeds."""
        if self.watermark_store is not None and self.next_rowid > self.previous_rowid:
            self.watermark_store.save_last_rowid(self.next_rowid)


class BankSMSCollector:
    """Rule-driven macOS Messages bank SMS collector emitting Event Protocol v1 events."""

    def __init__(
        self,
        *,
        collector_name: str,
        chat_db_path: Path,
        rules: Sequence[BankSMSRule],
        watermark_path: Optional[Path] = None,
        reject_symlinks: bool = True,
        tz: Optional[tzinfo] = None,
    ) -> None:
        self.collector_name = validate_collector_name(collector_name)
        self.chat_db_path = chat_db_path
        self.rules = list(rules)
        self._compiled_rules = [(rule, re.compile(rule.body_regex)) for rule in self.rules]
        self.watermark_store = WatermarkStore(watermark_path) if watermark_path is not None else None
        self.reject_symlinks = reject_symlinks
        self.tz = tz

    def parse_message(self, message: ChatMessage) -> Optional[CapturedEvent]:
        """Applies configured rules in order and returns the first matched CapturedEvent."""
        source_file = f"events/{self.collector_name}.jsonl"
        ref_dt = apple_date_to_datetime(message.date_raw, tz=self.tz)
        sender_lower = message.sender.lower()

        for rule, pattern in self._compiled_rules:
            if rule.sender_contains:
                if not any(token.lower() in sender_lower for token in rule.sender_contains):
                    continue
            match = pattern.search(message.body)
            if not match:
                continue

            groups = match.groupdict()
            raw_amount = groups.get("amount")
            if not raw_amount:
                continue
            amount = parse_amount(raw_amount, allow_negative=False)
            currency = ""
            for candidate in (groups.get("currency"), groups.get("currency_suffix")):
                cleaned_currency = clean(candidate)
                if cleaned_currency and _ISO_CURRENCY_RE.match(cleaned_currency):
                    currency = cleaned_currency.upper()
                    break
            if not currency:
                fallback_currency = clean(rule.currency)
                currency = (
                    fallback_currency.upper()
                    if fallback_currency and _ISO_CURRENCY_RE.match(fallback_currency)
                    else "CNY"
                )
            timestamp = _extract_rule_timestamp(match, reference_dt=ref_dt)
            direction = _detect_rule_direction(rule, match, message.body)

            raw_balance = groups.get("balance_after")
            balance_after = (
                parse_amount(raw_balance, allow_negative=True)
                if raw_balance and clean(raw_balance)
                else None
            )

            card_tail = clean(groups.get("card_tail"))
            resolved_channel = validate_collector_name(
                rule.channel.format(card_tail=card_tail) if "{card_tail}" in rule.channel else rule.channel
            )

            trade_no = clean(groups.get("trade_no"))
            if not trade_no and balance_after is not None:
                trade_no = make_sms_trade_no(
                    channel=resolved_channel,
                    time=timestamp,
                    amount=amount,
                    currency=currency,
                    direction=direction,
                    balance_after=balance_after,
                    prefix=rule.sms_trade_no_prefix,
                )

            payment_method = clean_preserving_quotes(groups.get("payment_method"))
            if not payment_method and rule.payment_method_template:
                payment_method = clean_preserving_quotes(
                    rule.payment_method_template.format(
                        card_tail=card_tail,
                        channel=resolved_channel,
                    )
                )

            merchant = clean_preserving_quotes(groups.get("merchant"))
            narration = clean_preserving_quotes(groups.get("narration"))

            return CapturedEvent(
                channel=resolved_channel,
                kind="txn",
                time=timestamp,
                amount=amount,
                currency=currency,
                direction=direction,
                merchant=merchant,
                narration=narration,
                payment_method=payment_method,
                status="success",
                trade_no=trade_no,
                source_file=source_file,
                balance_after=balance_after,
            )
        return None

    def collect(self) -> SMSCollectionBatch:
        """Reads new messages since the watermark without committing the watermark yet."""
        prev_rowid = self.watermark_store.load_last_rowid() if self.watermark_store else 0
        messages = read_chat_db_messages(
            self.chat_db_path,
            after_rowid=prev_rowid,
            reject_symlinks=self.reject_symlinks,
        )
        events: List[CapturedEvent] = []
        max_rowid = prev_rowid
        for msg in messages:
            if msg.rowid > max_rowid:
                max_rowid = msg.rowid
            event = self.parse_message(msg)
            if event is not None:
                events.append(event)

        return SMSCollectionBatch(
            events=events,
            previous_rowid=prev_rowid,
            next_rowid=max_rowid,
            watermark_store=self.watermark_store,
        )
