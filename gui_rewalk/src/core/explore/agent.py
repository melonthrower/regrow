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
                "shared_operations": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "current_operation_ref": {
                            "type": "string", "minLength": 1},
                        "known_operation_ref": {
                            "type": "string", "minLength": 1},
                    },
                    "required": [
                        "current_operation_ref", "known_operation_ref"],
                    "additionalProperties": False,
                }},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": [
                "current_region_ref", "decision", "known_region_ref",
                "shared_operations", "reason"],
            "additionalProperties": False,
        }},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["decisions", "reason"],
    "additionalProperties": False,
}


REGION_IDENTITY_PROMPT = """\
你只判断当前页面各区块是否与已登记页面中的完整功能组件是同一个可复用区块。图1是当前完整截图，后续图片是候选区块所在页面的代表截图；文字表给出每个区块的名称、功能摘要和它拥有的操作。

每个 current_region_ref 必须恰好判断一次。reuse 表示同一个完整组件在另一 Page/State 的出现：稳定功能角色、外层组件边界和交互层级必须相容，组件内部的状态操作可以变化。相同数据或功能对象、位置、形状、主题、相似布局或少量同名按钮都不能代替这些证据。

若一边是概览/入口卡片，另一边是详情、编辑面板或弹层；或一边只是按钮/子区域，另一边是完整栏或容器，必须 separate，即使它们互相跳转或操作同一对象。多个当前小区块只有合起来确实重构同一个已知完整组件时，才可以全部 reuse 到该 known_region_ref；单个片段不能借此复用完整组件。全局导航或应用栏仅在核心角色、外层边界和交互层级不变时可以携带页面上下文操作而 reuse。

Region reuse 不代表其中同名操作也相同。先比较当前状态中的直接职责：只要一边在完成步骤 A、另一边在完成步骤 B，即使控件和 target 同名也不得配对。shared_operations 只列语义上可能复用的候选对：候选 Operation 的 verified_result 必须非空；当前 Operation 已有 verified_result 时，两边结果还必须证明到达同一直接表面或目的地。当前 verified_result 为空时，可以在当前可见控件职责明确相容时列为待验证候选，但框架只保存候选，不会合并 Operation；必须等当前 State 也真实点击成功，并由两次 before/after 证明主要可见变化一致后才程序性合并。不能用“控件角色相同、结果可能相同”或只验证一边完成最终合并。正例：不同页面的 Home 入口都已实际进入同一个 Home，可以立即合并；候选一边尚未点击时只等待结果。反例：分步选择器先选开始值、再选结束值时，Region 可以 reuse，但两个 Operation 不列候选；候选侧没有 verified_result 的 More/更多选项也不列候选。separate/uncertain 时 shared_operations 必须为空。

证据不足用 uncertain；确实不同用 separate。只有 reuse 填 known_region_ref，separate 和 uncertain 必须留空。不要修改区块内容，不要创造编号。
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
        user_prompt = "输入：\n" + json.dumps(
            payload, ensure_ascii=False, indent=2)
        return self._call(
            role="modular_region_identity",
            system_prompt=(REGION_IDENTITY_PROMPT
                           + schema_instruction(REGION_IDENTITY_SCHEMA)),
            user_prompt=user_prompt,
            screenshots=screenshots,
        )


__all__ = ["QwenExplorerAgent", "REGION_IDENTITY_SCHEMA"]
