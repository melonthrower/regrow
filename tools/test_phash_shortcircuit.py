"""Offline test (no emulator, no a11y, no real VLM): the FREE pHash identity
short-circuits the expensive VLM roles on an already-seen page, WITHOUT regressing
the no-false-arrival / no-false-merge correctness fixes.

Profiled motivation (settings_big.log, 68 nodes): 1183 VLM calls (~17/node), each
~8-12s on remote DashScope. page-identity judge 504 (43%), perception naming 307
(26%). The SAME page re-incurred fresh VLM calls on every re-arrival (backtrack
"am I on page X?") and every re-perception (re-naming the same screen), while a
pHash recognises "same page" for ~1ms. These three levers (all gated on CONFIDENT
pHash) avoid most of that:

  (a) JUDGE SHORT-CIRCUIT — visual_backtrack._arrived consults registry.identify
      FIRST; a confident match (to the target, or to a different known state) is
      used verbatim and the ~10s VLM same-page judge is NOT called. Only an
      AMBIGUOUS frame (identify()==None) still pays for the judge.
  (b) NAMING REUSE — perception.detect_and_name reuses an already-registered
      state's named element list when the frame confidently matches it, running
      NO YOLO and NO VLM naming (the backtrack re-observe repeat offender).
  (c) pHASH-BUCKET CACHE — VLMRoleCache keys by pHash BUCKET (Hamming <= a few
      bits), so live-data jitter (battery %, clock, a changing value) on the SAME
      page reuses the cached VLM verdict; a genuinely different page still misses.

CRITICAL correctness (asserted here, and by the full regression suite):
  * an AMBIGUOUS / genuinely-different frame STILL invokes the VLM (no silent
    over-merge);
  * a confident match to a DIFFERENT known state REJECTS arrival for free
    (preserves aa9f8218/b44ee00e — no false sibling-tab arrival);
  * the bucket is a few bits only, so a different page does NOT collide (dff86e15
    overlays / siblings measure >> the bucket apart).
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np
import imagehash
from PIL import Image

from gui_rewalk.src.core.visual_traversal.visual_cache import (
    VLMRoleCache, LRU, frame_phash, PHASH_BUCKET_DISTANCE)
from gui_rewalk.src.core.visual_traversal.visual_agents import (
    PageIdentityJudge, AppFocusGuard)
from gui_rewalk.src.core.visual_traversal.visual_backtrack import VisualBacktracker
from gui_rewalk.src.core.visual_traversal.visual_perception import (
    VisualPerception, VisualElement)


W, H = 200, 200


def _png(arr):
    return cv2.imencode(".png", arr)[1].tobytes()


def _base_page(seed=3):
    """A page with a stable status bar + a loud structural content middle (so its
    pHash is dominated by real structure, like a real screen)."""
    rng = np.random.RandomState(seed)
    img = np.full((H, W, 3), 240, np.uint8)
    img[0:16, :] = (200, 120, 30)                       # status bar
    img[30:180, 20:180] = cv2.resize(
        rng.randint(0, 256, (8, 8, 3)).astype(np.uint8),
        (160, 150), interpolation=cv2.INTER_CUBIC)
    return img


def _jittered(base):
    """The SAME page with only a status-bar clock/battery change — a few-pixel
    region flip that perturbs only a couple of pHash bits (measured dist 2)."""
    j = base.copy()
    j[3:13, 170:190] = (255, 255, 255)                  # clock text changed
    return j


def _different_page():
    """A genuinely different page (different structure) — pHash far away."""
    rng = np.random.RandomState(99)
    img = np.full((H, W, 3), 240, np.uint8)
    img[0:16, :] = (40, 160, 60)
    img[30:180, 20:180] = cv2.resize(
        rng.randint(0, 256, (8, 8, 3)).astype(np.uint8),
        (160, 150), interpolation=cv2.INTER_CUBIC)
    return img


# ── precondition: the synthetic distances are in the right regime ────────────
def test_synthetic_distance_regime():
    base = _base_page()
    pj = _jittered(base)
    pd = _different_page()
    d_jit = frame_phash(_png(base)) and (
        imagehash.hex_to_hash(frame_phash(_png(base)))
        - imagehash.hex_to_hash(frame_phash(_png(pj))))
    d_diff = (imagehash.hex_to_hash(frame_phash(_png(base)))
              - imagehash.hex_to_hash(frame_phash(_png(pd))))
    print(f"[0] jitter dist={d_jit} (<= bucket {PHASH_BUCKET_DISTANCE}); "
          f"different-page dist={d_diff} (>> bucket)")
    assert d_jit <= PHASH_BUCKET_DISTANCE, (
        f"test invalid: jitter dist {d_jit} not within bucket "
        f"{PHASH_BUCKET_DISTANCE}")
    assert d_diff > PHASH_BUCKET_DISTANCE + 8, (
        f"test invalid: different page dist {d_diff} too close to the bucket")


# ── (c) pHASH-BUCKET CACHE: jitter hits, different page misses ───────────────
def test_bucket_cache_hit_on_jitter_miss_on_different():
    base = _png(_base_page())
    jit = _png(_jittered(_base_page()))
    diff = _png(_different_page())

    # on_app role (single-frame key)
    calls = {"n": 0}
    def compute():
        calls["n"] += 1
        return True
    cache = VLMRoleCache()
    assert cache.get_on_app(base, compute) is True
    assert calls["n"] == 1
    # a JITTERED same-page frame must be served from the bucket (NO recompute)
    assert cache.get_on_app(jit, compute) is True
    assert calls["n"] == 1, (
        f"bucket miss on same-page jitter: recomputed (calls={calls['n']}) — the "
        f"10% hit-rate problem is not fixed")
    # a genuinely DIFFERENT page must MISS (recompute) — no false collision
    cache.get_on_app(diff, compute)
    assert calls["n"] == 2, "different page wrongly served from the bucket"
    print("[c] on_app bucket: same-page jitter HIT (no recompute), different page MISS")

    # same_page role (ordered-pair key) — both components must be within bucket.
    # Build a SECOND page B and its few-bit jitter so the (A,B) pair can be
    # re-asked as (A-jitter, B-jitter) and must reuse the cached verdict.
    pageB = _base_page(seed=7)
    B, B_jit = _png(pageB), _png(_jittered(pageB))
    # sanity: B's jitter is within the bucket (same regime as page A)
    assert (imagehash.hex_to_hash(frame_phash(B))
            - imagehash.hex_to_hash(frame_phash(B_jit))) <= PHASH_BUCKET_DISTANCE
    sp = {"n": 0}
    def compute_sp():
        sp["n"] += 1
        return True
    c2 = VLMRoleCache()
    assert c2.get_same_page(base, B, compute_sp) is True
    assert sp["n"] == 1
    # jitter BOTH frames of the pair -> still the same logical (candidate,current)
    # pair -> HIT (no recompute)
    assert c2.get_same_page(jit, B_jit, compute_sp) is True
    assert sp["n"] == 1, (
        f"same_page bucket missed on a same-pair jitter (recomputed, "
        f"calls={sp['n']}) — per-page data jitter still costs a judge call")
    # a pair whose FIRST frame is a genuinely DIFFERENT page must MISS
    c2.get_same_page(diff, B, compute_sp)
    assert sp["n"] == 2, "different-first-frame pair wrongly served from the bucket"
    print("[c] same_page bucket: jittered same-pair reuses (1 compute); a "
          "different-page pair misses (recompute)")

    # tuple bucket must NOT match when only ONE component is close (orientation safe)
    lru = LRU(bucket=PHASH_BUCKET_DISTANCE)
    ph_base = frame_phash(base)
    ph_diff = frame_phash(diff)
    ph_jit = frame_phash(jit)
    lru.put((ph_base, ph_diff), "v")
    assert lru.get((ph_jit, ph_diff)) == "v", "both-within-bucket pair should hit"
    assert lru.get((ph_diff, ph_diff)) is None, (
        "a pair whose first component is a DIFFERENT page must not hit (no "
        "candidate/current confusion)")
    print("[c] tuple bucket requires BOTH components within bucket (no mix-up)")


# ── (a) JUDGE SHORT-CIRCUIT in _arrived ──────────────────────────────────────
class _FakeRegistry:
    """registry.identify stand-in returning a canned verdict."""
    def __init__(self, verdict):
        self._verdict = verdict
        self.identify_calls = 0
    def identify(self, shot, screenshot_path=None):
        self.identify_calls += 1
        return self._verdict


def _make_bt(identify_verdict, judge_counter):
    """Backtracker whose SSIM passes but pHash-gate is forced to miss, so control
    reaches the identify()-first short-circuit / the VLM same-page fallback."""
    def same_page_fn(tgt, cur):
        judge_counter["n"] += 1
        return True  # the lenient judge would always say "same"
    bt = VisualBacktracker(
        env=None, perception=None, registry=_FakeRegistry(identify_verdict),
        ssim_fn=lambda a, b: 0.99, same_page_fn=same_page_fn, on_app_fn=None)
    bt._phash_distance = lambda shot, path: 99   # force SSIM-accept to be overruled
    return bt


def _drive_arrived(bt, target_id, target_path):
    bt._target_state_id = target_id
    return bt._arrived({"screenshot": b"PNGBYTES"}, target_path)


def test_judge_shortcircuit(tmp_target):
    # (a1) frame confidently identifies AS the target -> ARRIVED for FREE (no VLM).
    jc = {"n": 0}
    bt = _make_bt(identify_verdict="TARGET", judge_counter=jc)
    assert _drive_arrived(bt, "TARGET", tmp_target) is True
    assert jc["n"] == 0, (
        f"VLM same-page judge was called {jc['n']}x for a frame that pHash-"
        f"identifies AS the target — the 504-judge-call waste is not fixed")
    print("[a] confident match to TARGET -> arrival WITHOUT a VLM judge call")

    # (a2) confident match to a DIFFERENT known state -> REJECT for FREE
    #      (preserves aa9f8218/b44ee00e: no false sibling-tab arrival).
    jc2 = {"n": 0}
    bt2 = _make_bt(identify_verdict="SIBLING", judge_counter=jc2)
    assert _drive_arrived(bt2, "TARGET", tmp_target) is False
    assert jc2["n"] == 0, "sibling rejection should not need the VLM either"
    print("[a] confident match to a DIFFERENT state -> REJECTED for free "
          "(no false sibling arrival, no VLM)")

    # (a3) AMBIGUOUS frame (identify()==None) -> the VLM judge STILL runs.
    jc3 = {"n": 0}
    bt3 = _make_bt(identify_verdict=None, judge_counter=jc3)
    assert _drive_arrived(bt3, "TARGET", tmp_target) is True
    assert jc3["n"] == 1, (
        f"ambiguous frame must STILL consult the VLM judge (got {jc3['n']} calls) "
        f"— short-circuit must not silently swallow the boundary case")
    print("[a] ambiguous frame (identify=None) -> VLM judge STILL invoked "
          "(correctness boundary preserved)")


# ── (b) NAMING REUSE: known page skips VLM; new/ambiguous page runs it ────────
class _CountingAgent:
    def __init__(self, resp):
        self.resp = resp
        self.n = 0
    def predict_mm(self, prompt, images):
        self.n += 1
        return self.resp, None, None


def _named_elements():
    return [
        VisualElement(id=0, name="Wi-Fi", bbox_xywh=[20, 40, 60, 30],
                      center=[50, 55], category="navigation"),
        VisualElement(id=1, name="Bluetooth", bbox_xywh=[20, 90, 60, 30],
                      center=[50, 105], category="navigation"),
    ]


def test_naming_reuse_skips_vlm_for_known_page():
    base = _png(_base_page())
    jit = _png(_jittered(_base_page()))
    diff = _png(_different_page())

    stored = _named_elements()

    # reuse hook: returns stored elements iff the frame matches our "known" page
    # (emulating registry.identify confidently matching base / its jitter).
    known_ph = imagehash.hex_to_hash(frame_phash(base))
    def reuse_fn(shot):
        d = known_ph - imagehash.hex_to_hash(frame_phash(shot))
        return stored if d <= PHASH_BUCKET_DISTANCE else None

    agent = _CountingAgent(
        '{"window":[0,0,1,1],"is_modal":false,"modal":null,"elements":['
        '{"id":0,"name":"X","type":"button","category":"navigation","interactive":true}]}')
    perc = VisualPerception(yolo_model=None, agent=agent, use_ocr=False)
    # force a deterministic non-empty detect so the VLM path WOULD run if reached
    perc.detect = lambda image: [
        {"type": "icon", "bbox": [0.1, 0.1, 0.3, 0.3], "interactivity": True,
         "content": None, "_score": 0.9}]
    perc.reuse_named_elements_fn = reuse_fn

    # (b1) a frame matching the known page -> reuse, NO VLM naming call, NO YOLO.
    yolo_calls = {"n": 0}
    real_detect = perc.detect
    def counting_detect(image):
        yolo_calls["n"] += 1
        return real_detect(image)
    perc.detect = counting_detect

    out = perc.detect_and_name(base)
    assert agent.n == 0, f"VLM naming ran ({agent.n}x) on a known page — reuse failed"
    assert yolo_calls["n"] == 0, "YOLO ran on a known page — reuse should skip it"
    names = {e.name for e in out}
    assert names == {"Wi-Fi", "Bluetooth"}, names
    # returned elements must be COPIES (mutating must not corrupt the stored set)
    out[0].visited = True
    out[0].center[0] = -999
    assert stored[0].visited is False and stored[0].center[0] == 50, (
        "reuse must deep-copy: caller mutation leaked into the stored node")
    print("[b] known page -> stored elements reused (0 VLM, 0 YOLO), as copies")

    # (b2) jittered same page -> still reused (bucket), still 0 VLM.
    out2 = perc.detect_and_name(jit)
    assert agent.n == 0 and yolo_calls["n"] == 0, "jittered same page should reuse too"
    assert {e.name for e in out2} == {"Wi-Fi", "Bluetooth"}
    print("[b] jittered same page -> reused (no VLM)")

    # (b3) a genuinely DIFFERENT / ambiguous frame -> NO reuse -> real perception
    #      runs YOLO + the VLM naming call (the boundary case is preserved).
    out3 = perc.detect_and_name(diff)
    assert yolo_calls["n"] >= 1, "different page must run real YOLO detection"
    assert agent.n == 1, (
        f"different page must invoke the VLM naming call (got {agent.n}) — reuse "
        f"must not swallow a genuinely new page")
    print("[b] different page -> NO reuse, real YOLO + VLM naming invoked")

    # (b4) annotation mode (apply_filter=False) NEVER reuses (needs full raw set).
    agent.n = 0
    perc.detect_and_name(base, apply_filter=False)
    assert agent.n == 1, "apply_filter=False must re-perceive (no reuse short-circuit)"
    print("[b] apply_filter=False bypasses reuse (annotation always fresh)")


def main():
    tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tf.write(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    tf.close()
    try:
        test_synthetic_distance_regime()
        test_bucket_cache_hit_on_jitter_miss_on_different()
        test_judge_shortcircuit(tf.name)
        test_naming_reuse_skips_vlm_for_known_page()
    finally:
        try:
            os.unlink(tf.name)
        except OSError:
            pass
    print("\nALL PASS — a confidently-recognised page short-circuits the VLM "
          "(judge arrival + naming reuse) and the pHash-bucket cache reuses across "
          "same-page jitter, while ambiguous / genuinely-different frames STILL go "
          "to the VLM (no false merge, no false arrival).")


if __name__ == "__main__":
    main()
