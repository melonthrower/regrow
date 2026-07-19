"""Navigation and safety prompt catalog for visual traversal."""

import json

PAGE_IDENTITY_PROMPT = (
    "两张界面截图：A（候选已有页面）和 B（当前页面）。\n"
    "判断它们是不是【同一个可探索状态】。核心标准有两条,**满足任一即 same=false**：\n"
    "(1) B 相对 A 出现了一组【新的可点操作/入口】(新面板/菜单/对话框/抽屉/表单等)；\n"
    "(2) B 与 A 的【内容区主题】不同——**即使双方内容区都没什么可点控件**,只要内容区的"
    "标题/大图标/说明文字所指的【主题对象】变了(例:A=有线/VPN 网络设置, "
    "B=“Bluetooth Turned Off”蓝牙页),就是不同页 same=false。\n"
    "只忽略【数据/内容】差异,**不要忽略【主题】差异**。\n"
    "\n"
    "【判 same=true：只是同一页面的内容/数据变化，可点操作集合没变】\n"
    "**忽略数据/内容差异**：列表里项目的数量或内容、滚动到不同位置（同一列表/日程滚到"
    "不同月份）、已输入的文字、已设置的闹钟/提醒条数、时间、电量、开关的当前状态等动态"
    "信息都不算区别——这些情况下能点的控件还是原来那一套 → same=true。\n"
    "**也忽略下列纯瞬态/装饰差异（它们没有带来新的可点入口）**：\n"
    "- 动画中间帧（页面正在淡入/滑入/缩放，控件位置略有偏移或半透明）；\n"
    "- 工具提示 tooltip、气泡、Toast、加载圈/进度条、高亮选中态、光标闪烁、"
    "滚动条出现与否；\n"
    "- 软键盘/输入法弹出或收起（键盘本身不是 app 的功能入口）；\n"
    "- 仅仅是背景被压暗/蒙层、但上面【没有】出现任何新的可点选项。\n"
    "例：闹钟列表页有 1 个闹钟 vs 有 2 个闹钟 → same=true；\n"
    "例：同一日程页只是滚到了不同月份 → same=true；\n"
    "例：同一设置页 B 只是多了个 tooltip 或弹了软键盘 → same=true。\n"
    "**关键区分——滚动 vs 替换**：【滚动】是同一个列表/页面【续接】露出更多【同类】项"
    "(侧栏往下滚出更多设置项、长列表滚出更多同款行)，功能面没换 → same=true；"
    "【标签/子视图切换】是内容区被【替换】成【另一套不同功能】的控件 → same=false。"
    "判据看：新露出的东西是“同一面的更多同类项”(滚动,same) 还是“换了一套不同功能”"
    "(替换,different)。\n"
    "\n"
    "【判 same=false：出现了一个新的【交互浮层/面板】，露出了新的可点选项 → 这是一个"
    "需要单独探索的新状态】\n"
    "即使 B 的【背景和顶/底栏】和 A 完全一样，只要在页面之上叠出了一层带【新可点项】的"
    "界面，就算新状态（same=false）。典型如：\n"
    "- 侧滑导航抽屉 / 汉堡菜单展开的侧边栏（drawer / side panel，常从左/右滑入，"
    "里面是一串可点的导航项，例如 日/周/月视图切换、设置 Settings、帮助 等）；\n"
    "- 弹出的选项菜单 / 溢出菜单 / 长按菜单 / 下拉菜单（露出一组新的菜单项可点）；\n"
    "- 对话框 / 确认弹窗 / 选择器（日期、时间、颜色、单选列表等带新按钮/选项的弹窗）；\n"
    "- 底部弹层 bottom sheet（从底部滑起、带一组操作）；\n"
    "- 新建/编辑/撰写表单（例如点“+”后弹出的 新建事件/新建闹钟 编辑界面，"
    "有标题输入、时间、保存等新控件）。\n"
    "- **标签页(Tab)/对话框或页面内的【子视图切换】**：点顶部的 "
    "Details/Identity/IPv4/IPv6/Security 这类标签后，内容区被【整套替换】成【另一组"
    "功能控件】（Identity=Name/MAC/MTU；IPv4=DHCP/DNS/Routes；Security=802.1x）——"
    "每个标签是一个【独立功能面】，各有各的可设置功能，要分别探索，所以 same=false。"
    "**哪怕对话框外壳/标签栏/顶底栏完全一样、背景没变**，只要内容区被换成了【不同的一套"
    "功能】，就 same=false。\n"
    "例：日视图(A) vs 点开汉堡后“日视图上叠出导航抽屉、抽屉里有 日/周/月/设置”(B) "
    "→ same=false（抽屉里有新入口要探索）。\n"
    "例：日程列表(A) vs 点“+”后弹出的“新建事件编辑表单”(B) → same=false。\n"
    "\n"
    "【其余 same=false】标题不同，或可点操作集合实质不同（列表页 vs 详情页、"
    "网络设置页 vs 显示设置页）。\n"
    "\n"
    "判定口诀：抹掉纯数据/滚动/键盘/tooltip 后，问三件事——"
    "①“B 比 A 多出了一组新的可点入口吗？” ②“B 的内容区【主题/标题】和 A 一样吗？”"
    "③“B 的内容区是不是被【替换】成了【另一套不同功能】的控件(标签/子视图切换),"
    "而不是同一面滚动露出的更多同类项？”"
    "只要①多出来了、**或**②主题变了、**或**③内容区功能被替换了(哪怕外壳/标签栏一样)，"
    "就 same=false；三者都否(只是数据/滚动/键盘/tooltip)才 same=true。"
    "**切勿因为“两页可点功能都很少/看起来没变”就判 same——先比内容区主题对象。**\n"
    "只输出 JSON：{\"same\": true 或 false, \"reason\": \"一句话\"}"
)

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

