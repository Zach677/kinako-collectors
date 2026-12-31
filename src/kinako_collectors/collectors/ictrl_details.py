"""Pure parsers, field pairers, and list-tracking helpers for WeChat & Alipay detail and wallet screens."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from kinako_collectors.protocol import (
    CapturedEvent,
    clean,
    clean_preserving_quotes,
    parse_amount,
    parse_status,
)

_FRAME_RE = re.compile(r"\{\{([\d.-]+), ([\d.-]+)\}, \{([\d.]+), ([\d.]+)\}\}")
_NODE_RE = re.compile(
    r"^\s*(\w+)(?:, label: '((?:[^'\\]|\\.)*)')?(?:, value: '((?:[^'\\]|\\.)*)')?"
)
_WECHAT_ROW_RE = re.compile(
    r"^(.*),(\d{1,2})月(\d{1,2})日(\d{1,2})点(\d{1,2})分,(支出|收入|不计收支)?([\d,]+\.\d{2})元"
)
_WECHAT_MERCHANT_PREFIX_RE = re.compile(r"^(扫二维码付款-给|转账-来自|转账-转给|付款-给)")
_CN_TIME_RE = re.compile(
    r"(\d{4})[年-](\d{1,2})[月-](\d{1,2})日?\s*(\d{1,2}:\d{2}:\d{2})"
)
_ALIPAY_LIST_TIME_RE = re.compile(r"^(今天|昨天|(\d{1,2})-(\d{1,2}))(\d{1,2}):(\d{2})$")
_ALIPAY_AMOUNT_RE = re.compile(r"^(支出|收入|)([\d,]+(?:\.\d+)?)元$")
_ALIPAY_STATUS_SET: Set[str] = {
    "交易成功",
    "交易关闭",
    "已全额退款",
    "部分退款",
    "退款成功",
    "等待确认收货",
    "还款成功",
    "等待付款",
}
_TRADE_NO_RE = re.compile(r"\d{20,}")
_LQT_ROW_RE = re.compile(
    r"^(.+?)。(\d{2})点(\d{2})分(\d{2})秒\.(收入|支出)¥([\d,]+\.\d{2})\.余额¥([\d,]+\.\d{2})\.$"
)
_OCR_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})$")
_VOICE_AMOUNT_RE = re.compile(r"([\d,]+)点(\d)\s?(\d)元")
_PLAIN_DECIMAL_RE = re.compile(r"[\d,]+\.\d\d")
_ALIPAY_LIST_AMOUNT_RE = re.compile(r"([+-]?[\d,]+\.\d\d)\s*$")
ALIPAY_LIST_TABS: Tuple[str, ...] = ("全部", "支出", "转账", "退款", "订单")


def parse_source_nodes(source: str) -> List[Dict[str, Any]]:
    """Turns iCTRL `page_source` text lines into labeled accessibility nodes with point frames."""
    nodes: List[Dict[str, Any]] = []
    for line in source.splitlines():
        node = _NODE_RE.match(line)
        frame = _FRAME_RE.search(line)
        if not node or not frame:
            continue
        kind, label, value = node.groups()
        if not label and not value:
            continue
        x, y, w, h = (float(v) for v in frame.groups())
        nodes.append({
            "type": kind,
            "label": (label or "").replace("\\'", "'"),
            "value": (value or "").replace("\\'", "'"),
            "x": x,
            "y": y,
            "w": w,
            "h": h,
        })
    return nodes


def find_node(
    nodes: Sequence[Dict[str, Any]],
    label: str,
    kind: Optional[str] = None,
    *,
    prefix: bool = False,
) -> Optional[Dict[str, Any]]:
    for node in nodes:
        if kind and node.get("type") != kind:
            continue
        node_label = str(node.get("label") or "")
        if node_label == label or (prefix and node_label.startswith(label)):
            return dict(node)
    return None


def pair_detail_fields(nodes: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Pairs left-column static keys (`x <= 60`) with their same-row right-column values (`x > 100`)."""
    fields: Dict[str, str] = {}
    for key in nodes:
        if key.get("type") != "StaticText" or float(key.get("x", 0)) > 60:
            continue
        key_label = str(key.get("label") or "").strip()
        if not key_label or key_label in fields:
            continue
        same_row = [
            n
            for n in nodes
            if n is not key
            and float(n.get("x", 0)) > 100
            and abs(float(n.get("y", 0)) - float(key.get("y", 0))) < 6
            and str(n.get("label") or "").strip()
        ]
        if same_row:
            fields[key_label] = str(min(same_row, key=lambda n: float(n.get("x", 0)))["label"]).strip()
    return fields


