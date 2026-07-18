"""Offline contract tests for :mod:`visual_router`.

No VM, VLM, network, or filesystem fixtures are used.  The tests exercise the
router with an in-memory NetworkX graph and tiny region/execution stubs.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import networkx as nx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_rewalk.src.core.visual_traversal.visual_router import (
    RouterClickResult, VisualRouter,
)
from gui_rewalk.src.core.graph.state_graph import StateGraph


class _Graph:
    def __init__(self) -> None:
        self.graph = nx.DiGraph()

    def edge(self, src: str, dst: str, label: str, region: str = "content") -> None:
        self.graph.add_edge(
            src, dst, element_label=label, region=region,
            routing_verified=True, landing_verified=True)


class _Regions:
    def __init__(self, *regions: SimpleNamespace) -> None:
        self._regions = {f"r{i}": region for i, region in enumerate(regions)}


def _region(role: str, names, seen_on) -> SimpleNamespace:
    return SimpleNamespace(role=role, names=set(names), seen_on=set(seen_on))


def _router(graph: _Graph, *, regions=None, identify=None, click=None, back=None,
            reset=None, budget=3, quarantined=None, state_data=None,
            recorder=None) -> VisualRouter:
    return VisualRouter(
        graph=graph,
        region_registry=regions or _Regions(),
        state_data=state_data or {},
        identify_fn=identify or (lambda obs: obs),
        click_button_fn=click or (lambda _name, _region, obs: obs),
        back_fn=back,
        hard_reset_root_fn=reset,
        verified_transition_fn=recorder,
        replan_budget=budget,
        quarantined_edges=quarantined,
    )


def test_clock_tab_target_is_inferred_from_selected_peer_and_verified_on_use() -> None:
    graph = _Graph()
    graph.graph.add_nodes_from(["bedtime", "alarm"])
    regions = _Regions(_region(
        "tab_bar", {"Bedtime", "Alarm"}, {"bedtime", "alarm"}))
    state_data = {
        "bedtime": {"elements": [
            {"name": "Bedtime", "region_id": "r0", "selected": True}]},
        "alarm": {"elements": [
            {"name": "Alarm", "region_id": "r0", "selected": True}]},
    }
    persisted = []

    router = _router(
        graph, regions=regions, state_data=state_data,
        identify=lambda obs: obs,
        click=lambda *_args: RouterClickResult.action_dispatched("bedtime"),
        recorder=lambda source, target, step: persisted.append(
            (source, target, step)),
    )

    edge = router.node_out_edges("alarm")["bedtime"]
    assert edge["dst"] == "bedtime"
    assert edge["provenance"] == "peer_inferred"
    ok, obs = router.route_to("alarm", "alarm", "bedtime")
    assert ok is True and obs == "bedtime"
    assert persisted[0][:2] == ("alarm", "bedtime")
    assert persisted[0][2]["effect_kind"] == "peer_navigation"


def test_natural_back_ascent_is_persisted_and_return_edge_replays_back() -> None:
    graph = _Graph()
    graph.graph.add_nodes_from(["detail", "parent"])
    persisted = []
    router = _router(
        graph,
        identify=lambda obs: obs,
        back=lambda _obs: "parent",
        recorder=lambda source, target, step: persisted.append(
            (source, target, step)),
        budget=0,
    )
    ok, obs = router.route_to("detail", "detail", "parent")
    assert ok is True and obs == "parent"
    assert persisted == [(
        "detail", "parent",
        {"name": "__NAVIGATE_BACK__", "region": "", "source_region_id": "",
         "effect_kind": "return", "provenance": "natural_return",
         "virtual_action": True})]

    graph.graph.add_edge(
        "detail", "parent", element_label="", region="",
        action={"action_type": "BACK"}, effect_kind="return",
        routing_verified=True, landing_verified=True)
    click_calls = []
    replay = _router(
        graph,
        identify=lambda obs: obs,
        click=lambda *_args: click_calls.append(True),
        back=lambda _obs: "parent",
    )
    assert replay.route_to("detail", "detail", "parent") == (True, "parent")
    assert click_calls == []


def test_engine_persists_virtual_back_without_element_or_region() -> None:
    from gui_rewalk.src.core.visual_traversal.visual_engine import (
        VisualTraversalEngine,
    )

    graph = StateGraph("demo")
    graph.add_state("detail", [], "detail.png", "demo")
    graph.add_state("parent", [], "parent.png", "demo")
    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    engine.graph = graph
    engine._state_data = {"parent": {"page_name": "Parent"}}
    engine._maybe_save = lambda: None

    engine._record_router_verified_transition(
        "detail", "parent", {
            "name": "__NAVIGATE_BACK__",
            "region": "",
            "effect_kind": "return",
            "virtual_action": True,
        })

    edge = graph.graph["detail"]["parent"]
    assert edge["element_label"] == ""
    assert edge["region"] == ""
    assert edge["action"]["action_type"] == "BACK"
    assert edge["action"]["selector"]["virtual_action"] == "navigate_back"
    assert edge["action"]["parameters"] == {
        "scope": "platform_navigation", "virtual": True}


def test_shared_region_button_destination_is_pending_and_not_routable() -> None:
    graph = _Graph()
    graph.edge("page_a", "sound", "Sound", region="sidebar")
    regions = _Regions(_region(
        "sidebar", {"Network", "Sound"}, {"page_a", "page_b"}))

    inherited = _router(graph, regions=regions).node_out_edges("page_b")

    assert inherited["sound"] == {
        "label": "Sound", "region": "sidebar", "source_id": "page_b",
        "source_region_id": "r0", "provenance": "shared_pending", "dst": None}
    assert inherited["network"]["dst"] is None
    assert _router(graph, regions=regions).plan_route("page_b", "sound") is None


def test_shared_button_label_is_scoped_by_region_and_ambiguity_fails_closed() -> None:
    graph = _Graph()
    graph.edge("sidebar_page", "sidebar_target", "Open", region="sidebar")
    graph.edge("toolbar_page", "toolbar_target", "Open", region="toolbar")
    toolbar = _Regions(_region("toolbar", {"Open"}, {"third_page"}))

    inherited = _router(graph, regions=toolbar).node_out_edges("third_page")

    assert inherited["open"]["dst"] is None
    assert inherited["open"]["provenance"] == "shared_pending"

    graph.edge("other_toolbar_page", "other_target", "Open", region="toolbar")
    ambiguous = _router(graph, regions=toolbar).node_out_edges("third_page")
    assert ambiguous["open"]["dst"] is None, (
        "ambiguous shared-region labels must not inherit an arbitrary target")


def test_stable_region_id_wins_when_role_hints_are_identical() -> None:
    graph = _Graph()
    graph.graph.add_edge(
        "source_a", "target_a", element_label="Open", region="other",
        source_region_id="r0", routing_verified=True, landing_verified=True)
    graph.graph.add_edge(
        "source_b", "target_b", element_label="Open", region="other",
        source_region_id="r1", routing_verified=True, landing_verified=True)
    regions = _Regions(
        _region("other", {"Open"}, {"source_a", "page_a"}),
        _region("other", {"Open"}, {"source_b", "page_b"}),
    )

    inherited = _router(graph, regions=regions).node_out_edges("page_a")

    assert inherited["open"]["dst"] is None
    direct = _router(graph, regions=regions).node_out_edges("source_a")
    assert direct["open"]["dst"] == "target_a"
    assert direct["open"]["provenance"] == "direct_verified"
    assert direct["open"]["source_region_id"] == "r0"


def test_plan_route_is_fewest_hop_and_skips_quarantined_edge() -> None:
    graph = _Graph()
    graph.edge("a", "b", "A to B")
    graph.edge("b", "target", "B to target")
    graph.edge("a", "c", "A to C")
    graph.edge("c", "d", "C to D")
    graph.edge("d", "target", "D to target")

    direct = _router(graph).plan_route("a", "target")
    assert [step["dst"] for step in direct] == ["b", "target"]

    detour = _router(graph, quarantined={("a", "b")}).plan_route("a", "target")
    assert [step["dst"] for step in detour] == ["c", "d", "target"]


def test_unverified_attempt_is_not_a_route() -> None:
    graph = _Graph()
    graph.graph.add_edge(
        "a", "target", element_label="uncertain", region="content",
        routing_verified=False, landing_verified=None,
    )
    assert _router(graph).plan_route("a", "target") is None


def test_router_replays_action_selector_not_semantic_display_label() -> None:
    graph = _Graph()
    graph.graph.add_edge(
        "a", "target", element_label="Set Bluetooth on", region="content",
        action={
            "action_type": "CLICK",
            "selector": {"element_label": "Bluetooth", "region": "content"},
        },
        routing_verified=True, landing_verified=True,
    )
    route = _router(graph).plan_route("a", "target")
    assert route == [{
        "source_id": "a", "source_region_id": "", "name": "Bluetooth",
        "region": "content", "dst": "target", "provenance": "direct_verified"}]


def test_structured_click_receives_source_and_region_metadata() -> None:
    graph = _Graph()
    graph.graph.add_edge(
        "a", "target", element_label="Open", region="toolbar",
        source_region_id="r9", routing_verified=True, landing_verified=True)
    calls = []

    def click(source_id, name, region_id, role, obs):
        calls.append((source_id, name, region_id, role, obs))
        return RouterClickResult.action_dispatched("target")

    ok, obs = _router(graph, click=click).route_to("a", "a", "target")

    assert ok is True and obs == "target"
    assert calls == [("a", "Open", "r9", "toolbar", "a")]


def test_unexecuted_or_dispatch_unknown_click_never_calls_back() -> None:
    graph = _Graph()
    graph.edge("a", "target", "Open")
    for result in (
            RouterClickResult.not_attempted("a", "target_missing"),
            RouterClickResult.dispatch_unknown("a", "env_error")):
        back_calls = []
        click = lambda *_args, value=result: value
        ok, obs = _router(
            graph, click=click,
            back=lambda value: back_calls.append(value) or value,
            budget=0).route_to("a", "a", "target")
        assert ok is False and obs == "a"
        assert back_calls == []


def test_compact_topology_cannot_replace_verified_replay_action() -> None:
    graph = StateGraph("demo")
    graph.add_state("a", [], "a.png", "demo", page_id="pa", variant_id="va")
    graph.add_state(
        "target", [], "target.png", "demo", page_id="pt", variant_id="vt")
    graph.add_transition(
        "a", "target", {"action_type": "CLICK"},
        element_id="good", element_label="Good", region="content",
        effect_verdict="transitioned_consistent", landing_verified=True,
    )
    graph.add_transition(
        "a", "target", {"action_type": "CLICK"},
        element_id="unknown", element_label="Unverified", region="content",
        effect_verdict="transitioned", landing_verified=None,
    )

    route = _router(graph).plan_route("a", "target")

    assert route is not None
    assert [step["name"] for step in route] == ["Good"], (
        "router must replay the verified ActionEdge, not compact topology labels")


def test_multistep_prerequisite_edge_is_not_fabricated_as_one_click() -> None:
    graph = StateGraph("demo")
    graph.add_state("a", [], "a.png", "demo", page_id="pa", variant_id="va")
    graph.add_state("target", [], "t.png", "demo", page_id="pt", variant_id="vt")
    graph.add_transition(
        "a", "target",
        {"action_type": "SEQUENCE", "steps": [
            {"action_type": "TYPE", "parameters": {"text": "fixture"}},
            {"action_type": "CLICK", "selector": {"element_label": "Save"}},
        ]},
        element_label="Create fixture",
        effect_verdict="transitioned_consistent", landing_verified=True,
        action_steps=2,
        action_sequence=[
            {"action_type": "TYPE", "parameters": {"text": "fixture"}},
            {"action_type": "CLICK", "selector": {"element_label": "Save"}},
        ],
        transition_kind="prerequisite_setup",
    )
    assert graph.routing_graph.has_edge("a", "target"), (
        "verified semantic edge remains evidence for recipe-aware consumers")
    assert _router(graph).plan_route("a", "target") is None, (
        "click-only router must fail closed on a multi-step semantic edge")


def test_state_graph_return_effect_survives_route_view_and_round_trip(tmp_path) -> None:
    graph = StateGraph("demo")
    graph.add_state("detail", [], "detail.png", "demo")
    graph.add_state("parent", [], "parent.png", "demo")
    graph.add_transition(
        "detail", "parent", {"action_type": "BACK"},
        element_label="", region="",
        effect_verdict="transitioned_consistent", landing_verified=True,
        transition_kind="router_verified", effect_kind="return",
    )
    path = tmp_path / "graph.json"
    graph.save(str(path))
    loaded = StateGraph.load(str(path))

    route = _router(loaded).plan_route("detail", "parent")
    assert route is not None
    assert route[0]["effect_kind"] == "return"


def test_route_verifies_every_hop_and_replans_from_known_derailment() -> None:
    graph = _Graph()
    graph.edge("a", "b", "planned first hop")
    graph.edge("b", "target", "planned second hop")
    graph.edge("c", "target", "recover from C")
    landings = {
        "planned first hop": "c",       # known derailment instead of b
        "recover from C": "target",
    }
    clicks = []
    identifies = []

    def click(name, region, obs):
        clicks.append((name, region, obs))
        return f"after:{name}"

    def identify(obs):
        identifies.append(obs)
        return landings[obs.removeprefix("after:")]

    ok, obs = _router(graph, identify=identify, click=click).route_to(
        "start", "a", "target")

    assert ok is True
    assert obs == "after:recover from C"
    assert [name for name, _region_name, _obs in clicks] == [
        "planned first hop", "recover from C"]
    assert identifies == [
        "after:planned first hop", "after:recover from C"]


def test_failed_route_hard_resets_then_routes_from_actual_landing() -> None:
    graph = _Graph()
    graph.edge("a", "wrong", "broken click")
    graph.edge("wrong", "target", "unreached second hop")
    graph.edge("actual_landing", "target", "landing to target")
    clicks = []

    def click(name, _region_name, _obs):
        clicks.append(name)
        if name == "broken click":
            return None
        return "target_obs"

    router = _router(
        graph,
        click=click,
        identify=lambda obs: "target" if obs == "target_obs" else None,
        reset=lambda: ("actual_landing", "reset_obs"),
        budget=0,
    )
    ok, obs = router.route_to("start", "a", "target")

    assert ok is True
    assert obs == "target_obs"
    assert clicks == ["broken click", "landing to target"]


def test_hard_reset_and_unknown_arrival_fail_closed() -> None:
    graph = _Graph()
    graph.edge("actual_landing", "target", "try target")

    unknown_reset = _router(
        graph, reset=lambda: (None, "unknown_reset"), budget=0)
    assert unknown_reset.route_to("start", "nowhere", "target") == (
        False, "unknown_reset")

    unknown_hop = _router(
        graph,
        click=lambda _name, _region_name, _obs: "unidentified_obs",
        identify=lambda _obs: None,
        reset=lambda: ("actual_landing", "reset_obs"),
        budget=0,
    )
    assert unknown_hop.route_to("start", "nowhere", "target") == (
        False, "unidentified_obs")


def test_no_forward_path_can_ascend_with_back_and_replan() -> None:
    graph = _Graph()
    graph.edge("parent", "target", "parent to target")
    clicks = []

    def click(name, _region_name, _obs):
        clicks.append(name)
        return "target_obs"

    def identify(obs):
        return {"parent_obs": "parent", "target_obs": "target"}.get(obs)

    ok, obs = _router(
        graph,
        identify=identify,
        click=click,
        back=lambda _obs: "parent_obs",
        budget=1,
    ).route_to("child_obs", "child", "target")

    assert ok is True
    assert obs == "target_obs"
    assert clicks == ["parent to target"]
