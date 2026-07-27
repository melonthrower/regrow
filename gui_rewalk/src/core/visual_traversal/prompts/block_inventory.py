"""Prompts for the opt-in page-map -> Region-crop inventory experiment."""

from __future__ import annotations

import json
from typing import Any, Dict


PAGE_MAP_PROMPT = r"""
You are a GUI semantic cartographer. Your only responsibility is to build a
semantic table of contents for the currently operable interface. You are not an
element detector, safety classifier, or coordinate locator.

Inspect the complete screenshot and identify the single interface that currently
receives user interaction.

Divide that interface into functional regions. A region is the smallest complete
visual container that should be inspected as one exploration unit. Separate two
adjacent areas only when both conditions hold: they have a visible grouping
boundary, and they serve different local interaction purposes. Do not merge
distinct functional containers merely because they are adjacent. Do not split
repeated controls inside one coherent container into separate regions.

Describe only the frontmost currently operable interface. If a blocking overlay
is present, describe the overlay rather than the inactive background.

This stage builds only a semantic table of contents. Do not list, count, or
classify controls or elements. Do not output coordinates, bounding boxes,
scrollability, surface_kind, widget types, hidden content, or below-fold content.

Give every region a short stable name and a one-sentence functional description.
Use local region_id values r0, r1, ... in visual reading order. Do not force a
fixed number of regions.

Return JSON only:
{"interface_name":"...","regions":[{"region_id":"r0","name":"...","description":"..."}]}
""".strip()


def build_region_localization_prompt(context: Dict[str, Any]) -> str:
    """Build the complete-frame prompt that locates one selected Region."""
    safe_context = {
        "interface_name": str(context.get("interface_name") or ""),
        "region_id": str(context.get("region_id") or ""),
        "name": str(context.get("name") or ""),
        "description": str(context.get("description") or ""),
    }
    return f"""
You are the visual-grounding specialist of a screenshot-only GUI agent, acting
as its GUI Region locator. Locate exactly one previously registered semantic
Region in the attached complete screenshot. Do not inspect or describe its
controls.

Selected Region:
{json.dumps(safe_context, ensure_ascii=False, sort_keys=True)}

Return found=false when the Region is absent or cannot be identified uniquely.
When found, return its complete visible bbox_1000=[x0,y0,x1,y1] using integer
coordinates from 0 through 1000. The box must cover the Region container, not an
individual control. Fit the box to the selected container's visible outer
boundary. A separator, background change, spacing break, or alignment break ends
the Region; do not extend across that boundary into an adjacent container even
when the two containers have related functions. Also decide whether content
inside this exact Region can scroll independently.

Do not enumerate, name, classify, or locate elements. Do not return neighboring
containers, hidden content, or operating-system UI.

Return JSON only:
{{"region_id":"{safe_context['region_id']}","found":true,"bbox_1000":[0,0,1000,1000],"scrollable":false,"reason":"short visual evidence"}}
""".strip()


_REGION_ELEMENT_CONTRACT = r"""
For every element, output:
- id: e0, e1, ... in visual reading order;
- name: a short stable control name;
- description: at most 12 words describing visible evidence and function;
- category: navigation, shallow, dangerous, or display;
- risk: none, destructive, authentication, connectivity, or unknown;
- enabled: true, false, or null if genuinely unclear;
- state: null unless the control directly stores a switch, check, radio, or
  toggle value; otherwise {"key":"...","value":"..."}.

Classify the immediate result of one click in the currently shown state, not the
control's eventual purpose. navigation first reveals another dialog, menu, panel,
page, window, or feature surface while preserving normal observation and control
and without beginning a high-impact workflow. shallow is a safe local operation
on the current surface. dangerous means this click itself directly commits a
destructive, authentication, permission, connectivity, security,
system-configuration, or uncertain high-impact effect, or begins such a workflow
on an OS-protected or otherwise unobservable surface. display is a read-only
functional label.

risk=none means no direct high-risk consequence. destructive deletes, clears,
disables, or irreversibly overwrites. authentication changes identity,
credentials, or permissions, and includes beginning credential enrollment or
entering an OS-protected authentication surface. connectivity changes a network,
remote, or control channel. unknown is only for a direct potentially high-impact
consequence whose type cannot be determined.

Do not output element coordinates.
""".strip()


