"""In-traversal VLM agent roles for a11y-free visual exploration.

These are NOT spawned sub-processes — they are VLM prompt-roles (one
``agent.predict_mm`` each) called inside the visual BFS loop, the same way the
collection pipeline uses action/reverse/verify roles. They upgrade the engine's
brittle heuristic decision points into semantic judgments:

* PageIdentityJudge  — "is this the SAME functional page as a candidate node,
  ignoring data/content (1 alarm vs 2 alarms, entered text, list length)?" so we
  stop splitting one functional page into many nodes. (用户核心难点)
* ExplorationMemory  — a semantic record of which button *functions* have been
  explored, in this page and ACROSS pages, so the same function is never
  re-clicked. (页面记录 agent)
* ExplorerAgent      — picks the next button to click from the unexplored set,
  skips not-worth ones (already-explored / unexplorable), and can call for a
  SEED action when a function is gated behind a prerequisite (create an alarm
  before its detail page exists). (探索决策 agent)

All prompts are Chinese to match the perception prompts (VLM = Qwen).
"""

from __future__ import annotations

import io
import json
import logging
import re
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)


def _img_arr(screenshot_bytes: bytes) -> np.ndarray:
    return np.array(Image.open(io.BytesIO(screenshot_bytes)).convert("RGB"))


def _parse_json(raw: str) -> Optional[Any]:
    """Tolerant JSON extraction (handles ```json fences and bare objects)."""
    if not raw:
        return None
    text = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.DOTALL)
    if m:
        text = m.group(1)
    else:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.DOTALL)
        if m:
            text = m.group(1)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def _norm_fn(name: str) -> str:
    """Normalise a button name into a semantic function key for dedup."""
    return re.sub(r"\s+", " ", (name or "").strip().lower())


# ── Page identity ─────────────────────────────────────────────────────────

_PAGE_IDENTITY_PROMPT = (
    "两张界面截图：A（候选已有页面）和 B（当前页面）。\n"
    "判断它们是不是【同一个可探索状态】——核心标准是：B 相对 A，是不是出现了一组"
    "【新的、可以点的操作/入口】。只看页面【能提供的可点功能集合】，不看数据内容。\n"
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
    "这些浮层即使盖在原页面上、背景仍可见，也都【提供了原页面没有的新可点操作】，"
    "所以必须当作新状态去探索 → same=false。\n"
    "例：日视图(A) vs 点开汉堡后“日视图上叠出导航抽屉、抽屉里有 日/周/月/设置”(B) "
    "→ same=false（抽屉里有新入口要探索）。\n"
    "例：日程列表(A) vs 点“+”后弹出的“新建事件编辑表单”(B) → same=false。\n"
    "\n"
    "【其余 same=false】标题不同，或可点操作集合实质不同（列表页 vs 详情页、"
    "网络设置页 vs 显示设置页）。\n"
    "\n"
    "判定口诀：把纯数据/滚动/键盘/tooltip 这类变化抹掉后，问“B 比 A 多出了一组可以点的"
    "新操作/新入口吗？”——多出来了就 same=false（新状态），没多就 same=true（同一页）。\n"
    "只输出 JSON：{\"same\": true 或 false, \"reason\": \"一句话\"}"
)


