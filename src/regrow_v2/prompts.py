"""Stage prompts, output schemas, and reply parsing for ReGROW v2 (rootless graph)."""

import json
import re
from copy import deepcopy

from jsonschema import Draft7Validator

from regrow.runtime.qwen_actions import argument_schema, mobile_commands


def _object(**properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


def _array(items):
    return {"type": "array", "items": items}


_STRING = {"type": "string"}
_KNOWLEDGE = {
    "usage": _STRING,
    "parameters": {"type": "object"},
    "conditions": _array(_STRING),
}
_CONTROLS = _array(_object(name=_STRING, features=_STRING, **_KNOWLEDGE))
_POINTER_ACTIONS = ["left_click", "right_click", "double_click", "mouse_move", "left_click_drag"]
_POSITIONED_ACTIONS = [*_POINTER_ACTIONS, "scroll", "hscroll", "type"]
DESKTOP_ACTIONS = [*_POINTER_ACTIONS, "scroll", "hscroll", "key", "type", "wait", "none", "skip"]
_ACTIONS = [*DESKTOP_ACTIONS, "open"]
ANDROID_ACTIONS = tuple(action for action in _ACTIONS if action not in ("mouse_move", "left_click_drag"))
_PLATFORM_ACTION_VALIDATORS = {platform: Draft7Validator(argument_schema(platform))
                               for platform in ("android", "desktop")}
_ACTION = {"type": "string", "enum": DESKTOP_ACTIONS}
_PHASES = ["setup", "normal", "cleanup"]
_PHASE = {"type": "string", "enum": _PHASES}
_COORDINATE = {"type": "array", "items": {"type": "integer"}, "description": "[x, y] 或 []"}
_CHANGES = ["same", "open", "return", "external"]

SCHEMAS: dict[str, dict] = {
    "inspect": _object(
        region_match={"type": "string", "description": "已有区块ID如r0001，或new"},
        region_name=_STRING,
        region_role=_STRING,
        controls=_CONTROLS,
        other_visible_regions=_array(_STRING),
        is_external={"type": "boolean"},
    ),
    "propose_tasks": _object(tasks=_array(_object(
        control_id=_STRING, question=_STRING, phase=_PHASE,
        action=_ACTION, coordinate=_COORDINATE,
        bbox={"type": "array", "items": {"type": "integer"}, "description": "[x1, y1, x2, y2] 或 []"},
        keys=_array(_STRING), text=_STRING, pixels={"type": "integer"},
    ))),
    "audit_gaps": _object(tasks=_array(_object(
        region_id=_STRING, control_id=_STRING, question=_STRING, phase=_PHASE,
    ))),
    "act": _object(
        action=_ACTION,
        control_id=_STRING,
        target=_STRING,
        coordinate=_COORDINATE,
        keys=_array(_STRING),
        text=_STRING,
        pixels={"type": "integer"},
        reason=_STRING,
    ),
    "update": _object(
        change={"type": "string", "enum": _CHANGES},
        effective={"type": "boolean", "description": "动作是否产生实质界面变化（点空、被遮挡、滚到底无实质变化填false）"},
        target_matched={"type": "boolean"},
        actual_control_id=_STRING,
        dest_region={"type": "string", "description": "open 到达的区块 ID 或新名称；return 仅填明确退回的底层或唯一父区；其余留空"},
        continue_in_dest={"type": "boolean"},
        visible_regions=_array(_STRING),
        task_done={"type": "boolean"},
        answer=_STRING,
        learned=_array(_object(control_id=_STRING, name=_STRING, **_KNOWLEDGE)),
        regions_with_new_controls=_array(_STRING),
    ),
}

_SHARED_GOAL = "你正在探索目标应用自身的主要功能，积累无根有向能力与访问图，供后续任务生成与轨迹采集使用。"

_SYSTEM_PROMPTS = {
    "inspect": _SHARED_GOAL + "\n" + (
        "本步职责：局部识别当前聚焦区块（与已有旧区块同一界面时 region_match 填旧 ID，否则填待识别 ID 或 new）。若画面不属于目标应用自身的主要功能，无需展开探索，is_external 填 true，其余留空。\n"
        "目标应用为打开、保存、导入或导出而调起的系统文件或目录选择器属于其业务流程，按辅助对话框识别，is_external 填 false。\n"
        "非动作触发的异步通知浮层（如闹钟响铃横幅、系统弹出通知）也填 is_external=true，不登记为应用区块。\n"
        "- 区块（Region）：目标应用窗口内承担独立职责的区域（导航栏、侧栏、标题栏、主内容区、对话框、弹出菜单），忽略系统顶栏/Dock/桌面；下拉选项列表属于原控件，不另建区块。\n"
        "- 控件（Control）：只登记本区块直属操作的定位特征、用法、参数与条件。独立命令（新建/打开/保存、剪切/复制/粘贴、撤销/重做）、切换不同内容页的标签、分体按钮的主按钮与下拉箭头，各自登记为独立控件。只有同质的取值选项或列表条目合并。\n"
        "列表中的业务条目若点击本身可进入详情或编辑，也作为 1 个可复用控件登记。features 只写稳定的位置与外观特征，不写易变的当前选中值。\n"
        '- parameters：只记操作可设定的值（正例：排序方式 ["按名称","按时间"]、标题（文本））；不把动态变化的业务对象写进 parameters（反例：邮箱中的具体邮件标题、播放列表中的具体歌名，只记共同定位与用法）。\n'
        "下拉框或菜单未展开时只记录当前可见值，勿凭已有知识推测未展示的选项。\n"
        "- other_visible_regions：列出同屏其他当前可直接点击的独立区块（已有填 ID，未登记填名称）。"
        "有模态对话框/弹窗时，排除被遮挡、变暗或无法交互的底层背景，仍列出同一对话框/弹窗内可直接点击的其他区块（如标签栏、按钮栏）。"
        "排除未点开的目标页；没有其他符合条件的区块时填 []。"
    ),
    "propose_tasks": _SHARED_GOAL + "\n" + (
        "本步职责：只针对当前聚焦区块已列出的直属控件（control_id 填真实 ID），从「不操作能否直接写清用法与参数」出发，只为必须操作才能揭晓的真实未知提简短探索任务；若当前界面已能直接看清，直接返回 []。\n"
        "- 值得提题（必须动手才能知道）：\n"
        "  1. 会引出未打开的子页、弹窗、菜单，或折叠的下拉菜单（未展开前不知道完整可选项）；\n"
        "  2. 操作后会改变界面结构或解锁新控件/后续操作的入口（如切换模式后才显现隐藏配置，或创建一条代表性核心业务条目后才出现编辑/删除等管理操作）；\n"
        "  3. 滚动后可能露出未见过的独立功能、设置项或不同控件；同质列表或网格翻页仅增加同类实例时无需提题。\n"
        "- 无需提题（看当前界面或已有知识即可直接写清）：单看外观就能明确用法、不会引出新界面或隐藏选项的常规输入/调节控件；与已掌握交互完全同质的重复入口或参数子表；已有网络连接、系统账户等环境资源只观察用法，勿删除或断开。\n"
        "对当前区块每个通往不同功能的入口，判断已有知识是否足以说明目标页提供哪些操作或选项。若只知道点它会进入哪里，就为该入口提一个到达任务。若多个条目只是把同一操作应用于不同对象，只需选一个代表，学清共同用法。仅为发现不同操作或设置而滚动。\n"
        "- 进入其他区块只负责到达目标，不跨页顺带要求填写、保存等内部操作，留给目标区块再提题（任务接力）；文本输入统一使用英文/ASCII（如 Sample Note、Demo）。\n"
        "- 若上下文显示活跃任务正在当前区块续接，该任务会继续验证原问题，请勿为同一操作重复提题，只为本页其他独立未知提题。\n"
        '- phase="setup" 仅在尚无可操作的代表性对象或状态时使用。question 写清可观察终点，如保存后列表出现首个闹钟，勿附加笼统的“并探索后续操作”。已有可操作代表对象时，新建入口只按 normal 探索它打开的界面。\n'
        '- phase="normal" 用于其余常规探索，例如菜单、子页、下拉选项、编辑、筛选和搜索。\n'
        '- phase="cleanup" 用于删除、清空或重置代表性条目或状态，以及切走后回点当前已激活的导航或侧栏标签以验证跳转边。\n'
        '- 仅当 phase 不是 cleanup 且首步可在当前画面直接执行时，附带首步动作与 bbox，否则选用 none。'
    ),
    "audit_gaps": _SHARED_GOAL + "\n" + (
        "本步职责：严格遵守本次运行范围（scope），结合骨架树、控件知识和已完成、待办任务，核对范围内还缺哪些核心操作。\n"
        "- 已有创建/添加入口但尚未实际创建代表性条目并验证编辑、开关、删除等后续管理操作；\n"
        "- 已有启动/运行操作但尚未验证暂停、继续、重置等状态操作；\n"
        "- 遗漏重要子界面或未展开的未知选项（一眼可知用法的开关、单选、普通输入框无需逐个点击验证，勿修改已有系统配置）。\n"
        "- 审计提交表单、创建或删除时，只有已有任务的答案已证实所需的提交结果与状态变化，或操作依赖不可用的外部服务，才跳过该项。若只打开对话框或填写输入，尚未验证提交或确认后的结果，仍需为该结果补题。\n"
        "- 任务保持小粒度，每项只针对一个具体操作或问题，能在 2–3 步内完成。创建、编辑、删除等多个阶段分别提题。\n"
        '- 用 phase="setup" 创建缺失的代表性对象或启动缺失的代表性状态，用 phase="cleanup" 删除、清空或重置，其余填 phase="normal"。\n'
        '- 仅补真实缺口（region_id、control_id 填真实已有 ID，示例文本用英文/ASCII）。无缺口直接返回 {"tasks": []}。'
    ),
    "act": _SHARED_GOAL + "\n" + (
        "本步职责：围绕当前活跃任务，在当前截图中选择一个最直接推进该问题的可执行动作。\n"
        '- 只有当前画面或先前动作的证据已直接回答该问题时，才填 action="none"。若要验证状态变化（如从暂停恢复、提交后生效），仅见目标态且先前动作未证实起始态或触发变化时，先建立前提或填 skip，不填 none。若目前仅到达中间确认框或向导首步，且任务所问的结果还未出现，选择推进原问题的动作。若目标仅被顶层弹窗、菜单、对话框或临时界面遮挡，先执行关闭或退出该界面的动作，露出目标控件。\n'
        '- 若目标控件仅因缺少前置状态而禁用或置灰，且在当前画面可用 1–2 步建立该状态，先执行一步准备动作并继续原任务。'
        '例如在同屏文档区输入 ASCII 示例文本或选中对象，启用接下来要用的复制或格式按钮。'
        '在 reason 说明要满足的条件，后续根据动作结果将证实的条件记入目标控件的 conditions。'
        '目标已露出且无遮挡时，仅当前置条件确实无法在当前画面建立，才填 action="skip" 并在 reason 说明。\n'
        '- 执行重命名、删除、压缩、移动等写入操作前，核对画面中的目录路径和对象名称与运行范围（scope）允许的测试样例完全一致，勿对其他目录或预置对象执行写入。\n'
        '- control_id 仅在操作已登记控件时填写，动态条目留空 ""；type 使用英文/ASCII 文本。'
    ),
    "update": _SHARED_GOAL + "\n" + (
        "第1步：对比动作前后（图1、图2），核对落点和效果。\n"
        "- effective：有实质变化填 true；点空、被挡或滚到底仅滚动条闪动填 false。\n"
        "- target_matched：先看图1红圈圆心是否在原控件所属区块（source_control_region）内，再看是否落在该控件的图标或位置上。"
        "命中原位置即使效果推翻旧名称或用途猜测也填 true，在 learned 更正；偏到别处或另一区块的同类图标填 false，不给原控件写知识、不结案原任务。未指定控件填 true。\n"
        '- actual_control_id：填实际触发生效的已登记控件 ID，不照抄操作意图。点击被前景菜单吞掉、仅使菜单关闭，或对象未登记、无法确认时填 ""。\n'
        "- change：原地变化或无变化填 same（含普通下拉选项列表展开、收起，选项属于原控件，不另建区块）；"
        "打开子页、菜单、弹窗（含应用调起的系统文件/目录选择器）填 open，退出填 return；"
        "其他应用、帮助文档、静态信息窗或非动作触发的异步通知浮层，填 external。\n"
        "第2步：登记到达区块与图2可交互区块。\n"
        "- dest_region：open 填到达区块的 ID 或新名称，仅在同一宿主或跨页一致的全局面板复用旧 ID。不同宿主的菜单即使图标相同，功能项不同就填带宿主的新名，如“设置页更多选项菜单”，不复用主页菜单。"
        "切换标签页若替换表单主体，填 open，指向该标签页独立区块；切回对话框默认首页复用原对话框 ID。"
        'return 仅从独占子页或模态框退回明确底层或唯一父区时填目的区块；多区块同屏、仅浮层消失填 ""。same/external 也填 ""。\n'
        "- visible_regions：列出图2所有可见且可直接交互的区块（已有填 ID，新出现填名称），排除被模态框遮挡的背景；external 填 []。\n"
        "第3步：按原问题结算任务，登记可复用的知识。\n"
        "- answer 写观察结论；只有直接回答原问题才填 task_done=true。若原问题只问能否到达或入口通往哪里，到达目标即可结案。"
        "若问下拉选项、选中值回填到哪里、向导下一步有哪些控件，或提交、删除后的结果，仅打开中间确认框、来源对话框时保持 task_done=false，直到观察到所问结果。\n"
        "- continue_in_dest：open/return 后任务未结，且下一步直接在目的区继续才填 true；仅取消、关闭或需回原区重试填 false。\n"
        "- learned：按控件 ID 登记。命中原控件时写完整修订 usage，删除被证伪的猜测，保留成立事实及其他触发方式（如左击与右击）的线索；认错名称则更正 name。其他控件只补新发现。"
        "若准备动作证实了原任务目标控件的前置条件，记入 learned 中该控件的 conditions。若准备动作尚未回答原问题，保持 task_done=false。\n"
        "- regions_with_new_controls：仅填自身原地展开或露出新控件的已有区块 ID。打开独立子菜单或弹窗时，新控件属于目的区，不填不变的父区块。"
    ),
}


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _action_fields(stage: str, schema: dict) -> dict:
    if stage == "propose_tasks":
        return schema["properties"]["tasks"]["items"]["properties"]
    return schema["properties"]


def platform_action_schema(platform: str) -> dict:
    return deepcopy(_PLATFORM_ACTION_VALIDATORS[platform].schema)


_DESKTOP_KEYS = frozenset({
    *(chr(c) for c in range(32, 127)),
    *(f"f{i}" for i in range(1, 25)),
    "alt", "altleft", "altright", "backspace", "capslock", "command", "ctrl", "ctrlleft", "ctrlright",
    "del", "delete", "down", "end", "enter", "esc", "escape", "home", "insert", "left", "numlock",
    "option", "optionleft", "optionright", "pagedown", "pageup", "pause", "pgdn", "pgup",
    "printscreen", "prtsc", "prtscr", "return", "right", "scrolllock", "shift", "shiftleft",
    "shiftright", "space", "tab", "up", "win", "winleft", "winright",
})


def validate_platform_action(action: dict, platform: str) -> None:
    if not _PLATFORM_ACTION_VALIDATORS[platform].is_valid(action):
        raise ValueError("action 必须匹配本次平台 Schema 中的动作和参数")
    if platform == "android" and action["action"] == "key":
        mobile_commands(action)  # Use the executing backend's single-key contract.
    if platform == "desktop" and action["action"] == "key":
        bad = [k for k in action["keys"] if k.lower() not in _DESKTOP_KEYS]
        if bad:
            raise ValueError(f"Unsupported desktop key: {', '.join(bad)}")
    if action["action"] == "open" and not action["text"].strip():
        raise ValueError("open 需要非空应用名")


def _android_traversal_action_schema(pointer_limits: dict | None) -> dict:
    actions = platform_action_schema("android")["anyOf"]
    if pointer_limits:
        for branch in actions:
            fields = branch["properties"]
            for key in ("coordinate", "coordinate2"):
                if key in fields:
                    fields[key]["items"] = [{"type": "integer", **axis} for axis in pointer_limits["prefixItems"]]
    decisions = _object(action={"type": "string", "enum": ["none", "skip"]})
    return {"type": "object", "anyOf": [*actions, decisions]}


def build_request(stage: str, *, context: str, screenshots: list[str], app_name: str = "",
                  task: dict | None = None, action_summary: str = "", scope: str = "", android: bool = False,
                  proposal_controls: list[str] | None = None, pointer_limits: dict | None = None) -> dict:
    schema = SCHEMAS[stage]
    prompt = _SYSTEM_PROMPTS[stage]
    action_stage = stage in ("act", "propose_tasks")
    if ((android or pointer_limits) and stage in ("act", "propose_tasks")) or proposal_controls is not None:
        schema = deepcopy(schema)
    if action_stage and android:
        item = schema if stage == "act" else schema["properties"]["tasks"]["items"]
        fields = item["properties"]
        for key in ("coordinate", "keys", "text", "pixels"):
            del fields[key]
        fields["action"] = _android_traversal_action_schema(pointer_limits)
        item["required"] = list(fields)
        prompt += ('\n在 action 对象中填写一个 Android mobile_use 动作及其参数。点击用 click，长按用 long_press，'
                   '滑动用 swipe 并填写起点 coordinate 和终点 coordinate2。用触屏菜单选中文本。'
                   '输入前先点按目标输入框，key 的 text 填单个 Android 键名。'
                   '暂不执行时填 {"action":"none"}，任务受阻需跳过时填 {"action":"skip"}。')
    elif action_stage:
        prompt += ('\n桌面端可按 Ctrl+A 选中文本。key 的 keys 按顺序填写需要同时按的键。'
                   'type 需聚焦时可附 coordinate；scroll 负数向下、正数向上，hscroll 负数向左、正数向右。'
                   '未用字段填 []、"" 或 0。')
    if android and stage in ("inspect", "update"):
        prompt += "\n控件用法记录在 Android 上实际观察到的触屏操作和结果。按可见控件描述点按、长按、滑动或输入。"
    if pointer_limits and action_stage and not android:
        item = schema if stage == "act" else schema["properties"]["tasks"]["items"]
        item["if"] = {"properties": {"action": {"enum": _POSITIONED_ACTIONS}}}
        item["then"] = {"properties": {"coordinate": {
            **pointer_limits, "oneOf": [{"maxItems": 0}, {"minItems": 2, "maxItems": 2}],
        }}}
    if stage == "propose_tasks" and proposal_controls is not None:
        _action_fields(stage, schema)["control_id"] = {"type": "string", "enum": proposal_controls}
    lines = [f"应用：{app_name}"]
    scope = scope.strip()
    if scope:
        lines.append(f"运行范围：{scope}")
    lines.append(f"上下文：{context}")
    if task is not None:
        lines.append(f"任务：{_compact(task)}")
    if action_summary:
        lines.append(f"动作：{action_summary}")
    lines.append(f"JSON Schema：{_compact(schema)}")
    return {
        "stage": stage,
        "system_prompt": prompt,
        "user_prompt": "\n".join(lines),
        "screenshots": list(screenshots),
        "schema": schema,
    }


def _read_json(raw: str):
    source = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I)
    try:
        return json.loads(source)
    except ValueError:
        start, end = source.find("{"), source.rfind("}")
        if start >= 0 and end >= start:
            try:
                return json.loads(source[start:end + 1])
            except ValueError:
                pass
        return None


