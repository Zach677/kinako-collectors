"""SimpleFIN Bridge collector emitting Event Protocol v1 snapshots and transactions."""

from __future__ import annotations

import base64
import json
import re
import urllib.request
from datetime import datetime, timezone, tzinfo
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from kinako_collectors.protocol import (
    CapturedEvent,
    clean,
    clean_preserving_quotes,
    parse_amount,
    validate_collector_name,
)

JSONFetcher = Callable[[str, Dict[str, str]], Dict[str, Any]]
_SAFE_CHANNEL_RE = re.compile(r"[^a-z0-9_-]+")


class SimpleFINError(RuntimeError):
    """Error raised when SimpleFIN Bridge configuration or fetching fails."""


def _split_access_url(access_url: str) -> Tuple[str, Dict[str, str]]:
    """Extracts Basic auth header from a SimpleFIN Access URL and strips credentials from the URL."""
    parts = urlsplit(access_url.strip())
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise SimpleFINError("Invalid SimpleFIN Access URL.")

    headers: Dict[str, str] = {"Accept": "application/json"}
    if parts.username is not None or parts.password is not None:
        raw_creds = f"{parts.username or ''}:{parts.password or ''}".encode("utf-8")
        token = base64.b64encode(raw_creds).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    host = parts.hostname
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    base_path = parts.path.rstrip("/")
    accounts_path = base_path if base_path.endswith("/accounts") else f"{base_path}/accounts"
    clean_url = urlunsplit((parts.scheme, host, accounts_path, parts.query, ""))
    return clean_url, headers


def _default_json_fetcher(url: str, headers: Dict[str, str], timeout: float = 30.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    parsed = json.loads(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise SimpleFINError("SimpleFIN response must be a JSON object.")
    return parsed


def _epoch_to_civil(epoch_seconds: Any, tz: Optional[tzinfo]) -> str:
    dt = datetime.fromtimestamp(int(epoch_seconds), tz=timezone.utc).astimezone(tz)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _account_channel(
    account_id: str,
    channel_map: Dict[str, str],
    channel_prefix: str,
) -> str:
    mapped = channel_map.get(account_id)
    if mapped:
        return mapped
    slug = _SAFE_CHANNEL_RE.sub("-", account_id.lower()).strip("-") or "account"
    return f"{channel_prefix}{slug}"


def parse_simplefin_payload(
    payload: Dict[str, Any],
    *,
    collector_name: str = "simplefin",
    channel_map: Optional[Dict[str, str]] = None,
    channel_prefix: str = "simplefin-",
    skip_pending: bool = True,
    tz: Optional[tzinfo] = None,
) -> List[CapturedEvent]:
    """Converts a SimpleFIN `/accounts` JSON payload to Event Protocol v1 events."""
    source_file = f"events/{validate_collector_name(collector_name)}.jsonl"
    mapping = channel_map or {}
    events: List[CapturedEvent] = []

    for account in payload.get("accounts") or []:
        if not isinstance(account, dict):
            continue
        account_id = clean(str(account.get("id") or ""))
        if not account_id:
            continue
        channel = _account_channel(account_id, mapping, channel_prefix)
        currency = clean(str(account.get("currency") or "USD")).upper() or "USD"

        raw_balance = account.get("balance")
        balance_date = account.get("balance-date")
        if raw_balance is not None and balance_date is not None:
            balance_str = parse_amount(str(raw_balance), allow_negative=True)
            events.append(
                CapturedEvent(
                    channel=channel,
                    kind="snapshot",
                    time=_epoch_to_civil(balance_date, tz),
                    amount=balance_str,
                    currency=currency,
                    direction="neutral",
                    status="success",
                    source_file=source_file,
                    balance_after=balance_str,
                    complete_day=False,
                )
            )

        for txn in account.get("transactions") or []:
            if not isinstance(txn, dict):
                continue
            if skip_pending and txn.get("pending") is True:
                continue
            txn_id = clean(str(txn.get("id") or ""))
            raw_amt = str(txn.get("amount", ""))
            signed_str = parse_amount(raw_amt, allow_negative=True)
            dec = Decimal(signed_str)
            if dec.is_zero():
                direction = "neutral"
                abs_amount = "0.00"
            elif dec.is_signed():
                direction = "out"
                abs_amount = parse_amount(format(dec.copy_abs(), "f"), allow_negative=False)
            else:
                direction = "in"
                abs_amount = parse_amount(format(dec.copy_abs(), "f"), allow_negative=False)

            raw_ts = txn.get("posted")
            if not raw_ts:
                raw_ts = txn.get("transacted_at")
            if raw_ts is None:
                continue

            merchant = clean_preserving_quotes(
                str(txn.get("payee") or txn.get("description") or "")
            )
            narration = clean_preserving_quotes(
                str(txn.get("memo") or txn.get("description") or "")
            )
            if narration == merchant:
                narration = ""

            events.append(
                CapturedEvent(
                    channel=channel,
                    kind="txn",
                    time=_epoch_to_civil(raw_ts, tz),
                    amount=abs_amount,
                    currency=currency,
                    direction=direction,
                    merchant=merchant,
                    narration=narration,
                    status="success",
                    trade_no=txn_id,
                    source_file=source_file,
                )
            )

    return events


class SimpleFINCollector:
    """SimpleFIN Bridge collector supporting live Access URL fetches or injected fetchers."""

    def __init__(
        self,
        *,
        collector_name: str,
        access_url: str,
        channel_map: Optional[Dict[str, str]] = None,
        channel_prefix: str = "simplefin-",
        skip_pending: bool = True,
        tz: Optional[tzinfo] = None,
        fetcher: Optional[JSONFetcher] = None,
    ) -> None:
        self.collector_name = validate_collector_name(collector_name)
        self.access_url = access_url
        self.channel_map = dict(channel_map or {})
        self.channel_prefix = channel_prefix
        self.skip_pending = skip_pending
        self.tz = tz
        self.fetcher = fetcher or _default_json_fetcher

    def collect(self) -> List[CapturedEvent]:
        clean_url, headers = _split_access_url(self.access_url)
        payload = self.fetcher(clean_url, headers)
        return parse_simplefin_payload(
            payload,
            collector_name=self.collector_name,
            channel_map=self.channel_map,
            channel_prefix=self.channel_prefix,
            skip_pending=self.skip_pending,
            tz=self.tz,
        )