def year_for_month_day(month: int, day: int, today: date) -> date:
    """Returns the latest calendar date with `(month, day)` that is not after `today`."""
    for year in range(today.year, today.year - 5, -1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= today:
            return candidate
    raise ValueError(f"No valid calendar date for {month:02d}-{day:02d} on or before {today}")


def parse_cn_timestamp(text: str) -> str:
    """Parses `'2026年10月20日 20:55:30'` or `'2026-10-20 20:55:30'` into ISO `'YYYY-MM-DDTHH:MM:SS'`."""
    match = _CN_TIME_RE.search(text)
    if not match:
        raise ValueError(f"No Chinese or ISO timestamp in {text!r}")
    year, month, day, clock = match.groups()
    hh, mm, ss = (int(part) for part in clock.split(":"))
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}T{hh:02d}:{mm:02d}:{ss:02d}"


def parse_voiceover_amount(label: str) -> Optional[str]:
    """Parses VoiceOver currency text like `'零钱, 334点7 0元'` into `'334.70'`."""
    found = _VOICE_AMOUNT_RE.findall(label)
    if not found:
        return None
    whole, tenth, hundredth = found[-1]
    return parse_amount(f"{whole.replace(',', '')}.{tenth}{hundredth}", allow_negative=False)


def parse_wechat_list_row(label: str, today: date) -> Optional[Dict[str, Any]]:
    match = _WECHAT_ROW_RE.match(label)
    if not match:
        return None
    title, month, day, hour, minute, raw_dir, amount = match.groups()
    row_date = year_for_month_day(int(month), int(day), today)
    return {
        "date": row_date,
        "minute": datetime(row_date.year, row_date.month, row_date.day, int(hour), int(minute)),
        "title": title,
        "direction": {"支出": "out", "收入": "in"}.get(raw_dir or "", "neutral"),
        "amount": parse_amount(amount.replace(",", ""), allow_negative=False),
        "key": label.split(",按钮")[0],
    }


def wechat_detail_ready(nodes: Sequence[Dict[str, Any]]) -> bool:
    return any(
        str(n.get("label") or "").endswith("单号") or n.get("label") == "当前状态"
        for n in nodes
    )


def parse_wechat_detail_event(
    row: Dict[str, Any],
    fields: Dict[str, str],
    *,
    source_file: str,
) -> CapturedEvent:
    """Builds a full-fidelity WeChat `CapturedEvent` from list row metadata + detail `pair_detail_fields`."""
    time_text = (
        fields.get("收款时间")
        or fields.get("支付时间")
        or fields.get("转账时间")
        or fields.get("退款时间")
        or fields.get("申请时间")
    )
    if not time_text:
        raise ValueError(f"Missing time field on WeChat detail screen for {row.get('key', '')!r}")

    narration = fields.get("商品", "")
    if not narration and fields.get("收款方备注"):
        narration = f"收款方备注:{fields['收款方备注']}"
    if not narration and fields.get("转账说明"):
        narration = f"转账备注:{fields['转账说明']}"
    if not narration and fields.get("服务费"):
        narration = f"服务费{fields['服务费']}"

    direction = str(row["direction"])
    payment_method = (
        fields.get("支付方式")
        or fields.get("退款方式")
        or fields.get("提现银行")
        or ("零钱" if "零钱" in fields.get("当前状态", "") else "")
    )
    trade_no = (
        (fields.get("退款单号") if direction == "in" else None)
        or fields.get("交易单号")
        or fields.get("转账单号")
        or fields.get("提现单号")
        or ""
    )
    merchant = _WECHAT_MERCHANT_PREFIX_RE.sub("", str(row["title"]))
    return CapturedEvent(
        channel="wechat",
        kind="txn",
        time=parse_cn_timestamp(time_text),
        amount=str(row["amount"]),
        currency="CNY",
        direction=direction,
        merchant=clean_preserving_quotes(merchant),
        narration=clean_preserving_quotes(narration),
        payment_method=clean_preserving_quotes(payment_method),
        status=parse_status(fields.get("当前状态") or "success"),
        trade_no=clean(trade_no),
        source_file=source_file,
    )


