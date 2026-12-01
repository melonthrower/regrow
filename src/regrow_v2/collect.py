"""Collect screenshot-grounded desktop actions with multi-source guidance from a frozen graph."""
import json
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageChops

from .consolidate import _IDS, _JsonModel, _region_detail, _valid_ids, _write_json
from .generate import _function_index
from .prompts import SCHEMAS, _STRING, _array, _normalize_action, _normalize_object, _object, _read_json
from .tree import find_region_path, render_skeleton_tree

_ACTION_FIELDS = {key: field for key, field in SCHEMAS["act"]["properties"].items()
                  if key not in ("control_id", "reason")}
_GOAL = _object(id=_STRING, target_region=_STRING, goal=_STRING, done_signal=_STRING)
_PLAN_SCHEMA = _object(visible_regions=_IDS, goals=_array(_GOAL))
_VERIFY_SCHEMA = _object(verified={"type": "boolean"}, reason=_STRING)
_LOCATE_SCHEMA = _object(
    foreground_regions=_IDS,
    background_regions=_IDS,
    unmatched_foreground={"type": "boolean"},
    reason=_STRING,
)
_COARSE_LOCATE_SCHEMA = _object(
    candidate_regions=_IDS,
    unmatched_foreground={"type": "boolean"},
    reason=_STRING,
)
_LOCATE_PROMPT = (
    "使用唯一一张截图和区块目录识别当前可见区块。用区块名称、surface_type、landmarks 及可用的控件名称和特征匹配可见证据。"
    "先判断前景是否有阻止底层交互的模态弹窗、弹出菜单或外部窗口。若有，foreground_regions 仅填前景中仍可交互的已知区块 ID，"
    "例如只填匹配到的弹窗 ID；background_regions 填仍可看见但交互被阻止的底层区块 ID，完全不可见的区块省略。"
    "若没有阻挡交互的前景覆盖层，foreground_regions 填所有同时可见且可交互的已知区块（如主视图和导航栏），"
    "background_regions 留空。若前景有未登记的弹窗、菜单或外部应用窗口，设 unmatched_foreground=true，"
    "并省略该覆盖层的 ID；已匹配的前景则填 false。reason 简述匹配到的可见线索。"
)
_COARSE_LOCATE_PROMPT = (
    "根据唯一一张截图和区块目录，返回最多 8 个最可能匹配前景或同屏可见部分的候选区块 ID。"
    "参考名称、surface_type 和 landmarks；若有弹窗、菜单或外部窗口，也保留可能匹配其可见底层界面的候选。"
    "若前景覆盖层没有匹配的已知区块，设 unmatched_foreground=true。没有可见证据支持的候选时返回空数组。"
    "reason 简述可见线索。"
)
_VERIFY_PROMPT = (
    "截图按时间顺序排列。最后一张是最终结果画面，前面的截图（如有）展示提交前或其他关键中间状态。"
    "结合各张截图核对用户指令要求的所有参数，例如提交前表单中设置的贪睡时长或其他选项，"
    "并用最后一张截图确认目标已达成。只有整组截图支持所有参数且终帧确认结果时才返回 verified=true。"
    "证据不足或目标未达成时返回 verified=false，并简述原因。"
)
_SCHEMA = _object(
    status={"type": "string", "enum": ["continue", "done", "failed"]},
    visible_regions=_IDS,
    active_goal=_STRING,
    reason=_STRING,
    think=_STRING,
    **_ACTION_FIELDS,
)
_PLAN_PROMPT = (
    "观察首屏真实截图并结合业务指令、目标参数、功能前置条件、全局区块骨架树及控件用法，"
    "先识别首屏画面中所有可见且未被模态弹窗遮挡的可交互区块 ID 填入 visible_regions；"
    "再按业务执行顺序拆出 1 至 5 个覆盖完整指令的业务结果检查点 goals（id 依次填 g1、g2…）。"
    "每个检查点代表在 target_region 达成一项可核验的业务子结果（如在对话框填完参数并提交、"
    "在信息页读取关键数值、或在功能页完成状态变更），done_signal 描述截图中可直接核验的完成标志。"
    "若首屏画面已满足某项前置状态或可直接判定条件分支，直接剪除无需执行的冗余分支；"
    "不要把点击导航栏/标签页/菜单的跨区块切页动作单独拆成检查点，跨区路径由图导航自动提供。"
)
_PROMPT = (
    "在当前真实桌面完成给定业务指令。单图是当前画面；双图时图1是上一步动作前，图2是当前最新画面。"
    "先以最新画面识别场上所有可见且未被模态弹窗遮挡的可交互区块填入 visible_regions；"
    "对照 goals 列表各检查点的 done_signal，显式将当前正在推进的检查点 ID 填入 active_goal"
    "（已满足或条件不成立的检查点直接跳过；若弹窗意外关闭可指回对应检查点重入）。"
    "若上一检查点在最新画面已满足且仍有后续检查点，直接将 active_goal 指向下一检查点，"
    "并参考 next_navigation 在同一回复立即给出下一步动作。当所有必要检查点与完整指令均已满足时返回 status=done；"
    "确属无法完成时返回 status=failed。\n"
    "请严格分离 reason 与 think 的职责：\n"
    "- reason（内部闭环诊断与记忆）：结合前后画面与 last_steps[-1].effect（local_changed、screen_change_pct）"
    "及导航提示核对上步是否生效（未生效时调整坐标或交互方式重试，避免重复无效点击），并记录跨页面读取到的关键事实值供后续步骤记忆。\n"
    "- think（纯屏幕视角推理）：站在仅可见用户指令与当前屏幕的视角，用一两句话说明当前可见界面状态、"
    "已确认的关键业务事实及本步操作意图；严禁在 think 中提及图1/图2、前后对比、effect/local_changed、"
    "navigation、检查点编号或 r000x/c000x 编号。\n"
    "status=continue 时返回一个 Qwen3-VL 桌面动作，target 写可辨认的操作目标；coordinate 使用原图像素 [x,y]，"
    "key 提供 keys，type 使用 ASCII 文本，scroll 填非零 pixels（负数向下、正数向上），hscroll 填非零 pixels（负数向左、正数向右）。未用字段填 []、空字符串或 0。"
)


