# Copyright (c) 2026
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

"""Convert an android_world accessibility forest into the AT-SPI-style XML
consumed by ``gui_rewalk.src.core.graph.app_filter``.

The desktop pipeline parses XML of the shape::

    <desktop-frame>
      <application name="gnome-calculator">
        <frame name="Calculator" st:active="true" st:visible="true" ...>
          <push-button name="7" st:visible="true" st:showing="true"
                       st:enabled="true" st:sensitive="true"
                       comp:screencoord="(x, y)" comp:size="(w, h)"/>
          ...

This module rebuilds the same shape from Android's AccessibilityNodeInfo
forest so that ``filter_nodes_for_app`` / ``judge_node`` / skeleton hashing
work unchanged on mobile.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("desktopenv.android.a11y")

# Must match app_filter.py namespace constants
STATE_NS = "https://accessibility.ubuntu.example.org/ns/state"
COMP_NS = "https://accessibility.ubuntu.example.org/ns/component"

ET.register_namespace("st", STATE_NS)
ET.register_namespace("comp", COMP_NS)

# Android class (suffix) → AT-SPI-style tag understood by app_filter.py.
# Order matters: more specific entries first.
_CLASS_TAG_MAP = [
    ("EditText", "entry"),
    ("AutoCompleteTextView", "entry"),
    ("SearchView", "searchbox"),
    ("ImageButton", "push-button"),
    ("CompoundButton", "check-box"),
    ("CheckBox", "check-box"),
    ("RadioButton", "radio-button"),
    ("Switch", "switch"),
    ("ToggleButton", "toggle-button"),
    ("Button", "push-button"),
    ("CheckedTextView", "check-box"),
    ("Spinner", "combo-box"),
    ("SeekBar", "slider"),
    ("RatingBar", "slider"),
    ("ProgressBar", "static"),
    ("TabWidget", "page-tab-list"),
    ("ActionMenuItemView", "menu-item"),
    ("MenuItem", "menu-item"),
    ("TextView", "label"),
    ("ImageView", "icon"),
    ("WebView", "document-web"),
    ("RecyclerView", "list"),
    ("ListView", "list"),
    ("GridView", "list"),
    ("ScrollView", "scroll-pane"),
    ("HorizontalScrollView", "scroll-pane"),
    ("ViewPager", "panel"),
    ("DrawerLayout", "panel"),
    ("FrameLayout", "filler"),
    ("LinearLayout", "filler"),
    ("RelativeLayout", "filler"),
    ("ConstraintLayout", "filler"),
    ("CoordinatorLayout", "filler"),
    ("ViewGroup", "filler"),
    ("Toolbar", "tool-bar"),
    ("View", "panel"),
]

# Android dialog/popup window types → AT-SPI dialog containers so that
# _pick_active_surface scopes exploration to the overlay.
_WINDOW_TYPE_DIALOG_TAGS = {"TYPE_APPLICATION", "TYPE_ACCESSIBILITY_OVERLAY"}


def _tag_for_node(node: Any) -> str:
    """Map an Android class name to an AT-SPI-style tag."""
    class_name = (getattr(node, "class_name", "") or "").split(".")[-1]
    clickable = bool(getattr(node, "is_clickable", False))
    for suffix, tag in _CLASS_TAG_MAP:
        if class_name.endswith(suffix):
            # A clickable container is usually a list row / card → expose it
            # as an actionable container instead of an inert layout tag.
            if tag == "filler" and clickable:
                return "list-item"
            # Clickable text/icon behaves like a button-ish label; keep the
            # passive tag (judge_node accepts it because we set st:sensitive)
            return tag
    return "list-item" if clickable else "panel"


def _node_text(node: Any) -> Tuple[str, str]:
    """Return (name, inner_text) for the converted element."""
    text = (getattr(node, "text", None) or "").strip()
    desc = (getattr(node, "content_description", None) or "").strip()
    hint = (getattr(node, "hint_text", None) or "").strip()
    resource = (getattr(node, "view_id_resource_name", None) or "").strip()
    name = desc or text or hint
    if not name and resource:
        # com.example.app:id/btn_search → btn search
        name = resource.split("/")[-1].replace("_", " ").strip()
    return name, text


def _set_state(elem: ET.Element, key: str, value: bool) -> None:
    elem.set(f"{{{STATE_NS}}}{key}", "true" if value else "false")


def _convert_node(
    node: Any,
    nodes_by_id: Dict[int, Any],
    screen_size: Optional[Tuple[int, int]],
) -> Optional[ET.Element]:
    """Convert one AccessibilityNodeInfo proto into an AT-SPI-style element."""
    bbox = getattr(node, "bounds_in_screen", None)
    x = int(getattr(bbox, "left", -1)) if bbox is not None else -1
    y = int(getattr(bbox, "top", -1)) if bbox is not None else -1
    w = int(getattr(bbox, "right", 0)) - x if bbox is not None else 0
    h = int(getattr(bbox, "bottom", 0)) - y if bbox is not None else 0

    # Clamp to screen so partially off-screen rows keep valid geometry.
    if screen_size and bbox is not None:
        sw, sh = screen_size
        if x < 0:
            w += x
            x = 0
        if y < 0:
            h += y
            y = 0
        w = min(w, sw - x)
        h = min(h, sh - y)

    tag = _tag_for_node(node)
    name, text = _node_text(node)

    elem = ET.Element(tag)
    if name:
        elem.set("name", name)
    if text and text != name:
        elem.text = text
    elem.set(f"{{{COMP_NS}}}screencoord", f"({x}, {y})")
    elem.set(f"{{{COMP_NS}}}size", f"({w}, {h})")

    visible = bool(getattr(node, "is_visible_to_user", False))
    enabled = bool(getattr(node, "is_enabled", False))
    clickable = bool(getattr(node, "is_clickable", False))
    long_clickable = bool(getattr(node, "is_long_clickable", False))
    editable = bool(getattr(node, "is_editable", False))
    checkable = bool(getattr(node, "is_checkable", False))
    checked = bool(getattr(node, "is_checked", False))
    focusable = bool(getattr(node, "is_focusable", False))
    selected = bool(getattr(node, "is_selected", False))
    scrollable = bool(getattr(node, "is_scrollable", False))

    _set_state(elem, "visible", visible)
    _set_state(elem, "showing", visible)
    _set_state(elem, "enabled", enabled)
    _set_state(elem, "editable", editable)
    _set_state(elem, "checkable", checkable)
    _set_state(elem, "checked", checked)
    _set_state(elem, "focusable", focusable)
    _set_state(elem, "selected", selected)
    # AT-SPI "sensitive" ≈ actually receives input. On Android, clickable
    # (or long-clickable) is the strongest equivalent — this is what lets
    # judge_node keep clickable labels/icons that would otherwise be
    # filtered as passive content.
    _set_state(elem, "sensitive", clickable or long_clickable)
    _set_state(elem, "expandable", scrollable)

    if scrollable:
        elem.set("scrollable", "true")
    res = (getattr(node, "view_id_resource_name", None) or "").strip()
    if res:
        elem.set("resource-id", res)

    for child_id in getattr(node, "child_ids", []) or []:
        child = nodes_by_id.get(child_id)
        if child is None:
            continue
        child_elem = _convert_node(child, nodes_by_id, screen_size)
        if child_elem is not None:
            elem.append(child_elem)

    # 可点击容器（Settings 行、卡片等）通常自身无文本，标题在子 label 上。
    # AT-SPI 的 GTK 行会把标题提升为容器 name —— 这里做同样的事，否则
    # judge_node 会因 name 为空拒掉整行。
    if not name and (clickable or long_clickable):
        inherited = _first_descendant_name(elem)
        if inherited:
            elem.set("name", inherited)
    return elem


# Resource-id suffixes of pure layout containers whose own ``name`` (derived
# from the resource-id, e.g. "icon frame") must never be promoted to the
# clickable row's title.  The real title lives in an ``:id/title`` label.
_STRUCTURAL_RESID_SUFFIXES = (
    "icon_frame", "text_frame", "icon", "widget_frame", "image_frame",
)
# Display names those structural containers end up carrying once their
# resource-id is humanised (see ``_convert_uia_node``: "icon_frame" -> "icon
# frame").  Secondary guard for when resource-id is absent.
_STRUCTURAL_NAMES = {
    "icon frame", "text frame", "icon", "widget frame", "image frame",
}


def _resid_suffix(node: ET.Element) -> str:
    """Last path segment of a node's resource-id (``a:id/title`` -> ``title``)."""
    resid = (node.get("resource-id", "") or "").strip()
    return resid.split("/")[-1] if resid else ""


