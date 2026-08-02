"""Offline regression for terminal click failures and execution attempts.

This test reuses the deterministic, VM/VLM-free run-loop fixture from
``test_visual_run_state_machine``.  The action-attempt assertions delegate to a
real :class:`StateGraph`, so they cover both the traversal transaction order and
the production ``action_edges[].attempts[]`` representation.

Run directly with ``python -B tests/test_traversal_failure_ledger.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gui_rewalk.src.core.graph.state_graph import StateGraph
from tests.test_visual_run_state_machine import _element, _make_engine


def test_third_click_failure_is_terminal_but_not_shared_coverage() -> None:
    elem = _element("Unstable target")
    engine, _trace = _make_engine(elem, max_actions=5)

    assert engine._record_click_failure(
        "root", elem, "visible_target_not_confirmed") == 1
    assert not elem.visited
    assert engine.graph.abnormal_buttons == []

    assert engine._record_click_failure(
        "root", elem, "visible_target_not_confirmed") == 2
    assert not elem.visited
    assert engine.graph.abnormal_buttons == []

    assert engine._record_click_failure(
        "root", elem, "visible_target_not_confirmed") == 3

    assert elem.visited, "the third rejected binding must retire this candidate"
    assert elem.uid not in engine._visited_uids
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert engine.graph.transitions == []
    assert len(engine.graph.abnormal_buttons) == 1
    terminal = engine.graph.abnormal_buttons[0]
    assert terminal["state_id"] == "root"
    assert terminal["element_uid"] == elem.uid
    assert terminal["element_name"] == elem.name
    assert terminal["reason"] == "target_rebind_failed"
    assert "without claiming shared coverage" in terminal["detail"]
    assert terminal["evidence"] == {
        "kind": "bounded_local_failure",
        "attempts_used": 3,
        "failure_kind": "visible_target_not_confirmed",
    }
    assert engine._click_failure_history[
        ("root", elem.uid or elem.name)
    ] == {"visible_target_not_confirmed": 3}
    assert engine._abnormal_button_key("root", elem) in engine._abnormal_buttons


def test_scroll_map_not_confirmed_is_a_local_rebind_failure() -> None:
    elem = _element("Below-fold target")
    engine, _trace = _make_engine(elem, max_actions=5)

    engine._record_click_failure(
        "root", elem, "scroll_map_target_not_confirmed")
    engine._record_click_failure(
        "root", elem, "scroll_map_target_not_confirmed")
    engine._record_click_failure(
        "root", elem, "scroll_map_target_not_confirmed")

    assert engine.graph.abnormal_buttons[0]["reason"] == "target_rebind_failed"
    assert engine.region_registry.clicked == set()


def test_invalid_geometry_is_sent_to_the_next_grounding_attempt() -> None:
    elem = _element("Menu icon")
    engine, _trace = _make_engine(elem, max_actions=5)
    engine._last_live_rebind_observation = {
        "status": "target_not_found",
        "diagnostic": {
            "status": "invalid_geometry",
            "reason": "outside normalized_1000 range or bbox",
            "bbox_1000": [1113, 196, 1145, 258],
            "click_point_1000": [1129, 227],
        },
    }

    assert engine._record_click_failure(
        "root", elem, "visible_target_not_confirmed") == 1
    correction = engine._targeting_correction_for("root", elem)

    assert "outside normalized_1000 range or bbox" in correction
    assert "bbox_1000=[1113, 196, 1145, 258]" in correction
    assert "click_point_1000=[1129, 227]" in correction
    assert "within 0..1000" in correction
    assert "not source-image pixel coordinates" in correction


def test_env_step_exception_survives_in_action_edge_attempts() -> None:
    elem = _element("Network")
    engine, trace = _make_engine(elem, max_actions=1)
    ledger = StateGraph(engine.app_name)

    # Keep the existing tiny graph/frontier fixture, but delegate the production
    # attempt API to a real StateGraph.  This avoids all screenshot/model/VM I/O
    # while exercising the actual run() exception branch and serialized model.
    engine.graph.record_action_event = ledger.record_action_event
    engine.graph.update_action_event = ledger.update_action_event

    def fail_after_delivery(
        action: Dict[str, Any], pause: float = 0.0
    ) -> Dict[str, Any]:
        trace.append(("env_step_raises", action["action_type"], pause))
        raise RuntimeError("offline backend failed after click delivery")

    engine.env.step = fail_after_delivery
    engine.run({"screenshot": b"root"})

    assert engine._action_count == 1
    assert engine.graph.transitions == []
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []
    assert not elem.visited, "one execution error remains eligible for two retries"

    assert len(ledger.action_edges) == 1
    action_edge = ledger.action_edges[0]
    assert action_edge["source"] == "root"
    assert action_edge["target"] == ""
    assert action_edge["routing_verified"] is False
    assert len(action_edge["attempts"]) == 1
    attempt = action_edge["attempts"][0]
    assert attempt["source"] == "root"
    assert attempt["target"] == ""
    assert attempt["outcome"] == "execution_error"
    assert attempt["committed"] is False
    assert attempt["landing_verified"] is False
    assert "offline backend failed" in attempt["detail"]
    assert attempt["action_edge_id"] == action_edge["action_edge_id"]


def main() -> int:
    tests = [
        test_second_click_failure_is_terminal_but_not_shared_coverage,
        test_env_step_exception_survives_in_action_edge_attempts,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print("PASS traversal failure ledger (offline, no VM/VLM/network)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
