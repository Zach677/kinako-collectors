"""Universal declarative CSV/TSV adapter with multi-encoding decoding and public presets."""

from __future__ import annotations

import codecs
import csv
import io
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.protocol import (
    CapturedEvent,
    EventProtocolError,
    clean,
    clean_preserving_quotes,
    parse_amount,
    parse_direction,
    parse_status,
    parse_timestamp,
    validate_collector_name,
)

DEFAULT_DATE_FORMATS: Tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y",
)


class CSVBridgeError(ValueError):
    """Error raised when a CSV/TSV file cannot be decoded or mapped cleanly."""


class AmbiguousCSVRowError(EventProtocolError):
    """Error raised when multiple CSV rows derive the same fallback ID without distinct trade_no."""


@dataclass(frozen=True)
class CSVMapping:
    """Declarative column and sign mapping for CSV/TSV statements."""

    channel: str
    time_column: str
    amount_column: str = ""
    debit_column: str = ""
    credit_column: str = ""
    currency_column: str = ""
    default_currency: str = "USD"
    direction_column: str = ""
    merchant_column: str = ""
    narration_column: str = ""
    payment_method_column: str = ""
    status_column: str = ""
    trade_no_column: str = ""
    balance_after_column: str = ""
    sign_convention: str = "negative_is_out"
    delimiter: str = "auto"
    encoding: str = "auto"
    skip_rows: int = 0
    date_formats: Tuple[str, ...] = field(default_factory=lambda: DEFAULT_DATE_FORMATS)
    skip_statuses: Tuple[str, ...] = ("pending", "reverted", "declined", "failed")
    allow_duplicate_fallback_ids: bool = False

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CSVMapping":
        preset_name = data.get("preset")
        base: Dict[str, Any] = {}
        if preset_name:
            if preset_name not in CSV_PRESETS:
                raise CSVBridgeError(f"Unknown CSV preset: {preset_name!r}")
            preset = CSV_PRESETS[preset_name]
            base = {
                "channel": preset.channel,
                "time_column": preset.time_column,
                "amount_column": preset.amount_column,
                "debit_column": preset.debit_column,
                "credit_column": preset.credit_column,
                "currency_column": preset.currency_column,
                "default_currency": preset.default_currency,
                "direction_column": preset.direction_column,
                "merchant_column": preset.merchant_column,
                "narration_column": preset.narration_column,
                "payment_method_column": preset.payment_method_column,
                "status_column": preset.status_column,
                "trade_no_column": preset.trade_no_column,
                "balance_after_column": preset.balance_after_column,
                "sign_convention": preset.sign_convention,
                "delimiter": preset.delimiter,
                "encoding": preset.encoding,
                "skip_rows": preset.skip_rows,
                "date_formats": preset.date_formats,
                "skip_statuses": preset.skip_statuses,
                "allow_duplicate_fallback_ids": preset.allow_duplicate_fallback_ids,
            }
        merged = dict(base)
        for key, value in data.items():
            if key == "preset":
                continue
            if key in ("date_formats", "skip_statuses") and isinstance(value, list):
                merged[key] = tuple(str(item) for item in value)
            else:
                merged[key] = value
        return cls(**merged)


CSV_PRESETS: Dict[str, CSVMapping] = {
    "apple_card": CSVMapping(
        channel="apple-card",
        time_column="Transaction Date",
        amount_column="Amount (USD)",
        default_currency="USD",
        merchant_column="Merchant",
        narration_column="Description",
        payment_method_column="Purchased By",
        status_column="Type",
        sign_convention="positive_is_out",
    ),
    "chase": CSVMapping(
        channel="chase",
        time_column="Transaction Date",
        amount_column="Amount",
        default_currency="USD",
        merchant_column="Description",
        narration_column="Memo",
        status_column="Type",
        sign_convention="negative_is_out",
    ),
    "wise": CSVMapping(
        channel="wise",
        time_column="Date Time",
        amount_column="Amount",
        currency_column="Currency",
        default_currency="USD",
        merchant_column="Merchant",
        narration_column="Description",
        trade_no_column="TransferWise ID",
        balance_after_column="Running Balance",
        sign_convention="negative_is_out",
    ),
    "revolut": CSVMapping(
        channel="revolut",
        time_column="Completed Date",
        amount_column="Amount",
        currency_column="Currency",
        default_currency="EUR",
        merchant_column="Description",
        payment_method_column="Product",
        status_column="State",
        balance_after_column="Balance",
        sign_convention="negative_is_out",
    ),
}


