"""Visual backtracking — return to a prior state without an a11y tree.

The existing engine's backtrack tiers all scan the a11y tree, so they can't
be reused. This module replaces them with four pure-visual tiers, each
verified by SSIM against the target state's screenshot:

  Tier 0  Escape            — dismiss a transient menu/dialog/overlay.
  Tier 1  VLM back control  — re-perceive the screen and click a back/close/
                              home control found among the named elements.
  Tier 1.5 Cheap ancestor   — BACK up the LIVE back-stack only as far as the
                              common ancestor of the current and target paths,
                              then forward-replay the divergent suffix. Keeps
                              the app process warm (no pm-clear), so it is far
                              cheaper than Tier 2 for deep apps.
  Tier 2  Hard reset+replay — kill/relaunch the app and replay the target's
                              ``action_path_from_root`` as raw pixel clicks.

Everything operates on screenshots + pixel coordinates only.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Names (case-insensitive substring) that look like a "go back" control.
BACK_PATTERNS = (
    "back", "return", "go back", "previous", "close", "×", "x", "cancel",
    "home", "返回", "后退", "关闭", "取消", "上一", "主页", "首页",
)

SSIM_ARRIVE_THRESHOLD = 0.85
DEFAULT_PAUSE = 2.0

# pHash Hamming gate for an SSIM-based arrival (transition-attribution fix).
# Visually near-identical SIBLING pages — a Clock app's Alarm / Timer / Stopwatch
# tabs all share the dark chrome + status bar + bottom tab bar — score SSIM ~0.90
# against each other (above SSIM_ARRIVE_THRESHOLD), so a bare SSIM check
# FALSE-POSITIVES "arrived" on the wrong tab. Their state-id pHash distance,
# however, is large (measured >=16), so we additionally require the live frame's
# pHash to be within this Hamming distance of the target before trusting an SSIM
# pass outright. Beyond it we don't reject — we defer to the VLM same-page judge
# (the page's live data may legitimately have shifted), so a genuine return whose
# data merely changed still confirms. Sized to admit data/animation drift on the
# SAME page while excluding a different-tab collision.
ARRIVE_PHASH_GATE = 12

# Tier-0 BACK: how many times to press BACK (Android back-stack / desktop Escape)
# while checking arrival after each press. The reviewer's #1 finding was that a
# SINGLE escape press could not climb back up several pages to the parent, so the
# frontier died. Pressing BACK repeatedly and checking arrival after each press
# climbs an arbitrary-depth back-stack — the same idea as the a11y traversal's
# mobile_ops MAX_BACK_PRESSES tier.
MAX_BACK_PRESSES = 6
BACK_SETTLE_PAUSE = 1.5


def _press(env, key: str, pause: float = DEFAULT_PAUSE) -> Dict[str, Any]:
    # 'back' is the Android KEYCODE_BACK; desktop (pyautogui) has no 'back' key and
    # raises "Key must be one of …". On desktop use Escape (closes the topmost
    # dialog/menu); real back-navigation there is handled by the hard-reset replay
    # tier, so a non-climbing Escape is harmless — it just must not crash the run.
    if key == "back" and str(getattr(env, "vm_platform", "")).lower() != "android":
        key = "esc"
    return env.step({"action_type": "PRESS", "parameters": {"key": key}}, pause=pause)


def _click(env, x: int, y: int, pause: float = DEFAULT_PAUSE) -> Dict[str, Any]:
    return env.step(
        {"action_type": "CLICK", "parameters": {"x": int(x), "y": int(y), "button": "left"}},
        pause=pause,
    )


class VisualBacktracker:
    """Drives the VM back to a target visual state.

    Parameters
    ----------
    env : DesktopGUIGenEnv-like — exposes ``step(action_dict, pause)`` returning
          obs with ``screenshot`` (PNG bytes).
    perception : VisualPerception — to re-detect/name back controls (Tier 1).
    registry : VisualStateRegistry — to compute the current state_id.
    ssim_fn : callable(path_a, path_b) -> float — SSIM arrival check.
    relaunch_fn : optional callable() -> obs — hard reset (Tier 2).
    """

    def __init__(self, env, perception, registry, ssim_fn: Callable[[str, str], float],
                 relaunch_fn: Optional[Callable[[], Dict[str, Any]]] = None,
                 ssim_threshold: float = SSIM_ARRIVE_THRESHOLD,
                 same_page_fn: Optional[Callable[[bytes, bytes], bool]] = None,
                 on_app_fn: Optional[Callable[[bytes], bool]] = None,
                 goto_resolver: Optional[Callable[..., Optional[List[int]]]] = None):
        self.env = env
        self.perception = perception
        self.registry = registry
        self.ssim_fn = ssim_fn
        self.relaunch_fn = relaunch_fn
        self.ssim_threshold = ssim_threshold
        # [SCROLL-MAP CHANGE 18] optional (name, template, stale_xy, obs) ->
        # live screen center for a BELOW-FOLD replayed click: resolve the target
        # by NAME on the engine's region map instead of raw scroll-replay +
        # stored coordinates. None = feature off (old behaviour untouched).
        self.goto_resolver = goto_resolver
        # Optional semantic arrival fallback: the parent page's DATA often changed
        # since it was registered (settings home shows different live values, a
        # list grew a row), so a strict SSIM never confirms arrival even though we
        # ARE back on the page — this was the reviewer's #1 backtrack failure
        # (settings parent failed 10x). When SSIM falls short we ask the VLM
        # page-identity judge whether the current screen is the SAME functional
        # page as the target screenshot, and accept that as arrival.
        self.same_page_fn = same_page_fn
        # Optional focus check: stop pressing BACK the instant we leave the app so
        # Tier 0 cannot overshoot the parent into the launcher/recents (which would
        # then force an expensive hard reset).
        self.on_app_fn = on_app_fn
        # The state_id we are CURRENTLY backtracking toward — set at the top of
        # ``backtrack_to`` for the duration of one call, read by ``_arrived`` so the
        # lenient ``same_page_fn`` fallback can be gated against the registry's own
        # (pHash) identity: if the live frame confidently IS a DIFFERENT known
        # state, it is a sibling page, not "the target page with changed data", so
        # we must NOT accept it as arrival. None when unknown (no gate applied).
        self._target_state_id: Optional[str] = None

    # ── arrival check ────────────────────────────────────────────────────
    @staticmethod
    def _phash_distance(shot_a: bytes, target_path: str) -> Optional[int]:
        """State-id-space pHash Hamming distance between a live frame and a
        target screenshot file, or None if it can't be computed. Uses the SAME
        crop as the registry's state identity so the two agree on what is 'the
        same page'."""
        try:
            import imagehash
            from gui_rewalk.src.core.graph.state_graph import StateGraph
            with open(target_path, "rb") as f:
                tgt_bytes = f.read()
            ph_a = imagehash.hex_to_hash(StateGraph.compute_visual_state_id(shot_a))
            ph_t = imagehash.hex_to_hash(StateGraph.compute_visual_state_id(tgt_bytes))
            return ph_a - ph_t
        except Exception:
            return None

    def _arrived(self, obs: Dict[str, Any], target_screenshot_path: str) -> bool:
        if not target_screenshot_path or not os.path.exists(target_screenshot_path):
            return False
        shot = obs.get("screenshot")
        if not shot:
            return False
        tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        try:
            tmp.write(shot)
            tmp.close()
            if self.ssim_fn(tmp.name, target_screenshot_path) >= self.ssim_threshold:
                # SSIM says "same", but visually near-identical SIBLING tabs pass
                # SSIM while being a DIFFERENT page (the mis-attribution bug). Gate
                # an outright SSIM accept on a tight pHash match; if pHash is far,
                # fall through to the VLM same-page judge instead of trusting SSIM
                # alone — so a different-tab collision can't be accepted as arrival
                # while a genuine same-page-with-changed-data return still confirms.
                dist = self._phash_distance(shot, target_screenshot_path)
                if dist is None or dist <= ARRIVE_PHASH_GATE:
                    return True
                logger.info("backtrack: SSIM passed but pHash distance %d > %d "
                            "(likely a different sibling page) — deferring to "
                            "page-identity judge before accepting arrival", dist,
                            ARRIVE_PHASH_GATE)
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        # SSIM fell short (or was overruled by the pHash gate) — the page's live
        # data may simply have changed, OR a sibling-tab SSIM collision needs the
        # semantic judge to adjudicate. Confirm via the same-page judge if
        # available (one VLM call, only on this near-miss path so it is cheap).
        #
        # REGISTRY-IDENTITY GATE (coverage fix — the visual_engine frontier
        # thrash): the same_page_fn (the VLM page-identity judge) is intentionally
        # lenient — it merges "same functional page, different DATA" (1 alarm vs 2,
        # a list that grew a row). But sibling pages that merely SHARE the app
        # chrome (a bottom tab-bar: contacts' Fix&manage tab vs the Contacts-home
        # tab; a clock's Alarm/Timer/Stopwatch) ALSO read as "same functional page"
        # to it, so it false-confirms arrival on the WRONG page. When that happens
        # to the dequeue→backtrack path, the engine re-registers the wrong frame,
        # the dequeued node's candidates are never consumed, and it re-dequeues the
        # same target forever (observed: android_contacts thrash-guarded out at 7
        # nodes / 26 empty frontier moves; node 9e9d52d4 "Fix & manage" and its
        # entire deep Settings subtree — Settings/Import/Blocked — never explored).
        # The registry's pHash identity does NOT confuse these siblings (their
        # state-id pHash distance is >> the tight threshold — measured >=20 across
        # every contacts page-pair), so before trusting the lenient judge we ask
        # the registry what this frame actually IS: if it confidently identifies as
        # a known state OTHER than our target, it is a different page and we REJECT
        # arrival outright. The legitimate "same page, data changed" case is NOT
        # rejected — changed data means the frame does NOT tight-match the old
        # target screenshot either, so identify() returns None and the judge still
        # adjudicates. General: pure identity math, nothing app-specific.
        if (self.registry is not None
                and self._target_state_id is not None):
            try:
                actual_id = self.registry.identify(shot)
            except Exception as e:
                logger.debug("backtrack: registry identify failed (%s)", e)
                actual_id = None
            # SPEED short-circuit (judge-call elimination): identify() is the FREE
            # pHash identity (~1ms, no VLM). When it confidently maps the live frame
            # to a known state we trust THAT verdict and skip the ~10s same-page VLM
            # call entirely — only an AMBIGUOUS frame (identify()==None) still pays
            # for the judge. This is the dominant repeat case: a backtrack returns
            # to a parent we have already registered, so the frame tight-matches it.
            #   * identifies AS the target  -> arrived, FREE (this is the new save —
            #     previously this confident return still fired the VLM judge);
            #   * identifies as a DIFFERENT known state -> a sibling page sharing app
            #     chrome -> reject, FREE (preserves b44ee00e/aa9f8218: the lenient
            #     judge must NOT false-confirm arrival here).
            # Both are equivalent-or-STRICTER than the VLM: identify() uses the TIGHT
            # pHash threshold (+SSIM), so a confident match is a genuine duplicate.
            # The legitimate "same page, data merely changed" return does NOT
            # tight-match the old screenshot, so identify() returns None and the
            # judge below still adjudicates — no regression of the data-change path.
            if actual_id is not None:
                if actual_id == self._target_state_id:
                    logger.info(
                        "backtrack: live frame confidently identifies as the target "
                        "state %s (pHash) — arrival confirmed WITHOUT a VLM same-page "
                        "call", actual_id)
                    return True
                logger.info(
                    "backtrack: live frame confidently identifies as state %s, NOT "
                    "the target %s (a sibling page sharing app chrome) — rejecting "
                    "the lenient same-page arrival WITHOUT a VLM call (no thrash)",
                    actual_id, self._target_state_id)
                return False
        if self.same_page_fn is not None:
            try:
                with open(target_screenshot_path, "rb") as f:
                    target_bytes = f.read()
            except OSError:
                return False
            try:
                if self.same_page_fn(target_bytes, shot):
                    logger.info("backtrack: arrival confirmed by page-identity "
                                "judge (SSIM below threshold, same functional page)")
                    return True
            except Exception as e:
                logger.debug("backtrack: same-page arrival check failed (%s)", e)
        return False

    def _left_app(self, obs: Dict[str, Any]) -> bool:
        """True iff a focus check is wired AND the current frame is off-app."""
        if self.on_app_fn is None:
            return False
        shot = obs.get("screenshot") if isinstance(obs, dict) else None
        if not shot:
            return False
        try:
            return not self.on_app_fn(shot)
        except Exception:
            return False

    # ── tiers ────────────────────────────────────────────────────────────
    def _tier_back_stack(self, target_path: str,
                         current_obs: Optional[Dict[str, Any]] = None
                         ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Tier 0: climb the back-stack with repeated BACK presses.

        Press BACK (KEYCODE_BACK on Android, Escape elsewhere) up to
        ``MAX_BACK_PRESSES`` times, checking arrival at the target screenshot
        after EACH press. A single press only undoes one navigation level, so the
        original one-shot Escape could not return from a 3-deep category to the
        Settings home — the frontier then died (reviewer finding #1). Checking
        arrival after every press lets us stop the instant we hit the target and
        climb an arbitrary-depth stack otherwise.

        Also short-circuits when we are ALREADY at the target (a no-op backtrack,
        e.g. a self-loop click) so we don't needlessly press BACK off the page.
        """
        # already there? (covers self-loops and idempotent re-registers)
        if current_obs is not None and self._arrived(current_obs, target_path):
            logger.info("backtrack: already at target (no BACK needed)")
            return True, current_obs
        obs = current_obs
        for press in range(MAX_BACK_PRESSES):
            obs = _press(self.env, "back", pause=BACK_SETTLE_PAUSE)
            if self._arrived(obs, target_path):
                logger.info("backtrack: BACK x%d reached target", press + 1)
                return True, obs
            # Overshoot guard: if this BACK press took us OUT of the app
            # (launcher/recents/home), stop hammering BACK — further presses only
            # go deeper into the OS. Hand off to the next tier (which can relaunch
            # + replay) instead of walking off into the launcher. (reviewer #1:
            # Tier 0 overshooting the parent forced needless hard resets.)
            if self._left_app(obs):
                logger.info("backtrack: BACK x%d left the app — stop pressing, "
                            "defer to back-control/hard-reset tier", press + 1)
                break
        return False, obs

    def _tier_back_control(self, target_path: str, obs: Dict[str, Any],
                           max_attempts: int = 3) -> Tuple[bool, Optional[Dict[str, Any]]]:
        for attempt in range(max_attempts):
            shot = obs.get("screenshot")
            if not shot:
                break
            elements = self.perception.detect_and_name(shot)
            back = next(
                (e for e in elements
                 if any(p in (e.name or "").strip().lower() for p in BACK_PATTERNS)),
                None,
            )
            if back is None:
                break
            logger.info("backtrack: clicking back control '%s' @%s (try %d)",
                        back.name, back.center, attempt + 1)
            obs = _click(self.env, back.center[0], back.center[1])
            if self._arrived(obs, target_path):
                return True, obs
        return False, obs

    def _relaunch_with_retry(self) -> Optional[Dict[str, Any]]:
        """Relaunch the app, retrying ONCE if the first launch yields no usable
        frame (priority-3: a relaunch occasionally returns before the app window
        is up — 'app did not appear' — and a single clean retry recovers it
        instead of burning a whole hard-reset attempt)."""
        for attempt in range(2):
            try:
                obs = self.relaunch_fn()
            except Exception as e:
                logger.warning("backtrack: relaunch raised (%s); retry", e)
                obs = None
            if isinstance(obs, dict) and obs.get("screenshot"):
                return obs
            logger.info("backtrack: relaunch produced no frame (attempt %d) — "
                        "retrying", attempt + 1)
            time.sleep(BACK_SETTLE_PAUSE)
        return obs if isinstance(obs, dict) else None

    def _replay_once(self, action_path: List[Dict[str, Any]],
                     replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None
                     ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Relaunch to root and replay ``action_path``, CLOSED-LOOP.

        Priority-3 fix: the old replay tapped stored pixel coords captured at a
        DIFFERENT scroll offset, so step k mis-tapped and every later step
        compounded — only discovered minutes later by the end-only arrival check.
        Now, for each CLICK we:
          * template-relocate the element's saved appearance into the LIVE frame
            (scroll-locate first if it was below the fold) and click the LIVE
            center — exactly what the forward path does (~80ms, no VLM); and
          * gate the step with ONE cheap PageIdentityJudge.same_page call against
            the stored post-step screenshot — if the live frame is a DIFFERENT
            page the chain has derailed, so we stop early and let the caller fall
            back rather than finish a broken replay.

        ``replay_hints`` is a parallel list (same length as ``action_path``) of
        per-step ``{"template": ndarray|None, "post_shot": bytes|None,
        "scroll_steps": int}`` for CLICK steps (None for SCROLL/PRESS). When it
        is absent the method degrades to the old raw-coord replay (back-compat).

        Returns ``(obs, derailed)``. ``derailed`` is True iff a per-step same-page
        gate said the chain went off the expected path.
        """
        obs = self._relaunch_with_retry()
        if obs is None:
            return None, False
        return self._replay_steps(action_path, replay_hints, obs)

    def _replay_steps(self, action_path: List[Dict[str, Any]],
                      replay_hints: Optional[List[Optional[Dict[str, Any]]]],
                      obs: Dict[str, Any]
                      ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """CLOSED-LOOP forward replay of ``action_path`` from the LIVE ``obs``.

        Factored out of ``_replay_once`` so both the hard-reset tier (which
        relaunches first) and the cheap-ancestor tier (which BACKs to a common
        ancestor and replays only the divergent suffix) share the same per-step
        template-relocate retargeting and same-page derail tripwire. The caller
        owns getting to the right starting frame; this method NEVER relaunches.

        Returns ``(obs, derailed)``; ``derailed`` is True iff a per-step
        same-page gate said the chain went off the expected path.
        """
        from . import visual_relocate as _reloc
        hints = replay_hints or []
        for i, act in enumerate(action_path):
            hint = hints[i] if i < len(hints) else None
            act_to_run = act
            # CLOSED-LOOP CLICK: relocate the saved appearance in the live frame
            # so the click lands on the ELEMENT wherever it now sits, instead of
            # tapping the stale pixel coordinate that was captured at a different
            # scroll offset / layout (priority-3: raw-coord replay mis-tapped on
            # deep pages and every later step compounded). Fall back to the raw
            # coordinate only when no confident template match exists.
            # [SCROLL-MAP CHANGE 18] BELOW-FOLD replayed click: raw scroll-replay
            # + the stored-coordinate fallback below is the stale-center bug
            # class (CHANGE 17). When the engine wired a map resolver, resolve
            # the step's target by NAME on the region map (scroll-to-top + servo
            # + row-OCR gate inside); an unresolvable target DERAILS the replay
            # (fail-closed) instead of clicking a stale coordinate.
            resolved_by_map = False
            if (isinstance(act, dict) and act.get("action_type") == "CLICK"
                    and hint and self.goto_resolver is not None
                    and int(hint.get("scroll_steps", 0) or 0) > 0):
                p0 = act.get("parameters", {}) or {}
                try:
                    live = self.goto_resolver(
                        hint.get("name", ""), hint.get("template"),
                        (int(p0.get("x", 0) or 0), int(p0.get("y", 0) or 0)), obs)
                except Exception as e:
                    logger.debug("backtrack-replay: map resolver raised (%s)", e)
                    live = None
                if live is None:
                    logger.info("backtrack-replay: step %d below-fold target '%s' "
                                "unresolvable on the map — derailed (fail-closed)",
                                i, hint.get("name", ""))
                    return obs, True
                p = dict(p0)
                p["x"], p["y"] = int(live[0]), int(live[1])
                logger.info("backtrack-replay: step %d map-resolved '%s' -> %s",
                            i, hint.get("name", ""), live)
                act_to_run = {"action_type": "CLICK", "parameters": p}
                resolved_by_map = True
            if (not resolved_by_map
                    and isinstance(act, dict) and act.get("action_type") == "CLICK"
                    and hint and hint.get("template") is not None):
                shot = obs.get("screenshot") if isinstance(obs, dict) else None
                live = None
                if shot:
                    p0 = act.get("parameters", {}) or {}
                    stale_xy = (p0.get("x"), p0.get("y"))
                    hit = None
                    try:
                        # Prefer a LOCAL match around the element's last-known
                        # coordinate: on desktop many controls look identical (a
                        # row of "On" toggles, repeated toolbar icons), so a global
                        # match picks the wrong instance ~1/3 of the time; the right
                        # one is near where it was. Falls back to a GLOBAL match
                        # (the element genuinely moved far, e.g. a relocated list
                        # row after a relaunch) before giving up to the raw coord.
                        if (isinstance(stale_xy[0], (int, float))
                                and isinstance(stale_xy[1], (int, float))):
                            hit = _reloc.relocate_near(
                                hint["template"], shot,
                                (int(stale_xy[0]), int(stale_xy[1])))
                        if hit is None:
                            hit = _reloc.relocate(hint["template"], shot)
                    except Exception:
                        hit = None
                    if hit is not None:
                        live = [int(hit[0]), int(hit[1])]
                if live is not None:
                    p = dict(act.get("parameters", {}))
                    if [p.get("x"), p.get("y")] != live:
                        logger.info("backtrack-replay: retarget step %d %s -> %s",
                                    i, (p.get("x"), p.get("y")), live)
                    p["x"], p["y"] = live[0], live[1]
                    act_to_run = {"action_type": "CLICK", "parameters": p}
                else:
                    logger.debug("backtrack-replay: step %d no template match — "
                                 "falling back to stored coordinate %s", i,
                                 (act.get("parameters", {}) or {}).get("x"))
            try:
                obs = self.env.step(act_to_run, pause=DEFAULT_PAUSE)
            except Exception as e:
                logger.warning("backtrack: replay action failed: %s", e)
                return obs, False
            # PER-STEP same-page TRIPWIRE (only when we have a stored post-step
            # frame and the judge is wired): catch derailment at step k, not at
            # the end of a 9-step chain.
            if (hint and hint.get("post_shot") and self.same_page_fn is not None
                    and isinstance(obs, dict) and obs.get("screenshot")):
                try:
                    if not self.same_page_fn(hint["post_shot"], obs["screenshot"]):
                        logger.info("backtrack-replay: step %d landed on a "
                                    "DIFFERENT page than recorded — derailed, "
                                    "stopping replay early", i)
                        return obs, True
                except Exception as e:
                    logger.debug("backtrack-replay: same-page gate failed (%s)", e)
        return obs, False

    # ── cheap-ancestor (Tier 1.5) ────────────────────────────────────────
    # Two CLICK steps count as the SAME navigation step if their centers are
    # within this many px — the same row re-tapped at a slightly different
    # scroll offset (relocate jitter) must not split the prefix.
    CLICK_SAME_TOL = 36

    @classmethod
    def _same_action(cls, a: Any, b: Any) -> bool:
        """VLM-free structural equality of two path actions.

        CLICK: same type AND centers within ``CLICK_SAME_TOL`` px (tolerates
        relocate/scroll-offset jitter on the same row). PRESS: same key.
        SCROLL: same direction. This is pure path math (allowed), not a UI
        heuristic.
        """
        if not (isinstance(a, dict) and isinstance(b, dict)):
            return False
        at = a.get("action_type")
        if at != b.get("action_type"):
            return False
        pa = a.get("parameters", {}) or {}
        pb = b.get("parameters", {}) or {}
        if at == "CLICK":
            try:
                dx = abs(float(pa.get("x", 0)) - float(pb.get("x", 0)))
                dy = abs(float(pa.get("y", 0)) - float(pb.get("y", 0)))
            except (TypeError, ValueError):
                return False
            return dx <= cls.CLICK_SAME_TOL and dy <= cls.CLICK_SAME_TOL
        if at == "PRESS":
            return str(pa.get("key", "")) == str(pb.get("key", ""))
        if at == "SCROLL":
            return str(pa.get("direction", "")) == str(pb.get("direction", ""))
        # unknown action type: equal only if the whole dict matches
        return a == b

    @classmethod
    def _common_prefix_len(cls, a: Optional[List[Dict[str, Any]]],
                           b: Optional[List[Dict[str, Any]]]) -> int:
        """Length of the longest common action prefix (the LCA depth)."""
        a = a or []
        b = b or []
        n = 0
        for x, y in zip(a, b):
            if cls._same_action(x, y):
                n += 1
            else:
                break
        return n

    def _tier_cheap_ancestor(
            self, target_path: str,
            current_path: Optional[List[Dict[str, Any]]],
            current_obs: Optional[Dict[str, Any]],
            action_path: List[Dict[str, Any]],
            replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None
            ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Tier 1.5: BACK to the common ancestor, then replay the suffix.

        Climbs the LIVE back-stack only ``len(current_path) - L`` presses (L =
        longest common prefix with the target's ``action_path``), which lands
        on a shared ancestor page, then forward-replays only ``action_path[L:]``
        with the parallel ``replay_hints[L:]`` from that page. The process stays
        warm — no pm-clear, back-stack preserved — so it is far cheaper than the
        Tier-2 hard reset for deep apps. Degrades gracefully (L==0 still climbs
        to root and replays the full path, which keeps the process warm).

        Returns (arrived, obs); on any failure returns (False, obs) so the
        caller falls through to the hard-reset tier.
        """
        if not current_path:
            return False, current_obs
        L = self._common_prefix_len(current_path, action_path)
        n_back = len(current_path) - L
        if n_back <= 0:
            # already at/below the target's branch — no shared climb helps here.
            return False, current_obs
        obs = current_obs
        presses = min(n_back, MAX_BACK_PRESSES)
        for _ in range(presses):
            obs = _press(self.env, "back", pause=BACK_SETTLE_PAUSE)
            # Overshoot guard: stop the instant we leave the app (climbed past
            # the ancestor into launcher/recents) — defer to hard reset.
            if self._left_app(obs):
                logger.info("cheap-backtrack: BACK climb left the app (L=%d) — "
                            "deferring to hard reset", L)
                return False, obs
        # forward-replay ONLY the divergent suffix from the live ancestor frame.
        suffix = action_path[L:]
        suffix_hints = (replay_hints or [])[L:] if replay_hints else None
        if not isinstance(obs, dict) or not obs.get("screenshot"):
            return False, obs
        obs, derailed = self._replay_steps(suffix, suffix_hints, obs)
        if obs is None:
            return False, None
        if derailed:
            logger.info("cheap-backtrack: suffix replay derailed (L=%d)", L)
            return False, obs
        if self._arrived(obs, target_path):
            logger.info("cheap-backtrack: BACK x%d to common ancestor (L=%d), "
                        "forward-replayed %d suffix steps -> arrived",
                        presses, L, len(suffix))
            return True, obs
        logger.info("cheap-backtrack: BACK x%d to common ancestor (L=%d), "
                    "replayed %d suffix steps but arrival check failed — "
                    "deferring to hard reset", presses, L, len(suffix))
        return False, obs

    def _tier_hard_reset(self, target_path: str,
                         action_path: List[Dict[str, Any]],
                         max_attempts: int = 2,
                         replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None
                         ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Tier 2: kill/relaunch the app and replay the path to the target.

        Retried up to ``max_attempts`` times: a single transient mis-tap (a slow
        animation, a one-frame popup) during replay can land us off-target, and a
        clean second relaunch+replay usually recovers — cheaper than abandoning
        the whole subtree as unreachable. Arrival is SSIM-verified, so a retry is
        only spent when the first replay genuinely missed. Replay is closed-loop
        (per-step template-relocate + same-page tripwire) when ``replay_hints``
        are supplied (priority-3).
        """
        if self.relaunch_fn is None:
            logger.warning("backtrack: no relaunch_fn; hard reset unavailable")
            return False, None
        obs = None
        for attempt in range(max_attempts):
            logger.info("backtrack: hard reset + replay %d actions (attempt %d/%d)",
                        len(action_path), attempt + 1, max_attempts)
            obs, derailed = self._replay_once(action_path, replay_hints)
            if obs is None:
                continue
            if self._arrived(obs, target_path):
                logger.info("backtrack: hard reset replay reached target")
                return True, obs
            if derailed:
                # a per-step gate already told us the chain went wrong — a clean
                # retry of the SAME path will likely derail the same way; spend
                # the remaining attempt only if there is one, else stop early.
                logger.info("backtrack: replay derailed mid-chain")
        logger.warning("backtrack: hard reset replay did not reach target after "
                       "%d attempt(s)", max_attempts)
        return False, obs

    # ── public API ───────────────────────────────────────────────────────
    def backtrack_to(self, target_state_id: str, target_screenshot_path: str,
                     action_path_from_root: List[Dict[str, Any]],
                     current_obs: Optional[Dict[str, Any]] = None,
                     replay_hints: Optional[List[Optional[Dict[str, Any]]]] = None,
                     current_path: Optional[List[Dict[str, Any]]] = None,
                     current_replay_hints: Optional[List] = None
                     ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Try tiers in order; return (success, obs) at the target state.

        Tier 0   repeated BACK (climb the back-stack, arrival-checked each press),
        Tier 1   VLM-detected back/close/home control,
        Tier 1.5 cheap ancestor — BACK to the common ancestor of ``current_path``
                 and the target path, then forward-replay only the suffix (keeps
                 the app warm, no pm-clear); needs ``current_path``,
        Tier 2   hard reset + replay of ``action_path_from_root`` (retried),
                 closed-loop when ``replay_hints`` are supplied (priority-3).

        ``current_path`` / ``current_replay_hints`` describe the engine's LIVE
        position (where we are RIGHT NOW), used only by Tier 1.5; when absent
        that tier no-ops and we fall straight through to the hard reset.

        ORDER NOTE (coverage fix): when a usable ``current_path`` is supplied the
        cheap-ancestor tier runs BEFORE the blind Tier-0 back-stack climb. The
        old order ran Tier 0 first, and its blind BACK-hammering (up to
        ``MAX_BACK_PRESSES``) OVERSHOOTS the common ancestor and DESYNCS the
        back-stack the cheap tier depends on — so whenever the return needed
        "BACK to the ancestor THEN replay a suffix" (the common deep-page case),
        Tier 0 corrupted the stack, failed, and the run fell straight through to
        the expensive pm-clear hard reset. The cheap tier's LCA climb is a
        PRECISE, path-aware superset of Tier 0's climb (pure-ancestor returns
        replay a zero-length suffix, i.e. it IS the back-stack climb but with the
        exact press count), so running it first both fires it far more often and
        stops Tier 0 from sabotaging it. The "already at target" no-op
        short-circuit still happens first (inside the cheap tier when a
        ``current_obs`` is given, else inside Tier 0), and Tier 0 remains the
        fallback when ``current_path`` is absent or the cheap tier defers.
        """
        # Remember the target identity for ``_arrived``'s registry-identity gate
        # (rejects a lenient same-page arrival that landed on a DIFFERENT known
        # state — a sibling page sharing app chrome). Cleared in ``finally`` so a
        # later same-page-only arrival check (e.g. a parent re-register) is never
        # gated by a stale target.
        self._target_state_id = target_state_id
        try:
            # already at the target? (self-loops / idempotent re-registers) —
            # cheapest possible: no BACK, no replay. Honour it before any climb
            # regardless of which tier order we take below.
            if current_obs is not None and self._arrived(current_obs, target_screenshot_path):
                logger.info("backtrack: already at target (no backtrack needed)")
                return True, current_obs

            # Tier 1.5 FIRST when we know our live path: a precise LCA climb beats
            # the blind Tier-0 climb and avoids the hard reset entirely.
            if current_path:
                ok, obs15 = self._tier_cheap_ancestor(
                    target_screenshot_path, current_path, current_obs,
                    action_path_from_root or [], replay_hints=replay_hints)
                if ok:
                    return True, obs15
                # cheap tier deferred (overshoot/derail/arrival miss); its last
                # frame feeds the remaining tiers so they don't start from a stale obs.
                current_obs = obs15 if obs15 is not None else current_obs

            ok, obs = self._tier_back_stack(target_screenshot_path, current_obs)
            if ok:
                return True, obs
            ok, obs = self._tier_back_control(target_screenshot_path, obs or current_obs or {})
            if ok:
                return True, obs
            # Tier 1.5 fallback: when no current_path was supplied above, try it now
            # from whatever frame Tier 0/1 left us on (degrades to a root replay).
            if not current_path:
                ok, obs2 = self._tier_cheap_ancestor(
                    target_screenshot_path, current_path, obs or current_obs,
                    action_path_from_root or [], replay_hints=replay_hints)
                if ok:
                    return True, obs2
            return self._tier_hard_reset(
                target_screenshot_path, action_path_from_root or [],
                replay_hints=replay_hints)
        finally:
            self._target_state_id = None
