"""Offline regression: production scheduling is category-authoritative."""
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
from gui_rewalk.src.core.visual_traversal.runtime.runner import run_traversal
from gui_rewalk.src.core.visual_traversal.runtime.scheduling import plan_candidate
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement


def _element(eid, name, category, el_type="button", **kwargs):
    return VisualElement(
        id=eid, name=name, bbox_xywh=[eid * 30, 0, 20, 20],
        center=[eid * 30 + 10, 10], el_type=el_type, interactive=True,
        category=category, uid=f"uid-{eid}", **kwargs)


def main():
    init_source = inspect.getsource(VisualTraversalEngine.__init__)
    run_source = inspect.getsource(run_traversal) + inspect.getsource(plan_candidate)
    assert "ExplorerAgent" not in init_source
    assert "self.explorer" not in init_source + run_source
    assert "coverage-ledger navigation candidate" in run_source

    create = _element(1, "Create", "navigation")
    safe_state = _element(
        2, "Show advanced controls", "navigation", "switch", stateful=True,
        state_key="advanced", state_value="off", effect_scope="function_set",
        reversible=True, risk="none")
    sunday = _element(3, "Sunday", "shallow")
    conflicting = _element(
        4, "Appearance toggle", "shallow", "switch", stateful=True,
        state_key="appearance", state_value="off", effect_scope="function_set",
        reversible=True, risk="none")

    gate = VisualTraversalEngine._is_navigation_frontier_candidate
    assert gate(create) and gate(safe_state)
    assert not gate(sunday) and not gate(conflicting)
    print("ALL PASS - no Explorer chooser; only category=navigation executes")


if __name__ == "__main__":
    main()
