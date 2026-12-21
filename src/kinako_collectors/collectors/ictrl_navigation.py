"""Navigation, settle polling, and OCR screen collection helpers for iCTRL."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.collectors.ictrl_client import (
    ICtrlClient,
    ICtrlTransportError,
    check_blocked as _check_blocked,
)
from kinako_collectors.collectors.ictrl_parser import (
    CollectorBlockedError,
    extract_wallet_snapshots_from_state,
)
from kinako_collectors.collectors.ictrl_safety import (
    SetOfMarkSelector,
    VisualTapBudget,
    check_security_challenge_or_raise,
)
from kinako_collectors.protocol import CapturedEvent

_BACK_NAV_LABELS: Tuple[str, ...] = ("返回", "关闭", "Back")

DismissFn = Callable[..., Dict[str, Any]]
ResolveNavTargetFn = Callable[[Dict[str, Any], str, bool], Optional[Dict[str, Any]]]
TapTargetFn = Callable[[ICtrlClient, Dict[str, Any]], Dict[str, Any]]


def wait_until_settled(
    client: ICtrlClient,
    *,
    dismiss_fn: DismissFn,
    max_polls: int = 8,
    device_info: Optional[Dict[str, Any]] = None,
    set_of_mark_selector: Optional[SetOfMarkSelector] = None,
    visual_budget: Optional[VisualTapBudget] = None,
    loading_poll_delay: float = 0.0,
) -> Dict[str, Any]:
    """Polls `page_source()` until `settle.stable` is True without blind fixed sleeps."""
    last_state: Dict[str, Any] = {}
    for attempt in range(max_polls):
        state = client.page_source(visible_only=True, max_children=50)
        _check_blocked(state)
        state = dismiss_fn(
            client,
            state,
            device_info=device_info,
            set_of_mark_selector=set_of_mark_selector,
            visual_budget=visual_budget,
        )
        _check_blocked(state)
        last_state = state
        settle = state.get("settle")
        if isinstance(settle, dict) and settle.get("stable") is True:
            return state
        if settle is None and state.get("loading") is not True:
            return state
        # Web/OCR screens (such as Alipay bill lists) can report loading=True while rendering.
        channel = state.get("channel")
        if (
            attempt == max_polls - 1
            and settle is None
            and isinstance(channel, dict)
            and channel.get("recommended") == "ocr"
        ):
            return state
        if loading_poll_delay > 0.0 and attempt + 1 < max_polls:
            time.sleep(loading_poll_delay)
    raise CollectorBlockedError(
        "ui_not_settled",
        f"Screen did not settle within {max_polls} polls: {last_state.get('settle')}",
    )


def find_nav_target(
    client: ICtrlClient,
    label: str,
    *,
    resolve_fn: ResolveNavTargetFn,
) -> Optional[Dict[str, Any]]:
    """Finds an unambiguous visible navigation ref by exact match first, then safe prefix match."""
    for match_mode, allow_prefix in (("exact", False), ("contains", True)):
        try:
            res = client.find_element(element_id=label, match=match_mode)
        except ICtrlTransportError:
            continue
        _check_blocked(res)
        target = resolve_fn(res, label, allow_prefix)
        if target is not None:
            return target
    return None


def _step_back_to_root(
    client: ICtrlClient,
    root_labels: Sequence[str],
    *,
    resolve_fn: ResolveNavTargetFn,
    tap_fn: TapTargetFn,
    max_backs: int = 3,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    for _ in range(max_backs):
        back_target: Optional[Dict[str, Any]] = None
        for back_lbl in _BACK_NAV_LABELS:
            back_target = find_nav_target(client, back_lbl, resolve_fn=resolve_fn)
            if back_target is not None:
                break
        if back_target is None:
            return None
        tap_fn(client, back_target)
        for root_lbl in root_labels:
            found = find_nav_target(client, root_lbl, resolve_fn=resolve_fn)
            if found is not None:
                return root_lbl, found
    return None


def navigate_to_bills(
    client: ICtrlClient,
    app: str,
    steps: Sequence[Tuple[str, ...]],
    *,
    collector_name: str,
    wallet_capture: Optional[Tuple[str, str]],
    max_settle_polls: int,
    device_info: Dict[str, Any],
    set_of_mark_selector: Optional[SetOfMarkSelector],
    visual_budget: VisualTapBudget,
    dismiss_fn: DismissFn,
    resolve_fn: ResolveNavTargetFn,
    tap_fn: TapTargetFn,
    reference_dt: Optional[datetime] = None,
    auth_wait_seconds: float = 0.0,
) -> Tuple[List[CapturedEvent], Dict[str, Any]]:
    """Navigates an app to its bill list, capturing wallet snapshots and waiting passively for user Face ID if enabled."""
    wallet_events: List[CapturedEvent] = []
    last_settled: Dict[str, Any] = {}

    for step_idx, step_labels in enumerate(steps):
        chosen_target: Optional[Dict[str, Any]] = None
        chosen_label = ""

        deadline = time.monotonic() + max(0.0, float(auth_wait_seconds))
        while True:
            for label in step_labels:
                target = find_nav_target(client, label, resolve_fn=resolve_fn)
                if target is not None:
                    chosen_target = target
                    chosen_label = label
                    break
            if chosen_target is not None:
                break
            if step_idx == 0:
                recovered = _step_back_to_root(client, step_labels, resolve_fn=resolve_fn, tap_fn=tap_fn)
                if recovered is not None:
                    chosen_label, chosen_target = recovered
                    break
            if time.monotonic() >= deadline:
                break
            time.sleep(1.5)

        if chosen_target is None:
            raise CollectorBlockedError(
                "navigation_failed",
                f"Could not find unambiguous visible navigation element {step_labels} in {app}.",
            )

        tap_fn(client, chosen_target)
        settled_state = wait_until_settled(
            client,
            dismiss_fn=dismiss_fn,
            max_polls=max_settle_polls,
            device_info=device_info,
            set_of_mark_selector=set_of_mark_selector,
            visual_budget=visual_budget,
            loading_poll_delay=0.4 if auth_wait_seconds > 0.0 else 0.0,
        )
        last_settled = settled_state
        if wallet_capture is not None and chosen_label == wallet_capture[0]:
            wallet_events.extend(
                extract_wallet_snapshots_from_state(
                    settled_state,
                    default_wallet_channel=wallet_capture[1],
                    collector_name=collector_name,
                    reference_dt=reference_dt,
                )
            )

    return wallet_events, last_settled


def collect_ocr_pages(
    client: ICtrlClient,
    *,
    pages: int,
    dismiss_fn: DismissFn,
    device_info: Dict[str, Any],
    set_of_mark_selector: Optional[SetOfMarkSelector],
    visual_budget: VisualTapBudget,
) -> Dict[str, Any]:
    """Reads `pages` screens using fast `screen_text` OCR + `page(direction='down')`."""
    collected_pages: List[Dict[str, Any]] = []
    for page_idx in range(max(1, int(pages))):
        ocr_res = client.screen_text()  # type: ignore[attr-defined]
        _check_blocked(ocr_res)
        check_security_challenge_or_raise(ocr_res, in_overlay=False)
        if ocr_res.get("promo_popup") or ocr_res.get("system_alert") or ocr_res.get("covering_layer"):
            dismiss_fn(
                client,
                ocr_res,
                device_info=device_info,
                set_of_mark_selector=set_of_mark_selector,
                visual_budget=visual_budget,
            )
            ocr_res = client.screen_text()  # type: ignore[attr-defined]
            _check_blocked(ocr_res)
            check_security_challenge_or_raise(ocr_res, in_overlay=False)
        items = ocr_res.get("items") or []
        collected_pages.append({"ocr_items": items})
        if page_idx + 1 < pages:
            page_res = client.page(direction="down")  # type: ignore[attr-defined]
            _check_blocked(page_res)
            if page_res.get("moved") is False or page_res.get("at_end") is True:
                break
    return {"pages": collected_pages}
