"""Tests for local iCTRL phone collector, navigation, raw text parsing, and anti-bot stops."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from kinako_collectors.collectors.ictrl_client import (
    ICtrlTransportError,
    extract_command_transport,
    parse_scan_output,
    select_scan_endpoints,
)
from kinako_collectors.collectors.ictrl_phone import (
    CollectorBlockedError,
    DEFAULT_MAX_DISMISS_ROUNDS,
    DeviceLockedError,
    ICtrlPhoneCollector,
    SubprocessICtrlClient,
    VisualTapBudget,
    dismiss_interruptions,
    parse_alipay_collection,
    parse_wechat_collection,
)
from kinako_collectors.collectors.ictrl_safety import (
    decode_png_rgb_rgba,
    encode_png_rgb_rgba,
)


def _make_solid_png(width: int, height: int, *, channels: int = 3) -> bytes:
    pixels = bytes([240] * (width * height * channels))
    return encode_png_rgb_rgba(width, height, channels, pixels)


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
        screenshot_bytes: Optional[bytes] = None,
    ) -> None:
        self._device_info = device_info
        self._states = list(screen_states)
        self._springboard_by_label = springboard_by_label or {}
        self._elements_by_label = elements_by_label or {}
        self._collections = list(collections or [])
        self._launch_response = launch_response if launch_response is not None else {"ok": True}
        self._tap_responder = tap_responder
        self._screenshot_bytes = screenshot_bytes if screenshot_bytes is not None else _make_solid_png(780, 1688)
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

    def collect(self, *, pages: int = 3, source: Optional[str] = None) -> Dict[str, Any]:
        self.collect_calls += 1
        if not self._collections:
            return {}
        return self._collections.pop(0)

    def screenshot(self) -> Optional[bytes]:
        self.screenshots_taken += 1
        return self._screenshot_bytes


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
        promo_state = {
            "promo_popup": {
                "buttons": [
                    {"label": "关闭", "ref": "close-1", "frame": {"x": 324, "y": 152, "width": 30, "height": 30}},
                ]
            },
            "settle": {"stable": False},
        }
        c_tap = FakeICtrlClient(
            device_info={"system": {"screen_locked": False, "width": 390, "height": 844}},
            screen_states=[promo_state, promo_state],
            tap_responder=lambda _t: {"blocked_by": "rate_limit"},
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            ICtrlPhoneCollector(collector_name="mac-ictrl", client=c_tap, apps=("wechat",)).collect()
        self.assertEqual(ctx.exception.reason, "rate_limit")
        self.assertEqual(c_tap.taps, [{"ref": "close-1"}])
        # Initial page_source + mandatory pre-tap page_source re-fetch; zero post-tap calls.
        self.assertEqual(c_tap.page_source_calls, 2)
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
            "promo_popup": {
                "buttons": [
                    {"label": "关闭", "ref": "close-btn", "frame": {"x": 324, "y": 152, "width": 30, "height": 30}},
                ]
            },
            "settle": {"stable": False},
        }
        client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False, "width": 390, "height": 844}},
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
        self.assertEqual(len(client.taps), DEFAULT_MAX_DISMISS_ROUNDS)
        self.assertEqual(client.collect_calls, 0)

    def test_dismisses_springboard_alert_by_ref_and_promo_safely_never_tapping_forbidden(self) -> None:
        sb_state = {"system_alert": True, "settle": {"stable": False}}
        promo_state = {
            "promo_popup": {
                "buttons": [
                    {"label": "立即领取", "ref": "promo-claim", "x": 200, "y": 500},
                    {"label": "取消订单", "ref": "promo-order", "x": 200, "y": 600},
                    {"label": "关闭", "x": 200, "y": 700},
                ]
            },
            "settle": {"stable": False},
        }
        client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False, "width": 390, "height": 844}},
            springboard_by_label={
                "取消": {
                    "ref": "sb-cancel-1",
                    "label": "取消",
                    "visibility": "visible",
                    "match_count": 1,
                    "frame": {"x": 120, "y": 420, "width": 100, "height": 44},
                },
            },
            screen_states=[
                sb_state,
                sb_state,  # pre-tap re-fetch confirms system_alert still active
                promo_state,
                promo_state,  # pre-tap re-fetch confirms promo still active & safe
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

    def test_tier1_and_springboard_require_pre_tap_refetch_and_bar_safety(self) -> None:
        dev_info = {"system": {"screen_locked": False, "width": 390, "height": 844}}

        # 1. Countdown promo disappears before pre-tap re-fetch -> 0 taps!
        c_gone = FakeICtrlClient(device_info=dev_info, screen_states=[{"settle": {"stable": True}}])
        res = dismiss_interruptions(
            c_gone,
            {"promo_popup": {"buttons": [{"label": "Close", "x": 200, "y": 500}]}},
            device_info=dev_info,
        )
        self.assertTrue(res["settle"]["stable"])
        self.assertEqual(c_gone.taps, [])
        self.assertEqual(c_gone.page_source_calls, 1)

        # 2. Tier 1 coordinate inside top 96pt bar MUST be rejected (0 taps).
        top_bar_promo = {"promo_popup": {"buttons": [{"label": "Close", "x": 300, "y": 50}]}}
        c_bar = FakeICtrlClient(device_info=dev_info, screen_states=[top_bar_promo])
        with self.assertRaises(CollectorBlockedError) as ctx_bar:
            dismiss_interruptions(c_bar, top_bar_promo, device_info=dev_info)
        self.assertEqual(ctx_bar.exception.reason, "unsafe_tap_clearance")
        self.assertEqual(c_bar.taps, [])

        # 3. SpringBoard alert disappears before pre-tap re-fetch -> 0 taps!
        c_sb_gone = FakeICtrlClient(
            device_info=dev_info,
            springboard_by_label={
                "取消": {
                    "ref": "sb-1",
                    "label": "取消",
                    "visibility": "visible",
                    "frame": {"x": 120, "y": 420, "width": 100, "height": 44},
                }
            },
            screen_states=[{"settle": {"stable": True}}],
        )
        res_sb = dismiss_interruptions(c_sb_gone, {"system_alert": True}, device_info=dev_info)
        self.assertTrue(res_sb["settle"]["stable"])
        self.assertEqual(c_sb_gone.taps, [])

        # 4. B1: Ref-only without geometry, point-to-frame shift, mixed safe frame + top-bar coords,
        #    and SpringBoard button shifting into top bar MUST all be rejected with 0 taps.
        ref_only_promo = {"promo_popup": {"buttons": [{"label": "Close", "ref": "r"}]}}
        c_ref = FakeICtrlClient(device_info=dev_info, screen_states=[ref_only_promo])
        with self.assertRaises(CollectorBlockedError) as ctx_ref:
            dismiss_interruptions(c_ref, ref_only_promo, device_info=dev_info)
        self.assertEqual(ctx_ref.exception.reason, "unsafe_tap_clearance")
        self.assertEqual(c_ref.taps, [])

        pt_promo = {"promo_popup": {"buttons": [{"label": "Close", "x": 120, "y": 310}]}}
        fr_promo = {"promo_popup": {"buttons": [{"label": "Close", "frame": {"x": 320, "y": 150, "width": 30, "height": 30}}]}}
        c_p2f = FakeICtrlClient(device_info=dev_info, screen_states=[fr_promo])
        with self.assertRaises(CollectorBlockedError) as ctx_p2f:
            dismiss_interruptions(c_p2f, pt_promo, device_info=dev_info)
        self.assertEqual(ctx_p2f.exception.reason, "overlay_shifted")
        self.assertEqual(c_p2f.taps, [])

        mixed_promo = {
            "promo_popup": {
                "buttons": [{"label": "Close", "frame": {"x": 320, "y": 150, "width": 30, "height": 30}, "x": 300, "y": 50}]
            }
        }
        c_mixed = FakeICtrlClient(device_info=dev_info, screen_states=[mixed_promo])
        with self.assertRaises(CollectorBlockedError) as ctx_mixed:
            dismiss_interruptions(c_mixed, mixed_promo, device_info=dev_info)
        self.assertEqual(ctx_mixed.exception.reason, "unsafe_tap_clearance")
        self.assertEqual(c_mixed.taps, [])

        sb_btn = {"label": "Cancel", "ref": "s", "frame": {"x": 200, "y": 330, "width": 80, "height": 40}}
        sb_moved = dict(sb_btn, frame={"x": 200, "y": 50, "width": 80, "height": 40})
        c_sb_shift = FakeICtrlClient(
            device_info=dev_info,
            springboard_by_label={"Cancel": sb_btn},
            screen_states=[{"system_alert": True, "buttons": [sb_moved]}],
        )
        with self.assertRaises(CollectorBlockedError) as ctx_sb_shift:
            dismiss_interruptions(c_sb_shift, {"system_alert": True, "buttons": [sb_btn]}, device_info=dev_info)
        self.assertEqual(ctx_sb_shift.exception.reason, "overlay_shifted")
        self.assertEqual(c_sb_shift.taps, [])

    def test_security_challenge_hard_stops_including_paginated_collect_and_no_false_positive_on_bills(self) -> None:
        for text in ("请输入图形验证码", "拖动滑块完成验证", "请输入支付密码", "Face ID 验证", "Confirm Payment"):
            client = FakeICtrlClient(
                device_info={"system": {"screen_locked": False, "width": 390, "height": 844}},
                screen_states=[
                    {
                        "covering_layer": True,
                        "title": text,
                        "promo_popup": {"buttons": [{"label": "关闭", "ref": "close-1"}]},
                    }
                ],
            )
            with self.assertRaises(CollectorBlockedError) as ctx:
                ICtrlPhoneCollector(collector_name="mac-ictrl", client=client, apps=("wechat",), navigate=False).collect()
            self.assertEqual(ctx.exception.reason, "security_challenge")
            self.assertEqual(client.taps, [])

        # B4: Security prompt inside paginated collect.pages (text AND elements) halts before launching 2nd app.
        for bad_page in ({"text": "Enter password"}, {"elements": [{"label": "Enter password"}]}):
            c_pages = FakeICtrlClient(
                device_info={"system": {"screen_locked": False}},
                screen_states=[{"settle": {"stable": True}}, {"settle": {"stable": True}}],
                collections=[
                    {"pages": [{"transactions": []}, bad_page]},
                    {"transactions": []},
                ],
            )
            with self.assertRaises(CollectorBlockedError) as ctx_pages:
                ICtrlPhoneCollector(
                    collector_name="mac-ictrl",
                    client=c_pages,
                    apps=("wechat", "alipay"),
                    navigate=False,
                ).collect()
            self.assertEqual(ctx_pages.exception.reason, "security_challenge")
            self.assertEqual(c_pages.launched, ["com.tencent.xin"])
            self.assertEqual(c_pages.collect_calls, 1)

        # Normal bills list mentioning a merchant like "智能密码锁" without an active overlay must NOT hard-stop.
        normal_client = FakeICtrlClient(
            device_info={"system": {"screen_locked": False}},
            screen_states=[{"settle": {"stable": True}, "text": "账单\n智能密码锁\n-50.00"}],
            collections=[
                {
                    "transactions": [
                        {
                            "time": "2026-04-15 10:00:00",
                            "amount": "-50.00",
                            "merchant": "智能密码锁",
                            "trade_no": "WX-LOCK-1",
                        }
                    ]
                }
            ],
        )
        events = ICtrlPhoneCollector(
            collector_name="mac-ictrl",
            client=normal_client,
            apps=("wechat",),
            navigate=False,
        ).collect()
        self.assertEqual(len(events), 1)

    def test_tier2_unlabeled_geometry_filters_images_nested_forbidden_screen_change_and_bars(self) -> None:
        dev_info = {"system": {"screen_locked": False, "width": 390, "height": 844}}

        # 1. Button inside top 96pt bar or within 24pt of forbidden button MUST be rejected.
        unsafe_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 120, "width": 330, "height": 480},
            "elements": [
                {"role": "button", "label": "", "ref": "in-nav-bar", "frame": {"x": 340, "y": 50, "width": 32, "height": 32}},
                {"role": "button", "label": "立即开通", "ref": "claim-btn", "frame": {"x": 115, "y": 560, "width": 160, "height": 44}},
                {"role": "button", "label": "", "ref": "too-close-x", "frame": {"x": 180, "y": 612, "width": 30, "height": 30}},
            ],
        }
        c_unsafe = FakeICtrlClient(device_info=dev_info, screen_states=[{"settle": {"stable": True}}])
        with self.assertRaises(CollectorBlockedError) as ctx_unsafe:
            dismiss_interruptions(c_unsafe, unsafe_state, device_info=dev_info)
        self.assertEqual(ctx_unsafe.exception.reason, "unrecognized_overlay")
        self.assertEqual(c_unsafe.taps, [])

        # 2. B2: Non-button image & nested forbidden child inside button container MUST be rejected.
        nested_bad_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
            "elements": [
                {"role": "image", "frame": {"x": 320, "y": 150, "width": 30, "height": 30}},
                {
                    "role": "button",
                    "frame": {"x": 300, "y": 140, "width": 70, "height": 60},
                    "children": [{"label": "Claim"}],
                },
            ],
        }
        c_nested = FakeICtrlClient(device_info=dev_info, screen_states=[nested_bad_state])
        with self.assertRaises(CollectorBlockedError) as ctx_nested:
            dismiss_interruptions(c_nested, nested_bad_state, device_info=dev_info)
        self.assertEqual(ctx_nested.exception.reason, "unrecognized_overlay")
        self.assertEqual(c_nested.taps, [])

        # Also reject unlabeled button overlapping parent container with nested forbidden child
        # (both when child lacks frame AND when child carries its own narrower text frame).
        for claim_child in ({"label": "Claim"}, {"label": "Claim", "frame": {"x": 190, "y": 150, "width": 60, "height": 20}}):
            nested_btn_state = {
                "covering_layer": True,
                "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
                "elements": [
                    {"role": "button", "ref": "inside-claim", "frame": {"x": 320, "y": 150, "width": 30, "height": 30}},
                    {
                        "role": "button",
                        "frame": {"x": 150, "y": 140, "width": 210, "height": 60},
                        "children": [claim_child],
                    },
                ],
            }
            c_nested2 = FakeICtrlClient(device_info=dev_info, screen_states=[nested_btn_state])
            with self.assertRaises(CollectorBlockedError) as ctx_nested2:
                dismiss_interruptions(c_nested2, nested_btn_state, device_info=dev_info)
            self.assertEqual(ctx_nested2.exception.reason, "unrecognized_overlay")
            self.assertEqual(c_nested2.taps, [])

        # B2: Roleless decorative descendant inside a normal `buttons` entry MUST NOT become a Tier 2 candidate.
        btn_child_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
            "buttons": [
                {
                    "role": "button",
                    "label": "Details",
                    "frame": {"x": 150, "y": 140, "width": 210, "height": 60},
                    "children": [{"frame": {"x": 320, "y": 150, "width": 30, "height": 30}}],
                }
            ],
        }
        c_btn_child = FakeICtrlClient(device_info=dev_info, screen_states=[btn_child_state])
        with self.assertRaises(CollectorBlockedError) as ctx_btn_child:
            dismiss_interruptions(c_btn_child, btn_child_state, device_info=dev_info)
        self.assertEqual(ctx_btn_child.exception.reason, "unrecognized_overlay")
        self.assertEqual(c_btn_child.taps, [])

        # Missing explicit overlay_frame MUST fail closed.
        no_overlay_frame = {
            "covering_layer": True,
            "elements": [{"role": "button", "ref": "stray-x", "frame": {"x": 324, "y": 152, "width": 30, "height": 30}}],
        }
        c_no_ov = FakeICtrlClient(device_info=dev_info, screen_states=[no_overlay_frame])
        with self.assertRaises(CollectorBlockedError) as ctx_no_ov:
            dismiss_interruptions(c_no_ov, no_overlay_frame, device_info=dev_info)
        self.assertEqual(ctx_no_ov.exception.reason, "unrecognized_overlay")
        self.assertEqual(c_no_ov.taps, [])

        # 3. B3: Screen bounds shrinking on pre-tap re-fetch MUST abort with overlay_shifted!
        lower_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
            "elements": [{"role": "button", "ref": "low-x", "frame": {"x": 180, "y": 610, "width": 30, "height": 30}}],
        }
        shrunk_state = dict(lower_state, screen={"width": 375, "height": 667})
        c_shrunk = FakeICtrlClient(device_info=dev_info, screen_states=[shrunk_state])
        with self.assertRaises(CollectorBlockedError) as ctx_shrunk:
            dismiss_interruptions(c_shrunk, lower_state, device_info=dev_info)
        self.assertEqual(ctx_shrunk.exception.reason, "overlay_shifted")
        self.assertEqual(c_shrunk.taps, [])

        # 4. Single valid clickable unlabeled close button >= 24pt from forbidden button taps by ref after pre-tap re-fetch.
        safe_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
            "elements": [
                {"role": "button", "label": "立即开通", "ref": "claim-btn", "frame": {"x": 115, "y": 480, "width": 160, "height": 44}},
                {"role": "button", "label": "", "ref": "safe-x-ref", "frame": {"x": 324, "y": 152, "width": 30, "height": 30}},
            ],
        }
        c_safe = FakeICtrlClient(
            device_info=dev_info,
            screen_states=[safe_state, {"settle": {"stable": True}}],
        )
        final = dismiss_interruptions(c_safe, safe_state, device_info=dev_info)
        self.assertTrue(final["settle"]["stable"])
        self.assertEqual(c_safe.taps, [{"ref": "safe-x-ref"}])
        self.assertEqual(c_safe.screenshots_taken, 0)

    def test_tier3_set_of_mark_renders_numbered_png_handles_race_shift_and_enforces_hard_1_tap_cap(self) -> None:
        dev_info = {"system": {"screen_locked": False, "width": 390, "height": 844}}

        # B5: Hard cap <= 1 cannot be raised above 1 via constructor or budget.
        with self.assertRaises(ValueError):
            VisualTapBudget(max_taps=2)
        with self.assertRaises(ValueError):
            ICtrlPhoneCollector(
                collector_name="mac-ictrl",
                client=FakeICtrlClient(device_info=dev_info, screen_states=[]),
                max_visual_taps=2,
            )

        two_candidates_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
            "elements": [
                {"role": "button", "label": "立即开通", "ref": "claim-btn", "frame": {"x": 115, "y": 460, "width": 160, "height": 44}},
                {"role": "button", "label": "", "ref": "top-right-x", "frame": {"x": 324, "y": 152, "width": 30, "height": 30}},
                {"role": "button", "label": "", "ref": "bottom-center-x", "frame": {"x": 180, "y": 608, "width": 30, "height": 30}},
            ],
        }

        # 1. Ambiguous 2 unlabeled candidates without selector fails closed.
        c_no_sel = FakeICtrlClient(device_info=dev_info, screen_states=[{"settle": {"stable": True}}])
        with self.assertRaises(CollectorBlockedError) as ctx_amb:
            dismiss_interruptions(c_no_sel, two_candidates_state, device_info=dev_info)
        self.assertEqual(ctx_amb.exception.reason, "unrecognized_overlay")
        self.assertEqual(c_no_sel.taps, [])

        # 2. Set-of-Mark renders valid annotated @2x PNG and selects candidate #2 cleanly.
        seen_pngs: List[bytes] = []
        seen_indices: List[List[int]] = []

        def pick_second(png: bytes, candidates, _state):
            seen_pngs.append(png)
            seen_indices.append([c.index for c in candidates])
            return 2

        c_som = FakeICtrlClient(
            device_info=dev_info,
            screen_states=[two_candidates_state, {"settle": {"stable": True}}],
            screenshot_bytes=_make_solid_png(780, 1688),
        )
        budget = VisualTapBudget(max_taps=1)
        res_state = dismiss_interruptions(
            c_som,
            two_candidates_state,
            device_info=dev_info,
            set_of_mark_selector=pick_second,
            visual_budget=budget,
        )
        self.assertTrue(res_state["settle"]["stable"])
        self.assertEqual(seen_indices, [[1, 2]])
        self.assertEqual(c_som.taps, [{"ref": "bottom-center-x"}])
        self.assertEqual(budget.used, 1)
        w, h, ch, px = decode_png_rgb_rgba(seen_pngs[0])
        self.assertEqual((w, h, ch), (780, 1688, 3))
        self.assertIn(bytes((220, 38, 38)), bytes(px))

        # 3. Exhausted visual tap budget (<=1 per run) immediately fails closed on a 2nd overlay.
        c_budget = FakeICtrlClient(device_info=dev_info, screen_states=[{"settle": {"stable": True}}])
        with self.assertRaises(CollectorBlockedError) as ctx_budget:
            dismiss_interruptions(
                c_budget,
                two_candidates_state,
                device_info=dev_info,
                set_of_mark_selector=pick_second,
                visual_budget=budget,
            )
        self.assertEqual(ctx_budget.exception.reason, "visual_tap_budget_exhausted")
        self.assertEqual(c_budget.taps, [])
        self.assertEqual(c_budget.screenshots_taken, 0)

        # 4. Pre-tap auto-dismissed race (countdown ad vanished during VLM latency) -> 0 taps!
        c_race = FakeICtrlClient(
            device_info=dev_info,
            screen_states=[{"settle": {"stable": True}}],
        )
        race_budget = VisualTapBudget(max_taps=1)
        race_final = dismiss_interruptions(
            c_race,
            two_candidates_state,
            device_info=dev_info,
            set_of_mark_selector=pick_second,
            visual_budget=race_budget,
        )
        self.assertTrue(race_final["settle"]["stable"])
        self.assertEqual(c_race.taps, [])
        self.assertEqual(race_budget.used, 0)

        # 5. Pre-tap frame shift > 2pt aborts tap cleanly!
        shifted_state = {
            "covering_layer": True,
            "overlay_frame": {"x": 30, "y": 140, "width": 330, "height": 440},
            "elements": [
                {"role": "button", "label": "立即开通", "ref": "claim-btn", "frame": {"x": 115, "y": 460, "width": 160, "height": 44}},
                {"role": "button", "label": "", "ref": "top-right-x", "frame": {"x": 324, "y": 152, "width": 30, "height": 30}},
                {"role": "button", "label": "", "ref": "bottom-center-x", "frame": {"x": 180, "y": 620, "width": 30, "height": 30}},
            ],
        }
        c_shift = FakeICtrlClient(device_info=dev_info, screen_states=[shifted_state])
        with self.assertRaises(CollectorBlockedError) as ctx_shift:
            dismiss_interruptions(
                c_shift,
                two_candidates_state,
                device_info=dev_info,
                set_of_mark_selector=pick_second,
            )
        self.assertEqual(ctx_shift.exception.reason, "overlay_shifted")
        self.assertEqual(c_shift.taps, [])

        # 6. Selector returning bool True or out-of-range index fails closed; corrupt CRC & aspect-mismatch PNG fail closed.
        for bad_choice in (True, 0, 99, "1"):
            c_bad = FakeICtrlClient(device_info=dev_info, screen_states=[two_candidates_state])
            with self.assertRaises(CollectorBlockedError) as ctx_bad:
                dismiss_interruptions(
                    c_bad,
                    two_candidates_state,
                    device_info=dev_info,
                    set_of_mark_selector=lambda _p, _c, _s, ch=bad_choice: ch,  # type: ignore[misc]
                )
            self.assertEqual(ctx_bad.exception.reason, "invalid_selector_choice")
            self.assertEqual(c_bad.taps, [])

        valid_png = bytearray(_make_solid_png(780, 1688))
        valid_png[20] ^= 0xFF  # Corrupt IHDR bytes without updating CRC
        with self.assertRaises(CollectorBlockedError) as ctx_crc:
            decode_png_rgb_rgba(bytes(valid_png))
        self.assertEqual(ctx_crc.exception.reason, "invalid_screenshot")

        c_bad_png = FakeICtrlClient(
            device_info=dev_info,
            screen_states=[two_candidates_state],
            screenshot_bytes=_make_solid_png(400, 400),
        )
        with self.assertRaises(CollectorBlockedError) as ctx_png:
            dismiss_interruptions(
                c_bad_png,
                two_candidates_state,
                device_info=dev_info,
                set_of_mark_selector=pick_second,
            )
        self.assertEqual(ctx_png.exception.reason, "invalid_screenshot")
        self.assertEqual(c_bad_png.taps, [])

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

    def test_real_ictrl_jsonrpc_envelope_items_source_tree_and_png_format_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "fake_jsonrpc_ictrl.py"
            png_b64 = __import__("base64").b64encode(_make_solid_png(780, 1688)).decode("ascii")
            helper.write_text(
                f"""import json, sys
