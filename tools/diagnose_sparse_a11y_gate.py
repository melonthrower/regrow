from __future__ import annotations

import argparse
import json
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
from gui_rewalk.src.core.graph.app_filter import (
    COMPONENT_NS_UBUNTU,
    STATE_NS_UBUNTU,
    _find_app_subtree,
    _node_bbox,
    _pick_active_surface,
    _valid_bbox_tuple,
    filter_nodes_for_app,
    get_window_rect_from_a11y,
)
from gui_rewalk.src.core.graph.traversal import startup_reset_app


TEXT_LIKE_TAGS = {"label", "text", "static", "paragraph", "heading"}


def _active_surface_stats(a11y_xml: str, app_name: str) -> Dict[str, Any]:
    root = ET.fromstring(a11y_xml)
    app = _find_app_subtree(root, app_name)
    if app is None:
        return {
            "active_surface_tag": "",
            "active_surface_name": "",
            "raw_visible_nodes": 0,
            "raw_visible_bbox_nodes": 0,
            "visible_text_bbox_nodes": 0,
            "missing_bbox_interactiveish_nodes": 0,
        }

    surface = _pick_active_surface(app, STATE_NS_UBUNTU, COMPONENT_NS_UBUNTU)
    raw_visible = 0
    raw_visible_bbox = 0
    visible_text_bbox = 0
    missing_bbox_interactiveish = 0

    for node in surface.iter():
        visible = node.get(f"{{{STATE_NS_UBUNTU}}}visible", "false") == "true"
        showing = node.get(f"{{{STATE_NS_UBUNTU}}}showing", "false") == "true"
        if not visible:
            continue
        raw_visible += 1

        bbox = _node_bbox(node, COMPONENT_NS_UBUNTU)
        has_bbox = _valid_bbox_tuple(bbox)
        if has_bbox and showing:
            raw_visible_bbox += 1
            if node.tag in TEXT_LIKE_TAGS and ((node.get("name", "") or node.text or "").strip()):
                visible_text_bbox += 1

        interactiveish = (
            node.tag.endswith("button")
            or node.tag.endswith("item")
            or node.tag in {"searchbox", "textbox", "entry", "combo-box", "slider", "link"}
        )
        if interactiveish and not has_bbox:
            missing_bbox_interactiveish += 1

    return {
        "active_surface_tag": surface.tag,
        "active_surface_name": surface.get("name", "") or "",
        "raw_visible_nodes": raw_visible,
        "raw_visible_bbox_nodes": raw_visible_bbox,
        "visible_text_bbox_nodes": visible_text_bbox,
        "missing_bbox_interactiveish_nodes": missing_bbox_interactiveish,
    }


def _gate_decision(filtered_count: int, stats: Dict[str, Any]) -> Tuple[bool, List[str]]:
    reasons: List[str] = []
    if filtered_count <= 3:
        if stats["raw_visible_bbox_nodes"] >= 20:
            reasons.append("few filtered candidates but many visible bbox nodes")
        if stats["visible_text_bbox_nodes"] >= 10:
            reasons.append("few filtered candidates but many visible text nodes")
        if stats["missing_bbox_interactiveish_nodes"] >= 1:
            reasons.append("interactive-like a11y nodes missing bbox")
    return bool(reasons), reasons


def _draw_overlay(screenshot: bytes, elements: List[Any], out_path: Path, title: str) -> None:
    from io import BytesIO

    img = Image.open(BytesIO(screenshot)).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, img.width, 32), fill=(20, 20, 20))
    draw.text((8, 9), title, fill=(255, 255, 255))
    for idx, e in enumerate(elements):
        x, y, w, h = e.screen_x, e.screen_y, e.width, e.height
        if w <= 0 or h <= 0:
            continue
        draw.rectangle((x, y, x + w, y + h), outline=(0, 220, 80), width=3)
        label = e.name or e.text or e.tag
        draw.text((x + 2, max(34, y + 2)), f"{idx + 1}:{label[:28]}", fill=(0, 220, 80))
    img.save(out_path)


def _capture_case(env, out_dir: Path, label: str, app_name: str) -> Dict[str, Any]:
    obs = env._get_obs()
    screenshot = obs.get("screenshot") or b""
    a11y_xml = obs.get("accessibility_tree") or ""
    (out_dir / f"{label}.png").write_bytes(screenshot)
    (out_dir / f"{label}.xml").write_text(a11y_xml, encoding="utf-8", errors="ignore")

    filtered = filter_nodes_for_app(a11y_xml, app_name)
    stats = _active_surface_stats(a11y_xml, app_name)
    should_call, reasons = _gate_decision(len(filtered), stats)
    rect = get_window_rect_from_a11y(a11y_xml, app_name)
    overlay_path = out_dir / f"{label}.overlay.png"
    _draw_overlay(
        screenshot,
        filtered,
        overlay_path,
        f"{label} filtered={len(filtered)} gate={should_call}",
    )
    return {
        "label": label,
        "app_name": app_name,
        "window_rect": rect,
        "filtered_count": len(filtered),
        "filtered_examples": [
            {
                "tag": e.tag,
                "name": e.name,
                "text": e.text,
                "bbox": [e.screen_x, e.screen_y, e.width, e.height],
            }
            for e in filtered[:20]
        ],
        "active_surface_stats": stats,
        "should_call_vlm_extra_discovery": should_call,
        "gate_reasons": reasons,
        "overlay": str(overlay_path),
    }


def _click_named(env, app_name: str, needle: str) -> bool:
    obs = env._get_obs()
    elements = filter_nodes_for_app(obs.get("accessibility_tree") or "", app_name)
    needle_l = needle.lower()
    for e in elements:
        label = f"{e.name} {e.text} {e.tag}".lower()
        if needle_l not in label:
            continue
        env.controller.execute_gui_action(
            {
                "action_type": "CLICK",
                "parameters": {
                    "button": "left",
                    "x": e.screen_x + e.width // 2,
                    "y": e.screen_y + e.height // 2,
                },
            }
        )
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path_to_vm", required=True)
    parser.add_argument("--out", default="_sparse_a11y_gate_live")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    env = DesktopGUIGenEnv(
        provider_name="vmware",
        path_to_vm=args.path_to_vm,
        action_space="gen_data",
        require_a11y_tree=True,
    )
    cases: List[Dict[str, Any]] = []
    try:
        startup_reset_app(env, "calculator")
        cases.append(_capture_case(env, out_dir, "calculator_home", "calculator"))
        if not _click_named(env, "calculator", "Primary menu"):
            raise RuntimeError("Could not click calculator Primary menu.")
        time.sleep(1.5)
        cases.append(_capture_case(env, out_dir, "calculator_menu", "calculator"))
        if not _click_named(env, "calculator", "Keyboard Shortcuts"):
            raise RuntimeError("Could not click calculator Keyboard Shortcuts.")
        time.sleep(1.5)
        cases.append(_capture_case(env, out_dir, "calculator_shortcuts", "calculator"))

        startup_reset_app(env, "setting")
        time.sleep(2.0)
        cases.append(_capture_case(env, out_dir, "settings_home", "setting"))

        summary = {"out_dir": str(out_dir), "cases": cases}
        (out_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            env.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
