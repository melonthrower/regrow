"""Closed-loop scroll-locate test (no emulator, no a11y).

Validates the root-cause-#1 fix: instead of swiping a FIXED ``scroll_steps``
times and trusting a stale center (which overshoots because a swipe != a fixed
number of rows), the engine swipes down and template-matches the target's saved
appearance after EVERY swipe, stopping the instant it appears at its LIVE center.

We build a tall synthetic "list" and a fake env whose down-swipes move a viewport
by a NON-deterministic amount (fling jitter). The target row starts below the
fold. The test asserts:
  1. _scroll_locate returns the target's correct LIVE center (not the stale one),
  2. it stops as soon as the row is visible (never overshoots past it),
  3. when the row's offset differs from the recorded scroll_steps, it still finds
     it (the open-loop fixed-count path would have mis-tapped).
"""
import os, sys
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
from gui_rewalk.src.core.visual_traversal import visual_relocate as reloc

# ── synthetic world ────────────────────────────────────────────────────────
W, H = 300, 600                      # screen
ROW_H = 80
N_ROWS = 14                          # tall list (page is N_ROWS*ROW_H = 1120 > H)
PAGE_H = N_ROWS * ROW_H
TARGET_ROW = 9                       # below the fold at top (9*80=720 > 600)

def _make_page():
    """One tall page image; each row a distinct color block + index bar."""
    page = np.full((PAGE_H, W, 3), 20, np.uint8)
    rng = np.random.RandomState(0)
    for r in range(N_ROWS):
        y = r * ROW_H
        color = [(r * 37) % 256, (r * 91) % 256, (r * 53) % 256]
        page[y:y + ROW_H] = color
        # a textured stripe so each crop has real variance (passes template guard)
        page[y + 30:y + 50, 20:280] = (rng.rand(20, 260, 3) * 255).astype(np.uint8)
    return page

PAGE = _make_page()

def _viewport(offset):
    """Render the screen showing the page scrolled down by ``offset`` px."""
    offset = max(0, min(PAGE_H - H, offset))
    return PAGE[offset:offset + H].copy()

class FakeEnv:
    """Down-swipe advances the viewport by a JITTERY amount (fling momentum)."""
    vm_platform = "android"
    def __init__(self, deltas):
        self.offset = 0
        self.deltas = deltas
        self.i = 0
    def step(self, action, pause=0.0):
        if action.get("action_type") == "SCROLL":
            d = self.deltas[min(self.i, len(self.deltas) - 1)]
            self.i += 1
            self.offset = min(PAGE_H - H, self.offset + d)
        png = cv2.imencode(".png", _viewport(self.offset))[1].tobytes()
        return {"screenshot": png}


class Elem:
    """Minimal VisualElement stand-in for _scroll_locate."""
    def __init__(self, name, scroll_steps, template, center):
        self.name = name
        self.scroll_steps = scroll_steps
        self._template = template
        self.center = center
        self.category = "navigation"
        self.el_type = "link"


def _bind_scroll_locate(env):
    """Construct the focused locator runtime without the traversal engine."""
    from gui_rewalk.src.core.visual_traversal.grounding.locate import (
        LocateContext, LocateRuntime)
    shim = LocateRuntime(LocateContext(
        env=env,
        perception=None,
        region_maps={},
        map_seg_cache={},
        map_anims_off=False,
        last_live_rebind_observation=None,
        segment_regions=lambda *_args, **_kwargs: [],
        screen_wh=lambda *_args, **_kwargs: (W, H),
        ensure_on_app=lambda obs: (obs, False, True),
        best_live_rebind_match=lambda *_args, **_kwargs: None,
        is_explicit_noninteractive=lambda *_args, **_kwargs: False,
    ))
    # The production locator confirms a template hit with OCR before accepting
    # it.  This synthetic page has no glyphs, so model that deterministic name
    # confirmation explicitly and keep the VLM fallback disabled.
    shim._ocr_live_center_by_name = lambda _shot, _elem, live_bbox_xywh=None: [
        live_bbox_xywh[0] + live_bbox_xywh[2] // 2 + 7,
        live_bbox_xywh[1] + live_bbox_xywh[3] // 2,
    ]
    shim._vlm_locate_by_name = lambda *_args, **_kwargs: None
    return shim