assert sys.argv[1] == "call"
method = sys.argv[2]
params = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {{}}
if method == "device_info":
    result = {{"point_width": 390.0, "point_height": 844.0, "system": {{"screen_locked": False}}}}
elif method == "page_source":
    result = {{"source": "StaticText, label: '钱包', {{{{10, 100}}, {{80, 24}}}}\\nStaticText, label: '零钱 ¥420.80', {{{{10, 140}}, {{120, 24}}}}"}}
elif method == "collect":
    result = {{"items": [
        {{"text": "Harbor Tea,4月15日14点30分,支出38.50元", "type": "StaticText", "x": 16, "y": 200, "width": 350, "height": 44, "screen": 0}},
        {{"text": "Cedar Books\\n今天09:15\\n支出12.00元\\n交易成功", "type": "StaticText", "x": 16, "y": 260, "width": 350, "height": 44, "screen": 0}},
    ], "new_count": 2, "screens_read": 1, "at_end": True}}
elif method == "screenshot":
    assert params.get("format") == "png"
    result = {{"data": "{png_b64}", "format": "png", "pixel_width": 780, "pixel_height": 1688, "point_width": 390, "point_height": 844, "scale": 2}}
else:
    result = {{"ok": True}}
print(json.dumps({{"jsonrpc": "2.0", "id": 1, "result": result}}))
""",
                encoding="utf-8",
            )
            client = SubprocessICtrlClient([sys.executable, str(helper)])
            shot = client.screenshot()
            self.assertIsNotNone(shot)
            assert shot is not None
            self.assertTrue(shot.startswith(b"\x89PNG\r\n\x1a\n"))

            events = ICtrlPhoneCollector(
                collector_name="mac-ictrl",
                client=client,
                apps=("wechat",),
                navigate=False,
                reference_dt=datetime(2026, 4, 15, 18, 0, 0),
            ).collect()
            txns = [e for e in events if e.kind == "txn"]
            self.assertEqual(len(txns), 2)
            self.assertEqual((txns[0].merchant, txns[0].amount, txns[0].time), ("Harbor Tea", "38.50", "2026-04-15T14:30:00"))
            self.assertEqual((txns[1].merchant, txns[1].amount, txns[1].time), ("Cedar Books", "12.00", "2026-04-15T09:15:00"))

    def test_ocr_paging_alipay_prefix_nav_no_proxy_and_stop_server_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "fake_alipay_ocr.py"
            helper.write_text(
                """import json, os, sys
