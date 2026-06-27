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
    "判断它们是不是【同一个功能页面】——只看页面的【底层结构和能提供的功能】"
    "（主标题、控件布局、能做的操作），\n"
    "**忽略数据/内容差异**：列表里项目的数量或内容、已输入的文字、已设置的闹钟/"
    "提醒条数、时间、电量、开关的当前状态等动态信息都不算区别。\n"
    "**更要忽略下列“瞬态/装饰性”差异——它们不构成新页面**：\n"
    "- 动画中间帧（页面正在淡入/滑入/缩放，控件位置略有偏移或半透明）；\n"
    "- 临时浮层：工具提示 tooltip、气泡、Toast、下拉/筛选 chip、刚展开的小菜单、"
    "高亮选中态、加载圈/进度条；\n"
    "- 弹窗背后的【背景变暗/蒙层】：A 亮、B 因为上面盖了对话框而整体压暗，"
    "但底层还是同一个页面 → same=true（除非对话框本身就是要判断的主体且改变了可用操作）；\n"
    "- 软键盘弹出/收起、光标闪烁、滚动条出现与否。\n"
    "判定原则：若把这些瞬态/装饰层去掉后，两张图的【标题+主要控件集合+可执行操作】"
    "一致，就算同一功能页（same=true）。\n"
    "例：闹钟列表页里有 1 个闹钟 vs 有 2 个闹钟 → same=true；\n"
    "例：同一设置页，B 只是背景被一个浮层压暗/多了个 tooltip → same=true。\n"
    "只有当【标题不同】或【可执行操作集合实质不同】（如列表页 vs 详情页、"
    "网络设置页 vs 显示设置页）才 same=false。\n"
    "只输出 JSON：{\"same\": true 或 false, \"reason\": \"一句话\"}"
)


class PageIdentityJudge:
    """VLM judge for 'same functional page, different data'."""

    def __init__(self, agent):
        self.agent = agent

    def same_page(self, candidate_bytes: bytes, current_bytes: bytes) -> bool:
        if self.agent is None:
            return False
        try:
            resp, *_ = self.agent.predict_mm(
                _PAGE_IDENTITY_PROMPT,
                [_img_arr(candidate_bytes), _img_arr(current_bytes)])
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

    def __init__(self, agent, app_name: str):
        self.agent = agent
        self.app_name = app_name or "(目标应用)"

    def on_app(self, screenshot_bytes: bytes) -> bool:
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
    "当前页面截图见图。下面是本页【尚未探索】的候选可点按钮（已过滤掉危险项）：\n"
    "{candidates}\n\n"
    "【已经探索过的功能】（本页或其他页面都算，别再点同义的）：\n{explored}\n\n"
    "请决定下一步，只输出 JSON：\n"
    "{{\n"
    '  "action": "click" 或 "seed" 或 "done",\n'
    '  "button_id": <要点的按钮编号, action=click 时必填>,\n'
    '  "seed_button_id": <要先做的前置操作按钮编号, action=seed 时必填>,\n'
    '  "reason": "一句话"\n'
    "}}\n"
    "规则：\n"
    "- 优先点【可能打开新功能页面】的按钮（导航/进入二级页）。\n"
    "- 跳过：与【已探索功能】同义的、纯页内操作不开新页的、看起来无法进入的。\n"
    "- **前置依赖(seed)**：若某个功能页需要先创建数据才会出现"
    "（例：要进闹钟详情，得先点“+”创建一个闹钟；空列表需先添加一项），"
    "且当前正缺这个前置，就用 action=seed 指出要先点哪个【创建/添加】按钮。\n"
    "- **严禁过早 done**：只要上面【尚未探索】列表里还有任何一个**可能打开新功能"
    "页面/二级页/菜单的导航类候选**没被探索过，就【绝对不许】返回 done——必须先 click "
    "它。像“安全与紧急情况 / 数字健康 / 谷歌 / 系统 / 关于手机 / 提示与支持”这种明显的"
    "功能入口若还在列表里，一定要继续 click，不能 done。\n"
    "- 只有当本页**剩下的候选全部**是纯页内操作、已探索同义项、或确实无法进入的死项时，"
    "才允许 action=done。"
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
                 "seed": elem|None, "reason": str}. Falls back to the first
        candidate on any VLM failure so BFS never stalls.
        """
        fallback = {"action": "click",
                    "button": candidates[0] if candidates else None,
                    "seed": None, "reason": "fallback: first candidate"}
        if self.agent is None or not candidates:
            return fallback
        by_id = {e.id: e for e in candidates}
        cand_lines = "\n".join(
            f"  [{e.id}] {e.name or '(无名)'}  类别={e.category or '?'}"
            for e in candidates)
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
        if action == "done":
            logger.info("explorer: page done (%s)", reason)
            return {"action": "done", "button": None, "seed": None, "reason": reason}
        if action == "seed":
            seed = by_id.get(parsed.get("seed_button_id"))
            if seed is not None:
                logger.info("explorer: SEED '%s' first (%s)", seed.name, reason)
                return {"action": "seed", "button": None, "seed": seed, "reason": reason}
        btn = by_id.get(parsed.get("button_id"))
        if btn is None:
            return fallback
        logger.info("explorer: click '%s' (%s)", btn.name, reason)
        return {"action": "click", "button": btn, "seed": None, "reason": reason}
