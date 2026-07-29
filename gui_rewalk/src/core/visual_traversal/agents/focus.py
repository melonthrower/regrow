"""Visual-traversal agent role implementation."""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import numpy as np

from .common import _img_arr, _norm_fn, _parse_json
from ..prompts.navigation import APP_FOCUS_PROMPT, build_app_focus_prompt
logger = logging.getLogger(__name__)

class AppFocusGuard:
    """VLM guard: 'are we still inside the target app?'.

    The engine calls this after each observation. If the screen has left the
    target app (launcher/home, recents, power menu, a crash dialog, or a
    DIFFERENT app), the engine relaunches the target app instead of recording
    the off-app screen as a graph node — exactly the off-app junk the a11y
    traversal produced. App-internal sub-pages/dialogs stay on_app=true.

    Fails OPEN (assumes on-app) on any VLM error so a flaky judge never blocks
    legitimate exploration.
    """

    def __init__(self, agent, app_name: str, cache=None, is_touch: bool = True,
                 ledger=None):
        self.agent = agent
        self.app_name = app_name or "(目标应用)"
        self.cache = cache
        self.is_touch = is_touch
        self.ledger = ledger
        self.last_kind = "unknown"
        self.last_reason = ""

    @staticmethod
    def _normalize_kind(kind: str, on_app: bool) -> str:
        if on_app:
            return "on_app"
        value = str(kind or "").strip().lower()
        allowed = {
            "target_missing", "crash_dialog", "external_app",
            "system_overlay", "unknown",
        }
        return value if value in allowed else "unknown"

    def _judge(self, screenshot_bytes: bytes, context=None):
        if self.agent is None:
            return True, "on_app", "no agent"
        prompt = build_app_focus_prompt(self.app_name, context)
        images = []
        previous = (context or {}).get("previous_screenshot")
        if previous:
            images.append(_img_arr(previous))
        images.append(_img_arr(screenshot_bytes))
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "app_focus", prompt, images, self.ledger)
        except Exception as e:
            logger.warning("app-focus guard failed: %s", e)
            return True, "on_app", "vlm error"  # fail open
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("on_app", True))
            reason = str(parsed.get("reason", ""))[:120]
            kind = self._normalize_kind(parsed.get("kind", ""), verdict)
            if not verdict:
                logger.info("app-focus: OFF-APP kind=%s (%s)", kind, reason[:60])
            return verdict, kind, reason
        return True, "on_app", "unparseable"  # fail open

    def on_app(self, screenshot_bytes: bytes, context=None) -> bool:
        # Priority-4: cache by frame pHash. on_app fired on EVERY observation incl.
        # every scroll swipe (~296 calls/run); identical frames are the same
        # screen so a content-addressed verdict is exact, not approximate.
        # A transition-aware judgment also depends on the source screenshot and
        # action, so the frame-only pHash cache is not a valid key for that case.
        result = (
            self._judge(screenshot_bytes, context)
            if context else
            (self.cache.get_on_app(
                screenshot_bytes, lambda: self._judge(screenshot_bytes))
             if self.cache is not None else self._judge(screenshot_bytes))
        )
        if isinstance(result, tuple) and len(result) == 3:
            verdict, kind, reason = result
            self.last_kind = str(kind or "unknown")
            self.last_reason = str(reason or "")
            return bool(verdict)
        # Compatibility with a cache populated by a historical boolean caller.
        verdict = bool(result)
        self.last_kind = "on_app" if verdict else "unknown"
        self.last_reason = "cached boolean verdict"
        return verdict


# ── Exploration memory (semantic, cross-page) ─────────────────────────────
