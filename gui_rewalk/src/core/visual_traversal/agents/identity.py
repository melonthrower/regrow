"""Visual-traversal agent role implementation."""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from .common import _img_arr, _norm_fn, _parse_json
from ..prompts.navigation import (
    build_return_path_prompt,
)
from ..prompts.identity_candidates import (
    build_candidate_block_identity_prompt,
    build_page_name_disambiguation_prompt,
    build_pair_page_identity_prompt,
)
logger = logging.getLogger(__name__)


class PageIdentityJudge:
    """VLM judge for 'same functional page, different data'.

    Priority-4: a shared per-run cache (keyed by the ordered exact-frame pair) wraps the
    call so the identical (candidate, current) pair — fired up to 6x back-to-back
    during a single register, and again on every backtrack arrival check — costs
    one VLM call, not six.
    """

    def __init__(self, agent, cache=None, ledger=None):
        self.agent = agent
        self.cache = cache
        self.ledger = ledger
        self.last_reason = ""
        self.last_choice = "NEW"

    def _judge(self, candidate_bytes: bytes, current_bytes: bytes,
               cand_meta: Optional[Dict[str, Any]] = None) -> bool:
        if self.agent is None:
            return False
        prompt = build_pair_page_identity_prompt()
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "page_identity", prompt,
                [_img_arr(candidate_bytes), _img_arr(current_bytes)], self.ledger)
        except Exception as e:
            logger.warning("page-identity judge failed: %s", e)
            return False
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("same", False))
            # [agent transcript] expose the last verdict + reason so the engine can
            # record WHY a frame was merged / split into the debug transcript.
            self.last_verdict = verdict
            self.last_reason = str(parsed.get("reason", ""))[:200]
            logger.info("page-identity: same=%s (%s)", verdict,
                        str(parsed.get("reason", ""))[:60])
            return verdict
        return False

    def same_page(self, candidate_bytes: bytes, current_bytes: bytes,
                  cand_meta: Optional[Dict[str, Any]] = None) -> bool:
        # Page identity sees only the two full screenshots, so their exact ordered
        # pair is the complete cache key. cand_meta remains a compatibility input.
        if self.cache is not None:
            return self.cache.get_same_page(
                candidate_bytes, current_bytes,
                lambda: self._judge(candidate_bytes, current_bytes, cand_meta))
        return self._judge(candidate_bytes, current_bytes, cand_meta)

    def which_page(self, current_bytes: bytes, candidates,
                   transition=None, current_observation=None) -> str:
        """Confirm the only candidate with the current observation's name."""
        self.last_choice = "NEW"
        self.last_reason = ""
        if self.agent is None or not current_bytes or not candidates:
            self.last_reason = "same-name identity unavailable"
            return "NEW"
        current_name = _norm_fn(
            (current_observation or {}).get("page") or "")
        matching = []
        for candidate in candidates:
            descriptor = candidate.get("descriptor") or {}
            if current_name and _norm_fn(descriptor.get("name") or "") \
                    == current_name:
                matching.append(candidate)
        if len(matching) != 1:
            self.last_reason = (
                "no same-name candidate" if not matching
                else "same-name candidate is not unique")
            return "NEW"
        candidate = matching[0]
        sid = str(candidate.get("sid") or "")
        path = str(candidate.get("screenshot_path") or "")
        if not sid or not path:
            self.last_reason = "same-name candidate lacks visual evidence"
            return "NEW"
        try:
            with open(path, "rb") as stream:
                candidate_bytes = stream.read()
        except OSError as exc:
            self.last_reason = f"candidate screenshot unavailable: {exc}"[:200]
            return "NEW"
        if not self.same_page(candidate_bytes, current_bytes):
            return "NEW"
        self.last_choice = sid
        return sid

    def distinguish_names(self, image1: bytes, image2: bytes, *,
                          shared_name: str, reserved_names=()):
        """Return two distinct display labels without changing stable ids."""
        if self.agent is None or not image1 or not image2:
            return None
        prompt = build_page_name_disambiguation_prompt(
            shared_name, reserved_names=reserved_names)
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "page_name_disambiguation", prompt,
                [_img_arr(image1), _img_arr(image2)], self.ledger)
        except Exception as exc:
            logger.warning("page-name disambiguation failed: %s", exc)
            return None
        parsed = _parse_json(response)
        if not isinstance(parsed, dict):
            return None
        first = " ".join(str(parsed.get("image1_name") or "").split())
        second = " ".join(str(parsed.get("image2_name") or "").split())
        reserved = {_norm_fn(name) for name in reserved_names}
        if (not first or not second or _norm_fn(first) == _norm_fn(second)
                or _norm_fn(first) in reserved
                or _norm_fn(second) in reserved):
            return None
        return first, second

    def choose_return(self, source_bytes: bytes, current_bytes: bytes, *,
                      source_name: str, target_name: str,
                      transition: str, candidates,
                      platform: str = "desktop") -> Dict[str, object]:
        """Choose one native platform action or defer the return probe."""
        deferred = {
            "decision": "DEFER", "action": {}, "choice_id": "",
            "reason": "return decision unavailable",
        }
        if self.agent is None or not source_bytes or not current_bytes:
            return deferred
        allowed = {str(item.get("choice_id") or "") for item in candidates}
        allowed.discard("")
        prompt = build_return_path_prompt(
            source_name, target_name, transition, candidates,
            platform=platform)
        try:
            from ..visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "return_path", prompt,
                [_img_arr(source_bytes), _img_arr(current_bytes)], self.ledger)
        except Exception as exc:
            logger.warning("return-path judge failed: %s", exc)
            return {**deferred, "reason": f"judge failed: {exc}"[:200]}
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return {**deferred, "reason": "invalid judge response"}
        decision = str(parsed.get("decision") or "").strip().upper()
        raw_action = parsed.get("action")
        choice = str(parsed.get("choice_id") or "").strip()
        reason = str(parsed.get("reason") or "")[:200]
        # Read historical cached replies while the new native-action contract
        # rolls out. They are normalized immediately and never persisted as the
        # judge's public result shape.
        if isinstance(raw_action, str):
            legacy = raw_action.strip().upper()
            if legacy == "DEFER":
                return {**deferred, "reason": reason or "model deferred"}
            if legacy == "BACK":
                raw_action = ({"action_type": "navigate_back"}
                              if str(platform).casefold() in {
                                  "android", "mobile", "androidworld", "mobileworld"}
                              else {"action_type": "PRESS",
                                    "parameters": {"key": "esc"}})
                decision = "EXECUTE"
            elif legacy == "CLICK":
                raw_action = {"action_type": (
                    "click" if str(platform).casefold() in {
                        "android", "mobile", "androidworld", "mobileworld"}
                    else "CLICK")}
                decision = "EXECUTE"
        if decision == "DEFER":
            return {**deferred, "reason": reason or "model deferred"}
        if decision != "EXECUTE" or not isinstance(raw_action, dict):
            return {**deferred, "reason": reason or "invalid return decision"}
        action = dict(raw_action)
        action_type = str(action.get("action_type") or "").strip()
        mobile = str(platform).casefold() in {
            "android", "mobile", "androidworld", "mobileworld"}
        mobile_types = {
            "click", "double_tap", "input_text", "keyboard_enter",
            "long_press", "navigate_back", "navigate_home", "open_app",
            "scroll", "swipe", "wait",
        }
        desktop_types = {
            "MOVE_TO", "CLICK", "MOUSE_DOWN", "MOUSE_UP", "RIGHT_CLICK",
            "DOUBLE_CLICK", "DRAG_TO", "SCROLL", "TYPING", "PRESS",
            "KEY_DOWN", "KEY_UP", "HOTKEY", "WAIT",
        }
        normalized_type = action_type.casefold() if mobile else action_type.upper()
        if normalized_type not in (mobile_types if mobile else desktop_types):
            return {**deferred, "reason": reason or "invalid platform action"}
        action["action_type"] = normalized_type
        targeted = ({"click", "double_tap", "long_press", "input_text"}
                    if mobile else
                    {"MOVE_TO", "CLICK", "RIGHT_CLICK", "DOUBLE_CLICK"})
        if choice and choice not in allowed:
            return {**deferred, "reason": reason or "invalid return control"}
        if normalized_type in targeted and not choice:
            params = action.get("parameters") if isinstance(
                action.get("parameters"), dict) else action
            if params.get("x") is None or params.get("y") is None:
                return {**deferred,
                        "reason": reason or "targeted action lacks control or coordinates"}
        return {
            "decision": "EXECUTE", "action": action,
            "choice_id": choice,
            "reason": reason,
        }


