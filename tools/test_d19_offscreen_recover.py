"""Unit test for the D19 fix: offscreen element coord-refresh recovery.

No emulator/key needed. D19 bug: in the main BFS loop _refresh_element_coords
runs BEFORE _ensure_element_visible_for_click. An element that is registered
(has a bbox) but currently offscreen is absent from the first-viewport a11y
tree, so coord-refresh fails -> hard reset -> element abandoned, and the
scroll-to-visible function never gets a chance.

The fix introduces _recover_coords_via_scroll(env, element, app_name, obs):
when the first coord refresh fails AND the element carries a usable bbox,
try _ensure_element_visible_for_click (which scrolls toward the bbox and
refreshes coords as it goes). Returns (recovered: bool, obs, pre_scroll_actions).

We drive it with fakes:
  - element offscreen below the viewport (bbox.y beyond visible rect)
  - after a scroll, the element enters the viewport and coord refresh succeeds

Run: python tools/test_d19_offscreen_recover.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gui_rewalk"))

import src.core.graph.traversal as T


class FakeController:
    def execute_gui_action(self, action):
        pass


class FakeEnv:
    require_a11y_tree = True

    def __init__(self):
        self.controller = FakeController()

    def _get_obs(self):
        return {"accessibility_tree": "<tree/>", "screenshot": b""}


def main():
    # Element registered offscreen: bbox far below the visible window.
    element = {
        "id": "e1",
        "name": "Usage access",
        "tag": "list-item",
        "screen_x": 100, "screen_y": 2000, "width": 400, "height": 80,
        "global_uid": "uid-usage-access",
    }
    obs = {"accessibility_tree": "<tree/>", "screenshot": b""}

    # State machine: refresh fails until a scroll has happened, then succeeds
    # (mimics the row entering the viewport once we scroll toward it).
    state = {"scrolled": False}

    def fake_visible(env, obs, element, app_name, **k):
        # Simulate the real _ensure_element_visible_for_click: it scrolls and,
        # on success, the element's coords are refreshed into place.
        state["scrolled"] = True
        element["screen_x"] = 300
        element["screen_y"] = 700  # now on-screen
        return True, obs, [{"action_type": "SCROLL",
                            "parameters": {"direction": "down"}}]

    def fake_refresh(env, element, app_name):
        # Fails first (offscreen), succeeds after scroll.
        return state["scrolled"]

    orig_visible = T._ensure_element_visible_for_click
    orig_refresh = T._refresh_element_coords
    T._ensure_element_visible_for_click = fake_visible
    T._refresh_element_coords = fake_refresh
    try:
        # Pre-fix behaviour check: first refresh fails.
        first = T._refresh_element_coords(FakeEnv(), element, "android_settings")
        print(f"first coord refresh (offscreen): {first}  (expect False)")

        # The helper under test:
        if not hasattr(T, "_recover_coords_via_scroll"):
            print("FAIL: _recover_coords_via_scroll not implemented yet")
            return 1
        recovered, obs2, pre = T._recover_coords_via_scroll(
            FakeEnv(), element, "android_settings", obs)
        print(f"recover_coords_via_scroll: recovered={recovered}, "
              f"pre_scroll_actions={len(pre)}")
        ok = (recovered is True
              and state["scrolled"] is True
              and element.get("screen_y") == 700
              and len(pre) >= 1)
        print(f"\n{'PASS' if ok else 'FAIL'}: offscreen element recovered via "
              f"scroll without hard reset")
        return 0 if ok else 1
    finally:
        T._ensure_element_visible_for_click = orig_visible
        T._refresh_element_coords = orig_refresh


if __name__ == "__main__":
    sys.exit(main())
