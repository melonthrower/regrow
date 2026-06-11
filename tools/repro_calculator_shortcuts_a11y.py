from __future__ import annotations

import argparse
import json
import os
import time
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List

from PIL import Image, ImageDraw

from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app
from gui_rewalk.src.core.graph.traversal import startup_reset_app


def _applications(a11y_xml: str) -> List[Dict[str, Any]]:
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []
    out: List[Dict[str, Any]] = []
    for app in root.iter():
        if app.tag != "application":
            continue
        frames = [
            n.get("name", "") or ""
            for n in app.iter()
            if n.tag in {"frame", "window", "dialog"}
        ]
        out.append(
            {
                "name": app.get("name", "") or "",
                "frames": frames[:20],
                "frame_count": len(frames),
                "descendant_count": sum(1 for _ in app.iter()),
            }
        )
    return out


def _save_capture(env, out_dir: Path, label: str, app_name: str = "calculator") -> Dict[str, Any]:
    obs = env._get_obs()
    screenshot = obs.get("screenshot")
    a11y_xml = obs.get("accessibility_tree") or ""
    if screenshot:
        (out_dir / f"{label}.png").write_bytes(screenshot)
    if a11y_xml:
        (out_dir / f"{label}.xml").write_text(a11y_xml, encoding="utf-8", errors="ignore")

    elements = filter_nodes_for_app(a11y_xml, app_name) if a11y_xml else []
    summary = {
        "label": label,
        "screenshot_bytes": len(screenshot or b""),
        "a11y_chars": len(a11y_xml),
        "applications": _applications(a11y_xml),
        "filtered_count": len(elements),
        "filtered_elements": [
            {
                "tag": e.tag,
                "name": e.name,
                "text": e.text,
                "bbox": [e.screen_x, e.screen_y, e.width, e.height],
            }
            for e in elements[:80]
        ],
    }
    (out_dir / f"{label}.summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if screenshot and elements:
        _draw_overlay(screenshot, elements, out_dir / f"{label}.overlay.png", label)
    return summary


def _draw_overlay(screenshot: bytes, elements, out_path: Path, title: str) -> None:
    img = Image.open(BytesIO(screenshot)).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, img.width, 30), fill=(20, 20, 20))
    draw.text((8, 8), title, fill=(255, 255, 255))
    for idx, e in enumerate(elements):
        x, y, w, h = e.screen_x, e.screen_y, e.width, e.height
        if w <= 0 or h <= 0:
            continue
        color = (0, 220, 80)
        draw.rectangle((x, y, x + w, y + h), outline=color, width=3)
        label = e.name or e.text or e.tag
        if label:
            draw.text((x + 2, max(32, y + 2)), f"{idx}:{label[:28]}", fill=color)
    img.save(out_path)


def _click_named(env, elements, needle: str) -> bool:
    needle_l = needle.lower()
    for e in elements:
        label = f"{e.name} {e.text} {e.tag}".lower()
        if needle_l not in label:
            continue
        x = e.screen_x + e.width // 2
        y = e.screen_y + e.height // 2
        env.controller.execute_gui_action(
            {
                "action_type": "CLICK",
                "parameters": {"button": "left", "x": x, "y": y},
            }
        )
        return True
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path_to_vm", required=True)
    parser.add_argument("--out", default="_repro_calculator_shortcuts_a11y")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--interval", type=float, default=2.0)
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    env = DesktopGUIGenEnv(
        provider_name="vmware",
        path_to_vm=args.path_to_vm,
        action_space="gen_data",
        require_a11y_tree=True,
    )
    try:
        startup_reset_app(env, "calculator")
        initial = _save_capture(env, out_dir, "00_initial")
        if not _click_named(env, [
            _Obj(e) for e in initial["filtered_elements"]
        ], "Primary menu"):
            # Re-parse live objects so coordinates retain attributes.
            obs = env._get_obs()
            elems = filter_nodes_for_app(obs.get("accessibility_tree") or "", "calculator")
            if not _click_named(env, elems, "Primary menu"):
                raise RuntimeError("Could not find Primary menu in calculator a11y elements.")

        time.sleep(2.0)
        menu = _save_capture(env, out_dir, "01_menu")
        obs = env._get_obs()
        elems = filter_nodes_for_app(obs.get("accessibility_tree") or "", "calculator")
        if not _click_named(env, elems, "Keyboard Shortcuts"):
            raise RuntimeError("Could not find Keyboard Shortcuts in menu a11y elements.")

        time.sleep(1.0)
        summaries = []
        for i in range(args.samples):
            summaries.append(_save_capture(env, out_dir, f"02_shortcuts_{i:02d}"))
            time.sleep(args.interval)

        print(json.dumps({"out_dir": str(out_dir), "shortcuts": summaries}, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            env.close()
        except Exception:
            pass


class _Obj:
    def __init__(self, d: Dict[str, Any]):
        self.tag = d.get("tag", "")
        self.name = d.get("name", "")
        self.text = d.get("text", "")
        x, y, w, h = d.get("bbox", [0, 0, 0, 0])
        self.screen_x = x
        self.screen_y = y
        self.width = w
        self.height = h


if __name__ == "__main__":
    raise SystemExit(main())
