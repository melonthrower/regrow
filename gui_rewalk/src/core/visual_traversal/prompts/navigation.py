"""Navigation and safety prompt catalog for visual traversal."""

import json


APP_FOCUS_PROMPT = (
    "我正在遍历目标应用：【{app}】。只判断一件事：当前画面是不是还停留在【目标应用"
    "自己的界面】里。\n"
    "**算还在应用内(on_app=true)**：目标应用的任意功能页/列表/设置页,以及由它自身"
    "绘制的对话框/弹层。画面边缘的系统常驻 UI(屏幕边的任务栏/Dock、顶部状态栏、时间"
    "电量图标、底部导航条/手势条)一直都在,**不要因为看到它们就判离开**。\n"
    "**算离开了应用(on_app=false)**：\n"
    "- 桌面/主屏/启动器(只有壁纸+图标、没有应用窗口)；\n"
    "- 最近任务/应用总览/应用网格(整屏图标)；\n"
    "- 另一个完全不同的应用占据前台(浏览器/文件管理器/终端/电话/相机/商店等)；\n"
    "- 关机/注销/电源菜单;应用崩溃或无响应对话框；\n"
    "- **系统级权限/账户弹窗**：由系统弹出、询问是否允许 位置/相机/麦克风/存储/通知 等,"
    "或登录谷歌/系统账户的同意屏——属于系统、非目标应用自身功能(典型:居中小卡片 + "
    "允许/拒绝/仅本次/Allow/Deny 类按钮 + 一两句说明)。哪怕应用页面在弹窗背后隐约可见,"
    "只要出现这种系统浮层就判 on_app=false(这一帧被污染,引擎会先关掉再重看)。\n"
    "纯黑屏/加载中无法判断时给 on_app=false。\n"
    "同时给出 kind：目标应用正常界面用 on_app；桌面/主屏且目标应用窗口消失用 "
    "target_missing；明确崩溃/无响应对话框用 crash_dialog；另一个应用在前台用 "
    "external_app；系统权限/账户浮层用 system_overlay；无法确定用 unknown。\n"
    "只输出 JSON：{{\"on_app\": true 或 false, \"kind\": \"on_app | "
    "target_missing | crash_dialog | external_app | system_overlay | unknown\", "
    "\"reason\": \"一句话\"}}"
)

INTERRUPTION_DISMISS_PROMPT = (
    "判断当前画面是否存在【临时且打断浏览的浮层】,以及候选是否是该浮层自身的"
    "【明确关闭控件】。\n"
    "只有同时确认这两点时才允许 click；正常应用页面上的主要操作按钮/CTA（例如 Add、"
    "Create、Continue）不是关闭控件，通知卡片或更新提示的标题、正文、详情入口也不是关闭"
    "控件，均必须返回 done。不要因为元素类型是 button 就把它当关闭控件。\n"
    "画面上探测到的可点元素(编号 + 名字 + 类别):\n{candidates}\n\n"
    "决策要点:\n"
    "- **优先**点能【彻底关掉 / 跳过 / 拒绝】这个浮层的:关闭 ✕、跳过 Skip、以后再说 "
    "Later / Not now、不用了 / 不同意 No thanks / Deny、稍后、取消,或明确的 完成 / "
    "开始使用 / 知道了 Got it / 继续(**仅当**点它是进入正常应用、而不是进入引导的下一步);\n"
    "- **不要**点会【深入这个浮层 / 开始注册登录 / 接受订阅付费 / 授予权限 / 跳到外部网页】"
    "的按钮 —— 那会离开应用或陷进流程;\n"
    "- 若这个浮层是【多步】的(先 cookie 再欢迎页),这次只要关掉当前这一层就好,引擎会再来;\n"
    "- 若你判断当前其实【已经是正常应用界面、没有临时打断浮层】,或候选只是正文/CTA/"
    "详情入口,返回 done。\n"
    "只输出 JSON:{{\"action\": \"click\" 或 \"done\", "
    "\"surface_is_temporary\": true 或 false, "
    "\"target_is_close_control\": true 或 false, "
    "\"button_id\": <要点的元素编号, action=click 时必填>, \"reason\": \"一句话\"}}。\n"
    "action=click 只有在 surface_is_temporary=true 且 target_is_close_control=true 时有效；"
    "不确定时两个字段都填 false 并返回 done。"
)

