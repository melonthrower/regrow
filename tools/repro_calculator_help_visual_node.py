from __future__ import annotations

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from PIL import Image, ImageDraw


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
from gui_rewalk.src.core.graph.app_filter import (  # noqa: E402
    UIElement,
    filter_nodes_for_app,
)
from gui_rewalk.src.core.graph.traversal import startup_reset_app  # noqa: E402


STATE_NS = "https://accessibility.ubuntu.example.org/ns/state"
COMP_NS = "https://accessibility.ubuntu.example.org/ns/component"


def _parse_pair(raw: str) -> Tuple[int, int]:
    raw = (raw or "").strip().strip("()")
    if "," not in raw:
        return -1, -1
    left, right = raw.split(",", 1)
    try:
        return int(float(left.strip())), int(float(right.strip()))
    except ValueError:
        return -1, -1


def _node_bbox(node: ET.Element) -> Tuple[int, int, int, int]:
    x, y = _parse_pair(node.get(f"{{{COMP_NS}}}screencoord", ""))
    w, h = _parse_pair(node.get(f"{{{COMP_NS}}}size", ""))
    return x, y, w, h


def _valid_bbox(bbox: Tuple[int, int, int, int]) -> bool:
    return bbox[0] >= 0 and bbox[1] >= 0 and bbox[2] > 0 and bbox[3] > 0


def _applications(a11y_xml: str) -> List[Dict[str, Any]]:
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []

    apps: List[Dict[str, Any]] = []
    for app in root.iter("application"):
        frames = []
        for frame in app:
            if frame.tag != "frame":
                continue
            bbox = _node_bbox(frame)
            frames.append({
                "name": frame.get("name", "") or "",
                "active": frame.get(f"{{{STATE_NS}}}active", "false") == "true",
                "visible": frame.get(f"{{{STATE_NS}}}visible", "false") == "true",
                "showing": frame.get(f"{{{STATE_NS}}}showing", "false") == "true",
                "bbox": list(bbox) if _valid_bbox(bbox) else [],
            })
        apps.append({
            "name": app.get("name", "") or "",
            "frame_count": len(frames),
            "frames": frames[:20],
            "descendant_count": sum(1 for _ in app.iter()),
        })
    return apps


def _active_app_name(a11y_xml: str) -> str:
    apps = _applications(a11y_xml)
    for app in apps:
        for frame in app["frames"]:
            if frame.get("active") and (frame.get("showing") or frame.get("visible")):
                return app.get("name", "")
    return ""


def _help_text_markers(a11y_xml: str) -> Dict[str, Any]:
    markers = {
        "has_yelp_app": False,
        "has_calculator_help_text": False,
        "headings": [],
        "links": [],
        "documents": [],
    }
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return markers

    for app in root.iter("application"):
        if (app.get("name", "") or "").lower() == "yelp":
            markers["has_yelp_app"] = True
    for node in root.iter():
        text = (node.get("name", "") or node.text or "").strip()
        if not text:
            continue
        if "Calculator Help" in text:
            markers["has_calculator_help_text"] = True
        if node.tag == "heading" and len(markers["headings"]) < 20:
            markers["headings"].append(text)
        elif node.tag == "link" and len(markers["links"]) < 20:
            markers["links"].append(text)
        elif node.tag == "document-web" and len(markers["documents"]) < 10:
            markers["documents"].append(text)
    return markers


def _filter_counts(a11y_xml: str, app_names: Iterable[str]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for app_name in app_names:
        if not app_name:
            continue
        try:
            counts[app_name] = len(filter_nodes_for_app(a11y_xml, app_name))
        except Exception:
            counts[app_name] = -1
    return counts


def _image_stats_for_active_frame(
    screenshot_bytes: bytes,
    a11y_xml: str,
) -> Dict[str, Any]:
    if not screenshot_bytes or not a11y_xml:
        return {}
    active_app = _active_app_name(a11y_xml)
    active_bbox: Optional[Tuple[int, int, int, int]] = None
    for app in _applications(a11y_xml):
        if app.get("name") != active_app:
            continue
        for frame in app.get("frames", []):
            if frame.get("active") and frame.get("bbox"):
                active_bbox = tuple(frame["bbox"])  # type: ignore[assignment]
                break
    if not active_bbox or not _valid_bbox(active_bbox):
        return {"active_app": active_app}

    img = Image.open(BytesIO(screenshot_bytes)).convert("RGB")
    x, y, w, h = active_bbox
    x = max(0, min(x, img.width - 1))
    y = max(0, min(y, img.height - 1))
    w = max(1, min(w, img.width - x))
    h = max(1, min(h, img.height - y))
    crop = img.crop((x, y, x + w, y + h))
    pixels = list(crop.getdata())
    if not pixels:
        return {"active_app": active_app, "active_bbox": list(active_bbox)}
    near_white = sum(1 for r, g, b in pixels if r > 242 and g > 242 and b > 242)
    dark = sum(1 for r, g, b in pixels if r < 120 and g < 120 and b < 120)
    return {
        "active_app": active_app,
        "active_bbox": list(active_bbox),
        "near_white_fraction": near_white / len(pixels),
        "dark_text_like_fraction": dark / len(pixels),
    }


def _draw_overlay(
    screenshot: bytes,
    elements: List[UIElement],
    out_path: Path,
    title: str,
) -> None:
    img = Image.open(BytesIO(screenshot)).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, img.width, 32), fill=(20, 20, 20))
    draw.text((8, 9), title, fill=(255, 255, 255))
    for idx, e in enumerate(elements):
        x, y, w, h = e.screen_x, e.screen_y, e.width, e.height
        if w <= 0 or h <= 0:
            continue
        color = (0, 220, 80)
        draw.rectangle((x, y, x + w, y + h), outline=color, width=3)
        label = e.name or e.text or e.tag
        if label:
            draw.text((x + 2, max(34, y + 2)), f"{idx}:{label[:34]}", fill=color)
    img.save(out_path)


