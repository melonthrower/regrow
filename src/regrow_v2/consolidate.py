"""Clean an exploration graph and synthesize its reusable functions."""
import json
import os
import re
from collections import deque
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

from .prompts import (_KNOWLEDGE, _STRING, _array, _compact, _normalize_object, _object,
                      _read_json, build_retry_request)
from .tree import render_skeleton_tree

_IDS = _array(_STRING)
_TYPE_PLACEHOLDERS = {
    "文本", "自由文本", "字符串", "text", "string", "str",
    "数字", "整数", "数值", "number", "integer", "int",
}
_MAP = _object(merges=_array(_object(keep=_STRING, drop=_IDS)),
               rewrites=_array(_object(id=_STRING, name=_STRING, **_KNOWLEDGE)))
_FUNCTION = _object(
    name=_STRING, summary=_STRING, entry_region=_STRING, involved_regions=_IDS, controls=_IDS,
    parameters={"type": "object"}, param_controls={"type": "object"}, preconditions=_IDS)
_REDUCE = _object(functions=_array(_FUNCTION))
_MAP_PROMPT = (
    "整理本区块内的控件。merges 只合并同一个物理控件的不同状态（Start、Start / Pause、"
    "Start / Pause / Resume）或同一关闭按钮的重复记录。外观相似的独立命令必须保留。"
    "rewrites 以保留的 ID 压缩逐步观察日志，写出单个可复用操作的用法。结合合并前各条记录，"
    "恢复被后续步骤覆盖的参数及选项。若控件含有 task_answers，将其中发现的具体选项、参数或条件纳入该控件的 rewrites 条目。"
    "每条改写保留完整参数和必要条件，未变化的值照录；无需修改时返回空数组。")
_REDUCE_PROMPT = (
    "结合全局骨架树与当前分块的区块、控件及实际访问边，提炼 entry_region 位于 entry_regions 内的可复用单元功能。"
    "原子操作以发起业务流程的主内容区为 entry_region；辅助填写的弹窗和下拉菜单归入同一功能，"
    "单个表单字段或未完成业务操作的中间步骤不单列功能。"
    "每个功能对应一个可复用能力，新增、编辑、删除等独立操作分别提炼。"
    "同一个开关或多状态设置合并为一个功能，用参数表达各种状态，不拆成启用/停用或查看/设置等多个功能。"
    "纯切页导航、外部帮助、关于入口及单纯取消或关闭弹窗不计为业务功能；取消或关闭也不列作正向创建的必经控件。"
    "existing_functions 中已有相同业务结果时，跳过重复提炼。"
    "在 preconditions 中写明执行前必须存在的业务对象或运行状态，例如编辑闹钟需要已有闹钟，暂停计时需要计时器正在运行。"
    "app_entry_regions 描述冷启动时已打开的界面。可直接在初始界面执行的操作（如编辑默认的空白文档、切换全局设置）填 preconditions=[]。"
    "保留完整的已知参数、枚举原值、范围和前置条件，并在 param_controls 中将每个参数名映射到对应的控件 ID。"
    '自由输入参数使用类型字符串（如 "文本"、"整数"），仅有限枚举选项使用数组。'
    "使用给出的真实 ID；只组织已有证据支持的操作。")


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile("w", dir=path.parent, suffix=".tmp", encoding="utf-8", delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


class _JsonModel:
    def __init__(self, call_model):
        self.call_model = call_model
        self.calls_used = 0

    def ask(self, stage, prompt, context, schema, *, screenshots=(), validate=None):
        request = {"stage": stage, "system_prompt": prompt, "schema": schema,
                   "user_prompt": _compact(context) + "\nJSON Schema：" + _compact(schema),
                   "screenshots": list(screenshots)}
        for attempt in range(2):
            self.calls_used += 1
            raw = self.call_model(request)
            data = _read_json(raw) if isinstance(raw, str) else raw
            try:
                if not isinstance(data, dict):
                    raise ValueError("需要 JSON 对象")
                for key, field in schema["properties"].items():
                    if field["type"] == "array" and field["items"]["type"] == "object":
                        if not isinstance(data.get(key), list) or not all(isinstance(v, dict) for v in data[key]):
                            raise ValueError(f"{key} 需要对象数组")
                return validate(data) if validate else data
            except ValueError as error:
                if attempt:
                    raise ValueError(f"{stage}: {error}") from error
                request = build_retry_request(request, str(raw), str(error))


def _valid_ids(values, known):
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and v in known))