assert os.environ.get("no_proxy") == "*"
method = sys.argv[2]
params = json.loads(sys.argv[3]) if len(sys.argv) > 3 else {}
if method == "device_info":
    res = {"point_width": 440.0, "point_height": 956.0, "system": {"screen_locked": False}}
elif method == "find_element":
    eid = params.get("element_id")
    if eid == "我的":
        res = {"exists": True, "ref": "r-mine", "label": "我的", "visibility": "in_view"}
    elif eid == "账单, " and params.get("match") == "contains":
        res = {"exists": True, "ref": "r-bills", "label": "账单, Harbor Tea¥12.00", "visibility": "in_view"}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "not found"}}))
        sys.exit(0)
elif method == "page_source":
    res = {"channel": {"recommended": "ocr"}, "loading": False}
elif method == "screen_text":
    res = {"items": [
        {"label": "Harbor Tea -18.50", "center_x": 200, "center_y": 300},
        {"label": "Dining", "center_x": 100, "center_y": 330},
        {"label": "04-1514:30", "center_x": 100, "center_y": 360},
    ]}
elif method == "page":
    res = {"moved": False, "at_end": True}
elif method == "config" and params.get("stop_server") is True:
    res = {"stopped": True}
else:
    res = {"ok": True}
print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": res}))
""",
                encoding="utf-8",
            )
            client = SubprocessICtrlClient([sys.executable, str(helper)])
            stop_called: List[bool] = []
            orig_stop = client.stop_server

            def track_stop() -> None:
                stop_called.append(True)
                orig_stop()

            client.stop_server = track_stop  # type: ignore[method-assign]
            events = ICtrlPhoneCollector(
                collector_name="mac-ictrl",
                client=client,
                apps=("alipay",),
                pages=2,
                stop_server_after_run=True,
                reference_dt=datetime(2026, 4, 15, 18, 0, 0),
            ).collect()
            self.assertEqual(stop_called, [True])
            self.assertEqual(len(events), 1)
            self.assertEqual(
                (events[0].merchant, events[0].narration, events[0].amount, events[0].time),
                ("Harbor Tea", "Dining", "18.50", "2026-04-15T14:30:00"),
            )

    def test_scan_auto_discovery_lan_first_and_awdl_fallback(self) -> None:
        raw_scan = (
            "Test Phone (a1b2)            id=a1b2c3d4  LAN 10.0.0.5:8200, nearby (AWDL)  paired\n"
            "Other Phone (e5f6)           id=e5f67890  nearby (AWDL)\n"
        )
        devices = parse_scan_output(raw_scan)
        self.assertEqual(len(devices), 2)
        self.assertEqual(devices[0]["lan_host"], "10.0.0.5:8200")
        self.assertTrue(devices[0]["has_awdl"])
        self.assertTrue(devices[0]["paired"])

        # "auto" selects the unique paired device, preferring LAN before AWDL.
        self.assertEqual(
            select_scan_endpoints(devices, "auto"),
            [["--host", "10.0.0.5:8200"], ["--nearby", "a1b2c3d4"]],
        )
        # Explicit prefix selects the AWDL-only device.
        self.assertEqual(
            select_scan_endpoints(devices, "e5f6"),
            [["--nearby", "e5f67890"]],
        )
        # Multiple paired devices fail closed under "auto".
        two_paired = [
            {"name": "Phone A", "id": "aaaa1111", "lan_host": "10.0.0.5:8200", "has_awdl": True, "paired": True},
            {"name": "Phone B", "id": "bbbb2222", "lan_host": "10.0.0.6:8200", "has_awdl": True, "paired": True},
        ]
        with self.assertRaises(ICtrlTransportError):
            select_scan_endpoints(two_paired, "auto")

        base, host, nearby = extract_command_transport(["python3", "ictrl_rpc.py", "--nearby", "a1b2c3d4"])
        self.assertEqual((base, host, nearby), (["python3", "ictrl_rpc.py"], None, "a1b2c3d4"))

        # End-to-end SubprocessICtrlClient: tries LAN first, falls back to AWDL when LAN fails.
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "fake_scan_ictrl.py"
            helper.write_text(
                """import json, os, sys
