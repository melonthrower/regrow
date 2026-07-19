"""Perception layer: screenshot -> YOLO boxes -> SoM numbering -> VLM naming.

Pure-visual element discovery. No a11y tree is read anywhere here.

Reuses OmniParser building blocks from ``gui_rewalk.env.utils`` (import-only):
``predict_yolo`` -> pixel-space xyxy, ``remove_overlap_new`` -> drop overlaps,
``get_parsed_content_icon`` -> Florence-2 caption fallback. The naming step
sends one Set-of-Mark (numbered) screenshot to the VLM via
``agent.predict_mm`` and asks for a JSON array of {id, name, type, interactive}.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .prompts.grounding import (
    SEMANTIC_INVENTORY_PROMPT,
    TARGET_GROUNDING_PROMPT,
    VLM_GROUNDING_PROMPT,
    VLM_NAMING_PROMPT,
)
from .prompts.navigation import build_block_localization_prompt

logger = logging.getLogger(__name__)

# A modal disables the page behind it.  Center-only cropping is unsafe because a
# wide background box can have its center inside the dialog while most of the box
# remains on the inactive page.  Keep a small amount of grounding-box jitter, but
# require the substantial majority of each box to occupy the modal surface.
MODAL_MIN_BBOX_COVERAGE = 0.80
ACTIVE_SURFACE_PAGE = "page"
ACTIVE_SURFACE_DIALOG = "dialog"
ACTIVE_SURFACE_POPUP_MENU = "popup_menu"
ACTIVE_OVERLAY_SURFACE_KINDS = frozenset({
    ACTIVE_SURFACE_DIALOG,
    ACTIVE_SURFACE_POPUP_MENU,
})


def _normalize_surface_kind(value: Any, *, is_modal: bool = False) -> str:
    """Return the canonical active-surface kind from tolerant VLM output.

    Older cached responses only contain ``is_modal``.  They remain valid and are
    conservatively treated as dialogs.  Popup/menu aliases are kept distinct so
    the touch traversal can avoid treating a short transient option surface as a
    long page that needs scroll aggregation.
    """
    normalized = "_".join(
        str(value or "").strip().casefold().replace("-", " ").split())
    aliases = {
        "": ACTIVE_SURFACE_DIALOG if is_modal else ACTIVE_SURFACE_PAGE,
        "main": ACTIVE_SURFACE_PAGE,
        "main_page": ACTIVE_SURFACE_PAGE,
        "window": ACTIVE_SURFACE_PAGE,
        "modal": ACTIVE_SURFACE_DIALOG,
        "modal_dialog": ACTIVE_SURFACE_DIALOG,
        "popup": ACTIVE_SURFACE_POPUP_MENU,
        "menu": ACTIVE_SURFACE_POPUP_MENU,
        "dropdown": ACTIVE_SURFACE_POPUP_MENU,
        "drop_down": ACTIVE_SURFACE_POPUP_MENU,
        "option_list": ACTIVE_SURFACE_POPUP_MENU,
        "options": ACTIVE_SURFACE_POPUP_MENU,
        "context_menu": ACTIVE_SURFACE_POPUP_MENU,
        "overflow_menu": ACTIVE_SURFACE_POPUP_MENU,
        "bottom_sheet": ACTIVE_SURFACE_POPUP_MENU,
    }
    kind = aliases.get(normalized, normalized)
    if kind not in {
            ACTIVE_SURFACE_PAGE,
            ACTIVE_SURFACE_DIALOG,
            ACTIVE_SURFACE_POPUP_MENU}:
        kind = ACTIVE_SURFACE_DIALOG if is_modal else ACTIVE_SURFACE_PAGE
    if is_modal and kind == ACTIVE_SURFACE_PAGE:
        return ACTIVE_SURFACE_DIALOG
    return kind


def _semantic_surface_conflict(payload: Dict[str, Any]) -> bool:
    """Whether one inventory contradicts its own top-level active surface.

    Block roles may expose an inconsistent response, but they must never select
    or repair the active surface. The complete screenshot must be judged again.
    """
    if _normalize_surface_kind(payload.get("surface_kind")) != ACTIVE_SURFACE_PAGE:
        return False
    return any(
        _normalize_surface_kind(block.get("role")) in ACTIVE_OVERLAY_SURFACE_KINDS
        for block in (payload.get("blocks") or [])
        if isinstance(block, dict)
    )


def _bbox_sufficiently_inside_surface(
    bbox_xywh: List[int],
    surface_xywh: Optional[List[int]],
    min_coverage: float = MODAL_MIN_BBOX_COVERAGE,
) -> bool:
    """Whether enough of an element bbox lies inside an active modal surface.

    Both boxes use pixel ``[x, y, width, height]`` coordinates.  Missing or
    malformed modal geometry fails closed: without a trustworthy active surface
    the traversal must not click possibly inactive background controls.
    """
    if not (isinstance(bbox_xywh, (list, tuple)) and len(bbox_xywh) == 4
            and isinstance(surface_xywh, (list, tuple))
            and len(surface_xywh) == 4):
        return False
    try:
        bx, by, bw, bh = (float(v) for v in bbox_xywh)
        sx, sy, sw, sh = (float(v) for v in surface_xywh)
        threshold = float(min_coverage)
    except (TypeError, ValueError):
        return False
    if bw <= 0 or bh <= 0 or sw <= 0 or sh <= 0:
        return False
    threshold = max(0.0, min(1.0, threshold))
    ix0, iy0 = max(bx, sx), max(by, sy)
    ix1, iy1 = min(bx + bw, sx + sw), min(by + bh, sy + sh)
    intersection = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    return intersection / (bw * bh) >= threshold

# Second safety net after the VLM category: exact normalized labels for controls
# whose tap itself can terminate the session.  Exact matching is intentional:
# substring matching silently amputated harmless entries such as "Restart tour"
# and "Format SD card" before the Explorer could inspect their context.
DIRECT_DANGER_NAMES = frozenset({
    "shut down", "shutdown", "power off", "reboot", "restart", "log out",
    "logout", "sign out", "factory reset",
    "关机", "重启", "注销", "登出", "恢复出厂",
})

# [G2 表单抑制退休, 2026-07-03; 2026-07-07 用户 删除开关] 表单"整表算一个功能"的判定交给
# VLM(category=shallow)+deterministic frontier;旧的 form_field_indices 结构启发式(几何盲、把导航侧栏误当
# 表单抹掉)已彻底退休,form_idx 恒空。


@dataclass
class VisualElement:
    """A single detected, named, clickable region. Coordinates are pixels."""

    id: int                       # SoM index within its own state
    name: str                     # VLM-given semantic name (or caption fallback)
    bbox_xywh: List[int]          # [x, y, w, h] pixel space
    center: List[int]             # [cx, cy] pixel space — the click point
    el_type: str = "icon"         # button / icon / text / input / ...
    interactive: bool = True
    category: str = ""            # control | nav | input | static (VLM-assigned)
    back: bool = False            # [2026-07-07 用户] VLM-flagged "go back ONE level"
                                  # control (top-left ‹/Back/返回, or a dialog's own
                                  # close ×) — a backtrack STEP. NOT the window-close
                                  # × that quits the app (that is category=dangerous).
                                  # Consumed by _router_back; VLM labels, code doesn't
                                  # guess by position.
    selected: bool = False        # Current/active tab, navigation item, radio, etc.
                                  # It already represents the visible state and must
                                  # not be clicked as an unexplored function.
    score: float = 0.0            # YOLO confidence
    source: str = "yolo"          # yolo | caption | vlm | ocr
    uid: str = ""                 # cross-state visual identity (filled later)
    visited: bool = False
    scroll_steps: int = 0         # downward swipes from page top to reveal it
    priority: int = 0             # explore-order hint (0=nav .. 3=display); set
                                  # from category, NOT a keep/drop signal
    group: str = ""               # homogeneous-list group tag (VLM-assigned):
                                  # repeated same-kind items (multiple alarms /
                                  # contacts / songs) share one group label, so the
                                  # engine explores ONE representative not all N
    region: str = ""              # [REGION-SCROLL CHANGE 14] sub-region role this
                                  # element belongs to (nav_sidebar/content/toolbar/
                                  # tab_bar/form/...), set by _regional_scroll_dedup.
                                  # Carried into elem_dicts -> graph -> capability
                                  # synth's node->region->function grouping.
    region_id: str = ""           # [2026-07-08 用户 三层框架第2层] STABLE cross-node
                                  # region id (RegionRegistry rid, e.g. "r3"), set by
                                  # _regional_scroll_dedup alongside ``region``. Unlike
                                  # the role string (many regions share role
                                  # "nav_sidebar"), this is the identity the click
                                  # ledger keys on so a shared sidebar is deduped with
                                  # no seen_on>1 warm-up. Empty on mobile / no-dedup.
    abnormal_reason: str = ""     # terminal local outcome such as ``app_crash``;
                                  # persisted for resume/audit but never treated as
                                  # successful region/function coverage
    abnormal_detail: str = ""     # short human-readable evidence from focus guard
    # Appended after the legacy fields to preserve positional-constructor
    # compatibility.  Explicit availability is separate from the historically
    # noisy ``interactive`` guess.  ``None`` means the VLM did not provide
    # evidence, preserving old graphs/cached responses.  A visible disabled state
    # is terminal audit evidence, never a click candidate.
    enabled: Optional[bool] = None
    requires_permission: bool = False
    # Canonical VLM context, e.g. ``application_login``,
    # ``permission_required`` or ``system_settings_unlock``.  It is intentionally
    # semantic context rather than a name-keyword heuristic.
    blocked_reason: str = ""
    # Stateful controls are orthogonal to the historical four-way category.
    # Most value widgets stay node-local, but a reversible control whose value
    # changes which functions are visible/reachable is a functional-surface
    # transition and must be explored, regardless of application/control label.
    # Fields are appended for positional-constructor and old-graph compatibility.
    stateful: bool = False
    state_key: str = ""
    state_value: str = ""          # off | on | mixed | unknown
    effect_scope: str = ""         # function_set | data_only | unknown
    reversible: Optional[bool] = None
    risk: str = ""                 # none | connectivity | destructive | authentication | unknown
    # The active surface is observation-local geometry used only for safe live
    # rebinding.  It remains sidecar evidence, never a portable recipe address.
    # Overlay-bound elements must be re-grounded on the same live surface before
    # a click; a background look-alike cannot inherit this binding.
    surface_kind: str = ""          # page | dialog | popup_menu
    surface_bbox_xywh: Optional[List[int]] = None
    surface_scrollable: Optional[bool] = None
    # Optional VLM stability judgement used only for local block identity.
    # False excludes a volatile value from the block member signature; None
    # preserves legacy/cached observations and remains eligible.
    identity_anchor: Optional[bool] = None
    geometry_status: str = "grounded"
    # Stable identity remains ``name``.  This optional current-frame alias is
    # the exact text on a subordinate button/value affordance inside a labeled
    # compound control and is used only for live rebinding.
    action_label: str = ""

    def is_dangerous(self) -> bool:
        normalized = " ".join((self.name or "").strip().lower().split())
        return normalized in DIRECT_DANGER_NAMES

    def is_safe_stateful_surface(self) -> bool:
        """Whether this control may create a bounded functional-state branch.

        This is deliberately fail-closed: an ordinary toggle is not enough.
        Perception must explicitly say that it changes the available function
        set, is reversible, has no risk, and needs no permission/login.
        """
        return (
            bool(self.stateful)
            and self.effect_scope == "function_set"
            and self.state_value in {"off", "on"}
            and self.reversible is True
            and self.risk == "none"
            and self.enabled is not False
            and not self.requires_permission
            and not self.blocked_reason
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _function_record(element: VisualElement, category: str) -> Dict[str, Any]:
    """Portable observed-function record for controls not put on the frontier.

    Final destructive/commit buttons and ordinary form fields still describe
    application capabilities.  They must remain discoverable even when the
    exploration safety policy correctly refuses to click them.
    """
    return {
        "id": element.id,
        "name": element.name,
        "action_label": element.action_label,
        "el_type": element.el_type,
        "interactive": element.interactive,
        "enabled": element.enabled,
        "requires_permission": element.requires_permission,
        "blocked_reason": element.blocked_reason,
        "center": element.center,
        "bbox_xywh": element.bbox_xywh,
        "category": category,
        "group": element.group,
        "region": element.region,
        "region_id": element.region_id,
        "stateful": element.stateful,
        "state_key": element.state_key,
        "state_value": element.state_value,
        "effect_scope": element.effect_scope,
        "reversible": element.reversible,
        "risk": element.risk,
    }


def _optional_bool(value: Any) -> Optional[bool]:
    """Parse a VLM boolean without turning the string ``"false"`` into True."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1"}:
            return True
        if normalized in {"false", "no", "0"}:
            return False
    return None