STATEFUL_RISK_PROMPT = (
    "You are the independent safety gate for a GUI exploration agent. The screenshot "
    "shows the full current application page. The upstream perception model proposed "
    "clicking this reversible state control:\n{element}\n\n"
    "Do not trust the upstream risk label and do not decide from the control's name alone. "
    "Judge its causal consequences together with the page, nearby title, and current "
    "execution environment. DENY if changing it can disrupt any transport/control channel "
    "used by the automation, terminate or suspend the session/application/device, mutate "
    "or destroy user data, cross an authentication/permission/security boundary, commit an "
    "irreversible external effect, or if the consequence is uncertain. ALLOW only when the "
    "visible evidence establishes that it is a local reversible feature gate whose change "
    "can be observed and inverted without affecting those boundaries. Fail closed. Output "
    "JSON only: "
    "{\"allow\":true/false,\"risk\":\"none|connectivity|destructive|authentication|"
    "permission|unknown\",\"reason\":\"one concise sentence\"}"
)

def build_return_path_prompt(source_name, target_name, transition, candidates,
                             *, platform: str = "desktop") -> str:
    """Ask for one native platform action that may return image 2 to image 1."""
    mobile = str(platform or "").strip().casefold() in {
        "android", "mobile", "androidworld", "mobileworld"
    }
    if mobile:
        action_space = [
            "AndroidWorld action types (use these exact lowercase names):",
            "- click / double_tap / long_press: select a supplied choice_id when acting on a listed control; otherwise provide x and y.",
            "- input_text: provide text (and optionally choice_id for the target field).",
            "- keyboard_enter, navigate_back, navigate_home, wait: no parameters.",
            "- scroll: provide direction left/right/down/up; direction describes content movement.",
            "- swipe: provide direction left/right/down/up; direction describes the finger gesture. Read on-screen gesture instructions literally.",
            "- open_app: provide app_name.",
        ]
    else:
        action_space = [
            "OSWorld computer_13 action types (use these exact uppercase names):",
            "- MOVE_TO, CLICK, RIGHT_CLICK, DOUBLE_CLICK: select a supplied choice_id when acting on a listed control; otherwise provide coordinates in parameters.",
            "- MOUSE_DOWN, MOUSE_UP, DRAG_TO, SCROLL, TYPING, PRESS, KEY_DOWN, KEY_UP, HOTKEY, WAIT.",
            "- Put OSWorld arguments in parameters, following the native computer_13 shape.",
        ]
    return "\n".join([
        "Image 1 is the previous application page. Image 2 is the current page.",
        "The agent just navigated from image 1 to image 2 and must verify a safe return path.",
        f"Previous page: {source_name or '(unknown)'}. Current page: {target_name or '(unknown)' }.",
        f"Action that opened image 2: {transition!r}.",
        "Choose exactly one atomic action from the current platform's native action space, or DEFER.",
        *action_space,
        "Use the screenshot as primary evidence. Explicit on-screen exit instructions such as swipe/drag/key gestures take precedence over generic Back conventions.",
        "DEFER only when returning could lose form/input/transient state, cause an irreversible effect, or the correct return is uncertain.",
        "Do not choose a control merely because it is actionable. Any control-targeted action must identify one supplied choice_id.",
        f"Allowed controls: {json.dumps(candidates, ensure_ascii=False, sort_keys=True)}",
        'Output JSON only: {"decision":"EXECUTE|DEFER","action":{"action_type":"native platform action","parameters":{}},"choice_id":"c0 or empty","reason":"one concise sentence"}',
    ])


def build_block_localization_prompt(blocks) -> str:
    """Request transient geometry for anonymous semantic blocks only."""
    compact = [
        {
            "local_id": str(item.get("local_id") or ""),
            "role": str(item.get("role") or ""),
            "members": list(item.get("element_names") or []),
            "note": str(item.get("note") or ""),
        }
        for item in (blocks or [])
    ]
    return "\n".join([
        "Locate each listed semantic block as one visually adjacent functional container/cohort.",
        "Return geometry only for the supplied local_ids. Do not locate individual elements.",
        "Coordinates are integer xyxy values in normalized 0..1000 image space.",
        f"Blocks: {json.dumps(compact, ensure_ascii=False, sort_keys=True)}",
        'Output JSON only: {"coordinate_space":"normalized_1000","blocks":'
        '[{"local_id":"b0","bbox_1000":[x0,y0,x1,y1]}]}',
    ])


__all__ = [
    "APP_FOCUS_PROMPT",
    "INTERRUPTION_DISMISS_PROMPT",
    "STATEFUL_RISK_PROMPT",
    "build_return_path_prompt",
    "build_block_localization_prompt",
]
