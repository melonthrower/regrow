# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Lightweight a11y-tree filtering and YOLO window-rect clipping.

Implements Design Decisions D1 (anchor/content classification), D2 (app-element
filtering via a11y hierarchy + window-rect clipping), and D3 (re-implemented
filter_nodes).
"""

from __future__ import annotations

import ast
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ...config.config import ANCHOR_TAGS, APP_A11Y_NAME_MAP, APP_BINARY_MAP

logger = logging.getLogger("desktopenv.graph.filter")

# ── Namespace URIs (must match OSWorld server output) ────────────────────────
STATE_NS_UBUNTU = "https://accessibility.ubuntu.example.org/ns/state"
COMPONENT_NS_UBUNTU = "https://accessibility.ubuntu.example.org/ns/component"

STATE_NS_WINDOWS = "https://accessibility.windows.example.org/ns/state"
COMPONENT_NS_WINDOWS = "https://accessibility.windows.example.org/ns/component"

# Tags considered interactive (superset from heuristic_retrieve.py)
INTERACTIVE_TAGS_ENDSWITH = (
    "item", "button", "heading", "label", "scrollbar",
    "searchbox", "textbox", "link", "tabelement",
    "textfield", "textarea", "menu",
)
INTERACTIVE_TAGS_EXACT = {
    "alert", "canvas", "check-box", "combo-box", "entry", "icon",
    "image", "paragraph", "scroll-bar", "section", "slider", "static",
    "tab", "page-tab", "table-cell", "terminal", "text",
}

# Tags that are often passive (non-clickable) display elements.
# For these, ``st:enabled`` alone is insufficient to prove interactivity;
# require ``st:focusable`` or ``st:sensitive`` as a stronger signal.
PASSIVE_CONTENT_TAGS = {"label", "icon", "image", "static", "text", "paragraph"}

# Tags that indicate a text-input field (D9 — compound actions)
INPUT_FIELD_TAGS = {"entry", "textfield", "textbox", "textarea", "searchbox"}

# Tags for inherently interactive controls that are actionable even without
# a ``name`` or ``text`` attribute (e.g. a nameless toggle switch).
_SELF_EVIDENT_INTERACTIVE_TAGS = {
    "push-button", "toggle-button", "check-box", "radio-button",
    "slider", "combo-box", "switch",
}

# Window-chrome button names to reject at source (before they enter the graph).
# Lowercase substrings — matched against node name.
_WINDOW_CHROME_NAMES = {
    "close", "minimize", "maximize", "restore", "unmaximize", "quit",
    "关闭", "最小化", "最大化", "还原",
}

# Parent containers that hold window-chrome buttons
_WINDOW_CHROME_PARENTS = {"title-bar"}

# Tags that are purely layout containers with no click-event handling.
# A label/icon whose ancestors (up to _ANCESTOR_CHECK_DEPTH levels) are ALL
# in this set is almost certainly display-only (e.g. keyboard-shortcut key
# caps "Ctrl", "+", "Q" inside an overlay).  Any structural ancestor
# (list-item, title-bar, dialog, push-button …) indicates the label is
# embedded in a clickable widget and should be kept.
_INERT_LAYOUT_TAGS = {"filler", "panel", "viewport", "scroll-pane"}
_ANCESTOR_CHECK_DEPTH = 5

# Containers that often own the click/selection action while their child label
# carries the visible text.  Keep these generic: list/menu/table/tree rows are
# common across GTK, web accessibility trees, and many desktop toolkits.
_ACTIONABLE_CONTAINER_TAGS = {
    "list-item", "menu-item", "table-cell", "tree-item", "row",
    "tab", "page-tab",
}

_TOP_LAYER_CONTAINER_TAGS = {"alert", "dialog", "menu", "popover", "popup-menu"}


@dataclass
class UIElement:
    """Structured representation of a single interactive UI element."""
    id: str
    tag: str
    name: str
    text: str
    role: str
    screen_x: int
    screen_y: int
    width: int
    height: int
    is_anchor: bool
    is_input_field: bool
    visited: bool = False
    global_uid: str = ""
    # Structural container chain (ancestor resource-ids, nearest-first) used
    # for scroll-stable element identity on platforms that expose resource-id
    # (e.g. Android uiautomator). Empty on platforms without resource-id
    # (GTK desktop), where global_uid falls back to coordinate zone. See D16.
    container_chain: str = ""
    # Extra metadata carried for debugging / logging
    extra: Dict = field(default_factory=dict)


# ── Coordinate parsing helpers ───────────────────────────────────────────────

def _parse_coord(raw: str) -> Tuple[int, int]:
    """Safely parse ``'(x, y)'`` using ``ast.literal_eval`` (no ``eval``)."""
    try:
        val = ast.literal_eval(raw)
        if isinstance(val, (tuple, list)) and len(val) == 2:
            return int(val[0]), int(val[1])
    except (ValueError, SyntaxError):
        pass
    return (-1, -1)


def _node_bbox(
    node: ET.Element,
    comp_ns: str,
) -> Tuple[int, int, int, int]:
    coords = _parse_coord(node.get(f"{{{comp_ns}}}screencoord", "(-1, -1)"))
    sizes = _parse_coord(node.get(f"{{{comp_ns}}}size", "(-1, -1)"))
    return coords[0], coords[1], sizes[0], sizes[1]


def _valid_bbox_tuple(bbox: Tuple[int, int, int, int]) -> bool:
    return bbox[0] >= 0 and bbox[1] >= 0 and bbox[2] > 0 and bbox[3] > 0


def _node_state_true(node: ET.Element, state_ns: str, key: str) -> bool:
    return node.get(f"{{{state_ns}}}{key}", "false") == "true"


def _is_actionable_container_node(node: ET.Element, state_ns: str) -> bool:
    if node.tag not in _ACTIONABLE_CONTAINER_TAGS:
        return False
    return any(
        _node_state_true(node, state_ns, key)
        for key in (
            "focusable", "selectable", "expandable", "checkable",
            "editable", "sensitive", "enabled",
        )
    )


def _first_descendant_text(node: ET.Element) -> str:
    for descendant in node.iter():
        text = (descendant.get("name", "") or descendant.text or "").strip()
        if text:
            return text
    return ""


def _extract_container_chain(
    node: ET.Element,
    parent_map: Dict[int, ET.Element],
    max_ids: int = 2,
) -> str:
    """Return a scroll-stable container signature for *node*.

    Walks ancestors collecting their ``resource-id`` (short form, after the
    last ``/``) and returns the nearest ``max_ids`` joined nearest-last, e.g.
    ``"list_container>recycler_view"``.  This identifies *which container* an
    element lives in without referencing screen coordinates, so it survives
    scrolling (vertical, horizontal, or zoom).

    Returns ``""`` when no ancestor exposes a resource-id (e.g. GTK desktop),
    in which case callers fall back to the legacy coordinate-zone identity.
    See design_decisions.md D16.
    """
    chain: list = []
    cur = parent_map.get(id(node))
    depth = 0
    while cur is not None and depth < 40:
        rid = cur.get("resource-id", "") or ""
        if rid:
            short = rid.split("/")[-1] if "/" in rid else rid
            chain.append(short)
        cur = parent_map.get(id(cur))
        depth += 1
    if not chain:
        return ""
    # chain is nearest-first; keep nearest `max_ids`, render nearest-last
    nearest = chain[:max_ids]
    return ">".join(reversed(nearest))


def _nearest_actionable_ancestor_info(
    node: ET.Element,
    parent_map: Dict[int, ET.Element],
    comp_ns: str,
    state_ns: str,
) -> Dict[str, Any]:
    cur = node
    for _ in range(_ANCESTOR_CHECK_DEPTH):
        parent = parent_map.get(id(cur))
        if parent is None:
            break
        if _is_actionable_container_node(parent, state_ns):
            bbox = _node_bbox(parent, comp_ns)
            if not _valid_bbox_tuple(bbox):
                break
            child_controls = [
                descendant.tag
                for descendant in parent.iter()
                if descendant is not parent
                and descendant is not node
                and descendant.tag in _SELF_EVIDENT_INTERACTIVE_TAGS
            ]
            return {
                "tag": parent.tag,
                "name": parent.get("name", "") or _first_descendant_text(parent),
                "bbox": {
                    "x": bbox[0],
                    "y": bbox[1],
                    "w": bbox[2],
                    "h": bbox[3],
                },
                "selected": _node_state_true(parent, state_ns, "selected"),
                "checked": _node_state_true(parent, state_ns, "checked"),
                "has_child_control": bool(child_controls),
                "child_control_tags": sorted(set(child_controls)),
            }
        cur = parent
    return {}


def _nearest_top_layer_ancestor_info(
    node: ET.Element,
    parent_map: Dict[int, ET.Element],
    comp_ns: str,
    state_ns: str,
) -> Dict[str, Any]:
    """Return the nearest modal/menu/dialog ancestor for layer-aware clicking."""
    cur = node
    depth = 0
    while True:
        parent = parent_map.get(id(cur))
        if parent is None:
            break
        is_modal = _node_state_true(parent, state_ns, "modal")
        is_top_layer_tag = parent.tag in _TOP_LAYER_CONTAINER_TAGS
        if is_modal or is_top_layer_tag:
            bbox = _node_bbox(parent, comp_ns)
            info: Dict[str, Any] = {
                "tag": parent.tag,
                "name": parent.get("name", ""),
                "modal": is_modal,
                "depth": depth,
            }
            if _valid_bbox_tuple(bbox):
                info["bbox"] = {
                    "x": bbox[0],
                    "y": bbox[1],
                    "w": bbox[2],
                    "h": bbox[3],
                }
            return info
        cur = parent
        depth += 1
    return {}


# ── Node-level judgement ─────────────────────────────────────────────────────

def judge_node(
    node: ET.Element,
    platform: str = "ubuntu",
    include_offscreen: bool = False,
) -> bool:
    """Return True if *node* is an interactive, visible, and sized element.

    When *include_offscreen* is True the ``showing`` check is relaxed so that
    elements with ``visible="true"`` but ``showing="false"`` are kept.  This
    is used by scroll-discovery (D8) to detect off-screen elements.
    """
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    comp_ns = COMPONENT_NS_UBUNTU if platform == "ubuntu" else COMPONENT_NS_WINDOWS

    tag = node.tag

    # ── Tag whitelist ────────────────────────────────────────────────────
    tag_ok = (
        tag.startswith("document")
        or any(tag.endswith(s) for s in INTERACTIVE_TAGS_ENDSWITH)
        or tag in INTERACTIVE_TAGS_EXACT
    )
    if not tag_ok:
        return False

    # ── Visibility ───────────────────────────────────────────────────────
    visible = node.get(f"{{{state_ns}}}visible", "false") == "true"
    showing = node.get(f"{{{state_ns}}}showing", "false") == "true"

    if platform == "ubuntu":
        if include_offscreen:
            # D8: accept visible-but-not-showing
            if not visible:
                return False
        else:
            if not (showing and visible):
                return False
    else:  # windows
        if not visible:
            return False

    # ── Interactivity ────────────────────────────────────────────────────
    enabled = node.get(f"{{{state_ns}}}enabled", "false") == "true"
    editable = node.get(f"{{{state_ns}}}editable", "false") == "true"
    expandable = node.get(f"{{{state_ns}}}expandable", "false") == "true"
    checkable = node.get(f"{{{state_ns}}}checkable", "false") == "true"
    if not (enabled or editable or expandable or checkable):
        return False

    # Stricter check for passive-content tags: st:enabled alone is not
    # enough (a static label can be "enabled" without being clickable).
    # Require st:focusable or st:sensitive as stronger evidence.
    if tag in PASSIVE_CONTENT_TAGS:
        focusable = node.get(f"{{{state_ns}}}focusable", "false") == "true"
        sensitive = node.get(f"{{{state_ns}}}sensitive", "false") == "true"
        if not (focusable or sensitive or editable or expandable or checkable):
            return False

    # ── Content (name / text) ────────────────────────────────────────────
    # Inherently interactive controls (buttons, toggles, checkboxes …) are
    # actionable even without a name — e.g. a nameless toggle switch.
    has_name = node.get("name", "") != ""
    has_text = node.text is not None and len(node.text) > 0
    if not (has_name or has_text) and tag not in _SELF_EVIDENT_INTERACTIVE_TAGS:
        return False

    # ── Geometry ─────────────────────────────────────────────────────────
    coords = _parse_coord(node.get(f"{{{comp_ns}}}screencoord", "(-1, -1)"))
    sizes = _parse_coord(node.get(f"{{{comp_ns}}}size", "(-1, -1)"))
    if coords[0] < 0 or coords[1] < 0 or sizes[0] <= 0 or sizes[1] <= 0:
        return False

    return True


# ── Anchor / content / input-field classification ────────────────────────────

def _classify_node(node: ET.Element) -> Tuple[bool, bool]:
    """Return ``(is_anchor, is_input_field)`` for a given node.

    Anchor nodes contribute their text to the skeleton hash (D1).
    Input-field nodes trigger compound actions (D9).
    """
    tag = node.tag.lower()
    name = (node.get("name", "") or "").lower()

    editable = any(
        key.endswith("editable") and str(value).lower() == "true"
        for key, value in node.attrib.items()
    )
    is_input = (
        tag in INPUT_FIELD_TAGS
        or any(tag.endswith(t) for t in ("textfield", "textarea", "searchbox", "textbox"))
        or (tag == "text" and editable)
    )

    is_anchor = False
    for anchor_tag in ANCHOR_TAGS:
        if tag == anchor_tag or tag.endswith(anchor_tag):
            is_anchor = True
            break
    # Breadcrumb-style names (contain "/" or ">")
    if not is_anchor and ("/" in name or ">" in name):
        is_anchor = True

    return is_anchor, is_input


# ── Main filtering function ─────────────────────────────────────────────────

def filter_nodes_for_app(
    a11y_xml: str,
    app_name: str,
    platform: str = "ubuntu",
    include_offscreen: bool = False,
    debug_screenshot_path: str = "",
    full_window: bool = False,
) -> List[UIElement]:
    """Filter the a11y XML tree to interactive elements belonging to *app_name*.

    Returns a list of :class:`UIElement` dataclass instances.

    *full_window*: when True (live execution / scenario rollout), do NOT clip
    the surface to a transient popup (e.g. an open combo dropdown). Traversal
    intentionally focuses the active popup (one state = one active surface),
    but a live agent must still see the whole window (sidebar nav etc.) so it
    can navigate. Modal *dialogs* are still scoped (they truly block the bg).
    """
    if not a11y_xml:
        return []

    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        logger.warning("Failed to parse a11y XML")
        return []

    comp_ns = COMPONENT_NS_UBUNTU if platform == "ubuntu" else COMPONENT_NS_WINDOWS

    # Walk tree to find the <application name=app_name> subtree
    app_subtree = _find_app_subtree(root, app_name)
    if app_subtree is None:
        if debug_screenshot_path:
            logger.debug(
                "No <application> subtree found for '%s' (screenshot=%s)",
                app_name,
                debug_screenshot_path,
            )
        else:
            logger.debug("No <application> subtree found for '%s'", app_name)
        return []

    # ── Active-frame scoping ──────────────────────────────────────────
    # When the app has multiple <frame> children (e.g. main window +
    # overlay dialog), restrict exploration to the *active* frame so
    # that background elements (sidebar behind a dialog) are excluded.
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    explore_subtree = _pick_active_surface(app_subtree, state_ns, comp_ns,
                                           skip_popup=full_window)

    # Build a set of nodes that live inside a title-bar (window chrome zone).
    # Any push-button whose name matches _WINDOW_CHROME_NAMES *or* whose
    # parent is a title-bar is dropped at source — before it ever enters
    # the graph or gets a global_uid.
    chrome_zone_nodes: set = set()
    for tb in explore_subtree.iter():
        if tb.tag in _WINDOW_CHROME_PARENTS:
            for descendant in tb.iter():
                chrome_zone_nodes.add(id(descendant))

    # Build parent map for ancestor-chain checks on passive-content tags.
    parent_map: Dict[int, ET.Element] = {}
    for parent in explore_subtree.iter():
        for child in parent:
            parent_map[id(child)] = parent

    # ── Identify list-items whose ONLY controls are radio-buttons ──────
    # Radio-buttons are pure selection controls: clicking a label next to
    # one produces the same effect as clicking the radio-button itself.
    # Other control types (toggle-button, push-button) may co-exist with
    # navigable labels (e.g. Sharing → "Remote Desktop" label navigates
    # to a sub-page while the toggle enables the feature), so we must NOT
    # suppress labels in those list-items.
    _RADIO_ONLY_TAGS = {"radio-button"}
    _list_items_radio_only: set = set()
    for li in explore_subtree.iter():
        if li.tag != "list-item":
            continue
        ctrl_tags = {d.tag for d in li.iter()
                     if d.tag in _SELF_EVIDENT_INTERACTIVE_TAGS}
        if ctrl_tags and ctrl_tags <= _RADIO_ONLY_TAGS:
            _list_items_radio_only.add(id(li))

    elements: List[UIElement] = []
    for node in explore_subtree.iter():
        if not judge_node(node, platform, include_offscreen):
            continue

        # ── Source-level window-chrome rejection ────────────────────────
        # Use EXACT name match (not substring) so we drop the title-bar
        # "Restore"/"Close"/"Maximize" window controls without nuking legit
        # content buttons like "Restore defaults" / "Close project".
        node_name_lower = (node.get("name", "") or "").strip().lower()
        if node_name_lower in _WINDOW_CHROME_NAMES:
            continue
        # Only filter *nameless* push-buttons inside the title-bar chrome
        # zone.  Named buttons (e.g. "All Settings" back-button) that did
        # not match _WINDOW_CHROME_NAMES above are legitimate navigation
        # controls and must be kept.
        if id(node) in chrome_zone_nodes and node.tag == "push-button" and not node_name_lower:
            continue

        # ── Display-only passive-content rejection ─────────────────────
        # A label/icon/text whose ancestors are ALL inert layout tags
        # (filler, panel) has no interactive container to handle clicks.
        # Examples: keyboard-shortcut keycaps "Ctrl", "+", "Escape".
        _, is_input = _classify_node(node)
        if node.tag in PASSIVE_CONTENT_TAGS and not is_input:
            cur = node
            all_inert = True
            for _ in range(_ANCESTOR_CHECK_DEPTH):
                p = parent_map.get(id(cur))
                if p is None:
                    break
                if p.tag not in _INERT_LAYOUT_TAGS:
                    all_inert = False
                    break
                cur = p
            if all_inert:
                continue

        # ── Redundant label inside a radio-button list-item ────────────
        # When a list-item's only controls are radio-buttons, labels inside
        # it are just descriptive text (e.g. "Balanced", "Power Saver").
        # Toggle-button / push-button list-items are NOT filtered because
        # labels there may navigate independently (e.g. "Remote Desktop").
        if node.tag in PASSIVE_CONTENT_TAGS and _list_items_radio_only:
            cur = node
            skip_redundant = False
            for _ in range(_ANCESTOR_CHECK_DEPTH):
                p = parent_map.get(id(cur))
                if p is None:
                    break
                if p.tag == "list-item":
                    if id(p) in _list_items_radio_only:
                        skip_redundant = True
                    break
                cur = p
            if skip_redundant:
                continue

        coords = _parse_coord(node.get(f"{{{comp_ns}}}screencoord", "(-1, -1)"))
        sizes = _parse_coord(node.get(f"{{{comp_ns}}}size", "(-1, -1)"))
        is_anchor, is_input = _classify_node(node)
        ancestor_info = _nearest_actionable_ancestor_info(
            node,
            parent_map,
            comp_ns,
            state_ns,
        )
        extra: Dict[str, Any] = {}
        if ancestor_info:
            extra["actionable_ancestor_tag"] = ancestor_info.get("tag", "")
            extra["actionable_ancestor_name"] = ancestor_info.get("name", "")
            extra["actionable_ancestor_bbox"] = ancestor_info.get("bbox", {})
            extra["actionable_ancestor_selected"] = bool(ancestor_info.get("selected", False))
            extra["actionable_ancestor_checked"] = bool(ancestor_info.get("checked", False))
            extra["actionable_ancestor_has_child_control"] = bool(
                ancestor_info.get("has_child_control", False)
            )
            extra["actionable_ancestor_child_control_tags"] = ancestor_info.get(
                "child_control_tags", []
            )

        top_layer_info = _nearest_top_layer_ancestor_info(
            node,
            parent_map,
            comp_ns,
            state_ns,
        )
        if top_layer_info:
            extra["top_layer_tag"] = top_layer_info.get("tag", "")
            extra["top_layer_name"] = top_layer_info.get("name", "")
            extra["top_layer_modal"] = bool(top_layer_info.get("modal", False))
            extra["top_layer_depth"] = int(top_layer_info.get("depth", 0))
            extra["top_layer_bbox"] = top_layer_info.get("bbox", {})

        elem = UIElement(
            id=str(uuid.uuid4())[:8],
            tag=node.tag,
            name=node.get("name", ""),
            text=node.text or "",
            role=node.get("role", node.tag),
            screen_x=coords[0],
            screen_y=coords[1],
            width=sizes[0],
            height=sizes[1],
            is_anchor=is_anchor,
            is_input_field=is_input,
            container_chain=_extract_container_chain(node, parent_map),
            extra=extra,
        )
        elements.append(elem)

    logger.debug(
        "filter_nodes_for_app('%s'): %d elements (offscreen=%s)",
        app_name, len(elements), include_offscreen,
    )
    return elements


def extract_all_visible_elements(
    a11y_xml: str,
    app_name: str,
    platform: str = "ubuntu",
) -> List[Dict[str, Any]]:
    """Extract ALL visible elements with valid coordinates from the app's a11y
    subtree, without filtering for interactivity.

    This is used as a coordinate lookup table for VLM-discovered elements:
    when VLM identifies an interactive element from the screenshot that wasn't
    in the framework candidate list, we match it here by bbox overlap to get
    precise a11y coordinates.

    Returns a list of dicts with keys: name, tag, role, x, y, w, h.
    """
    if not a11y_xml:
        return []
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []

    comp_ns = COMPONENT_NS_UBUNTU if platform == "ubuntu" else COMPONENT_NS_WINDOWS
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS

    app_subtree = _find_app_subtree(root, app_name)
    if app_subtree is None:
        return []

    results: List[Dict[str, Any]] = []
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    explore_subtree = _pick_active_surface(app_subtree, state_ns, comp_ns,
                                           skip_popup=full_window)

    parent_map: Dict[int, ET.Element] = {}
    for parent in explore_subtree.iter():
        for child in parent:
            parent_map[id(child)] = parent

    for node in explore_subtree.iter():
        # Keep named/text nodes for semantic matching.  Also keep nameless
        # actionable row containers so VLM row-shaped boxes can snap directly
        # to executable a11y geometry.
        visible = node.get(f"{{{state_ns}}}visible", "false") == "true"
        if not visible:
            continue

        name = node.get("name", "") or ""
        text = node.text or ""
        is_container = _is_actionable_container_node(node, state_ns)
        if not name and not text and not is_container:
            continue

        x, y, w, h = _node_bbox(node, comp_ns)
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            continue

        ancestor_info = _nearest_actionable_ancestor_info(
            node,
            parent_map,
            comp_ns,
            state_ns,
        )
        if is_container and not (name or text):
            name = _first_descendant_text(node)

        item: Dict[str, Any] = {
            "name": name,
            "text": text,
            "tag": node.tag,
            "role": node.get("role", node.tag),
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "selected": _node_state_true(node, state_ns, "selected"),
            "checked": _node_state_true(node, state_ns, "checked"),
        }
        if is_container:
            item["container_derived_name"] = not bool(node.get("name", "") or node.text)
            item["actionable_container"] = True
            child_controls = [
                descendant.tag
                for descendant in node.iter()
                if descendant is not node
                and descendant.tag in _SELF_EVIDENT_INTERACTIVE_TAGS
            ]
            item["actionable_container_has_child_control"] = bool(child_controls)
            item["actionable_container_child_control_tags"] = sorted(set(child_controls))
        if ancestor_info:
            item["actionable_ancestor_tag"] = ancestor_info.get("tag", "")
            item["actionable_ancestor_name"] = ancestor_info.get("name", "")
            item["actionable_ancestor_bbox"] = ancestor_info.get("bbox", {})
            item["actionable_ancestor_selected"] = bool(ancestor_info.get("selected", False))
            item["actionable_ancestor_checked"] = bool(ancestor_info.get("checked", False))
            item["actionable_ancestor_has_child_control"] = bool(
                ancestor_info.get("has_child_control", False)
            )
            item["actionable_ancestor_child_control_tags"] = ancestor_info.get(
                "child_control_tags", []
            )

        results.append(item)

    return results


_TRANSIENT_POPUP_TAGS = frozenset({
    "popup-menu", "dialog", "alert", "window", "tool-tip",
    "menu", "popover",
})


def _has_ancestor_tag(
    node: ET.Element,
    parent_map: Dict[int, ET.Element],
    tags: set[str],
) -> bool:
    cur = parent_map.get(id(node))
    while cur is not None:
        if cur.tag in tags:
            return True
        cur = parent_map.get(id(cur))
    return False


def _pick_active_frame(
    app_subtree: ET.Element,
    state_ns: str,
) -> ET.Element:
    """Narrow *app_subtree* to the active ``<frame>`` when an overlay is present.

    When an app has multiple ``<frame>`` children (e.g. a main window and a
    dialog overlay), only the frame with ``st:active="true"`` is relevant
    for exploration.  Background frames contain elements that are visually
    obscured by the overlay and should not be explored.

    If a transient popup (popup-menu, dialog, alert) exists as a direct child
    of the app subtree, the full subtree is returned so that popup elements
    are not excluded by frame scoping.

    Returns the active ``<frame>`` element, or the original *app_subtree* if
    there is only one frame or no frame carries the ``active`` attribute.
    """
    # Check for transient popups (menus, dialogs) that live outside frames.
    # When these are present, we must NOT scope to a single frame or we'll
    # lose all the popup elements.
    has_popup = any(
        child.tag in _TRANSIENT_POPUP_TAGS
        for child in app_subtree
    )
    if has_popup:
        logger.debug(
            "Transient popup detected under <application>; "
            "returning full app subtree to include popup elements",
        )
        return app_subtree

    frames = [child for child in app_subtree if child.tag == "frame"]

    if len(frames) == 1:
        return frames[0]

    if not frames:
        return app_subtree

    # Multiple frames — look for the active one.
    active_frames = [
        f for f in frames
        if f.get(f"{{{state_ns}}}active", "false") == "true"
    ]

    if len(active_frames) == 1:
        logger.debug(
            "Multiple frames detected (%d); scoping to active frame '%s'",
            len(frames),
            active_frames[0].get("name", ""),
        )
        return active_frames[0]

    # Fallback: no single active frame (e.g. none marked, or multiple
    # marked).  Return the full app subtree to avoid accidentally
    # excluding everything.
    return app_subtree


def _pick_active_surface(
    app_subtree: ET.Element,
    state_ns: str,
    comp_ns: str,
    skip_popup: bool = False,
) -> ET.Element:
    """Return the currently clickable app surface.

    The active frame is still too broad when a toolkit exposes a modal dialog
    as a descendant of the frame.  In that case background controls remain in
    the a11y tree but are not executable.  Prefer the visible transient child
    with real geometry so candidate discovery does not target obscured UI.

    *skip_popup*: when True (live execution), do NOT clip to a transient popup
    (open combo dropdown / menu). The live agent needs the whole window
    (sidebar) to navigate. Modal dialogs are still scoped regardless.
    """
    frame = _pick_active_frame(app_subtree, state_ns)

    modal_surfaces: List[Tuple[int, int, ET.Element]] = []
    for depth, node in enumerate(frame.iter()):
        if not _node_state_true(node, state_ns, "modal"):
            continue
        visible = _node_state_true(node, state_ns, "visible")
        showing = _node_state_true(node, state_ns, "showing")
        if not (visible and showing):
            continue
        bbox = _node_bbox(node, comp_ns)
        if not _valid_bbox_tuple(bbox):
            continue
        area = bbox[2] * bbox[3]
        if area <= 0:
            continue
        modal_surfaces.append((depth, area, node))

    if modal_surfaces:
        modal_node_ids = {id(item[2]) for item in modal_surfaces}
        parent_map: Dict[int, ET.Element] = {}
        for parent in frame.iter():
            for child in parent:
                parent_map[id(child)] = parent

        outermost: List[Tuple[int, int, ET.Element]] = []
        for item in modal_surfaces:
            node = item[2]
            cur = parent_map.get(id(node))
            has_modal_ancestor = False
            while cur is not None:
                if id(cur) in modal_node_ids:
                    has_modal_ancestor = True
                    break
                cur = parent_map.get(id(cur))
            if not has_modal_ancestor:
                outermost.append(item)

        candidates = outermost or modal_surfaces
        candidates.sort(key=lambda item: (item[0], -item[1]))
        logger.debug(
            "Modal active surface detected (%s); scoping app elements to it",
            candidates[0][2].tag,
        )
        return candidates[0][2]

    # Live execution: no modal dialog present → keep the WHOLE window (sidebar
    # + content + any open dropdown all stay visible) so the agent can navigate.
    # Traversal (skip_popup=False) instead clips to the active transient popup.
    if skip_popup:
        return frame

    parent_map: Dict[int, ET.Element] = {}
    for parent in frame.iter():
        for child in parent:
            parent_map[id(child)] = parent

    transients: List[Tuple[int, ET.Element]] = []
    for node in frame.iter():
        if node.tag not in _TRANSIENT_POPUP_TAGS:
            continue
        # A menubar item is a persistent part of the main window, not a
        # transient overlay. LibreOffice exposes File/Edit/.../Window as
        # visible <menu> nodes even when no dropdown is open; treating them as
        # popups clips the app surface to a single menu label.
        if node.tag == "menu" and _has_ancestor_tag(node, parent_map, {"menu-bar"}):
            continue
        visible = node.get(f"{{{state_ns}}}visible", "false") == "true"
        showing = node.get(f"{{{state_ns}}}showing", "false") == "true"
        if not (visible and showing):
            continue
        bbox = _node_bbox(node, comp_ns)
        if not _valid_bbox_tuple(bbox):
            continue
        area = bbox[2] * bbox[3]
        if area <= 0:
            continue
        transients.append((area, node))

    if not transients:
        return frame

    transients.sort(key=lambda item: item[0], reverse=True)
    logger.debug(
        "Transient active surface detected (%s); scoping app elements to it",
        transients[0][1].tag,
    )
    return transients[0][1]


def _find_app_subtree(root: ET.Element, app_name: str) -> Optional[ET.Element]:
    """Locate the ``<application>`` subtree for *app_name*.

    Matching is intentionally broader than a raw equality check because the
    launch name, binary name, a11y application name, and frame title often do
    not match exactly. Example: ``setting`` launches ``gnome-control-center``
    whose active frame title is ``Settings``.
    """
    candidates = _build_app_name_candidates(app_name)
    fallback: Optional[ET.Element] = None
    for node in root.iter():
        if node.tag != "application":
            continue
        name = _normalize_app_name(node.get("name", ""))
        has_frame = any(child.tag in {"frame", "window"} for child in node.iter())

        if _matches_candidate(name, candidates):
            if has_frame:
                return node
            if fallback is None:
                fallback = node
            continue

        for child in node.iter():
            if child.tag not in {"frame", "window"}:
                continue
            frame_name = _normalize_app_name(child.get("name", ""))
            if _matches_candidate(frame_name, candidates):
                logger.debug(
                    "Matched app '%s' via frame/window title '%s' under application '%s'",
                    app_name,
                    child.get("name", ""),
                    node.get("name", ""),
                )
                return node

        binary = APP_BINARY_MAP.get(app_name)
        if binary:
            binary_name = _normalize_app_name(binary.split()[0].split("/")[-1])
            if name == binary_name:
                if has_frame:
                    return node
                if fallback is None:
                    fallback = node

    return fallback


def _normalize_app_name(raw: str) -> str:
    """Normalize app names for fuzzy matching."""
    text = (raw or "").strip().lower()
    text = re.sub(r"[-_.]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text


def _build_app_name_candidates(app_name: str) -> List[str]:
    """Build normalized candidate names for app matching."""
    candidates = {_normalize_app_name(app_name)}

    binary = APP_BINARY_MAP.get(app_name)
    if binary:
        candidates.add(_normalize_app_name(binary))
        candidates.add(_normalize_app_name(binary.split()[0]))
        candidates.add(_normalize_app_name(binary.split()[0].split("/")[-1]))

    for alias in APP_A11Y_NAME_MAP.get(app_name, []):
        candidates.add(_normalize_app_name(alias))

    return [candidate for candidate in candidates if candidate]


def _matches_candidate(value: str, candidates: List[str]) -> bool:
    """Return True when *value* matches any normalized candidate.

    Uses word-boundary matching to avoid false positives such as
    ``'setting'`` matching ``'gsd xsettings'``.
    """
    if not value:
        return False
    for candidate in candidates:
        if value == candidate:
            return True
        # Whole-word substring check (candidate as whole word inside value)
        if re.search(r'\b' + re.escape(candidate) + r'\b', value):
            return True
        # Whole-word substring check (value as whole word inside candidate)
        if re.search(r'\b' + re.escape(value) + r'\b', candidate):
            return True
    return False


# ── Window-rect extraction from a11y tree (D2 primary path) ─────────────────

def get_window_rect_from_a11y(
    a11y_xml: str, app_name: str, platform: str = "ubuntu"
) -> Optional[Tuple[int, int, int, int]]:
    """Extract ``(x, y, width, height)`` of the app's active surface.

    Returns ``None`` if no frame or application is found.
    """
    if not a11y_xml:
        return None

    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return None

    comp_ns = COMPONENT_NS_UBUNTU if platform == "ubuntu" else COMPONENT_NS_WINDOWS
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    app_subtree = _find_app_subtree(root, app_name)
    if app_subtree is None:
        return None

    surface = _pick_active_surface(app_subtree, state_ns, comp_ns)
    bbox = _node_bbox(surface, comp_ns)
    if _valid_bbox_tuple(bbox):
        return bbox

    for node in app_subtree.iter():
        if node.tag not in {"frame", "window", "dialog", "popup-menu"}:
            continue
        bbox = _node_bbox(node, comp_ns)
        if _valid_bbox_tuple(bbox):
            return bbox

    return None


# ── YOLO fallback: window-rect clipping (D2 secondary path) ─────────────────

def filter_elements_yolo_with_window_rect(
    yolo_boxes: List[List[int]],
    logits: Optional[List[float]],
    window_rect: Tuple[int, int, int, int],
    margin: int = 20,
) -> Tuple[List[List[int]], Optional[List[float]]]:
    """Keep only YOLO boxes whose centre falls inside *window_rect* ± *margin*.

    Parameters
    ----------
    yolo_boxes : list of ``[x_min, y_min, x_max, y_max]``
    logits : optional parallel list of confidence scores
    window_rect : ``(x, y, width, height)``
    margin : pixel margin to catch floating menus / shadows

    Returns
    -------
    (filtered_boxes, filtered_logits)
    """
    wx, wy, ww, wh = window_rect
    x_lo = wx - margin
    y_lo = wy - margin
    x_hi = wx + ww + margin
    y_hi = wy + wh + margin

    kept_boxes: List[List[int]] = []
    kept_logits: Optional[List[float]] = [] if logits is not None else None

    for i, box in enumerate(yolo_boxes):
        cx = (box[0] + box[2]) / 2
        cy = (box[1] + box[3]) / 2
        if x_lo <= cx <= x_hi and y_lo <= cy <= y_hi:
            kept_boxes.append(box)
            if kept_logits is not None and logits is not None:
                kept_logits.append(logits[i])

    return kept_boxes, kept_logits


# ── Focus-recovery helper (D10) ─────────────────────────────────────────────

def check_app_focused(
    a11y_xml: str, app_name: str, platform: str = "ubuntu"
) -> bool:
    """Return True if the target app has an active frame in the a11y tree."""
    if not a11y_xml:
        return False
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return False

    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    app_subtree = _find_app_subtree(root, app_name)
    if app_subtree is None:
        return False

    for node in app_subtree.iter():
        if node.tag == "frame":
            if node.get(f"{{{state_ns}}}active", "false") == "true":
                return True
    return False
