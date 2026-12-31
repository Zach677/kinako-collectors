"""Parsers for structured and raw-text iCTRL WeChat/Alipay bill and balance payloads."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from kinako_collectors.collectors.bank_sms import resolve_yearless_timestamp
from kinako_collectors.collectors.ictrl_details import (
    alipay_list_amount,
    alipay_list_rows,
)
from kinako_collectors.protocol import (
    CapturedEvent,
    clean,
    clean_preserving_quotes,
    parse_amount,
    parse_direction,
    parse_status,
    parse_timestamp,
    validate_collector_name,
)

EMPTY_BILL_MARKERS: Tuple[str, ...] = (
    "暂无账单",
    "暂无交易记录",
    "暂无记录",
    "no transactions",
    "no records",
)

_STRUCTURED_TXN_KEYS = ("transactions", "rows")
_STRUCTURED_WALLET_KEYS = ("wallets", "snapshots")

_FULL_ISO_TS_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?")
_FULL_CJK_TS_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
_YEARLESS_CJK_TS_RE = re.compile(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
_YEARLESS_MD_TS_RE = re.compile(r"(?<!\d)(\d{1,2})[-/](\d{1,2})\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
_OCR_MERGED_AMOUNT_RE = re.compile(r"^(?P<head>.+?)\s*(?P<amt>[+-]?\s*(?:¥|￥)?\s*[0-9,]+\.[0-9]{2})\s*$")
_RELATIVE_DAY_TS_RE = re.compile(r"(今天|昨天)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
_FULL_DATE_ONLY_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")

_WECHAT_A11Y_ROW_RE = re.compile(
    r"^(?P<title>.+?),(?P<month>\d{1,2})月(?P<day>\d{1,2})日(?P<hour>\d{1,2})点(?P<minute>\d{1,2})分,"
    r"(?P<dir>支出|收入|不计收支)?(?P<amount>[0-9,]+(?:\.[0-9]+)?)\s*元(?:,(?P<tail>.*))?$"
)
_VOICEOVER_BALANCE_RE = re.compile(
    r"^(?P<label>零钱通|零钱|余额宝|花呗|余额)\s*[,，:：]?\s*(?P<whole>[0-9,]+)点(?P<d1>\d)\s?(?P<d2>\d)元(?:[,，].*)?$"
)
_SOURCE_TREE_LABEL_RE = re.compile(
    r"(?:label|value):\s*'((?:[^'\\]|\\.)*)'"
)
_DIR_AMOUNT_LINE_RE = re.compile(r"^(?P<dir>支出|收入)\s*(?P<curr>¥|￥)?\s*(?P<num>[0-9,]+(?:\.[0-9]+)?)\s*元?$")

_ANY_TS_PATTERNS: Tuple[re.Pattern, ...] = (
    _FULL_ISO_TS_RE,
    _FULL_CJK_TS_RE,
    _YEARLESS_CJK_TS_RE,
    _YEARLESS_MD_TS_RE,
    _RELATIVE_DAY_TS_RE,
    _FULL_DATE_ONLY_RE,
)

_SIGNED_AMOUNT_RE = re.compile(
    r"(?<![A-Za-z0-9.])(?P<sign>[+-])\s*(?P<curr>¥|￥|\$|€|£)?\s*"
    r"(?P<num>[0-9,]+(?:\.[0-9]+)?)\s*(?P<curr_after>元|CNY|USD|EUR|GBP|HKD|SGD)?(?![0-9.])"
)
_STANDALONE_AMOUNT_WITH_CURR_RE = re.compile(
    r"^(?:(?P<sign>[+-])?\s*(?P<curr>¥|￥|\$|€|£|CNY|USD|EUR|GBP|HKD|SGD)\s*"
    r"(?P<num>[+-]?[0-9,]+(?:\.[0-9]+)?)\s*(?:元)?|"
    r"(?P<num2>[+-]?[0-9,]+(?:\.[0-9]+)?)\s*(?P<curr2>元|CNY|USD|EUR|GBP|HKD|SGD))$"
)
_STANDALONE_PLAIN_AMOUNT_RE = re.compile(r"^(?P<num>[+-]?[0-9,]+(?:\.[0-9]+)?)$")

_BALANCE_LABELS: Tuple[Tuple[str, Optional[str]], ...] = (
    ("零钱通", "wechat-lingqiantong"),
    ("零钱", "wechat-wallet"),
    ("余额宝", "alipay-yuebao"),
    ("花呗", "alipay-huabei"),
    ("余额", None),
    ("available balance", None),
    ("balance", None),
)
_SINGLE_LINE_BALANCE_RE = re.compile(
    r"^(?P<label>零钱通|零钱|余额宝|花呗|余额|Available\s+Balance|Balance)"
    r"\s*[:：]?\s*(?P<sign>[+-])?\s*(?P<curr>¥|￥|\$|€|£|CNY|USD|EUR|GBP|HKD|SGD)?\s*"
    r"(?P<num>[+-]?[0-9,]+(?:\.[0-9]+)?)\s*(?P<curr_after>元|CNY|USD|EUR|GBP|HKD|SGD)?$",
    re.IGNORECASE,
)
_TRADE_NO_RE = re.compile(
    r"(?:交易单号|订单号|交易号|流水号|trade_no|order_no)\s*[:：=]?\s*([A-Za-z0-9_-]{3,})",
    re.IGNORECASE,
)
_MONTH_HEADER_RE = re.compile(r"^\d{4}年\d{1,2}月$")

_KNOWN_STATUS_EXACT: Set[str] = {
    "支付成功", "交易成功", "交易完成", "充值完成", "已完成", "已转账", "对方已收钱",
    "已存入零钱", "已收钱", "已到账", "已全额退款", "已退款", "退款成功", "退款完成",
    "退款已完成", "部分退款", "交易关闭", "已关闭", "支付失败", "交易失败", "未支付",
    "success", "closed", "failed", "refunded",
}
_PAYMENT_METHOD_EXACT: Set[str] = {
    "零钱", "零钱通", "余额", "余额宝", "花呗", "亲属卡", "微信零钱", "支付宝余额",
}
_PAYMENT_METHOD_CUES: Tuple[str, ...] = ("银行", "储蓄卡", "信用卡", "借记卡", "Card")
_CHROME_NOISE_EXACT: Set[str] = {
    "账单", "全部账单", "筛选", "统计", "搜索", "本月", "收支分析", "常见问题",
    "全部交易类型", "月账单", "账单明细", "交易记录", "钱包", "服务", "我的", "我",
    "搜索交易记录", "• 搜索交易记录", "全部", "支出", "转账", "退款", "订单",
    "+", "-", "退",
}
_CHROME_NOISE_CONTAINS: Tuple[str, ...] = ("搜索交易记录", "贴纸待领取", "账单统计")
_ALIPAY_CATEGORY_TAGS: Set[str] = {
    "餐饮美食", "䬸饮美食", "投资理财", "日用百货", "交通出行", "服饰装扮",
    "数码电器", "生活服务", "充值缴费", "转账红包", "信用借还", "退款",
}
_CURRENCY_SYMBOL_MAP: Dict[str, str] = {
    "¥": "CNY", "￥": "CNY", "元": "CNY", "$": "USD", "€": "EUR", "£": "GBP",
}


class CollectorBlockedError(RuntimeError):
    """Hard-stop error raised when a CAPTCHA, rate limit, or unsafe/unrecognized screen blocks automation."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"blocked_by={reason}: {message}")
        self.reason = reason
        self.message = message