def validate_frozen_graph(graph: dict, label: str = "") -> dict:
    """Check references used by generation and collection before either consumes a graph."""
    regions = graph["regions"]
    controls = graph.get("controls", {})

    def require(condition, source, field, ref):
        if not condition:
            raise ValueError(f"{label} {source}: invalid {field} reference {ref!r}")

    def internal(rid):
        return isinstance(rid, str) and rid in regions and not regions[rid].get("external")

    for rid in graph.get("entry_regions", []):
        require(internal(rid), graph.get("app", "graph"), "entry_regions", rid)
    for rid, region in regions.items():
        for cid in region.get("controls", []):
            require(isinstance(cid, str) and cid in controls, rid, "controls", cid)
        for edge in region.get("transitions", []):
            dest = edge.get("to_region")
            require(isinstance(dest, str) and dest in regions, rid, "to_region", dest)
            cid = edge.get("from_control")
            if cid:
                require(isinstance(cid, str) and cid in controls, rid, "from_control", cid)
                owner = controls[cid].get("region_id")
                require(not owner or owner == rid, rid, f"from_control {cid} region_id", owner)

    functions = graph.get("functions", {})
    entries = functions.items() if isinstance(functions, dict) else (
        (fn.get("id", ""), fn) for fn in functions
    )
    for fid, fn in entries:
        entry = fn.get("entry_region")
        involved = fn.get("involved_regions", [])
        require(internal(entry), fid, "entry_region", entry)
        require(entry in involved, fid, "involved_regions missing entry_region", entry)
        for rid in involved:
            require(internal(rid), fid, "involved_regions", rid)
        function_controls = fn.get("controls", [])
        for cid in function_controls:
            require(isinstance(cid, str) and cid in controls, fid, "controls", cid)
            owner = controls[cid].get("region_id")
            require(not owner or owner in involved, fid, f"control {cid} region_id", owner)
        for name, cid in fn.get("param_controls", {}).items():
            require(name in fn.get("parameters", {}), fid, "param_controls parameter", name)
            require(isinstance(cid, str) and cid in controls, fid, f"param_controls[{name}]", cid)
            require(not function_controls or cid in function_controls, fid,
                    f"param_controls[{name}] outside controls", cid)
    return graph


def _is_type_placeholder_list(domain):
    return (
        isinstance(domain, list) and len(domain) == 1
        and isinstance(domain[0], str) and domain[0].strip().casefold() in _TYPE_PLACEHOLDERS
    )


def _conditions(values):
    first = {}
    for value in values:
        first.setdefault(re.sub(r"[\s。.;；]+$", "", value.strip()), value)
    return list(first.values())


def _clean_edges(regions, controls, aliases):
    for rid, region in regions.items():
        edges = {}
        for edge in region.get("transitions", []):
            cid, dest = edge.get("from_control"), edge.get("to_region")
            if dest not in regions or dest == rid:
                continue
            if cid:
                while cid in aliases:
                    cid = aliases[cid]
                if cid not in controls or cid in regions:
                    continue
            elif not edge.get("action"):
                continue
            cid = cid or None
            key = (cid, edge.get("action", ""), dest, edge.get("note", ""))
            edges.setdefault(key, {**edge, "from_control": cid})
        region["transitions"] = list(edges.values())


def _region_detail(rid, region, controls, *, features=False, control_answers=None):
    defaults = {"name": "", "usage": "", "parameters": {}, "conditions": []}
    if features:
        defaults["features"] = ""
    items = [dict(id=cid, **{key: controls[cid].get(key, default) for key, default in defaults.items()})
             for cid in region.get("controls", []) if cid in controls]
    if control_answers:
        for item in items:
            if answers := control_answers.get(item["id"]):
                item["task_answers"] = answers
    return {"id": rid, "name": region.get("name", ""), "role": region.get("role", ""), "controls": items}


def _apply_edits(rid, region, controls, reply, aliases):
    members = {cid for cid in region["controls"]
               if cid in controls and controls[cid].get("region_id", rid) == rid}
    for merge in reply["merges"]:
        keep, drop = merge.get("keep"), merge.get("drop")
        if not isinstance(keep, str) or keep not in members or not isinstance(drop, list) or keep in drop:
            continue
        if not all(isinstance(cid, str) and cid in members for cid in drop):
            continue
        for cid in set(drop):
            aliases[cid] = keep
            del controls[cid]
            members.remove(cid)
    region["controls"] = [cid for cid in region["controls"] if cid not in aliases]
    for edit in reply["rewrites"]:
        cid = edit.get("id")
        if not isinstance(cid, str) or cid not in members:
            continue
        for key in ("name", "usage"):
            if isinstance(edit.get(key), str) and edit[key].strip():
                controls[cid][key] = edit[key].strip()
        if isinstance(edit.get("parameters"), dict):
            controls[cid]["parameters"] = edit["parameters"]
        if isinstance(edit.get("conditions"), list) and all(isinstance(s, str) for s in edit["conditions"]):
            controls[cid]["conditions"] = _conditions(edit["conditions"])


def _chunks(regions, max_regions, max_controls):
    unseen = {rid for rid, region in regions.items() if not region["external"]}
    indeg = {rid: 0 for rid in unseen}
    for rid in unseen:
        for edge in regions[rid]["transitions"]:
            if edge["to_region"] in indeg:
                indeg[edge["to_region"]] += 1
    for start in sorted(unseen, key=lambda rid: (indeg[rid] > 0, rid)):
        if start not in unseen:
            continue
        queue = deque([start])
        unseen.remove(start)
        chunk, size = [], 0
        while queue:
            rid = queue.popleft()
            count = len(regions[rid]["controls"])
            if chunk and (len(chunk) >= max_regions or size + count > max_controls):
                yield chunk
                chunk, size = [], 0
            chunk.append(rid)
            size += count
            for edge in regions[rid]["transitions"]:
                dest = edge["to_region"]
                if dest in unseen:
                    unseen.remove(dest)
                    queue.append(dest)
        yield chunk


