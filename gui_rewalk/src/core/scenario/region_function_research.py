"""Minimal Region-based function extraction for research experiments.

The module reads existing traversal node artifacts without modifying them.  UI
elements are supplied to the VLM as context, but the saved function inventory
contains only function semantics, parameters, Region identity, and node
locations.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional


_JSON_VALUE = re.compile(r"(?:\{.*\}|\[.*\])", re.S)
logger = logging.getLogger(__name__)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _element_id(element: Mapping[str, Any]) -> str:
    value = element.get("element_id", element.get("id", ""))
    return str(value) if value is not None else ""


def _safe_role(role: str) -> str:
    return "".join(
        char if (char.isalnum() or char == "_") else "_"
        for char in (role or "region").lower()
    )


def _safe_region_id(region_id: str) -> str:
    return "".join(
        char if (char.isalnum() or char == "_") else "_"
        for char in str(region_id or "")
    )


def _block_members(block: Mapping[str, Any]) -> List[str]:
    values: Any = block.get("element_ids") or block.get("member_ids") or []
    if not values and isinstance(block.get("elements"), list):
        values = [
            item.get("element_id", item.get("id"))
            for item in block["elements"]
            if isinstance(item, Mapping)
        ]
    return [str(value) for value in values if value is not None and str(value)]


def _block_region_id(
    block: Mapping[str, Any], elements_by_id: Mapping[str, Mapping[str, Any]]
) -> str:
    explicit = str(block.get("region_id") or "").strip()
    if explicit:
        return explicit
    member_regions = {
        str(elements_by_id[element_id].get("region_id") or "").strip()
        for element_id in _block_members(block)
        if element_id in elements_by_id
    }
    member_regions.discard("")
    return next(iter(member_regions)) if len(member_regions) == 1 else ""


def _member_summary(element: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "name": str(element.get("name") or element.get("label") or "").strip(),
        "type": str(
            element.get("el_type") or element.get("type") or
            element.get("control_type") or ""
        ).strip(),
        "interactive": bool(element.get("interactive", False)),
    }


def read_region_artifacts(node_artifacts_dir: str | Path) -> Dict[str, Dict[str, Any]]:
    """Aggregate node artifacts by stable ``region_id``.

    ``semantic_blocks.json`` supplies Region role/note metadata when available.
    ``elements.json`` is also grouped directly by ``region_id`` so older node
    artifacts without semantic blocks remain useful.
    """

    root = Path(node_artifacts_dir)
    regions: Dict[str, Dict[str, Any]] = {}
    if not root.is_dir():
        return regions

    for node_dir in sorted((path for path in root.iterdir() if path.is_dir()),
                           key=lambda path: path.name):
        elements_raw = _read_json(node_dir / "elements.json", [])
        elements = [item for item in elements_raw if isinstance(item, Mapping)] \
            if isinstance(elements_raw, list) else []
        by_id = {_element_id(item): item for item in elements if _element_id(item)}
        grouped: Dict[str, List[Mapping[str, Any]]] = {}
        for element in elements:
            region_id = str(element.get("region_id") or "").strip()
            if region_id:
                grouped.setdefault(region_id, []).append(element)

        blocks_raw = _read_json(node_dir / "semantic_blocks.json", [])
        blocks = [item for item in blocks_raw if isinstance(item, Mapping)] \
            if isinstance(blocks_raw, list) else []
        block_by_region: Dict[str, Mapping[str, Any]] = {}
        for block in blocks:
            region_id = _block_region_id(block, by_id)
            if region_id:
                block_by_region.setdefault(region_id, block)
                members = [by_id[item] for item in _block_members(block) if item in by_id]
                if members:
                    known = {_element_id(item) for item in grouped.get(region_id, [])}
                    grouped.setdefault(region_id, []).extend(
                        item for item in members if _element_id(item) not in known
                    )

        for region_id in sorted(set(grouped) | set(block_by_region)):
            block = block_by_region.get(region_id, {})
            members = grouped.get(region_id, [])
            role = str(
                block.get("role") or block.get("region") or
                next((item.get("region") for item in members if item.get("region")), "")
            ).strip()
            note = str(block.get("note") or block.get("description") or "").strip()
            region_image = node_dir / f"region_{_safe_region_id(region_id)}.png"
            legacy_image = node_dir / f"region_{_safe_role(role)}.png"
            if region_image.is_file():
                image_path: Optional[Path] = region_image
            elif legacy_image.is_file():
                image_path = legacy_image
            else:
                image_path = None

            aggregate = regions.setdefault(region_id, {
                "region_id": region_id,
                "locations": [],
                "observations": [],
            })
            if node_dir.name not in aggregate["locations"]:
                aggregate["locations"].append(node_dir.name)
            aggregate["observations"].append({
                "node_id": node_dir.name,
                "role": role,
                "note": note,
                "members": [_member_summary(item) for item in members],
                "image_path": str(image_path) if image_path is not None else "",
            })

    return regions


def _parse_json(raw: Any) -> Any:
    if isinstance(raw, (Mapping, list)):
        return raw
    if isinstance(raw, tuple):
        raw = raw[0] if raw else ""
    text = str(raw or "").strip()
    match = _JSON_VALUE.search(text)
    return json.loads(match.group(0) if match else text)


def _normalise_parameters(raw: Any) -> Optional[List[Dict[str, Any]]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    parameters: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        name = item.get("name")
        kind = item.get("type")
        if not isinstance(name, str) or not name.strip() \
                or not isinstance(kind, str) or not kind.strip():
            return None
        parameter: Dict[str, Any] = {"name": name.strip(), "type": kind.strip()}
        if "values" in item:
            values = item.get("values")
            if not isinstance(values, list):
                return None
            parameter["values"] = list(values)
        parameters.append(parameter)
    return parameters


def _load_image(path: str) -> Any:
    from PIL import Image
    import numpy as np

    with Image.open(path) as image:
        return np.array(image.convert("RGB"))


def region_function_inventory(ledger):
    """Project discovered functions, including unexecuted operations, from the ledger."""
    result = []
    for region in ledger.regions.values():
        operations = []
        for ref in region.canonical_operation_ids:
            canonical = ledger.canonical_operations.get(ref)
            if canonical is None:
                continue
            bindings = [ledger.operations[x] for x in canonical.operation_ids if x in ledger.operations]
            operations.append({
                "operation_ref": ref, "action": canonical.action, "target": canonical.target,
                "parameter_information": list(dict.fromkeys(x.parameter_summary for x in bindings if x.parameter_summary)),
                "observed_results": list(dict.fromkeys(x.result for x in bindings if x.result)),
            })
        if operations or region.memory or region.summary:
            result.append({
                "region_ref": region.region_id, "name": region.name,
                "memory": region.memory or region.summary, "operations": operations,
                "locations": list(dict.fromkeys(ledger.occurrences[x].state_id
                                                for x in region.occurrence_ids if x in ledger.occurrences)),
            })
    return result


class RegionFunctionExtractor:
    """Extract the minimal function inventory with an injected VLM-like object."""

    def __init__(self, node_artifacts_dir: str | Path, vlm: Any):
        self.node_artifacts_dir = Path(node_artifacts_dir)
        self.vlm = vlm

    def extract_all(self) -> List[Dict[str, Any]]:
        inventory: List[Dict[str, Any]] = []
        for region_id, region in read_region_artifacts(self.node_artifacts_dir).items():
            inventory.extend(self._extract_region(region_id, region))
        return inventory

    def _extract_region(
        self, region_id: str, region: Mapping[str, Any]
    ) -> List[Dict[str, Any]]:
        observations = list(region.get("observations") or [])
        usable = [item for item in observations if item.get("image_path")]
        if not usable:
            logger.warning(
                "region %s has no region image in any node; skipped "
                "(no member-text / full-page synthesis)", region_id)
            return []
        prompt_observations = [{
            "node_id": item.get("node_id"),
            "role": item.get("role"),
            "note": item.get("note"),
            "members": item.get("members") or [],
        } for item in usable]
        prompt = (
            "Extract the user-meaningful configurable functions in this one GUI "
            "Region. Elements are context only. Return JSON "
            "{\"functions\":[{\"name\":\"...\",\"description\":\"one concise "
            "sentence\",\"parameters\":[{\"name\":\"...\",\"type\":\"...\","
            "\"values\":[...]}]}]}. Omit values when they cannot be enumerated. "
            "Do not return controls, coordinates, element ids, region ids, node "
            "ids, execution hints, user phrases, or verification status. Parameter "
            "values must be visually decidable from the supplied Region/page image.\n"
            f"Region observations: {json.dumps(prompt_observations, ensure_ascii=False)}"
        )
        images = [
            _load_image(str(item["image_path"]))
            for item in usable
        ]
        raw = self.vlm.predict_mm(prompt, images)
        parsed = _parse_json(raw)
        candidates = parsed.get("functions", []) if isinstance(parsed, Mapping) else []
        if not isinstance(candidates, list):
            return []

        locations = sorted({str(item) for item in region.get("locations") or []})
        functions: List[Dict[str, Any]] = []
        seen_names = set()
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                continue
            name = candidate.get("name")
            description = candidate.get("description")
            parameters = _normalise_parameters(candidate.get("parameters", []))
            if not isinstance(name, str) or not name.strip() \
                    or not isinstance(description, str) or not description.strip() \
                    or parameters is None:
                continue
            name = name.strip()
            if name in seen_names:
                continue
            seen_names.add(name)
            functions.append({
                "name": name,
                "description": description.strip(),
                "region_id": region_id,
                "parameters": parameters,
                "locations": locations,
            })
        return functions


def save_function_inventory(functions: Iterable[Mapping[str, Any]], path: str | Path) -> None:
    """Save a minimal function list as UTF-8 JSON."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(list(functions), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


__all__ = [
    "RegionFunctionExtractor", "region_function_inventory",
    "read_region_artifacts",
    "save_function_inventory",
]