def _normalize_object(raw: dict, schema: dict) -> dict:
    normalized = {}
    for key, field in schema["properties"].items():
        value = raw.get(key)
        kind = field["type"]
        if key == "phase" and value not in _PHASES:
            value = "cleanup" if raw.get("defer") is True else "normal"
        elif kind == "array":
            value = value if isinstance(value, list) else []
            items = field["items"]
            if items["type"] == "object":
                value = [_normalize_object(item, items) for item in value if isinstance(item, dict)]
            elif items["type"] == "string":
                value = [item for item in value if isinstance(item, str)]
        elif kind == "object":
            value = dict(value) if isinstance(value, dict) else {}
        elif kind == "boolean":
            value = value if isinstance(value, bool) else False
        elif kind == "integer":
            value = value if type(value) is int else 0
        else:
            value = value if isinstance(value, str) else ""
        normalized[key] = value
    return normalized


def _valid_point(point: list | None) -> bool:
    return isinstance(point, list) and len(point) == 2 and all(
        type(coord) in (int, float) and 0 <= coord < float("inf") for coord in point
    )


def _valid_bbox(box: list | None) -> bool:
    return (isinstance(box, list) and len(box) == 4 and all(type(v) is int and v >= 0 for v in box)
            and box[2] > box[0] and box[3] > box[1])