class PageIdentityJudge:
    """VLM judge for 'same functional page, different data'.

    Priority-4: a shared per-run cache (keyed by the ordered pHash pair) wraps the
    call so the identical (candidate, current) pair — fired up to 6x back-to-back
    during a single register, and again on every backtrack arrival check — costs
    one VLM call, not six.
    """

    def __init__(self, agent, cache=None):
        self.agent = agent
        self.cache = cache

    def _judge(self, candidate_bytes: bytes, current_bytes: bytes,
               cand_meta: Optional[Dict[str, Any]] = None) -> bool:
        if self.agent is None:
            return False
        prompt = _PAGE_IDENTITY_PROMPT
        if cand_meta and cand_meta.get("functions"):
            # FUNCTION CONTEXT: A is an already-explored node; give the judge its
            # known function set so it decides by FUNCTION, not pixels. Fixes the
            # two pixel-only failure modes: look-alike siblings (A/B share chrome
            # but list different functions -> different) and scroll/data splits
            # (A/B look different but list the same functions -> same).
            funcs = "、".join(str(f) for f in cand_meta["functions"][:24])
            prompt = (
                "【候选页面 A 的已知信息（来自之前对它的探索，是一个已登记节点）】\n"
                f"页名/标题：{cand_meta.get('title') or '(未知)'}\n"
                f"它的功能指纹（可点功能项集合）：{funcs}\n"
                "判定时请以【功能集合是否一致】为首要依据：\n"
                "· B（当前页，图2）展示的可点功能若和 A 这组基本是同一套——哪怕 B 滚到了"
                "不同位置、数据不同、像素看着不一样——也算 same=true；\n"
                "· B 的功能若和 A 明显不是一套——哪怕 B 和 A 的顶/底栏、整体布局长得几乎"
                "一模一样——也算 same=false。\n"
                "（A 见图1，B 见图2。）\n\n"
            ) + _PAGE_IDENTITY_PROMPT
        try:
            resp, *_ = self.agent.predict_mm(
                prompt, [_img_arr(candidate_bytes), _img_arr(current_bytes)])
        except Exception as e:
            logger.warning("page-identity judge failed: %s", e)
            return False
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("same", False))
            logger.info("page-identity: same=%s (%s)", verdict,
                        str(parsed.get("reason", ""))[:60])
            return verdict
        return False

    def same_page(self, candidate_bytes: bytes, current_bytes: bytes,
                  cand_meta: Optional[Dict[str, Any]] = None) -> bool:
        # The cache key is the (candidate, current) pHash pair; cand_meta is a pure
        # function of the candidate frame (its registered node), so the pair key
        # stays correct with the descriptor folded into the judged verdict.
        if self.cache is not None:
            return self.cache.get_same_page(
                candidate_bytes, current_bytes,
                lambda: self._judge(candidate_bytes, current_bytes, cand_meta))
        return self._judge(candidate_bytes, current_bytes, cand_meta)


# ── App-focus guard ───────────────────────────────────────────────────────

_APP_FOCUS_PROMPT = (
    "这是一张安卓手机截图。我正在遍历目标 app：【{app}】。\n"
    "判断当前画面是不是仍然停留在【这个目标 app 自己的界面】里。\n"
    "下面这些都算【离开了目标 app】（on_app=false）：\n"
    "- 安卓桌面/启动器主屏（一排排应用图标、搜索栏、底部 Dock）；\n"
    "- 最近任务/多任务切换界面；\n"
    "- 通知栏下拉、快捷设置面板、电源菜单（关机/重启）；\n"
    "- 应用崩溃/无响应弹窗（“XX 已停止运行/没有响应”）；\n"
    "- 另一个完全不同的 app（如电话、短信、相机、Play 商店）；\n"
    "- **安卓系统级权限请求弹窗**：由系统弹出、询问是否允许访问 位置/相机/麦克风/"
    "通讯录/存储/通知/电话 等的对话框（常见按钮“仅在使用应用时允许/允许/拒绝/"
    "Only this time / While using the app / Allow / Deny / Don't allow”），它属于"
    "系统而不是目标 app 自身的功能页 → on_app=false（应当关闭/返回，不要登记为节点）。"
    "**注意：哪怕目标 app 的页面就在这个权限弹窗背后隐约可见，只要画面里出现了这种"
    "系统权限/同意弹窗（典型特征：居中小卡片 + Allow/Deny/While using the app/Dismiss"
    " 之类按钮 + 一两句说明文字），就一律判 on_app=false**——因为这一帧被系统浮层污染了，"
    "不能当作干净的功能页登记；引擎会先把它关掉再重新观察底层页面；\n"
    "- **Google / GMS 账户登录或同意屏**：登录 Google 账号、选择账号、Google 服务条款/"
    "隐私同意、“使用 Google 登录 / Sign in with Google / Add account / Google Play 服务”"
    "等谷歌账户体系界面 → on_app=false。\n"
    "**例外（仍算在 app 内 on_app=true）**：目标 app【自己】的子页面、设置页，以及"
    "由 app 自身绘制的对话框/底部弹层（它的内容和按钮是这个 app 的功能，不是上面那些"
    "系统/谷歌账户屏）。\n"
    "纯黑屏/加载中无法判断时给 on_app=false。\n"
    "只输出 JSON：{{\"on_app\": true 或 false, \"reason\": \"一句话\"}}"
)