def _availability_from_item(item: Optional[Dict[str, Any]]) -> Tuple[Optional[bool], bool, str]:
    """Return backward-compatible availability fields from one VLM element."""
    item = item if isinstance(item, dict) else {}
    enabled = _optional_bool(item.get("enabled"))
    requires_permission = _optional_bool(item.get("requires_permission"))
    blocked_reason = str(item.get("blocked_reason") or "").strip().lower()
    return enabled, bool(requires_permission), blocked_reason


def _action_label_from_item(item: Optional[Dict[str, Any]], *, name: str,
                            interactive: bool, category: str) -> str:
    """Keep only a distinct live affordance label for an interactive control."""
    item = item if isinstance(item, dict) else {}
    label = str(item.get("action_label") or "").strip()
    if not interactive or category == "display":
        return ""
    normalize = lambda value: " ".join(str(value or "").casefold().split())
    return "" if normalize(label) == normalize(name) else label


_STATE_VALUES = frozenset({"off", "on", "mixed", "unknown"})
_EFFECT_SCOPES = frozenset({"function_set", "data_only", "unknown"})
_STATE_RISKS = frozenset({
    "none", "connectivity", "destructive", "authentication", "unknown",
})


def _canonical_enum(value: Any, allowed, default: str = "unknown") -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "enabled": "on", "disabled": "off", "true": "on", "false": "off",
        "functionset": "function_set", "value_only": "data_only",
        "data": "data_only", "auth": "authentication",
    }
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in allowed else default


def _state_semantics_from_item(
    item: Optional[Dict[str, Any]],
) -> Tuple[bool, str, str, str, Optional[bool], str]:
    """Parse structured state semantics without guessing from control names."""
    item = item if isinstance(item, dict) else {}
    state_fields = {
        "stateful", "state_key", "state_value", "effect_scope", "reversible", "risk",
    }
    if not any(field in item for field in state_fields):
        # Preserve the exact old-cache/old-graph defaults.  Empty means the old
        # schema did not make a state claim; ``unknown`` means the new schema was
        # present but the model could not determine that field.
        return False, "", "", "", None, ""
    effect_scope = _canonical_enum(item.get("effect_scope"), _EFFECT_SCOPES)
    stateful_raw = _optional_bool(item.get("stateful"))
    stateful = bool(stateful_raw) or effect_scope == "function_set"
    state_key = " ".join(str(item.get("state_key") or "").strip().lower().split())
    state_value = _canonical_enum(item.get("state_value"), _STATE_VALUES)
    reversible = _optional_bool(item.get("reversible"))
    risk = _canonical_enum(item.get("risk"), _STATE_RISKS)
    return stateful, state_key, state_value, effect_scope, reversible, risk


_STATEFUL_WIDGET_TYPES = frozenset({
    "switch", "toggle", "checkbox", "radio", "radio button",
})


def _dedupe_stateful_aliases(
    elements: List["VisualElement"],
) -> List["VisualElement"]:
    """Collapse row-label/control aliases that describe one state axis.

    Mobile Settings commonly grounds both the whole labelled row and its compact
    trailing switch as interactive stateful controls.  A stable ``state_key`` is
    their semantic identity; the smallest explicit widget is the safest click
    target.  Conflicting known values are retained fail-closed.
    """
    grouped: Dict[str, List[Tuple[int, VisualElement]]] = {}
    for index, element in enumerate(elements or []):
        key = " ".join(
            str(getattr(element, "state_key", "") or "")
            .casefold().split())
        if bool(getattr(element, "stateful", False)) and key:
            grouped.setdefault(key, []).append((index, element))
    if not any(len(items) > 1 for items in grouped.values()):
        return list(elements or [])

    keep_ids = {id(element) for element in (elements or [])}
    for _key, items in grouped.items():
        if len(items) < 2:
            continue
        known_values = {
            str(getattr(element, "state_value", "") or "").casefold()
            for _index, element in items
            if str(getattr(element, "state_value", "") or "").casefold()
            in {"off", "on"}
        }
        if len(known_values) > 1:
            continue

        def _rank(item: Tuple[int, VisualElement]):
            index, element = item
            element_type = " ".join(
                str(getattr(element, "el_type", "") or "")
                .casefold().split())
            try:
                area = max(1, int(element.bbox_xywh[2])) * max(
                    1, int(element.bbox_xywh[3]))
            except Exception:
                area = 1 << 60
            return (
                element_type in _STATEFUL_WIDGET_TYPES,
                getattr(element, "interactive", None) is not False,
                -area,
                -index,
            )

        _canonical_index, canonical = max(items, key=_rank)
        for _index, alias in items:
            if alias is canonical:
                continue
            keep_ids.discard(id(alias))
    return [element for element in (elements or []) if id(element) in keep_ids]