def normalize_action_coordinate(item: dict) -> list[int]:
    point = item.get("coordinate")
    coordinate = [int(value) for value in point] if _valid_point(point) else []
    box = item.get("bbox")
    use_box = item["action"] in _POINTER_ACTIONS or (
        item["action"] in ("scroll", "hscroll") and not coordinate
    )
    if use_box and _valid_bbox(box):
        x1, y1, x2, y2 = box
        if not coordinate or not (x1 <= coordinate[0] <= x2 and y1 <= coordinate[1] <= y2):
            return [(x1 + x2) // 2, (y1 + y2) // 2]
    return coordinate


def android_swipe_points(item: dict, size: tuple[int, int]) -> tuple[int, int, int, int]:
    """Translate viewport movement into a finger segment on the observed Android screen."""
    w, h = size
    pixels = item.get("pixels")
    if type(pixels) is not int or not pixels:
        raise ValueError("scroll/hscroll 需要非零整数 pixels，请重新定位并指定滑动方向")
    horizontal = item["action"] == "hscroll"
    point = item.get("coordinate", [])
    if point == []:
        point = normalize_action_coordinate(item)
    if point != []:
        if (not isinstance(point, list) or len(point) != 2 or not all(type(n) is int for n in point)
                or not 0 <= point[0] < w or not 0 <= point[1] < h):
            raise ValueError("Android 滑动起点在屏幕外或坐标无效，请重新定位")
        x1, y1 = point
        x2 = min(w - 1, max(0, x1 - pixels)) if horizontal else x1
        y2 = y1 if horizontal else min(h - 1, max(0, y1 + pixels))
    else:
        # A swipe without an explicit target keeps the existing central, inset gesture.
        xmin, xmax = int(w * 0.05), int(w * 0.95)
        ymin, ymax = int(h * 0.08), int(h * 0.90)
        x = 540 if xmin <= 540 <= xmax else w // 2
        y = 1000 if ymin <= 1000 <= ymax else h // 2
        half = (abs(pixels) + 1) // 2
        offset = half if pixels < 0 else -half
        dx, dy = (offset, 0) if horizontal else (0, offset)
        x1, x2 = (min(xmax, max(xmin, v)) for v in (x - dx, x + dx))
        y1, y2 = (min(ymax, max(ymin, v)) for v in (y + dy, y - dy))
    if (x1, y1) == (x2, y2):
        raise ValueError("该方向在屏幕内没有可用滑动距离，请重新定位起点")
    return x1, y1, x2, y2


def pointer_target_error(item: dict, limits: dict | None, *, android: bool = False) -> str | None:
    if not limits or item.get("action") not in _POSITIONED_ACTIONS:
        return None
    if android:
        if item["action"] in ("scroll", "hscroll"):
            x, y = limits["prefixItems"]
            try:
                android_swipe_points(item, (x["maximum"] + 1, y["maximum"] + 1))
            except ValueError as exc:
                return str(exc)
        return None
    # Check the explicit reply as well as a point recovered from a proposed bounding box.
    for point in (item.get("coordinate", []), normalize_action_coordinate(item)):
        if point == []:
            continue
        axes = limits["prefixItems"]
        if (not isinstance(point, list) or len(point) != 2 or
                any(type(n) is not int or not 0 <= n <= axis["maximum"] for n, axis in zip(point, axes))):
            return "coordinate 应为画面内的两个整数坐标，已聚焦的 type 使用 []"
        if point in limits.get("not", {}).get("enum", []):
            return f"coordinate {point} 是桌面保留的急停位置。请定位目标控件，已聚焦的 type 填 []"
    return None


def _normalize_action(item: dict, keys, allowed_actions=_ACTIONS) -> str | None:
    action = item["action"]
    item["coordinate"] = normalize_action_coordinate(item)
    if action not in allowed_actions:
        return "action 无效" if allowed_actions in (_ACTIONS, DESKTOP_ACTIONS) else f"action {action!r} 不在本次 Schema 的可用动作中"
    if action == "open":
        if not isinstance(item.get("text"), str) or not item["text"].strip():
            return "open 动作必须在 text 中提供非空应用名"
        item.update(text=item["text"].strip(), coordinate=[], keys=[], pixels=0)
    if action in _POINTER_ACTIONS and not item["coordinate"]:
        return "coordinate 必须包含两个非负坐标"
    if action == "key":
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k.strip() for k in keys):
            return "key 动作必须提供非空 keys 列表"
    if action == "type":
        if not item["text"]:
            return "type 动作必须提供非空 text"
        if not item["text"].isascii():
            return "type 仅支持英文/ASCII字符，请改用英文示例文本"
    if action in ("scroll", "hscroll") and not item["pixels"]:
        return "scroll 动作必须提供非零 pixels"
    return None


