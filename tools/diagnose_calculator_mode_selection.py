from __future__ import annotations

import argparse
import json
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image, ImageDraw

from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app
from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.graph.traversal import (
    _compute_self_loop_visual_change,
    startup_reset_app,
)


APP_NAME = "calculator"


def _state_id(elements: List[Any], screenshot: bytes) -> str:
    if len(elements) > 2:
        return StateGraph.compute_a11y_state_id(elements)
    if screenshot:
        return StateGraph.compute_visual_state_id(screenshot)
    return ""


def _draw_overlay(screenshot: bytes, elements: List[Any], out_path: Path, title: str) -> None:
    img = Image.open(BytesIO(screenshot)).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, img.width, 34), fill=(20, 20, 20))
    draw.text((8, 10), title, fill=(255, 255, 255))
    for idx, e in enumerate(elements):
        x, y, w, h = e.screen_x, e.screen_y, e.width, e.height
        if w <= 0 or h <= 0:
            continue
        draw.rectangle((x, y, x + w, y + h), outline=(0, 220, 80), width=2)
        label = e.name or e.text or e.tag
        if label:
            draw.text((x + 2, max(36, y + 2)), f"{idx}:{label[:28]}", fill=(0, 220, 80))
    img.save(out_path)


def _capture(env, out_dir: Path, label: str, baseline: Optional[bytes] = None) -> Dict[str, Any]:
    obs = env._get_obs()
    screenshot = obs.get("screenshot") or b""
    a11y_xml = obs.get("accessibility_tree") or ""
    elements = filter_nodes_for_app(a11y_xml, APP_NAME) if a11y_xml else []
    state_id = _state_id(elements, screenshot)

    png_path = out_dir / f"{label}.png"
    xml_path = out_dir / f"{label}.xml"
    overlay_path = out_dir / f"{label}.overlay.png"
    png_path.write_bytes(screenshot)
    xml_path.write_text(a11y_xml, encoding="utf-8", errors="ignore")
    if screenshot:
        _draw_overlay(screenshot, elements, overlay_path, f"{label} {state_id[:8]} elems={len(elements)}")

    visual_change = _compute_self_loop_visual_change(baseline, screenshot) if baseline else None
    summary = {
        "label": label,
        "state_id": state_id,
        "state_id_prefix": state_id[:8],
        "element_count": len(elements),
        "screenshot_bytes": len(screenshot),
        "a11y_chars": len(a11y_xml),
        "visual_change_from_baseline": visual_change,
        "elements": [
            {
                "index": i,
                "tag": e.tag,
                "role": e.role,
                "name": e.name,
                "text": e.text,
                "bbox": [e.screen_x, e.screen_y, e.width, e.height],
            }
            for i, e in enumerate(elements)
        ],
        "paths": {
            "screenshot": str(png_path),
            "a11y": str(xml_path),
            "overlay": str(overlay_path),
        },
    }
    (out_dir / f"{label}.summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def _click_exact(env, name: str) -> Dict[str, Any]:
    obs = env._get_obs()
    elements = filter_nodes_for_app(obs.get("accessibility_tree") or "", APP_NAME)
    for e in elements:
        if (e.name or "").strip() != name:
            continue
        x = e.screen_x + e.width // 2
        y = e.screen_y + e.height // 2
        env.controller.execute_gui_action(
            {
                "action_type": "CLICK",
                "parameters": {"button": "left", "x": x, "y": y},
            }
        )
        return {
            "clicked": True,
            "name": name,
            "tag": e.tag,
            "role": e.role,
            "bbox": [e.screen_x, e.screen_y, e.width, e.height],
            "point": [x, y],
        }
    return {"clicked": False, "name": name}


def _press_escape(env) -> None:
    env.controller.execute_gui_action(
        {"action_type": "PRESS", "parameters": {"key": "escape"}}
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path_to_vm", required=True)
    parser.add_argument("--out", default="_diagnose_calculator_mode_selection")
    parser.add_argument("--settle", type=float, default=1.0)
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    env = DesktopGUIGenEnv(
        provider_name="vmware",
        path_to_vm=args.path_to_vm,
        action_space="gen_data",
        require_a11y_tree=True,
    )
    report: Dict[str, Any] = {"out_dir": str(out_dir), "cases": []}
    try:
        startup_reset_app(env, APP_NAME)
        time.sleep(args.settle)
        home = _capture(env, out_dir, "clean_home")
        click = _click_exact(env, "Mode selection")
        time.sleep(args.settle)
        after_1 = _capture(env, out_dir, "clean_after_mode_1s", baseline=(out_dir / "clean_home.png").read_bytes())
        time.sleep(2.0)
        after_3 = _capture(env, out_dir, "clean_after_mode_3s", baseline=(out_dir / "clean_home.png").read_bytes())
        report["cases"].append({
            "case": "clean_home_then_mode_selection",
            "click": click,
            "states": [home, after_1, after_3],
            "same_a11y_after_1s": home["state_id"] == after_1["state_id"],
            "same_a11y_after_3s": home["state_id"] == after_3["state_id"],
        })

        _press_escape(env)
        time.sleep(args.settle)

        startup_reset_app(env, APP_NAME)
        time.sleep(args.settle)
        menu_home = _capture(env, out_dir, "primary_case_home")
        primary_click = _click_exact(env, "Primary menu")
        time.sleep(args.settle)
        after_primary = _capture(env, out_dir, "after_primary_menu", baseline=(out_dir / "primary_case_home.png").read_bytes())
        mode_click = _click_exact(env, "Mode selection")
        time.sleep(args.settle)
        after_primary_mode_1 = _capture(
            env,
            out_dir,
            "after_primary_then_mode_1s",
            baseline=(out_dir / "after_primary_menu.png").read_bytes(),
        )
        time.sleep(2.0)
        after_primary_mode_3 = _capture(
            env,
            out_dir,
            "after_primary_then_mode_3s",
            baseline=(out_dir / "after_primary_menu.png").read_bytes(),
        )
        report["cases"].append({
            "case": "primary_menu_then_mode_selection",
            "primary_click": primary_click,
            "mode_click": mode_click,
            "states": [menu_home, after_primary, after_primary_mode_1, after_primary_mode_3],
            "mode_returns_to_home_after_1s": menu_home["state_id"] == after_primary_mode_1["state_id"],
            "mode_returns_to_home_after_3s": menu_home["state_id"] == after_primary_mode_3["state_id"],
        })

        summary_path = out_dir / "summary.json"
        summary_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            env.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
