"""VLM choice of the next exploration target."""

from __future__ import annotations

import logging
from typing import Any, Dict

from .common import _img_arr, _parse_json
from ..prompts.exploration import build_explorer_prompt

logger = logging.getLogger(__name__)


class ExplorerAgent:
    """Choose one prompt-local target; durable identities stay framework-owned."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger
        self.last_reason = ""

    def choose(self, screenshot_bytes: bytes, context: Dict[str, Any], *,
               platform: str) -> Dict[str, Any]:
        self.last_reason = ""
        allowed = {
            str(item.get("choice_id") or "")
            for item in (context.get("choices") or [])
            if isinstance(item, dict) and str(item.get("choice_id") or "")
        }
        if self.agent is None or not screenshot_bytes or not allowed:
            self.last_reason = "explorer unavailable"
            return {}
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "explorer",
                build_explorer_prompt(context, platform=platform),
                [_img_arr(screenshot_bytes)], self.ledger, max_attempts=1)
        except Exception as exc:
            logger.warning("explorer decision failed: %s", exc)
            self.last_reason = f"explorer failed: {exc}"[:200]
            return {}
        parsed = _parse_json(response)
        if not isinstance(parsed, dict):
            self.last_reason = "invalid explorer response"
            return {}
        decision = str(parsed.get("decision") or "").strip().upper()
        choice_id = str(parsed.get("choice_id") or "").strip()
        action = parsed.get("action")
        if decision == "DONE":
            return {"decision": "DONE", "action": {}, "choice_id": ""}
        if decision != "EXECUTE" or not isinstance(action, dict):
            self.last_reason = "explorer returned an invalid decision"
            return {}
        action_type = str(action.get("action_type") or "").strip()
        mobile = str(platform or "").casefold() in {
            "android", "mobile", "androidworld", "mobileworld",
        }
        mobile_types = {
            "click", "double_tap", "long_press", "input_text",
            "navigate_back", "navigate_home", "keyboard_enter", "swipe", "wait",
        }
        desktop_types = {
            "MOVE_TO", "CLICK", "RIGHT_CLICK", "DOUBLE_CLICK", "DRAG_TO",
            "TYPING", "PRESS", "HOTKEY", "SCROLL", "WAIT",
        }
        normalized_type = action_type.casefold() if mobile else action_type.upper()
        if normalized_type not in (mobile_types if mobile else desktop_types):
            self.last_reason = "explorer returned an invalid platform action"
            return {}
        targeted = ({"click", "double_tap", "long_press", "input_text"}
                    if mobile else
                    {"MOVE_TO", "CLICK", "RIGHT_CLICK", "DOUBLE_CLICK"})
        if normalized_type in targeted and choice_id not in allowed:
            self.last_reason = "targeted action lacks a supplied choice"
            return {}
        if normalized_type not in targeted and choice_id:
            self.last_reason = "non-targeted action must not select a choice"
            return {}
        normalized_action = dict(action)
        normalized_action["action_type"] = normalized_type
        return {
            "decision": "EXECUTE", "action": normalized_action,
            "choice_id": choice_id,
        }
