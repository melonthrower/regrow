"""Qwen adapter for the explorer, Page relation, and Region identity roles."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence
import base64
import json

import requests

from .contracts import AgentTurn, parse_turn
from .prompts import (
    MAIN_SYSTEM_PROMPT,
    RESPONSE_SCHEMA,
    build_user_prompt,
    schema_instruction,
)
from ..visual_traversal.runtime.autonomous_agent import CodexAutonomousAgent
from ..visual_traversal.runtime.autonomous_qwen import QwenAutonomousAgent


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
你判断当前截图中的 Region 是否与候选截图中的 Region 属于同一个全局 Region。图1是当前完整截图，后续图片是候选所在 State；文字表给出名称、摘要、本地 Operation 和候选侧真实 verified_result。输入若含 source_transition，它是进入当前 State 的真实动作及来源 Region，必须用于判断 trigger_or_result，不表示两边应复用。每个 current_region_ref 必须恰好判断一次，不修改或创造编号。

source_transition 只说明进入当前 State 的真实动作，不自动证明出现了新的 Region。若该动作只在来源 Region 内显露、隐藏或替换一个 Element，而稳定功能组件、其余主要 Element 和整体边界仍延续，当前 Region 必须按同一组件的 Variant 判断：reuse、same_complete_component、causal_relation=none。不能把来源 Region 自身的内部状态变化写成 trigger_or_result。只有动作显露了可与来源 Region 区分、拥有独立变化边界的菜单、对话框、面板、详情或编辑表面时，才使用 separate + trigger_or_result。

Region 是目标应用中共享局部上下文和变化边界的功能组件；Element 是 Region 内拥有明确交互落点的控件。边界由功能对象、稳定应用槽和共同显示/隐藏、替换、滚动、展开或聚焦的变化范围决定，不由面积、边框或控件数量决定。一个只有单个按钮的功能表面仍可是完整 Region；“单成员”不是否决条件。但列表中一个无独立边界的重复成员、表单中一个局部字段，通常只是更大 Region 的 Element；重复列表项共同组成一个列表 Region。同一组件的展开、选中、滚动位置和普通数据变化通常只形成 RegionVariant。若代表项展开后显露一组共同出现/消失、服务于该对象且可独立完成用户任务的完整任务上下文，即使内联显示在列表成员内部，也属于新的结果 Region；触发展开的 Element 仍属来源列表 Region。菜单、对话框、抽屉、选择器或底部面板显露后，若形成独立交互上下文，也属于新 Region。操作系统栏、键盘、桌面、宿主窗口、其他应用、toast、tooltip 和装饰不属于目标应用 Region。Region 名称必须描述跨 Variant 稳定的功能槽，不能使用 Expanded、Selected、当前数据值或某个成员名称。

component_relation 只报告表面边界：单个当前完整表面与候选满足上述同一性时用 same_complete_component；当前清点若把候选截图中已经完整存在的同一功能表面拆成至少两个列表成员、表单分区或其他局部片段，而这些片段合起来覆盖该表面，就全部用 reconstructing_fragment；只有单个成员或当前片段集合仍未覆盖候选完整表面时用 member_or_subregion；入口相对它显露的新表面用 trigger_or_result；其余用 different_component 或 uncertain。不要为了迁就当前名称而把局部片段解释成完整组件，也不要把同类应用栏、列表、表单或对话框一概视为同一个功能对象。causal_relation 独立报告跨表面因果：候选 Operation 显露当前表面用 known_operation_reveals_current，反向用 current_operation_reveals_known，没有跨表面显露用 none，看不清用 uncertain。verified_result 只作为因果证据。

reuse 只允许 same_complete_component 或一组共同指向同一候选的 reconstructing_fragment，并且 causal_relation 必须为 none；单个片段不能复用完整组件。trigger_or_result 必须 separate 并给出显露方向；其他 separate 使用 causal_relation=none；证据不足时 decision、component_relation 和 causal_relation 都用 uncertain。separate/uncertain 的 shared_operations 必须为空，known_region_ref 留空。

Region reuse 不自动合并 Operation。主 Agent 只列当前 Variant 中当前可见的 ElementOperation 与 RegionOperation；候选 Region 的 operations 是该 Region 已登记的完整 canonical Operation 目录，不只限于候选截图所在 Variant。每项都有 canonical_operation_ref；visible_in_candidate_state=false 表示该 Operation 属于同一 Region 的其他 Variant，不能据此补画当前截图中不存在的控件，但可以与当前截图中明确可见、功能对象一致的 Operation 提出 identity 候选。Region Reviewer 根据当前完整截图和目录提出 shared_operations；不同 provisional canonical_operation_ref 只是框架尚未合并的临时编号，不是“不共享”的证据。shared_operations 只作为候选，后续独立的批量 Operation Reviewer 才决定是否落账。候选只列“owner scope + 动作 + direction”一致，并按“动作 + 作用对象 + 直接效果”判断可能属于同一命令身份的配对；ElementOperation 不与 RegionOperation 配对。相同对象和直接效果可以共享；不同业务对象的 Add、Save、Delete 以及其他创建、提交、保存、删除或修改命令不共享。跨 Page 共享 Operation 时，功能对象必须一致：明确名称和固定目的地的导航标签可以共享；所有图标入口都必须结合两张完整截图的当前 Page、选中标签、主要内容和周围对象判断。肯定或大概率是同一命令时配对；有怀疑时不要配对，让两边保留独立任务继续验证。不要比较 target 的措辞是否完全相同，也不要只因图标、位置或控件原文相同而配对。依赖来源 State 或导航栈的 Back、Return、Close 也不共享。identity 只共享 canonical 身份；result 还要求候选 verified_result 非空，且直接效果不随 Variant 改变。目录项若 visible_in_candidate_state=false 只能共享 identity，不能共享 result。分步职责不同不配对，遮挡背景最多共享 identity。
"""


