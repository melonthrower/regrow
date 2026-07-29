"""Prompts for the opt-in page-map -> Region-crop inventory experiment."""

from __future__ import annotations

import json
from typing import Any, Dict

from .interface_scope import (
    CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
)

PAGE_MAP_PROMPT = r"""
你是一名擅长解析 GUI 界面的语义分析专家。请为当前截图建立简洁的区块目录。

识别截图中当前承载用户下一步操作的界面范围，并以该范围作为本次区块识别对象。当前界面既可以是完整应用页面，也可以是覆盖其上的独立交互界面。

在当前界面中识别同一层级的主要区块。一个区块表示一组预计在同一界面状态下共同呈现的内容，其中可以包含不同功能。根据截图中的容器、视觉边界和呈现关系进行判断：预计共同出现、共同消失的内容归入同一区块；能够独立出现、消失或被替换的部分分别识别为不同区块。

为每个区块提供简短名称和一句描述。名称用于区分当前界面中的区块，描述概括该区块的可见内容范围和呈现关系。

按照视觉阅读顺序，使用 r0、r1……作为本次识别结果中的临时编号。

只输出以下 JSON 格式：
{"interface_name":"...","regions":[{"region_id":"r0","name":"...","description":"..."}]}
""".strip()


def build_active_region_filter_prompt(context: Dict[str, Any]) -> str:
    """Select the PageMap candidates owned by the current operable interface."""
    candidates = [{
        "region_id": str(region.get("region_id") or ""),
        "name": str(region.get("name") or ""),
        "description": str(region.get("description") or ""),
    } for region in context.get("regions") or []]
    return f"""
你是一名擅长识别 GUI 界面层级的专家。
{CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH}

下面是同一张完整截图中已经观察到的候选区块。选择属于当前操作界面自身的全部候选区块。
当一个候选区块是覆盖其他候选内容的独立交互层时，当前操作界面只包含该交互层内部的候选区块。
普通完整应用页面可以包含多个并列候选区块。

候选界面名称：{json.dumps(str(context.get("interface_name") or ""), ensure_ascii=False)}
候选区块：{json.dumps(candidates, ensure_ascii=False)}

interface_name 命名筛选后的当前操作界面本身及其功能。
只输出 JSON：
{{"interface_name":"...","active_region_ids":["r0"],"reason":"当前截图中的简短视觉依据"}}
""".strip()


def build_region_localization_prompt(context: Dict[str, Any]) -> str:
    """Build the complete-frame prompt that locates one selected Region."""
    safe_context = {
        "interface_name": str(context.get("interface_name") or ""),
        "region_id": str(context.get("region_id") or ""),
        "name": str(context.get("name") or ""),
        "description": str(context.get("description") or ""),
    }
    return f"""
You are the visual-grounding specialist of a screenshot-only GUI agent, acting
as its GUI Region locator. Locate exactly one previously registered semantic
Region in the attached complete screenshot. Do not inspect or describe its
controls.

Selected Region:
{json.dumps(safe_context, ensure_ascii=False, sort_keys=True)}

Return found=false when the Region is absent or cannot be identified uniquely.
When found, return its complete visible bbox_1000=[x0,y0,x1,y1] using integer
coordinates from 0 through 1000. The box must cover the Region container, not an
individual control. Fit the box to the selected container's visible outer
boundary. A separator, background change, spacing break, or alignment break ends
the Region; do not extend across that boundary into an adjacent container even
when the two containers have related functions. Also decide whether content
inside this exact Region can scroll independently.

Do not enumerate, name, classify, or locate elements. Do not return neighboring
containers, hidden content, or operating-system UI.

Return JSON only:
{{"region_id":"{safe_context['region_id']}","found":true,"bbox_1000":[0,0,1000,1000],"scrollable":false,"reason":"short visual evidence"}}
""".strip()


