"""Opt-in block-first semantic inventory experiment.

The default traversal is intentionally unchanged. This module lets a saved frame
run the proposed two-stage contract: discover all block crops, then enumerate
elements for one explicitly selected block.
"""

from __future__ import annotations

import io
import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from .prompts.block_inventory import (
    BLOCK_DISCOVERY_PROMPT,
    build_block_inventory_prompt,
)
from .visual_cache import predict_mm_role


def _json_object(response: Any) -> Optional[Dict[str, Any]]:
    text = str(response or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S)
    try:
        value = json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
        except Exception:
            return None
    return value if isinstance(value, dict) else None


def _optional_bool(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


class BlockFirstInventoryExperiment:
    """Run block discovery followed by one selected-block inventory call."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger

    @staticmethod
    def _image(screenshot_bytes: bytes) -> Image.Image:
        return Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")

    def discover(self, screenshot_bytes: bytes, *,
                 force_refresh: bool = False) -> Dict[str, Any]:
        image = self._image(screenshot_bytes)
        response, *_ = predict_mm_role(
            self.agent, "semantic_block_discovery", BLOCK_DISCOVERY_PROMPT,
            [np.asarray(image)], self.ledger, max_attempts=1,
            timeout_seconds=150, use_response_cache=not force_refresh)
        payload = _json_object(response)
        result: Dict[str, Any] = {
            "status": "invalid_response",
            "raw_response": str(response or ""),
            "page": "",
            "surface_kind": "page",
            "surface_scrollable": None,
            "is_system_dialog": False,
            "is_interruption": False,
            "blocks": [],
        }
        if not payload or not isinstance(payload.get("blocks"), list):
            return result
        blocks: List[Dict[str, Any]] = []
        seen = set()
        for raw in payload["blocks"]:
            if not isinstance(raw, dict):
                continue
            local_id = str(raw.get("local_id") or "").strip()
            role = str(raw.get("role") or "").strip()
            bbox = raw.get("bbox_1000")
            try:
                if (not local_id or local_id in seen or not role
                        or not isinstance(bbox, list) or len(bbox) != 4):
                    raise ValueError
                if any(isinstance(v, bool) or float(v) != int(float(v)) for v in bbox):
                    raise ValueError
                x0, y0, x1, y1 = [int(float(v)) for v in bbox]
                if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
                    raise ValueError
            except (TypeError, ValueError):
                continue
            seen.add(local_id)
            blocks.append({
                "local_id": local_id,
                "role": role,
                "note": str(raw.get("note") or "").strip(),
                "scrollable": _optional_bool(raw.get("scrollable")),
                "bbox_1000": [x0, y0, x1, y1],
            })
        result.update({
            "status": "ok" if blocks else "no_valid_blocks",
            "page": str(payload.get("page") or "").strip(),
            "surface_kind": str(payload.get("surface_kind") or "page").strip(),
            "surface_scrollable": _optional_bool(payload.get("surface_scrollable")),
            "is_system_dialog": bool(payload.get("is_system_dialog", False)),
            "is_interruption": bool(payload.get("is_interruption", False)),
            "blocks": blocks,
        })
        return result

    @staticmethod
    def choose(blocks: List[Dict[str, Any]], selector: str) -> Optional[Dict[str, Any]]:
        wanted = str(selector or "").strip().casefold()
        if not wanted:
            return None
        exact_id = [block for block in blocks
                    if str(block.get("local_id") or "").casefold() == wanted]
        if len(exact_id) == 1:
            return exact_id[0]
        exact_role = [block for block in blocks
                      if str(block.get("role") or "").casefold() == wanted]
        return exact_role[0] if len(exact_role) == 1 else None

    @staticmethod
    def crop(image: Image.Image, block: Dict[str, Any]) -> Image.Image:
        x0, y0, x1, y1 = block["bbox_1000"]
        left = max(0, int(math.floor(x0 * image.width / 1000)))
        top = max(0, int(math.floor(y0 * image.height / 1000)))
        right = min(image.width, int(math.ceil(x1 * image.width / 1000)))
        bottom = min(image.height, int(math.ceil(y1 * image.height / 1000)))
        return image.crop((left, top, right, bottom))

    def inventory(self, screenshot_bytes: bytes, discovery: Dict[str, Any],
                  block: Dict[str, Any], *,
                  force_refresh: bool = False,
                  image_mode: str = "crop") -> Tuple[Dict[str, Any], Image.Image]:
        image = self._image(screenshot_bytes)
        crop = self.crop(image, block)
        if image_mode not in {"crop", "full", "context_crop"}:
            raise ValueError(
                "image_mode must be 'crop', 'full', or 'context_crop'")
        request_images = ([image, crop] if image_mode == "context_crop"
                          else [image if image_mode == "full" else crop])
        saved_input = image if image_mode == "full" else crop
        context = dict(block)
        context.update({
            "page": discovery.get("page"),
            "surface_kind": discovery.get("surface_kind"),
        })
        prompt = build_block_inventory_prompt(context, image_mode=image_mode)
        response, *_ = predict_mm_role(
            self.agent, "semantic_block_inventory", prompt,
            [np.asarray(value) for value in request_images],
            self.ledger, max_attempts=1, timeout_seconds=150,
            use_response_cache=not force_refresh)
        payload = _json_object(response)
        expected_id = str(block.get("local_id") or "")
        expected_role = str(block.get("role") or "")
        valid = bool(
            payload
            and str(payload.get("local_id") or "") == expected_id
            and str(payload.get("role") or "") == expected_role
            and isinstance(payload.get("elements"), list)
        )
        elements = ([item for item in payload["elements"] if isinstance(item, dict)]
                    if valid else [])
        return ({
            "status": "ok" if valid else "invalid_response",
            "page": discovery.get("page"),
            "surface_kind": discovery.get("surface_kind"),
            "block": dict(block),
            "image_mode": image_mode,
            "input_image_count": len(request_images),
            "elements": elements,
            "raw_response": str(response or ""),
        }, saved_input)


__all__ = ["BlockFirstInventoryExperiment"]
