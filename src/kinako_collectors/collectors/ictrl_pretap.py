"""Mandatory pre-tap `page_source` re-fetch verification for iCTRL dismissal."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError
from kinako_collectors.collectors.ictrl_safety import (
    Frame,
    MAX_PRE_TAP_SHIFT_PT,
    SetOfMarkCandidate,
    check_security_challenge_or_raise,
    extract_forbidden_frames,
    extract_screen_bounds,
    extract_unlabeled_close_candidates,
    find_visible_node_by_ref,
    is_safe_dismiss_label,
    is_visible_element,
    item_label,
    parse_frame,
    parse_point,
    passes_frame_safety,
    passes_point_safety,
)


@dataclass(frozen=True)
class PreTapVerification:
    """Outcome of mandatory pre-tap `page_source` re-fetch verification."""

    outcome: str  # "tap" | "already_dismissed"
    fresh_state: Dict[str, Any]
    target: Optional[Dict[str, Any]] = None


def _resolve_fresh_bounds_or_raise(
    fresh_state: Dict[str, Any],
    *,
    initial_bounds: Optional[Tuple[float, float]],
    device_info: Optional[Dict[str, Any]],
) -> Optional[Tuple[float, float]]:
    state_bounds = extract_screen_bounds(fresh_state, None)
    if state_bounds is not None and initial_bounds is not None:
        if abs(state_bounds[0] - initial_bounds[0]) > 1.0 or abs(state_bounds[1] - initial_bounds[1]) > 1.0:
            raise CollectorBlockedError(
                "overlay_shifted",
                f"Screen bounds changed between inspection ({initial_bounds}) and pre-tap ({state_bounds}); aborting tap.",
            )
    return state_bounds or extract_screen_bounds(None, device_info) or initial_bounds


def _item_frame(item: Optional[Dict[str, Any]]) -> Optional[Frame]:
    if not isinstance(item, dict):
        return None
    return parse_frame(item.get("frame")) or parse_frame(item)


def _verify_item_geometry(
    *,
    initial_frame: Optional[Frame],
    initial_pt: Optional[Tuple[float, float]],
    fresh_frame: Optional[Frame],
    fresh_pt: Optional[Tuple[float, float]],
    screen_bounds: Tuple[float, float],
    forbidden_frames: Sequence[Tuple[str, Frame]],
    max_shift_pt: float,
    context: str,
) -> Tuple[float, float]:
    """Verifies initial & fresh geometry against `<= max_shift_pt`, bars, and `>= 24pt` clearance.

    Returns the verified tap coordinate `(x, y)` derived from `fresh_frame` center when present,
    or `fresh_pt` when point-only. Never allows an unverified raw `(x, y)` to override `fresh_frame`.
    """
    if initial_frame is None and initial_pt is None:
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            f"{context} requires initial logical geometry before pre-tap verification.",
        )

    screen_w, screen_h = screen_bounds

    if fresh_frame is not None:
        if initial_frame is not None:
            if fresh_frame.max_delta(initial_frame) > max_shift_pt:
                raise CollectorBlockedError("overlay_shifted", f"{context} frame shifted before tap.")
        else:
            assert initial_pt is not None
            if (
                abs(fresh_frame.center_x - initial_pt[0]) > max_shift_pt
                or abs(fresh_frame.center_y - initial_pt[1]) > max_shift_pt
            ):
                raise CollectorBlockedError(
                    "overlay_shifted",
                    f"{context} shifted between initial point and re-fetched frame.",
                )

        if not passes_frame_safety(
            fresh_frame,
            screen_width=screen_w,
            screen_height=screen_h,
            forbidden_frames=forbidden_frames,
        ):
            raise CollectorBlockedError(
                "unsafe_tap_clearance",
                f"{context} violated bar exclusion or 24pt forbidden clearance.",
            )

        if fresh_pt is not None:
            px, py = fresh_pt
            inside_frame = (
                fresh_frame.x <= px <= fresh_frame.right and fresh_frame.y <= py <= fresh_frame.bottom
            )
            if not inside_frame or not passes_point_safety(
                px,
                py,
                screen_width=screen_w,
                screen_height=screen_h,
                forbidden_frames=forbidden_frames,
            ):
                raise CollectorBlockedError(
                    "unsafe_tap_clearance",
                    f"{context} explicit coordinates disagree with verified frame or violate clearance.",
                )

        return fresh_frame.center_x, fresh_frame.center_y

    if initial_frame is not None:
        raise CollectorBlockedError("overlay_shifted", f"{context} frame disappeared on pre-tap re-fetch.")

    if fresh_pt is None or initial_pt is None:
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            f"{context} missing re-fetched coordinates.",
        )

    if max(abs(fresh_pt[0] - initial_pt[0]), abs(fresh_pt[1] - initial_pt[1])) > max_shift_pt:
        raise CollectorBlockedError("overlay_shifted", f"{context} coordinate shifted before tap.")

    if not passes_point_safety(
        fresh_pt[0],
        fresh_pt[1],
        screen_width=screen_w,
        screen_height=screen_h,
        forbidden_frames=forbidden_frames,
    ):
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            f"{context} coordinate lies inside system bars or within 24pt of a forbidden button.",
        )

    return fresh_pt


def verify_springboard_before_tap(
    fresh_state: Dict[str, Any],
    *,
    initial_state: Dict[str, Any],
    initial_sb_item: Dict[str, Any],
    fresh_sb_item: Optional[Dict[str, Any]],
    initial_bounds: Optional[Tuple[float, float]],
    device_info: Optional[Dict[str, Any]],
    has_active_interruption: Callable[[Dict[str, Any]], bool],
    max_shift_pt: float = MAX_PRE_TAP_SHIFT_PT,
) -> PreTapVerification:
    """Mandatory pre-tap verification for SpringBoard system alert dismiss buttons."""
    check_security_challenge_or_raise(fresh_state, in_overlay=has_active_interruption(fresh_state))
    if fresh_state.get("system_alert") is not True:
        return PreTapVerification(outcome="already_dismissed", fresh_state=fresh_state, target=None)

    raw_ref = initial_sb_item.get("ref")
    sb_ref = raw_ref.strip() if isinstance(raw_ref, str) and raw_ref.strip() else ""
    if not sb_ref:
        raise CollectorBlockedError("system_alert", "SpringBoard target missing stable ref.")

    fresh_bounds = _resolve_fresh_bounds_or_raise(
        fresh_state,
        initial_bounds=initial_bounds,
        device_info=device_info,
    )
    if fresh_bounds is None:
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            "Screen bounds required to verify SpringBoard alert button geometry.",
        )

    initial_state_node = find_visible_node_by_ref(initial_state, sb_ref)
    initial_frame = _item_frame(initial_sb_item) or _item_frame(initial_state_node)
    initial_pt = parse_point(initial_sb_item) or (
        parse_point(initial_state_node) if initial_state_node else None
    )

    fresh_forbidden = extract_forbidden_frames(fresh_state)
    fresh_state_node = find_visible_node_by_ref(fresh_state, sb_ref)
    verified_any = False

    if fresh_state_node is not None:
        node_label = item_label(fresh_state_node)
        if node_label and not is_safe_dismiss_label(node_label):
            raise CollectorBlockedError("overlay_shifted", "SpringBoard ref label changed to unsafe text.")
        _verify_item_geometry(
            initial_frame=initial_frame,
            initial_pt=initial_pt,
            fresh_frame=_item_frame(fresh_state_node),
            fresh_pt=parse_point(fresh_state_node),
            screen_bounds=fresh_bounds,
            forbidden_frames=fresh_forbidden,
            max_shift_pt=max_shift_pt,
            context="SpringBoard alert button",
        )
        verified_any = True

    if fresh_sb_item is not None:
        fresh_ref_raw = fresh_sb_item.get("ref")
        fresh_ref = fresh_ref_raw.strip() if isinstance(fresh_ref_raw, str) and fresh_ref_raw.strip() else ""
        if fresh_ref != sb_ref:
            raise CollectorBlockedError("overlay_shifted", "SpringBoard target ref changed before tap.")
        fresh_sb_frame = _item_frame(fresh_sb_item)
        fresh_sb_pt = parse_point(fresh_sb_item)
        if fresh_sb_frame is not None or fresh_sb_pt is not None:
            _verify_item_geometry(
                initial_frame=initial_frame,
                initial_pt=initial_pt,
                fresh_frame=fresh_sb_frame,
                fresh_pt=fresh_sb_pt,
                screen_bounds=fresh_bounds,
                forbidden_frames=fresh_forbidden,
                max_shift_pt=max_shift_pt,
                context="SpringBoard alert button",
            )
            verified_any = True

    if not verified_any:
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            "SpringBoard alert button lacked verifiable pre-tap geometry.",
        )

    return PreTapVerification(outcome="tap", fresh_state=fresh_state, target={"ref": sb_ref})


def verify_candidate_before_tap(
    fresh_state: Dict[str, Any],
    candidate: SetOfMarkCandidate,
    *,
    screen_width: float,
    screen_height: float,
    device_info: Optional[Dict[str, Any]] = None,
    has_active_interruption: Callable[[Dict[str, Any]], bool],
    max_shift_pt: float = MAX_PRE_TAP_SHIFT_PT,
) -> PreTapVerification:
    """Verifies fresh `page_source` before tapping Tier 2/3 candidate (bounds, persistence, <=2pt, >=24pt)."""
    check_security_challenge_or_raise(fresh_state, in_overlay=has_active_interruption(fresh_state))
    if not has_active_interruption(fresh_state):
        return PreTapVerification(outcome="already_dismissed", fresh_state=fresh_state, target=None)

    fresh_bounds = _resolve_fresh_bounds_or_raise(
        fresh_state,
        initial_bounds=(screen_width, screen_height),
        device_info=device_info,
    )
    if fresh_bounds is None:
        raise CollectorBlockedError("overlay_shifted", "Missing screen bounds on pre-tap re-fetch.")
    fresh_w, fresh_h = fresh_bounds

    fresh_forbidden = extract_forbidden_frames(fresh_state)
    fresh_candidates = extract_unlabeled_close_candidates(
        fresh_state,
        screen_width=fresh_w,
        screen_height=fresh_h,
        forbidden_frames=fresh_forbidden,
    )

    matched: Optional[SetOfMarkCandidate] = None
    if candidate.ref is not None:
        for item in fresh_candidates:
            if item.ref == candidate.ref:
                matched = item
                break
    else:
        best_delta = max_shift_pt + 1.0
        for item in fresh_candidates:
            delta = item.frame.max_delta(candidate.frame)
            if delta <= max_shift_pt and delta < best_delta:
                best_delta = delta
                matched = item

    if matched is None:
        raise CollectorBlockedError(
            "overlay_shifted",
            "Close candidate disappeared or failed safety checks on pre-tap re-fetch; aborting tap.",
        )

    if matched.frame.max_delta(candidate.frame) > max_shift_pt:
        raise CollectorBlockedError(
            "overlay_shifted",
            f"Close candidate shifted more than {max_shift_pt}pt before tap; aborting tap.",
        )

    if not passes_frame_safety(
        matched.frame,
        screen_width=fresh_w,
        screen_height=fresh_h,
        forbidden_frames=fresh_forbidden,
    ):
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            "Close candidate violated bar exclusion or 24pt forbidden-action clearance on re-fetch.",
        )

    target: Dict[str, Any] = (
        {"ref": matched.ref}
        if matched.ref
        else {"x": matched.frame.center_x, "y": matched.frame.center_y}
    )
    return PreTapVerification(outcome="tap", fresh_state=fresh_state, target=target)


def verify_tier1_before_tap(
    fresh_state: Dict[str, Any],
    *,
    chosen_item: Dict[str, Any],
    initial_bounds: Optional[Tuple[float, float]],
    device_info: Optional[Dict[str, Any]],
    has_active_interruption: Callable[[Dict[str, Any]], bool],
    max_shift_pt: float = MAX_PRE_TAP_SHIFT_PT,
) -> PreTapVerification:
    """Mandatory pre-tap `page_source` re-fetch verification for Tier 1 labeled dismiss buttons."""
    check_security_challenge_or_raise(fresh_state, in_overlay=has_active_interruption(fresh_state))
    if not has_active_interruption(fresh_state):
        return PreTapVerification(outcome="already_dismissed", fresh_state=fresh_state, target=None)

    fresh_bounds = _resolve_fresh_bounds_or_raise(
        fresh_state,
        initial_bounds=initial_bounds,
        device_info=device_info,
    )
    if fresh_bounds is None:
        raise CollectorBlockedError(
            "unsafe_tap_clearance",
            "Screen bounds required to verify Tier 1 dismiss button geometry.",
        )

    combined: List[Dict[str, Any]] = []
    close_candidates = fresh_state.get("close_candidates")
    if isinstance(close_candidates, list):
        combined.extend(c for c in close_candidates if isinstance(c, dict))
    promo = fresh_state.get("promo_popup")
    if isinstance(promo, dict):
        promo_buttons = promo.get("buttons") or promo.get("close_candidates") or []
        if isinstance(promo_buttons, list):
            combined.extend(c for c in promo_buttons if isinstance(c, dict))

    wanted_ref = chosen_item.get("ref")
    wanted_ref_str = wanted_ref.strip() if isinstance(wanted_ref, str) and wanted_ref.strip() else None
    wanted_label = item_label(chosen_item).lower()

    matched_item: Optional[Dict[str, Any]] = None
    for item in combined:
        if not is_visible_element(item):
            continue
        lbl = item_label(item)
        if not is_safe_dismiss_label(lbl):
            continue
        item_ref = item.get("ref")
        item_ref_str = item_ref.strip() if isinstance(item_ref, str) and item_ref.strip() else None
        if wanted_ref_str is not None:
            if item_ref_str == wanted_ref_str:
                matched_item = item
                break
        elif lbl.lower() == wanted_label:
            matched_item = item
            break

    if matched_item is None:
        raise CollectorBlockedError(
            "overlay_shifted",
            "Tier 1 safe dismiss button disappeared on pre-tap re-fetch; aborting tap.",
        )

    verified_x, verified_y = _verify_item_geometry(
        initial_frame=_item_frame(chosen_item),
        initial_pt=parse_point(chosen_item),
        fresh_frame=_item_frame(matched_item),
        fresh_pt=parse_point(matched_item),
        screen_bounds=fresh_bounds,
        forbidden_frames=extract_forbidden_frames(fresh_state),
        max_shift_pt=max_shift_pt,
        context="Tier 1 dismiss button",
    )

    if wanted_ref_str is not None:
        return PreTapVerification(outcome="tap", fresh_state=fresh_state, target={"ref": wanted_ref_str})
    return PreTapVerification(
        outcome="tap",
        fresh_state=fresh_state,
        target={"x": verified_x, "y": verified_y},
    )


__all__ = [
    "PreTapVerification",
    "verify_candidate_before_tap",
    "verify_springboard_before_tap",
    "verify_tier1_before_tap",
]
