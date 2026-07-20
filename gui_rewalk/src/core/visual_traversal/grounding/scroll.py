"""Viewport scroll capture and restoration for visual traversal.

The runtime receives only declared dependencies through :class:`ScrollContext`;
it does not import or own the traversal engine.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import visual_relocate as _reloc
from ..visual_perception import (
    ACTIVE_OVERLAY_SURFACE_KINDS,
    ACTIVE_SURFACE_POPUP_MENU,
    VisualElement,
    _normalize_surface_kind,
)
from ..visual_state import ElementMatcher

logger = logging.getLogger(__name__)

DEFAULT_PAUSE = 2.0
SCROLL_PATIENCE = 2
MAX_SCROLL_STEPS = 8
DESKTOP_MAX_SCROLL_STEPS = 16
GROUND_STRIDE_DISTANCE = 12
DESKTOP_WHEEL_CLICKS = 8
REGION_SCROLL_MIN_CHANGED_FRACTION = 0.005
MAX_BELOW_FOLD_ON_RUNAWAY = 12
VIEW_STABLE_DISTANCE = 4
STITCH_SCROLL_FRAC = 0.42
STITCH_MAX_SCROLL_STEPS = 14
SCROLL_MAP_ENABLED = os.environ.get("GUIWALK_SCROLL_MAP", "0") == "1"

_NAME_TOK = re.compile(r"[0-9a-z一-鿿]+")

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

def _region_scroll_moved(
    previous: Any,
    current: Any,
    step_shift: int,
    step_score: float,
    *,
    min_shift: int,
    min_score: float,
) -> bool:
    """Accept a desktop region shift only with non-trivial pixel evidence."""
    try:
        import numpy as np
        if previous is None or current is None \
                or previous.shape != current.shape or previous.size == 0:
            return False
        delta = np.abs(
            previous.astype(np.int16) - current.astype(np.int16))
        changed_fraction = float((delta.max(axis=2) > 15).mean())
    except Exception:
        return False
    return bool(
        changed_fraction >= REGION_SCROLL_MIN_CHANGED_FRACTION
        and int(step_shift) >= int(min_shift)
        and float(step_score) >= float(min_score)
    )

def _norm_name(s: str) -> str:
    """Lowercase, keep alnum + CJK tokens, collapse whitespace."""
    return " ".join(_NAME_TOK.findall((s or "").lower()))

@dataclass
class ScrollContext:
    env: Any
    perception: Any
    focus_guard: Any
    is_touch: bool
    stitch_node_image: bool
    last_scroll_frames: List[bytes]
    last_scroll_offsets: List[Optional[float]]
    frame_phash: Callable[[bytes], Any]
    screen_wh: Callable[[Dict[str, Any]], Tuple[int, int]]
    record_scroll_evidence: Callable[..., None]
    map_to_top: Callable[..., Any]
    begin_node_local_accumulation: Callable[[], None]
    accumulate_node_local_functions: Callable[[], None]
    collected_node_local_functions: Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]


class ScrollRuntime:
    """General touch/desktop scroll behavior over an explicit context."""

    def __init__(self, context: ScrollContext) -> None:
        self.context = context
        self.env = context.env
        self.perception = context.perception
        self.focus_guard = context.focus_guard
        self._is_touch = bool(context.is_touch)
        self._stitch_node_image = bool(context.stitch_node_image)
        self._last_scroll_frames = context.last_scroll_frames
        self._last_scroll_offsets = context.last_scroll_offsets

    def _frame_phash(self, shot: bytes) -> Any:
        return self.context.frame_phash(shot)

    def _screen_wh(self, obs: Dict[str, Any]) -> Tuple[int, int]:
        return self.context.screen_wh(obs)

    def _record_scroll_evidence(self, **payload: Any) -> None:
        self.context.record_scroll_evidence(**payload)

    def _map_to_top(self, *args: Any, **kwargs: Any) -> Any:
        return self.context.map_to_top(*args, **kwargs)

    def _begin_node_local_accumulation(self) -> None:
        self.context.begin_node_local_accumulation()

    def _accumulate_node_local_functions(self) -> None:
        self.context.accumulate_node_local_functions()

    def _collected_node_local_functions(
        self, initial: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        return self.context.collected_node_local_functions(initial)

    def _is_short_non_scrollable_overlay(
        self,
        obs: Dict[str, Any],
        elements: List[VisualElement],
    ) -> bool:
        """Whether the current touch surface must not enter page aggregation.

        Android dropdown/overflow menus are transient active surfaces over a
        background list.  Swiping them as if they were the page dismisses or
        shifts the popup, then later clicks use an option label against the now
        active background row.  A structured ``popup_menu`` defaults to static;
        an explicitly scrollable option surface remains eligible.  For legacy
        modal responses without ``surface_kind``, a compact non-scrollable modal
        is also treated as static.
        """
        perception = getattr(self, "perception", None)
        is_modal = bool(getattr(perception, "last_is_modal", False))
        kind = _normalize_surface_kind(
            getattr(perception, "last_surface_kind", ""),
            is_modal=is_modal,
        )
        surface = getattr(perception, "last_window_xywh", None)
        scrollable = getattr(perception, "last_surface_scrollable", None)
        for element in elements or []:
            element_kind = _normalize_surface_kind(
                getattr(element, "surface_kind", ""),
                is_modal=(getattr(element, "surface_kind", "")
                          in ACTIVE_OVERLAY_SURFACE_KINDS),
            )
            if element_kind in ACTIVE_OVERLAY_SURFACE_KINDS:
                kind = element_kind
                is_modal = True
                surface = getattr(element, "surface_bbox_xywh", None) or surface
                if getattr(element, "surface_scrollable", None) is not None:
                    scrollable = element.surface_scrollable
                break
        # ``surface_scrollable=false`` is an active-surface contract, not an
        # overlay-only hint.  Touching a static full-screen surface (for example
        # a clock screen saver) can dismiss it, so forcing a probe swipe here can
        # navigate away and contaminate this node with the next page's elements.
        if scrollable is False:
            return True
        if not is_modal or kind not in ACTIVE_OVERLAY_SURFACE_KINDS:
            return False
        if scrollable is True:
            return False
        if kind == ACTIVE_SURFACE_POPUP_MENU:
            return True
        # Backward-compatible compact-dialog guard.  Old cached responses know
        # only ``is_modal``; do not send 3-6 page swipes through a small confirm or
        # option popup.  Large functional dialogs can still be audited normally.
        try:
            _sw, sh = self._screen_wh(obs)
            surface_height = float(surface[3])
        except Exception:
            return scrollable is False
        return surface_height <= max(1.0, float(sh) * 0.55)

    def _semantic_surface_signature(
        self, elements: List[VisualElement],
    ) -> Dict[str, Any]:
        """Small live identity used only to guard an in-page scroll sequence."""
        perception = getattr(self, "perception", None)
        norm = lambda value: " ".join(
            str(value or "").strip().casefold().split())
        selected_navigation = {
            norm(getattr(element, "name", ""))
            for element in (elements or [])
            if bool(getattr(element, "selected", False))
            and str(getattr(element, "category", "") or "").casefold()
            == "navigation"
            and norm(getattr(element, "name", ""))
        }
        return {
            "page": norm(getattr(perception, "last_page_name", "")),
            "kind": _normalize_surface_kind(
                getattr(perception, "last_surface_kind", ""),
                is_modal=bool(getattr(perception, "last_is_modal", False))),
            "selected_navigation": selected_navigation,
        }

    @staticmethod
    def _semantic_surface_change(
        before: Dict[str, Any], after: Dict[str, Any],
    ) -> str:
        """Return a reason when a scroll landed on a different live surface."""
        if before.get("kind") != after.get("kind"):
            return "active surface kind changed"
        if (before.get("page") and after.get("page")
                and before["page"] != after["page"]):
            return (f"page identity changed from {before['page']!r} "
                    f"to {after['page']!r}")
        old_selected = set(before.get("selected_navigation") or ())
        new_selected = set(after.get("selected_navigation") or ())
        if old_selected and new_selected and old_selected != new_selected:
            return "selected primary navigation changed"
        return ""

    def _scroll_aggregate(self, obs: Dict[str, Any],
                          first_elements: List[VisualElement],
                          state_id: str = "") -> List[VisualElement]:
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
        # NOTE: desktop never reaches this line — the is_touch check ~10 lines below
        # early-returns into `_desktop_regional_scroll`, which does NOT capture stitch
        # frames. Un-gating here is inert for desktop; desktop perceive-once needs
        # frame capture built INTO the regional path (per-panel), not this gate.
        semantic = bool(getattr(
            getattr(self, "perception", None), "use_semantic_inventory", False))
        stitching = (not semantic and getattr(self, "_stitch_node_image", False)
                     and getattr(self, "_is_touch", True))
        ScrollRuntime._begin_node_local_accumulation(self)
        # Reset capture buffers before every exit path; otherwise a popup skipped
        # after a stitched page could accidentally reuse that page's frames.
        self._last_scroll_frames = []
        self._last_scroll_offsets = []
        if self._is_short_non_scrollable_overlay(obs, first_elements):
            for element in first_elements:
                element.scroll_steps = 0
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page",
                    state_id=state_id,
                    role=("active_overlay" if bool(getattr(
                        self.perception, "last_is_modal", False)) else "page"),
                    classification="static",
                    termination="static",
                    bottom_reached=False,
                    top_restored=True,
                    steps=0,
                    max_steps=0,
                    detail=("active surface is explicitly non-scrollable, or is a "
                            "short popup/menu; touch scroll skipped"),
                )
            logger.info(
                "scroll-aggregate: active touch surface is static; skipping swipes")
            return list(first_elements)
        # DESKTOP: panels scroll INDEPENDENTLY (Settings sidebar vs content). The
        # single center-parked wheel loop below only ever scrolled the content pane
        # (missing below-fold sidebar rows) AND sent {"dy":..} which this env's
        # SCROLL rejects -> every desktop swipe silently failed. Route desktop to a
        # dedicated region-aware path; the mobile/touch swipe loop below is untouched.
        # [REGION-SCROLL CHANGE 2a — revert: delete these 2 lines]
        if not semantic and not getattr(self, "_is_touch", True):
            return self._desktop_regional_scroll(
                obs, first_elements, state_id=state_id)
        matcher = ElementMatcher()
        # seed matcher with the top-viewport elements (step 0)
        shot0 = obs.get("screenshot")
        if not shot0:
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="error", top_restored=False,
                    detail="initial screenshot missing")
            return first_elements
        semantic_seen = set()
        semantic_key = lambda e: (
            " ".join(str(getattr(e, "region", "") or "").casefold().split()),
            " ".join(str(getattr(e, "name", "") or "").casefold().split()),
            " ".join(str(getattr(e, "category", "") or "").casefold().split()),
            " ".join(str(getattr(e, "el_type", "") or "").casefold().split()),
        )
        for e in first_elements:
            if semantic:
                semantic_seen.add(semantic_key(e))
            else:
                matcher.match_or_add(shot0, e.bbox_xywh)
            e.scroll_steps = 0
            # Crop the element's appearance from the frame it was seen in, for
            # later template-match relocation (fast a11y-free "where is this
            # button now"). Step-0 elements live on the top frame.
            if not semantic:
                e._template = _reloc.save_template(shot0, e.bbox_xywh)
        aggregated: List[VisualElement] = list(first_elements)
        semantic_regions_by_role: Dict[str, set[str]] = {}
        if semantic:
            for element in first_elements:
                role = " ".join(str(
                    getattr(element, "region", "") or "").casefold().split())
                region_id = str(getattr(element, "region_id", "") or "")
                if role and region_id:
                    semantic_regions_by_role.setdefault(role, set()).add(region_id)
        initial_surface = (
            self._semantic_surface_signature(first_elements) if semantic else {})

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
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="error", top_restored=False,
                    detail="initial viewport fingerprint failed")
            return first_elements

        top_view = prev_view  # the registered top frame; restore must return here

        steps = 0
        stale = 0
        hit_cap = False
        moved_any = False
        termination = "unknown"
        surface_change_detail = ""
        while steps < max_steps and stale < SCROLL_PATIENCE:
            try:
                obs = self.env.step(scroll_step_action, pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-aggregate: swipe failed (%s); stopping", ex)
                termination = "error"
                break
            steps += 1
            shot = obs.get("screenshot")
            if not shot:
                termination = "error"
                break
            try:
                view = self._frame_phash(shot)
            except Exception:
                termination = "error"
                break
            if (view - prev_view) <= VIEW_STABLE_DISTANCE:
                # viewport did not move — at the bottom (or non-scrollable). Wait
                # SCROLL_PATIENCE such frames to absorb a single jittery dump.
                stale += 1
                prev_view = view
                continue
            stale = 0
            moved_any = True
            prev_view = view
            # perceive the newly-scrolled viewport and keep only genuinely-new
            # clickable elements (the same button shifted up is deduped out).
            # STITCH MODE: detect boxes WITHOUT VLM naming — the per-viewport naming
            # is exactly the cost we are eliminating; the whole page is named ONCE on
            # the composite afterwards. Unnamed boxes still drive scroll_steps /
            # dedup / the element-anchored offset (all geometry/appearance, no name).
            new_elems = (self.perception.semantic_inventory(shot) if semantic
                         else (self._detect_boxes_only(shot) if stitching
                               else self.perception.detect_and_name(shot)))
            if semantic:
                surface_change_detail = self._semantic_surface_change(
                    initial_surface,
                    self._semantic_surface_signature(new_elems))
                if surface_change_detail:
                    termination = "surface_changed"
                    logger.warning(
                        "scroll-aggregate: swipe crossed into another live surface "
                        "at step %d (%s); discarding that frame", steps,
                        surface_change_detail)
                    break
            if not stitching:
                ScrollRuntime._accumulate_node_local_functions(self)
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
                        termination = "off_app"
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
                if semantic:
                    role = " ".join(str(
                        getattr(e, "region", "") or "").casefold().split())
                    stable_regions = semantic_regions_by_role.get(role, set())
                    if len(stable_regions) == 1:
                        e.region_id = next(iter(stable_regions))
                    key = semantic_key(e)
                    is_new = key not in semantic_seen
                    semantic_seen.add(key)
                else:
                    _uid, is_new = matcher.match_or_add(shot, e.bbox_xywh)
                if is_new:
                    e.scroll_steps = steps
                    # below-fold element: crop from THIS scrolled frame (its bbox
                    # is in this frame's coords, not the top frame's).
                    if not semantic:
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
        if termination == "surface_changed":
            # We are no longer on the source surface.  An inverse swipe would act
            # on the wrong page and cannot prove canonical-top restoration.
            top_restored = False
        elif getattr(self, "_is_touch", True):
            top_restored = self._scroll_back_to_top(top_view, steps)
        else:
            # desktop: wheel back UP (positive vscroll) to restore the canonical top
            # position so step-0 element centers still tap the right rows.
            top_restored = True
            for _ in range(steps + 1):
                try:
                    self.env.step({"action_type": "SCROLL",
                                   "parameters": {"dy": DESKTOP_WHEEL_CLICKS}}, pause=0.2)
                except Exception:
                    top_restored = False
                    break
        if hit_cap:
            termination = "hard_cap"
        elif stale >= SCROLL_PATIENCE:
            termination = "viewport_stable"
        elif termination == "unknown":
            termination = "error"
        if state_id:
            classification = "scrollable" if moved_any else "static"
            self._record_scroll_evidence(
                scope_id=f"state:{state_id}:page", state_id=state_id,
                role="page", classification=classification,
                termination=termination,
                bottom_reached=(termination == "viewport_stable"),
                top_restored=bool(top_restored), steps=steps,
                max_steps=max_steps,
                detail=("hard scroll cap reached" if hit_cap
                        else surface_change_detail),
            )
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

    def _desktop_regional_scroll(self, obs, first_elements,
                                 state_id: str = ""):
        """DESKTOP region-aware scroll-aggregate.

        Desktop panels (Settings sidebar vs content) scroll INDEPENDENTLY, so the
        old single center-parked wheel only covered the content pane. Here we:
          1. cluster the top-viewport elements into candidate panels (left column
             = sidebar, right = content) from their x-centers;
          2. wheel-DIFF each panel (park cursor over it, scroll, diff the crop) to
             learn which actually scrolls — immune to hidden overlay scrollbars;
          3. scroll each scrollable panel to the bottom (cursor parked OVER it),
             re-perceiving and de-duping revealed rows (appearance match), tagging
             each with scroll_steps + a relocation template, then restore to top.
        Returns the unioned element list. Never raises (falls back to the top set).
        """
        import io
        import numpy as np
        from PIL import Image
        try:
            import imagehash
        except Exception:
            imagehash = None

        self._last_scroll_frames = []
        self._last_scroll_offsets = []
        shot0 = obs.get("screenshot")
        if not shot0:
            if state_id:
                self._record_scroll_evidence(
                    scope_id=f"state:{state_id}:page", state_id=state_id,
                    role="page", classification="unknown",
                    termination="error", top_restored=False,
                    detail="initial screenshot missing")
            return first_elements
        matcher = ElementMatcher()
        for e in first_elements:
            try:
                matcher.match_or_add(shot0, e.bbox_xywh)
                e.scroll_steps = 0
                e._template = _reloc.save_template(shot0, e.bbox_xywh)
            except Exception:
                pass
        aggregated = list(first_elements)
        # [REGION-SCROLL CHANGE 6 dedup] also de-dup by (normalized name, type) so a
        # look-alike row re-perceived at a slightly different scroll offset (appearance
        # match missed it) is not stored twice — fewer duplicate templates to false-
        # match against later. Seeded from the top-viewport set.
        _seen_nt = {(_norm_name(a.name), a.el_type) for a in aggregated
                    if (a.name or "").strip()}

        try:
            sw, sh = self._screen_wh(obs)
        except Exception:
            sw, sh = 1920, 1080
        win = getattr(self.perception, "last_window_xywh", None) or [0, 0, sw, sh]
        wx, wy, ww, wh = win

        def bbox_of(els, fb):
            if not els:
                return fb
            x0 = min(e.bbox_xywh[0] for e in els); y0 = min(e.bbox_xywh[1] for e in els)
            x1 = max(e.bbox_xywh[0] + e.bbox_xywh[2] for e in els)
            y1 = max(e.bbox_xywh[1] + e.bbox_xywh[3] for e in els)
            return [x0, y0, x1, y1]

        split_x = wx + 0.45 * ww
        left = [e for e in first_elements if e.center[0] < split_x]
        right = [e for e in first_elements if e.center[0] >= split_x]
        regions = []
        if len(left) >= 4:  # a tall left column of rows = a nav sidebar
            regions.append(("sidebar", bbox_of(left, [wx, wy, int(wx + 0.3 * ww), wy + wh])))
        regions.append(("content", bbox_of(right, [int(wx + 0.5 * ww), wy, wx + ww, wy + wh])))

        def gray_crop(b, rect):
            a = np.asarray(Image.open(io.BytesIO(b)).convert("L"), dtype=np.int16)
            x0, y0, x1, y1 = rect
            return a[max(0, y0):max(0, y1), max(0, x0):max(0, x1)]

        def region_changed(a_b, b_b, rect):
            try:
                ca = gray_crop(a_b, rect); cb = gray_crop(b_b, rect)
                if ca.size == 0 or ca.shape != cb.shape:
                    return 0.0
                return float((np.abs(ca - cb) > 15).mean())
            except Exception:
                return 0.0

        def crop_ph(b, rect):
            if imagehash is None:
                return None
            try:
                return imagehash.phash(Image.open(io.BytesIO(b)).convert("RGB").crop(tuple(rect)))
            except Exception:
                return None

        def scroll_at(x, y, direction, n=1):
            for _ in range(n):
                try:
                    self.env.step({"action_type": "SCROLL",
                                   "parameters": {"x": int(x), "y": int(y),
                                                  "direction": direction,
                                                  "amount": DESKTOP_WHEEL_CLICKS}}, pause=0.3)
                except Exception as ex:
                    logger.debug("regional scroll step failed (%s)", ex)
                    break

        def cur_shot():
            try:
                return self.env._get_obs().get("screenshot")
            except Exception:
                return None

        for label, rect in regions:
            scope_id = f"state:{state_id}:region:{label}" if state_id else ""
            cx = (rect[0] + rect[2]) // 2; cy = (rect[1] + rect[3]) // 2
            a = cur_shot()
            scroll_at(cx, cy, "down", 2)
            b = cur_shot()
            chg = region_changed(a, b, rect) if (a and b) else 0.0
            scroll_at(cx, cy, "up", 2)  # restore before deciding
            restored_probe = cur_shot()
            probe_top_restored = bool(
                a and restored_probe
                and region_changed(a, restored_probe, rect) <= 0.02)
            if chg <= 0.02:
                logger.info("regional scroll: %-7s static (changed=%.3f) — skip", label, chg)
                if scope_id:
                    self._record_scroll_evidence(
                        scope_id=scope_id, state_id=state_id, role=label,
                        classification="static", termination="static",
                        bottom_reached=True,
                        top_restored=probe_top_restored, steps=0,
                        max_steps=DESKTOP_MAX_SCROLL_STEPS)
                continue
            logger.info("regional scroll: %-7s SCROLLABLE (changed=%.3f)", label, chg)
            # [REGION-SCROLL CHANGE 11] cheap movement tracking every step (crop-pHash,
            # no VLM); VLM-ground only when the view changed ~a page since the last
            # grounding, plus once at the true bottom. Stop when the view stopped
            # moving AND nothing new appeared for SCROLL_PATIENCE frames.
            prev = crop_ph(cur_shot(), rect); last_g = prev; steps = 0; stale = 0
            termination = "unknown"
            while steps < DESKTOP_MAX_SCROLL_STEPS and stale < SCROLL_PATIENCE:
                scroll_at(cx, cy, "down", 1)
                steps += 1
                shot = cur_shot()
                if not shot:
                    termination = "error"
                    break
                cph = crop_ph(shot, rect)
                moved = not (prev is not None and cph is not None
                             and (cph - prev) <= VIEW_STABLE_DISTANCE)
                prev = cph
                big = (last_g is None or cph is None or (cph - last_g) >= GROUND_STRIDE_DISTANCE)
                do_ground = big or (not moved and stale == 0)   # per-page + bottom-once
                added = 0
                if do_ground:
                    last_g = cph
                    try:
                        fresh = self.perception.detect_and_name(shot)
                        ScrollRuntime._accumulate_node_local_functions(self)
                    except Exception as ex:
                        logger.debug("regional scroll perceive failed (%s)", ex)
                        fresh = []
                    for e in fresh:
                        if not (rect[0] - 10 <= e.center[0] <= rect[2] + 10):
                            continue
                        _nt = (_norm_name(e.name), e.el_type)
                        if _nt[0] and _nt in _seen_nt:
                            continue
                        try:
                            _uid, is_new = matcher.match_or_add(shot, e.bbox_xywh)
                        except Exception:
                            is_new = True
                        if is_new:
                            e.scroll_steps = steps
                            try:
                                e._template = _reloc.save_template(shot, e.bbox_xywh)
                            except Exception:
                                pass
                            aggregated.append(e); added += 1
                            if e.name and e.name.strip():
                                _seen_nt.add((_norm_name(e.name), e.el_type))
                # [2026-07-06] Terminate on CROP MOVEMENT alone, not `added`: VLM
                # grounding is non-deterministic, so a STATIC frame re-detects the
                # same controls (jittered bboxes → matcher counts each as new) →
                # added>0 forever → the old `and added == 0` scrolled a non-scrolling
                # region to max (dialog: 16 steps, 17 controls counted ~6×). Crop
                # unmoved for SCROLL_PATIENCE steps = no new content = stop.
                stale = stale + 1 if not moved else 0
            if stale >= SCROLL_PATIENCE:
                termination = "viewport_stable"
            elif steps >= DESKTOP_MAX_SCROLL_STEPS:
                termination = "hard_cap"
            elif termination == "unknown":
                termination = "error"
            if SCROLL_MAP_ENABLED:
                # [SCROLL-MAP CHANGE 18] absorbing-state restore: wheel up until
                # the panel stops changing — count-based restore under-/overshoots
                # when a step was clamped at the bottom. Parks on the label column
                # (a content-pane CENTER can be a wheel-eating slider).
                # revert: else-branch only.
                self._map_to_top(rect)
            else:
                scroll_at(cx, cy, "up", steps + 1)  # restore panel to canonical top
            restored = cur_shot()
            top_restored = bool(
                a and restored and region_changed(a, restored, rect) <= 0.02)
            if scope_id:
                self._record_scroll_evidence(
                    scope_id=scope_id, state_id=state_id, role=label,
                    classification="scrollable", termination=termination,
                    bottom_reached=(termination == "viewport_stable"),
                    top_restored=top_restored, steps=steps,
                    max_steps=DESKTOP_MAX_SCROLL_STEPS)
        logger.info("desktop regional scroll: %d total (%d revealed below the fold)",
                    len(aggregated), len(aggregated) - len(first_elements))
        return aggregated

    def _detect_boxes_only(self, shot: bytes) -> List[VisualElement]:
        """YOLO(+OCR) detection with NO VLM naming — geometry-only VisualElements.

        Used by the stitch-mode scroll capture: per-viewport NAMING is the VLM cost
        the stitcher removes (the page is named once on the composite), but the
        capture loop still needs per-frame boxes to dedup new content, record
        scroll_steps, and measure the element-anchored offset — none of which need a
        name. Returns lightweight elements carrying only ``bbox_xywh`` + ``center``
        (name/category empty); on any failure returns ``[]`` so the loop falls back
        to pHash-settle termination."""
        from ..visual_perception import _xyxy_ratio_to_xywh_px, _to_pil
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
            from ..visual_state import _normalized_region_phash, ELEMENT_MATCH_DISTANCE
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

    def _scroll_back_to_top(self, top_view, down_steps: int) -> bool:
        """Swipe up until the live frame matches the registered top frame.

        Verifies the restore by pHash-comparing each frame against ``top_view``
        (the frame the node was registered from) instead of trusting a fixed
        up-swipe count — down- and up-swipe travel differently, so a blind
        ``down_steps`` up-swipes routinely leaves the page mid-list, desyncing
        every stored element center from the live page (root cause #1). Budget is
        generous (down_steps + 3) but bounded so a non-scrollable/jittery page
        can't hang. Best-effort: stops on any error."""
        if down_steps <= 0:
            return True
        budget = max(0, down_steps) + 3
        for _ in range(budget):
            try:
                obs = self.env.step(_scroll_action("up"), pause=1.0)
            except Exception:
                return False
            shot = obs.get("screenshot")
            if not shot:
                return False
            try:
                view = self._frame_phash(shot)
            except Exception:
                return False
            if (view - top_view) <= VIEW_STABLE_DISTANCE:
                return True  # back at the registered top view
        logger.debug("scroll-aggregate: could not confirm restore-to-top within "
                     "%d up-swipes; element centers may be slightly off", budget)
        return False

    def _scroll_to_steps(self, target_steps: int) -> Optional[Dict[str, Any]]:
        """Swipe down ``target_steps`` times from the top to bring a below-the-
        fold element back into view before clicking it. Returns the obs after
        scrolling, whose live screenshot the caller re-perceives to get a FRESH
        center for the target element (the stored center was captured at this
        element's original scroll offset, which the live page may not exactly
        reproduce — root cause #1)."""
        obs = None
        action = (_scroll_action("down")
                  if getattr(self, "_is_touch", True)
                  else {"action_type": "SCROLL",
                        "parameters": {"dy": -DESKTOP_WHEEL_CLICKS}})
        for _ in range(max(0, target_steps)):
            try:
                obs = self.env.step(action, pause=DEFAULT_PAUSE)
            except Exception as ex:
                logger.debug("scroll-to-steps failed: %s", ex)
                break
        return obs
