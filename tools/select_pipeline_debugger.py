"""
Select Pipeline Debugger — end-to-end visualization of the candidate
element selection used during graph traversal.

For one captured frame (a11y XML + screenshot), runs the full 4-stage
selection pipeline and writes 5 PNGs + JSONs:

    Stage A  (framework)   : filter_nodes_for_app() output
    Stage A' (rejected)    : nodes rejected by judge_node, labelled with which gate
    Stage B  (memory)      : ExplorationMemory.filter_unvisited() output
    Stage C  (VLM class)   : VLM categorization (navigation/shallow/display/dangerous)
    Stage D  (VLM inject)  : navigation + VLM-discovered EXTRA elements after IOU match

Usage:
    # Live VM (after manually navigating to the target page):
    python tools/select_pipeline_debugger.py --app-name logs --vm-ip 192.168.x.x

    # Offline replay from a recorded state directory:
    python tools/select_pipeline_debugger.py \\
        --replay-from result_logs_0427_v3/gen_data/Doubao/0/nodes/2ae034a8b22669ea \\
        --app-name logs

    # Skip VLM stages (only Stage A/A'/B):
    python tools/select_pipeline_debugger.py --replay-from <dir> --app-name logs --skip-vlm
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from PIL import Image, ImageDraw, ImageFont

from gui_rewalk.src.core.graph.app_filter import (
    UIElement,
    filter_nodes_for_app,
    get_window_rect_from_a11y,
    extract_all_visible_elements,
    INTERACTIVE_TAGS_ENDSWITH,
    INTERACTIVE_TAGS_EXACT,
    PASSIVE_CONTENT_TAGS,
    _SELF_EVIDENT_INTERACTIVE_TAGS,
    STATE_NS_UBUNTU,
    STATE_NS_WINDOWS,
    COMPONENT_NS_UBUNTU,
    COMPONENT_NS_WINDOWS,
    _parse_coord,
)
from gui_rewalk.src.core.graph.exploration_memory import (
    ExplorationMemory,
    compute_global_uid,
)
from gui_rewalk.src.config.prompt import (
    STATE_UNSEEN_CANDIDATES_PROMPT,
    STATE_UNSEEN_CANDIDATES_PROMPT_BROWSER,
    BROWSER_APPS,
)

# ─── Color scheme ────────────────────────────────────────────────────────────
PIL_FRAMEWORK = (46, 204, 113)    # green   — Stage A passed
PIL_REJECTED  = (231, 76, 60)     # red     — Stage A' rejected
PIL_BLACKLIST = (155, 89, 182)    # purple  — Stage B blacklist hit
PIL_MEMORY    = (46, 204, 113)    # green   — Stage B kept
PIL_NAV       = (46, 204, 113)    # green   — VLM navigation
PIL_SHALLOW   = (243, 156, 18)    # orange  — VLM shallow
PIL_DISPLAY   = (149, 165, 166)   # gray    — VLM display
PIL_DANGEROUS = (231, 76, 60)     # red     — VLM dangerous
PIL_INJECTED  = (170, 70, 220)    # purple  — VLM extra-discovery injected

BOX_WIDTH = 2
LABEL_BG = (0, 0, 0)


# ═════════════════════════════════════════════════════════════════════════════
#  Utility helpers (copied from tools/element_explorer.py to avoid GUI deps)
# ═════════════════════════════════════════════════════════════════════════════

class ArkLLM:
    """Lightweight Doubao/ARK VLM client."""

    def __init__(self):
        from volcenginesdkarkruntime import Ark
        api_key = os.environ.get("API_KEY") or os.environ.get("ARK_API_KEY")
        base_url = os.environ.get("API_BASE_URL") or os.environ.get("ARK_BASE_URL")
        if not api_key:
            raise RuntimeError(
                "API_KEY (or ARK_API_KEY) env var is required for VLM calls."
            )
        self.client = Ark(api_key=api_key, base_url=base_url)
        self.model = os.environ.get("ARK_MODEL", "doubao-seed-1-8-251228")

    def predict_mm(self, prompt: str, images: Optional[List[Any]] = None) -> Tuple[str, int, int]:
        import base64
        import numpy as np
        from PIL import Image as PILImage
        from io import BytesIO as BIO

        content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
        if images:
            for img in images:
                if isinstance(img, np.ndarray):
                    pil = PILImage.fromarray(img)
                    buf = BIO()
                    pil.save(buf, format="JPEG", quality=90)
                    b64 = base64.b64encode(buf.getvalue()).decode()
                elif isinstance(img, bytes):
                    b64 = base64.b64encode(img).decode()
                else:
                    continue
                content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                })

        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": content}],
            max_tokens=4000,
            temperature=0.3,
            timeout=300,
        )
        text = resp.choices[0].message.content
        pt = resp.usage.prompt_tokens if resp.usage else 0
        ct = resp.usage.completion_tokens if resp.usage else 0
        return text, pt, ct


def _safe_parse_json(response: str) -> Optional[Dict]:
    text = (response or "").strip()
    if "```json" in text:
        text = text.split("```json", 1)[1]
    if "```" in text:
        text = text.split("```", 1)[0]
    text = text.strip()
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except (json.JSONDecodeError, ValueError):
        s = text.find("{")
        e = text.rfind("}") + 1
        if s >= 0 and e > s:
            try:
                return json.loads(text[s:e])
            except (json.JSONDecodeError, ValueError):
                pass
    return None


def _bbox_iou(a: Dict, b: Dict) -> float:
    ax, ay = int(a.get("x", 0)), int(a.get("y", 0))
    aw, ah = int(a.get("w", 0)), int(a.get("h", 0))
    bx, by = int(b.get("x", 0)), int(b.get("y", 0))
    bw, bh = int(b.get("w", 0)), int(b.get("h", 0))
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _elem_to_dict(e: UIElement) -> Dict[str, Any]:
    return {
        "id": e.id, "tag": e.tag, "name": e.name, "text": e.text,
        "role": e.role, "screen_x": e.screen_x, "screen_y": e.screen_y,
        "width": e.width, "height": e.height,
        "is_anchor": e.is_anchor, "is_input_field": e.is_input_field,
        "global_uid": e.global_uid,
    }


def _list_applications(a11y_xml: str) -> List[str]:
    if not a11y_xml:
        return []
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []
    apps: List[str] = []
    for node in root.iter():
        if node.tag == "application":
            n = (node.get("name") or "").strip()
            if n:
                apps.append(n)
    return apps


def _load_font(size: int = 13) -> ImageFont.ImageFont:
    for candidate in ("arial.ttf", "DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(candidate, size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


# ═════════════════════════════════════════════════════════════════════════════
#  Stage A'  —  judge_node with rejection reason tracking
# ═════════════════════════════════════════════════════════════════════════════

def judge_node_with_reason(
    node: ET.Element,
    platform: str = "ubuntu",
    include_offscreen: bool = False,
) -> Tuple[bool, str]:
    """Mirror of app_filter.judge_node but returns (passed, reason).

    Reason names match the gate boundaries documented in the plan:
    tag-whitelist / visibility / interactivity / passive-content-strict /
    no-name-or-text / invalid-coord / invalid-size.
    """
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    comp_ns = COMPONENT_NS_UBUNTU if platform == "ubuntu" else COMPONENT_NS_WINDOWS

    tag = node.tag

    # Gate 1
    tag_ok = (
        tag.startswith("document")
        or any(tag.endswith(s) for s in INTERACTIVE_TAGS_ENDSWITH)
        or tag in INTERACTIVE_TAGS_EXACT
    )
    if not tag_ok:
        return False, f"tag-whitelist(tag={tag})"

    # Gate 2
    visible = node.get(f"{{{state_ns}}}visible", "false") == "true"
    showing = node.get(f"{{{state_ns}}}showing", "false") == "true"
    if platform == "ubuntu":
        if include_offscreen:
            if not visible:
                return False, "visibility(visible=false)"
        else:
            if not (showing and visible):
                return False, f"visibility(showing={showing},visible={visible})"
    else:
        if not visible:
            return False, "visibility(visible=false)"

    # Gate 3
    enabled = node.get(f"{{{state_ns}}}enabled", "false") == "true"
    editable = node.get(f"{{{state_ns}}}editable", "false") == "true"
    expandable = node.get(f"{{{state_ns}}}expandable", "false") == "true"
    checkable = node.get(f"{{{state_ns}}}checkable", "false") == "true"
    if not (enabled or editable or expandable or checkable):
        return False, "interactivity(no enabled/editable/expandable/checkable)"

    # Gate 4
    if tag in PASSIVE_CONTENT_TAGS:
        focusable = node.get(f"{{{state_ns}}}focusable", "false") == "true"
        sensitive = node.get(f"{{{state_ns}}}sensitive", "false") == "true"
        if not (focusable or sensitive or editable or expandable or checkable):
            return False, f"passive-content-strict(tag={tag})"

    # Gate 5
    has_name = node.get("name", "") != ""
    has_text = node.text is not None and len(node.text) > 0
    if not (has_name or has_text) and tag not in _SELF_EVIDENT_INTERACTIVE_TAGS:
        return False, f"no-name-or-text(tag={tag})"

    # Gate 6/7
    coords = _parse_coord(node.get(f"{{{comp_ns}}}screencoord", "(-1, -1)"))
    sizes = _parse_coord(node.get(f"{{{comp_ns}}}size", "(-1, -1)"))
    if coords[0] < 0 or coords[1] < 0:
        return False, f"invalid-coord({coords[0]},{coords[1]})"
    if sizes[0] <= 0 or sizes[1] <= 0:
        return False, f"invalid-size({sizes[0]}x{sizes[1]})"

    return True, "passed"


def collect_rejected_nodes(
    a11y_xml: str,
    app_name: str,
    platform: str = "ubuntu",
) -> List[Dict[str, Any]]:
    """Return a list of nodes inside the app subtree that judge_node REJECTS.

    Each entry: {tag, name, text, role, screen_x, screen_y, width, height, reject_reason}.
    Only includes nodes with valid (parseable) coordinates so we can draw them.
    """
    if not a11y_xml:
        return []
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []

    from gui_rewalk.src.core.graph.app_filter import _find_app_subtree, _pick_active_frame
    app_subtree = _find_app_subtree(root, app_name)
    if app_subtree is None:
        return []
    state_ns = STATE_NS_UBUNTU if platform == "ubuntu" else STATE_NS_WINDOWS
    comp_ns = COMPONENT_NS_UBUNTU if platform == "ubuntu" else COMPONENT_NS_WINDOWS
    explore_subtree = _pick_active_frame(app_subtree, state_ns)

    out: List[Dict[str, Any]] = []
    for node in explore_subtree.iter():
        passed, reason = judge_node_with_reason(node, platform=platform)
        if passed:
            continue
        coords = _parse_coord(node.get(f"{{{comp_ns}}}screencoord", "(-1, -1)"))
        sizes = _parse_coord(node.get(f"{{{comp_ns}}}size", "(-1, -1)"))
        # Only keep rejected nodes that have valid screen geometry — others
        # cannot be drawn meaningfully.
        if coords[0] < 0 or coords[1] < 0 or sizes[0] <= 0 or sizes[1] <= 0:
            continue
        out.append({
            "tag": node.tag,
            "name": node.get("name", "") or "",
            "text": (node.text or "").strip(),
            "role": node.get("role", node.tag),
            "screen_x": coords[0], "screen_y": coords[1],
            "width": sizes[0], "height": sizes[1],
            "reject_reason": reason,
        })
    return out


# ═════════════════════════════════════════════════════════════════════════════
#  Frame loading  —  VM live or offline replay
# ═════════════════════════════════════════════════════════════════════════════

def capture_from_vm(vm_ip: str, vm_port: int) -> Tuple[bytes, str]:
    from gui_rewalk.env.osworld_reload import PythonController
    ctrl = PythonController(vm_ip=vm_ip, server_port=vm_port)
    screenshot = ctrl.get_screenshot()
    a11y = ctrl.get_accessibility_tree()
    if screenshot is None:
        raise RuntimeError("VM returned None for screenshot.")
    if a11y is None:
        raise RuntimeError("VM returned None for a11y tree.")
    return screenshot, a11y


def load_replay_dir(replay_dir: Path) -> Tuple[bytes, str]:
    a11y_path = replay_dir / "a11y.xml"
    if not a11y_path.exists():
        raise FileNotFoundError(f"a11y.xml not found in {replay_dir}")
    a11y = a11y_path.read_text(encoding="utf-8", errors="ignore")
    # Screenshot may be either screenshot.png in the node dir or in
    # ../../screenshots/<state_id>.png
    candidates = [replay_dir / "screenshot.png"]
    state_id = replay_dir.name
    candidates.append(replay_dir.parent.parent / "screenshots" / f"{state_id}.png")
    for c in candidates:
        if c.exists():
            return c.read_bytes(), a11y
    raise FileNotFoundError(f"No screenshot.png found near {replay_dir}")


# ═════════════════════════════════════════════════════════════════════════════
#  Pipeline stages
# ═════════════════════════════════════════════════════════════════════════════

def stage_a_framework(
    a11y_xml: str, app_name: str, platform: str = "ubuntu",
) -> Tuple[List[Dict[str, Any]], Optional[Tuple[int, int, int, int]]]:
    """Run filter_nodes_for_app + compute global_uid. Returns (elements_dicts, window_rect)."""
    elements = filter_nodes_for_app(a11y_xml, app_name, platform=platform)
    window_rect = get_window_rect_from_a11y(a11y_xml, app_name, platform=platform)
    out: List[Dict[str, Any]] = []
    for elem in elements:
        elem.global_uid = compute_global_uid(
            app_name=app_name, role=elem.role, name=elem.name, text=elem.text,
            screen_x=elem.screen_x, screen_y=elem.screen_y,
            width=elem.width, height=elem.height, window_rect=window_rect,
        )
        out.append(_elem_to_dict(elem))
    return out, window_rect


def stage_b_memory(
    elements: List[Dict[str, Any]],
    window_rect: Optional[Tuple[int, int, int, int]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Run ExplorationMemory.filter_unvisited (empty explored set).

    Returns (actionable, memory_filtered, blacklisted).  In our debug
    scenario memory_filtered is always empty (no explored UIDs), but we
    surface it for completeness.
    """
    memory = ExplorationMemory()
    actionable, mem_filtered, blacklisted, _ = memory.filter_unvisited(elements, window_rect)
    return actionable, mem_filtered, blacklisted


