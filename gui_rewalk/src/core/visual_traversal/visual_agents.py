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

import datetime as _dt
import io
import json
import logging
import os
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


class PageIdentityJudge:
    """VLM judge for 'same functional page, different data'.

    Priority-4: a shared per-run cache (keyed by the ordered pHash pair) wraps the
    call so the identical (candidate, current) pair — fired up to 6x back-to-back
    during a single register, and again on every backtrack arrival check — costs
    one VLM call, not six.
    """

    def __init__(self, agent, cache=None, ledger=None):
        self.agent = agent
        self.cache = cache
        self.ledger = ledger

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
                "· **例外/补充**：当 B 的内容区几乎【没有可点功能】(如某开关关闭态的空页)时,"
                "不要因为“功能都没了/看着都空”就判 same；此时改看**内容区主题**——B 的标题/"
                "大图标/说明文字所指对象若与 A 的功能主题不同(如 A 是网络设置、B 是"
                "“Bluetooth Turned Off”),仍判 same=false。\n"
                "（A 见图1，B 见图2。）\n\n"
            ) + _PAGE_IDENTITY_PROMPT
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "page_identity", prompt,
                [_img_arr(candidate_bytes), _img_arr(current_bytes)], self.ledger)
        except Exception as e:
            logger.warning("page-identity judge failed: %s", e)
            return False
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("same", False))
            # [agent transcript] expose the last verdict + reason so the engine can
            # record WHY a frame was merged / split into the debug transcript.
            self.last_verdict = verdict
            self.last_reason = str(parsed.get("reason", ""))[:200]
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

# 通用 app-focus：只问"是否还在目标应用内",**不描述任何系统类型**(安卓/Linux)。系统是
# 固定的(一个 VM 一个系统、不会中途变)、跟"在不在 app 内"无关;之前分两套 + is_touch 选择,
# docker 桌面被 is_touch 判成 True → 套了安卓版"这是安卓手机截图"→ VLM 顺着把 Ubuntu 桌面
# 说成"安卓桌面"→ 误 OFF-APP。一套通用 prompt 通吃桌面/移动,不给 VLM 错的系统前提。
_APP_FOCUS_PROMPT = (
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

    def __init__(self, agent, app_name: str, cache=None, is_touch: bool = True,
                 ledger=None):
        self.agent = agent
        self.app_name = app_name or "(目标应用)"
        self.cache = cache
        self.is_touch = is_touch
        self.ledger = ledger
        self.last_kind = "unknown"
        self.last_reason = ""

    @staticmethod
    def _normalize_kind(kind: str, reason: str, on_app: bool) -> str:
        if on_app:
            return "on_app"
        value = str(kind or "").strip().lower()
        allowed = {
            "target_missing", "crash_dialog", "external_app",
            "system_overlay", "unknown",
        }
        if value in allowed:
            return value
        # Compatibility for models that omit the new field but explain the
        # verdict correctly in ``reason``.
        text = str(reason or "").lower()
        if any(token in text for token in (
                "chrome", "browser", "浏览器", "文件管理器", "终端",
                "another app", "different app")):
            return "external_app"
        if any(token in text for token in (
                "崩溃", "无响应", "crash", "stopped responding")):
            return "crash_dialog"
        if any(token in text for token in (
                "权限", "允许", "permission", "allow", "deny", "账户弹窗")):
            return "system_overlay"
        if any(token in text for token in (
                "桌面", "主屏", "壁纸", "启动器", "无任何应用窗口",
                "no application window", "desktop", "home screen")):
            return "target_missing"
        return "unknown"

    def _judge(self, screenshot_bytes: bytes):
        if self.agent is None:
            return True, "on_app", "no agent"
        prompt = _APP_FOCUS_PROMPT  # 一套通用, 不分平台/系统(不给 VLM 错的系统前提)
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "app_focus", prompt.format(app=self.app_name),
                [_img_arr(screenshot_bytes)], self.ledger)
        except Exception as e:
            logger.warning("app-focus guard failed: %s", e)
            return True, "on_app", "vlm error"  # fail open
        parsed = _parse_json(resp)
        if isinstance(parsed, dict):
            verdict = bool(parsed.get("on_app", True))
            reason = str(parsed.get("reason", ""))[:120]
            kind = self._normalize_kind(parsed.get("kind", ""), reason, verdict)
            if not verdict:
                logger.info("app-focus: OFF-APP kind=%s (%s)", kind, reason[:60])
            return verdict, kind, reason
        return True, "on_app", "unparseable"  # fail open

    def on_app(self, screenshot_bytes: bytes) -> bool:
        # Priority-4: cache by frame pHash. on_app fired on EVERY observation incl.
        # every scroll swipe (~296 calls/run); identical frames are the same
        # screen so a content-addressed verdict is exact, not approximate.
        result = (self.cache.get_on_app(
            screenshot_bytes, lambda: self._judge(screenshot_bytes))
                  if self.cache is not None else self._judge(screenshot_bytes))
        if isinstance(result, tuple) and len(result) == 3:
            verdict, kind, reason = result
            self.last_kind = str(kind or "unknown")
            self.last_reason = str(reason or "")
            return bool(verdict)
        # Compatibility with a cache populated by a historical boolean caller.
        verdict = bool(result)
        self.last_kind = "on_app" if verdict else "unknown"
        self.last_reason = "cached boolean verdict"
        return verdict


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
    '  "action": "click" 或 "done",\n'
    '  "button_id": <要点的元素编号, action=click 时必填>,\n'
    '  "unexplored": [<若返回 done，仍肉眼可见、尚未探索的真功能入口编号列表，没有则空[]>],\n'
    '  "reason": "一句话"\n'
    "}}\n"
    "规则：\n"
    "- **不要点【代表当前页、点了不会引起页面变化】的元素**（如已高亮/选中态的当前页导航项、"
    "当前所在 tab）——点它是原地空转、白费一步；这类项留给【其他页面】去点即可（届时才是真实跳转）。\n"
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
    "- **创建/添加入口也是普通功能入口**：若空列表里有 +、创建、添加等按钮，"
    "直接用 action=click 探索它。不要提前规划‘先创建某对象再进入详情’之类的领域分支；"
    "后续新页面和新控件由覆盖账本自然继续发现。\n"
    "- **功能集合状态开关必须探索**：候选里若带 effect_scope=function_set、"
    "reversible=true、risk=none，它不是普通改值，而是会显示/隐藏/启用其他功能的安全开关。"
    "优先点击它；进入新状态后先探索新出现的内容区功能，再按引擎给出的同 state_key 逆向候选"
    "恢复原状态。data_only、风险/权限/登录开关仍不要点。\n"
    "- **done 的判定靠你看截图**：当你认为本页没有可探索的新功能入口了，返回 done，"
    "并在 unexplored 里**老实列出你在截图上仍看到、确实还没探索过的真功能入口编号**（如果有的话）。"
    "只要 unexplored 非空，就说明其实还没探完——引擎会据此继续。"
    "若截图上真的没有未探索的功能入口了，unexplored 给 []。"
)


