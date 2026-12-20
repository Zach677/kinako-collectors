"""Local iCTRL phone collector for WeChat and Alipay bills with fail-closed anti-bot stops."""

from __future__ import annotations

import base64
import json
import subprocess
from datetime import datetime
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

try:
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore[misc, assignment]

from kinako_collectors.collectors.ictrl_parser import (
    EMPTY_BILL_MARKERS,
    CollectorBlockedError,
    extract_wallet_snapshots_from_state,
    parse_alipay_collection,
    parse_wechat_collection,
)
from kinako_collectors.protocol import CapturedEvent, validate_collector_name

SAFE_DISMISS_LABELS: Tuple[str, ...] = (
    "关闭", "取消", "跳过", "暂不", "稍后再说", "以后再说",
    "知道了", "残忍拒绝", "Dismiss", "Close", "Not Now", "Cancel",
)

_SAFE_DISMISS_EXACT: FrozenSet[str] = frozenset(label.strip().lower() for label in SAFE_DISMISS_LABELS)

FORBIDDEN_ACTION_LABELS: Tuple[str, ...] = (
    "立即领取", "领取", "确认支付", "去支付", "付款", "开通",
    "同意并开通", "立即开通", "确认", "Pay", "Confirm", "Claim",
    "Allow", "Buy", "Upgrade", "Submit",
)

BLOCKED_REASONS = ("captcha", "rate_limit")
WECHAT_BUNDLE_ID = "com.tencent.xin"
ALIPAY_BUNDLE_ID = "com.alipay.iphoneclient"

WECHAT_NAVIGATION_STEPS: Tuple[Tuple[str, ...], ...] = (
    ("我",),
    ("服务", "支付"),
    ("钱包",),
    ("账单",),
)
ALIPAY_NAVIGATION_STEPS: Tuple[Tuple[str, ...], ...] = (
    ("我的",),
    ("账单",),
)
_WALLET_CAPTURE_STEPS: Dict[str, Tuple[str, str]] = {
    "wechat": ("钱包", "wechat-wallet"),
    "alipay": ("我的", "alipay-balance"),
}


class ICtrlTransportError(RuntimeError):
    """Error raised when the local iCTRL CLI / RPC call fails."""


class DeviceLockedError(RuntimeError):
    """Error raised when preflight device_info does not explicitly report screen_locked=false."""


CloseLocator = Callable[[Dict[str, Any], Optional[bytes]], Optional[Tuple[float, float]]]


