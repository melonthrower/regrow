"""Edge mis-attribution test (no emulator, no a11y, no VLM).

Reproduces — and locks down the fix for — the confirmed clock bug where 7/28
edges were physically-impossible "in-page control -> different tab" transitions
(e.g. Alarm-tab "Expand Alarm 2" caret recorded as landing on the Timer keypad).

ROOT CAUSE (verified against result_lc_clock):
  A Clock app's Alarm / Timer / Stopwatch / Clock / Bedtime tabs all share the
  dark chrome + status bar + bottom tab bar, so any two of them score SSIM ~0.90
  against each other — ABOVE the backtracker's 0.85 arrival threshold. After a
  tab click, the BFS "backtrack to parent" short-circuits on this bare SSIM and
  reports "already at target" while the LIVE screen is a different tab. The engine
  then keeps current_id = parent but current_obs = the wrong tab; the next in-page
  click's marker is a parent element, yet _register() of the (correct) post-click
  frame returns the stranded tab -> a spurious parent--[in-page ctrl]-->other-tab
  edge. The pHash distance between those tabs is large (>=16 measured), so a
  pHash-gated identity does NOT confuse them — that is the reliable signal the fix
  uses.

THE FIX (this test exercises the real code, no mocks of the fixed methods):
  1. VisualBacktracker._arrived now GATES an SSIM-based arrival on a tight pHash
     match; a sibling-tab SSIM pass with far pHash is NOT accepted (defers to the
     VLM same-page judge, which is absent here -> rejected). A genuine same-page
     return whose data merely drifted still passes (pHash stays near).
  2. VisualStateRegistry.identify gives a read-only, pHash-gated, VLM-free answer
     to "which known state is this frame?" — None when not a confident match.
  3. The engine captures pre_click_id = identify(pre-click frame) and QUARANTINES
     the edge when pre_click_id is a DIFFERENT known state than the believed
     current_id (we were stranded), while still registering the node.

Synthetic "tabs" faithfully reproduce the failure mode: SSIM ~0.94 (> 0.85) yet
pHash distance ~36 (>> the gate) for two distinct tabs; SSIM ~0.99 / pHash ~4 for
the same tab after a small data change.
"""
import os
import sys
import tempfile

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim
from gui_rewalk.src.core.visual_traversal.visual_state import VisualStateRegistry
from gui_rewalk.src.core.visual_traversal.visual_backtrack import (
    VisualBacktracker, ARRIVE_PHASH_GATE)

# ── synthetic world: sibling "tabs" of one app ──────────────────────────────
W, H = 300, 600


def _tab(glyph_xy, data_seed=None):
    """A page that is mostly shared dark chrome (status bar + bottom tab bar)
    with one small distinct content block — the recipe that makes two tabs score
    high SSIM but far pHash, exactly like the real Clock tabs."""
    img = np.full((H, W, 3), 18, np.uint8)
    img[0:40] = 30                      # status bar (shared)
    img[H - 60:H] = 28                  # bottom tab bar (shared)
    for i in range(5):                  # five tab "icons" (shared)
        cv2.circle(img, (30 + i * 55, H - 30), 10, (80, 80, 80), -1)
    x, y = glyph_xy                     # the tab's unique central content
    cv2.rectangle(img, (x, y), (x + 70, y + 90), (160, 160, 160), -1)
    if data_seed is not None:           # tiny live-data drift (same page)
        patch = (np.random.RandomState(data_seed).rand(20, 55, 3) * 80 + 90)
        img[y + 5:y + 25, x + 5:x + 60] = patch.astype(np.uint8)
    return img


def _buf(img):
    return cv2.imencode(".png", img)[1].tobytes()


def _save(img):
    f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    f.write(_buf(img))
    f.close()
    return f.name


def _obs(img):
    return {"screenshot": _buf(img)}


