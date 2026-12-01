import json
from collections import deque


def _via(data, cid):
    return data.get("controls", {}).get(cid, {}).get("name") or cid or "区块"


def _action_tag(action):
    return f"[{action}]" if action and action not in ("left_click", "click") else ""


def compute_entry_depths(regions: dict, entry_regions: list[str]) -> dict[str, int]:
    """Find the shortest forward depth from any registered entry region."""
    depths = {rid: 0 for rid in entry_regions if isinstance(rid, str) and rid in regions}
    queue = deque(depths)
    while queue:
        rid = queue.popleft()
        for edge in regions[rid].get("transitions", []):
            dest = edge.get("to_region")
            if edge.get("note") == "return" or dest not in regions or dest in depths:
                continue
            depths[dest] = depths[rid] + 1
            queue.append(dest)
    return depths


def find_region_path(regions: dict, start_regions: str | list[str], target_region: str) -> list[dict]:
    raw_starts = [start_regions] if isinstance(start_regions, str) else list(start_regions)
    starts = list(dict.fromkeys(r for r in raw_starts if isinstance(r, str) and r in regions))
    if not starts or target_region not in regions or target_region in starts:
        return []
    queue = deque(starts)
    parents: dict[str, dict | None] = {r: None for r in starts}
    while queue:
        rid = queue.popleft()
        for edge in regions[rid].get("transitions", []):
            dest = edge.get("to_region")
            if dest in parents or dest not in regions:
                continue
            parents[dest] = {
                "from_region": rid,
                "from_control": edge["from_control"],
                "action": edge.get("action", ""),
                "to_region": dest,
            }
            if dest == target_region:
                path = []
                cur = dest
                while parents[cur] is not None:
                    hop = parents[cur]
                    path.append(hop)
                    cur = hop["from_region"]
                return path[::-1]
            queue.append(dest)
    return []


def format_region_path(data: dict, path: list[dict]) -> str:
    if not path:
        return ""
    parts = [path[0]["from_region"]]
    for hop in path:
        cid = hop["from_control"]
        name = _via(data, cid)
        label = f"{cid} {name}" if cid and name != cid else name
        parts.append(f" --[{label}{_action_tag(hop.get('action'))}]--> {hop['to_region']}")
    return "".join(parts)


def _inspection(region):
    return "已识别" if region["inspected"] else "未识别"


def render_skeleton_tree(
    data: dict, focus_region: str | None = None, visible_regions: list[str] | None = None,
) -> str:
    regions = data["regions"]
    if not regions:
        return "（尚无已登记区块）"
    vis_set = set(visible_regions if visible_regions is not None else data.get("visible_regions", []))
    controls = data.get("controls", {})
    total_controls = len(controls)
    expanded_names = set()
    if total_controls > 100:
        anchors = vis_set | {focus_region}
        expanded_names.update(anchors)
        for rid, region in regions.items():
            for edge in region["transitions"]:
                dest = edge["to_region"]
                if rid in anchors:
                    expanded_names.add(dest)
                if dest in anchors:
                    expanded_names.add(rid)
    incoming = {edge["to_region"] for region in regions.values() for edge in region["transitions"]
                if edge.get("note") != "return"}
    starts = [rid for rid in regions if rid not in incoming]
    seen = set()
    lines = []
    for start in [*starts, *regions]:
        if start in seen:
            continue
        stack = [(start, 0, None, "")]
        while stack:
            rid, depth, cid, act = stack.pop()
            if rid in seen or rid not in regions:
                continue
            seen.add(rid)
            region = regions[rid]
            via = f"├─ 经 {_via(data, cid)}{_action_tag(act)} -> " if depth else ""
            tags = []
            if rid == focus_region:
                tags.append("当前聚焦")
            elif rid in vis_set:
                tags.append("当前可见")
            mark = f" [{'/'.join(tags)}]" if tags else ""
            names = [controls[cid]["name"] for cid in region["controls"] if cid in controls]
            status = _inspection(region)
            if names and (total_controls <= 100 or rid in expanded_names):
                status += ": " + "、".join(names)
            else:
                status += f", {len(names)}控件"
            lines.append(
                f"{'  ' * depth}{via}{rid} {region['name']} "
                f"({status}){mark}"
            )
            for edge in reversed(region["transitions"]):
                if edge.get("note") != "return":
                    stack.append((edge["to_region"], depth + 1, edge["from_control"], edge.get("action", "")))
    return "\n".join(lines)


def render_region_detail(data: dict, region_id: str) -> str:
    region = data["regions"][region_id]
    header = f"[{region_id}] {region['name']}"
    if region["role"]:
        header += f" - {region['role']}"
    lines = [f"{header} ({_inspection(region)})"]
    for cid in region["controls"]:
        control = data["controls"][cid]
        parts = [f"- {cid} {control['name']}"]
        if control["features"]:
            parts.append(f"特征: {control['features']}")
        if control["usage"]:
            parts.append(f"用法: {control['usage']}")
        if control["parameters"]:
            parts.append("参数: " + json.dumps(control["parameters"], ensure_ascii=False))
        if control["conditions"]:
            parts.append("条件: " + "、".join(control["conditions"]))
        lines.append(" | ".join(parts))
    for task in data["tasks"].values():
        if task["region_id"] == region_id and task["status"] == "pending":
            defer_tag = " [延后验证]" if task.get("defer") else ""
            lines.append(f"? {task['id']} [{task['control_id'] or '区块'}]{defer_tag} {task['question']}")
    return "\n".join(lines)