def _save_capture(env, out_dir: Path, label: str) -> Dict[str, Any]:
    obs = env._get_obs()
    screenshot = obs.get("screenshot") or b""
    a11y_xml = obs.get("accessibility_tree") or ""

    if screenshot:
        (out_dir / f"{label}.png").write_bytes(screenshot)
    if a11y_xml:
        (out_dir / f"{label}.xml").write_text(
            a11y_xml,
            encoding="utf-8",
            errors="ignore",
        )

    active_app = _active_app_name(a11y_xml)
    app_names = ["calculator", "gnome-calculator", "yelp", active_app]
    counts = _filter_counts(a11y_xml, app_names)

    active_elements: List[UIElement] = []
    if active_app:
        try:
            active_elements = filter_nodes_for_app(a11y_xml, active_app)
        except Exception:
            active_elements = []
    calc_elements = filter_nodes_for_app(a11y_xml, "calculator") if a11y_xml else []

    if screenshot and active_elements:
        _draw_overlay(
            screenshot,
            active_elements,
            out_dir / f"{label}.active_overlay.png",
            f"{label} active_app={active_app}",
        )
    if screenshot and calc_elements:
        _draw_overlay(
            screenshot,
            calc_elements,
            out_dir / f"{label}.calculator_overlay.png",
            f"{label} calculator filter",
        )

    summary = {
        "label": label,
        "timestamp": time.time(),
        "screenshot_bytes": len(screenshot),
        "a11y_chars": len(a11y_xml),
        "active_app": active_app,
        "applications": _applications(a11y_xml),
        "filter_counts": counts,
        "image_stats_active_frame": _image_stats_for_active_frame(screenshot, a11y_xml),
        "help_text_markers": _help_text_markers(a11y_xml),
        "active_elements_sample": [
            {
                "tag": e.tag,
                "name": e.name,
                "text": e.text,
                "bbox": [e.screen_x, e.screen_y, e.width, e.height],
            }
            for e in active_elements[:80]
        ],
        "calculator_elements_sample": [
            {
                "tag": e.tag,
                "name": e.name,
                "text": e.text,
                "bbox": [e.screen_x, e.screen_y, e.width, e.height],
            }
            for e in calc_elements[:80]
        ],
    }
    (out_dir / f"{label}.summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def _click_named(env, elements: List[UIElement], needle: str) -> UIElement:
    needle_l = needle.lower()
    for e in elements:
        label = f"{e.name} {e.text} {e.tag}".lower()
        if needle_l not in label:
            continue
        x = e.screen_x + e.width // 2
        y = e.screen_y + e.height // 2
        env.controller.execute_gui_action({
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": x, "y": y},
        })
        return e
    available = [
        f"{e.tag}:{e.name or e.text}" for e in elements
        if (e.name or e.text)
    ][:80]
    raise RuntimeError(f"Could not find '{needle}'. Available: {available}")


def _get_calculator_elements(env) -> List[UIElement]:
    obs = env._get_obs()
    return filter_nodes_for_app(obs.get("accessibility_tree") or "", "calculator")


def _parse_intervals(raw: str) -> List[float]:
    values: List[float] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        values.append(float(part))
    return values or [0.0, 0.5, 1.0, 2.0, 4.0, 8.0]


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Reproduce Calculator -> Primary menu -> Help and capture "
            "screenshot/a11y timing for visual_self_loop debugging."
        )
    )
    parser.add_argument("--path_to_vm", required=True)
    parser.add_argument("--out", default="_repro_calculator_help_visual_node")
    parser.add_argument(
        "--intervals",
        default="0,0.5,1,2,4,8",
        help="Comma-separated seconds after clicking Help to capture.",
    )
    parser.add_argument("--keep_vm_open", action="store_true")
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
        time.sleep(1.5)
        summaries: List[Dict[str, Any]] = []
        summaries.append(_save_capture(env, out_dir, "00_calculator_initial"))

        calc_elements = _get_calculator_elements(env)
        menu_elem = _click_named(env, calc_elements, "Primary menu")
        time.sleep(0.8)
        menu_summary = _save_capture(env, out_dir, "01_primary_menu_open")
        summaries.append(menu_summary)

        calc_elements = _get_calculator_elements(env)
        help_elem = _click_named(env, calc_elements, "Help")
        click_time = time.time()
        intervals = _parse_intervals(args.intervals)
        for idx, wait_s in enumerate(intervals):
            target_time = click_time + wait_s
            remaining = target_time - time.time()
            if remaining > 0:
                time.sleep(remaining)
            summaries.append(_save_capture(env, out_dir, f"02_help_{idx:02d}_{wait_s:g}s"))

        run_summary = {
            "out_dir": str(out_dir.resolve()),
            "clicked_primary_menu": asdict(menu_elem),
            "clicked_help": asdict(help_elem),
            "captures": [
                {
                    "label": s["label"],
                    "active_app": s.get("active_app"),
                    "filter_counts": s.get("filter_counts"),
                    "image_stats_active_frame": s.get("image_stats_active_frame"),
                    "help_text_markers": s.get("help_text_markers"),
                }
                for s in summaries
            ],
        }
        (out_dir / "run_summary.json").write_text(
            json.dumps(run_summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(json.dumps(run_summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        if not args.keep_vm_open:
            try:
                env.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
