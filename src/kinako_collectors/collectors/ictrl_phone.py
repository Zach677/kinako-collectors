"""Local iCTRL phone collector for WeChat and Alipay bills with zero-blind-tap safety guards."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from kinako_collectors.collectors.ictrl_client import (
    BLOCKED_REASONS,
    DeviceLockedError,
    ICtrlClient,
    ICtrlTransportError,
    SubprocessICtrlClient,
    check_blocked as _check_blocked,
    ensure_runner_ready,
    wait_for_unlocked_device,
)
from kinako_collectors.collectors.ictrl_detail_reader import (
    collect_alipay_detailed,
    collect_wechat_detailed,
)
from kinako_collectors.collectors.ictrl_details import KnownRowCache
from kinako_collectors.collectors.ictrl_parser import (
    EMPTY_BILL_MARKERS,
    CollectorBlockedError,
    extract_wallet_snapshots_from_state,
    parse_alipay_collection,
    parse_wechat_collection,
)
from kinako_collectors.collectors.ictrl_navigation import (
    collect_ocr_pages,
    navigate_to_bills,
    wait_until_settled as _wait_until_settled_impl,
)
from kinako_collectors.collectors.ictrl_pretap import (
    verify_candidate_before_tap,
    verify_springboard_before_tap,
    verify_tier1_before_tap,
)
from kinako_collectors.collectors.ictrl_safety import (
    FORBIDDEN_ACTION_LABELS,
    HARD_STOP_SECURITY_TOKENS,
    SAFE_DISMISS_LABELS,
    SetOfMarkCandidate,
    SetOfMarkSelector,
    VisualTapBudget,
    check_security_challenge_or_raise,
    extract_screen_bounds,
    extract_unlabeled_close_candidates,
    is_safe_dismiss_label,
    is_visible_element,
    item_label,
    render_set_of_mark_png,
)
from kinako_collectors.protocol import CapturedEvent, validate_collector_name

WECHAT_BUNDLE_ID = "com.tencent.xin"
ALIPAY_BUNDLE_ID = "com.alipay.iphoneclient"
DEFAULT_MAX_DISMISS_ROUNDS = 3

WECHAT_NAVIGATION_STEPS: Tuple[Tuple[str, ...], ...] = (
    ("我",),
    ("支付与服务", "服务", "支付"),
    ("钱包",),
    ("账单",),
)
ALIPAY_NAVIGATION_STEPS: Tuple[Tuple[str, ...], ...] = (
    ("我的",),
    ("账单, ", "账单"),
)
_WALLET_CAPTURE_STEPS: Dict[str, Tuple[str, str]] = {
    "wechat": ("钱包", "wechat-wallet"),
    "alipay": ("我的", "alipay-balance"),
}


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
    allow_prefix: bool = False,
) -> bool:
    if safe_dismiss_only:
        return is_safe_dismiss_label(label)
    if expected_label is not None:
        cleaned = label.strip().lower()
        target = expected_label.strip().lower()
        return cleaned.startswith(target) if allow_prefix else cleaned == target
    return bool(label.strip())


def _resolve_find_element_item(
    res: Dict[str, Any],
    *,
    expected_label: Optional[str],
    safe_dismiss_only: bool = False,
    require_ref: bool = False,
    allow_prefix: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolves one unambiguous, visible element dictionary from a `find_element` response."""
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
            if not isinstance(elem, dict) or not is_visible_element(elem):
                continue
            elem_label = item_label(elem)
            if not _matches_criteria(
                elem_label,
                expected_label=expected_label,
                safe_dismiss_only=safe_dismiss_only,
                allow_prefix=allow_prefix,
            ):
                continue
            if _extract_target(elem, require_ref=require_ref) is not None:
                matching.append(elem)
        return matching[0] if len(matching) == 1 else None

    if not is_visible_element(res):
        return None

    if _extract_target(res, require_ref=require_ref) is None:
        return None

    explicit_label = item_label(res)
    if safe_dismiss_only and not explicit_label:
        return None
    effective_label = explicit_label or (expected_label or "")
    if not _matches_criteria(
        effective_label,
        expected_label=expected_label,
        safe_dismiss_only=safe_dismiss_only,
        allow_prefix=allow_prefix,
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
            if not is_visible_element(alt):
                continue
            alt_label = item_label(alt)
            if not alt_label:
                return None
            if _matches_criteria(
                alt_label,
                expected_label=expected_label,
                safe_dismiss_only=safe_dismiss_only,
                allow_prefix=allow_prefix,
            ):
                return None

    return res


def _resolve_find_element_target(
    res: Dict[str, Any],
    *,
    expected_label: Optional[str],
    safe_dismiss_only: bool = False,
    require_ref: bool = False,
    allow_prefix: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolves one unambiguous, visible tap target from a `find_element` response."""
    item = _resolve_find_element_item(
        res,
        expected_label=expected_label,
        safe_dismiss_only=safe_dismiss_only,
        require_ref=require_ref,
        allow_prefix=allow_prefix,
    )
    return _extract_target(item, require_ref=require_ref) if item is not None else None


def _pick_safe_candidate_item(
    candidates: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    for item in candidates:
        if not isinstance(item, dict) or not is_visible_element(item):
            continue
        label = item_label(item)
        if not is_safe_dismiss_label(label):
            continue
        if _extract_target(item, require_ref=False) is not None:
            return item
    return None


def _tap_target(client: ICtrlClient, target: Dict[str, Any]) -> Dict[str, Any]:
    if "ref" in target:
        res = client.tap(ref=str(target["ref"]))
    else:
        res = client.tap(x=float(target["x"]), y=float(target["y"]))
    _check_blocked(res)
    return res


def _find_safe_springboard_item(client: ICtrlClient) -> Optional[Tuple[str, Dict[str, Any]]]:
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
        item = _resolve_find_element_item(
            res,
            expected_label=label,
            safe_dismiss_only=True,
            require_ref=True,
        )
        if item is not None:
            return label, item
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


def _select_unlabeled_or_som_candidate(
    client: ICtrlClient,
    current: Dict[str, Any],
    *,
    device_info: Optional[Dict[str, Any]],
    set_of_mark_selector: Optional[SetOfMarkSelector],
    visual_budget: VisualTapBudget,
) -> Optional[Tuple[SetOfMarkCandidate, bool, float, float]]:
    """Resolves Tier 2 unlabeled Accessibility geometry or Tier 3 Set-of-Mark closed-set choice.

    Returns `(candidate, used_visual, screen_width, screen_height)` or raises fail-closed errors.
    """
    bounds = extract_screen_bounds(current, device_info)
    if bounds is None:
        return None
    screen_w, screen_h = bounds
    candidates = extract_unlabeled_close_candidates(
        current,
        screen_width=screen_w,
        screen_height=screen_h,
    )
    if not candidates:
        return None

    if set_of_mark_selector is not None:
        if visual_budget.remaining <= 0:
            raise CollectorBlockedError(
                "visual_tap_budget_exhausted",
                f"Visual-assisted dismissal cap ({visual_budget.max_taps}) reached; stopping safely.",
            )
        shot = client.screenshot()
        if isinstance(shot, dict):
            _check_blocked(shot)
            shot = None
        if not isinstance(shot, (bytes, bytearray)) or not shot:
            raise CollectorBlockedError(
                "invalid_screenshot",
                "Screenshot unavailable for Set-of-Mark verification.",
            )
        annotated_png = render_set_of_mark_png(
            bytes(shot),
            candidates,
            screen_width=screen_w,
            screen_height=screen_h,
        )
        choice = set_of_mark_selector(annotated_png, candidates, current)
        if choice is None:
            return None
        if isinstance(choice, bool) or not isinstance(choice, int) or not (1 <= choice <= len(candidates)):
            raise CollectorBlockedError(
                "invalid_selector_choice",
                f"Set-of-Mark selector returned invalid choice {choice!r} (expected 1..{len(candidates)} or None).",
            )
        return candidates[choice - 1], True, screen_w, screen_h

    if len(candidates) == 1:
        return candidates[0], False, screen_w, screen_h
    return None


def dismiss_interruptions(
    client: ICtrlClient,
    state: Dict[str, Any],
    *,
    max_rounds: int = DEFAULT_MAX_DISMISS_ROUNDS,
    device_info: Optional[Dict[str, Any]] = None,
    set_of_mark_selector: Optional[SetOfMarkSelector] = None,
    visual_budget: Optional[VisualTapBudget] = None,
) -> Dict[str, Any]:
    """Safely dismisses alerts and promo popups via Tier 1 whitelist, Tier 2 geometry, or Tier 3 Set-of-Mark."""
    budget = visual_budget if visual_budget is not None else VisualTapBudget(max_taps=1)
    current = state
    for _ in range(max_rounds):
        _check_blocked(current)
        active = _has_active_interruption(current)
        check_security_challenge_or_raise(current, in_overlay=active)

        if current.get("system_alert") is True:
            sb_hit = _find_safe_springboard_item(client)
            if sb_hit is None:
                raise CollectorBlockedError(
                    "system_alert",
                    "System alert has no safe unambiguous ref dismiss button; refusing unsafe tap.",
                )
            sb_label, sb_item = sb_hit
            initial_bounds = extract_screen_bounds(current, device_info)
            fresh_state = client.page_source(visible_only=True, max_children=50)
            _check_blocked(fresh_state)
            fresh_sb_item: Optional[Dict[str, Any]] = None
            if fresh_state.get("system_alert") is True:
                try:
                    fresh_sb_res = client.find_element(
                        element_id=sb_label,
                        bundle_id="com.apple.springboard",
                        match="exact",
                    )
                except ICtrlTransportError:
                    fresh_sb_res = {}
                if isinstance(fresh_sb_res, dict):
                    _check_blocked(fresh_sb_res)
                    fresh_sb_item = _resolve_find_element_item(
                        fresh_sb_res,
                        expected_label=sb_label,
                        safe_dismiss_only=True,
                        require_ref=True,
                    )
            verification = verify_springboard_before_tap(
                fresh_state,
                initial_state=current,
                initial_sb_item=sb_item,
                fresh_sb_item=fresh_sb_item,
                initial_bounds=initial_bounds,
                device_info=device_info,
                has_active_interruption=_has_active_interruption,
            )
            if verification.outcome == "already_dismissed":
                current = verification.fresh_state
                continue
            assert verification.target is not None
            _tap_target(client, verification.target)
            current = client.page_source(visible_only=True, max_children=50)
            _check_blocked(current)
            continue

        if active:
            promo = current.get("promo_popup")
            close_candidates = current.get("close_candidates") or []
            combined: List[Dict[str, Any]] = []
            if isinstance(close_candidates, list):
                combined.extend(c for c in close_candidates if isinstance(c, dict))
            if isinstance(promo, dict):
                promo_buttons = promo.get("buttons") or promo.get("close_candidates") or []
                if isinstance(promo_buttons, list):
                    combined.extend(c for c in promo_buttons if isinstance(c, dict))

            # Tier 1: exact-match safe label whitelist with mandatory pre-tap page_source re-fetch.
            tier1_item = _pick_safe_candidate_item(combined)
            if tier1_item is not None:
                initial_bounds = extract_screen_bounds(current, device_info)
                fresh_state = client.page_source(visible_only=True, max_children=50)
                _check_blocked(fresh_state)
                verification = verify_tier1_before_tap(
                    fresh_state,
                    chosen_item=tier1_item,
                    initial_bounds=initial_bounds,
                    device_info=device_info,
                    has_active_interruption=_has_active_interruption,
                )
                if verification.outcome == "already_dismissed":
                    current = verification.fresh_state
                    continue
                assert verification.target is not None
                _tap_target(client, verification.target)
                current = client.page_source(visible_only=True, max_children=50)
                _check_blocked(current)
                continue

            # Tier 2 (unlabeled Accessibility geometry) & Tier 3 (Set-of-Mark closed-set choice).
            selected = _select_unlabeled_or_som_candidate(
                client,
                current,
                device_info=device_info,
                set_of_mark_selector=set_of_mark_selector,
                visual_budget=budget,
            )
            if selected is None:
                raise CollectorBlockedError(
                    "unrecognized_overlay",
                    "Overlay or popup has no verified safe dismiss target; stopping cleanly.",
                )

            candidate, used_visual, screen_w, screen_h = selected
            fresh_state = client.page_source(visible_only=True, max_children=50)
            _check_blocked(fresh_state)
            verification = verify_candidate_before_tap(
                fresh_state,
                candidate,
                screen_width=screen_w,
                screen_height=screen_h,
                device_info=device_info,
                has_active_interruption=_has_active_interruption,
            )
            if verification.outcome == "already_dismissed":
                current = verification.fresh_state
                continue

            if used_visual:
                budget.consume()
            assert verification.target is not None
            _tap_target(client, verification.target)
            current = client.page_source(visible_only=True, max_children=50)
            _check_blocked(current)
            continue

        return current

    _check_blocked(current)
    check_security_challenge_or_raise(current, in_overlay=_has_active_interruption(current))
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
    device_info: Optional[Dict[str, Any]] = None,
    set_of_mark_selector: Optional[SetOfMarkSelector] = None,
    visual_budget: Optional[VisualTapBudget] = None,
) -> Dict[str, Any]:
    """Polls `page_source()` until `settle.stable` is True without blind sleeps."""
    return _wait_until_settled_impl(
        client,
        dismiss_fn=dismiss_interruptions,
        max_polls=max_polls,
        device_info=device_info,
        set_of_mark_selector=set_of_mark_selector,
        visual_budget=visual_budget,
    )


class ICtrlPhoneCollector:
    """Orchestrates unlocked preflight, safe navigation, zero-blind-tap dismissal, and bill parsing."""

    def __init__(
        self,
        *,
        collector_name: str,
        client: ICtrlClient,
        apps: Sequence[str] = ("wechat", "alipay"),
        pages: int = 3,
        max_settle_polls: int = 8,
        navigate: bool = True,
        set_of_mark_selector: Optional[SetOfMarkSelector] = None,
        max_visual_taps: int = 1,
        reference_dt: Optional[datetime] = None,
        runner_device_udid: Optional[str] = None,
        runner_bundle_id: Optional[str] = None,
        stop_server_after_run: bool = False,
        collect_source: Optional[str] = None,
        auth_wait_seconds: float = 0.0,
        unlock_wait_seconds: float = 0.0,
        read_details: bool = False,
        read_balances: bool = False,
        lookback_days: int = 2,
        known_cache_path: Optional[Path] = None,
    ) -> None:
        self.collector_name = validate_collector_name(collector_name)
        self.client = client
        self.apps = tuple(app.lower() for app in apps)
        self.pages = max(1, int(pages))
        self.max_settle_polls = max(1, int(max_settle_polls))
        self.navigate = bool(navigate)
        self.set_of_mark_selector = set_of_mark_selector
        if type(max_visual_taps) is not int or max_visual_taps not in (0, 1):
            raise ValueError("max_visual_taps must be exact integer 0 or 1 (hard cap <= 1 per run)")
        self.max_visual_taps = max_visual_taps
        self.reference_dt = reference_dt
        self.runner_device_udid = (runner_device_udid or "").strip() or None
        self.runner_bundle_id = (runner_bundle_id or "").strip() or None
        self.stop_server_after_run = bool(stop_server_after_run)
        self.collect_source = (collect_source or "").strip() or None
        self.auth_wait_seconds = max(0.0, float(auth_wait_seconds))
        self.unlock_wait_seconds = max(0.0, float(unlock_wait_seconds))
        self.read_details = bool(read_details)
        self.read_balances = bool(read_balances)
        self.lookback_days = max(1, int(lookback_days))
        self.known_cache = KnownRowCache(known_cache_path)

    def commit_known_cache(self) -> None:
        """Persists staged bill-detail fingerprints after delivery succeeds."""
        self.known_cache.commit()

    def preflight(self) -> Dict[str, Any]:
        return wait_for_unlocked_device(
            self.client,
            runner_device_udid=self.runner_device_udid,
            runner_bundle_id=self.runner_bundle_id,
            unlock_wait_seconds=self.unlock_wait_seconds,
        )

    def collect(self) -> List[CapturedEvent]:
        device_info = self.preflight()
        visual_budget = VisualTapBudget(max_taps=self.max_visual_taps)
        all_events: List[CapturedEvent] = []
        seen_ids: Set[str] = set()
        resolve_nav = lambda res, lbl, pref: _resolve_find_element_target(
            res, expected_label=lbl, safe_dismiss_only=False, require_ref=True, allow_prefix=pref
        )
        try:
            for app in self.apps:
                if app == "wechat":
                    bundle_id, parser, nav_steps = WECHAT_BUNDLE_ID, parse_wechat_collection, WECHAT_NAVIGATION_STEPS
                elif app == "alipay":
                    bundle_id, parser, nav_steps = ALIPAY_BUNDLE_ID, parse_alipay_collection, ALIPAY_NAVIGATION_STEPS
                else:
                    raise ValueError(f"Unsupported iCTRL app target: {app!r}")

                if (self.read_details or self.read_balances) and self.navigate:
                    if app == "wechat":
                        detailed = collect_wechat_detailed(
                            self.client,
                            collector_name=self.collector_name,
                            bundle_id=bundle_id,
                            read_details=self.read_details,
                            read_balances=self.read_balances,
                            lookback_days=self.lookback_days,
                            max_pages=self.pages,
                            auth_wait_seconds=self.auth_wait_seconds,
                            known_cache=self.known_cache,
                            dismiss_fn=dismiss_interruptions,
                            device_info=device_info,
                            set_of_mark_selector=self.set_of_mark_selector,
                            visual_budget=visual_budget,
                            reference_dt=self.reference_dt,
                        )
                    else:
                        detailed = collect_alipay_detailed(
                            self.client,
                            collector_name=self.collector_name,
                            bundle_id=bundle_id,
                            read_details=self.read_details,
                            read_balances=self.read_balances,
                            lookback_days=self.lookback_days,
                            max_pages=self.pages,
                            known_cache=self.known_cache,
                            dismiss_fn=dismiss_interruptions,
                            device_info=device_info,
                            set_of_mark_selector=self.set_of_mark_selector,
                            visual_budget=visual_budget,
                            reference_dt=self.reference_dt,
                        )
                    for event in detailed:
                        if event.id not in seen_ids:
                            seen_ids.add(event.id)
                            all_events.append(event)
                    continue

                launch_res = self.client.launch_app(bundle_id)
                _check_blocked(launch_res)
                last_settled = wait_until_settled(
                    self.client,
                    max_polls=self.max_settle_polls,
                    device_info=device_info,
                    set_of_mark_selector=self.set_of_mark_selector,
                    visual_budget=visual_budget,
                )

                nav_snapshots: List[CapturedEvent] = []
                if self.navigate:
                    nav_snapshots, last_settled = navigate_to_bills(
                        self.client,
                        app,
                        nav_steps,
                        collector_name=self.collector_name,
                        wallet_capture=_WALLET_CAPTURE_STEPS.get(app),
                        max_settle_polls=self.max_settle_polls,
                        device_info=device_info,
                        set_of_mark_selector=self.set_of_mark_selector,
                        visual_budget=visual_budget,
                        dismiss_fn=dismiss_interruptions,
                        resolve_fn=resolve_nav,
                        tap_fn=_tap_target,
                        reference_dt=self.reference_dt,
                        auth_wait_seconds=self.auth_wait_seconds,
                    )

                channel = last_settled.get("channel") if isinstance(last_settled, dict) else None
                prefer_ocr = (
                    self.collect_source == "ocr"
                    or (self.collect_source is None and app == "alipay")
                    or (isinstance(channel, dict) and channel.get("recommended") == "ocr")
                )
                if prefer_ocr and hasattr(self.client, "screen_text") and hasattr(self.client, "page"):
                    payload = collect_ocr_pages(
                        self.client,
                        pages=self.pages,
                        dismiss_fn=dismiss_interruptions,
                        device_info=device_info,
                        set_of_mark_selector=self.set_of_mark_selector,
                        visual_budget=visual_budget,
                    )
                else:
                    src_mode = self.collect_source or ("ocr" if app == "alipay" else None)
                    max_attempts = 4 if (self.navigate and app == "wechat" and self.auth_wait_seconds > 0.0) else 1
                    parsed = []
                    for attempt in range(max_attempts):
                        payload = (
                            self.client.collect(pages=self.pages, source=src_mode)
                            if src_mode
                            else self.client.collect(pages=self.pages)
                        )
                        _check_blocked(payload)
                        check_security_challenge_or_raise(payload, in_overlay=False)
                        try:
                            parsed = parser(payload, collector_name=self.collector_name, reference_dt=self.reference_dt)
                            break
                        except CollectorBlockedError as exc:
                            if exc.reason != "unrecognized_screen" or attempt + 1 >= max_attempts:
                                raise
                            time.sleep(1.5)
                    for event in [*parsed, *nav_snapshots]:
                        if event.id not in seen_ids:
                            seen_ids.add(event.id)
                            all_events.append(event)
                    continue
                _check_blocked(payload)
                check_security_challenge_or_raise(payload, in_overlay=False)
                parsed = parser(payload, collector_name=self.collector_name, reference_dt=self.reference_dt)
                for event in [*parsed, *nav_snapshots]:
                    if event.id not in seen_ids:
                        seen_ids.add(event.id)
                        all_events.append(event)
            if (self.read_details or self.read_balances) and hasattr(self.client, "home"):
                try:
                    self.client.home()  # type: ignore[attr-defined]
                except Exception:
                    pass
            return all_events
        finally:
            if self.stop_server_after_run and hasattr(self.client, "stop_server"):
                self.client.stop_server()  # type: ignore[attr-defined]


__all__ = [
    "ALIPAY_BUNDLE_ID",
    "ALIPAY_NAVIGATION_STEPS",
    "BLOCKED_REASONS",
    "CollectorBlockedError",
    "DEFAULT_MAX_DISMISS_ROUNDS",
    "DeviceLockedError",
    "EMPTY_BILL_MARKERS",
    "FORBIDDEN_ACTION_LABELS",
    "HARD_STOP_SECURITY_TOKENS",
    "ICtrlClient",
    "ICtrlPhoneCollector",
    "ICtrlTransportError",
    "SAFE_DISMISS_LABELS",
    "SetOfMarkCandidate",
    "SetOfMarkSelector",
    "SubprocessICtrlClient",
    "VisualTapBudget",
    "WECHAT_BUNDLE_ID",
    "WECHAT_NAVIGATION_STEPS",
    "dismiss_interruptions",
    "parse_alipay_collection",
    "parse_wechat_collection",
    "wait_until_settled",
]
