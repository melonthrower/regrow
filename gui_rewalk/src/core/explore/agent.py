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
                "component_relation": {"type": "string", "enum": [
                    "same_complete_component",
                    "reconstructing_fragment",
                    "member_or_subregion",
                    "trigger_or_result",
                    "different_component",
                    "uncertain",
                ]},
                "known_region_ref": {"type": "string"},
                "shared_operations": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "current_operation_ref": {
                            "type": "string", "minLength": 1},
                        "known_operation_ref": {
                            "type": "string", "minLength": 1},
                        "reuse_level": {
                            "type": "string",
                            "enum": ["identity", "result"],
                        },
                    },
                    "required": [
                        "current_operation_ref", "known_operation_ref",
                        "reuse_level"],
                    "additionalProperties": False,
                }},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": [
                "current_region_ref", "decision", "component_relation",
                "known_region_ref", "shared_operations", "reason"],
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

每个判断必须先填写 component_relation。same_complete_component 表示两边外层边界与抽象层级都是同一个完整组件，只能由单个当前区块 reuse；reconstructing_fragment 表示当前区块单独不是完整组件，但至少两个当前片段共同覆盖一个已知完整组件，这些片段必须全部指向同一 known_region_ref 后一起 reuse。单个列表项、按钮或子区域相对完整列表、栏或容器是 member_or_subregion，不能单独 reuse；入口与它打开的菜单、详情、编辑面板或弹层是 trigger_or_result，不能 reuse；其余明确不同用 different_component，证据不足用 uncertain。decision 必须与该结构关系一致。全局导航或应用栏仅在核心角色、外层边界和交互层级不变时使用 same_complete_component。

例如旧截图把完整列表作为一个 Region，而当前截图把一个展开条目和其余折叠条目分成两个区块：若两者共同覆盖同一完整列表，两个当前区块都用 reconstructing_fragment 并指向旧列表；不能只把其中一个条目当成旧完整列表。Runtime 会把同一 State 的这些片段合成该 Region 的一个 Variant。

操作的 verified_result 是因果效果证据，不是 Region 身份证据。若已知 Region 中的操作打开、显露或生成了当前 Region，当前被显露的菜单、弹层、详情或新组件仍必须与触发操作所在 Region 分开；不得因为结果文字提到当前组件，就把当前组件或它内部的命令配给触发操作。该边界没有“内容完全对应结果”的例外。

Region reuse 不代表其中同名操作也相同。先比较当前状态中的直接职责和完整截图上下文：只要一边在完成步骤 A、另一边在完成步骤 B，即使控件和 target 同名也不得配对。shared_operations 只列属于同一个 Region 级 canonical Operation 的当前/已知本地操作，并为每对选择 reuse_level。

identity 表示两边是同一个命令身份，但当前可执行性、选中状态、步骤或直接结果可能随 Variant 改变；框架只共享 canonical Operation，两个 Variant 的任务、状态和结果仍分别保存。result 进一步表示候选侧 verified_result 非空，而且从两张完整截图、控件角色与前景层级可以确认直接效果不可能因这两个 Variant 改变；框架可以让当前 Variant 直接复用该结果，不再点击。不能因为外观相同、位置相同或“通常会一样”使用 result。

正例：两个未选中页面上的同一全局导航目标可用 result；同一标签在一边已选中、一边未选中时只用 identity；同一顶栏的加号在 World 页面是添加世界时钟、在 Timer 页面是添加计时器时不配对。分步选择器先选开始日期、再选结束日期时，日期格不配对；翻月或 Cancel 若职责和直接结果显然不受步骤影响，可用 result。模态层遮挡、变暗或暂时阻止交互只改变当前 Variant 的可执行性，不会把仍是同一完整组件的背景 Region 变成新 Region；对应命令若身份相同最多用 identity，绝不能复用 result，运行时也不会在遮挡下执行。separate/uncertain 时 shared_operations 必须为空。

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
        correction: str = "",
    ) -> Dict[str, Any]:
        user_prompt = "输入：\n" + json.dumps(
            payload, ensure_ascii=False, indent=2)
        if str(correction or "").strip():
            user_prompt += (
                "\n\n上一回复未通过运行时合同。只修正以下问题并重新输出完整"
                " decisions：\n" + str(correction).strip()
            )
        return self._call(
            role="modular_region_identity",
            system_prompt=(REGION_IDENTITY_PROMPT
                           + schema_instruction(REGION_IDENTITY_SCHEMA)),
            user_prompt=user_prompt,
            screenshots=screenshots,
        )


__all__ = ["QwenExplorerAgent", "REGION_IDENTITY_SCHEMA"]
