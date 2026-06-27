"""Priority-4 offline test: shared pHash-keyed VLM-role cache.

No emulator. Validates that identical frames cost ONE underlying call:
  1. on_app: same frame -> compute called once, second call served from cache;
     a DIFFERENT frame -> a fresh compute.
  2. same_page: identical (A,B) ordered pair cached; the SWAPPED pair (B,A) is a
     distinct key (order matters) so it is NOT wrongly served.
  3. AppFocusGuard / PageIdentityJudge wired to the cache call the agent only
     once for repeated identical inputs (the 6x-stacking + per-swipe waste fix).
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import cv2

from gui_rewalk.src.core.visual_traversal.visual_cache import VLMRoleCache
from gui_rewalk.src.core.visual_traversal.visual_agents import (
    AppFocusGuard, PageIdentityJudge)


def _png(val):
    img = np.full((60, 60, 3), val % 256, np.uint8)
    img[10:50, 10:50] = (val * 7) % 256  # give it some structure for a real pHash
    return cv2.imencode(".png", img)[1].tobytes()


def main():
    cache = VLMRoleCache()
    A, B = _png(30), _png(200)

    # 1. on_app caching
    calls = {"n": 0}
    def compute_true():
        calls["n"] += 1
        return True
    assert cache.get_on_app(A, compute_true) is True
    assert cache.get_on_app(A, compute_true) is True   # served from cache
    assert calls["n"] == 1, f"expected 1 compute, got {calls['n']}"
    cache.get_on_app(B, compute_true)                  # different frame -> compute
    assert calls["n"] == 2, calls["n"]
    print("[1] on_app: identical frame cached (1 compute), new frame recomputed")

    # 2. same_page ordered-pair caching
    sp = {"n": 0}
    def compute_same():
        sp["n"] += 1
        return True
    assert cache.get_same_page(A, B, compute_same) is True
    assert cache.get_same_page(A, B, compute_same) is True   # cached
    assert sp["n"] == 1, sp["n"]
    cache.get_same_page(B, A, compute_same)                  # swapped -> distinct key
    assert sp["n"] == 2, sp["n"]
    print("[2] same_page: (A,B) cached; (B,A) is a distinct ordered key")

    # 3. AppFocusGuard wired to cache calls the agent once for repeats
    class CountingAgent:
        def __init__(self):
            self.n = 0
        def predict_mm(self, prompt, images):
            self.n += 1
            return '{"on_app": true}', None
    ag = CountingAgent()
    guard = AppFocusGuard(ag, "settings", cache=VLMRoleCache())
    guard.on_app(A); guard.on_app(A); guard.on_app(A)
    assert ag.n == 1, f"guard agent called {ag.n}x for identical frame (want 1)"
    print("[3] AppFocusGuard: 3 identical observations -> 1 agent call")

    # 4. PageIdentityJudge wired to cache calls the agent once for the same pair
    class PJAgent:
        def __init__(self):
            self.n = 0
        def predict_mm(self, prompt, images):
            self.n += 1
            return '{"same": true}', None
    pa = PJAgent()
    judge = PageIdentityJudge(pa, cache=VLMRoleCache())
    judge.same_page(A, B); judge.same_page(A, B); judge.same_page(A, B)
    assert pa.n == 1, f"judge agent called {pa.n}x for identical pair (want 1)"
    print("[4] PageIdentityJudge: 3 identical pairs -> 1 agent call")

    print("ALL PASS — pHash cache collapses repeated identical VLM-role calls to "
          "one, with correct ordered-pair keying.")


if __name__ == "__main__":
    main()
