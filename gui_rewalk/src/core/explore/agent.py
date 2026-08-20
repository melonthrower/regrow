"""Qwen adapter for the main explorer and batch Region identity judgment."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence
import json

from .contracts import AgentTurn, parse_turn
from .prompts import (
    MAIN_SYSTEM_PROMPT,
    RESPONSE_SCHEMA,
    build_user_prompt,
    schema_instruction,
)


REGION_IDENTITY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "current_region_ref": {"type": "string", "minLength": 1},
                "decision": {"type": "string", "enum": [
                    "reuse", "separate", "uncertain"]},
                "known_region_ref": {"type": "string"},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": [
                "current_region_ref", "decision", "known_region_ref", "reason"],
            "additionalProperties": False,
        }},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["decisions", "reason"],
    "additionalProperties": False,
}


REGION_IDENTITY_PROMPT = """\
你只判断当前页面各区块是否与已登记页面中的完整功能组件是同一个可复用区块。图1是当前完整截图，后续图片是候选区块所在页面的代表截图；文字表给出每个区块的名称、功能摘要和它拥有的操作。

每个 current_region_ref 必须恰好判断一次。只有稳定功能角色、组件边界和操作效果共同相容时才 reuse；位置、形状、主题或少量同名按钮不足以证明相同。全局导航或应用栏的核心角色和边界不变时，可以携带不同页面的上下文操作而 reuse，不同操作仍分别保留。内容区管理的功能对象或主要效果不同时必须 separate，即使两者都是相同布局的空状态和添加入口，也不得抽象成“添加对应对象”后合并。多个当前区块若只是把一个已知完整组件拆开，可以分别 reuse 到同一个 known_region_ref。证据不足用 uncertain；确实不同用 separate。只有 reuse 填 known_region_ref，separate 和 uncertain 必须留空。不要修改区块内容，不要创造编号。
"""


class QwenExplorerAgent:
    def __init__(
        self,
        *,
        transport: Any,
        model: str,
        output_root: str,
        timeout: int = 120,
    ) -> None:
        self.transport = transport
        self.model = str(model or "").strip()
        self.timeout = int(timeout)
        self.debug_path = Path(output_root) / "_modular_debug.jsonl"
        if hasattr(self.transport, "model_version"):
            self.transport.model_version = self.model

    def _debug(self, payload: Mapping[str, Any]) -> None:
        self.debug_path.parent.mkdir(parents=True, exist_ok=True)
        with self.debug_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _call(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        screenshots: Sequence[bytes],
    ) -> Dict[str, Any]:
        raw, prompt_tokens, completion_tokens, attempts = (
            self.transport.predict_mm_with_policy(
                user_prompt,
                list(screenshots),
                max_attempts=1,
                timeout_seconds=float(self.timeout),
                system_prompt=system_prompt,
            )
        )
        parsed = self.transport.parse_json(raw)
        self._debug({
            "role": role,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "raw_response": str(raw or ""),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "transport_attempts": attempts,
            "prompt_tokens_details": dict(getattr(
                self.transport, "last_prompt_tokens_details", {}) or {}),
        })
        if not isinstance(parsed, dict):
            raise ValueError("模型回复不是一个有效 JSON 对象")
        return parsed

    def decide(
        self,
        *,
        context: Dict[str, Any],
        screenshots: Sequence[bytes],
        has_pending_action: bool,
        pending_attempt_id: str = "",
    ) -> AgentTurn:
        correction = ""
        error = ""
        for _attempt in range(2):
            user_prompt = build_user_prompt(context, correction=correction)
            try:
                raw = self._call(
                    role="modular_main_agent",
                    system_prompt=(MAIN_SYSTEM_PROMPT
                                   + schema_instruction(RESPONSE_SCHEMA)),
                    user_prompt=user_prompt,
                    screenshots=screenshots,
                )
                if (raw.get("type") == "object"
                        and isinstance(raw.get("properties"), Mapping)):
                    raise ValueError(
                        "不要输出 JSON Schema 的 type/properties 外壳；"
                        "直接输出 properties 里面的实际回答对象"
                    )
                return parse_turn(
                    raw,
                    has_pending_action=has_pending_action,
                    pending_attempt_id=pending_attempt_id,
                )
            except (TypeError, ValueError) as exc:
                error = str(exc)[:500]
                correction = "请只修正这个具体问题：" + error
        raise ValueError(error or "主 Agent 两次回复都不符合合同")

    def correspond_regions(
        self,
        *,
        payload: Dict[str, Any],
        screenshots: Sequence[bytes],
    ) -> Dict[str, Any]:
        user_prompt = (
            REGION_IDENTITY_PROMPT
            + "\n输入：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
        )
        return self._call(
            role="modular_region_identity",
            system_prompt=schema_instruction(REGION_IDENTITY_SCHEMA),
            user_prompt=user_prompt,
            screenshots=screenshots,
        )


__all__ = ["QwenExplorerAgent", "REGION_IDENTITY_SCHEMA"]
