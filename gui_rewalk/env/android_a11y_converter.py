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


def _first_descendant_name(elem: ET.Element) -> str:
    """Return the first non-empty name/text among descendants."""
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