def _infer_currency(symbol_or_code: Optional[str], default: str = "CNY") -> str:
    if not symbol_or_code:
        return default
    cleaned = symbol_or_code.strip()
    if cleaned in _CURRENCY_SYMBOL_MAP:
        return _CURRENCY_SYMBOL_MAP[cleaned]
    upper = cleaned.upper()
    return upper if upper.isalpha() and 3 <= len(upper) <= 5 else default


def _make_snapshot(
    channel: str, timestamp: str, balance: str, currency: str, source_file: str
) -> CapturedEvent:
    return CapturedEvent(
        channel=channel, kind="snapshot", time=timestamp, amount=balance, currency=currency,
        direction="neutral", status="success", source_file=source_file,
        balance_after=balance, complete_day=False,
    )


def _normalize_bill_time(raw_time: str, reference_dt: datetime) -> str:
    cleaned = clean(raw_time)
    for pat in (_FULL_ISO_TS_RE, _FULL_CJK_TS_RE):
        match = pat.fullmatch(cleaned)
        if match:
            return datetime(
                int(match.group(1)), int(match.group(2)), int(match.group(3)),
                int(match.group(4)), int(match.group(5)), int(match.group(6) or 0),
            ).strftime("%Y-%m-%dT%H:%M:%S")

    date_only = _FULL_DATE_ONLY_RE.fullmatch(cleaned)
    if date_only:
        return datetime(
            int(date_only.group(1)), int(date_only.group(2)), int(date_only.group(3))
        ).strftime("%Y-%m-%dT%H:%M:%S")

    rel = _RELATIVE_DAY_TS_RE.fullmatch(cleaned)
    if rel:
        base_day = reference_dt if rel.group(1) == "今天" else (reference_dt - timedelta(days=1))
        return datetime(
            base_day.year, base_day.month, base_day.day,
            int(rel.group(2)), int(rel.group(3)), int(rel.group(4) or 0),
        ).strftime("%Y-%m-%dT%H:%M:%S")

    for pat in (_YEARLESS_CJK_TS_RE, _YEARLESS_MD_TS_RE):
        match = pat.fullmatch(cleaned)
        if match:
            resolved = resolve_yearless_timestamp(
                int(match.group(1)), int(match.group(2)), int(match.group(3)),
                int(match.group(4)), int(match.group(5) or 0), reference_dt=reference_dt,
            )
            if resolved:
                return resolved

    return parse_timestamp(cleaned)


