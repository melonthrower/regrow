"""Priority-3 offline test: closed-loop hard-reset replay.

No emulator, no VLM. Builds a fake env where the target button appears at a
DIFFERENT pixel position after a 'relaunch' than where it was originally clicked
(the exact root cause: stored coords captured at a different offset mis-tap).

Validates VisualBacktracker._replay_once:
  1. A CLICK with a saved template is RETARGETED to the button's LIVE position
     (template-match), so the replayed tap lands on the real button, not the
     stale stored coordinate.
  2. The per-step same_page tripwire STOPS the chain early when a replayed step
     lands on a different page than the recorded post-step screenshot (instead of
     blindly finishing a derailed chain and only noticing at the very end).
  3. _relaunch_with_retry retries once when the first relaunch yields no frame.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import cv2

from gui_rewalk.src.core.visual_traversal import visual_relocate as reloc
from gui_rewalk.src.core.visual_traversal.visual_backtrack import VisualBacktracker


W, H = 200, 400


def _scene(button_xy, tag):
    """A page with a distinctive button at button_xy and a page 'tag' stripe."""
    img = np.full((H, W, 3), 24, np.uint8)
    # page identity stripe at the top (different per logical page)
    img[0:20, :] = (tag * 41 % 256, tag * 17 % 256, tag * 89 % 256)
    bx, by = button_xy
    # the button: a textured block (reliable template)
    rng = np.random.RandomState(7)
    img[by-15:by+15, bx-40:bx+40] = (rng.rand(30, 80, 3) * 255).astype(np.uint8)
    return img


def _png(img):
    return cv2.imencode(".png", img)[1].tobytes()


class FakeEnv:
    """Records each CLICK's (x,y). After 'relaunch' the button sits at a NEW y."""
    vm_platform = "android"
    def __init__(self):
        self.clicks = []
        self.cur = None
    def step(self, action, pause=0.0):
        if action.get("action_type") == "CLICK":
            p = action["parameters"]
            self.clicks.append((p["x"], p["y"]))
        return {"screenshot": self.cur}


def main():
    # Original (record-time) button position vs LIVE (replay-time) position.
    REC_XY = (100, 150)
    LIVE_XY = (100, 250)            # button moved down 100px after relaunch
    template = reloc.crop_element(_scene(REC_XY, tag=1), [REC_XY[0]-40, REC_XY[1]-15, 80, 30])
    assert reloc.is_reliable_template(template, H, REC_XY[1]-15)

    # the page the click is SUPPOSED to lead to (post-step screenshot, tag=2)
    post_shot = _png(_scene((100, 100), tag=2))

    # ── Case 1: retarget the click to the live position ──────────────────────
    env = FakeEnv()
    # relaunch lands on the app root showing the button at its LIVE position
    root_live = _png(_scene(LIVE_XY, tag=1))
    def relaunch():
        env.cur = root_live
        return {"screenshot": root_live}
    # after the click, env should show the post page; emulate by flipping cur
    same_calls = {"n": 0}
    def same_page(stored, live):
        same_calls["n"] += 1
        # treat as same page iff the top stripe tag matches
        a = cv2.imdecode(np.frombuffer(stored, np.uint8), 1)[5, 5].tolist()
        b = cv2.imdecode(np.frombuffer(live, np.uint8), 1)[5, 5].tolist()
        return a == b

    bt = VisualBacktracker(env=env, perception=None, registry=None,
                           ssim_fn=lambda a, b: 0.0, relaunch_fn=relaunch,
                           same_page_fn=same_page)
    # make the post-click frame correct (tag=2) so the tripwire passes
    class Env2(FakeEnv):
        def step(self, action, pause=0.0):
            super().step(action, pause)
            if action.get("action_type") == "CLICK":
                self.cur = post_shot
            return {"screenshot": self.cur}
    env2 = Env2()
    def relaunch2():
        env2.cur = root_live
        return {"screenshot": root_live}
    bt2 = VisualBacktracker(env=env2, perception=None, registry=None,
                            ssim_fn=lambda a, b: 0.0, relaunch_fn=relaunch2,
                            same_page_fn=same_page)
    action = {"action_type": "CLICK", "parameters": {"x": REC_XY[0], "y": REC_XY[1]}}
    hint = {"template": template, "post_shot": post_shot, "scroll_steps": 0}
    obs, derailed = bt2._replay_once([action], [hint])
    assert env2.clicks, "no click was replayed"
    cx, cy = env2.clicks[-1]
    assert abs(cy - LIVE_XY[1]) <= 20, \
        f"click NOT retargeted: tapped y={cy}, live button at {LIVE_XY[1]}"
    assert not derailed, "should not derail when the post page matches"
    print(f"[1] CLICK retargeted to live position y={cy} (stale was {REC_XY[1]}), "
          f"tripwire passed (same page)")

    # ── Case 2: tripwire stops a DERAILED chain ──────────────────────────────
    class EnvWrong(FakeEnv):
        def step(self, action, pause=0.0):
            super().step(action, pause)
            if action.get("action_type") == "CLICK":
                self.cur = _png(_scene((100, 100), tag=9))  # WRONG page (tag 9 != 2)
            return {"screenshot": self.cur}
    envw = EnvWrong()
    def relaunchw():
        envw.cur = root_live
        return {"screenshot": root_live}
    btw = VisualBacktracker(env=envw, perception=None, registry=None,
                            ssim_fn=lambda a, b: 0.0, relaunch_fn=relaunchw,
                            same_page_fn=same_page)
    obs2, derailed2 = btw._replay_once([action], [hint])
    assert derailed2, "tripwire must flag derailment when post page differs"
    print("[2] per-step same_page tripwire flagged derailment (stopped early)")

    # ── Case 3: relaunch retry on an empty first frame ───────────────────────
    seq = [{"screenshot": None}, {"screenshot": root_live}]
    def flaky_relaunch():
        return seq.pop(0)
    env3 = FakeEnv()
    bt3 = VisualBacktracker(env=env3, perception=None, registry=None,
                            ssim_fn=lambda a, b: 0.0, relaunch_fn=flaky_relaunch)
    got = bt3._relaunch_with_retry()
    assert got is not None and got.get("screenshot") == root_live, \
        "relaunch retry must recover a usable frame"
    print("[3] relaunch retried once past an empty frame")

    print("ALL PASS — replay is closed-loop: per-step template-retarget + "
          "same-page tripwire, with a relaunch retry.")


if __name__ == "__main__":
    main()
