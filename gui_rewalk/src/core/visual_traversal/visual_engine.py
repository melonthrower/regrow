"""Visual BFS traversal engine — the a11y-free main loop.

Mirrors the high-level shape of the existing a11y traversal but every decision
is made from screenshots:

  register state (pHash+SSIM) -> perceive & name elements (YOLO+VLM) ->
  enqueue clickable elements (dedup by visual uid) -> click pixel center ->
  observe -> register new/loop state + add edge -> when current state is
  exhausted, dequeue next state with unvisited elements and backtrack to it.

Reuses ``StateGraph`` (add_state/add_transition/save) with ``state_type=
"visual"``. Writes StateGraph-compatible artifacts via ``ArtifactWriter``.
"""

from __future__ import annotations

import logging
import tempfile
import os
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from .visual_perception import VisualPerception, VisualElement
from .visual_state import VisualStateRegistry, ElementMatcher, assign_element_uids
from .visual_backtrack import VisualBacktracker
from .artifacts import ArtifactWriter
from . import visual_relocate as _reloc

logger = logging.getLogger(__name__)

DEFAULT_PAUSE = 2.0
GRAPH_SAVE_INTERVAL = 10

# ── In-node scroll-aggregate (settings-class long lists) ────────────────────
# Most apps a11y crashed on (settings, clock, contacts, messaging) hide the bulk
# of their functional rows BELOW the fold. A single perception only sees the top
# viewport, so BFS never queues the lower rows. We swipe down, re-perceive, and
# accumulate only genuinely-new clickable elements (deduped by ElementMatcher),
# until the viewport stops changing for SCROLL_PATIENCE swipes — mirroring the
# a11y traversal's D18/D20 aggregation but purely visual. Each newly-revealed
# element remembers how many swipes from the top it took, so it can be scrolled
# back into view before being clicked.
SCROLL_PATIENCE = 2          # consecutive no-new-element swipes => bottom reached
MAX_SCROLL_STEPS = 8         # hard cap so a runaway/infinite list can't hang
DESKTOP_WHEEL_CLICKS = 8     # desktop per-step vertical wheel amount (pyautogui.vscroll
                             # units; negative=down). Parked over content, this is one
                             # viewport-ish scroll; the patience loop stops at the bottom.
# When the cap is hit WITHOUT a bottom/patience signal the list is non-
# terminating (Calendar's infinite agenda, a long contact/message feed). Its row
# COUNT then varies by visit (measured 103 vs 114 on the same Schedule page),
# which both bloats the node and — together with the differing captured frame —
# was forking the page into two state ids. On a runaway list we KEEP the full top
# viewport (step 0 — identical across visits, both register from the settled top)
# plus at most ``MAX_BELOW_FOLD_ON_RUNAWAY`` below-the-fold rows in scroll order,
# and DISCARD the rest. A fixed COUNT (not a swipe-depth) makes the kept set
# deterministic despite non-deterministic fling distance, so the node's element
# set reproduces across visits. (Identity no longer depends on this — lever (a)'s
# chrome-band judge merges the page regardless — but a stable, un-bloated element
# set keeps the node clean and the per-node work bounded.)
MAX_BELOW_FOLD_ON_RUNAWAY = 12
# pHash Hamming distance below which two consecutive frames are "the same view"
# (settle check + scroll-stuck detection).
VIEW_STABLE_DISTANCE = 4
SETTLE_MAX_POLLS = 4         # frames to poll for a stable canonical screenshot
SETTLE_PAUSE = 0.6

# ── Full-page STITCH (STITCH_NODE_IMAGE flag) ────────────────────────────────
# When stitching the node image, the scroll-aggregate uses a SMALLER, SLOWER swipe
# than the production amount=1 fling so consecutive frames overlap generously
# (the validated demo: a ~0.4-screen, 750ms swipe gives a clean composite, whereas
# the big fling advances ~1/3 screen with momentum -> ~1 ambiguous row of overlap).
STITCH_SCROLL_FRAC = 0.42    # finger-swipe span as a fraction of screen height
# A stitch capture needs MORE steps than the fling path (each small swipe reveals
# less), so the cap is raised only for the stitch path — the per-viewport path's
# MAX_SCROLL_STEPS is untouched.
STITCH_MAX_SCROLL_STEPS = 14
# Max composite height (px) the VLM may be asked to name in ONE pass. The live A/B
# found a VERY tall composite (settings home = 5 frames / ~5077px) gets DOWNSCALED
# by the VLM (Qwen) when named in one shot, so small below-fold rows drop out
# (~17 named vs the ~25+ real rows). Composites <= ~3 frames / ~3500px named in one
# pass have recall EQUAL to per-viewport. So a composite TALLER than this is TILED
# into vertical chunks each <= this cap (split on FRAME boundaries) and each chunk
# is named at full resolution; a composite <= this cap stays a SINGLE naming call.
STITCH_VLM_MAX_H = 3500
# Overlap (px) between consecutive tiled chunks so a row sitting exactly on a chunk
# SEAM appears WHOLE in at least one chunk and is not clipped/lost. The duplicate
# copies a seam row then makes in both chunks are deduped by appearance pHash
# (ElementMatcher) when the chunks' element sets are merged. ~one tall list row.
STITCH_TILE_OVERLAP_PX = 140


# Names that carry no discriminating function — perception emits these for
# blank/icon/number boxes. They poison the cross-page name-dedup (root cause #3:
# clicking one 'icon'/'' anywhere would prune every same-named row everywhere) and
# never represent a real navigation target, so they are dropped from the global
# function-dedup and never count as a navigation candidate. All lower-cased.
_GENERIC_NAMES = frozenset({
    "", "icon", "image", "button", "text", "label", "grid", "menu", "more",
    "无名", "图标", "按钮", "未知", "unknown", "n/a", "...", "…",
})

# Genuinely cross-page shared CHROME controls — the same Back/Home/Close/Up
# navigation arrow that legitimately repeats on every page. ONLY these are deduped
# GLOBALLY by name; ordinary list rows are deduped per-(state_id, name) so a
# 'Settings'/'Search'/duplicate row on page A never prunes the same-named row on
# page B (root cause #3). All lower-cased; substring match.
_CHROME_NAMES = (
    "back", "返回", "上一步", "navigate up", "go back", "close", "关闭", "dismiss",
    "home", "主页", "首页", "up", "返回上级", "返回上一页",
)


def _scroll_action(direction: str, amount: int = 1,
                   frac: Optional[float] = None,
                   slow: bool = False) -> Dict[str, Any]:
    """A SCROLL step. ``frac`` (0..1) requests a SHORTER finger swipe spanning that
    fraction of the screen instead of the default ~2/3 fling, and ``slow`` requests
    a longer-duration (low-momentum) gesture — together they give a small,
    well-overlapping scroll for full-page STITCHING (the production amount=1 fling
    advances ~1/3 the screen with momentum, leaving only ~1 ambiguous row of
    overlap). Both are additive params the Android controller honours; omitting
    them (the default) reproduces today's exact behaviour."""
    params: Dict[str, Any] = {"direction": direction, "amount": amount}
    if frac is not None:
        params["frac"] = float(frac)
    if slow:
        params["slow"] = True
    return {"action_type": "SCROLL", "parameters": params}


def _click_action(elem: VisualElement) -> Dict[str, Any]:
    return {
        "action_type": "CLICK",
        "parameters": {"x": int(elem.center[0]), "y": int(elem.center[1]), "button": "left"},
    }


