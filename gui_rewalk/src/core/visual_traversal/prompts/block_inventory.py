"""Generic two-stage prompts for the opt-in block-first inventory experiment."""

from __future__ import annotations

import json
from typing import Any, Dict

from .grounding import ELEMENT_SEMANTICS_CONTRACT


BLOCK_DISCOVERY_PROMPT = r"""
Inspect the raw GUI screenshot. Before discovering any blocks, determine the
single frontmost surface that is currently available for interaction. If a
dialog, popup menu, permission sheet, drawer, or other overlay is visible, it is
the active surface even when it occupies only a small part of the screen. The
underlying page is inactive context: it may help identify the host page, but it
must not contribute blocks. Only when no overlay is present is the full page the
active surface. This active-surface decision must come directly from the complete
screenshot and must not depend on first finding a block with an overlay role.

The `page` value must name the frontmost active operable interface itself. Base
the name on the function exposed by that interface, not on an inactive host or
background title. Repeated observations of the same active interface should use
the same concise functional name even when temporary text or displayed data
changes.

Divide only that active application surface into visible functional/visual
blocks. This first stage discovers blocks only: do not list, name, classify, or
count any elements or controls.

Return one JSON object with page, surface_kind (page/dialog/popup_menu),
surface_scrollable (true/false/null), is_system_dialog, is_interruption, and
blocks. Each block must have local_id, role, note, scrollable, and bbox_1000.
bbox_1000 is [x0,y0,x1,y1] using integer coordinates from 0 through 1000.

Separate visually distinct app bars, primary navigation, floating actions,
content lists/panels, forms, dialogs, and popup menus. Keep a coherent list or
panel as one block. For an overlay, return only overlay blocks and exclude the
inactive background. Exclude operating-system status/navigation bars. Use stable
generic roles such as top_app_bar, primary_navigation, content, contact_list,
shortcuts, floating_action, dialog, or popup_menu. Assign local_id values b0,
b1, ... in top-to-bottom then left-to-right order. Do not infer hidden or
below-fold blocks.

Only JSON. Every block must have positive-area bbox_1000 geometry. Never include
an elements, controls, members, labels, or items field.
""".strip()


_ELEMENT_CONTRACT = r"""
Each element must have name, action_label, visual_evidence, type, interactive, category,
selected, group, back, enabled, requires_permission, blocked_reason, stateful,
state_key, state_value, effect_scope, reversible, risk, and identity_anchor.
category must be one of navigation/shallow/dangerous/display.

Enumerate all visible interactive controls in this crop, including icon-only
buttons, rows, tabs, switches, inputs, and menu items. Also include only the
stable visible labels needed to understand or identify those controls. `name`
must be the shortest stable primary label or semantic control name; never append
secondary status, subtitle, badge, count, or presence text to it. Put the exact
visible text or icon description that supports the name in `visual_evidence`.
For an icon-only control, a conventional semantic name is allowed only when the
provided page/block context plus the visible icon make it unambiguous; otherwise
use a literal icon name. If a control is visibly disabled, set interactive=true
and enabled=false with blocked_reason; otherwise do not infer hidden permission
or availability state. Do not silently drop disabled controls. Do not invent
hidden, neighboring, or below-fold elements. It is better to omit an uncertain
inferred feature than hallucinate it.

Use group only for repeated data instances that open the same detail template.
Tabs express state with selected only and must have stateful=false. Reserve
stateful semantics for switches, toggles, checkboxes, and radio controls.
Coordinates and geometry are forbidden in this second-stage response.
""".strip()


def build_block_inventory_prompt(context: Dict[str, Any], *,
                                 image_mode: str = "crop") -> str:
    """Build the element prompt for one selected block."""
    safe_context = {
        "page": str(context.get("page") or ""),
        "surface_kind": str(context.get("surface_kind") or "page"),
        "local_id": str(context.get("local_id") or ""),
        "role": str(context.get("role") or "other"),
        "note": str(context.get("note") or ""),
        "scrollable": context.get("scrollable"),
        "bbox_1000": context.get("bbox_1000"),
    }
    if image_mode == "full":
        scope_instruction = (
            "The attached image is the complete GUI screenshot. Analyze only the "
            "selected block described below. Return an element only when its visual "
            "center lies inside the selected bbox_1000; use the rest of the screenshot "
            "only as semantic context. Never return neighboring app-bar, navigation, "
            "background, or other-block elements."
        )
    elif image_mode == "context_crop":
        scope_instruction = (
            "Two images are attached in order. Image 1 is the complete GUI "
            "screenshot and may be used only to understand page-level context. "
            "Image 2 is the exact selected-block crop and is the only source from "
            "which elements may be returned. Enumerate every visible element in "
            "Image 2, and never return an element visible only in Image 1. The "
            "selected bbox_1000 describes where Image 2 came from in Image 1."
        )
    else:
        scope_instruction = (
            "The attached image is a crop of exactly one selected GUI block. "
            "Analyze only this crop and return all visible elements inside this one "
            "block. Do not describe any other page block."
        )
    return (
        f"{scope_instruction}\n\n"
        f"Selected block context:\n{json.dumps(safe_context, ensure_ascii=False, sort_keys=True)}\n\n"
        f"{_ELEMENT_CONTRACT}\n\n"
        f"{ELEMENT_SEMANTICS_CONTRACT}\n\n"
        "Return only one JSON object with local_id, role, and elements. Echo the "
        "provided local_id and role exactly. Never include page-level blocks or "
        "geometry fields. The selected bbox is input context only and must not be "
        "copied into the response. When two images are present, mentioning an "
        "Image-1-only neighbor is a scope violation."
    )


__all__ = ["BLOCK_DISCOVERY_PROMPT", "build_block_inventory_prompt"]