def parse_lingqiantong_earnings(
    nodes: Sequence[Dict[str, Any]],
    ocr_items: Sequence[Dict[str, Any]],
    *,
    source_file: str,
    since: date,
    until: date,
) -> List[CapturedEvent]:
    """Parses WeChat 零钱通 `收益入账` rows (absent from the main WeChat bill list) within `[since, until]`."""
    dates_by_clock: Dict[str, Set[str]] = {}
    for item in ocr_items:
        label = str(item.get("label") or item.get("text") or "").strip()
        match = _OCR_DATETIME_RE.match(label)
        if match:
            dates_by_clock.setdefault(match.group(2), set()).add(match.group(1))

    events: List[CapturedEvent] = []
    for node in nodes:
        if node.get("type") != "Button":
            continue
        match = _LQT_ROW_RE.match(str(node.get("label") or ""))
        if not match:
            continue
        title, hour, minute, second, sign, amount, balance = match.groups()
        if title != "收益入账" or sign != "收入":
            continue
        clock = f"{hour}:{minute}:{second}"
        days = dates_by_clock.get(clock, set())
        if len(days) != 1:
            continue
        day_str = next(iter(days))
        row_day = date.fromisoformat(day_str)
        if not (since <= row_day <= until):
            continue
        events.append(
            CapturedEvent(
                channel="wechat-lingqiantong",
                kind="txn",
                time=f"{day_str}T{clock}",
                amount=parse_amount(amount.replace(",", ""), allow_negative=False),
                currency="CNY",
                direction="in",
                merchant="零钱通",
                narration="收益入账",
                payment_method="零钱通",
                status="success",
                balance_after=parse_amount(balance.replace(",", ""), allow_negative=False),
                source_file=source_file,
            )
        )
    return events


def alipay_list_ready(items: Sequence[Dict[str, Any]]) -> bool:
    labels = {str(i.get("label") or i.get("text") or "").strip() for i in items}
    return "搜索交易记录" in labels or sum(tab in labels for tab in ALIPAY_LIST_TABS) >= 3


def parse_alipay_list_time(text: str, today: date) -> Optional[date]:
    match = _ALIPAY_LIST_TIME_RE.match(text.replace(" ", ""))
    if not match:
        return None
    word, month, day = match.group(1), match.group(2), match.group(3)
    if word == "今天":
        return today
    if word == "昨天":
        return today - timedelta(days=1)
    return year_for_month_day(int(month), int(day), today)


def alipay_list_rows(
    items: Sequence[Dict[str, Any]],
    today: date,
) -> List[Tuple[Dict[str, Any], date]]:
    """Returns `(time_item, row_date)` for Alipay bill rows clearly below sticky month summaries."""
    summary_ys = [
        float(i.get("center_y", i.get("y", 0.0)))
        for i in items
        if float(i.get("center_y", i.get("y", 0.0))) < 340.0
        and str(i.get("label") or i.get("text") or "").lstrip().startswith(("支出", "收入"))
    ]
    top_y = max(summary_ys, default=160.0) + 75.0
    out: List[Tuple[Dict[str, Any], date]] = []
    for item in items:
        label = str(item.get("label") or item.get("text") or "")
        cy = float(item.get("center_y", item.get("y", 0.0)))
        parsed_day = parse_alipay_list_time(label, today)
        if parsed_day is not None and top_y < cy < 890.0:
            out.append((dict(item), parsed_day))
    out.sort(key=lambda pair: float(pair[0].get("center_y", pair[0].get("y", 0.0))))
    return out


