"""Tests for local iCTRL phone collector, navigation, raw text parsing, and anti-bot stops."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kinako_collectors.collectors.ictrl_phone import (
    CollectorBlockedError,
    DeviceLockedError,
    ICtrlPhoneCollector,
    SubprocessICtrlClient,
    dismiss_interruptions,
    parse_alipay_collection,
    parse_wechat_collection,
)


class FakeICtrlClient:
    def __init__(
        self,
        *,
        device_info: Dict[str, Any],
        screen_states: List[Dict[str, Any]],
        springboard_by_label: Optional[Dict[str, Dict[str, Any]]] = None,
        elements_by_label: Optional[Dict[str, Dict[str, Any]]] = None,
        collections: Optional[List[Dict[str, Any]]] = None,
        launch_response: Optional[Dict[str, Any]] = None,
        tap_responder: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self._device_info = device_info
        self._states = list(screen_states)
        self._springboard_by_label = springboard_by_label or {}
        self._elements_by_label = elements_by_label or {}
        self._collections = list(collections or [])
        self._launch_response = launch_response if launch_response is not None else {"ok": True}
        self._tap_responder = tap_responder
        self.taps: List[Dict[str, Any]] = []
        self.launched: List[str] = []
        self.springboard_queries: List[str] = []
        self.element_queries: List[str] = []
        self.collect_calls: int = 0
        self.page_source_calls: int = 0
        self.screenshots_taken: int = 0

    def device_info(self) -> Dict[str, Any]:
        return self._device_info

    def launch_app(self, bundle_id: str) -> Dict[str, Any]:
        self.launched.append(bundle_id)
        return self._launch_response

    def find_element(
        self,
        *,
        element_id: str,
        bundle_id: Optional[str] = None,
        match: Optional[str] = None,
    ) -> Dict[str, Any]:
        if bundle_id == "com.apple.springboard":
            self.springboard_queries.append(element_id)
            return self._springboard_by_label.get(element_id, {})
        self.element_queries.append(element_id)
        return self._elements_by_label.get(element_id, {})

    def tap(
        self,
        *,
        ref: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"ref": ref} if ref is not None else {"x": x, "y": y}
        self.taps.append(payload)
        if self._tap_responder is not None:
            return self._tap_responder(payload)
        return {"ok": True}

    def page_source(
        self,
        *,
        visible_only: bool = True,
        max_children: int = 50,
    ) -> Dict[str, Any]:
        self.page_source_calls += 1
        if not self._states:
            return {"settle": {"stable": True}}
        return self._states.pop(0)

    def collect(self, *, pages: int = 3) -> Dict[str, Any]:
        self.collect_calls += 1
        if not self._collections:
            return {}
        return self._collections.pop(0)

    def screenshot(self) -> Optional[bytes]:
        self.screenshots_taken += 1
        return b"PNG-FAKE"


class ICtrlPhoneTests(unittest.TestCase):
    def test_preflight_fails_when_screen_locked_or_unknown(self) -> None:
        bad_infos: List[Dict[str, Any]] = [
            {"system": {"screen_locked": True}},
            {"system": {"screen_locked": None}},
            {"system": {"screen_locked": "unknown"}},
            {"system": {}},
            {},
        ]
        for info in bad_infos:
            client = FakeICtrlClient(device_info=info, screen_states=[])
            collector = ICtrlPhoneCollector(collector_name="mac-ictrl", client=client)
            with self.assertRaises(DeviceLockedError, msg=f"Expected DeviceLockedError for {info!r}"):
                collector.collect()
            self.assertEqual(client.launched, [])

    def test_hard_stop_on_blocked_by_from_every_rpc_response_with_zero_subsequent_calls(self) -> None:
        # 1. device_info returns blocked_by
        c_dev = FakeICtrlClient(device_info={"blocked_by": "rate_limit"}, screen_states=[])
        with self.assertRaises(CollectorBlockedError) as ctx:
            ICtrlPhoneCollector(collector_name="mac-ictrl", client=c_dev, apps=("wechat",)).collect()
        self.assertEqual(ctx.exception.reason, "rate_limit")
        self.assertEqual(c_dev.launched, [])

        # 2. launch_app returns blocked_by
        c_launch = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            launch_response={"blocked_by": "captcha"},
            screen_states=[],
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            ICtrlPhoneCollector(collector_name="mac-ictrl", client=c_launch, apps=("wechat",)).collect()
        self.assertEqual(ctx.exception.reason, "captcha")
        self.assertEqual(c_launch.page_source_calls, 0)

        # 3. page_source returns captcha or rate_limit
        for reason in ("captcha", "rate_limit"):
            client = FakeICtrlClient(
                device_info={"system": {"screen_locked": False}},
                screen_states=[{"blocked_by": reason, "covering_layer": True}],
            )
            with self.assertRaises(CollectorBlockedError) as ctx:
                ICtrlPhoneCollector(collector_name="mac-ictrl", client=client, apps=("wechat",)).collect()
            self.assertEqual(ctx.exception.reason, reason)
            self.assertEqual(client.taps, [])
            self.assertEqual(client.collect_calls, 0)

        # 4. tap returns blocked_by=rate_limit during promo dismissal -> zero subsequent page_source/collect calls
        c_tap = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[
                {
                    "promo_popup": {"buttons": [{"label": "关闭", "ref": "close-1"}]},
                    "settle": {"stable": False},
                }
            ],
            tap_responder=lambda _t: {"blocked_by": "rate_limit"},
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            ICtrlPhoneCollector(collector_name="mac-ictrl", client=c_tap, apps=("wechat",)).collect()
        self.assertEqual(ctx.exception.reason, "rate_limit")
        self.assertEqual(c_tap.taps, [{"ref": "close-1"}])
        self.assertEqual(c_tap.page_source_calls, 1)
        self.assertEqual(c_tap.collect_calls, 0)

        # 5. find_element returns blocked_by during navigation -> stops immediately
        c_find = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[{"settle": {"stable": True}}],
            elements_by_label={"我": {"blocked_by": "rate_limit"}},
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            ICtrlPhoneCollector(collector_name="mac-ictrl", client=c_find, apps=("wechat",)).collect()
        self.assertEqual(ctx.exception.reason, "rate_limit")
        self.assertEqual(c_find.taps, [])
        self.assertEqual(c_find.collect_calls, 0)

    def test_exact_dismiss_whitelist_rejects_cancel_order_substring(self) -> None:
        # "取消订单" contains "取消" as a substring and MUST NEVER be tapped.
        state = {
            "promo_popup": {
                "buttons": [
                    {"label": "取消订单", "ref": "danger-cancel-order"},
                    {"label": "取消自动续费", "ref": "danger-cancel-sub"},
                ]
            },
            "settle": {"stable": False},
        }
        client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[{"settle": {"stable": True}}],
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            dismiss_interruptions(client, state)
        self.assertEqual(ctx.exception.reason, "unrecognized_overlay")
        self.assertEqual(client.taps, [])

        # SpringBoard returning "取消订单" or offscreen/ambiguous target must also be rejected.
        c_sb = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            springboard_by_label={
                "取消": {"ref": "sb-danger", "label": "取消订单"},
                "关闭": {"ref": "sb-off", "label": "关闭", "visibility": "offscreen"},
                "跳过": {
                    "ref": "sb-amb-1",
                    "label": "跳过",
                    "match_count": 2,
                    "alternatives": [{"ref": "sb-amb-2", "label": "跳过"}],
                },
            },
            screen_states=[{"system_alert": True}],
        )
        with self.assertRaises(CollectorBlockedError) as ctx_sb:
            dismiss_interruptions(c_sb, {"system_alert": True})
        self.assertEqual(ctx_sb.exception.reason, "system_alert")
        self.assertEqual(c_sb.taps, [])

    def test_persistent_popup_after_max_rounds_raises_persistent_overlay_never_collects(self) -> None:
        persistent_state = {
            "promo_popup": {"buttons": [{"label": "关闭", "ref": "close-btn"}]},
            "settle": {"stable": False},
        }
        client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[dict(persistent_state) for _ in range(10)],
            collections=[{"transactions": []}],
        )
        collector = ICtrlPhoneCollector(
            collector_name="mac-ictrl",
            client=client,
            apps=("wechat",),
            navigate=False,
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            collector.collect()
        self.assertEqual(ctx.exception.reason, "persistent_overlay")
        self.assertEqual(len(client.taps), 5)
        self.assertEqual(client.collect_calls, 0)

    def test_dismisses_springboard_alert_by_ref_and_promo_safely_never_tapping_forbidden(self) -> None:
        client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            springboard_by_label={
                "取消": {"ref": "sb-cancel-1", "label": "取消", "visibility": "visible", "match_count": 1},
            },
            screen_states=[
                {"system_alert": True, "settle": {"stable": False}},
                {
                    "promo_popup": {
                        "buttons": [
                            {"label": "立即领取", "ref": "promo-claim", "x": 200, "y": 500},
                            {"label": "取消订单", "ref": "promo-order", "x": 200, "y": 600},
                            {"label": "关闭", "x": 200, "y": 700},
                        ]
                    },
                    "settle": {"stable": False},
                },
                {"settle": {"stable": True}},
            ],
            collections=[
                {
                    "transactions": [
                        {
                            "time": "04-15 14:30",
                            "amount": "-38.50",
                            "merchant": "Harbor Tea",
                            "payment_method": "零钱",
                            "trade_no": "WX-1001",
                            "status": "支付成功",
                        }
                    ],
                    "wallets": [
                        {
                            "channel": "wechat-wallet",
                            "time": "2026-04-15T15:00:00",
                            "balance": "420.80",
                        }
                    ],
                }
            ],
        )
        collector = ICtrlPhoneCollector(
            collector_name="mac-ictrl",
            client=client,
            apps=("wechat",),
            navigate=False,
            reference_dt=datetime(2026, 4, 15, 16, 0, 0),
        )
        events = collector.collect()
        self.assertIn("取消", client.springboard_queries)
        self.assertEqual(client.taps, [{"ref": "sb-cancel-1"}, {"x": 200.0, "y": 700.0}])
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].id, "wechat:WX-1001")
        self.assertEqual(events[0].direction, "out")
        self.assertEqual(events[0].source_file, "events/mac-ictrl.jsonl")
        self.assertEqual(events[1].kind, "snapshot")
        self.assertEqual(events[1].balance_after, "420.80")
        self.assertIs(events[1].complete_day, False)

    def test_unrecognized_covering_layer_stops_by_default_and_supports_opt_in_locator(self) -> None:
        state = {"covering_layer": True, "close_candidates": [{"label": "立即开通", "x": 10, "y": 10}]}
        client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[{"settle": {"stable": True}}],
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            dismiss_interruptions(client, state, close_locator=None)
        self.assertEqual(ctx.exception.reason, "unrecognized_overlay")
        self.assertEqual(client.taps, [])
        self.assertEqual(client.screenshots_taken, 0)

        final_state = dismiss_interruptions(
            client,
            state,
            close_locator=lambda _st, _img: (350.0, 80.0),
        )
        self.assertTrue(final_state["settle"]["stable"])
        self.assertEqual(client.screenshots_taken, 1)
        self.assertEqual(client.taps, [{"x": 350.0, "y": 80.0}])

    def test_default_navigation_for_wechat_with_fallback_and_alipay_captures_wallet_balance(self) -> None:
        # WeChat using fallback "支付" when "服务" is absent, capturing wallet balance on "钱包".
        wechat_client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[
                {"settle": {"stable": True}},  # after launch
                {"settle": {"stable": True}},  # after "我"
                {"settle": {"stable": True}},  # after "支付"
                {"settle": {"stable": True}, "text": "钱包\n零钱\n¥420.80\n零钱通\n¥1,200.00"},  # after "钱包"
                {"settle": {"stable": True}},  # after "账单"
            ],
            elements_by_label={
                "我": {"ref": "wx-me", "label": "我", "visibility": "visible", "match_count": 1},
                "服务": {},
                "支付": {"ref": "wx-pay", "label": "支付", "visibility": "visible", "match_count": 1},
                "钱包": {"ref": "wx-wallet", "label": "钱包", "visibility": "visible", "match_count": 1},
                "账单": {"ref": "wx-bills", "label": "账单", "visibility": "visible", "match_count": 1},
            },
            collections=[
                {
                    "text": (
                        "账单\n2026年4月\n"
                        "Harbor Tea\n4月15日 14:30\n-38.50\n零钱\n支付成功\n"
                    )
                }
            ],
        )
        collector = ICtrlPhoneCollector(
            collector_name="mac-ictrl",
            client=wechat_client,
            apps=("wechat",),
            reference_dt=datetime(2026, 4, 15, 18, 0, 0),
        )
        events = collector.collect()
        self.assertEqual(
            wechat_client.taps,
            [{"ref": "wx-me"}, {"ref": "wx-pay"}, {"ref": "wx-wallet"}, {"ref": "wx-bills"}],
        )
        txns = [e for e in events if e.kind == "txn"]
        snaps = {e.channel: e.balance_after for e in events if e.kind == "snapshot"}
        self.assertEqual(len(txns), 1)
        self.assertEqual((txns[0].merchant, txns[0].amount, txns[0].direction), ("Harbor Tea", "38.50", "out"))
        self.assertEqual(snaps, {"wechat-wallet": "420.80", "wechat-lingqiantong": "1200.00"})

        # Alipay default navigation: "我的" -> "账单"
        alipay_client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[
                {"settle": {"stable": True}},
                {"settle": {"stable": True}, "text": "我的\n余额宝 850.25元\n花呗 -310.25"},
                {"settle": {"stable": True}},
            ],
            elements_by_label={
                "我的": {"ref": "ali-me", "label": "我的", "visibility": "visible"},
                "账单": {"ref": "ali-bills", "label": "账单", "visibility": "visible"},
            },
            collections=[{"text": "账单\n暂无账单"}],
        )
        ali_events = ICtrlPhoneCollector(
            collector_name="mac-ictrl",
            client=alipay_client,
            apps=("alipay",),
            reference_dt=datetime(2026, 4, 15, 18, 0, 0),
        ).collect()
        self.assertEqual(alipay_client.taps, [{"ref": "ali-me"}, {"ref": "ali-bills"}])
        self.assertEqual(
            {e.channel: e.balance_after for e in ali_events},
            {"alipay-yuebao": "850.25", "alipay-huabei": "-310.25"},
        )

        # Navigation rejects offscreen or ambiguous find_element results.
        amb_client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[{"settle": {"stable": True}}],
            elements_by_label={"我的": {"ref": "ali-me", "label": "我的", "match_count": 2}},
        )
        with self.assertRaises(CollectorBlockedError) as ctx_nav:
            ICtrlPhoneCollector(collector_name="mac-ictrl", client=amb_client, apps=("alipay",)).collect()
        self.assertEqual(ctx_nav.exception.reason, "navigation_failed")
        self.assertEqual(amb_client.taps, [])

    def test_raw_collect_text_parsing_empty_screen_and_unrecognized_screen_fail_closed(self) -> None:
        ref = datetime(2026, 4, 15, 18, 0, 0)

        # 1. Normal raw collect text across multiple pages (strings + dicts) with txns & balances.
        raw_payload = {
            "pages": [
                (
                    "账单\n2026年4月\n支出 ¥120.00 收入 ¥15.00\n"
                    "Harbor Tea\n04-15 14:30\n-38.50\n零钱\n支付成功\n交易单号:WX-RAW-1\n"
                    "2026-04-15 11:20 Cedar Books +15.00 退款成功 订单号:WX-RAW-2\n"
                ),
                {
                    "lines": [
                        "零钱 ¥420.80",
                        "Balance: $95.40",
                    ]
                },
            ]
        }
        parsed = parse_wechat_collection(raw_payload, collector_name="mac-ictrl", reference_dt=ref)
        txns = [e for e in parsed if e.kind == "txn"]
        snaps = [e for e in parsed if e.kind == "snapshot"]
        self.assertEqual(len(txns), 2)
        by_id = {e.id: e for e in txns}
        self.assertIn("wechat:WX-RAW-1", by_id)
        self.assertEqual(by_id["wechat:WX-RAW-1"].merchant, "Harbor Tea")
        self.assertEqual(by_id["wechat:WX-RAW-1"].amount, "38.50")
        self.assertEqual(by_id["wechat:WX-RAW-1"].direction, "out")
        self.assertEqual(by_id["wechat:WX-RAW-1"].payment_method, "零钱")
        self.assertIn("wechat:WX-RAW-2", by_id)
        self.assertEqual(by_id["wechat:WX-RAW-2"].direction, "in")
        self.assertEqual(by_id["wechat:WX-RAW-2"].status, "refunded")
        self.assertEqual(len(snaps), 2)
        self.assertEqual({(s.channel, s.balance_after, s.currency) for s in snaps}, {
            ("wechat-wallet", "420.80", "CNY"),
            ("wechat-wallet", "95.40", "USD"),
        })

        # 2. Explicit empty bill screens return [] validly.
        for marker in ("暂无账单", "暂无交易记录", "暂无记录", "No transactions", "No records"):
            self.assertEqual(
                parse_alipay_collection({"text": f"账单\n{marker}"}, reference_dt=ref),
                [],
            )

        # 3. Payment method lines immediately followed by signed transaction amounts (`-¥35.00` / `-35.00元`)
        #    inside bill lists must parse as transactions and NEVER as fake negative wallet snapshots,
        #    even when a status line sits between the amount and timestamp.
        for bill_text in (
            "账单\n2026年4月\nHarbor Tea\n04-15 09:15\n零钱\n-¥35.00\n支付成功\n",
            "账单\n2026年4月\nHarbor Tea\n零钱\n-35.00元\n04-15 09:15\n",
            "账单\n2026年4月\nHarbor Tea\n零钱\n-¥35.00\n支付成功\n04-15 09:15\n",
        ):
            bill_events = parse_wechat_collection({"text": bill_text}, reference_dt=ref)
            self.assertEqual(len(bill_events), 1, f"Unexpected events for {bill_text!r}: {bill_events}")
            self.assertEqual(bill_events[0].kind, "txn")
            self.assertEqual(bill_events[0].amount, "35.00")
            self.assertEqual(bill_events[0].direction, "out")
            self.assertEqual(bill_events[0].merchant, "Harbor Tea")
            self.assertEqual(bill_events[0].payment_method, "零钱")

        huabei_events = parse_alipay_collection({"text": "我的\n花呗\n-¥310.25\n"}, reference_dt=ref)
        self.assertEqual(len(huabei_events), 1)
        self.assertEqual((huabei_events[0].kind, huabei_events[0].channel, huabei_events[0].balance_after), ("snapshot", "alipay-huabei", "-310.25"))

        # 4. Unrecognized screens (including generic list footers like "没有更多了" on non-bill tabs) MUST fail closed!
        for bad_payload in (
            {},
            {"text": "微信\n通讯录\n发现\n朋友圈\n聊天记录"},
            {"text": "微信\n通讯录\n朋友圈\n没有更多了\n"},
            {"pages": [{"text": "首页 扫一扫 收付款 出行"}]},
        ):
            with self.assertRaises(CollectorBlockedError) as ctx:
                parse_wechat_collection(bad_payload, reference_dt=ref)
            self.assertEqual(ctx.exception.reason, "unrecognized_screen")

    def test_springboard_queries_require_exact_match_and_non_empty_verified_label(self) -> None:
        recorded_queries: List[Tuple[str, Optional[str], Optional[str]]] = []

        class UnlabeledSpringBoardClient:
            def __init__(self) -> None:
                self.taps: List[Dict[str, Any]] = []

            def device_info(self) -> Dict[str, Any]:
                return {"system": {"screen_locked": False}}

            def launch_app(self, bundle_id: str) -> Dict[str, Any]:
                return {"ok": True}

            def find_element(
                self,
                *,
                element_id: str,
                bundle_id: Optional[str] = None,
                match: Optional[str] = None,
            ) -> Dict[str, Any]:
                recorded_queries.append((element_id, bundle_id, match))
                if bundle_id == "com.apple.springboard" and element_id == "取消":
                    # Missing explicit label must be rejected even with match_count=1.
                    return {"ref": "sb-unlabeled-ref", "match_count": 1}
                return {}

            def tap(
                self,
                *,
                ref: Optional[str] = None,
                x: Optional[float] = None,
                y: Optional[float] = None,
            ) -> Dict[str, Any]:
                self.taps.append({"ref": ref, "x": x, "y": y})
                return {"ok": True}

            def page_source(self, *, visible_only: bool = True, max_children: int = 50) -> Dict[str, Any]:
                return {"settle": {"stable": True}}

            def collect(self, *, pages: int = 3) -> Dict[str, Any]:
                return {}

            def screenshot(self) -> Optional[bytes]:
                return None

        client = UnlabeledSpringBoardClient()
        with self.assertRaises(CollectorBlockedError) as ctx:
            dismiss_interruptions(client, {"system_alert": True})
        self.assertEqual(ctx.exception.reason, "system_alert")
        self.assertEqual(client.taps, [])
        self.assertTrue(len(recorded_queries) > 0)
        self.assertTrue(all(match == "exact" for _, _, match in recorded_queries))

    def test_alipay_and_wechat_structured_parsers(self) -> None:
        ref = datetime(2026, 4, 15, 18, 0, 0)
        alipay_events = parse_alipay_collection(
            {
                "transactions": [
                    {
                        "time": "2026-04-15 11:20:00",
                        "amount": "+15.00",
                        "merchant": "Cedar Books",
                        "narration": "Refund",
                        "trade_no": "ALI-9002",
                        "status": "退款成功",
                    }
                ],
                "snapshots": [
                    {
                        "channel": "alipay-huabei",
                        "time": "2026-04-15T18:00:00",
                        "balance_after": "-310.25",
                    }
                ],
            },
            collector_name="mac-ictrl",
            reference_dt=ref,
        )
        self.assertEqual(len(alipay_events), 2)
        self.assertEqual(alipay_events[0].direction, "in")
        self.assertEqual(alipay_events[0].status, "refunded")
        self.assertEqual(alipay_events[1].kind, "snapshot")
        self.assertEqual(alipay_events[1].amount, "-310.25")
        self.assertIs(alipay_events[1].complete_day, False)

        wechat_events = parse_wechat_collection(
            {"rows": [{"time": "4月15日 09:10", "amount": "12.50", "direction": "支出", "merchant": "Harbor Tea"}]},
            collector_name="mac-ictrl",
            reference_dt=ref,
        )
        self.assertEqual(len(wechat_events), 1)
        self.assertEqual(wechat_events[0].time, "2026-04-15T09:10:00")

    def test_subprocess_ictrl_client_uses_genuine_ictrl_call_cli_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "fake_ictrl.py"
            helper.write_text(
                """import json, sys
assert sys.argv[1] == "call", f"expected 'call', got {sys.argv[1:]}"
method = sys.argv[2]
params = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
if method == "device_info":
    print(json.dumps({"system": {"screen_locked": False}}))
elif method == "find_element":
    eid = params["element_id"]
    print(json.dumps({"ref": f"ref-{eid}", "label": eid, "visibility": "visible", "match_count": 1}))
elif method == "page_source":
    assert params.get("visible_only") is True
    assert params.get("max_children") == 50
    print(json.dumps({"settle": {"stable": True}}))
elif method == "collect":
    assert params == {"pages": 2}
    print(json.dumps({
        "transactions": [{
            "time": "2026-04-15 10:00:00",
            "amount": "-19.90",
            "merchant": "Harbor Tea",
            "trade_no": "WX-SUB-1"
        }]
    }))
else:
    print(json.dumps({"ok": True}))
""",
                encoding="utf-8",
            )
            client = SubprocessICtrlClient([sys.executable, str(helper)])
            collector = ICtrlPhoneCollector(
                collector_name="mac-ictrl",
                client=client,
                apps=("wechat",),
                pages=2,
            )
            events = collector.collect()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].id, "wechat:WX-SUB-1")


if __name__ == "__main__":
    unittest.main()
