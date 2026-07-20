"""Offline characterization of ``VisualTraversalEngine.run`` transaction order.

This script deliberately bypasses ``VisualTraversalEngine.__init__`` and replaces
every VM/VLM boundary with a deterministic in-memory stub.  It protects the run
loop's orchestration contract while that large method is split into smaller state
handlers:

* a navigation click increments the action counter, verifies the landing, commits
  shared coverage, and only then emits its semantic edge;
* rejected semantic landings emit neither coverage nor an intended edge;
* a target that cannot be rebound stays eligible for one retry, then retires only
  node-locally; and
* a successful frontier route resumes selection on the next loop iteration rather
  than clicking in the routing iteration.

Run directly with ``python -B tests/test_visual_run_state_machine.py``.  No real
environment, screenshot decoder, model, network, or output file is used.
"""

from __future__ import annotations

import sys
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_rewalk.src.core.visual_traversal.visual_engine import (
    PerceptionUnavailable,
    VisualTraversalEngine,
)
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement


Event = tuple[Any, ...]


class _NodeView:
    def __init__(self, nodes: set[str]):
        self._nodes = nodes

    def number_of_nodes(self) -> int:
        return len(self._nodes)

    def __contains__(self, node_id: str) -> bool:
        return node_id in self._nodes


class _Graph:
    def __init__(self, trace: List[Event]):
        self.nodes: set[str] = set()
        self.graph = _NodeView(self.nodes)
        self.trace = trace
        self.transitions: List[Dict[str, Any]] = []
        self.abnormal_buttons: List[Dict[str, Any]] = []
        self.saved = 0
        self.stop_reason = "incomplete"

    def add_transition(self, **payload: Any) -> None:
        self.trace.append(("edge", payload["src"], payload["dst"]))
        self.transitions.append(payload)

    def save(self, _path: str) -> None:
        self.saved += 1
        self.trace.append(("graph_save", self.stop_reason))

    def mark_unreachable(self, node_id: str) -> None:
        self.trace.append(("unreachable", node_id))

    def record_abnormal_button(self, **payload: Any) -> None:
        self.trace.append(("abnormal_button", payload["element_name"],
                           payload["reason"]))
        self.abnormal_buttons.append(payload)

    def remove_uncommitted_state(
        self, state_id: str, *, alias_to: str = ""
    ) -> bool:
        if (state_id not in self.nodes or alias_to not in self.nodes
                or any(item["src"] == state_id or item["dst"] == state_id
                       for item in self.transitions)):
            return False
        self.nodes.remove(state_id)
        self.trace.append(("discard_state", state_id, alias_to))
        return True


class _Environment:
    vm_platform = "test"

    def __init__(self, trace: List[Event], after_shot: bytes):
        self.trace = trace
        self.after_shot = after_shot
        self.steps: List[Dict[str, Any]] = []

    def step(self, action: Dict[str, Any], pause: float = 0.0) -> Dict[str, Any]:
        self.steps.append(action)
        self.trace.append(("env_step", action["action_type"], pause))
        return {"screenshot": self.after_shot}