def _first_descendant_name(elem: ET.Element) -> str:
    """Pick the best human title among *elem*'s descendants.

    Settings rows (and most androidx ``Preference`` / RecyclerView items) nest
    an ``icon_frame`` *before* the ``text_frame`` that holds the real title.
    The naive "first non-empty name" therefore promotes the container label
    ("icon frame") to the whole row, collapsing every distinct row to the same
    name -- which collapses their ``global_uid``s and makes the traversal skip
    them as duplicates.

    Priority:
      1. An ``:id/title`` label (AOSP-exact, e.g. "Connected devices").
      2. The first label/text that is *not* a structural container
         (generalises to third-party apps that don't use ``:id/title``).
      3. Fallback: the original first-non-empty behaviour.

    The title alone is used, never the summary -- summaries are volatile
    ("100%", an SSID, a pairing state) and would make ``global_uid`` drift.
    """
    # Pass 1 — exact title label.
    for child in elem.iter():
        if child is elem:
            continue
        if _resid_suffix(child) == "title":
            value = (child.get("name", "") or child.text or "").strip()
            if value:
                return value

    # Pass 2 — first non-structural label/text.
    for child in elem.iter():
        if child is elem:
            continue
        value = (child.get("name", "") or child.text or "").strip()
        if not value:
            continue
        if _resid_suffix(child) in _STRUCTURAL_RESID_SUFFIXES:
            continue
        if value.lower() in _STRUCTURAL_NAMES:
            continue
        return value

    # Pass 3 — original behaviour (nothing better was found).
    for child in elem.iter():
        if child is elem:
            continue
        value = (child.get("name", "") or child.text or "").strip()
        if value:
            return value
    return ""


