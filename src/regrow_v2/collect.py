"""Collect screenshot-grounded platform actions with guidance from a frozen graph."""
import json
import re
from collections.abc import Sequence
from pathlib import Path

from jsonschema import Draft7Validator

from regrow.runtime.qwen_actions import argument_schema, mobile_commands

from .consolidate import _IDS, _JsonModel, _region_detail, _valid_ids, _write_json
from .generate import _function_index, _generation_catalog
from .prompts import _STRING, _array, _object, _read_json
from .tree import find_region_path, render_skeleton_tree

_GOAL = _object(id=_STRING, target_region=_STRING, goal=_STRING, done_signal=_STRING)
_PLAN_SCHEMA = _object(visible_regions=_IDS, goals=_array(_GOAL))
_VERIFY_SCHEMA = _object(verified={"type": "boolean"}, reason=_STRING)
_THINK_LEAK_RE = re.compile(
    r"\b(?:[rcf]\d{4}|g\d{1,4})\b|图\s*[12]|前后(?:画面|截图|对比)"
    r"|prev_step_effective|local_changed|screen_change_pct|next_navigation|\bnavigation\b|检查点|子目标"
)
_VERIFY_PROMPT = (
    "截图按时间顺序排列。最后一张是最终结果画面，前面的截图（如有）展示提交前或其他关键中间状态。"
    "以用户指令原文和实际命中的条件分支为准，结合各张截图核对指令要求的所有目标参数（例如提交前表单中设置的贪睡时长或其他选项），"
    "并用最后一张截图确认业务目标已达成。expected_params 仅作辅助参考，不得因指令未要求的交互方式（如键盘输入/表盘选择）或未命中分支的参数而判失败。"
    "只有整组截图支持指令要求的所有目标参数且终帧确认结果时才返回 verified=true。证据不足或目标未达成时返回 verified=false，并简述原因。"
)
_ACTION_VALIDATORS = {platform: Draft7Validator(argument_schema(platform))
                      for platform in ("android", "desktop")}


def _step_schema(platform: str) -> dict:
    actions = _ACTION_VALIDATORS[platform].schema["anyOf"]
    return _object(
        status={"type": "string", "enum": ["continue", "done", "failed"]},
        prev_step_effective={"type": "boolean"}, visible_regions=_IDS,
        active_goal=_STRING, reason=_STRING, think=_STRING, answer=_STRING, target=_STRING,
        action={"type": "object", "anyOf": [*actions, {"maxProperties": 0}]},
    )


