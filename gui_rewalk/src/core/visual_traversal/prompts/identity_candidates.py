"""Compact visual comparison prompts."""

from __future__ import annotations

import json

from .interface_scope import (
    CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
    REGION_PRESENTATION_DEFINITION_ZH,
)


def build_pair_page_identity_prompt() -> str:
    """Compare one registered page with one current full screenshot."""
    return "\n".join([
        "你是一名擅长识别 GUI 页面身份与持久状态变化的专家。",
        CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
        "图 1 是已登记截图，图 2 是当前实时截图。分别识别两张图中的当前操作界面。",
        "请判断两张图的关系：",
        "- same_state：同一可操作状态。滚动位置、临时提示、时间和轻微视觉差异属于这一类。",
        "- same_page_variant：仍是同一功能页面，但持久的数据实例、功能区块或可操作结构发生了增减或改变。例如空列表在创建对象后出现新对象或对象详情。",
        "- different_page：当前接收操作的页面、对话框或功能入口组织已经不同。",
        "选择最能解释两张完整截图的一个关系。",
        '只输出 JSON：{"relationship":"same_state|same_page_variant|different_page","reason":"简短的视觉依据"}',
    ])


def build_page_candidate_selection_prompt(current_interface, candidates) -> str:
    """Select one plausible old interface from compact text descriptions."""
    return "\n".join([
        "Select the known interface that is most likely to be the same operable interface as the current observation.",
        "Use the frontmost interface that owns interaction and its functional entry points.",
        "Ignore temporary messages, dynamic content, time, data changes, and wording variation.",
        "Treat different viewport positions within the same scrolling page or container as the same interface; visible entry subsets need not be equal.",
        "This is only a shortlist for later visual verification. Choose NEW when none is plausibly the same interface.",
        f"Current observation: {json.dumps(dict(current_interface or {}), ensure_ascii=False)}",
        f"Known interfaces: {json.dumps(list(candidates or []), ensure_ascii=False)}",
        'Output JSON only: {"candidate":"C1","reason":"short reason"} or {"candidate":"NEW","reason":"short reason"}',
    ])


def build_page_name_disambiguation_prompt(
    shared_name: str, *, reserved_names=(),
) -> str:
    """Ask for distinct functional labels for two different interfaces."""
    reserved = [str(name) for name in reserved_names if str(name).strip()]
    return "\n".join([
        "The two complete GUI screenshots show different operable interfaces, but both were given the same insufficiently specific name.",
        "Name each screenshot by the frontmost interface that owns interaction and the function it exposes.",
        "Return two concise, reusable names that clearly distinguish the interfaces. Do not use changing data, time, or image numbers.",
        f"Previous shared name: {json.dumps(str(shared_name or ''), ensure_ascii=False)}",
        f"Already used names that must not be reused: {json.dumps(reserved, ensure_ascii=False)}",
        'Output JSON only: {"image1_name":"...","image2_name":"..."}',
    ])


def build_region_correspondence_prompt(
    interface_a: str, regions_a, interface_b: str, regions_b,
) -> str:
    """Compare the already recorded region tables of two interfaces."""
    return "\n".join([
        "你是一名擅长比较 GUI 区块目录的专家。",
        CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
        REGION_PRESENTATION_DEFINITION_ZH,
        "比较两个当前操作界面包含的区块，并判断哪些区块是同一个区块。",
        "只有区块整体的可见内容范围、呈现关系和完整目标集合相互对应时，才属于同一个区块；局部文字或目标重合不足以建立对应。",
        "即使区块只包含一个目标，只要整体完整对应，也可以判为同一个区块。",
        f"界面 A：{json.dumps(str(interface_a or ''), ensure_ascii=False)}",
        f"界面 A 区块：{json.dumps(list(regions_a or []), ensure_ascii=False)}",
        f"界面 B：{json.dumps(str(interface_b or ''), ensure_ascii=False)}",
        f"界面 B 区块：{json.dumps(list(regions_b or []), ensure_ascii=False)}",
        "为每对相同区块分配一个仅在本次请求中使用的标签，例如 S1；未对应区块保留输入标签。",
        "返回相同区块的对应关系，以及两个界面的最终区块列表。每个输入区块必须在所属界面的最终列表中恰好出现一次。",
        '只输出 JSON：{"same_regions":[{"same_region":"S1","interface_a_region":"A1","interface_b_region":"B2"}],"interface_a_final_regions":["A2","S1"],"interface_b_final_regions":["B1","S1"]}',
    ])