def _to_pil(screenshot_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")


_TOKEN_RE = re.compile(r"[0-9a-z一-鿿]+")


def _shares_token(a: str, b: str) -> bool:
    """True iff the two labels share any meaningful token (case-insensitive).

    Used to detect VLM name-vs-OCR drift on dense screenshots: if a box's VLM
    name and its own OCR text overlap in NO token, the VLM name was mis-bound to
    this box. Latin words are matched as whole tokens; CJK by single character
    (no word boundaries). Empty/whitespace-only inputs never 'share'."""
    ta = set(_TOKEN_RE.findall((a or "").lower()))
    tb = set(_TOKEN_RE.findall((b or "").lower()))
    # also compare CJK at character granularity so '网络设置' vs '网络' overlaps
    ta |= {c for c in (a or "").lower() if "一" <= c <= "鿿"}
    tb |= {c for c in (b or "").lower() if "一" <= c <= "鿿"}
    return bool(ta and tb and (ta & tb))


def _xyxy_ratio_to_xywh_px(box: List[float], w: int, h: int) -> Tuple[List[int], List[int]]:
    """[x0,y0,x1,y1] in [0,1] -> ([x,y,w,h]px, [cx,cy]px)."""
    x0, y0, x1, y1 = box
    px = int(round(x0 * w))
    py = int(round(y0 * h))
    pw = max(1, int(round((x1 - x0) * w)))
    ph = max(1, int(round((y1 - y0) * h)))
    cx = px + pw // 2
    cy = py + ph // 2
    return [px, py, pw, ph], [cx, cy]



# Structured functional-state semantics are appended separately so the legacy
# SoM prompt remains byte-for-byte reviewable despite its historical encoding.


# Grounding prompt: ONE call directly locates + names + classifies every element.
# Unlike VLM_NAMING_PROMPT (which only labels pre-drawn YOLO boxes), this asks
# the VLM to find the elements itself and return their bbox, so prominent rows
# YOLO never boxed (the Settings home "Network & internet") are recovered and no
# OCR garbage is produced. Coordinates are 0~1000 normalized (Qwen convention);
# the parser converts x/1000*W, y/1000*H. Same four-category taxonomy as naming.
# VLM grounding is RETRIED on an empty/failed result rather than dropping to
# YOLO+OCR: an empty grounding is almost always TRANSIENT (a timeout or unparseable
# JSON), and a re-ask returns the same high-quality elements — whereas YOLO+OCR
# misses prominent rows (Settings "Network & internet") AND injects OCR garbage the
# user does not trust. Bounded so a genuinely element-less frame still terminates.
_GROUNDING_MAX_ATTEMPTS = 1
_GROUNDING_REQUEST_TIMEOUT = float(
    os.environ.get("GUIWALK_GROUNDING_TIMEOUT", "150"))




# A functional state branch exists only when the current target application's
# own interactive surface expands or contracts.  Keep this boundary identical
# for SoM naming and direct grounding so layout/theme controls cannot enter the
# reversible state transaction merely because they visibly change the screen.


# Completion is a traversal transition when it safely creates or opens another
# in-app state.  Keep this context rule identical in both perception paths and
# deliberately avoid a label allowlist: the same word can be safe or sensitive.


# Keep the execution-facing category policy identical in both perception paths.
# The VLM proposes a compact feature-entry label; the engine still verifies the
# real transition after clicking and retains all existing safety gates.


def _draw_som(image: Image.Image, boxes_xywh: List[List[int]]) -> np.ndarray:
    """Draw numbered red boxes (Set-of-Mark) on a copy. Returns ndarray (RGB)."""
    img = image.copy()
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 16)
    except Exception:
        font = ImageFont.load_default()
    for idx, (x, y, w, h) in enumerate(boxes_xywh):
        draw.rectangle([x, y, x + w, y + h], outline=(255, 0, 0), width=2)
        label = str(idx)
        ly = max(0, y - 16)
        # filled label chip for readability
        draw.rectangle([x, ly, x + 8 * len(label) + 4, ly + 15], fill=(255, 0, 0))
        draw.text((x + 2, ly), label, fill=(255, 255, 255), font=font)
    return np.asarray(img)


def _parse_vlm_json(raw: str):
    """Tolerant parse of the naming response.

    Returns ``(elements_list, meta)`` including the active-surface contract.
    Accepts the object shape {"window":..,"is_modal":..,"modal":..,"elements":[..]}
    or a bare [...] array (back-compat / model drift).
    """
    empty_meta = {
        "window": None,
        "is_modal": False,
        "modal": None,
        "surface_kind": ACTIVE_SURFACE_PAGE,
        "active_surface": None,
        "surface_scrollable": None,
        "is_system_dialog": False,
        "is_interruption": False,
        "page": None,
    }
    if not raw:
        return None, empty_meta
    txt = raw.strip()
    txt = re.sub(r"^```(?:json)?", "", txt).strip()
    txt = re.sub(r"```$", "", txt).strip()

    def _split(obj):
        if isinstance(obj, dict):
            is_modal = bool(obj.get("is_modal", False))
            surface_kind = _normalize_surface_kind(
                obj.get("surface_kind"), is_modal=is_modal)
            active_surface = obj.get("active_surface")
            if active_surface is None:
                active_surface = (obj.get("modal")
                                  if surface_kind in ACTIVE_OVERLAY_SURFACE_KINDS
                                  else obj.get("window"))
            # A structured popup/menu claim is itself an active-overlay claim,
            # even when an older/model-drift response forgot ``is_modal=true``.
            is_modal = bool(
                is_modal or surface_kind in ACTIVE_OVERLAY_SURFACE_KINDS)
            meta = {"window": obj.get("window"),
                    "is_modal": is_modal,
                    "modal": (obj.get("modal")
                              if obj.get("modal") is not None
                              else (active_surface if is_modal else None)),
                    "surface_kind": surface_kind,
                    "active_surface": active_surface,
                    "surface_scrollable": _optional_bool(
                        obj.get("surface_scrollable")),
                    "is_system_dialog": bool(obj.get("is_system_dialog", False)),
                    "is_interruption": bool(obj.get("is_interruption", False)),
                    "page": obj.get("page")}
            return obj.get("elements"), meta
        if isinstance(obj, list):
            return obj, dict(empty_meta)
        return None, dict(empty_meta)

    try:
        return _split(json.loads(txt))
    except Exception:
        pass
    m = re.search(r"\{.*\}", txt, re.DOTALL)
    if m:
        try:
            return _split(json.loads(m.group(0)))
        except Exception:
            pass
    m = re.search(r"\[.*\]", txt, re.DOTALL)
    if m:
        try:
            return _split(json.loads(m.group(0)))
        except Exception:
            return None, dict(empty_meta)
    return None, dict(empty_meta)