def alipay_list_amount(
    items: Sequence[Dict[str, Any]],
    time_item: Dict[str, Any],
) -> Optional[str]:
    """Finds the amount printed on the right of an Alipay list row, one line above its timestamp."""
    ty = float(time_item.get("center_y", time_item.get("y", 0.0)))
    candidates: List[Tuple[float, str]] = []
    for item in items:
        label = str(item.get("label") or item.get("text") or "").strip()
        if label.startswith(("支出", "收入")):
            continue
        cy = float(item.get("center_y", item.get("y", 0.0)))
        cx = float(item.get("center_x", item.get("x", 0.0)))
        if abs(cy - (ty - 56.0)) >= 28.0:
            continue
        found = _ALIPAY_LIST_AMOUNT_RE.search(label)
        if found:
            candidates.append((cx, found.group(1)))
    if not candidates:
        return None
    # Prefer the rightmost amount on that row line.
    return max(candidates, key=lambda pair: pair[0])[1]


def ocr_trade_no(items: Sequence[Dict[str, Any]]) -> str:
    for key in items:
        key_label = str(key.get("label") or key.get("text") or "").replace(" ", "")
        if key_label != "订单号":
            continue
        ky = float(key.get("center_y", key.get("y", 0.0)))
        for item in items:
            digits = re.sub(r"\s", "", str(item.get("label") or item.get("text") or ""))
            iy = float(item.get("center_y", item.get("y", 0.0)))
            if abs(iy - ky) < 12.0 and _TRADE_NO_RE.fullmatch(digits):
                return digits
    return ""


def parse_alipay_detail_event(
    top_nodes: Sequence[Dict[str, Any]],
    nodes: Sequence[Dict[str, Any]],
    ocr_items: Sequence[Dict[str, Any]],
    *,
    source_file: str,
) -> CapturedEvent:
    """Builds a full-fidelity Alipay `CapturedEvent` from `账单详情` nodes and optional OCR trade_no."""
    fields = {**pair_detail_fields(top_nodes), **pair_detail_fields(nodes)}
    amount_label = next(
        (str(n["label"]) for n in top_nodes if _ALIPAY_AMOUNT_RE.match(str(n.get("label") or ""))),
        "",
    )
    match = _ALIPAY_AMOUNT_RE.match(amount_label)
    if not match:
        raise ValueError(f"Missing Alipay detail amount label (got {amount_label!r})")
    sign, raw_amount = match.groups()
    status_raw = next(
        (str(n["label"]) for n in top_nodes if str(n.get("label") or "") in _ALIPAY_STATUS_SET),
        "交易成功",
    )
    header = find_node(top_nodes, "账单详情")
    header_y = float(header["y"]) if header else 0.0
    title = next(
        (
            str(n["label"]).strip()
            for n in top_nodes
            if n.get("type") == "StaticText"
            and float(n.get("y", 0.0)) > header_y + 20.0
            and str(n.get("label") or "").strip()
        ),
        "",
    )
    if title in _ALIPAY_STATUS_SET:
        title = ""

    if not fields.get("商品说明"):
        fields["商品说明"] = next(
            (
                str(n["label"]).strip()
                for n in [*top_nodes, *nodes]
                if str(n.get("label") or "").startswith("亲情卡")
            ),
            "",
        )

    trade_no = fields.get("订单号") or ocr_trade_no(ocr_items)
    refund = "退款方式" in fields or fields.get("账单分类") == "退款"
    direction = {"支出": "out", "收入": "in"}.get(sign, "in" if refund else "neutral")

    merchant_order = fields.get("商家订单号", "")
    suffix = re.sub(r"^T200P", "", merchant_order)
    if refund and trade_no and re.fullmatch(r"[A-Za-z0-9]+", suffix):
        trade_no = f"{trade_no}_{suffix}"

    time_raw = fields.get("支付时间") or fields.get("创建时间") or ""
    narration = (
        fields.get("商品说明")
        or fields.get("还款到")
        or fields.get("转出说明")
        or fields.get("交易说明")
        or ""
    )
    payment_method = (
        fields.get("付款方式")
        or fields.get("退款方式")
        or fields.get("收款方式")
        or fields.get("转出方式")
        or fields.get("提现银行")
        or ""
    )
    return CapturedEvent(
        channel="alipay",
        kind="txn",
        time=parse_cn_timestamp(time_raw),
        amount=parse_amount(raw_amount.replace(",", ""), allow_negative=False),
        currency="CNY",
        direction=direction,
        merchant=clean_preserving_quotes(title),
        narration=clean_preserving_quotes(narration),
        payment_method=clean_preserving_quotes(payment_method),
        status=parse_status(status_raw),
        trade_no=clean(trade_no),
        source_file=source_file,
    )