def stage_c_vlm_classify(
    actionable: List[Dict[str, Any]],
    screenshot_bytes: bytes,
    app_name: str,
    agent: ArkLLM,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Call VLM to classify candidates. Returns (raw_response_dict, classified_list).

    `classified_list`: each entry has {element_id, element_name, bbox,
    category, score, reason, action, source='framework'|'discovered'}.
    For source='framework' we also enrich with the matched framework
    element's tag + a11y bbox.
    """
    import numpy as np

    framework_unseen = []
    for cand in actionable:
        framework_unseen.append({
            "id": cand.get("id", ""),
            "global_uid": cand.get("global_uid", ""),
            "name": cand.get("name") or cand.get("text") or cand.get("tag", ""),
            "tag": cand.get("tag", ""),
            "role": cand.get("role", ""),
            "is_input_field": bool(cand.get("is_input_field", False)),
            "bbox": {
                "x": cand.get("screen_x", 0),
                "y": cand.get("screen_y", 0),
                "w": cand.get("width", 0),
                "h": cand.get("height", 0),
            },
        })

    base_prompt = (
        STATE_UNSEEN_CANDIDATES_PROMPT_BROWSER
        if app_name in BROWSER_APPS
        else STATE_UNSEEN_CANDIDATES_PROMPT
    )
    prompt_text = base_prompt.format(
        os_type="ubuntu",
        framework_unseen_json=json.dumps(framework_unseen, ensure_ascii=False, indent=2),
    )
    raw_response, _, _ = agent.predict_mm(prompt_text, [screenshot_bytes])
    parsed = _safe_parse_json(raw_response) or {}
    llm_candidates = parsed.get("llm_unseen_candidates", []) or []

    fw_by_id = {c["id"]: c for c in framework_unseen}
    classified: List[Dict[str, Any]] = []

    for lc in llm_candidates:
        elem_id = lc.get("element_id", "") or ""
        elem_name = lc.get("element_name", "") or ""
        category = (lc.get("category") or "navigation").lower()
        reason = lc.get("reason", "")
        score = lc.get("likely_new_page_score", 0.5)
        vlm_bbox = lc.get("bbox", {}) or {}

        matched_fw = fw_by_id.get(elem_id) if elem_id else None
        if matched_fw is None and vlm_bbox:
            best_iou = 0.0
            for fc in framework_unseen:
                iou = _bbox_iou(vlm_bbox, fc.get("bbox", {}))
                if iou > best_iou:
                    best_iou = iou
                    if iou >= 0.3:
                        matched_fw = fc

        entry: Dict[str, Any] = {
            "element_id": elem_id,
            "element_name": elem_name,
            "category": category,
            "score": score,
            "reason": reason,
            "action": lc.get("action", "CLICK"),
        }
        if matched_fw:
            entry["source"] = "framework"
            entry["tag"] = matched_fw.get("tag", "")
            b = matched_fw.get("bbox", {})
            entry["screen_x"] = b.get("x", 0)
            entry["screen_y"] = b.get("y", 0)
            entry["width"] = b.get("w", 0)
            entry["height"] = b.get("h", 0)
            entry["framework_id"] = matched_fw.get("id", "")
        else:
            entry["source"] = "discovered"
            entry["tag"] = ""
            entry["screen_x"] = vlm_bbox.get("x", 0)
            entry["screen_y"] = vlm_bbox.get("y", 0)
            entry["width"] = vlm_bbox.get("w", 0)
            entry["height"] = vlm_bbox.get("h", 0)
            entry["framework_id"] = ""

        classified.append(entry)

    meta = {
        "page_summary": parsed.get("page_summary", ""),
        "possible_tasks": parsed.get("possible_tasks", []),
        "needs_scroll": bool(parsed.get("needs_scroll", False)),
        "is_external_content": bool(parsed.get("is_external_content", False)),
        "has_modal_dialog": bool(parsed.get("has_modal_dialog", False)),
        "raw_response": raw_response,
    }
    return meta, classified


def stage_d_inject(
    classified: List[Dict[str, Any]],
    a11y_xml: str,
    app_name: str,
) -> List[Dict[str, Any]]:
    """For VLM-discovered (source='discovered') navigation elements that
    couldn't map to framework, try to map them onto the FULL a11y visible
    set (including elements judge_node had filtered) using bbox IOU + name
    fallback. Re-anchored elements get source='injected'.

    Returns the list of finally-actionable navigation candidates:
      - Stage C 'framework' navigation elements (kept as-is)
      - Stage C 'discovered' that re-anchor successfully (source='injected')
      - Stage C 'discovered' that fail to re-anchor are dropped (logged separately)
    """
    final: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    all_visible: Optional[List[Dict[str, Any]]] = None

    for c in classified:
        if c.get("category") != "navigation":
            continue
        if c.get("source") == "framework":
            final.append({**c})
            continue

        # source == discovered: try re-anchor onto full a11y tree
        if all_visible is None:
            all_visible = extract_all_visible_elements(a11y_xml, app_name)
        if not all_visible:
            failed.append({**c, "fail_reason": "no a11y visible elements"})
            continue

        vlm_bbox = {"x": c["screen_x"], "y": c["screen_y"], "w": c["width"], "h": c["height"]}
        vlm_name = (c.get("element_name") or "").lower()

        best_a11y, best_iou = None, 0.0
        if vlm_bbox["w"] > 0 and vlm_bbox["h"] > 0:
            for scale in (1, 2):
                sb = {k: vlm_bbox[k] * scale if k in ("x", "y", "w", "h") else vlm_bbox[k]
                      for k in vlm_bbox}
                for ae in all_visible:
                    iou = _bbox_iou(sb, {"x": ae["x"], "y": ae["y"], "w": ae["w"], "h": ae["h"]})
                    if iou > best_iou:
                        best_iou = iou
                        best_a11y = ae
                if best_iou >= 0.3:
                    break

        if best_iou < 0.3 and vlm_name:
            vlm_cx = vlm_bbox["x"] + vlm_bbox["w"] // 2
            vlm_cy = vlm_bbox["y"] + vlm_bbox["h"] // 2
            best_dist = float("inf")
            for ae in all_visible:
                an = (ae.get("name") or "").lower()
                if not an:
                    continue
                if an not in vlm_name and vlm_name not in an:
                    if not any(w in vlm_name for w in an.split() if len(w) > 2):
                        continue
                a_cx = ae["x"] + ae["w"] // 2
                a_cy = ae["y"] + ae["h"] // 2
                for sx, sy in ((vlm_cx, vlm_cy), (vlm_cx * 2, vlm_cy * 2)):
                    dist = abs(sx - a_cx) + abs(sy - a_cy)
                    if dist < best_dist:
                        best_dist = dist
                        best_a11y = ae
                        best_iou = 0.5

        if best_a11y is not None and best_iou >= 0.3:
            final.append({
                **c,
                "source": "injected",
                "tag": best_a11y["tag"],
                "screen_x": best_a11y["x"], "screen_y": best_a11y["y"],
                "width": best_a11y["w"], "height": best_a11y["h"],
                "match_iou": round(best_iou, 4),
            })
        else:
            failed.append({**c, "fail_reason": f"iou={best_iou:.2f} too low"})

    return final, failed


# ═════════════════════════════════════════════════════════════════════════════
#  Drawing
# ═════════════════════════════════════════════════════════════════════════════

def _draw_box_with_label(
    draw: ImageDraw.ImageDraw,
    x: int, y: int, w: int, h: int,
    color: Tuple[int, int, int],
    label: str,
    font: ImageFont.ImageFont,
) -> None:
    draw.rectangle([x, y, x + w, y + h], outline=color, width=BOX_WIDTH)
    if label:
        # Best-effort label background
        label_y = max(0, y - 15)
        text_w = max(8, len(label) * 7)
        draw.rectangle([x, label_y, x + text_w, label_y + 14], fill=LABEL_BG)
        draw.text((x + 2, label_y), label, fill=color, font=font)


def _draw_legend(draw: ImageDraw.ImageDraw, entries: List[Tuple[str, Tuple[int, int, int]]],
                 font: ImageFont.ImageFont) -> None:
    lx, ly = 10, 10
    width = 280
    height = 12 + 16 * len(entries)
    draw.rectangle([lx, ly, lx + width, ly + height], fill=(0, 0, 0))
    for i, (text, color) in enumerate(entries):
        draw.text((lx + 5, ly + 4 + i * 16), text, fill=color, font=font)


def draw_stage_a(base: Image.Image, elements: List[Dict[str, Any]]) -> Image.Image:
    canvas = base.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = _load_font(13)
    for idx, e in enumerate(elements):
        label = f"{idx}: {e.get('tag','')} {(e.get('name') or e.get('text') or '')[:25]}"
        _draw_box_with_label(draw, int(e["screen_x"]), int(e["screen_y"]),
                             int(e["width"]), int(e["height"]),
                             PIL_FRAMEWORK, label, font)
    _draw_legend(draw, [
        (f"Stage A: framework_kept ({len(elements)} elements)", PIL_FRAMEWORK),
    ], font)
    return canvas


def draw_stage_a_prime(
    base: Image.Image,
    rejected: List[Dict[str, Any]],
) -> Image.Image:
    canvas = base.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = _load_font(11)
    # Group reasons by short prefix for legend tally
    reason_counts: Dict[str, int] = {}
    for idx, r in enumerate(rejected):
        reason = r.get("reject_reason", "?")
        key = reason.split("(")[0]
        reason_counts[key] = reason_counts.get(key, 0) + 1
        label = f"{idx}: {r.get('tag','')} [{reason}]"
        _draw_box_with_label(draw, int(r["screen_x"]), int(r["screen_y"]),
                             int(r["width"]), int(r["height"]),
                             PIL_REJECTED, label[:80], font)
    legend = [(f"Stage A': rejected ({len(rejected)})", PIL_REJECTED)]
    for k, v in sorted(reason_counts.items(), key=lambda x: -x[1])[:6]:
        legend.append((f"  {k}: {v}", PIL_REJECTED))
    _draw_legend(draw, legend, font)
    return canvas


def draw_stage_b(
    base: Image.Image,
    actionable: List[Dict[str, Any]],
    blacklisted: List[Dict[str, Any]],
) -> Image.Image:
    canvas = base.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = _load_font(13)
    for idx, e in enumerate(actionable):
        label = f"K{idx}: {(e.get('name') or e.get('text') or e.get('tag',''))[:25]}"
        _draw_box_with_label(draw, int(e["screen_x"]), int(e["screen_y"]),
                             int(e["width"]), int(e["height"]),
                             PIL_MEMORY, label, font)
    for idx, e in enumerate(blacklisted):
        label = f"BL{idx}: {(e.get('name') or e.get('tag',''))[:20]}"
        _draw_box_with_label(draw, int(e["screen_x"]), int(e["screen_y"]),
                             int(e["width"]), int(e["height"]),
                             PIL_BLACKLIST, label, font)
    _draw_legend(draw, [
        (f"Stage B kept ({len(actionable)})", PIL_MEMORY),
        (f"Stage B blacklisted ({len(blacklisted)})", PIL_BLACKLIST),
    ], font)
    return canvas


def draw_stage_c(
    base: Image.Image, classified: List[Dict[str, Any]],
) -> Image.Image:
    canvas = base.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = _load_font(12)
    cat_color = {
        "navigation": PIL_NAV, "shallow": PIL_SHALLOW,
        "display": PIL_DISPLAY, "dangerous": PIL_DANGEROUS,
    }
    cat_prefix = {
        "navigation": "NAV", "shallow": "SHW",
        "display": "DIS", "dangerous": "DNG",
    }
    counts: Dict[str, int] = {"navigation": 0, "shallow": 0, "display": 0, "dangerous": 0}
    for idx, c in enumerate(classified):
        cat = c.get("category", "navigation")
        counts[cat] = counts.get(cat, 0) + 1
        color = cat_color.get(cat, PIL_NAV)
        prefix = cat_prefix.get(cat, "?")
        if c.get("source") == "discovered":
            color = PIL_INJECTED
            prefix = "DSC"
        score = c.get("score", "")
        score_str = f"[{score:.2f}]" if isinstance(score, (int, float)) else ""
        name = (c.get("element_name") or "")[:20]
        label = f"{prefix}{idx}{score_str}: {name}"
        x, y, w, h = int(c["screen_x"]), int(c["screen_y"]), int(c["width"]), int(c["height"])
        if w <= 0 or h <= 0:
            continue
        _draw_box_with_label(draw, x, y, w, h, color, label, font)
    legend = [
        (f"NAV navigation ({counts.get('navigation',0)})", PIL_NAV),
        (f"SHW shallow ({counts.get('shallow',0)})", PIL_SHALLOW),
        (f"DIS display ({counts.get('display',0)})", PIL_DISPLAY),
        (f"DNG dangerous ({counts.get('dangerous',0)})", PIL_DANGEROUS),
        ("DSC VLM-discovered (not in fw)", PIL_INJECTED),
    ]
    _draw_legend(draw, legend, font)
    return canvas


def draw_stage_d(
    base: Image.Image,
    final_nav: List[Dict[str, Any]],
    failed: List[Dict[str, Any]],
) -> Image.Image:
    canvas = base.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    font = _load_font(13)
    fw_count = sum(1 for c in final_nav if c.get("source") == "framework")
    inj_count = sum(1 for c in final_nav if c.get("source") == "injected")
    for idx, c in enumerate(final_nav):
        x, y, w, h = int(c["screen_x"]), int(c["screen_y"]), int(c["width"]), int(c["height"])
        if w <= 0 or h <= 0:
            continue
        is_inj = c.get("source") == "injected"
        color = PIL_INJECTED if is_inj else PIL_NAV
        prefix = "INJ" if is_inj else "NAV"
        name = (c.get("element_name") or c.get("name") or "")[:25]
        label = f"{prefix}{idx}: {name}"
        _draw_box_with_label(draw, x, y, w, h, color, label, font)
    legend = [
        (f"Stage D final navigation ({len(final_nav)})", PIL_NAV),
        (f"  framework ({fw_count})", PIL_NAV),
        (f"  VLM-injected ({inj_count})", PIL_INJECTED),
        (f"  failed-to-anchor ({len(failed)})", PIL_DANGEROUS),
    ]
    _draw_legend(draw, legend, font)
    return canvas


# ═════════════════════════════════════════════════════════════════════════════
#  Main
# ═════════════════════════════════════════════════════════════════════════════

def main() -> int:
    ap = argparse.ArgumentParser(description="Select Pipeline Debugger")
    ap.add_argument("--app-name", required=True, help="App key in APP_BINARY_MAP, e.g. logs / setting")
    ap.add_argument("--vm-ip", default=None, help="VM IP for live capture (omit to use --replay-from)")
    ap.add_argument("--vm-port", type=int, default=5000)
    ap.add_argument("--replay-from", default=None, help="Path to a recorded node directory (offline mode)")
    ap.add_argument("--output-dir", default="_pipeline_debug")
    ap.add_argument("--skip-vlm", action="store_true", help="Skip Stage C/D (no LLM calls)")
    ap.add_argument("--platform", default="ubuntu", choices=["ubuntu", "windows"])
    args = ap.parse_args()

    if not args.vm_ip and not args.replay_from:
        ap.error("Must provide either --vm-ip or --replay-from")

    # Load frame
    if args.replay_from:
        replay_dir = Path(args.replay_from).resolve()
        print(f"[load] Replay from {replay_dir}")
        screenshot_bytes, a11y_xml = load_replay_dir(replay_dir)
    else:
        print(f"[load] Capturing live from {args.vm_ip}:{args.vm_port}")
        screenshot_bytes, a11y_xml = capture_from_vm(args.vm_ip, args.vm_port)

    # Sanity check: app subtree exists
    apps = _list_applications(a11y_xml)
    print(f"[load] a11y XML size={len(a11y_xml)} chars, applications={apps}")
    if args.app_name not in apps:
        print(f"[warn] '{args.app_name}' not found verbatim in a11y applications. "
              f"_find_app_subtree may still match via aliases — continuing.")

    # Output dir
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.output_dir) / f"{ts}_{args.app_name}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[out ] {out_dir}")

    # Save raw inputs
    (out_dir / "a11y.xml").write_text(a11y_xml, encoding="utf-8")
    (out_dir / "0_screenshot.png").write_bytes(screenshot_bytes)
    base_img = Image.open(BytesIO(screenshot_bytes)).convert("RGB")

    log_lines: List[str] = []
    def log(s: str):
        print(s)
        log_lines.append(s)

    # ── Stage A ────────────────────────────────────────────────────────
    log("\n[Stage A] filter_nodes_for_app")
    elements_a, window_rect = stage_a_framework(a11y_xml, args.app_name, platform=args.platform)
    log(f"  kept = {len(elements_a)} elements, window_rect = {window_rect}")
    draw_stage_a(base_img, elements_a).save(out_dir / "1_stage_a_framework.png")
    (out_dir / "elements_stage_a.json").write_text(
        json.dumps(elements_a, ensure_ascii=False, indent=2), encoding="utf-8")

    # ── Stage A' ───────────────────────────────────────────────────────
    log("\n[Stage A'] judge_node rejected nodes")
    rejected = collect_rejected_nodes(a11y_xml, args.app_name, platform=args.platform)
    reason_counter: Dict[str, int] = {}
    for r in rejected:
        k = r["reject_reason"].split("(")[0]
        reason_counter[k] = reason_counter.get(k, 0) + 1
    log(f"  rejected (with valid geometry) = {len(rejected)}")
    for k, v in sorted(reason_counter.items(), key=lambda x: -x[1]):
        log(f"    {k}: {v}")
    draw_stage_a_prime(base_img, rejected).save(out_dir / "1b_stage_a_rejected.png")
    (out_dir / "elements_stage_a_rejected.json").write_text(
        json.dumps(rejected, ensure_ascii=False, indent=2), encoding="utf-8")

    # ── Stage B ────────────────────────────────────────────────────────
    log("\n[Stage B] ExplorationMemory.filter_unvisited (empty explored set)")
    actionable_b, mem_filtered, blacklisted = stage_b_memory(elements_a, window_rect)
    log(f"  kept = {len(actionable_b)}, blacklisted = {len(blacklisted)}, "
        f"memory-filtered = {len(mem_filtered)} (always 0 in debug mode)")
    if blacklisted:
        for b in blacklisted:
            log(f"    blacklist hit: {b.get('tag','')} '{b.get('name','')}' @ "
                f"({b.get('screen_x',0)},{b.get('screen_y',0)})")
    draw_stage_b(base_img, actionable_b, blacklisted).save(out_dir / "2_stage_b_memory.png")
    (out_dir / "elements_stage_b.json").write_text(
        json.dumps({"actionable": actionable_b, "blacklisted": blacklisted}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    if args.skip_vlm:
        log("\n[skip] --skip-vlm given, stopping after Stage B")
        (out_dir / "pipeline_log.txt").write_text("\n".join(log_lines), encoding="utf-8")
        return 0

    # ── Stage C ────────────────────────────────────────────────────────
    log("\n[Stage C] VLM classify")
    try:
        agent = ArkLLM()
    except Exception as e:
        log(f"  [error] VLM init failed: {e}")
        log("  Falling back to Stage A/B output. Use --skip-vlm to silence this.")
        (out_dir / "pipeline_log.txt").write_text("\n".join(log_lines), encoding="utf-8")
        return 1

    meta_c, classified = stage_c_vlm_classify(actionable_b, screenshot_bytes, args.app_name, agent)
    by_cat: Dict[str, int] = {}
    by_src: Dict[str, int] = {}
    for c in classified:
        by_cat[c["category"]] = by_cat.get(c["category"], 0) + 1
        by_src[c["source"]] = by_src.get(c["source"], 0) + 1
    log(f"  classified = {len(classified)}: {by_cat}, source={by_src}")
    log(f"  page_summary = {meta_c.get('page_summary','')[:120]}")
    draw_stage_c(base_img, classified).save(out_dir / "3_stage_c_vlm_class.png")
    (out_dir / "elements_stage_c.json").write_text(
        json.dumps({"meta": meta_c, "classified": classified}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    # ── Stage D ────────────────────────────────────────────────────────
    log("\n[Stage D] inject VLM-discovered navigation onto a11y")
    final_nav, failed_inject = stage_d_inject(classified, a11y_xml, args.app_name)
    fw = sum(1 for c in final_nav if c.get("source") == "framework")
    inj = sum(1 for c in final_nav if c.get("source") == "injected")
    log(f"  final navigation = {len(final_nav)}: framework={fw}, injected={inj}, "
        f"failed_anchor={len(failed_inject)}")
    if failed_inject:
        for f in failed_inject:
            log(f"    fail: '{f.get('element_name','?')}' bbox=({f.get('screen_x',0)},"
                f"{f.get('screen_y',0)},{f.get('width',0)}x{f.get('height',0)}) "
                f"reason={f.get('fail_reason','?')}")
    draw_stage_d(base_img, final_nav, failed_inject).save(out_dir / "4_stage_d_injection.png")
    (out_dir / "elements_stage_d.json").write_text(
        json.dumps({"final_navigation": final_nav, "failed_inject": failed_inject},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")

    # Pipeline log
    (out_dir / "pipeline_log.txt").write_text("\n".join(log_lines), encoding="utf-8")
    print(f"\n[done] Outputs written to {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
