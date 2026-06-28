"""Offline test (no emulator, no a11y, no models): genuine NAVIGATION rows on a
reached page stay explorable, and the backtracker no longer false-confirms
arrival on a sibling page — the two halves of the android_contacts coverage bug.

BACKGROUND (result_lc4_contacts, node 9e9d52d4 = the "Fix & manage" tab page):
three real navigation sub-entries — "Settings" (yolo 0.953), "Import from file"
(0.954), "Blocked numbers" (interactive=true) — were detected with visited=false
yet the node got ZERO out-edges and was never explored; the traversal thrash-
guarded out at 7 nodes. Pixel inspection + a candidate-recompute proved the
elements were NOT pruned (all 19 candidates survived even with sibling-page
pollution), and the explorer never even ran on the node. The real drop mechanism
was (c): the node was never successfully DEQUEUED. The backtracker's lenient
same-page fallback (the VLM page-identity judge, which merges "same page, changed
DATA") also merged sibling pages that merely share the bottom tab-bar chrome
(Fix&manage tab vs Contacts-home tab — measured state-id pHash distance >=20, i.e.
genuinely different pages), so ``_arrived`` false-confirmed "already at target".
The engine then re-registered the wrong page, never consumed the dequeued node's
candidates, and re-dequeued the SAME node forever until the 26-move thrash guard.

This test reproduces BOTH halves offline:

  PART 1 — enqueue/candidate shape (the discovery surface):
    a page whose interactive rows are "Settings"/"Import from file"/"Blocked
    numbers" (none explored IN THIS state, but "Settings" explored in ANOTHER
    state) -> all three remain enqueueable candidates here; a generic/blank row
    is still dropped; and a soft-keyboard key cluster is still suppressed upstream
    (no IME/keyboard over-exploration regression).

  PART 2 — the actual fix (backtracker registry-identity gate):
    when the live frame confidently identifies (pHash) as a DIFFERENT known state
    than the backtrack target, ``_arrived`` REJECTS the lenient same-page arrival
    (so the dequeued node's candidates can actually be consumed); but when the
    frame identifies as the target — or as nothing confident (data merely changed)
    — the same-page judge verdict still stands (a genuine return still confirms).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine
from gui_rewalk.src.core.visual_traversal.visual_agents import ExplorationMemory
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement
from gui_rewalk.src.core.visual_traversal.visual_backtrack import VisualBacktracker


# ── shared fixture: the "Fix & manage" node element set ─────────────────────
def _fix_and_manage_node():
    """A page like result_lc4_contacts node 9e9d52d4: three real nav rows +
    decorative status-bar/text + a blank/generic row that must be dropped."""
    def el(eid, name, cx, cy, interactive, category, score, ss=0):
        e = VisualElement(
            id=eid, name=name, bbox_xywh=[cx - 30, cy - 20, 60, 40],
            center=[cx, cy], interactive=interactive, category=category,
            score=score, scroll_steps=ss)
        e.uid = f"uid{eid}"
        e.visited = False
        return e
    return [
        # the three REAL navigation sub-entries — must stay enqueueable
        el(11, "Settings", 800, 500, True, "navigation", 0.9529),
        el(12, "Import from file", 281, 501, True, "navigation", 0.9541),
        el(14, "Blocked numbers", 289, 784, True, "navigation", 0.0),
        # decorative / display — pruned as generic OR kept harmless (display)
        el(3, "12:55", 68, 33, False, "display", 0.0),       # clock (not generic, display)
        el(8, "Fix & manage", 233, 301, False, "display", 0.0),
        el(99, "", 500, 900, True, "navigation", 0.0),       # blank name -> generic -> DROP
        el(98, "icon", 510, 950, True, "navigation", 0.0),   # generic -> DROP
    ]


class _Shim:
    """Borrow _unvisited_candidates without constructing a whole engine."""
    pass


def _candidates(state_id, els, mem):
    shim = _Shim()
    shim._state_data = {state_id: {"elements": els}}
    shim._visited_uids = set()
    shim.mem = mem
    shim._unvisited_candidates = \
        VisualTraversalEngine._unvisited_candidates.__get__(shim)
    shim._is_generic_name = VisualTraversalEngine._is_generic_name
    shim._is_chrome_name = VisualTraversalEngine._is_chrome_name
    return shim._unvisited_candidates(state_id)


# ── PART 1a: nav rows survive, including when 'Settings' explored ELSEWHERE ──
def test_nav_rows_enqueueable_despite_cross_page_settings():
    THIS = "fix_and_manage_state"
    OTHER = "add_contact_form_state"

    # Fresh memory: all three nav rows must be candidates.
    els = _fix_and_manage_node()
    cands = _candidates(THIS, els, ExplorationMemory())
    names = {e.name for e in cands}
    for nav in ("Settings", "Import from file", "Blocked numbers"):
        assert nav in names, f"(fresh) real nav row {nav!r} was dropped: {names}"

    # Now mark "Settings" explored in a DIFFERENT state (it is a very common
    # label — the Add-contact form, the Sign-in help page all have a 'Settings').
    # Because 'Settings' is NOT chrome, mark_explored records it PER-STATE only,
    # so it must NOT prune the 'Settings' row on THIS page (root cause #3).
    mem = ExplorationMemory()
    mem.mark_explored(OTHER, "Settings", global_scope=False)
    mem.mark_explored(OTHER, "Import from file", global_scope=False)
    mem.mark_explored(OTHER, "Blocked numbers", global_scope=False)
    # also a global chrome mark for a real chrome control, to prove that path is
    # unaffected for non-chrome rows.
    mem.mark_explored(OTHER, "Back", global_scope=True)

    els = _fix_and_manage_node()  # fresh (candidates mutates .visited)
    cands = _candidates(THIS, els, mem)
    names = {e.name for e in cands}
    for nav in ("Settings", "Import from file", "Blocked numbers"):
        assert nav in names, (
            f"cross-page dedup wrongly pruned {nav!r} on its OWN page "
            f"(explored only in {OTHER}); got {names}")
    print("[1a] Settings/Import/Blocked stay enqueueable here even though "
          "'Settings' was explored in another state (per-state dedup, not global)")


# ── PART 1b: generic/blank junk IS still dropped ────────────────────────────
def test_generic_and_blank_dropped():
    els = _fix_and_manage_node()
    cands = _candidates("s", els, ExplorationMemory())
    names = {e.name for e in cands}
    assert "" not in names, "blank-named row must be dropped (generic)"
    assert "icon" not in names, "'icon' generic row must be dropped"
    print(f"[1b] generic/blank junk dropped; kept candidates: {sorted(names)}")


# ── PART 1c: per-state dedup DOES prune a row explored ON THIS page ──────────
def test_same_state_explored_is_pruned():
    THIS = "fix_and_manage_state"
    mem = ExplorationMemory()
    mem.mark_explored(THIS, "Settings", global_scope=False)  # explored HERE
    els = _fix_and_manage_node()
    cands = _candidates(THIS, els, mem)
    names = {e.name for e in cands}
    assert "Settings" not in names, \
        "a row explored ON THIS state must be pruned (no infinite re-click)"
    # the OTHER two were not explored here -> still enqueueable
    assert "Import from file" in names and "Blocked numbers" in names
    print("[1c] a row explored ON THIS page IS pruned (Settings), siblings remain")


# ── PART 1d: soft-keyboard cluster still suppressed upstream (no regression) ─
def test_keyboard_still_suppressed():
    from gui_rewalk.src.core.visual_traversal.visual_filter import (
        keyboard_key_indices, _KEYBOARD_MIN_KEYS)
    page = [
        "Settings", "Import from file", "Blocked numbers",   # real nav rows
        "q", "w", "e", "r", "t", "y", "u", "i", "o", "p",
        "a", "s", "d", "f", "g", "h", "j", "k", "l",
        "z", "x", "c", "v", "b", "n", "m", "?123", "空格", "删除",
    ]
    idx = keyboard_key_indices(page)
    suppressed = {page[i] for i in idx}
    survivors = {nm for i, nm in enumerate(page) if i not in idx}
    for key in ("q", "b", "m", "?123", "空格", "删除"):
        assert key in suppressed, f"keyboard key {key!r} not suppressed"
    for nav in ("Settings", "Import from file", "Blocked numbers"):
        assert nav in survivors, f"real nav row {nav!r} wrongly suppressed by IME gate"
    print(f"[1d] keyboard cluster ({len(idx)} keys >= {_KEYBOARD_MIN_KEYS}) "
          "suppressed; the 3 nav rows survive (no IME over-exploration regression)")


# ── PART 2: backtracker registry-identity gate on the lenient same-page check ─
class _FakeRegistry:
    """Stands in for VisualStateRegistry.identify: returns a canned verdict."""
    def __init__(self, verdict):
        self._verdict = verdict
    def identify(self, shot, screenshot_path=None):
        return self._verdict


def _make_backtracker(identify_verdict, same_page_returns=True):
    # ssim_fn returns a high score -> SSIM "passes"; the pHash-distance gate then
    # forces the same_page fallback path (where our new registry-identity gate
    # lives). same_page_fn returns the given verdict (the lenient VLM judge).
    bt = VisualBacktracker(
        env=None, perception=None, registry=_FakeRegistry(identify_verdict),
        ssim_fn=lambda a, b: 0.99,
        same_page_fn=lambda tgt, cur: same_page_returns,
        on_app_fn=None,
    )
    return bt


def _arrived_with_target(bt, target_state_id, target_path):
    """Drive _arrived the way backtrack_to does: set the target id, then check.
    Forces the pHash-gate-miss branch by making _phash_distance return a large
    value (the sibling-page case)."""
    bt._target_state_id = target_state_id
    # Patch the pHash distance so the SSIM accept is overruled -> the code falls
    # through to the same-page fallback path (where the registry-identity gate
    # lives). A plain instance attribute (not staticmethod) is called as
    # ``self._phash_distance(shot, path)`` without binding self, so a 2-arg lambda
    # matches the (shot_a, target_path) signature.
    bt._phash_distance = lambda shot, path: 99
    obs = {"screenshot": b"PNGBYTES"}  # opaque; FakeRegistry ignores content
    return bt._arrived(obs, target_path)


def test_arrival_rejected_on_sibling_page(tmp_target):
    # The live frame confidently identifies as a DIFFERENT known state than the
    # one we are backtracking to -> arrival MUST be rejected even though the
    # lenient same-page judge would have said "same functional page".
    bt = _make_backtracker(identify_verdict="OTHER_SIBLING_STATE",
                           same_page_returns=True)
    arrived = _arrived_with_target(bt, target_state_id="TARGET_STATE",
                                   target_path=tmp_target)
    assert arrived is False, (
        "backtracker accepted arrival on a sibling page the registry identified "
        "as a DIFFERENT state — the frontier-thrash bug is NOT fixed")
    print("[2a] live frame identifies as a different state -> lenient same-page "
          "arrival REJECTED (no false 'already at target' -> no frontier spin)")


def test_arrival_accepted_when_identity_matches_or_unknown(tmp_target):
    # (i) frame identifies as the TARGET itself -> accept (genuine return).
    bt = _make_backtracker(identify_verdict="TARGET_STATE", same_page_returns=True)
    assert _arrived_with_target(bt, "TARGET_STATE", tmp_target) is True, \
        "arrival on the actual target must still be accepted"
    # (ii) frame is not a confident match to anything (None) — the legitimate
    # 'same page, data merely changed' case -> the same-page judge still decides.
    bt2 = _make_backtracker(identify_verdict=None, same_page_returns=True)
    assert _arrived_with_target(bt2, "TARGET_STATE", tmp_target) is True, \
        "data-changed return (identify=None) must still confirm via same-page judge"
    # (iii) identify=None AND the judge says different -> not arrived.
    bt3 = _make_backtracker(identify_verdict=None, same_page_returns=False)
    assert _arrived_with_target(bt3, "TARGET_STATE", tmp_target) is False, \
        "judge says different page -> not arrived"
    print("[2b] arrival still confirms on the real target and on a data-changed "
          "page (identify=None); the gate only rejects a DIFFERENT-state match")


def main():
    import tempfile
    # _arrived needs the target screenshot file to exist (SSIM path).
    tf = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tf.write(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    tf.close()
    try:
        test_nav_rows_enqueueable_despite_cross_page_settings()
        test_generic_and_blank_dropped()
        test_same_state_explored_is_pruned()
        test_keyboard_still_suppressed()
        test_arrival_rejected_on_sibling_page(tf.name)
        test_arrival_accepted_when_identity_matches_or_unknown(tf.name)
    finally:
        try:
            os.unlink(tf.name)
        except OSError:
            pass
    print("ALL PASS — real nav entries (Settings/Import/Blocked) stay explorable "
          "on their own page despite cross-page name collisions; junk (blank/"
          "generic, keyboard keys) still filtered; and the backtracker no longer "
          "false-confirms arrival on a sibling page, so the dequeued node is "
          "actually reached and explored (no frontier thrash).")


if __name__ == "__main__":
    main()