def consolidate_graph(graph_path: Path, output_path: Path, call_model, *,
                      max_chunk_regions: int = 5, max_chunk_controls: int = 30) -> dict:
    if min(max_chunk_controls, max_chunk_regions) < 1:
        raise ValueError("Chunk bounds must be positive")
    graph = json.loads(Path(graph_path).read_text(encoding="utf-8"))
    regions, controls = deepcopy(graph["regions"]), deepcopy(graph["controls"])
    for control in controls.values():
        control["conditions"] = _conditions(control.get("conditions", []))
    for region in regions.values():
        region["external"] = bool(region.get("external")) or (not region.get("inspected") and not region.get("controls"))
        region.setdefault("controls", [])
    _clean_edges(regions, controls, {})

    control_answers: dict[str, list[str]] = {}
    for task in graph.get("tasks", {}).values():
        cid = task.get("control_id")
        if task.get("status") != "done" or cid not in controls:
            continue
        answer = (task.get("answer") or "").strip()
        if answer:
            answers = control_answers.setdefault(cid, [])
            if answer not in answers:
                answers.append(answer)

    model, aliases = _JsonModel(call_model), {}
    for rid, region in regions.items():
        if region["external"]:
            continue
        detail = _region_detail(rid, region, controls, features=True, control_answers=control_answers)
        if len(region["controls"]) <= 1 and not any(
            item.get("task_answers") or "；" in item["usage"] or len(item["usage"]) > 100
            for item in detail["controls"]
        ):
            continue
        reply = model.ask("consolidate_map", _MAP_PROMPT, detail, _MAP)
        _apply_edits(rid, region, controls, reply, aliases)
    if aliases:
        _clean_edges(regions, controls, aliases)

    visible = {rid: r for rid, r in regions.items() if not r["external"]}
    visible_controls = {cid: c for cid, c in controls.items() if c.get("region_id") in visible}
    skeleton = render_skeleton_tree({"regions": visible, "controls": controls})
    entry_regions = _valid_ids(graph.get("entry_regions", []), visible)
    app_entry_regions = [
        {"id": rid, "name": visible[rid].get("name", ""), "role": visible[rid].get("role", "")}
        for rid in entry_regions
    ]
    functions = []
    chunks = list(_chunks(regions, max_chunk_regions, max_chunk_controls))
    for chunk in chunks:
        expanded = list(dict.fromkeys([
            *chunk,
            *(e["to_region"] for rid in chunk for e in regions[rid]["transitions"]
              if e["to_region"] in visible),
        ]))
        summary = [dict(_region_detail(rid, regions[rid], controls), transitions=regions[rid]["transitions"])
                   for rid in expanded]
        existing_functions = [
            {key: fn[key] for key in ("id", "name", "entry_region", "involved_regions", "controls", "preconditions")}
            for fn in functions
        ]
        context = {"skeleton": skeleton, "entry_regions": chunk, "regions": summary,
                   "existing_functions": existing_functions, "app_entry_regions": app_entry_regions}
        reply = model.ask("consolidate_reduce", _REDUCE_PROMPT, context, _REDUCE)
        for raw in reply["functions"]:
            fn = _normalize_object(raw, _FUNCTION)
            entry = fn["entry_region"]
            if entry not in visible:
                continue
            fn["parameters"] = {
                name: domain[0] if _is_type_placeholder_list(domain) else domain
                for name, domain in fn["parameters"].items()
            }
            fn["param_controls"] = {
                k: v for k, v in fn["param_controls"].items()
                if k in fn["parameters"] and isinstance(v, str) and v in visible_controls
            }
            fn["controls"] = _valid_ids([*fn["controls"], *fn["param_controls"].values()], visible_controls)
            owners = [visible_controls[cid]["region_id"] for cid in fn["controls"]]
            fn["involved_regions"] = _valid_ids([entry, *fn["involved_regions"], *owners], visible)
            key = fn["name"].strip().casefold()
            fn_controls = set(fn["controls"])
            fn_regions = set(fn["involved_regions"])
            if any(
                old["name"].strip().casefold() == key
                and (not fn_controls or not old["controls"]
                     or not fn_controls.isdisjoint(old["controls"])
                     or not fn_regions.isdisjoint(old["involved_regions"]))
                for old in functions
            ):
                continue
            functions.append({**fn, "id": f"f{len(functions) + 1:04d}"})
    stats = {"calls_used": model.calls_used, "regions_total": len(regions),
             "regions_external": sum(r["external"] for r in regions.values()),
             "controls_before": len(graph["controls"]), "controls_after": len(controls),
             "chunks": len(chunks), "functions_count": len(functions)}
    frozen = {"app": graph.get("app", ""), "regions": regions, "controls": controls,
              "functions": functions, "stats": stats}
    if entry_regions:
        frozen["entry_regions"] = entry_regions
    validate_frozen_graph(frozen, str(output_path))
    _write_json(output_path, frozen)
    return frozen
