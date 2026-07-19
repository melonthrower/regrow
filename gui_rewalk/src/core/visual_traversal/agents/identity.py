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
from ..prompts.navigation import (
    build_block_identity_prompt, build_map_guided_identity_prompt,
    build_page_identity_prompt, build_return_path_prompt,
)
logger = logging.getLogger(__name__)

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
                   transition=None) -> str:
        """Choose one supplied candidate or fail closed to ``NEW``.

        The only image is the current frame; registered candidates are text.
        """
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
            prompt = build_map_guided_identity_prompt(
                normalized, transition=transition)
            from ..visual_cache import predict_mm_role
            images = [_img_arr(current_bytes)]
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
        reason = str(parsed.get("reason") or "")[:200]
        if choice != "NEW" and choice not in allowed:
            self.last_reason = reason or "judge returned an unknown candidate"
            return "NEW"
        self.last_choice = choice
        self.last_reason = reason
        return choice

    def choose_return(self, source_bytes: bytes, current_bytes: bytes, *,
                      source_name: str, target_name: str,
                      transition: str, candidates) -> Dict[str, str]:
        """Choose BACK, one bounded current-page control, or DEFER."""
        deferred = {
            "action": "DEFER", "choice_id": "",
            "reason": "return decision unavailable",
        }
        if self.agent is None or not source_bytes or not current_bytes:
            return deferred
        allowed = {str(item.get("choice_id") or "") for item in candidates}
        allowed.discard("")
        prompt = build_return_path_prompt(
            source_name, target_name, transition, candidates)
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
        action = str(parsed.get("action") or "").strip().upper()
        choice = str(parsed.get("choice_id") or "").strip()
        reason = str(parsed.get("reason") or "")[:200]
        if action not in {"BACK", "CLICK", "DEFER"}:
            return {**deferred, "reason": reason or "invalid return action"}
        if action == "CLICK" and choice not in allowed:
            return {**deferred, "reason": reason or "invalid return control"}
        return {
            "action": action,
            "choice_id": choice if action == "CLICK" else "",
            "reason": reason,
        }


class BlockIdentityJudge:
    """One-call visual alignment of current block crops to bounded concepts."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger
        self.last_raw_response = ""

    def align(self, current_atlas: bytes, candidate_atlas: bytes,
              current_blocks, candidates, allowed_candidates):
        self.last_raw_response = ""
        if self.agent is None or not current_atlas or not candidate_atlas:
            return None
        prompt = build_block_identity_prompt(
            current_blocks, candidates, allowed_candidates)
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent, "block_identity", prompt,
                [_img_arr(current_atlas), _img_arr(candidate_atlas)], self.ledger)
        except Exception as exc:
            logger.warning("block identity alignment failed: %s", exc)
            return None
        self.last_raw_response = str(response or "")
        parsed = _parse_json(response)
        return parsed if isinstance(parsed, dict) else None


# ── App-focus guard ───────────────────────────────────────────────────────

# 通用 app-focus：只问"是否还在目标应用内",**不描述任何系统类型**(安卓/Linux)。系统是
# 固定的(一个 VM 一个系统、不会中途变)、跟"在不在 app 内"无关;之前分两套 + is_touch 选择,
# docker 桌面被 is_touch 判成 True → 套了安卓版"这是安卓手机截图"→ VLM 顺着把 Ubuntu 桌面
# 说成"安卓桌面"→ 误 OFF-APP。一套通用 prompt 通吃桌面/移动,不给 VLM 错的系统前提。
