"""Kinako Event Protocol v1 codec and normalization utilities (Python 3.9+ stdlib)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

CURRENT_SCHEMA_VERSION = 1

_BLANK_VALUES: Set[str] = {"", "/", "-", "nan", "none", "null", "\\"}
_TIMESTAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?$"
)
_AMOUNT_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
_COLLECTOR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_CLOSED_STATUS_TOKENS = ("交易关闭", "已关闭", "关闭", "失败", "未支付")
_REFUND_STATUS_TOKENS = ("已全额退款", "已退款", "退款成功", "退款完成", "退款已完成", "部分退款")
_SUCCESS_STATUS_TOKENS = (
    "支付成功",
    "交易成功",
    "交易完成",
    "充值完成",
    "已完成",
    "已转账",
    "对方已收钱",
    "已存入零钱",
    "已收钱",
    "已到账",
    "成功",
)


class EventProtocolError(ValueError):
    """Error raised when an Event Protocol v1 payload or field is invalid."""


class NegativeTransactionAmountError(EventProtocolError):
    """Error raised when a transaction event specifies a negative amount."""


@dataclass(frozen=True)
class LineError:
    """1-based line decode failure inside a JSONL stream."""

    line: int
    error: str


def validate_collector_name(name: str) -> str:
    """Validates a collector file identifier (`events/<collector>.jsonl`)."""
    if not isinstance(name, str) or not _COLLECTOR_NAME_RE.match(name):
        raise EventProtocolError(
            f"Invalid collector name {name!r}; expected ASCII [a-z0-9][a-z0-9_-]*"
        )
    return name


def clean(raw: Optional[str]) -> str:
    """Trims whitespace, tabs, and surrounding quotes; maps blank sentinels to empty string."""
    if raw is None:
        return ""
    start = 0
    end = len(raw)
    while start < end and (raw[start].isspace() or raw[start] in ('"', "'", "\t")):
        start += 1
    while end > start and (raw[end - 1].isspace() or raw[end - 1] in ('"', "'", "\t")):
        end -= 1
    text = raw[start:end]
    if text.lower() in _BLANK_VALUES:
        return ""
    return text


def clean_preserving_quotes(raw: Optional[str]) -> str:
    """Trims leading/trailing Unicode whitespace and maps blank sentinels without stripping quotes."""
    if raw is None:
        return ""
    start = 0
    end = len(raw)
    while start < end and (raw[start].isspace() or raw[start] == "\t"):
        start += 1
    while end > start and (raw[end - 1].isspace() or raw[end - 1] == "\t"):
        end -= 1
    text = raw[start:end]
    if text.lower() in _BLANK_VALUES:
        return ""
    return text


def strip_whitespace(text: str) -> str:
    """Removes all Unicode whitespace characters from text."""
    return "".join(ch for ch in text if not ch.isspace())


def parse_timestamp(raw: str) -> str:
    """Parses civil local timestamp to canonical `YYYY-MM-DDTHH:MM:SS` with strict date validation."""
    text = clean(raw)
    match = _TIMESTAMP_RE.match(text)
    if not match:
        raise EventProtocolError(f"Invalid timestamp: {raw!r}")
    year = int(match.group(1))
    month = int(match.group(2))
    day = int(match.group(3))
    hour = int(match.group(4)) if match.group(4) is not None else 0
    minute = int(match.group(5)) if match.group(5) is not None else 0
    second = int(match.group(6)) if match.group(6) is not None else 0
    if not (1 <= year <= 9999):
        raise EventProtocolError(f"Invalid timestamp year: {raw!r}")
    try:
        dt = datetime(year, month, day, hour, minute, second)
    except ValueError as exc:
        raise EventProtocolError(f"Invalid calendar timestamp: {raw!r}") from exc
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def canonical_amount(value: Union[Decimal, str, int]) -> str:
    """Formats an exact decimal with >= 2 fractional digits, trimming extra zeros and avoiding `-0.00`."""
    if isinstance(value, bool):
        raise EventProtocolError(f"Invalid boolean amount: {value!r}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise EventProtocolError(f"Invalid decimal amount: {value!r}") from exc
    if not dec.is_finite():
        raise EventProtocolError(f"Non-finite amount: {value!r}")
    if dec.is_zero():
        return "0.00"
    sign = "-" if dec.is_signed() else ""
    abs_dec = dec.copy_abs()
    text = format(abs_dec, "f")
    if "." in text:
        whole, frac = text.split(".", 1)
        while len(frac) > 2 and frac.endswith("0"):
            frac = frac[:-1]
        while len(frac) < 2:
            frac += "0"
        return f"{sign}{whole}.{frac}"
    return f"{sign}{text}.00"


def parse_amount(raw: Optional[str], *, allow_negative: bool = False) -> str:
    """Parses a monetary string into canonical exact decimal form."""
    cleaned = clean(raw)
    stripped = strip_whitespace(
        cleaned.replace(",", "").replace("¥", "").replace("￥", "").replace("$", "")
    )
    if not stripped or not _AMOUNT_RE.match(stripped):
        raise EventProtocolError(f"Invalid amount: {raw!r}")
    normalized = stripped[1:] if stripped.startswith("+") else stripped
    try:
        dec = Decimal(normalized)
    except InvalidOperation as exc:
        raise EventProtocolError(f"Invalid amount: {raw!r}") from exc
    if not dec.is_finite():
        raise EventProtocolError(f"Non-finite amount: {raw!r}")
    if not allow_negative and dec.is_signed() and not dec.is_zero():
        raise NegativeTransactionAmountError(f"Negative transaction amount: {raw!r}")
    return canonical_amount(dec)


def parse_direction(raw: Optional[str]) -> str:
    """Parses direction text into `out`, `in`, or `neutral`."""
    text = clean(raw)
    lowered = text.lower()
    if text in ("支出", "出") or lowered in ("out", "debit"):
        return "out"
    if text in ("收入", "入") or lowered in ("in", "credit") or ("退" in text and "收" in text):
        return "in"
    return "neutral"


def parse_status(raw: Optional[str]) -> str:
    """Parses status text into `success`, `closed`, `failed`, `refunded`, or custom status."""
    text = clean(raw)
    lowered = text.lower()
    if not text or lowered == "success":
        return "success"
    if lowered in ("closed", "failed", "refunded"):
        return lowered
    if any(token in text for token in _CLOSED_STATUS_TOKENS):
        return "failed" if ("失败" in text or "未支付" in text) else "closed"
    if any(token in text for token in _REFUND_STATUS_TOKENS):
        return "refunded"
    if any(token in text for token in _SUCCESS_STATUS_TOKENS):
        return "success"
    return text


def make_fingerprint(
    channel: str,
    time: str,
    amount: str,
    direction: str,
    merchant: str,
) -> str:
    """Computes the deterministic cross-source content fingerprint."""
    stripped_merchant = strip_whitespace(merchant)
    normalized_amount = canonical_amount(amount)
    return "|".join((channel, time, normalized_amount, direction, stripped_merchant))


def assign_id(
    channel: str,
    kind: str,
    time: str,
    amount: str,
    direction: str,
    merchant: str = "",
    trade_no: str = "",
    balance_after: Optional[str] = None,
) -> str:
    """Derives the deterministic Event Protocol v1 identifier."""
    normalized_channel = channel if channel else "unknown"
    if kind == "snapshot":
        balance = balance_after if balance_after is not None else amount
        return f"{normalized_channel}:snapshot:{time}:{balance}"
    cleaned_trade_no = clean(trade_no)
    if cleaned_trade_no:
        return f"{normalized_channel}:{cleaned_trade_no}"
    fp = make_fingerprint(
        channel=normalized_channel,
        time=time,
        amount=amount,
        direction=direction,
        merchant=merchant,
    )
    return f"{normalized_channel}:{fp}"


def make_sms_trade_no(
    channel: str,
    time: str,
    amount: str,
    currency: str,
    direction: str,
    balance_after: str,
    prefix: str = "sms-",
) -> str:
    """Computes the bit-for-bit Kinako deterministic SMS `trade_no`."""
    canonical_time = parse_timestamp(time)
    canonical_amt = parse_amount(amount, allow_negative=False)
    canonical_bal = parse_amount(balance_after, allow_negative=True)
    normalized_currency = clean(currency).upper() or "CNY"
    canonical = (
        f"{channel.lower()}|{canonical_time}|{canonical_amt}|"
        f"{normalized_currency}|{direction}|{canonical_bal}"
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}{digest}"


@dataclass
class CapturedEvent:
    """Immutable Event Protocol v1 observation."""

    channel: str
    time: str
    amount: str
    kind: str = "txn"
    currency: str = "CNY"
    direction: str = "out"
    status: str = "success"
    id: str = ""
    alt_ids: Tuple[str, ...] = field(default_factory=tuple)
    listed_at: Optional[str] = None
    merchant: str = ""
    narration: str = ""
    payment_method: str = ""
    trade_no: str = ""
    source_file: str = ""
    source_files: Tuple[str, ...] = field(default_factory=tuple)
    balance_after: Optional[str] = None
    complete_day: Optional[bool] = None
    ingested_at: str = ""

    def __post_init__(self) -> None:
        self.channel = clean(self.channel)
        if not self.channel:
            raise EventProtocolError("Missing required non-empty field 'channel'")
        if self.kind not in ("txn", "snapshot"):
            raise EventProtocolError(f"Invalid event kind: {self.kind!r}")
        self.time = parse_timestamp(self.time)

        currency_clean = clean(self.currency).upper()
        self.currency = currency_clean if currency_clean else "CNY"
        self.source_file = clean_preserving_quotes(self.source_file)
        self.source_files = tuple(
            cleaned for cleaned in (clean_preserving_quotes(s) for s in self.source_files) if cleaned
        )
        self.alt_ids = tuple(
            cleaned for cleaned in (clean_preserving_quotes(s) for s in self.alt_ids) if cleaned
        )
        self.ingested_at = clean_preserving_quotes(self.ingested_at)

        if self.kind == "snapshot":
            raw_balance = self.balance_after if self.balance_after is not None else self.amount
            canonical_bal = parse_amount(raw_balance, allow_negative=True)
            self.balance_after = canonical_bal
            self.amount = canonical_bal
            self.direction = "neutral"
            self.status = "success"
            self.listed_at = None
            self.merchant = ""
            self.narration = ""
            self.payment_method = ""
            self.trade_no = ""
            self.complete_day = False if self.complete_day is None else bool(self.complete_day)
        else:
            self.amount = parse_amount(self.amount, allow_negative=False)
            self.direction = parse_direction(self.direction)
            self.status = parse_status(self.status)
            self.merchant = clean_preserving_quotes(self.merchant)
            self.narration = clean_preserving_quotes(self.narration)
            self.payment_method = clean_preserving_quotes(self.payment_method)
            self.trade_no = clean(self.trade_no)
            if self.balance_after is not None and clean(self.balance_after):
                self.balance_after = parse_amount(self.balance_after, allow_negative=True)
            else:
                self.balance_after = None
            if self.listed_at is not None and clean(self.listed_at):
                self.listed_at = parse_timestamp(self.listed_at)
            else:
                self.listed_at = None
            if self.complete_day is not None:
                self.complete_day = bool(self.complete_day)

        explicit_id = clean_preserving_quotes(self.id)
        if explicit_id:
            self.id = explicit_id
        else:
            self.id = assign_id(
                channel=self.channel,
                kind=self.kind,
                time=self.time,
                amount=self.amount,
                direction=self.direction,
                merchant=self.merchant,
                trade_no=self.trade_no,
                balance_after=self.balance_after,
            )

    @property
    def all_ids(self) -> Set[str]:
        ids: Set[str] = set()
        if self.id:
            ids.add(self.id)
        ids.update(alt for alt in self.alt_ids if alt)
        return ids

    @property
    def fingerprint(self) -> str:
        return make_fingerprint(
            channel=self.channel,
            time=self.time,
            amount=self.amount,
            direction=self.direction,
            merchant=self.merchant,
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "id": self.id,
            "channel": self.channel,
            "kind": self.kind,
            "time": self.time,
            "amount": self.amount,
            "currency": self.currency,
            "direction": self.direction,
            "status": self.status,
        }
        if self.alt_ids:
            payload["alt_ids"] = list(self.alt_ids)
        if self.listed_at is not None:
            payload["listed_at"] = self.listed_at
        if self.merchant:
            payload["merchant"] = self.merchant
        if self.narration:
            payload["narration"] = self.narration
        if self.payment_method:
            payload["payment_method"] = self.payment_method
        if self.trade_no:
            payload["trade_no"] = self.trade_no
        if self.source_file:
            payload["source_file"] = self.source_file
        if self.source_files:
            payload["source_files"] = list(self.source_files)
        if self.balance_after is not None:
            payload["balance_after"] = self.balance_after
        if self.complete_day is not None:
            payload["complete_day"] = self.complete_day
        if self.ingested_at:
            payload["ingested_at"] = self.ingested_at
        return payload


def split_ascii_lines(data: bytes) -> List[bytes]:
    """Splits UTF-8 bytes strictly on ASCII LF/CRLF/CR so U+2028/U+2029 stay intact."""
    lines: List[bytes] = []
    start = 0
    index = 0
    length = len(data)
    while index < length:
        byte = data[index]
        if byte == 0x0A or byte == 0x0D:
            lines.append(data[start:index])
            if byte == 0x0D and index + 1 < length and data[index + 1] == 0x0A:
                index += 2
            else:
                index += 1
            start = index
        else:
            index += 1
    if start <= length:
        lines.append(data[start:length])
    return lines


def encode_jsonl(events: Sequence[CapturedEvent]) -> bytes:
    """Encodes events as deterministic Event Protocol v1 UTF-8 JSONL (sorted keys, LF only)."""
    parts: List[str] = []
    for event in events:
        line = json.dumps(
            event.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        parts.append(line + "\n")
    return "".join(parts).encode("utf-8")


def encode_json_envelope(events: Sequence[CapturedEvent]) -> bytes:
    """Encodes events as an Event Protocol v1 JSON batch envelope."""
    envelope = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "events": [event.to_dict() for event in events],
    }
    text = json.dumps(
        envelope,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return (text + "\n").encode("utf-8")


def _validate_optional_schema_version(raw: Any) -> None:
    if raw is None:
        return
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise EventProtocolError(f"Invalid schema_version: {raw!r}")
    if raw != CURRENT_SCHEMA_VERSION:
        raise EventProtocolError(f"Unsupported schema_version: {raw}")


def _string_field(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return None
        return str(value)
    return None


def _string_list_field(value: Any) -> Tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    items: List[str] = []
    for item in value:
        text = _string_field(item)
        if text is not None:
            items.append(text)
    return tuple(items)


def _bool_field(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def decode_event_dict(
    obj: Dict[str, Any],
    *,
    default_kind: str = "txn",
    default_source_file: str = "",
) -> CapturedEvent:
    """Decodes one JSON object into a validated CapturedEvent."""
    if not isinstance(obj, dict):
        raise EventProtocolError("Expected JSON object")
    _validate_optional_schema_version(obj.get("schema_version"))

    raw_kind = _string_field(obj.get("kind"))
    kind = raw_kind if raw_kind else default_kind
    if kind not in ("txn", "snapshot"):
        raise EventProtocolError(f"Invalid kind: {kind!r}")

    channel = clean(_string_field(obj.get("channel")))
    if not channel:
        raise EventProtocolError("Missing channel")

    raw_time = _string_field(obj.get("time")) or ""
    source_file = clean_preserving_quotes(_string_field(obj.get("source_file")))
    effective_source_file = source_file if source_file else clean_preserving_quotes(default_source_file)
    source_files = _string_list_field(obj.get("source_files"))
    alt_ids = _string_list_field(obj.get("alt_ids"))
    explicit_id = clean_preserving_quotes(_string_field(obj.get("id")))
    ingested_at = clean_preserving_quotes(_string_field(obj.get("ingested_at")))
    currency = clean(_string_field(obj.get("currency"))).upper() or "CNY"

    if kind == "snapshot":
        raw_balance = _string_field(obj.get("balance_after"))
        if raw_balance is None:
            raw_balance = _string_field(obj.get("amount"))
        if raw_balance is None:
            raise EventProtocolError("Snapshot missing balance_after/amount")
        complete_day = _bool_field(obj.get("complete_day"))
        return CapturedEvent(
            id=explicit_id,
            alt_ids=alt_ids,
            channel=channel,
            kind="snapshot",
            time=raw_time,
            amount=raw_balance,
            currency=currency,
            direction="neutral",
            status="success",
            source_file=effective_source_file,
            source_files=source_files,
            balance_after=raw_balance,
            complete_day=False if complete_day is None else complete_day,
            ingested_at=ingested_at,
        )

    raw_amount = _string_field(obj.get("amount"))
    if raw_amount is None:
        raise EventProtocolError("Missing amount")

    return CapturedEvent(
        id=explicit_id,
        alt_ids=alt_ids,
        channel=channel,
        kind="txn",
        time=raw_time,
        listed_at=_string_field(obj.get("listed_at")),
        amount=raw_amount,
        currency=currency,
        direction=_string_field(obj.get("direction")) or "out",
        merchant=_string_field(obj.get("merchant")) or "",
        narration=_string_field(obj.get("narration")) or "",
        payment_method=_string_field(obj.get("payment_method")) or "",
        status=_string_field(obj.get("status")) or "success",
        trade_no=_string_field(obj.get("trade_no")) or "",
        source_file=effective_source_file,
        source_files=source_files,
        balance_after=_string_field(obj.get("balance_after")),
        complete_day=_bool_field(obj.get("complete_day")),
        ingested_at=ingested_at,
    )


def decode_jsonl(
    data: bytes,
    *,
    default_source_file: str = "",
) -> Tuple[List[CapturedEvent], List[LineError]]:
    """Decodes UTF-8 JSONL stream, returning valid events and 1-based line errors."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [], [LineError(line=1, error=f"Invalid UTF-8: {exc}")]

    events: List[CapturedEvent] = []
    errors: List[LineError] = []
    for idx, line_bytes in enumerate(split_ascii_lines(data), start=1):
        try:
            raw_line = line_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            errors.append(LineError(line=idx, error=f"Invalid UTF-8: {exc}"))
            continue
        trimmed = raw_line.strip()
        if not trimmed:
            continue
        try:
            parsed = json.loads(trimmed)
        except json.JSONDecodeError as exc:
            errors.append(LineError(line=idx, error=f"Invalid JSON: {exc}"))
            continue
        if not isinstance(parsed, dict):
            errors.append(LineError(line=idx, error="Expected JSON object"))
            continue
        try:
            events.append(
                decode_event_dict(parsed, default_kind="txn", default_source_file=default_source_file)
            )
        except EventProtocolError as exc:
            errors.append(LineError(line=idx, error=str(exc)))
    return events, errors


