"""Visual backtracking — return to a prior state without an a11y tree.

The existing engine's backtrack tiers all scan the a11y tree, so they can't
be reused. This module replaces them with three pure-visual tiers, each
verified by SSIM against the target state's screenshot:

  Tier 0  Escape            — dismiss a transient menu/dialog/overlay.
  Tier 1  VLM back control  — re-perceive the screen and click a back/close/
                              home control found among the named elements.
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


def _press(env, key: str, pause: float = DEFAULT_PAUSE) -> Dict[str, Any]:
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
                 ssim_threshold: float = SSIM_ARRIVE_THRESHOLD):
        self.env = env
        self.perception = perception
        self.registry = registry
        self.ssim_fn = ssim_fn
        self.relaunch_fn = relaunch_fn
        self.ssim_threshold = ssim_threshold

    # ── arrival check ────────────────────────────────────────────────────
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
            return self.ssim_fn(tmp.name, target_screenshot_path) >= self.ssim_threshold
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    # ── tiers ────────────────────────────────────────────────────────────
    def _tier_escape(self, target_path: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        obs = _press(self.env, "escape")
        if self._arrived(obs, target_path):
            logger.info("backtrack: Escape reached target")
            return True, obs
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

    def _tier_hard_reset(self, target_path: str,
                         action_path: List[Dict[str, Any]]) -> Tuple[bool, Optional[Dict[str, Any]]]:
        if self.relaunch_fn is None:
            logger.warning("backtrack: no relaunch_fn; hard reset unavailable")
            return False, None
        logger.info("backtrack: hard reset + replay %d actions", len(action_path))
        obs = self.relaunch_fn()
        for act in action_path:
            try:
                obs = self.env.step(act, pause=DEFAULT_PAUSE)
            except Exception as e:
                logger.warning("backtrack: replay action failed: %s", e)
                return False, obs
        ok = self._arrived(obs, target_path)
        return ok, obs

    # ── public API ───────────────────────────────────────────────────────
    def backtrack_to(self, target_state_id: str, target_screenshot_path: str,
                     action_path_from_root: List[Dict[str, Any]],
                     current_obs: Optional[Dict[str, Any]] = None) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Try tiers in order; return (success, obs) at the target state."""
        ok, obs = self._tier_escape(target_screenshot_path)
        if ok:
            return True, obs
        ok, obs = self._tier_back_control(target_screenshot_path, obs or current_obs or {})
        if ok:
            return True, obs
        return self._tier_hard_reset(target_screenshot_path, action_path_from_root or [])