def forest_to_atspi_xml(
    forest: Any,
    app_name: str,
    package_aliases: Optional[Dict[str, str]] = None,
    screen_size: Optional[Tuple[int, int]] = None,
) -> str:
    """Convert an AndroidAccessibilityForest proto to AT-SPI-style XML.

    Each window in the forest becomes a ``<frame>`` under an
    ``<application>`` node named after the window's root package.  The
    target app's package can be mapped to *app_name* via *package_aliases*
    (``{"com.android.settings": "setting"}``) so the desktop-side
    ``_find_app_subtree`` matches without config changes.
    """
    package_aliases = package_aliases or {}
    root = ET.Element("desktop-frame")
    apps: Dict[str, ET.Element] = {}

    for window in getattr(forest, "windows", []) or []:
        tree = getattr(window, "tree", None)
        if tree is None or not getattr(tree, "nodes", None):
            continue
        nodes = list(tree.nodes)
        nodes_by_id = {n.unique_id: n for n in nodes}
        # Root node: the one not referenced as anyone's child
        child_ids = set()
        for n in nodes:
            child_ids.update(getattr(n, "child_ids", []) or [])
        roots = [n for n in nodes if n.unique_id not in child_ids]
        if not roots:
            roots = nodes[:1]

        package = ""
        for n in nodes:
            package = (getattr(n, "package_name", None) or "").strip()
            if package:
                break
        display_name = package_aliases.get(package, package or "unknown")

        app_elem = apps.get(display_name)
        if app_elem is None:
            app_elem = ET.SubElement(root, "application")
            app_elem.set("name", display_name)
            if package:
                app_elem.set("package", package)
            apps[display_name] = app_elem

        frame = ET.SubElement(app_elem, "frame")
        win_title = (getattr(window, "title", None) or "").strip()
        frame.set("name", win_title or display_name)
        _set_state(frame, "active", bool(getattr(window, "is_active", True)))
        _set_state(frame, "visible", True)
        _set_state(frame, "showing", True)
        _set_state(frame, "enabled", True)
        wb = getattr(window, "bounds_in_screen", None)
        if wb is not None:
            fx, fy = int(wb.left), int(wb.top)
            frame.set(f"{{{COMP_NS}}}screencoord", f"({fx}, {fy})")
            frame.set(
                f"{{{COMP_NS}}}size",
                f"({int(wb.right) - fx}, {int(wb.bottom) - fy})",
            )

        for n in roots:
            converted = _convert_node(n, nodes_by_id, screen_size)
            if converted is not None:
                frame.append(converted)

    return ET.tostring(root, encoding="unicode")


