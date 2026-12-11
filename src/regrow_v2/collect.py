"""Collect screenshot-grounded platform actions with guidance from a frozen graph."""
import json
import re
from collections.abc import Sequence
from pathlib import Path

from jsonschema import Draft7Validator

from .consolidate import _IDS, _JsonModel, _region_detail, _valid_ids, _write_json, validate_frozen_graph
from .generate import _function_index, _generation_catalog, normalize_verification_contract
from .seed_env import snapshot_file_checks, verify_file_checks
from .prompts import _STRING, _array, _object, _read_json, platform_action_schema, validate_platform_action
from .tree import find_region_path, render_skeleton_tree

_GOAL = _object(id=_STRING, target_region=_STRING, goal=_STRING, done_signal=_STRING)
_PLAN_SCHEMA = _object(visible_regions=_IDS, goals=_array(_GOAL))
_THINK_LEAK_RE = re.compile(
    r"\b(?:[rcf]\d{4}|g\d{1,4})\b|图\s*[12]|前后(?:画面|截图|对比)"
    r"|completed_goals|prev_step_effective|prev_step_observation|local_changed|screen_change_pct|next_navigation|\bnavigation\b|检查点|子目标"
)
_BOOL = {"type": "boolean"}
_VERIFY_SCHEMA = _object(source_verified=_BOOL, committed=_BOOL, instruction_satisfied=_BOOL,
                 evidence_summary=_STRING, unmet_requirements=_IDS)
_VERIFY_PROMPT = """Verify the public instruction using the chronological numbered screenshots, action ledger and checked file evidence.
The last anchor is the final observed state. Actions at or after that frame cannot prove a later commit.
Judge source_verified independently: when the instruction requires reading a source, verify that the correct source was accessed and its relevant facts read. Otherwise return true.
Judge committed independently: require the requested change to be confirmed in the intended application or supported by persisted file evidence.
If the final frame still shows an unconfirmed picker, set committed false. An unconfirmed editor, unsaved change or result only in the wrong application also fails commit. For a pure query set committed true.
Judge instruction_satisfied against every public requirement including all requested answer components.
Treat expected_params and expected_answer as environment references, never as additional requirements or proof.
Accept natural equivalents, relative date labels such as Tmrw or Monday in context, and truncated labels supported by the ledger.
Use actual observations to interpret ambiguous screenshots. Ledger intent or a claimed action alone cannot establish a final state.
For queries compare the supplied answer with the requested facts and observed evidence.
List each missing public requirement in unmet_requirements, or return an empty list if none.
Briefly cite the decisive evidence in evidence_summary and return the requested JSON object."""


def _step_schema(platform: str) -> dict:
    actions = platform_action_schema(platform)["anyOf"]
    return _object(
        status={"type": "string", "enum": ["continue", "done", "failed"]},
        prev_step_effective={"type": "boolean"}, prev_step_observation=_STRING, visible_regions=_IDS,
        active_goal=_STRING, completed_goals=_IDS, reason=_STRING, think=_STRING, answer=_STRING, target=_STRING,
        action={"type": "object", "anyOf": [*actions, {"maxProperties": 0}]},
    )