def _region_signature_catalog(graph: dict, rids: list[str], *, include_controls: bool = False) -> list[dict]:
    regions, controls = graph["regions"], graph.get("controls", {})
    catalog = []
    for rid in rids:
        region = regions[rid]
        landmarks = region.get("landmarks")
        if not landmarks:
            names = (controls.get(cid, {}).get("name", "") for cid in region.get("controls", []))
            landmarks = list(dict.fromkeys(name for name in names if name))[:4]
        item = {"id": rid, "name": region.get("name", ""),
                "surface_type": region.get("surface_type", "other"), "landmarks": landmarks}
        if include_controls:
            item["controls"] = _region_detail(rid, region, controls, features=True)["controls"]
        catalog.append(item)
    return catalog


def locate_visible_regions(graph: dict, screenshot: Path | str, call_model, *,
                           max_single_pass_regions: int = 40) -> dict:
    """Identify visible interactive and occluded regions from a single screenshot."""
    non_external = {rid: r for rid, r in graph.get("regions", {}).items() if not r.get("external")}
    if not non_external:
        return {"foreground_regions": [], "background_regions": [], "unmatched_foreground": True,
                "reason": "No known internal regions in graph", "calls_used": 0}

    model = _JsonModel(call_model)
    screenshots = [str(screenshot)]
    app = graph.get("app", "")
    rids = list(non_external)
    if len(rids) > max_single_pass_regions:
        coarse = model.ask("locate_regions_coarse", _COARSE_LOCATE_PROMPT,
                           {"app": app, "regions": _region_signature_catalog(graph, rids)},
                           _COARSE_LOCATE_SCHEMA, screenshots=screenshots)
        candidates = _normalize_object(coarse, _COARSE_LOCATE_SCHEMA)["candidate_regions"]
        rids = _valid_ids(candidates, non_external)[:8]
        if not rids:
            return {"foreground_regions": [], "background_regions": [],
                    "unmatched_foreground": bool(coarse.get("unmatched_foreground", True)),
                    "reason": coarse.get("reason", ""), "calls_used": model.calls_used}
        catalog = _region_signature_catalog(graph, rids, include_controls=True)
    else:
        catalog = _region_signature_catalog(graph, rids)

    reply = model.ask("locate_regions", _LOCATE_PROMPT, {"app": app, "regions": catalog},
                      _LOCATE_SCHEMA, screenshots=screenshots)
    normalized = _normalize_object(reply, _LOCATE_SCHEMA)
    foreground = _valid_ids(normalized["foreground_regions"], non_external)
    background = [rid for rid in _valid_ids(normalized["background_regions"], non_external) if rid not in foreground]
    return {"foreground_regions": foreground, "background_regions": background,
            "unmatched_foreground": bool(reply.get("unmatched_foreground", False)),
            "reason": str(reply.get("reason", "")).strip(), "calls_used": model.calls_used}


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


