from __future__ import annotations

import json

import networkx as nx
import pytest

from gui_rewalk.src.core.scenario.function_collection_research import (
    FunctionCollectionCoordinator,
    FunctionInstructionDesigner,
    FunctionPlanError,
    GoalCompletionJudge,
    PageArrivalJudge,
    ShortestFunctionPlanner,
    validate_selected_capabilities,
)


FUNCTIONS = [{
    "name": "A",
    "description": "Function A.",
    "region_id": "r-a",
    "parameters": [{"name": "level", "type": "ordinal", "values": ["min", "max"]}],
    "locations": ["a", "z"],
}, {
    "name": "B",
    "description": "Function B.",
    "region_id": "r-b",
    "parameters": [{"name": "enabled", "type": "boolean", "values": [False, True]}],
    "locations": ["b"],
}]

A = {"region_id": "r-a", "name": "A", "parameters": {"level": "max"}}
B = {"region_id": "r-b", "name": "B", "parameters": {"enabled": True}}


def _graph() -> nx.DiGraph:
    graph = nx.DiGraph()
    graph.add_node("s", action_path_from_root=[])
    graph.add_nodes_from(["a", "z", "b", "x", "c"])
    graph.add_edges_from([
        ("s", "b"), ("b", "z"),
        ("s", "x"), ("x", "a"), ("a", "b"), ("z", "b"),
    ])
    return graph


def test_parameter_validation_rejects_unknown_or_illegal_values():
    assert validate_selected_capabilities([A], FUNCTIONS) == [A]
    with pytest.raises(FunctionPlanError, match="illegal value"):
        validate_selected_capabilities([
            {**A, "parameters": {"level": "roughly-high"}}
        ], FUNCTIONS)
    with pytest.raises(FunctionPlanError, match="parameter names"):
        validate_selected_capabilities([
            {**A, "parameters": {"position": "max"}}
        ], FUNCTIONS)


def test_planner_enumerates_function_order_and_multiple_locations():
    plan = ShortestFunctionPlanner(_graph(), FUNCTIONS).plan([A, B])
    assert [item["name"] for item in plan["execution_order"]] == ["B", "A"]
    assert [item["node_id"] for item in plan["execution_order"]] == ["b", "z"]
    assert plan["total_hops"] == 2
    assert plan["legs"][0]["route_nodes"] == ["s", "b"]
    assert plan["legs"][1]["route_nodes"] == ["b", "z"]


def test_order_constraint_filters_shorter_but_invalid_order():
    plan = ShortestFunctionPlanner(_graph(), FUNCTIONS).plan(
        [A, B], order_constraints=[{"before": "A", "after": "B"}])
    assert [item["name"] for item in plan["execution_order"]] == ["A", "B"]
    assert [item["node_id"] for item in plan["execution_order"]] == ["a", "b"]
    assert plan["total_hops"] == 3


class _QueueVLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.prompts = []
        self.images = []

    def predict_mm(self, prompt, images):
        self.prompts.append(prompt)
        self.images.append(images)
        return json.dumps(self.responses.pop(0)), 0, 0, 0


def test_conditional_uses_only_chosen_branch_and_words_after_planning():
    vlm = _QueueVLM([{
        "condition": "A is already set",
        "true_branch": [A],
        "false_branch": [B],
    }, {
        "instruction": "If A is already set, set A to maximum; otherwise enable B.",
    }])
    designer = FunctionInstructionDesigner(vlm)
    result = designer.design(
        FUNCTIONS, ShortestFunctionPlanner(_graph(), FUNCTIONS), branch_taken=False)
    assert result["branch_taken"] is False
    assert result["selected_capabilities"] == [B]
    assert [item["name"] for item in result["plan"]["execution_order"]] == ["B"]
    assert result["instruction"] == (
        "If A is already set, set A to maximum; otherwise enable B.")
    assert "Do not write the final instruction yet" in vlm.prompts[0]
    assert "Ordered functions" in vlm.prompts[1]
    assert '"name": "B"' in vlm.prompts[1]
    assert '"true_branch"' in vlm.prompts[1]
    assert '"false_branch"' in vlm.prompts[1]


def test_ordinary_instruction_wording_receives_the_planned_shortest_order():
    vlm = _QueueVLM([{
        "selected_capabilities": [A, B],
    }, {
        "instruction": "Enable B, then set A to maximum.",
    }])
    result = FunctionInstructionDesigner(vlm).design(
        FUNCTIONS, ShortestFunctionPlanner(_graph(), FUNCTIONS))
    assert [item["name"] for item in result["plan"]["execution_order"]] == ["B", "A"]
    ordered_prompt = vlm.prompts[1]
    assert ordered_prompt.index('"name": "B"') < ordered_prompt.index('"name": "A"')


def test_page_and_goal_judges_are_strict_booleans():
    page_vlm = _QueueVLM([{"arrived": True}, {"arrived": "yes"}])
    goal_vlm = _QueueVLM([{"complete": False}, {"complete": True}])
    page = PageArrivalJudge(page_vlm)
    goal = GoalCompletionJudge(goal_vlm)
    assert page.arrived("live", "target") is True
    assert page.arrived("live", "target") is False
    assert page_vlm.images[0] == ["live", "target"]
    assert goal.complete("A", {"level": "max"}, "shot") is False
    assert goal.complete("A", {"level": "max"}, "shot") is True