def _find_timestamp_span(text: str) -> Optional[Tuple[int, int, str]]:
    for pat in _ANY_TS_PATTERNS:
        match = pat.search(text)
        if match:
            return match.start(), match.end(), match.group(0)
    return None


def _is_full_timestamp_line(line: str) -> bool:
    span = _find_timestamp_span(line)
    return span is not None and span[0] == 0 and span[1] == len(line)


def _parse_signed_bill_amount(raw_amount: str, raw_direction: str) -> Tuple[str, str]:
    stripped = clean(raw_amount)
    for token in (",", "¥", "￥", "$", "€", "£"):
        stripped = stripped.replace(token, "")
    stripped = stripped.strip()

    inferred = ""
    if stripped.startswith("-"):
        inferred, stripped = "out", stripped[1:].strip()
    elif stripped.startswith("+"):
        inferred, stripped = "in", stripped[1:].strip()

    amount = parse_amount(stripped, allow_negative=False)
    explicit = parse_direction(raw_direction) if clean(raw_direction) else ""
    direction = explicit if explicit and explicit != "neutral" else (inferred or "out")
    return amount, direction


def _wallet_channel_for_label(label: str, default_wallet_channel: str) -> Optional[str]:
    lowered = label.strip().lower()
    for token, mapped_channel in _BALANCE_LABELS:
        if lowered == token:
            return mapped_channel or default_wallet_channel
    return None


def _is_empty_bill_marker(line: str) -> bool:
    lowered = line.strip().lower()
    return any(marker in lowered for marker in EMPTY_BILL_MARKERS)


def _is_noise_line(line: str) -> bool:
    stripped = line.strip()
    return (
        not stripped
        or stripped in _CHROME_NOISE_EXACT
        or any(tok in stripped for tok in _CHROME_NOISE_CONTAINS)
        or bool(_MONTH_HEADER_RE.match(stripped))
        or ("支出" in stripped and "收入" in stripped)
        or _is_empty_bill_marker(stripped)
    )


def _is_payment_method_line(line: str) -> bool:
    stripped = line.strip()
    return stripped in _PAYMENT_METHOD_EXACT or any(cue in stripped for cue in _PAYMENT_METHOD_CUES)


def _is_status_line(line: str) -> bool:
    stripped = line.strip()
    return stripped in _KNOWN_STATUS_EXACT or stripped.lower() in _KNOWN_STATUS_EXACT