def _navigation(graph: dict, visible_regions: list[str], target: str) -> tuple[dict | str, list[str]]:
    regions, controls = graph["regions"], graph["controls"]
    if target in visible_regions and target in regions:
        return "already_visible", [target]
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


def estimate_step_budget(graph: dict, task: dict, start_regions: list[str] | None = None) -> dict:
    regions = graph.get("regions", {})
    if start_regions is None:
        internal = {rid: region for rid, region in regions.items() if not region.get("external")}
        start_regions = _entry_regions(graph, internal)

    nav_hops = 0
    for target in task.get("target_regions", []):
        if target in start_regions:
            continue
        path = find_region_path(regions, start_regions, target)
        nav_hops += len(path) if path else 2
        start_regions = [target]

    op_steps = 2 * len(task.get("functions", []))
    op_steps += sum(max(1, len(value)) if isinstance(value, list) else 2
                    for value in task.get("expected_params", {}).values())
    min_steps = max(2, nav_hops + op_steps)
    return {"min_steps": min_steps, "max_steps": max(10, min(60, round(min_steps * 2.0) + 6))}


def _is_noop_effect(effect: dict | None) -> bool:
    return (effect is not None and (effect.get("screen_change_pct") or 0) < 0.002
            and not effect.get("local_changed"))


def _predict_opened_region(graph: dict, visible_regions: list[str],
                           action: dict, effect: dict | None) -> str | None:
    if _is_noop_effect(effect):
        return None
    regions, controls = graph["regions"], graph["controls"]
    point = action.get("coordinate")
    has_pt = isinstance(point, list) and len(point) == 2 and all(type(v) is int for v in point)
    target_text = (action.get("target") or "").strip().casefold()
    for rid in visible_regions:
        if rid not in regions:
            continue
        for edge in regions[rid].get("transitions", []):
            if edge.get("action") and edge["action"] != action["action"]:
                continue
            ctrl = controls.get(edge.get("from_control"), {})
            bbox = ctrl.get("bbox")
            if has_pt and isinstance(bbox, list) and len(bbox) == 4:
                if bbox[0] - 24 <= point[0] <= bbox[2] + 24 and bbox[1] - 24 <= point[1] <= bbox[3] + 24:
                    return edge["to_region"]
            name = (ctrl.get("name") or "").strip().casefold()
            if name and target_text and name in target_text:
                return edge["to_region"]
    return None


