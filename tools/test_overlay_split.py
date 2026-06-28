"""Offline test: an OVERLAY that exposes new tappable controls (nav drawer / menu
/ dialog / bottom-sheet / compose-editor) over a page must be treated as a
DIFFERENT, separately-explorable state — WITHOUT regressing the scroll/data
content-merge fix (commit 2965bb5f).

Reproduces the confirmed Calendar bug (result_lc3_calendar — collapsed to ONE
node 830952095a7c7efe). Log line 144 verbatim:

    page-identity: same=True (图B是图A点击左上角汉堡菜单后展开的导航侧边栏（背景可见
    原日历视图被压暗），属于同一页面内的临时交互浮层，底层功能页面未[变])

i.e. the PageIdentityJudge saw the day-view (A) and the day-view-with-nav-drawer
(B), and the OLD prompt told it a dimmed-background overlay / "just-expanded
menu" is transient -> same=True -> the drawer (Day/Week/Month + Settings inside)
was never registered, never explored. The complement of 2965bb5f: that commit
correctly merges scroll/data variation, but its widened loose-gate (and the old
prompt's "dim background -> same") now over-merges meaningful overlays.

THE FIX (visual_agents._PAGE_IDENTITY_PROMPT, prompt-first): the judge must answer
  * SAME  — pure scrolled-content / displayed-data change, SAME control set
            (1 alarm vs 2; Schedule scrolled to another month; a Toast; a soft
            keyboard popping up — none add a new tappable surface), and
  * DIFFERENT — a NEW INTERACTIVE SURFACE appeared over the page (drawer / side
            panel / options menu / dialog / bottom sheet / compose-editor),
            exposing NEW tappable options — even though background+chrome are
            shared.

No emulator, no a11y, no real VLM. Two checks:

  (1) PROMPT-CONSTRUCTION — assert the shipped prompt now (a) directs same=false
      for a drawer/menu/dialog/sheet/editor overlay that exposes new clickable
      entries, and (b) STILL directs same=true for pure scroll/data variation +
      keyboard/tooltip. This locks the fix against silent prompt regression.

  (2) REGISTRY BEHAVIOUR (real VisualStateRegistry.register) with a stub judge
      that emulates a VLM faithfully following the new prompt — it answers by
      whether a NEW actionable overlay panel is present, NOT by chrome:
        (a) base day-view + nav-drawer-over-it  -> DIFFERENT -> a NEW state id
            (the drawer reaches the judge via the chrome-band loose gate — its
            top/bottom bars are unchanged — and is registered, so Day/Week/Month
            /Settings inside become explorable);
        (b) base day-view scrolled to different content -> SAME -> MERGED (the
            2965bb5f content-merge must NOT regress);
        (c) a genuinely different page (different chrome, no overlay) -> its own
            id (no over-merge in the other direction).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

import imagehash
from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.visual_traversal.visual_state import (
    VisualStateRegistry, chrome_band_phash)
from gui_rewalk.src.core.visual_traversal.visual_agents import _PAGE_IDENTITY_PROMPT

W, H = 360, 720
TOP_BAND = int(H * 0.16)
BOT_BAND = int(H * 0.16)


def _png(arr):
    return cv2.imencode(".png", arr)[1].tobytes()


# ── synthetic frame builders ─────────────────────────────────────────────────

def _base_page(content_seed, top_bar_color=(200, 120, 30), fab_color=(255, 90, 80)):
    """A calendar-day-view-like frame: stable top bar (hamburger + action icons)
    + a FAB bottom-right as the persistent CHROME, and a LOUD content middle
    seeded by ``content_seed`` (the time-axis / agenda that scrolls). Different
    seeds == the same page scrolled to different content (full-frame pHash
    diverges; chrome bands stay identical)."""
    img = np.full((H, W, 3), 245, np.uint8)
    img[0:TOP_BAND] = top_bar_color
    ic_y0, ic_y1 = int(TOP_BAND * 0.3), int(TOP_BAND * 0.7)
    # left hamburger + three right-side action icons
    img[ic_y0:ic_y1, 20:70] = (255, 255, 255)
    for cx in (W - 200, W - 130, W - 70):
        img[ic_y0:ic_y1, cx:cx + 40] = (255, 255, 255)
    # LOUD content middle (upsampled low-res noise -> big structural blotches)
    mid_h = H - BOT_BAND - TOP_BAND
    rng = np.random.RandomState(content_seed)
    small = rng.randint(0, 256, (16, 9, 3)).astype(np.uint8)
    img[TOP_BAND:TOP_BAND + mid_h] = cv2.resize(
        small, (W, mid_h), interpolation=cv2.INTER_CUBIC)
    img[H - BOT_BAND:H] = 245
    cv2.circle(img, (W - 50, H - 50), 34, fab_color, -1)
    img[0:8, 0:8] = _TAG_NONE                                # plain page: no overlay
    return img


# Marker colors stamped into the top-left of a frame so the stub judge can read,
# from pixels alone, BOTH "is a NEW interactive overlay present" and "which one"
# — standing in for the VLM's visual read of the actual drawer/menu surface (its
# new tappable options), NOT chrome. (0,0,0) = no overlay (a plain page); a
# distinct non-black tag per overlay TYPE so two DIFFERENT overlays don't look
# identical to the judge (a real VLM sees a drawer != a dropdown).
_TAG_NONE = (0, 0, 0)          # the day-view page, no overlay (option set = page)
_TAG_DRAWER = (7, 211, 137)    # nav drawer over the page
_TAG_DROPDOWN = (211, 53, 90)  # options dropdown over the page
_TAG_OTHER = (44, 99, 222)     # a genuinely DIFFERENT page (different option set)


def _with_nav_drawer(base):
    """Lay a left-side navigation drawer over ``base`` and DIM the rest — exactly
    the Calendar hamburger drawer the judge saw (background day-view visible but
    pressed darker). The drawer is a left panel listing Day/Week/Month/Settings
    style entries (new tappable surface). Top+bottom chrome bands stay close to
    the base (the bars are still there under the dim), so the frame reaches the
    loose-candidate judge — but it now exposes NEW controls -> DIFFERENT."""
    img = (base.astype(np.float32) * 0.45).astype(np.uint8)  # dim the background
    dw = int(W * 0.72)
    img[:, 0:dw] = (250, 250, 250)                            # opaque drawer panel
    # a column of "menu rows" (Day / Week / Month / Settings ...) as new entries
    for k, ry in enumerate(range(TOP_BAND + 30, H - 60, 90)):
        img[ry:ry + 60, 20:dw - 20] = (235, 238, 242)
        img[ry + 12:ry + 30, 30:dw - 30] = ((k * 53) % 256, (k * 97) % 256, 200)
    img[0:8, 0:8] = _TAG_DRAWER                              # "nav drawer" overlay
    return img


def _with_dropdown_menu(base):
    """A small options/overflow dropdown (a few new menu items) anchored top-right
    over ``base`` — the month-selection dropdown the judge also merged (log L208).
    Smaller than a drawer; still a NEW actionable surface -> DIFFERENT."""
    img = base.copy()
    mx0, my0 = W - 230, TOP_BAND + 6
    img[my0:my0 + 260, mx0:W - 10] = (252, 252, 252)
    for k, ry in enumerate(range(my0 + 12, my0 + 250, 60)):
        img[ry:ry + 46, mx0 + 12:W - 22] = (236, 239, 243)
        img[ry + 10:ry + 28, mx0 + 22:W - 34] = ((k * 71) % 256, 180, (k * 41) % 256)
    img[0:8, 0:8] = _TAG_DROPDOWN                            # "options dropdown" overlay
    return img


def _other_page():
    """A genuinely different page: a Search/detail layout — different bar (back
    arrow + wide search field), NO FAB -> its chrome-band pHash genuinely differs.
    Has NO overlay marker. The judge must give it its own id (no over-merge)."""
    img = np.full((H, W, 3), 245, np.uint8)
    img[0:TOP_BAND] = (40, 160, 60)
    ic_y0, ic_y1 = int(TOP_BAND * 0.3), int(TOP_BAND * 0.7)
    img[ic_y0:ic_y1, 20:60] = (255, 255, 255)                # back arrow
    img[ic_y0:ic_y1, 90:W - 30] = (255, 255, 255)            # wide search field
    mid_h = H - BOT_BAND - TOP_BAND
    rng = np.random.RandomState(777)
    small = rng.randint(0, 256, (16, 9, 3)).astype(np.uint8)
    img[TOP_BAND:TOP_BAND + mid_h] = cv2.resize(
        small, (W, mid_h), interpolation=cv2.INTER_CUBIC)
    img[H - BOT_BAND:H] = 245
    img[0:8, 0:8] = _TAG_OTHER                               # a DIFFERENT page
    return img


def _read_overlay_tag(png_bytes):
    """Read the stamped overlay tag (which interactive surface, if any, is on top).
    The tag is written straight into the numpy frame and encoded as-is, so the
    decoded pixel equals the tag element-for-element (both stamp and readback go
    through cv2's BGR convention — no channel swap to undo)."""
    arr = cv2.imdecode(np.frombuffer(png_bytes, np.uint8), cv2.IMREAD_COLOR)
    return tuple(int(v) for v in arr[2, 2])


def _stub_judge_factory():
    """VLM stand-in that follows the NEW prompt: identity = the set of tappable
    options on screen. A frame's overlay TAG encodes which interactive surface is
    on top (none / drawer / dropdown) — the VLM's visual read of the new options,
    explicitly NOT chrome. same=True only when both frames present the SAME surface
    (e.g. both plain page, differing only by scrolled content); a NEW overlay, or a
    DIFFERENT overlay, exposes a different option set -> same=False. Keying off the
    surface (not chrome) means it cannot 'accidentally' merge a drawer just because
    the top/bottom bars match — which is exactly the over-merge being fixed."""
    calls = {"n": 0}

    def judge(cand_path, cur_bytes):
        calls["n"] += 1
        with open(cand_path, "rb") as f:
            cand = f.read()
        # same surface (incl. both = no overlay) -> same control set -> merge;
        # different surface (none-vs-drawer, drawer-vs-dropdown) -> DIFFERENT.
        return _read_overlay_tag(cand) == _read_overlay_tag(cur_bytes)

    return judge, calls


# ── (1) prompt-construction guard ────────────────────────────────────────────

def test_prompt_directs_overlay_split():
    p = _PAGE_IDENTITY_PROMPT
    # (a) DIFFERENT for an overlay that exposes new tappable controls.
    assert "same=false" in p, "prompt must be able to direct a same=false verdict"
    assert "抽屉" in p and ("侧边栏" in p or "侧滑" in p), (
        "prompt must name the navigation DRAWER/side panel as a new state")
    assert "菜单" in p, "prompt must name a popup/options MENU as a new state"
    assert "对话框" in p, "prompt must name a DIALOG as a new state"
    assert ("bottom sheet" in p or "底部弹层" in p), (
        "prompt must name a bottom SHEET as a new state")
    assert ("编辑" in p or "表单" in p or "新建" in p), (
        "prompt must name a compose/EDITOR form as a new state")
    assert ("新可点" in p or "新的可点" in p or "新入口" in p or "新的入口" in p
            or "新操作" in p), (
        "prompt must hinge DIFFERENT on a NEW set of tappable options appearing")
    # (b) STILL SAME for pure scroll/data variation + keyboard/tooltip (no
    #     2965bb5f regression). The same=true rationale must survive.
    assert "same=true" in p, "prompt must still be able to direct a same=true verdict"
    assert ("滚" in p), "prompt must still merge a scrolled list/agenda (same=true)"
    assert "闹钟" in p, "prompt must keep the 1-alarm-vs-2-alarms data-merge example"
    assert ("软键盘" in p or "键盘" in p), (
        "prompt should keep keyboard popups as same (not a meaningful overlay)")
    print("(1) prompt directs: drawer/menu/dialog/sheet/editor -> same=false; "
          "scroll/data + keyboard/tooltip -> same=true (both directions present)")


# ── (2) registry behaviour (real register + stub judge) ──────────────────────

def test_registry_overlay_split_and_scroll_merge(tmpdir):
    base_a = _base_page(content_seed=1)                  # day-view
    base_scrolled = _base_page(content_seed=15)          # SAME page, scrolled
    drawer = _with_nav_drawer(base_a)                    # NEW interactive surface
    dropdown = _with_dropdown_menu(base_a)               # another NEW surface
    other = _other_page()                                # genuinely different page

    paths, pngs = {}, {}
    for nm, im in (("a", base_a), ("scroll", base_scrolled), ("drawer", drawer),
                   ("dropdown", dropdown), ("other", other)):
        p = os.path.join(tmpdir, nm + ".png")
        cv2.imwrite(p, im)
        paths[nm] = p
        pngs[nm] = _png(im)

    # ── precondition: the drawer/scroll frames must REACH the judge ──────────
    # (they are loose candidates of the base — full-frame OR chrome-band <= gate)
    def _full(b):
        return imagehash.hex_to_hash(StateGraph.compute_visual_state_id(b))
    fa = _full(pngs["a"])
    gate = VisualStateRegistry.LOOSE_DISTANCE
    for nm in ("scroll", "drawer", "dropdown"):
        d_full = fa - _full(pngs[nm])
        d_chrome = chrome_band_phash(pngs["a"]) - chrome_band_phash(pngs[nm])
        reaches = (d_full <= gate) or (d_chrome <= gate)
        print(f"    {nm}: full-frame dist={d_full}, chrome-band dist={d_chrome} "
              f"(loose gate={gate}) -> reaches judge={reaches}")
        assert reaches, (
            f"test invalid: '{nm}' frame does not reach the judge (full {d_full}, "
            f"chrome {d_chrome} both > {gate}); nothing for the prompt to decide")

    judge, calls = _stub_judge_factory()
    reg = VisualStateRegistry()

    id_a, new_a = reg.register(pngs["a"], paths["a"], judge=judge)
    assert new_a, "the base day-view must register as a NEW state"

    # (b) NO REGRESSION: the scrolled same-page must MERGE (2965bb5f stays green).
    id_s, new_s = reg.register(pngs["scroll"], paths["scroll"], judge=judge)
    assert not new_s and id_s == id_a, (
        "REGRESSION of 2965bb5f: a scrolled-content variation of the SAME page "
        "must merge to one node, not fork")
    print(f"(2b) scroll/data variation MERGED: {id_s} == {id_a} (no 2965bb5f regression)")

    # (a) THE FIX: the nav-drawer overlay must be a DISTINCT, new explorable state.
    id_d, new_d = reg.register(pngs["drawer"], paths["drawer"], judge=judge)
    assert new_d and id_d != id_a, (
        "THE BUG: a nav-drawer overlay exposing new controls (Day/Week/Month/"
        "Settings) must register as a NEW state to explore, not merge into the "
        "day-view")
    assert calls["n"] >= 1, ("the page-identity judge must have been consulted for "
                             "the drawer (it reached the judge via the loose gate)")
    print(f"(2a) nav-drawer overlay SPLIT: new state {id_d} != {id_a} "
          f"(judge consulted {calls['n']}x)")

    # a popup dropdown menu is likewise a new actionable surface -> distinct.
    id_dd, new_dd = reg.register(pngs["dropdown"], paths["dropdown"], judge=judge)
    assert new_dd and id_dd not in (id_a, id_d), (
        "a popup options/overflow menu exposing new items must also be a new state")
    print(f"(2a) dropdown menu overlay SPLIT: new state {id_dd}")

    # (c) other-direction guard: a genuinely different page (no overlay) gets its
    #     own id — proves we did not turn the judge into 'everything different'.
    id_o, new_o = reg.register(pngs["other"], paths["other"], judge=judge)
    assert new_o and id_o not in (id_a, id_d, id_dd), (
        "a genuinely different page must stay distinct (no over-merge either way)")
    print(f"(2c) genuinely different page distinct: {id_o}")


def main():
    import tempfile
    test_prompt_directs_overlay_split()
    with tempfile.TemporaryDirectory() as td:
        test_registry_overlay_split_and_scroll_merge(td)
    print("\nALL PASS — an overlay that exposes new tappable controls (drawer / "
          "menu / dialog / sheet / editor) registers as a DISTINCT explorable "
          "state, while a pure scroll/data variation still MERGES to one node "
          "(2965bb5f preserved). Over-merge (overlays) fixed without over-split "
          "(scrolled lists).")


if __name__ == "__main__":
    main()