class AppFocusGuard:
    """VLM guard: 'are we still inside the target app?'.

    The engine calls this after each observation. If the screen has left the
    target app (launcher/home, recents, power menu, a crash dialog, or a
    DIFFERENT app), the engine relaunches the target app instead of recording
    the off-app screen as a graph node — exactly the off-app junk the a11y
    traversal produced. App-internal sub-pages/dialogs stay on_app=true.

    Fails OPEN (assumes on-app) on any VLM error so a flaky judge never blocks
    legitimate exploration.
    """

    def __init__(self, agent, app_name: str, cache=None):
        self.agent = agent
        self.app_name = app_name or "(目标应用)"
        self.cache = cache

    def _judge(self, screenshot_bytes: bytes) -> bool:
        if self.agent is None:
            return True
        try:
            resp, *_ = self.agent.predict_mm(
                _APP_FOCUS_PROMPT.format(app=self.app_name),
                [_img_arr(screenshot_bytes)])
        except Exception as e:
            logger.warning("app-focus guard failed: %s", e)
            return True  # fail open
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("on_app", True))
            if not verdict:
                logger.info("app-focus: OFF-APP (%s)",
                            str(parsed.get("reason", ""))[:60])
            return verdict
        return True  # unparseable -> fail open

    def on_app(self, screenshot_bytes: bytes) -> bool:
        # Priority-4: cache by frame pHash. on_app fired on EVERY observation incl.
        # every scroll swipe (~296 calls/run); identical frames are the same
        # screen so a content-addressed verdict is exact, not approximate.
        if self.cache is not None:
            return self.cache.get_on_app(
                screenshot_bytes, lambda: self._judge(screenshot_bytes))
        return self._judge(screenshot_bytes)


# ── Exploration memory (semantic, cross-page) ─────────────────────────────

class ExplorationMemory:
    """Records explored button *functions* across the whole traversal.

    Keyed by semantic function name (normalised), not pixel/coords, so a button
    whose function was already explored — on THIS page or any OTHER page — is not
    clicked again. Navigation functions that genuinely repeat across pages (a
    shared 'Settings' gear, a 'Back' arrow) are deduped globally; the engine
    still keeps per-node visited uids for the appearance-level check.
    """

    def __init__(self):
        self._explored_fn: set[str] = set()       # function name -> explored
        self._explored_fn_per_state: Dict[str, set] = {}

    def mark_explored(self, state_id: str, name: str, *,
                      global_scope: bool = True) -> None:
        """Record ``name`` as explored. Always recorded per-state; only added to
        the GLOBAL cross-page set when ``global_scope`` is True. The engine passes
        ``global_scope=True`` only for genuine cross-page chrome controls
        (Back/Home/Close) and ``False`` for ordinary list rows, so a row on page A
        never prunes a same-named row on page B (root cause #3)."""
        fn = _norm_fn(name)
        if not fn:
            return
        if global_scope:
            self._explored_fn.add(fn)
        self._explored_fn_per_state.setdefault(state_id, set()).add(fn)

    def is_explored(self, name: str) -> bool:
        """True iff ``name``'s function was explored GLOBALLY (cross-page chrome)."""
        fn = _norm_fn(name)
        return bool(fn) and fn in self._explored_fn

    def is_explored_in_state(self, state_id: str, name: str) -> bool:
        """True iff ``name`` was already explored ON THIS state (per-page dedup)."""
        fn = _norm_fn(name)
        if not fn:
            return False
        return fn in self._explored_fn_per_state.get(state_id, set())

    def explored_names(self) -> List[str]:
        return sorted(self._explored_fn)


# ── Explorer decision agent ───────────────────────────────────────────────