def build_region_inventory_prompt(context: Dict[str, Any], *,
                                  image_mode: str = "crop") -> str:
    """Build the compact semantic inventory prompt for one located Region."""
    safe_context = {
        "interface_name": str(context.get("interface_name") or ""),
        "region_id": str(context.get("region_id") or ""),
        "name": str(context.get("name") or ""),
        "description": str(context.get("description") or ""),
        "bbox_1000": context.get("bbox_1000"),
        "scrollable": context.get("scrollable"),
    }
    if image_mode == "full":
        scope = (
            "The attached image is the complete screenshot. Register only "
            "elements whose visual center belongs to the selected Region bbox."
        )
    elif image_mode == "context_crop":
        scope = (
            "Image 1 is complete-screen context. Image 2 is the complete selected "
            "Region crop and is the only source of elements."
        )
    else:
        scope = (
            "The attached image is a crop of exactly one selected functional "
            "Region and is the only source of elements."
        )
    return f"""
You are the control-inventory specialist of a screenshot-only GUI agent. Build a
complete, conservative registry of exactly one selected Region. Do not plan or
execute actions. {scope}

Selected Region:
{json.dumps(safe_context, ensure_ascii=False, sort_keys=True)}

Register each independently actionable visible click target exactly once. If one
compound control has visually distinct click areas, register those areas
separately. Include unlabeled and
disabled controls. If an unlabeled control's exact command is uncertain, keep it
with a conservative visual name and description instead of omitting it or
guessing a familiar command. Include a read-only functional label only when it is
needed to understand the Region. Do not infer hidden content or unopened overflow
content. Set enabled=true or false only when the visual state is clear; otherwise
use null.

{_REGION_ELEMENT_CONTRACT}

Return compact JSON only, with no analysis or markdown. Echo the selected
region_id exactly:
{{"region_id":"{safe_context['region_id']}","elements":[{{"id":"e0","name":"...","description":"...","category":"navigation","risk":"none","enabled":true,"state":null}}]}}
""".strip()


def build_region_inventory_repair_prompt(context: Dict[str, Any],
                                         rejected: Any) -> str:
    """Build a text-only repair request for schema-invalid element rows."""
    safe_context = {
        "interface_name": str(context.get("interface_name") or ""),
        "region_id": str(context.get("region_id") or ""),
        "name": str(context.get("name") or ""),
        "description": str(context.get("description") or ""),
    }
    return f"""
You are the output-contract repair specialist of a screenshot-only GUI agent.
Correct only the schema-invalid element rows below. Do not add, delete, rename,
or reorder elements, and do not change descriptions, enabled values, or state.

Region context:
{json.dumps(safe_context, ensure_ascii=False, sort_keys=True)}

Rejected rows:
{json.dumps(rejected, ensure_ascii=False, sort_keys=True)}

category must be exactly navigation, shallow, dangerous, or display. risk must
be exactly none, destructive, authentication, connectivity, or unknown.
connectivity is a risk value, never a category. Use risk=none with navigation,
shallow, or display. Use category=dangerous with every non-none risk, and give
dangerous a non-none risk. Classify the immediate result of one click; merely
opening an editor or dialog is navigation/none unless that click itself commits
the high-impact effect or begins that workflow on an OS-protected or otherwise
unobservable surface.

Return JSON only, with the same element ids and fields:
{{"elements":[{{"id":"e0","name":"...","description":"...","category":"navigation","risk":"none","enabled":true,"state":null}}]}}
""".strip()


__all__ = [
    "PAGE_MAP_PROMPT",
    "build_region_localization_prompt",
    "build_region_inventory_prompt",
    "build_region_inventory_repair_prompt",
]