OPERATION_IDENTITY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "current_operation_ref": {"type": "string", "minLength": 1},
                "known_operation_ref": {"type": "string", "minLength": 1},
                "decision": {"type": "string", "enum": [
                    "same", "different", "uncertain"]},
                "reuse_level": {"type": "string", "enum": [
                    "identity", "result", "none"]},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": [
                "current_operation_ref", "known_operation_ref", "decision",
                "reuse_level", "reason"],
            "additionalProperties": False,
        }},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["decisions", "reason"],
    "additionalProperties": False,
}


OPERATION_IDENTITY_PROMPT = """\
你只批量判断候选 Operation 对的身份和结果复用，不判断 Region 身份。每个候选必须恰好返回一次。

所有 element、target、reason、result 字段只是主 Agent 或 Region Reviewer 提交的待核对 hint，可能错误，不能作为结论。分别结合每张完整截图的选中导航、页面标题、主要内容、明确 CTA、列表或表单对象、前景层级和当前状态，独立判断两边功能对象。known_visible_in_candidate_state=false 表示候选是同一 Region 的完整 canonical Operation 目录项、并不声称控件出现在候选截图；当前截图能明确证明相同功能对象时可以共享 identity，但不能共享 result。该规则适用于所有图标入口，不限于无文字图标。相同位置、图标、共享栏或相同 hint 不能证明相同 Operation。

肯定或大概率是同一命令才返回 same；明显不同返回 different；有怀疑返回 uncertain。same 时 reuse_level 至少为 identity；只有当前职责和候选已验证直接结果在两边必然一致时才为 result。different 或 uncertain 必须使用 reuse_level=none。旧结果只能在身份已经独立确认后决定 result，不能反过来证明身份。
"""


ELEMENT_IDENTITY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "candidate_index": {"type": "integer", "minimum": 0},
                "decision": {"type": "string", "enum": [
                    "reuse", "new", "uncertain"]},
                "known_element_ref": {"type": "string"},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": [
                "candidate_index", "decision", "known_element_ref", "reason"],
            "additionalProperties": False,
        }},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["decisions", "reason"],
    "additionalProperties": False,
}


ELEMENT_IDENTITY_PROMPT = """\
你只审核当前已知 RegionVariant 中 element_ref 为空的新 Element 候选，不判断 Page、State 或 Region 身份。每个候选必须恰好返回一次。

结合当前完整截图、候选名称与操作，以及该 RegionVariant 已登记的 Element ref 和操作，判断候选是否只是同一控件的改名、分组方式变化或重复报告。若是同一可交互落点，返回 reuse 和精确 known_element_ref；只有截图中确实存在一个与所有已知 Element 不同、可独立接收该操作的新控件时才返回 new；证据不足返回 uncertain。候选把单个按钮改写成“按钮组”不自动构成新 Element，应找到真正发起该 Operation 的现有按钮。不要按列表顺序、名称相似度或 target 字符串直接猜测。
"""