def _terminal_task_record(task: dict, *, include_last_action: bool) -> str:
    status = {"done": "已完成", "skipped": "已跳过"}[task["status"]]
    parts = [f"- {task['id']} [{status}] [{task['region_id']} {task.get('control_id') or '区块'}] {task['question']}"]
    history = task.get("history") or []
    last = history[-1] if history else {}
    observation = last.get("answer") if include_last_action else None
    if task.get("answer") and task["answer"] != observation:
        parts.append(f"任务结束记录：{task['answer']}")
    if not history:
        parts.append("本任务无已记录动作")
    elif include_last_action:
        action = {key: last[key] for key in ("action", "target", "control_id", "coordinate", "keys", "text", "pixels")
                  if last.get(key)}
        parts.append("最后一次动作记录：" + json.dumps(action, ensure_ascii=False, separators=(",", ":")))
        parts.append("该动作后的更新记录：" + (observation or "无观察描述"))
    return " | ".join(parts)


def render_global_audit_context(data: dict, scope_regions: list[str] | None = None) -> str:
    regions = data["regions"]
    scope = set(scope_regions or ())
    knowledge_fields = ("usage", "parameters", "conditions")
    if scope:
        knowledge_fields = ("features", *knowledge_fields)
    inventory = []
    for rid, region in regions.items():
        if (scope and rid not in scope) or (not scope and not region["inspected"]):
            continue
        inventory.append(f"[{rid}] {region['name']}")
        for cid in region["controls"]:
            control = data["controls"][cid]
            label = f"- {cid} {control['name']}"
            knowledge = {key: control[key] for key in knowledge_fields if control.get(key)}
            if knowledge:
                label += " | " + json.dumps(knowledge, ensure_ascii=False)
            inventory.append(label)

    task_summary = []
    pending_tasks = []
    for task in data["tasks"].values():
        if scope and task["region_id"] not in scope:
            continue
        status = task["status"]
        if status == "pending":
            defer_tag = " [defer]" if task.get("defer") else ""
            pending_tasks.append(
                f"- {task['id']} [{task['region_id']} {task['control_id'] or '区块'}]{defer_tag} {task['question']}"
            )
        elif status in ("done", "skipped"):
            task_summary.append(_terminal_task_record(task, include_last_action=status == "skipped"))

    sections = [
        "全局骨架树：\n" + render_skeleton_tree(data),
        ("范围内区块及控件：\n" if scope else "已识别区块及控件：\n")
        + ("\n".join(inventory) or "（无）"),
        "已完成和已跳过任务：\n" + ("\n".join(task_summary) or "（无）"),
        "已有待办任务：\n" + ("\n".join(pending_tasks) or "（无）"),
    ]
    if scope_regions:
        scope_names = [f"{rid} {regions[rid]['name']}" for rid in scope_regions if rid in regions]
        sections.insert(0, "局部功能区核对范围：" + "、".join(scope_names))
    return "\n\n".join(sections)


def render_context(
    data: dict, *, focus_region: str | None, mode: str,
    source_control: str | None = None, task_region: str | None = None, task_control: str | None = None,
) -> str:
    regions = data["regions"]
    vis = [r for r in data.get("visible_regions", []) if r in regions]
    vis_line = ("当前画面可见区块：" + "、".join(f"{r} {regions[r]['name']}" for r in vis)
                if vis else "当前画面可见区块：（待识别）")
    details = [render_region_detail(data, focus_region)] if focus_region in regions else []
    tree = render_skeleton_tree(data, focus_region, vis)
    if mode == "propose_tasks":
        if focus_region not in regions:
            return ""
        sections = [vis_line, *details, tree]
        active_task = data["tasks"].get(data.get("active_task_id"))
        continuing = (
            active_task is not None and active_task["status"] == "pending"
            and active_task.get("continuation_region") == focus_region
        )
        if continuing:
            sections.append(
                "当前正由活跃任务在此区块续接（请勿为同一操作重复提题，只为本页其他独立未知提题）：\n"
                f"- {active_task['id']} [{active_task['region_id']}->{focus_region}] {active_task['question']}"
            )
        other_pending = [
            f"- {t['id']} [{t['region_id']}] {t['question']}"
            for t in data["tasks"].values()
            if t["status"] == "pending" and t["region_id"] != focus_region
            and not (continuing and t is active_task)
        ]
        if other_pending:
            sections.append("全局已有待办任务：\n" + "\n".join(other_pending))
        return "\n\n".join(sections)

    if mode == "inspect":
        return "\n\n".join([vis_line, *details, tree])
    if mode == "act":
        extra = ([render_region_detail(data, task_region)]
                 if task_region in regions and task_region != focus_region else [])
        if task_region in regions and data["controls"].get(task_control, {}).get("region_id") == task_region:
            prior_tasks = [
                _terminal_task_record(task, include_last_action=True) for task in data["tasks"].values()
                if task["region_id"] == task_region and task.get("control_id") == task_control
                and task["status"] in ("done", "skipped")
            ]
            if prior_tasks:
                extra.append("同一控件的既往任务（结合动作后的观察判断当前前提）：\n" + "\n".join(prior_tasks))
        return "\n\n".join([vis_line, *details, *extra, tree])
    if mode == "update":
        source = data["controls"].get(source_control, {}).get("region_id", focus_region)
        expanded = {focus_region}
        if source in regions:
            if source not in expanded:
                details.append(render_region_detail(data, source))
                expanded.add(source)
            if source_control is not None:
                for edge in regions[source]["transitions"]:
                    rid = edge["to_region"]
                    if edge["from_control"] == source_control and rid in regions and rid not in expanded:
                        details.append(render_region_detail(data, rid))
                        expanded.add(rid)
        for rid in vis:
            if rid not in expanded:
                details.append(render_region_detail(data, rid))
                expanded.add(rid)
        prior = f"action prior: source_region={source}, source_control={source_control}"
        return "\n\n".join([vis_line, tree, *details, prior])
    raise ValueError(f"Unknown context mode: {mode}")