def test_coordinator_stops_guidance_repeats_goal_and_replans():
    graph = nx.DiGraph()
    graph.add_node("s", action_path_from_root=[])
    graph.add_edges_from([("s", "a"), ("a", "b")])
    functions = [{**FUNCTIONS[0], "locations": ["a"]}, FUNCTIONS[1]]
    planner = ShortestFunctionPlanner(graph, functions)
    arrival = PageArrivalJudge(_QueueVLM([{"arrived": True}, {"arrived": True}]))
    goal = GoalCompletionJudge(_QueueVLM([
        {"complete": False}, {"complete": True}, {"complete": True},
    ]))
    coordinator = FunctionCollectionCoordinator(
        planner, [A, B], {"a": "page-a", "b": "page-b"}, arrival, goal)

    assert coordinator.navigation_guidance == {
        "target_node": "a", "route_nodes": ["s", "a"]}
    assert coordinator.check_arrival("live-a") is True
    assert coordinator.phase == "execution"
    assert coordinator.navigation_guidance is None
    assert coordinator.check_goal("not-yet") is False
    assert coordinator.phase == "execution"
    assert coordinator.check_goal("done-a", current_node="a") is True
    assert coordinator.phase == "navigation"
    assert coordinator.navigation_guidance == {
        "target_node": "b", "route_nodes": ["a", "b"]}
    assert coordinator.check_arrival("live-b") is True
    assert coordinator.check_goal("done-b", current_node="b") is True
    assert coordinator.phase == "complete"


def test_coordinator_fails_simply_when_replan_has_no_route():
    graph = nx.DiGraph()
    graph.add_node("s", action_path_from_root=[])
    graph.add_edges_from([("s", "a"), ("a", "b")])
    graph.add_node("lost")
    functions = [{**FUNCTIONS[0], "locations": ["a"]}, FUNCTIONS[1]]
    coordinator = FunctionCollectionCoordinator(
        ShortestFunctionPlanner(graph, functions),
        [A, B],
        {"a": "page-a", "b": "page-b"},
        PageArrivalJudge(_QueueVLM([{"arrived": True}])),
        GoalCompletionJudge(_QueueVLM([{"complete": True}])),
    )
    coordinator.check_arrival("live-a")
    assert coordinator.check_goal("done-a", current_node="lost") is True
    assert coordinator.phase == "failed"
    assert "no directed route" in coordinator.error


def test_coordinator_keeps_remaining_order_constraints_when_replanning():
    graph = nx.DiGraph()
    graph.add_node("s", action_path_from_root=[])
    graph.add_edges_from([
        ("s", "a"), ("a", "c"), ("c", "b"),
        ("a", "x"), ("x", "b"), ("b", "c"),
    ])
    functions = [{
        "name": "A", "description": "A.", "region_id": "r-a",
        "parameters": [], "locations": ["a"],
    }, {
        "name": "B", "description": "B.", "region_id": "r-b",
        "parameters": [], "locations": ["b"],
    }, {
        "name": "C", "description": "C.", "region_id": "r-c",
        "parameters": [], "locations": ["c"],
    }]
    selected = [
        {"region_id": "r-a", "name": "A", "parameters": {}},
        {"region_id": "r-b", "name": "B", "parameters": {}},
        {"region_id": "r-c", "name": "C", "parameters": {}},
    ]
    constraints = [
        {"before": "A", "after": "B"},
        {"before": "A", "after": "C"},
        {"before": "B", "after": "C"},
    ]
    coordinator = FunctionCollectionCoordinator(
        ShortestFunctionPlanner(graph, functions),
        selected,
        {"a": "page-a", "b": "page-b", "c": "page-c"},
        PageArrivalJudge(_QueueVLM([{"arrived": True}])),
        GoalCompletionJudge(_QueueVLM([{"complete": True}])),
        order_constraints=constraints,
    )

    coordinator.check_arrival("live-a")
    assert coordinator.check_goal("done-a", current_node="a") is True
    assert coordinator.phase == "navigation"
    assert coordinator.navigation_guidance == {
        "target_node": "b", "route_nodes": ["a", "c", "b"]}


def test_planner_supports_five_functions_and_rejects_six():
    graph = nx.DiGraph()
    graph.add_node("s", action_path_from_root=[])
    graph.add_edges_from([
        ("s", "a"), ("a", "b"), ("b", "c"), ("c", "d"), ("d", "e"),
    ])
    functions = [{
        "name": name,
        "description": f"Function {name}.",
        "region_id": f"r-{name.lower()}",
        "parameters": [],
        "locations": [name.lower()],
    } for name in "ABCDE"]
    selected = [{
        "region_id": item["region_id"],
        "name": item["name"],
        "parameters": {},
    } for item in functions]

    plan = ShortestFunctionPlanner(graph, functions).plan(selected)
    assert [item["name"] for item in plan["execution_order"]] == list("ABCDE")
    assert plan["total_hops"] == 5

    sixth = {
        "name": "F", "description": "Function F.", "region_id": "r-f",
        "parameters": [], "locations": ["e"],
    }
    with pytest.raises(FunctionPlanError, match="1 to 5"):
        validate_selected_capabilities(
            selected + [{"region_id": "r-f", "name": "F", "parameters": {}}],
            functions + [sixth],
        )
