"""Offline contract tests for :mod:`visual_router`.

No VM, VLM, network, or filesystem fixtures are used.  The tests exercise the
router with an in-memory NetworkX graph and tiny region/execution stubs.
"""

from __future__ import annotations

from types import SimpleNamespace

import networkx as nx

from gui_rewalk.src.core.visual_traversal.visual_router import VisualRouter


class _Graph:
    def __init__(self) -> None:
        self.graph = nx.DiGraph()

    def edge(self, src: str, dst: str, label: str, region: str = "content") -> None:
        self.graph.add_edge(src, dst, element_label=label, region=region)


class _Regions:
    def __init__(self, *regions: SimpleNamespace) -> None:
        self._regions = {f"r{i}": region for i, region in enumerate(regions)}


def _region(role: str, names, seen_on) -> SimpleNamespace:
    return SimpleNamespace(role=role, names=set(names), seen_on=set(seen_on))


def _router(graph: _Graph, *, regions=None, identify=None, click=None, back=None,
            reset=None, budget=3, quarantined=None) -> VisualRouter:
    return VisualRouter(
        graph=graph,
        region_registry=regions or _Regions(),
        state_data={},
        identify_fn=identify or (lambda obs: obs),
        click_button_fn=click or (lambda _name, _region, obs: obs),
        back_fn=back,
        hard_reset_root_fn=reset,
        replan_budget=budget,
        quarantined_edges=quarantined,
    )


def test_shared_region_button_destination_is_inherited() -> None:
    graph = _Graph()
    graph.edge("page_a", "sound", "Sound", region="sidebar")
    regions = _Regions(_region(
        "sidebar", {"Network", "Sound"}, {"page_a", "page_b"}))

    inherited = _router(graph, regions=regions).node_out_edges("page_b")

    assert inherited["sound"] == {
        "label": "Sound", "region": "sidebar", "dst": "sound"}
    assert inherited["network"]["dst"] is None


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