def _extract_text_lines(payload: Dict[str, Any], *, include_elements: bool = False) -> List[str]:
    chunks: List[str] = []

    def _collect(mapping: Dict[str, Any]) -> None:
        raw_text = mapping.get("text")
        if isinstance(raw_text, str) and raw_text.strip():
            chunks.append(raw_text)
        raw_source = mapping.get("source")
        if isinstance(raw_source, str) and raw_source.strip():
            for src_line in raw_source.splitlines():
                labels = _SOURCE_TREE_LABEL_RE.findall(src_line)
                for lbl in labels:
                    unescaped = lbl.replace("\\'", "'").strip()
                    if unescaped:
                        chunks.append(unescaped)
        raw_lines = mapping.get("lines")
        if isinstance(raw_lines, list):
            chunks.extend(item for item in raw_lines if isinstance(item, str) and item.strip())
        for list_key in ("items", "ocr_items"):
            entries = mapping.get(list_key)
            if not isinstance(entries, list):
                continue
            ordered = entries
            if list_key == "ocr_items" and all(isinstance(e, dict) for e in entries):
                ordered = sorted(
                    entries,
                    key=lambda e: (
                        round(float(e.get("center_y", e.get("y", 0.0))) / 14.0),
                        float(e.get("center_x", e.get("x", 0.0))),
                    ),
                )
            for entry in ordered:
                if not isinstance(entry, dict):
                    continue
                val = entry.get("text") or entry.get("label") or entry.get("title")
                if not isinstance(val, str) or not val.strip():
                    continue
                cleaned_val = val.strip()
                if list_key == "ocr_items" and not cleaned_val.startswith(("支出", "收入")):
                    merged = _OCR_MERGED_AMOUNT_RE.match(cleaned_val)
                    if merged and _find_timestamp_span(cleaned_val) is None:
                        head = merged.group("head").strip()
                        amt = merged.group("amt").strip()
                        if head and not _is_noise_line(head):
                            chunks.append(head)
                        chunks.append(amt if amt.startswith(("+", "-")) else f"-{amt}")
                        continue
                chunks.append(cleaned_val)
        if include_elements and isinstance(mapping.get("elements"), list):
            for elem in mapping["elements"]:
                if isinstance(elem, dict):
                    val = elem.get("label") or elem.get("title") or elem.get("text")
                    if isinstance(val, str) and val.strip():
                        chunks.append(val)

    _collect(payload)
    pages = payload.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, str) and page.strip():
                chunks.append(page)
            elif isinstance(page, dict):
                _collect(page)

    return [t for chunk in chunks for t in (raw.strip() for raw in chunk.splitlines()) if t]


def _parse_single_line_txn(
    line: str, default_channel: str, source_file: str, reference_dt: datetime
) -> Optional[CapturedEvent]:
    wx_match = _WECHAT_A11Y_ROW_RE.match(line.strip())
    if wx_match is not None:
        raw_dir = wx_match.group("dir") or ""
        direction = "in" if raw_dir == "收入" else ("neutral" if raw_dir == "不计收支" else "out")
        ts = resolve_yearless_timestamp(
            int(wx_match.group("month")), int(wx_match.group("day")),
            int(wx_match.group("hour")), int(wx_match.group("minute")), 0, reference_dt=reference_dt,
        )
        if ts is None:
            return None
        tail_parts = [p.strip() for p in (wx_match.group("tail") or "").split(",") if p.strip()]
        status = next((parse_status(p) for p in tail_parts if _is_status_line(p)), "success")
        return CapturedEvent(
            channel=default_channel, kind="txn", time=ts,
            amount=parse_amount(wx_match.group("amount"), allow_negative=False),
            currency="CNY", direction=direction,
            merchant=clean_preserving_quotes(wx_match.group("title")),
            status=status, source_file=source_file,
        )

    ts_span = _find_timestamp_span(line)
    if ts_span is None:
        return None
    ts_start, ts_end, raw_ts = ts_span
    without_ts = f"{line[:ts_start]} {line[ts_end:]}".strip()

    amt_match = _SIGNED_AMOUNT_RE.search(without_ts)
    if amt_match is None:
        return None

    direction = "out" if amt_match.group("sign") == "-" else "in"
    currency = _infer_currency(amt_match.group("curr") or amt_match.group("curr_after"))
    try:
        timestamp = _normalize_bill_time(raw_ts, reference_dt)
        amount = parse_amount(amt_match.group("num"), allow_negative=False)
    except ValueError:
        return None

    remainder = f"{without_ts[:amt_match.start()]} {without_ts[amt_match.end():]}".strip()
    trade_no = ""
    trade_match = _TRADE_NO_RE.search(remainder)
    if trade_match:
        trade_no = clean(trade_match.group(1))
        remainder = f"{remainder[:trade_match.start()]} {remainder[trade_match.end():]}".strip()

    raw_tokens = [tok.strip() for tok in re.split(r"[|｜]+", remainder) if tok.strip()]
    if len(raw_tokens) == 1:
        raw_tokens = [tok.strip() for tok in remainder.split() if tok.strip()]

    status = "success"
    payment_method = ""
    merchant_parts: List[str] = []
    for token in raw_tokens:
        if _is_status_line(token):
            status = parse_status(token)
        elif not payment_method and _is_payment_method_line(token):
            payment_method = clean_preserving_quotes(token)
        elif not _is_noise_line(token):
            merchant_parts.append(token)

    return CapturedEvent(
        channel=default_channel, kind="txn", time=timestamp, amount=amount, currency=currency,
        direction=direction, merchant=clean_preserving_quotes(" ".join(merchant_parts)),
        payment_method=payment_method, status=status, trade_no=trade_no, source_file=source_file,
    )