assert os.environ.get("no_proxy") == "*"
args = sys.argv[1:]
if args[0] == "scan":
    print("Test Phone (a1b2)            id=a1b2c3d4  LAN 10.0.0.5:8200, nearby (AWDL)  paired")
    sys.exit(0)
if args[:2] == ["--host", "10.0.0.5:8200"] and args[2:4] == ["call", "device_info"]:
    sys.exit(1)
if args[:2] == ["--nearby", "a1b2c3d4"] and args[2:4] == ["call", "device_info"]:
    print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"system": {"screen_locked": False}}}))
    sys.exit(0)
sys.exit(2)
""",
                encoding="utf-8",
            )
            client = SubprocessICtrlClient([sys.executable, str(helper)], nearby_id="auto")
            info = client.probe_and_select_endpoint()
            self.assertEqual(info["system"]["screen_locked"], False)
            self.assertEqual(client.command[-2:], ["--nearby", "a1b2c3d4"])

    def test_wechat_a11y_button_suffix_and_voiceover_wallet_balance(self) -> None:
        ref = datetime(2026, 4, 15, 18, 0, 0)
        payload = {
            "items": [
                {"text": "零钱, 1,234点5 6元,按钮"},
                {"text": "零钱通, 0点00元,按钮"},
                {"text": "Harbor Tea,4月15日14点30分,支出38.50元,按钮"},
                {"text": "Maple Store,4月15日15点10分,收入12.00元,已全额退款,按钮"},
            ]
        }
        events = parse_wechat_collection(payload, collector_name="mac-ictrl", reference_dt=ref)
        txns = [e for e in events if e.kind == "txn"]
        snaps = [e for e in events if e.kind == "snapshot"]
        self.assertEqual(len(txns), 2)
        self.assertEqual((txns[0].merchant, txns[0].amount, txns[0].direction, txns[0].status), ("Harbor Tea", "38.50", "out", "success"))
        self.assertEqual((txns[1].merchant, txns[1].amount, txns[1].direction, txns[1].status), ("Maple Store", "12.00", "in", "refunded"))
        self.assertEqual(
            [(s.channel, s.balance_after) for s in snaps],
            [("wechat-wallet", "1234.56"), ("wechat-lingqiantong", "0.00")],
        )


if __name__ == "__main__":
    unittest.main()