def build_map_guided_identity_prompt(candidates, transition=None) -> str:
    """Build a single-frame identity prompt with durable text candidates."""
    lines = [
        "The single image is the current application frame.",
        "Registered candidates are listed below as text in priority order.",
        "Choose the candidate describing the same explorable application state, or NEW.",
        "Compare content topic, selected navigation, anchors, and functions.",
        "Ignore data values, time, animation, scroll position, and toggle values.",
        "A new interactive overlay or different content topic is NEW; do not force a match.",
    ]
    if transition:
        lines.append(
            f"Prior transition: source={transition.get('source_id', '')}; "
            f"clicked={transition.get('clicked_label', '')!r}.")
    for candidate in candidates:
        descriptor = candidate.get("descriptor") or {}
        lines.append(
            f"Candidate sid={candidate['sid']}; "
            f"title={descriptor.get('title') or '(unknown)'}; "
            f"selected_navigation={descriptor.get('selected_navigation') or []}; "
            f"content_anchors={descriptor.get('content_anchors') or []}; "
            f"functions={descriptor.get('functions') or []}")
    allowed = [str(item["sid"]) for item in candidates] + ["NEW"]
    lines.extend([
        f"Allowed choice values are exactly: {allowed}",
        'Output JSON only: {"choice":"<allowed value>","reason":"one concise sentence"}',
    ])
    return "\n".join(lines)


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


def build_block_identity_prompt(current_blocks, candidates, allowed_candidates) -> str:
    """Build one bounded batch visual block-alignment prompt."""
    return "\n".join([
        "Image 1 is an atlas of CURRENT anonymous blocks. Image 2 is an atlas of registered candidate blocks.",
        "For every current local_id choose one allowed stable concept id or NEW.",
        "SAME means the same persistent visually adjacent functional container/cohort.",
        "Allow selected/enabled state, badges, counts, time/dynamic values, theme, and partial overlay differences.",
        "Role labels are fallible hints: role-name drift alone is not NEW.",
        "Choose NEW for a visually/functionally different core cohort or container, an incompatible surface family, merely similar styling, or uncertainty.",
        "Never use identity_anchor as authority and never invent an id.",
        f"Current descriptors: {json.dumps(current_blocks, ensure_ascii=False, sort_keys=True)}",
        f"Candidate descriptors: {json.dumps(candidates, ensure_ascii=False, sort_keys=True)}",
        f"Allowed candidates by local id: {json.dumps(allowed_candidates, ensure_ascii=False, sort_keys=True)}",
        'Output JSON only: {"mappings":[{"local_id":"b0","choice":"r1|NEW","reason":"concise visual reason"}]}',
    ])


def build_page_identity_prompt(candidate_meta=None) -> str:
    """Return the exact page-identity prompt, optionally with known-node context."""
    if not candidate_meta or not candidate_meta.get("functions"):
        return PAGE_IDENTITY_PROMPT
    funcs = "、".join(str(f) for f in candidate_meta["functions"][:24])
    return (
        "【候选页面 A 的已知信息（来自之前对它的探索，是一个已登记节点）】\n"
        f"页名/标题：{candidate_meta.get('title') or '(未知)'}\n"
        f"它的功能指纹（可点功能项集合）：{funcs}\n"
        "判定时请以【功能集合是否一致】为首要依据：\n"
        "· B（当前页，图2）展示的可点功能若和 A 这组基本是同一套——哪怕 B 滚到了"
        "不同位置、数据不同、像素看着不一样——也算 same=true；\n"
        "· B 的功能若和 A 明显不是一套——哪怕 B 和 A 的顶/底栏、整体布局长得几乎"
        "一模一样——也算 same=false。\n"
        "· **例外/补充**：当 B 的内容区几乎【没有可点功能】(如某开关关闭态的空页)时,"
        "不要因为“功能都没了/看着都空”就判 same；此时改看**内容区主题**——B 的标题/"
        "大图标/说明文字所指对象若与 A 的功能主题不同(如 A 是网络设置、B 是"
        "“Bluetooth Turned Off”),仍判 same=false。\n"
        "（A 见图1，B 见图2。）\n\n"
    ) + PAGE_IDENTITY_PROMPT

__all__ = [
    "APP_FOCUS_PROMPT",
    "INTERRUPTION_DISMISS_PROMPT",
    "PAGE_IDENTITY_PROMPT",
    "STATEFUL_RISK_PROMPT",
    "build_page_identity_prompt",
    "build_map_guided_identity_prompt",
    "build_return_path_prompt",
    "build_block_localization_prompt",
    "build_block_identity_prompt",
]