PAGE_RELATION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "relation": {"type": "string", "enum": [
            "same_page", "different_page", "uncertain"]},
        "matched_page_ref": {"type": "string"},
        "proposed_page_name": {"type": "string"},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": [
        "relation", "matched_page_ref", "proposed_page_name", "reason"],
    "additionalProperties": False,
}


PAGE_RELATION_PROMPT = """\
你只根据结构化文字事实判断当前真实动作落地后，主要功能目的地是否仍属于候选 Page。你不判断坐标、Region 身份或动作成功。

Page 以主要功能目的地为边界。顶层导航选中项、主要内容的功能对象和用户当前完成的核心工作共同决定 Page；相同应用外壳、Toolbar、Sidebar、Library 或 Inspector 不能单独证明 same_page。菜单、对话框、Sheet、局部展开、选择模式和状态控件变化通常仍属于来源 Page 的新 State。different_page 的 matched_page_ref 只能引用来源以外的另一个已知 Page；若目标是尚未登记的新 Page，matched_page_ref 必须为空，不能同时引用 source.page_ref。

opening_action 的 target 只说明动作意图，不能证明真实目的地。Back、Return、Close、返回上级等动作依赖当前导航栈，绝不能根据名称猜会回到哪个 Page。必须先比较 current_proposal 的主要内容、当前核心工作和候选 Page 的 Region/Operation；若当前主要内容明确匹配某个候选，就返回该候选。侧栏、标题或父级导航变化不能覆盖仍然清楚可见的主要内容证据。

优先检查 source/neighbor 候选，再检查 global 候选。若当前主要目的与一个候选一致，返回 same_page 和该 page_ref；若与另一个已知候选一致，返回 different_page 和该 page_ref；若所有候选都不一致且当前主要目的清楚，返回 different_page、matched_page_ref 为空并给出简短 proposed_page_name。证据冲突时返回 uncertain。不要仅因布局位置、通用 Main Content 名称或共享 Region 相同而合并 Page。
"""


RESUME_STATE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["known", "unresolved"]},
        "state_ref": {"type": "string"},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["status", "state_ref", "reason"],
    "additionalProperties": False,
}


RESUME_PAGE_CANDIDATES_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "candidate_page_refs": {
            "type": "array", "items": {"type": "string"},
            "minItems": 1, "maxItems": 2,
        },
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["candidate_page_refs", "reason"],
    "additionalProperties": False,
}


RESUME_STATE_CANDIDATES_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "candidate_state_refs": {
            "type": "array", "items": {"type": "string"},
            "minItems": 1, "maxItems": 2,
        },
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["candidate_state_refs", "reason"],
    "additionalProperties": False,
}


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
        self._page_identity_agent = QwenAutonomousAgent(
            self.model, output_root, self.transport, timeout=timeout)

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
                page_report = raw.get("page_report")
                if (isinstance(page_report, Mapping)
                        and page_report.get("survey_complete") is True
                        and raw.get("action") is not None):
                    raw = dict(raw)
                    raw["action"] = None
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

    def resolve_page(self, *, payload: Dict[str, Any]) -> Dict[str, Any]:
        result = self._call(
            role="modular_page_relation",
            system_prompt=(PAGE_RELATION_PROMPT
                           + schema_instruction(PAGE_RELATION_SCHEMA)),
            user_prompt="输入：\n" + json.dumps(
                payload, ensure_ascii=False, indent=2),
            screenshots=[],
        )
        properties = result.get("properties")
        if (not isinstance(result.get("relation"), str)
                and result.get("type") == "object"
                and isinstance(properties, Mapping)
                and isinstance(properties.get("relation"), str)):
            return dict(properties)
        return result

    def review_operation_identities(
        self,
        *,
        payload: Dict[str, Any],
        screenshots: Sequence[bytes],
    ) -> Dict[str, Any]:
        result = self._call(
            role="modular_operation_identity",
            system_prompt=(OPERATION_IDENTITY_PROMPT
                           + schema_instruction(OPERATION_IDENTITY_SCHEMA)),
            user_prompt="输入：\n" + json.dumps(
                payload, ensure_ascii=False, indent=2),
            screenshots=screenshots,
        )
        properties = result.get("properties")
        if (not isinstance(result.get("decisions"), list)
                and result.get("type") == "object"
                and isinstance(properties, Mapping)
                and isinstance(properties.get("decisions"), list)):
            return dict(properties)
        return result

    def review_element_identities(
        self,
        *,
        payload: Dict[str, Any],
        screenshots: Sequence[bytes],
    ) -> Dict[str, Any]:
        result = self._call(
            role="modular_element_identity",
            system_prompt=(ELEMENT_IDENTITY_PROMPT
                           + schema_instruction(ELEMENT_IDENTITY_SCHEMA)),
            user_prompt="输入：\n" + json.dumps(
                payload, ensure_ascii=False, indent=2),
            screenshots=screenshots,
        )
        properties = result.get("properties")
        if (not isinstance(result.get("decisions"), list)
                and result.get("type") == "object"
                and isinstance(properties, Mapping)
                and isinstance(properties.get("decisions"), list)):
            return dict(properties)
        return result

    def resolve_resume_page(self, request: Dict[str, Any]) -> Dict[str, Any]:
        return self._page_identity_agent.resolve_page_identity(request)

    def shortlist_resume_pages(
        self,
        prompt: str,
        screenshot: bytes,
    ) -> Dict[str, Any]:
        return self._call(
            role="modular_resume_page_candidates",
            system_prompt=(
                "你只为后续 Page Identity 从已登记 Page 中选择最多两个候选；"
                "候选不代表同页结论。"
                + schema_instruction(RESUME_PAGE_CANDIDATES_SCHEMA)),
            user_prompt=prompt,
            screenshots=[screenshot],
        )

    def shortlist_resume_states(
        self,
        prompt: str,
        screenshot: bytes,
    ) -> Dict[str, Any]:
        return self._call(
            role="modular_resume_state_candidates",
            system_prompt=(
                "你只为后续 State Identity 从指定 Page 的已登记 State 中选择"
                "最多两个候选；候选不代表 identity 结论。"
                + schema_instruction(RESUME_STATE_CANDIDATES_SCHEMA)),
            user_prompt=prompt,
            screenshots=[screenshot],
        )

    def locate_resume_state(
        self,
        prompt: str,
        screenshots: Sequence[bytes],
    ) -> Dict[str, Any]:
        return self._call(
            role="modular_resume_state",
            system_prompt=(
                "你只把当前完整截图定位到指定 Page 中一个已登记 State；"
                "不能创建或合并 State。"
                + schema_instruction(RESUME_STATE_SCHEMA)),
            user_prompt=prompt,
            screenshots=screenshots,
        )