def _visual_delta(before_path: Path, after_path: Path, action: dict) -> dict:
    with Image.open(before_path) as before, Image.open(after_path) as after:
        diff = ImageChops.difference(before.convert("L"), after.convert("L"))
    w, h = diff.size
    screen_ratio = sum(diff.histogram()[16:]) / max(1, w * h)
    local_changed = local_change_pct = None
    point = action.get("coordinate")
    if isinstance(point, (list, tuple)) and len(point) == 2 and all(type(v) is int for v in point):
        x, y = point
        left, top = max(0, x - 40), max(0, y - 40)
        right, bottom = min(w, x + 40), min(h, y + 40)
        local_ratio = 0.0
        if left < right and top < bottom:
            crop = diff.crop((left, top, right, bottom))
            local_ratio = sum(crop.histogram()[16:]) / max(1, crop.width * crop.height)
        local_changed, local_change_pct = local_ratio >= 0.01, round(local_ratio, 4)
    return {"local_changed": local_changed, "local_change_pct": local_change_pct,
            "screen_change_pct": round(screen_ratio, 4)}


def _parse_step(data: dict) -> dict:
    if data.get("status") not in ("continue", "done", "failed"):
        raise ValueError("status 必须是 continue、done 或 failed")
    if not isinstance(data.get("visible_regions"), list):
        raise ValueError("visible_regions 必须是字符串数组")
    if not all(isinstance(data.get(k), str) for k in ("active_goal", "reason", "think")):
        raise ValueError("active_goal、reason 和 think 必须是字符串")
    if data["status"] == "continue":
        action = _normalize_object(data, _object(**_ACTION_FIELDS))
        error = _normalize_action(action, data.get("keys"))
        if error or action["action"] == "none":
            raise ValueError(error or "continue 需要可执行动作")
        return {**data, "action": action}
    return data


def _select_verification_frames(steps: list[dict], final_frame: Path, max_frames: int = 3) -> list[Path]:
    if len(steps) <= 1:
        return [Path(final_frame)]

    frames = [Path(step["before"]) for step in steps if step.get("before")]
    frames.append(Path(final_frame))
    # Keep the most recent occurrence of each frame, including the final outcome.
    latest_first = list(dict.fromkeys(reversed(frames)))
    return list(reversed(latest_first[:max_frames]))


def verify_trajectory_outcome(task: dict, final_frame: Path | str | Sequence[Path | str], call_model) -> dict:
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
    return _JsonModel(verify_once).ask(
        "collect_verify", _VERIFY_PROMPT, context, _VERIFY_SCHEMA, screenshots=frame_list,
    )


