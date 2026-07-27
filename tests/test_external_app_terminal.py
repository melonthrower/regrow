"""Offline regression: external-app launches are one-shot terminal outcomes."""

from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
for path in (ROOT, TOOLS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from gui_rewalk.src.core.visual_traversal.visual_engine import (  # noqa: E402
    VisualTraversalEngine,
)
from test_visual_run_state_machine import _element, _make_engine  # noqa: E402


def test_back_recovered_external_app_is_terminal() -> None:
    elem = _element("Open companion app")
    engine, trace = _make_engine(elem, after_state="other-app", max_actions=3)

    def ensure_on_app(obs):
        if engine._action_count == 0:
            return obs, False, True
        engine._last_off_app_kind = "different_app"
        engine._last_off_app_reason = "companion application was foreground"
        engine._last_off_app_recovered_by_back = True
        return {"screenshot": b"root"}, False, True

    engine._ensure_on_app = ensure_on_app
    engine.run({"screenshot": b"root"})

    assert engine._action_count == 1
    assert sum(item[0] == "env_step" for item in trace) == 1
    assert elem.visited
    assert elem.abnormal_reason == "external_app"
    assert engine.graph.transitions == []
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []


def test_back_recovered_external_app_adopts_actual_on_app_landing() -> None:
    elem = _element("Open companion app")
    engine, trace = _make_engine(
        elem,
        candidate_state="popup",
        after_state="other-app",
        max_actions=2,
    )
    engine.graph.nodes.add("base")
    engine._state_data["base"] = {
        "path": [{"action_type": "CLICK", "parameters": {"x": 1, "y": 2}}],
        "replay_hints": [{"name": "Open menu"}],
        "elements": [],
        "page_name": "Base",
    }
    cursor_states = []
    real_reconcile = engine._reconcile_position

    def capture_cursor(current_id, current_obs, current_path, current_hints):
        cursor_states.append((
            current_id,
            current_obs["screenshot"],
            list(current_path),
            list(current_hints),
        ))
        return real_reconcile(
            current_id, current_obs, current_path, current_hints)

    def ensure_on_app(obs):
        if engine._action_count == 0:
            return obs, False, True
        engine._last_off_app_kind = "different_app"
        engine._last_off_app_reason = "companion application was foreground"
        engine._last_off_app_recovered_by_back = True
        return {"screenshot": b"base"}, False, True

    engine._reconcile_position = capture_cursor
    engine._ensure_on_app = ensure_on_app
    identify_sources = []
    real_identify = engine._router_identify

    def identify_with_source(obs, source_id=None, step=None):
        identify_sources.append(source_id)
        return real_identify(obs, source_id=source_id, step=step)

    engine._router_identify = identify_with_source
    engine.run({"screenshot": b"popup"})

    assert engine._action_count == 1
    assert elem.abnormal_reason == "external_app"
    assert engine.graph.transitions == []
    assert cursor_states[-1] == (
        "base",
        b"base",
        [{"action_type": "CLICK", "parameters": {"x": 1, "y": 2}}],
        [{"name": "Open menu"}],
    )
    assert identify_sources[-1] == "popup"
    assert ("register", "base", 1) in trace


def test_missing_screenshot_uses_back_recovery_before_failing() -> None:
    elem = _element("Open protected workflow")
    engine, trace = _make_engine(
        elem, after_state="restored", max_actions=1)
    engine.focus_guard = object()
    engine.relaunch_fn = lambda: (_ for _ in ()).throw(
        AssertionError("BACK recovery should avoid relaunch"))
    engine._is_touch = True
    engine._settle_enabled = False
    engine._relaunch_attempts = 0
    engine._is_target_app_foreground = lambda _shot: True

    obs, relaunched, on_app = VisualTraversalEngine._ensure_on_app(
        engine, {"screenshot": None})

    assert obs == {"screenshot": b"restored"}
    assert relaunched is False
    assert on_app is True
    assert engine._last_off_app_recovered_by_back is True
    assert engine._last_off_app_kind == "screenshot_unavailable"
    assert engine._terminal_off_app_outcome(
        engine._last_off_app_kind) == "unobservable_surface"
    assert engine.env.steps == [{"action_type": "navigate_back"}]
    assert ("env_step", "navigate_back", 2.0) in trace


def main() -> int:
    test_back_recovered_external_app_is_terminal()
    test_back_recovered_external_app_adopts_actual_on_app_landing()
    test_missing_screenshot_uses_back_recovery_before_failing()

    elem = _element("Open companion app")
    engine, trace = _make_engine(elem, after_state="other-app", max_actions=3)

    def ensure_on_app(obs):
        # Startup is already in the target app.  The post-click frame is a
        # verified external application; model relaunch recovery as successful.
        if engine._action_count == 0:
            return obs, False, True
        # Android's deterministic foreground-activity check calls the same
        # fact ``different_app``; the VLM focus path calls it ``external_app``.
        engine._last_off_app_kind = "different_app"
        engine._last_off_app_reason = "companion application is foreground"
        return {"screenshot": b"root"}, True, True

    engine._ensure_on_app = ensure_on_app
    engine.run({"screenshot": b"root"})

    assert engine._action_count == 1
    assert sum(item[0] == "env_step" for item in trace) == 1, (
        "a verified external-app candidate must not be clicked again"
    )
    assert elem.visited
    assert elem.abnormal_reason == "external_app"
    assert len(engine.graph.abnormal_buttons) == 1
    record = engine.graph.abnormal_buttons[0]
    assert record["element_name"] == "Open companion app"
    assert record["reason"] == "external_app"
    assert engine.graph.transitions == [], (
        "leaving for an external app must not fabricate a target-app edge"
    )
    assert engine.region_registry.clicked == set()
    assert engine.mem.explored == []

    # The persisted terminal key also retires a fresh detection of the same
    # shared-region candidate (the shape used after returning/resuming).
    fresh = _element("Open companion app")
    engine._state_data["root"]["elements"] = [fresh]
    assert VisualTraversalEngine._unvisited_candidates(engine, "root") == []
    assert fresh.visited

    print("PASS external-app outcome is recorded once without a target-app edge")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