class CodexExplorerAgent(QwenExplorerAgent):
    """Use the existing structured Codex CLI caller for modular roles."""

    def __init__(
        self,
        *,
        model: str,
        output_root: str,
        timeout: int = 300,
    ) -> None:
        self.model = str(model or "").strip()
        self.timeout = int(timeout)
        self.debug_path = Path(output_root) / "_modular_debug.jsonl"
        self.backend = "codex_cli"
        self.codex = CodexAutonomousAgent(
            self.model, output_root, timeout=self.timeout)
        self._page_identity_agent = self.codex

    def _call(
        self,
        *,
        role: str,
        system_prompt: str,
        user_prompt: str,
        screenshots: Sequence[bytes],
    ) -> Dict[str, Any]:
        schemas = {
            "modular_main_agent": RESPONSE_SCHEMA,
            "modular_region_identity": REGION_IDENTITY_SCHEMA,
            "modular_operation_identity": OPERATION_IDENTITY_SCHEMA,
            "modular_element_identity": ELEMENT_IDENTITY_SCHEMA,
            "modular_page_relation": PAGE_RELATION_SCHEMA,
            "modular_resume_page_candidates": RESUME_PAGE_CANDIDATES_SCHEMA,
            "modular_resume_state_candidates": RESUME_STATE_CANDIDATES_SCHEMA,
            "modular_resume_state": RESUME_STATE_SCHEMA,
        }
        response_schema = schemas.get(role)
        if response_schema is None:
            raise ValueError(f"unsupported modular Codex role: {role}")
        result = self.codex.invoke_specialist(
            tool_name=role,
            prompt=user_prompt,
            screenshots=list(screenshots),
            response_schema=response_schema,
            system_prompt=system_prompt,
        )
        self._debug({
            "role": role,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "raw_response": json.dumps(result, ensure_ascii=False),
            "prompt_tokens": (getattr(
                self, "_last_api_usage", {}) or {}).get("input_tokens"),
            "completion_tokens": (getattr(
                self, "_last_api_usage", {}) or {}).get("output_tokens"),
            "transport_attempts": 1,
            "prompt_tokens_details": dict((getattr(
                self, "_last_api_usage", {}) or {}).get(
                    "input_tokens_details") or {}),
            "output_tokens_details": dict((getattr(
                self, "_last_api_usage", {}) or {}).get(
                    "output_tokens_details") or {}),
            "backend": self.backend,
            "model": self.model,
            "effective_model": (
                str(getattr(self, "_last_effective_model", "") or "").strip()
                or self.model),
        })
        return result