def build_region_partition_mapping_prompt(
    interface_a: str, regions_a, interface_b: str, regions_b, *,
    has_screenshots: bool = False, triggering_action: str = "",
) -> str:
    """Map a stable Region partition to one fresh PageMap partition."""
    visual_context = (
        "图 1 对应界面 A，图 2 对应界面 B。以截图中的实际容器和呈现连续性作为主要证据。"
        if has_screenshots else
        "本次没有截图输入，只在文本证据足以确认同一容器身份时建立对应。"
    )
    action_context = (
        f"界面 B 由这个已执行动作产生："
        f"{json.dumps(str(triggering_action), ensure_ascii=False)}"
        if triggering_action else
        "没有提供产生界面 B 的动作。"
    )
    return "\n".join([
        "你是一名擅长比较 GUI 功能区块目录的专家。",
        CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
        REGION_PRESENTATION_DEFINITION_ZH,
        visual_context,
        action_context,
        "界面 A 是已登记的区块目录，界面 B 是当前截图刚识别出的候选区块目录。",
        "界面 B 区块已经按当前操作界面筛选完成，这个候选范围是本次映射的权威范围。",
        "请根据区块的可见内容范围和呈现关系，判断两份目录之间的对应关系。",
        "先判断界面 A 中哪些可见容器或内容身份在界面 B 的当前操作界面内持续存在。",
        "持续存在表示 A 容器本身也作为 B 当前操作界面的候选继续呈现并接收直接操作；仅作为不可操作背景可见不属于持续存在。",
        "只有持续存在的 A 区块才能进入 match；呈现粒度变化时，这个持续容器内部的内容可以拆分或合并。",
        "动作产生新的当前交互上下文时，其中新出现或接替旧角色的容器拥有新身份，放入 new_current_regions。",
        "一对多或多对一表示持续容器内部的划分变化，不表示旧容器消失后由相似角色的新容器接替。",
        "相似的角色、标题层级、相对位置或功能类型可以帮助理解界面，但不单独证明容器身份延续。",
        "一次对应可以是一对一、一对多、多对一或多对多。只有共同表达同一组完整功能范围的区块集合才放入同一个 match。",
        "当前界面中确实新增、且无法由已有区块集合表达的区块放入 new_current_regions。",
        "证据不足以稳定对应的当前区块放入 unresolved_current_regions。",
        f"界面 A：{json.dumps(str(interface_a or ''), ensure_ascii=False)}",
        f"界面 A 区块：{json.dumps(list(regions_a or []), ensure_ascii=False)}",
        f"界面 B：{json.dumps(str(interface_b or ''), ensure_ascii=False)}",
        f"界面 B 区块：{json.dumps(list(regions_b or []), ensure_ascii=False)}",
        "每个 A 标签最多出现在一个 match 中。每个 B 标签必须且只能出现在一个 match、new_current_regions 或 unresolved_current_regions 中。",
        '只输出 JSON：{"matches":[{"known_regions":["A1"],"current_regions":["B1","B2"],"reason":"..."}],"new_current_regions":["B3"],"unresolved_current_regions":[]}',
    ])


__all__ = [
    "build_region_correspondence_prompt",
    "build_region_partition_mapping_prompt",
    "build_page_candidate_selection_prompt",
    "build_page_name_disambiguation_prompt",
    "build_pair_page_identity_prompt",
]
