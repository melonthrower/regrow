"""Offline contracts for the engine-independent frontier policy."""

from __future__ import annotations

import inspect

from gui_rewalk.src.core.visual_traversal.navigation import frontier


class _Element:
    def __init__(self, name: str, category: str, *, selected: bool = False):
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


def test_frontier_keeps_navigation_and_retires_inventory_and_selected() -> None:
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

    assert frontier.unvisited_candidates("state", context) == [nav]
    assert inventory.visited is True
    assert selected.visited is True
    assert regions.clicked == [("r1", "Current")]
    assert debug.records[-1][1] == ["Network"]
