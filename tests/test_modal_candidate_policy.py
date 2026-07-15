"""Offline regression: active tabs and modal recovery controls are not functions."""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gui_rewalk.src.core.visual_traversal.region_registry import RegionRegistry
from gui_rewalk.src.core.visual_traversal.visual_agents import ExplorationMemory
from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement
from gui_rewalk.src.core.visual_traversal.visual_state import region_set_verdict


class _NoDebug:
    enabled = False


def main() -> int:
    engine = object.__new__(VisualTraversalEngine)
    engine._visited_uids = set()
    engine._explored_groups = set()
    engine.mem = ExplorationMemory()
    engine.region_registry = RegionRegistry()
    engine.review_debug = _NoDebug()

    rid, _ = engine.region_registry.register(
        "tab_bar", ["Identity", "IPv4", "IPv6", "Security"], node_id="s")
    current = VisualElement(0, "Identity", [10, 10, 80, 20], [50, 20],
                            el_type="tab", category="navigation",
                            selected=True, uid="u0", region="tab_bar",
                            region_id=rid)
    other = VisualElement(1, "IPv4", [100, 10, 60, 20], [130, 20],
                          el_type="tab", category="navigation", uid="u1",
                          region="tab_bar", region_id=rid)
    cancel = VisualElement(2, "Cancel", [10, 0, 60, 20], [40, 10],
                           el_type="button", category="navigation", back=True,
                           uid="u2", region="dialog_titlebar")
    engine._state_data = {"s": {
        "elements": [current, other, cancel], "is_system_dialog": False}}

    candidates = engine._unvisited_candidates("s")
    names = [e.name for e in candidates]
    assert names == ["IPv4"], names
    assert current.visited, "selected current tab should be covered"
    assert cancel.visited, "recovery control should not stay in the function pool"
    assert engine.region_registry.is_clicked(rid, "Identity")

    # A review-driven re-ground returns fresh objects.  Re-tagging must preserve
    # the region ledger, including the selected/current tab coverage marker.
    healed_current = VisualElement(
        0, "Identity", [10, 10, 80, 20], [50, 20], el_type="tab",
        category="navigation", selected=True, uid="h0")
    healed_other = VisualElement(
        1, "IPv4", [100, 10, 60, 20], [130, 20], el_type="tab",
        category="navigation", uid="h1")
    engine.perception = type("P", (), {
        "last_is_modal": True, "last_window_xywh": [0, 0, 300, 200],
        "last_all_elements": [healed_current, healed_other]})()
    engine._segment_regions_cached = lambda _shot: [{
        "role": "tab_bar", "bbox": [0, 0, 200, 50],
        "scrollable": False, "note": "tabs"}]
    engine._retag_healed_regions(b"frame", [healed_current, healed_other], "s2")
    assert healed_current.region_id == rid
    assert healed_other.region_id == rid
    assert healed_current.visited

    # The selected tab must discriminate sibling states even when every region id
    # and every form control is otherwise identical (IPv4 vs IPv6).
    engine._is_touch = False
    identity_set = engine._arrival_region_set(
        {"screenshot": b"frame"}, [healed_current, healed_other])
    healed_current.selected = False
    healed_other.selected = True
    ipv4_set = engine._arrival_region_set(
        {"screenshot": b"frame"}, [healed_current, healed_other])
    assert "tab_selected:identity" in identity_set, identity_set
    assert "tab_selected:ipv4" in ipv4_set, ipv4_set
    assert region_set_verdict(identity_set, ipv4_set) == "different"
    rebuilt = engine._region_set_from_elements([healed_current, healed_other])
    assert "tab_selected:ipv4" in rebuilt, rebuilt
    print("PASS: modal candidate policy + healed region tags + tab identity")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
