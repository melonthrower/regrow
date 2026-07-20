"""Registration stage for visual observations."""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Protocol, Tuple

from gui_rewalk.src.core.graph.state_graph import StateGraph
from .. import visual_relocate as _reloc
from ..capability_discovery import discover_capabilities
from ..runtime.contracts import PerceptionUnavailable
from .identity import compute_variant_signature, signature_names
from .matching import assign_element_uids

logger = logging.getLogger(__name__)

_PAGE_IDENTITY_VERSION = "semantic_page_variant_v1"


class RegistrationHost(Protocol):
    """Engine capabilities consumed by registration orchestration."""
    app_name: str
    graph_save_path: str


def _landing_navigation_context(self) -> str:
    """Describe the semantic source/action chain for sparse landing frames."""
    transition = getattr(self, "_pending_transition", None) or {}
    source_id = str(transition.get("source_id") or "")
    lines = []
    if source_id:
        source = self._state_data.get(source_id) or {}
        lines.extend([
            f"Previous page: {str(source.get('page_name') or '(unknown)')}",
            f"Action/control that opened the current frame: "
            f"{str(transition.get('clicked_label') or '(unknown)')}",
        ])
        graph = getattr(getattr(self, "graph", None), "graph", None)
        if graph is not None and source_id in graph:
            incoming = []
            for parent, _target, data in graph.in_edges(source_id, data=True):
                label = str((data or {}).get("element_label") or "").strip()
                parent_name = str(
                    (self._state_data.get(str(parent)) or {}).get("page_name") or "")
                if label:
                    incoming.append(
                        f"The previous page itself was reached from "
                        f"{parent_name or parent} via {label}.")
            lines.extend(sorted(set(incoming))[:3])
    state_data = getattr(self, "_state_data", {}) or {}
    known_names = sorted({
        " ".join(str(data.get("page_name") or "").split())
        for data in state_data.values()
        if str(data.get("page_name") or "").strip()
    }, key=str.casefold)
    if known_names:
        lines.append(
            "Registered operable-interface names: " + "; ".join(known_names))
        lines.append(
            "If the current active interface matches one of them, reuse that "
            "name exactly. Otherwise create a concise new name that distinguishes "
            "the frontmost function.")
    return "\n".join(lines)


def _semantic_inventory_for_landing(self, shot: bytes):
    """Call the current perception contract with transition context."""
    context = _landing_navigation_context(self)
    try:
        return self.perception.semantic_inventory(
            shot, navigation_context=context)
    except TypeError as exc:
        # Small test/fixture perceptions may still implement the historical
        # one-argument method. Do not hide unrelated TypeErrors.
        if "navigation_context" not in str(exc):
            raise
        return self.perception.semantic_inventory(shot)


def _current_observation(self) -> Dict[str, Any]:
    """Return only simple live facts; no framework-owned identities."""
    return {
        "page": str(getattr(self.perception, "last_page_name", "") or ""),
        "surface": str(
            getattr(self.perception, "last_surface_kind", "") or "page"),
        "blocks": [
            {
                "role": str(block.get("role") or ""),
                "targets": list(block.get("element_names") or []),
            }
            for block in (
                getattr(self.perception, "last_semantic_blocks", []) or [])
        ],
    }


def _inherit_map_guided(self, state_id: str, reason: str) -> Tuple[str, bool]:
    """Adopt only durable identity/element data; create no new observation."""
    data = self._state_data.get(state_id) or {}
    elements = data.get("elements") or []
    if not elements:
        raise ValueError("confirmed state has no stored elements")
    page_name = str(data.get("page_name") or "")
    page_id, variant_id = self.registry.record_page_variant(
        state_id, page_name, elements=elements, namespace=self.app_name,
        persisted_page_id=str(data.get("page_id") or ""),
    )
    data["page_id"] = page_id
    data["variant_id"] = variant_id
    self._last_arrival_rset = set(self.registry.region_set_of(state_id))
    self._last_arrival_names = list(signature_names(elements))
    self._last_arrival_page_name = page_name
    self._map_guided_inherited = {"state_id": state_id, "reason": reason}
    self.review_debug.record_event(
        "map_guided_inheritance", node=state_id, reason=reason,
        elements=len(elements))
    return state_id, False


