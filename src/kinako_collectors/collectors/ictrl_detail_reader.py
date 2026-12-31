"""Live iCTRL detail-page & wallet-balance readers for WeChat and Alipay."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from kinako_collectors.collectors.ictrl_client import (
    ICtrlClient,
    check_blocked as _check_blocked,
)
from kinako_collectors.collectors.ictrl_details import (
    KnownRowCache,
    ListTracker,
    alipay_list_amount,
    alipay_list_ready,
    alipay_list_rows,
    find_node,
    make_huabei_snapshot,
    ocr_amount_below,
    ocr_item_below,
    ocr_tagged_amount,
    pair_detail_fields,
    parse_alipay_detail_event,
    parse_alipay_list_time,
    parse_lingqiantong_earnings,
    parse_source_nodes,
    parse_voiceover_amount,
    parse_wechat_detail_event,
    parse_wechat_list_row,
    parse_yuebao_amounts,
    row_matches_alipay_detail,
    wechat_detail_ready,
)
from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError
from kinako_collectors.collectors.ictrl_safety import (
    SetOfMarkSelector,
    VisualTapBudget,
    check_security_challenge_or_raise,
)
from kinako_collectors.protocol import CapturedEvent, parse_amount, validate_collector_name

_BACK_LABELS: Tuple[str, ...] = ("返回", "关闭", "Back")
_ALIPAY_LIST_SWIPE = {"direction": "up", "distance": 300, "x": 220.0, "y": 600.0, "velocity": "precise"}
_ALIPAY_LIST_REFRESH = {"direction": "down", "distance": 300, "x": 220.0, "y": 350.0, "velocity": "precise"}


def _make_wallet_snapshot(channel: str, timestamp: str, balance: str, source_file: str) -> CapturedEvent:
    return CapturedEvent(
        channel=channel,
        kind="snapshot",
        time=timestamp,
        amount=balance,
        currency="CNY",
        direction="neutral",
        status="success",
        source_file=source_file,
        balance_after=balance,
        complete_day=False,
    )


class _AppDriver:
    """Thin safe-tap driver layered over `ICtrlClient` + existing `dismiss_interruptions` guard."""

    def __init__(
        self,
        client: ICtrlClient,
        *,
        bundle_id: str,
        dismiss_fn: Callable[..., Dict[str, Any]],
        device_info: Dict[str, Any],
        set_of_mark_selector: Optional[SetOfMarkSelector],
        visual_budget: VisualTapBudget,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client = client
        self.bundle_id = bundle_id
        self.dismiss_fn = dismiss_fn
        self.device_info = device_info
        self.set_of_mark_selector = set_of_mark_selector
        self.visual_budget = visual_budget
        self.sleep = sleep_fn

    def nodes(self, *, max_children: int = 300) -> List[Dict[str, Any]]:
        last_source = ""
        for _ in range(8):
            try:
                state = self.client.page_source(
                    visible_only=True,
                    max_children=max_children,
                    bundle_id=self.bundle_id,  # type: ignore[call-arg]
                )
            except TypeError:
                state = self.client.page_source(visible_only=True, max_children=max_children)
            _check_blocked(state)
            state = self.dismiss_fn(
                self.client,
                state,
                device_info=self.device_info,
                set_of_mark_selector=self.set_of_mark_selector,
                visual_budget=self.visual_budget,
            )
            _check_blocked(state)
            check_security_challenge_or_raise(state, in_overlay=False)
            last_source = str(state.get("source") or "")
            if not state.get("loading") and "加载中" not in last_source:
                return parse_source_nodes(last_source)
            self.sleep(0.3)
        return parse_source_nodes(last_source)

    def ocr(self) -> List[Dict[str, Any]]:
        res = self.client.screen_text()  # type: ignore[attr-defined]
        _check_blocked(res)
        check_security_challenge_or_raise(res, in_overlay=False)
        if res.get("promo_popup") or res.get("system_alert") or res.get("covering_layer"):
            self.dismiss_fn(
                self.client,
                res,
                device_info=self.device_info,
                set_of_mark_selector=self.set_of_mark_selector,
                visual_budget=self.visual_budget,
            )
            res = self.client.screen_text()  # type: ignore[attr-defined]
            _check_blocked(res)
            check_security_challenge_or_raise(res, in_overlay=False)
        items = res.get("items") or []
        return [dict(item) for item in items if isinstance(item, dict)]

    def tap_node(self, node: Dict[str, Any]) -> None:
        cx = float(node["x"]) + float(node["w"]) / 2.0
        cy = float(node["y"]) + float(node["h"]) / 2.0
        res = self.client.tap(x=cx, y=cy)
        _check_blocked(res)

    def tap_point(self, x: float, y: float) -> None:
        res = self.client.tap(x=float(x), y=float(y))
        _check_blocked(res)

    def swipe(self, *, direction: str, distance: int, x: float, y: float, velocity: str = "precise") -> None:
        res = self.client.swipe(direction=direction, distance=distance, x=x, y=y, velocity=velocity)  # type: ignore[attr-defined]
        _check_blocked(res)

    def page_down(self) -> Dict[str, Any]:
        res = self.client.page(direction="down")  # type: ignore[attr-defined]
        _check_blocked(res)
        return res

    def wait_for(
        self,
        predicate: Callable[[List[Dict[str, Any]]], bool],
        *,
        tries: int = 16,
        pause: float = 0.4,
        label: str = "expected screen",
    ) -> List[Dict[str, Any]]:
        last_nodes: List[Dict[str, Any]] = []
        for _ in range(max(1, tries)):
            last_nodes = self.nodes()
            if predicate(last_nodes):
                return last_nodes
            self.sleep(pause)
        raise CollectorBlockedError("ui_not_settled", f"Timed out waiting for {label}.")

    def open_root(self, root_tab: str) -> List[Dict[str, Any]]:
        res = self.client.launch_app(self.bundle_id)
        _check_blocked(res)
        for _ in range(25):
            nodes = self.nodes()
            if find_node(nodes, root_tab, "Button") is not None:
                return nodes
            back = next(
                (n for n in nodes if n.get("type") == "Button" and n.get("label") in _BACK_LABELS),
                None,
            )
            if back is not None:
                self.tap_node(back)
            self.sleep(0.4)
        raise CollectorBlockedError("navigation_failed", f"Could not reach {root_tab!r} tab in {self.bundle_id}.")


def _read_wechat_lqt_earnings(
    driver: _AppDriver,
    wallet_nodes: List[Dict[str, Any]],
    *,
    source_file: str,
    since: date,
    until: date,
) -> Tuple[List[CapturedEvent], List[Dict[str, Any]]]:
    lqt_btn = find_node(wallet_nodes, "零钱通", prefix=True)
    if lqt_btn is None:
        return [], wallet_nodes
    driver.tap_node(lqt_btn)
    try:
        detail_btn_nodes = driver.wait_for(
            lambda ns: find_node(ns, "资金明细") is not None,
            tries=12,
            pause=0.4,
            label="零钱通 资金明细",
        )
        detail_btn = find_node(detail_btn_nodes, "资金明细")
        if detail_btn is None:
            return [], wallet_nodes
        driver.tap_node(detail_btn)
        driver.sleep(0.8)
        events = parse_lingqiantong_earnings(
            driver.nodes(),
            driver.ocr(),
            source_file=source_file,
            since=since,
            until=until,
        )
    except CollectorBlockedError:
        events = []

    for _ in range(4):
        nodes = driver.nodes()
        if find_node(nodes, "账单", "Button") is not None:
            return events, nodes
        back = find_node(nodes, "关闭", "Button") or find_node(nodes, "返回", "Button")
        if back is not None:
            driver.tap_node(back)
        driver.sleep(0.5)
    return events, driver.wait_for(lambda ns: find_node(ns, "账单", "Button") is not None, label="WeChat 钱包")


def collect_wechat_detailed(
    client: ICtrlClient,
    *,
    collector_name: str,
    bundle_id: str,
    read_details: bool,
    read_balances: bool,
    lookback_days: int,
    max_pages: int,
    auth_wait_seconds: float,
    known_cache: KnownRowCache,
    dismiss_fn: Callable[..., Dict[str, Any]],
    device_info: Dict[str, Any],
    set_of_mark_selector: Optional[SetOfMarkSelector],
    visual_budget: VisualTapBudget,
    reference_dt: Optional[datetime] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[CapturedEvent]:
    """Collects WeChat wallet balances (零钱/零钱通), optional LQT earnings, and per-row bill details."""
    ref = reference_dt or datetime.now()
    today = ref.date()
    since = today - timedelta(days=max(1, int(lookback_days)))
    ts_str = ref.strftime("%Y-%m-%dT%H:%M:%S")
    source_file = f"events/{validate_collector_name(collector_name)}.jsonl"

    driver = _AppDriver(
        client,
        bundle_id=bundle_id,
        dismiss_fn=dismiss_fn,
        device_info=device_info,
        set_of_mark_selector=set_of_mark_selector,
        visual_budget=visual_budget,
        sleep_fn=sleep_fn,
    )
    root_nodes = driver.open_root("我")
    me_btn = find_node(root_nodes, "我", "Button")
    if me_btn is None:
        raise CollectorBlockedError("navigation_failed", "WeChat '我' tab not found.")
    driver.tap_node(me_btn)

    svc_nodes = driver.wait_for(
        lambda ns: any(find_node(ns, lbl, prefix=True) is not None for lbl in ("支付与服务", "服务", "支付")),
        label="WeChat 支付与服务",
    )
    svc_btn = next(
        (find_node(svc_nodes, lbl, prefix=True) for lbl in ("支付与服务", "服务", "支付") if find_node(svc_nodes, lbl, prefix=True) is not None),
        None,
    )
    if svc_btn is None:
        raise CollectorBlockedError("navigation_failed", "WeChat 支付与服务 button not found.")
    driver.tap_node(svc_btn)

    face_tries = max(16, int(auth_wait_seconds / 1.5) + 4) if auth_wait_seconds > 0 else 16
    wallet_entry_nodes = driver.wait_for(
        lambda ns: find_node(ns, "钱包", prefix=True) is not None,
        tries=face_tries,
        pause=1.5 if auth_wait_seconds > 0 else 0.4,
        label="WeChat 钱包 (waiting for Face ID)",
    )
    wallet_btn = find_node(wallet_entry_nodes, "钱包", prefix=True)
    if wallet_btn is None:
        raise CollectorBlockedError("navigation_failed", "WeChat 钱包 button not found.")
    driver.tap_node(wallet_btn)

    wallet_nodes = driver.wait_for(lambda ns: find_node(ns, "账单", "Button") is not None, label="WeChat 钱包页")
    events: List[CapturedEvent] = []
    if read_balances:
        lq_bal = next(
            (
                parse_voiceover_amount(str(n["label"]))
                for n in wallet_nodes
                if str(n.get("label") or "").startswith("零钱")
                and not str(n.get("label") or "").startswith("零钱通")
                and parse_voiceover_amount(str(n["label"])) is not None
            ),
            None,
        )
        if lq_bal is not None:
            events.append(_make_wallet_snapshot("wechat-wallet", ts_str, lq_bal, source_file))
        lqt_bal = next(
            (
                parse_voiceover_amount(str(n["label"]))
                for n in wallet_nodes
                if str(n.get("label") or "").startswith("零钱通")
                and parse_voiceover_amount(str(n["label"])) is not None
            ),
            None,
        )
        if lqt_bal is not None:
            events.append(_make_wallet_snapshot("wechat-lingqiantong", ts_str, lqt_bal, source_file))
        lqt_events, wallet_nodes = _read_wechat_lqt_earnings(
            driver, wallet_nodes, source_file=source_file, since=since, until=today
        )
        events.extend(lqt_events)

    bill_btn = find_node(wallet_nodes, "账单", "Button")
    if bill_btn is None:
        raise CollectorBlockedError("navigation_failed", "WeChat 账单 button not found.")
    driver.tap_node(bill_btn)

    is_list = lambda ns: any(parse_wechat_list_row(str(n.get("label") or ""), today) is not None for n in ns)
    nodes = driver.wait_for(is_list, tries=25, pause=0.8, label="WeChat 账单列表")

    tracker = ListTracker()
    misses: Dict[Tuple[str, float], int] = {}
    pages_scrolled = 0
    seen_ids: Set[str] = {ev.id for ev in events}

    while True:
        parsed_rows = [
            (n, parse_wechat_list_row(str(n.get("label") or ""), today))
            for n in nodes
            if n.get("type") == "Button"
        ]
        visible_rows = [
            (n, r)
            for n, r in parsed_rows
            if r is not None and float(n["y"]) >= 140.0 and float(n["y"]) + float(n["h"]) <= 950.0
        ]
        tracker.read([(r["key"], float(n["y"])) for n, r in visible_rows], scrolled=pages_scrolled > 0)

        pending = next(
            ((n, r) for n, r in visible_rows if not tracker.is_handled(tracker.row_id(r["key"], float(n["y"])))),
            None,
        )
        if pending is not None:
            node, row = pending
            rid = tracker.row_id(row["key"], float(node["y"]))
            if not (since <= row["date"] <= today):
                tracker.handled.append(rid)
                continue

            fp = f"wechat|{row['key']}"
            twins = sum(1 for _, r in visible_rows if r["key"] == row["key"])
            if read_details and twins == 1 and known_cache.contains(fp):
                tracker.handled.append(rid)
                continue

            if not read_details:
                ev = CapturedEvent(
                    channel="wechat",
                    kind="txn",
                    time=row["minute"].strftime("%Y-%m-%dT%H:%M:00"),
                    amount=row["amount"],
                    currency="CNY",
                    direction=row["direction"],
                    merchant=row["title"],
                    status="success",
                    source_file=source_file,
                )
                tracker.handled.append(rid)
                if ev.id not in seen_ids:
                    seen_ids.add(ev.id)
                    events.append(ev)
                continue

            driver.tap_node(node)
            try:
                detail_nodes = driver.wait_for(wechat_detail_ready, tries=14, pause=0.35, label="WeChat 账单详情")
                ev = parse_wechat_detail_event(row, pair_detail_fields(detail_nodes), source_file=source_file)
            except (CollectorBlockedError, ValueError):
                ev = None

            driver.swipe(direction="right", distance=300, x=2.0, y=500.0, velocity="precise")
            nodes = driver.wait_for(is_list, tries=16, pause=0.4, label="WeChat 账单列表")
            if ev is None:
                tracker.handled.append(rid)
                continue
            if not tracker.claim(ev.id, rid):
                events = [existing for existing in events if existing.id != ev.id]
                seen_ids.discard(ev.id)
                misses[rid] = misses.get(rid, 0) + 1
                if misses[rid] >= 3:
                    tracker.handled.append(rid)
                continue
            tracker.handled.append(rid)
            known_cache.stage(fp)
            if ev.id not in seen_ids:
                seen_ids.add(ev.id)
                events.append(ev)
            continue

        if any(r["date"] < since for _, r in visible_rows) or pages_scrolled >= max(1, max_pages):
            break
        page_res = driver.page_down()
        pages_scrolled += 1
        if page_res.get("moved") is False or page_res.get("at_end") is True:
            break
        nodes = driver.wait_for(is_list, tries=14, pause=0.4, label="WeChat 账单下一页")

    return events


def _back_to_alipay_mine(driver: _AppDriver) -> List[Dict[str, Any]]:
    for _ in range(5):
        nodes = driver.nodes()
        if find_node(nodes, "账单, ", "Button", prefix=True) is not None or find_node(nodes, "账单", "Button") is not None:
            return nodes
        back = find_node(nodes, "返回", "Button") or find_node(nodes, "我的", "Button")
        if back is not None:
            driver.tap_node(back)
        driver.sleep(0.6)
    raise CollectorBlockedError("navigation_failed", "Could not return to Alipay 我的 tab.")


def _read_alipay_balance_page(
    driver: _AppDriver,
    reader: Callable[[List[Dict[str, Any]]], Tuple[Any, ...]],
    *,
    tries: int = 12,
) -> Tuple[Any, ...]:
    values: Tuple[Any, ...] = (None,)
    for _ in range(max(1, tries)):
        values = reader(driver.ocr())
        if all(v is not None for v in values):
            return values
        driver.sleep(0.4)
    return values


def _read_alipay_balances(driver: _AppDriver, *, ts_str: str, source_file: str) -> List[CapturedEvent]:
    snapshots: List[CapturedEvent] = []

    # 1. 余额 + 余额宝 (可用 / 攒着)
    mine_nodes = _back_to_alipay_mine(driver)
    cash: Optional[str] = None
    usable: Optional[str] = None
    saved: Optional[str] = None

    bal_btn = find_node(mine_nodes, "余额, ", "Button", prefix=True) or find_node(mine_nodes, "余额", "Button")
    if bal_btn is not None:
        driver.tap_node(bal_btn)
        (cash,) = _read_alipay_balance_page(driver, lambda items: (ocr_amount_below(items, "可用余额"),))
        mine_nodes = _back_to_alipay_mine(driver)

    yb_btn = find_node(mine_nodes, "余额宝, ", "Button", prefix=True) or find_node(mine_nodes, "余额宝", "Button")
    if yb_btn is not None:
        driver.tap_node(yb_btn)
        usable, saved = _read_alipay_balance_page(driver, parse_yuebao_amounts)
        mine_nodes = _back_to_alipay_mine(driver)

    if cash is not None and usable is not None:
        total_wallet = f"{Decimal(cash) + Decimal(usable):.2f}"
        snapshots.append(_make_wallet_snapshot("alipay-balance", ts_str, total_wallet, source_file))
    elif cash is not None:
        snapshots.append(_make_wallet_snapshot("alipay-balance", ts_str, cash, source_file))
    if saved is not None:
        snapshots.append(_make_wallet_snapshot("alipay-yuebao", ts_str, saved, source_file))

    # 2. 花呗 (total - available -> signed negative liability balance)
    hb_btn = find_node(mine_nodes, "花呗, ", "Button", prefix=True) or find_node(mine_nodes, "花呗", "Button")
    if hb_btn is not None:
        driver.tap_node(hb_btn)
        (limit_item,) = _read_alipay_balance_page(driver, lambda items: (ocr_item_below(items, "我的额度"),))
        if isinstance(limit_item, dict):
            driver.tap_point(
                float(limit_item.get("center_x", limit_item.get("x", 0.0))),
                float(limit_item.get("center_y", limit_item.get("y", 0.0))),
            )
            available, total = _read_alipay_balance_page(
                driver,
                lambda items: (ocr_amount_below(items, "可用额度"), ocr_tagged_amount(items, "总计额度")),
            )
            if available is not None and total is not None:
                snapshots.append(
                    make_huabei_snapshot(available=available, total=total, timestamp=ts_str, source_file=source_file)
                )
        _back_to_alipay_mine(driver)

    return snapshots


def _read_alipay_detail(driver: _AppDriver, *, source_file: str) -> CapturedEvent:
    top_nodes = driver.wait_for(
        lambda ns: find_node(ns, "账单详情") is not None
        and (find_node(ns, "支付时间") is not None or find_node(ns, "创建时间") is not None),
        tries=14,
        pause=0.4,
        label="Alipay 账单详情",
    )
    nodes = top_nodes
    for _ in range(3):
        more = [n for n in nodes if n.get("type") == "Button" and n.get("label") == "更多" and float(n.get("w", 0)) > 300]
        if find_node(nodes, "订单号") is not None or not more:
            break
        driver.tap_node(more[0])
        driver.sleep(0.4)
        nodes = driver.nodes()
    ocr_items = driver.ocr() if find_node(nodes, "订单号") is None else []
    return parse_alipay_detail_event(top_nodes, nodes, ocr_items, source_file=source_file)


def collect_alipay_detailed(
    client: ICtrlClient,
    *,
    collector_name: str,
    bundle_id: str,
    read_details: bool,
    read_balances: bool,
    lookback_days: int,
    max_pages: int,
    known_cache: KnownRowCache,
    dismiss_fn: Callable[..., Dict[str, Any]],
    device_info: Dict[str, Any],
    set_of_mark_selector: Optional[SetOfMarkSelector],
    visual_budget: VisualTapBudget,
    reference_dt: Optional[datetime] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[CapturedEvent]:
    """Collects Alipay balances (余额/余额宝/花呗) and per-row bill details via OCR row-anchors."""
    ref = reference_dt or datetime.now()
    today = ref.date()
    since = today - timedelta(days=max(1, int(lookback_days)))
    ts_str = ref.strftime("%Y-%m-%dT%H:%M:%S")
    source_file = f"events/{validate_collector_name(collector_name)}.jsonl"

    driver = _AppDriver(
        client,
        bundle_id=bundle_id,
        dismiss_fn=dismiss_fn,
        device_info=device_info,
        set_of_mark_selector=set_of_mark_selector,
        visual_budget=visual_budget,
        sleep_fn=sleep_fn,
    )
    root_nodes = driver.open_root("我的")
    mine_btn = find_node(root_nodes, "我的", "Button")
    if mine_btn is None:
        raise CollectorBlockedError("navigation_failed", "Alipay '我的' tab not found.")
    driver.tap_node(mine_btn)
    driver.sleep(0.6)

    events: List[CapturedEvent] = []
    if read_balances:
        events.extend(_read_alipay_balances(driver, ts_str=ts_str, source_file=source_file))

    mine_nodes = _back_to_alipay_mine(driver)
    bill_btn = find_node(mine_nodes, "账单, ", "Button", prefix=True) or find_node(mine_nodes, "账单", "Button")
    if bill_btn is None:
        raise CollectorBlockedError("navigation_failed", "Alipay 账单 button not found.")
    driver.tap_node(bill_btn)

    tracker = ListTracker()
    misses: Dict[Tuple[str, float], int] = {}
    refreshed = False
    pages_scrolled = 0
    seen_ids: Set[str] = {ev.id for ev in events}

    while True:
        items: List[Dict[str, Any]] = []
        for _ in range(18):
            items = driver.ocr()
            if alipay_list_ready(items) and any(
                parse_alipay_list_time(str(i.get("label") or i.get("text") or ""), today) is not None
                for i in items
            ):
                break
            if any("账单详情" in str(i.get("label") or i.get("text") or "") for i in items):
                back = find_node(driver.nodes(), "返回", "Button")
                if back is not None:
                    driver.tap_node(back)
            driver.sleep(0.4)
        if not alipay_list_ready(items):
            raise CollectorBlockedError("unrecognized_screen", "Alipay bill list did not load.")
        if not refreshed:
            driver.swipe(**_ALIPAY_LIST_REFRESH)
            refreshed = True
            driver.sleep(1.5)
            continue

        tracker.read(
            [
                (str(i.get("label") or i.get("text") or ""), float(i.get("center_y", i.get("y", 0.0))))
                for i in items
                if 150.0 < float(i.get("center_y", i.get("y", 0.0))) < 890.0
            ],
            scrolled=pages_scrolled > 0,
        )
        time_rows = alipay_list_rows(items, today)

        def row_key(time_item: Dict[str, Any]) -> str:
            lbl = str(time_item.get("label") or time_item.get("text") or "").replace(" ", "")
            amt = alipay_list_amount(items, time_item) or "?"
            return f"{lbl}|{amt}"

        pending = next(
            (
                (item, day)
                for item, day in time_rows
                if not tracker.is_handled(
                    tracker.row_id(row_key(item), float(item.get("center_y", item.get("y", 0.0))))
                )
            ),
            None,
        )
        if pending is not None:
            item, day = pending
            key_str = row_key(item)
            cy = float(item.get("center_y", item.get("y", 0.0)))
            cx = float(item.get("center_x", item.get("x", 0.0)))
            rid = tracker.row_id(key_str, cy)
            if not (since <= day <= today):
                tracker.handled.append(rid)
                continue

            amount = alipay_list_amount(items, item)
            clock = str(item.get("label") or item.get("text") or "").replace(" ", "")[-5:]
            fp = f"alipay|{day.isoformat()}|{clock}|{amount or '?'}"
            twins = sum(1 for other, _ in time_rows if row_key(other) == key_str)
            if read_details and amount and twins == 1 and known_cache.contains(fp):
                tracker.handled.append(rid)
                continue

            if not read_details:
                tracker.handled.append(rid)
                continue

            driver.tap_point(cx, cy)
            try:
                ev = _read_alipay_detail(driver, source_file=source_file)
            except (CollectorBlockedError, ValueError):
                ev = None

            back_nodes = driver.wait_for(lambda ns: find_node(ns, "返回", "Button") is not None, label="Alipay 详情返回")
            back_btn = find_node(back_nodes, "返回", "Button")
            if back_btn is not None:
                driver.tap_node(back_btn)
            if ev is None:
                tracker.handled.append(rid)
                continue
            if not row_matches_alipay_detail(day, clock, amount, ev) or not tracker.claim(ev.id, rid):
                if ev.id not in tracker.owner:
                    events = [existing for existing in events if existing.id != ev.id]
                    seen_ids.discard(ev.id)
                misses[rid] = misses.get(rid, 0) + 1
                if misses[rid] >= 3:
                    tracker.handled.append(rid)
                continue
            tracker.handled.append(rid)
            known_cache.stage(fp)
            if ev.id not in seen_ids:
                seen_ids.add(ev.id)
                events.append(ev)
            continue

        if any(day < since for _, day in time_rows) or pages_scrolled >= max(1, max_pages):
            break
        driver.swipe(**_ALIPAY_LIST_SWIPE)
        pages_scrolled += 1
        driver.sleep(0.5)

    return events
