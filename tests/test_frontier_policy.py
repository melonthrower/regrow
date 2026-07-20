"""Offline contracts for the engine-independent frontier policy."""

from __future__ import annotations

import inspect

from gui_rewalk.src.core.visual_traversal.navigation import frontier


class _Element:
    def __init__(self, name: str, category: str, *, selected: bool = False,
                 region: str = "content"):
        self.name = name
        self.category = category
        self.selected = selected
        self.el_type = "button"
        self.visited = False
        self.interactive = True
        self.enabled = True
        self.requires_permission = False
        self.blocked_reason = ""
        self.stateful = False
        self.back = False
        self.group = ""
        self.region_id = "r1"
        self.region = region

    def is_safe_stateful_surface(self) -> bool:
        return False

    def is_dangerous(self) -> bool:
        return False


class _Regions:
    def __init__(self):
        self.clicked = []

    def shared_button_names(self):
        return frozenset()

    def mark_clicked(self, region_id, name):
        self.clicked.append((region_id, name))

    def is_clicked(self, region_id, name):
        return False


class _Memory:
    def is_explored(self, name):
        return False

    def is_explored_in_state(self, state_id, name):
        return False


class _Debug:
    enabled = True

    def __init__(self):
        self.records = []

    def record_candidate_breakdown(self, state_id, *, kept, dropped):
        self.records.append((state_id, kept, dropped))


def test_frontier_has_no_engine_back_import() -> None:
    source = inspect.getsource(frontier)
    assert "visual_engine" not in source
    assert "self." not in source


def test_frontier_does_not_filter_on_semantic_attributes() -> None:
    nav = _Element("Network", "navigation")
    inventory = _Element("Theme", "shallow")
    selected = _Element("Current", "navigation", selected=True)
    regions = _Regions()
    debug = _Debug()
    context = frontier.FrontierContext(
        state_data={"state": {"elements": [nav, inventory, selected]}},
        region_registry=regions,
        memory=_Memory(),
        explored_groups=set(),
        debug_sink=debug,
        stateful_discover_only=False,
        record_abnormal_button=lambda *args, **kwargs: None,
        is_abnormal_button=lambda state_id, element: False,
        stateful_scope_candidates=lambda state_id, elements: elements,
        is_generic_name=lambda name: False,
        is_chrome_name=lambda name: False,
    )

    assert frontier.unvisited_candidates("state", context) == [
        nav, inventory, selected]
    assert inventory.visited is False
    assert selected.visited is False
    assert regions.clicked == [], (
        "being selected identifies the current page; it is not click coverage")
    assert debug.records[-1][1] == ["Network", "Theme", "Current"]


def test_shared_peer_navigation_stays_local_frontier_until_source_edge_exists() -> None:
    bedtime = _Element("Bedtime", "navigation", region="tab_bar")
    regions = _Regions()
    regions.is_clicked = lambda _rid, _name: True
    regions.shared_button_names = lambda: frozenset({"bedtime"})
    memory = _Memory()
    memory.is_explored = lambda _name: True

    def candidates(has_direct):
        bedtime.visited = False
        return frontier.unvisited_candidates(
            "alarm",
            frontier.FrontierContext(
                state_data={"alarm": {"elements": [bedtime]}},
                region_registry=regions,
                memory=memory,
                explored_groups=set(),
                debug_sink=_Debug(),
                stateful_discover_only=False,
                record_abnormal_button=lambda *args, **kwargs: None,
                is_abnormal_button=lambda _state, _element: False,
                stateful_scope_candidates=lambda _state, elements: elements,
                is_generic_name=lambda _name: False,
                is_chrome_name=lambda _name: False,
                has_direct_edge=lambda *_args: has_direct,
            ),
        )

    assert candidates(False) == [bedtime]
    assert candidates(True) == []


def test_shared_host_relative_action_stays_local_until_source_edge_exists() -> None:
    more = _Element("More options", "navigation", region="top_app_bar")
    regions = _Regions()
    regions.is_clicked = lambda _rid, _name: True
    regions.shared_button_names = lambda: frozenset({"more options"})
    memory = _Memory()
    memory.is_explored = lambda _name: True

    def candidates(has_direct):
        more.visited = False
        return frontier.unvisited_candidates(
            "documents",
            frontier.FrontierContext(
                state_data={"documents": {"elements": [more]}},
                region_registry=regions,
                memory=memory,
                explored_groups=set(),
                debug_sink=_Debug(),
                stateful_discover_only=False,
                record_abnormal_button=lambda *args, **kwargs: None,
                is_abnormal_button=lambda _state, _element: False,
                stateful_scope_candidates=lambda _state, elements: elements,
                is_generic_name=lambda _name: False,
                is_chrome_name=lambda _name: True,
                has_direct_edge=lambda *_args: has_direct,
            ),
        )

    assert candidates(False) == [more]
    assert candidates(True) == []
