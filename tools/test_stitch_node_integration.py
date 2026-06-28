"""Offline integration test for the STITCH_NODE_IMAGE wiring in visual_engine.

No device, no YOLO, no VLM. A synthetic scrollable "page" is rendered into frames
by a mock env; a mock perception returns geometry-only boxes for arbitrary frames
(the YOLO-only capture path) and named elements for the COMPOSITE (the single
naming call). We drive the engine's real ``_register`` with the flag ON and assert
the integration contracts:

  1. the scroll-capture buffers are filled and the composite is built + perceived
     EXACTLY ONCE for naming (the VLM saving), not once-per-viewport;
  2. composite-detected elements are mapped back to a real (scroll_steps,
     in-viewport y) so they remain scrollable + clickable (scroll_steps in range,
     center y inside one viewport);
  3. IDENTITY stays tolerant — the registry's SSIM path stays the TOP frame
     (screenshots/<id>.png), NOT the tall composite; the composite is written to a
     SEPARATE __fullpage.png and only the graph/node artifact points at it;
  4. the node's saved image (node_artifacts/<id>/screenshot.png) is the FULL-PAGE
     composite (taller than one viewport);
  5. flag OFF reproduces the per-viewport path (composite never built; node image
     == one viewport; naming called per frame).

Run:  PYTHONPATH=.:OSWorld python tools/test_stitch_node_integration.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile

import numpy as np
from PIL import Image

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement
from gui_rewalk.src.core.visual_traversal import visual_engine as VE


# ── synthetic page + mock env ────────────────────────────────────────────────
W = 320
TOP_H = 36
BOT_H = 48
ROW_H = 30
N_ROWS = 40
VP_H = 480
CONTENT_H = N_ROWS * ROW_H
PAGE_H = TOP_H + CONTENT_H + BOT_H
WIN_H = VP_H - TOP_H - BOT_H


def _row_color(i):
    return ((37 * (i + 1)) % 160 + 40, (91 * (i + 1)) % 160 + 40,
            (53 * (i + 1)) % 160 + 40)


def _build_page():
    page = np.full((PAGE_H, W, 3), (235, 236, 238), dtype=np.uint8)
    page[:TOP_H] = (210, 212, 216)
    for i in range(N_ROWS):
        y0 = TOP_H + i * ROW_H
        page[y0:y0 + ROW_H] = _row_color(i)
        # high-frequency "text"-like stripes whose pattern is unique per row, so a
        # scroll genuinely changes the frame pHash (a flat solid band hashes nearly
        # identically before/after a scroll → the engine would read "no movement").
        for j in range(0, W - 20, 8):
            if (i * 7 + j) % 3 == 0:
                page[y0 + 8:y0 + ROW_H - 8, 16 + j:16 + j + 4] = (20, 20, 30)
    page[TOP_H + CONTENT_H:] = (210, 212, 216)
    return page


def _png(arr):
    buf = io.BytesIO()
    Image.fromarray(arr.astype(np.uint8)).save(buf, format="PNG")
    return buf.getvalue()


class MockEnv:
    """Renders a viewport at a running content offset; a down-swipe advances the
    offset by a LARGE fling step (tiny overlap) so the integration also exercises
    the element-anchored-offset branch of the stitcher."""

    vm_platform = "android"
    FLING = 380   # px/swipe (tiny overlap, like the real amount=1 fling)

    def __init__(self):
        self.page = _build_page()
        self.offset = 0

    def _shot(self):
        fr = np.zeros((VP_H, W, 3), dtype=np.uint8)
        fr[:TOP_H] = self.page[:TOP_H]
        c = self.page[TOP_H:TOP_H + CONTENT_H]
        off = min(self.offset, CONTENT_H - WIN_H)
        fr[TOP_H:TOP_H + WIN_H] = c[off:off + WIN_H]
        fr[TOP_H + WIN_H:] = self.page[TOP_H + CONTENT_H:]
        return _png(fr)

    def _get_obs(self):
        return {"screenshot": self._shot()}

    def step(self, action, pause=0.0):
        p = action.get("parameters", {})
        if action.get("action_type") == "SCROLL":
            d = p.get("direction")
            # honour frac if present (stitch uses a smaller swipe) just for realism
            step = self.FLING
            if d == "down":
                self.offset = min(self.offset + step, CONTENT_H - WIN_H)
            elif d == "up":
                self.offset = max(self.offset - step, 0)
        return self._get_obs()


class MockPerception:
    """detect()/detect_and_name() driven by the rows visible in a frame.

    ``detect_and_name`` counts how many times it is called (the naming budget). For
    a tall COMPOSITE it returns one element per row across the WHOLE page; for a
    single viewport it returns the rows currently visible. ``detect`` (YOLO-only)
    returns the same boxes without names — the capture path uses this and must NOT
    bump the naming counter."""

    def __init__(self):
        self.naming_calls = 0
        self.last_som_image = None
        self.last_node_local_functions = []
        self.cache = None
        self.reuse_named_elements_fn = None

    # rows whose band lies (partly) inside this image, as (name, center_y, h).
    # Sample at x=6 — the left margin holds the PURE row colour (the high-freq
    # "text" stripes live at x>=16), so row identity is read cleanly despite them.
    SAMPLE_X = 6

    @classmethod
    def _rows_in(cls, img):
        h = img.shape[0]
        sx = cls.SAMPLE_X
        out = []
        y = 0
        while y < h:
            px = img[y, sx]
            # chrome bars are (210,212,216)-ish; rows are saturated
            if abs(int(px[0]) - 210) > 12 or abs(int(px[1]) - 212) > 12:
                y2 = y
                while y2 < h and np.abs(img[y2, sx].astype(int)
                                       - px.astype(int)).max() <= 6:
                    y2 += 1
                cy = (y + y2) // 2
                out.append((f"row_{px[0]}_{px[1]}_{px[2]}", cy, y2 - y))
                y = y2
            else:
                y += 1
        return out

    def _img(self, shot):
        return np.asarray(Image.open(io.BytesIO(shot)).convert("RGB"))

    def detect(self, image):
        # mimic perception.detect: return [0,1] xyxy dicts (geometry only)
        img = np.asarray(image.convert("RGB"))
        h = img.shape[0]
        dets = []
        for _name, cy, bh in self._rows_in(img):
            y0 = max(0, cy - bh // 2)
            dets.append({"type": "icon",
                         "bbox": [20 / W, y0 / h, (W - 20) / W, (y0 + bh) / h],
                         "interactivity": True, "content": None, "_score": 0.9})
        return dets

    def detect_and_name(self, shot, apply_filter=True):
        self.naming_calls += 1
        img = self._img(shot)
        h = img.shape[0]
        els = []
        for k, (name, cy, bh) in enumerate(self._rows_in(img)):
            els.append(VisualElement(
                id=k, name=name, bbox_xywh=[20, cy - bh // 2, W - 40, bh],
                center=[W // 2, cy], el_type="text", interactive=True,
                category="navigation", source="vlm"))
        # SoM image just the input (not asserted on)
        self.last_som_image = img
        self.last_node_local_functions = []
        return els


class MockAgent:
    action_space = "gen_data"

    def predict_mm(self, *a, **k):
        return ("{}",)


def _make_engine(out_dir, stitch):
    eng = VE.VisualTraversalEngine(
        env=MockEnv(), agent=MockAgent(), perception=MockPerception(),
        app_name="mock", output_root=out_dir, max_states=5, max_actions=5,
        focus_guard_enabled=False, scroll_aggregate=True, settle=False,
        stitch_node_image=stitch)
    # the reuse hook does a registry.identify (SSIM on temp files); harmless here
    # but disable so the mock perception's naming counter is unambiguous.
    eng.perception.reuse_named_elements_fn = None
    return eng


def _img_size(path):
    with Image.open(path) as im:
        return im.size  # (w, h)


def main() -> int:
    failures = []
    with tempfile.TemporaryDirectory() as td:
        # ── flag ON ──
        eng = _make_engine(os.path.join(td, "on"), stitch=True)
        env = eng.env
        env.offset = 0
        obs = env._get_obs()
        sid, is_new = eng._register(obs, [])
        assert is_new, "first register should be new"
        perc = eng.perception

        print(f"[ON ] state {sid}: naming_calls={perc.naming_calls} "
              f"elements={len(eng._state_data[sid]['elements'])}")

        # (1) composite perceived ONCE for naming (not per-viewport)
        if perc.naming_calls != 1:
            failures.append(f"[ON] expected exactly 1 naming VLM call (composite), "
                            f"got {perc.naming_calls}")

        elements = eng._state_data[sid]["elements"]
        # the full page has N_ROWS rows; composite naming should see most of them
        # (a couple may merge at band edges) — definitely more than one viewport.
        vp_rows = WIN_H // ROW_H
        if len(elements) <= vp_rows + 2:
            failures.append(f"[ON] composite revealed only {len(elements)} elements "
                            f"(~one viewport={vp_rows}); full page not captured")

        # (2) every element mapped back to a valid (scroll_steps, in-viewport y)
        bad = []
        for e in elements:
            ss = getattr(e, "scroll_steps", None)
            cy = e.center[1]
            if ss is None or ss < 0:
                bad.append((e.name, "scroll_steps", ss))
            elif not (0 <= cy < VP_H):
                bad.append((e.name, "center_y_off_viewport", cy))
        if bad:
            failures.append(f"[ON] {len(bad)} elements not mapped back into a "
                            f"viewport: {bad[:5]}")
        max_ss = max((getattr(e, "scroll_steps", 0) for e in elements), default=0)
        print(f"[ON ] mapped scroll_steps range 0..{max_ss}, all centers in viewport")

        # (3) IDENTITY: registry SSIM path is the TOP frame, not the composite.
        reg_path = eng.registry._states[sid][1]
        if not reg_path.endswith(f"{sid}.png") or "__fullpage" in reg_path:
            failures.append(f"[ON] registry SSIM path is not the top-frame file: "
                            f"{reg_path}")
        else:
            rw, rh = _img_size(reg_path)
            if rh > VP_H + 4:
                failures.append(f"[ON] registry identity image is {rw}x{rh} — a "
                                f"composite, not the top viewport ({VP_H}px). "
                                f"identity would SSIM-mismatch on re-visit.")
            else:
                print(f"[ON ] identity image {rw}x{rh} == top viewport (tolerant "
                      f"identity preserved, NOT composite pixels)")

        # (4) node artifact image is the FULL-PAGE composite
        node_png = os.path.join(td, "on", "node_artifacts", sid, "screenshot.png")
        if not os.path.exists(node_png):
            failures.append("[ON] node artifact screenshot.png missing")
        else:
            nw, nh = _img_size(node_png)
            if nh <= VP_H + ROW_H:
                failures.append(f"[ON] node image {nw}x{nh} is not a full-page "
                                f"composite (<= one viewport)")
            else:
                print(f"[ON ] node image {nw}x{nh} is the full page "
                      f"(page={PAGE_H}px, viewport={VP_H}px)")
        # the separate full-page file exists
        fp = os.path.join(td, "on", "screenshots", f"{sid}__fullpage.png")
        if not os.path.exists(fp):
            failures.append("[ON] separate __fullpage.png composite not written")

        # ── flag OFF (same synthetic page) ──
        eng2 = _make_engine(os.path.join(td, "off"), stitch=False)
        env2 = eng2.env
        env2.offset = 0
        sid2, _ = eng2._register(env2._get_obs(), [])
        perc2 = eng2.perception
        print(f"[OFF] state {sid2}: naming_calls={perc2.naming_calls} "
              f"elements={len(eng2._state_data[sid2]['elements'])}")
        # per-viewport: at least 2 naming calls (top + >=1 scrolled frame)
        if perc2.naming_calls < 2:
            failures.append(f"[OFF] per-viewport path should name each frame "
                            f"(>=2 calls); got {perc2.naming_calls}")
        reg2 = eng2.registry._states[sid2][1]
        rw2, rh2 = _img_size(reg2)
        if rh2 > VP_H + 4:
            failures.append(f"[OFF] node identity image {rw2}x{rh2} is not one "
                            f"viewport — flag OFF changed behaviour")
        else:
            print(f"[OFF] node image {rw2}x{rh2} == one viewport (per-viewport path "
                  f"unchanged)")
        # OFF must not write a __fullpage composite
        if os.path.exists(os.path.join(td, "off", "screenshots",
                                       f"{sid2}__fullpage.png")):
            failures.append("[OFF] a __fullpage composite was written with the flag "
                            "OFF — not additive")

        # the ON path used MORE rows than OFF's single registered viewport (proves
        # below-the-fold rows are in the node only when stitched-and-named once)
        if len(eng._state_data[sid]["elements"]) <= len(
                eng2._state_data[sid2]["elements"]):
            print("  (note) ON elements not greater than OFF — OFF's aggregate also "
                  "reveals below-fold rows; that's fine, the win is the call count.")

    if failures:
        print("\nFAIL:")
        for f in failures:
            print("  -", f)
        return 1
    print("\nPASS: STITCH_NODE_IMAGE wires in — composite perceived ONCE, elements "
          "mapped back to (scroll_steps, viewport-y), identity stays the top-frame "
          "(tolerant, not composite pixels), node image is the full page; flag OFF "
          "is the unchanged per-viewport path.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