_PLATFORM_PROMPTS = {
    "android": (
        '使用 mobile_use。点击用 click，长按用 long_press，滑动用 swipe。key 的 text 填单个 Android 键名。'
        '当 navigation.status == "switch_app" 时，用 open，text 填目标应用名。'
    ),
    "desktop": (
        '使用 computer_use。key 的 keys 按顺序列出需要一起按的键。'
        'scroll 和 hscroll 的 pixels 填带方向的滚轮格数。'
        '当 navigation.status == "switch_app" 时，通过 Dock、应用启动器或 Alt+Tab 切换窗口。'
    ),
}
_NO_KNOWN_REGION = '若画面没有已知应用区块，visible_regions 填 []。'
_PLAN_PROMPT = (
    "观察首屏真实截图并结合业务指令、目标参数、功能前置条件、全局区块骨架树及控件用法，"
    "先识别首屏画面中所有可见且未被模态弹窗遮挡的可交互区块 ID 填入 visible_regions；"
    "再按业务执行顺序拆出 1 至 5 个覆盖完整指令的业务结果检查点 goals（id 依次填 g1、g2…）。"
    "每个检查点代表在 target_region 达成一项可核验的业务子结果（如在对话框填完参数并提交、"
    "在信息页读取关键数值、或在功能页完成状态变更），done_signal 描述截图中可直接核验的完成标志。"
    "若首屏画面已满足某项前置状态或可直接判定条件分支，直接剪除无需执行的冗余分支；"
    "不要把点击导航栏/标签页/菜单的跨区块切页动作单独拆成检查点，跨区路径由图导航自动提供。"
) + _NO_KNOWN_REGION
_PROMPT = (
    "在当前真实界面完成给定业务指令。单图是当前画面；双图时图1是上一步动作前，图2是当前最新画面。"
    "双图时先对比图1与图2核实上一步动作是否产生了预期的界面或状态推进（如数值或选项变化、输入框出现光标聚焦、页面或目录跳转、剪贴板/保存快捷键已送达），"
    "填入 prev_step_effective（单图无上一步时填 true；仅在点空、点到无响应位置、滚到底未动等纯粹走空未生效时填 false，并在本步调整位置或改用其他方式推进）。\n"
    "以最新画面识别场上所有可见且未被模态弹窗遮挡的可交互区块填入 visible_regions；"
    "对照 goals 列表各检查点的 done_signal，显式将当前正在推进的检查点 ID 填入 active_goal"
    "（已满足或条件不成立的检查点直接跳过；若弹窗意外关闭可指回对应检查点重入）。"
    "若上一检查点在最新画面已满足且仍有后续检查点，直接将 active_goal 指向下一检查点，"
    "并参考 next_navigation 在同一回复立即给出下一步动作。当所有必要检查点与完整指令均已满足时返回 status=done。\n"
    "每步结合 last_steps 自检是否陷入循环或客观不可完成：若已到达目标页面但所需控件、目标对象或系统权限确实不存在"
    "（如详情页无连接按钮、搜索确认对象不存在、系统策略锁定），或在相同页面/操作间往返重复超过 2 轮仍无实质推进，"
    "或多次 wait 后画面仍停滞，不要继续顺着 navigation 反复重入或无限等待，直接返回 status=failed 并在 reason 中说明客观阻塞原因。\n"
    '如果指令要求回答信息查询问题，在屏幕上确认证据后返回 status=done，并在 answer 中给出简洁准确的答案。非问答任务或尚未完成时填写 ""。\n'
    "请严格分离 reason 与 think 的职责：\n"
    "- reason（内部闭环诊断与记忆）：结合前后画面及导航提示核对上步是否生效，并记录跨页面读取到的关键事实值供后续步骤记忆。\n"
    "- think（纯屏幕视角推理）：站在仅可见用户指令与当前屏幕的视角，用一两句话说明当前可见界面状态、"
    "已确认的关键业务事实及本步操作意图；严禁在 think 中提及图1/图2、前后对比、prev_step_effective、"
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


def _navigation(graph: dict, visible_regions: list[str], target: str, platform: str = "desktop") -> tuple[dict | str, list[str]]:
    regions, controls = graph["regions"], graph["controls"]
    if target in visible_regions and target in regions:
        return "already_visible", [target]
    slug, separator, _ = target.partition("/")
    prefix = f"{slug}/"
    if separator and not any(rid.startswith(prefix) for rid in visible_regions):
        app = graph.get("app_names", {}).get(slug, slug)
        hint = (f'当前未在 {app} 中，请使用 action="open"、text="{app}" 一步打开目标应用。'
                if platform == "android" else
                f"当前未在 {app} 中，请先通过桌面 Dock、应用启动器或 Alt+Tab 切换到 {app} 窗口。")
        entries = [rid for rid in graph.get("entry_regions", []) if rid.startswith(prefix)][:2]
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
        return json.loads(paths[0].read_text(encoding="utf-8"))

    slugs, *_ = _generation_catalog(paths, "mixed", 0)
    merged = {"regions": {}, "controls": {}, "functions": {}, "entry_regions": [], "app_names": {}}
    for slug, path in zip(slugs, paths):
        graph = json.loads(path.read_text(encoding="utf-8"))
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


def validate_collection_action(action: dict, platform: str) -> None:
    if not _ACTION_VALIDATORS[platform].is_valid(action):
        raise ValueError("action 必须匹配本次平台 Schema 中的动作和参数")
    if platform == "android" and action["action"] == "key":
        mobile_commands(action)  # Validate the key name with the same converter used for execution.
    if action["action"] == "open" and not action["text"].strip():
        raise ValueError("open 需要非空应用名")


def _parse_step(data: dict, platform: str) -> dict:
    if data.get("status") not in ("continue", "done", "failed"):
        raise ValueError("status 必须是 continue、done 或 failed")
    if type(data.get("prev_step_effective")) is not bool:
        raise ValueError("prev_step_effective 必须是布尔值")
    if not isinstance(data.get("visible_regions"), list):
        raise ValueError("visible_regions 必须是字符串数组")
    if not all(isinstance(data.get(key), str) for key in ("active_goal", "reason")):
        raise ValueError("active_goal 和 reason 必须是字符串")
    think = data.get("think")
    if not isinstance(think, str) or not think.strip() or has_privileged_think_leak(think):
        raise ValueError("think 必须非空且不得包含图1/图2、前后对比、检查点或内部编号")
    answer = data.get("answer", "")
    if not isinstance(answer, str):
        raise ValueError("answer 必须是字符串")
    if data["status"] == "continue":
        validate_collection_action(data.get("action"), platform)
    return {**data, "answer": answer}


def _select_verification_frames(steps: list[dict], final_frame: Path, max_frames: int = 6) -> list[Path]:
    final = Path(final_frame)
    latest_first, goal_after, boundary_after, switch_before = [final], [], [], []
    next_slug, next_goal = None, None
    current_goal, needs_goal_frame = None, False
    for step in reversed(steps):
        goal = step.get("active_goal")
        if goal != current_goal:
            current_goal, needs_goal_frame = goal, bool(goal)
        eligible = step.get("status") != "failed" and step.get("effective") is not False
        if needs_goal_frame and eligible and step.get("after"):
            goal_after.append(Path(step["after"]))
            latest_first.append(goal_after[-1])
            needs_goal_frame = False
        slug, separator, _ = (step.get("current_region") or "").partition("/")
        if separator and eligible:
            if next_slug and slug != next_slug and step.get("after"):
                after = Path(step["after"])
                boundary_after.append(after)
                latest_first.append(after)
                if next_goal and step.get("active_goal") == next_goal and step.get("before"):
                    switch_before.append(Path(step["before"]))
            next_slug, next_goal = slug, step.get("active_goal")
        if step.get("before"):
            latest_first.append(Path(step["before"]))
    latest_first = list(dict.fromkeys(latest_first))
    priority = dict.fromkeys([final, *goal_after, *boundary_after, *switch_before, *latest_first])
    selected = set(list(priority)[:max_frames])
    return [frame for frame in reversed(latest_first) if frame in selected]


def verify_trajectory_outcome(task: dict, final_frame: Path | str | Sequence[Path | str], call_model, *,
                              agent_answer: str = "") -> dict:
    frame_list: list[str]
    if isinstance(final_frame, (Path, str)):
        frame_list = [str(final_frame)]
    else:
        frame_list = [str(frame) for frame in final_frame]
    if not frame_list:
        return {"verified": False, "reason": "No verification frames provided"}

    def verify_once(request):
        # Turn malformed replies into an unverified result before _JsonModel can retry.
        try:
            raw = call_model(request)
            reply = _read_json(raw) if isinstance(raw, str) else raw
        except Exception as error:
            return {"verified": False, "reason": f"{type(error).__name__}: {error}"}
        if (not isinstance(reply, dict) or type(reply.get("verified")) is not bool
                or not isinstance(reply.get("reason"), str)):
            return {"verified": False, "reason": "Invalid final-frame verification reply"}
        return {"verified": reply["verified"], "reason": reply["reason"]}

    context = {"instruction": task["instruction"], "expected_params": task.get("expected_params", {})}
    prompt = _VERIFY_PROMPT
    if task.get("structure") == "query" or agent_answer:
        context["agent_answer"] = agent_answer
        if "expected_answer" in task:
            context["expected_answer"] = task["expected_answer"]
        prompt += (
            "对于信息查询，以整组截图核对轨迹确实打开了能支持答案的界面，并确认 agent_answer 与当前截图的可见内容一致。"
            "以当前截图为唯一真值；如有 expected_answer 仅作参考，若因时间流逝（如倒计时剩余时间、当前时钟）或环境变化导致静态预期值与截图不同，以截图为准。"
            "缺少屏幕证据、未给出答案或与当前截图不符时返回 verified=false。"
        )
    return _JsonModel(verify_once).ask(
        "collect_verify", prompt, context, _VERIFY_SCHEMA, screenshots=frame_list,
    )


def run_collection(frozen_graph_path: Path | Sequence[Path], task_item: dict, out_dir: Path, *,
                   platform: str, call_model, screenshot_fn, execute_action_fn,
                   max_steps: int = 35, max_consecutive_noops: int = 4,
                   verify_outcome: bool = False) -> dict:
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
        "expected_params": task_item.get("expected_params", {}),
        "functions": [catalog[fid] for fid in _valid_ids(task_item.get("functions", []), catalog)],
    }
    model = _JsonModel(call_model)
    step_schema = _step_schema(platform)
    step_prompt = _PROMPT + _PLATFORM_PROMPTS[platform]
    history: list[dict] = []
    plan: list[dict] = []
    steps: list[dict] = []
    visible = []
    active_goal_id = ""
    executed = 0
    consecutive_noops = 0
    consecutive_waits = 0
    prev_before: Path | None = None
    verification = None
    final_answer = ""

    try:
        first_before = frames / "step_0001_before.png"
        screenshot_fn(first_before)
        visible, plan = _plan_goals(model, {**context, "skeleton": skeleton},
                                    graph, entry_hints, targets, first_before)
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
            nav_active, active_rids = _navigation(graph, visible, active_obj["target_region"], platform)
            nav_next, next_rids = (_navigation(graph, visible, next_obj["target_region"], platform)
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
                "goals": plan,
                "active_goal": active_obj["id"],
                "navigation": nav_active,
                "next_navigation": nav_next,
                "region_details": details,
                "last_steps": history,
            }
            screenshots = [str(prev_before), str(before)] if prev_before is not None else [str(before)]
            reply = model.ask("collect", step_prompt, observation, step_schema,
                              screenshots=screenshots, validate=lambda data: _parse_step(data, platform))

            visible = _valid_ids(reply["visible_regions"], regions)
            if reply["active_goal"] in goal_map:
                active_goal_id = reply["active_goal"]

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
        verification = verify_trajectory_outcome(
            task_item, _select_verification_frames(steps, before), call_model, agent_answer=final_answer,
        )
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