_PLATFORM_PROMPTS = {
    "android": (
        '使用 mobile_use。点击用 click，长按用 long_press，滑动用 swipe。key 的 text 填单个 Android 键名。'
        '当 navigation.status == "switch_app" 时，用 open，text 填目标应用名。'
    ),
    "desktop": (
        '使用 computer_use。key 的 keys 按顺序列出需要一起按的键，键名使用 pyautogui 键名（如 ctrl/alt/shift/tab/enter/esc/win，不要写 super）。'
        'scroll 和 hscroll 的 pixels 填带方向的滚轮格数。'
        '当 navigation.status == "switch_app" 时，通过 Dock、左上角 Activities 或 Alt+Tab 切换窗口。'
    ),
}
_NO_KNOWN_REGION = '若画面没有已知应用区块，visible_regions 填 []。'
_PLAN_PROMPT = (
    "观察首屏真实截图并结合业务指令、目标参数、功能前置条件、全局区块骨架树及控件用法，"
    "先识别首屏画面中所有可见且未被模态弹窗遮挡的可交互区块 ID 填入 visible_regions；"
    "再按业务执行顺序拆出 1 至 5 个覆盖完整指令的业务结果检查点 goals（id 依次填 g1、g2…）。"
    "每个检查点代表在 target_region 达成一项可核验的业务子结果（如在对话框填完参数并提交、"
    "在信息页读取关键数值、或在功能页完成状态变更），done_signal 描述提交或读取完成的界面标志。"
    "对打开并修改磁盘文件或新建/编辑持久条目的操作（非只读查询），即便指令未明写保存，对应目标与 done_signal 也须包含已执行保存或提交落盘。"
    "保存/导出弹窗正常关闭返回主界面或编辑器未保存标记消失，即表示落盘完成。严禁规划保存后额外搜索、重开条目详情或按 Ctrl+O 打开文件选择器回查。"
    "若首屏画面已满足某项前置状态或可直接判定条件分支，直接剪除无需执行的冗余分支；"
    "不要把点击导航栏/标签页/菜单的跨区块切页动作单独拆成检查点，跨区路径由图导航自动提供。"
) + _NO_KNOWN_REGION
_PROMPT = (
    "在当前真实界面完成给定业务指令。单图是当前画面；双图时图1是上一步动作前，图2是当前最新画面。"
    "双图时先对比图1与图2核实上一步动作是否产生了预期的界面或状态推进（如数值或选项变化、输入框出现光标聚焦、页面或目录跳转、剪贴板/保存快捷键已送达），"
    "填入 prev_step_effective（单图无上一步时填 true；仅在点空、点到无响应位置、滚到底未动等纯粹走空未生效时填 false，并在本步调整位置或改用其他方式推进）。\n"
    "在 prev_step_observation 中用一句话客观记录当前画面相比上一步画面实际发生的变化，照录可见的完整输入值、日期或选项、保存后的列表条目或错误提示；单图时填空字符串。\n"
    "以最新画面识别场上所有可见且未被模态弹窗遮挡的可交互区块填入 visible_regions；"
    "completed_goals 只列结合最新画面与 last_steps 可证实 done_signal 且先前未登记的目标 ID，否则填 []。只读查询查看后退出，勿保存或更改。将当前推进的检查点 ID 填入 active_goal"
    "（已满足或条件不成立的检查点直接跳过；若弹窗意外关闭可指回对应检查点重入）。"
    "若上一检查点在最新画面已满足且仍有后续检查点，直接将 active_goal 指向下一检查点，"
    "并参考 next_navigation 在同一回复立即给出下一步动作。仅当实际分支的所有必要检查点均有完成证据且完整指令已满足时返回 status=done。"
    "点确认/保存前核准表单各字段，尤其是起止时间各自的时、分及 AM/PM。"
    "若任务修改了文档/文件或表单条目，须结合画面保存状态与 last_steps 确认已执行保存或提交。"
    "保存/导出后弹窗正常关闭返回主界面且无未保存标记，即登记该目标完成；若所有目标均已完成，立即返回 status=done。"
    "严禁为自证结果额外搜索、重开条目详情或按 Ctrl+O 打开文件选择器回查。\n"
    "每步结合 last_steps 自检是否陷入循环或客观不可完成：若已到达目标页面但所需控件、目标对象或系统权限确实不存在"
    "（如详情页无连接按钮、搜索确认对象不存在、系统策略锁定），或在相同页面/操作间往返重复超过 2 轮仍无实质推进，"
    "或多次 wait 后画面仍停滞，不要继续顺着 navigation 反复重入或无限等待，直接返回 status=failed 并在 reason 中说明客观阻塞原因。\n"
    '如果指令要求回答信息查询问题，在屏幕上确认证据后返回 status=done，并在 answer 中给出简洁准确的答案。'
    'answer 使用与 instruction 相同的语言，英文 instruction 必须输出英文 answer。非问答任务或尚未完成时填写 ""。\n'
    "请严格分离 reason 与 think 的职责：\n"
    "- reason（内部闭环诊断与记忆）：结合前后画面及导航提示核对上步是否生效，并记录跨页面读取到的关键事实值供后续步骤记忆。\n"
    "- think 使用与 instruction 相同的语言，英文 instruction 必须输出英文 think。站在仅可见用户指令与当前屏幕的视角，"
    "用一两句话说明当前可见界面状态、已确认的关键业务事实及本步操作意图。"
    "严禁在 think 中提及图1/图2、前后对比、prev_step_effective、prev_step_observation、"
    "navigation、检查点编号或 r000x/c000x/f000x/g1 编号。\n"
    "status=continue 时，action 填本次 Schema 中一个当前平台的动作及其参数，target 写可辨认的操作目标。"
    "坐标使用原图像素，向文字框输入前先聚焦，type 使用 ASCII 文本。导航记录用于指认控件和路径，执行以当前动作 Schema 为准。"
    "status=done 或 failed 时，action 填 {}。"
) + _NO_KNOWN_REGION