def _try_parse_signed_balance(lead_sign: str, raw_num: str) -> Optional[str]:
    if lead_sign and raw_num.startswith(("+", "-")):
        return None
    try:
        return parse_amount(f"{lead_sign}{raw_num}", allow_negative=True)
    except ValueError:
        return None


def _parse_balance_lines(
    lines: Sequence[str], default_wallet_channel: str, source_file: str, reference_dt: datetime
) -> Tuple[List[CapturedEvent], Set[int]]:
    snapshots: List[CapturedEvent] = []
    consumed: Set[int] = set()
    ts_str = reference_dt.strftime("%Y-%m-%dT%H:%M:%S")
    index = 0

    while index < len(lines):
        line = lines[index]
        vo_bal = _VOICEOVER_BALANCE_RE.match(line)
        if vo_bal:
            wallet_channel = _wallet_channel_for_label(vo_bal.group("label"), default_wallet_channel)
            raw_num = f"{vo_bal.group('whole')}.{vo_bal.group('d1')}{vo_bal.group('d2')}"
            bal = _try_parse_signed_balance("", raw_num)
            if wallet_channel and bal is not None:
                snapshots.append(_make_snapshot(wallet_channel, ts_str, bal, "CNY", source_file))
                consumed.add(index)
                index += 1
                continue

        single = _SINGLE_LINE_BALANCE_RE.match(line)
        if single:
            wallet_channel = _wallet_channel_for_label(single.group("label"), default_wallet_channel)
            balance = _try_parse_signed_balance(single.group("sign") or "", single.group("num"))
            if wallet_channel and balance is not None:
                currency = _infer_currency(single.group("curr") or single.group("curr_after"))
                snapshots.append(_make_snapshot(wallet_channel, ts_str, balance, currency, source_file))
                consumed.add(index)
                index += 1
                continue

        wallet_channel = _wallet_channel_for_label(line, default_wallet_channel)
        if wallet_channel and index + 1 < len(lines):
            next_line = lines[index + 1]
            with_curr = _STANDALONE_AMOUNT_WITH_CURR_RE.match(next_line)
            plain = _STANDALONE_PLAIN_AMOUNT_RE.match(next_line)
            prev_is_ts = index > 0 and _is_full_timestamp_line(lines[index - 1])
            next2_is_ts = index + 2 < len(lines) and _is_full_timestamp_line(lines[index + 2])

            parsed_pair: Optional[Tuple[str, str]] = None
            if not prev_is_ts and not next2_is_ts:
                if with_curr:
                    sign = with_curr.group("sign") or ""
                    raw_num = with_curr.group("num") or with_curr.group("num2")
                    allow_signed = wallet_channel == "alipay-huabei" and sign == "-"
                    if not sign or allow_signed:
                        bal = _try_parse_signed_balance(sign, raw_num)
                        if bal is not None:
                            curr_tok = with_curr.group("curr") or with_curr.group("curr2")
                            parsed_pair = (bal, _infer_currency(curr_tok))
                elif plain:
                    bal = _try_parse_signed_balance("", plain.group("num"))
                    if bal is not None:
                        parsed_pair = (bal, "CNY")

            if parsed_pair is not None:
                snapshots.append(
                    _make_snapshot(wallet_channel, ts_str, parsed_pair[0], parsed_pair[1], source_file)
                )
                consumed.update((index, index + 1))
                index += 2
                continue
        index += 1

    return snapshots, consumed