class _ReviewDebug:
    enabled = False

    def __init__(self, trace: List[Event]):
        self.trace = trace
        self.events: List[tuple[str, Dict[str, Any]]] = []

    def record_event(self, event: str, **payload: Any) -> None:
        self.events.append((event, payload))

    def record_agent(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def save_click_shots(self, *_args: Any, **_kwargs: Any) -> None:
        self.trace.append(("click_shots_suppressed",))
        return None

    def close(self) -> None:
        self.trace.append(("debug_close",))


class _RegionCoverage:
    def __init__(self, trace: List[Event]):
        self.trace = trace
        self.clicked: set[tuple[str, str]] = set()

    def mark_clicked(self, region_id: str, name: str) -> None:
        self.trace.append(("region_coverage", region_id, name))
        self.clicked.add((region_id, name))

    def is_clicked(self, region_id: str, name: str) -> bool:
        return (region_id, name) in self.clicked

    def shared_button_names(self) -> set[str]:
        return {name.lower() for _region_id, name in self.clicked}

    def unregister_state(self, state_id: str) -> None:
        self.trace.append(("discard_region_state", state_id))


class _MemoryCoverage:
    def __init__(self, trace: List[Event]):
        self.trace = trace
        self.explored: List[tuple[str, str, bool]] = []

    def mark_explored(self, state_id: str, name: str, global_scope: bool) -> None:
        self.trace.append(("memory_coverage", state_id, name, global_scope))
        self.explored.append((state_id, name, global_scope))


class _Ledger:
    def __init__(self):
        self.saved = 0

    def save(self) -> None:
        self.saved += 1

    def snapshot(self) -> Dict[str, Any]:
        return {
            "logical_calls": 0,
            "transport_attempts": 0,
            "cache_hits": 0,
            "latency_seconds": 0.0,
        }

    output_path = "memory://vlm_calls.json"


class _Registry:
    def __init__(self) -> None:
        self.removed: List[str] = []

    def known_path(self, state_id: str) -> str:
        return f"memory://{state_id}.png"

    def unregister_state(self, state_id: str) -> bool:
        self.removed.append(state_id)
        return True


class _Router:
    def __init__(self, engine: VisualTraversalEngine, trace: List[Event], target: str):
        self.engine = engine
        self.trace = trace
        self.target = target
        self.routed = False

    def route_to(
        self, _obs: Dict[str, Any], current_id: str, target_id: str
    ) -> tuple[bool, Dict[str, bytes]]:
        self.trace.append(("route", self.engine._iteration, current_id, target_id))
        self.routed = True
        return True, {"screenshot": target_id.encode("ascii")}


def _element(name: str = "Network") -> VisualElement:
    return VisualElement(
        id=7,
        name=name,
        bbox_xywh=[10, 10, 40, 20],
        center=[30, 20],
        el_type="link",
        interactive=True,
        category="navigation",
        uid=f"uid-{name.lower()}",
        region="nav_sidebar",
        region_id="r-nav",
    )


def _shot_state_id(shot: bytes) -> str:
    return shot.decode("ascii")


def _make_engine(
    elem: VisualElement,
    *,
    verdict: str = "transitioned_consistent",
    live_rebind: bool = True,
    candidate_state: str = "root",
    after_state: str = "dst",
    pre_click_state: Optional[str] = None,
    frontier_target: Optional[str] = None,
    max_actions: int = 1,
    relaunch_after_click: bool = False,
    relaunch_state: str = "root",
) -> tuple[VisualTraversalEngine, List[Event]]:
    """Build a run-loop-only engine with deterministic in-memory boundaries."""
    trace: List[Event] = []
    engine = object.__new__(VisualTraversalEngine)

    engine.app_name = "offline-app"
    engine.max_states = 10
    engine.max_actions = max_actions
    engine.graph_save_path = "memory://graph.json"
    engine.graph = _Graph(trace)
    engine.registry = _Registry()
    engine.vlm_ledger = _Ledger()
    engine.review_debug = _ReviewDebug(trace)
    engine.region_registry = _RegionCoverage(trace)
    engine.mem = _MemoryCoverage(trace)

    engine._action_count = 0
    engine._iteration = 0
    engine._visited_uids = set()
    engine._explored_groups = set()
    engine._click_failures = {}
    engine._abnormal_buttons = set()
    engine._last_off_app_kind = ""
    engine._last_off_app_reason = ""
    engine._quarantined_edges = set()
    engine._edge_dsts = {}
    engine._bfs_queue = deque()
    engine._backtrack_fail_count = 0
    engine._route_blocked_targets = set()
    engine._route_failures = {}
    engine._return_probe_status = {}
    engine._moves_without_new = 0
    engine._last_node_count = 0
    engine._preserve_initial_surface = True
    engine._settle_enabled = False
    engine._verify_navigation_effect = True
    engine._proactive_return_verification = False
    engine._is_touch = False

    engine.env = _Environment(trace, after_state.encode("ascii"))
    engine._frame_phash = lambda shot: (
        0 if verdict == "no_effect" else
        (0 if shot in {b"root", candidate_state.encode("ascii")} else 1))
    engine.router = _Router(engine, trace, frontier_target or "unused")

    engine._state_data = {}
    if frontier_target is not None:
        engine._state_data[frontier_target] = {
            "path": [{"action_type": "CLICK", "parameters": {}}],
            "replay_hints": [None],
            "elements": [elem],
            "page_name": frontier_target.title(),
        }

    if relaunch_after_click:
        def ensure_on_app(_obs):
            if not engine.env.steps:
                return _obs, False, True
            engine._last_off_app_kind = "target_missing"
            engine._last_off_app_reason = "target app window disappeared"
            return {"screenshot": relaunch_state.encode("ascii")}, True, True
        engine._ensure_on_app = ensure_on_app
    else:
        engine._ensure_on_app = lambda obs: (obs, False, True)
    engine._settle = lambda obs: obs
    engine._refresh_window_crop = lambda: None
    engine._dismiss_interruptions = lambda obs, force_first=False: obs

    def register(
        obs: Dict[str, bytes],
        path: List[Dict[str, Any]],
        replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> tuple[str, bool]:
        # The real registration boundary exposes the just-observed inventory
        # separately from durable node history.  This deterministic fake must
        # model the same contract.
        engine._last_live_observation_elements = [elem]
        state_id = _shot_state_id(obs["screenshot"])
        is_new = state_id not in engine.graph.nodes
        engine.graph.nodes.add(state_id)
        data = engine._state_data.setdefault(
            state_id,
            {
                "elements": [],
                "page_name": state_id.title(),
                "page_id": "settings-page",
                "observed_facts": {
                    "states": {"bluetooth_enabled": "off"},
                    "selected": ["bluetooth"],
                },
            },
        )
        data.setdefault("page_id", "settings-page")
        data.setdefault("observed_facts", {
            "states": {"bluetooth_enabled": "off"},
            "selected": ["bluetooth"],
        })
        data["path"] = list(path)
        data["replay_hints"] = list(replay_hints or [])
        trace.append(("register", state_id, engine._action_count))
        return state_id, is_new

    engine._register = register
    engine._router_identify = lambda obs: (
        _shot_state_id(obs["screenshot"])
        if _shot_state_id(obs["screenshot"]) in engine.graph.nodes
        else None
    )

    def reconcile(
        current_id: str,
        current_obs: Dict[str, Any],
        current_path: List[Dict[str, Any]],
        current_hints: List[Optional[Dict[str, Any]]],
    ) -> tuple[str, List[Dict[str, Any]], List[Optional[Dict[str, Any]]]]:
        engine._iteration += 1
        trace.append(("iteration", engine._iteration, current_id))
        return current_id, current_path, current_hints

    engine._reconcile_position = reconcile
    engine._log_progress = lambda: None
    engine._unvisited_candidates = lambda state_id: (
        [elem] if state_id == candidate_state and not elem.visited else []
    )

    def nearest(current_id: str) -> Optional[str]:
        if (
            frontier_target is not None
            and current_id == "root"
            and not engine.router.routed
        ):
            return frontier_target
        return None

    engine._nearest_unexplored_node = nearest
    engine._frame_state_id = lambda _obs, _elements=None: pre_click_state

    def live_center(_elem: VisualElement, _obs: Dict[str, Any]) -> Optional[List[int]]:
        trace.append(("rebind", engine._iteration, live_rebind))
        return list(_elem.center) if live_rebind else None

    engine._live_center_for = live_center
    engine._screen_wh = lambda _obs: (100, 100)
    engine._maybe_save = lambda: trace.append(("maybe_save", engine._action_count))

    real_commit = VisualTraversalEngine._commit_explored

    def commit(state_id: str, target: VisualElement, is_seed: bool) -> None:
        trace.append(("commit_start", state_id, target.name))
        real_commit(engine, state_id, target, is_seed)
        trace.append(("commit_end", state_id, target.name))

    engine._commit_explored = commit
    return engine, trace


def _event_index(trace: List[Event], event: str) -> int:
    return next(i for i, item in enumerate(trace) if item[0] == event)


def test_navigation_transaction_order() -> None:
    elem = _element("Network")
    engine, trace = _make_engine(elem)

    result = engine.run({"screenshot": b"root"})

    assert result is engine.graph
    assert engine._action_count == 1
    assert elem.visited
    assert elem.uid in engine._visited_uids
    assert engine.region_registry.is_clicked("r-nav", "Network")
    assert engine.mem.explored == [("root", "Network", True)]
    assert len(engine.graph.transitions) == 1
    edge = engine.graph.transitions[0]
    assert (edge["src"], edge["dst"]) == ("root", "dst")
    assert edge["effect_verdict"] == "transitioned_consistent"
    assert edge["landing_verified"] is True
    assert engine.graph.stop_reason == "max_actions"

    ordered = [
        "env_step",
        "register_destination",
        "commit_start",
        "region_coverage",
        "memory_coverage",
        "commit_end",
        "edge",
    ]
    positions = [
        _event_index(trace, "env_step"),
        next(i for i, item in enumerate(trace) if item[:2] == ("register", "dst")),
        _event_index(trace, "commit_start"),
        _event_index(trace, "region_coverage"),
        _event_index(trace, "memory_coverage"),
        _event_index(trace, "commit_end"),
        _event_index(trace, "edge"),
    ]
    assert positions == sorted(positions), (ordered, trace)


def test_rejected_semantic_landings_are_transactional() -> None:
    elem = _element("Target-no-effect")
    engine, _trace = _make_engine(
        elem, verdict="no_effect", after_state="root")

    engine.run({"screenshot": b"root"})

    assert engine._action_count == 1
    assert engine.graph.transitions == []
    assert not elem.visited
    assert elem.uid not in engine._visited_uids
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine._click_failures[("root", elem.uid)] == 1
    assert engine._quarantined_edges == set()


def test_navigation_no_effect_resyncs_cursor_to_known_observed_state() -> None:
    elem = _element("Dismiss Clock popup")
    engine, trace = _make_engine(
        elem,
        verdict="no_effect",
        candidate_state="clock-popup",
        after_state="clock-base",
        max_actions=2,
    )
    base_path = [{"action_type": "CLICK", "parameters": {"x": 12, "y": 34}}]
    base_hints = [{"name": "Clock", "category": "navigation"}]
    engine.graph.nodes.update({"clock-popup", "clock-base"})
    engine._state_data["clock-popup"] = {
        "path": [],
        "replay_hints": [],
        "elements": [elem],
        "page_name": "Clock popup",
    }
    engine._state_data["clock-base"] = {
        "path": list(base_path),
        "replay_hints": list(base_hints),
        "elements": [],
        "page_name": "Clock",
    }

    real_register = engine._register

    def preserve_known_base(obs, path, replay_hints=None):
        if obs["screenshot"] == b"clock-base":
            trace.append(("register", "clock-base", engine._action_count))
            return "clock-base", False
        return real_register(obs, path, replay_hints)

    cursor_snapshots: List[Event] = []
    real_reconcile = engine._reconcile_position

    def capture_cursor(current_id, current_obs, current_path, current_hints):
        cursor_snapshots.append((
            current_id,
            current_obs["screenshot"],
            list(current_path),
            list(current_hints),
        ))
        return real_reconcile(
            current_id, current_obs, current_path, current_hints)

    engine._register = preserve_known_base
    engine._reconcile_position = capture_cursor

    engine.run({"screenshot": b"clock-popup"})

    assert engine._action_count == 1
    assert engine.graph.transitions == []
    assert not elem.visited
    assert elem.uid not in engine._visited_uids
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine._click_failures[("clock-popup", elem.uid)] == 1
    assert cursor_snapshots[-1] == (
        "clock-base", b"clock-base", base_path, base_hints)
    assert not any(
        event == "quarantine_edge"
        for event, _payload in engine.review_debug.events
    )
    assert (
        "no_effect_cursor_resync",
        {
            "source_state": "clock-popup",
            "observed_state": "clock-base",
        },
    ) in engine.review_debug.events


def test_navigation_no_effect_does_not_adopt_new_observed_state() -> None:
    elem = _element("Dismiss unknown popup")
    engine, _trace = _make_engine(
        elem,
        verdict="no_effect",
        candidate_state="popup",
        after_state="untrusted-new-state",
        max_actions=2,
    )
    cursor_snapshots: List[Event] = []
    real_reconcile = engine._reconcile_position

    def capture_cursor(current_id, current_obs, current_path, current_hints):
        cursor_snapshots.append((
            current_id,
            current_obs["screenshot"],
            list(current_path),
            list(current_hints),
        ))
        return real_reconcile(
            current_id, current_obs, current_path, current_hints)

    engine._reconcile_position = capture_cursor
    engine._unvisited_candidates = lambda state_id: (
        [elem]
        if state_id == "popup" and engine._action_count == 0
        else []
    )

    engine.run({"screenshot": b"popup"})

    assert engine._action_count == 1
    assert cursor_snapshots[-1] == (
        "popup", b"untrusted-new-state", [], [])
    assert engine._click_failures[("popup", elem.uid)] == 1
    assert engine.graph.transitions == []
    assert not any(
        event == "no_effect_cursor_resync"
        for event, _payload in engine.review_debug.events
    )


def test_stranded_pre_click_source_is_quarantined_by_real_run_loop() -> None:
    elem = _element("Expand Alarm")
    engine, _trace = _make_engine(
        elem,
        pre_click_state="sibling",
        after_state="sibling-result",
    )

    engine.run({"screenshot": b"root"})

    assert engine._action_count == 1
    assert "sibling-result" in engine.graph.nodes, (
        "the physical landing must still be registered for graph coverage"
    )
    assert engine.graph.transitions == [], (
        "a click made from a known sibling must not be attributed to root"
    )
    assert not elem.visited
    assert elem.uid not in engine._visited_uids
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    events = [payload for event, payload in engine.review_debug.events
              if event == "quarantine_edge"]
    assert len(events) == 1
    assert events[0]["believed"] == "root"
    assert events[0]["actual_pre_click"] == "sibling"
    assert events[0]["dst"] == "sibling-result"


def test_failed_rebind_retries_once_then_retires_locally() -> None:
    elem = _element("Unstable target")
    engine, trace = _make_engine(
        elem,
        live_rebind=False,
        max_actions=5,
    )

    engine.run({"screenshot": b"root"})

    assert engine._action_count == 0
    assert engine.env.steps == []
    select_events = [
        payload for event, payload in engine.review_debug.events
        if event == "navigation_frontier_select"
    ]
    assert len(select_events) == 2
    assert [item["element"] for item in select_events] == [
        "Unstable target",
        "Unstable target",
    ]
    assert sum(item[0] == "rebind" for item in trace) == 2
    assert engine._click_failures[("root", elem.uid)] == 2
    assert elem.visited, "second failure must retire only the node-local candidate"
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine.graph.transitions == []
    assert engine.graph.stop_reason == "frontier_empty"


def test_current_page_scroll_retries_once_then_stops_incomplete() -> None:
    elem = _element("Already covered")
    elem.visited = True
    engine, trace = _make_engine(elem, max_actions=3)
    engine.graph.scroll_ledger = {
        "region:r-content": {
            "scope_id": "region:r-content",
            "state_ids": ["root"],
            "complete": False,
            "observations": 1,
        },
    }
    original_register = engine._register
    root_registers = 0

    def register_with_failed_scroll_retry(obs, path, replay_hints=None):
        nonlocal root_registers
        state_id, is_new = original_register(obs, path, replay_hints)
        if state_id == "root":
            root_registers += 1
            if root_registers == 2:
                engine.graph.scroll_ledger[
                    "region:r-content"]["observations"] = 2
        return state_id, is_new

    engine._register = register_with_failed_scroll_retry
    engine.run({"screenshot": b"root"})

    assert root_registers == 2, trace
    assert engine.graph.scroll_ledger[
        "region:r-content"]["observations"] == 2
    assert engine.graph.stop_reason == "scroll_incomplete"


def test_frontier_route_defers_click_to_next_iteration() -> None:
    elem = _element("Target-page action")
    engine, trace = _make_engine(
        elem,
        candidate_state="target",
        frontier_target="target",
        after_state="dst",
    )

    engine.run({"screenshot": b"root"})

    route_event = next(item for item in trace if item[0] == "route")
    iteration_events = [item for item in trace if item[0] == "iteration"]
    select_event = next(
        payload for event, payload in engine.review_debug.events
        if event == "navigation_frontier_select"
    )
    assert route_event[1] == 1, trace
    assert [item[2] for item in iteration_events] == ["root", "target"], trace
    assert select_event["node"] == "target"
    assert len(engine.env.steps) == 1
    assert len(engine.graph.transitions) == 1
    assert engine.graph.transitions[0]["src"] == "target"


def test_empty_post_click_grounding_stops_without_graph_pollution() -> None:
    elem = _element("Background")
    engine, _trace = _make_engine(elem, after_state="empty-grounding")
    normal_register = engine._register

    def fail_empty_destination(obs, path, replay_hints=None):
        if obs["screenshot"] == b"empty-grounding":
            raise PerceptionUnavailable("offline empty grounding")
        return normal_register(obs, path, replay_hints)

    engine._register = fail_empty_destination
    engine.run({"screenshot": b"root"})

    assert engine.graph.nodes == {"root"}
    assert engine.graph.transitions == []
    assert not elem.visited
    assert elem.uid not in engine._visited_uids
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine.graph.stop_reason == "perception_unavailable"
    assert engine.graph.saved >= 1


def test_app_crash_button_is_recorded_and_retired_without_edge() -> None:
    elem = _element("Sound")
    engine, trace = _make_engine(
        elem, after_state="desktop", max_actions=2, relaunch_after_click=True)

    engine.run({"screenshot": b"root"})

    assert engine._action_count == 1
    assert elem.visited
    assert elem.abnormal_reason == "app_crash"
    assert "window disappeared" in elem.abnormal_detail
    assert len(engine._abnormal_buttons) == 1
    assert len(engine.graph.abnormal_buttons) == 1
    record = engine.graph.abnormal_buttons[0]
    assert record["element_name"] == "Sound"
    assert record["reason"] == "app_crash"
    assert engine.graph.transitions == [], "a crash must never fabricate an edge"
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert sum(item[0] == "env_step" for item in trace) == 1, \
        "retired crash button must not be retried"
    assert engine.graph.stop_reason == "frontier_empty"


def test_stateful_crash_with_verified_unchanged_value_does_not_open_mutation() -> None:
    elem = _element("Bluetooth Toggle")
    elem.el_type = "checkbox"
    elem.stateful = True
    elem.state_key = "bluetooth_enabled"
    elem.state_value = "off"
    elem.effect_scope = "function_set"
    elem.reversible = True
    elem.risk = "none"
    engine, _trace = _make_engine(
        elem, after_state="desktop", max_actions=2, relaunch_after_click=True)
    engine.stateful_risk_guard = type(
        "AllowRisk", (), {"assess": lambda self, shot, target: {
            "allow": True, "risk": "none", "reason": "offline safe"}})()
    engine._state_value_on_state = lambda state_id, key: "off"

    engine.run({"screenshot": b"root"})

    assert elem.abnormal_reason == "app_crash"
    assert engine._active_state_mutation is None
    assert engine._stateful_inflight is None
    assert engine.graph.stop_reason == "frontier_empty"


def test_stateful_no_effect_discards_new_jitter_state_and_retries() -> None:
    elem = _element("Bluetooth Toggle")
    elem.el_type = "checkbox"
    elem.stateful = True
    elem.state_key = "bluetooth_enabled"
    elem.state_value = "off"
    elem.effect_scope = "function_set"
    elem.reversible = True
    elem.risk = "none"
    engine, trace = _make_engine(
        elem, after_state="root-jitter", max_actions=3)
    engine.stateful_risk_guard = type(
        "AllowRisk", (), {"assess": lambda self, shot, target: {
            "allow": True, "risk": "none", "reason": "offline safe"}})()
    engine._state_value_on_state = lambda state_id, key: "off"

    engine.run({"screenshot": b"root"})

    assert engine._action_count == 2
    assert elem.abnormal_reason == "stateful_no_effect"
    assert engine.graph.nodes == {"root"}
    assert "root-jitter" not in engine._state_data
    assert engine.graph.transitions == []
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine.graph.stop_reason == "frontier_empty"
    assert not any(
        item[0] == "iteration" and item[2] == "root-jitter"
        for item in trace
    )


def test_stateful_function_delta_ignores_inverse_but_detects_new_control() -> None:
    from gui_rewalk.src.core.visual_traversal.runtime.landing import (
        _state_value_from_elements, _stateful_function_delta,
    )

    off = _element("Mute notifications")
    off.stateful = True
    off.state_key = "chat.mute"
    off.state_value = "off"
    on = _element("Mute notifications")
    on.stateful = True
    on.state_key = "chat.mute"
    on.state_value = "on"
    extra = _element("Muted contacts")
    host = type("Host", (), {"_state_data": {
        "off": {"elements": [off]},
        "on": {"elements": [on]},
        "on-extra": {"elements": [on, extra]},
    }})()

    changed, added, removed, inverse = _stateful_function_delta(
        host, "off", "on", "chat.mute")
    assert changed is False
    assert added == removed == []
    assert inverse is on

    changed, added, removed, inverse = _stateful_function_delta(
        host, "off", "on-extra", "chat.mute")
    assert changed is True
    assert added and removed == []
    assert inverse is on

    # A fresh landing may intentionally reuse the durable node identity.  Its
    # live value and functions must still win over that node's historical list.
    changed, added, removed, inverse = _stateful_function_delta(
        host, "off", "off", "chat.mute", target_elements=[on, extra])
    assert changed is True
    assert added and removed == []
    assert inverse is on
    assert _state_value_from_elements([on], "chat.mute") == "on"


def test_known_relaunch_landing_adopts_persisted_path() -> None:
    elem = _element("Bluetooth Toggle")
    elem.el_type = "checkbox"
    elem.stateful = True
    elem.state_key = "bluetooth_enabled"
    elem.state_value = "off"
    elem.effect_scope = "function_set"
    elem.reversible = True
    elem.risk = "none"
    engine, trace = _make_engine(
        elem,
        candidate_state="bluetooth",
        frontier_target="bluetooth",
        after_state="desktop",
        max_actions=2,
        relaunch_after_click=True,
        relaunch_state="bluetooth",
    )
    engine.stateful_risk_guard = type(
        "AllowRisk", (), {"assess": lambda self, shot, target: {
            "allow": True, "risk": "none", "reason": "offline safe"}})()
    engine._state_value_on_state = lambda state_id, key: "off"

    engine.run({"screenshot": b"root"})

    assert engine.graph.nodes == {"root", "bluetooth"}
    assert engine._state_data["bluetooth"]["path"] == [
        {"action_type": "CLICK", "parameters": {}}]
    assert elem.abnormal_reason == "app_crash"
    assert engine._active_state_mutation is None
    assert engine._stateful_inflight is None
    assert engine.graph.transitions == []
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine.graph.stop_reason == "frontier_empty"
    assert any(
        item[0] == "iteration" and item[2] == "bluetooth"
        for item in trace)


def test_stateful_crash_with_unknown_value_stops_fail_closed() -> None:
    elem = _element("Bluetooth Toggle")
    elem.el_type = "checkbox"
    elem.stateful = True
    elem.state_key = "bluetooth_enabled"
    elem.state_value = "off"
    elem.effect_scope = "function_set"
    elem.reversible = True
    elem.risk = "none"
    engine, _trace = _make_engine(
        elem, after_state="desktop", max_actions=2, relaunch_after_click=True)
    engine.stateful_risk_guard = type(
        "AllowRisk", (), {"assess": lambda self, shot, target: {
            "allow": True, "risk": "none", "reason": "offline safe"}})()
    engine._state_value_on_state = lambda state_id, key: "unknown"

    engine.run({"screenshot": b"root"})

    assert engine._active_state_mutation is not None
    assert engine.graph.stop_reason == "state_restore_failed"


def test_unknown_relaunch_landing_registers_actual_node_before_fail_closed() -> None:
    elem = _element("Bluetooth Toggle")
    elem.el_type = "checkbox"
    elem.stateful = True
    elem.state_key = "bluetooth_enabled"
    elem.state_value = "off"
    elem.effect_scope = "function_set"
    elem.reversible = True
    elem.risk = "none"
    engine, _trace = _make_engine(
        elem,
        candidate_state="bluetooth",
        frontier_target="bluetooth",
        after_state="desktop",
        max_actions=2,
        relaunch_after_click=True,
        relaunch_state="recovered-unknown",
    )
    engine.stateful_risk_guard = type(
        "AllowRisk", (), {"assess": lambda self, shot, target: {
            "allow": True, "risk": "none", "reason": "offline safe"}})()
    engine._state_value_on_state = lambda state_id, key: "unknown"

    engine.run({"screenshot": b"root"})

    assert engine.graph.nodes == {"root", "bluetooth", "recovered-unknown"}
    assert engine._state_data["recovered-unknown"]["path"] == []
    assert engine._state_data["root"]["path"] == []
    assert engine._state_data["bluetooth"]["path"] == [
        {"action_type": "CLICK", "parameters": {}}]
    assert engine._active_state_mutation is not None
    assert engine.graph.transitions == []
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine.graph.stop_reason == "state_restore_failed"


def test_successful_resume_clears_stale_restore_failure_before_route_failure() -> None:
    elem = _element("Target")
    engine, trace = _make_engine(
        elem,
        candidate_state="target",
        frontier_target="target",
        max_actions=1,
    )
    engine.graph.nodes.update({"root", "target"})
    engine._state_data["root"] = {
        "path": [],
        "replay_hints": [],
        "elements": [],
        "page_name": "Root",
    }
    engine.graph.stop_reason = "state_restore_failed"
    before_nodes = set(engine.graph.nodes)
    before_paths = {
        state_id: list(data.get("path") or [])
        for state_id, data in engine._state_data.items()
    }

    def fail_route(obs, current_id, target_id):
        engine.router.routed = True
        trace.append(("ordinary_route_failed", current_id, target_id))
        return False, obs

    engine.router.route_to = fail_route
    engine.run({"screenshot": b"root"})

    assert engine._backtrack_fail_count == 1
    assert ("unreachable", "target") not in trace
    assert engine._route_blocked_targets == {"target"}
    assert engine._route_failures[("root", "target")]["status"] == "retryable"
    assert engine.graph.nodes == before_nodes
    assert {
        state_id: list(data.get("path") or [])
        for state_id, data in engine._state_data.items()
    } == before_paths
    assert engine.graph.stop_reason == "routing_incomplete"


def main() -> int:
    tests = [
        test_navigation_transaction_order,
        test_rejected_semantic_landings_are_transactional,
        test_navigation_no_effect_resyncs_cursor_to_known_observed_state,
        test_navigation_no_effect_does_not_adopt_new_observed_state,
        test_transitioned_inconsistent_returns_to_source_before_retrying,
        test_inconsistent_new_landing_is_discarded_when_source_restore_fails,
        test_stranded_pre_click_source_is_quarantined_by_real_run_loop,
        test_failed_rebind_retries_once_then_retires_locally,
        test_current_page_scroll_retries_once_then_stops_incomplete,
        test_frontier_route_defers_click_to_next_iteration,
        test_empty_post_click_grounding_stops_without_graph_pollution,
        test_app_crash_button_is_recorded_and_retired_without_edge,
        test_stateful_crash_with_verified_unchanged_value_does_not_open_mutation,
        test_stateful_no_effect_discards_new_jitter_state_and_retries,
        test_known_relaunch_landing_adopts_persisted_path,
        test_stateful_crash_with_unknown_value_stops_fail_closed,
        test_unknown_relaunch_landing_does_not_add_node,
        test_successful_resume_clears_stale_restore_failure_before_route_failure,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print("PASS visual run-loop state-machine characterization (offline, no VM/VLM)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
