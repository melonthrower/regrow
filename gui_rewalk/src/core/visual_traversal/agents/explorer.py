"""Qwen-led choices over framework-observed traversal work."""

from __future__ import annotations

import logging
from typing import Any, Dict

from .common import _img_arr, _parse_json
from ..action_space import is_android, normalize_native_action
from ..prompts.exploration import (
    build_explorer_prompt,
    build_route_choice_prompt,
)

logger = logging.getLogger(__name__)


class ExplorerAgent:
    """Propose the next target while the framework validates and executes it."""

    def __init__(self, agent, ledger=None, coverage_reviewer=None):
        self.agent = agent
        self.ledger = ledger
        self.last_reason = ""
        self.last_raw_responses = []

    def _predict(self, role: str, prompt: str, screenshot_bytes: bytes, *,
                 use_response_cache: bool):
        from ..visual_cache import predict_mm_role
        response, *_ = predict_mm_role(
            self.agent,
            role,
            prompt,
            [_img_arr(screenshot_bytes)],
            self.ledger,
            max_attempts=1,
            use_response_cache=use_response_cache,
        )
        self.last_raw_responses.append(str(response or ""))
        return _parse_json(response)

    def choose(self, screenshot_bytes: bytes, context: Dict[str, Any], *,
               platform: str) -> Dict[str, Any]:
        self.last_reason = ""
        self.last_raw_responses = []
        entries = [
            dict(item) for item in context.get("function_entries") or []
            if isinstance(item, dict)
            and str(item.get("entry_id") or "")
            and str(item.get("target") or "")
        ]
        if self.agent is None or not screenshot_bytes or not entries:
            self.last_reason = "explorer unavailable"
            return {}
        allowed = {str(item["entry_id"]) for item in entries}
        feedback = ""
        for attempt in range(2):
            prompt_context = dict(context)
            prompt_context["function_entries"] = entries
            prompt_context["framework_feedback"] = feedback
            try:
                parsed = self._predict(
                    "explorer",
                    build_explorer_prompt(prompt_context, platform=platform),
                    screenshot_bytes,
                    use_response_cache=(attempt == 0),
                )
            except Exception as exc:
                logger.warning("explorer decision failed: %s", exc)
                self.last_reason = f"explorer failed: {exc}"[:200]
                return {}
            if not isinstance(parsed, dict):
                feedback = "回复不是合法 JSON 对象。请严格按给定格式重新判断。"
                continue
            if "selected_entry_id" not in parsed:
                feedback = "回复缺少 selected_entry_id。请重新选择或明确返回 null。"
                continue
            reason = str(parsed.get("reason") or "").strip()
            if not reason:
                feedback = "回复缺少 reason。请说明选择依据或当前无法执行的可见原因。"
                continue
            raw_selected = parsed.get("selected_entry_id")
            selected = str(raw_selected or "").strip()
            if raw_selected is None or not selected:
                if attempt == 0:
                    feedback = (
                        "当前仍有待探索入口。请根据最新截图再次检查；如果它们确实都不属于当前前景界面、"
                        "被遮挡或无法可靠执行，可以继续返回 null，并具体说明截图证据。"
                    )
                    continue
                self.last_reason = f"Qwen declined current entries: {reason}"[:200]
                return {
                    "selected_entry_id": None,
                    "next_action": None,
                    "reason": reason,
                }
            if selected not in allowed:
                feedback = (
                    f"selected_entry_id={selected!r} 不在本次候选中。"
                    f"只能选择 {sorted(allowed)} 或返回 null。"
                )
                continue
            action_name = "click" if is_android(platform) else "CLICK"
            action, action_error = normalize_native_action(
                {"action_type": action_name}, platform=platform)
            if action_error or action is None:
                self.last_reason = str(
                    action_error or "invalid click action")
                return {}
            return {
                "selected_entry_id": selected,
                "next_action": {
                    "action": action,
                    "choice_id": selected,
                    "reason": reason,
                },
                "reason": reason,
            }
        self.last_reason = feedback or "explorer returned an invalid decision"
        return {}

    def choose_route(self, screenshot_bytes: bytes, context: Dict[str, Any]):
        """Choose one prompt-local known page for the Router to revisit."""
        self.last_reason = ""
        self.last_raw_responses = []
        pages = [
            dict(item) for item in context.get("candidate_pages") or []
            if isinstance(item, dict) and str(item.get("page_id") or "")
        ]
        if self.agent is None or not screenshot_bytes or not pages:
            self.last_reason = "route choice unavailable"
            return {}
        allowed = {str(item["page_id"]) for item in pages}
        feedback = ""
        for attempt in range(2):
            prompt_context = dict(context)
            prompt_context["candidate_pages"] = pages
            prompt_context["framework_feedback"] = feedback
            try:
                parsed = self._predict(
                    "explorer_route",
                    build_route_choice_prompt(prompt_context),
                    screenshot_bytes,
                    use_response_cache=(attempt == 0),
                )
            except Exception as exc:
                logger.warning("explorer route choice failed: %s", exc)
                self.last_reason = f"route choice failed: {exc}"[:200]
                return {}
            if not isinstance(parsed, dict):
                feedback = "回复不是合法 JSON 对象。请严格按给定格式重新判断。"
                continue
            if "selected_page_id" not in parsed:
                feedback = "回复缺少 selected_page_id。请重新选择或明确返回 null。"
                continue
            reason = str(parsed.get("reason") or "").strip()
            if not reason:
                feedback = "回复缺少 reason。请说明选择依据。"
                continue
            raw_selected = parsed.get("selected_page_id")
            selected = str(raw_selected or "").strip()
            if raw_selected is None or not selected:
                if attempt == 0:
                    feedback = (
                        "这些已知界面仍有待探索内容。请再次选择下一处；如果仍不应前往，"
                        "请具体说明为什么所有候选都不适合。"
                    )
                    continue
                self.last_reason = f"Qwen declined route candidates: {reason}"[:200]
                return {"selected_page_id": None, "reason": reason}
            if selected not in allowed:
                feedback = (
                    f"selected_page_id={selected!r} 不在本次候选中。"
                    f"只能选择 {sorted(allowed)} 或返回 null。"
                )
                continue
            return {"selected_page_id": selected, "reason": reason}
        self.last_reason = feedback or "explorer returned an invalid route choice"
        return {}


__all__ = ["ExplorerAgent"]
