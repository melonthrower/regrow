"""Visual-traversal agent role implementation."""

from __future__ import annotations

import datetime as _dt
import io
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image, ImageDraw

from .common import _img_arr, _norm_fn, _parse_json
from ..prompts.navigation import (
    build_page_identity_prompt, build_return_path_prompt,
)
from ..prompts.identity_candidates import (
    build_candidate_block_identity_prompt,
    build_candidate_page_identity_prompt,
)
logger = logging.getLogger(__name__)


def _page_candidate_atlas(candidates) -> Optional[bytes]:
    """Render prompt-local candidate labels beside registered screenshots."""
    prepared = []
    for index, candidate in enumerate(candidates):
        path = str(candidate.get("screenshot_path") or "")
        try:
            image = Image.open(path).convert("RGB")
        except Exception:
            continue
        image.thumbnail((360, 520))
        prepared.append((f"p{index}", image.copy()))
    if not prepared:
        return None
    columns = min(3, len(prepared))
    cell_width = max(image.width for _, image in prepared) + 20
    cell_height = max(image.height for _, image in prepared) + 42
    rows = (len(prepared) + columns - 1) // columns
    atlas = Image.new(
        "RGB", (cell_width * columns, cell_height * rows), "white")
    draw = ImageDraw.Draw(atlas)
    for item_index, (label, image) in enumerate(prepared):
        x = (item_index % columns) * cell_width + 10
        y = (item_index // columns) * cell_height + 8
        draw.text((x, y), label, fill="black")
        atlas.paste(image, (x, y + 24))
    output = io.BytesIO()
    atlas.save(output, format="PNG")
    return output.getvalue()

class PageIdentityJudge:
    """VLM judge for 'same functional page, different data'.

    Priority-4: a shared per-run cache (keyed by the ordered pHash pair) wraps the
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
        prompt = build_page_identity_prompt(cand_meta)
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
        # The cache key is the (candidate, current) pHash pair; cand_meta is a pure
        # function of the candidate frame (its registered node), so the pair key
        # stays correct with the descriptor folded into the judged verdict.
        if self.cache is not None:
            return self.cache.get_same_page(
                candidate_bytes, current_bytes,
                lambda: self._judge(candidate_bytes, current_bytes, cand_meta))
        return self._judge(candidate_bytes, current_bytes, cand_meta)

    def which_page(self, current_bytes: bytes, candidates,
                   transition=None, current_observation=None) -> str:
        """Choose one supplied stable candidate through prompt-local ids."""
        self.last_choice = "NEW"
        self.last_reason = ""
        if self.agent is None or not current_bytes or not candidates:
            self.last_reason = "multi-candidate identity unavailable"
            return "NEW"
        normalized = []
        allowed = set()
        try:
            for candidate in candidates:
                sid = str(candidate["sid"])
                if not sid or sid in allowed:
                    self.last_reason = "invalid candidate payload"
                    return "NEW"
                allowed.add(sid)
                normalized.append({**candidate, "sid": sid})
            prompt_candidates = []
            by_choice = {}
            for index, candidate in enumerate(normalized):
                choice_id = f"p{index}"
                by_choice[choice_id] = candidate["sid"]
                descriptor = dict(candidate.get("descriptor") or {})
                prompt_candidates.append({
                    "choice": choice_id,
                    "name": str(descriptor.get("name") or ""),
                })
            candidate_atlas = _page_candidate_atlas(normalized)
            prompt = build_candidate_page_identity_prompt(
                current_page_name=str(
                    (current_observation or {}).get("page") or ""),
                candidates=prompt_candidates,
                has_candidate_atlas=bool(candidate_atlas),
            )
            from ..visual_cache import predict_mm_role
            images = [_img_arr(current_bytes)]
            if candidate_atlas:
                images.append(_img_arr(candidate_atlas))
            resp, *_ = predict_mm_role(
                self.agent, "page_identity", prompt, images, self.ledger)
        except Exception as exc:
            logger.warning("map-guided page identity failed: %s", exc)
            self.last_reason = f"judge failed: {exc}"[:200]
            return "NEW"
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            self.last_reason = "invalid judge response"
            return "NEW"
        choice = str(parsed.get("choice") or "").strip()
        if choice == "NO_MATCH":
            self.last_reason = "no supplied candidate matched"
            return "NEW"
        stable_choice = by_choice.get(choice)
        if stable_choice not in allowed:
            self.last_reason = "judge returned an unknown prompt-local candidate"
            return "NEW"
        self.last_choice = stable_choice
        self.last_reason = "matched supplied candidate"
        return stable_choice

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
