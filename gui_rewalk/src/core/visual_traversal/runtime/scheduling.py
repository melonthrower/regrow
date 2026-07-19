"""Frontier scheduling, routing, and no-candidate recovery."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

from .contracts import (
    CandidateContext, PerceptionUnavailable, RunCursor, StageDirective,
    TraversalRuntimeHost,
)
from .recovery import recover_route_observation

logger = logging.getLogger(__name__)

@dataclass
class SchedulingOutcome:
    stop: bool
    state_id: str
    path: List[Dict[str, object]]
    replay_hints: List[Optional[Dict[str, object]]]
    observation: Dict[str, object]
    off_app_streak: int

def schedule_frontier(host: TraversalRuntimeHost, state_id, observation,
                      path, replay_hints, off_app_streak):
    current_id = state_id
    current_obs = observation
    current_path = path
    current_hints = replay_hints
    def outcome(stop):
        return SchedulingOutcome(
            stop, current_id, list(current_path), list(current_hints),
            current_obs, off_app_streak,
        )

    nxt = host._nearest_unexplored_node(current_id)
    if nxt is None:
        if host._active_state_mutation:
            logger.error(
                "stateful mutation %s cannot be restored: inverse "
                "control is not reachable",
                host._active_state_mutation.get("mutation_id", "?"))
            host.graph.stop_reason = "state_restore_failed"
            return outcome(True)
        if host._stateful_budget_blocked:
            logger.error(
                "safe stateful frontier remains but its explicit "
                "probe/action budget is exhausted")
            host.graph.stop_reason = "stateful_probe_budget"
            return outcome(True)
        def _current_incomplete_scroll():
            return [record for record in getattr(
                    host.graph, "scroll_ledger", {}).values()
                if isinstance(record, dict)
                and current_id in {
                    str(item) for item in
                    (record.get("state_ids") or [])
                }
                and record.get("complete") is not True
            ]
        incomplete_scroll = _current_incomplete_scroll()
        if any(
                int(record.get("observations", 0) or 0) == 1
                for record in incomplete_scroll):
            logger.warning(
                "retrying incomplete first scroll audit for %s",
                current_id[:8])
            try:
                host._register(
                    current_obs, current_path, current_hints)
            except PerceptionUnavailable as exc:
                logger.warning("scroll audit retry failed: %s", exc)
            incomplete_scroll = _current_incomplete_scroll()
            if not incomplete_scroll:
                return outcome(False)
        if incomplete_scroll:
            logger.error(
                "scroll audit still incomplete for %s", current_id[:8])
            host.graph.stop_reason = "scroll_incomplete"
            return outcome(True)
        blocked_work = [
            state for state in getattr(host, "_route_blocked_targets", set())
            if state in getattr(host, "_state_data", {})
            and host._unvisited_candidates(state)
        ]
        if blocked_work:
            logger.error(
                "frontier still has %d temporarily route-blocked target(s)",
                len(blocked_work))
            host.graph.stop_reason = "routing_incomplete"
            host.review_debug.record_event(
                "routing_incomplete", targets=sorted(blocked_work),
                fail_count=host._backtrack_fail_count)
            return outcome(True)
        logger.info("BFS frontier empty; traversal complete")
        host.graph.stop_reason = "frontier_empty"  # clean, fully explored
        host.review_debug.record_event(
            "frontier_empty",
            n_nodes=host.graph.graph.number_of_nodes(),
            n_actions=host._action_count)
        return outcome(True)
    host._moves_without_new += 1
    if host._moves_without_new > host.MAX_MOVES_WITHOUT_NEW:
        logger.error(
            "no new node in %d consecutive frontier moves for '%s' — "
            "frontier unproductive (thrash guard); ending cleanly with "
            "%d states collected",
            host._moves_without_new, host.app_name,
            host.graph.graph.number_of_nodes())
        host.graph.stop_reason = "thrash_guard"  # frontier unproductive
        host.graph.save(host.graph_save_path)
        return outcome(True)
    try:
        _tc = host._unvisited_candidates(nxt)
        logger.info("[目标] 下一步: 前往 %s 点「%s」(账本还剩 %d 个候选)",
                    nxt[:8], _tc[0].name if _tc else "?", len(_tc))
    except Exception:
        pass
    target_path = host._state_data[nxt]["path"]
    target_hints = host._state_data[nxt].get("replay_hints") or None
    route_result = host.router.route_to(current_obs, current_id, nxt)
    if hasattr(route_result, "arrived"):
        ok = route_result.arrived
        obs = route_result.observation
        route_status = route_result.status
        failure_kind = route_result.failure_kind
        landed_hint = route_result.landed_id
    else:
        ok, obs = route_result
        route_status = "arrived" if ok else "retryable"
        failure_kind = "legacy_route_failure"
        landed_hint = None
    if not ok or obs is None:
        if host.graph.stop_reason == "state_restore_failed":
            logger.error(
                "router recovery landed on an unknown page; stopping "
                "without changing the persisted nodes or paths")
            return outcome(True)
        host._backtrack_fail_count += 1
        host._route_blocked_targets.add(nxt)
        host._route_failures[(current_id, nxt)] = {
            "status": route_status,
            "failure_kind": failure_kind,
            "landed_id": landed_hint,
            "count": host._backtrack_fail_count,
        }
        host.review_debug.record_event(
            "route_target_cooled_down", source=current_id, target=nxt,
            status=route_status, failure_kind=failure_kind,
            landed=landed_hint, fail_count=host._backtrack_fail_count)
        logger.warning(
            "route to %s failed (%d/%d, %s:%s); cooling it down for "
            "this run without marking it unreachable",
            nxt, host._backtrack_fail_count, host.MAX_BACKTRACK_FAILS,
            route_status, failure_kind)
        if (host._active_state_mutation
                and nxt == host._active_state_mutation.get("mutated_state")):
            logger.error("cannot route back to stateful mutation node %s; "
                         "stopping before collecting polluted state",
                         str(nxt)[:8])
            host.graph.stop_reason = "state_restore_failed"
            host.graph.save(host.graph_save_path)
            return outcome(True)
        if landed_hint in host._state_data:
            landed = host._state_data[landed_hint]
            current_id = landed_hint
            current_path = list(landed.get("path", []))
            current_hints = list(landed.get("replay_hints", []) or [])
            current_obs = obs
        host.graph.save(host.graph_save_path)
        if host._backtrack_fail_count >= host.MAX_BACKTRACK_FAILS:
            logger.error("%d total route failures for '%s'; unresolved "
                         "frontier remains after %d states",
                         host._backtrack_fail_count, host.app_name,
                         host.graph.graph.number_of_nodes())
            host.graph.stop_reason = "routing_incomplete"
            return outcome(True)
        return outcome(False)
    recovered = recover_route_observation(host, obs)
    obs, relaunched, on_app = (
        recovered.observation, recovered.relaunched, recovered.on_app)
    if not on_app:
        off_app_streak += 1
        current_obs = obs
        return outcome(False)
    off_app_streak = 0
    if relaunched:
        current_id, current_path, current_hints, _is_new = \
            host._register_landed(obs)
        if current_id is None:
            return outcome(True)
        current_obs = obs
        return outcome(False)
    try:
        landed_id, _ = host._register(obs, target_path, target_hints)
    except PerceptionUnavailable as exc:
        logger.error("frontier landing perception unavailable: %s", exc)
        host.graph.stop_reason = "perception_unavailable"
        return outcome(True)
    if landed_id != nxt:
        host._backtrack_fail_count += 1
        host.review_debug.record_event(
            "backtrack_false_arrival", target=nxt, landed=landed_id,
            fail_count=host._backtrack_fail_count)
        host._route_blocked_targets.add(nxt)
        host._route_failures[(current_id, nxt)] = {
            "status": "false_arrival", "failure_kind": "identity_mismatch",
            "landed_id": landed_id, "count": host._backtrack_fail_count,
        }
        logger.warning(
            "route to %s reported success but landed on %s; cooling %s "
            "down for this run without deleting it from the frontier (%d/%d)",
            nxt, landed_id, nxt, host._backtrack_fail_count,
            host.MAX_BACKTRACK_FAILS)
        landed = host._state_data.get(landed_id)
        current_id = landed_id
        current_path = list(landed.get("path", [])) if landed else []
        current_hints = list(landed.get("replay_hints", []) or []) if landed else []
        current_obs = obs
        host.graph.save(host.graph_save_path)
        if host._backtrack_fail_count >= host.MAX_BACKTRACK_FAILS:
            logger.error("%d total route failures for '%s'; unresolved "
                         "frontier remains after %d states",
                         host._backtrack_fail_count, host.app_name,
                         host.graph.graph.number_of_nodes())
            host.graph.stop_reason = "routing_incomplete"
            return outcome(True)
        return outcome(False)
    host._route_blocked_targets.discard(nxt)
    current_id = landed_id
    current_path = list(target_path)
    current_hints = list(target_hints or [])
    current_obs = obs
    return outcome(False)


@dataclass
class CandidatePlanOutcome:
    directive: StageDirective
    candidate: Optional[CandidateContext] = None

def plan_candidate(host: TraversalRuntimeHost, cursor: RunCursor, candidates):
    """Build the next executable candidate without touching the environment."""
    elem = candidates[0]
    decision_reason = "coverage-ledger navigation candidate"
    host.review_debug.record_event(
        "navigation_frontier_select", node=cursor.state_id,
        step=host._action_count + 1, element=elem.name,
        remaining=len(candidates),
    )
    is_seed = False
    is_stateful = elem.is_safe_stateful_surface()
    active_mutation = getattr(host, "_active_state_mutation", None)
    is_restore = bool(
        is_stateful and active_mutation
        and (elem.state_key or "").strip().lower()
        == str(active_mutation.get("state_key") or "").strip().lower()
    )
    mutation_id = ""
    evidence = {}
    if is_stateful:
        mutation_id = (
            str(active_mutation.get("mutation_id") or "")
            if is_restore else
            f"{host.app_name}:{host._action_count + 1}:"
            f"{elem.state_key}:{elem.state_value}"
        )
        evidence = {
            "mutation_id": mutation_id,
            "purpose": "restore" if is_restore else "probe",
            "stateful": True, "state_key": elem.state_key,
            "before_value": elem.state_value,
            "expected_after_value": host._stateful_target_value(elem),
            "effect_scope": elem.effect_scope,
            "reversible": elem.reversible, "risk": elem.risk,
        }
    if is_stateful and not is_restore:
        guard = getattr(host, "stateful_risk_guard", None)
        guard_result = (
            guard.assess(cursor.observation.get("screenshot"), elem)
            if guard is not None else
            {"allow": False, "risk": "unknown",
             "reason": "stateful risk guard unavailable"}
        )
        host.review_debug.record_agent(
            "stateful_risk_guard", node=cursor.state_id,
            step=host._action_count + 1,
            verdict=("allow" if guard_result.get("allow") else "deny"),
            reason=str(guard_result.get("reason") or "")[:160],
            risk=str(guard_result.get("risk") or "unknown"),
            state_key=elem.state_key, state_value=elem.state_value,
        )
        if not guard_result.get("allow"):
            host._record_abnormal_button(
                cursor.state_id, elem, "stateful_risk_blocked",
                (f"risk={guard_result.get('risk', 'unknown')}: "
                 f"{guard_result.get('reason', 'risk not cleared')}"),
                action=None,
            )
            return CandidatePlanOutcome(StageDirective.CONTINUE)
    host.review_debug.record_agent(
        "frontier_scheduler", node=cursor.state_id,
        step=host._action_count + 1,
        verdict=(getattr(elem, "name", "") or ""),
        reason=decision_reason, action="click",
    )
    context = CandidateContext(
        element=elem, decision_reason=decision_reason, is_seed=is_seed,
        is_stateful=is_stateful, is_restore=is_restore,
        mutation_id=mutation_id, stateful_evidence=evidence,
        active_mutation=active_mutation,
        pre_click_id=host._frame_state_id(cursor.observation, candidates),
    )
    return CandidatePlanOutcome(StageDirective.EXECUTION, context)