def row_matches_alipay_detail(
    day: date,
    clock: str,
    list_amount: Optional[str],
    event: CapturedEvent,
) -> bool:
    """Confirms an opened Alipay detail screen actually matches the tapped list row."""
    listed = datetime.combine(day, datetime.strptime(clock, "%H:%M").time())
    paid = datetime.fromisoformat(event.time)
    if not list_amount:
        return timedelta(minutes=-1) <= paid - listed <= timedelta(minutes=60)
    expected_dirs = ("out", "neutral") if list_amount.startswith("-") else ("in", "neutral")
    expected_amount = parse_amount(list_amount.lstrip("+-").replace(",", ""), allow_negative=False)
    return (
        expected_amount == event.amount
        and event.direction in expected_dirs
        and timedelta(minutes=-1) <= paid - listed <= timedelta(days=1)
    )


def ocr_item_below(items: Sequence[Dict[str, Any]], anchor: str) -> Optional[Dict[str, Any]]:
    for key in items:
        key_label = str(key.get("label") or key.get("text") or "")
        if anchor not in key_label:
            continue
        ky = float(key.get("center_y", key.get("y", 0.0)))
        kx = float(key.get("center_x", key.get("x", 0.0)))
        below = [
            i
            for i in items
            if 0.0 < float(i.get("center_y", i.get("y", 0.0))) - ky < 90.0
            and abs(float(i.get("center_x", i.get("x", 0.0))) - kx) < 120.0
            and _PLAIN_DECIMAL_RE.fullmatch(str(i.get("label") or i.get("text") or "").strip())
        ]
        if below:
            return dict(min(below, key=lambda i: float(i.get("center_y", i.get("y", 0.0)))))
    return None


def ocr_amount_below(items: Sequence[Dict[str, Any]], anchor: str) -> Optional[str]:
    item = ocr_item_below(items, anchor)
    if item is None:
        return None
    raw = str(item.get("label") or item.get("text") or "").strip().replace(",", "")
    return parse_amount(raw, allow_negative=False)


def ocr_tagged_amount(items: Sequence[Dict[str, Any]], tag_pattern: str) -> Optional[str]:
    pat = re.compile(tag_pattern + r"\s*([\d,]+\.\d\d)")
    for item in items:
        label = str(item.get("label") or item.get("text") or "")
        found = pat.search(label)
        if found:
            return parse_amount(found.group(1).replace(",", ""), allow_negative=False)
    return None