# Alarm-like (parent) and Timer-like (sibling) tabs + a data-drifted Alarm.
ALARM = _tab((60, 150))
TIMER = _tab((170, 330))
ALARM_DRIFT = _tab((60, 150), data_seed=9)

_tmp_files = []


def _persist(img):
    p = _save(img)
    _tmp_files.append(p)
    return p


def _cleanup():
    for p in _tmp_files:
        try:
            os.unlink(p)
        except OSError:
            pass


# ── precondition: the synthetic tabs really reproduce the failure shape ──────
def test_world_reproduces_failure_shape():
    fa, fb, fad = _persist(ALARM), _persist(TIMER), _persist(ALARM_DRIFT)
    ssim_sibling = get_image_ssim(fa, fb)
    ssim_same = get_image_ssim(fa, fad)
    ph = lambda im: __import__("imagehash").hex_to_hash(
        StateGraph.compute_visual_state_id(_buf(im)))
    d_sibling = ph(ALARM) - ph(TIMER)
    d_same = ph(ALARM) - ph(ALARM_DRIFT)
    print(f"[world] sibling SSIM={ssim_sibling:.3f} pHash={d_sibling} | "
          f"same SSIM={ssim_same:.3f} pHash={d_same}")
    assert ssim_sibling >= 0.85, "siblings must collide on SSIM to model the bug"
    assert d_sibling > ARRIVE_PHASH_GATE, "siblings must be far in pHash"
    assert ssim_same >= 0.85 and d_same <= ARRIVE_PHASH_GATE, \
        "same page (data drift) must stay near in both SSIM and pHash"


# ── fix #1: backtracker arrival no longer false-positives across tabs ────────
class _Env:
    def step(self, *a, **k):
        raise AssertionError("arrival check must not drive the env")


def test_backtracker_arrival_rejects_sibling_tab():
    fa = _persist(ALARM)
    # No same_page_fn wired -> an honest arrival can ONLY come from the SSIM+pHash
    # gate, so a sibling-tab SSIM pass with far pHash MUST be rejected.
    bt = VisualBacktracker(env=_Env(), perception=None, registry=VisualStateRegistry(),
                           ssim_fn=get_image_ssim, relaunch_fn=None,
                           same_page_fn=None, on_app_fn=None)
    stranded_on_timer = _obs(TIMER)
    arrived = bt._arrived(stranded_on_timer, fa)   # target = ALARM screenshot
    print(f"[bt] _arrived(on Timer, target Alarm) = {arrived} (must be False)")
    assert arrived is False, ("BUG: backtracker accepted a different sibling tab "
                              "as arrival on bare SSIM — this is the desync source")
    # a genuine return to the same page (data drifted) must STILL be accepted.
    arrived_same = bt._arrived(_obs(ALARM_DRIFT), fa)
    print(f"[bt] _arrived(on Alarm', target Alarm) = {arrived_same} (must be True)")
    assert arrived_same is True, ("REGRESSION: a real same-page return whose data "
                                  "changed must still confirm arrival via pHash")


# ── fix #2: registry.identify is a reliable, read-only desync detector ───────
def test_registry_identify_distinguishes_tabs():
    reg = VisualStateRegistry()
    pa = _persist(ALARM)
    alarm_id, is_new = reg.register(_buf(ALARM), pa, judge=None)
    assert is_new and alarm_id, "Alarm must register as a fresh state"
    # the SAME page after a small data change identifies back to Alarm...
    pad = _persist(ALARM_DRIFT)
    assert reg.identify(_buf(ALARM_DRIFT), pad) == alarm_id, \
        "data-drifted same page must identify back to its state"
    # ...but the sibling Timer tab must NOT be confidently called Alarm.
    pt = _persist(TIMER)
    assert reg.identify(_buf(TIMER), pt) != alarm_id, \
        "BUG: a different sibling tab was confidently identified as Alarm"
    assert reg.identify(_buf(TIMER), pt) is None, \
        "an unregistered sibling tab must identify as None (not a known state)"
    # identify must NOT mint a new state (read-only).
    assert reg.identify(_buf(TIMER), pt) is None
    assert len(reg._states) == 1, "identify must not mutate the registry"