def _try_map_guided(self, shot: bytes, *, arrival_elements=None,
                    current_observation=None):
    """Return ``(registration-or-None, pregrounded-elements, names)``."""
    if (os.environ.get("GUIWALK_MAP_GUIDED_ID", "1") != "1"
            or getattr(self, "_map_guided_bypass_once", False)):
        return None, None, None
    transition = getattr(self, "_pending_transition", None)
    router = getattr(self, "router", None)
    judge = getattr(self, "page_judge", None)
    if not transition or router is None or judge is None:
        return None, None, None
    from .map_guided import confirm_arrival

    candidates = router.expected_destinations(
        str(transition.get("source_id") or ""),
        str(transition.get("clicked_label") or ""))
    self.review_debug.record_event(
        "map_guided_candidates", candidates=list(candidates),
        source=transition.get("source_id"),
        clicked_label=transition.get("clicked_label"))
    self._map_guided_preferred_state = None
    self._map_guided_force_new = False
    identity_transition = dict(transition)
    identity_transition["source_name"] = str(
        (self._state_data.get(str(transition.get("source_id") or "")) or {}).get(
            "page_name") or "")
    try:
        state_id, reason = confirm_arrival(
            self._state_data, self.registry, _reloc, candidates, shot, judge,
            self._node_descriptor, transition=identity_transition,
            current_observation=current_observation,
            fallback_candidate_ids=self._state_data.keys())
    except Exception as exc:
        logger.warning("map-guided confirmation failed closed: %s", exc)
        self.review_debug.record_event(
            "map_guided_decision", verdict="error", reason=str(exc)[:200])
        return None, None, None
    self.review_debug.record_event(
        "map_guided_decision", verdict=(state_id or "NEW"), reason=reason)
    if state_id:
        source_id = str(transition.get("source_id") or "")
        requires_fresh = bool(
            transition.get("requires_fresh_observation")
            or (transition.get("visual_changed") and state_id == source_id)
        )
        if requires_fresh:
            self.review_debug.record_event(
                "map_guided_fresh_observation_required",
                node=state_id,
                source=source_id,
                reason=("effect_verification"
                        if transition.get("requires_fresh_observation")
                        else "same_page_visual_change"),
            )
            if getattr(self.perception, "use_semantic_inventory", False):
                self._map_guided_preferred_state = state_id
                return None, arrival_elements, (
                    signature_names(arrival_elements)
                    if arrival_elements else None)
            return None, None, None
        if getattr(self.perception, "use_semantic_inventory", False):
            # Candidate identity may reuse the durable State id, never its old
            # screenshot or element set. Ordinary semantic registration below
            # persists this live observation against the matched identity.
            self._map_guided_preferred_state = state_id
            self.review_debug.record_event(
                "map_guided_fresh_identity", node=state_id, reason=reason)
            return None, arrival_elements, (
                signature_names(arrival_elements)
                if arrival_elements else None)
        try:
            return _inherit_map_guided(self, state_id, reason), None, None
        except Exception as exc:
            logger.warning("map-guided inheritance unavailable: %s", exc)
            return None, None, None

    if reason.startswith("vlm:NEW:"):
        self._map_guided_force_new = True

    # A multi-choice NEW unlocks one ordinary grounding.  Reuse it below if
    # global evidence does not recover a remote old state.
    if not reason.startswith("vlm:NEW:"):
        return None, None, None
    arrival_els = arrival_elements
    try:
        if arrival_els is not None:
            pass
        elif getattr(self.perception, "use_semantic_inventory", False):
            arrival_els = _semantic_inventory_for_landing(self, shot)
        else:
            arrival_els = self.perception.detect_and_name(shot)
    except Exception as exc:
        logger.debug("map-guided global fallback grounding failed: %s", exc)
    arrival_names = signature_names(arrival_els) if arrival_els else None
    return None, arrival_els, arrival_names


def _semantic_key(element: Any) -> Tuple[str, str, str, str]:
    """Return observation-order-independent evidence for one durable control.

    Category and widget type are deliberately excluded: both are model
    judgments that may change across identical screenshots.  They are mutable
    properties of an element, never its persistent identity.
    """
    norm = lambda value: " ".join(str(value or "").casefold().split())
    return (norm(getattr(element, "region", "")),
            norm(getattr(element, "name", "")),
            norm(getattr(element, "group", "")),
            norm(getattr(element, "state_key", "")))


def _merge_semantic_revisit(stored: Any, fresh: Any) -> None:
    """Fold fresh semantic evidence into a durable element without changing ID."""
    stable_id = getattr(stored, "id", None)
    visited = bool(getattr(stored, "visited", False))
    abnormal_reason = str(getattr(stored, "abnormal_reason", "") or "")
    abnormal_detail = str(getattr(stored, "abnormal_detail", "") or "")

    stored_category = str(getattr(stored, "category", "") or "").casefold()
    fresh_category = str(getattr(fresh, "category", "") or "").casefold()
    categories = {stored_category, fresh_category}
    if "dangerous" in categories:
        category = "dangerous"
    elif "navigation" in categories:
        # When safety is established but the model jitters between a surface
        # entry and a local value action, retain the explorable interpretation.
        category = "navigation"
    elif "shallow" in categories:
        category = "shallow"
    else:
        category = "display"

    stored.category = category
    stored.interactive = bool(
        getattr(stored, "interactive", False)
        or getattr(fresh, "interactive", False))
    stored.selected = bool(getattr(fresh, "selected", False))
    stored.enabled = getattr(fresh, "enabled", None)
    stored.action_label = str(getattr(fresh, "action_label", "") or "")
    stored.requires_permission = bool(
        getattr(fresh, "requires_permission", False))
    stored.blocked_reason = str(
        getattr(fresh, "blocked_reason", "") or "")
    stored.back = bool(getattr(fresh, "back", False))
    stored.group = str(getattr(stored, "group", "")
                       or getattr(fresh, "group", "") or "")
    stored.region = str(getattr(stored, "region", "")
                        or getattr(fresh, "region", "") or "")
    stored.region_id = str(getattr(stored, "region_id", "")
                           or getattr(fresh, "region_id", "") or "")
    if not str(getattr(stored, "el_type", "") or "").strip() \
            or str(getattr(stored, "el_type", "") or "").casefold() == "other":
        stored.el_type = getattr(fresh, "el_type", "") or stored.el_type
    stored.stateful = bool(
        getattr(stored, "stateful", False)
        or getattr(fresh, "stateful", False))
    stored.state_key = str(getattr(stored, "state_key", "")
                           or getattr(fresh, "state_key", "") or "")
    stored.state_value = str(getattr(fresh, "state_value", "")
                             or getattr(stored, "state_value", "") or "")
    stored.effect_scope = str(getattr(fresh, "effect_scope", "")
                              or getattr(stored, "effect_scope", "") or "")
    stored.reversible = getattr(fresh, "reversible", None)
    stored.risk = str(getattr(fresh, "risk", "")
                      or getattr(stored, "risk", "") or "")
    fresh_anchor = getattr(fresh, "identity_anchor", None)
    if fresh_anchor is not None:
        stored.identity_anchor = fresh_anchor

    # Scheduling and audit evidence belongs to the durable element, not to a
    # model response's transient array position.
    stored.id = stable_id
    stored.visited = visited
    stored.abnormal_reason = abnormal_reason
    stored.abnormal_detail = abnormal_detail