def parse_yuebao_amounts(items: Sequence[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Parses Alipay 余额宝 `'可用 <amt> 攒着 <amt>'` line (tolerating OCR look-alikes for 攒着)."""
    amt_re = r"([\d,]+\.\d\d)"
    key = next(
        (
            i
            for i in items
            if re.search(r"可用\s*" + amt_re, str(i.get("label") or i.get("text") or ""))
        ),
        None,
    )
    if key is None:
        return None, None
    ky = float(key.get("center_y", key.get("y", 0.0)))
    line_items = sorted(
        (i for i in items if abs(float(i.get("center_y", i.get("y", 0.0))) - ky) < 15.0),
        key=lambda i: float(i.get("center_x", i.get("x", 0.0))),
    )
    joined = " ".join(str(i.get("label") or i.get("text") or "") for i in line_items)
    found = re.search(r"可用\s*" + amt_re + r"(?:\D+" + amt_re + r")?", joined)
    if not found:
        return None, None
    usable = parse_amount(found.group(1).replace(",", ""), allow_negative=False) if found.group(1) else None
    saved = parse_amount(found.group(2).replace(",", ""), allow_negative=False) if found.group(2) else None
    return usable, saved


def make_huabei_snapshot(
    *,
    available: str,
    total: str,
    timestamp: str,
    source_file: str,
) -> CapturedEvent:
    """Computes signed Beancount ledger balance (`-owed`, or `0.00`) for `alipay-huabei`."""
    owed = Decimal(total) - Decimal(available)
    if owed < 0:
        owed = Decimal("0.00")
    signed = f"-{owed:.2f}" if owed > 0 else "0.00"
    return CapturedEvent(
        channel="alipay-huabei",
        kind="snapshot",
        time=timestamp,
        amount=signed,
        currency="CNY",
        direction="neutral",
        status="success",
        source_file=source_file,
        balance_after=signed,
        complete_day=False,
    )


def estimate_scroll_shift(
    before: Sequence[Tuple[str, float]],
    after: Sequence[Tuple[str, float]],
) -> Optional[float]:
    count_before = Counter(label for label, _ in before)
    count_after = Counter(label for label, _ in after)
    once_before = {label: y for label, y in before if count_before[label] == 1}
    once_after = {label: y for label, y in after if count_after[label] == 1}
    shifts = [
        round((once_before[label] - y) / 5.0) * 5.0
        for label, y in once_after.items()
        if label in once_before
    ]
    if not shifts:
        return None
    moving = [s for s in shifts if s != 0]
    return float(Counter(moving).most_common(1)[0][0]) if moving else 0.0


class ListTracker:
    """Tracks scroll offsets and mistap ownership across bill list screens."""

    def __init__(self) -> None:
        self.offset = 0.0
        self.marks: Optional[List[Tuple[str, float]]] = None
        self.handled: List[Tuple[str, float]] = []
        self.owner: Dict[str, Tuple[str, float]] = {}

    def read(self, marks: Sequence[Tuple[str, float]], *, scrolled: bool = False) -> float:
        mark_list = list(marks)
        shift = 0.0
        if self.marks is not None:
            measured = estimate_scroll_shift(self.marks, mark_list)
            if measured is None:
                return 0.0
            shift = measured
            self.offset += shift
        self.marks = mark_list
        return shift

    def row_id(self, key: str, y: float) -> Tuple[str, float]:
        return key, y + self.offset

    def is_handled(self, row: Tuple[str, float]) -> bool:
        return any(k == row[0] and abs(pos - row[1]) < 40.0 for k, pos in self.handled)

    def claim(self, event_id: str, row: Tuple[str, float]) -> bool:
        other = self.owner.get(event_id)
        if other and (other[0] != row[0] or abs(other[1] - row[1]) >= 40.0):
            self.handled = [
                h for h in self.handled if not (h[0] == other[0] and abs(h[1] - other[1]) < 40.0)
            ]
            del self.owner[event_id]
            return False
        self.owner[event_id] = row
        return True


class KnownRowCache:
    """Lightweight local cache of previously drilled list fingerprints to skip redundant detail taps."""

    def __init__(self, path: Optional[Path] = None, *, max_entries: int = 2000) -> None:
        self.path = path
        self.max_entries = max(100, int(max_entries))
        self._committed: List[str] = []
        self._committed_set: Set[str] = set()
        self._pending: List[str] = []
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for entry in raw:
                        if isinstance(entry, str) and entry not in self._committed_set:
                            self._committed.append(entry)
                            self._committed_set.add(entry)
            except (OSError, json.JSONDecodeError):
                pass

    def contains(self, fingerprint: str) -> bool:
        return fingerprint in self._committed_set

    def stage(self, fingerprint: str) -> None:
        if fingerprint and fingerprint not in self._committed_set and fingerprint not in self._pending:
            self._pending.append(fingerprint)

    def commit(self) -> None:
        if self.path is None or not self._pending:
            return
        merged = [*self._committed, *self._pending][-self.max_entries :]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)
        self._committed = merged
        self._committed_set = set(merged)
        self._pending.clear()
