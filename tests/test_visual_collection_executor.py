"""Offline contracts for the screenshot-only visual collection executor.

No VM, model, network, screenshot decoder, or filesystem fixture is used.  The
fake adapters expose opaque observations and deterministic visual identities.
"""

from __future__ import annotations

import sys
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional

import networkx as nx


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_rewalk.src.core.scenario.visual_collection_executor import (
    VLMCompletionVerifier,
    VisualCollectionExecutor,
)


class _Adapter:
    def __init__(
        self,
        app_id: str,
        node: str,
        transitions: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.app_id = app_id
        self.current_node = node
        self.transitions: Dict[str, deque[str]] = {}
        for action, destinations in (transitions or {}).items():
            if isinstance(destinations, str):
                destinations = [destinations]
            self.transitions[action] = deque(destinations)
        self.activations = 0
        self.grounded: list[str] = []
        self.executed: list[str] = []
        self.calls: list[str] = []

    def activate(self) -> None:
        self.activations += 1
        self.calls.append("activate")

    def capture(self) -> Dict[str, str]:
        self.calls.append("capture")
        return {
            "app_id": self.app_id,
            "node": self.current_node,
            "frame": f"{self.app_id}:{self.current_node}:{len(self.calls)}",
        }

    def identify(self, observation: Mapping[str, str]) -> str:
        self.calls.append("identify")
        return observation["node"]

    def ground(self, action_spec: Mapping[str, Any], _observation: Any) -> Any:
        self.calls.append("ground")
        if action_spec["kind"] == "graph_edge":
            action = action_spec["edge"].get("action")
        else:
            action = action_spec["capability_ref"].get("action") or action_spec["ref_id"]
        if not action:
            return None
        self.grounded.append(str(action))
        return {"action": str(action)}

    def execute(self, grounded_action: Mapping[str, str]) -> None:
        self.calls.append("execute")
        action = grounded_action["action"]
        self.executed.append(action)
        destinations = self.transitions.get(action)
        if destinations:
            self.current_node = destinations[0]
            if len(destinations) > 1:
                destinations.popleft()

    def settle(self, _execution_result: Any = None) -> None:
        self.calls.append("settle")


class _Verifier:
    def __init__(self, failed_refs: Iterable[str] = (), final: bool = True) -> None:
        self.failed_refs = set(failed_refs)
        self.final = final
        self.ref_order: list[str] = []
        self.final_calls = 0

    def verify_ref(self, ref, _before, _after, _context):
        self.ref_order.append(ref["ref_id"])
        return {
            "complete": ref["ref_id"] not in self.failed_refs,
            "reason": "fake semantic verdict",
        }

    def verify_final(self, _instruction, _observation, _context):
        self.final_calls += 1
        return {"complete": self.final, "reason": "fake final verdict"}


class _OutcomeVerifier(_Verifier):
    def __init__(self, observed_outcome: Any) -> None:
        super().__init__()
        self.observed_outcome = observed_outcome

    def verify_ref(self, ref, _before, _after, _context):
        self.ref_order.append(ref["ref_id"])
        return {
            "complete": True,
            "observed_outcome": self.observed_outcome,
            "changed": True,
            "reason": "fake directional verdict",
        }


def _graph(*edges: tuple[str, str, str, int]) -> nx.DiGraph:
    graph = nx.DiGraph()
    for source, target, action, action_steps in edges:
        graph.add_edge(
            source,
            target,
            action=action,
            element_label=action,
            action_steps=action_steps,
        )
    return graph


def _ref(
    ref_id: str,
    app_id: str,
    node_id: str,
    *,
    action: Optional[str] = None,
    target_node: Optional[str] = None,
    requires=None,
    depends_on=None,
    action_steps: int = 1,
    desired_outcome: Any = None,
) -> Dict[str, Any]:
    value = {
        "ref_id": ref_id,
        "name": ref_id,
        "app_id": app_id,
        "node_id": node_id,
        "target_node": target_node or node_id,
        "action": action or f"do_{ref_id}",
        "requires": requires or [],
        "depends_on": depends_on or [],
        "params": {"value": ref_id},
        "action_steps": action_steps,
    }
    if desired_outcome is not None:
        value["desired_outcome"] = desired_outcome
    return value


def test_directional_outcome_is_recorded_and_audited() -> None:
    adapter = _Adapter("app", "page", {"toggle": "page"})
    executor = VisualCollectionExecutor(
        {"app": _graph()}, {"app": adapter}, _OutcomeVerifier(True)
    )

    result = executor.execute(
        {
            "instruction": "enable the setting",
            "capability_refs": [
                _ref(
                    "toggle",
                    "app",
                    "page",
                    action="toggle",
                    desired_outcome=True,
                )
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert result["agent_audit"]["agent_failure"] is False
    step = result["trajectory"][0]
    assert step["effect"] == {
        "desired_outcome": True,
        "observed_outcome": True,
        "had_effect": True,
    }
    assert step["verification"]["outcome_match"] is True

def test_blank_target_uses_effect_verification_for_variant_landing() -> None:
    adapter = _Adapter("app", "before", {"save": "after"})
    graph = _graph()
    graph.add_nodes_from(["before", "after"])
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, _Verifier()
    )
    ref = _ref("save", "app", "before", action="save")
    ref["target_node"] = ""

    result = executor.execute(
        {"instruction": "save the change", "capability_refs": [ref]},
        initial_app_id="app",
    )

    assert result["success"] is True
    assert result["ref_results"][0]["arrived_node"] == "after"


def test_capability_routes_to_the_nearest_recorded_entry_surface() -> None:
    graph = _graph(
        ("root", "near", "go_near", 1),
        ("root", "middle", "go_middle", 1),
        ("middle", "far", "go_far", 1),
    )
    adapter = _Adapter("app", "root", {
        "go_near": "near",
        "go_middle": "middle",
        "go_far": "far",
        "do_start": "near",
    })
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, _Verifier())
    ref = _ref("start", "app", "far", action="do_start")
    ref["target_node"] = ""
    ref["entry_surfaces"] = [
        {"state_id": "far"},
        {"state_id": "near"},
    ]

    result = executor.execute(
        {"instruction": "start", "capability_refs": [ref]},
        initial_app_id="app",
    )

    assert result["success"] is True
    assert adapter.executed == ["go_near", "do_start"]
    assert result["ref_results"][0]["entry_node"] == "near"
    assert result["trajectory"][-1]["action_spec"][
        "capability_ref"]["node_id"] == "near"



def test_inverse_direction_fails_ref_and_agent_audit() -> None:
    adapter = _Adapter("app", "page", {"toggle": "page"})
    executor = VisualCollectionExecutor(
        {"app": _graph()}, {"app": adapter}, _OutcomeVerifier(False)
    )

    result = executor.execute(
        {
            "instruction": "enable the setting",
            "capability_refs": [
                _ref(
                    "toggle",
                    "app",
                    "page",
                    action="toggle",
                    desired_outcome=True,
                )
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is False
    assert result["final_status"] == "capability_failed"
    assert result["agent_audit"]["agent_failure"] is True
    codes = {issue["code"] for issue in result["agent_audit"]["issues"]}
    assert "wrong_outcome" in codes
    assert "verification_failed" in codes
    verification = result["trajectory"][0]["verification"]
    assert verification["complete"] is False
    assert verification["outcome_match"] is False


def test_directional_verifier_must_report_observed_outcome() -> None:
    adapter = _Adapter("app", "page", {"toggle": "page"})
    executor = VisualCollectionExecutor(
        {"app": _graph()}, {"app": adapter}, _Verifier()
    )

    result = executor.execute(
        {
            "instruction": "enable the setting",
            "capability_refs": [
                _ref(
                    "toggle",
                    "app",
                    "page",
                    action="toggle",
                    desired_outcome=True,
                )
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is False
    verification = result["trajectory"][0]["verification"]
    assert verification["complete"] is False
    assert verification["reason"] == \
        "directional capability verification omitted observed_outcome"


def test_unordered_refs_choose_minimum_actual_gui_action_count() -> None:
    graph = _graph(
        ("start", "near", "go_near", 1),
        ("start", "far", "expensive_far", 5),
        ("near", "far", "near_to_far", 1),
        ("far", "near", "far_to_near", 10),
    )
    adapter = _Adapter(
        "app",
        "start",
        {
            "go_near": "near",
            "expensive_far": "far",
            "near_to_far": "far",
            "far_to_near": "near",
            "do_near": "near",
            "do_far": "far",
        },
    )
    verifier = _Verifier()
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, verifier
    )

    result = executor.execute(
        {
            "instruction_id": "MIN",
            "instruction": "complete both functions",
            # Deliberately put the expensive destination first.
            "capability_refs": [
                _ref("far", "app", "far"),
                _ref("near", "app", "near"),
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert verifier.ref_order == ["near", "far"]
    assert adapter.executed == ["go_near", "do_near", "near_to_far", "do_far"]
    assert result["total_action_steps"] == 4
    assert all(step["committed"] for step in result["trajectory"])


def test_weighted_route_uses_action_steps_not_fewest_edge_count() -> None:
    graph = _graph(
        ("root", "target", "one_expensive_hop", 7),
        ("root", "middle", "cheap_one", 1),
        ("middle", "target", "cheap_two", 1),
    )
    adapter = _Adapter(
        "app",
        "root",
        {
            "one_expensive_hop": "target",
            "cheap_one": "middle",
            "cheap_two": "target",
            "finish": "target",
        },
    )
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, _Verifier()
    )

    result = executor.execute(
        {
            "instruction": "finish",
            "capability_refs": [
                _ref("finish", "app", "target", action="finish")
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert adapter.executed == ["cheap_one", "cheap_two", "finish"]
    assert result["total_action_steps"] == 3


def test_scheduler_includes_declared_prerequisite_setup_cost() -> None:
    graph = _graph()
    adapter = _Adapter(
        "app", "page",
        {"do_expensive": "page", "do_cheap": "page"},
    )
    verifier = _Verifier()
    expensive = _ref(
        "expensive", "app", "page", action="do_expensive",
        requires=[{
            "kind": "resource",
            "fact": "fixture_exists",
            "resource_slot": "fixture_ref",
            "setup_recipe": [{
                "recipe_id": "create_fixture",
                "estimated_gui_actions": 5,
                "actions": [{"action": "create"}],
            }],
        }],
    )
    cheap = _ref("cheap", "app", "page", action="do_cheap")
    result = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, verifier,
        precondition_resolver=lambda *_args: {"satisfied": True},
    ).execute(
        {
            "instruction": "do both functions",
            "capability_refs": [expensive, cheap],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert verifier.ref_order == ["cheap", "expensive"]


def test_explicit_dependency_order_is_respected() -> None:
    graph = _graph(
        ("root", "first_page", "to_first", 3),
        ("root", "second_page", "to_second", 1),
        ("first_page", "second_page", "first_to_second", 1),
    )
    adapter = _Adapter(
        "app",
        "root",
        {
            "to_first": "first_page",
            "to_second": "second_page",
            "first_to_second": "second_page",
            "do_first": "first_page",
            "do_second": "second_page",
        },
    )
    verifier = _Verifier()
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, verifier
    )

    result = executor.execute(
        {
            "instruction": "first, then second",
            "capability_refs": [
                _ref("first", "app", "first_page"),
                # A ref id in requires is a dependency, not a runtime predicate.
                _ref("second", "app", "second_page", requires=["first"]),
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert verifier.ref_order == ["first", "second"]
    assert adapter.executed == ["to_first", "do_first", "first_to_second", "do_second"]


def test_runtime_precondition_satisfied_already_complete_and_unsatisfied_skip() -> None:
    graph = _graph()

    satisfied_adapter = _Adapter("app", "page", {"do_edit": "page"})
    satisfied = VisualCollectionExecutor(
        {"app": graph},
        {"app": satisfied_adapter},
        _Verifier(),
        precondition_resolver=lambda requirement, _ref, _context: {
            "satisfied": requirement == "unlocked",
            "evidence": "runtime gate checked",
            "gui_action_count": 2,
            "action_events": [
                {
                    "action_id": "unlock_click",
                    "action_spec": {"action_type": "CLICK"},
                    "action_steps": 1,
                    "committed": True,
                },
                {
                    "action_id": "confirm_click",
                    "action_spec": {"action_type": "CLICK"},
                    "action_steps": 1,
                    "committed": True,
                },
            ],
            "world_facts": {"authorized": True},
            "resource_bindings": {"session": "runtime-session"},
        },
    ).execute(
        {
            "instruction": "edit protected setting",
            "capability_refs": [
                _ref("edit", "app", "page", action="do_edit", requires=["unlocked"])
            ],
        },
        initial_app_id="app",
    )
    assert satisfied["success"] is True
    assert satisfied_adapter.executed == ["do_edit"]
    assert satisfied["total_action_steps"] == 3
    precondition_steps = [
        step for step in satisfied["trajectory"]
        if step["kind"] == "precondition"
    ]
    assert [step["action_id"] for step in precondition_steps] == [
        "unlock_click", "confirm_click"
    ]
    assert [step["step"] for step in satisfied["trajectory"]] == [0, 1, 2]
    assert satisfied["blackboard"] == {
        "authorized": True,
        "session": "runtime-session",
    }

    already_adapter = _Adapter("app", "page")
    already = VisualCollectionExecutor(
        {"app": graph},
        {"app": already_adapter},
        _Verifier(),
        precondition_resolver=lambda *_args: {
            "satisfied": True,
            "already_complete": True,
            "evidence": "goal visible before action",
        },
    ).execute(
        {
            "instruction": "ensure protected setting is enabled",
            "capability_refs": [
                _ref("ensure", "app", "page", requires=["unlocked"])
            ],
        },
        initial_app_id="app",
    )
    assert already["success"] is True
    assert already_adapter.executed == []
    assert already["total_action_steps"] == 0
    assert already["ref_results"][0]["status"] == "completed_precondition_skip"

    blocked_adapter = _Adapter("app", "page", {"do_edit": "page"})
    blocked = VisualCollectionExecutor(
        {"app": graph},
        {"app": blocked_adapter},
        _Verifier(),
        precondition_resolver=lambda *_args: {
            "satisfied": False,
            "reason": "credential unavailable",
        },
    ).execute(
        {
            "instruction": "edit protected setting",
            "capability_refs": [
                _ref("edit", "app", "page", action="do_edit", requires=["unlocked"])
            ],
        },
        initial_app_id="app",
    )
    assert blocked["success"] is False
    assert blocked_adapter.executed == []
    assert blocked["total_action_steps"] == 0
    assert blocked["ref_results"][0]["status"] == "skipped_precondition"


def test_precondition_is_checked_on_entry_surface_when_route_is_available() -> None:
    graph = _graph(("root", "protected", "open_protected", 1))
    adapter = _Adapter(
        "app", "root",
        {"open_protected": "protected", "do_edit": "protected"},
    )
    seen_nodes = []

    def resolve(_requirement, _ref_value, context):
        seen_nodes.append(context["current_node_id"])
        return {"satisfied": True}

    result = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, _Verifier(),
        precondition_resolver=resolve,
    ).execute(
        {
            "instruction": "edit unlocked setting",
            "capability_refs": [
                _ref("edit", "app", "protected", requires=["unlocked"])
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert seen_nodes == ["protected"]
    assert adapter.executed == ["open_protected", "do_edit"]


def test_unreachable_resource_surface_resolves_gate_then_replans() -> None:
    graph = _graph()
    graph.add_nodes_from(["empty", "populated"])
    adapter = _Adapter("clock", "empty", {"open_alarm": "populated"})

    def create_alarm(_requirement, _ref_value, context):
        assert context["current_node_id"] == "empty"
        adapter.current_node = "populated"
        return {
            "satisfied": True,
            "gui_action_count": 1,
            "action_events": [{
                "action_id": "create_alarm",
                "action_spec": {"action_type": "CLICK"},
                "action_steps": 1,
                "committed": True,
            }],
            "resource_bindings": {"alarm_ref": "08:00 test alarm"},
        }

    result = VisualCollectionExecutor(
        {"clock": graph}, {"clock": adapter}, _Verifier(),
        precondition_resolver=create_alarm,
    ).execute(
        {
            "instruction": "open the existing alarm function",
            "capability_refs": [
                _ref(
                    "open_alarm", "clock", "populated",
                    action="open_alarm", requires=[{
                        "kind": "resource",
                        "fact": "alarm_exists",
                        "resource_slot": "alarm_ref",
                    }],
                )
            ],
        },
        initial_app_id="clock",
    )

    assert result["success"] is True
    assert result["blackboard"]["alarm_ref"] == "08:00 test alarm"
    assert result["total_action_steps"] == 2
    assert [step["kind"] for step in result["trajectory"]] == [
        "precondition", "capability"
    ]


def test_run_owned_precondition_resources_are_cleaned_after_verification() -> None:
    class Resolver:
        def __init__(self):
            self.action_events = []

        def __call__(self, *_args):
            self.action_events.append({
                "action_id": "create_fixture",
                "action_spec": {"action_type": "CLICK"},
                "action_steps": 1,
                "committed": True,
            })
            return {
                "satisfied": True,
                "gui_action_count": 1,
                "action_events": list(self.action_events),
            }

        def cleanup(self):
            self.action_events.append({
                "action_id": "delete_fixture",
                "phase": "cleanup",
                "action_spec": {"action_type": "CLICK"},
                "action_steps": 1,
                "committed": True,
            })
            return {
                "status": "complete",
                "gui_action_count": 1,
                "results": [],
            }

    graph = _graph()
    adapter = _Adapter("clock", "page", {"edit": "page"})
    result = VisualCollectionExecutor(
        {"clock": graph}, {"clock": adapter}, _Verifier(),
        precondition_resolver=Resolver(),
    ).execute(
        {
            "instruction": "edit test alarm",
            "capability_refs": [
                _ref("edit", "clock", "page", action="edit",
                     requires=["alarm_exists"])
            ],
        },
        initial_app_id="clock",
    )

    assert result["success"] is True
    assert result["total_action_steps"] == 2
    assert result["cleanup_action_steps"] == 1
    assert result["cleanup"]["status"] == "complete"
    assert result["trajectory"][-1]["kind"] == "precondition_cleanup"
    assert result["trajectory"][-1]["action_id"] == "delete_fixture"


def test_partial_dynamic_execution_is_retained_as_uncommitted_action_evidence() -> None:
    class PartialAdapter(_Adapter):
        def ground(self, _action_spec, _observation):
            return {
                "dynamic_recipe": [{"action": "first"}, {"action": "second"}],
                "gui_action_count": 2,
                "_executed_gui_actions": 0,
            }

        def execute(self, grounded_action):
            self.executed.append("first")
            grounded_action["_executed_gui_actions"] = 1
            self._last_obs = self.capture()
            raise RuntimeError("second dynamic step could not be grounded")

    adapter = PartialAdapter("app", "page")
    result = VisualCollectionExecutor(
        {"app": _graph()}, {"app": adapter}, _Verifier(),
    ).execute(
        {
            "instruction": "perform two-step function",
            "capability_refs": [
                _ref("multi", "app", "page", action_steps=2)
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is False
    assert result["total_action_steps"] == 1
    assert len(result["trajectory"]) == 1
    assert result["trajectory"][0]["committed"] is False
    assert result["trajectory"][0]["status"] == "execution_failed"
    assert result["trajectory"][0]["action_steps"] == 1


def test_application_login_capability_requires_user_without_gui_actions() -> None:
    adapter = _Adapter("vscode", "account", {"sign_in": "account"})
    ref = _ref("sign_in", "vscode", "account", action="sign_in")
    ref["name"] = "Sign in to Settings Sync"
    ref["execution_recipe"] = [{
        "action_type": "CLICK",
        "selector": {"element_label": "Sign in"},
    }]
    result = VisualCollectionExecutor(
        {"vscode": _graph()}, {"vscode": adapter}, _Verifier(),
    ).execute(
        {"instruction": "sign in", "capability_refs": [ref]},
        initial_app_id="vscode",
    )

    assert result["success"] is False
    assert result["ref_results"][0]["status"] == "needs_user"
    assert adapter.executed == []
    assert result["total_action_steps"] == 0


def test_cross_app_switch_is_one_step_and_graphs_remain_separate() -> None:
    graphs = {"app_a": _graph(), "app_b": _graph()}
    adapter_a = _Adapter("app_a", "a_home", {"do_a": "a_home"})
    adapter_b = _Adapter("app_b", "b_home", {"do_b": "b_home"})
    verifier = _Verifier()
    executor = VisualCollectionExecutor(
        graphs, {"app_a": adapter_a, "app_b": adapter_b}, verifier
    )

    result = executor.execute(
        {
            "instruction": "do A, then B",
            "fixed_order": True,
            "capability_refs": [
                _ref("a", "app_a", "a_home", action="do_a"),
                _ref("b", "app_b", "b_home", action="do_b"),
            ],
        },
        initial_app_id="app_a",
    )

    assert result["success"] is True
    assert result["app_switches"] == 1
    assert result["total_action_steps"] == 3  # A action + switch + B action
    switch = next(step for step in result["trajectory"] if step["kind"] == "app_switch")
    assert switch["graph_provenance"] == {
        "kind": "cross_app_boundary",
        "source_app_id": "app_a",
        "target_app_id": "app_b",
        "graphs_merged": False,
    }
    assert graphs["app_a"] is not graphs["app_b"]


def test_navigation_derailment_replans_from_actual_identified_node() -> None:
    graph = _graph(
        ("root", "target", "planned_direct", 1),
        ("detour", "target", "recover_from_detour", 1),
    )
    adapter = _Adapter(
        "app",
        "root",
        {
            "planned_direct": "detour",
            "recover_from_detour": "target",
            "finish": "target",
        },
    )
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, _Verifier(), max_replans=2
    )

    result = executor.execute(
        {
            "instruction": "finish after recovering",
            "capability_refs": [
                _ref("finish", "app", "target", action="finish")
            ],
        },
        initial_app_id="app",
    )

    assert result["success"] is True
    assert adapter.executed == [
        "planned_direct", "recover_from_detour", "finish", "finish"]
    assert result["route_collection_attempt"] == 2
    assert result["discarded_route_attempts"] == [{
        "attempt": 1,
        "final_status": "complete",
        "action_steps": 3,
        "route_corrections": [{
            "app_id": "app", "source": "root",
            "predicted_target": "target", "actual_target": "detour",
            "route_context": "", "edge_key": None, "persisted": True,
        }],
    }]
    route = result["ref_results"][0]["route_provenance"]
    assert route == []
    assert result["total_action_steps"] == 1
    assert [step["kind"] for step in result["trajectory"]] == ["capability"]


def test_vlm_ref_failure_never_commits_capability_or_success() -> None:
    graph = _graph()
    adapter = _Adapter("app", "page", {"do_sensitive": "page"})
    verifier = _Verifier(failed_refs={"sensitive"}, final=True)
    executor = VisualCollectionExecutor(
        {"app": graph}, {"app": adapter}, verifier
    )

    result = executor.execute(
        {
            "instruction": "perform sensitive operation",
            "capability_refs": [
                _ref("sensitive", "app", "page", action="do_sensitive")
            ],
        },
        initial_app_id="app",
    )

    assert adapter.executed == ["do_sensitive"]
    assert result["success"] is False
    assert result["final_status"] == "capability_failed"
    assert result["completed_refs"] == []
    assert result["ref_results"][0]["committed"] is False
    assert result["trajectory"][-1]["committed"] is False
    assert verifier.final_calls == 1
    assert result["total_action_steps"] == 1


def test_simple_vlm_verifier_is_explicit_and_fail_closed() -> None:
    class _Agent:
        def __init__(self, response: str) -> None:
            self.response = response

        def predict_mm(self, _prompt, _images):
            return self.response, 0, 0

    approved = VLMCompletionVerifier(_Agent('{"complete": true, "reason": "visible"}'))
    denied = VLMCompletionVerifier(_Agent("not valid JSON"))

    assert approved.verify_final({"instruction": "x"}, "frame", {})["complete"] is True
    assert denied.verify_final({"instruction": "x"}, "frame", {})["complete"] is False