_EXPLORER_PROMPT = (
    "你在对一个应用做【功能页面遍历】，目标是发现这个 app 的**全部功能页面**，"
    "不重复、不遗漏。\n"
    "当前页面截图见图。下面是本页【尚未探索】的候选可点元素（已过滤掉绝对危险项）。"
    "每条带一个【优先级】数字：0=很可能进新页(导航) ，1=未知，2/3=多半是页内操作或纯展示文字，"
    "但**仍可能是真功能入口**，需要你看截图判断：\n"
    "{candidates}\n\n"
    "【已经探索过的功能】（本页或其他页面都算，别再点同义的）：\n{explored}\n\n"
    "请决定下一步，只输出 JSON：\n"
    "{{\n"
    '  "action": "click" 或 "seed" 或 "done",\n'
    '  "button_id": <要点的元素编号, action=click 时必填>,\n'
    '  "seed_button_id": <要先做的前置操作元素编号, action=seed 时必填>,\n'
    '  "unexplored": [<若返回 done，仍肉眼可见、尚未探索的真功能入口编号列表，没有则空[]>],\n'
    '  "reason": "一句话"\n'
    "}}\n"
    "规则：\n"
    "- **先点优先级 0/1 的导航类元素**（可能打开新功能页面/二级页）。\n"
    "- **只有当 0/1 都点完了，再考虑 2/3 的低优先项**：看截图判断它是不是其实会打开"
    "新页面/对话框/模式（例如设置里很多看似纯文字的行，点进去其实是子页）；若看着确实只是"
    "静态标题/说明/状态指示、点了不会有新界面，就别点。\n"
    "- 跳过：与【已探索功能】同义的、确认只是纯页内取值/静态展示、看起来无法进入的。\n"
    "- **危险确认按钮的处理**：点一个元素若是【打开】一个子页/确认对话框（如“重置选项 / "
    "抹掉全部数据 / 删除账号 / 恢复出厂”入口），可以点进去探索那个页面以登记它；"
    "**但绝对不要点该子页/对话框里那个会【立刻不可逆执行】的最终确认按钮**"
    "（“确定重置 / 全部删除 / 抹掉 / Erase / Delete / Reset / 确认卸载”等真正落地的按钮）。"
    "判断标准：这一下点下去是【打开一个还能取消的页面/弹窗】(可以点)，还是【现在就不可逆地执行】"
    "(不要点)。\n"
    "- **系统状态栏/导航栏永远不是 app 功能入口**：屏幕【最顶部细长条】里的系统指示"
    "（时间/时钟如“2:13”、电量百分比如“100%”、AM/PM、信号、Wi-Fi、蓝牙、闹钟、勿扰等"
    "系统小图标）和屏幕【最底部】的手势横条/返回·主页·多任务导航键，都是安卓系统 UI，"
    "不属于这个 app，点了不会进入任何功能页（多半原地不动产生自环）。**永远不要点这类"
    "元素，也不要把它们列进 unexplored**。识别要点：它们位于截图最顶/最底的系统条里、"
    "内容是纯时间/纯电量/单个系统状态图标，而不是 app 的功能行。\n"
    "- **纯装饰/静态元素不要点**：分隔线、区块小标题(section header)、说明文字、纯图标"
    "装饰、状态徽标等——只是展示、点了不会有新界面的，跳过且不列进 unexplored。\n"
    "- **软键盘/输入法按键永远不是 app 功能入口**：表情/GIF/语音输入/?123/符号/键盘切换/"
    "回车/空格 等输入法按键不要点；若候选里只剩这些（和已探索项、纯展示项），就返回 done。\n"
    "- **数据录入表单整体只算【一个】功能页，不要逐字段探索**：当截图是一个【新建/编辑表单】"
    "（如 新建联系人/新建事件/编辑资料：一排排文本输入框 + 它们的取值下拉，例如 "
    "姓/名/公司/电话/邮箱/网址/备注 等输入框，以及 电话类型 Mobile/Home/Work、生日/纪念日 日期、"
    "关系 Assistant/Manager 这类【取值选择下拉/标签下拉】，还有 添加照片/更多字段/More fields）——"
    "这些【输入框、取值下拉、标签下拉、更多字段】都是【填表的数据录入控件】，点它们只是"
    "填值/选值，不会进入新的功能页面，**一律不要点、不要当作候选探索**（表单本身存在=已经登记了"
    "这个功能）。表单里【唯一可能值得点】的是会【离开表单去到不同功能页】的真导航按钮"
    "（如右上角 溢出菜单 ⋮ 打开的是另一组设置项）；而 保存 Save、关闭 ✕、返回 这些只是"
    "提交/退出表单，不是新功能页，也别当探索目标（由回溯处理）。若本页是这样的表单、且没有"
    "通向不同功能页的真导航入口了，就返回 done。\n"
    "- **前置依赖(seed)**：若某个功能页需要先创建数据才会出现"
    "（例：要进闹钟详情，得先点“+”创建一个闹钟；空列表需先添加一项），"
    "且当前正缺这个前置，就用 action=seed 指出要先点哪个【创建/添加】按钮。\n"
    "- **done 的判定靠你看截图**：当你认为本页没有可探索的新功能入口了，返回 done，"
    "并在 unexplored 里**老实列出你在截图上仍看到、确实还没探索过的真功能入口编号**（如果有的话）。"
    "只要 unexplored 非空，就说明其实还没探完——引擎会据此继续。"
    "若截图上真的没有未探索的功能入口了，unexplored 给 []。"
)