class BlockIdentityJudge:
    """One-call visual alignment of current block crops to bounded concepts."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger
        self.last_raw_response = ""

    def which_block(self, screenshot: bytes, current_crop: bytes,
                    candidate_atlas: bytes, current_observation,
                    candidates) -> Optional[str]:
        """Choose one stable block through deduplicated prompt-local ids."""
        self.last_raw_response = ""
        if (self.agent is None or not screenshot or not current_crop
                or not candidate_atlas or not candidates):
            return None
        prompt_candidates = []
        by_choice = {}
        for index, candidate in enumerate(candidates):
            stable_id = str(candidate.get("concept_id") or "")
            if not stable_id or stable_id in by_choice.values():
                continue
            choice_id = f"b{index}"
            by_choice[choice_id] = stable_id
            prompt_candidates.append({
                "choice": choice_id,
                "role": str(candidate.get("role") or ""),
                "members": list(candidate.get("names") or
                                candidate.get("member_tokens") or []),
            })
        if not prompt_candidates:
            return None
        prompt = build_candidate_block_identity_prompt(
            current_observation={
                "role": str((current_observation or {}).get("role") or ""),
                "members": list(
                    (current_observation or {}).get("members") or []),
                "note": str((current_observation or {}).get("note") or ""),
            },
            candidates=prompt_candidates,
        )
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "block_identity", prompt,
                [_img_arr(screenshot), _img_arr(current_crop),
                 _img_arr(candidate_atlas)],
                self.ledger, max_attempts=1)
        except Exception as exc:
            logger.warning("block identity choice failed: %s", exc)
            return None
        self.last_raw_response = str(response or "")
        parsed = _parse_json(response)
        if not isinstance(parsed, dict):
            return None
        choice = str(parsed.get("choice") or "").strip()
        if choice == "NO_MATCH":
            return None
        return by_choice.get(choice)


# ── App-focus guard ───────────────────────────────────────────────────────

# 通用 app-focus：只问"是否还在目标应用内",**不描述任何系统类型**(安卓/Linux)。系统是
# 固定的(一个 VM 一个系统、不会中途变)、跟"在不在 app 内"无关;之前分两套 + is_touch 选择,
# docker 桌面被 is_touch 判成 True → 套了安卓版"这是安卓手机截图"→ VLM 顺着把 Ubuntu 桌面
# 说成"安卓桌面"→ 误 OFF-APP。一套通用 prompt 通吃桌面/移动,不给 VLM 错的系统前提。
