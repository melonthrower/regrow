"""Live grounding and environment execution for one candidate."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .contracts import (
    AttemptContext, CandidateContext, RunCursor, StageDirective,
    TraversalRuntimeHost,
 )
from ..grounding.scroll import _scroll_action

logger = logging.getLogger(__name__)
DEFAULT_PAUSE = 2.0
SCROLL_MAP_ENABLED = os.environ.get("GUIWALK_SCROLL_MAP", "0") == "1"

def _click_action(element):
    return {
        "action_type": "CLICK",
        "parameters": {"x": int(element.center[0]), "y": int(element.center[1]),
                       "button": "left"},
    }

def _region_guard_reject(element, live_center):
    region_bbox = getattr(element, "region_bbox", None)
    if live_center is None or not region_bbox:
        return False
    return not (region_bbox[0] <= live_center[0] <= region_bbox[2]
                and region_bbox[1] <= live_center[1] <= region_bbox[3])

@dataclass
class ExecutionOutcome:
    directive: StageDirective
    cursor: RunCursor
    attempt: Optional[AttemptContext] = None

def execute_candidate(host: TraversalRuntimeHost, cursor: RunCursor,
                      plan: CandidateContext) -> ExecutionOutcome:
    """Live-bind, execute and persist the attempted→executed event boundary."""
    elem = plan.element
    decision_reason = plan.decision_reason
    _is_stateful_action = plan.is_stateful
    _stateful_evidence = dict(plan.stateful_evidence)
    current_id = cursor.state_id
    current_obs = cursor.observation
    current_path = list(cursor.path)
    current_hints = list(cursor.replay_hints)

    def done(directive):
        return ExecutionOutcome(directive, RunCursor(
            current_id, current_obs, list(current_path),
            list(current_hints), cursor.off_app_streak,
        ))

    def recover_inherited_target() -> bool:
        """Force one full registration after an inherited target misbind."""
        nonlocal current_id, current_path, current_hints
        marker = getattr(host, "_map_guided_inherited", None)
        if not isinstance(marker, dict) or marker.get("state_id") != current_id:
            return False
        host._map_guided_inherited = None
        host._map_guided_bypass_once = True
        try:
            corrected_id, _is_new = host._register(
                current_obs, current_path, current_hints)
        except Exception as exc:
            logger.warning("map-guided forced registration failed: %s", exc)
            host.review_debug.record_event(
                "map_guided_forced_registration", node=current_id,
                verdict="failed", reason=str(exc)[:200])
            return False
        finally:
            host._map_guided_bypass_once = False
        corrected = host._state_data.get(corrected_id) or {}
        current_id = corrected_id
        current_path = list(corrected.get("path", current_path))
        current_hints = list(corrected.get("replay_hints", current_hints) or [])
        host.review_debug.record_event(
            "map_guided_forced_registration", node=corrected_id,
            verdict="recovered", failed_target=getattr(elem, "name", ""))
        return True

    if not plan.targeted:
        action = dict(plan.action or {})
        _verify_effect = bool(host._verify_navigation_effect)
        _before_shot = ((current_obs or {}).get("screenshot")
                        if (_verify_effect or host.review_debug.enabled)
                        else None)
        _attempt_label = host._edge_label(elem, decision_reason)
        _ledger_action = host._portable_graph_action(action, elem)
        host._action_count += 1
        _event_index = None
        if hasattr(host.graph, "record_action_event"):
            _event_index = host.graph.record_action_event(
                source=current_id, action=_ledger_action,
                element_id="", element_label="",
                semantic_description=_attempt_label,
                region="", outcome="attempted", committed=False,
                evidence={"explorer_native_action": True},
            )
        def _update_event(**changes):
            if (_event_index is not None
                    and hasattr(host.graph, "update_action_event")):
                host.graph.update_action_event(_event_index, **changes)
        try:
            obs = host.env.step(action, pause=DEFAULT_PAUSE)
        except Exception as exc:
            _update_event(outcome="execution_error", detail=str(exc)[:240],
                          landing_verified=False)
            host._maybe_save()
            return done(StageDirective.CONTINUE)
        _update_event(outcome="executed")
        if host._settle_enabled:
            obs = host._settle(obs)
        obs, relaunched, on_app = host._ensure_on_app(obs)
        current_obs = obs
        attempt = AttemptContext(
            candidate=plan, observation=obs, action=action,
            pre_actions=[], before_shot=_before_shot,
            verify_effect=_verify_effect, attempt_label=_attempt_label,
            ledger_action=_ledger_action, event_index=_event_index,
            update_event=_update_event, relaunched=relaunched, on_app=on_app,
        )
        return ExecutionOutcome(
            StageDirective.RECOVERY,
            RunCursor(current_id, current_obs, list(cursor.path),
                      list(cursor.replay_hints), cursor.off_app_streak),
            attempt)

    pre_actions: List[Dict[str, Any]] = []
    live_center: Optional[List[int]] = None
    if getattr(elem, "scroll_steps", 0) > 0:
        # A browser may restore the scroll offset from the route used to revisit
        # this page.  Replay depth is meaningful only from the registered top
        # viewport, so canonicalize before applying the stored depth.
        restore_top = getattr(host, "_router_restore_canonical_top", None)
        if callable(restore_top):
            restored_obs = restore_top(
                current_id, current_obs, int(elem.scroll_steps))
            if isinstance(restored_obs, dict) and restored_obs.get("screenshot"):
                current_obs = restored_obs
        if not getattr(host, "_is_touch", True):
            try:
                _sw, _sh = host._screen_wh(current_obs)
                host.env.step({"action_type": "MOVE_TO",
                               "parameters": {"x": int(elem.center[0]),
                                              "y": int(_sh * 0.5)}}, pause=0.2)
            except Exception:
                pass
        if SCROLL_MAP_ENABLED and not getattr(host, "_is_touch", True):
            live_center, _map_down = host._map_goto(
                elem, current_obs,
                host._state_data.get(current_id, {}).get("elements"))
            for _ in range(max(0, _map_down)):
                pre_actions.append(_scroll_action("down"))
        elif getattr(elem, "_template", None) is not None:
            scrolled_obs, live_center, n_swipes = host._scroll_locate(elem)
            if scrolled_obs is not None:
                current_obs = scrolled_obs
            for _ in range(n_swipes):
                pre_actions.append(_scroll_action("down"))
        else:
            for _ in range(elem.scroll_steps):
                pre_actions.append(_scroll_action("down"))
            scrolled_obs = host._scroll_to_steps(elem.scroll_steps)
            if scrolled_obs is not None:
                current_obs = scrolled_obs
        live_center = host._live_center_for(elem, current_obs)
        if _region_guard_reject(elem, live_center):
            logger.warning("retarget '%s' -> %s is OUTSIDE its region %s — "
                           "mis-locate, fail-closed", elem.name, live_center,
                           getattr(elem, "region_bbox", None))
            host.review_debug.record_event(
                "retarget_rejected", node=current_id, elem=elem.name,
                frm=list(elem.center), to=list(live_center),
                region=list(getattr(elem, "region_bbox", []) or []),
                scroll_steps=getattr(elem, "scroll_steps", 0))
            live_center = None
        if live_center is None:
            if recover_inherited_target():
                return done(StageDirective.CONTINUE)
            if host._retire_live_noninteractive_reclassification(
                    current_id, elem):
                host._maybe_save()
                return done(StageDirective.CONTINUE)
            logger.warning("below-fold '%s': not confirmed on live frame; "
                           "skipping click (no blind stale-center tap)",
                           elem.name)
            host._record_click_failure(
                current_id, elem, "below_fold_target_not_confirmed")
            return done(StageDirective.CONTINUE)
        if live_center != list(elem.center):
            logger.info("below-fold live retarget '%s' %s -> %s",
                        elem.name, elem.center, live_center)
            elem.center = live_center
    else:
        live_center = host._live_center_for(elem, current_obs)
        if _region_guard_reject(elem, live_center):
            logger.warning("visible retarget '%s' -> %s is OUTSIDE region %s — "
                           "fail-closed", elem.name, live_center,
                           getattr(elem, "region_bbox", None))
            live_center = None
        if live_center is None:
            if recover_inherited_target():
                return done(StageDirective.CONTINUE)
            if host._retire_live_noninteractive_reclassification(
                    current_id, elem):
                host._maybe_save()
                return done(StageDirective.CONTINUE)
            host._record_click_failure(
                current_id, elem, "visible_target_not_confirmed")
            return done(StageDirective.CONTINUE)
        if live_center != list(elem.center):
            logger.info("visible live retarget '%s' %s -> %s",
                        elem.name, elem.center, live_center)
            elem.center = live_center
    marker = getattr(host, "_map_guided_inherited", None)
    if isinstance(marker, dict) and marker.get("state_id") == current_id:
        # The one immediate target was successfully rebound.  Later failures
        # must use the ordinary retry/retirement policy, not this safety guard.
        host._map_guided_inherited = None
    action = dict(plan.action or {}) or _click_action(elem)
    action_type = str(action.get("action_type") or "")
    if action_type[:1].islower():
        action.update({"x": int(elem.center[0]), "y": int(elem.center[1])})
    else:
        parameters = dict(action.get("parameters") or {})
        parameters.update({"x": int(elem.center[0]),
                           "y": int(elem.center[1])})
        if action_type in {"CLICK", "RIGHT_CLICK", "DOUBLE_CLICK"}:
            parameters.setdefault("button", "left")
        action["parameters"] = parameters
    _verify_effect = bool(host._verify_navigation_effect)
    _before_shot = ((current_obs or {}).get("screenshot")
                    if (_verify_effect or host.review_debug.enabled)
                    else None)
    _attempt_label = (host._stateful_edge_label(elem)
                      if _is_stateful_action
                      else host._edge_label(elem, decision_reason))
    _ledger_action = host._portable_graph_action(action, elem)
    if _is_stateful_action:
        host._stateful_inflight = dict(_stateful_evidence)
    host._action_count += 1
    _event_index = None
    if hasattr(host.graph, "record_action_event"):
        _event_index = host.graph.record_action_event(
            source=current_id,
            action=_ledger_action,
            element_id=str(elem.id),
            element_label=str(elem.name or _attempt_label),
            semantic_description=_attempt_label,
            region=getattr(elem, "region", "") or "",
            outcome="attempted",
            committed=False,
            evidence=_stateful_evidence,
        )
    def _update_event(**changes):
        if _event_index is not None \
                and hasattr(host.graph, "update_action_event"):
            host.graph.update_action_event(_event_index, **changes)
    try:
        obs = host.env.step(action, pause=DEFAULT_PAUSE)
    except Exception as e:
        if _is_stateful_action:
            host._stateful_inflight = None
        logger.warning("click failed on '%s': %s", elem.name, e)
        _update_event(
            outcome="execution_error",
            detail=str(e)[:240],
            landing_verified=False,
        )
        host._record_click_failure(current_id, elem, "env_step_failed")
        host._maybe_save()
        return done(StageDirective.CONTINUE)
    _update_event(outcome="executed")
    if host._settle_enabled:
        obs = host._settle(obs)
    obs, relaunched, on_app = host._ensure_on_app(obs)
    current_obs = obs

    next_cursor = RunCursor(
        current_id, current_obs, list(cursor.path),
        list(cursor.replay_hints), cursor.off_app_streak,
    )
    attempt = AttemptContext(
        candidate=plan, observation=obs, action=action,
        pre_actions=pre_actions, before_shot=_before_shot,
        verify_effect=_verify_effect, attempt_label=_attempt_label,
        ledger_action=_ledger_action, event_index=_event_index,
        update_event=_update_event, relaunched=relaunched, on_app=on_app,
    )
    return ExecutionOutcome(StageDirective.RECOVERY, next_cursor, attempt)