def _control_detail(rid: str, region: dict, controls: dict) -> dict:
    detail = _region_detail(rid, region, controls, features=True)
    for item in detail["controls"]:
        bbox = controls[item["id"]].get("bbox")
        if bbox is not None:
            item["bbox"] = bbox
    return detail


def _plan_goals(model: _JsonModel, context: dict, graph: dict, entry_hints: list[str],
                targets: list[str], first_frame: Path) -> tuple[list[str], list[dict]]:
    regions, controls = graph["regions"], graph["controls"]
    fn_regions = [rid for fn in context["functions"] for rid in fn.get("involved_regions", [])]
    expand_ids = _valid_ids([*entry_hints, *targets, *fn_regions], regions)
    details = [_control_detail(rid, regions[rid], controls) for rid in expand_ids]

    def validate(data):
        goals = data.get("goals")
        if not isinstance(goals, list) or not goals:
            raise ValueError("goals 需要非空数组")
        cleaned = []
        seen_ids = set()
        for idx, item in enumerate(goals, start=1):
            if not all(isinstance(item.get(k), str) and item[k].strip()
                       for k in ("target_region", "goal", "done_signal")):
                raise ValueError("每个检查点需包含非空 target_region、goal、done_signal 字符串")
            gid = str(item.get("id") or "").strip()
            if not gid or gid in seen_ids:
                gid = f"g{idx}"
            seen_ids.add(gid)
            cleaned.append({
                "id": gid,
                "target_region": item["target_region"].strip(),
                "goal": item["goal"].strip(),
                "done_signal": item["done_signal"].strip(),
            })
        vis = _valid_ids(data.get("visible_regions", []), regions)
        return vis, cleaned

    observation = {**context, "target_regions": targets, "region_details": details}
    return model.ask("collect_plan", _PLAN_PROMPT, observation, _PLAN_SCHEMA,
                     screenshots=[str(first_frame)], validate=validate)


