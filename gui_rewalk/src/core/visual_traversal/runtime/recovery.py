"""Route/relaunch recovery and unknown-landing adoption."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol, Tuple

from .contracts import AttemptContext, RunCursor, StageDirective

logger = logging.getLogger(__name__)

class RecoveryHost(Protocol):
    pass

@dataclass
class RecoveryObservation:
    observation: object
    relaunched: bool
    on_app: bool

def recover_route_observation(host: RecoveryHost, observation):
    current, relaunched, on_app = host._ensure_on_app(observation)
    return RecoveryObservation(current, relaunched, on_app)

def adopt_relaunch_landing(
    host: RecoveryHost, obs: Dict[str, Any], parent_id: Optional[str] = None,
    parent_action: Optional[Dict[str, Any]] = None,
    parent_label: str = "",
) -> Tuple[
    Optional[str],
    List[Dict[str, Any]],
    List[Optional[Dict[str, Any]]],
    bool,
]:
    """Adopt the real on-app landing after a relaunch.

    Candidate matching may recognize a persisted state directly. If it cannot,
    register the fresh screenshot normally: registration may still merge it by
    visual/functional evidence, or create the genuinely new landing. Relaunch
    is a root observation, so a newly registered landing starts with an empty
    replay path.
    """
    landed_id = host._router_identify(obs)
    landed_is_new = False
    if (not landed_id
            or landed_id not in host.graph.graph
            or landed_id not in host._state_data):
        try:
            landed_id, landed_is_new = host._register(obs, [], [])
        except Exception as exc:
            logger.error(
                "recovery could not register the live relaunch landing: %s",
                exc)
            host.graph.stop_reason = "state_restore_failed"
            return None, [], [], False
        if (not landed_id
                or landed_id not in host.graph.graph
                or landed_id not in host._state_data):
            logger.error(
                "recovery registration returned no usable live landing")
            host.graph.stop_reason = "state_restore_failed"
            return None, [], [], False
        logger.info(
            "recovery adopted actual relaunch landing %s (%s)",
            landed_id, "new" if landed_is_new else "revisit")
    data = host._state_data[landed_id]
    path = list(data.get("path") or [])
    hints = list(data.get("replay_hints") or [])
    if (parent_id is not None and parent_action is not None
            and parent_id in host.graph.graph
            and not host.graph.graph.has_edge(parent_id, landed_id)):
        host.graph.add_transition(
            src=parent_id, dst=landed_id, action=parent_action,
            element_id="", element_label=parent_label,
            semantic_description=parent_label or "(relaunch-reconnect)",
        )
        logger.info("relaunch: reconnected edge %s -> %s (preserved in-flight "
                    "transition)", parent_id, landed_id)
    return landed_id, path, hints, landed_is_new




@dataclass
class RecoveryOutcome:
    directive: StageDirective
    cursor: RunCursor

def recover_attempt(host: RecoveryHost, cursor: RunCursor,
                    attempt: AttemptContext) -> RecoveryOutcome:
    """Handle off-app and relaunch outcomes before landing verification."""
    plan = attempt.candidate
    elem = plan.element
    action = attempt.action
    obs = attempt.observation
    relaunched = attempt.relaunched
    on_app = attempt.on_app
    _update_event = attempt.update_event
    _is_stateful_action = plan.is_stateful
    _stateful_evidence = dict(plan.stateful_evidence)
    _mutation_id = plan.mutation_id
    current_id = cursor.state_id
    current_path = list(cursor.path)
    current_hints = list(cursor.replay_hints)
    current_obs = obs
    off_app_streak = cursor.off_app_streak

    def done(directive):
        return RecoveryOutcome(directive, RunCursor(
            current_id, current_obs, list(current_path),
            list(current_hints), off_app_streak,
        ))

    if not on_app:
        _off_kind = host._last_off_app_kind or "unknown"
        _off_reason = host._last_off_app_reason or "target app unavailable"
        _terminal_outcome = host._terminal_off_app_outcome(_off_kind)
        if _terminal_outcome:
            host._record_abnormal_button(
                current_id, elem, _terminal_outcome, _off_reason, action)
        _update_event(
            outcome=(_terminal_outcome or _off_kind),
            detail=_off_reason,
            evidence={"focus_kind": _off_kind, "recovered": False},
        )
        host.review_debug.record_event(
            "off_app_click", node=current_id, elem=elem.name,
            recovered=bool(relaunched), kind=_off_kind,
            reason=_off_reason)
        off_app_streak += 1
        host.graph.save(host.graph_save_path)
        if _is_stateful_action:
            host.graph.stop_reason = "state_restore_failed"
            logger.error("stateful click left the target app; mutation "
                         "outcome is unknown, stopping fail-closed")
            return done(StageDirective.STOP)
        return done(StageDirective.CONTINUE)
    off_app_streak = 0
    if relaunched:
        _off_kind = host._last_off_app_kind or "unknown"
        _off_reason = host._last_off_app_reason or "left target app"
        _terminal_outcome = host._terminal_off_app_outcome(_off_kind)
        if _terminal_outcome:
            host._record_abnormal_button(
                current_id, elem, _terminal_outcome, _off_reason, action)
        _relaunch_source_id = current_id
        current_id, current_path, current_hints, _landed_is_new = \
            host._register_landed(obs)
        if current_id is None:
            _update_event(
                outcome="state_restore_failed",
                detail="relaunch landing did not match a persisted state",
                evidence={"focus_kind": _off_kind, "recovered": True},
            )
            return done(StageDirective.STOP)
        _relaunch_landed_id = current_id
        _relaunch_evidence = {
            **_stateful_evidence,
            "focus_kind": _off_kind,
            "recovered": True,
        }
        _stateful_relaunch_status = "not_stateful"
        if _is_stateful_action:
            _before_value = str(
                elem.state_value or "unknown").strip().lower()
            _after_value = str(host._state_value_on_state(
                current_id, elem.state_key) or "unknown").strip().lower()
            _known_values = {"off", "on"}
            if (_before_value in _known_values
                    and _after_value in _known_values):
                _stateful_relaunch_status = (
                    "unchanged" if _before_value == _after_value
                    else "changed")
            else:
                _stateful_relaunch_status = "unknown"
            _relaunch_evidence.update({
                "after_value": _after_value,
                "registered_target": current_id,
                "mutation_status": _stateful_relaunch_status,
            })
            if (_stateful_relaunch_status == "unchanged"
                    and _landed_is_new
                    and host._stateful_landing_equivalent(
                        _relaunch_source_id,
                        _relaunch_landed_id,
                        state_key=elem.state_key,
                        before_value=_before_value,
                        after_value=_after_value,
                    )
                    and host._discard_uncommitted_equivalent_state(
                        _relaunch_landed_id,
                        _relaunch_source_id,
                        reason="stateful relaunch preserved page and facts",
                    )):
                current_id = _relaunch_source_id
                source_data = host._state_data.get(current_id) or {}
                current_path = list(source_data.get("path") or [])
                current_hints = list(
                    source_data.get("replay_hints") or [])
                _relaunch_evidence.update({
                    "registered_target": current_id,
                    "equivalent_provisional_state_discarded": True,
                })
        _update_event(
            target=current_id,
            outcome=(_terminal_outcome or _off_kind),
            detail=_off_reason,
            evidence=_relaunch_evidence,
        )
        host.graph.save(host.graph_save_path)
        if _is_stateful_action:
            host._stateful_inflight = None
            if _stateful_relaunch_status == "unchanged":
                logger.warning(
                    "stateful click crashed/relaunched the app but the "
                    "structured value remained %s; retiring the control "
                    "as %s without opening a mutation",
                    _relaunch_evidence.get("after_value"),
                    _terminal_outcome or _off_kind)
                return done(StageDirective.CONTINUE)
            host._active_state_mutation = {
                "mutation_id": _mutation_id,
                "source_state": _relaunch_source_id,
                "mutated_state": current_id,
                "state_key": elem.state_key,
                "before_value": elem.state_value,
                "after_value": _relaunch_evidence.get(
                    "after_value", "unknown"),
            }
            host.graph.stop_reason = "state_restore_failed"
            logger.error(
                "stateful click required app relaunch and the structured "
                "mutation status is %s; stopping fail-closed",
                _stateful_relaunch_status)
            return done(StageDirective.STOP)
        return done(StageDirective.CONTINUE)
    return done(StageDirective.LANDING)
