"""Offline regression for click rebinding, state-growth and graph-quality gates."""
from __future__ import annotations

import io
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from graph_lint import check_edge_quality, check_run_status, check_runtime_unreachable_flags
from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.visual_traversal.region_registry import RegionRegistry
from gui_rewalk.src.core.visual_traversal.visual_agents import ExplorationMemory
from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement


class _Debug:
    enabled = False

    def record_event(self, *_args, **_kwargs):
        return None


class _Perception:
    def __init__(self, elements):
        self.elements = elements

    def detect_and_name(self, _shot):
        return self.elements


class _Reader:
    def readtext(self, _image, text_threshold=0.4):
        assert text_threshold == 0.4
        return [
            ([[40, 70], [120, 70], [120, 90], [40, 90]],
             "Displays", 0.99),
        ]


class _OcrPerception(_Perception):
    def _get_ocr_reader(self):
        return _Reader()


def _bare_engine() -> VisualTraversalEngine:
    eng = object.__new__(VisualTraversalEngine)
    eng._visited_uids = set()
    eng._explored_groups = set()
    eng._click_failures = {}
    eng.region_registry = RegionRegistry()
    eng.mem = ExplorationMemory()
    eng.review_debug = _Debug()
    return eng


def test_visible_sidebar_rebind() -> None:
    eng = _bare_engine()
    live = [
        VisualElement(1, "Power", [70, 575, 235, 40], [188, 595],
                      el_type="link", category="navigation"),
        VisualElement(2, "Displays", [70, 620, 235, 40], [188, 640],
                      el_type="link", category="navigation"),
    ]
    eng.perception = _Perception(live)
    stored = VisualElement(
        2, "Displays", [70, 594, 235, 40], [188, 614], el_type="link",
        category="navigation", uid="display", region="nav_sidebar")
    stored.region_bbox = [60, 70, 320, 1060]
    stored._template = None
    assert eng._live_center_for(stored, {"screenshot": b"frame"}) == [188, 640]


def test_region_ocr_overrides_wrong_vlm_bbox() -> None:
    eng = _bare_engine()
    wrong_vlm = VisualElement(
        2, "Displays", [60, 100, 220, 35], [170, 117], el_type="link",
        category="navigation")
    eng.perception = _OcrPerception([wrong_vlm])
    stored = VisualElement(
        2, "Displays", [60, 65, 220, 35], [170, 82], el_type="link",
        category="navigation", uid="display", region="nav_sidebar")
    stored.region_bbox = [50, 40, 350, 180]
    stored._template = None
    buf = io.BytesIO()
    Image.new("RGB", (400, 220), "white").save(buf, "PNG")
    # OCR local center (80,80) translated by region origin (50,40).
    assert eng._live_center_for(
        stored, {"screenshot": buf.getvalue()}) == [130, 120]


def test_data_controls_are_node_local() -> None:
    eng = _bare_engine()
    toggle = VisualElement(
        0, "Videos", [10, 10, 80, 20], [50, 20], el_type="checkbox",
        category="navigation", uid="toggle")
    tab = VisualElement(
        1, "Bookmarks", [100, 10, 80, 20], [140, 20], el_type="tab",
        category="navigation", uid="tab")
    eng._state_data = {"s": {"elements": [toggle, tab],
                              "is_system_dialog": False}}
    assert [e.name for e in eng._unvisited_candidates("s")] == ["Bookmarks"]
    assert toggle.visited


def test_failed_click_is_not_shared_coverage() -> None:
    eng = _bare_engine()
    rid, _ = eng.region_registry.register(
        "nav_sidebar", ["Power", "Displays"], node_id="s")
    elem = VisualElement(
        0, "Displays", [0, 0, 10, 10], [5, 5], el_type="link",
        category="navigation", uid="u", region="nav_sidebar", region_id=rid)
    assert eng._record_click_failure("s", elem, "not_confirmed") == 1
    assert not elem.visited
    assert not eng.region_registry.is_clicked(rid, "Displays")
    assert eng._record_click_failure("s", elem, "not_confirmed") == 2
    assert elem.visited
    assert not eng.region_registry.is_clicked(rid, "Displays")


def test_graph_schema_and_linter() -> None:
    graph = StateGraph("setting")
    nav = {"id": 1, "uid": "u", "name": "Displays", "category": "navigation",
           "el_type": "link", "back": False, "visited": True, "region": ""}
    graph.add_state("a", [nav], "a.png", "setting", page_name="Network")
    graph.add_state("b", [], "b.png", "setting", page_name="Displays",
                    action_path_from_root=[{"action_type": "CLICK"}])
    graph.add_transition(
        "a", "b", {"action_type": "CLICK"}, element_id="1",
        element_label="Displays", effect_verdict="transitioned_consistent",
        effect_note="landed on Displays", landing_verified=True,
        target_page_name="Displays")
    edge = graph.graph.edges["a", "b"]
    assert edge["landing_verified"] is True
    assert graph.graph.nodes["b"]["page_name"] == "Displays"

    bad = {
        "stop_reason": "max_states",
        "nodes": [
            {"id": "a", "action_path_from_root": [], "elements": [nav]},
            {"id": "b", "action_path_from_root": [{}], "elements": [],
             "unreachable": True},
        ],
        "edges": [
            {"source": "a", "target": "a", "element_id": "1",
             "element_label": "����", "region": "", "landing_verified": None},
        ],
    }
    codes = {x["code"] for x in (
        check_run_status(bad)
        + check_runtime_unreachable_flags(bad)
        + check_edge_quality(bad))}
    assert {"incomplete_run", "flagged_unreachable", "garbled_edge_label",
            "nav_edges_missing_region", "unverified_navigation_edges",
            "self_loop_rate"} <= codes


def main() -> int:
    test_visible_sidebar_rebind()
    test_region_ocr_overrides_wrong_vlm_bbox()
    test_data_controls_are_node_local()
    test_failed_click_is_not_shared_coverage()
    test_graph_schema_and_linter()
    print("PASS: visible rebind + bounded state growth + transactional coverage + lint")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
