"""Offline test: identity is CONTENT (group-folded button+label set), NOT pixels.

[方向1 2026-07-08] pHash no longer decides same-vs-different. For an EMPTY
region_set (touch / mobile / modal / sparse), register() merges by:
  1. EXACT-identical frame (pHash dist==0) — the ONLY allowed pHash use (an
     action that produced no visual change is the same node);
  2. CONTENT identity — the group-FOLDED signature (``signature_names``): a list
     whose rows differ but share a ``group`` folds to ONE ``grp:<g>`` token, so
     two visits to the SAME page with DIFFERENT list data get the SAME signature
     -> SAME ``_button_set_id`` -> MERGE. A genuinely different page (different
     skeleton buttons) folds to a different signature -> its OWN id.

Reproduces the confirmed Calendar bug (same Schedule page, different agenda rows
per visit) WITHOUT pHash / SSIM / VLM-judge: the fix is now the group-fold, and
this test drives it end-to-end through the REAL ``signature_names`` +
``register``. The old test drove the removed pHash-chrome-loose-gate + VLM-judge
path; that path is gone (方向1), so this asserts the new content contract.

No emulator, no a11y, no VLM. Two worlds:

  (1) CONTENT IDENTITY — same skeleton + a grouped list whose rows differ across
      two DIFFERENT-pixel frames must MERGE (content path, not exact-identical);
      an identical frame merges via dist==0; a different-skeleton page stays
      DISTINCT. All with region_set EMPTY (the mobile/touch path).

  (2) AGGREGATE DAMP — a fake never-ending list (every swipe yields brand-new
      rows, like the infinite agenda). Asserts _scroll_aggregate hits the cap,
      flags it, and TRIMS the runaway tail to a STABLE element set whose size is
      identical across two visits with DIFFERENT fling jitter (so the captured
      node no longer varies 103<->114). UNCHANGED by 方向1.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

from gui_rewalk.src.core.visual_traversal.visual_state import (
    VisualStateRegistry, signature_names)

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


class _El:
    """Minimal grounded-element stub: signature_names only reads .name / .group."""
    def __init__(self, name, group=""):
        self.name = name
        self.group = group


def _sig(skeleton, grouped_rows):
    """Fold like the engine does: signature_names(skeleton + grouped list rows).

    ``skeleton`` = the page's stable non-group buttons (nav/title/fields).
    ``grouped_rows`` = list of (name, group) — homogeneous list items; rows with
    the same group fold to ONE ``grp:<group>`` token regardless of their names,
    so different data on different visits yields the SAME signature."""
    els = [_El(n) for n in skeleton] + [_El(n, g) for (n, g) in grouped_rows]
    return signature_names(els)


# ── world (1): content identity (group-fold), region_set EMPTY ──────────────

def test_content_identity(tmpdir):
    EMPTY = set()          # touch/mobile/modal/sparse -> the content-identity path
    BLUE, GREEN, FAB = (200, 120, 30), (40, 160, 60), (255, 90, 80)

    # Schedule page, two visits: SAME skeleton, a grouped agenda whose rows DIFFER
    # (different months) but share group 'event_item'. Pixels differ (seeds 1/15,
    # full-frame pHash ~34 — the real bug magnitude) so this is NOT the dist==0
    # path; the merge must come from the group-FOLDED signature.
    sched_a = _frame(BLUE, FAB, content_seed=1, chrome_style="schedule")
    sched_b = _frame(BLUE, FAB, content_seed=15, chrome_style="schedule")
    other = _frame(GREEN, (120, 120, 120), content_seed=3, chrome_style="search")
    pa, pb, po = (os.path.join(tmpdir, f) for f in ("a.png", "b.png", "o.png"))
    for p, im in ((pa, sched_a), (pb, sched_b), (po, other)):
        cv2.imwrite(p, im)
    ba, bb, bo = _png(sched_a), _png(sched_b), _png(other)

    SCHED_SKEL = ["Schedule View", "Month Toggle", "Add Event"]
    sig_a = _sig(SCHED_SKEL, [("Jan 3 Dentist", "event_item"),
                             ("Jan 9 Standup", "event_item")])
    sig_b = _sig(SCHED_SKEL, [("Mar 21 Flight", "event_item"),
                             ("Mar 28 Gym", "event_item"),
                             ("Mar 30 Review", "event_item")])
    # the fold makes different agenda data collapse to the SAME signature
    assert sig_a == sig_b, f"group-fold should equalise agenda visits: {sig_a} vs {sig_b}"

    # sanity: frames are pixel-DIFFERENT (so a merge can't be the dist==0 shortcut)
    import imagehash
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    fa = imagehash.hex_to_hash(StateGraph.compute_visual_state_id(ba))
    fb = imagehash.hex_to_hash(StateGraph.compute_visual_state_id(bb))
    assert (fa - fb) > 0, "test invalid: frames identical — would merge via dist==0"

    reg = VisualStateRegistry()
    id_a, new_a = reg.register(ba, pa, button_names=sig_a, region_set=EMPTY)
    assert new_a, "first Schedule frame must be a NEW state"
    id_b, new_b = reg.register(bb, pb, button_names=sig_b, region_set=EMPTY)
    assert not new_b and id_b == id_a, (
        "SAME page (different agenda data) must MERGE via group-folded content id "
        f"— got new={new_b} id_b={id_b} id_a={id_a}")
    print(f"[1] content merge: {id_a} == {id_b} (folded sig {sig_a})")

    # exact-identical frame (dist==0) also merges — the one allowed pHash use
    id_a2, new_a2 = reg.register(ba, pa, button_names=sig_a, region_set=EMPTY)
    assert not new_a2 and id_a2 == id_a, "identical frame must merge via dist==0"

    # a genuinely different page (different skeleton) stays DISTINCT — no over-merge
    sig_o = _sig(["Search Field", "Result Count", "Recent Query"], [])
    id_o, new_o = reg.register(bo, po, button_names=sig_o, region_set=EMPTY)
    assert new_o and id_o != id_a, (
        f"different-skeleton page must stay DISTINCT — got id_o={id_o} id_a={id_a}")
    print(f"[1] different page distinct: {id_o} != {id_a}")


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
        test_content_identity(td)
    test_aggregate_damp()
    print("\nALL PASS — same functional page (only list content differs) merges "
          "to ONE node via the GROUP-FOLDED content signature (no pHash/SSIM/VLM "
          "judge); an identical frame merges via dist==0; a different-skeleton "
          "page stays distinct; a non-terminating list is trimmed to a STABLE "
          "element set across visits.")


if __name__ == "__main__":
    main()
