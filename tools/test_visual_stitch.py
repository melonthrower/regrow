"""Offline synthetic unit test for visual_stitch.stitch_frames.

Builds a tall synthetic "page": a fixed top app-bar, a fixed bottom nav-bar, and
a CONTENT band of N distinct horizontal rows (each row a unique solid colour with
a unique marker). Renders M overlapping viewport crops as if the page were
scrolled top→bottom (sticky bars re-pasted on every crop, content slid up by a
varying per-step amount to mimic non-deterministic fling). Feeds the crops to the
stitcher and asserts:

  1. the composite reconstructs the full page height within tolerance;
  2. EVERY unique content row appears exactly once (no overlap duplication);
  3. the sticky top + bottom bars appear exactly once (not M times);
  4. the composite-y -> (scroll_step, viewport-y) map round-trips: the frame it
     names really does contain that row at the y it names.

No VM, no model, no network — pure numpy. Run:
    PYTHONPATH=.:OSWorld python tools/test_visual_stitch.py
"""

from __future__ import annotations

import os
import sys

import numpy as np

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from gui_rewalk.src.core.visual_traversal import visual_stitch as vs


# ── synthetic page construction ─────────────────────────────────────────────
W = 320                  # page / viewport width
TOP_H = 40               # sticky top app-bar height
BOT_H = 56               # sticky bottom nav-bar height
ROW_H = 24               # content row height
N_ROWS = 60              # number of distinct content rows
VIEWPORT_H = 480         # one screen
CONTENT_H = N_ROWS * ROW_H
PAGE_H = TOP_H + CONTENT_H + BOT_H


def _unique_color(i: int) -> tuple:
    """A distinct, well-separated colour per row index (deterministic)."""
    r = (37 * (i + 1)) % 200 + 30
    g = (91 * (i + 1)) % 200 + 30
    b = (53 * (i + 1)) % 200 + 30
    return (r, g, b)


