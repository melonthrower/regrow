"""Prompts for Qwen-led traversal decisions."""

from __future__ import annotations

import json


def _entry_rows(context):
    rows = []
    for item in context.get("function_entries") or []:
        if not isinstance(item, dict):
            continue
        rows.append({
            "entry_id": str(item.get("entry_id") or ""),
            "target": str(item.get("target") or ""),
            "area": str(item.get("region_name") or ""),
            "area_description": str(
                item.get("region_description") or ""),
            "previous_results": list(item.get("previous_results") or []),
            "framework_feedback": list(
                item.get("framework_feedback") or []),
        })
    return rows


def build_explorer_prompt(context, *, platform: str = "") -> str:
    """Ask Qwen to choose the next visible entry across the active surface."""
    feedback = str(context.get("framework_feedback") or "").strip()
    feedback_section = (
        f"\n框架对上一项意见的反馈：\n{feedback}\n"
        if feedback else ""
    )
    return f"""
你是一名 GUI 应用探索助手。

图 1 是应用的最新完整截图。你的目标是自主决定当前最值得尝试的下一步，以发现尚未观察到的功能界面或功能入口。

应用：{str(context.get("application_name") or "")}
当前界面：{str(context.get("current_interface") or "")}
平台：{platform}

下面是框架此前在当前界面中观察并保存的待探索入口：

{json.dumps(_entry_rows(context), ensure_ascii=False)}
{feedback_section}
这些入口是供你判断的观察记录，不是必须依次执行的指令。记录可能存在命名误差、已经不在当前前景界面，或被新的前景内容遮挡；以图 1 中当前最前方、实际接收操作的界面为准。

你可以自由选择任意一个入口，不必遵循列表顺序。只有当该入口当前可见、可操作，并且尝试它有助于继续了解应用时才选择。

每个入口附带的 previous_results 和 framework_feedback 是此前真实执行、定位或核验得到的反馈。请据此避免机械重复无效选择；但如果当前截图已经改变并明确支持重试，仍可再次选择。

框架会在你提出选择后独立完成当前帧定位、点击位置核验、动作执行和结果观察，并把成功或失败事实反馈给后续判断。不要输出坐标，也不要假定动作一定成功。

如果截图中没有任何候选可以可靠执行，返回 null 并说明直接可见的原因。不要仅为了建立返回路径而离开仍有可探索内容的当前界面。

只输出以下两种 JSON 之一，不要输出其他文字：

{{"selected_entry_id":"e0","reason":"选择该入口的简短理由"}}
{{"selected_entry_id":null,"reason":"当前不执行任何候选的直接可见原因"}}
""".strip()


def build_route_choice_prompt(context) -> str:
    """Ask Qwen which known interface with pending work to revisit next."""
    feedback = str(context.get("framework_feedback") or "").strip()
    feedback_section = (
        f"\n框架对上一项意见的反馈：\n{feedback}\n"
        if feedback else ""
    )
    pages = []
    for item in context.get("candidate_pages") or []:
        if not isinstance(item, dict):
            continue
        pages.append({
            "page_id": str(item.get("page_id") or ""),
            "name": str(item.get("name") or ""),
            "pending_entries": list(item.get("pending_entries") or []),
            "pending_regions": list(item.get("pending_regions") or []),
            "previous_route_feedback": list(
                item.get("previous_route_feedback") or []),
        })
    return f"""
你正在自主探索一个 GUI 应用。

图 1 是当前最新完整截图。当前界面的本地入口已经处理完毕，下面这些已知界面仍有待探索内容。请选择下一处继续探索的界面。

应用：{str(context.get("application_name") or "")}
当前界面：{str(context.get("current_interface") or "")}

{json.dumps(pages, ensure_ascii=False)}
{feedback_section}
page_id 只在本次选择中有效。你负责选择探索方向；框架随后使用已有的真实动作边前往该界面，并把实际到达位置或失败原因反馈给你。不要提出坐标或具体返回步骤。

如果这些界面根据现有信息都不适合继续，返回 null 并说明原因。

只输出以下两种 JSON 之一，不要输出其他文字：

{{"selected_page_id":"p0","reason":"选择该界面的简短理由"}}
{{"selected_page_id":null,"reason":"当前不前往任何候选的理由"}}
""".strip()


__all__ = ["build_explorer_prompt", "build_route_choice_prompt"]
