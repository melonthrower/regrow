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

@dataclass
class LandingRegistration:
    state_id: str
    is_new: bool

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
    after_value: str
    edge_label: str
    source_path: List[Dict[str, object]]
    source_hints: List[Optional[Dict[str, object]]]
    source_observation: Dict[str, object]
    new_path: List[Dict[str, object]]
    new_hints: List[Optional[Dict[str, object]]]
    observation: Dict[str, object]

@dataclass
class CommittedLanding:
    state_id: str
    path: List[Dict[str, object]]
    replay_hints: List[Optional[Dict[str, object]]]
    observation: Dict[str, object]


def _clear_stale_inherited_marker(host, current_id: str) -> None:
    """Keep the one-shot guard only while its inherited state is current."""
    marker = getattr(host, "_map_guided_inherited", None)
    if isinstance(marker, dict) and marker.get("state_id") != current_id:
        host._map_guided_inherited = None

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
    return LandingRegistration(state_id, is_new)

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
    _stateful_after_value = context.after_value
    edge_label = context.edge_label
    source_path = context.source_path
    source_hints = context.source_hints
    source_obs = context.source_observation
    new_path = context.new_path
    new_hints = context.new_hints
    obs = context.observation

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
        element_id=str(elem.id),
        element_label=str(elem.name or edge_label),
        semantic_description=edge_label,
        region=getattr(elem, "region", "") or "",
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
                (current_id, elem.state_key, elem.state_value))
            host._active_state_mutation = {
                "mutation_id": _mutation_id,
                "source_state": current_id,
                "mutated_state": new_id,
                "state_key": elem.state_key,
                "before_value": elem.state_value,
                "after_value": _stateful_after_value or "unknown",
            }
            logger.info("stateful mutation %s active: %s %s->%s; "
                        "explore gated local functions before restore",
                        _mutation_id, elem.state_key, elem.state_value,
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
        current_obs = source_obs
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
    try:
        landing = register_landing(
            host, obs, new_path, new_hints,
            transition={"source_id": current_id,
                        "clicked_label": str(getattr(elem, "name", "") or "")},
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
    if _is_stateful_action:
        _stateful_after_value = host._state_value_on_state(
            new_id, elem.state_key)
        _stateful_evidence = {
            **_stateful_evidence,
            "after_value": _stateful_after_value,
            "registered_target": new_id,
        }
        _update_event(evidence=_stateful_evidence)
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
                    elem.state_value, _stateful_after_value)):
            host._active_state_mutation = {
                "mutation_id": _mutation_id,
                "source_state": current_id,
                "mutated_state": new_id,
                "state_key": elem.state_key,
                "before_value": elem.state_value,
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
    _after_shot = obs.get("screenshot")
    _ce = None
    if (_verify_effect or host.review_debug.enabled) \
            and _before_shot and _after_shot:
        try:
            unchanged = (host._frame_phash(_before_shot)
                         - host._frame_phash(_after_shot)) == 0
        except Exception as exc:
            _ce = {"verdict": "uncertain",
                   "note": f"perceptual hash unavailable: {exc}"}
            unchanged = None
        if unchanged is True:
            _ce = {"verdict": "no_effect",
                   "note": "before/after perceptual hashes are identical"}
        elif unchanged is False and new_id == current_id:
            _ce = {"verdict": "transitioned_consistent",
                   "note": "visible local change retained the same state identity"}
        elif unchanged is False:
            _ce = {"verdict": "transitioned_consistent",
                   "note": "landing resolved to a different state identity"}
        _ce["same_node"] = bool(new_id == current_id)
    _equivalent_stateful_no_effect = False
    if (_is_stateful_action
            and (_ce or {}).get("verdict") != "blocked"):
        _before_value = (elem.state_value or "unknown").strip().lower()
        _after_value = (_stateful_after_value or "unknown").strip().lower()
        _known_values = {"off", "on"}
        if _before_value in _known_values and _after_value in _known_values:
            if _before_value == _after_value:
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
                            "structured state and semantic page facts "
                            "did not change"),
                    }
                else:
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
        if (verdict == "no_effect"
                and _equivalent_stateful_no_effect
                and is_new
                and new_id != current_id
                and host._discard_uncommitted_equivalent_state(
                    new_id,
                    current_id,
                    reason="stateful no-effect preserved page and facts",
                )):
            new_id = current_id
            is_new = False
            _stateful_evidence.update({
                "registered_target": current_id,
                "equivalent_provisional_state_discarded": True,
            })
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
                    recovered_ok, recovered_obs = host.router.route_to(
                        obs, new_id, current_id)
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
                        elem.state_value, _stateful_after_value)):
                host._active_state_mutation = {
                    "mutation_id": _mutation_id,
                    "source_state": current_id,
                    "mutated_state": new_id,
                    "state_key": elem.state_key,
                    "before_value": elem.state_value,
                    "after_value": _stateful_after_value or "unknown",
                }
        host._maybe_save()
        return done(StageDirective.CONTINUE)
    committed = commit_landing(host, LandingCommitContext(
        source_id=current_id, target_id=new_id, element=elem,
        is_seed=is_seed, click_effect=_ce, verify_effect=_verify_effect,
        ledger_action=_ledger_action,
        event_index=_event_index, is_stateful=_is_stateful_action,
        is_restore=_is_state_restore, mutation_id=_mutation_id,
        after_value=_stateful_after_value, edge_label=edge_label,
        source_path=current_path, source_hints=current_hints,
        source_observation=current_obs,
        new_path=new_path, new_hints=new_hints, observation=obs,
    ))
    current_id = committed.state_id
    current_path = committed.path
    current_hints = committed.replay_hints
    current_obs = committed.observation
    return done(StageDirective.CONTINUE)