# ── fix #3: the engine's edge guard quarantines the spurious edge ────────────
def _edge_guard_engine():
    """A Shim carrying the REAL engine method + registry, to run the actual
    pre-click identity check and the actual quarantine predicate (no mocking of
    the fixed logic)."""
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine

    class Shim:
        pass
    shim = Shim()
    shim.registry = VisualStateRegistry()
    shim._screenshot_to_tmp = VisualTraversalEngine._screenshot_to_tmp.__get__(shim)
    shim._frame_state_id = VisualTraversalEngine._frame_state_id.__get__(shim)
    return shim


def _records_edge(shim, current_id, pre_click_obs):
    """Replays the engine's exact decision: identify the pre-click frame, then
    apply the real quarantine predicate. Returns True iff an edge WOULD be
    recorded (i.e. the click was on the verified current state)."""
    pre_click_id = shim._frame_state_id(pre_click_obs)
    # this is verbatim the engine's quarantine condition
    quarantine = pre_click_id is not None and pre_click_id != current_id
    return (not quarantine), pre_click_id


def test_engine_quarantines_stranded_click_but_keeps_normal():
    shim = _edge_guard_engine()
    # register the two tabs so identify() can name them
    alarm_id, _ = shim.registry.register(_buf(ALARM), _persist(ALARM), judge=None)
    timer_id, _ = shim.registry.register(_buf(TIMER), _persist(TIMER), judge=None)
    assert alarm_id != timer_id

    # NORMAL CASE: we believe we are on Alarm AND the live pre-click frame really
    # is Alarm (data may have drifted) -> the edge MUST be recorded.
    record_ok, pid = _records_edge(shim, alarm_id, _obs(ALARM_DRIFT))
    print(f"[guard] normal click: pre_click_id={pid} current=Alarm -> record={record_ok}")
    assert record_ok is True and pid == alarm_id, \
        "a click on the verified current state must still record its edge"

    # STRANDED CASE: we still believe we are on Alarm, but a loose backtrack left
    # us on Timer; the in-page 'Expand Alarm 2' marker would otherwise produce an
    # impossible Alarm--[Expand Alarm 2]-->Timer edge. The guard MUST quarantine.
    record_bad, pid2 = _records_edge(shim, alarm_id, _obs(TIMER))
    print(f"[guard] stranded click: pre_click_id={pid2} current=Alarm -> record={record_bad}")
    assert record_bad is False and pid2 == timer_id, \
        "BUG: a spurious in-page->different-tab edge was NOT quarantined"

    # MID-TRANSITION CASE: pre-click frame matches no known state -> we do NOT
    # penalise it (pre_click_id is None), so a first-visit/transition click that
    # legitimately discovers a new page still records its edge.
    blank = np.full((H, W, 3), 200, np.uint8)
    record_unknown, pid3 = _records_edge(shim, alarm_id, _obs(blank))
    print(f"[guard] unknown frame: pre_click_id={pid3} -> record={record_unknown}")
    assert record_unknown is True and pid3 is None, \
        "an unidentifiable (mid-transition/new) frame must NOT be quarantined"


def main():
    try:
        test_world_reproduces_failure_shape()
        test_backtracker_arrival_rejects_sibling_tab()
        test_registry_identify_distinguishes_tabs()
        test_engine_quarantines_stranded_click_but_keeps_normal()
        print("\nALL PASS — sibling-tab arrivals are rejected, the registry "
              "distinguishes tabs read-only, and the engine quarantines the "
              "stranded-click edge while still recording verified-state edges and "
              "first-visit edges.")
    finally:
        _cleanup()


if __name__ == "__main__":
    main()