def _navigation(graph: dict, visible_regions: list[str], target: str, platform: str = "desktop",
                *, app_entered: bool = True) -> tuple[dict | str, list[str]]:
    regions, controls = graph["regions"], graph["controls"]
    if target in visible_regions and target in regions:
        return "already_visible", [target]
    slug, separator, _ = target.partition("/")
    prefix = f"{slug}/"
    cross_app_switch = separator and not any(rid.startswith(prefix) for rid in visible_regions)
    single_app_entry = not separator and not app_entered and not visible_regions and graph.get("app")
    if cross_app_switch or single_app_entry:
        if cross_app_switch:
            app = graph.get("app_names", {}).get(slug, slug)
            entries = [rid for rid in graph.get("entry_regions", []) if rid.startswith(prefix)][:2]
        else:
            app, slug = graph["app"], ""
            entries = _entry_regions(graph, {rid: r for rid, r in regions.items() if not r.get("external")})[:2]
        hint = (f'当前未在 {app} 中，请使用 action="open"、text="{app}" 一步打开目标应用。'
                if platform == "android" else
                f"当前未在 {app} 中，请先通过桌面 Dock、应用启动器或 Alt+Tab 切换到 {app} 窗口。")
        return {"status": "switch_app", "target_app": app, "target_slug": slug,
                "target_region": target, "hint": hint}, entries
    path = find_region_path(regions, visible_regions, target)
    if path:
        hop = path[0]
        ctrl = controls.get(hop["from_control"], {})
        hint = {
            **hop,
            "control_name": ctrl.get("name", ""),
            "control_features": ctrl.get("features", ""),
            "control_usage": ctrl.get("usage", ""),
            "hops_remaining": len(path),
        }
        if ctrl.get("bbox") is not None:
            hint["control_bbox"] = ctrl["bbox"]
        return hint, [hop["from_region"], hop["to_region"], target]
    return "no_known_path", [target]


def _entry_regions(graph: dict, regions: dict) -> list[str]:
    if "entry_regions" in graph:
        return _valid_ids(graph["entry_regions"], regions)
    incoming = {edge.get("to_region") for region in regions.values()
                for edge in region.get("transitions", [])}
    return [rid for rid in regions if rid not in incoming]


def _load_collection_graph(paths: Path | Sequence[Path]) -> dict:
    paths = [Path(paths)] if isinstance(paths, (str, Path)) else list(map(Path, paths))
    if not paths:
        raise ValueError("Expected at least one frozen graph")
    if len(paths) == 1:
        return validate_frozen_graph(json.loads(paths[0].read_text(encoding="utf-8")), str(paths[0]))

    slugs, *_ = _generation_catalog(paths, "mixed", 0)
    merged = {"regions": {}, "controls": {}, "functions": {}, "entry_regions": [], "app_names": {}}
    for slug, path in zip(slugs, paths):
        graph = validate_frozen_graph(json.loads(path.read_text(encoding="utf-8")), str(path))
        merged["app_names"][slug] = graph.get("app") or slug

        def qualify(local_id):
            return f"{slug}/{local_id}" if local_id else local_id

        internal = {rid: region for rid, region in graph["regions"].items() if not region.get("external")}
        merged["entry_regions"].extend(qualify(rid) for rid in _entry_regions(graph, internal))
        for rid, region in graph["regions"].items():
            merged["regions"][qualify(rid)] = {
                **region, "id": qualify(rid), "controls": [qualify(cid) for cid in region.get("controls", [])],
                "transitions": [{**edge, "to_region": qualify(edge["to_region"]),
                                 "from_control": qualify(edge.get("from_control"))}
                                for edge in region.get("transitions", [])],
            }
        for cid, control in graph.get("controls", {}).items():
            merged["controls"][qualify(cid)] = {**control, "id": qualify(cid),
                                               "region_id": qualify(control.get("region_id"))}
        for fid, fn in _function_index(graph).items():
            merged["functions"][qualify(fid)] = {
                **fn, "id": qualify(fid), "entry_region": qualify(fn.get("entry_region")),
                "involved_regions": [qualify(rid) for rid in fn.get("involved_regions", [])],
                "controls": [qualify(cid) for cid in fn.get("controls", [])],
                "param_controls": {name: qualify(cid) for name, cid in fn.get("param_controls", {}).items()},
            }
    return merged


def has_privileged_think_leak(text: str) -> bool:
    return bool(_THINK_LEAK_RE.search(text))


