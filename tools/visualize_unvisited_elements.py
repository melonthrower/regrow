#!/usr/bin/env python3
"""Visualize exploration element status on a screenshot.

Outputs:
- annotated image with color-coded boxes
- JSON report with per-element details and counts

Color convention:
- Green: actionable (unvisited and not blacklisted)
- Yellow: memory_filtered (already visited by global_uid)
- Red: blacklisted (system UI / risky controls)
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from gui_rewalk.env.gui_detector import GUIDecorator
from gui_rewalk.src.core.graph.app_filter import (
    UIElement,
    filter_nodes_for_app,
    get_window_rect_from_a11y,
)
from gui_rewalk.src.core.graph.exploration_memory import (
    ExplorationMemory,
    compute_global_uid,
)


def _safe_load_json(path: Optional[str]) -> Any:
    if not path:
        return None
    if not os.path.exists(path):
        raise FileNotFoundError(f"File does not exist: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_visited_uids(path: Optional[str]) -> List[str]:
    if not path:
        return []

    data = _safe_load_json(path)
    if isinstance(data, list):
        return [str(item) for item in data]
    if isinstance(data, dict):
        if "global_visited_uids" in data and isinstance(data["global_visited_uids"], list):
            return [str(item) for item in data["global_visited_uids"]]
        if "visited_uids" in data and isinstance(data["visited_uids"], list):
            return [str(item) for item in data["visited_uids"]]

    raise ValueError("Visited UID JSON must be a list or dict with global_visited_uids/visited_uids")


def _elem_to_dict(e: UIElement) -> Dict[str, Any]:
    return {
        "id": e.id,
        "tag": e.tag,
        "name": e.name,
        "text": e.text,
        "role": e.role,
        "screen_x": e.screen_x,
        "screen_y": e.screen_y,
        "width": e.width,
        "height": e.height,
        "is_anchor": e.is_anchor,
        "is_input_field": e.is_input_field,
        "visited": e.visited,
        "global_uid": e.global_uid,
    }


def _build_a11y_elements(
    image: Image.Image,
    a11y_xml: str,
    app_name: str,
    platform: str,
) -> Tuple[List[Dict[str, Any]], Optional[Tuple[int, int, int, int]]]:
    elements = filter_nodes_for_app(a11y_xml, app_name, platform=platform)
    window_rect = get_window_rect_from_a11y(a11y_xml, app_name, platform=platform)

    output: List[Dict[str, Any]] = []
    for elem in elements:
        uid = compute_global_uid(
            app_name=app_name,
            role=elem.role,
            name=elem.name,
            text=elem.text,
            screen_x=elem.screen_x,
            screen_y=elem.screen_y,
            width=elem.width,
            height=elem.height,
            window_rect=window_rect,
        )
        elem.global_uid = uid
        output.append(_elem_to_dict(elem))

    return output, window_rect


def _build_ocr_elements(
    image: Image.Image,
    app_name: str,
    model_path: str,
    box_threshold: float,
    device: str,
) -> Tuple[List[Dict[str, Any]], Optional[Tuple[int, int, int, int]]]:
    detector = GUIDecorator(model_path=model_path, BOX_TRESHOLD=box_threshold, device=device, yolo_print=False)
    boxes, logits = detector.detect_gui(image)

    img_w, img_h = image.size
    window_rect = (0, 0, img_w, img_h)

    elements: List[Dict[str, Any]] = []
    for idx, box in enumerate(boxes):
        x1, y1, x2, y2 = [int(v) for v in box]
        width = max(1, x2 - x1)
        height = max(1, y2 - y1)

        role = "icon"
        name = f"ocr_{idx}"
        text = ""
        uid = compute_global_uid(
            app_name=app_name,
            role=role,
            name=name,
            text=text,
            screen_x=x1,
            screen_y=y1,
            width=width,
            height=height,
            window_rect=window_rect,
        )

        elements.append(
            {
                "id": f"ocr_{idx}",
                "tag": "icon",
                "name": name,
                "text": text,
                "role": role,
                "screen_x": x1,
                "screen_y": y1,
                "width": width,
                "height": height,
                "is_anchor": False,
                "is_input_field": False,
                "visited": False,
                "global_uid": uid,
                "logit": float(logits[idx]) if idx < len(logits) else None,
            }
        )

    return elements, window_rect


def _draw_elements(
    image: Image.Image,
    actionable: List[Dict[str, Any]],
    memory_filtered: List[Dict[str, Any]],
    blacklisted: List[Dict[str, Any]],
    output_path: str,
) -> None:
    canvas = image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)

    font = ImageFont.load_default()

    groups = [
        (actionable, (0, 200, 0), "A"),
        (memory_filtered, (240, 180, 0), "M"),
        (blacklisted, (220, 40, 40), "B"),
    ]

    for items, color, prefix in groups:
        for idx, elem in enumerate(items):
            x = int(elem["screen_x"])
            y = int(elem["screen_y"])
            w = int(elem["width"])
            h = int(elem["height"])
            x2 = x + w
            y2 = y + h

            draw.rectangle([x, y, x2, y2], outline=color, width=3)
            label = f"{prefix}{idx}:{elem.get('name', '')}"
            draw.text((x + 2, max(0, y - 12)), label, fill=color, font=font)

    legend = [
        "A(green)=actionable",
        "M(yellow)=memory_filtered",
        "B(red)=blacklisted",
    ]
    draw.rectangle([8, 8, 320, 56], fill=(0, 0, 0))
    draw.text((12, 12), " | ".join(legend), fill=(255, 255, 255), font=font)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path)


def _to_serializable(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    keys = [
        "id",
        "tag",
        "name",
        "text",
        "role",
        "screen_x",
        "screen_y",
        "width",
        "height",
        "global_uid",
        "is_anchor",
        "is_input_field",
        "logit",
    ]
    output: List[Dict[str, Any]] = []
    for item in items:
        row = {k: item.get(k) for k in keys if k in item}
        output.append(row)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Visualize unvisited/actionable elements on screenshot")
    parser.add_argument("--image", required=True, help="Path to screenshot image")
    parser.add_argument("--app-name", default="Unknown App", help="App name used for UID generation")
    parser.add_argument("--platform", default="ubuntu", choices=["ubuntu", "windows"], help="Platform for a11y parser")
    parser.add_argument("--a11y-xml", default=None, help="Path to accessibility XML (optional)")
    parser.add_argument("--visited-uids", default=None, help="Path to visited UID JSON list/dict (optional)")
    parser.add_argument("--output-image", default="logs/unvisited_overlay.png", help="Path to annotated image output")
    parser.add_argument("--output-json", default="logs/unvisited_overlay.json", help="Path to JSON report output")
    parser.add_argument("--model-path", default="OmniParser/weights/icon_detect/model.pt", help="YOLO model path for OCR mode")
    parser.add_argument("--box-threshold", type=float, default=0.05, help="YOLO box threshold")
    parser.add_argument("--device", default="cpu", help="Detector device")

    args = parser.parse_args()

    image = Image.open(args.image).convert("RGB")

    if args.a11y_xml:
        with open(args.a11y_xml, "r", encoding="utf-8") as f:
            a11y_xml = f.read()
        elements, window_rect = _build_a11y_elements(
            image=image,
            a11y_xml=a11y_xml,
            app_name=args.app_name,
            platform=args.platform,
        )
        source_mode = "a11y"
    else:
        elements, window_rect = _build_ocr_elements(
            image=image,
            app_name=args.app_name,
            model_path=args.model_path,
            box_threshold=args.box_threshold,
            device=args.device,
        )
        source_mode = "ocr"

    memory = ExplorationMemory()
    for uid in _load_visited_uids(args.visited_uids):
        memory.mark_visited(uid)

    actionable, memory_filtered, blacklisted = memory.filter_unvisited(elements, window_rect)

    _draw_elements(
        image=image,
        actionable=actionable,
        memory_filtered=memory_filtered,
        blacklisted=blacklisted,
        output_path=args.output_image,
    )

    report = {
        "source_mode": source_mode,
        "app_name": args.app_name,
        "image": args.image,
        "window_rect": window_rect,
        "counts": {
            "total": len(elements),
            "actionable": len(actionable),
            "memory_filtered": len(memory_filtered),
            "blacklisted": len(blacklisted),
        },
        "actionable": _to_serializable(actionable),
        "memory_filtered": _to_serializable(memory_filtered),
        "blacklisted": _to_serializable(blacklisted),
        "output_image": args.output_image,
    }

    os.makedirs(os.path.dirname(args.output_json) or ".", exist_ok=True)
    with open(args.output_json, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps({"ok": True, "output_image": args.output_image, "output_json": args.output_json, "counts": report["counts"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