class ExplorerAgent:
    """VLM ordering hint for the next ledger candidate (or a done opinion)."""

    def __init__(self, agent, memory: ExplorationMemory, ledger=None):
        self.agent = agent
        self.memory = memory
        self.ledger = ledger

    def decide(self, screenshot_bytes: bytes,
               candidates: List["Any"]) -> Dict[str, Any]:
        """candidates: VisualElement list (unvisited, non-dangerous).

        Returns {"action": click|done, "button": elem|None,
                 "seed": None, "reason": str, "unexplored": [elem,..]}.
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
            f"类别={e.category or '?'} selected={bool(getattr(e, 'selected', False))} "
            f"back={bool(getattr(e, 'back', False))} "
            f"stateful={bool(getattr(e, 'stateful', False))} "
            f"state_key={getattr(e, 'state_key', '') or '-'} "
            f"state_value={getattr(e, 'state_value', '') or '-'} "
            f"effect_scope={getattr(e, 'effect_scope', '') or '-'} "
            f"reversible={getattr(e, 'reversible', None)} "
            f"risk={getattr(e, 'risk', '') or '-'}"
            for pid, e in enumerate(ordered))
        explored = self.memory.explored_names()
        explored_str = ", ".join(explored[:40]) if explored else "（暂无）"
        prompt = _EXPLORER_PROMPT.format(
            candidates=cand_lines, explored=explored_str)
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "explorer", prompt, [_img_arr(screenshot_bytes)],
                self.ledger)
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
        # Old cached responses may still say ``seed``.  Treat the referenced
        # control as an ordinary click: traversal no longer owns a domain-level
        # prerequisite planner or collapses its intermediate screens.
        if action == "seed":
            btn = by_id.get(parsed.get("seed_button_id"))
            if btn is not None:
                logger.info("explorer legacy seed -> ordinary click '%s' (%s)",
                            btn.name, reason)
                return {"action": "click", "button": btn, "seed": None,
                        "reason": reason, "unexplored": unexplored}
        btn = by_id.get(parsed.get("button_id"))
        if btn is None:
            return fallback
        logger.info("explorer: click '%s' (%s)", btn.name, reason)
        return {"action": "click", "button": btn, "seed": None,
                "reason": reason, "unexplored": unexplored}


# ── Interruption dismisser (exception-handling agent) ──────────────────────

# 两层设计(用户 2026-07-05):判断层 = grounding agent 出 is_interruption;处置层 =
# 本 agent。VLM 看截图自己决定点哪个能关掉浮层/让应用回到正常界面 —— **不用硬编码
# 关闭词表**(换语言/非标准键"稍后"/需先拒绝 cookie 就失效),所以能应付多步、非标准、
# "该拒绝而非接受"的弹窗。引擎点掉后重新观察、再判 is_interruption,有界循环到回正常。
_DISMISS_PROMPT = (
    "当前画面弹出了一个【打断浏览的浮层】——不是应用的功能页,而是首次启动向导/欢迎页、"
    "cookie 同意、更新提示、评分/订阅请求、通知或权限请求、促销广告之类,挡住了正常界面。\n"
    "你的目标:选一个【最能关掉它、让应用回到正常界面】的元素点一下。\n"
    "画面上探测到的可点元素(编号 + 名字 + 类别):\n{candidates}\n\n"
    "决策要点:\n"
    "- **优先**点能【彻底关掉 / 跳过 / 拒绝】这个浮层的:关闭 ✕、跳过 Skip、以后再说 "
    "Later / Not now、不用了 / 不同意 No thanks / Deny、稍后、取消,或明确的 完成 / "
    "开始使用 / 知道了 Got it / 继续(**仅当**点它是进入正常应用、而不是进入引导的下一步);\n"
    "- **不要**点会【深入这个浮层 / 开始注册登录 / 接受订阅付费 / 授予权限 / 跳到外部网页】"
    "的按钮 —— 那会离开应用或陷进流程;\n"
    "- 若这个浮层是【多步】的(先 cookie 再欢迎页),这次只要关掉当前这一层就好,引擎会再来;\n"
    "- 若你判断当前其实【已经是正常应用界面、没有打断浮层】了,返回 done。\n"
    "只输出 JSON:{{\"action\": \"click\" 或 \"done\", "
    "\"button_id\": <要点的元素编号, action=click 时必填>, \"reason\": \"一句话\"}}"
)


class InterruptionDismisser:
    """VLM decision: which control closes the current interruption popup.

    Second half of the two-layer popup handling (用户 2026-07-05). The grounding
    perception agent flags ``is_interruption`` on a frame; when set, THIS agent
    looks at that frame and picks the control that dismisses the popup / returns
    the app to a normal page. NO hard-coded close-word list — the VLM decides, so
    non-standard keys (only "稍后"), multi-step popups, and "decline-don't-accept"
    (cookie/subscription) cases are handled. The engine clicks the chosen control,
    re-observes, and re-checks ``is_interruption`` in a bounded loop until the
    popup is gone (``_dismiss_interruptions``). Fails to ``done`` on any error so a
    flaky judge never blocks exploration.
    """

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger

    def decide(self, screenshot_bytes: bytes,
               candidates: List["Any"]) -> Dict[str, Any]:
        """candidates: VisualElement list on the current (popup) frame.

        Returns {"action": "click"|"done", "button": elem|None, "reason": str}.
        ``done`` means "no dismiss control chosen / already normal" — the engine
        then stops the dismiss loop and proceeds."""
        done = {"action": "done", "button": None, "reason": "no-op"}
        if self.agent is None or not candidates:
            return done
        by_id = {pid: e for pid, e in enumerate(candidates)}
        cand_lines = "\n".join(
            f"  [{pid}] {e.name or '(无名)'}  类别={getattr(e, 'category', '?') or '?'}"
            for pid, e in enumerate(candidates))
        prompt = _DISMISS_PROMPT.format(candidates=cand_lines)
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "interruption_dismisser", prompt,
                [_img_arr(screenshot_bytes)], self.ledger)
        except Exception as e:
            logger.warning("interruption-dismisser failed: %s", e)
            return done
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return done
        reason = str(parsed.get("reason", ""))[:80]
        if str(parsed.get("action", "done")).strip().lower() == "click":
            btn = by_id.get(parsed.get("button_id"))
            if btn is not None:
                logger.info("dismiss: click '%s' (%s)", btn.name, reason)
                return {"action": "click", "button": btn, "reason": reason}
        logger.info("dismiss: done (%s)", reason)
        return {"action": "done", "button": None, "reason": reason}


# ── Annotation reviewer (QA over grounding's boxes) ────────────────────────

# 用户 2026-07-06: grounding 每帧标注后,本 agent 站在**人类视角**质检 —— 覆盖 grounding
# 的三类错误(错标 / 漏标 / 重复标)。通用 prompt,不写死"什么算异常",让 VLM 像质检员
# 一样看这批框对不对。引擎消费:去重复框、日志暴露漏标/错标(供分析),重复严重可作
# "该停止滚动"的语义信号(补 moved-termination 的像素信号)。
_REVIEW_PROMPT = (
    "这是一张 GUI 截图,上面用**编号方框**标出了自动检测到的可交互元素。请你当一个"
    "**人工标注质检员**,像人一样对照截图看这批框,只挑出**明显**的问题:\n"
    "1) **框错/框偏(wrong)**:某个编号框没框住一个真实、有意义的控件 —— 框到了空白/"
    "壁纸/背景/大段留白,或只框了半个控件、框歪了,或名字明显不对;\n"
    "2) **漏标(missing)**:截图上有**明显该标却没标**的可交互控件 —— 按钮/开关/输入框/"
    "标签页,尤其是**段落或行旁边的小 +/−/齿轮/箭头按钮**;给出它大概的名字和位置;\n"
    "3) **重复标(duplicate)**:**同一个控件**被多个编号框重复标了(几乎重叠、指同一个东西)。\n"
    "只报**明显**的,拿不准就别报。只输出 JSON:\n"
    "{\"wrong\":[编号,...], \"missing\":[{\"name\":\"..\",\"where\":\"大致位置\"},...], "
    "\"duplicate\":[[编号,编号,...],...]}"
)


# [2026-07-08 用户] 合并质检:区块检测 + 按钮检测【一次调用】,跑在区块分割后、节点命名前。
# 除了原三类框错误,再让质检员核对【区块分割】——尤其"明明有右侧详情面板却没被分出来"
# (稀疏 content 面板被 <2 名门槛丢弃 / segVLM 抖动漏切),这是同页分裂→hard-reset 的根因。
# regions 文本给出当前分割(role + 备注 + 成员前几项),VLM 对照截图判分割对不对。
_REVIEW_WITH_REGIONS_PROMPT = (
    "这是一张桌面 GUI 截图,上面用**编号方框**标出了自动检测到的可交互元素。"
    "我已把窗口初步划成若干**功能区块(region)**,列在下面:\n"
    "{regions}\n\n"
    "请当一个**人工标注质检员**,像人一样对照截图,分两部分检查,只报**明显**的问题:\n"
    "【A. 元素框】\n"
    "1) **框错/框偏(wrong)**:编号框没框住真实控件——框到空白/壁纸/背景/大段留白,"
    "或只框半个、框歪、名字明显不对;\n"
    "2) **漏标(missing)**:截图上明显该标却没标的控件(按钮/开关/输入框/标签页,尤其"
    "行旁的小 +/−/齿轮/箭头);给大概名字和位置;\n"
    "3) **重复标(duplicate)**:同一控件被多个编号框重复标(几乎重叠)。\n"
    "【B. 区块分割】对照上面的区块列表看划分对不对:\n"
    "4) **漏了区块(region_missing)**:截图里有明显的功能面板**没出现在**上面列表里 —— "
    "**最常见: 右侧的详情/内容面板(content)明明有内容却没被分出来**;给 role(如 content/"
    "nav_sidebar)和大致位置;\n"
    "5) **该拆(region_split)**:某个框把**两个本应分开**的面板并成了一个;给它的 role;\n"
    "6) **该并(region_merge)**:两个框其实是**同一个**面板被切成两半;给这两个 role。\n"
    "只报**明显**的,拿不准就别报。只输出 JSON,无解释:\n"
    "{{\"wrong\":[编号,...], \"missing\":[{{\"name\":\"..\",\"where\":\"..\"}},...], "
    "\"duplicate\":[[编号,...],...], "
    "\"region_missing\":[{{\"role\":\"content\",\"where\":\"..\"}},...], "
    "\"region_split\":[\"role\",...], \"region_merge\":[[\"role\",\"role\"],...]}}"
)


class AnnotationReviewer:
    """VLM QA over grounding's annotations: catches wrong / missing / duplicate
    boxes like a human proof-reader (用户 2026-07-06). Called after grounding on a
    NORMAL frame (post-dispatch, so it never wastes a call on an off-app / overlay
    frame). General prompt — the VLM judges 'do these boxes look right', code does
    NOT hard-code 'what is abnormal'. Fails to 'no issues' on any error so it never
    blocks exploration; the engine consumes the result (dedup / log / stop-scroll)."""

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger

    def review(self, som_image, elements) -> Dict[str, Any]:
        """som_image: SoM-labeled frame (np array, numbered boxes matching element
        ids). Returns {"wrong":[id,..], "missing":[{name,where},..],
        "duplicate":[[id,..],..], "ok": bool}. Empty/ok on any error."""
        empty = {"wrong": [], "missing": [], "duplicate": [], "ok": True}
        if self.agent is None or som_image is None or not elements:
            return empty
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "annotation_review", _REVIEW_PROMPT,
                [np.asarray(som_image)], self.ledger)
        except Exception as e:
            logger.warning("annotation reviewer failed: %s", e)
            return empty
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return empty
        wrong = [v for v in (parsed.get("wrong") or []) if isinstance(v, int)]
        missing = [m for m in (parsed.get("missing") or []) if isinstance(m, dict)]
        dup = [g for g in (parsed.get("duplicate") or []) if isinstance(g, list)]
        ok = not (wrong or missing or dup)
        if not ok:
            logger.info("review: %d wrong, %d missing, %d duplicate-group(s)",
                        len(wrong), len(missing), len(dup))
        return {"wrong": wrong, "missing": missing, "duplicate": dup, "ok": ok}

    def review_with_regions(self, som_image, elements, regions) -> Dict[str, Any]:
        """[2026-07-08 用户] 合并质检:一次 VLM 调用同时核 元素框(wrong/missing/duplicate)
        + 区块分割(region_missing/region_split/region_merge)。跑在区块分割后、命名前,
        让质检员能在身份 mint 前指出"漏了 content 面板"这类分裂根因。
        regions: [{role, note, names:[..]}] 当前分割的文本描述。
        返回在 review() 基础上多 region_missing / region_split / region_merge 三键。"""
        empty = {"wrong": [], "missing": [], "duplicate": [], "ok": True,
                 "region_missing": [], "region_split": [], "region_merge": []}
        if self.agent is None or som_image is None or not elements:
            return empty
        # 区块列表文本化(role + 备注 + 成员前3),VLM 对照截图判分割
        if regions:
            lines = []
            for r in regions:
                nm = "、".join((r.get("names") or [])[:3])
                lines.append(f"  - {r.get('role','?')}: {r.get('note','') or ''}"
                             + (f" (含 {nm}…)" if nm else ""))
            regions_txt = "\n".join(lines)
        else:
            regions_txt = "  (未能划出任何区块)"
        prompt = _REVIEW_WITH_REGIONS_PROMPT.format(regions=regions_txt)
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "merged_review", prompt,
                [np.asarray(som_image)], self.ledger)
        except Exception as e:
            logger.warning("merged reviewer failed: %s", e)
            return empty
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return empty
        wrong = [v for v in (parsed.get("wrong") or []) if isinstance(v, int)]
        missing = [m for m in (parsed.get("missing") or []) if isinstance(m, dict)]
        dup = [g for g in (parsed.get("duplicate") or []) if isinstance(g, list)]
        rmiss = [m for m in (parsed.get("region_missing") or []) if isinstance(m, dict)]
        rsplit = [s for s in (parsed.get("region_split") or []) if isinstance(s, str)]
        rmerge = [g for g in (parsed.get("region_merge") or []) if isinstance(g, list)]
        ok = not (wrong or missing or dup or rmiss or rsplit or rmerge)
        if not ok:
            logger.info("merged review: %dw %dm %ddup | region: %d漏 %d该拆 %d该并",
                        len(wrong), len(missing), len(dup),
                        len(rmiss), len(rsplit), len(rmerge))
        return {"wrong": wrong, "missing": missing, "duplicate": dup, "ok": ok,
                "region_missing": rmiss, "region_split": rsplit,
                "region_merge": rmerge}


_CLICK_EFFECT_PROMPT = (
    "你是一个 GUI 遍历的动作核验员。图1 是点击【前】的界面, 图2 是在图1上点击了名为"
    "『{elem}』的元素之后的界面。分两步判断:\n"
    "**第一步 effect(动作有没有生效)**: 点『{elem}』本应产生一个可见结果(切标签/进新页/"
    "开子面板/开关切换/展开菜单…)。图2 相对图1 出现了这个预期的变化吗?\n"
    "· 出现了预期变化(内容区换了/进了新页/开关变了/菜单展开了)= effect=\"yes\";\n"
    "· **图2 和图1 实质一样、该变的没变**(例: 点了 IPv4 标签, 图2 却还停在 Identity 标签;"
    "点了某项却毫无反应)= effect=\"no\"(动作【没生效】= 死点, 这是异常);\n"
    "  注意: 纯瞬态差异(光标/时间/tooltip)不算变化, 那也是 effect=\"no\"。\n"
    "**第二步 consistent(生效了的话, 结果对不对)**: 仅当 effect=\"yes\" 时判——图2 是不是"
    "点『{elem}』**应该**得到的结果(点 Network 进 Network 设置=对; 点 Network 却显示"
    "Bluetooth 页=不对/点偏了)。看内容主题是否和元素名字/功能相符。effect=\"no\" 时 consistent 填 null。\n"
    "**blocked(明确环境阻塞)**: 仅当图2 仍在同一功能页面，并明确显示权限、硬件、系统状态或"
    "前置条件阻止了请求效果时填 true（例如请求开启某功能后，同页明确显示另一系统状态使其"
    "不可用）。点偏到别的页面/控件、普通无效果或无法确定时必须填 false。\n"
    "只输出 JSON, 无解释: {\"effect\":\"yes\"或\"no\", \"consistent\":true/false/null, "
    "\"blocked\":true/false, \"note\":\"一句话原因\"}"
)


class ClickEffectVerifier:
    """Production navigation gate: did clicking element
    ``elem_name`` on BEFORE correctly produce AFTER? Catches the geometric guard's
    blind spot — an adjacent-row mis-click (clicked 'Network', landed on the
    'Bluetooth' page) stays inside the sidebar region so the out-of-region guard
    can't see it; only a semantic before+action+after judge catches it. Verdicts:
    no_effect / transitioned_consistent / blocked /
    transitioned_inconsistent / uncertain.
    One before/after VLM call judges effect and semantic consistency together;
    ``no_effect`` and inconsistent landings are quarantined by the engine.
    Returns ``uncertain`` on any transport/parse error.  The traversal records
    that attempt but does not expose it through the verified routing view."""

    def __init__(self, agent, same_page_fn=None, ledger=None):
        self.agent = agent
        self.same_page_fn = same_page_fn
        self.ledger = ledger

    def verify(self, before_bytes: bytes, elem_name: str,
               after_bytes: bytes) -> Dict[str, Any]:
        # The VLM judges the ACTION EFFECT (did clicking `elem_name` take effect +
        # is the result what it should be) — NOT decided by registry state-id. This
        # is the whole point: a click can leave the same NODE yet mean two very
        # different things — the action took effect in-page (tab switched, toggle
        # flipped) OR the action had NO effect at all (clicked the IPv4 tab but the
        # dialog stayed on Identity = dead click). Verdicts:
        #   no_effect                 -> effect="no": 死点, 该变没变 (ANOMALY)
        #   transitioned_consistent   -> effect="yes" + consistent: 生效且对
        #   transitioned_inconsistent -> effect="yes" + not consistent: 生效但点偏
        #   uncertain                 -> agent missing / VLM error / unparseable
        if self.agent is None:
            return {"verdict": "uncertain", "note": "no agent"}
        try:
            prompt = _CLICK_EFFECT_PROMPT.replace("{elem}", str(elem_name or ""))
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "click_effect", prompt,
                [_img_arr(before_bytes), _img_arr(after_bytes)], self.ledger)
        except Exception as e:
            logger.debug("click-verify VLM failed: %s", e)
            return {"verdict": "uncertain", "note": "vlm error"}
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict) or "effect" not in parsed:
            return {"verdict": "uncertain", "note": "unparseable"}
        note = str(parsed.get("note", ""))[:120]
        if str(parsed.get("effect", "")).strip().lower() == "no":
            return {"verdict": "no_effect", "note": note}
        if parsed.get("blocked") is True:
            return {"verdict": "blocked", "note": note}
        verdict = ("transitioned_consistent" if bool(parsed.get("consistent"))
                   else "transitioned_inconsistent")
        return {"verdict": verdict, "note": note}


_STATEFUL_RISK_PROMPT = (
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


class StatefulRiskGuard:
    """Independent full-screen semantic gate before a function-set mutation.

    Grounding is optimized for element discovery and can still understate risk
    (observed live: Network/Wired was labelled risk=none).  This second VLM role
    sees the action in page context and fails closed; it runs only for a proposed
    safe stateful probe, never for ordinary navigation or the required inverse.
    """

    def __init__(self, agent, ledger=None):
        self.agent = agent
        self.ledger = ledger

    def assess(self, screenshot_bytes: bytes, element: Any) -> Dict[str, Any]:
        denied = {"allow": False, "risk": "unknown", "reason": "risk guard unavailable"}
        if self.agent is None or not screenshot_bytes:
            return denied
        description = {
            "name": getattr(element, "name", ""),
            "type": getattr(element, "el_type", ""),
            "state_key": getattr(element, "state_key", ""),
            "state_value": getattr(element, "state_value", ""),
            "effect_scope": getattr(element, "effect_scope", ""),
            "upstream_risk": getattr(element, "risk", ""),
        }
        prompt = _STATEFUL_RISK_PROMPT.replace(
            "{element}", json.dumps(description, ensure_ascii=False))
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "stateful_risk_guard", prompt,
                [_img_arr(screenshot_bytes)], self.ledger)
        except Exception as exc:
            logger.warning("stateful risk guard failed: %s", exc)
            return denied
        parsed = _parse_json(resp)
        if not isinstance(parsed, dict):
            return denied
        risk = str(parsed.get("risk") or "unknown").strip().lower()
        if risk not in {
                "none", "connectivity", "destructive", "authentication",
                "permission", "unknown"}:
            risk = "unknown"
        # allow=True is accepted only with an explicit risk=none pair; the string
        # "false" must never become truthy through Python's generic bool().
        allow_raw = parsed.get("allow")
        allow_claim = (allow_raw is True) or (
            isinstance(allow_raw, str)
            and allow_raw.strip().lower() in {"true", "yes", "1"})
        allow = allow_claim and risk == "none"
        return {
            "allow": allow,
            "risk": risk,
            "reason": str(parsed.get("reason") or "")[:160] or
                      ("explicitly safe" if allow else "risk not cleared"),
        }


def classify_edge_consistency(seen: Dict[Any, Any], src: str, name: str,
                              dst: str) -> Optional[str]:
    """[spec B / Q4] Non-deterministic edge detector. Keyed by (src, button name):
    the SAME button clicked from the SAME page should reach the SAME destination.
    Returns the PRIOR (different) dst if this click contradicts a remembered edge
    (a mis-click / flaky page / broken replay), else None. Mutates ``seen`` to
    remember the first dst per (src, name). Per-source keying so a shared button
    name on another page is independent."""
    key = (src, name)
    prev = seen.get(key)
    if prev is not None and prev != dst:
        return prev
    if prev is None:
        seen[key] = dst
    return None


def classify_scroll_waste(steps: int, n_new: int,
                          max_steps: int) -> Optional[str]:
    """[spec B / Q4] Repeated-scroll detector. A region that scrolled all the way
    to the CAP while finding ZERO new names is the over-scroll pattern (a modal /
    non-scrolling region dragged to max re-detecting the same controls) — a
    regression signal now that stale-patience should stop it. Hitting the cap WHILE
    finding new rows is a legit long page (not flagged). Returns a reason or None."""
    if steps >= max_steps and n_new == 0:
        return "hit_max_no_new"
    return None


class ReviewDebugSink:
    """Turns the (log-only) AnnotationReviewer into a DEBUG agent: persists each
    node's grounding + review verdict AND engine mis-click/retarget events as
    structured JSONL, so a run's quality is inspectable without grepping a giant,
    mojibake-prone log (用户 2026-07-06: "把检测异常的 agent 输出记录下来当 debug").

    One line per record: {kind:"node"|"event", ...}. UTF-8, ensure_ascii=False so
    Chinese element / missing names survive (the log garbled them). ``path=None``
    -> disabled no-op (production default). Best-effort: never raises into the BFS
    loop. Enable from the engine via env GUIWALK_REVIEW_DEBUG=1."""

    def __init__(self, path: Optional[str]):
        self.path = path
        self._fh = None
        if path:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                self._fh = open(path, "a", encoding="utf-8")
            except Exception as e:  # pragma: no cover - disk error
                logger.warning("ReviewDebugSink open failed (%s); disabled", e)
                self._fh = None

    @property
    def enabled(self) -> bool:
        return self._fh is not None

    def _write(self, rec: Dict[str, Any]) -> None:
        if self._fh is None:
            return
        try:
            rec.setdefault("ts", _dt.datetime.now().isoformat(timespec="seconds"))
            self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._fh.flush()
        except Exception as e:  # pragma: no cover
            logger.debug("ReviewDebugSink write failed: %s", e)

    def record_node(self, node_id: str, elements, review: Dict[str, Any]) -> None:
        """Snapshot a registered node: its final elements (name/coords/region/
        scroll_steps/source) paired with the reviewer's verdict. NOTE the review
        ids are SoM-image ids (pre-filter) and may not index this element list —
        that id-space gap is itself a finding, so we record both verbatim."""
        if self._fh is None:
            return
        els = []
        for e in (elements or []):
            get = (lambda k, d=None: getattr(e, k, d)) if not isinstance(e, dict) \
                else (lambda k, d=None: e.get(k, d))
            els.append({"id": get("id"), "name": get("name", ""),
                        "center": list(get("center") or []),
                        "bbox_xywh": list(get("bbox_xywh") or []),
                        "region": get("region", ""),
                        "scroll_steps": get("scroll_steps", 0),
                        "source": get("source", "")})
        self._write({"kind": "node", "node": node_id,
                     "n_elements": len(els), "elements": els,
                     "review": review or {}})

    def record_event(self, event_type: str, **fields: Any) -> None:
        """Log an engine-level anomaly (retarget_rejected / fly-click / off-app /
        early-stop) with arbitrary structured fields."""
        if self._fh is None:
            return
        self._write({"kind": "event", "type": event_type, **fields})

    def record_agent(self, agent: str, node: str = "", step: Optional[int] = None,
                     verdict: Any = None, reason: str = "", **extra: Any) -> None:
        """[spec: structured agent transcript] Record ONE agent role's parsed reply
        (verdict + reason) tagged with the node + step, so the analyzer can line up
        what each agent SAID around a click (e.g. explorer anticipated 'opens detail
        page') against the ACTUAL outcome (click_effect) and judge accuracy. Not the
        raw VLM text — the parsed decision, which is what tells us if it ran right."""
        if self._fh is None:
            return
        rec = {"kind": "agent", "agent": agent, "node": node,
               "verdict": verdict, "reason": reason}
        if step is not None:
            rec["step"] = step
        rec.update(extra)
        self._write(rec)

    def record_candidate_breakdown(self, node_id: str, kept, dropped) -> None:
        """[spec A] Neutral per-node record: of this node's elements, which were
        DROPPED from the explorable pool and WHY, plus how many remain. ``dropped``
        is a list of (name, reason) tuples collected in-place by
        _unvisited_candidates (single source of truth — the reason recorded IS the
        reason used). Makes an early-stop legible: e.g. "root: 22 dropped by
        shared_global_explored". No judgment here (Q1) — the analyzer/human spots
        the suspicious pattern."""
        if self._fh is None:
            return
        det = [{"name": n, "reason": r} for (n, r) in (dropped or [])]
        by_reason: Dict[str, int] = {}
        for d in det:
            by_reason[d["reason"]] = by_reason.get(d["reason"], 0) + 1
        self._write({"kind": "candidate_breakdown", "node": node_id,
                     "n_kept": len(kept or []), "n_dropped": len(det),
                     "by_reason": by_reason,
                     "kept": list(kept or []), "dropped": det})

    def save_click_shots(self, tag: str, before_bytes: Optional[bytes],
                         after_bytes: Optional[bytes]) -> Optional[Dict[str, str]]:
        """Save before/after PNGs for an ANOMALOUS click (no_change /
        transitioned_inconsistent) so the verdict carries visual proof — you can
        SEE whether the screen was the believed page or a stuck overlay when the
        click landed. Returns {"before":path,"after":path} or None. Files go in
        <jsonl_dir>/_click_shots/. Disabled sink / missing bytes -> None."""
        if self._fh is None or not before_bytes or not after_bytes:
            return None
        try:
            shots_dir = os.path.join(os.path.dirname(os.path.abspath(self.path)),
                                     "_click_shots")
            os.makedirs(shots_dir, exist_ok=True)
            safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(tag))[:80]
            bp = os.path.join(shots_dir, f"{safe}_before.png")
            ap = os.path.join(shots_dir, f"{safe}_after.png")
            with open(bp, "wb") as f:
                f.write(before_bytes)
            with open(ap, "wb") as f:
                f.write(after_bytes)
            return {"before": bp, "after": ap}
        except Exception as e:  # pragma: no cover
            logger.debug("save_click_shots failed: %s", e)
            return None

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
