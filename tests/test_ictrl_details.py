"""Unit tests for WeChat/Alipay detail-page parsers, wallet balance readers, and row-anchored Alipay OCR."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import unittest

from kinako_collectors.collectors.ictrl_details import (
    KnownRowCache,
    ListTracker,
    alipay_list_rows,
    make_huabei_snapshot,
    ocr_amount_below,
    ocr_tagged_amount,
    pair_detail_fields,
    parse_alipay_detail_event,
    parse_lingqiantong_earnings,
    parse_source_nodes,
    parse_voiceover_amount,
    parse_wechat_detail_event,
    parse_wechat_list_row,
    parse_yuebao_amounts,
    row_matches_alipay_detail,
)
from kinako_collectors.collectors.ictrl_parser import parse_alipay_collection
from kinako_collectors.collectors.ictrl_phone import ICtrlPhoneCollector


class AlipayOCRRegressionTests(unittest.TestCase):
    def test_row_anchored_alipay_ocr_never_mixes_yuebao_yield_with_summary_or_chrome(self) -> None:
        # Reproduces the real Alipay bill OCR layout where `+` is dropped from `0.01`,
        # sticky header prints `收入 200.00`, and chrome/icons OCR as `• 搜索交易记录`, `6`, `退`.
        payload = {
            "ocr_items": [
                {"label": "• 搜索交易记录", "center_x": 160, "center_y": 80},
                {"label": "自贴纸待领取〉", "center_x": 200, "center_y": 110},
                {"label": "支出 ¥763.00 收入 ¥200.00", "center_x": 180, "center_y": 160},
                # Row 1: 余额宝-收益发放 +0.01 (OCR drops leading `+`)
                {"label": "余额宝-收益发放", "center_x": 120, "center_y": 260},
                {"label": "0.01", "center_x": 340, "center_y": 260},
                {"label": "投资理财", "center_x": 110, "center_y": 288},
                {"label": "今天 03:04", "center_x": 110, "center_y": 316},
                # Row 2: outgoing purchase with icon artifact `6`
                {"label": "6", "center_x": 30, "center_y": 380},
                {"label": "Harbor Roasters", "center_x": 135, "center_y": 380},
                {"label": "-40.46", "center_x": 340, "center_y": 380},
                {"label": "䬸饮美食", "center_x": 110, "center_y": 408},
                {"label": "昨天 23:52", "center_x": 110, "center_y": 436},
                # Row 3: refund with icon artifact `退` and unsigned `21.20`
                {"label": "退", "center_x": 30, "center_y": 500},
                {"label": "退款-Maple Kitchen", "center_x": 140, "center_y": 500},
                {"label": "+21.20", "center_x": 340, "center_y": 500},
                {"label": "12-28 18:17", "center_x": 110, "center_y": 556},
            ]
        }
        ref = datetime(2026, 12, 30, 21, 30, 0)
        events = parse_alipay_collection(payload, collector_name="mac-ictrl", reference_dt=ref)
        self.assertEqual(len(events), 3)

        yield_ev = events[0]
        self.assertEqual(yield_ev.merchant, "余额宝-收益发放")
        self.assertEqual(yield_ev.amount, "0.01")
        self.assertEqual(yield_ev.direction, "in")
        self.assertEqual(yield_ev.time, "2026-12-30T03:04:00")

        coffee_ev = events[1]
        self.assertEqual(coffee_ev.merchant, "Harbor Roasters")
        self.assertEqual(coffee_ev.amount, "40.46")
        self.assertEqual(coffee_ev.direction, "out")
        self.assertEqual(coffee_ev.time, "2026-12-29T23:52:00")

        refund_ev = events[2]
        self.assertEqual(refund_ev.merchant, "退款-Maple Kitchen")
        self.assertEqual(refund_ev.amount, "21.20")
        self.assertEqual(refund_ev.direction, "in")
        self.assertEqual(refund_ev.time, "2026-12-28T18:17:00")


class DetailAndBalanceParserTests(unittest.TestCase):
    def test_wechat_detail_event_extracts_payment_method_narration_and_trade_no(self) -> None:
        today = date(2026, 12, 30)
        row = parse_wechat_list_row("扫二维码付款-给Harbor Coffee,12月30日09点15分,支出28.50元,按钮", today)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["amount"], "28.50")
        self.assertEqual(row["direction"], "out")

        source = "\n".join([
            "StaticText, label: '当前状态', {{20.0, 200.0}, {60.0, 20.0}}",
            "StaticText, label: '支付成功', {{140.0, 200.0}, {80.0, 20.0}}",
            "StaticText, label: '商品', {{20.0, 230.0}, {40.0, 20.0}}",
            "StaticText, label: '拿铁大杯', {{140.0, 230.0}, {100.0, 20.0}}",
            "StaticText, label: '支付时间', {{20.0, 260.0}, {60.0, 20.0}}",
            "StaticText, label: '2026年12月30日 09:15:42', {{140.0, 260.0}, {180.0, 20.0}}",
            "StaticText, label: '支付方式', {{20.0, 290.0}, {60.0, 20.0}}",
            "StaticText, label: '工商银行储蓄卡(1234)', {{140.0, 290.0}, {180.0, 20.0}}",
            "StaticText, label: '交易单号', {{20.0, 320.0}, {60.0, 20.0}}",
            "StaticText, label: '4200002026123000000001', {{140.0, 320.0}, {220.0, 20.0}}",
        ])
        fields = pair_detail_fields(parse_source_nodes(source))
        ev = parse_wechat_detail_event(row, fields, source_file="events/mac-ictrl.jsonl")
        self.assertEqual(ev.merchant, "Harbor Coffee")
        self.assertEqual(ev.narration, "拿铁大杯")
        self.assertEqual(ev.payment_method, "工商银行储蓄卡(1234)")
        self.assertEqual(ev.time, "2026-12-30T09:15:42")
        self.assertEqual(ev.trade_no, "4200002026123000000001")

    def test_alipay_detail_event_extracts_payment_method_and_tmall_refund_suffix(self) -> None:
        source = "\n".join([
            "StaticText, label: '账单详情', {{160.0, 50.0}, {80.0, 20.0}}",
            "StaticText, label: 'Maple Electronics', {{120.0, 110.0}, {160.0, 24.0}}",
            "StaticText, label: '收入120.00元', {{130.0, 150.0}, {120.0, 28.0}}",
            "StaticText, label: '退款成功', {{150.0, 185.0}, {80.0, 20.0}}",
            "StaticText, label: '退款方式', {{20.0, 240.0}, {60.0, 20.0}}",
            "StaticText, label: '花呗', {{140.0, 240.0}, {80.0, 20.0}}",
            "StaticText, label: '商品说明', {{20.0, 270.0}, {60.0, 20.0}}",
            "StaticText, label: 'USB-C Cable Refund', {{140.0, 270.0}, {160.0, 20.0}}",
            "StaticText, label: '创建时间', {{20.0, 300.0}, {60.0, 20.0}}",
            "StaticText, label: '2026-12-30 14:22:08', {{140.0, 300.0}, {180.0, 20.0}}",
            "StaticText, label: '订单号', {{20.0, 330.0}, {60.0, 20.0}}",
            "StaticText, label: '202612302200140000001234', {{140.0, 330.0}, {220.0, 20.0}}",
            "StaticText, label: '商家订单号', {{20.0, 360.0}, {70.0, 20.0}}",
            "StaticText, label: 'T200P998877', {{140.0, 360.0}, {140.0, 20.0}}",
        ])
        nodes = parse_source_nodes(source)
        ev = parse_alipay_detail_event(nodes, nodes, [], source_file="events/mac-ictrl.jsonl")
        self.assertEqual(ev.direction, "in")
        self.assertEqual(ev.amount, "120.00")
        self.assertEqual(ev.payment_method, "花呗")
        self.assertEqual(ev.trade_no, "202612302200140000001234_998877")
        self.assertTrue(row_matches_alipay_detail(date(2026, 12, 30), "14:22", "+120.00", ev))

    def test_wallet_balances_voiceover_yuebao_huabei_and_lqt_earnings(self) -> None:
        self.assertEqual(parse_voiceover_amount("零钱, 334点7 0元"), "334.70")
        self.assertEqual(parse_voiceover_amount("零钱通, 1,250点0 5元"), "1250.05")

        yuebao_ocr = [
            {"label": "可用 20.37", "center_x": 100, "center_y": 240},
            {"label": "攪着 609.51", "center_x": 240, "center_y": 242},
        ]
        self.assertEqual(parse_yuebao_amounts(yuebao_ocr), ("20.37", "609.51"))

        cash_ocr = [
            {"label": "可用余额", "center_x": 180, "center_y": 180},
            {"label": "85.10", "center_x": 185, "center_y": 225},
        ]
        self.assertEqual(ocr_amount_below(cash_ocr, "可用余额"), "85.10")

        huabei_ocr = [
            {"label": "可用额度", "center_x": 180, "center_y": 160},
            {"label": "9,500.00", "center_x": 182, "center_y": 210},
            {"label": "总计额度 10,000.00", "center_x": 180, "center_y": 270},
        ]
        avail = ocr_amount_below(huabei_ocr, "可用额度")
        total = ocr_tagged_amount(huabei_ocr, "总计额度")
        self.assertEqual((avail, total), ("9500.00", "10000.00"))
        assert avail and total
        hb_snap = make_huabei_snapshot(
            available=avail,
            total=total,
            timestamp="2026-12-30T21:30:00",
            source_file="events/mac-ictrl.jsonl",
        )
        self.assertEqual(hb_snap.channel, "alipay-huabei")
        self.assertEqual(hb_snap.balance_after, "-500.00")

        zero_snap = make_huabei_snapshot(
            available="10000.00",
            total="10000.00",
            timestamp="2026-12-30T21:30:00",
            source_file="events/mac-ictrl.jsonl",
        )
        self.assertEqual(zero_snap.balance_after, "0.00")

        lqt_nodes = parse_source_nodes(
            "Button, label: '收益入账。05点12分03秒.收入¥0.42.余额¥1250.47.', {{16.0, 220.0}, {360.0, 60.0}}"
        )
        lqt_ocr = [{"label": "2026-12-30 05:12:03", "center_x": 100, "center_y": 240}]
        lqt_events = parse_lingqiantong_earnings(
            lqt_nodes,
            lqt_ocr,
            source_file="events/mac-ictrl.jsonl",
            since=date(2026, 12, 29),
            until=date(2026, 12, 30),
        )
        self.assertEqual(len(lqt_events), 1)
        self.assertEqual(lqt_events[0].channel, "wechat-lingqiantong")
        self.assertEqual(lqt_events[0].amount, "0.42")
        self.assertEqual(lqt_events[0].balance_after, "1250.47")

    def test_list_tracker_claim_and_known_row_cache_stage_commit(self) -> None:
        tracker = ListTracker()
        r1 = tracker.row_id("rowA", 200.0)
        r2 = tracker.row_id("rowB", 300.0)
        self.assertTrue(tracker.claim("id-1", r1))
        tracker.handled.append(r1)
        # Mistap: r2 claims same id-1 -> releases r1 and returns False.
        self.assertFalse(tracker.claim("id-1", r2))
        self.assertFalse(tracker.is_handled(r1))

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "known.json"
            cache = KnownRowCache(cache_path)
            cache.stage("wechat|row1")
            self.assertFalse(cache.contains("wechat|row1"))
            cache.commit()
            reloaded = KnownRowCache(cache_path)
            self.assertTrue(reloaded.contains("wechat|row1"))


class DetailedCollectorMockTests(unittest.TestCase):
    def test_detailed_wechat_collector_captures_balances_details_and_skips_known_on_second_run(self) -> None:
        class FakeDetailedClient:
            def __init__(self) -> None:
                self.screen = "root"
                self.detail_taps = 0

            def device_info(self):
                return {"system": {"screen_locked": False}, "screen": {"width": 393, "height": 852}}

            def launch_app(self, bundle_id: str):
                self.screen = "root"
                return {"ok": True}

            def page_source(self, *, visible_only: bool = True, max_children: int = 50, bundle_id=None):
                sources = {
                    "root": "Button, label: '我', {{300.0, 800.0}, {60.0, 40.0}}",
                    "me": "Button, label: '支付与服务', {{20.0, 220.0}, {340.0, 44.0}}",
                    "services": "Button, label: '钱包', {{200.0, 140.0}, {160.0, 60.0}}",
                    "wallet": "\n".join([
                        "Button, label: '账单', {{310.0, 50.0}, {60.0, 30.0}}",
                        "Button, label: '零钱, 334点7 0元', {{20.0, 200.0}, {340.0, 50.0}}",
                        "Button, label: '零钱通, 1200点0 0元', {{20.0, 260.0}, {340.0, 50.0}}",
                    ]),
                    "lqt": "\n".join([
                        "Button, label: '返回', {{10.0, 50.0}, {50.0, 30.0}}",
                        "Button, label: '资金明细', {{280.0, 50.0}, {80.0, 30.0}}",
                    ]),
                    "lqt_detail": "\n".join([
                        "Button, label: '关闭', {{10.0, 50.0}, {50.0, 30.0}}",
                        "Button, label: '收益入账。05点00分00秒.收入¥0.35.余额¥1200.35.', {{16.0, 200.0}, {360.0, 60.0}}",
                    ]),
                    "bills": "\n".join([
                        "Button, label: '美团,12月30日12点10分,支出38.00元,按钮', {{16.0, 240.0}, {360.0, 60.0}}",
                        "Button, label: '旧消费,12月20日12点10分,支出10.00元,按钮', {{16.0, 320.0}, {360.0, 60.0}}",
                    ]),
                    "detail": "\n".join([
                        "StaticText, label: '当前状态', {{20.0, 200.0}, {60.0, 20.0}}",
                        "StaticText, label: '支付成功', {{140.0, 200.0}, {80.0, 20.0}}",
                        "StaticText, label: '支付时间', {{20.0, 240.0}, {60.0, 20.0}}",
                        "StaticText, label: '2026年12月30日 12:10:05', {{140.0, 240.0}, {180.0, 20.0}}",
                        "StaticText, label: '支付方式', {{20.0, 280.0}, {60.0, 20.0}}",
                        "StaticText, label: '招商银行信用卡(1234)', {{140.0, 280.0}, {180.0, 20.0}}",
                        "StaticText, label: '交易单号', {{20.0, 320.0}, {60.0, 20.0}}",
                        "StaticText, label: '4200002026123000000999', {{140.0, 320.0}, {220.0, 20.0}}",
                    ]),
                }
                return {"source": sources[self.screen], "settle": {"stable": True}}

            def screen_text(self):
                if self.screen == "lqt_detail":
                    return {"items": [{"label": "2026-12-30 05:00:00", "center_x": 100, "center_y": 230}]}
                return {"items": []}

            def tap(self, *, ref=None, x=None, y=None):
                if self.screen == "root":
                    self.screen = "me"
                elif self.screen == "me":
                    self.screen = "services"
                elif self.screen == "services":
                    self.screen = "wallet"
                elif self.screen == "wallet":
                    self.screen = "bills" if (y or 0) < 100 else "lqt"
                elif self.screen == "lqt":
                    self.screen = "lqt_detail" if (x or 0) > 150 else "wallet"
                elif self.screen == "lqt_detail":
                    self.screen = "lqt"
                elif self.screen == "bills":
                    self.detail_taps += 1
                    self.screen = "detail"
                return {"ok": True}

            def swipe(self, *, direction: str, distance: int, x: float, y: float, velocity: str = "precise"):
                if self.screen == "detail" and direction == "right":
                    self.screen = "bills"
                return {"ok": True}

            def page(self, *, direction: str = "down"):
                return {"moved": False, "at_end": True}

            def home(self):
                return {"ok": True}

            def find_element(self, **kwargs):
                return {}

            def collect(self, **kwargs):
                return {}

            def screenshot(self):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "ictrl-known.json"
            client = FakeDetailedClient()
            ref = datetime(2026, 12, 30, 21, 30, 0)
            collector = ICtrlPhoneCollector(
                collector_name="mac-ictrl",
                client=client,
                apps=("wechat",),
                pages=2,
                read_details=True,
                read_balances=True,
                lookback_days=2,
                known_cache_path=cache_path,
                reference_dt=ref,
            )
            events = collector.collect()
            self.assertEqual(client.detail_taps, 1)
            by_channel = {ev.channel: ev for ev in events if ev.kind == "snapshot"}
            self.assertEqual(by_channel["wechat-wallet"].balance_after, "334.70")
            self.assertEqual(by_channel["wechat-lingqiantong"].balance_after, "1200.00")

            txns = [ev for ev in events if ev.kind == "txn"]
            wechat_txn = next(ev for ev in txns if ev.channel == "wechat")
            self.assertEqual(wechat_txn.payment_method, "招商银行信用卡(1234)")
            self.assertEqual(wechat_txn.trade_no, "4200002026123000000999")
            lqt_txn = next(ev for ev in txns if ev.channel == "wechat-lingqiantong")
            self.assertEqual(lqt_txn.amount, "0.35")

            collector.commit_known_cache()

            # Second run with committed cache skips re-opening the already-drilled WeChat bill detail!
            client2 = FakeDetailedClient()
            collector2 = ICtrlPhoneCollector(
                collector_name="mac-ictrl",
                client=client2,
                apps=("wechat",),
                pages=2,
                read_details=True,
                read_balances=True,
                lookback_days=2,
                known_cache_path=cache_path,
                reference_dt=ref,
            )
            events2 = collector2.collect()
            self.assertEqual(client2.detail_taps, 0)
            self.assertTrue(any(ev.kind == "snapshot" and ev.channel == "wechat-wallet" for ev in events2))

    def test_alipay_list_rows_ignores_lower_floating_cards_with_income_expense_text(self) -> None:
        today = date(2026, 12, 31)
        items = [
            {"label": "支出 ¥1,200.00 收入 ¥300.00", "center_x": 140, "center_y": 230},
            {"label": "昨天 03:04", "center_x": 110, "center_y": 330},
            {"label": "昨天 00:07", "center_x": 110, "center_y": 420},
            {"label": "12-29 23:54", "center_x": 110, "center_y": 510},
            {"label": "支出动态卡片", "center_x": 200, "center_y": 760},
        ]
        rows = alipay_list_rows(items, today)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r[0]["label"] for r in rows], ["昨天 03:04", "昨天 00:07", "12-29 23:54"])

    def test_alipay_huabei_and_yuebao_dismiss_real_promo_popups_safely(self) -> None:
        from kinako_collectors.collectors.ictrl_detail_reader import collect_alipay_detailed
        from kinako_collectors.collectors.ictrl_phone import dismiss_interruptions
        from kinako_collectors.collectors.ictrl_safety import VisualTapBudget

        class _AlipayPopupClient:
            def __init__(self) -> None:
                self.screen = "root"
                self.yb_popup = True
                self.hb_popup = True
                self.taps: List[Tuple[float, float]] = []

            def launch_app(self, bundle_id: str) -> Dict[str, Any]:
                return {"ok": True}

            def tap(self, *, ref: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None) -> Dict[str, Any]:
                assert x is not None and y is not None
                self.taps.append((x, y))
                if self.screen == "root" and y > 850:
                    self.screen = "mine"
                elif self.screen == "mine" and 180 <= y <= 230:
                    self.screen = "balance"
                elif self.screen == "mine" and 260 <= y <= 310:
                    self.screen = "yuebao"
                elif self.screen == "mine" and 340 <= y <= 390:
                    self.screen = "huabei"
                elif self.screen == "mine" and 420 <= y <= 470:
                    self.screen = "bills"
                elif self.screen == "yuebao" and self.yb_popup and 620 <= y <= 680:
                    self.yb_popup = False
                elif self.screen == "huabei" and self.hb_popup and 700 <= y <= 760:
                    self.hb_popup = False
                elif self.screen == "huabei" and not self.hb_popup and 320 <= y <= 380:
                    self.screen = "huabei_limit"
                elif y < 90:
                    self.screen = "mine"
                return {"ok": True}

            def swipe(self, **kwargs: Any) -> Dict[str, Any]:
                return {"ok": True}

            def page_source(self, *, visible_only: bool = True, max_children: int = 300, bundle_id: Optional[str] = None) -> Dict[str, Any]:
                header = "Application, {{0.0, 0.0}, {440.0, 956.0}}\n"
                if self.screen == "root":
                    return {"source": header + "  Button, label: '我的', {{350.0, 880.0}, {80.0, 44.0}}"}
                if self.screen == "mine":
                    return {
                        "source": header + "\n".join([
                            "  Button, label: '余额, ', {{20.0, 185.0}, {360.0, 40.0}}",
                            "  Button, label: '余额宝, ', {{20.0, 265.0}, {360.0, 40.0}}",
                            "  Button, label: '花呗, ', {{20.0, 345.0}, {360.0, 40.0}}",
                            "  Button, label: '账单, ', {{20.0, 425.0}, {360.0, 40.0}}",
                        ])
                    }
                if self.screen == "yuebao" and self.yb_popup:
                    return {
                        "source": header + "\n".join([
                            "  Button, label: '返回', {{10.0, 50.0}, {40.0, 32.0}}",
                            "  StaticText, label: '限时领红包', {{100.0, 300.0}, {240.0, 30.0}}",
                            "  Button, label: '立即领取', {{100.0, 520.0}, {240.0, 44.0}}",
                            "  Button, label: '我知道了', {{140.0, 630.0}, {160.0, 40.0}}",
                        ])
                    }
                if self.screen == "huabei" and self.hb_popup:
                    return {
                        "source": header + "\n".join([
                            "  Button, label: '返回', {{10.0, 50.0}, {40.0, 32.0}}",
                            "  StaticText, label: '专享升级额度', {{100.0, 300.0}, {240.0, 30.0}}",
                            "  Button, label: '立即开通', {{100.0, 540.0}, {240.0, 44.0}}",
                            "  Button, label: '×', {{202.0, 712.0}, {36.0, 36.0}}",
                        ])
                    }
                return {"source": header + "  Button, label: '返回', {{10.0, 50.0}, {40.0, 32.0}}"}

            def screen_text(self) -> Dict[str, Any]:
                if self.screen == "balance":
                    return {"items": [
                        {"label": "可用余额", "center_x": 120, "center_y": 200},
                        {"label": "10.00", "center_x": 120, "center_y": 240},
                    ]}
                if self.screen == "yuebao":
                    if self.yb_popup:
                        return {"items": [{"label": "限时领红包", "center_x": 220, "center_y": 315}]}
                    return {"items": [{"label": "可用 5.00 攒着 20.00", "center_x": 180, "center_y": 300}]}
                if self.screen == "huabei":
                    if self.hb_popup:
                        return {"items": [{"label": "专享升级额度", "center_x": 220, "center_y": 315}]}
                    return {"items": [
                        {"label": "我的额度", "center_x": 140, "center_y": 300},
                        {"label": "800.00", "center_x": 140, "center_y": 345},
                    ]}
                if self.screen == "huabei_limit":
                    return {"items": [
                        {"label": "可用额度", "center_x": 140, "center_y": 220},
                        {"label": "800.00", "center_x": 140, "center_y": 260},
                        {"label": "总计额度 1,000.00", "center_x": 140, "center_y": 320},
                    ]}
                if self.screen == "bills":
                    return {"items": [
                        {"label": "搜索交易记录", "center_x": 200, "center_y": 110},
                        {"label": "12-20 10:00", "center_x": 110, "center_y": 360},
                    ]}
                return {"items": []}

        client = _AlipayPopupClient()
        events = collect_alipay_detailed(
            client,  # type: ignore[arg-type]
            collector_name="mac-ictrl",
            bundle_id="com.alipay.iphoneclient",
            read_details=False,
            read_balances=True,
            lookback_days=2,
            max_pages=2,
            known_cache=KnownRowCache(None),
            dismiss_fn=dismiss_interruptions,
            device_info={},
            set_of_mark_selector=None,
            visual_budget=VisualTapBudget(max_taps=1),
            reference_dt=datetime(2026, 12, 31, 14, 30, 0),
            sleep_fn=lambda _: None,
        )
        by_ch = {ev.channel: ev.balance_after for ev in events if ev.kind == "snapshot"}
        self.assertEqual(by_ch["alipay-balance"], "15.00")
        self.assertEqual(by_ch["alipay-yuebao"], "20.00")
        self.assertEqual(by_ch["alipay-huabei"], "-200.00")
        self.assertFalse(client.yb_popup)
        self.assertFalse(client.hb_popup)

    def test_real_popup_dismisser_refuses_near_forbidden_and_hard_stops_on_security(self) -> None:
        from kinako_collectors.collectors.ictrl_detail_reader import _AppDriver
        from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError
        from kinako_collectors.collectors.ictrl_phone import dismiss_interruptions
        from kinako_collectors.collectors.ictrl_safety import VisualTapBudget

        class _NearForbiddenClient:
            def __init__(self, source: str) -> None:
                self.source = source
                self.taps = 0

            def tap(self, **kwargs: Any) -> Dict[str, Any]:
                self.taps += 1
                return {"ok": True}

            def page_source(self, **kwargs: Any) -> Dict[str, Any]:
                return {"source": self.source}

            def screen_text(self) -> Dict[str, Any]:
                return {"items": []}

        # 1. Close button only 10pt below forbidden button (< 24pt clearance) -> MUST refuse.
        near_client = _NearForbiddenClient(
            "\n".join([
                "Application, {{0.0, 0.0}, {440.0, 956.0}}",
                "  Button, label: '立即开通', {{100.0, 500.0}, {240.0, 44.0}}",
                "  Button, label: '关闭', {{180.0, 554.0}, {80.0, 36.0}}",
            ])
        )
        driver = _AppDriver(
            near_client,  # type: ignore[arg-type]
            bundle_id="com.alipay.iphoneclient",
            dismiss_fn=dismiss_interruptions,
            device_info={},
            set_of_mark_selector=None,
            visual_budget=VisualTapBudget(max_taps=1),
            sleep_fn=lambda _: None,
        )
        self.assertFalse(driver.dismiss_visible_popup())
        self.assertEqual(near_client.taps, 0)

        # 2. Security challenge present -> MUST hard-stop without tapping.
        sec_client = _NearForbiddenClient(
            "\n".join([
                "Application, {{0.0, 0.0}, {440.0, 956.0}}",
                "  StaticText, label: '安全验证', {{100.0, 300.0}, {200.0, 30.0}}",
                "  Button, label: '关闭', {{180.0, 650.0}, {80.0, 36.0}}",
            ])
        )
        sec_driver = _AppDriver(
            sec_client,  # type: ignore[arg-type]
            bundle_id="com.alipay.iphoneclient",
            dismiss_fn=dismiss_interruptions,
            device_info={},
            set_of_mark_selector=None,
            visual_budget=VisualTapBudget(max_taps=1),
            sleep_fn=lambda _: None,
        )
        with self.assertRaises(CollectorBlockedError) as ctx:
            sec_driver.dismiss_visible_popup()
        self.assertEqual(ctx.exception.reason, "security_challenge")
        self.assertEqual(sec_client.taps, 0)

    def test_wait_for_passive_auth_wait_polls_without_tapping_until_face_id_clears(self) -> None:
        from kinako_collectors.collectors.ictrl_detail_reader import _AppDriver
        from kinako_collectors.collectors.ictrl_details import find_node
        from kinako_collectors.collectors.ictrl_phone import dismiss_interruptions
        from kinako_collectors.collectors.ictrl_safety import VisualTapBudget

        class _FaceIDWaitClient:
            def __init__(self) -> None:
                self.polls = 0
                self.taps = 0

            def tap(self, **kwargs: Any) -> Dict[str, Any]:
                self.taps += 1
                return {"ok": True}

            def page_source(self, **kwargs: Any) -> Dict[str, Any]:
                self.polls += 1
                if self.polls <= 3:
                    return {
                        "source": "\n".join([
                            "Application, {{0.0, 0.0}, {440.0, 956.0}}",
                            "  StaticText, label: '使用面容ID解锁', {{100.0, 300.0}, {240.0, 30.0}}",
                            "  Button, label: '验证支付密码', {{120.0, 480.0}, {200.0, 44.0}}",
                        ])
                    }
                return {
                    "source": "\n".join([
                        "Application, {{0.0, 0.0}, {440.0, 956.0}}",
                        "  Button, label: '钱包', {{20.0, 200.0}, {180.0, 44.0}}",
                    ])
                }

        client = _FaceIDWaitClient()
        driver = _AppDriver(
            client,  # type: ignore[arg-type]
            bundle_id="com.tencent.xin",
            dismiss_fn=dismiss_interruptions,
            device_info={},
            set_of_mark_selector=None,
            visual_budget=VisualTapBudget(max_taps=1),
            sleep_fn=lambda _: None,
        )
        nodes = driver.wait_for(
            lambda ns: find_node(ns, "钱包", prefix=True) is not None,
            tries=8,
            pause=0.0,
            label="WeChat 钱包 (waiting for Face ID)",
            passive_auth_wait=True,
        )
        self.assertIsNotNone(find_node(nodes, "钱包", prefix=True))
        self.assertEqual(client.polls, 4)
        self.assertEqual(client.taps, 0)


if __name__ == "__main__":
    unittest.main()