class OpenAIAPIExplorerAgent(CodexExplorerAgent):
    """Call an OpenAI-compatible Responses endpoint for modular roles."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        reasoning_effort: str,
        output_root: str,
        timeout: int = 300,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.api_key = str(api_key or "").strip()
        self.model = str(model or "").strip()
        self.reasoning_effort = str(reasoning_effort or "medium").strip()
        self.timeout = int(timeout)
        self.debug_path = Path(output_root) / "_modular_debug.jsonl"
        self.backend = "openai_api"
        self.codex = self
        self._page_identity_agent = self
        self._last_api_usage: Dict[str, Any] = {}
        self._last_effective_model = ""

    def resolve_page_identity(self, request: Dict[str, Any]) -> Dict[str, Any]:
        return CodexAutonomousAgent.resolve_page_identity(self, request)

    def invoke_specialist(
        self,
        *,
        tool_name: str,
        prompt: str,
        screenshots: Sequence[bytes],
        response_schema: Dict[str, Any],
        system_prompt: str,
    ) -> Dict[str, Any]:
        content: list[Dict[str, Any]] = [{
            "type": "input_text",
            "text": prompt,
        }]
        for screenshot in screenshots:
            image = bytes(screenshot)
            mime_type = (
                "image/jpeg" if image.startswith(b"\xff\xd8") else "image/png")
            encoded = base64.b64encode(image).decode("ascii")
            content.append({
                "type": "input_image",
                "image_url": f"data:{mime_type};base64,{encoded}",
            })
        payload = {
            "model": self.model,
            "instructions": system_prompt,
            "input": [{"role": "user", "content": content}],
            "reasoning": {"effort": self.reasoning_effort},
            "text": {"format": {
                "type": "json_schema",
                "name": tool_name,
                "schema": response_schema,
                "strict": True,
            }},
            "store": False,
        }
        response = None
        for request_attempt in range(2):
            try:
                response = requests.post(
                    self.base_url + "/responses",
                    headers={
                        "Authorization": "Bearer " + self.api_key,
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=self.timeout,
                )
                break
            except requests.RequestException as exc:
                if request_attempt == 0:
                    continue
                raise RuntimeError(
                    "Responses API request failed: " + type(exc).__name__
                ) from None
        if response is None:
            raise RuntimeError("Responses API request failed")
        try:
            response.raise_for_status()
        except requests.RequestException:
            raise RuntimeError(
                f"Responses API request failed: HTTP {response.status_code}"
            ) from None
        try:
            body = response.json()
        except ValueError:
            raise RuntimeError("Responses API returned invalid JSON") from None
        if not isinstance(body, Mapping):
            raise RuntimeError("Responses API returned an invalid response object")
        output_text = body.get("output_text")
        if not isinstance(output_text, str) or not output_text.strip():
            parts = []
            for item in body.get("output") or []:
                if not isinstance(item, Mapping):
                    continue
                for block in item.get("content") or []:
                    if (isinstance(block, Mapping)
                            and block.get("type") == "output_text"
                            and isinstance(block.get("text"), str)):
                        parts.append(block["text"])
            output_text = "".join(parts)
        if not isinstance(output_text, str) or not output_text.strip():
            raise RuntimeError("Responses API response has no output_text")
        try:
            result = json.loads(output_text)
        except json.JSONDecodeError:
            raise RuntimeError("Responses API output_text is not valid JSON") from None
        if not isinstance(result, dict):
            raise RuntimeError("Responses API output_text is not a JSON object")
        usage = body.get("usage")
        self._last_api_usage = dict(usage) if isinstance(usage, Mapping) else {}
        self._last_effective_model = str(body.get("model") or "").strip()
        return result

__all__ = [
    "CodexExplorerAgent",
    "ELEMENT_IDENTITY_SCHEMA",
    "OpenAIAPIExplorerAgent",
    "OPERATION_IDENTITY_SCHEMA",
    "PAGE_RELATION_SCHEMA",
    "QwenExplorerAgent",
    "REGION_IDENTITY_SCHEMA",
    "RESUME_PAGE_CANDIDATES_SCHEMA",
    "RESUME_STATE_CANDIDATES_SCHEMA",
    "RESUME_STATE_SCHEMA",
]