def build_page() -> np.ndarray:
    """The full tall ground-truth page (RGB)."""
    page = np.zeros((PAGE_H, W, 3), dtype=np.uint8)
    # sticky top bar — a constant teal with a white title stripe
    page[:TOP_H] = (10, 120, 120)
    page[TOP_H // 2 - 3:TOP_H // 2 + 3, 20:W - 20] = (255, 255, 255)
    # content rows — each a unique colour + a unique black marker block whose
    # x-position encodes the row index (so a duplicated row is detectable and a
    # mis-stitched row is visually obvious in debugging)
    for i in range(N_ROWS):
        y0 = TOP_H + i * ROW_H
        col = _unique_color(i)
        page[y0:y0 + ROW_H] = col
        mx = 10 + (i * 5) % (W - 30)
        page[y0 + 4:y0 + ROW_H - 4, mx:mx + 14] = (0, 0, 0)
    # sticky bottom bar — constant dark with 4 evenly spaced "tab" chips
    page[TOP_H + CONTENT_H:] = (30, 30, 40)
    for t in range(4):
        cx = int(W * (t + 0.5) / 4)
        page[TOP_H + CONTENT_H + 12:PAGE_H - 12, cx - 12:cx + 12] = (200, 200, 60)
    return page


def render_scrolled_frames(page: np.ndarray, scroll_steps: list) -> list:
    """Render viewport crops as if scrolled.

    Each frame = sticky top bar (fixed) + a CONTENT window taken at the running
    content offset + sticky bottom bar (fixed). ``scroll_steps`` gives the
    increment (px) the content slides up at each step (varying = fling jitter).
    The first frame is at content offset 0 (page top).
    """
    top_bar = page[:TOP_H].copy()
    bot_bar = page[TOP_H + CONTENT_H:].copy()
    content = page[TOP_H:TOP_H + CONTENT_H]
    win_h = VIEWPORT_H - TOP_H - BOT_H  # visible content rows per frame

    frames = []
    offset = 0
    offsets = [0]
    for inc in scroll_steps:
        offset = min(offset + inc, CONTENT_H - win_h)
        offsets.append(offset)
    for off in offsets:
        frame = np.zeros((VIEWPORT_H, W, 3), dtype=np.uint8)
        frame[:TOP_H] = top_bar
        frame[TOP_H:TOP_H + win_h] = content[off:off + win_h]
        frame[TOP_H + win_h:] = bot_bar
        frames.append(frame)
    return frames, offsets, win_h


# ── row-identity helpers (ground truth) ─────────────────────────────────────
def row_signature(row_block: np.ndarray) -> tuple:
    """A compact signature of a content row: its dominant colour + marker x."""
    # dominant colour = the colour of the leftmost 6px column band (markers avoid
    # the far left for low indices, but use a robust median over the whole row)
    med = tuple(int(v) for v in np.median(row_block.reshape(-1, 3), axis=0))
    return med


def expected_row_sigs() -> list:
    page = build_page()
    sigs = []
    for i in range(N_ROWS):
        y0 = TOP_H + i * ROW_H
        sigs.append(row_signature(page[y0 + 2:y0 + ROW_H - 2]))
    return sigs


# ── the test ────────────────────────────────────────────────────────────────
def main() -> int:
    page = build_page()
    win_h = VIEWPORT_H - TOP_H - BOT_H
    # non-uniform scroll increments (fling jitter); chosen so consecutive frames
    # OVERLAP (inc < win_h) and the page is fully covered.
    incs = [200, 240, 180, 260, 220, 200, 240, 200, 260, 240, 200, 240, 200, 200]
    frames, offsets, _ = render_scrolled_frames(page, incs)
    print(f"page={PAGE_H}px  viewport={VIEWPORT_H}px  content_win={win_h}px  "
          f"frames={len(frames)}  offsets={offsets}")

    res = vs.stitch_frames(frames, debug=True)
    assert res is not None, "stitch returned None"
    comp = res.image
    print(f"composite: {comp.shape[0]}x{comp.shape[1]}  "
          f"sticky_top={res.sticky_top_h}  sticky_bot={res.sticky_bot_h}")

    failures = []

    # ── (A) sticky bars detected at ~the right heights ──
    if not (TOP_H - 4 <= res.sticky_top_h <= TOP_H + 4):
        failures.append(f"sticky_top {res.sticky_top_h} != ~{TOP_H}")
    if not (BOT_H - 4 <= res.sticky_bot_h <= BOT_H + 4):
        failures.append(f"sticky_bot {res.sticky_bot_h} != ~{BOT_H}")

    # ── (B) full-page height reconstructed within tolerance ──
    # tolerance: a couple of rows (overlap math is px-exact but the last frame may
    # clamp at the page bottom, and sticky detection can be ±a few px).
    tol = 2 * ROW_H
    if abs(comp.shape[0] - PAGE_H) > tol:
        failures.append(f"composite height {comp.shape[0]} vs page {PAGE_H} "
                        f"(tol {tol})")

    # ── (C) every unique content row appears EXACTLY once ──
    exp = expected_row_sigs()
    # scan the composite's CONTENT region (between sticky bars) row by row and
    # count, for each expected row signature, how many ROW_H-tall bands match it.
    body = comp[res.sticky_top_h: comp.shape[0] - res.sticky_bot_h]
    found_counts = {i: 0 for i in range(N_ROWS)}
    y = 0
    # walk in ROW_H steps but align to detected row boundaries by sampling the
    # middle of each candidate band; tolerate a small global offset by scanning
    # every 2px and de-duping consecutive identical hits.
    last_hit = None
    step = 2
    while y + 4 < body.shape[0]:
        sig = row_signature(body[y:y + min(ROW_H - 4, body.shape[0] - y)])
        # nearest expected row by colour distance
        best_i, best_d = -1, 1 << 30
        for i, es in enumerate(exp):
            d = sum((sig[c] - es[c]) ** 2 for c in range(3))
            if d < best_d:
                best_i, best_d = i, d
        if best_d <= 300:  # confident colour match
            if best_i != last_hit:
                found_counts[best_i] += 1
                last_hit = best_i
        else:
            last_hit = None
        y += step

    missing = [i for i, c in found_counts.items() if c == 0]
    duped = [(i, c) for i, c in found_counts.items() if c > 1]
    if missing:
        failures.append(f"{len(missing)} content rows MISSING from composite: "
                        f"{missing[:8]}{'...' if len(missing) > 8 else ''}")
    if duped:
        failures.append(f"{len(duped)} content rows DUPLICATED (overlap not "
                        f"removed): {duped[:8]}{'...' if len(duped) > 8 else ''}")

    # ── (D) sticky bars appear exactly ONCE (not per-frame) ──
    # The teal top-bar colour (10,120,120) must occupy ~TOP_H rows total in the
    # composite, NOT TOP_H * n_frames. Count rows whose median ≈ the bar colour.
    def _count_rows_like(color, tolerance=20):
        cnt = 0
        for yy in range(comp.shape[0]):
            med = np.median(comp[yy], axis=0)
            if all(abs(int(med[c]) - color[c]) <= tolerance for c in range(3)):
                cnt += 1
        return cnt

    top_rows = _count_rows_like((10, 120, 120))
    if top_rows > TOP_H + 8:
        failures.append(f"sticky TOP bar appears {top_rows}px (>~{TOP_H}) — "
                        f"duplicated across frames")
    # bottom bar base colour (30,30,40)
    bot_rows = _count_rows_like((30, 30, 40))
    if bot_rows > BOT_H + 8:
        failures.append(f"sticky BOTTOM bar appears {bot_rows}px (>~{BOT_H}) — "
                        f"duplicated across frames")

    # ── (E) y-map round-trips: the named frame really shows that row at that y ──
    rng = np.random.default_rng(0)
    rt_fail = 0
    samples = 0
    for _ in range(200):
        cy = int(rng.integers(res.sticky_top_h,
                              comp.shape[0] - res.sticky_bot_h - 1))
        fi, vy = res.composite_y_to_scroll(cy)
        if not (0 <= fi < len(frames)):
            rt_fail += 1
            continue
        if not (0 <= vy < frames[fi].shape[0]):
            rt_fail += 1
            continue
        # the pixel the map points at must match the composite pixel (the stitch
        # painted composite[cy] FROM frames[fi][vy]) — exact equality expected.
        comp_px = comp[cy, W // 2].astype(np.int16)
        frame_px = frames[fi][vy, W // 2].astype(np.int16)
        samples += 1
        if np.abs(comp_px - frame_px).max() > 2:
            rt_fail += 1
    if rt_fail > 0:
        failures.append(f"y-map round-trip: {rt_fail}/{samples} samples did not "
                        f"match the source frame pixel")

    # ── verdict ──
    print("\n--- row coverage ---")
    print(f"  rows found exactly once : {sum(1 for c in found_counts.values() if c == 1)}/{N_ROWS}")
    print(f"  rows missing            : {len(missing)}")
    print(f"  rows duplicated         : {len(duped)}")
    print(f"  sticky-top px in comp   : {top_rows} (bar={TOP_H})")
    print(f"  sticky-bot px in comp   : {bot_rows} (bar={BOT_H})")
    print(f"  y-map round-trip        : {samples - rt_fail}/{samples} ok")

    if failures:
        print("\nFAIL:")
        for f in failures:
            print("  -", f)
        return 1
    print("\nPASS: full-page reconstructed, no overlap dup, sticky bars de-duped, "
          "y-map round-trips.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