# ── uiautomator dump path ───────────────────────────────────────────────
#
# The a11y-forwarder gRPC path needs the emulator's data network to reach a
# host-side gRPC server (forwarder reverse-connects via 10.0.2.2). On hosts
# where the emulator's netsim networking fails to come up (no radio/wifi
# carrier), the forest never arrives. ``uiautomator dump`` reads the same
# AccessibilityNodeInfo data over adb (no device network), so we convert its
# XML into the identical AT-SPI shape and the graph pipeline is unaffected.

_BOOL_ATTRS = {
    "clickable": "is_clickable",
    "long-clickable": "is_long_clickable",
    "enabled": "is_enabled",
    "checkable": "is_checkable",
    "checked": "is_checked",
    "focusable": "is_focusable",
    "selected": "is_selected",
    "scrollable": "is_scrollable",
}


def _uia_bool(node: ET.Element, attr: str) -> bool:
    return (node.get(attr, "false") or "false").strip().lower() == "true"


_BOUNDS_RE = None


def _parse_bounds(value: str) -> Optional[Tuple[int, int, int, int]]:
    """Parse uiautomator ``bounds="[x1,y1][x2,y2]"`` → (left, top, right, bottom)."""
    global _BOUNDS_RE
    if _BOUNDS_RE is None:
        import re

        _BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
    if not value:
        return None
    m = _BOUNDS_RE.search(value)
    if not m:
        return None
    return tuple(int(g) for g in m.groups())  # type: ignore[return-value]


