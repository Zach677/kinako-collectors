"""Enable Banking PSD2 JSON adapter emitting Event Protocol v1 snapshots and transactions."""

from __future__ import annotations

import json
import urllib.request
from datetime import datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kinako_collectors.protocol import (
    CapturedEvent,
    clean,
    clean_preserving_quotes,
    parse_amount,
    parse_timestamp,
    validate_collector_name,
)

JSONFetcher = Callable[[str, Dict[str, str]], Dict[str, Any]]


def _parse_iso_to_civil(raw: str, tz: Optional[tzinfo]) -> str:
    cleaned = clean(raw)
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        return parse_timestamp(cleaned)
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return parse_timestamp(cleaned)
    if dt.tzinfo is not None:
        dt = dt.astimezone(tz)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def parse_enable_banking_payload(
    payload: Dict[str, Any],
    *,
    channel: str,
    collector_name: str = "enable-banking",
    include_pending: bool = False,
    tz: Optional[tzinfo] = None,
) -> List[CapturedEvent]:
    """Converts Enable Banking account balances and transactions JSON to Event Protocol v1."""
    source_file = f"events/{validate_collector_name(collector_name)}.jsonl"
    events: List[CapturedEvent] = []

    for bal in payload.get("balances") or []:
        if not isinstance(bal, dict):
            continue
        amount_obj = bal.get("balance_amount")
        if not isinstance(amount_obj, dict) or amount_obj.get("amount") is None:
            continue
        balance_str = parse_amount(str(amount_obj["amount"]), allow_negative=True)
        currency = clean(str(amount_obj.get("currency") or "EUR")).upper() or "EUR"
        raw_ts = (
            bal.get("last_change_date_time")
            or bal.get("reference_date")
            or payload.get("as_of")
        )
        if not raw_ts:
            continue
        events.append(
            CapturedEvent(
                channel=channel,
                kind="snapshot",
                time=_parse_iso_to_civil(str(raw_ts), tz),
                amount=balance_str,
                currency=currency,
                direction="neutral",
                status="success",
                source_file=source_file,
                balance_after=balance_str,
                complete_day=False,
            )
        )

    for txn in payload.get("transactions") or []:
        if not isinstance(txn, dict):
            continue
        status_raw = clean(str(txn.get("status") or "BOOK")).upper()
        if not include_pending and status_raw in ("PDNG", "PENDING"):
            continue
        amount_obj = txn.get("transaction_amount")
        if not isinstance(amount_obj, dict) or amount_obj.get("amount") is None:
            continue

        signed_str = parse_amount(str(amount_obj["amount"]), allow_negative=True)
        dec = Decimal(signed_str)
        indicator = clean(str(txn.get("credit_debit_indicator") or "")).upper()
        if indicator == "DBIT":
            direction = "out"
        elif indicator == "CRDT":
            direction = "in"
        elif dec.is_zero():
            direction = "neutral"
        elif dec.is_signed():
            direction = "out"
        else:
            direction = "in"

        abs_amount = parse_amount(format(dec.copy_abs(), "f"), allow_negative=False)
        currency = clean(str(amount_obj.get("currency") or "EUR")).upper() or "EUR"

        raw_ts = txn.get("booking_date") or txn.get("value_date") or txn.get("transaction_date")
        if not raw_ts:
            continue

        trade_no = clean(str(txn.get("entry_reference") or txn.get("transaction_id") or ""))
        creditor = txn.get("creditor") if isinstance(txn.get("creditor"), dict) else {}
        debtor = txn.get("debtor") if isinstance(txn.get("debtor"), dict) else {}
        remittance_raw = txn.get("remittance_information")
        if isinstance(remittance_raw, list):
            remittance = " ".join(clean_preserving_quotes(str(item)) for item in remittance_raw if item)
        elif isinstance(remittance_raw, str):
            remittance = clean_preserving_quotes(remittance_raw)
        else:
            remittance = ""

        counterparty = creditor.get("name") if direction == "out" else debtor.get("name")
        merchant = clean_preserving_quotes(str(counterparty or remittance))
        narration = remittance if remittance != merchant else ""

        events.append(
            CapturedEvent(
                channel=channel,
                kind="txn",
                time=_parse_iso_to_civil(str(raw_ts), tz),
                amount=abs_amount,
                currency=currency,
                direction=direction,
                merchant=merchant,
                narration=narration,
                status="success",
                trade_no=trade_no,
                source_file=source_file,
            )
        )

    return events


def _default_fetcher(url: str, headers: Dict[str, str], timeout: float = 30.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class EnableBankingCollector:
    """Loads Enable Banking PSD2 JSON from a local file or HTTPS endpoint."""

    def __init__(
        self,
        *,
        collector_name: str,
        channel: str,
        payload_path: Optional[Path] = None,
        endpoint_url: Optional[str] = None,
        bearer_token: Optional[str] = None,
        include_pending: bool = False,
        tz: Optional[tzinfo] = None,
        fetcher: Optional[JSONFetcher] = None,
    ) -> None:
        self.collector_name = validate_collector_name(collector_name)
        self.channel = channel
        self.payload_path = payload_path
        self.endpoint_url = endpoint_url
        self.bearer_token = bearer_token
        self.include_pending = include_pending
        self.tz = tz
        self.fetcher = fetcher or _default_fetcher

    def collect(self) -> List[CapturedEvent]:
        if self.payload_path is not None:
            payload = json.loads(self.payload_path.read_text(encoding="utf-8"))
        elif self.endpoint_url:
            headers = {"Accept": "application/json"}
            if self.bearer_token:
                headers["Authorization"] = f"Bearer {self.bearer_token}"
            payload = self.fetcher(self.endpoint_url, headers)
        else:
            raise ValueError("EnableBankingCollector requires either payload_path or endpoint_url.")

        return parse_enable_banking_payload(
            payload,
            channel=self.channel,
            collector_name=self.collector_name,
            include_pending=self.include_pending,
            tz=self.tz,
        )