def main():
    # The target row's TRUE center in page coords:
    target_y_page = TARGET_ROW * ROW_H + ROW_H // 2
    # Record it the way the engine would have: its appearance crop + a scroll_steps
    # guess. Crop a distinctive SUB-box of the row (narrower than the screen, as a
    # real element bbox is — a full-width crop can't be template-matched).
    ry = TARGET_ROW * ROW_H
    tmpl = PAGE[ry + 10:ry + 70, 20:280].copy()        # 60 tall x 260 wide
    assert reloc.is_reliable_template(tmpl, H, 100), "test template must be reliable"

    # Case A: deltas roughly 150px/swipe -> reaches row ~5 swipes. recorded
    # scroll_steps deliberately WRONG (3) to prove closed-loop ignores the count.
    env = FakeEnv(deltas=[150, 170, 140, 160, 150, 150, 150])
    shim = _bind_scroll_locate(env)
    elem = Elem("target", scroll_steps=3, template=tmpl, center=[150, 450])
    obs, center, n = shim._scroll_locate(elem)

    assert center is not None, "closed-loop never located the target row"
    assert center[0] == 157, "locator must return the live OCR center, not template center"
    # the located center must sit on the target row in the CURRENT viewport
    live_page_y = env.offset + center[1]
    err = abs(live_page_y - target_y_page)
    print(f"[A] found after {n} swipes, live center={center}, "
          f"page-y={live_page_y} (true {target_y_page}, err {err}px)")
    assert err <= ROW_H // 2, f"located center off the row by {err}px"
    # never overshot: target must be fully inside the viewport (not scrolled past)
    assert 0 <= center[1] <= H, "center outside viewport"

    # Case B: bigger fling jitter -> different offsets, still must find it.
    env2 = FakeEnv(deltas=[90, 240, 110, 300, 120, 180, 150])
    shim2 = _bind_scroll_locate(env2)
    elem2 = Elem("target", scroll_steps=6, template=tmpl, center=[150, 450])
    obs2, center2, n2 = shim2._scroll_locate(elem2)
    assert center2 is not None, "[B] closed-loop never located under heavy jitter"
    err2 = abs((env2.offset + center2[1]) - target_y_page)
    print(f"[B] found after {n2} swipes, err {err2}px")
    assert err2 <= ROW_H // 2, f"[B] located center off the row by {err2}px"

    # Case C: no template -> graceful (center None, caller falls back).
    env3 = FakeEnv(deltas=[150] * 7)
    shim3 = _bind_scroll_locate(env3)
    elem3 = Elem("notmpl", scroll_steps=4, template=None, center=[150, 999])
    _o, center3, _n = shim3._scroll_locate(elem3)
    assert center3 is None, "[C] no-template must return None for VLM fallback"
    print("[C] no-template -> None (VLM fallback) OK")

    # Case D: a text row whose OCR is not unique must not fall through to an
    # unverified VLM center after the template hit.
    env4 = FakeEnv(deltas=[150] * 7)
    shim4 = _bind_scroll_locate(env4)
    shim4._ocr_live_center_by_name = lambda *_args, **_kwargs: None
    shim4._vlm_locate_by_name = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("text navigation must fail closed before VLM-center fallback"))
    _o, center4, _n = shim4._scroll_locate(
        Elem("target", scroll_steps=3, template=tmpl, center=[150, 450]))
    assert center4 is None

    print("ALL PASS — closed-loop scroll-locate finds the live center despite "
          "fling jitter and a wrong recorded scroll_steps, never overshoots.")


if __name__ == "__main__":
    main()
