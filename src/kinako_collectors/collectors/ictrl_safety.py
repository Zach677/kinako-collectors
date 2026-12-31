"""Zero-blind-tap physical safety guards and Set-of-Mark verification for iCTRL dismissal."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError
from kinako_collectors.collectors.ictrl_png import (
    MAX_PNG_DIMENSION,
    MAX_PNG_PIXELS,
    decode_png_rgb_rgba,
    encode_png_rgb_rgba,
    render_set_of_mark_png,
)

TOP_SYSTEM_BAR_PT = 96.0
BOTTOM_SYSTEM_BAR_PT = 96.0
MIN_FORBIDDEN_CLEARANCE_PT = 24.0
MAX_PRE_TAP_SHIFT_PT = 2.0
MIN_CLOSE_ICON_PT = 16.0
MAX_CLOSE_ICON_PT = 48.0
MIN_ASPECT_RATIO = 0.5
MAX_ASPECT_RATIO = 2.0
MAX_SOM_CANDIDATES = 9

SAFE_DISMISS_LABELS: Tuple[str, ...] = (
    "关闭", "取消", "跳过", "跳过广告", "暂不", "暂不需要", "稍后再说", "以后再说",
    "下次再说", "不再提示", "知道了", "我知道了", "残忍拒绝",
    "Dismiss", "Close", "Not Now", "Cancel",
)

SAFE_DISMISS_EXACT: FrozenSet[str] = frozenset(label.strip().lower() for label in SAFE_DISMISS_LABELS)

FORBIDDEN_ACTION_LABELS: Tuple[str, ...] = (
    "立即领取", "领取", "确认支付", "去支付", "付款", "开通",
    "同意并开通", "立即开通", "确认", "先享后付", "免密", "刷脸",
    "Pay", "Confirm", "Claim", "Allow", "Buy", "Upgrade", "Submit",
)

HARD_STOP_SECURITY_TOKENS: Tuple[str, ...] = (
    "验证码", "图形验证码", "安全验证", "安全校验", "滑块验证", "拖动滑块",
    "拼图验证", "图形验证", "人脸验证", "刷脸验证", "面容id", "面容 id",
    "指纹验证", "输入密码", "请输入密码", "支付密码",
    "确认付款", "立即支付", "确认支付", "身份验证",
    "captcha", "verification code", "security verification", "security check",
    "enter passcode", "passcode", "enter password", "face id", "touch id", "confirm payment",
)

OVERLAY_SECURITY_TOKENS: Tuple[str, ...] = ("滑块", "密码", "面容")

_ICON_ONLY_CLOSE_LABELS: FrozenSet[str] = frozenset({
    "", "×", "✕", "✖", "x", "icon_close", "ic_close", "btn_close", "close_icon", "关闭图标",
})

_CLICKABLE_ROLES: FrozenSet[str] = frozenset({
    "button", "xcuielementtypebutton",
    "link", "xcuielementtypelink",
})


@dataclass(frozen=True)
class Frame:
    """Axis-aligned logical point rectangle."""

    x: float
    y: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2.0

    def edge_distance(self, other: Frame) -> float:
        dx = max(0.0, other.x - self.right, self.x - other.right)
        dy = max(0.0, other.y - self.bottom, self.y - other.bottom)
        return math.hypot(dx, dy)

    def point_distance(self, px: float, py: float) -> float:
        dx = max(0.0, self.x - px, px - self.right)
        dy = max(0.0, self.y - py, py - self.bottom)
        return math.hypot(dx, dy)

    def max_delta(self, other: Frame) -> float:
        return max(
            abs(self.x - other.x),
            abs(self.y - other.y),
            abs(self.width - other.width),
            abs(self.height - other.height),
        )


@dataclass(frozen=True)
class SetOfMarkCandidate:
    """Verified Accessibility-tree close-button candidate numbered `1..K` for Set-of-Mark."""

    index: int
    frame: Frame
    ref: Optional[str] = None
    region: str = "top_right"


class VisualTapBudget:
    """Shared hard cap (`<= 1`) on visual-assisted taps across a full collection run."""

    def __init__(self, max_taps: int = 1) -> None:
        if type(max_taps) is not int or max_taps not in (0, 1):
            raise ValueError("max_taps must be exact integer 0 or 1 (hard cap <= 1 per run)")
        self.max_taps = max_taps
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_taps - self.used)

    def consume(self) -> None:
        if self.used >= self.max_taps:
            raise CollectorBlockedError(
                "visual_tap_budget_exhausted",
                f"Visual-assisted dismissal cap ({self.max_taps}) reached; stopping safely.",
            )
        self.used += 1


SetOfMarkSelector = Callable[
    [bytes, Sequence[SetOfMarkCandidate], Dict[str, Any]],
    Optional[int],
]


def _finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def parse_point(raw: Any) -> Optional[Tuple[float, float]]:
    """Parses explicit `{x, y}` or `{center: {x, y}}` coordinates without falling back to `frame`."""
    if not isinstance(raw, dict):
        return None
    x = _finite_float(raw.get("x"))
    y = _finite_float(raw.get("y"))
    if x is not None and y is not None:
        return x, y
    center = raw.get("center")
    if isinstance(center, dict):
        cx = _finite_float(center.get("x"))
        cy = _finite_float(center.get("y"))
        if cx is not None and cy is not None:
            return cx, cy
    return None


def parse_frame(raw: Any) -> Optional[Frame]:
    """Parses a logical-point frame dictionary `{x, y, width, height}`."""
    if not isinstance(raw, dict):
        return None
    x = _finite_float(raw.get("x"))
    y = _finite_float(raw.get("y"))
    w = _finite_float(raw.get("width"))
    h = _finite_float(raw.get("height"))
    if x is None or y is None or w is None or h is None or w <= 0.0 or h <= 0.0:
        return None
    return Frame(x=x, y=y, width=w, height=h)


def is_visible_element(item: Dict[str, Any]) -> bool:
    visibility = item.get("visibility")
    if isinstance(visibility, str) and visibility.strip().lower() == "offscreen":
        return False
    if item.get("visible") is False:
        return False
    return True


def item_label(item: Dict[str, Any]) -> str:
    raw = item.get("label") or item.get("title") or item.get("text") or ""
    return str(raw).strip()


def is_forbidden_label(label: str) -> bool:
    lowered = label.strip().lower()
    if not lowered:
        return False
    return any(token.lower() in lowered for token in FORBIDDEN_ACTION_LABELS)


def is_safe_dismiss_label(label: str) -> bool:
    cleaned = label.strip()
    if not cleaned or is_forbidden_label(cleaned):
        return False
    return cleaned.lower() in SAFE_DISMISS_EXACT


def extract_screen_bounds(
    state: Optional[Dict[str, Any]] = None,
    device_info: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[float, float]]:
    """Extracts logical screen `(width, height)` in points; returns None when unknown."""
    sources: List[Dict[str, Any]] = []
    for root in (state, device_info):
        if not isinstance(root, dict):
            continue
        sources.append(root)
        for key in ("screen", "viewport", "window", "screen_size", "bounds"):
            sub = root.get(key)
            if isinstance(sub, dict):
                sources.append(sub)
        system = root.get("system")
        if isinstance(system, dict):
            sources.append(system)
            for key in ("screen", "screen_size", "viewport"):
                sub = system.get(key)
                if isinstance(sub, dict):
                    sources.append(sub)

    for src in sources:
        w = _finite_float(
            src.get("point_width")
            if "point_width" in src
            else (src.get("width") if "width" in src else src.get("screen_width"))
        )
        h = _finite_float(
            src.get("point_height")
            if "point_height" in src
            else (src.get("height") if "height" in src else src.get("screen_height"))
        )
        if w is not None and h is not None and w > 0.0 and h > 0.0:
            return w, h
    if isinstance(state, dict) and isinstance(state.get("source"), str):
        app_match = re.search(
            r"^\s*Application,.*\{\{[\d.-]+,\s*[\d.-]+\},\s*\{([\d.]+),\s*([\d.]+)\}\}",
            state["source"],
            flags=re.MULTILINE,
        )
        if app_match:
            w = _finite_float(float(app_match.group(1)))
            h = _finite_float(float(app_match.group(2)))
            if w is not None and h is not None and w > 0.0 and h > 0.0:
                return w, h
    return None


def _is_explicit_clickable_node(node: Dict[str, Any]) -> bool:
    role = str(node.get("role") or node.get("type") or "").strip().lower()
    if role:
        return role in _CLICKABLE_ROLES
    return node.get("clickable") is True


def _iter_visible_nodes_with_context(
    node: Any,
    *,
    enclosing_frame: Optional[Frame] = None,
    clickable_ancestor_frame: Optional[Frame] = None,
    is_direct_close_candidate: bool = False,
    depth: int = 0,
    max_depth: int = 16,
) -> List[Tuple[Dict[str, Any], Optional[Frame], Optional[Frame], bool]]:
    if depth > max_depth or not isinstance(node, dict):
        return []
    if not is_visible_element(node):
        return []
    own_frame = parse_frame(node.get("frame"))
    next_enclosing = own_frame if own_frame is not None else enclosing_frame
    next_clickable = (
        own_frame
        if (own_frame is not None and _is_explicit_clickable_node(node))
        else clickable_ancestor_frame
    )
    out: List[Tuple[Dict[str, Any], Optional[Frame], Optional[Frame], bool]] = [
        (node, enclosing_frame, clickable_ancestor_frame, is_direct_close_candidate)
    ]
    for key in ("elements", "nodes", "children", "close_candidates", "buttons", "alerts"):
        child_list = node.get(key)
        # Only direct entries of `close_candidates` inherit explicit close-candidate eligibility.
        child_direct_close = key == "close_candidates"
        if isinstance(child_list, list):
            for child in child_list:
                if isinstance(child, dict):
                    out.extend(
                        _iter_visible_nodes_with_context(
                            child,
                            enclosing_frame=next_enclosing,
                            clickable_ancestor_frame=next_clickable,
                            is_direct_close_candidate=child_direct_close,
                            depth=depth + 1,
                            max_depth=max_depth,
                        )
                    )
    promo = node.get("promo_popup")
    if isinstance(promo, dict):
        promo_frame = parse_frame(promo.get("frame")) or next_enclosing
        out.extend(
            _iter_visible_nodes_with_context(
                promo,
                enclosing_frame=promo_frame,
                clickable_ancestor_frame=next_clickable,
                is_direct_close_candidate=False,
                depth=depth + 1,
                max_depth=max_depth,
            )
        )
    return out


def find_visible_node_by_ref(state: Any, ref: str) -> Optional[Dict[str, Any]]:
    """Returns the first visible Accessibility node in `state` matching exact `ref`."""
    wanted = ref.strip()
    if not wanted or not isinstance(state, dict):
        return None
    for node, _, _, _ in _iter_visible_nodes_with_context(state):
        raw_ref = node.get("ref")
        if isinstance(raw_ref, str) and raw_ref.strip() == wanted:
            return node
    return None


def _collect_page_texts(state: Dict[str, Any]) -> List[str]:
    """Extracts visible raw text from top-level fields, iCTRL `source`/`items`/`ocr_items`, and `pages`."""
    texts: List[str] = []

    def _collect_from_mapping(mapping: Dict[str, Any]) -> None:
        for key in ("title", "text", "label", "ocr_text", "alert_text", "source"):
            val = mapping.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val)
        lines = mapping.get("lines")
        if isinstance(lines, list):
            texts.extend(line for line in lines if isinstance(line, str) and line.strip())
        for list_key in ("items", "ocr_items"):
            entries = mapping.get(list_key)
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        for field in ("text", "label", "title"):
                            val = entry.get(field)
                            if isinstance(val, str) and val.strip():
                                texts.append(val)

    _collect_from_mapping(state)
    pages = state.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, str) and page.strip():
                texts.append(page)
            elif isinstance(page, dict):
                _collect_from_mapping(page)
    return texts


def detect_security_challenge(state: Any, *, in_overlay: bool = False) -> Optional[str]:
    """Scans visible screen text, elements, and dict `pages` nodes for CAPTCHA/auth/payment prompts."""
    if not isinstance(state, dict):
        return None
    texts = _collect_page_texts(state)

    roots: List[Dict[str, Any]] = [state]
    pages = state.get("pages")
    if isinstance(pages, list):
        roots.extend(page for page in pages if isinstance(page, dict))

    for root in roots:
        for node, _, _, _ in _iter_visible_nodes_with_context(root):
            for key in ("label", "title", "text", "value"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    texts.append(val)

    tokens = HARD_STOP_SECURITY_TOKENS + (OVERLAY_SECURITY_TOKENS if in_overlay else ())
    for text in texts:
        lowered = text.lower()
        for token in tokens:
            if token.lower() in lowered:
                return token
    return None


def check_security_challenge_or_raise(state: Any, *, in_overlay: bool = False) -> None:
    hit = detect_security_challenge(state, in_overlay=in_overlay)
    if hit is not None:
        raise CollectorBlockedError(
            "security_challenge",
            f"Hard stop on security/auth/payment prompt matching {hit!r}; refusing automated tap.",
        )


def extract_forbidden_frames(state: Dict[str, Any]) -> List[Tuple[str, Frame]]:
    """Collects frames of visible forbidden nodes and their enclosing clickable button containers."""
    results: List[Tuple[str, Frame]] = []
    for node, enclosing_frame, clickable_ancestor_frame, _ in _iter_visible_nodes_with_context(state):
        label = item_label(node)
        if not is_forbidden_label(label):
            continue
        own_frame = parse_frame(node.get("frame"))
        added = False
        if own_frame is not None:
            results.append((label, own_frame))
            added = True
        if clickable_ancestor_frame is not None and clickable_ancestor_frame != own_frame:
            results.append((label, clickable_ancestor_frame))
            added = True
        if not added and enclosing_frame is not None:
            results.append((label, enclosing_frame))
    return results


def _extract_explicit_overlay_frame(state: Dict[str, Any]) -> Optional[Frame]:
    """Returns explicit overlay bounds; fails closed (None) when no overlay frame is declared."""
    parsed = parse_frame(state.get("overlay_frame"))
    if parsed is not None:
        return parsed
    promo = state.get("promo_popup")
    if isinstance(promo, dict):
        return parse_frame(promo.get("frame"))
    return None


def _classify_close_region(frame: Frame, overlay: Frame) -> Optional[str]:
    overlay_mid_x = overlay.x + overlay.width / 2.0
    in_top_right = (
        frame.center_x >= overlay_mid_x
        and (overlay.y - 48.0) <= frame.center_y <= (overlay.y + overlay.height * 0.35)
    )
    if in_top_right:
        return "top_right"

    bottom_band_half_w = max(overlay.width * 0.25, 48.0)
    in_bottom_center = (
        abs(frame.center_x - overlay_mid_x) <= bottom_band_half_w
        and (overlay.y + overlay.height * 0.65) <= frame.center_y <= (overlay.bottom + 96.0)
    )
    if in_bottom_center:
        return "bottom_center"
    return None


def passes_frame_safety(
    frame: Frame,
    *,
    screen_width: float,
    screen_height: float,
    forbidden_frames: Sequence[Tuple[str, Frame]],
    top_bar: float = TOP_SYSTEM_BAR_PT,
    bottom_bar: float = BOTTOM_SYSTEM_BAR_PT,
    min_clearance: float = MIN_FORBIDDEN_CLEARANCE_PT,
) -> bool:
    if frame.x < 0.0 or frame.right > screen_width:
        return False
    if frame.y < top_bar or frame.bottom > (screen_height - bottom_bar):
        return False
    for _, bad_frame in forbidden_frames:
        if frame.edge_distance(bad_frame) < min_clearance:
            return False
    return True


def passes_point_safety(
    px: float,
    py: float,
    *,
    screen_width: float,
    screen_height: float,
    forbidden_frames: Sequence[Tuple[str, Frame]],
) -> bool:
    if px < 0.0 or px > screen_width:
        return False
    if py < TOP_SYSTEM_BAR_PT or py > (screen_height - BOTTOM_SYSTEM_BAR_PT):
        return False
    for _, bad_frame in forbidden_frames:
        if bad_frame.point_distance(px, py) < MIN_FORBIDDEN_CLEARANCE_PT:
            return False
    return True


def _is_explicit_clickable_close_node(node: Dict[str, Any], *, is_direct_close_candidate: bool) -> bool:
    role = str(node.get("role") or node.get("type") or "").strip().lower()
    if role:
        return role in _CLICKABLE_ROLES
    if node.get("clickable") is True:
        return True
    return is_direct_close_candidate


def extract_unlabeled_close_candidates(
    state: Dict[str, Any],
    *,
    screen_width: float,
    screen_height: float,
    forbidden_frames: Optional[Sequence[Tuple[str, Frame]]] = None,
) -> List[SetOfMarkCandidate]:
    """Tier 2 Accessibility geometry filter for explicit clickable unlabeled close buttons (`16–48pt`)."""
    overlay = _extract_explicit_overlay_frame(state)
    if overlay is None:
        return []
    bad_frames = list(forbidden_frames) if forbidden_frames is not None else extract_forbidden_frames(state)

    raw_candidates: List[Tuple[int, float, float, Frame, Optional[str], str]] = []
    seen_keys = set()
    for node, _, _, is_direct_close in _iter_visible_nodes_with_context(state):
        if node is state:
            continue
        frame = parse_frame(node.get("frame"))
        if frame is None:
            continue
        if not _is_explicit_clickable_close_node(node, is_direct_close_candidate=is_direct_close):
            continue
        label = item_label(node)
        if is_forbidden_label(label) or is_safe_dismiss_label(label):
            continue
        if label.lower() not in _ICON_ONLY_CLOSE_LABELS:
            continue
        if not (MIN_CLOSE_ICON_PT <= frame.width <= MAX_CLOSE_ICON_PT):
            continue
        if not (MIN_CLOSE_ICON_PT <= frame.height <= MAX_CLOSE_ICON_PT):
            continue
        aspect = frame.width / frame.height
        if not (MIN_ASPECT_RATIO <= aspect <= MAX_ASPECT_RATIO):
            continue
        if not passes_frame_safety(
            frame,
            screen_width=screen_width,
            screen_height=screen_height,
            forbidden_frames=bad_frames,
        ):
            continue
        region = _classify_close_region(frame, overlay)
        if region is None:
            continue
        ref_raw = node.get("ref")
        ref = ref_raw.strip() if isinstance(ref_raw, str) and ref_raw.strip() else None
        dedupe_key = (ref, round(frame.x, 1), round(frame.y, 1), round(frame.width, 1), round(frame.height, 1))
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        priority = 0 if region == "top_right" else 1
        raw_candidates.append((priority, frame.y, -frame.x, frame, ref, region))

    raw_candidates.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    return [
        SetOfMarkCandidate(index=idx, frame=frame, ref=ref, region=region)
        for idx, (_, _, _, frame, ref, region) in enumerate(raw_candidates[:MAX_SOM_CANDIDATES], start=1)
    ]


__all__ = [
    "BOTTOM_SYSTEM_BAR_PT",
    "FORBIDDEN_ACTION_LABELS",
    "Frame",
    "HARD_STOP_SECURITY_TOKENS",
    "MAX_CLOSE_ICON_PT",
    "MAX_PNG_DIMENSION",
    "MAX_PNG_PIXELS",
    "MAX_PRE_TAP_SHIFT_PT",
    "MIN_CLOSE_ICON_PT",
    "MIN_FORBIDDEN_CLEARANCE_PT",
    "OVERLAY_SECURITY_TOKENS",
    "SAFE_DISMISS_EXACT",
    "SAFE_DISMISS_LABELS",
    "SetOfMarkCandidate",
    "SetOfMarkSelector",
    "TOP_SYSTEM_BAR_PT",
    "VisualTapBudget",
    "check_security_challenge_or_raise",
    "decode_png_rgb_rgba",
    "detect_security_challenge",
    "encode_png_rgb_rgba",
    "extract_forbidden_frames",
    "extract_screen_bounds",
    "extract_unlabeled_close_candidates",
    "find_visible_node_by_ref",
    "is_forbidden_label",
    "is_safe_dismiss_label",
    "is_visible_element",
    "item_label",
    "parse_frame",
    "parse_point",
    "passes_frame_safety",
    "passes_point_safety",
    "render_set_of_mark_png",
]
