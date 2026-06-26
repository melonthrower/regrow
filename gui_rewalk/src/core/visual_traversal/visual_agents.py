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
    "判断它们是不是【同一个功能页面】——只看页面的【结构和能提供的功能】"
    "（标题、控件布局、能做的操作），\n"
    "**忽略数据/内容差异**：列表里项目的数量或内容、已输入的文字、已设置的闹钟/"
    "提醒条数、时间、电量、开关的当前状态等动态信息都不算区别。\n"
    "例：闹钟列表页里有 1 个闹钟 vs 有 2 个闹钟 → 同一个功能页（same=true）。\n"
    "不同标题/不同操作集合（如闹钟列表页 vs 闹钟详情页）→ same=false。\n"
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

    def mark_explored(self, state_id: str, name: str) -> None:
        fn = _norm_fn(name)
        if not fn:
            return
        self._explored_fn.add(fn)
        self._explored_fn_per_state.setdefault(state_id, set()).add(fn)

    def is_explored(self, name: str) -> bool:
        fn = _norm_fn(name)
        return bool(fn) and fn in self._explored_fn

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
    "- 本页确实没有值得探索的新功能了 → action=done。"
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