def _parse_step(data: dict, platform: str, goal_ids=None) -> dict:
    if data.get("status") not in ("continue", "done", "failed"):
        raise ValueError("status 必须是 continue、done 或 failed")
    if type(data.get("prev_step_effective")) is not bool:
        raise ValueError("prev_step_effective 必须是布尔值")
    obs = data.get("prev_step_observation", "")
    if not isinstance(obs, str):
        raise ValueError("prev_step_observation 必须是字符串")
    if not isinstance(data.get("visible_regions"), list):
        raise ValueError("visible_regions 必须是字符串数组")
    if not all(isinstance(data.get(key), str) for key in ("active_goal", "reason")):
        raise ValueError("active_goal 和 reason 必须是字符串")
    completed = data.get("completed_goals", [])
    if not isinstance(completed, list) or not all(isinstance(g, str) and (goal_ids is None or g in goal_ids) for g in completed):
        raise ValueError("completed_goals 必须是已知目标 ID 的字符串数组")
    think = data.get("think")
    if not isinstance(think, str) or not think.strip() or has_privileged_think_leak(think):
        raise ValueError("think 必须非空且不得包含图1/图2、前后对比、检查点或内部编号")
    answer = data.get("answer", "")
    if not isinstance(answer, str):
        raise ValueError("answer 必须是字符串")
    if data["status"] == "continue":
        validate_platform_action(data.get("action"), platform)
    return {**data, "prev_step_observation": obs, "answer": answer, "completed_goals": completed}


def select_anchor_frames(steps, final_frame, source_regions=()) -> list[Path]:
    final = Path(final_frame)
    if len(steps) <= 1:
        return [final]

    sources = set(source_regions)
    seen_sources = set()
    pins = []
    app = None
    segment_hit = False
    segment_last = last = None
    for i, step in enumerate(steps):
        frame = Path(step["before"]) if step.get("before") else None
        region = step.get("current_region") or ""
        current = step.get("app") or (region.split("/", 1)[0] if "/" in region else None)
        if app and current and app != current:
            if segment_last and not segment_hit:
                pins.append(segment_last)
            segment_last, segment_hit = None, False
        app = current or app
        hits = sources.intersection(step.get("visible_regions") or [])
        if hits and frame:
            segment_hit = True
            if hits - seen_sources:
                pins.append((i, frame))
                seen_sources.update(hits)
        if frame and step.get("effective") is True and step.get("action"):
            segment_last = last = (i, frame)

    selected = [last] if last and last[1] != final else []
    reserved = {final, *(frame for _, frame in selected)}
    for i, frame in sorted(pins):
        if frame not in reserved and len(reserved) < 5:
            selected.append((i, frame))
            reserved.add(frame)
    if len(reserved) < 2:
        for i in reversed(range(len(steps))):
            if steps[i].get("before"):
                frame = Path(steps[i]["before"])
                if frame not in reserved:
                    selected.append((i, frame))
                    break
    return [frame for _, frame in sorted(selected)] + [final]


def build_step_ledger(steps) -> list[dict]:
    ledger = []
    for i, step in enumerate(steps):
        if not step.get("action"):
            continue
        observation = step.get("observation") or ""
        if not observation and i + 1 < len(steps) and step.get("effective") is True:
            observation = steps[i + 1].get("think", "")
        ledger.append({
            "step": step.get("step", i + 1), "region": step.get("current_region") or "",
            "action": step["action"], "target": step.get("target") or "",
            "effective": step.get("effective"), "post_observation": observation,
        })
    return ledger