def _android_traversal_action_error(action: dict, schema: dict) -> str | None:
    if not Draft7Validator(schema).is_valid(action):
        return "action 应为本次 Android Schema 中的动作和参数，坐标须在截图范围内"
    if action["action"] not in ("none", "skip"):
        try:
            validate_platform_action(action, "android")
        except ValueError as error:
            return str(error)
    return None


def android_cache_action_error(item: dict, pointer_limits: dict | None) -> str | None:
    action = {key: value for key, value in item.items() if key not in ("control_id", "bbox", "target", "reason")}
    return _android_traversal_action_error(action, _android_traversal_action_schema(pointer_limits))


def parse_reply(stage: str, raw: str | dict, *, schema: dict | None = None) -> tuple[dict | None, str | None]:
    data = _read_json(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return None, "回复不是有效JSON对象"
    if stage not in SCHEMAS:
        return None, "未知阶段"

    list_key = {"inspect": "controls", "propose_tasks": "tasks", "audit_gaps": "tasks"}.get(stage)
    if list_key and not isinstance(data.get(list_key, None if stage == "audit_gaps" else []), list):
        return None, f"{list_key} 必须是数组"

    schema = SCHEMAS[stage] if schema is None else schema
    result = _normalize_object(data, schema)
    if stage == "audit_gaps" and len(data["tasks"]) != len(result["tasks"]):
        return None, "tasks 中的每一项都必须是包含归属和问题的任务对象"
    if stage == "act":
        action_schema = schema["properties"]["action"]
        if action_schema["type"] == "object":
            action = result["action"]
            error = _android_traversal_action_error(action, action_schema)
            return (None, error) if error else ({**result, **action}, None)
        error = pointer_target_error({**result, "coordinate": data.get("coordinate", [])},
                                     schema.get("then", {}).get("properties", {}).get("coordinate"))
        if error:
            return None, error
        error = _normalize_action(result, data.get("keys"), action_schema["enum"])
        if error:
            return None, error
    elif stage == "propose_tasks":
        fields = _action_fields(stage, schema)
        action_schema = fields["action"]
        owners = fields["control_id"].get("enum")
        if owners is not None and (not isinstance(data.get("tasks"), list)
                                   or len(data["tasks"]) != len(result["tasks"])):
            return None, "tasks 必须是任务对象数组，没有待探索问题时填写 []"
        limits = schema["properties"]["tasks"]["items"].get("then", {}).get("properties", {}).get("coordinate")
        for index, item in enumerate(result["tasks"]):
            if owners is not None:
                item["control_id"] = item["control_id"].strip()
                if item["control_id"] not in owners:
                    return None, f"tasks[{index}].control_id 应从本次聚焦区块的枚举中选择，实际为 {item['control_id']!r}"
                if not item["question"].strip():
                    return None, f"tasks[{index}].question 需要说明这次要探索的问题"
            if not _valid_bbox(item["bbox"]):
                item["bbox"] = []
            if action_schema["type"] == "object":
                action = item["action"]
                error = _android_traversal_action_error(action, action_schema)
                if error:
                    return None, f"tasks[{index}].{error}"
                item.update(action)
                continue
            raw_item = data["tasks"][index] if owners is not None else item
            error = pointer_target_error({**item, "coordinate": raw_item.get("coordinate", [])}, limits)
            if error:
                return None, f"tasks[{index}].{error}"
            error = _normalize_action(item, item["keys"], action_schema["enum"])
            if error:
                item["action"] = "none"
    elif stage == "update":
        if result["change"] not in _CHANGES:
            return None, "change 无效"
        result.setdefault("actual_control_id", "")
        if not isinstance(data.get("effective"), bool):
            result["effective"] = True
        for key, default in (("target_matched", True), ("continue_in_dest", result["change"] == "open")):
            value = data.get(key, default)
            if not isinstance(value, bool):
                return None, f"{key} 必须是布尔值"
            result[key] = value
    return result, None


def build_retry_request(original: dict, raw_reply: str, error: str) -> dict:
    note = f"上次回复错误：{error}。请只返回一个符合上述 Schema 的有效 JSON 对象。"
    return {**original, "user_prompt": original["user_prompt"] + "\n" + note}
