"""Compact click-only Explorer prompts."""

from __future__ import annotations


def _click_name(platform: str) -> str:
    return "click" if str(platform or "").casefold() in {
        "android", "androidworld",
    } else "CLICK"


def _area_description(context) -> str:
    name = " ".join(str(
        context.get("region_name") or "functional area"
    ).replace("_", " ").split())
    description = " ".join(str(
        context.get("region_description") or ""
    ).replace("_", " ").split())
    if description and description.casefold() != name.casefold():
        return f"{name}：{description}"
    return name


def _attempt_summary(attempt) -> str:
    action = attempt.get("action") if isinstance(attempt, dict) else {}
    action_type = str((action or {}).get("action_type") or "action")
    outcome = str((attempt or {}).get("outcome") or "unknown result")
    actual = str((attempt or {}).get("actual_result") or "").strip()
    verified = "verified" if bool((attempt or {}).get("verified")) else "unverified"
    result = f"{action_type} -> {actual}" if actual else f"{action_type} -> {outcome}"
    return f"{result} ({verified})"


def _failure_summary(failure) -> str:
    kind = str((failure or {}).get("failure_kind") or "unknown")
    try:
        attempts = max(1, int((failure or {}).get("attempts") or 1))
    except (TypeError, ValueError):
        attempts = 1
    return f"{kind.replace('_', ' ')} × {attempts}"


def _pending_lines(context) -> list[str]:
    rows = []
    for item in context.get("pending_buttons") or []:
        choice = str(item.get("choice_id") or "")
        name = str(item.get("name") or "button")
        description = str(item.get("description") or "").strip()
        visible_state = str(item.get("visible_state") or "").strip()
        safety = str(item.get("execution_safety") or "").strip()
        attempts = [
            _attempt_summary(attempt) for attempt in item.get("attempts") or []
            if isinstance(attempt, dict)
        ]
        history = "; ".join(attempts) if attempts else "none"
        failures = [
            _failure_summary(failure)
            for failure in item.get("failures") or []
            if isinstance(failure, dict)
        ]
        failure_context = (
            f"; failures={'；'.join(failures)}"
            if failures else "")
        semantics = "; ".join(
            value for value in (
                f"description={description}" if description else "",
                f"state={visible_state}" if visible_state else "",
                f"safety={safety}" if safety else "",
            ) if value)
        rows.append(
            f"- {choice}: {name}; {semantics + '; ' if semantics else ''}"
            f"attempts={history}"
            f"{failure_context}.")
    return rows or ["- none."]


def _verified_lines(context, key: str = "verified_buttons") -> list[str]:
    rows = []
    for item in context.get(key) or []:
        verified_id = str(item.get("verified_id") or "")
        name = str(item.get("name") or "button")
        source = str(item.get("source_interface") or "").strip()
        source_region = str(item.get("source_region") or "").strip()
        attempts = [
            _attempt_summary(attempt) for attempt in item.get("attempts") or []
            if isinstance(attempt, dict) and bool(attempt.get("verified"))
        ]
        if attempts:
            location_parts = [
                value for value in (source, source_region) if value]
            location = (
                f" on {' / '.join(location_parts)}"
                if location_parts else "")
            rows.append(
                f"- {verified_id}: {name}{location}; {'; '.join(attempts)}.")
    return rows or ["- none."]


def _result_contract(platform: str) -> list[str]:
    click = _click_name(platform)
    return [
        "为候选控件给出以下结果：",
        "- covered：一个已提供的 verified 控件已经产生相同功能结果；引用其 verified_id，并根据实际结果说明为何相同。",
        "- semantic_only：当前截图和描述已经足以确认，执行该控件不会增加新的目标应用功能、状态变化或功能入口证据；说明依据。",
        f"- next_action：从仍待探索的安全候选中至多选择一个 {click}，用于发现或验证不同的功能结果。",
        "每个 choice_id 只出现一次。仅当 covered 与 semantic_only 已处理其余全部候选时，next_action 才为 null。",
        "只输出 JSON：",
        '{"covered":[{"choice_ids":["c1"],"by_verified":"v0","reason":"..."}],"semantic_only":[{"choice_id":"c2","reason":"..."}],"next_action":{"action_type":"' + click + '","choice_id":"c0","reason":"..."}}',
    ]


def build_explorer_prompt(context, *, platform: str) -> str:
    """Present one human-readable area and its compact source-local ledger."""
    click = _click_name(platform)
    return "\n".join([
        "你是一名 GUI 探索决策专家。请根据当前截图和已验证动作事实，决定这个 Region 的下一步探索。",
        f"应用：{context.get('application_name') or '未知'}",
        f"平台：{platform}",
        f"当前界面：{context.get('current_interface') or '未知'}",
        f"当前 Region：{_area_description(context)}",
        f"本轮可执行动作只有 {click}；返回 choice_id，坐标由 Grounder 在执行前定位。",
        f"next_action 选择由 {click} 单独产生立即可观察新结果的候选；若 {click} "
        f"只让控件准备接受后续非 {click} 动作且本身不产生新功能、状态或入口，则归入 semantic_only。",
        "当前截图是主要证据；Inventory 描述、历史尝试和失败记录是辅助事实。",
        "next_action 仅选择 execution_safety=safe 且可能发现或验证不同功能结果的候选。历史失败不阻止当前截图支持的重试。",
        "verified 结果可能来自当前 State，也可能来自经 VLM 映射确认的同一稳定 Region；这些结果都可作为 covered 的代表。只按实际功能结果判断，框架会独立复核。",
        "判断相同结果时比较动作产生的界面或状态变化以及后续可用功能。当 verified 结果已证明某个参数化操作的机制与后续功能空间时，该操作的所有其他参数值或数据实例统一归入 covered，并引用该 verified 结果；next_action 只从尚无此类代表、且功能机制或后续功能空间可能不同的候选中选择。一个代表足以覆盖最小值、最大值、首项及其他样本值。文字、位置或同属一个 Region 只提供上下文。",
        "待探索候选：",
        *_pending_lines(context),
        "当前界面的 verified 控件与实际结果：",
        *_verified_lines(context),
        "同一稳定 Region 的其他 verified 结果：",
        *_verified_lines(context, "shared_verified_buttons"),
        *_result_contract(platform),
    ])


def build_explorer_repair_prompt(
        context, *, platform: str, errors, pending_buttons) -> str:
    """Ask only about choices left unresolved by an invalid first reply."""
    repair_context = dict(context)
    repair_context["pending_buttons"] = list(pending_buttons or [])
    return "\n".join([
        "你是一名 GUI 探索决策专家。请修正同一截图的上一份无效回复。",
        f"应用：{context.get('application_name') or '未知'}",
        f"平台：{platform}",
        f"当前界面：{context.get('current_interface') or '未知'}",
        f"当前 Region：{_area_description(context)}",
        "仍待判断的候选：",
        *_pending_lines(repair_context),
        "当前界面的 verified 控件与实际结果：",
        *_verified_lines(context),
        "同一稳定 Region 的其他 verified 结果：",
        *_verified_lines(context, "shared_verified_buttons"),
        "上一份回复的问题：",
        *[f"- {error}" for error in errors],
        "仅重新判断以上候选，并按现有证据返回一份完整修正结果。",
        *_result_contract(platform),
    ])


__all__ = ["build_explorer_prompt", "build_explorer_repair_prompt"]