def decode_payload(
    data: bytes,
    *,
    default_source_file: str = "",
) -> List[CapturedEvent]:
    """Decodes a JSON array, single event object, or batch envelope."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EventProtocolError(f"Invalid UTF-8: {exc}") from exc
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EventProtocolError(f"Invalid JSON: {exc}") from exc

    if isinstance(obj, list):
        return [
            decode_event_dict(item, default_kind="txn", default_source_file=default_source_file)
            for item in obj
        ]
    if not isinstance(obj, dict):
        raise EventProtocolError("Invalid JSON payload shape")

    _validate_optional_schema_version(obj.get("schema_version"))
    if "channel" in obj and "time" in obj:
        return [decode_event_dict(obj, default_kind="txn", default_source_file=default_source_file)]

    raw_events = obj.get("events") if "events" in obj else obj.get("rows")
    raw_snapshots = obj.get("snapshots")
    if raw_events is None and raw_snapshots is None:
        raise EventProtocolError("JSON envelope must contain 'events', 'rows', or 'snapshots'")

    results: List[CapturedEvent] = []
    if raw_events is not None:
        if not isinstance(raw_events, list):
            raise EventProtocolError("'events' must be a JSON array")
        for item in raw_events:
            results.append(
                decode_event_dict(item, default_kind="txn", default_source_file=default_source_file)
            )
    if raw_snapshots is not None:
        if not isinstance(raw_snapshots, list):
            raise EventProtocolError("'snapshots' must be a JSON array")
        for item in raw_snapshots:
            results.append(
                decode_event_dict(
                    item, default_kind="snapshot", default_source_file=default_source_file
                )
            )
    return results