def _parse_multiline_txns(
    lines: Sequence[str], consumed: Set[int], default_channel: str, source_file: str, reference_dt: datetime
) -> List[CapturedEvent]:
    events: List[CapturedEvent] = []
    block: Dict[str, str] = {}

    def _flush() -> None:
        nonlocal block
        if block.get("time") and block.get("amount"):
            events.append(
                CapturedEvent(
                    channel=default_channel, kind="txn", time=block["time"], amount=block["amount"],
                    currency=block.get("currency", "CNY"), direction=block.get("direction", "out"),
                    merchant=block.get("merchant", ""), narration=block.get("narration", ""),
                    payment_method=block.get("payment_method", ""), status=block.get("status", "success"),
                    trade_no=block.get("trade_no", ""), source_file=source_file,
                )
            )
        block = {}

    for index, line in enumerate(lines):
        if index in consumed or _is_noise_line(line):
            _flush()
            continue

        if _is_full_timestamp_line(line):
            if block.get("time"):
                _flush()
            try:
                block["time"] = _normalize_bill_time(line, reference_dt)
            except ValueError:
                pass
            continue

        amt_match = _SIGNED_AMOUNT_RE.fullmatch(line)
        if amt_match:
            if block.get("amount"):
                _flush()
            try:
                block["amount"] = parse_amount(amt_match.group("num"), allow_negative=False)
                block["direction"] = "out" if amt_match.group("sign") == "-" else "in"
                block["currency"] = _infer_currency(amt_match.group("curr") or amt_match.group("curr_after"))
            except ValueError:
                pass
            continue

        dir_amt = _DIR_AMOUNT_LINE_RE.fullmatch(line)
        if dir_amt:
            if block.get("amount"):
                _flush()
            try:
                block["amount"] = parse_amount(dir_amt.group("num"), allow_negative=False)
                block["direction"] = "in" if dir_amt.group("dir") == "收入" else "out"
                block["currency"] = _infer_currency(dir_amt.group("curr"))
            except ValueError:
                pass
            continue

        trade_match = _TRADE_NO_RE.fullmatch(line)
        if trade_match:
            block["trade_no"] = clean(trade_match.group(1))
        elif _is_status_line(line):
            block["status"] = parse_status(line)
        elif _is_payment_method_line(line):
            block["payment_method"] = clean_preserving_quotes(line)
        else:
            if block.get("time") and block.get("amount"):
                _flush()
            text_val = clean_preserving_quotes(line)
            # Never stuff bare numeric amounts or single-character icon artifacts into narration/merchant.
            if _STANDALONE_PLAIN_AMOUNT_RE.fullmatch(text_val):
                if not block.get("amount") and default_channel == "alipay":
                    try:
                        block["amount"] = parse_amount(text_val, allow_negative=False)
                        block["direction"] = "in"
                        block["currency"] = "CNY"
                    except ValueError:
                        pass
                continue
            if len(text_val) == 1 and text_val.isdigit():
                continue
            if text_val in _ALIPAY_CATEGORY_TAGS:
                if not block.get("narration"):
                    block["narration"] = text_val
                continue
            if not block.get("merchant"):
                block["merchant"] = text_val
            elif not block.get("narration"):
                block["narration"] = text_val

    _flush()
    return events


def _parse_structured_section(
    section: Dict[str, Any], default_channel: str, default_wallet_channel: str, source_file: str, reference_dt: datetime
) -> Tuple[List[CapturedEvent], bool]:
    events: List[CapturedEvent] = []
    recognized = False

    for key in _STRUCTURED_TXN_KEYS:
        rows = section.get(key)
        if not isinstance(rows, list):
            continue
        recognized = True
        for row in rows:
            if not isinstance(row, dict):
                continue
            amount, direction = _parse_signed_bill_amount(str(row.get("amount", "")), str(row.get("direction", "")))
            timestamp = _normalize_bill_time(str(row.get("time", "")), reference_dt)
            channel = clean(str(row.get("channel") or default_channel)) or default_channel
            currency = clean(str(row.get("currency") or "CNY")).upper() or "CNY"
            balance_raw = row.get("balance_after")
            balance_after = (
                parse_amount(str(balance_raw), allow_negative=True)
                if balance_raw is not None and clean(str(balance_raw))
                else None
            )
            events.append(
                CapturedEvent(
                    channel=channel, kind="txn", time=timestamp, amount=amount, currency=currency,
                    direction=direction, merchant=clean_preserving_quotes(str(row.get("merchant") or "")),
                    narration=clean_preserving_quotes(str(row.get("narration") or row.get("item") or "")),
                    payment_method=clean_preserving_quotes(str(row.get("payment_method") or "")),
                    status=parse_status(str(row.get("status") or "success")),
                    trade_no=clean(str(row.get("trade_no") or "")),
                    source_file=source_file, balance_after=balance_after,
                )
            )

    for key in _STRUCTURED_WALLET_KEYS:
        cards = section.get(key)
        if not isinstance(cards, list):
            continue
        recognized = True
        for card in cards:
            if not isinstance(card, dict):
                continue
            raw_balance = card.get("balance_after")
            if raw_balance is None:
                raw_balance = card.get("balance") if card.get("balance") is not None else card.get("amount")
            if raw_balance is None:
                continue
            balance = parse_amount(str(raw_balance), allow_negative=True)
            timestamp = _normalize_bill_time(str(card.get("time") or reference_dt.strftime("%Y-%m-%dT%H:%M:%S")), reference_dt)
            channel = clean(str(card.get("channel") or default_wallet_channel)) or default_wallet_channel
            currency = clean(str(card.get("currency") or "CNY")).upper() or "CNY"
            events.append(_make_snapshot(channel, timestamp, balance, currency, source_file))

    return events, recognized