class ExplorerAgent:
    """VLM decision: which unexplored button to click next (or seed, or done)."""

    def __init__(self, agent, memory: ExplorationMemory):
        self.agent = agent
        self.memory = memory

    def decide(self, screenshot_bytes: bytes,
               candidates: List["Any"]) -> Dict[str, Any]:
        """candidates: VisualElement list (unvisited, non-dangerous).

        Returns {"action": click|seed|done, "button": elem|None,
                 "seed": elem|None, "reason": str, "unexplored": [elem,..]}.
        ``unexplored`` is the VLM-produced list of genuinely-unexplored functional
        entries it still sees on a 'done' (priority-2: replaces the engine's
        ``_is_navigation`` whitelist override — the engine only overrides 'done'
        if THIS list is non-empty). Falls back to the first candidate on any VLM
        failure so BFS never stalls.
        """
        fallback = {"action": "click",
                    "button": candidates[0] if candidates else None,
                    "seed": None, "reason": "fallback: first candidate",
                    "unexplored": []}
        if self.agent is None or not candidates:
            return fallback
        # Show candidates lowest-priority-number first so the VLM sees the
        # likely-navigation rows at the top and the display/shallow rows last
        # (priority-1 ORDER hint; not a keep/drop signal).
        ordered = sorted(candidates, key=lambda e: getattr(e, "priority", 1))
        # CRITICAL binding fix: key the prompt numbers off a FRESH per-call index
        # (``pid``), NOT ``elem.id``. ``elem.id`` is only unique within ONE
        # perception frame; after the engine's scroll-aggregate concatenates the
        # top frame with each re-perceived scrolled frame, several elements share
        # the same ``id`` (observed on the contacts home: ids 2/5/11 each appear
        # twice). A ``{e.id: e}`` map then COLLIDES — a later element clobbers an
        # earlier one — so the VLM picks "the row labelled N in the prompt" but the
        # engine resolves N to a DIFFERENT element and clicks ITS center → a real
        # mis-click (Highlights→FAB). Numbering the prompt with a collision-free
        # local index and resolving the VLM's choice through the SAME index keeps
        # {shown number} ↔ {element record / its center} a single consistent unit.
        by_id = {pid: e for pid, e in enumerate(ordered)}
        cand_lines = "\n".join(
            f"  [{pid}] {e.name or '(无名)'}  优先级={getattr(e, 'priority', 1)} "
            f"类别={e.category or '?'}"
            for pid, e in enumerate(ordered))
        explored = self.memory.explored_names()
        explored_str = ", ".join(explored[:40]) if explored else "（暂无）"
        prompt = _EXPLORER_PROMPT.format(
            candidates=cand_lines, explored=explored_str)
        try:
            resp, *_ = self.agent.predict_mm(prompt, [_img_arr(screenshot_bytes)])
        except Exception as e:
            logger.warning("explorer agent failed: %s", e)
            return fallback
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return fallback
        action = str(parsed.get("action", "click")).strip().lower()
        reason = str(parsed.get("reason", ""))[:80]
        # Resolve the VLM-listed still-unexplored functional entries to elements
        # (priority-2 anti-premature-done signal). Tolerant of ints or strings.
        unexplored: List[Any] = []
        raw_unx = parsed.get("unexplored")
        if isinstance(raw_unx, list):
            for v in raw_unx:
                try:
                    e = by_id.get(int(v))
                except (TypeError, ValueError):
                    e = None
                if e is not None:
                    unexplored.append(e)
        if action == "done":
            logger.info("explorer: page done (%s); %d still-unexplored listed",
                        reason, len(unexplored))
            return {"action": "done", "button": None, "seed": None,
                    "reason": reason, "unexplored": unexplored}
        if action == "seed":
            seed = by_id.get(parsed.get("seed_button_id"))
            if seed is not None:
                logger.info("explorer: SEED '%s' first (%s)", seed.name, reason)
                return {"action": "seed", "button": None, "seed": seed,
                        "reason": reason, "unexplored": unexplored}
        btn = by_id.get(parsed.get("button_id"))
        if btn is None:
            return fallback
        logger.info("explorer: click '%s' (%s)", btn.name, reason)
        return {"action": "click", "button": btn, "seed": None,
                "reason": reason, "unexplored": unexplored}