def _convert_uia_node(
    node: ET.Element,
    screen_size: Optional[Tuple[int, int]],
) -> Optional[ET.Element]:
    """Convert one uiautomator ``<node>`` into an AT-SPI-style element."""
    bounds = _parse_bounds(node.get("bounds", ""))
    if bounds is not None:
        left, top, right, bottom = bounds
        x, y, w, h = left, top, right - left, bottom - top
    else:
        x = y = -1
        w = h = 0

    if screen_size and bounds is not None:
        sw, sh = screen_size
        if x < 0:
            w += x
            x = 0
        if y < 0:
            h += y
            y = 0
        w = min(w, sw - x)
        h = min(h, sh - y)

    class_name = (node.get("class", "") or "").split(".")[-1]
    clickable = _uia_bool(node, "clickable")
    long_clickable = _uia_bool(node, "long-clickable")

    # Mirror _tag_for_node using the uiautomator class attribute.
    tag = "list-item" if clickable else "panel"
    for suffix, mapped in _CLASS_TAG_MAP:
        if class_name.endswith(suffix):
            tag = "list-item" if (mapped == "filler" and clickable) else mapped
            break

    text = (node.get("text", "") or "").strip()
    desc = (node.get("content-desc", "") or "").strip()
    resource = (node.get("resource-id", "") or "").strip()
    name = desc or text
    if not name and resource:
        name = resource.split("/")[-1].replace("_", " ").strip()

    elem = ET.Element(tag)
    if name:
        elem.set("name", name)
    if text and text != name:
        elem.text = text
    elem.set(f"{{{COMP_NS}}}screencoord", f"({x}, {y})")
    elem.set(f"{{{COMP_NS}}}size", f"({w}, {h})")

    # uiautomator exposes "visible-to-user" only on API 34+; fall back to
    # geometry (a node with a real box is showing).
    visible_attr = node.get("visible-to-user")
    if visible_attr is not None:
        visible = visible_attr.strip().lower() == "true"
    else:
        visible = w > 0 and h > 0
    editable = class_name.endswith(("EditText", "AutoCompleteTextView"))
    scrollable = _uia_bool(node, "scrollable")

    _set_state(elem, "visible", visible)
    _set_state(elem, "showing", visible)
    _set_state(elem, "enabled", _uia_bool(node, "enabled"))
    _set_state(elem, "editable", editable)
    _set_state(elem, "checkable", _uia_bool(node, "checkable"))
    _set_state(elem, "checked", _uia_bool(node, "checked"))
    _set_state(elem, "focusable", _uia_bool(node, "focusable"))
    _set_state(elem, "selected", _uia_bool(node, "selected"))
    _set_state(elem, "sensitive", clickable or long_clickable)
    _set_state(elem, "expandable", scrollable)

    if scrollable:
        elem.set("scrollable", "true")
    if resource:
        elem.set("resource-id", resource)

    for child in list(node):
        if child.tag != "node":
            continue
        child_elem = _convert_uia_node(child, screen_size)
        if child_elem is not None:
            elem.append(child_elem)

    if not name and (clickable or long_clickable):
        inherited = _first_descendant_name(elem)
        if inherited:
            elem.set("name", inherited)
    return elem


def uiautomator_xml_to_atspi_xml(
    dump_xml: str,
    app_name: str = "",
    package_aliases: Optional[Dict[str, str]] = None,
    screen_size: Optional[Tuple[int, int]] = None,
) -> str:
    """Convert a ``uiautomator dump`` hierarchy into AT-SPI-style XML.

    Produces the exact same ``<desktop-frame>/<application>/<frame>`` shape as
    :func:`forest_to_atspi_xml` so the desktop graph pipeline is unchanged.
    uiautomator only dumps the foreground window, so the result has a single
    application/frame; the package is taken from the topmost node that carries
    one.
    """
    package_aliases = package_aliases or {}
    root = ET.Element("desktop-frame")

    try:
        hierarchy = ET.fromstring(dump_xml)
    except ET.ParseError as exc:
        logger.warning("uiautomator dump parse failed: %s", exc)
        return ET.tostring(root, encoding="unicode")

    top_nodes = [c for c in list(hierarchy) if c.tag == "node"]
    if not top_nodes:
        return ET.tostring(root, encoding="unicode")

    # Package: first node carrying a non-empty package attribute.
    package = ""
    for n in hierarchy.iter("node"):
        package = (n.get("package", "") or "").strip()
        if package:
            break
    display_name = package_aliases.get(package, package or "unknown")

    app_elem = ET.SubElement(root, "application")
    app_elem.set("name", display_name)
    if package:
        app_elem.set("package", package)

    frame = ET.SubElement(app_elem, "frame")
    frame.set("name", display_name)
    _set_state(frame, "active", True)
    _set_state(frame, "visible", True)
    _set_state(frame, "showing", True)
    _set_state(frame, "enabled", True)
    if screen_size:
        frame.set(f"{{{COMP_NS}}}screencoord", "(0, 0)")
        frame.set(f"{{{COMP_NS}}}size", f"({screen_size[0]}, {screen_size[1]})")

    for n in top_nodes:
        converted = _convert_uia_node(n, screen_size)
        if converted is not None:
            frame.append(converted)

    return ET.tostring(root, encoding="unicode")