def _dedupe_events(events: Sequence[CapturedEvent]) -> List[CapturedEvent]:
    seen: Set[str] = set()
    return [ev for ev in events if not (ev.id in seen or seen.add(ev.id))]  # type: ignore[func-returns-value]


def extract_wallet_snapshots_from_state(
    state: Dict[str, Any],
    *,
    default_wallet_channel: str,
    collector_name: str = "mac-ictrl",
    reference_dt: Optional[datetime] = None,
) -> List[CapturedEvent]:
    """Opportunistically extracts wallet balance snapshots from a settled navigation screen."""
    if not isinstance(state, dict):
        return []
    ref = reference_dt or datetime.now()
    source_file = f"events/{validate_collector_name(collector_name)}.jsonl"

    structured, _ = _parse_structured_section(
        state, default_wallet_channel, default_wallet_channel, source_file, ref
    )
    events = [ev for ev in structured if ev.kind == "snapshot"]
    lines = _extract_text_lines(state, include_elements=True)
    if lines:
        snapshots, _ = _parse_balance_lines(lines, default_wallet_channel, source_file, ref)
        events.extend(snapshots)
    return _dedupe_events(events)


def _parse_alipay_ocr_page(
    ocr_items: Sequence[Dict[str, Any]],
    *,
    source_file: str,
    reference_dt: datetime,
) -> List[CapturedEvent]:
    """Row-anchored Alipay OCR parser pairing each timestamp strictly with its own row's amount & title."""
    items = [dict(e) for e in ocr_items if isinstance(e, dict) and ("center_y" in e or "y" in e)]
    if not items:
        return []
    time_rows = alipay_list_rows(items, reference_dt.date())
    if not time_rows:
        return []

    events: List[CapturedEvent] = []
    for time_item, row_day in time_rows:
        raw_amount = alipay_list_amount(items, time_item)
        if not raw_amount:
            continue
        ty = float(time_item.get("center_y", time_item.get("y", 0.0)))
        clock = str(time_item.get("label") or time_item.get("text") or "").replace(" ", "")[-5:]
        try:
            hh, mm = (int(part) for part in clock.split(":"))
            ts = datetime(row_day.year, row_day.month, row_day.day, hh, mm, 0).strftime("%Y-%m-%dT%H:%M:%S")
            amount = parse_amount(raw_amount.lstrip("+-").replace(",", ""), allow_negative=False)
        except ValueError:
            continue
        direction = "out" if raw_amount.startswith("-") else "in"

        row_texts: List[Tuple[float, float, str]] = []
        for entry in items:
            lbl = str(entry.get("label") or entry.get("text") or "").strip()
            if not lbl or _is_noise_line(lbl) or lbl.startswith(("支出", "收入")):
                continue
            cy = float(entry.get("center_y", entry.get("y", 0.0)))
            cx = float(entry.get("center_x", entry.get("x", 0.0)))
            if abs(cy - (ty - 56.0)) >= 22.0:
                continue
            # Strip trailing amount if OCR merged title + amount into one box.
            stripped = re.sub(r"\s*[+-]?[\d,]+\.\d\d\s*$", "", lbl).strip()
            if not stripped or _is_noise_line(stripped) or (len(stripped) == 1 and stripped.isdigit()):
                continue
            if _STANDALONE_PLAIN_AMOUNT_RE.fullmatch(stripped):
                continue
            row_texts.append((round(cy / 12.0), cx, stripped))
        row_texts.sort(key=lambda item: (item[0], item[1]))
        merchant = row_texts[0][2] if row_texts else ""
        if not merchant:
            continue

        # Optional category/narration line sits between title and time (`ty - 28`).
        narration = ""
        for entry in items:
            lbl = str(entry.get("label") or entry.get("text") or "").strip()
            if not lbl or _is_noise_line(lbl):
                continue
            cy = float(entry.get("center_y", entry.get("y", 0.0)))
            if abs(cy - (ty - 28.0)) < 14.0 and not _STANDALONE_PLAIN_AMOUNT_RE.fullmatch(lbl):
                narration = lbl
                break

        events.append(
            CapturedEvent(
                channel="alipay",
                kind="txn",
                time=ts,
                amount=amount,
                currency="CNY",
                direction=direction,
                merchant=clean_preserving_quotes(merchant),
                narration=clean_preserving_quotes(narration),
                status="success",
                source_file=source_file,
            )
        )
    return events