def run_collection(frozen_graph_path: Path, task_item: dict, out_dir: Path, *,
                   platform: str, call_model, screenshot_fn, execute_action_fn,
                   max_steps: int | None = None, max_consecutive_noops: int = 4,
                   verify_outcome: bool = False) -> dict:
    if platform not in ("desktop", "android"):
        raise ValueError("platform must be desktop or android")
    if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
        raise ValueError("max_steps must be a positive integer")
    if max_consecutive_noops < 1:
        raise ValueError("max_consecutive_noops must be positive")

    graph = json.loads(Path(frozen_graph_path).read_text(encoding="utf-8"))
    regions, controls, catalog = graph["regions"], graph["controls"], _function_index(graph)
    frames = Path(out_dir) / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    output = frames.parent / "trajectory.json"
    if output.exists() or any(frames.glob("step_*.png")):
        raise FileExistsError(f"Trajectory evidence already exists in {frames.parent}")

    non_external = {rid: {**r, "inspected": r.get("inspected", False)}
                    for rid, r in regions.items() if not r.get("external")}
    entry_hints = _entry_regions(graph, non_external)[:3] or list(non_external)[:2]
    skeleton = render_skeleton_tree({"regions": non_external, "controls": controls}, visible_regions=[])
    targets = _valid_ids(task_item.get("target_regions", []), regions)
    context = {
        "instruction": task_item["instruction"],
        "expected_params": task_item.get("expected_params", {}),
        "functions": [catalog[fid] for fid in _valid_ids(task_item.get("functions", []), catalog)],
    }
    model = _JsonModel(call_model)
    history: list[dict] = []
    plan: list[dict] = []
    steps: list[dict] = []
    visible = []
    active_goal_id = ""
    predicted_region: str | None = None
    executed = 0
    consecutive_noops = 0
    prev_before: Path | None = None
    budget = verification = None

    try:
        first_before = frames / "step_0001_before.png"
        screenshot_fn(first_before)
        visible, plan = _plan_goals(model, {**context, "skeleton": skeleton},
                                    graph, entry_hints, targets, first_before)
        budget = estimate_step_budget(graph, task_item, start_regions=visible)
        effective_max_steps = budget["max_steps"] if max_steps is None else max_steps
        status, reason = "max_steps_reached", f"Reached the limit of {effective_max_steps} steps"
        goal_map = {g["id"]: idx for idx, g in enumerate(plan)}
        active_goal_id = plan[0]["id"]

        for step in range(1, effective_max_steps + 1):
            before = first_before if step == 1 else frames / f"step_{step:04d}_before.png"
            if step > 1:
                screenshot_fn(before)
            record = {
                "step": step,
                "visible_regions": visible,
                "current_region": visible[0] if visible else "",
                "active_goal": active_goal_id,
                "effect": None,
                "before": str(before),
            }
            steps.append(record)

            idx = goal_map.get(active_goal_id, 0)
            active_obj = plan[idx]
            next_obj = plan[idx + 1] if idx + 1 < len(plan) else None
            nav_active, active_rids = _navigation(graph, visible, active_obj["target_region"])
            nav_next, next_rids = (_navigation(graph, visible, next_obj["target_region"])
                                   if next_obj else (None, []))
            detail_ids = _valid_ids([
                *([predicted_region] if predicted_region else []),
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
            reply = model.ask("collect", _PROMPT, observation, _SCHEMA,
                              screenshots=screenshots, validate=_parse_step)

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
            if reply["status"] in ("done", "failed"):
                status, reason = reply["status"], reply["reason"]
                record["status"] = status
                break

            action = reply["action"]
            record["action"] = action
            receipt = record["receipt"] = execute_action_fn(action)
            exit_code = receipt.get("exit_code", 0)
            previous = {
                "step": step, "action": action["action"], "coordinate": action["coordinate"],
                "target": action["target"], "active_goal": active_goal_id, "reason": reply["reason"],
            }
            history.append(previous)
            prev_before = before
            if exit_code != 0:
                record["status"] = "failed"
                previous.update(status="failed", exit_code=exit_code, error=receipt.get("error", ""))
                predicted_region = None
                consecutive_noops = 0
            else:
                executed += 1
            after = frames / f"step_{step:04d}_after.png"
            screenshot_fn(after)
            record["after"] = str(after)
            if exit_code != 0:
                continue
            record["effect"] = _visual_delta(before, after, action)
            previous["effect"] = record["effect"]
            if action["action"] != "wait" and _is_noop_effect(record["effect"]):
                consecutive_noops += 1
                if consecutive_noops >= max_consecutive_noops:
                    status = "stalled"
                    reason = f"Stalled for {max_consecutive_noops} consecutive no-op steps"
                    break
            else:
                consecutive_noops = 0
            predicted_region = _predict_opened_region(graph, visible, action, record["effect"])
    except Exception as error:
        status, reason = "failed", f"{type(error).__name__}: {error}"
        if steps:
            steps[-1].update(status=status, reason=reason)

    if budget is None:
        budget = estimate_step_budget(graph, task_item, start_regions=visible)
    if max_steps is not None:
        budget["max_steps"] = max_steps
    budget["dynamic"] = max_steps is None
    if status == "done" and verify_outcome:
        verification = verify_trajectory_outcome(task_item, _select_verification_frames(steps, before), call_model)
        if not verification["verified"]:
            status, reason = "unverified", verification["reason"]

    for step in steps:
        for field in ("before", "after"):
            if field in step:
                step[field] = str(Path(step[field]).relative_to(output.parent))
    result = {
        "platform": platform,
        "task": task_item,
        "status": status,
        "reason": reason,
        "calls_used": model.calls_used + (verification is not None),
        "budget": budget,
        "plan": plan,
        "active_goal": active_goal_id,
        "steps_executed": executed,
        "steps": steps,
    }
    if verification is not None:
        result["verification"] = verification
    _write_json(output, result)
    return result


collect_trajectory = run_collection