def decode_csv_bytes(data: bytes, encoding: str = "auto") -> str:
    """Decodes raw CSV/TSV bytes supporting UTF-8, UTF-8-BOM, UTF-16, and GB18030."""
    if encoding != "auto":
        return data.decode(encoding)

    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig")
    if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
        return data.decode("utf-16")

    for candidate in ("utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(candidate)
        except UnicodeDecodeError:
            continue
    raise CSVBridgeError("Unable to decode CSV bytes as UTF-8, UTF-16, or GB18030.")


def _parse_csv_timestamp(raw: str, formats: Sequence[str], tz: Optional[tzinfo]) -> str:
    cleaned = clean(raw)
    if not cleaned:
        raise CSVBridgeError("Empty timestamp value in CSV row.")

    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone(tz)
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        pass

    for fmt in formats:
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue

    return parse_timestamp(cleaned)


def _detect_delimiter(sample_line: str, configured: str) -> str:
    if configured != "auto":
        return "\t" if configured in ("tab", "\\t", "\t") else configured
    if sample_line.count("\t") > sample_line.count(","):
        return "\t"
    return ","


def _parse_row_amount_and_direction(
    row: Dict[str, str],
    mapping: CSVMapping,
) -> Optional[Tuple[str, str]]:
    if mapping.debit_column or mapping.credit_column:
        debit_raw = clean(row.get(mapping.debit_column, "")) if mapping.debit_column else ""
        credit_raw = clean(row.get(mapping.credit_column, "")) if mapping.credit_column else ""
        if debit_raw:
            debit_dec = Decimal(parse_amount(debit_raw, allow_negative=True))
            if not debit_dec.is_zero():
                return parse_amount(format(debit_dec.copy_abs(), "f"), allow_negative=False), "out"
        if credit_raw:
            credit_dec = Decimal(parse_amount(credit_raw, allow_negative=True))
            if not credit_dec.is_zero():
                return parse_amount(format(credit_dec.copy_abs(), "f"), allow_negative=False), "in"
        return None

    raw_amount = row.get(mapping.amount_column, "")
    if not clean(raw_amount):
        return None
    signed_str = parse_amount(raw_amount, allow_negative=True)
    dec = Decimal(signed_str)
    abs_amount = parse_amount(format(dec.copy_abs(), "f"), allow_negative=False)

    if mapping.direction_column:
        explicit = parse_direction(row.get(mapping.direction_column, ""))
        if explicit != "neutral":
            return abs_amount, explicit

    if dec.is_zero():
        return "0.00", "neutral"
    if mapping.sign_convention == "positive_is_out":
        return abs_amount, ("in" if dec.is_signed() else "out")
    if mapping.sign_convention == "negative_is_out":
        return abs_amount, ("out" if dec.is_signed() else "in")
    raise CSVBridgeError(f"Unsupported sign_convention: {mapping.sign_convention!r}")


class CSVBridgeCollector:
    """Declarative CSV/TSV file collector emitting Event Protocol v1 transactions."""

    def __init__(
        self,
        *,
        collector_name: str,
        csv_path: Path,
        mapping: CSVMapping,
        tz: Optional[tzinfo] = None,
        allow_duplicate_fallback_ids: Optional[bool] = None,
    ) -> None:
        self.collector_name = validate_collector_name(collector_name)
        self.csv_path = csv_path
        self.mapping = mapping
        self.tz = tz
        if allow_duplicate_fallback_ids is None:
            self.allow_duplicate_fallback_ids = bool(mapping.allow_duplicate_fallback_ids)
        else:
            self.allow_duplicate_fallback_ids = bool(allow_duplicate_fallback_ids)

    def collect_bytes(self, raw_bytes: bytes) -> List[CapturedEvent]:
        text = decode_csv_bytes(raw_bytes, encoding=self.mapping.encoding)
        lines = text.splitlines()
        if self.mapping.skip_rows > 0:
            lines = lines[self.mapping.skip_rows :]
        if not lines:
            return []

        delimiter = _detect_delimiter(lines[0], self.mapping.delimiter)
        reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter)
        source_file = f"events/{self.collector_name}.jsonl"
        skip_set = {s.lower() for s in self.mapping.skip_statuses}
        events: List[CapturedEvent] = []
        seen_fallback_ids: Dict[str, int] = {}

        for row_number, row in enumerate(reader, start=2):
            if not row:
                continue
            normalized_row = {
                (k.strip() if isinstance(k, str) else ""): (v if isinstance(v, str) else "")
                for k, v in row.items()
            }
            raw_time = normalized_row.get(self.mapping.time_column, "")
            if not clean(raw_time):
                continue

            status_raw = (
                normalized_row.get(self.mapping.status_column, "")
                if self.mapping.status_column
                else ""
            )
            if clean(status_raw).lower() in skip_set:
                continue

            amt_pair = _parse_row_amount_and_direction(normalized_row, self.mapping)
            if amt_pair is None:
                continue
            amount, direction = amt_pair

            timestamp = _parse_csv_timestamp(raw_time, self.mapping.date_formats, self.tz)
            currency = (
                clean(normalized_row.get(self.mapping.currency_column, "")).upper()
                if self.mapping.currency_column
                else ""
            ) or self.mapping.default_currency.upper()

            merchant = (
                clean_preserving_quotes(normalized_row.get(self.mapping.merchant_column, ""))
                if self.mapping.merchant_column
                else ""
            )
            narration = (
                clean_preserving_quotes(normalized_row.get(self.mapping.narration_column, ""))
                if self.mapping.narration_column
                else ""
            )
            if not merchant and narration:
                merchant, narration = narration, ""
            elif narration == merchant:
                narration = ""

            payment_method = (
                clean_preserving_quotes(normalized_row.get(self.mapping.payment_method_column, ""))
                if self.mapping.payment_method_column
                else ""
            )
            trade_no = (
                clean(normalized_row.get(self.mapping.trade_no_column, ""))
                if self.mapping.trade_no_column
                else ""
            )
            bal_raw = (
                normalized_row.get(self.mapping.balance_after_column, "")
                if self.mapping.balance_after_column
                else ""
            )
            balance_after = (
                parse_amount(bal_raw, allow_negative=True) if clean(bal_raw) else None
            )

            # Treat statement Type values like "Purchase"/"Payment"/"Sale" as successful posted txns
            # unless parse_status identifies closed/failed/refunded.
            parsed_status = parse_status(status_raw) if clean(status_raw) else "success"
            if parsed_status not in ("success", "closed", "failed", "refunded"):
                parsed_status = "success"

            event = CapturedEvent(
                channel=self.mapping.channel,
                kind="txn",
                time=timestamp,
                amount=amount,
                currency=currency,
                direction=direction,
                merchant=merchant,
                narration=narration,
                payment_method=payment_method,
                status=parsed_status,
                trade_no=trade_no,
                source_file=source_file,
                balance_after=balance_after,
            )
            if not event.trade_no:
                previous_row = seen_fallback_ids.get(event.id)
                if previous_row is not None and not self.allow_duplicate_fallback_ids:
                    raise AmbiguousCSVRowError(
                        f"Duplicate derived fallback ID {event.id!r} at CSV rows {previous_row} "
                        f"and {row_number} without distinct trade_no; configure trade_no_column "
                        "or set allow_duplicate_fallback_ids=True."
                    )
                seen_fallback_ids.setdefault(event.id, row_number)
            events.append(event)

        return events

    def collect(self) -> List[CapturedEvent]:
        return self.collect_bytes(self.csv_path.read_bytes())
