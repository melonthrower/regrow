"""Offline test: a functional page whose only difference is scrollable LIST
CONTENT must MERGE to ONE node — while a genuinely different page stays DISTINCT.

Reproduces the confirmed Calendar bug (result_lc_calendar): the Schedule view
registered as TWO state ids (9aa582d5 / ad9e31cc) purely because its infinite
agenda showed different months/illustrations on different visits. The two frames
share identical chrome (top bar + FAB) but their full-frame pHash distance is
~34-36 — beyond the loose-candidate gate (28) — so the PageIdentityJudge was
NEVER consulted and a 2nd node was minted.

No emulator, no a11y, no VLM. Two synthetic worlds:

  (1) REGISTRY MERGE — build same-page frames (fixed chrome top+bottom, random
      LOUD content middle that differs per visit) plus a genuinely-different page
      (different chrome). A stub judge stands in for the VLM and answers by chrome
      similarity (mirrors what the real VLM does: identity = stable chrome, not
      list rows). Asserts:
        * the two same-page frames merge to ONE state id (judge WAS reached via
          the new chrome-band loose gate),
        * the different page gets its OWN id (judge said different),
        * REGRESSION GUARD: with the chrome-band gate disabled the same-page 2nd
          frame would NOT even reach the judge (full-frame distance > loose) —
          proving the chrome band is what fixes it,
        * the judge is NOT over-consulted into a false merge (different page).

  (2) AGGREGATE DAMP — a fake never-ending list (every swipe yields brand-new
      rows, like the infinite agenda). Asserts _scroll_aggregate hits the cap,
      flags it, and TRIMS the runaway tail to a STABLE element set whose size is
      identical across two visits with DIFFERENT fling jitter (so the captured
      node no longer varies 103<->114).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

from gui_rewalk.src.core.visual_traversal import visual_state as vs
from gui_rewalk.src.core.visual_traversal.visual_state import (
    VisualStateRegistry, chrome_band_phash)

W, H = 360, 720
TOP_BAND = int(H * 0.16)
BOT_BAND = int(H * 0.16)


def _png(arr):
    return cv2.imencode(".png", arr)[1].tobytes()


def _frame(top_bar_color, fab_color, content_seed, chrome_style="schedule"):
    """A phone frame: a top bar + (optionally) a FAB as the persistent CHROME,
    and a LOUD, structurally-rich content middle seeded by ``content_seed`` — an
    upsampled low-res random field that looks like the Calendar month
    illustrations (fish ocean vs winter scene): different seeds diverge the
    full-frame pHash by ~34 (the real bug magnitude) while the chrome bands stay
    identical for the SAME ``chrome_style``.

    Same ``chrome_style`` + different seed == the SAME page scrolled to different
    rows (the Schedule bug). A different ``chrome_style`` lays out the bar icons
    differently and drops the FAB (like a Search/detail page) so its chrome-band
    pHash GENUINELY differs — a real different page, which the judge must reject.
    (A mere COLOR change of the bar is invisible to pHash, so distinctness must
    come from STRUCTURE, exactly as real different pages differ.)"""
    img = np.full((H, W, 3), 245, np.uint8)
    img[0:TOP_BAND] = top_bar_color
    ic_y0, ic_y1 = int(TOP_BAND * 0.3), int(TOP_BAND * 0.7)
    if chrome_style == "schedule":
        # left hamburger + three right-side action icons + FAB bottom-right
        img[ic_y0:ic_y1, 20:70] = (255, 255, 255)
        for cx in (W - 200, W - 130, W - 70):
            img[ic_y0:ic_y1, cx:cx + 40] = (255, 255, 255)
    else:  # "search"/detail: a back arrow + a wide search field, NO FAB
        img[ic_y0:ic_y1, 20:60] = (255, 255, 255)
        img[ic_y0:ic_y1, 90:W - 30] = (255, 255, 255)
    # LOUD content middle: a 16x9 random field upsampled with cubic interpolation
    # -> big smooth blotches with high structural variance, dominating the frame
    # pHash exactly like a full-width illustration does.
    mid_h = H - BOT_BAND - TOP_BAND
    rng = np.random.RandomState(content_seed)
    small = rng.randint(0, 256, (16, 9, 3)).astype(np.uint8)
    img[TOP_BAND:TOP_BAND + mid_h] = cv2.resize(
        small, (W, mid_h), interpolation=cv2.INTER_CUBIC)
    img[H - BOT_BAND:H] = 245
    if chrome_style == "schedule":
        cv2.circle(img, (W - 50, H - 50), 34, fab_color, -1)
    return img


def _stub_judge_factory():
    """A VLM stand-in: 'same functional page?' answered by CHROME similarity.

    Mirrors the real PageIdentityJudge verdict (identity = stable chrome / FAB /
    nav, NOT the scrollable rows). Same chrome -> same=True; different chrome ->
    same=False. Counts how often it was consulted so the test can assert the
    chrome-band gate actually delivered the near-miss to the judge."""
    calls = {"n": 0}

    def judge(cand_path, cur_bytes):
        calls["n"] += 1
        with open(cand_path, "rb") as f:
            cand = f.read()
        d = chrome_band_phash(cand) - chrome_band_phash(cur_bytes)
        return d <= 8  # same chrome => same functional page

    return judge, calls


# ── world (1): registry merge ───────────────────────────────────────────────

def test_registry_merge(tmpdir):
    BLUE = (200, 120, 30)   # Schedule page chrome
    GREEN = (40, 160, 60)   # a DIFFERENT page's chrome
    FAB = (255, 90, 80)

    # Same page (Schedule), two scroll positions: same chrome, different content.
    # seeds 1 vs 15 diverge the full-frame pHash by ~34 (the real bug magnitude).
    sched_a = _frame(BLUE, FAB, content_seed=1, chrome_style="schedule")
    sched_b = _frame(BLUE, FAB, content_seed=15, chrome_style="schedule")
    # A genuinely different page: a Search/detail page — different bar layout, no
    # FAB -> its chrome-band pHash genuinely differs (the judge must reject it).
    other = _frame(GREEN, (120, 120, 120), content_seed=3, chrome_style="search")

    pa = os.path.join(tmpdir, "a.png")
    pb = os.path.join(tmpdir, "b.png")
    po = os.path.join(tmpdir, "o.png")
    for p, im in ((pa, sched_a), (pb, sched_b), (po, other)):
        cv2.imwrite(p, im)
    ba, bb, bo = _png(sched_a), _png(sched_b), _png(other)

    # sanity: the bug precondition — full-frame distance of the two same-page
    # frames must EXCEED the loose gate (else there'd be nothing to fix).
    import imagehash
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    fa = imagehash.hex_to_hash(StateGraph.compute_visual_state_id(ba))
    fb = imagehash.hex_to_hash(StateGraph.compute_visual_state_id(bb))
    full_d = fa - fb
    chrome_d = chrome_band_phash(ba) - chrome_band_phash(bb)
    print(f"[1] same-page frames: full-frame pHash dist={full_d}, "
          f"chrome-band dist={chrome_d} (loose gate={VisualStateRegistry.LOOSE_DISTANCE})")
    assert full_d > VisualStateRegistry.LOOSE_DISTANCE, (
        "test invalid: synthetic same-page frames are too similar full-frame "
        "to reproduce the bug")
    assert chrome_d <= VisualStateRegistry.LOOSE_DISTANCE, (
        "test invalid: chrome band not close enough to reach the judge")

    judge, calls = _stub_judge_factory()
    reg = VisualStateRegistry()

    id_a, new_a = reg.register(ba, pa, judge=judge)
    assert new_a, "first Schedule frame must be a NEW state"
    id_b, new_b = reg.register(bb, pb, judge=judge)
    assert not new_b, ("SAME Schedule page (different list content) must MERGE, "
                       "not fork a 2nd node")
    assert id_b == id_a, "merged frame must adopt the existing state id"
    assert calls["n"] >= 1, ("the page-identity judge must have been CONSULTED "
                             "for the near-miss (chrome-band gate)")
    print(f"[1] same page merged: {id_a} == {id_b}  (judge consulted {calls['n']}x)")

    id_o, new_o = reg.register(bo, po, judge=judge)
    assert new_o and id_o != id_a, ("a genuinely different page (different "
                                    "chrome) must stay DISTINCT — no over-merge")
    print(f"[1] different page distinct: {id_o} != {id_a}")

    # REGRESSION GUARD: turn the chrome-band gate OFF (LOOSE_DISTANCE shrunk so
    # only the full-frame distance matters and the chrome-only path is moot) and
    # confirm the SAME-page 2nd frame would NOT reach the judge -> would fork.
    judge2, calls2 = _stub_judge_factory()
    reg2 = VisualStateRegistry()
    # simulate "no chrome lever": full-frame distance only, by clearing chrome map
    reg2.register(ba, pa, judge=judge2)
    reg2._chrome.clear()   # remove chrome anchors -> _loose_candidates full-frame only
    id_b2, new_b2 = reg2.register(bb, pb, judge=judge2)
    assert new_b2, ("control: without the chrome-band anchor the same page forks "
                    "(proves the chrome band is the fix)")
    print(f"[1] control (no chrome anchor): same page FORKED as expected "
          f"(judge consulted only {calls2['n']}x) — chrome band is the lever")


# ── world (2): aggregate damp on a non-terminating list ─────────────────────

class _InfiniteListEnv:
    """Every down-swipe scrolls a never-ending list by a JITTERY amount, always
    revealing brand-new rows (the infinite agenda). Up-swipe restores."""
    vm_platform = "android"
    ROW_H = 90

    def __init__(self, deltas):
        self.offset = 0
        self.deltas = deltas
        self.i = 0

    def _render(self):
        img = np.full((H, W, 3), 250, np.uint8)
        img[0:TOP_BAND] = (200, 120, 30)  # stable top bar
        # rows depend on absolute offset so each scroll shows NEW content forever
        first_row = self.offset // self.ROW_H
        for k in range(0, H // self.ROW_H + 2):
            ry = k * self.ROW_H - (self.offset % self.ROW_H) + TOP_BAND
            if ry + self.ROW_H < 0 or ry > H:
                continue
            r = first_row + k
            rng = np.random.RandomState(r * 7 + 13)
            col = rng.randint(0, 256, 3).tolist()
            y0 = max(0, ry)
            y1 = min(H, ry + self.ROW_H - 6)
            if y1 > y0:
                img[y0:y1] = col
                img[y0:min(y1, y0 + 18), 20:W - 20] = (
                    rng.rand(min(18, y1 - y0), W - 40, 3) * 255).astype(np.uint8)
        return img

    def step(self, action, pause=0.0):
        if action.get("action_type") == "SCROLL":
            d = self.deltas[min(self.i, len(self.deltas) - 1)]
            self.i += 1
            direction = action["parameters"].get("direction", "down")
            if direction == "down":
                self.offset += d
            else:
                self.offset = max(0, self.offset - d)
        return {"screenshot": _png(self._render())}


def _bind_engine(env):
    """Borrow the real _scroll_aggregate (+ its helpers) on a minimal shim, the
    same trick test_scroll_locate uses, so we exercise the actual engine code."""
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
    from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement

    class _Perc:
        """Perceive the rows currently on screen as VisualElements (no YOLO/VLM)."""
        def detect_and_name(self, shot):
            img = cv2.imdecode(np.frombuffer(shot, np.uint8), cv2.IMREAD_COLOR)
            els = []
            # one element per visible row band (below the top bar)
            for k, y in enumerate(range(TOP_BAND + 10, H - 30, _InfiniteListEnv.ROW_H)):
                els.append(VisualElement(
                    id=k, name=f"row@{y}", bbox_xywh=[20, y, W - 40, 40],
                    center=[W // 2, y + 20]))
            return els

    class Shim:
        pass
    shim = Shim()
    shim.env = env
    shim.perception = _Perc()
    shim.focus_guard = None
    # instance methods need self bound; _frame_phash is a @staticmethod and must
    # be set as the PLAIN function (binding it to self would inject a bogus first
    # arg -> the aggregate would silently except out and return early).
    for m in ("_scroll_aggregate", "_scroll_back_to_top"):
        setattr(shim, m, getattr(VisualTraversalEngine, m).__get__(shim))
    shim._frame_phash = staticmethod(
        VisualTraversalEngine.__dict__["_frame_phash"].__func__).__func__
    return shim, _Perc()


def test_aggregate_damp():
    from gui_rewalk.src.core.visual_traversal.visual_engine import (
        MAX_BELOW_FOLD_ON_RUNAWAY, MAX_SCROLL_STEPS)

    counts = []
    below_counts = []
    for deltas in ([150, 170, 140, 160, 150, 150, 150, 150, 150, 150],
                   [90, 240, 110, 300, 120, 180, 150, 200, 130, 170]):
        env = _InfiniteListEnv(deltas)
        shim, perc = _bind_engine(env)
        env.offset = 0
        first = perc.detect_and_name(_png(env._render()))
        n_top = len(first)
        agg = shim._scroll_aggregate({"screenshot": _png(env._render())}, first)
        n_below = sum(1 for e in agg if getattr(e, "scroll_steps", 0) > 0)
        counts.append(len(agg))
        below_counts.append(n_below)
        print(f"[2] infinite list (jitter {deltas[:3]}...): aggregated {len(agg)} "
              f"rows ({n_top} top + {n_below} below-fold)")
        # the runaway below-fold contribution is capped at a fixed COUNT
        assert n_below <= MAX_BELOW_FOLD_ON_RUNAWAY, (
            f"runaway tail not trimmed: {n_below} below-fold > cap "
            f"{MAX_BELOW_FOLD_ON_RUNAWAY}")
        # and the untrimmed list would have been WAY larger (sanity: an infinite
        # list over MAX_SCROLL_STEPS swipes reveals far more than the cap).
        assert n_below == MAX_BELOW_FOLD_ON_RUNAWAY, (
            "infinite list should fill the below-fold cap exactly")

    assert counts[0] == counts[1], (
        f"non-terminating list element count not STABLE across visits with "
        f"different jitter: {counts[0]} vs {counts[1]} (this is exactly the "
        f"103 vs 114 Schedule fork; the fixed-count cap must make it reproduce)")
    print(f"[2] element set STABLE across visits despite jitter: "
          f"{counts[0]} == {counts[1]} (capped below-fold {below_counts[0]})")


def main():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        test_registry_merge(td)
    test_aggregate_damp()
    print("\nALL PASS — same functional page (only list content differs) merges "
          "to ONE node via the chrome-band loose gate + VLM judge; a genuinely "
          "different page stays distinct; a non-terminating list is trimmed to a "
          "STABLE element set across visits.")


if __name__ == "__main__":
    main()