def verify_trajectory_outcome(task: dict, final_frame: Path | str | Sequence[Path | str], call_model, *,
                              graph=None, steps=(), agent_answer: str = "", file_check_rows=None) -> dict:
    result = dict(verified=False, reason="", source_verified=False, committed=False,
                  instruction_satisfied=False, evidence_summary="", unmet_requirements=[])
    if file_check_rows is not None:
        result["file_checks"] = file_check_rows
    try:
        frames = ([str(final_frame)] if isinstance(final_frame, (str, Path))
                  else [str(path) for path in final_frame])
        if not frames:
            raise ValueError("No verification frames provided")
        contract = normalize_verification_contract(task, graph)
        sources = contract["source_regions"]
        checks = contract["file_checks"]
        rows = file_check_rows or []
        context = {
            "instruction": task["instruction"],
            "numbered_anchors": {str(i): Path(frame).name for i, frame in enumerate(frames, 1)},
            "step_ledger": build_step_ledger(steps),
            "source_regions": {rid: {key: graph["regions"][rid][key] for key in ("name", "role", "landmarks")
                                     if graph is not None and key in graph["regions"][rid]} for rid in sources},
            "expected_params": task.get("expected_params"),
            "expected_observations": contract["expected_observations"],
            "expected_answer": task.get("expected_answer"),
            "agent_answer": agent_answer,
        }
        if rows:
            fields = ("path", "expect", "before_sha256", "after_sha256", "changed", "text", "forbidden_found")
            context["checked_files"] = [{key: row[key] for key in fields if key in row} for row in rows]
        if checks:
            file_ok = len(rows) == len(checks)
            for check, row in zip(checks, rows):
                before, after = row.get("before_sha256"), row.get("after_sha256")
                expect = check["expect"]
                state_ok = {
                    "created": "before_sha256" in row and before is None and bool(after),
                    "modified": bool(before and after and before != after),
                    "unchanged": bool(before and after and before == after),
                }.get(expect, False)
                if (row.get("path") != check["path"] or row.get("expect") != expect
                        or not state_ok or row.get("forbidden_found")):
                    file_ok = False
                    break
        else:
            file_ok = all(row.get("passed") is not False for row in rows)

        request = {"stage": "collect_verify", "system_prompt": _VERIFY_PROMPT, "schema": _VERIFY_SCHEMA,
                   "user_prompt": json.dumps(context, ensure_ascii=False) + "\nJSON Schema：" +
                                  json.dumps(_VERIFY_SCHEMA, ensure_ascii=False), "screenshots": frames}
        raw = call_model(request)
        reply = _read_json(raw) if isinstance(raw, str) else raw
        Draft7Validator(_VERIFY_SCHEMA).validate(reply)
        query = task.get("structure") == "query" or bool(task.get("expected_answer"))
        gates = {
            "source": reply["source_verified"], "commit": reply["committed"],
            "instruction": reply["instruction_satisfied"] and not reply["unmet_requirements"],
            "answer": not query or bool(agent_answer.strip()), "file": file_ok,
        }
        result.update(reply)
        result["verified"] = all(gates.values())
        result["reason"] = ("Contract satisfied" if result["verified"] else
                            "Missing or conflicting evidence: " + ", ".join(k for k, v in gates.items() if not v))
    except Exception as error:
        result["reason"] = f"{type(error).__name__}: {error}"
    return result


