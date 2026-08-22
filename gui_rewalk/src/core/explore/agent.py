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
                "causal_relation": {"type": "string", "enum": [
                    "none",
                    "known_operation_reveals_current",
                    "current_operation_reveals_known",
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
                "causal_relation", "known_region_ref", "shared_operations",
                "reason"],
            "additionalProperties": False,
        }},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["decisions", "reason"],
    "additionalProperties": False,
}


REGION_IDENTITY_PROMPT = """\
你判断当前截图中的 Region 是否与候选截图中的 Region 属于同一个全局 Region。图1是当前完整截图，后续图片是候选所在 State；文字表给出名称、摘要、本地 Operation 和候选侧真实 verified_result。每个 current_region_ref 必须恰好判断一次，不修改或创造编号。

Region 是目标应用中拥有一个有意义交互上下文的完整功能表面：内容、状态和操作共同服务一种直接功能职责，并沿同一组合边界作为整体变化。必要判定式是：`Region = 拥有交互上下文 AND（拥有独立生命周期 OR 占据稳定应用槽）AND 不是另一个可见表面的成员`；最后一项是硬否决，列表项、表单章节、对话框分区和单个按钮即使自身可操作也不能成为平级 Region。先确认所有权；操作系统栏、键盘、桌面、宿主窗口和其他应用不属于目标应用 Region。再选择仍保持任务一致的最大完整表面；相邻部分只有在各自都拥有独立交互上下文和独立生命周期时才拆开，视觉边框、留白、标题、局部操作不同或按钮数量不同都不足以拆分。应用栏、主导航、主要内容和可独立使用的持久侧栏可以是不同 Region；一个 Page 的主要内容槽默认是一个 Region，内部搜索区、快捷入口、卡片、空状态和表单章节只有能作为整体独立显示/隐藏、替换、滚动或获得焦点时才拆分。仅含一个按钮或图标且没有独立内容和状态的候选、toast、tooltip、一次性提示和装饰都不是全局 Region。重复列表项共同组成一个列表 Region，表单分区共同组成一个表单 Region，对话框标题/正文/按钮栏共同组成一个对话框 Region；同一滚动集合中一个成员展开、选中或局部编辑时，它与其余成员仍是一个 Region，这些变化只形成 RegionVariant。Region 名称必须描述跨 Variant 稳定的功能槽，不能用 Expanded、Collapsed、Selected、当前数据值或某个成员名称充当 Region 身份。菜单、对话框、底部面板、选择器、抽屉或持久侧栏只有在能独立显露/关闭并拥有新交互上下文时才是另一个 Region；触发它的按钮仍属于来源 Region。位置、形状、主题、相似布局、同一数据和少量同名按钮都不能单独证明身份。

component_relation 只报告表面边界：单个当前完整表面与候选满足上述同一性时用 same_complete_component；当前清点若把候选截图中已经完整存在的同一功能表面拆成至少两个列表成员、表单分区或其他局部片段，而这些片段合起来覆盖该表面，就全部用 reconstructing_fragment；只有单个成员或当前片段集合仍未覆盖候选完整表面时用 member_or_subregion；入口相对它显露的新表面用 trigger_or_result；其余用 different_component 或 uncertain。不要为了迁就当前名称而把局部片段解释成完整组件，也不要把同类应用栏、列表、表单或对话框一概视为同一个功能对象。causal_relation 独立报告跨表面因果：候选 Operation 显露当前表面用 known_operation_reveals_current，反向用 current_operation_reveals_known，没有跨表面显露用 none，看不清用 uncertain。verified_result 只作为因果证据。

reuse 只允许 same_complete_component 或一组共同指向同一候选的 reconstructing_fragment，并且 causal_relation 必须为 none；单个片段不能复用完整组件。trigger_or_result 必须 separate 并给出显露方向；其他 separate 使用 causal_relation=none；证据不足时 decision、component_relation 和 causal_relation 都用 uncertain。separate/uncertain 的 shared_operations 必须为空，known_region_ref 留空。

Region reuse 不自动合并 Operation。shared_operations 只列“动作 + 作用对象 + 直接效果”均相同的命令身份。不同业务对象的创建、提交、保存、删除或修改命令不共享；直接效果一致且不提交业务对象的 Cancel、Close 或 Back 可以共享。identity 只共享 canonical 身份；result 还要求候选 verified_result 非空，且直接效果不随 Variant 改变。分步职责不同不配对，遮挡背景最多共享 identity。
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
                    raw = dict(raw["properties"])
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
        result = self._call(
            role="modular_region_identity",
            system_prompt=(REGION_IDENTITY_PROMPT
                           + schema_instruction(REGION_IDENTITY_SCHEMA)),
            user_prompt=user_prompt,
            screenshots=screenshots,
        )
        properties = result.get("properties")
        if (not isinstance(result.get("decisions"), list)
                and result.get("type") == "object"
                and isinstance(properties, Mapping)
                and isinstance(properties.get("decisions"), list)):
            return dict(properties)
        return result

__all__ = ["QwenExplorerAgent", "REGION_IDENTITY_SCHEMA"]
