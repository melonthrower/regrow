"""Landing registration, verification result commit, and graph transition."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

from .contracts import (
    AttemptContext, PerceptionUnavailable, RunCursor, StageDirective,
    TraversalRuntimeHost,
)

logger = logging.getLogger(__name__)


def _element_id_text(value) -> str:
    """Stringify an element id without treating numeric zero as missing."""
    return "" if value is None else str(value)


def _change_evidence_from_hash(unchanged, *, same_node: bool):
    """Normalize Python/numpy boolean hash results into landing evidence."""
    if unchanged is None:
        return None
    if bool(unchanged):
        evidence = {
            "verdict": "no_effect",
            "note": "before/after perceptual hashes are identical",
        }
    elif same_node:
        evidence = {
            "verdict": "transitioned_consistent",
            "note": "visible local change retained the same state identity",
        }
    else:
        evidence = {
            "verdict": "transitioned_consistent",
            "note": "landing resolved to a different state identity",
        }
    evidence["same_node"] = bool(same_node)
    return evidence

@dataclass
class LandingRegistration:
    state_id: str
    is_new: bool
    observation_fresh: bool = True
    live_elements: Optional[List[object]] = None

@dataclass
class LandingCommitContext:
    source_id: str
    target_id: str
    element: object
    is_seed: bool
    click_effect: Optional[Dict[str, object]]
    verify_effect: bool
    ledger_action: Dict[str, object]
    event_index: int
    is_stateful: bool
    is_restore: bool
    mutation_id: str
    before_value: str
    after_value: str
    edge_label: str
    source_path: List[Dict[str, object]]
    source_hints: List[Optional[Dict[str, object]]]
    source_observation: Dict[str, object]
    new_path: List[Dict[str, object]]
    new_hints: List[Optional[Dict[str, object]]]
    observation: Dict[str, object]
    explore_local_functions: bool = True
    transient_inverse: object = None
    targeted: bool = True

@dataclass
class CommittedLanding:
    state_id: str
    path: List[Dict[str, object]]
    replay_hints: List[Optional[Dict[str, object]]]
    observation: Dict[str, object]


def _state_value_from_elements(elements, state_key: str) -> str:
    """Read one state axis from this observation, never from node history."""
    wanted = " ".join(str(state_key or "").casefold().split())
    for element in elements or []:
        key = " ".join(str(getattr(element, "state_key", "") or "")
                       .casefold().split())
        if wanted and key == wanted:
            return str(getattr(element, "state_value", "") or "unknown")
    return "unknown"


def _stateful_function_delta(host, source_id: str, target_id: str,
                             state_key: str, *, target_elements=None):
    """Compare reusable function descriptions while ignoring one state axis."""
    wanted = " ".join(str(state_key or "").casefold().split())

    def _key(element):
        element_state_key = " ".join(str(
            getattr(element, "state_key", "") or "").casefold().split())
        if wanted and element_state_key == wanted:
            return None
        if not getattr(element, "interactive", False):
            return None
        if getattr(element, "enabled", True) is False:
            return None
        norm = lambda value: " ".join(str(value or "").casefold().split())
        return (
            norm(getattr(element, "region", "")),
            norm(getattr(element, "name", "")),
            norm(getattr(element, "category", "")),
            norm(getattr(element, "el_type", "")),
        )

    source_elements = list(
        (host._state_data.get(source_id) or {}).get("elements", []) or [])
    target_elements = list(
        target_elements
        if target_elements is not None
        else (host._state_data.get(target_id) or {}).get("elements", []) or [])
    source_set = {key for element in source_elements
                  if (key := _key(element)) is not None}
    target_set = {key for element in target_elements
                  if (key := _key(element)) is not None}
    inverse = next((
        element for element in target_elements
        if " ".join(str(getattr(element, "state_key", "") or "")
                    .casefold().split()) == wanted
        and getattr(element, "interactive", False)
        and getattr(element, "enabled", True) is not False
    ), None)
    added = sorted(" | ".join(key) for key in target_set - source_set)
    removed = sorted(" | ".join(key) for key in source_set - target_set)
    return bool(added or removed), added, removed, inverse


def _clear_stale_inherited_marker(host, current_id: str) -> None:
    """Keep the one-shot guard only while its inherited state is current."""
    marker = getattr(host, "_map_guided_inherited", None)
    if isinstance(marker, dict) and marker.get("state_id") != current_id:
        host._map_guided_inherited = None


def _return_probe_policy(host, *, is_new: bool, source_id: str,
                         target_id: str, element, action, pre_actions,
                         is_stateful: bool, is_restore: bool):
    """Choose immediate verification only for ordinary reversible navigation."""
    if not getattr(host, "_proactive_return_verification", False):
        return False, "disabled"
    if not is_new or source_id == target_id:
        return False, "not_new_transition"
    source_page_id = str(
        (host._state_data.get(source_id) or {}).get("page_id") or "")
    target_page_id = str(
        (host._state_data.get(target_id) or {}).get("page_id") or "")
    source_surface = str(
        (host._state_data.get(source_id) or {}).get("surface_kind") or "page"
    ).strip().casefold()
    target_surface = str(
        (host._state_data.get(target_id) or {}).get("surface_kind") or "page"
    ).strip().casefold()
    if (source_page_id and source_page_id == target_page_id
            and source_surface == target_surface):
        # A new State/Variant is not necessarily a new Page. Transient banners,
        # filters, selection, and local content changes must never trigger an
        # automatic Back/swipe merely because registration created a new node.
        # A page-to-popup/dialog transition remains independently verifiable
        # even when the overlay deliberately inherits its host page identity.
        return False, "same_page_variant"
    if is_stateful or is_restore:
        return False, "stateful_transaction"
    action_type = str((action or {}).get("action_type") or "").upper()
    if action_type != "CLICK":
        return False, "non_click_action"
    unsafe_pre_actions = {
        "TYPE", "HOTKEY", "SET_SLIDER", "DRAG", "LONG_PRESS",
        "SELECT", "CHECK", "UNCHECK",
    }
    if any(str((item or {}).get("action_type") or "").upper()
           in unsafe_pre_actions for item in (pre_actions or [])):
        return False, "stateful_pre_action"
    risk = str(getattr(element, "risk", "") or "").strip().lower()
    if risk in {"medium", "high", "dangerous", "critical"}:
        return False, "risky_control"
    is_data_control = getattr(host, "_is_data_control", None)
    if callable(is_data_control) and is_data_control(element):
        return False, "form_control"
    return True, "ordinary_navigation"


def _return_choice_candidates(host, target_id: str):
    """Bound the VLM to safe current-page controls and retain object identity."""
    choices = []
    is_data_control = getattr(host, "_is_data_control", None)
    for element in (host._state_data.get(target_id) or {}).get("elements", []):
        category = str(getattr(element, "category", "") or "").casefold()
        if not getattr(element, "interactive", False):
            continue
        if getattr(element, "enabled", True) is False:
            continue
        if getattr(element, "requires_permission", False):
            continue
        if category in {"dangerous", "shallow", "display"}:
            continue
        if callable(is_data_control) and is_data_control(element):
            continue
        choice_id = f"c{len(choices)}"
        choices.append(({
            "choice_id": choice_id,
            "element_id": _element_id_text(getattr(element, "id", None)),
            "name": str(getattr(element, "name", "") or ""),
            "type": str(getattr(element, "el_type", "") or ""),
            "category": category,
            "region": str(getattr(element, "region", "") or ""),
            "back": bool(getattr(element, "back", False)),
            "selected": bool(getattr(element, "selected", False)),
        }, element))
    return choices


def register_landing(host: TraversalRuntimeHost, observation, path, replay_hints,
                     transition=None):
    """Register with one-call post-click context and never leak that context."""
    sentinel = object()
    prior = getattr(host, "_pending_transition", sentinel)
    if transition is not None:
        host._pending_transition = dict(transition)
    else:
        try:
            delattr(host, "_pending_transition")
        except AttributeError:
            pass
    host._last_live_observation_elements = None
    host._last_live_observation_state_id = None
    try:
        state_id, is_new = host._register(observation, path, replay_hints)
    finally:
        if prior is sentinel:
            try:
                delattr(host, "_pending_transition")
            except AttributeError:
                pass
        else:
            host._pending_transition = prior
    inherited = getattr(host, "_map_guided_inherited", None)
    observation_fresh = not (
        isinstance(inherited, dict)
        and str(inherited.get("state_id") or "") == str(state_id or "")
    )
    live_elements = (list(getattr(
        host, "_last_live_observation_elements", None) or [])
        if observation_fresh else None)
    return LandingRegistration(
        state_id, is_new, observation_fresh, live_elements)


def _refresh_verified_return_landing(host, observation, target_id):
    """Refresh live registration after Router restored a probed target."""
    target = host._state_data.get(str(target_id)) or {}
    path = list(target.get("path") or [])
    hints = list(target.get("replay_hints") or [])
    try:
        state_id, _is_new = host._register(observation, path, hints)
    except PerceptionUnavailable:
        # Router already verified the live target.  Drop stale registration
        # evidence so the next reconcile cannot overwrite it with the earlier
        # return landing merely because this refresh failed.
        host._last_arrival_rset = set()
        host._last_arrival_names = []
        host._last_arrival_page_name = ""
        return str(target_id), path, hints
    actual = host._state_data.get(str(state_id)) or {}
    return (
        str(state_id),
        list(actual.get("path") or path),
        list(actual.get("replay_hints") or hints),
    )


def _known_return_failure_landing(host, result, target_id):
    """Keep traversing from a known actual landing after probe recovery fails."""
    landed_id = str(result.landed_id or "")
    if landed_id not in host._state_data:
        return None
    if not result.action_dispatched and landed_id != str(target_id):
        return None
    landed = host._state_data[landed_id]
    if landed_id != str(target_id):
        host._route_blocked_targets.add(str(target_id))
    return (
        landed_id,
        list(landed.get("path") or []),
        list(landed.get("replay_hints") or []),
    )

def commit_landing(host: TraversalRuntimeHost, context: LandingCommitContext):
    current_id = context.source_id
    new_id = context.target_id
    elem = context.element
    is_seed = context.is_seed
    _ce = context.click_effect
    _verify_effect = context.verify_effect
    _ledger_action = context.ledger_action
    _event_index = context.event_index
    _is_stateful_action = context.is_stateful
    _is_state_restore = context.is_restore
    _mutation_id = context.mutation_id
    _stateful_before_value = context.before_value
    _stateful_after_value = context.after_value
    edge_label = context.edge_label
    source_path = context.source_path
    source_hints = context.source_hints
    source_obs = context.source_observation
    new_path = context.new_path
    new_hints = context.new_hints
    obs = context.observation

    if context.targeted:
        host._commit_explored(current_id, elem, is_seed)
    _effect_verdict = (_ce or {}).get("verdict", "")
    _landing_verified = bool(
        _verify_effect
        and _effect_verdict == "transitioned_consistent"
    )
    _target_page = str((host._state_data.get(new_id) or {}).get(
        "page_name", "") or "")
    host.graph.add_transition(
        src=current_id, dst=new_id, action=_ledger_action,
        element_id=(str(elem.id) if context.targeted else ""),
        element_label=(str(elem.name or edge_label)
                       if context.targeted else ""),
        semantic_description=edge_label,
        region=(getattr(elem, "region", "") or ""
                if context.targeted else ""),
        effect_verdict=_effect_verdict,
        effect_note=(_ce or {}).get("note", ""),
        landing_verified=_landing_verified,
        target_page_name=_target_page,
        event_index=_event_index,
        transition_kind=("stateful_surface"
                         if _is_stateful_action else ""),
    )
    host._persist_online_capabilities(current_id)
    if _is_stateful_action:
        host._stateful_inflight = None
        if _is_state_restore:
            logger.info("stateful mutation %s restored: %s=%s",
                        _mutation_id, elem.state_key,
                        _stateful_after_value or "unknown")
            host._active_state_mutation = None
        else:
            host._stateful_probe_count += 1
            host._stateful_probe_sources.add(
                (current_id, elem.state_key, _stateful_before_value))
            host._active_state_mutation = {
                "mutation_id": _mutation_id,
                "source_state": current_id,
                "mutated_state": new_id,
                "state_key": elem.state_key,
                "before_value": _stateful_before_value,
                "after_value": _stateful_after_value or "unknown",
                "explore_local_functions": bool(
                    context.explore_local_functions),
                "inverse_element": context.transient_inverse,
            }
            logger.info("stateful mutation %s active: %s %s->%s; "
                        "explore gated local functions before restore",
                        _mutation_id, elem.state_key, _stateful_before_value,
                        _stateful_after_value or "unknown")
    if host.review_debug.enabled:
        _prev = host._classify_edge_consistency(
            host._edge_dsts, current_id, edge_label, new_id)
        if _prev is not None:
            host.review_debug.record_event(
                "nondeterministic_edge", node=current_id, elem=edge_label,
                prior_dst=_prev, now_dst=new_id)
    if new_id == current_id:
        logger.debug("same-state no-op on '%s'", elem.name)
        current_path = list(source_path)
        current_hints = list(source_hints)
        # State-changing same-page actions still have a new physical frame.
        # Reusing the source observation here made the next step operate on a
        # stale screenshot even after the action was verified.
        current_obs = obs
    else:
        current_id, current_path, current_hints = (
            new_id, list(new_path), list(new_hints))
        current_obs = obs
    host._maybe_save()
    return CommittedLanding(current_id, current_path, current_hints, current_obs)


@dataclass
class LandingOutcome:
    directive: StageDirective
    cursor: RunCursor

def process_landing(host: TraversalRuntimeHost, cursor: RunCursor,
                    attempt: AttemptContext) -> LandingOutcome:
    """Register, verify, quarantine or commit one executed landing."""
    plan = attempt.candidate
    elem = plan.element
    current_id = cursor.state_id
    current_path = list(cursor.path)
    current_hints = list(cursor.replay_hints)
    current_obs = cursor.observation
    obs = attempt.observation
    action = attempt.action
    pre_actions = attempt.pre_actions
    _before_shot = attempt.before_shot
    _verify_effect = attempt.verify_effect
    _attempt_label = attempt.attempt_label
    _ledger_action = attempt.ledger_action
    _event_index = attempt.event_index
    _update_event = attempt.update_event
    is_seed = plan.is_seed
    _is_stateful_action = plan.is_stateful
    _is_state_restore = plan.is_restore
    _active_mutation = plan.active_mutation
    _mutation_id = plan.mutation_id
    _stateful_evidence = dict(plan.stateful_evidence)
    _stateful_before_value = str(
        _stateful_evidence.get("before_value")
        or getattr(elem, "state_value", "") or "unknown"
    ).strip().lower()
    pre_click_id = plan.pre_click_id

    def done(directive):
        _clear_stale_inherited_marker(host, current_id)
        return LandingOutcome(directive, RunCursor(
            current_id, current_obs, list(current_path),
            list(current_hints), cursor.off_app_streak,
        ))

    click_hint = {
        "template": getattr(elem, "_template", None),
        "post_shot": obs.get("screenshot"),
        "scroll_steps": int(getattr(elem, "scroll_steps", 0)),
        "name": (getattr(elem, "name", "") or ""),
    }
    new_path = current_path + pre_actions + [action]
    new_hints = (list(current_hints)
                 + [None] * len(pre_actions) + [click_hint])
    _after_shot = obs.get("screenshot")
    _phash_distance = None
    _visual_unchanged = None
    if (_verify_effect or host.review_debug.enabled) \
            and _before_shot and _after_shot:
        try:
            _phash_distance = int(
                host._frame_phash(_before_shot)
                - host._frame_phash(_after_shot))
            _visual_unchanged = _phash_distance == 0
        except Exception:
            _visual_unchanged = None
    try:
        landing = register_landing(
            host, obs, new_path, new_hints,
            transition={"source_id": current_id,
                        "clicked_label": str(getattr(elem, "name", "") or ""),
                        "requires_fresh_observation": bool(
                            _is_stateful_action or _is_state_restore),
                        "visual_changed": _visual_unchanged is False,
                        "effect_verification": bool(_verify_effect)},
        )
        new_id, is_new = landing.state_id, landing.is_new
    except PerceptionUnavailable as exc:
        logger.error(
            "post-click perception unavailable for '%s'; preserving "
            "last good graph and leaving candidate pending: %s",
            elem.name, exc)
        host.review_debug.record_event(
            "post_click_perception_unavailable",
            node=current_id, elem=elem.name, step=host._action_count)
        _update_event(
            outcome="perception_failed",
            detail=str(exc),
        )
        host.graph.stop_reason = "perception_unavailable"
        return done(StageDirective.STOP)
    _stateful_after_value = ""
    _stateful_function_changed = True
    _stateful_added_functions = []
    _stateful_removed_functions = []
    _stateful_inverse = None
    if _is_stateful_action:
        _stateful_after_value = _state_value_from_elements(
            landing.live_elements, elem.state_key)
        _stateful_evidence = {
            **_stateful_evidence,
            "after_value": _stateful_after_value,
            "registered_target": new_id,
            "fresh_post_action_observation": landing.observation_fresh,
            "post_action_phash_distance": _phash_distance,
        }
        _update_event(evidence=_stateful_evidence)
    elif _event_index is not None:
        _update_event(evidence={
            "fresh_post_action_observation": landing.observation_fresh,
            "post_action_phash_distance": _phash_distance,
        })
    edge_label = _attempt_label
    if pre_click_id is not None and pre_click_id != current_id:
        _update_event(
            target=new_id,
            outcome="quarantined_source_mismatch",
            detail=(f"believed source {current_id}; actual pre-click "
                    f"state {pre_click_id}"),
            evidence={"actual_pre_click": pre_click_id},
        )
        host.review_debug.record_event(
            "quarantine_edge", elem=edge_label, believed=current_id,
            actual_pre_click=pre_click_id, dst=new_id)
        logger.warning(
            "QUARANTINE edge '%s': pre-click frame was state %s, not the "
            "believed current %s (stranded after a loose backtrack "
            "arrival) — dropping mis-attributed %s->%s transition; "
            "resyncing to actual state",
            edge_label, pre_click_id, current_id, current_id, new_id)
        if (_is_stateful_action
                and host._verified_state_value_changed(
                    _stateful_before_value, _stateful_after_value)):
            host._active_state_mutation = {
                "mutation_id": _mutation_id,
                "source_state": current_id,
                "mutated_state": new_id,
                "state_key": elem.state_key,
                "before_value": _stateful_before_value,
                "after_value": _stateful_after_value or "unknown",
            }
            host._stateful_inflight = None
            host.graph.stop_reason = "state_restore_failed"
            logger.error("stateful click source was mismatched; physical "
                         "state may be mutated, stopping fail-closed")
            return done(StageDirective.STOP)
        if _is_stateful_action:
            host._stateful_inflight = None
            host._record_abnormal_button(
                current_id, elem, "stateful_source_mismatch",
                "pre-click source identity mismatched and no structured "
                "state-value change was observed",
                action=action)
        landed = host._state_data.get(new_id)
        if landed is not None:
            current_id = new_id
            current_path = list(landed.get("path", new_path))
            current_hints = list(landed.get("replay_hints", []) or new_hints)
        else:
            current_id, current_path, current_hints = new_id, new_path, new_hints
        host._maybe_save()
        return done(StageDirective.CONTINUE)
    _ce = None
    if _visual_unchanged is not None:
        _ce = _change_evidence_from_hash(
            _visual_unchanged, same_node=bool(new_id == current_id))
    elif (_verify_effect or host.review_debug.enabled) \
            and _before_shot and _after_shot:
        _ce = {"verdict": "uncertain",
               "note": "perceptual hash unavailable",
               "same_node": bool(new_id == current_id)}
    _equivalent_stateful_no_effect = False
    if (_is_stateful_action
            and (_ce or {}).get("verdict") != "blocked"):
        _before_value = _stateful_before_value
        _after_value = (_stateful_after_value or "unknown").strip().lower()
        _known_values = {"off", "on"}
        if _before_value in _known_values and _after_value in _known_values:
            if _before_value == _after_value:
                if not landing.observation_fresh:
                    _ce = {
                        "verdict": "uncertain",
                        "note": (
                            "stateful result reused historical structure; "
                            "fresh post-action facts are required"),
                    }
                elif _visual_unchanged is False:
                    _ce = {
                        "verdict": "uncertain",
                        "note": (
                            "live pixels changed but fresh structured state "
                            "did not; refusing to overwrite live evidence"),
                    }
                else:
                    _equivalent_stateful_no_effect = \
                        host._stateful_landing_equivalent(
                            current_id,
                            new_id,
                            state_key=elem.state_key,
                            before_value=_before_value,
                            after_value=_after_value,
                        )
                if _equivalent_stateful_no_effect:
                    _ce = {
                        "verdict": "no_effect",
                        "note": (
                            "fresh pixels, structured state, and semantic "
                            "page facts did not change"),
                    }
                elif (_ce or {}).get("verdict") not in {"uncertain"}:
                    _ce = {
                        "verdict": "transitioned_inconsistent",
                        "note": (
                            "state value did not change but landing page "
                            "or structured facts differ"),
                    }
            else:
                _ce = {
                    "verdict": "transitioned_consistent",
                    "note": (f"structured state changed {_before_value}"
                             f"->{_after_value}"),
                }
        elif not landing.observation_fresh:
            _ce = {
                "verdict": "uncertain",
                "note": "stateful result lacks fresh structured state facts",
            }
        if _is_state_restore:
            _expected_restore = str(
                (_active_mutation or {}).get("before_value") or "unknown"
            ).strip().lower()
            if (_expected_restore in _known_values
                    and _after_value in _known_values
                    and _after_value != _expected_restore):
                _ce = {
                    "verdict": "transitioned_inconsistent",
                    "note": (f"restore expected {_expected_restore}, "
                             f"landed {_after_value}"),
                }
    if (_is_stateful_action and not _is_state_restore
            and landing.observation_fresh
            and host._verified_state_value_changed(
                _stateful_before_value, _stateful_after_value)):
        (_stateful_function_changed,
         _stateful_added_functions,
         _stateful_removed_functions,
         _stateful_inverse) = _stateful_function_delta(
            host, current_id, new_id, elem.state_key,
            target_elements=landing.live_elements)
        _stateful_evidence.update({
            "functional_delta": _stateful_function_changed,
            "added_functions": _stateful_added_functions,
            "removed_functions": _stateful_removed_functions,
        })
        _update_event(evidence=_stateful_evidence)

    # A reversible value change that exposes no new function is transaction
    # evidence, not a durable Page@Variant.  Preserve its fresh inverse
    # selector, compact the uncommitted observation, then restore from the
    # current live frame on the next scheduler turn.
    if ((_ce or {}).get("verdict") == "transitioned_consistent"
            and _is_stateful_action and not _is_state_restore
            and not _stateful_function_changed
            and _stateful_inverse is not None
            and is_new and new_id != current_id
            and host._discard_uncommitted_equivalent_state(
                new_id,
                current_id,
                reason="transient state change exposed no new functions",
            )):
        new_id = current_id
        is_new = False
        _stateful_evidence.update({
            "registered_target": current_id,
            "transient_observation_compacted": True,
        })
        _update_event(evidence=_stateful_evidence)
    if _ce is not None:
        _shots = None
        if _ce["verdict"] in {"no_effect", "transitioned_inconsistent"}:
            host._click_shot_seq = getattr(host, "_click_shot_seq", 0) + 1
            _shots = host.review_debug.save_click_shots(
                f"{str(current_id)[:8]}_{edge_label}_{host._click_shot_seq}",
                _before_shot, _after_shot)
        host.review_debug.record_event(
            "click_effect", node=current_id, elem=edge_label,
            dst=new_id, verdict=_ce["verdict"], note=_ce.get("note", ""),
            step=host._action_count, shots=_shots)
    if _verify_effect and (
            _ce is None
            or _ce.get("verdict") in (
                "no_effect", "blocked",
                "transitioned_inconsistent", "uncertain")
        ):
        verdict = (_ce or {}).get("verdict", "uncertain")
        if verdict == "blocked":
            source_page = str(
                (host._state_data.get(current_id) or {}).get(
                    "page_id") or "")
            target_page = str(
                (host._state_data.get(new_id) or {}).get(
                    "page_id") or "")
            if _is_state_restore or not source_page \
                    or source_page != target_page:
                verdict = "transitioned_inconsistent"
                _ce = {
                    "verdict": verdict,
                    "note": (
                        "blocked verdict rejected because the landing "
                        "was a restore or not the same semantic page"),
                }
            else:
                terminal_evidence = dict(
                    _stateful_evidence if _is_stateful_action else {})
                terminal_evidence.update({
                    "terminal_landing": True,
                    "terminal_reason": "blocked",
                    "mutation_observed": False,
                })
                _update_event(
                    target=new_id,
                    outcome="blocked",
                    detail=(_ce or {}).get(
                        "note", "explicit environment block"),
                    landing_verified=True,
                    evidence=terminal_evidence,
                )
                host._record_abnormal_button(
                    current_id,
                    elem,
                    "blocked",
                    (_ce or {}).get(
                        "note", "explicit environment block"),
                    action=_ledger_action,
                )
                if _is_stateful_action:
                    host._stateful_inflight = None
                if new_id != current_id:
                    landed = host._state_data.get(new_id)
                    current_id = new_id
                    current_path = list(
                        (landed or {}).get("path", new_path))
                    current_hints = list((landed or {}).get(
                        "replay_hints", new_hints) or new_hints)
                    current_obs = obs
                host._maybe_save()
                return done(StageDirective.CONTINUE)
        _stateful_value_changed = (
            _is_stateful_action
            and host._verified_state_value_changed(
                _stateful_before_value, _stateful_after_value)
        )
        _discard_rejected_provisional = (
            is_new and new_id != current_id
            and verdict in {"no_effect", "uncertain"}
            and not _stateful_value_changed
        )
        if (_discard_rejected_provisional
                and host._discard_uncommitted_equivalent_state(
                    new_id,
                    current_id,
                    reason=("stateful no-effect preserved page and facts"
                            if verdict == "no_effect"
                            else "conflicting live/structured effect evidence"),
                )):
            new_id = current_id
            is_new = False
            _stateful_evidence.update({
                "registered_target": current_id,
                "equivalent_provisional_state_discarded": True,
            })
            # The graph node remains canonical, but the runtime frame must stay
            # live so a retry rebinds against what is physically on screen.
            current_obs = obs
        _update_event(
            target=new_id,
            outcome=verdict,
            detail=(_ce or {}).get("note", "verification unavailable"),
            landing_verified=False,
            evidence=(_stateful_evidence
                      if _is_stateful_action else {}),
        )
        logger.error("QUARANTINE navigation click '%s': %s (%s)",
                     edge_label, verdict, (_ce or {}).get("note", ""))
        host._record_click_failure(current_id, elem, verdict)
        if verdict == "transitioned_inconsistent":
            host._quarantined_edges.add((current_id, new_id))
            recovered_obs = obs
            recovered_ok = False
            if host.router is not None:
                try:
                    recovered = host.router.route_to(
                        obs, new_id, current_id)
                    if hasattr(recovered, "arrived"):
                        recovered_ok = recovered.arrived
                        recovered_obs = recovered.observation
                    else:
                        recovered_ok, recovered_obs = recovered
                except Exception as ex:
                    logger.warning(
                        "quarantine recovery from %s to %s failed: %s",
                        new_id, current_id, ex)
            recovered_id = (
                host._router_identify(recovered_obs)
                if recovered_ok and recovered_obs is not None
                else None
            )
            if is_new and new_id != current_id:
                host._discard_uncommitted_equivalent_state(
                    new_id,
                    current_id,
                    reason="rejected inconsistent landing",
                )
            if not recovered_ok or recovered_id != current_id:
                logger.error(
                    "failed to restore source page %s after inconsistent "
                    "landing on %s",
                    current_id[:8], new_id[:8])
                host.graph.stop_reason = "state_restore_failed"
                host.graph.save(host.graph_save_path)
                return done(StageDirective.STOP)
            current_obs = recovered_obs
            host._maybe_save()
            return done(StageDirective.CONTINUE)
        if (verdict == "no_effect"
                and not _is_stateful_action
                and new_id != current_id
                and not is_new):
            landed = host._state_data.get(new_id)
            if isinstance(landed, dict):
                source_id = current_id
                current_id = new_id
                current_path = list(landed.get("path") or [])
                current_hints = list(landed.get("replay_hints") or [])
                current_obs = obs
                host.review_debug.record_event(
                    "no_effect_cursor_resync",
                    source_state=source_id,
                    observed_state=new_id,
                )
                logger.info(
                    "resynced cursor from %s to known observed state %s "
                    "after rejected no-effect click",
                    source_id[:8], new_id[:8])
        if _is_stateful_action:
            host._stateful_inflight = None
            if (not _is_state_restore
                    and host._verified_state_value_changed(
                        _stateful_before_value, _stateful_after_value)):
                host._active_state_mutation = {
                    "mutation_id": _mutation_id,
                    "source_state": current_id,
                    "mutated_state": new_id,
                    "state_key": elem.state_key,
                    "before_value": _stateful_before_value,
                    "after_value": _stateful_after_value or "unknown",
                }
        host._maybe_save()
        return done(StageDirective.CONTINUE)
    source_id = current_id
    committed = commit_landing(host, LandingCommitContext(
        source_id=current_id, target_id=new_id, element=elem,
        is_seed=is_seed, click_effect=_ce, verify_effect=_verify_effect,
        ledger_action=_ledger_action,
        event_index=_event_index, is_stateful=_is_stateful_action,
        is_restore=_is_state_restore, mutation_id=_mutation_id,
        before_value=_stateful_before_value,
        after_value=_stateful_after_value, edge_label=edge_label,
        source_path=current_path, source_hints=current_hints,
        source_observation=current_obs,
        new_path=new_path, new_hints=new_hints, observation=obs,
        explore_local_functions=_stateful_function_changed,
        transient_inverse=_stateful_inverse,
        targeted=plan.targeted,
    ))
    current_id = committed.state_id
    current_path = committed.path
    current_hints = committed.replay_hints
    current_obs = committed.observation
    note_arrival = getattr(getattr(host, "router", None), "note_arrival", None)
    if new_id != source_id and callable(note_arrival):
        note_arrival(new_id, source_id)
    if is_new and new_id != source_id:
        blocked_targets = getattr(host, "_route_blocked_targets", None)
        if blocked_targets is not None:
            blocked_targets.clear()
    probe_now, probe_reason = _return_probe_policy(
        host, is_new=is_new, source_id=source_id, target_id=new_id,
        element=elem, action=action, pre_actions=pre_actions,
        is_stateful=_is_stateful_action, is_restore=_is_state_restore,
    )
    if not probe_now:
        if getattr(host, "_proactive_return_verification", False) \
                and is_new and new_id != source_id:
            host._return_probe_status[(source_id, new_id)] = {
                "status": "deferred", "reason": probe_reason,
            }
            host.review_debug.record_event(
                "return_probe_deferred", source=source_id, target=new_id,
                reason=probe_reason)
        return done(StageDirective.CONTINUE)
    bounded = _return_choice_candidates(host, new_id)
    payloads = [payload for payload, _element in bounded]
    by_choice = {payload["choice_id"]: element
                 for payload, element in bounded}
    judge = getattr(host, "page_judge", None)
    source_shot = _before_shot or (
        (source_obs or {}).get("screenshot")
        if isinstance(source_obs, dict) else None)
    target_shot = ((current_obs or {}).get("screenshot")
                   if isinstance(current_obs, dict) else None)
    if judge is None or not hasattr(judge, "choose_return"):
        decision = {
            "decision": "DEFER", "action": {}, "choice_id": "",
            "reason": "return-path judge unavailable",
        }
    else:
        decision = judge.choose_return(
            source_shot, target_shot,
            source_name=str((host._state_data.get(source_id) or {}).get(
                "page_name") or ""),
            target_name=str((host._state_data.get(new_id) or {}).get(
                "page_name") or ""),
            transition=edge_label,
            candidates=payloads,
            platform=("android" if getattr(host, "_is_touch", False)
                      else "desktop"),
        )
    return_decision = str(decision.get("decision") or "DEFER").upper()
    native_action = (dict(decision.get("action") or {})
                     if isinstance(decision.get("action"), dict) else {})
    native_action_type = str(native_action.get("action_type") or "")
    choice_id = str(decision.get("choice_id") or "")
    return_element = by_choice.get(choice_id)
    if (return_decision == "EXECUTE" and choice_id
            and return_element is None):
        return_decision = "DEFER"
        decision["reason"] = "return judge selected an invalid control"
    host.review_debug.record_agent(
        "return_path_judge", node=new_id, step=host._action_count,
        verdict=return_decision, reason=str(decision.get("reason") or "")[:200],
        source=source_id, choice_id=choice_id,
        action_type=native_action_type,
        target=(getattr(return_element, "name", "")
                if return_element is not None else ""))
    logger.info(
        "Return-path decision %s -> %s: action=%s control=%s reason=%s",
        source_id, new_id,
        (native_action_type if return_decision == "EXECUTE" else "DEFER"),
        (getattr(return_element, "name", "")
         if return_element is not None else ""),
        str(decision.get("reason") or "")[:200])
    if return_decision == "DEFER":
        host._return_probe_status[(source_id, new_id)] = {
            "status": "deferred",
            "reason": str(decision.get("reason") or "vlm_deferred"),
        }
        return done(StageDirective.CONTINUE)
    return_step = None
    fallback_step = None
    fallback_element = None
    if return_decision == "EXECUTE":
        return_step = {
            "source_id": new_id,
            "source_region_id": str(getattr(
                return_element, "region_id", "") or ""),
            "name": str(getattr(return_element, "name", "") or ""),
            "region": str(getattr(return_element, "region", "") or ""),
            "dst": source_id,
            "provenance": "return_probe",
            "effect_kind": "return_native_action",
            "element_id": _element_id_text(getattr(return_element, "id", None)),
            "explore_on_verify": return_element is not None,
            "action": native_action,
        }
    result = host.router.verify_return_path(
        current_obs, source_id, new_id, return_step=return_step,
        fallback_step=fallback_step)
    host._return_probe_status[(source_id, new_id)] = {
        "status": result.status,
        "reason": result.failure_kind,
        "landed_id": result.landed_id,
        "decision": return_decision,
        "action_type": native_action_type,
        "control": (getattr(return_element, "name", "")
                    if return_element is not None else ""),
        "fallback_control": (getattr(fallback_element, "name", "")
                             if fallback_element is not None else ""),
    }
    host.review_debug.record_event(
        "return_probe", source=source_id, target=new_id,
        status=result.status, failure_kind=result.failure_kind,
        landed=result.landed_id)
    if result.arrived:
        current_obs = result.observation
        current_id, current_path, current_hints = \
            _refresh_verified_return_landing(
                host, current_obs, new_id)
        return done(StageDirective.CONTINUE)
    current_obs = result.observation
    known_actual = _known_return_failure_landing(host, result, new_id)
    if known_actual is not None:
        current_id, current_path, current_hints = known_actual
        host.graph.save(host.graph_save_path)
        logger.warning(
            "return-path verification for %s -> %s could not restore the "
            "probe target (%s); continuing from verified actual landing %s",
            source_id, new_id, result.failure_kind, current_id)
        return done(StageDirective.CONTINUE)
    host.graph.stop_reason = "routing_incomplete"
    host.graph.save(host.graph_save_path)
    logger.error(
        "return-path verification for %s -> %s failed (%s); actual landing=%s",
        source_id, new_id, result.failure_kind, result.landed_id)
    return done(StageDirective.STOP)