def run_collection(frozen_graph_path: Path | Sequence[Path], task_item: dict, out_dir: Path, *,
                   platform: str, call_model, screenshot_fn, execute_action_fn,
                   max_steps: int = 35, max_consecutive_noops: int = 4,
                   verify_outcome: bool = False, read_file_fn=None) -> dict:
    if platform not in ("desktop", "android"):
        raise ValueError("platform must be desktop or android")
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError("max_steps must be a positive integer")
    if max_consecutive_noops < 1:
        raise ValueError("max_consecutive_noops must be positive")

    graph = _load_collection_graph(frozen_graph_path)
    regions, controls, catalog = graph["regions"], graph["controls"], _function_index(graph)
    frames = Path(out_dir) / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    output = frames.parent / "trajectory.json"
    if output.exists() or any(frames.glob("step_*.png")):
        raise FileExistsError(f"Trajectory evidence already exists in {frames.parent}")

    non_external = {rid: {**r, "inspected": r.get("inspected", False)}
                    for rid, r in regions.items() if not r.get("external")}
    entry_hints = _entry_regions(graph, non_external)[:3] or list(non_external)[:2]
    if "app_names" in graph:
        sections = []
        for slug, app in graph["app_names"].items():
            prefix = f"{slug}/"
            subtree = {"regions": {rid: region for rid, region in non_external.items() if rid.startswith(prefix)},
                       "controls": {cid: control for cid, control in controls.items() if cid.startswith(prefix)}}
            sections.append(f"{app} [{slug}]\n{render_skeleton_tree(subtree)}")
        skeleton = "\n\n".join(sections)
    else:
        skeleton = render_skeleton_tree({"regions": non_external, "controls": controls}, visible_regions=[])
    targets = _valid_ids(task_item.get("target_regions", []), regions)
    context = {
        "instruction": task_item["instruction"],
        "functions": [catalog[fid] for fid in _valid_ids(task_item.get("functions", []), catalog)],
    }
    if graph.get("app"):
        context["app"] = graph["app"]
    model = _JsonModel(call_model)
    step_schema = _step_schema(platform)
    step_prompt = _PROMPT + _PLATFORM_PROMPTS[platform]
    history: list[dict] = []
    plan: list[dict] = []
    steps: list[dict] = []
    visible = []
    active_goal_id = ""
    completed_goals = []
    executed = 0
    consecutive_noops = 0
    consecutive_waits = 0
    prev_before: Path | None = None
    verification = None
    final_answer = ""

    contract = None
    before_files = None
    file_error = None
    try:
        if verify_outcome:
            contract = normalize_verification_contract(task_item, graph)
            if contract["file_checks"] and read_file_fn is not None:
                try:
                    before_files = snapshot_file_checks(contract["file_checks"], read_file_fn)
                except Exception as error:
                    file_error = f"{type(error).__name__}: {error}"
        first_before = frames / "step_0001_before.png"
        screenshot_fn(first_before)
        visible, plan = _plan_goals(model, {**context, "skeleton": skeleton},
                                    graph, entry_hints, targets, first_before)
        app_entered = bool(visible)
        status, reason = "max_steps_reached", f"Reached the limit of {max_steps} steps"
        goal_map = {g["id"]: idx for idx, g in enumerate(plan)}
        active_goal_id = plan[0]["id"]

        for step in range(1, max_steps + 1):
            before = first_before if step == 1 else frames / f"step_{step:04d}_before.png"
            if step > 1:
                screenshot_fn(before)
            record = {
                "step": step,
                "visible_regions": visible,
                "current_region": visible[0] if visible else "",
                "active_goal": active_goal_id,
                "before": str(before),
            }
            steps.append(record)

            idx = goal_map.get(active_goal_id, 0)
            active_obj = plan[idx]
            next_obj = plan[idx + 1] if idx + 1 < len(plan) else None
            nav_active, active_rids = _navigation(graph, visible, active_obj["target_region"], platform, app_entered=app_entered)
            nav_next, next_rids = (_navigation(graph, visible, next_obj["target_region"], platform, app_entered=app_entered)
                                   if next_obj else (None, []))
            detail_ids = _valid_ids([
                *(active_rids if isinstance(nav_active, dict) and nav_active.get("status") == "switch_app" else []),
                *visible[:2],
                *active_rids,
                *next_rids[:2],
            ], regions)[:4]
            details = [_control_detail(rid, regions[rid], controls) for rid in detail_ids]

            observation = {
                **context,
                "skeleton": skeleton,
                "visible_regions": visible,
                "goals": plan, "completed_goals": list(completed_goals),
                "active_goal": active_obj["id"],
                "navigation": nav_active,
                "next_navigation": nav_next,
                "region_details": details,
                "last_steps": history,
            }
            screenshots = [str(prev_before), str(before)] if prev_before is not None else [str(before)]
            reply = model.ask("collect", step_prompt, observation, step_schema,
                              screenshots=screenshots, validate=lambda data: _parse_step(data, platform, goal_map))

            visible = _valid_ids(reply["visible_regions"], regions)
            app_entered = app_entered or bool(visible)
            if reply["active_goal"] in goal_map:
                active_goal_id = reply["active_goal"]

            record["completed_goals"] = list(dict.fromkeys(g for g in reply["completed_goals"] if g not in completed_goals))
            completed_goals.extend(record["completed_goals"])
            record.update(
                visible_regions=visible,
                current_region=visible[0] if visible else "",
                active_goal=active_goal_id,
                reason=reply["reason"],
                think=reply["think"],
            )
            if step >= 2 and "action" in steps[-2] and steps[-2].get("status") != "failed":
                prev_eff = reply["prev_step_effective"]
                steps[-2]["effective"] = history[-1]["effective"] = prev_eff
                prev_obs = reply["prev_step_observation"].strip()
                if prev_obs:
                    steps[-2]["observation"] = history[-1]["observation"] = prev_obs
                if steps[-2]["action"]["action"] != "wait" and prev_eff is False:
                    consecutive_noops += 1
                    if consecutive_noops >= max_consecutive_noops and reply["status"] == "continue":
                        status = record["status"] = "stalled"
                        reason = f"Stalled for {max_consecutive_noops} consecutive ineffective steps"
                        break
                else:
                    consecutive_noops = 0
            if reply["status"] in ("done", "failed"):
                status, reason = reply["status"], reply["reason"]
                record["status"] = status
                if status == "done" and reply["answer"].strip():
                    final_answer = record["answer"] = reply["answer"]
                break

            action = reply["action"]
            if action["action"] == "wait":
                consecutive_waits += 1
                if consecutive_waits > 3:
                    status = record["status"] = "stalled"
                    reason = "Stalled after 3 consecutive waits"
                    break
            else:
                consecutive_waits = 0
            record["action"] = action
            record["target"] = reply.get("target", "")
            receipt = record["receipt"] = execute_action_fn(action)
            exit_code = receipt.get("exit_code", 0)
            previous = {
                "step": step, **action, "target": record["target"],
                "active_goal": active_goal_id, "reason": reply["reason"],
            }
            history.append(previous)
            prev_before = before
            if exit_code != 0:
                record["status"] = "failed"
                record["effective"] = False
                previous.update(status="failed", exit_code=exit_code, error=receipt.get("error", ""))
                consecutive_noops = 0
            else:
                record["effective"] = None
                executed += 1
            previous["effective"] = record["effective"]
            after = frames / f"step_{step:04d}_after.png"
            screenshot_fn(after)
            record["after"] = str(after)
    except Exception as error:
        status, reason = "failed", f"{type(error).__name__}: {error}"
        if steps:
            steps[-1].update(status=status, reason=reason)

    if status == "done" and verify_outcome:
        selected_frames = select_anchor_frames(steps, before, contract["source_regions"])
        file_rows = None
        if before_files is not None:
            try:
                checks = contract["file_checks"]
                file_rows = verify_file_checks(checks, before_files, snapshot_file_checks(checks, read_file_fn))
            except Exception as error:
                file_error = f"{type(error).__name__}: {error}"
        verification = verify_trajectory_outcome(
            task_item, selected_frames, call_model, graph=graph, steps=steps, agent_answer=final_answer,
            file_check_rows=file_rows,
        )
        if file_error:
            verification["file_error"] = file_error
        verification["frames"] = [str(frame.relative_to(output.parent)) for frame in selected_frames]
        if not verification["verified"]:
            status, reason = "unverified", verification["reason"]

    for step in steps:
        for field in ("before", "after"):
            if field in step:
                step[field] = str(Path(step[field]).relative_to(output.parent))
    result = {
        "platform": platform,
        "action_format": "qwen3vl",
        "task": task_item,
        "status": status,
        "reason": reason,
        "calls_used": model.calls_used + (verification is not None),
        "max_steps": max_steps,
        "plan": plan,
        "active_goal": active_goal_id,
        "steps_executed": executed,
        "steps": steps,
    }
    if final_answer:
        result["answer"] = final_answer
    if verification is not None:
        result["verification"] = verification
    _write_json(output, result)
    return result


collect_trajectory = run_collection
