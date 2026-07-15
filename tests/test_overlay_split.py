"""Offline test: an OVERLAY that exposes new tappable controls (nav drawer / menu
/ dialog / bottom-sheet / compose-editor) must be a DIFFERENT, separately-
explorable state — WITHOUT regressing the scroll/data content-merge.

[方向1 2026-07-08] The mechanism CHANGED. Overlay-split is no longer decided by
the VLM PageIdentityJudge + chrome-band loose gate (removed). For an EMPTY
region_set (touch / mobile / modal), identity is the group-FOLDED button+label
signature (``signature_names``):

  * an overlay exposes NEW tappable controls -> the frame's signature differs from
    the base page -> a DIFFERENT ``_button_set_id`` -> a NEW state (naturally, no
    judge). Containment (``identify_by_buttons``) only re-merges a frame whose
    buttons are a SUBSET of a known node (a mid-scroll viewport) — an overlay adds
    controls, so it is never a subset -> never falsely merged.
  * pure scroll / data variation keeps the SAME control set -> SAME folded
    signature -> MERGE (the content-merge fix, preserved).

The VLM judge + ``_PAGE_IDENTITY_PROMPT`` are RETAINED but now serve ONLY the
desktop non-empty-region ±1-region "ambiguous" band (seg jitter). An overlay
changes the region set by more than ±1, so the judge no longer arbitrates it —
hence this file no longer asserts the prompt drives overlay-split (that would
test a superseded path). ``test_judge_prompt_retained`` keeps a light regression
lock on the prompt's same-vs-different direction for its remaining role.

REGISTRATION-ORDER caveat (documented, not a bug): base-page always registers
before its own overlay (you must be ON the page to open its menu), so base ⊆
overlay can't cause a reverse false-merge in practice.

No emulator, no a11y, no real VLM.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import cv2

from gui_rewalk.src.core.visual_traversal.visual_state import (
    VisualStateRegistry, signature_names)
from gui_rewalk.src.core.visual_traversal.prompts.navigation import (
    PAGE_IDENTITY_PROMPT,
)


class _El:
    """Minimal grounded-element stub: signature_names only reads .name / .group."""
    def __init__(self, name, group=""):
        self.name = name
        self.group = group


def _png(seed):
    """A distinct-pixel PNG per state so registers never collapse via dist==0
    (identity must come from the button set, not the image)."""
    rng = np.random.RandomState(seed)
    arr = (rng.rand(96, 96, 3) * 255).astype(np.uint8)
    return cv2.imencode(".png", arr)[1].tobytes()


def _sig(skeleton, grouped_rows):
    """Fold like the engine: signature_names(skeleton buttons + grouped rows)."""
    els = [_El(n) for n in skeleton] + [_El(n, g) for (n, g) in grouped_rows]
    return signature_names(els)


# ── (1) registry behaviour: overlay splits, scroll merges (button-set identity) ─

def test_overlay_split_and_scroll_merge(tmpdir):
    EMPTY = set()                       # touch/mobile/modal -> content-identity path
    DAY_SKEL = ["Day View", "Agenda List", "Add Event"]

    # base day-view + its grouped agenda
    base_els = [_El(n) for n in DAY_SKEL] + [_El("9:00 Standup", "event_item"),
                                             _El("14:00 Review", "event_item")]
    sig_base = signature_names(base_els)
    # SAME page scrolled: different agenda rows, SAME skeleton+group -> same sig
    sig_scroll = _sig(DAY_SKEL, [("18:00 Gym", "event_item"),
                                 ("20:00 Dinner", "event_item"),
                                 ("22:00 Read", "event_item")])
    # nav drawer: an opaque left panel of NEW nav entries (Day/Week/Month/Settings)
    sig_drawer = _sig(["Nav Day", "Nav Week", "Nav Month", "Nav Settings"], [])
    # options dropdown left the page visible -> base skeleton + NEW menu items
    sig_dropdown = _sig(DAY_SKEL + ["Sort By", "Filter", "Group By"],
                        [("9:00 Standup", "event_item")])
    # a genuinely different page (different skeleton, no overlay)
    sig_other = _sig(["Search Field", "Result Count", "Recent Query"], [])

    def _p(nm):
        p = os.path.join(tmpdir, nm + ".png")
        open(p, "wb").write(_png(hash(nm) & 0xffff))
        return p, _png(hash(nm) & 0xffff)

    reg = VisualStateRegistry()
    pa, ba = _p("base")
    id_a, new_a = reg.register(ba, pa, button_names=sig_base, region_set=EMPTY)
    reg.set_buttons(id_a, base_els)          # engine does this after grounding
    assert new_a, "base day-view must register as a NEW state"

    # NO REGRESSION: scrolled same-page merges (same folded signature)
    ps, bs = _p("scroll")
    id_s, new_s = reg.register(bs, ps, button_names=sig_scroll, region_set=EMPTY)
    assert not new_s and id_s == id_a, (
        f"scrolled same-page must MERGE via folded content id — new={new_s} "
        f"id_s={id_s} id_a={id_a}")
    print(f"(1) scroll/data variation MERGED: {id_s} == {id_a}")

    # THE FIX: nav-drawer overlay = new control set -> DISTINCT explorable state
    pd, bd = _p("drawer")
    id_d, new_d = reg.register(bd, pd, button_names=sig_drawer, region_set=EMPTY)
    assert new_d and id_d != id_a, (
        f"nav-drawer overlay (new controls) must SPLIT — new={new_d} id_d={id_d}")
    print(f"(1) nav-drawer overlay SPLIT: {id_d} != {id_a}")

    # dropdown superset (base buttons + new items) also splits: NOT a subset of base
    pdd, bdd = _p("dropdown")
    id_dd, new_dd = reg.register(bdd, pdd, button_names=sig_dropdown, region_set=EMPTY)
    assert new_dd and id_dd not in (id_a, id_d), (
        f"dropdown overlay exposing new items must SPLIT — new={new_dd} id={id_dd}")
    print(f"(1) dropdown overlay SPLIT: {id_dd}")

    # other-direction guard: genuinely different page stays distinct (no over-merge)
    po, bo = _p("other")
    id_o, new_o = reg.register(bo, po, button_names=sig_other, region_set=EMPTY)
    assert new_o and id_o not in (id_a, id_d, id_dd), (
        f"a genuinely different page must stay distinct — id_o={id_o}")
    print(f"(1) genuinely different page distinct: {id_o}")


# ── (2) judge prompt regression lock (its remaining desktop-ambiguity role) ────

def test_judge_prompt_retained():
    """The VLM page-identity judge is retained ONLY for the desktop non-empty
    region ±1 seg-jitter 'ambiguous' band. This is NOT the overlay-split path
    anymore (button-set decides that), so we only assert the prompt still offers
    BOTH verdict directions — a light lock so the retained prompt isn't silently
    gutted. Overlay-specific wording is no longer required here."""
    p = PAGE_IDENTITY_PROMPT
    assert "same=true" in p and "same=false" in p, (
        "judge prompt must still offer both same/different verdicts for the "
        "desktop ±1-region ambiguous band it still arbitrates")
    print("(2) judge prompt retained with both verdict directions (desktop "
          "±1-region ambiguity role)")


def main():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        test_overlay_split_and_scroll_merge(td)
    test_judge_prompt_retained()
    print("\nALL PASS — an overlay that exposes new tappable controls (drawer / "
          "menu) registers as a DISTINCT explorable state via the group-folded "
          "button-set signature (no pHash/chrome-band/VLM-judge), while a pure "
          "scroll/data variation still MERGES to one node; a genuinely different "
          "page stays distinct.")


if __name__ == "__main__":
    main()