class VisualTraversalEngine:
    def __init__(
        self,
        env,
        agent,
        perception: VisualPerception,
        app_name: str,
        output_root: str,
        max_states: int = 50,
        max_actions: int = 200,
        relaunch_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        focus_guard_enabled: bool = True,
        scroll_aggregate: bool = True,
        settle: bool = True,
        stitch_node_image: bool = False,
    ):
        from gui_rewalk.src.core.graph.state_graph import StateGraph
        from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim

        self.env = env
        self.agent = agent
        self.perception = perception
        self.app_name = app_name
        self.max_states = max_states
        self.max_actions = max_actions
        # Scroll-aggregate reveals below-the-fold elements. Touch (Android) uses a
        # SWIPE; desktop uses MOVE-cursor-to-content + wheel SCROLL (the desktop
        # wheel scrolls whatever sits under the cursor, so the cursor must be parked
        # over the scrollable content first — see _scroll_aggregate). The re-perceive
        # + viewport-unchanged patience loop is platform-agnostic, so enabling it on
        # desktop only requires swapping the scroll action + restore. Full-page
        # STITCH stays touch-only (its small-swipe overlap capture is Android-tuned).
        try:
            is_touch = str(getattr(env, "vm_platform", "")).lower() == "android"
        except Exception:
            is_touch = False
        self._is_touch = is_touch
        self._scroll_aggregate_enabled = scroll_aggregate
        self._settle_enabled = settle
        # STITCH_NODE_IMAGE (flag, default OFF = exactly today's per-viewport
        # behaviour). When ON, _scroll_aggregate captures its scroll frames with
        # SMALLER swipes, the engine stitches them into one tall full-page composite
        # (visual_stitch), perceives that composite ONCE for naming (instead of N
        # per-viewport naming calls), uses it as the node's canonical screenshot,
        # and maps each composite-detected element back to its (scroll_step,
        # in-viewport y) so it can still be scrolled-into-view + clicked. Identity is
        # UNCHANGED (element-set / chrome-band — never the composite pixels), so the
        # fling-varying frame-set can't re-introduce scroll-splits. Only meaningful
        # on a touch surface where scroll-aggregate runs.
        self._stitch_node_image = bool(stitch_node_image) and self._scroll_aggregate_enabled
        # Filled by _scroll_aggregate on the most recent call when stitching is ON:
        # the ordered scroll frames (PNG bytes) and per-frame element-anchored
        # content offsets (frame i-1 -> i shift in px, or None). Read by _register
        # immediately after the aggregate call, then cleared.
        self._last_scroll_frames: List[bytes] = []
        self._last_scroll_offsets: List[Optional[float]] = []

        self.graph = StateGraph(app_name)
        self.registry = VisualStateRegistry()
        self.writer = ArtifactWriter(output_root)
        self.graph_save_path = os.path.join(output_root, "graph.json")

        # Shared per-run cache for the VLM roles (priority-4): keyed by frame
        # pHash so identical frames cost ONE VLM call. Cleared per app-run.
        from .visual_cache import VLMRoleCache
        self.vlm_cache = VLMRoleCache()

        # In-traversal VLM agent roles (a11y-free): semantic page identity,
        # cross-page explored-function memory, and the next-button explorer.
        from .visual_agents import (
            PageIdentityJudge, ExplorationMemory, ExplorerAgent, AppFocusGuard)
        self.page_judge = PageIdentityJudge(agent, cache=self.vlm_cache)
        self.mem = ExplorationMemory()
        self.explorer = ExplorerAgent(agent, self.mem)
        # Let perception reuse the same pHash cache for its naming call so a
        # re-perceived identical frame (backtrack re-observe) isn't re-named.
        try:
            self.perception.cache = self.vlm_cache
        except Exception:
            pass
        # SPEED state-reuse: let perception skip YOLO+VLM entirely when a frame
        # confidently matches a state we already perceived+named. Backed by the
        # FREE pHash identity (registry.identify, tight threshold + SSIM), so it
        # only fires on a genuine duplicate — the dominant backtrack re-observe /
        # re-register case — and never on an ambiguous/new frame.
        try:
            self.perception.reuse_named_elements_fn = self._reuse_named_elements
        except Exception:
            pass
        # App-focus guard: keep traversal inside the target app; relaunch if a
        # click/crash kicks us out to the launcher, recents, power menu, a crash
        # dialog, or a different app — so off-app screens never become nodes.
        self.relaunch_fn = relaunch_fn
        self.focus_guard = (
            AppFocusGuard(agent, app_name, cache=self.vlm_cache)
            if focus_guard_enabled else None)
        self._relaunch_attempts = 0

        # The backtracker shares the engine's page-identity judge (semantic
        # arrival fallback when the parent page's live data changed since it was
        # registered) and the focus guard (overshoot guard: stop pressing BACK
        # once we leave the app). Both make returning to a parent reliable —
        # reviewer bottleneck #1.
        self.backtracker = VisualBacktracker(
            env=env, perception=perception, registry=self.registry,
            ssim_fn=get_image_ssim, relaunch_fn=relaunch_fn,
            same_page_fn=self.page_judge.same_page,
            on_app_fn=(self.focus_guard.on_app if self.focus_guard else None),
        )

        # state_id -> {"elements": [VisualElement], "path": [action dicts]}
        self._state_data: Dict[str, Dict[str, Any]] = {}
        self._bfs_queue: deque[str] = deque()
        self._visited_uids: set[str] = set()
        self._action_count = 0
        # Global failed-backtrack budget. The contacts run looped ~60min with 56
        # failed backtracks (each fires a slow kill+clear+relaunch that the app
        # increasingly didn't survive) and never even flushed graph.json. Cap the
        # TOTAL number of failed backtracks across the whole run: once exceeded,
        # the BFS frontier is effectively unreachable from here, so stop cleanly
        # (and we always flush the graph) instead of burning the wall-clock cap.
        self._backtrack_fail_count = 0
        # Thrash guard. Backtrack work (BACK presses, pm-clear relaunches, replay)
        # does NOT increment _action_count, so a run that SUCCEEDS at each
        # backtrack but never registers a new node (re-exploring the same handful
        # of pages, each move a slow hard-reset) is invisible to the max_actions
        # budget and can spin for HOURS (observed: settings breadth-first did 1546
        # hard-resets / 7 nodes / ~7h before the wall clock). Count consecutive
        # frontier MOVES (dequeue+backtrack) that produce no new node; once the
        # graph stops growing for this many moves the frontier is unproductive
        # here — end cleanly with whatever was collected.
        self._moves_without_new = 0
        self._last_node_count = 0

    # Consecutive backtrack-moves with ZERO new nodes before we declare the
    # frontier unproductive and stop (each move can be a slow relaunch, so this
    # bounds a thrash to minutes, not hours).
    MAX_MOVES_WITHOUT_NEW = 25

    # ── helpers ──────────────────────────────────────────────────────────
    def _screenshot_to_tmp(self, shot: bytes) -> str:
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        tmp.write(shot)
        tmp.close()
        return tmp.name

    @staticmethod
    def _screen_wh(obs: Dict[str, Any]) -> Tuple[int, int]:
        """(w, h) of the current screenshot — the pixel space the element boxes
        and centers live in. Read from the screenshot itself so it matches the
        coordinates exactly (avoids any logical-vs-physical resolution mismatch).
        Falls back to a phone-portrait default if the obs has no usable shot."""
        import io as _io
        from PIL import Image
        shot = obs.get("screenshot") if isinstance(obs, dict) else None
        if shot:
            try:
                return Image.open(_io.BytesIO(shot)).size  # (w, h)
            except Exception:
                pass
        return (1080, 2400)

    @staticmethod
    def _frame_phash(shot: bytes):
        """pHash of a frame for cheap same-view comparison (settle / scroll)."""
        import io as _io
        import imagehash
        from PIL import Image
        return imagehash.phash(Image.open(_io.BytesIO(shot)).convert("RGB"))

    def _frame_state_id(self, obs: Optional[Dict[str, Any]]) -> Optional[str]:
        """Read-only identity of ``obs``'s frame: which EXISTING state is it?

        Thin wrapper over ``registry.identify`` (pHash-gated, VLM-free, no
        mutation) that handles the SSIM temp-file. Returns the matched state_id
        or None when the frame is not a confident match to any known state. Used
        only to VERIFY the engine's believed position before recording an edge
        (transition-attribution fix) — never to register or rename a state.
        """
        if not isinstance(obs, dict):
            return None
        shot = obs.get("screenshot")
        if not shot:
            return None
        tmp_path = self._screenshot_to_tmp(shot)
        try:
            return self.registry.identify(shot, tmp_path)
        except Exception as e:
            logger.debug("frame identity check failed (%s)", e)
            return None
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _reuse_named_elements(self, shot: bytes) -> Optional[List[VisualElement]]:
        """Stored element list for ``shot`` IFF it confidently matches a state we
        have already perceived + named; else None (perception re-perceives).

        The SPEED hook behind ``perception.reuse_named_elements_fn``. Uses the FREE
        pHash identity (``registry.identify``, tight threshold + SSIM) — never a VLM
        — so it only returns elements for a genuine visual duplicate of an
        already-named page (the backtrack re-observe / re-register repeat case).

        CRITICAL correctness guards:
          * requires ``_state_data[state_id]['elements']`` to exist — a BRAND-NEW
            state is registered into ``registry`` before ``_register`` calls
            ``detect_and_name``, but its ``_state_data`` entry is written only
            AFTER perception returns, so a new state has no stored elements here and
            correctly falls through to a real perception (no empty-reuse);
          * returns the registry's OWN stored elements (the post-filter enqueueable
            set), which is exactly what a fresh ``detect_and_name(apply_filter=True)``
            would have produced for this page — perception deep-copies them so the
            caller's mutations never corrupt the stored node.
        """
        if not shot:
            return None
        tmp_path = self._screenshot_to_tmp(shot)
        try:
            sid = self.registry.identify(shot, tmp_path)
        except Exception as e:
            logger.debug("reuse-named: identify failed (%s)", e)
            sid = None
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if sid is None:
            return None
        data = self._state_data.get(sid)
        if not data:
            return None
        els = data.get("elements")
        return els if els else None

    @staticmethod
    def _renumber_unique(elements: List[VisualElement]) -> None:
        """Give every element a unique contiguous ``id`` for THIS node, in place.

        Perception numbers each frame 0..N on its own; the scroll-aggregate then
        concatenates the top frame with each re-perceived scrolled frame, so the
        merged set carries DUPLICATE ids (the same 0..N run repeated per frame).
        A node must own a single id space — otherwise an id->element map collides
        and the wrong element is clicked. We assign ids in reading order
        (top→bottom, left→right) so the numbering is stable across re-visits and
        matches the order the ExplorerAgent and SoM image present elements in.
        Each element's name / clickable flag / center are untouched and travel
        with their record, so re-id only fixes the KEY, never the binding."""
        order = sorted(range(len(elements)),
                       key=lambda i: (elements[i].center[1], elements[i].center[0]))
        for new_id, i in enumerate(order):
            elements[i].id = new_id

    def _settle(self, obs: Dict[str, Any]) -> Dict[str, Any]:
        """Poll until two consecutive frames are pHash-stable before we treat
        ``obs`` as canonical. Removes transient keyboard/transition frames so the
        registered node screenshot (and its pHash state-id) is a settled view at
        a uniform resolution — the blurry/mid-animation 'All apps' & 'Search'
        nodes the reviewer flagged. Best-effort: returns the latest obs on any
        error or if it never fully settles within ``SETTLE_MAX_POLLS``."""
        import time as _time
        shot = obs.get("screenshot")
        if not shot:
            return obs
        try:
            prev = self._frame_phash(shot)
        except Exception:
            return obs
        for _ in range(SETTLE_MAX_POLLS):
            _time.sleep(SETTLE_PAUSE)
            try:
                nxt = self.env._get_obs()
            except Exception:
                return obs
            nshot = nxt.get("screenshot")
            if not nshot:
                return obs
            try:
                cur = self._frame_phash(nshot)
            except Exception:
                return nxt
            obs = nxt
            if (cur - prev) <= VIEW_STABLE_DISTANCE:
                return nxt  # two consecutive stable frames -> settled
            prev = cur
        return obs

    def _scroll_aggregate(self, obs: Dict[str, Any],
                          first_elements: List[VisualElement]) -> List[VisualElement]:
        """Aggregate a scrollable page's clickable elements over the WHOLE page.

        Starting from the top viewport (``first_elements`` already perceived),
        swipe down, re-perceive, and append only genuinely-new clickable elements
        (deduped against everything seen so far by appearance pHash via
        ``ElementMatcher``). Stop when the viewport is unchanged for
        ``SCROLL_PATIENCE`` swipes (true bottom — absorbs single-frame jitter) or
        ``MAX_SCROLL_STEPS`` is hit, then scroll back to the top so the page is
        left in its canonical (top) position. Each appended element records the
        ``scroll_steps`` (downward swipes from top) at which it became visible,
        so the engine can scroll it back into view before clicking.

        No-op (returns ``first_elements``) when the env can't scroll — keeps the
        desktop path and any non-scrollable page unaffected.

        When ``STITCH_NODE_IMAGE`` is on, this also records the ordered scroll
        frames and a per-frame element-anchored content offset (the median vertical
        delta of elements matched across consecutive frames) into
        ``self._last_scroll_frames`` / ``self._last_scroll_offsets`` for the caller
        to stitch — and uses a smaller/slower swipe for generous frame overlap.
        Element identity / dedup / scroll_steps are unchanged.
        """
        # getattr-guarded so a partially-constructed engine (test shim binding this
        # method onto a bare object) and the default-OFF flag both behave as the
        # plain per-viewport path.
        # STITCH is touch-only (its small-swipe overlap capture is Android-tuned).
        stitching = getattr(self, "_stitch_node_image", False) and getattr(self, "_is_touch", True)
        # reset the per-call capture buffers (read by _register right after)
        self._last_scroll_frames = []
        self._last_scroll_offsets = []

        matcher = ElementMatcher()
        # seed matcher with the top-viewport elements (step 0)
        shot0 = obs.get("screenshot")
        if not shot0:
            return first_elements
        for e in first_elements:
            matcher.match_or_add(shot0, e.bbox_xywh)
            e.scroll_steps = 0
            # Crop the element's appearance from the frame it was seen in, for
            # later template-match relocation (fast a11y-free "where is this
            # button now"). Step-0 elements live on the top frame.
            e._template = _reloc.save_template(shot0, e.bbox_xywh)
        aggregated: List[VisualElement] = list(first_elements)

        # Stitch capture: frame 0 is the settled top frame; its element y-positions
        # seed the element-anchored offset chain. (Offsets index 0 = the seed, so
        # there is no offset before it.)
        if stitching:
            self._last_scroll_frames.append(shot0)
            self._last_scroll_offsets.append(None)
            prev_frame_elems = list(first_elements)
            prev_frame_shot = shot0
        # Per-step scroll action. Touch: a down SWIPE (smaller/slower when stitching).
        # Desktop: park the cursor over the scrollable content ONCE (the wheel scrolls
        # whatever is under it), then each step is a vertical wheel scroll DOWN
        # (pyautogui.vscroll: negative = down). The cursor stays parked for the whole
        # loop, so one MOVE_TO suffices. All wrapped so a desktop scroll glitch falls
        # back to the top-viewport set instead of crashing the node.
        if getattr(self, "_is_touch", True):
            scroll_step_action = (_scroll_action("down", frac=STITCH_SCROLL_FRAC, slow=True)
                                  if stitching else _scroll_action("down"))
        else:
            try:
                _sw, _sh = self._screen_wh(obs)
                self.env.step({"action_type": "MOVE_TO",
                               "parameters": {"x": int(_sw // 2), "y": int(_sh * 0.5)}},
                              pause=0.3)
            except Exception as ex:
                logger.debug("desktop scroll: MOVE_TO content failed (%s)", ex)
            scroll_step_action = {"action_type": "SCROLL",
                                  "parameters": {"dy": -DESKTOP_WHEEL_CLICKS}}
        max_steps = STITCH_MAX_SCROLL_STEPS if stitching else MAX_SCROLL_STEPS

        try:
            prev_view = self._frame_phash(shot0)
        except Exception:
            return first_elements

        top_view = prev_view  # the registered top frame; restore must return here

        steps = 0
        stale = 0
        hit_cap = False
        while steps < max_steps and stale < SCROLL_PATIENCE:
            try:
                obs = self.env.step(scroll_step_action, pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-aggregate: swipe failed (%s); stopping", ex)
                break
            steps += 1
            shot = obs.get("screenshot")
            if not shot:
                break
            try:
                view = self._frame_phash(shot)
            except Exception:
                break
            if (view - prev_view) <= VIEW_STABLE_DISTANCE:
                # viewport did not move — at the bottom (or non-scrollable). Wait
                # SCROLL_PATIENCE such frames to absorb a single jittery dump.
                stale += 1
                prev_view = view
                continue
            stale = 0
            prev_view = view
            # perceive the newly-scrolled viewport and keep only genuinely-new
            # clickable elements (the same button shifted up is deduped out).
            # STITCH MODE: detect boxes WITHOUT VLM naming — the per-viewport naming
            # is exactly the cost we are eliminating; the whole page is named ONCE on
            # the composite afterwards. Unnamed boxes still drive scroll_steps /
            # dedup / the element-anchored offset (all geometry/appearance, no name).
            new_elems = (self._detect_boxes_only(shot) if stitching
                         else self.perception.detect_and_name(shot))
            # (root cause #1) BOUNDARY GUARD: a down-swipe past the end of the
            # in-app list over-scrolls onto the Android home/app-suggestion strip,
            # whose launcher icons (Phone/Gmail/Camera/Maps/YouTube...) then get
            # perceived and appended as phantom 'navigation' rows of this in-app
            # node — and clicking them goes off-app -> dead-end. (priority-4) The
            # over-scroll junk only appears once the swipe starts revealing NEW
            # elements past the list's real bottom, so we run the focus guard ONLY
            # on a frame that produced new elements (not on every mid-list swipe —
            # those clearly stayed on-app and the per-swipe on_app call was pure
            # cost). The moment such a frame is judged off-app, STOP and DISCARD
            # its elements entirely.
            if new_elems and self.focus_guard is not None:
                try:
                    if not self.focus_guard.on_app(shot):
                        logger.info("scroll-aggregate: swiped OFF-APP at step %d "
                                    "(over-scrolled past list bottom) — stopping, "
                                    "discarding off-app frame", steps)
                        steps -= 1  # this frame's elements are NOT counted
                        break
                except Exception as ex:
                    logger.debug("scroll-aggregate: focus check failed (%s)", ex)
            # Stitch capture: record this settled frame and the element-anchored
            # content offset (how far content moved up since the previous frame),
            # measured from the y-positions of elements common to both frames. This
            # is the ROBUST shift for flat low-texture lists where the stitcher's
            # pixel correlation is weak; the stitcher prefers it only then.
            if stitching:
                off = self._element_anchored_offset(
                    prev_frame_shot, prev_frame_elems, shot, new_elems)
                self._last_scroll_frames.append(shot)
                self._last_scroll_offsets.append(off)
                prev_frame_shot = shot
                prev_frame_elems = list(new_elems)
            added = 0
            for e in new_elems:
                _uid, is_new = matcher.match_or_add(shot, e.bbox_xywh)
                if is_new:
                    e.scroll_steps = steps
                    # below-fold element: crop from THIS scrolled frame (its bbox
                    # is in this frame's coords, not the top frame's).
                    e._template = _reloc.save_template(shot, e.bbox_xywh)
                    aggregated.append(e)
                    added += 1
            if added == 0:
                # viewport moved but revealed nothing new clickable — count toward
                # patience so a footer/empty tail still terminates.
                stale += 1
            if steps >= max_steps and stale < SCROLL_PATIENCE:
                # Rammed into the hard cap WITHOUT the patience/bottom signal
                # firing — suspicious (a real list bottom would have settled). The
                # trailing frames are the most likely to be over-scrolled junk.
                hit_cap = True
        # Restore the canonical TOP position. (root cause #1) The registered
        # screenshot is the top frame and every step-0 element center holds a
        # top-viewport y; if the page is left scrolled-down those centers tap the
        # wrong row. A blind ``steps`` up-swipes is unreliable (down/up swipe
        # distances differ → incomplete restore). Instead swipe up until the live
        # frame pHash-matches the registered top frame, with a bounded budget.
        if getattr(self, "_is_touch", True):
            self._scroll_back_to_top(top_view, steps)
        else:
            # desktop: wheel back UP (positive vscroll) to restore the canonical top
            # position so step-0 element centers still tap the right rows.
            for _ in range(steps + 1):
                try:
                    self.env.step({"action_type": "SCROLL",
                                   "parameters": {"dy": DESKTOP_WHEEL_CLICKS}}, pause=0.2)
                except Exception:
                    break
        if hit_cap:
            # Non-terminating list: drop the runaway tail so the element set is
            # STABLE across visits (else the same page is captured with a varying
            # count). ``aggregated`` is in scroll order (step-0 rows first, then
            # the below-fold rows as they were revealed), so keep ALL step-0 rows
            # plus only the first MAX_BELOW_FOLD_ON_RUNAWAY below-fold rows — a
            # fixed COUNT, hence reproducible despite non-deterministic fling
            # distance per swipe.
            before = len(aggregated)
            kept: List[VisualElement] = []
            below = 0
            for e in aggregated:
                if getattr(e, "scroll_steps", 0) <= 0:
                    kept.append(e)
                elif below < MAX_BELOW_FOLD_ON_RUNAWAY:
                    kept.append(e)
                    below += 1
            aggregated = kept
            if len(aggregated) < before:
                logger.warning(
                    "scroll-aggregate: hit max scroll steps (%d) without a bottom/"
                    "patience signal — non-terminating list; trimmed %d runaway-tail "
                    "rows (kept top viewport + %d below-fold = %d total) so the "
                    "node's element set is stable across visits",
                    max_steps, before - len(aggregated), below,
                    len(aggregated))
        if steps:
            logger.info("scroll-aggregate: %d clickable over %d down-swipes "
                        "(%d revealed below the fold)",
                        len(aggregated), steps, len(aggregated) - len(first_elements))
        return aggregated

    def _build_stitched_node(
        self, top_shot: bytes
    ) -> Optional[Tuple[List[VisualElement], bytes, Any]]:
        """Stitch the captured scroll frames into a full-page composite, perceive
        it (ONE VLM naming call when short; TILED into a few chunk calls when very
        tall — see below), and map every composite element back to its (scroll_step,
        in-viewport y) so it stays scroll-into-view + clickable.

        Returns ``(elements, composite_png, som_image)`` or ``None`` to fall back to
        the per-viewport path (no/too-few frames, decode/stitch/perception failure).
        Identity is NOT touched here — the node was already registered from
        ``top_shot``'s pHash/chrome-band; this only builds the node's IMAGE + element
        set.

        TALL-COMPOSITE TILING (the live-A/B regression fix). A VERY tall composite
        (settings home = 5 frames / ~5077px) gets DOWNSCALED by the VLM when named in
        one pass, dropping the small below-fold rows (~17 named vs the ~25+ real
        rows; composites <= ~3500px have recall EQUAL to per-viewport). So when the
        composite exceeds ``STITCH_VLM_MAX_H`` we TILE it into vertical chunks each
        <= the cap — split on FRAME boundaries so a chunk is a clean set of whole
        viewports, with a small ``STITCH_TILE_OVERLAP_PX`` overlap so a row on a seam
        is whole in at least one chunk — name EACH chunk at full resolution (no
        downscale loss), then MERGE the element sets, deduping the overlap-region
        duplicates by appearance pHash (the same ElementMatcher ``_scroll_aggregate``
        uses). A 5-frame page → ~3 chunk calls (vs 5+ per-viewport), names stay clean,
        and recall matches per-viewport. A composite <= the cap stays a SINGLE call.
        """
        frames = list(self._last_scroll_frames)
        offsets = list(self._last_scroll_offsets)
        # consume the buffer regardless of outcome
        self._last_scroll_frames = []
        self._last_scroll_offsets = []
        if len(frames) < 2:
            return None  # page fit in one viewport — per-viewport path is fine
        try:
            from . import visual_stitch as _vs
            res = _vs.stitch_frames(frames, element_offsets=offsets)
            if res is None:
                return None
            composite_png = _vs.encode_png(res.image)
        except Exception as e:
            logger.warning("stitch: composite build failed (%s); per-viewport "
                           "fallback", e)
            return None

        comp_h = res.image.shape[0]
        comp_w = res.image.shape[1]
        cap = int(getattr(self, "STITCH_VLM_MAX_H", STITCH_VLM_MAX_H))
        try:
            if comp_h <= cap:
                # SHORT composite: one naming call, recall already equals per-viewport.
                elements = self.perception.detect_and_name(composite_png)
                som_image = self.perception.last_som_image
                n_calls = 1
            else:
                # TALL composite: tile into <= cap chunks on frame boundaries, name
                # each, merge+dedup the seam overlap. composite element coords are
                # already in the FULL-PAGE space here (each chunk element is lifted
                # back to composite-y inside _perceive_tiled), so the mapping below
                # is identical to the single-call path.
                elements, som_image, n_calls = self._perceive_tiled(
                    res, composite_png, cap)
        except Exception as e:
            logger.warning("stitch: composite perception failed (%s); per-viewport "
                           "fallback", e)
            return None
        if not elements and comp_h > cap:
            # tiling produced nothing usable — don't register an empty node; let the
            # per-viewport path re-perceive instead.
            logger.warning("stitch: tiled perception yielded 0 elements; "
                           "per-viewport fallback")
            return None

        # Assign visual uids from the COMPOSITE now, while each element's bbox still
        # points at its true appearance on the full page. (Doing it later on the TOP
        # frame would hash the wrong pixels for below-the-fold elements, since their
        # viewport-y on the top frame shows different content.) The appearance-pHash
        # uid is identical whether cropped from the composite or the live viewport —
        # it is the same control's pixels — so it stays comparable to the
        # per-viewport path and stable across visits.
        try:
            assign_element_uids(composite_png, elements)
        except Exception as e:
            logger.debug("stitch: composite uid assignment failed (%s)", e)

        # Map each composite element's center back to a real (scroll_step, viewport
        # center) so the existing scroll_steps click path works unchanged, and crop
        # its relocation template from the frame that actually shows it.
        self._map_composite_elements_back(elements, res, frames, comp_h)
        logger.info("stitch: composite %dx%d from %d frames -> %d named elements "
                    "(%d naming VLM call%s for the whole page)",
                    comp_w, comp_h, len(frames), len(elements), n_calls,
                    "" if n_calls == 1 else "s")
        return elements, composite_png, som_image

    def _map_composite_elements_back(
        self, elements: List[VisualElement], res: Any,
        frames: List[bytes], comp_h: int,
    ) -> None:
        """Map each COMPOSITE-space element back to a real (scroll_step, in-viewport
        center) + viewport bbox + relocation template, in place.

        Shared by the single-call and the tiled paths — both hand elements whose
        ``center``/``bbox_xywh`` live in FULL-PAGE composite coordinates, so the
        y-map round-trip is identical regardless of how many VLM calls produced
        them."""
        for e in elements:
            cy = int(max(0, min(comp_h - 1, e.center[1])))
            frame_idx, in_y = res.composite_y_to_scroll(cy)
            frame_idx = int(max(0, min(len(frames) - 1, frame_idx)))
            # frame_idx is the capture-frame index; capture frame 0 = the settled
            # TOP frame (scroll_steps 0), frame k = after k small swipes. The click
            # path swipes `scroll_steps` times from the top, then re-perceives /
            # template-relocates — so scroll_steps == frame_idx.
            e.scroll_steps = frame_idx
            # x stays as-is (no horizontal scroll); y becomes the in-viewport y so
            # the stored center matches what the live scrolled frame shows.
            e.center = [int(e.center[0]), int(in_y)]
            # crop the template from the frame that shows this element, at its
            # in-viewport bbox (x unchanged, y shifted to the viewport).
            bx, by, bw, bh = e.bbox_xywh
            vp_bbox = [int(bx), int(in_y - bh // 2), int(bw), int(bh)]
            try:
                e._template = _reloc.save_template(frames[frame_idx], vp_bbox)
            except Exception:
                e._template = None
            # keep the composite bbox y in viewport space too, so downstream
            # geometry (uid occurrence ordering) reflects the live frame.
            e.bbox_xywh = vp_bbox

    # ── tall-composite tiling (VLM downscale-recall fix) ─────────────────────
    def _composite_chunk_bounds(
        self, res: Any, comp_h: int, cap: int,
    ) -> List[Tuple[int, int]]:
        """Vertical [y0, y1) chunk spans covering the whole composite, each <= ``cap``
        px, split on FRAME BOUNDARIES (``frame_top_in_composite``) so every chunk is a
        clean set of whole viewports, with a ``STITCH_TILE_OVERLAP_PX`` overlap before
        each non-first chunk so a row on a seam is whole in at least one chunk.

        Greedy: walk the frame-top boundaries and start a new chunk whenever adding
        the next frame would exceed the cap; a single frame taller than the cap (rare)
        becomes its own chunk (clamped). Always covers [0, comp_h)."""
        overlap = int(getattr(self, "STITCH_TILE_OVERLAP_PX", STITCH_TILE_OVERLAP_PX))
        # frame-top composite-y boundaries, plus the composite bottom as the final
        # boundary; de-duplicated + sorted + in-range so a clamped/duplicate frame_top
        # can't make a zero/negative span.
        tops = sorted({int(t) for t in (getattr(res, "frame_top_in_composite", None)
                                        or [0]) if 0 <= int(t) < comp_h})
        if not tops or tops[0] != 0:
            tops = [0] + tops
        boundaries = tops + [comp_h]

        chunks: List[Tuple[int, int]] = []
        seg_start = 0  # composite-y where the current chunk's content begins
        i = 1
        while i < len(boundaries):
            nxt = boundaries[i]
            if nxt - seg_start > cap and boundaries[i - 1] > seg_start:
                # adding this frame overflows the cap — close the chunk at the prior
                # boundary (a whole-viewport split).
                end = boundaries[i - 1]
                y0 = max(0, seg_start - overlap) if chunks else seg_start
                chunks.append((y0, end))
                seg_start = end
                continue  # re-test this same frame against the fresh chunk
            i += 1
        # close the final chunk (covers down to the composite bottom)
        y0 = max(0, seg_start - overlap) if chunks else seg_start
        if comp_h > seg_start:
            chunks.append((y0, comp_h))
        if not chunks:  # degenerate guard — one chunk covering everything
            chunks = [(0, comp_h)]
        return chunks

    def _perceive_tiled(
        self, res: Any, composite_png: bytes, cap: int,
    ) -> Tuple[List[VisualElement], Any, int]:
        """Name a too-tall composite by TILING it into <= ``cap`` chunks (split on
        frame boundaries, small seam overlap), naming each chunk at full resolution,
        and MERGING the element sets with appearance-pHash dedup of the seam overlap.

        Returns ``(elements_in_composite_coords, som_image, n_naming_calls)``. Every
        returned element's ``center``/``bbox_xywh`` is lifted back into FULL-PAGE
        composite coordinates (chunk-local y + chunk y0), so the caller maps them with
        the SAME y-map round-trip as the single-call path. ``som_image`` is the first
        chunk's SoM image (the node's top, the most useful single annotated view)."""
        from . import visual_stitch as _vs

        comp_img = res.image
        comp_h = comp_img.shape[0]
        bounds = self._composite_chunk_bounds(res, comp_h, cap)

        merged: List[VisualElement] = []
        matcher = ElementMatcher()  # appearance-pHash dedup across the seams
        som_image = None
        n_calls = 0
        for ci, (y0, y1) in enumerate(bounds):
            chunk_arr = comp_img[y0:y1, :, :]
            try:
                chunk_png = _vs.encode_png(chunk_arr)
            except Exception as e:
                logger.debug("stitch tile: chunk %d encode failed (%s); skipping",
                             ci, e)
                continue
            try:
                chunk_els = self.perception.detect_and_name(chunk_png)
            except Exception as e:
                logger.debug("stitch tile: chunk %d perception failed (%s); skipping",
                             ci, e)
                continue
            n_calls += 1
            if som_image is None:
                som_image = self.perception.last_som_image
            for e in chunk_els:
                # lift chunk-local coords -> full-page composite coords
                e.center = [int(e.center[0]), int(e.center[1] + y0)]
                bx, by, bw, bh = e.bbox_xywh
                e.bbox_xywh = [int(bx), int(by + y0), int(bw), int(bh)]
                # dedup the seam: an element in the overlap region appears in BOTH
                # this chunk and the previous one. Match its appearance (cropped from
                # the COMPOSITE — same pixels in both chunks) against everything kept
                # so far; keep only genuinely-new controls.
                try:
                    _uid, is_new = matcher.match_or_add(composite_png, e.bbox_xywh)
                except Exception:
                    is_new = True  # on hash failure, don't drop a real element
                if is_new:
                    merged.append(e)
        logger.info("stitch tile: composite %dpx > cap %dpx -> %d chunk(s) "
                    "%s, %d naming call(s) -> %d merged elements (seam dups deduped)",
                    comp_h, cap, len(bounds), [list(b) for b in bounds],
                    n_calls, len(merged))
        return merged, som_image, n_calls

    def _detect_boxes_only(self, shot: bytes) -> List[VisualElement]:
        """YOLO(+OCR) detection with NO VLM naming — geometry-only VisualElements.

        Used by the stitch-mode scroll capture: per-viewport NAMING is the VLM cost
        the stitcher removes (the page is named once on the composite), but the
        capture loop still needs per-frame boxes to dedup new content, record
        scroll_steps, and measure the element-anchored offset — none of which need a
        name. Returns lightweight elements carrying only ``bbox_xywh`` + ``center``
        (name/category empty); on any failure returns ``[]`` so the loop falls back
        to pHash-settle termination."""
        from .visual_perception import _xyxy_ratio_to_xywh_px, _to_pil
        try:
            image = _to_pil(shot)
            w, h = image.size
            dets = self.perception.detect(image)
        except Exception as e:
            logger.debug("stitch capture: YOLO-only detect failed (%s)", e)
            return []
        out: List[VisualElement] = []
        for i, d in enumerate(dets):
            try:
                xywh, center = _xyxy_ratio_to_xywh_px(d["bbox"], w, h)
            except Exception:
                continue
            out.append(VisualElement(
                id=i, name="", bbox_xywh=xywh, center=center,
                el_type="icon", interactive=True,
                score=round(float(d.get("_score", 0.0)), 4), source="yolo"))
        return out

    @staticmethod
    def _element_anchored_offset(
        prev_shot: bytes, prev_elems: List[VisualElement],
        cur_shot: bytes, cur_elems: List[VisualElement],
    ) -> Optional[float]:
        """Content shift (px the content moved UP) from ``prev`` to ``cur``,
        measured from the y-positions of elements common to both frames.

        For the stitcher's element-anchored fallback (flat low-texture lists where
        pixel correlation is ambiguous): the SAME control appears in both viewports
        at a higher y in ``cur`` (content scrolled up), so ``prev_y - cur_y`` is the
        shift. We match each ``cur`` element to the visually-nearest ``prev``
        element (normalised-appearance pHash, the engine's own ElementMatcher
        distance) and take the MEDIAN delta over confident matches — the median is
        robust to a stray mis-match and to a row that genuinely left/entered the
        viewport. Returns ``None`` when too few elements match to trust a value
        (the stitcher then falls back to its pixel estimate)."""
        if not prev_elems or not cur_elems:
            return None
        try:
            from .visual_state import _normalized_region_phash, ELEMENT_MATCH_DISTANCE
            import imagehash
            from PIL import Image
            import io as _io

            prev_img = Image.open(_io.BytesIO(prev_shot)).convert("RGB")
            cur_img = Image.open(_io.BytesIO(cur_shot)).convert("RGB")
        except Exception:
            return None

        # precompute prev-frame appearance hashes + centers once
        prev_hashes = []
        for e in prev_elems:
            try:
                ph = imagehash.hex_to_hash(_normalized_region_phash(prev_img, e.bbox_xywh))
                prev_hashes.append((ph, float(e.center[1])))
            except Exception:
                continue
        if not prev_hashes:
            return None

        deltas: List[float] = []
        for e in cur_elems:
            try:
                cph = imagehash.hex_to_hash(_normalized_region_phash(cur_img, e.bbox_xywh))
            except Exception:
                continue
            best_d, best_prev_y = 1 << 30, None
            for ph, py in prev_hashes:
                d = cph - ph
                if d < best_d:
                    best_d, best_prev_y = d, py
            if best_prev_y is not None and best_d <= ELEMENT_MATCH_DISTANCE:
                # content moved up => element y decreased => prev_y - cur_y > 0
                deltas.append(best_prev_y - float(e.center[1]))

        # need at least a couple of agreeing anchors to trust the median
        if len(deltas) < 2:
            return None
        deltas.sort()
        mid = len(deltas) // 2
        median = (deltas[mid] if len(deltas) % 2 == 1
                  else 0.5 * (deltas[mid - 1] + deltas[mid]))
        return float(median) if median > 0 else None

    def _scroll_back_to_top(self, top_view, down_steps: int) -> None:
        """Swipe up until the live frame matches the registered top frame.

        Verifies the restore by pHash-comparing each frame against ``top_view``
        (the frame the node was registered from) instead of trusting a fixed
        up-swipe count — down- and up-swipe travel differently, so a blind
        ``down_steps`` up-swipes routinely leaves the page mid-list, desyncing
        every stored element center from the live page (root cause #1). Budget is
        generous (down_steps + 3) but bounded so a non-scrollable/jittery page
        can't hang. Best-effort: stops on any error."""
        budget = max(0, down_steps) + 3
        for _ in range(budget):
            try:
                obs = self.env.step(_scroll_action("up"), pause=1.0)
            except Exception:
                return
            shot = obs.get("screenshot")
            if not shot:
                return
            try:
                view = self._frame_phash(shot)
            except Exception:
                return
            if (view - top_view) <= VIEW_STABLE_DISTANCE:
                return  # back at the registered top view
        logger.debug("scroll-aggregate: could not confirm restore-to-top within "
                     "%d up-swipes; element centers may be slightly off", budget)

    def _scroll_to_steps(self, target_steps: int) -> Optional[Dict[str, Any]]:
        """Swipe down ``target_steps`` times from the top to bring a below-the-
        fold element back into view before clicking it. Returns the obs after
        scrolling, whose live screenshot the caller re-perceives to get a FRESH
        center for the target element (the stored center was captured at this
        element's original scroll offset, which the live page may not exactly
        reproduce — root cause #1)."""
        obs = None
        for _ in range(max(0, target_steps)):
            try:
                obs = self.env.step(_scroll_action("down"), pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-to-steps failed: %s", ex)
                break
        return obs

    def _scroll_locate(self, elem: VisualElement
                       ) -> Tuple[Optional[Dict[str, Any]], Optional[List[int]], int]:
        """Closed-loop scroll-down to bring a below-the-fold ``elem`` into view,
        stopping the INSTANT its template matches the live frame.

        Replaces the open-loop "swipe a FIXED ``scroll_steps`` times then trust
        the stored center" (root cause #1): a swipe is not a fixed number of rows
        (fling momentum is non-deterministic), so N swipes land at a different
        offset each time and overshoot — scrolling the target past the top of the
        viewport. Here we re-match the element's saved appearance after EVERY
        swipe and stop the moment it appears (earliest = safely inside the
        viewport, never overshot), returning the matched LIVE center so the click
        lands on the element wherever it currently is.

        Returns ``(obs, center, n_swipes)``; ``center`` is None if the template
        never matched within budget (caller falls back to re-perception).
        """
        tmpl = getattr(elem, "_template", None)
        # generous budget around the recorded depth; +2 absorbs fling variance
        budget = max(1, int(getattr(elem, "scroll_steps", 0))) + 2
        obs = None
        for i in range(budget):
            try:
                obs = self.env.step(_scroll_action("down"), pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-locate swipe failed (%s); stopping", ex)
                break
            shot = obs.get("screenshot") if isinstance(obs, dict) else None
            if tmpl is None or not shot:
                continue
            hit = _reloc.relocate(tmpl, shot)
            if hit is not None:
                logger.info("scroll-locate '%s' found after %d swipe(s) @%s "
                            "(score %.2f)", elem.name, i + 1, (hit[0], hit[1]), hit[2])
                return obs, [int(hit[0]), int(hit[1])], i + 1
        return obs, None, budget

    def _live_center_for(self, elem: VisualElement,
                         obs: Optional[Dict[str, Any]]) -> Optional[List[int]]:
        """Return the live center of ``elem`` on the CURRENT frame, or None.

        Fast path: template-match the element's saved appearance into the live
        screenshot (~80ms). Fallback: re-perceive the whole frame (slow YOLO+VLM)
        and match by appearance. Used after scrolling a below-the-fold element
        into view: clicking a stored center captured at a different scroll offset
        lands on the wrong row (root cause #1). Best-effort — on any failure the
        caller falls back to the stored center."""
        shot = obs.get("screenshot") if isinstance(obs, dict) else None
        if not shot:
            return None
        # fast template-match path
        tmpl = getattr(elem, "_template", None)
        if tmpl is not None:
            hit = _reloc.relocate(tmpl, shot)
            if hit is not None:
                return [int(hit[0]), int(hit[1])]
        # slow re-perception fallback
        try:
            live = self.perception.detect_and_name(shot)
        except Exception as ex:
            logger.debug("live re-perception failed (%s); using stored center", ex)
            return None
        if not live:
            return None
        matcher = ElementMatcher()
        target_uid, _ = matcher.match_or_add(shot, elem.bbox_xywh)
        # feed live elements through the same matcher; the one whose appearance
        # matches the target (is_new==False against the seeded target) is it.
        best = None
        for le in live:
            _uid, is_new = matcher.match_or_add(shot, le.bbox_xywh)
            if not is_new:
                best = le
                break
        if best is None:
            return None
        return [int(best.center[0]), int(best.center[1])]

    # ── bottom-tab x-targeting ─────────────────────────────────────────────
    # A bottom tab-bar (clock: Alarm/Clock/Timer/Stopwatch; dialer/contacts/
    # messaging: Recents/Contacts/...) is a row of >=2 elements in the bottom
    # band, roughly evenly spaced. YOLO/OCR box centers drift horizontally so a
    # raw-center tap lands on the wrong tab (reviewer #5: clock's Alarm tab
    # missed). We re-derive the tap x from the bar's evenly-divided SEGMENT
    # centers, which are far more stable than per-icon box centers.
    TABBAR_BAND_FRAC = 0.86      # elements below this y-fraction are tab-bar candidates
    TABBAR_ROW_TOL_FRAC = 0.06   # candidates within this y-spread are one row

    def _tabbar_center(self, elem: "VisualElement", state_id: str,
                       screen_wh: Tuple[int, int]) -> Optional[List[int]]:
        """If ``elem`` sits in a bottom tab-bar row, return the segment-center
        tap point [cx, cy] for its column; else None (caller keeps the raw
        center). General: works for any app whose bottom bar is a horizontal row
        of >=2 evenly-spread items — derives nothing app-specific."""
        data = self._state_data.get(state_id)
        if not data:
            return None
        w, h = screen_wh
        band_y = self.TABBAR_BAND_FRAC * h
        row_tol = self.TABBAR_ROW_TOL_FRAC * h
        ey = elem.center[1]
        if ey < band_y:
            return None
        # collect the row of bottom-band elements at ~the same y as elem
        row = [e for e in data["elements"]
               if e.center[1] >= band_y and abs(e.center[1] - ey) <= row_tol]
        # need a genuine multi-tab bar; dedup near-identical x to avoid double-boxes
        xs = sorted({round(e.center[0]) for e in row})
        if len(xs) < 2:
            return None
        # evenly divide the screen width into len(xs) segments; snap elem to the
        # segment whose center is nearest its raw x.
        n = len(xs)
        seg_centers = [int(w * (i + 0.5) / n) for i in range(n)]
        rank = xs.index(round(elem.center[0]))
        cx = seg_centers[rank]
        cy = int(sum(e.center[1] for e in row) / len(row))  # row's mean y, steadier
        if abs(cx - elem.center[0]) > w * 0.18:
            # snap moved the tap too far — distrust the row hypothesis, keep raw.
            return None
        return [cx, cy]

    # Max consecutive relaunches before we give up guarding (avoid an infinite
    # relaunch loop if the app simply won't stay up).
    MAX_RELAUNCH_ATTEMPTS = 3

    def _ensure_on_app(
        self, obs: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool, bool]:
        """Guarantee ``obs`` is a screen INSIDE the target app.

        If the focus guard reports we left the app (launcher/home, recents,
        power menu, crash dialog, a different app), relaunch the target app and
        re-observe — up to ``MAX_RELAUNCH_ATTEMPTS`` times — so off-app screens
        are never handed to ``_register`` (and thus never become nodes).

        Returns ``(obs, relaunched, on_app)``:
          * ``relaunched`` — True iff at least one relaunch happened, in which
            case the obs is the app ROOT (callers should treat its path as
            empty, not the click that led off-app).
          * ``on_app`` — True iff the FINAL obs is judged inside the target app.
            This is the critical signal: when relaunch cannot recover (app
            crashed for good, app not installed, unrecoverable off-app state)
            we exhaust attempts and return ``on_app=False`` so callers can
            REFUSE to register the off-app screen (fail-CLOSED, no junk node)
            and abort the run instead of looping forever.

        On guard-disabled / no relaunch_fn the obs is returned unchanged with
        ``on_app=True`` (we can't tell / can't recover, so don't block).
        """
        if self.focus_guard is None or self.relaunch_fn is None:
            return obs, False, True
        shot = obs.get("screenshot")
        if not shot:
            # No screenshot to judge — treat as off-app so we don't register a
            # blank/garbage node, but we have nothing to relaunch from here.
            return obs, False, False
        on_app = self.focus_guard.on_app(shot)
        # Cheap dismiss first: an OS permission dialog or a GMS/Google sign-in
        # overlay popped ON TOP of the target app is usually closed by a single
        # BACK, leaving us right where we were — far cheaper than a kill+relaunch
        # that throws away our position. Try BACK once and re-judge; only fall
        # back to relaunch if that didn't return us on-app. (reviewer #3)
        if not on_app:
            try:
                # 'back' is Android-only; desktop has no 'back' key (pyautogui raises)
                # — use Escape there to dismiss the topmost overlay/dialog.
                _dismiss_key = "back" if getattr(self, "_is_touch", True) else "esc"
                obs = self.env.step(
                    {"action_type": "PRESS", "parameters": {"key": _dismiss_key}},
                    pause=DEFAULT_PAUSE)
                shot = obs.get("screenshot")
                if shot and self.focus_guard.on_app(shot):
                    logger.info("focus guard: BACK dismissed an off-app overlay "
                                "(OS/GMS dialog) — stayed in '%s'", self.app_name)
                    on_app = True
            except Exception as e:
                logger.debug("focus guard: BACK-dismiss failed (%s)", e)
        attempts = 0
        relaunched = False
        while attempts < self.MAX_RELAUNCH_ATTEMPTS and not on_app:
            attempts += 1
            self._relaunch_attempts += 1
            logger.warning("focus guard: off-app detected, relaunching '%s' "
                           "(attempt %d)", self.app_name, attempts)
            try:
                obs = self.relaunch_fn()
            except Exception as e:
                logger.warning("focus guard: relaunch failed: %s", e)
                return obs, relaunched, False
            relaunched = True
            shot = obs.get("screenshot")
            if not shot:
                return obs, relaunched, False
            on_app = self.focus_guard.on_app(shot)
        if not on_app:
            logger.warning("focus guard: still OFF-APP after %d relaunch attempts "
                           "for '%s' — refusing to register off-app screen",
                           attempts, self.app_name)
        return obs, relaunched, on_app

    # chrome / status-bar names that carry no page-specific function (so they are
    # left OUT of a node's function descriptor — every page has them).
    _DESCRIPTOR_CHROME = ("back", "返回", "close", "关闭", "more options", "cancel",
                          "dismiss", "navigate up", "go back", "上一步")

    def _node_descriptor(self, state_id: str) -> Optional[Dict[str, Any]]:
        """Title + page-specific function names for an already-registered node,
        used as TEXT context for the identity judge so it weighs FUNCTION over
        pixel appearance. None when the node has no stored elements (e.g. a
        relaunch-reconnect root) -> the judge falls back to image-only."""
        data = self._state_data.get(state_id)
        if not data:
            return None
        seen: set = set()
        funcs: List[str] = []
        title_cands: List[Tuple[int, str]] = []
        for e in (data.get("elements") or []):
            nm = " ".join(str(getattr(e, "name", "") or "").split())
            low = nm.lower()
            if low.endswith(" icon"):
                nm, low = nm[:-5].strip(), low[:-5].strip()
            if not low or low in self._DESCRIPTOR_CHROME:
                continue
            # drop status-bar clock/battery noise (e.g. '2:13', '100%', '4.15')
            if low.replace(":", "").replace(".", "").replace("%", "").isdigit():
                continue
            if low not in seen:
                seen.add(low)
                funcs.append(nm)
            c = getattr(e, "center", None) or [0, 0]
            cy = c[1] if len(c) > 1 else 0
            if 80 < cy < 480:
                title_cands.append((cy, nm))
        if not funcs:
            return None
        title = min(title_cands)[1] if title_cands else funcs[0]
        return {"title": title, "functions": funcs[:24]}

    def _register(self, obs: Dict[str, Any], path: List[Dict[str, Any]],
                  replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None
                  ) -> Tuple[str, bool]:
        """Register the current screenshot as a state; persist artifacts if new.

        ``replay_hints`` (priority-3) is a list parallel to ``path``: for each
        CLICK action a ``{"template", "post_shot", "scroll_steps"}`` dict (None
        for SCROLL/PRESS) so a later closed-loop hard-reset replay can relocate
        each step and same-page-gate it. Stored alongside the path.
        """
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        shot = obs["screenshot"]
        # Use a throwaway temp file for the SSIM comparison so we don't litter
        # the screenshots dir before the stable state_id is known.
        tmp_path = self._screenshot_to_tmp(shot)

        def _judge(cand_sid: str, cand_path: str, cur_bytes: bytes) -> bool:
            # VLM page-identity: same functional page despite data differences?
            # Pass the CANDIDATE node's stored function descriptor (title + function
            # set) as TEXT context so the judge weighs FUNCTION over pixels — the fix
            # for look-alike siblings (pixel-near/function-far -> don't false-merge)
            # and scroll/data splits (function-near/pixel-far -> do merge) that
            # pixels alone decide wrongly. None -> judge falls back to image-only.
            try:
                with open(cand_path, "rb") as f:
                    cand_bytes = f.read()
            except OSError:
                return False
            return self.page_judge.same_page(
                cand_bytes, cur_bytes, cand_meta=self._node_descriptor(cand_sid))

        # Ground the arrival frame for BUTTON-SET identity: a mid-scroll revisit
        # hashes differently from the registered top frame, but its buttons are a
        # subset of the page's full set, so register() can re-identify it (no new
        # node). Cheap on a pHash-matchable frame (perception reuse-hook returns
        # cached elements for free); only a genuinely-unseen frame pays a VLM call.
        arrival_els = None
        arrival_names = None
        if getattr(self.perception, "use_vlm_grounding", False):
            try:
                arrival_els = self.perception.detect_and_name(shot)
                arrival_names = [e.name for e in arrival_els]
            except Exception as e:
                logger.debug("arrival grounding for button-id failed (%s)", e)
        try:
            state_id, is_new = self.registry.register(
                shot, tmp_path, judge=_judge, button_names=arrival_names)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        real_path = self.writer.save_screenshot(state_id, shot)
        # Re-point the registry at the stable on-disk path for future SSIM checks.
        self.registry._states[state_id] = (
            self.registry._states[state_id][0], real_path
        )

        fingerprint = StateGraph.compute_visual_fingerprint(shot)
        if is_new:
            # node_image: bytes saved as the node's canonical screenshot (top frame
            # by default; the full-page COMPOSITE when stitching succeeds).
            node_image = shot
            stitched = None
            if self._stitch_node_image and self._scroll_aggregate_enabled:
                # STITCH PATH. Capture the scroll frames WITHOUT per-viewport naming
                # (seed the aggregate with YOLO-only top boxes — the page is named
                # once on the composite), then build the full-page node from them.
                seed = self._detect_boxes_only(shot)
                self._scroll_aggregate(obs, seed)  # fills the frame/offset buffers
                stitched = self._build_stitched_node(shot)
            if stitched is not None:
                elements, node_image, som_for_writer = stitched
                node_local = list(self.perception.last_node_local_functions)
            else:
                # PER-VIEWPORT PATH (flag off, or stitch fell back). Identical to the
                # prior behaviour: name the top viewport, then scroll-aggregate the
                # below-the-fold rows with per-viewport naming. Reuse the arrival
                # grounding (already computed for button-id) to avoid a 2nd call.
                elements = (arrival_els if arrival_els is not None
                            else self.perception.detect_and_name(shot))
                node_local = list(self.perception.last_node_local_functions)
                # In-node scroll-aggregate: reveal below-the-fold clickable rows so
                # long-list pages (settings/clock/contacts) are explored in full,
                # not just their top viewport. Off for desktop / non-scrollable pages.
                if self._scroll_aggregate_enabled:
                    elements = self._scroll_aggregate(obs, elements)
                som_for_writer = self.perception.last_som_image
            # Re-number so every element in THIS node carries a unique, contiguous
            # id. detect_and_name numbers each frame 0..N independently, so the
            # scroll-aggregate above CONCATENATES several 0..N runs -> duplicate
            # ids within one node (contacts home had ids 2/5/11 twice). Those
            # collisions corrupt any id->element map (the ExplorerAgent's, the
            # graph edge's element_id) and were the source of the mis-clicks. One
            # node, one id space — assigned once the full element set is known.
            self._renumber_unique(elements)
            # Record this node's full button universe — doubles as the coverage
            # ledger (every meaningful button to be clicked) AND the button-set
            # identity index (so a future mid-scroll viewport re-identifies here).
            self.registry.set_buttons(state_id, [el.name for el in elements])
            # Assign visual uids from the TOP frame for the PER-VIEWPORT path (the
            # registered, identity frame). The STITCH path already assigned uids from
            # the composite (where each element's true appearance lives) inside
            # _build_stitched_node — re-hashing here on the top frame would corrupt
            # below-the-fold uids (their viewport-y shows different content on the
            # top frame), so it is skipped there.
            if stitched is None:
                assign_element_uids(shot, elements)
            # Ensure every element carries a relocation template (the non-scroll /
            # desktop path skips _scroll_aggregate, and a few crops may have been
            # rejected as unreliable -> leave None -> VLM fallback). In the stitch
            # path the template was already cropped from the right scroll frame.
            for e in elements:
                if getattr(e, "_template", None) is None:
                    e._template = _reloc.save_template(shot, e.bbox_xywh)
            self._state_data[state_id] = {
                "elements": elements, "path": list(path),
                "replay_hints": list(replay_hints) if replay_hints else []}
            elem_dicts = [e.to_dict() for e in elements]
            # When stitching produced a full-page composite, make IT the node's
            # canonical image for the GRAPH + node artifact. CRITICAL for identity:
            # the registry's SSIM path (``screenshots/<id>.png`` == ``real_path``)
            # stays the TOP frame — a re-visit registers from its top frame, so SSIM
            # must compare against a top frame, NOT the tall composite (which would
            # SSIM-mismatch and re-introduce scroll-splits). So we write the
            # composite to a SEPARATE file and only point the graph/node artifact at
            # it; the registry tuple is left untouched (top-frame pHash + top-frame
            # path). Identity therefore remains the tolerant element-set/chrome-band
            # path, never the composite pixels.
            graph_shot_path = real_path
            if node_image is not shot:
                graph_shot_path = self.writer.save_fullpage(state_id, node_image)
            self.graph.add_state(
                state_id=state_id, elements=elem_dicts, screenshot_path=graph_shot_path,
                app_name=self.app_name, action_path_from_root=list(path),
                state_type="visual", visual_fingerprint=fingerprint,
            )
            self.writer.save_node(
                state_id=state_id, screenshot_bytes=node_image, elements=elem_dicts,
                visual_fingerprint=fingerprint, som_image=som_for_writer,
                action_path_from_root=list(path), node_local_functions=node_local,
            )
            self._bfs_queue.append(state_id)
            logger.info("registered NEW visual state %s (%d clickable, %d node-local)",
                        state_id, len(elements), len(node_local))
        else:
            self.graph.add_state(
                state_id=state_id, elements=[], screenshot_path=real_path,
                app_name=self.app_name, state_type="visual", visual_fingerprint=fingerprint,
            )
        return state_id, is_new

    def _register_landed(
        self, obs: Dict[str, Any], parent_id: Optional[str] = None,
        parent_action: Optional[Dict[str, Any]] = None,
        parent_label: str = "",
    ) -> Tuple[str, List[Dict[str, Any]], List[Optional[Dict[str, Any]]]]:
        """Register the screen we LANDED ON after a relaunch, preserving graph
        connectivity (priority-5).

        The old code registered the re-landed page with an EMPTY path and dropped
        the edge, so the Settings graph fragmented into 4 indegree-0 roots —
        whole functional subtrees (System, Network&internet/Hotspot/VPN/SIMs,
        ...) with no incoming edge, unusable for the capability-graph goal.

        Instead:
          * if the re-landed frame re-registers to an EXISTING state_id, adopt
            that state's STORED ``action_path_from_root`` (its true path) instead
            of ``[]`` — so descendant edges built from here are not orphaned; and
          * if a ``parent_id``/``parent_action`` was the in-flight click that
            triggered the relaunch, record that parent→landed edge so the
            transition that DID happen is preserved.

        Returns ``(state_id, path, replay_hints)`` to resume from.
        """
        landed_id, is_new = self._register(obs, [])
        # adopt the stored path of an existing node (don't clobber to empty)
        data = self._state_data.get(landed_id, {})
        path = list(data.get("path", []))
        hints = list(data.get("replay_hints", []))
        if is_new and not path:
            # genuinely new root-after-relaunch: stored path is [] (correct).
            pass
        # reconnect the in-flight edge that actually occurred, if any, so we never
        # silently drop a real parent→child transition.
        if (parent_id is not None and parent_action is not None
                and parent_id in self.graph.graph and landed_id in self.graph.graph
                and not self.graph.graph.has_edge(parent_id, landed_id)):
            self.graph.add_transition(
                src=parent_id, dst=landed_id, action=parent_action,
                element_id="", element_label=parent_label,
                semantic_description=parent_label or "(relaunch-reconnect)",
            )
            logger.info("relaunch: reconnected edge %s -> %s (preserved in-flight "
                        "transition)", parent_id, landed_id)
        return landed_id, path, hints

    def _unvisited_candidates(self, state_id: str) -> List[VisualElement]:
        """All still-explorable elements on a state (unvisited, non-dangerous) —
        the pool the ExplorerAgent picks from. Also drops elements whose function
        the cross-page memory already explored.

        VLM-first clickability (standing directive): a genuinely-DETECTED box is
        NOT pruned here just because its ``interactive`` flag is False. That flag
        is set from a shaky OCR/VLM guess that drifts on dense screens, and it was
        wrongly Falsing real bottom-nav tab-bar items (contacts: 'Fix & manage',
        'Phone contacts' got interactive=False → never enqueued → the deep
        Settings page behind 'Fix & manage' was never reached, coverage 15→4). We
        let the ExplorerAgent — which looks at the screenshot — decide what is
        worth clicking, rather than trusting that flag. Noise is still filtered by
        the generic/blank-name and dangerous checks below; this only stops the
        OCR flag alone from amputating a detected, named control."""
        data = self._state_data.get(state_id)
        if not data:
            return []
        out: List[VisualElement] = []
        # Dynamically-detected SHARED buttons: a sidebar / tab bar that recurs
        # across many nodes (desktop Settings' Network/Bluetooth/Sound on EVERY
        # panel). Treated like chrome below — explored once globally, matched by
        # NAME (stable) rather than the appearance hash (which drifts with the
        # selected/highlighted state and would re-explore the sidebar per panel).
        shared = (self.registry.common_buttons()
                  if hasattr(self.registry, "common_buttons") else frozenset())
        for e in data["elements"]:
            if e.visited or e.uid in self._visited_uids:
                continue
            if e.is_dangerous():
                e.visited = True
                continue
            # (root cause #3) The cross-page name-dedup must NOT collapse whole
            # pages: Settings emits many generic/duplicate names ('Settings',
            # 'Back', '', 'icon', '1') and a single global hit would prune every
            # same-named row on every other page. So:
            #   * generic/blank names never carry a function -> drop from the pool
            #     entirely (also keeps them out of the global set when clicked);
            #   * the GLOBAL is_explored check applies only to genuine chrome
            #     controls (Back/Home/Close) — for those, exploring once anywhere
            #     legitimately covers all pages;
            #   * ordinary list rows use PER-(state,name) dedup, so a row explored
            #     on page A never amputates the same-named row on page B.
            if self._is_generic_name(e.name):
                e.visited = True
                continue
            if self._is_chrome_name(e.name) or \
                    " ".join((e.name or "").lower().split()) in shared:
                # chrome (Back/Home/Close) OR a shared sidebar/tab entry: exploring
                # it once ANYWHERE covers all pages -> GLOBAL name dedup.
                if self.mem.is_explored(e.name):
                    e.visited = True
                    continue
            elif self.mem.is_explored_in_state(state_id, e.name):
                e.visited = True
                continue
            out.append(e)
        # Homogeneous-list collapse: items the VLM tagged with the SAME ``group``
        # (multiple alarms / contacts / songs — same kind, only the data differs)
        # are explored through ONE representative; the rest are marked visited so a
        # long list does not burn one click per row (they lead to the same kind of
        # detail page, which the state-identity judge merges anyway). The full set
        # still lives in the node's elements (capability inventory knows the list
        # exists); we just don't enqueue every row.
        if any((e.group or "").strip() for e in out):
            seen_groups: set[str] = set()
            collapsed: List[VisualElement] = []
            for e in out:
                g = (getattr(e, "group", "") or "").strip()
                if g and g in seen_groups:
                    e.visited = True
                    continue
                if g:
                    seen_groups.add(g)
                collapsed.append(e)
            return collapsed
        return out

    def _is_shared_button(self, name: str) -> bool:
        """A name the registry detected as a SHARED button — recurring across many
        nodes (a desktop Settings sidebar entry, a persistent tab bar). Explored
        once globally; matched by NAME (stable across the selected/highlighted
        state, unlike the appearance hash)."""
        n = " ".join((name or "").lower().split())
        return bool(n) and hasattr(self.registry, "common_buttons") \
            and n in self.registry.common_buttons()

    @staticmethod
    def _is_generic_name(name: str) -> bool:
        return (name or "").strip().lower() in _GENERIC_NAMES

    @staticmethod
    def _is_chrome_name(name: str) -> bool:
        low = (name or "").strip().lower()
        return bool(low) and any(c in low for c in _CHROME_NAMES)

    def _next_unvisited(self, state_id: str) -> Optional[VisualElement]:
        cands = self._unvisited_candidates(state_id)
        return cands[0] if cands else None

    @staticmethod
    def _edge_label(elem: VisualElement, reason: str) -> str:
        """The label to record on the edge for ``elem`` (root cause #2).

        Perception names drift on dense screenshots, so a generic/blank name is
        untrustworthy — prefer the ExplorerAgent's chosen-row description (the
        ``reason`` from the VLM that looked at the real screenshot) in that case.
        When the perception name is a concrete, non-generic label we keep it (it
        is the most specific) but append the explorer's description when they
        disagree, so the edge always carries the real target. General: keys only
        off name genericness, nothing app-specific."""
        name = (elem.name or "").strip()
        reason = (reason or "").strip()
        if not name or name.lower() in _GENERIC_NAMES:
            return reason or name or "(unnamed)"
        return name

    def _maybe_save(self) -> None:
        if self._action_count % GRAPH_SAVE_INTERVAL == 0:
            self.graph.save(self.graph_save_path)

    # ── main loop ────────────────────────────────────────────────────────
    # If we land off-app this many times in a row (relaunch never recovers),
    # the target app is unlaunchable here (crashed for good / not installed) —
    # abort instead of looping forever registering / refusing junk screens.
    MAX_CONSECUTIVE_OFF_APP = 3

    # Stop the whole run after this many TOTAL failed backtracks. Each failure
    # already evicts its node, so the BFS does advance, but a device whose app
    # won't relaunch produces an unbounded run of slow failures (contacts: 56
    # fails / ~60min, no graph written). Past this many we conclude the frontier
    # is unreachable here and end cleanly with whatever was collected.
    MAX_BACKTRACK_FAILS = 12

    def run(self, initial_obs: Dict[str, Any]) -> "Any":
        path: List[Dict[str, Any]] = []
        initial_obs, _, on_app = self._ensure_on_app(initial_obs)
        if not on_app:
            logger.error(
                "could not reach target app '%s' on startup (off-app after "
                "relaunch attempts) — aborting before registering any junk node",
                self.app_name)
            self.graph.save(self.graph_save_path)
            return self.graph
        if self._settle_enabled:
            initial_obs = self._settle(initial_obs)
        current_id, _ = self._register(initial_obs, path)
        current_path = list(self._state_data[current_id]["path"])
        current_hints: List[Optional[Dict[str, Any]]] = list(
            self._state_data[current_id].get("replay_hints", []))
        current_obs = initial_obs
        off_app_streak = 0

        while self._action_count < self.max_actions:
            if off_app_streak >= self.MAX_CONSECUTIVE_OFF_APP:
                logger.error(
                    "off-app %d times in a row for '%s' — app appears "
                    "unlaunchable here; stopping traversal",
                    off_app_streak, self.app_name)
                break
            if self.graph.graph.number_of_nodes() >= self.max_states and not self._next_unvisited(current_id):
                logger.info("reached max_states with current state exhausted; stopping")
                break

            # Thrash guard: reset the no-progress counter whenever the graph grew.
            ncount = self.graph.graph.number_of_nodes()
            if ncount > self._last_node_count:
                self._last_node_count = ncount
                self._moves_without_new = 0

            candidates = self._unvisited_candidates(current_id)
            if not candidates:
                # current state exhausted -> dequeue next state with work
                nxt = self._dequeue_with_work()
                if nxt is None:
                    logger.info("BFS frontier empty; traversal complete")
                    break
                # Each dequeue+backtrack is one frontier MOVE. If the graph hasn't
                # grown for too many consecutive moves, the frontier is spinning on
                # already-known pages (slow relaunches, no new coverage) — stop
                # before it burns the wall clock (the 1546-hard-reset thrash).
                self._moves_without_new += 1
                if self._moves_without_new > self.MAX_MOVES_WITHOUT_NEW:
                    logger.error(
                        "no new node in %d consecutive frontier moves for '%s' — "
                        "frontier unproductive (thrash guard); ending cleanly with "
                        "%d states collected",
                        self._moves_without_new, self.app_name,
                        self.graph.graph.number_of_nodes())
                    self.graph.save(self.graph_save_path)
                    break
                target_path = self._state_data[nxt]["path"]
                target_hints = self._state_data[nxt].get("replay_hints") or None
                tgt_shot = self.registry.known_path(nxt)
                # Pass the engine's LIVE obs (not None): the cheap-ancestor tier
                # BACKs the divergent suffix from where we ACTUALLY are, and Tier 0
                # short-circuits when we are already at the target. Passing None
                # forced both to press BACK blindly from an unknown frame.
                ok, obs = self.backtracker.backtrack_to(
                    nxt, tgt_shot, target_path, current_obs=current_obs,
                    replay_hints=target_hints,
                    current_path=current_path, current_replay_hints=current_hints)
                if not ok or obs is None:
                    self._backtrack_fail_count += 1
                    logger.warning("backtrack to %s failed (%d/%d); marking "
                                   "unreachable", nxt, self._backtrack_fail_count,
                                   self.MAX_BACKTRACK_FAILS)
                    self.graph.mark_unreachable(nxt)
                    # Evict the failed node from the frontier. Otherwise
                    # _dequeue_with_work() (which only PEEKS the tail) keeps
                    # re-returning the same unreachable node forever, burning the
                    # whole budget on one node and never advancing.
                    if self._bfs_queue and self._bfs_queue[-1] == nxt:
                        self._bfs_queue.pop()
                    else:
                        try:
                            self._bfs_queue.remove(nxt)
                        except ValueError:
                            pass
                    # Flush the graph so a stuck device still produces partial
                    # results (the contacts run wrote nothing because save only
                    # fires on action increments / clean end, and a backtrack loop
                    # increments neither).
                    self.graph.save(self.graph_save_path)
                    if self._backtrack_fail_count >= self.MAX_BACKTRACK_FAILS:
                        logger.error("%d total backtrack failures for '%s' — "
                                     "frontier unreachable here; ending cleanly "
                                     "with %d states collected",
                                     self._backtrack_fail_count, self.app_name,
                                     self.graph.graph.number_of_nodes())
                        break
                    continue
                obs, relaunched, on_app = self._ensure_on_app(obs)
                if not on_app:
                    # backtrack landed off-app and relaunch could not recover —
                    # do NOT register the off-app screen (fail-closed).
                    off_app_streak += 1
                    current_obs = obs
                    continue
                off_app_streak = 0
                if relaunched:
                    # backtrack landed off-app and we relaunched to root; the
                    # intended node wasn't reached, so don't claim it. Preserve
                    # graph connectivity (priority-5): adopt the landed node's
                    # stored path instead of dropping it to [].
                    current_id, current_path, current_hints = self._register_landed(obs)
                    current_obs = obs
                    continue
                landed_id, _ = self._register(obs, target_path, target_hints)
                # ARRIVAL VERIFICATION (frontier-thrash guard): the backtracker
                # reported success, but if the frame we actually landed on
                # re-registers to a DIFFERENT existing state than the node we
                # dequeued, the arrival was a false positive (a sibling page that
                # the lenient same-page judge mistook for the target). If we just
                # adopted ``nxt`` here, its candidates would never be consumed and
                # the next loop would re-dequeue the SAME ``nxt`` forever — exactly
                # the spin that thrash-guarded android_contacts out at 7 nodes,
                # dropping every child subtree (Fix&manage→Settings/Import/Blocked).
                # Treat a mismatch as a backtrack failure: mark ``nxt`` unreachable
                # and EVICT it from the frontier so the BFS advances to other work
                # instead of looping. (The backtracker's own registry-identity gate
                # now prevents most false arrivals; this is the engine-side backstop
                # for any that still slip through a different tier.)
                if landed_id != nxt:
                    self._backtrack_fail_count += 1
                    logger.warning(
                        "backtrack to %s reported success but landed on %s "
                        "(false arrival on a sibling page) — marking %s unreachable "
                        "and evicting from frontier (%d/%d)",
                        nxt, landed_id, nxt, self._backtrack_fail_count,
                        self.MAX_BACKTRACK_FAILS)
                    self.graph.mark_unreachable(nxt)
                    if self._bfs_queue and self._bfs_queue[-1] == nxt:
                        self._bfs_queue.pop()
                    else:
                        try:
                            self._bfs_queue.remove(nxt)
                        except ValueError:
                            pass
                    # resync to where we ACTUALLY are so subsequent work is coherent.
                    landed = self._state_data.get(landed_id)
                    current_id = landed_id
                    current_path = list(landed.get("path", [])) if landed else []
                    current_hints = list(landed.get("replay_hints", []) or []) if landed else []
                    current_obs = obs
                    self.graph.save(self.graph_save_path)
                    if self._backtrack_fail_count >= self.MAX_BACKTRACK_FAILS:
                        logger.error("%d total backtrack failures for '%s' — "
                                     "frontier unreachable here; ending cleanly "
                                     "with %d states collected",
                                     self._backtrack_fail_count, self.app_name,
                                     self.graph.graph.number_of_nodes())
                        break
                    continue
                current_id = landed_id
                current_path = list(target_path)
                current_hints = list(target_hints or [])
                current_obs = obs
                continue

            # ── ExplorerAgent decides the next button (or a seed action, or
            #    that the page is done) ────────────────────────────────────
            decision = self.explorer.decide(current_obs["screenshot"], candidates)
            if decision["action"] == "done":
                # (priority-2) Trust the ExplorerAgent's 'done' — but it ALSO
                # looked at the real screenshot and reported any genuinely-
                # unexplored functional entries it still sees (decision
                # ["unexplored"]). The old code overrode 'done' via the
                # _is_navigation() category/name WHITELIST, which mis-fired
                # catastrophically: it force-clicked soft-keyboard/IME keys the
                # explorer had correctly rejected (burning the calendar/clock
                # budgets off-app) while real drawers went unexplored. We now
                # override ONLY when the VLM's own unexplored list is non-empty,
                # and only on the entries IT named — no string whitelist.
                unexplored = decision.get("unexplored") or []
                for e in candidates:
                    if e not in unexplored:
                        e.visited = True  # explorer judged it not worth exploring
                if not unexplored:
                    continue  # genuinely exhausted -> frontier handles the rest
                elem = unexplored[0]
                logger.info("explorer said done but named %d still-unexplored "
                            "functional entr(ies); exploring '%s' next",
                            len(unexplored), elem.name)
                decision = {"action": "click", "button": elem, "seed": None,
                            "reason": "explorer-named unexplored entry",
                            "unexplored": unexplored}
            decision_reason = str(decision.get("reason", "")).strip()
            elem = decision.get("seed") or decision.get("button")
            if elem is None:
                for e in candidates:
                    e.visited = True
                continue
            is_seed = decision["action"] == "seed"

            # EDGE-SOURCE VERIFICATION (transition-attribution fix): record the
            # identity of the frame we are ABOUT to click on. The click's edge is
            # only trustworthy if this pre-click frame really is ``current_id`` —
            # i.e. the click was executed on the verified current state. A prior
            # backtrack-to-parent can land us on a visually-similar SIBLING page
            # while still believing we are on ``current_id`` (the backtracker's
            # SSIM-only arrival check scores ~0.90 across a Clock app's
            # Alarm/Timer/Stopwatch tabs, above the 0.85 threshold, so it reports
            # "already at target" on the wrong tab). If we click from that
            # stranded page, the marker is a ``current_id`` element but the result
            # is the stranded page's consequence — a physically-impossible
            # "in-page control -> different tab" edge. We detect the desync with
            # the pHash-gated registry identity (which does NOT confuse those tabs)
            # and QUARANTINE the resulting edge below. None = not confidently any
            # known state (e.g. mid-transition); we don't penalise that case.
            pre_click_id = self._frame_state_id(current_obs)

            # click the chosen element
            elem.visited = True
            self._visited_uids.add(elem.uid)
            # Record the explored FUNCTION. Seed actions are a prerequisite, not a
            # function we are checking off, so don't record. (root cause #3) Only
            # genuine cross-page chrome (Back/Home/Close) goes into the GLOBAL set;
            # ordinary rows are recorded per-state so they don't prune same-named
            # rows on other pages.
            if not is_seed:
                self.mem.mark_explored(
                    current_id, elem.name,
                    global_scope=(self._is_chrome_name(elem.name)
                                  or self._is_shared_button(elem.name)))
            # If the element was revealed below the fold by the in-node scroll
            # aggregate, bring it back into view first; record those swipes in the
            # path so hard-reset replay can reach it again. After scrolling, the
            # live page may not exactly reproduce the offset at which the element
            # was first detected, so re-perceive the CURRENT frame and use the
            # freshly-found box center instead of the stored one (root cause #1):
            # a stale center taps whatever row now sits at that y.
            pre_actions: List[Dict[str, Any]] = []
            live_center: Optional[List[int]] = None
            if getattr(elem, "scroll_steps", 0) > 0:
                if getattr(elem, "_template", None) is not None:
                    # closed-loop: swipe down until the template matches, stop the
                    # instant it appears (no fixed-count overshoot, root cause #1).
                    scrolled_obs, live_center, n_swipes = self._scroll_locate(elem)
                    for _ in range(n_swipes):
                        pre_actions.append(_scroll_action("down"))
                    if live_center is None:  # never matched -> slow fallback
                        live_center = self._live_center_for(elem, scrolled_obs)
                else:
                    for _ in range(elem.scroll_steps):
                        pre_actions.append(_scroll_action("down"))
                    scrolled_obs = self._scroll_to_steps(elem.scroll_steps)
                    live_center = self._live_center_for(elem, scrolled_obs)
                if live_center is not None and live_center != list(elem.center):
                    logger.info("below-fold live retarget '%s' %s -> %s",
                                elem.name, elem.center, live_center)
                    elem.center = live_center
            # Bottom-tab x-targeting: if this element is one of a row of bottom
            # tabs, tap its evenly-divided segment center instead of the jittery
            # YOLO/OCR box center (reviewer #5). General no-op for non-tab clicks.
            action = _click_action(elem)
            tab_xy = self._tabbar_center(elem, current_id, self._screen_wh(current_obs))
            if tab_xy is not None:
                if [tab_xy[0], tab_xy[1]] != list(elem.center):
                    logger.info("tab-bar retarget '%s' %s -> %s",
                                elem.name, elem.center, tab_xy)
                action = {"action_type": "CLICK",
                          "parameters": {"x": tab_xy[0], "y": tab_xy[1], "button": "left"}}
            try:
                obs = self.env.step(action, pause=DEFAULT_PAUSE)
            except Exception as e:
                logger.warning("click failed on '%s': %s", elem.name, e)
                continue
            self._action_count += 1
            if self._settle_enabled:
                obs = self._settle(obs)

            # Focus guard: if this click kicked us out of the target app
            # (launcher/home, crash dialog, a different app, power menu),
            # relaunch so the off-app screen never becomes a node. After a
            # relaunch we are back at the app ROOT, so the click's path no
            # longer leads there — register at root and skip the misleading edge.
            obs, relaunched, on_app = self._ensure_on_app(obs)
            current_obs = obs
            if not on_app:
                # click kicked us off-app and relaunch could not recover — do
                # NOT register the off-app screen (fail-closed, no junk node).
                off_app_streak += 1
                self._maybe_save()
                continue
            off_app_streak = 0
            if relaunched:
                # The click kicked us off-app and we relaunched to the app ROOT —
                # the click's destination was NOT reached, so we do NOT reconnect
                # the click edge (it really did go off-app). But we DO adopt the
                # landed root's stored path so descendants from here stay
                # connected instead of dangling under an empty path (priority-5).
                current_id, current_path, current_hints = self._register_landed(obs)
                self._maybe_save()
                continue

            # Build this CLICK's closed-loop replay hint (priority-3): the
            # element's saved appearance template + the post-click settled
            # screenshot (the per-step same-page tripwire target). Pre-action
            # scroll swipes get None hints (re-derived live during replay).
            click_hint = {
                "template": getattr(elem, "_template", None),
                "post_shot": obs.get("screenshot"),
                "scroll_steps": int(getattr(elem, "scroll_steps", 0)),
            }
            new_path = current_path + pre_actions + [action]
            new_hints = (list(current_hints)
                         + [None] * len(pre_actions) + [click_hint])
            new_id, is_new = self._register(obs, new_path, new_hints)
            # (root cause #2) The perception VLM's SoM-id->name table DRIFTS on
            # dense (50+ box) screenshots, so elem.name is often an unrelated row
            # (a launcher app name bound to a Settings row). The ExplorerAgent,
            # however, looks at the REAL screenshot and reasons about the row it is
            # actually opening, so its description is the reliable target label.
            # Use it for the edge so graph edges (and the human-readable graph)
            # name what was really clicked, not the hallucinated perception name.
            edge_label = self._edge_label(elem, decision_reason)
            # QUARANTINE a mis-attributed transition: only record the edge when
            # the click was executed on the VERIFIED current state. If the
            # pre-click frame confidently identifies as a DIFFERENT known state
            # than ``current_id`` (we were stranded on a sibling tab after a loose
            # backtrack arrival), the source — and therefore the whole edge — is
            # wrong, so we drop it rather than poison the graph with an impossible
            # transition. The node ``new_id`` is still registered above (graph
            # coverage preserved); we just don't emit the spurious edge, and we
            # resync ``current_id`` to where we actually are so subsequent edges
            # are attributed correctly. pre_click_id is None when the frame was
            # not a confident match to any state (mid-transition) — that is the
            # normal case and is NOT treated as a desync.
            if pre_click_id is not None and pre_click_id != current_id:
                logger.warning(
                    "QUARANTINE edge '%s': pre-click frame was state %s, not the "
                    "believed current %s (stranded after a loose backtrack "
                    "arrival) — dropping mis-attributed %s->%s transition; "
                    "resyncing to actual state",
                    edge_label, pre_click_id, current_id, current_id, new_id)
                # Resync to the real position so we keep exploring coherently. The
                # post-click frame (new_id) is the live screen now; adopt its
                # stored path/hints when known so descendant edges stay connected.
                landed = self._state_data.get(new_id)
                if landed is not None:
                    current_id = new_id
                    current_path = list(landed.get("path", new_path))
                    current_hints = list(landed.get("replay_hints", []) or new_hints)
                else:
                    current_id, current_path, current_hints = new_id, new_path, new_hints
                self._maybe_save()
                continue
            self.graph.add_transition(
                src=current_id, dst=new_id, action=action,
                element_id=str(elem.id), element_label=edge_label,
                semantic_description=edge_label,
            )
            # ── BREADTH-FIRST: stay on the parent page until ALL its rows are
            #    opened, THEN descend. The reviewer's #1 finding was depth-first
            #    budget exhaustion — clicking one row drilled all the way down its
            #    subtree (Apps>App-info>Permissions>per-app...) before sibling
            #    home rows (Display, Sound, Storage, System...) were ever opened.
            #    The child IS already enqueued in the BFS frontier (FIFO, so it is
            #    explored shallowest-first later). So after recording the edge we
            #    backtrack to the parent and keep exploring its remaining
            #    candidates, instead of switching current_id to the child.
            if new_id == current_id:
                logger.debug("self-loop (no-op) on '%s'", elem.name)
            elif self._next_unvisited(current_id) is not None:
                # parent still has unopened rows -> return to it (BFS)
                parent_shot = self.registry.known_path(current_id)
                parent_hints = self._state_data.get(current_id, {}).get("replay_hints") or None
                # Thread our LIVE position (the child we just opened, ``new_path``/
                # ``new_hints``) so the cheap-ancestor tier can engage. This is the
                # DOMINANT backtrack of the whole run — after opening every child we
                # return here to keep exploring the parent's siblings — and the
                # parent's path is a STRICT PREFIX of the child's, so the LCA is the
                # full parent path: the cheap tier just BACKs the (few) divergent
                # steps with ZERO suffix replay, the cheapest possible return, and
                # never reaches the pm-clear hard reset. Omitting current_path here
                # (the old code) is why the cheap tier logged ~0 hits — this path
                # always fell through Tier-0's blind climb into a hard reset.
                ok, back_obs = self.backtracker.backtrack_to(
                    current_id, parent_shot, current_path, current_obs=obs,
                    replay_hints=parent_hints,
                    current_path=new_path, current_replay_hints=new_hints)
                if ok and back_obs is not None:
                    back_obs, _r, on_app2 = self._ensure_on_app(back_obs)
                    if on_app2:
                        current_obs = back_obs
                    else:
                        # couldn't get back on-app; fall through to the child so
                        # we don't stall (child still in frontier regardless).
                        current_id, current_path, current_hints = new_id, new_path, new_hints
                else:
                    # backtrack to parent failed; continue from the child (it is
                    # the current screen) rather than stalling.
                    current_id, current_path, current_hints = new_id, new_path, new_hints
            else:
                # parent exhausted -> let the BFS frontier pick the next state
                # (shallowest-first). Descend into the child only if it is the
                # current screen and has work; otherwise the next loop iteration's
                # empty-candidates branch dequeues correctly.
                current_id, current_path, current_hints = new_id, new_path, new_hints
            self._maybe_save()

        self.graph.save(self.graph_save_path)
        logger.info("visual traversal done: %d states, %d actions",
                    self.graph.graph.number_of_nodes(), self._action_count)
        return self.graph

    def _dequeue_with_work(self) -> Optional[str]:
        # DEPTH-FIRST frontier: take the MOST-recently-discovered node with work
        # (the tail). After a state is exhausted the next target is the branch
        # point we JUST passed — reachable by a few BACK presses (cheap Tier-0)
        # instead of a far cross-branch jump that forces an expensive pm-clear
        # hard-reset every time.
        #
        # Pure BREADTH-FIRST (shallowest) was tried and THRASHED on deep apps:
        # settings did 1546 hard-resets / 7 nodes / ~7h, because every dequeue
        # jumped to a far shallow node that needed a relaunch, and a pm-clear
        # relaunch EMPTIES the back-stack so the next BACK exits the app -> yet
        # another relaunch, ad infinitum. DFS keeps each move local and cheap.
        # (Root-breadth coverage is to be recovered by making backtrack itself
        # cheaper — BACK-to-ancestor + forward replay instead of pm-clear — NOT by
        # reordering the frontier into a relaunch thrash.)
        while self._bfs_queue:
            sid = self._bfs_queue[-1]
            # Skip nodes already proven unreachable by a failed backtrack — they
            # would otherwise be re-peeked forever (their candidates never get
            # consumed because we can never land on them).
            if sid in self.graph.graph and self.graph.graph.nodes[sid].get("unreachable"):
                self._bfs_queue.pop()
                continue
            if self._next_unvisited(sid) is not None:
                return sid
            self._bfs_queue.pop()
        return None


def run(env, agent, perception, app_name, output_root, initial_obs,
        max_states=50, max_actions=200, relaunch_fn=None,
        focus_guard_enabled=True, scroll_aggregate=True, settle=True,
        stitch_node_image=False):
    """Convenience entry: build the engine and run it."""
    engine = VisualTraversalEngine(
        env=env, agent=agent, perception=perception, app_name=app_name,
        output_root=output_root, max_states=max_states, max_actions=max_actions,
        relaunch_fn=relaunch_fn, focus_guard_enabled=focus_guard_enabled,
        scroll_aggregate=scroll_aggregate, settle=settle,
        stitch_node_image=stitch_node_image,
    )
    return engine.run(initial_obs)