class ICtrlClient(Protocol):
    """Transport interface wrapping a user-installed local iCTRL CLI or RPC helper."""

    def device_info(self) -> Dict[str, Any]:
        ...

    def launch_app(self, bundle_id: str) -> Dict[str, Any]:
        ...

    def find_element(
        self,
        *,
        element_id: str,
        bundle_id: Optional[str] = None,
        match: Optional[str] = None,
    ) -> Dict[str, Any]:
        ...

    def tap(
        self,
        *,
        ref: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> Dict[str, Any]:
        ...

    def page_source(
        self,
        *,
        visible_only: bool = True,
        max_children: int = 50,
    ) -> Dict[str, Any]:
        ...

    def collect(self, *, pages: int = 3) -> Dict[str, Any]:
        ...

    def screenshot(self) -> Optional[bytes]:
        ...


class SubprocessICtrlClient:
    """Invokes a local `ictrl` CLI or `ictrl_rpc.py` subprocess (`<cmd> call <method> <json>`)."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not command:
            raise ValueError("iCTRL command must not be empty")
        self.command = list(command)
        self.timeout_seconds = timeout_seconds

    def _call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = [*self.command, "call", method]
        if params:
            args.append(json.dumps(params, ensure_ascii=False, sort_keys=True))
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise ICtrlTransportError(f"iCTRL {method} failed: {detail}")
        raw_out = proc.stdout.strip()
        if not raw_out:
            return {}
        try:
            parsed = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            raise ICtrlTransportError(f"iCTRL {method} returned invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ICtrlTransportError(f"iCTRL {method} returned non-object JSON")
        return parsed

    def device_info(self) -> Dict[str, Any]:
        return self._call("device_info")

    def launch_app(self, bundle_id: str) -> Dict[str, Any]:
        return self._call("launch_app", {"bundle_id": bundle_id})

    def find_element(
        self,
        *,
        element_id: str,
        bundle_id: Optional[str] = None,
        match: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"element_id": element_id}
        if bundle_id is not None:
            params["bundle_id"] = bundle_id
        if match is not None:
            params["match"] = match
        return self._call("find_element", params)

    def tap(
        self,
        *,
        ref: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> Dict[str, Any]:
        if ref:
            return self._call("tap", {"ref": ref})
        if x is not None and y is not None:
            return self._call("tap", {"x": float(x), "y": float(y)})
        raise ValueError("tap requires either ref or (x, y)")

    def page_source(
        self,
        *,
        visible_only: bool = True,
        max_children: int = 50,
    ) -> Dict[str, Any]:
        return self._call(
            "page_source",
            {"visible_only": bool(visible_only), "max_children": int(max_children)},
        )

    def collect(self, *, pages: int = 3) -> Dict[str, Any]:
        return self._call("collect", {"pages": int(pages)})

    def screenshot(self) -> Optional[bytes]:
        payload = self._call("screenshot")
        _check_blocked(payload)
        b64 = payload.get("png_base64") or payload.get("data")
        if isinstance(b64, str) and b64:
            return base64.b64decode(b64)
        return None


def _check_blocked(state: Any) -> None:
    if not isinstance(state, dict):
        return
    blocked = state.get("blocked_by")
    if isinstance(blocked, str) and blocked.strip():
        reason = blocked.strip().lower()
        if reason in BLOCKED_REASONS:
            raise CollectorBlockedError(
                reason,
                f"Hard stop on {reason}; never attempt anti-bot or CAPTCHA bypass.",
            )
        raise CollectorBlockedError(reason, f"Collection blocked by {reason}.")


def _is_safe_dismiss_label(label: str) -> bool:
    cleaned = label.strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    for forbidden in FORBIDDEN_ACTION_LABELS:
        if forbidden.lower() in lowered:
            return False
    return lowered in _SAFE_DISMISS_EXACT


def _is_visible_element(item: Dict[str, Any]) -> bool:
    visibility = item.get("visibility")
    if isinstance(visibility, str) and visibility.strip().lower() == "offscreen":
        return False
    if item.get("visible") is False:
        return False
    return True


def _item_label(item: Dict[str, Any]) -> str:
    raw = item.get("label") or item.get("title") or item.get("text") or ""
    return str(raw).strip()


def _extract_point(candidate: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    if "x" in candidate and "y" in candidate:
        return float(candidate["x"]), float(candidate["y"])
    center = candidate.get("center")
    if isinstance(center, dict) and "x" in center and "y" in center:
        return float(center["x"]), float(center["y"])
    frame = candidate.get("frame")
    if isinstance(frame, dict) and all(k in frame for k in ("x", "y", "width", "height")):
        return (
            float(frame["x"]) + float(frame["width"]) / 2.0,
            float(frame["y"]) + float(frame["height"]) / 2.0,
        )
    return None


def _extract_target(item: Dict[str, Any], *, require_ref: bool = False) -> Optional[Dict[str, Any]]:
    ref = item.get("ref")
    if isinstance(ref, str) and ref.strip():
        return {"ref": ref.strip()}
    if require_ref:
        return None
    point = _extract_point(item)
    if point is not None:
        return {"x": point[0], "y": point[1]}
    return None


def _matches_criteria(
    label: str,
    *,
    expected_label: Optional[str],
    safe_dismiss_only: bool,
) -> bool:
    if safe_dismiss_only:
        return _is_safe_dismiss_label(label)
    if expected_label is not None:
        return label.strip().lower() == expected_label.strip().lower()
    return bool(label.strip())


def _resolve_find_element_target(
    res: Dict[str, Any],
    *,
    expected_label: Optional[str],
    safe_dismiss_only: bool = False,
    require_ref: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolves one unambiguous, visible target from a `find_element` response."""
    _check_blocked(res)
    if not isinstance(res, dict) or not res:
        return None

    match_count = res.get("match_count")
    has_multi_count = isinstance(match_count, int) and not isinstance(match_count, bool) and match_count > 1

    elements = res.get("elements") or res.get("candidates")
    if isinstance(elements, list):
        if has_multi_count and match_count > len(elements):
            return None
        matching: List[Dict[str, Any]] = []
        for elem in elements:
            if not isinstance(elem, dict) or not _is_visible_element(elem):
                continue
            elem_label = _item_label(elem)
            if not _matches_criteria(
                elem_label,
                expected_label=expected_label,
                safe_dismiss_only=safe_dismiss_only,
            ):
                continue
            target = _extract_target(elem, require_ref=require_ref)
            if target is not None:
                matching.append(target)
        return matching[0] if len(matching) == 1 else None

    if not _is_visible_element(res):
        return None

    target = _extract_target(res, require_ref=require_ref)
    if target is None:
        return None

    explicit_label = _item_label(res)
    if safe_dismiss_only and not explicit_label:
        return None
    effective_label = explicit_label or (expected_label or "")
    if not _matches_criteria(
        effective_label,
        expected_label=expected_label,
        safe_dismiss_only=safe_dismiss_only,
    ):
        return None

    alternatives = res.get("alternatives")
    has_alternatives = isinstance(alternatives, list) and len(alternatives) > 0
    if has_multi_count and not has_alternatives:
        return None

    if has_alternatives:
        if has_multi_count and match_count > 1 + len(alternatives):
            return None
        if not explicit_label:
            return None
        for alt in alternatives:
            if not isinstance(alt, dict):
                return None
            if not _is_visible_element(alt):
                continue
            alt_label = _item_label(alt)
            if not alt_label:
                return None
            if _matches_criteria(
                alt_label,
                expected_label=expected_label,
                safe_dismiss_only=safe_dismiss_only,
            ):
                return None

    return target


def _pick_safe_target(
    candidates: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    for item in candidates:
        if not isinstance(item, dict) or not _is_visible_element(item):
            continue
        label = _item_label(item)
        if not _is_safe_dismiss_label(label):
            continue
        target = _extract_target(item, require_ref=False)
        if target is not None:
            return target
    return None


def _tap_target(client: ICtrlClient, target: Dict[str, Any]) -> Dict[str, Any]:
    if "ref" in target:
        res = client.tap(ref=str(target["ref"]))
    else:
        res = client.tap(x=float(target["x"]), y=float(target["y"]))
    _check_blocked(res)
    return res


def _find_safe_springboard_target(client: ICtrlClient) -> Optional[Dict[str, Any]]:
    for label in SAFE_DISMISS_LABELS:
        try:
            res = client.find_element(
                element_id=label,
                bundle_id="com.apple.springboard",
                match="exact",
            )
        except ICtrlTransportError:
            continue
        if not isinstance(res, dict):
            continue
        _check_blocked(res)
        target = _resolve_find_element_target(
            res,
            expected_label=label,
            safe_dismiss_only=True,
            require_ref=False,
        )
        if target is not None:
            return target
    return None


def _has_active_interruption(state: Dict[str, Any]) -> bool:
    if state.get("system_alert") is True:
        return True
    if state.get("promo_popup"):
        return True
    close_candidates = state.get("close_candidates")
    if isinstance(close_candidates, list) and len(close_candidates) > 0:
        return True
    if state.get("covering_layer") is True:
        return True
    return False


def dismiss_interruptions(
    client: ICtrlClient,
    state: Dict[str, Any],
    *,
    max_rounds: int = 5,
    close_locator: Optional[CloseLocator] = None,
) -> Dict[str, Any]:
    """Safely dismisses system alerts and promo popups; hard-stops on CAPTCHA/rate limits/persistent overlays."""
    current = state
    for _ in range(max_rounds):
        _check_blocked(current)

        if current.get("system_alert") is True:
            target = _find_safe_springboard_target(client)
            if target is None:
                raise CollectorBlockedError(
                    "system_alert",
                    "System alert has no safe unambiguous dismiss/cancel button; refusing unsafe tap.",
                )
            _tap_target(client, target)
            current = client.page_source(visible_only=True, max_children=50)
            _check_blocked(current)
            continue

        promo = current.get("promo_popup")
        close_candidates = current.get("close_candidates") or []
        covering_layer = current.get("covering_layer") is True

        if promo or (isinstance(close_candidates, list) and close_candidates) or covering_layer:
            combined: List[Dict[str, Any]] = []
            if isinstance(close_candidates, list):
                combined.extend(c for c in close_candidates if isinstance(c, dict))
            if isinstance(promo, dict):
                promo_buttons = promo.get("buttons") or promo.get("close_candidates") or []
                if isinstance(promo_buttons, list):
                    combined.extend(c for c in promo_buttons if isinstance(c, dict))

            target = _pick_safe_target(combined)
            if target is None and covering_layer and close_locator is not None:
                shot = client.screenshot()
                if isinstance(shot, dict):
                    _check_blocked(shot)
                    shot = None
                point = close_locator(current, shot)
                if point is not None:
                    target = {"x": point[0], "y": point[1]}

            if target is None:
                raise CollectorBlockedError(
                    "unrecognized_overlay",
                    "Overlay or popup has no safe dismiss target; stopping cleanly.",
                )
            _tap_target(client, target)
            current = client.page_source(visible_only=True, max_children=50)
            _check_blocked(current)
            continue

        return current

    _check_blocked(current)
    if _has_active_interruption(current):
        raise CollectorBlockedError(
            "persistent_overlay",
            f"Overlay or alert persisted after {max_rounds} dismissal rounds; refusing to proceed.",
        )
    return current


def wait_until_settled(
    client: ICtrlClient,
    *,
    max_polls: int = 8,
    close_locator: Optional[CloseLocator] = None,
) -> Dict[str, Any]:
    """Polls `page_source()` until `settle.stable` is True without blind sleeps."""
    last_state: Dict[str, Any] = {}
    for _ in range(max_polls):
        state = client.page_source(visible_only=True, max_children=50)
        _check_blocked(state)
        state = dismiss_interruptions(client, state, close_locator=close_locator)
        _check_blocked(state)
        last_state = state
        settle = state.get("settle")
        if isinstance(settle, dict) and settle.get("stable") is True:
            return state
        if settle is None and state.get("loading") is not True:
            return state
    raise CollectorBlockedError(
        "ui_not_settled",
        f"Screen did not settle within {max_polls} polls: {last_state.get('settle')}",
    )


class ICtrlPhoneCollector:
    """Orchestrates unlocked preflight, safe navigation, interruption handling, settle wait, and bill parsing."""

    def __init__(
        self,
        *,
        collector_name: str,
        client: ICtrlClient,
        apps: Sequence[str] = ("wechat", "alipay"),
        pages: int = 3,
        max_settle_polls: int = 8,
        navigate: bool = True,
        close_locator: Optional[CloseLocator] = None,
        reference_dt: Optional[datetime] = None,
    ) -> None:
        self.collector_name = validate_collector_name(collector_name)
        self.client = client
        self.apps = tuple(app.lower() for app in apps)
        self.pages = max(1, int(pages))
        self.max_settle_polls = max(1, int(max_settle_polls))
        self.navigate = bool(navigate)
        self.close_locator = close_locator
        self.reference_dt = reference_dt

    def preflight(self) -> Dict[str, Any]:
        info = self.client.device_info()
        _check_blocked(info)
        system = info.get("system")
        if not isinstance(system, dict) or system.get("screen_locked") is not False:
            raise DeviceLockedError(
                "Phone screen lock state is locked or unknown; unlock the device before collecting."
            )
        return info

    def _navigate_to_bills(
        self,
        app: str,
        steps: Sequence[Tuple[str, ...]],
    ) -> List[CapturedEvent]:
        wallet_events: List[CapturedEvent] = []
        wallet_capture = _WALLET_CAPTURE_STEPS.get(app)

        for step_labels in steps:
            chosen_target: Optional[Dict[str, Any]] = None
            chosen_label = ""
            for label in step_labels:
                res = self.client.find_element(element_id=label, match="exact")
                _check_blocked(res)
                target = _resolve_find_element_target(
                    res,
                    expected_label=label,
                    safe_dismiss_only=False,
                    require_ref=True,
                )
                if target is not None:
                    chosen_target = target
                    chosen_label = label
                    break

            if chosen_target is None:
                raise CollectorBlockedError(
                    "navigation_failed",
                    f"Could not find unambiguous visible navigation element {step_labels} in {app}.",
                )

            _tap_target(self.client, chosen_target)
            settled_state = wait_until_settled(
                self.client,
                max_polls=self.max_settle_polls,
                close_locator=self.close_locator,
            )
            if wallet_capture is not None and chosen_label == wallet_capture[0]:
                wallet_events.extend(
                    extract_wallet_snapshots_from_state(
                        settled_state,
                        default_wallet_channel=wallet_capture[1],
                        collector_name=self.collector_name,
                        reference_dt=self.reference_dt,
                    )
                )

        return wallet_events

    def collect(self) -> List[CapturedEvent]:
        self.preflight()
        all_events: List[CapturedEvent] = []
        seen_ids: Set[str] = set()

        for app in self.apps:
            if app == "wechat":
                bundle_id = WECHAT_BUNDLE_ID
                parser = parse_wechat_collection
                nav_steps = WECHAT_NAVIGATION_STEPS
            elif app == "alipay":
                bundle_id = ALIPAY_BUNDLE_ID
                parser = parse_alipay_collection
                nav_steps = ALIPAY_NAVIGATION_STEPS
            else:
                raise ValueError(f"Unsupported iCTRL app target: {app!r}")

            launch_res = self.client.launch_app(bundle_id)
            _check_blocked(launch_res)
            wait_until_settled(
                self.client,
                max_polls=self.max_settle_polls,
                close_locator=self.close_locator,
            )

            nav_snapshots: List[CapturedEvent] = []
            if self.navigate:
                nav_snapshots = self._navigate_to_bills(app, nav_steps)

            payload = self.client.collect(pages=self.pages)
            _check_blocked(payload)
            parsed = parser(
                payload,
                collector_name=self.collector_name,
                reference_dt=self.reference_dt,
            )
            for event in [*parsed, *nav_snapshots]:
                if event.id in seen_ids:
                    continue
                seen_ids.add(event.id)
                all_events.append(event)

        return all_events


__all__ = [
    "ALIPAY_BUNDLE_ID",
    "ALIPAY_NAVIGATION_STEPS",
    "BLOCKED_REASONS",
    "CloseLocator",
    "CollectorBlockedError",
    "DeviceLockedError",
    "EMPTY_BILL_MARKERS",
    "FORBIDDEN_ACTION_LABELS",
    "ICtrlClient",
    "ICtrlPhoneCollector",
    "ICtrlTransportError",
    "SAFE_DISMISS_LABELS",
    "SubprocessICtrlClient",
    "WECHAT_BUNDLE_ID",
    "WECHAT_NAVIGATION_STEPS",
    "dismiss_interruptions",
    "parse_alipay_collection",
    "parse_wechat_collection",
    "wait_until_settled",
]
