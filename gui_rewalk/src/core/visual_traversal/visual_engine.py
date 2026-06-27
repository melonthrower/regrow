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
# pHash Hamming distance below which two consecutive frames are "the same view"
# (settle check + scroll-stuck detection).
VIEW_STABLE_DISTANCE = 4
SETTLE_MAX_POLLS = 4         # frames to poll for a stable canonical screenshot
SETTLE_PAUSE = 0.6


def _scroll_action(direction: str, amount: int = 1) -> Dict[str, Any]:
    return {"action_type": "SCROLL",
            "parameters": {"direction": direction, "amount": amount}}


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
    ):
        from gui_rewalk.src.core.graph.state_graph import StateGraph
        from gui_rewalk.src.core.reverse.image_ssim_calculator import get_image_ssim

        self.env = env
        self.agent = agent
        self.perception = perception
        self.app_name = app_name
        self.max_states = max_states
        self.max_actions = max_actions
        # Scroll-aggregate uses touch SWIPE (Android semantics). Only enable on a
        # touch/Android surface; desktop wheel-scroll semantics differ and the
        # desktop path is intentionally left unchanged.
        try:
            is_touch = str(getattr(env, "vm_platform", "")).lower() == "android"
        except Exception:
            is_touch = False
        self._scroll_aggregate_enabled = scroll_aggregate and is_touch
        self._settle_enabled = settle

        self.graph = StateGraph(app_name)
        self.registry = VisualStateRegistry()
        self.writer = ArtifactWriter(output_root)
        self.graph_save_path = os.path.join(output_root, "graph.json")

        # In-traversal VLM agent roles (a11y-free): semantic page identity,
        # cross-page explored-function memory, and the next-button explorer.
        from .visual_agents import (
            PageIdentityJudge, ExplorationMemory, ExplorerAgent, AppFocusGuard)
        self.page_judge = PageIdentityJudge(agent)
        self.mem = ExplorationMemory()
        self.explorer = ExplorerAgent(agent, self.mem)
        # App-focus guard: keep traversal inside the target app; relaunch if a
        # click/crash kicks us out to the launcher, recents, power menu, a crash
        # dialog, or a different app — so off-app screens never become nodes.
        self.relaunch_fn = relaunch_fn
        self.focus_guard = (
            AppFocusGuard(agent, app_name) if focus_guard_enabled else None)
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
        """
        matcher = ElementMatcher()
        # seed matcher with the top-viewport elements (step 0)
        shot0 = obs.get("screenshot")
        if not shot0:
            return first_elements
        for e in first_elements:
            matcher.match_or_add(shot0, e.bbox_xywh)
            e.scroll_steps = 0
        aggregated: List[VisualElement] = list(first_elements)

        try:
            prev_view = self._frame_phash(shot0)
        except Exception:
            return first_elements

        steps = 0
        stale = 0
        while steps < MAX_SCROLL_STEPS and stale < SCROLL_PATIENCE:
            try:
                obs = self.env.step(_scroll_action("down"), pause=DEFAULT_PAUSE)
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
            new_elems = self.perception.detect_and_name(shot)
            added = 0
            for e in new_elems:
                _uid, is_new = matcher.match_or_add(shot, e.bbox_xywh)
                if is_new:
                    e.scroll_steps = steps
                    aggregated.append(e)
                    added += 1
            if added == 0:
                # viewport moved but revealed nothing new clickable — count toward
                # patience so a footer/empty tail still terminates.
                stale += 1
        # restore canonical top position
        for _ in range(steps):
            try:
                self.env.step(_scroll_action("up"), pause=1.0)
            except Exception:
                break
        if steps:
            logger.info("scroll-aggregate: %d clickable over %d down-swipes "
                        "(%d revealed below the fold)",
                        len(aggregated), steps, len(aggregated) - len(first_elements))
        return aggregated

    def _scroll_to_steps(self, target_steps: int) -> Optional[Dict[str, Any]]:
        """Swipe down ``target_steps`` times from the top to bring a below-the-
        fold element back into view before clicking it. Returns the obs after
        scrolling (caller re-uses its screenshot is NOT required — the click uses
        the element's recorded center, valid at this scroll offset)."""
        obs = None
        for _ in range(max(0, target_steps)):
            try:
                obs = self.env.step(_scroll_action("down"), pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-to-steps failed: %s", ex)
                break
        return obs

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
                obs = self.env.step(
                    {"action_type": "PRESS", "parameters": {"key": "back"}},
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

    def _register(self, obs: Dict[str, Any], path: List[Dict[str, Any]]) -> Tuple[str, bool]:
        """Register the current screenshot as a state; persist artifacts if new."""
        from gui_rewalk.src.core.graph.state_graph import StateGraph

        shot = obs["screenshot"]
        # Use a throwaway temp file for the SSIM comparison so we don't litter
        # the screenshots dir before the stable state_id is known.
        tmp_path = self._screenshot_to_tmp(shot)

        def _judge(cand_path: str, cur_bytes: bytes) -> bool:
            # VLM page-identity: same functional page despite data differences?
            try:
                with open(cand_path, "rb") as f:
                    cand_bytes = f.read()
            except OSError:
                return False
            return self.page_judge.same_page(cand_bytes, cur_bytes)

        try:
            state_id, is_new = self.registry.register(shot, tmp_path, judge=_judge)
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
            elements = self.perception.detect_and_name(shot)
            node_local = list(self.perception.last_node_local_functions)
            # In-node scroll-aggregate: reveal below-the-fold clickable rows so
            # long-list pages (settings/clock/contacts) are explored in full,
            # not just their top viewport. Off for desktop / non-scrollable pages.
            if self._scroll_aggregate_enabled:
                elements = self._scroll_aggregate(obs, elements)
            assign_element_uids(shot, elements)
            self._state_data[state_id] = {"elements": elements, "path": list(path)}
            elem_dicts = [e.to_dict() for e in elements]
            self.graph.add_state(
                state_id=state_id, elements=elem_dicts, screenshot_path=real_path,
                app_name=self.app_name, action_path_from_root=list(path),
                state_type="visual", visual_fingerprint=fingerprint,
            )
            self.writer.save_node(
                state_id=state_id, screenshot_bytes=shot, elements=elem_dicts,
                visual_fingerprint=fingerprint, som_image=self.perception.last_som_image,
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

    def _unvisited_candidates(self, state_id: str) -> List[VisualElement]:
        """All still-explorable elements on a state (unvisited, interactive,
        non-dangerous) — the pool the ExplorerAgent picks from. Also drops
        elements whose function the cross-page memory already explored."""
        data = self._state_data.get(state_id)
        if not data:
            return []
        out: List[VisualElement] = []
        for e in data["elements"]:
            if not e.interactive or e.visited or e.uid in self._visited_uids:
                continue
            if e.is_dangerous():
                e.visited = True
                continue
            if self.mem.is_explored(e.name):
                # same function already explored on this or another page
                e.visited = True
                continue
            out.append(e)
        return out

    def _next_unvisited(self, state_id: str) -> Optional[VisualElement]:
        cands = self._unvisited_candidates(state_id)
        return cands[0] if cands else None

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

            candidates = self._unvisited_candidates(current_id)
            if not candidates:
                # current state exhausted -> dequeue next state with work
                nxt = self._dequeue_with_work()
                if nxt is None:
                    logger.info("BFS frontier empty; traversal complete")
                    break
                target_path = self._state_data[nxt]["path"]
                tgt_shot = self.registry.known_path(nxt)
                ok, obs = self.backtracker.backtrack_to(
                    nxt, tgt_shot, target_path, current_obs=None)
                if not ok or obs is None:
                    self._backtrack_fail_count += 1
                    logger.warning("backtrack to %s failed (%d/%d); marking "
                                   "unreachable", nxt, self._backtrack_fail_count,
                                   self.MAX_BACKTRACK_FAILS)
                    self.graph.mark_unreachable(nxt)
                    # Evict the failed node from the BFS frontier. Otherwise
                    # _dequeue_with_work() (which only PEEKS the head) keeps
                    # re-returning the same unreachable node forever, burning the
                    # whole action budget on one node and never advancing the BFS.
                    if self._bfs_queue and self._bfs_queue[0] == nxt:
                        self._bfs_queue.popleft()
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
                    # intended node wasn't reached, so don't claim it.
                    current_id, _ = self._register(obs, [])
                    current_path = list(self._state_data.get(current_id, {}).get("path", []))
                    current_obs = obs
                    continue
                current_id, _ = self._register(obs, target_path)
                current_path = list(target_path)
                current_obs = obs
                continue

            # ── ExplorerAgent decides the next button (or a seed action, or
            #    that the page is done) ────────────────────────────────────
            decision = self.explorer.decide(current_obs["screenshot"], candidates)
            if decision["action"] == "done":
                # explorer judges nothing here opens a new function page
                for e in candidates:
                    e.visited = True
                continue
            elem = decision.get("seed") or decision.get("button")
            if elem is None:
                for e in candidates:
                    e.visited = True
                continue
            is_seed = decision["action"] == "seed"

            # click the chosen element
            elem.visited = True
            self._visited_uids.add(elem.uid)
            # Record the explored FUNCTION (cross-page dedup). Seed actions are a
            # prerequisite, not a function we are checking off, so don't record.
            if not is_seed:
                self.mem.mark_explored(current_id, elem.name)
            # If the element was revealed below the fold by the in-node scroll
            # aggregate, bring it back into view first; record those swipes in the
            # path so hard-reset replay can reach it again. Its center is valid at
            # this scroll offset (where it was originally detected).
            pre_actions: List[Dict[str, Any]] = []
            if getattr(elem, "scroll_steps", 0) > 0:
                for _ in range(elem.scroll_steps):
                    pre_actions.append(_scroll_action("down"))
                self._scroll_to_steps(elem.scroll_steps)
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
                new_id, _ = self._register(obs, [])
                current_id = new_id
                current_path = list(self._state_data.get(new_id, {}).get("path", []))
                self._maybe_save()
                continue

            new_path = current_path + pre_actions + [action]
            new_id, is_new = self._register(obs, new_path)
            self.graph.add_transition(
                src=current_id, dst=new_id, action=action,
                element_id=str(elem.id), element_label=elem.name,
                semantic_description=elem.name,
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
                ok, back_obs = self.backtracker.backtrack_to(
                    current_id, parent_shot, current_path, current_obs=obs)
                if ok and back_obs is not None:
                    back_obs, _r, on_app2 = self._ensure_on_app(back_obs)
                    if on_app2:
                        current_obs = back_obs
                    else:
                        # couldn't get back on-app; fall through to the child so
                        # we don't stall (child still in frontier regardless).
                        current_id, current_path = new_id, new_path
                else:
                    # backtrack to parent failed; continue from the child (it is
                    # the current screen) rather than stalling.
                    current_id, current_path = new_id, new_path
            else:
                # parent exhausted -> let the BFS frontier pick the next state
                # (shallowest-first). Descend into the child only if it is the
                # current screen and has work; otherwise the next loop iteration's
                # empty-candidates branch dequeues correctly.
                current_id, current_path = new_id, new_path
            self._maybe_save()

        self.graph.save(self.graph_save_path)
        logger.info("visual traversal done: %d states, %d actions",
                    self.graph.graph.number_of_nodes(), self._action_count)
        return self.graph

    def _dequeue_with_work(self) -> Optional[str]:
        while self._bfs_queue:
            sid = self._bfs_queue[0]
            # Skip nodes already proven unreachable by a failed backtrack —
            # they would otherwise be re-peeked indefinitely (their unvisited
            # candidates never get consumed because we can never land on them).
            if sid in self.graph.graph and self.graph.graph.nodes[sid].get("unreachable"):
                self._bfs_queue.popleft()
                continue
            if self._next_unvisited(sid) is not None:
                return sid
            self._bfs_queue.popleft()
        return None


def run(env, agent, perception, app_name, output_root, initial_obs,
        max_states=50, max_actions=200, relaunch_fn=None,
        focus_guard_enabled=True, scroll_aggregate=True, settle=True):
    """Convenience entry: build the engine and run it."""
    engine = VisualTraversalEngine(
        env=env, agent=agent, perception=perception, app_name=app_name,
        output_root=output_root, max_states=max_states, max_actions=max_actions,
        relaunch_fn=relaunch_fn, focus_guard_enabled=focus_guard_enabled,
        scroll_aggregate=scroll_aggregate, settle=settle,
    )
    return engine.run(initial_obs)
