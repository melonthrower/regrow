"""Cheap-backtrack (Tier 1.5) offline sanity check (no emulator, no a11y).

Validates the cheap-backtrack fix: instead of pm-clear + full replay from root,
the backtracker BACKs up the LIVE back-stack only as far as the common ancestor
of the current and target paths, then forward-replays ONLY the divergent suffix.

The point of this test is to catch signature/regression breakage BEFORE the
slow live runs. It asserts the pure path math (no emulator needed):
  1. the longest-common-prefix (LCA) length of two paths sharing a 2-step prefix
     is exactly 2;
  2. CLICK steps with a small (<32px) coordinate jitter still match (same row);
  3. CLICK steps on a different row do NOT match (the prefix stops there);
  4. driving _tier_cheap_ancestor end-to-end on a fake env presses BACK exactly
     (len(current) - L) times and forward-replays exactly len(target) - L steps.
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui_rewalk.src.core.visual_traversal.visual_backtrack import VisualBacktracker


def _click(x, y):
    return {"action_type": "CLICK", "parameters": {"x": x, "y": y, "button": "left"}}


class FakeEnv:
    """Records every action; BACK presses and replay steps both go through step."""
    vm_platform = "android"

    def __init__(self):
        self.backs = 0
        self.replayed = []

    def step(self, action, pause=0.0):
        if action.get("action_type") == "PRESS" and \
                action.get("parameters", {}).get("key") == "back":
            self.backs += 1
        else:
            self.replayed.append(action)
        return {"screenshot": b"PNGDATA"}


def _make_backtracker(env, arrived=True):
    """Construct a VisualBacktracker with stubs; force _arrived() outcome."""
    bt = VisualBacktracker(
        env=env, perception=None, registry=None,
        ssim_fn=lambda a, b: 1.0 if arrived else 0.0,
        relaunch_fn=None,
        same_page_fn=None, on_app_fn=None,
    )
    # _arrived() reads a real target file; short-circuit it for the offline test.
    bt._arrived = lambda obs, target_path: arrived  # noqa: E731
    return bt


def main():
    # Two paths sharing a 2-step prefix, diverging at step 2.
    prefix = [_click(100, 100), _click(150, 200)]
    current = prefix + [_click(300, 300), _click(320, 320)]      # len 4
    target = prefix + [_click(400, 400)]                          # len 3

    # (1) LCA length == 2
    L = VisualBacktracker._common_prefix_len(current, target)
    assert L == 2, f"expected LCA length 2, got {L}"
    print(f"[1] LCA length = {L} (shared 2-step prefix) OK")

    # suffix length == len(target) - L
    suffix_len = len(target) - L
    assert suffix_len == 1, f"expected suffix len 1, got {suffix_len}"
    print(f"[2] suffix length = {suffix_len} = len(target)-L OK")

    # (2) sub-32px CLICK jitter still matches the prefix (same row).
    jittered = [_click(100 + 5, 100 - 7), _click(150, 200 + 10), _click(999, 999)]
    Lj = VisualBacktracker._common_prefix_len(jittered, target)
    assert Lj == 2, f"jittered prefix should still match (got {Lj})"
    print(f"[3] sub-grid CLICK jitter still matches prefix (L={Lj}) OK")

    # (3) a different row breaks the prefix immediately.
    diverge = [_click(100, 100), _click(800, 800)]
    Ld = VisualBacktracker._common_prefix_len(diverge, target)
    assert Ld == 1, f"divergent step should stop prefix at 1 (got {Ld})"
    print(f"[4] divergent CLICK stops prefix early (L={Ld}) OK")

    # (4) end-to-end on a fake env: BACK (len(current)-L) times, replay suffix.
    env = FakeEnv()
    bt = _make_backtracker(env, arrived=True)
    target_hints = [None, None, None]  # parallel to target; suffix hints = [None]
    ok, obs = bt._tier_cheap_ancestor(
        target_path="/nonexistent.png",   # _arrived stubbed -> path unused
        current_path=current,
        current_obs={"screenshot": b"START"},
        action_path=target,
        replay_hints=target_hints,
    )
    assert ok, "cheap-ancestor should report arrival (stubbed _arrived=True)"
    expected_backs = len(current) - L   # 4 - 2 = 2
    assert env.backs == expected_backs, \
        f"expected {expected_backs} BACK presses, got {env.backs}"
    assert len(env.replayed) == suffix_len, \
        f"expected {suffix_len} replayed suffix steps, got {len(env.replayed)}"
    print(f"[5] end-to-end: BACK x{env.backs} to ancestor, "
          f"replayed {len(env.replayed)} suffix step(s) -> arrived OK")

    # (5) empty current_path -> graceful no-op (defers to hard reset).
    env2 = FakeEnv()
    bt2 = _make_backtracker(env2, arrived=True)
    ok2, _ = bt2._tier_cheap_ancestor(
        "/nonexistent.png", current_path=None,
        current_obs={"screenshot": b"X"}, action_path=target, replay_hints=None)
    assert not ok2 and env2.backs == 0 and not env2.replayed, \
        "empty current_path must no-op (no BACK, no replay)"
    print("[6] empty current_path -> graceful no-op (defers to hard reset) OK")

    print("ALL PASS — cheap-backtrack computes the LCA, climbs only to the "
          "common ancestor, and replays exactly the divergent suffix.")


if __name__ == "__main__":
    main()