def _merge_semantic_revisit_elements(historical, fresh_elements):
    """Keep below-fold discoveries while refreshing the live viewport facts."""
    known = {_semantic_key(element): element for element in historical}
    fresh_keys = {_semantic_key(element) for element in fresh_elements}
    next_id = max((int(getattr(element, "id", -1))
                   for element in historical), default=-1) + 1
    merged = []
    for element in fresh_elements:
        key = _semantic_key(element)
        if key in known:
            _merge_semantic_revisit(known[key], element)
            merged.append(known[key])
        else:
            element.id = next_id
            next_id += 1
            merged.append(element)
            known[key] = element
    for element in historical:
        if (_semantic_key(element) not in fresh_keys
                and int(getattr(element, "scroll_steps", 0) or 0) > 0):
            merged.append(element)
    return merged


def _normal_page_label(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _set_registered_page_label(self, state_id: str, page_name: str) -> None:
    """Refresh a display label while preserving every framework-owned id."""
    data = self._state_data.get(state_id)
    if not data:
        return
    data["page_name"] = page_name
    if hasattr(self.registry, "_page_names"):
        self.registry._page_names[state_id] = page_name
    graph = getattr(getattr(self, "graph", None), "graph", None)
    if graph is not None and state_id in graph:
        graph.nodes[state_id]["page_name"] = page_name
    writer = getattr(self, "writer", None)
    if writer is None or not hasattr(writer, "update_node_observation"):
        return
    try:
        elements = list(data.get("elements") or [])
        writer.update_node_observation(
            state_id,
            elements=[element.to_dict() for element in elements],
            page_name=page_name,
            page_id=str(data.get("page_id") or ""),
            variant_id=str(data.get("variant_id") or state_id),
            page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=compute_variant_signature(
                data.get("observed_facts") or {}),
            observed_facts=dict(data.get("observed_facts") or {}),
            visible_capabilities=list(data.get("visible_capabilities") or []),
            node_local_functions=list(data.get("node_local_functions") or []),
            semantic_blocks=list(data.get("semantic_blocks") or []),
            perception_mode=str(data.get("perception_mode") or ""),
        )
    except Exception as exc:
        logger.warning("page-label sidecar refresh failed for %s: %s",
                       state_id, exc)


def _disambiguate_new_page_name(
        self, state_id: str, screenshot: bytes, page_name: str) -> str:
    """Resolve one new/old name collision with two full screenshots."""
    normalized = _normal_page_label(page_name)
    judge = getattr(self, "page_judge", None)
    if not normalized or judge is None or not hasattr(judge, "distinguish_names"):
        return page_name
    matches = []
    seen_variants = set()
    for known_id, data in self._state_data.items():
        if known_id == state_id \
                or _normal_page_label(data.get("page_name")) != normalized:
            continue
        variant_id = str(self.registry.variant_id_of(known_id) or known_id)
        if variant_id in seen_variants:
            continue
        seen_variants.add(variant_id)
        matches.append(known_id)
    if len(matches) != 1:
        if len(matches) > 1:
            self.review_debug.record_event(
                "page_name_collision_ambiguous", page_name=page_name,
                candidates=list(matches))
        return page_name
    known_id = matches[0]
    known_path = self.registry.known_path(known_id)
    try:
        with open(known_path, "rb") as stream:
            known_screenshot = stream.read()
    except (OSError, TypeError):
        return page_name
    affected = set(self.registry.states_for_variant(
        str(self.registry.variant_id_of(known_id) or ""))) or {known_id}
    reserved = {
        str(data.get("page_name") or "")
        for sid, data in self._state_data.items()
        if sid not in affected
        and _normal_page_label(data.get("page_name")) != normalized
    }
    resolved = judge.distinguish_names(
        known_screenshot, screenshot, shared_name=page_name,
        reserved_names=sorted(reserved, key=str.casefold))
    if not resolved:
        self.review_debug.record_event(
            "page_name_disambiguation_failed", page_name=page_name,
            candidate=known_id)
        return page_name
    known_name, current_name = resolved
    for member in affected:
        _set_registered_page_label(self, member, known_name)
    if hasattr(self.registry, "_page_names"):
        self.registry._page_names[state_id] = current_name
    self.review_debug.record_event(
        "page_name_disambiguated", candidate=known_id,
        previous_name=page_name, candidate_name=known_name,
        current_name=current_name)
    return current_name


def _register_semantic_observation(
        self: RegistrationHost, obs: Dict[str, Any], path: List[Dict[str, Any]],
        replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None,
        arrival_elements=None,
) -> Tuple[str, bool]:
    """Register bbox-free semantic inventory without invoking legacy perception."""
    shot = obs["screenshot"]
    elements = (list(arrival_elements) if arrival_elements is not None
                else _semantic_inventory_for_landing(self, shot))
    # This is the physical landing inventory.  Keep it separate from the
    # durable node ledger: revisit top-up deliberately preserves historical
    # identity, while action verification must read current state values and
    # current function visibility from this exact frame.
    self._last_live_observation_elements = list(elements or [])
    blocks = list(getattr(self.perception, "last_semantic_blocks", []) or [])
    if not elements or not blocks:
        self.review_debug.record_event(
            "perception_unavailable", mode="semantic_inventory",
            step=self._action_count, path_length=len(path))
        raise PerceptionUnavailable(
            "semantic inventory produced no trustworthy blocks/elements")
    tmp_path = self._screenshot_to_tmp(shot)
    page_name = str(getattr(self.perception, "last_page_name", "") or "").strip()
    from .block_identity import (
        resolve_semantic_blocks,
        semantic_region_set,
    )
    _identity_audit, region_crops = resolve_semantic_blocks(
        screenshot=shot, blocks=blocks, elements=elements,
        perception=self.perception, judge=self.block_identity_judge,
        region_registry=self.region_registry, writer=self.writer,
        state_data=self._state_data,
        pending_transition=getattr(self, "_pending_transition", None),
        page_name=page_name,
        candidate_state_ids=(
            self.router.expected_destinations(
                str((getattr(self, "_pending_transition", None) or {}).get(
                    "source_id") or ""),
                str((getattr(self, "_pending_transition", None) or {}).get(
                    "clicked_label") or ""))
            if getattr(self, "router", None) is not None
            and (getattr(self, "_pending_transition", None) or {}).get(
                "source_id") else []))
    arrival_names = signature_names(elements)
    surface_kind = str(
        getattr(self.perception, "last_surface_kind", "") or "page"
    ).strip()
    region_set = semantic_region_set(
        blocks, elements, surface_kind=surface_kind, page_name=page_name)
    try:
        preferred_state = str(
            getattr(self, "_map_guided_preferred_state", "") or "")
        preferred_page_id = str(
            self.registry.page_id_of(preferred_state) or ""
            if preferred_state else "")
        state_id, is_new = self.registry.register(
            shot, tmp_path, judge=self._judge_same_page,
            button_names=arrival_names, region_set=region_set,
            page_name=page_name,
            region_set_authoritative=False,
            preferred_page_id=preferred_page_id,
            preferred_state_id=preferred_state,
            force_new=bool(getattr(self, "_map_guided_force_new", False)))
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    self._last_arrival_rset = set(region_set)
    self._last_arrival_names = list(arrival_names)
    self._last_arrival_page_name = page_name
    self._last_live_observation_state_id = state_id
    for block in blocks:
        self.region_registry.mark_seen(
            str(block.get("region_id") or ""), state_id)
    real_path = self.writer.save_screenshot(state_id, shot)
    self.registry._states[state_id] = (self.registry._states[state_id][0], real_path)
    fingerprint = StateGraph.compute_visual_fingerprint(shot)
    node_local = list(getattr(self.perception, "last_node_local_functions", []) or [])

    # Semantic inventory is the element source for every viewport too.  It has
    # no bbox/template identity, so ScrollRuntime deduplicates by semantic role
    # and label while preserving the first viewport's resolved block concepts.
    if is_new and getattr(self, "_scroll_aggregate_enabled", False):
        elements = self._scroll_aggregate(obs, elements, state_id=state_id)

    data = self._state_data.setdefault(
        state_id, {"elements": [], "path": list(path),
                   "replay_hints": list(replay_hints) if replay_hints else []})
    if is_new:
        final_elements = list(elements)
        self._renumber_unique(final_elements)
        data["elements"] = final_elements
        self._bfs_queue.append(state_id)
    else:
        historical = list(data.get("elements") or [])
        final_elements = _merge_semantic_revisit_elements(
            historical, elements)
        new_evidence = (
            {_semantic_key(element) for element in final_elements}
            != {_semantic_key(element) for element in historical})
        data["elements"] = final_elements
        if new_evidence:
            for element in final_elements:
                if getattr(element, "abnormal_reason", "") == "agent_deferred":
                    element.visited = False
                    element.abnormal_reason = ""
                    element.abnormal_detail = ""
    if is_new:
        page_name = _disambiguate_new_page_name(
            self, state_id, shot, page_name)
        self.perception.last_page_name = page_name
    self.registry.set_buttons(state_id, final_elements)
    page_id, variant_id = self.registry.record_page_variant(
        state_id, page_name, elements=final_elements, namespace=self.app_name,
        persisted_page_id=preferred_page_id)
    observed_facts = self.registry.variant_facts_of(state_id)
    variant_sig = compute_variant_signature(observed_facts)
    capabilities = discover_capabilities(
        page_id=page_id, variant_id=variant_id, state_id=state_id,
        elements=final_elements)
    visible_ids = [item["capability_id"] for item in capabilities
                   if item.get("capability_id")]
    data.update({"page_name": page_name, "page_id": page_id,
                  "variant_id": variant_id,
                  "surface_kind": surface_kind,
                 "observed_facts": observed_facts,
                 "visible_capabilities": visible_ids,
                 "semantic_blocks": blocks,
                 "perception_mode": "semantic_inventory"})
    elem_dicts = [element.to_dict() for element in final_elements]
    self.graph.add_state(
        state_id=state_id, elements=(elem_dicts if is_new else []),
        screenshot_path=real_path, app_name=self.app_name,
        action_path_from_root=list(path), state_type="visual",
        visual_fingerprint=fingerprint, page_name=page_name,
        page_id=page_id, variant_id=variant_id,
        page_identity_version=_PAGE_IDENTITY_VERSION,
        variant_signature=variant_sig, observed_facts=observed_facts,
        visible_capabilities=visible_ids, semantic_blocks=blocks,
        perception_mode="semantic_inventory")
    visible_ids = self.graph.register_capability_candidates(state_id, capabilities)
    data["visible_capabilities"] = list(visible_ids)
    if is_new:
        self.writer.save_node(
            state_id=state_id, screenshot_bytes=shot, elements=elem_dicts,
            visual_fingerprint=fingerprint, som_image=None,
            action_path_from_root=list(path), node_local_functions=node_local,
            page_name=page_name, app_id=self.app_name, page_id=page_id,
            variant_id=variant_id, page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=variant_sig,
            observed_facts=observed_facts, visible_capabilities=visible_ids,
            capability_records=capabilities, semantic_blocks=blocks,
            perception_mode="semantic_inventory")
        saved_region_ids = set()
        for region_id, payload in region_crops.items():
            if self.writer.save_region_image(state_id, region_id, payload):
                saved_region_ids.add(region_id)
        for block in blocks:
            region_id = str(block.get("region_id") or "")
            if region_id and region_id not in saved_region_ids:
                logger.warning(
                    "region image missing: state=%s region_id=%s "
                    "(localization failed or out-of-bounds; no full-page fallback)",
                    state_id, region_id)
    else:
        self.writer.update_node_observation(
            state_id, elements=elem_dicts, page_name=page_name, page_id=page_id,
            variant_id=variant_id, page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=variant_sig,
            observed_facts=observed_facts, visible_capabilities=visible_ids,
            node_local_functions=node_local, semantic_blocks=blocks,
            perception_mode="semantic_inventory")
        self._persist_online_capabilities(state_id)
    logger.info("registered %s semantic state %s page=%r (%d elements, %d blocks)",
                "NEW" if is_new else "revisit", state_id, page_name,
                len(final_elements), len(blocks))
    return state_id, is_new

def register_observation(self: RegistrationHost, obs: Dict[str, Any], path: List[Dict[str, Any]],
              replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None
              ) -> Tuple[str, bool]:
    """Register the current screenshot as a state; persist artifacts if new.

    ``replay_hints`` (priority-3) is a list parallel to ``path``: for each
    CLICK action a ``{"template", "post_shot", "scroll_steps"}`` dict (None
    for SCROLL/PRESS) so a later closed-loop hard-reset replay can relocate
    each step and same-page-gate it. Stored alongside the path.
    """
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    shot = obs["screenshot"]
    semantic = bool(getattr(self.perception, "use_semantic_inventory", False))
    arrival_els = (
        _semantic_inventory_for_landing(self, shot) if semantic else None)
    fast_result, map_arrival_els, arrival_names = _try_map_guided(
        self, shot, arrival_elements=arrival_els,
        current_observation=(_current_observation(self) if semantic else None))
    if map_arrival_els is not None:
        arrival_els = map_arrival_els
    if fast_result is not None:
        return fast_result
    # Any ordinary registration supersedes an earlier one-shot inheritance
    # guard.  It must never survive into a later, unrelated target bind.
    self._map_guided_inherited = None
    if semantic:
        return _register_semantic_observation(
            self, obs, path, replay_hints=replay_hints,
            arrival_elements=arrival_els)
    # Legacy SoM/segmentation path remains isolated below.  Semantic mode must
    # return above and must not mix bbox-based identity into its contracts.
    # Use a throwaway temp file for the SSIM comparison so we don't litter
    # the screenshots dir before the stable state_id is known.
    tmp_path = self._screenshot_to_tmp(shot)

    # [2026-07-08 用户 根因C] 页身份 VLM judge 提成方法 _judge_same_page,register 与
    # identify(back 落点核对)复用同一个 —— identify 从前不带 judge, ±1 区块抖动直接
    # None -> 误判迷路 hard-reset。现在两边对称。
    _judge = self._judge_same_page

    # Ground the arrival frame for BUTTON-SET identity: a mid-scroll revisit
    # hashes differently from the registered top frame, but its buttons are a
    # subset of the page's full set, so register() can re-identify it (no new
    # node). Cheap on a pHash-matchable frame (perception reuse-hook returns
    # cached elements for free); only a genuinely-unseen frame pays a VLM call.
    if arrival_els is None and getattr(
            self.perception, "use_vlm_grounding", False):
        try:
            arrival_els = self.perception.detect_and_name(shot)
            arrival_names = signature_names(arrival_els)  # §1+§7 group-folded
        except Exception as e:
            logger.debug("arrival grounding for button-id failed (%s)", e)
    if not arrival_els:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        self.review_debug.record_event(
            "perception_unavailable", step=self._action_count,
            path_length=len(path), screenshot_bytes=len(shot or b""))
        raise PerceptionUnavailable(
            "live frame produced no trustworthy visual elements")
    self._last_live_observation_elements = list(arrival_els)
    # [2026-07-07 用户] REGION-SET IDENTITY: compute the arrival frame's region
    # structure (geometric, no VLM) and hand it to register() as the SOLE merge
    # discriminator — pHash no longer merges pHash-near/content-different siblings
    # (Privacy vs Bluetooth). Empty (touch/modal/sparse) -> legacy pHash path.
    _arrival_rset = self._arrival_region_set(obs, arrival_els)
    # [2026-07-08 用户] 合并质检 —— 区块检测 + 按钮检测【一次调用】,跑在区块分割后、
    # register(命名/身份 mint)之前。目的:让质检员在身份定死前指出"右侧 content 面板
    # 明明有却没被切出来"(稀疏面板被 <2 门槛丢 / segVLM 抖动漏切)——这是同页分裂→
    # hard-reset 的根因 B。区块有漏 -> 重分割一次、重算 rset(用修好的集定身份);框问题
    # 记入 transcript(取代命名后那次 log-only reviewer.review)。默认开, 置 GUIWALK_MERGED_QA=0
    # 回退旧行为。revert: 删本 if 块 + 恢复命名后的 reviewer.review。
    _merged_rev = None
    _merged_subject = None
    if (os.environ.get("GUIWALK_MERGED_QA", "1") != "0"
            and arrival_els
            and getattr(self.perception, "last_som_image", None) is not None):
        try:
            _merged_rev = self.reviewer.review_with_regions(
                self.perception.last_som_image, arrival_els,
                getattr(self, "_last_regions_desc", []))
            _merged_subject = self._review_subject_signature(
                arrival_els, self.perception.last_som_image)
            _rmiss = _merged_rev.get("region_missing") or []
            if _rmiss:
                # 漏了区块(多为 content)-> 强制重分割一次(清同帧缓存), 重算 rset。
                logger.info("[merged-qa] 漏区块 %s -> 重分割重算 rset",
                            [m.get("role") for m in _rmiss])
                self._seg_cache_key = None
                _rset2 = self._arrival_region_set(
                    obs, arrival_els, force_region_refresh=True)
                if _rset2 != _arrival_rset:
                    logger.info("[merged-qa] rset 修复: %s -> %s",
                                sorted(_arrival_rset), sorted(_rset2))
                    _arrival_rset = _rset2
        except Exception as _qe:
            logger.debug("merged QA failed (%s); 跳过", _qe)
    # [2026-07-07 用户 问题1] remember THIS frame's true region-set so the main
    # loop's on-page self-check (_reconcile_position) can compare it against
    # current_id's stored identity for FREE — no extra grounding.
    self._last_arrival_rset = _arrival_rset
    self._last_arrival_names = list(arrival_names or [])
    self._last_arrival_page_name = (
        getattr(self.perception, "last_page_name", "") or "").strip()
    try:
        state_id, is_new = self.registry.register(
            shot, tmp_path, judge=_judge, button_names=arrival_names,
            region_set=_arrival_rset,
            page_name=self._last_arrival_page_name)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    self._last_live_observation_state_id = state_id
    # [2026-07-07 用户 取证] on a MERGE (identity matched an EXISTING node), save the
    # EXACT frame register grounded + log its rset — so a false-match (a clean
    # Privacy frame identified as a main page) is caught RED-HANDED with the image.
    if not is_new:
        try:
            _md = os.path.join(os.path.dirname(self.graph_save_path), "_merge_shots")
            os.makedirs(_md, exist_ok=True)
            self._merge_seq = getattr(self, "_merge_seq", 0) + 1
            _mfn = os.path.join(_md, f"merge{self._merge_seq:03d}_{state_id[:8]}.png")
            with open(_mfn, "wb") as _mf:
                _mf.write(shot)
            logger.info("[merge-shot] %s matched=%s rset=%s",
                        os.path.basename(_mfn), state_id[:8], sorted(_arrival_rset))
        except Exception as _me:
            logger.debug("merge-shot save failed: %s", _me)
    real_path = self.writer.save_screenshot(state_id, shot)
    # Re-point the registry at the stable on-disk path for future SSIM checks.
    self.registry._states[state_id] = (
        self.registry._states[state_id][0], real_path
    )

    fingerprint = StateGraph.compute_visual_fingerprint(shot)
    # Per-registration accumulator. Scroll helpers refill it from every
    # grounded viewport; resetting here prevents a non-scrollable next node
    # from inheriting the previous node's local-only functions.
    self._scroll_node_local_functions = []
    if is_new:
        # node_image: bytes saved as the node's canonical screenshot (top frame
        # by default; the full-page COMPOSITE when stitching succeeds).
        node_image = shot
        stitched = None
        if self._stitch_node_image and self._scroll_aggregate_enabled:
            # STITCH PATH. Capture the scroll frames WITHOUT per-viewport naming
            # (seed the aggregate with YOLO-only top boxes — the page is named
            # once on the composite), then build the full-page node from them.
            seed = self._detect_boxes_only(shot)
            self._scroll_aggregate(
                obs, seed, state_id=state_id)  # fills frame/offset buffers
            stitched = self._build_stitched_node(shot)
        if stitched is not None:
            elements, node_image, som_for_writer = stitched
            node_local = list(self.perception.last_node_local_functions)
        else:
            # PER-VIEWPORT PATH (flag off, or stitch fell back). Identical to the
            # prior behaviour: name the top viewport, then scroll-aggregate the
            # below-the-fold rows with per-viewport naming. Reuse the arrival
            # grounding (already computed for button-id) to avoid a 2nd call.
            elements = (arrival_els if arrival_els is not None
                        else self.perception.detect_and_name(shot))
            node_local = list(self.perception.last_node_local_functions)
            # In-node scroll-aggregate: reveal below-the-fold clickable rows so
            # long-list pages (settings/clock/contacts) are explored in full,
            # not just their top viewport. Off for desktop / non-scrollable pages.
            if self._region_dedup and not getattr(self, "_is_touch", True):
                # [REGION-SCROLL CHANGE 8] region-aware: segment regions, register
                # each in the shared RegionRegistry, scroll only NEW scrollable
                # regions, and mark shared (already-seen) regions' elements
                # visited so they are not re-explored. revert: delete this branch.
                elements = self._regional_scroll_dedup(obs, elements, state_id)
                # [REGION-SCROLL CHANGE 14] persist each scrollable region's
                # stitched composite as a node artifact (full region, not just top
                # viewport) for downstream capability synth / instruction viewing.
                for _role, _png in getattr(self, "_region_composites", {}).items():
                    try:
                        self.writer.save_region_composite(state_id, _role, _png)
                    except Exception as _e:
                        logger.debug("save_region_composite(%s) failed: %s", _role, _e)
            elif self._scroll_aggregate_enabled:
                elements = self._scroll_aggregate(
                    obs, elements, state_id=state_id)
            som_for_writer = self.perception.last_som_image
        # [2026-07-07 用户A] reviewer SELF-HEAL before committing: re-ground modal
        # frames whose boxes the reviewer flags wrong (Qwen mislocation) so bad
        # coords never reach set_buttons / graph / the click path. revert: delete.
        _pre_heal_elements = elements
        _initial_review = (
            _merged_rev
            if (_merged_rev is not None
                and _merged_subject == self._review_subject_signature(
                    elements, som_for_writer))
            else None)
        elements, som_for_writer, _heal_review = self._heal_grounding_via_review(
            shot, elements, som_for_writer,
            initial_review=_initial_review)
        if self._region_dedup and elements is not _pre_heal_elements:
            elements = self._retag_healed_regions(shot, elements, state_id)
        # Re-number so every element in THIS node carries a unique, contiguous
        # id. detect_and_name numbers each frame 0..N independently, so the
        # scroll-aggregate above CONCATENATES several 0..N runs -> duplicate
        # ids within one node (contacts home had ids 2/5/11 twice). Those
        # collisions corrupt any id->element map (the frontier scheduler's, the
        # graph edge's element_id) and were the source of the mis-clicks. One
        # node, one id space — assigned once the full element set is known.
        self._renumber_unique(elements)
        # Record this node's full button universe — doubles as the coverage
        # ledger (every meaningful button to be clicked) AND the button-set
        # identity index (so a future mid-scroll viewport re-identifies here).
        self.registry.set_buttons(state_id, elements)
        # Assign visual uids from the TOP frame for the PER-VIEWPORT path (the
        # registered, identity frame). The STITCH path already assigned uids from
        # the composite (where each element's true appearance lives) inside
        # _build_stitched_node — re-hashing here on the top frame would corrupt
        # below-the-fold uids (their viewport-y shows different content on the
        # top frame), so it is skipped there.
        if stitched is None:
            assign_element_uids(shot, elements)
        # Ensure every element carries a relocation template (the non-scroll /
        # desktop path skips _scroll_aggregate, and a few crops may have been
        # rejected as unreliable -> leave None -> VLM fallback). In the stitch
        # path the template was already cropped from the right scroll frame.
        for e in elements:
            if getattr(e, "_template", None) is None:
                e._template = _reloc.save_template(shot, e.bbox_xywh)
        node_local = self._collected_node_local_functions(node_local)
        _page_name = (getattr(self.perception, "last_page_name", "") or "").strip()
        page_id, variant_id = self.registry.record_page_variant(
            state_id,
            _page_name,
            elements=elements,
            namespace=self.app_name,
        )
        observed_facts = self.registry.variant_facts_of(state_id)
        variant_sig = compute_variant_signature(observed_facts)
        capability_candidates = discover_capabilities(
            page_id=page_id,
            variant_id=variant_id,
            state_id=state_id,
            elements=elements,
            extra_functions=node_local,
        )
        visible_capability_ids = [
            item["capability_id"] for item in capability_candidates
            if item.get("capability_id")
        ]
        self._state_data[state_id] = {
            "elements": elements, "path": list(path),
            "replay_hints": list(replay_hints) if replay_hints else [],
            "page_name": _page_name,
            "page_id": page_id,
            "variant_id": variant_id,
            "observed_facts": observed_facts,
            "visible_capabilities": visible_capability_ids,
            "is_system_dialog": bool(getattr(self.perception,
                                             "last_is_system_dialog", False))}
        elem_dicts = [e.to_dict() for e in elements]
        # When stitching produced a full-page composite, make IT the node's
        # canonical image for the GRAPH + node artifact. CRITICAL for identity:
        # the registry's SSIM path (``screenshots/<id>.png`` == ``real_path``)
        # stays the TOP frame — a re-visit registers from its top frame, so SSIM
        # must compare against a top frame, NOT the tall composite (which would
        # SSIM-mismatch and re-introduce scroll-splits). So we write the
        # composite to a SEPARATE file and only point the graph/node artifact at
        # it; the registry tuple is left untouched (top-frame pHash + top-frame
        # path). Identity therefore remains the tolerant element-set/chrome-band
        # path, never the composite pixels.
        graph_shot_path = real_path
        if node_image is not shot:
            graph_shot_path = self.writer.save_fullpage(state_id, node_image)
        self.graph.add_state(
            state_id=state_id, elements=elem_dicts, screenshot_path=graph_shot_path,
            app_name=self.app_name, action_path_from_root=list(path),
            state_type="visual", visual_fingerprint=fingerprint,
            page_name=_page_name,
            page_id=page_id,
            variant_id=variant_id,
            page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=variant_sig,
            observed_facts=observed_facts,
            visible_capabilities=visible_capability_ids,
        )
        visible_capability_ids = self.graph.register_capability_candidates(
            state_id, capability_candidates)
        self._state_data[state_id]["visible_capabilities"] = list(
            visible_capability_ids)
        self.writer.save_node(
            state_id=state_id, screenshot_bytes=node_image, elements=elem_dicts,
            visual_fingerprint=fingerprint, som_image=som_for_writer,
            action_path_from_root=list(path), node_local_functions=node_local,
            page_name=_page_name,
            app_id=self.app_name,
            page_id=page_id,
            variant_id=variant_id,
            page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=variant_sig,
            observed_facts=observed_facts,
            visible_capabilities=visible_capability_ids,
            capability_records=capability_candidates,
        )
        self._bfs_queue.append(state_id)
        _pg = _page_name   # [用户] 整页 VLM 名
        logger.info("registered NEW visual state %s 页面「%s」(%d clickable, %d node-local)",
                    state_id, _pg or "?", len(elements), len(node_local))
        # [2026-07-07 用户 删除] region-identity OBSERVER(log-only)已删——region-set
        # 身份早已是 register/identify 的主判据(不再是观察阶段),观察器冗余。
        # [2026-07-08 用户] Annotation QA:合并质检已在 register 前跑过一次(区块+框),
        # 这里【复用】那次结果记档,不再二次调 VLM(保持每节点调用次数不变)。若合并质检
        # 未跑(flag 关 / 无 som / 无 arrival_els),回退到命名后单跑一次(旧行为)。
        # revert: 无条件 `_rev = self.reviewer.review(som_for_writer, elements)`。
        try:
            _rev = _heal_review or _merged_rev
            if _rev is None:
                _rev = self.reviewer.review(som_for_writer, elements)
            if not _rev.get("ok", True):
                logger.info("review[%s]: wrong=%s missing=%s duplicate=%s "
                            "region_missing=%s",
                            state_id[:8], _rev.get("wrong"),
                            [m.get("name") for m in _rev.get("missing", [])][:6],
                            _rev.get("duplicate"),
                            [m.get("role") for m in _rev.get("region_missing", [])])
            # DEBUG-agent: persist the full verdict + this node's elements
            # (unicode-safe, structured) for post-run inspection.
            self.review_debug.record_node(state_id, elements, _rev)
        except Exception as _re:
            logger.debug("annotation review failed: %s", _re)
    else:
        # [REGION-SCROLL CHANGE 3b] TOP-UP on revisit: a merge used to touch
        # nothing, so any row seen only on a later visit was lost. set_buttons
        # now UNIONs, so folding this arrival's buttons in only GROWS the ledger
        # (coverage frontier) — never shrinks it. revert: delete these 3 lines.
        node_local = list(self.perception.last_node_local_functions)
        live_data = self._state_data.setdefault(
            state_id,
            {"elements": [], "path": list(path), "replay_hints": []},
        )
        # A revisit repairs an interrupted scroll audit.  Certified shared
        # desktop regions are reused by ``_regional_scroll_dedup``; a mobile
        # page is re-scrolled only while its page scope is incomplete.
        if arrival_els:
            if self._region_dedup and not getattr(self, "_is_touch", True):
                arrival_els = self._regional_scroll_dedup(
                    obs, arrival_els, state_id)
            elif self._scroll_aggregate_enabled:
                _scope = getattr(
                    getattr(self, "graph", None), "scroll_ledger", {}
                ).get(f"state:{state_id}:page", {})
                if not _scope or _scope.get("complete") is not True:
                    arrival_els = self._scroll_aggregate(
                        obs, arrival_els, state_id=state_id)
            assign_element_uids(shot, arrival_els)
            existing = live_data.setdefault("elements", [])
            next_id = max(
                (int(getattr(element, "id", -1)) for element in existing),
                default=-1,
            ) + 1
            noninteractive_corrections = []
            for element in arrival_els:
                matches = []
                for prior in existing:
                    score = self._topup_match_score(prior, element)
                    if score is not None:
                        matches.append((score, prior))
                if matches:
                    matches.sort(key=lambda item: item[0], reverse=True)
                    prior = matches[0][1]
                    prior_uid = str(getattr(prior, "uid", "") or "")
                    prior_label = str(getattr(prior, "name", "") or "")
                    if self._merge_topup_observation(prior, element):
                        noninteractive_corrections.append((
                            str(getattr(prior, "id", "")),
                            prior_uid,
                            prior_label,
                        ))
                    continue
                element.id = next_id
                next_id += 1
                if getattr(element, "_template", None) is None:
                    element._template = _reloc.save_template(
                        shot, element.bbox_xywh)
                existing.append(element)
            # Identity/coverage is derived from the merged physical ledger,
            # never from raw revisit aliases.  Apply explicit static-display
            # corrections before re-mining capabilities so an old candidate
            # cannot be reintroduced by the same top-up transaction.
            self.registry.set_buttons(state_id, existing)
            for element_id, element_uid, element_label in (
                    noninteractive_corrections):
                self.graph.reclassify_element_noninteractive(
                    state_id,
                    element_id=element_id,
                    element_uid=element_uid,
                    element_label=element_label,
                )
        node_local = self._collected_node_local_functions(node_local)
        _page_name = str(
            live_data.get("page_name")
            or getattr(self.perception, "last_page_name", "")
            or ""
        ).strip()
        final_elements = live_data.get("elements") or arrival_els or []
        page_id, variant_id = self.registry.record_page_variant(
            state_id,
            _page_name,
            elements=final_elements,
            namespace=self.app_name,
        )
        observed_facts = self.registry.variant_facts_of(state_id)
        variant_sig = compute_variant_signature(observed_facts)
        capability_candidates = discover_capabilities(
            page_id=page_id,
            variant_id=variant_id,
            state_id=state_id,
            elements=live_data.get("elements") or arrival_els or [],
            extra_functions=node_local,
        )
        newly_visible_capability_ids = [
            item["capability_id"] for item in capability_candidates
            if item.get("capability_id")
        ]
        visible_capability_ids = list(
            live_data.get("visible_capabilities") or [])
        for capability_id in newly_visible_capability_ids:
            if capability_id not in visible_capability_ids:
                visible_capability_ids.append(capability_id)
        live_data.update({
            "page_name": _page_name,
            "page_id": page_id,
            "variant_id": variant_id,
            "observed_facts": observed_facts,
            "visible_capabilities": visible_capability_ids,
        })
        self.graph.add_state(
            state_id=state_id, elements=[], screenshot_path=real_path,
            app_name=self.app_name, state_type="visual", visual_fingerprint=fingerprint,
            page_name=_page_name,
            page_id=page_id,
            variant_id=variant_id,
            page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=variant_sig,
            observed_facts=observed_facts,
            visible_capabilities=visible_capability_ids,
        )
        visible_capability_ids = self.graph.register_capability_candidates(
            state_id, capability_candidates)
        live_data["visible_capabilities"] = list(visible_capability_ids)
        self.writer.update_node_observation(
            state_id,
            elements=[
                element.to_dict()
                for element in (live_data.get("elements") or [])],
            page_name=_page_name,
            page_id=page_id,
            variant_id=variant_id,
            page_identity_version=_PAGE_IDENTITY_VERSION,
            variant_signature=variant_sig,
            observed_facts=observed_facts,
            visible_capabilities=visible_capability_ids,
            node_local_functions=node_local,
        )
        self._persist_online_capabilities(state_id)
    return state_id, is_new
