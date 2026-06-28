"""Backtrack tier-selection + relocate-on-replay offline test (no emulator).

Guards the two coverage-limiting levers fixed this session:

  (a) CHEAP TIER ENGAGES OVER HARD RESET. When a usable common ancestor exists
      (the engine knows its live ``current_path`` and it shares a prefix with the
      target), the full ``backtrack_to`` flow must take the cheap BACK-to-ancestor
      tier and NEVER fire the pm-clear ``relaunch_fn`` hard reset. The bug was two
      fold: the dominant BFS return-to-parent call passed no ``current_path`` (so
      Tier 1.5 no-oped), and Tier 0's blind BACK climb ran first and overshot the
      ancestor — so almost every backtrack fell through to the expensive reset
      (contacts: 26 hard resets, 0 cheap). We assert relaunch is NOT called and
      the BACK count equals exactly ``len(current) - LCA``.

  (b) MOVED REPLAY TARGET IS RELOCATED, NOT STALE-TAPPED. A hard-reset replay
      step whose element has SHIFTED on the live page (different scroll offset /
      layout than when recorded) must be template-relocated to the element's new
      position before clicking — not tapped at the stored pixel coordinate. We
      record a step at one coordinate, make the live frame place the element
      somewhere else, and assert the executed CLICK lands on the NEW position.
      A step with NO confident template match must fall back to the stored coord.

Pure offline: a fake env records actions and a stub ``visual_relocate.relocate``/
``relocate_near`` returns a scripted "live" position, so no OpenCV/screenshots are
needed and the test is fast + deterministic.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui_rewalk.src.core.visual_traversal import visual_backtrack as vb
from gui_rewalk.src.core.visual_traversal.visual_backtrack import VisualBacktracker


def _click(x, y):
    return {"action_type": "CLICK", "parameters": {"x": x, "y": y, "button": "left"}}


class FakeEnv:
    """Records BACK presses and replayed (non-BACK) actions separately."""
    vm_platform = "android"

    def __init__(self):
        self.backs = 0
        self.replayed = []
        self.relaunched = 0

    def step(self, action, pause=0.0):
        if (action.get("action_type") == "PRESS"
                and action.get("parameters", {}).get("key") == "back"):
            self.backs += 1
        else:
            self.replayed.append(action)
        return {"screenshot": b"PNGDATA"}


def _make_backtracker(env, arrived=True, relaunch=None, arrived_fn=None):
    bt = VisualBacktracker(
        env=env, perception=None, registry=None,
        ssim_fn=lambda a, b: 1.0 if arrived else 0.0,
        relaunch_fn=relaunch,
        same_page_fn=None, on_app_fn=None,
    )
    # _arrived reads a real PNG file off disk; stub it for the offline test. A
    # custom ``arrived_fn(obs, target_path)`` lets a test make arrival depend on
    # state (e.g. "arrived only AFTER the BACK climb") so the new top-level
    # already-at-target short-circuit doesn't pre-empt the tier under test.
    bt._arrived = arrived_fn or (lambda obs, target_path: arrived)  # noqa: E731
    return bt


# ── (a) cheap tier engages over hard reset ──────────────────────────────────
def test_cheap_tier_chosen_over_hard_reset():
    """current shares a 2-step prefix with target; backtrack_to must take the
    cheap BACK-to-ancestor tier and NEVER call relaunch_fn (the hard reset)."""
    prefix = [_click(100, 100), _click(150, 200)]
    current = prefix + [_click(300, 300), _click(320, 320)]   # we are HERE (len 4)
    target = prefix + [_click(400, 400)]                       # want to return (len 3)

    env = FakeEnv()

    def _relaunch():
        env.relaunched += 1
        return {"screenshot": b"ROOT"}

    L = VisualBacktracker._common_prefix_len(current, target)   # == 2
    expected_backs = len(current) - L                          # 4 - 2 = 2

    # We are NOT at the target until the cheap tier has BACKed to the ancestor
    # and replayed the suffix — so arrival becomes True only once the climb has
    # happened. This makes the top-level already-at-target short-circuit fail
    # (as it would live), forcing the cheap tier to do its work.
    def _arrived_after_climb(obs, target_path):
        return env.backs >= expected_backs

    bt = _make_backtracker(env, relaunch=_relaunch, arrived_fn=_arrived_after_climb)

    ok, _obs = bt.backtrack_to(
        target_state_id="tgt",
        target_screenshot_path="/nonexistent.png",   # _arrived stubbed
        action_path_from_root=target,
        current_obs={"screenshot": b"LIVE"},
        replay_hints=[None, None, None],
        current_path=current,
        current_replay_hints=[None, None, None, None],
    )

    assert ok, "backtrack_to should succeed via the cheap tier"
    assert env.relaunched == 0, (
        f"HARD RESET fired ({env.relaunched}x) — cheap tier did NOT engage")
    assert env.backs == expected_backs, (
        f"expected {expected_backs} BACK presses to the common ancestor, "
        f"got {env.backs}")
    assert len(env.replayed) == (len(target) - L), (
        f"expected {len(target) - L} suffix replay step(s), got {len(env.replayed)}")
    print(f"[a] cheap tier chosen: BACK x{env.backs} to ancestor (L={L}), "
          f"replayed {len(env.replayed)} suffix step(s), relaunch NOT called OK")


def test_return_to_parent_prefix_is_pure_ancestor():
    """The dominant case: live path is the child, target is its PARENT (a strict
    prefix). LCA == full parent path, so the cheap tier BACKs the divergent steps
    with ZERO suffix replay and no hard reset (this is the call site that used to
    omit current_path and therefore never fired the cheap tier)."""
    parent = [_click(100, 100), _click(150, 200)]
    child = parent + [_click(300, 300)]                        # we just opened this

    env = FakeEnv()

    def _relaunch():
        env.relaunched += 1
        return {"screenshot": b"ROOT"}

    # arrival only AFTER the single divergent BACK (pure-ancestor return), so the
    # top-level already-at-target short-circuit doesn't pre-empt the climb.
    def _arrived_after_climb(obs, target_path):
        return env.backs >= 1

    bt = _make_backtracker(env, relaunch=_relaunch, arrived_fn=_arrived_after_climb)
    ok, _ = bt.backtrack_to(
        target_state_id="parent",
        target_screenshot_path="/nonexistent.png",
        action_path_from_root=parent,           # target = parent
        current_obs={"screenshot": b"CHILD"},
        replay_hints=[None, None],
        current_path=child,                      # live = child
        current_replay_hints=[None, None, None],
    )
    assert ok and env.relaunched == 0, "return-to-parent must use the cheap tier"
    assert env.backs == 1 and not env.replayed, (
        f"pure-ancestor return: expected 1 BACK + 0 replay, "
        f"got {env.backs} BACK / {len(env.replayed)} replay")
    print("[a2] return-to-parent (pure ancestor) uses cheap tier: 1 BACK, "
          "0 suffix replay, no hard reset OK")


# ── (b) moved replay target relocated via template, not stale-tapped ─────────
def test_replay_relocates_moved_target(monkeypatch_relocate):
    """A replay CLICK whose element MOVED on the live frame must be retargeted to
    the relocated position; a step with no confident match falls back to the
    stored coordinate."""
    env = FakeEnv()
    bt = _make_backtracker(env, arrived=True)

    STORED = (200, 500)        # where the element was when recorded
    MOVED = (200, 380)         # where the live template match finds it now

    # Step 0: element MOVED -> relocate returns MOVED. Step 1: NO match (None) ->
    # must fall back to the stored coordinate.
    monkeypatch_relocate(found={STORED: MOVED})

    action_path = [
        {"action_type": "CLICK",
         "parameters": {"x": STORED[0], "y": STORED[1], "button": "left"}},
        {"action_type": "CLICK",
         "parameters": {"x": 700, "y": 700, "button": "left"}},
    ]
    hints = [
        {"template": object(), "post_shot": None, "scroll_steps": 0},   # has template
        {"template": object(), "post_shot": None, "scroll_steps": 0},   # template, no match
    ]

    obs, derailed = bt._replay_steps(action_path, hints, {"screenshot": b"LIVE"})
    assert not derailed
    assert len(env.replayed) == 2, f"expected 2 replayed clicks, got {len(env.replayed)}"

    p0 = env.replayed[0]["parameters"]
    assert (p0["x"], p0["y"]) == MOVED, (
        f"moved target must be RELOCATED to {MOVED}, but clicked "
        f"({p0['x']},{p0['y']}) — stale-tapped the recorded coordinate")
    p1 = env.replayed[1]["parameters"]
    assert (p1["x"], p1["y"]) == (700, 700), (
        f"unmatched step must fall back to stored coord (700,700), "
        f"got ({p1['x']},{p1['y']})")
    print(f"[b] moved replay target relocated {STORED} -> {MOVED}; "
          f"unmatched step fell back to stored coord OK")


# ── tiny monkeypatch shim (no pytest dependency) ────────────────────────────
def _run_relocate_test():
    """Patch visual_relocate.relocate / relocate_near to a scripted lookup, run
    the (b) test, and restore — keeps the file runnable as a plain script."""
    saved_relocate = vb.__dict__.get("_reloc_patch_marker")  # noqa: F841
    import importlib
    reloc_mod = importlib.import_module(
        "gui_rewalk.src.core.visual_traversal.visual_relocate")
    orig_relocate = reloc_mod.relocate
    orig_relocate_near = reloc_mod.relocate_near

    state = {"found": {}}

    def _patch(found):
        state["found"] = found

    def fake_relocate(template, scene, threshold=0.8):
        # global match: not used by this test's first step (relocate_near hits
        # first); return None so a missing entry falls back to the stored coord.
        return None

    def fake_relocate_near(template, scene, expected_xy, radius=160, threshold=0.8):
        key = (int(expected_xy[0]), int(expected_xy[1]))
        if key in state["found"]:
            x, y = state["found"][key]
            return (x, y, 0.99)
        return None

    reloc_mod.relocate = fake_relocate
    reloc_mod.relocate_near = fake_relocate_near
    try:
        test_replay_relocates_moved_target(_patch)
    finally:
        reloc_mod.relocate = orig_relocate
        reloc_mod.relocate_near = orig_relocate_near


def main():
    test_cheap_tier_chosen_over_hard_reset()
    test_return_to_parent_prefix_is_pure_ancestor()
    _run_relocate_test()
    print("ALL PASS — cheap tier is chosen over the hard reset when a common "
          "ancestor exists, and a moved replay target is template-relocated "
          "instead of stale-tapped.")


if __name__ == "__main__":
    main()
