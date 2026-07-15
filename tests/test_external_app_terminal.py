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


def main() -> int:
    elem = _element("Open companion app")
    engine, trace = _make_engine(elem, after_state="other-app", max_actions=3)

    def ensure_on_app(obs):
        # Startup is already in the target app.  The post-click frame is a
        # verified external application; model relaunch recovery as successful.
        if engine._action_count == 0:
            return obs, False, True
        engine._last_off_app_kind = "external_app"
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
