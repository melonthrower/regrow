"""Online visual identity for bbox-free semantic block occurrences.

Inventory geometry stays absent. A separate one-shot localization produces only
transient crops; a bounded batch judge aligns those crops to registry-minted
concepts before page identity and frontier construction.
"""
from __future__ import annotations

import io
import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

from PIL import Image, ImageDraw

from ..grounding.region.registry import element_is_action

logger = logging.getLogger(__name__)

def _norm(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _surface_for_role(role_value: Any) -> str:
    role = _norm(role_value).replace(" ", "_")
    if any(token in role for token in ("popup", "menu", "drawer", "bottom_sheet")):
        return "popup_menu"
    if any(token in role for token in ("dialog", "modal")):
        return "dialog"
    return "page"


def semantic_surface_kind(blocks, explicit: Any = "") -> str:
    """Return the active top-level surface kind from perception or block roles."""
    normalized = _norm(explicit).replace(" ", "_")
    if normalized in {"popup_menu", "dialog", "drawer", "bottom_sheet", "popover"}:
        return normalized
    for block in blocks or []:
        inferred = _surface_for_role(block.get("role"))
        if inferred != "page":
            return inferred
    return "page"


def semantic_surface_host_token(
    blocks, *, surface_kind: Any = "", page_name: Any = ""
) -> str:
    """Identity token for one shared overlay mounted on a concrete host Page."""
    kind = semantic_surface_kind(blocks, surface_kind)
    host = _norm(page_name)
    if kind == "page" or not host:
        return ""
    return f"surface_host:{host}"


def semantic_region_set(
    blocks, elements, *, surface_kind: Any = "", page_name: Any = ""
) -> set[str]:
    """Stable concept tokens, selected navigation, and overlay host occurrence."""
    result = {
        f"region:{block.get('region_id')}"
        for block in (blocks or []) if block.get("region_id")
    }
    for element in elements or []:
        if (getattr(element, "selected", False)
                and _norm(getattr(element, "category", ""))
                in {"navigation", "nav"}):
            name = _norm(getattr(element, "name", ""))
            if name:
                result.add(f"tab_selected:{name}")
    host_token = semantic_surface_host_token(
        blocks, surface_kind=surface_kind, page_name=page_name)
    if host_token:
        result.add(host_token)
    return result


def _block_descriptor(block: Dict[str, Any], surface_kind: str) -> Dict[str, Any]:
    # An overlay frame still contains background page blocks. The active
    # top-level surface must not make those persistent blocks incompatible.
    block_surface = _surface_for_role(block.get("role"))
    return {
        "local_id": str(block.get("local_id") or ""),
        "role": str(block.get("role") or "other"),
        "surface_kind": block_surface,
        "members": [str(value) for value in block.get("element_names") or []],
        "note": str(block.get("note") or ""),
    }


def _png(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _crop_blocks(screenshot: bytes, bboxes) -> Dict[str, bytes]:
    image = Image.open(io.BytesIO(screenshot)).convert("RGB")
    width, height = image.size
    crops: Dict[str, bytes] = {}
    for local_id, bbox in (bboxes or {}).items():
        try:
            x0, y0, x1, y1 = (float(value) for value in bbox)
        except (TypeError, ValueError):
            continue
        x0, y0 = max(0.0, x0), max(0.0, y0)
        x1, y1 = min(1000.0, x1), min(1000.0, y1)
        if x1 <= x0 or y1 <= y0:
            continue
        px = (
            max(0, min(width, round(x0 * width / 1000))),
            max(0, min(height, round(y0 * height / 1000))),
            max(0, min(width, round(x1 * width / 1000))),
            max(0, min(height, round(y1 * height / 1000))),
        )
        if px[2] <= px[0] or px[3] <= px[1]:
            continue
        crops[str(local_id)] = _png(image.crop(px))
    return crops


def _atlas(entries: Iterable[Tuple[str, bytes]]) -> Optional[bytes]:
    prepared = []
    for label, payload in entries:
        try:
            image = Image.open(io.BytesIO(payload)).convert("RGB")
        except Exception:
            continue
        image.thumbnail((420, 260))
        prepared.append((str(label), image.copy()))
    if not prepared:
        return None
    width = max(image.width for _, image in prepared) + 24
    height = sum(image.height + 38 for _, image in prepared) + 12
    atlas = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(atlas)
    y = 8
    for label, image in prepared:
        draw.text((10, y), label, fill="black")
        y += 24
        atlas.paste(image, (10, y))
        y += image.height + 14
    return _png(atlas)


def _region_ids_from_elements(elements) -> List[str]:
    result: List[str] = []
    for element in elements or []:
        region_id = str(getattr(element, "region_id", "") or "")
        if region_id and region_id not in result:
            result.append(region_id)
    return result


def _ordered_candidate_ids(region_registry, state_data, pending_transition,
                           page_name: str, candidate_state_ids=None
                           ) -> Tuple[List[str], List[str]]:
    """Return deduplicated neighbor-first and all-registry concept ids."""
    ordered: List[str] = []

    def add(values):
        for value in values:
            value = str(value or "")
            if value and value not in ordered:
                ordered.append(value)

    for state_id in candidate_state_ids or []:
        add(_region_ids_from_elements(
            (state_data.get(str(state_id)) or {}).get("elements") or []))
    source_id = str((pending_transition or {}).get("source_id") or "")
    if source_id:
        add(_region_ids_from_elements(
            (state_data.get(source_id) or {}).get("elements") or []))
    normalized_page = _norm(page_name)
    if normalized_page:
        for data in state_data.values():
            if _norm(data.get("page_name")) == normalized_page:
                add(_region_ids_from_elements(data.get("elements") or []))
    all_ids = list(ordered)
    for candidate in region_registry.semantic_candidates():
        concept_id = str(candidate.get("concept_id") or "")
        if concept_id and concept_id not in all_ids:
            all_ids.append(concept_id)
    return ordered, all_ids


def resolve_semantic_blocks(
    *, screenshot: bytes, blocks: List[Dict[str, Any]], elements,
    perception, judge, region_registry, writer, state_data,
    pending_transition=None, page_name: str = "", candidate_state_ids=None,
) -> Tuple[Dict[str, Any], Dict[str, bytes]]:
    """Bind local ``bN`` occurrences to stable concepts before page identity."""
    surface_kind = str(getattr(perception, "last_surface_kind", "page") or "page")
    if blocks and all(bool(block.get("fixture_oracle")) for block in blocks):
        mapping = {}
        for block in blocks:
            local_id = str(block.get("local_id") or "")
            members = [element for element in elements
                       if str(getattr(element, "region_id", "") or "") == local_id]
            names = [getattr(element, "name", "") for element in members]
            actions = [getattr(element, "name", "") for element in members
                       if element_is_action(element)]
            region_id, _is_new = region_registry.register(
                role=str(block.get("role") or "other"), names=names,
                scrollable=bool(block.get("scrollable")),
                member_tokens=names, action_names=actions)
            block["region_id"] = region_id
            mapping[local_id] = region_id
            for element in members:
                element.region_id = region_id
        return {
            "schema_version": "semantic_block_identity_attempt.v1",
            "method": "fixture_oracle_inventory",
            "validated_mapping": mapping,
            "created_concepts": [],
        }, {}
    descriptors = {
        str(block.get("local_id") or ""): _block_descriptor(block, surface_kind)
        for block in blocks
    }
    bboxes = perception.localize_semantic_blocks(screenshot, blocks)
    crops = _crop_blocks(screenshot, bboxes)
    local_ids, global_ids = _ordered_candidate_ids(
        region_registry, state_data, pending_transition, page_name,
        candidate_state_ids=candidate_state_ids)
    allowed: Dict[str, List[str]] = {}
    candidate_rows: Dict[str, Dict[str, Any]] = {}
    used_candidates: List[str] = []
    mapping: Dict[str, str] = {}
    reasons: Dict[str, str] = {}
    raw_verdict: Dict[str, Any] = {}
    for local_id, descriptor in descriptors.items():
        allowed[local_id] = []
        if local_id not in crops:
            mapping[local_id] = "NEW"
            reasons[local_id] = "current block could not be localized"
            continue

        def compatible(candidate_ids):
            rows = []
            for concept_id in candidate_ids:
                candidate = region_registry.semantic_candidate(concept_id)
                if not candidate or not candidate.get("representative"):
                    continue
                if (_norm(candidate.get("surface_kind"))
                        != _norm(descriptor.get("surface_kind"))):
                    continue
                rows.append(candidate)
                candidate_rows[concept_id] = {
                    key: value for key, value in candidate.items()
                    if key != "representative"
                }
                if concept_id not in used_candidates:
                    used_candidates.append(concept_id)
            return rows

        local_rows = compatible(local_ids)
        all_rows = compatible(global_ids)
        allowed[local_id] = [
            str(candidate.get("concept_id") or "") for candidate in all_rows]

        def choose(rows, stage):
            if not rows:
                return None
            atlas_entries = []
            for index, candidate in enumerate(rows):
                atlas_entries.append((
                    f"b{index}", candidate.get("representative")))
            candidate_atlas = _atlas(atlas_entries)
            if not candidate_atlas:
                return None
            choice = judge.which_block(
                screenshot, crops[local_id], candidate_atlas,
                descriptor, rows)
            raw_verdict[f"{local_id}:{stage}"] = str(
                getattr(judge, "last_raw_response", "") or "")[:20000]
            return choice

        choice = choose(local_rows, "neighbors")
        stage = "neighbors"
        if choice is None and [row.get("concept_id") for row in all_rows] != [
                row.get("concept_id") for row in local_rows]:
            choice = choose(all_rows, "all_blocks")
            stage = "all_blocks"
        if choice and choice in allowed[local_id]:
            mapping[local_id] = choice
            reasons[local_id] = f"matched during {stage} candidate pass"
        else:
            mapping[local_id] = "NEW"
            reasons[local_id] = "no registered block matched"

    duplicates = {
        concept_id for concept_id in mapping.values()
        if concept_id != "NEW"
        and list(mapping.values()).count(concept_id) > 1
    }
    for local_id, concept_id in list(mapping.items()):
        if concept_id in duplicates:
            mapping[local_id] = "NEW"
            reasons[local_id] = "duplicate concept assignment"

    current_atlas = _atlas((local_id, crops[local_id])
                           for local_id in descriptors if local_id in crops)
    candidate_atlas = _atlas(
        (f"b{index}", region_registry.semantic_candidate(concept_id)["representative"])
        for index, concept_id in enumerate(used_candidates))

    created: List[str] = []
    for block in blocks:
        local_id = str(block.get("local_id") or "")
        members = [element for element in elements
                   if str(getattr(element, "region_id", "") or "") == local_id]
        names = [getattr(element, "name", "") for element in members]
        actions = [getattr(element, "name", "") for element in members
                   if element_is_action(element)]
        concept_id = mapping.get(local_id, "NEW")
        if concept_id == "NEW":
            concept_id = region_registry.mint_semantic_concept(
                role=str(block.get("role") or "other"), names=names,
                action_names=actions,
                surface_kind=str(descriptors.get(local_id, {}).get(
                    "surface_kind") or "page"),
                descriptor=descriptors.get(local_id),
                representative=crops.get(local_id))
            created.append(concept_id)
        else:
            region_registry.observe_semantic_concept(
                concept_id, names=names, action_names=actions,
                descriptor=descriptors.get(local_id),
                representative=crops.get(local_id))
        block["region_id"] = concept_id
        for element in members:
            element.region_id = concept_id

    audit = {
        "schema_version": "semantic_block_identity_attempt.v1",
        "localization": dict(getattr(perception, "last_block_localization", {}) or {}),
        "descriptors": list(descriptors.values()),
        "allowed_candidates": allowed,
        "candidates": [candidate_rows[value] for value in used_candidates],
        "raw_model_response": dict(raw_verdict),
        "raw_verdict": raw_verdict,
        "validated_mapping": {
            local_id: {
                "concept_id": str(next(
                    (block.get("region_id") for block in blocks
                     if block.get("local_id") == local_id), "")),
                "judge_choice": mapping.get(local_id, "NEW"),
                "reason": reasons.get(local_id, ""),
            }
            for local_id in descriptors
        },
        "created_concepts": created,
    }
    try:
        writer.save_block_identity_attempt(
            audit=audit, current_atlas=current_atlas,
            candidate_atlas=candidate_atlas, current_crops=crops)
    except Exception as exc:
        logger.warning("block identity artifact persistence failed: %s", exc)
    region_crops: Dict[str, bytes] = {}
    for block in blocks:
        local_id = str(block.get("local_id") or "")
        region_id = str(block.get("region_id") or "")
        payload = crops.get(local_id)
        if region_id and payload:
            region_crops[region_id] = payload
    return audit, region_crops