_REGION_ELEMENT_CONTRACT = r"""
每个 entry 只输出：
- id：按照视觉阅读顺序使用 e0、e1……；
- name：简短、稳定、能区分该操作入口的名称；
- description：一句话说明截图直接支持的操作意义；
- interaction：activate、text_input、value_select 或 value_adjust；
- enabled：截图明确可用时为 true，明确不可用时为 false，无法确认时为 null；
- execution_safety：safe、do_not_execute 或 uncertain；
- state：只有控件直接保存当前可见离散状态时才输出
  {"key":"...","value":"..."}，其他情况为 null。

interaction 只描述截图中的交互形态：
- activate：点击或轻触后触发、选择、切换、确认、打开或展开；
- text_input：直接接收文本输入；
- value_select：用于从若干选项中选择一个值；
- value_adjust：用于连续或分级调节一个值。

execution_safety 只判断在当前可见上下文中执行一次该操作的直接后果。
普通目标应用内部、结果仍可观察和控制的操作为 safe。截图明确表明操作会直接造成破坏、
认证或权限变更、控制通道中断、敏感系统变更或不可逆外部影响时为 do_not_execute。
安全后果无法从当前截图确认时为 uncertain。探索价值和执行安全是两件事；
不要因为操作留在当前页面、看起来普通或不会打开新页面而改变安全结论。

不输出坐标、目标页面、探索优先级、navigation、shallow、group 或能力完成结论。
""".strip()


def build_region_inventory_prompt(context: Dict[str, Any], *,
                                  image_mode: str = "crop") -> str:
    """Build the compact semantic inventory prompt for one located Region."""
    safe_context = {
        "interface_name": str(context.get("interface_name") or ""),
        "region_id": str(context.get("region_id") or ""),
        "name": str(context.get("name") or ""),
        "description": str(context.get("description") or ""),
        "bbox_1000": context.get("bbox_1000"),
        "scrollable": context.get("scrollable"),
        "peer_regions": list(context.get("peer_regions") or []),
    }
    if image_mode == "full":
        scope = (
            "附图是完整截图。只登记视觉中心位于所选 Region bbox 内的 entry。"
        )
    elif image_mode == "context_crop":
        scope = (
            "图 1 是完整界面上下文，图 2 是所选 Region 的完整裁图。"
            "只从图 2 登记 entry，图 1 仅帮助理解其界面语境。"
        )
    else:
        scope = (
            "附图只包含一个所选 Region，并且是 entry 的唯一视觉来源。"
        )
    return f"""
你是一名 GUI Agent 的视觉交互清单专家。请为一个已经选定的 Region
建立语义 action-affordance 清单。你的职责是发现和描述，不负责选择下一步动作。
{scope}

所选 Region：
{json.dumps(safe_context, ensure_ascii=False, sort_keys=True)}

登记当前 Region 中由截图直接支持、具有独立操作意义的可见 entry。按钮、菜单入口、
标签页、列表操作项、输入框、值选择器、滑杆和开关都可以成为 entry。暂时不可用但操作
意义明确的控件仍然登记，并用 enabled 表达当前状态。复合控件中视觉上具有不同操作结果的
区域分别登记；同一个操作入口只登记一次。Region 的名称和描述定义语义归属，图像提供视觉
证据；entry 同时符合该语义归属和图像证据时才登记。同页其他 Region 只作为归属参照，
其中已经明确承载的内容归入对应 Region。

清单的完整性以可区分的操作语义为单位，而不是以像素命中区域为单位。同一重复容器中的
目标如果仅以坐标或连续序号作为身份，而交互方式与操作意义相同，则用一个代表 entry 概括
这类目标。可见名称标识不同对象、内容或目的地时，每个目标具有独立语义身份，分别登记。
鼠标悬停区域、装饰、
普通文本、状态数字、背景、滚动条空白轨道，以及表格或画布中的每一个坐标位置都不是
独立 entry。被动文字可以写进相邻 entry 的 description，但不单独输出。不要推断隐藏内容、
尚未展开的菜单项或软件知识中的功能。无文字入口使用保守的视觉名称；无法确认具体命令时
描述其可见作用，不猜熟悉的软件命令。

{_REGION_ELEMENT_CONTRACT}

只输出紧凑 JSON，不输出分析或 Markdown。region_id 必须原样返回：
{{"region_id":"{safe_context['region_id']}","elements":[{{"id":"e0","name":"...","description":"...","interaction":"activate","enabled":true,"execution_safety":"safe","state":null}}]}}
""".strip()


__all__ = [
    "PAGE_MAP_PROMPT",
    "build_active_region_filter_prompt",
    "build_region_localization_prompt",
    "build_region_inventory_prompt",
]
