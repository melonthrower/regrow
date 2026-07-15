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
from ..prompts.navigation import APP_FOCUS_PROMPT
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
    def _normalize_kind(kind: str, reason: str, on_app: bool) -> str:
        if on_app:
            return "on_app"
        value = str(kind or "").strip().lower()
        allowed = {
            "target_missing", "crash_dialog", "external_app",
            "system_overlay", "unknown",
        }
        if value in allowed:
            return value
        # Compatibility for models that omit the new field but explain the
        # verdict correctly in ``reason``.
        text = str(reason or "").lower()
        if any(token in text for token in (
                "chrome", "browser", "浏览器", "文件管理器", "终端",
                "another app", "different app")):
            return "external_app"
        if any(token in text for token in (
                "崩溃", "无响应", "crash", "stopped responding")):
            return "crash_dialog"
        if any(token in text for token in (
                "权限", "允许", "permission", "allow", "deny", "账户弹窗")):
            return "system_overlay"
        if any(token in text for token in (
                "桌面", "主屏", "壁纸", "启动器", "无任何应用窗口",
                "no application window", "desktop", "home screen")):
            return "target_missing"
        return "unknown"

    def _judge(self, screenshot_bytes: bytes):
        if self.agent is None:
            return True, "on_app", "no agent"
        prompt = APP_FOCUS_PROMPT  # 一套通用, 不分平台/系统(不给 VLM 错的系统前提)
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "app_focus", prompt.format(app=self.app_name),
                [_img_arr(screenshot_bytes)], self.ledger)
        except Exception as e:
            logger.warning("app-focus guard failed: %s", e)
            return True, "on_app", "vlm error"  # fail open
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("on_app", True))
            reason = str(parsed.get("reason", ""))[:120]
            kind = self._normalize_kind(parsed.get("kind", ""), reason, verdict)
            if not verdict:
                logger.info("app-focus: OFF-APP kind=%s (%s)", kind, reason[:60])
            return verdict, kind, reason
        return True, "on_app", "unparseable"  # fail open

    def on_app(self, screenshot_bytes: bytes) -> bool:
        # Priority-4: cache by frame pHash. on_app fired on EVERY observation incl.
        # every scroll swipe (~296 calls/run); identical frames are the same
        # screen so a content-addressed verdict is exact, not approximate.
        result = (self.cache.get_on_app(
            screenshot_bytes, lambda: self._judge(screenshot_bytes))
                  if self.cache is not None else self._judge(screenshot_bytes))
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
