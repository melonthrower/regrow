"""Opt-in page-map -> Region localization -> crop inventory experiment."""

from __future__ import annotations

import io
import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from .prompts.block_inventory import (
    PAGE_MAP_PROMPT,
    build_region_inventory_prompt,
    build_region_inventory_repair_prompt,
    build_region_localization_prompt,
)
from .visual_cache import predict_mm_role


_CATEGORIES = {"navigation", "shallow", "dangerous", "display"}
_RISKS = {"none", "destructive", "authentication", "connectivity", "unknown"}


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


def _normalized_bbox(value: Any) -> Optional[List[int]]:
    try:
        if not isinstance(value, list) or len(value) != 4:
            return None
        if any(isinstance(item, bool) or float(item) != int(float(item))
               for item in value):
            return None
        x0, y0, x1, y1 = [int(float(item)) for item in value]
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
            return None
        return [x0, y0, x1, y1]
    except (TypeError, ValueError):
        return None


class BlockFirstInventoryExperiment:
    """Run the isolated three-call perception experiment on one saved frame."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger

    @staticmethod
    def _image(screenshot_bytes: bytes) -> Image.Image:
        return Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")

    def discover(self, screenshot_bytes: bytes, *,
                 force_refresh: bool = False) -> Dict[str, Any]:
        """Build a geometry-free semantic page map."""
        image = self._image(screenshot_bytes)
        response, *_ = predict_mm_role(
            self.agent, "semantic_page_map", PAGE_MAP_PROMPT,
            [np.asarray(image)], self.ledger, max_attempts=1,
            timeout_seconds=150, use_response_cache=not force_refresh)
        payload = _json_object(response)
        result: Dict[str, Any] = {
            "status": "invalid_response",
            "raw_response": str(response or ""),
            "interface_name": "",
            "regions": [],
        }
        if not payload or not isinstance(payload.get("regions"), list):
            return result
        regions: List[Dict[str, Any]] = []
        seen = set()
        for raw in payload["regions"]:
            if not isinstance(raw, dict):
                continue
            region_id = str(raw.get("region_id") or "").strip()
            name = str(raw.get("name") or "").strip()
            description = str(raw.get("description") or "").strip()
            if not region_id or region_id in seen or not name or not description:
                continue
            seen.add(region_id)
            regions.append({
                "region_id": region_id,
                "name": name,
                "description": description,
            })
        result.update({
            "status": "ok" if regions else "no_valid_regions",
            "interface_name": str(payload.get("interface_name") or "").strip(),
            "regions": regions,
        })
        return result

    @staticmethod
    def choose(regions: List[Dict[str, Any]], selector: str) -> Optional[Dict[str, Any]]:
        wanted = str(selector or "").strip().casefold()
        if not wanted:
            return None
        by_id = [region for region in regions
                 if str(region.get("region_id") or "").casefold() == wanted]
        if len(by_id) == 1:
            return by_id[0]
        by_name = [region for region in regions
                   if str(region.get("name") or "").casefold() == wanted]
        return by_name[0] if len(by_name) == 1 else None

    def locate(self, screenshot_bytes: bytes, discovery: Dict[str, Any],
               region: Dict[str, Any], *,
               force_refresh: bool = False) -> Dict[str, Any]:
        """Locate one selected Region without asking for any elements."""
        image = self._image(screenshot_bytes)
        context = dict(region)
        context["interface_name"] = discovery.get("interface_name")
        prompt = build_region_localization_prompt(context)
        response, *_ = predict_mm_role(
            self.agent, "semantic_region_localization", prompt,
            [np.asarray(image)], self.ledger, max_attempts=1,
            timeout_seconds=150, use_response_cache=not force_refresh)
        payload = _json_object(response)
        expected = str(region.get("region_id") or "")
        bbox = _normalized_bbox((payload or {}).get("bbox_1000"))
        valid = bool(
            payload and payload.get("found") is True and bbox
            and str(payload.get("region_id") or "") == expected)
        return {
            "status": "ok" if valid else "not_found",
            "region_id": expected,
            "found": bool(valid),
            "bbox_1000": bbox,
            "scrollable": _optional_bool((payload or {}).get("scrollable")),
            "reason": str((payload or {}).get("reason") or "").strip(),
            "raw_response": str(response or ""),
        }

    @staticmethod
    def crop(image: Image.Image, localization: Dict[str, Any]) -> Image.Image:
        x0, y0, x1, y1 = localization["bbox_1000"]
        left = max(0, int(math.floor(x0 * image.width / 1000)))
        top = max(0, int(math.floor(y0 * image.height / 1000)))
        right = min(image.width, int(math.ceil(x1 * image.width / 1000)))
        bottom = min(image.height, int(math.ceil(y1 * image.height / 1000)))
        return image.crop((left, top, right, bottom))

    @staticmethod
    def _validate_elements(rows: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        accepted: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        seen = set()
        if not isinstance(rows, list):
            return accepted, [{"reason": "elements is not a list", "item": rows}]
        for raw in rows:
            reason = ""
            if not isinstance(raw, dict):
                reason = "element is not an object"
            else:
                element_id = str(raw.get("id") or "").strip()
                name = str(raw.get("name") or "").strip()
                category = str(raw.get("category") or "").strip().casefold()
                risk = str(raw.get("risk") or "").strip().casefold()
                enabled = raw.get("enabled")
                state = raw.get("state")
                if not element_id or element_id in seen:
                    reason = "missing or duplicate id"
                elif not name:
                    reason = "missing name"
                elif category not in _CATEGORIES:
                    reason = f"invalid category: {category or '(missing)'}"
                elif risk not in _RISKS:
                    reason = f"invalid risk: {risk or '(missing)'}"
                elif ((category == "dangerous") != (risk != "none")):
                    reason = "category/risk consequence mismatch"
                elif enabled is not None and not isinstance(enabled, bool):
                    reason = "enabled must be true, false, or null"
                elif state is not None and not isinstance(state, dict):
                    reason = "state must be an object or null"
            if reason:
                rejected.append({"reason": reason, "item": raw})
                continue
            seen.add(element_id)
            accepted.append({
                "id": element_id,
                "name": name,
                "description": str(raw.get("description") or "").strip(),
                "category": category,
                "risk": risk,
                "enabled": enabled,
                "state": state,
            })
        return accepted, rejected

    def _repair_rejected_elements(
            self, context: Dict[str, Any], rejected: List[Dict[str, Any]], *,
            force_refresh: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
        raw_rows = [entry.get("item") for entry in rejected
                    if isinstance(entry.get("item"), dict)]
        expected_ids = {
            str(row.get("id") or "").strip() for row in raw_rows
            if str(row.get("id") or "").strip()
        }
        if not raw_rows or not expected_ids:
            return [], rejected, ""
        prompt = build_region_inventory_repair_prompt(context, raw_rows)
        response, *_ = predict_mm_role(
            self.agent, "semantic_region_inventory_repair", prompt, [],
            self.ledger, max_attempts=1, timeout_seconds=150,
            use_response_cache=not force_refresh)
        payload = _json_object(response)
        proposed, _ = self._validate_elements(
            payload.get("elements") if isinstance(payload, dict) else None)
        original_by_id = {
            str(row.get("id") or "").strip(): row for row in raw_rows
        }
        repaired: List[Dict[str, Any]] = []
        for candidate in proposed:
            original = original_by_id.get(candidate["id"])
            if original is None:
                continue
            merged = dict(original)
            merged["category"] = candidate["category"]
            merged["risk"] = candidate["risk"]
            accepted, _ = self._validate_elements([merged])
            repaired.extend(accepted)
        repaired_by_id = {
            item["id"]: item for item in repaired if item["id"] in expected_ids
        }
        remaining = [
            entry for entry in rejected
            if str((entry.get("item") or {}).get("id") or "").strip()
            not in repaired_by_id
        ]
        ordered_repaired = [
            repaired_by_id[element_id]
            for element_id in [str(row.get("id") or "").strip()
                               for row in raw_rows]
            if element_id in repaired_by_id
        ]
        return ordered_repaired, remaining, str(response or "")

    def inventory(self, screenshot_bytes: bytes, discovery: Dict[str, Any],
                  region: Dict[str, Any], localization: Dict[str, Any], *,
                  force_refresh: bool = False,
                  image_mode: str = "crop") -> Tuple[Dict[str, Any], Image.Image]:
        """Inventory one located Region from its crop or diagnostic context."""
        image = self._image(screenshot_bytes)
        crop = self.crop(image, localization)
        if image_mode not in {"crop", "full", "context_crop"}:
            raise ValueError(
                "image_mode must be 'crop', 'full', or 'context_crop'")
        request_images = (
            [image, crop]
            if image_mode == "context_crop"
            else ([image] if image_mode == "full"
                  else [crop])
        )
        saved_input = image if image_mode == "full" else crop
        context = dict(region)
        context.update({
            "interface_name": discovery.get("interface_name"),
            "bbox_1000": localization.get("bbox_1000"),
            "scrollable": localization.get("scrollable"),
        })
        prompt = build_region_inventory_prompt(context, image_mode=image_mode)
        response, *_ = predict_mm_role(
            self.agent, "semantic_region_inventory", prompt,
            [np.asarray(value) for value in request_images],
            self.ledger, max_attempts=1, timeout_seconds=150,
            use_response_cache=not force_refresh)
        payload = _json_object(response)
        expected = str(region.get("region_id") or "")
        structurally_valid = bool(
            payload and str(payload.get("region_id") or "") == expected
            and isinstance(payload.get("elements"), list))
        elements, rejected = self._validate_elements(
            payload.get("elements") if structurally_valid else None)
        repair_response = ""
        repair_attempted = bool(structurally_valid and rejected)
        if repair_attempted:
            repaired, rejected, repair_response = self._repair_rejected_elements(
                context, rejected, force_refresh=force_refresh)
            accepted_by_id = {
                item["id"]: item for item in [*elements, *repaired]
            }
            elements = [
                accepted_by_id[element_id]
                for element_id in [
                    str(row.get("id") or "").strip()
                    for row in payload.get("elements") or []
                    if isinstance(row, dict)
                ]
                if element_id in accepted_by_id
            ]
        status = "invalid_response"
        if structurally_valid:
            status = "partial" if rejected else "ok"
        return ({
            "status": status,
            "interface_name": discovery.get("interface_name"),
            "region": dict(region),
            "localization": dict(localization),
            "image_mode": image_mode,
            "input_image_count": len(request_images),
            "elements": elements,
            "rejected_elements": rejected,
            "repair_attempted": repair_attempted,
            "repair_raw_response": repair_response,
            "raw_response": str(response or ""),
        }, saved_input)


__all__ = ["BlockFirstInventoryExperiment"]