class VisualPerception:
    """Detects and names clickable regions from a screenshot, no a11y.

    Parameters
    ----------
    yolo_model : ultralytics YOLO model (from get_yolo_model)
    agent : GUIGenAgent — used for VLM unified naming via predict_mm
    caption_mp : optional Florence-2 {'model','processor'} for caption fallback
    box_threshold / iou_threshold : YOLO detection / overlap-removal knobs
    use_ocr : when True, run easyocr to recover text-only entries (e.g. left-nav
        menu items) that YOLO can't box. These get merged via the same
        ``remove_overlap_new`` OCR-priority logic the full OmniParser uses.
    ocr_engine : "easyocr" (official default) or "paddleocr". OmniParser itself
        ships NO OCR model — it imports easyocr/paddleocr exactly like this.
    ocr_languages : easyocr language list (default English + simplified Chinese)
    """

    def __init__(
        self,
        yolo_model,
        agent=None,
        caption_mp: Optional[Dict[str, Any]] = None,
        box_threshold: float = 0.05,
        iou_threshold: float = 0.7,
        batch_size: int = 128,
        use_ocr: bool = True,
        ocr_engine: str = "easyocr",
        ocr_languages: Optional[List[str]] = None,
        ocr_text_threshold: float = 0.5,
    ):
        self.yolo_model = yolo_model
        self.agent = agent
        self.caption_mp = caption_mp
        self.box_threshold = box_threshold
        self.iou_threshold = iou_threshold
        self.batch_size = batch_size
        self.use_ocr = use_ocr
        self.ocr_engine = ocr_engine
        self.ocr_languages = ocr_languages or ["en", "ch_sim"]
        self.ocr_text_threshold = ocr_text_threshold
        self.last_som_image: Optional[np.ndarray] = None
        # When True, detect_and_name sources elements from a SINGLE VLM grounding
        # call (name+type+category+bbox in one shot) instead of YOLO+OCR+SoM-naming.
        # Recovers prominent rows YOLO misses (Settings "Network & internet") and
        # emits no OCR garbage. Set by the engine/run for the pure-visual path;
        # YOLO+OCR stays as the automatic fallback when grounding returns nothing.
        self.use_vlm_grounding = False
        self.use_semantic_inventory = False
        self.fixture_inventory_provider = None
        self.last_semantic_blocks: List[Dict[str, Any]] = []
        self.last_semantic_inventory_response: Optional[str] = None
        self.last_block_localization: Dict[str, Any] = {}
        self.last_target_grounding: Dict[str, Any] = {}
        self.last_window_xywh: Optional[List[int]] = None  # active surface px
        # [A: real-window crop] desktop engine sets this to the wmctrl window rect
        # [x,y,w,h]px so grounding is cropped to the app window (GNOME Dock + top
        # bar dropped, not clicked). None on mobile/unset → fall back to the
        # VLM-reported window bbox (self.last_window_xywh) below.
        self.window_px_override: Optional[List[int]] = None
        self.last_is_modal: bool = False
        self.last_surface_kind: str = ACTIVE_SURFACE_PAGE
        self.last_surface_scrollable: Optional[bool] = None
        # [2026-07-07 用户] 整页 VLM 语义名(grounding 顺带出的 page 字段),供注册日志/
        # 监视窗口即时显示"这是什么页"(如"网络""蓝牙""搜索")。None = 本帧未命名。
        self.last_page_name: Optional[str] = None
        # [2026-07-07 用户] 过滤前的全量元素(含 display 标题),供 region-set 身份用。
        self.last_all_elements: List["VisualElement"] = []
        # [VLM label] the current overlay is a SYSTEM dialog (file chooser / print /
        # OS permission) — not an app function; engine skips exploring it. Set from
        # the grounding meta, replacing the old目录名 code heuristic.
        self.last_is_system_dialog: bool = False
        # [interruption dismiss] boot/first-run wizard, cookie/consent, update,
        # rating/permission/ad popup — an overlay to CLOSE, not explore; the engine
        # dismisses it to reveal the real page (task #42).
        self.last_is_interruption: bool = False
        self.last_node_local_functions: List[Dict[str, Any]] = []  # shallow recs
        self._ocr_reader = None  # lazy-initialised easyocr.Reader / PaddleOCR
        # Optional shared VLMRoleCache set by the engine. SoM naming uses a tight
        # pHash bucket; geometry-bearing grounding uses exact screenshot MD5 and
        # caches the raw response so every hit rebuilds fresh element objects.
        self.cache = None
        self.vlm_ledger = None
        self._cur_frame_bytes: Optional[bytes] = None  # frame being named now
        self.last_grounding_response: Optional[str] = None
        # [2026-07-07 用户 删除] state-reuse hook 已删(pHash 抄近路暗坑)——每帧真感知。

    @staticmethod
    def _semantic_token(value: Any) -> str:
        return "_".join(str(value or "").strip().casefold().replace("-", " ").split())

    @staticmethod
    def _json_object(response: Any) -> Optional[Dict[str, Any]]:
        text = str(response or "").strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S)
        try:
            value = json.loads(text)
            return value if isinstance(value, dict) else None
        except Exception:
            match = re.search(r"\{.*\}", text, re.S)
            if not match:
                return None
            try:
                value = json.loads(match.group(0))
                return value if isinstance(value, dict) else None
            except Exception:
                return None

    def semantic_inventory(self, screenshot_bytes: bytes, *,
                           force_refresh: bool = False,
                           navigation_context: str = "") -> List["VisualElement"]:
        """Return semantic blocks/elements; neither contract contains geometry."""
        from .visual_filter import candidate_priority, effective_category
        self._cur_frame_bytes = screenshot_bytes
        self.last_semantic_blocks = []
        self.last_semantic_inventory_response = None
        self.last_block_localization = {}
        self.last_target_grounding = {}
        self.last_page_name = None
        self.last_all_elements = []
        self.last_node_local_functions = []
        self.last_som_image = None
        self.last_window_xywh = None
        self.last_is_modal = False
        self.last_surface_kind = ACTIVE_SURFACE_PAGE
        self.last_surface_scrollable = None
        self.last_is_system_dialog = False
        self.last_is_interruption = False
        provider = getattr(self, "fixture_inventory_provider", None)
        if callable(provider):
            try:
                payload = provider()
            except Exception as exc:
                logger.warning("fixture oracle inventory failed: %s", exc)
                return []
            response = json.dumps(payload, ensure_ascii=False)
        else:
            if self.agent is None:
                return []
            image = _to_pil(screenshot_bytes)
            inventory_prompt = SEMANTIC_INVENTORY_PROMPT
            if str(navigation_context or "").strip():
                inventory_prompt += (
                    "\n\nNAVIGATION CONTEXT (factual supporting evidence):\n"
                    + str(navigation_context).strip()
                    + "\nUse this context to disambiguate visually sparse destinations "
                      "such as a screen saver, preview, or lock screen. The "
                      "screenshot remains primary, but do not discard a clear "
                      "source/action chain when naming an ambiguous frame."
                )
            try:
                from .visual_cache import predict_mm_role
                response, *_ = predict_mm_role(
                    self.agent, "semantic_inventory", inventory_prompt,
                    [np.asarray(image)], getattr(self, "vlm_ledger", None),
                    max_attempts=1, timeout_seconds=_GROUNDING_REQUEST_TIMEOUT,
                    use_response_cache=not force_refresh)
            except Exception as exc:
                logger.warning("semantic inventory call failed: %s", exc)
                return []
            payload = self._json_object(response)
        if not payload:
            logger.warning("semantic inventory returned invalid JSON")
            return []
        if _semantic_surface_conflict(payload):
            # Do not promote an overlay from its block label. Rejudge the same
            # complete frame so foreground selection stays a whole-image task.
            if callable(provider):
                logger.warning("fixture semantic inventory has a surface conflict")
                return []
            correction = (
                inventory_prompt
                + "\n\nCORRECTION: The previous answer contradicted its own "
                  "top-level active surface. Reinspect the complete screenshot "
                  "and decide the single frontmost interactive surface directly "
                  "from the image before producing blocks. Do not repair or "
                  "select the surface from a block role."
            )
            try:
                response, *_ = predict_mm_role(
                    self.agent, "semantic_inventory", correction,
                    [np.asarray(image)], getattr(self, "vlm_ledger", None),
                    max_attempts=1, timeout_seconds=_GROUNDING_REQUEST_TIMEOUT,
                    use_response_cache=False)
                payload = self._json_object(response)
            except Exception as exc:
                logger.warning("semantic active-surface correction failed: %s", exc)
                return []
            if not payload or _semantic_surface_conflict(payload):
                logger.warning("semantic active-surface conflict persisted; discarding frame")
                return []
        self.last_semantic_inventory_response = str(response or "")
        self.last_page_name = str(payload.get("page") or "").strip() or None
        self.last_surface_kind = _normalize_surface_kind(payload.get("surface_kind"))
        self.last_is_modal = self.last_surface_kind in ACTIVE_OVERLAY_SURFACE_KINDS
        self.last_surface_scrollable = _optional_bool(payload.get("surface_scrollable"))
        self.last_is_system_dialog = bool(payload.get("is_system_dialog", False))
        self.last_is_interruption = bool(payload.get("is_interruption", False))
        elements: List[VisualElement] = []
        blocks: List[Dict[str, Any]] = []
        node_local: List[Dict[str, Any]] = []
        for raw_block in payload.get("blocks") or []:
            if not isinstance(raw_block, dict):
                continue
            members = [v for v in (raw_block.get("elements") or []) if isinstance(v, dict)]
            role = self._semantic_token(raw_block.get("role")) or "other"
            local_id = f"b{len(blocks)}"
            member_ids: List[int] = []
            for item in members:
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                enabled, requires_permission, blocked_reason = _availability_from_item(item)
                stateful, state_key, state_value, effect_scope, reversible, risk = \
                    _state_semantics_from_item(item)
                el_type = str(item.get("type") or "other").strip()
                if el_type.casefold() == "tab":
                    # Tabs represent selection via ``selected``. Treating that
                    # axis as a mutable state control incorrectly routes normal
                    # navigation through stateful risk/restore gates.
                    stateful, state_key = False, ""
                    state_value, effect_scope = "unknown", "unknown"
                    reversible, risk = None, "unknown"
                category = effective_category(
                    str(item.get("category") or "").strip().lower(), name)
                element = VisualElement(
                    id=len(elements), name=name, bbox_xywh=[0, 0, 0, 0], center=[0, 0],
                    el_type=el_type,
                    interactive=bool(item.get("interactive", True)), category=category,
                    back=bool(item.get("back", False)), selected=bool(item.get("selected", False)),
                    score=1.0, source="semantic_inventory",
                    group=str(item.get("group") or "").strip(), region=role,
                    region_id=local_id, enabled=enabled,
                    requires_permission=requires_permission, blocked_reason=blocked_reason,
                    stateful=stateful, state_key=state_key, state_value=state_value,
                    effect_scope=effect_scope, reversible=reversible, risk=risk,
                    surface_kind=self.last_surface_kind,
                    surface_scrollable=self.last_surface_scrollable,
                    identity_anchor=_optional_bool(item.get("identity_anchor")),
                    geometry_status="semantic_only",
                    action_label=_action_label_from_item(
                        item, name=name,
                        interactive=bool(item.get("interactive", True)),
                        category=category))
                element.priority = (-1 if element.is_safe_stateful_surface()
                                    else candidate_priority(category, name))
                member_ids.append(element.id)
                elements.append(element)
                if category in {"shallow", "dangerous"}:
                    node_local.append(_function_record(element, category))
            if member_ids:
                blocks.append({"local_id": local_id, "role": role,
                               "note": str(raw_block.get("note") or "").strip(),
                               "scrollable": _optional_bool(raw_block.get("scrollable")),
                               "fixture_oracle": bool(raw_block.get("fixture_oracle", False)),
                               "element_ids": member_ids,
                               "element_names": [elements[i].name for i in member_ids]})
        self.last_semantic_blocks = blocks
        self.last_all_elements = list(elements)
        self.last_node_local_functions = node_local
        return elements

    def localize_semantic_blocks(
        self, screenshot_bytes: bytes, blocks: List[Dict[str, Any]], *,
        force_refresh: bool = False,
    ) -> Dict[str, List[int]]:
        """Ground anonymous blocks once for transient crops, never graph geometry."""
        self.last_block_localization = {}
        expected = [str(block.get("local_id") or "") for block in (blocks or [])]
        if (self.agent is None or not expected or any(not value for value in expected)
                or len(set(expected)) != len(expected)):
            self.last_block_localization = {"status": "invalid_request"}
            return {}
        image = _to_pil(screenshot_bytes)
        prompt = build_block_localization_prompt(blocks)
        try:
            from .visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "block_localization", prompt, [np.asarray(image)],
                getattr(self, "vlm_ledger", None), max_attempts=1,
                timeout_seconds=_GROUNDING_REQUEST_TIMEOUT,
                use_response_cache=not force_refresh)
        except Exception as exc:
            self.last_block_localization = {
                "status": "request_failed", "detail": str(exc)}
            return {}
        payload = self._json_object(response)
        diagnostic: Dict[str, Any] = {
            "raw_response": str(response or ""),
            "force_refresh": bool(force_refresh),
        }
        if (not payload
                or payload.get("coordinate_space") != "normalized_1000"
                or not isinstance(payload.get("blocks"), list)):
            diagnostic.update({"status": "invalid_response"})
            self.last_block_localization = diagnostic
            return {}
        known = set(expected)
        result: Dict[str, List[int]] = {}
        for item in payload["blocks"]:
            if not isinstance(item, dict):
                diagnostic.update({"status": "invalid_geometry"})
                self.last_block_localization = diagnostic
                return {}
            local_id = str(item.get("local_id") or "")
            bbox = item.get("bbox_1000")
            try:
                if local_id not in known or local_id in result or len(bbox) != 4:
                    raise ValueError("unknown/duplicate local id or wrong bbox length")
                if any(isinstance(v, bool) or float(v) != int(float(v)) for v in bbox):
                    raise ValueError("coordinates must be integers")
                x0, y0, x1, y1 = [int(float(v)) for v in bbox]
                if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
                    raise ValueError("bbox outside normalized_1000")
            except (TypeError, ValueError, IndexError):
                diagnostic.update({"status": "invalid_geometry"})
                self.last_block_localization = diagnostic
                return {}
            result[local_id] = [x0, y0, x1, y1]
        diagnostic.update({
            "status": "ok" if len(result) == len(expected) else "partial",
            "coordinate_space": "normalized_1000",
            "bboxes_1000": result,
            "missing_local_ids": [value for value in expected if value not in result],
        })
        self.last_block_localization = diagnostic
        return result

    def ground_target(self, screenshot_bytes: bytes, stored_target: "VisualElement",
                      force_refresh: bool = False,
                      correction_hint: str = "") -> Optional["VisualElement"]:
        """Ground one target in normalized_1000 and convert it to image pixels."""
        self.last_target_grounding = {}
        if self.agent is None:
            self.last_target_grounding = {"status": "agent_unavailable"}
            return None
        image = _to_pil(screenshot_bytes)
        width, height = image.size
        siblings: List[str] = []
        for block in self.last_semantic_blocks:
            if block.get("region_id") == getattr(stored_target, "region_id", ""):
                siblings = [str(v) for v in block.get("element_names") or []
                            if str(v) != str(getattr(stored_target, "name", ""))][:8]
                break
        target = {"name": getattr(stored_target, "name", ""),
                  "action_label": getattr(stored_target, "action_label", ""),
                  "category": getattr(stored_target, "category", ""),
                  "type": getattr(stored_target, "el_type", ""),
                  "block_role": getattr(stored_target, "region", ""),
                  "selected": bool(getattr(stored_target, "selected", False)),
                  "state_key": getattr(stored_target, "state_key", ""),
                  "siblings": siblings}
        prompt = TARGET_GROUNDING_PROMPT.format(
            width=width, height=height,
            target_json=json.dumps(target, ensure_ascii=False, sort_keys=True),
            correction_hint=str(correction_hint or "").strip())
        try:
            from .visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "target_grounding", prompt, [np.asarray(image)],
                getattr(self, "vlm_ledger", None), max_attempts=1,
                timeout_seconds=_GROUNDING_REQUEST_TIMEOUT,
                use_response_cache=not force_refresh)
        except Exception as exc:
            self.last_target_grounding = {"status": "request_failed", "detail": str(exc)}
            return None
        payload = self._json_object(response)
        diagnostic = {"raw_response": str(response or ""),
                      "force_refresh": bool(force_refresh),
                      "correction_hint": str(correction_hint or "")}
        if not payload or payload.get("found") is not True:
            diagnostic.update({"status": "target_not_found",
                               "reason": (payload or {}).get("reason", "invalid response")})
            self.last_target_grounding = diagnostic
            return None
        if payload.get("coordinate_space") != "normalized_1000":
            diagnostic.update({"status": "invalid_coordinate_space",
                               "reason": "coordinate_space must be normalized_1000"})
            self.last_target_grounding = diagnostic
            return None
        bbox, point = payload.get("bbox_1000"), payload.get("click_point_1000")
        try:
            if len(bbox) != 4 or len(point) != 2:
                raise ValueError("wrong geometry length")
            raw_values = list(bbox) + list(point)
            if any(isinstance(v, bool) or float(v) != int(float(v)) for v in raw_values):
                raise ValueError("coordinates must be normalized integers")
            x0, y0, x1, y1 = [int(float(v)) for v in bbox]
            cx, cy = [int(float(v)) for v in point]
        except (TypeError, ValueError, IndexError):
            diagnostic.update({"status": "invalid_geometry",
                               "reason": "missing/non-integer normalized coordinates"})
            self.last_target_grounding = diagnostic
            return None
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000
                and x0 <= cx < x1 and y0 <= cy < y1):
            diagnostic.update({"status": "invalid_geometry",
                               "reason": "outside normalized_1000 range or bbox",
                               "bbox_1000": [x0, y0, x1, y1],
                               "click_point_1000": [cx, cy]})
            self.last_target_grounding = diagnostic
            return None
        px0 = max(0, min(width - 1, int(round(x0 / 1000.0 * width))))
        py0 = max(0, min(height - 1, int(round(y0 / 1000.0 * height))))
        px1 = max(0, min(width, int(round(x1 / 1000.0 * width))))
        py1 = max(0, min(height, int(round(y1 / 1000.0 * height))))
        pcx = max(0, min(width - 1, int(round(cx / 1000.0 * width))))
        pcy = max(0, min(height - 1, int(round(cy / 1000.0 * height))))
        if not (px0 < px1 and py0 < py1
                and px0 <= pcx < px1 and py0 <= pcy < py1):
            diagnostic.update({"status": "invalid_geometry",
                               "reason": "normalized geometry collapsed after pixel conversion",
                               "bbox_1000": [x0, y0, x1, y1],
                               "click_point_1000": [cx, cy],
                               "image_size": [width, height]})
            self.last_target_grounding = diagnostic
            return None
        grounded = VisualElement(
            id=int(getattr(stored_target, "id", 0)), name=str(stored_target.name),
            bbox_xywh=[px0, py0, px1 - px0, py1 - py0], center=[pcx, pcy],
            el_type=str(getattr(stored_target, "el_type", "other")), interactive=True,
            category=str(getattr(stored_target, "category", "")),
            source="vlm_target_ground", region=str(getattr(stored_target, "region", "")),
            region_id=str(getattr(stored_target, "region_id", "")),
            geometry_status="live_target",
            action_label=str(getattr(stored_target, "action_label", "") or ""))
        diagnostic.update({"status": "matched", "reason": str(payload.get("reason") or ""),
                           "coordinate_space": "normalized_1000",
                           "bbox_1000": [x0, y0, x1, y1],
                           "click_point_1000": [cx, cy],
                           "image_size": [width, height],
                           "bbox_px_xyxy": [px0, py0, px1, py1],
                           "click_point_px": [pcx, pcy]})
        self.last_target_grounding = diagnostic
        return grounded

    def _get_ocr_reader(self):
        """Lazy OCR init, mirroring official OmniParser (which imports both
        easyocr and paddleocr). The repo's ``check_ocr_box`` references an
        uninitialised global ``paddle_ocr``/``reader`` (OCR was never actually
        wired here), so we own the reader instead of calling that helper.
        """
        if self._ocr_reader is None:
            import torch
            if self.ocr_engine == "paddleocr":
                from paddleocr import PaddleOCR
                # Match official OmniParser PaddleOCR config (lang fixed to 'en';
                # paddle's 'ch' model also reads latin, good enough for GUIs).
                self._ocr_reader = PaddleOCR(
                    lang="ch", use_angle_cls=False, show_log=False,
                    use_dilation=True, det_db_score_mode="slow")
            else:
                import easyocr
                self._ocr_reader = easyocr.Reader(
                    self.ocr_languages, gpu=torch.cuda.is_available())
        return self._ocr_reader

    def _ocr_elements(self, image: Image.Image) -> List[Dict[str, Any]]:
        """Return OCR text boxes as remove_overlap_new-style elements ([0,1] xyxy)."""
        from gui_rewalk.env.utils import int_box_area
        w, h = image.size
        img_np = np.asarray(image)
        try:
            reader = self._get_ocr_reader()
            if self.ocr_engine == "paddleocr":
                # paddle returns [[ [poly, (text, conf)], ... ]]
                result = reader.ocr(img_np, cls=False)[0] or []
                raw = [(item[0], item[1][0], item[1][1]) for item in result
                       if item[1][1] >= self.ocr_text_threshold]
            else:
                raw = reader.readtext(img_np, text_threshold=self.ocr_text_threshold)
        except Exception as e:
            logger.warning("OCR (%s) failed (%s); continuing YOLO-only",
                           self.ocr_engine, e)
            return []
        elems = []
        for poly, text, _conf in raw:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            bbox = [min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h]
            if int_box_area(bbox, w, h) <= 0:
                continue
            elems.append({"type": "text", "bbox": bbox, "interactivity": False,
                          "content": (text or "").strip(),
                          "source": "box_ocr_content_ocr"})
        return elems

    # ── detection ────────────────────────────────────────────────────────
    def detect(self, image: Image.Image) -> List[Dict[str, Any]]:
        """YOLO (+optional OCR) + overlap removal. Returns dicts: [0,1] xyxy bbox.

        With OCR enabled the result includes text-only entries (e.g. left-nav
        menu items) that YOLO alone misses — the dominant gap measured on the
        Settings page (YOLO 56 vs YOLO+OCR 78 boxes).
        """
        from gui_rewalk.env.utils import predict_yolo, remove_overlap_new
        import torch

        image = image.convert("RGB")
        w, h = image.size
        xyxy, conf, _ = predict_yolo(
            model=self.yolo_model, image=image, box_threshold=self.box_threshold,
            imgsz=(h, w), scale_img=False, iou_threshold=0.1, yolo_print=False,
        )
        yolo_ratio = (xyxy / torch.tensor([w, h, w, h], device=xyxy.device)).cpu().tolist() \
            if len(xyxy) else []
        conf_list = conf.cpu().tolist() if len(xyxy) else []
        elems = [
            {"type": "icon", "bbox": b, "interactivity": True, "content": None, "_score": s}
            for b, s in zip(yolo_ratio, conf_list)
        ]

        ocr_bbox = self._ocr_elements(image) if self.use_ocr else None
        if not elems and not ocr_bbox:
            return []

        filtered = remove_overlap_new(
            boxes=elems, iou_threshold=self.iou_threshold, ocr_bbox=ocr_bbox or None)
        score_by_box = {tuple(e["bbox"]): e.get("_score", 0.0) for e in elems}
        for e in filtered:
            if "_score" not in e:
                e["_score"] = score_by_box.get(tuple(e["bbox"]), 0.0)
        return filtered or []

    # ── naming ───────────────────────────────────────────────────────────
    def _name_with_vlm(self, som_image: np.ndarray, n: int):
        """Return (names_by_id, meta). meta = {window, is_modal, modal}.

        Priority-4: memoised by the SOURCE frame's pHash via the shared cache (if
        wired). YOLO boxes are recomputed deterministically from the same frame,
        so a cached id->name table stays valid for an identical re-perception.
        """
        empty_meta = {
            "window": None,
            "is_modal": False,
            "modal": None,
            "surface_kind": ACTIVE_SURFACE_PAGE,
            "active_surface": None,
            "surface_scrollable": None,
        }
        if self.agent is None:
            return {}, empty_meta
        cache = getattr(self, "cache", None)
        frame = getattr(self, "_cur_frame_bytes", None)
        if cache is not None and frame:
            hit, cached = cache.lookup_naming(frame)
            if hit:
                return cached
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "perception_naming", VLM_NAMING_PROMPT,
                [som_image], getattr(self, "vlm_ledger", None))
        except Exception as e:
            logger.warning("VLM naming call failed: %s", e)
            return {}, empty_meta
        parsed, meta = _parse_vlm_json(resp)
        if not parsed:
            logger.warning("VLM naming returned unparseable JSON; caption fallback")
            return {}, meta
        out: Dict[int, Dict[str, Any]] = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if 0 <= idx < n:
                out[idx] = item
        if cache is not None and frame:
            cache.put_naming(frame, (out, meta))
        return out, meta

    def _caption_fallback(self, filtered: List[Dict[str, Any]], image_np: np.ndarray) -> List[str]:
        if not self.caption_mp:
            return ["" for _ in filtered]
        try:
            from gui_rewalk.env.utils import get_parsed_content_icon
            import torch
            boxes_t = torch.tensor([e["bbox"] for e in filtered])
            caps = get_parsed_content_icon(
                boxes_t, starting_idx=0, image_source=image_np,
                caption_model_processor=self.caption_mp, prompt=None,
                batch_size=self.batch_size,
            )
            return [(c or "").strip() for c in caps]
        except Exception as e:
            logger.warning("Florence-2 caption fallback failed: %s", e)
            return ["" for _ in filtered]

    # ── VLM grounding (alternative element source) ───────────────────────
    def _ground_with_vlm(self, image, image_np, w, h, *,
                         force_refresh: bool = False) -> List["VisualElement"]:
        """One predict_mm returns ALL interactive elements with name/type/category
        + bbox (normalized [0,1000] -> px). No YOLO/OCR. Sets last_som_image (boxes
        drawn on the frame), last_window_xywh and last_is_modal. Returns the
        VisualElement list (empty list = grounding yielded nothing -> caller falls
        back to YOLO+OCR)."""
        from .visual_filter import window_ratio_to_px
        self.last_window_xywh = None
        self.last_is_modal = False
        self.last_surface_kind = ACTIVE_SURFACE_PAGE
        self.last_surface_scrollable = None
        self.last_is_system_dialog = False
        self.last_is_interruption = False
        self.last_grounding_response = None
        if self.agent is None:
            self.last_som_image = image_np
            return []
        frame = getattr(self, "_cur_frame_bytes", None)
        cache = getattr(self, "cache", None)
        cache_hit = False
        resp = None
        if cache is not None and frame and not force_refresh:
            cache_hit, resp = cache.lookup_grounding(frame)
        if not cache_hit:
            try:
                from .visual_cache import predict_mm_role
                resp, *_ = predict_mm_role(
                    self.agent, "grounding", VLM_GROUNDING_PROMPT,
                    [image_np], getattr(self, "vlm_ledger", None),
                    max_attempts=1,
                    timeout_seconds=_GROUNDING_REQUEST_TIMEOUT,
                    use_response_cache=not force_refresh)
            except Exception as e:
                logger.warning("VLM grounding call failed: %s", e)
                self.last_som_image = image_np
                return []
        self.last_grounding_response = resp
        parsed, meta = _parse_vlm_json(resp)

        # window / modal also come back in [0,1000] -> ratio for *_ratio_to_px
        def _ratio(b):
            if isinstance(b, (list, tuple)) and len(b) == 4:
                try:
                    return [max(0.0, min(1.0, float(v) / 1000.0)) for v in b]
                except (TypeError, ValueError):
                    return None
            return None
        surface_kind = _normalize_surface_kind(
            meta.get("surface_kind"), is_modal=bool(meta.get("is_modal")))
        surface_ratio = _ratio(meta.get("active_surface"))
        if surface_ratio is None and surface_kind in ACTIVE_OVERLAY_SURFACE_KINDS:
            surface_ratio = _ratio(meta.get("modal"))
        if surface_kind in ACTIVE_OVERLAY_SURFACE_KINDS:
            self.last_window_xywh = window_ratio_to_px(surface_ratio, (w, h))
            self.last_is_modal = True
            self.last_surface_kind = surface_kind
        else:
            self.last_window_xywh = window_ratio_to_px(_ratio(meta.get("window")), (w, h))
            self.last_is_modal = False
            self.last_surface_kind = ACTIVE_SURFACE_PAGE
        self.last_surface_scrollable = _optional_bool(
            meta.get("surface_scrollable"))
        self.last_is_system_dialog = bool(meta.get("is_system_dialog"))
        # [2026-07-08] grounding 路径此前漏设 is_interruption(只 reset 不赋值)→
        # dismisser 门(engine:_dismiss_interruptions)永远看到 False、从不触发关闭浮层。
        # 补上后, VLM 判定的更新/cookie/欢迎页等打断浮层才会被真正点掉再重看。
        self.last_is_interruption = bool(meta.get("is_interruption"))
        self.last_page_name = (str(meta.get("page") or "").strip() or None)

        elements: List[VisualElement] = []
        for item in (parsed or []):
            if not isinstance(item, dict):
                continue
            bbox = item.get("bbox") or item.get("bbox_2d") or item.get("box")
            if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
                continue
            try:
                x0, y0, x1, y1 = (float(v) for v in bbox)
            except (TypeError, ValueError):
                continue
            if x1 < x0:
                x0, x1 = x1, x0
            if y1 < y0:
                y0, y1 = y1, y0
            px = max(0, min(w - 1, int(round(x0 / 1000.0 * w))))
            py = max(0, min(h - 1, int(round(y0 / 1000.0 * h))))
            pw = max(1, int(round((x1 - x0) / 1000.0 * w)))
            ph_ = max(1, int(round((y1 - y0) / 1000.0 * h)))
            name = str(item.get("name", "")).strip()
            enabled, requires_permission, blocked_reason = _availability_from_item(item)
            (stateful, state_key, state_value, effect_scope,
             reversible, risk) = _state_semantics_from_item(item)
            elements.append(VisualElement(
                id=len(elements), name=name,
                bbox_xywh=[px, py, pw, ph_], center=[px + pw // 2, py + ph_ // 2],
                el_type=str(item.get("type", "icon")),
                interactive=bool(item.get("interactive", True)),
                enabled=enabled,
                requires_permission=requires_permission,
                blocked_reason=blocked_reason,
                stateful=stateful,
                state_key=state_key,
                state_value=state_value,
                effect_scope=effect_scope,
                reversible=reversible,
                risk=risk,
                category=str(item.get("category", "")).strip().lower(),
                score=1.0, source="vlm_ground",
                group=str(item.get("group", "")).strip().lower(),
                back=bool(item.get("back", False)),
                selected=bool(item.get("selected", False)),
                identity_anchor=(item.get("identity_anchor")
                                 if isinstance(item.get("identity_anchor"), bool)
                                 else None),
                action_label=_action_label_from_item(
                    item, name=name, interactive=bool(item.get("interactive", True)),
                    category=str(item.get("category") or "display").strip().lower()),
            ))
        self.last_som_image = (_draw_som(image, [e.bbox_xywh for e in elements])
                               if elements else image_np)
        # Cache only a usable response.  Empty/unparseable results keep the retry
        # path alive; a reviewer-triggered force refresh overwrites an older bad
        # but parseable grounding with the newer response.
        if (elements and cache is not None and frame
                and not cache_hit and not force_refresh):
            cache.put_grounding(frame, resp)
        return elements

    def _yolo_detect_name(self, image, image_np, w, h) -> Optional[List["VisualElement"]]:
        """Original pipeline: YOLO(+OCR) detect -> SoM -> VLM naming -> elements.
        Returns None when detection finds nothing. Sets last_som_image/window."""
        from .visual_filter import window_ratio_to_px
        filtered = self.detect(image)
        if not filtered:
            self.last_som_image = image_np
            return None

        boxes_xywh, centers = [], []
        for e in filtered:
            xywh, center = _xyxy_ratio_to_xywh_px(e["bbox"], w, h)
            boxes_xywh.append(xywh)
            centers.append(center)

        som_image = _draw_som(image, boxes_xywh)
        self.last_som_image = som_image
        vlm_names, vlm_meta = self._name_with_vlm(som_image, len(filtered))
        # Active surface = modal bbox when a modal is present (aligns with the
        # a11y traversal's _pick_active_surface), else the main window.
        if vlm_meta.get("is_modal") and vlm_meta.get("modal"):
            crop_box = window_ratio_to_px(vlm_meta.get("modal"), (w, h))
            self.last_is_modal = True
            self.last_surface_kind = _normalize_surface_kind(
                vlm_meta.get("surface_kind"), is_modal=True)
        else:
            crop_box = window_ratio_to_px(vlm_meta.get("window"), (w, h))
            self.last_is_modal = False
            self.last_surface_kind = ACTIVE_SURFACE_PAGE
        self.last_surface_scrollable = _optional_bool(
            vlm_meta.get("surface_scrollable"))
        self.last_window_xywh = crop_box
        captions = None
        if len(vlm_names) < len(filtered):
            captions = self._caption_fallback(filtered, image_np)

        elements: List[VisualElement] = []
        for i, e in enumerate(filtered):
            meta = vlm_names.get(i)
            enabled, requires_permission, blocked_reason = _availability_from_item(meta)
            (stateful, state_key, state_value, effect_scope,
             reversible, risk) = _state_semantics_from_item(meta)
            ocr_content = (e.get("content") or "").strip()
            is_text_box = e.get("type") == "text"
            category = ""
            if meta and (meta.get("name") or "").strip():
                name = str(meta["name"]).strip()
                el_type = str(meta.get("type", "icon"))
                interactive = bool(meta.get("interactive", True))
                category = str(meta.get("category", "")).strip().lower()
                source = "vlm"
                # (root cause #2) The VLM SoM-id->name table DRIFTS on dense
                # screenshots: it names a real row, but binds that name to the
                # WRONG box (a launcher app name on a Settings row). OCR text is
                # geometry-bound to THIS exact box and cannot drift across the map.
                # So when this box has its own OCR text AND the VLM name shares no
                # token with it, the VLM name is mis-bound — prefer the OCR label,
                # which actually sits at this box's location. Only overrides on a
                # genuine disagreement (no shared token); a matching name is kept.
                if ocr_content and not _shares_token(name, ocr_content):
                    logger.debug("name re-bind (drift): VLM '%s' != OCR '%s' at "
                                 "box %d -> using OCR", name, ocr_content, i)
                    name = ocr_content
                    source = "ocr_rebind"
            elif ocr_content:
                # OCR recovered the label (e.g. left-nav menu item). Treat as a
                # clickable nav entry — this is the whole point of adding OCR.
                name = ocr_content
                el_type = "text" if is_text_box else "icon"
                interactive = True
                category = "navigation"
                source = "ocr"
            else:
                name = (captions[i] if captions else "") or ""
                el_type = "icon"
                interactive = True
                source = "caption" if name else "yolo"
            elements.append(VisualElement(
                id=i, name=name, bbox_xywh=boxes_xywh[i], center=centers[i],
                el_type=el_type, interactive=interactive, category=category,
                enabled=enabled, requires_permission=requires_permission,
                blocked_reason=blocked_reason,
                stateful=stateful, state_key=state_key,
                state_value=state_value, effect_scope=effect_scope,
                reversible=reversible, risk=risk,
                score=round(float(e.get("_score", 0.0)), 4), source=source,
                selected=bool(meta.get("selected", False)) if meta else False,
                identity_anchor=(meta.get("identity_anchor")
                                 if meta and isinstance(
                                     meta.get("identity_anchor"), bool)
                                 else None),
                action_label=_action_label_from_item(
                    meta, name=name, interactive=interactive, category=category),
            ))
        return elements

    # ── public API ───────────────────────────────────────────────────────
    def detect_and_name(self, screenshot_bytes: bytes,
                        apply_filter: bool = True,
                        system_band: str = "both",
                        force_refresh: bool = False) -> List[VisualElement]:
        """Full pipeline: returns named VisualElements with pixel coords.

        When ``apply_filter`` is True (engine default), the result is the
        screenshot-only analogue of app_filter.py: elements outside the active
        surface (window, or modal bbox when a modal is present) are dropped, and
        the four-category model (graph_prompts.py) is applied —
        ``navigation`` is kept (clickable), while ``dangerous`` / ``shallow`` /
        ``display`` are dropped from the click set. ``shallow`` elements are
        also recorded in ``self.last_node_local_functions`` (discover, don't
        execute). Set ``apply_filter=False`` to keep everything (annotation).
        """
        from .visual_filter import (
            center_in_window, in_system_ui_band, should_record_node_local,
            candidate_priority, is_enqueueable, effective_category,
            window_ratio_to_px, keyboard_key_indices, form_field_indices,
            NAVIGATION_CATEGORY, candidate_access_outcome)

        # Remember the source frame so _name_with_vlm can pHash-key its cache.
        self._cur_frame_bytes = screenshot_bytes
        # A failed perception must not leak semantic metadata from the previous
        # frame into identity, review, or graph output.
        self.last_page_name = None
        self.last_all_elements = []
        self.last_node_local_functions = []
        self.last_grounding_response = None

        # [2026-07-07 用户 删除] pHash state-reuse 已删(暗坑): 它在 grounding 前用
        # pHash 判帧、绕过 region-set,框架相似的子页被误判成已见帧→复用旧元素→content
        # 永不更新→全部假合并。每帧都真感知,region-set 身份才可靠。

        image = _to_pil(screenshot_bytes)
        w, h = image.size
        image_np = np.asarray(image)

        # Element production — two interchangeable sources, then the shared filter:
        #   (A) VLM grounding (use_vlm_grounding=True): ONE predict_mm returns every
        #       interactive element with name/type/category + bbox directly
        #       ([0,1000]-normalized -> px), no YOLO/OCR. Recovers prominent rows
        #       YOLO never boxed (the Settings home "Network & internet") and emits
        #       none of the OCR garbage ("uuunU"/"VIUIAUIUI") YOLO+OCR produced.
        #   (B) YOLO(+OCR) -> SoM -> VLM naming (the original pipeline; fallback).
        # Each helper sets last_som_image/last_window_xywh/last_is_modal and returns
        # a VisualElement list (or None = nothing detected); the tail is shared.
        elements: Optional[List[VisualElement]] = None
        if getattr(self, "use_vlm_grounding", False):
            # Grounding gets one longer request (large structured output) instead
            # of short nested retries. Failure is handled fail-closed by _register.
            for _attempt in range(1, _GROUNDING_MAX_ATTEMPTS + 1):
                try:
                    elements = self._ground_with_vlm(
                        image, image_np, w, h,
                        force_refresh=force_refresh) or None
                except Exception as e:
                    logger.warning("VLM grounding call errored (attempt %d/%d): %s",
                                   _attempt, _GROUNDING_MAX_ATTEMPTS, e)
                    elements = None
                if elements is not None:
                    break
                if _attempt < _GROUNDING_MAX_ATTEMPTS:
                    logger.info("VLM grounding empty/failed; retrying (%d/%d)",
                                _attempt, _GROUNDING_MAX_ATTEMPTS)
                else:
                    logger.info("VLM grounding still empty after %d attempts; "
                                "returning [] (no YOLO/OCR fallback in grounding "
                                "mode — distrusted)", _GROUNDING_MAX_ATTEMPTS)
        else:
            elements = self._yolo_detect_name(image, image_np, w, h)
        if elements is None:
            return []  # nothing detected (blank frame, or all grounding retries empty)

        # normalise category to the resolved four-category value on every elem
        for el in elements:
            el.category = effective_category(el.category, el.name)
        # Modal active-surface isolation must use the WHOLE element box, not only
        # its center.  A background/sidebar box can span underneath a dialog and
        # still place its center inside the modal; accepting it pollutes both the
        # click frontier and the function-signature identity.  Retain boxes with
        # small grounding jitter (>=80% area inside), reject the rest.  If a
        # frame is labelled modal but its surface geometry is unusable, fail
        # closed to an empty active set.
        _modal_rejected = 0
        if self.last_is_modal:
            active_elements = [
                el for el in elements
                if _bbox_sufficiently_inside_surface(
                    el.bbox_xywh, self.last_window_xywh)
            ]
            _modal_rejected = len(elements) - len(active_elements)
        else:
            active_elements = list(elements)
        active_surface_kind = _normalize_surface_kind(
            getattr(self, "last_surface_kind", ""),
            is_modal=bool(self.last_is_modal))
        for element in active_elements:
            element.surface_kind = active_surface_kind
            element.surface_bbox_xywh = (
                list(self.last_window_xywh)
                if isinstance(self.last_window_xywh, (list, tuple))
                and len(self.last_window_xywh) == 4
                else None)
            element.surface_scrollable = getattr(
                self, "last_surface_scrollable", None)
        active_elements = _dedupe_stateful_aliases(active_elements)
        # [2026-07-07 用户] 存过滤前的【全量元素】(含 display 分区标题等非交互项)。页面
        # 身份(region-set)要看所有元素 —— display 标题(Wired/VPN/Network Proxy…)最稳定、
        # 最能锚定页面身份; 探索才只用 navigation 候选(下面过滤后的 kept)。模态帧的
        # “全量”严格指 active modal surface 内的全量，不包括失活背景。
        self.last_all_elements = list(active_elements)

        if not apply_filter:
            return elements

        # From this point on every modal candidate is already bbox-contained in
        # the active surface.  Non-modal behavior remains unchanged.
        elements = active_elements

        # (priority-1) Stop HARD-dropping display/shallow rows here — that was
        # the dominant silent, unrecoverable coverage loss (most real Settings
        # navigation rows get mis-tagged ``display``/``shallow`` by the one-shot
        # per-element category. Now we keep non-dangerous in-window inventory;
        # the deterministic frontier later executes only navigation. ``shallow``
        # rows are ALSO recorded as
        # node-local functions (discover, don't execute) as before. Only
        # ``dangerous`` (truly-irreversible-on-tap) and out-of-window stay out.
        # (D17 visual port) On-screen keyboard / keypad suppression. A search box
        # is discover-only: clicking it to register the search page is fine, but
        # the soft keyboard it pops must NEVER be explorable — otherwise the
        # engine clicks letter keys ('b','y','d'...), TYPES a query, and spawns a
        # phantom search-results subtree. Detect a real key CLUSTER (>= N keys)
        # and drop those keys from the enqueueable set (the same generic intent as
        # the a11y _filter_obvious_value_entry_controls). Keyboard-free pages are
        # untouched (empty set). Indices are over the full ``elements`` list.
        kbd_idx = keyboard_key_indices([el.name for el in elements])

        # (form-leaf port) Data-entry FORM suppression. A contact/event/settings
        # editor is ONE explorable function (the form exists = a capability); its
        # input fields + value-picker dropdowns (phone-type Home/Work/Mobile, date
        # Birthday, relationship Assistant) are data-entry mechanics, NOT separate
        # function pages, so they must NOT each be enqueued (else BFS over-explores
        # the form field-by-field — contacts: the Create-contact form ate 5 of 9
        # nodes via its pickers, so "Fix & manage -> Settings" was never reached).
        # USER DIRECTIVE: 只发现功能页面，不实现功能. Mirrors the a11y
        # _filter_obvious_value_entry_controls. Gate requires >=1 real text input,
        # so a nav drawer / options menu / dialog (no inputs) is untouched —
        # dff86e15 (genuine NEW-navigation overlays still split) is preserved. The
        # form's genuinely-navigational chrome (Save / X-close / Back / a "More
        # options" overflow) is an icon/button, never an input/picker -> survives.
        # [2026-07-07 用户 删除] FORM_FIELD_SUPPRESS 已退休(恒 False)——form_idx 恒空。
        form_idx: set = set()

        kept: List[VisualElement] = []
        node_local: List[Dict[str, Any]] = []
        n_win = n_danger = n_shallow = n_lowprio = n_kbd = n_form = n_sysui = 0
        # [SCROLL-MAP CHANGE 18/B1] which bands apply to THIS image: a middle
        # chunk of a tall stitched composite has real rows in both bands
        # ("none"); the first chunk only has the status bar ("top"), the last
        # only the nav bar ("bottom"). Default "both" = original behaviour.
        _band_top = system_band in ("both", "top")
        _band_bottom = system_band in ("both", "bottom")
        for idx, el in enumerate(elements):
            _safe_stateful = el.is_safe_stateful_surface()
            if in_system_ui_band(el.center, (w, h),
                                 top=_band_top, bottom=_band_bottom):
                # top status bar (clock/battery/signal/Wi-Fi/DND) or bottom nav
                # bar — system UI, never an app function. Drop it (do not enqueue,
                # do not record): clicking it yields a self-loop and its dynamic
                # clock text would pollute state identity.
                n_sysui += 1
                continue
            # Focus priority: when a MODAL dialog is open, crop to it (last_window_xywh
            # already = the modal bbox) so the BACKGROUND sidebar/content — which the
            # dialog covers and deactivates — is dropped, not treated as clickable.
            # Only WITHOUT a modal does the real-window override (Dock/top-bar crop)
            # apply. The A override must NOT outrank the modal, else a dialog's
            # background sidebar re-enters the click set and the router keeps aiming
            # at a covered sidebar item → loop (2026-07-03 Backups dialog).
            _win = (self.last_window_xywh if self.last_is_modal
                    else (self.window_px_override or self.last_window_xywh))
            if not center_in_window(el.center, _win, (w, h)):
                n_win += 1
                continue
            if idx in kbd_idx:
                # soft-keyboard / keypad key — never a function entry; do not
                # enqueue (so it is never clicked / typed). Not recorded as a
                # node-local function either (it carries no app capability).
                n_kbd += 1
                continue
            if idx in form_idx:
                # data-entry-form field / value-picker — the form is ONE leaf
                # function; do NOT enqueue this widget as a separate exploration
                # target. Record it as a node-local function so the form's fields
                # are still DISCOVERED (capability inventory), never EXECUTED.
                node_local.append(_function_record(el, "form-field"))
                n_form += 1
                continue
            if should_record_node_local(el.category, el.name) and not _safe_stateful:
                # shallow: record as a node-local function (discover, don't run)
                node_local.append(_function_record(el, "shallow"))
                n_shallow += 1
            # Retain explicitly unavailable controls in the node artifact so the
            # engine can persist an auditable ``disabled``/``permission_blocked``
            # terminal outcome.  They are not executable navigation candidates.
            _access_outcome = candidate_access_outcome(
                enabled=el.enabled,
                requires_permission=el.requires_permission,
                blocked_reason=el.blocked_reason,
                category=el.category,
                el_type=el.el_type,
            )
            if not is_enqueueable(
                    el.category, el.name,
                    enabled=el.enabled,
                    requires_permission=el.requires_permission,
                    blocked_reason=el.blocked_reason,
                    el_type=el.el_type) and not _access_outcome and not _safe_stateful:
                # Safety and discovery are orthogonal.  Do not execute a final
                # destructive/commit control, but retain it as an observed
                # (unverified) capability for the page/variant catalog.
                if el.category == "dangerous":
                    node_local.append(_function_record(el, "dangerous"))
                n_danger += 1
                continue  # dangerous — never enqueue
            el.priority = (-1 if _safe_stateful else
                           (98 if _access_outcome
                            else candidate_priority(el.category, el.name)))
            if el.category != NAVIGATION_CATEGORY and not _safe_stateful:
                n_lowprio += 1
            kept.append(el)
        self.last_node_local_functions = node_local
        if (_modal_rejected or n_win or n_danger or n_shallow or n_lowprio
                or n_kbd or n_form or n_sysui):
            logger.info("visual_filter: dropped %d modal-background + %d system-UI + %d outside + %d "
                        "dangerous + %d keyboard-keys + %d form-fields; kept %d/%d "
                        "(%d low-priority display/shallow retained as inventory, %d "
                        "shallow also recorded node-local, %d form-fields recorded "
                        "node-local, modal=%s)",
                        _modal_rejected, n_sysui, n_win, n_danger, n_kbd, n_form,
                        len(kept), len(elements), n_lowprio, n_shallow, n_form,
                        self.last_is_modal)
        # re-index so SoM ids stay contiguous for the kept set
        for new_id, el in enumerate(kept):
            el.id = new_id
        return kept