def _parse_app_collection(
    payload: Dict[str, Any],
    *,
    default_channel: str,
    default_wallet_channel: str,
    collector_name: str,
    reference_dt: Optional[datetime] = None,
) -> List[CapturedEvent]:
    if not isinstance(payload, dict):
        raise CollectorBlockedError("unrecognized_screen", "Collect payload must be a JSON object.")

    ref = reference_dt or datetime.now()
    source_file = f"events/{validate_collector_name(collector_name)}.jsonl"

    events, recognized = _parse_structured_section(
        payload, default_channel, default_wallet_channel, source_file, ref
    )
    pages = payload.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict):
                page_events, page_recognized = _parse_structured_section(
                    page, default_channel, default_wallet_channel, source_file, ref
                )
                events.extend(page_events)
                recognized = recognized or page_recognized

    ocr_parsed_any = False
    if default_channel == "alipay":
        ocr_containers: List[Dict[str, Any]] = [payload]
        if isinstance(pages, list):
            ocr_containers.extend(p for p in pages if isinstance(p, dict))
        for container in ocr_containers:
            raw_ocr = container.get("ocr_items")
            if isinstance(raw_ocr, list) and raw_ocr:
                anchored = _parse_alipay_ocr_page(raw_ocr, source_file=source_file, reference_dt=ref)
                if anchored:
                    events.extend(anchored)
                    recognized = True
                    ocr_parsed_any = True

    lines = [] if ocr_parsed_any else _extract_text_lines(payload)
    if lines:
        has_empty_marker = any(_is_empty_bill_marker(line) for line in lines)
        balance_events, consumed = _parse_balance_lines(lines, default_wallet_channel, source_file, ref)
        single_line_txns: List[CapturedEvent] = []
        for idx, line in enumerate(lines):
            if idx in consumed:
                continue
            parsed_txn = _parse_single_line_txn(line, default_channel, source_file, ref)
            if parsed_txn is not None:
                single_line_txns.append(parsed_txn)
                consumed.add(idx)

        multiline_txns = _parse_multiline_txns(lines, consumed, default_channel, source_file, ref)
        text_events = [*single_line_txns, *multiline_txns, *balance_events]
        if text_events or has_empty_marker:
            recognized = True
            events.extend(text_events)

    if not recognized:
        raise CollectorBlockedError(
            "unrecognized_screen",
            "Collect payload did not contain recognized bill entries, balances, or empty-bill state.",
        )

    return _dedupe_events(events)


def parse_wechat_collection(
    payload: Dict[str, Any], *, collector_name: str = "mac-ictrl", reference_dt: Optional[datetime] = None
) -> List[CapturedEvent]:
    """Parses WeChat bill rows, raw bill text, and wallet balances into Event Protocol v1 events."""
    return _parse_app_collection(
        payload, default_channel="wechat", default_wallet_channel="wechat-wallet",
        collector_name=collector_name, reference_dt=reference_dt,
    )


def parse_alipay_collection(
    payload: Dict[str, Any], *, collector_name: str = "mac-ictrl", reference_dt: Optional[datetime] = None
) -> List[CapturedEvent]:
    """Parses Alipay bill rows, raw bill text, and wallet balances into Event Protocol v1 events."""
    return _parse_app_collection(
        payload, default_channel="alipay", default_wallet_channel="alipay-balance",
        collector_name=collector_name, reference_dt=reference_dt,
    )
