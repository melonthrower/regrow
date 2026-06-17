"""Capability Synthesizer: synthesize human-oriented page capabilities from
graph node elements via a single VLM call.

Phase 2 Step 0 (runs before TaskAtomExtractor consumes the result).

Design: see design/design_decisions.md D12.
- Plan X: fully independent of traversal. Reads traversal artifacts
  (screenshot + elements), does NOT modify the BFS / exploration VLM call.
- Plan A: parameterized merging of structurally-identical repeated functions.
- Rich explain: page_breakdown prose + per-capability detailed explanation.

The synthesizer reuses the grounding data (element_id + control_label + tag +
current/candidate values) produced by TaskAtomExtractor and asks the VLM to
re-organize it into named capabilities that map back to element_ids.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger("desktopenv.scenario.capability_synth")

CAPABILITY_FILE = "page_capabilities.json"


@dataclass
class Capability:
    """A single human-oriented page capability mapped to grounding elements."""
    name: str
    param_type: str = "none"            # continuous / boolean / enum / none
    current: str = ""                   # boolean on/off, or enum current value
    values: List[str] = field(default_factory=list)     # enum visible options
    source: str = ""                    # "discover_at_runtime" if options need opening
    slot: str = ""                      # object slot name for parameterized merge
    elements: List[str] = field(default_factory=list)    # element_ids (non-param)
    element_map: Dict[str, List[str]] = field(default_factory=dict)  # {obj: [id]}
    explain: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "param": {
                "type": self.param_type,
                "current": self.current,
                "values": self.values,
                "source": self.source,
                "slot": self.slot,
            },
            "elements": self.elements,
            "element_map": self.element_map,
            "explain": self.explain,
        }

    @classmethod
    def from_raw(cls, raw: Dict[str, Any]) -> "Capability":
        p = raw.get("param", {}) or {}
        return cls(
            name=str(raw.get("name", "")).strip(),
            param_type=str(p.get("type", "none") or "none").strip().lower(),
            current=str(p.get("current", "") or "").strip(),
            values=[str(v).strip() for v in (p.get("values") or []) if str(v).strip()],
            source=str(p.get("source", "") or "").strip(),
            slot=str(p.get("slot", "") or "").strip(),
            elements=[str(e).strip() for e in (raw.get("elements") or []) if str(e).strip()],
            element_map={
                str(k): [str(v) for v in (vs or [])]
                for k, vs in (p.get("element_map") or raw.get("element_map") or {}).items()
            },
            explain=str(raw.get("explain", "") or "").strip(),
        )


@dataclass
class PageCapabilities:
    node_id: str
    page_name: str
    page_breakdown: str
    capabilities: List[Capability] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "page_name": self.page_name,
            "page_breakdown": self.page_breakdown,
            "capabilities": [c.to_dict() for c in self.capabilities],
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PageCapabilities":
        return cls(
            node_id=d.get("node_id", ""),
            page_name=d.get("page_name", ""),
            page_breakdown=d.get("page_breakdown", ""),
            capabilities=[Capability.from_raw(c) for c in d.get("capabilities", [])],
        )


_PROMPT_TEMPLATE = """你是 GUI 功能分析专家。下面是一个应用页面的截图，以及一份**仅供参考**的
可交互元素清单（来自不稳定的无障碍树，可能不全或有缺漏，**以截图为准**）。

请**以截图为主要依据**，模拟人类理解界面的方式，分三步分析：

【第一步：判断当前活跃表面】
看截图，判断当前真正活跃、可操作的是哪部分：
- 如果有弹层/下拉框/对话框打开，活跃表面就是那个弹层（背景被盖住的控件**不活跃**，忽略）。
- 否则活跃表面是当前主内容面板。

【第二步：区分"本页特有功能"和"通用边缘元素"】
在活跃表面里，区分两类元素：
- **通用边缘元素**（每个页面都有、不是本页特色）：左侧设置分类导航栏
  （Network/Bluetooth/Sound/Displays/Users 等一长串跳到别的页的项）、窗口标题栏
  （主菜单/汉堡菜单、搜索按钮、最小化/最大化/还原/关闭、应用标题）、纯页面切换标签。
  这些**一律不提取**。
- **本页特有功能**：只在这个页面出现、用来在本页实际操作设置的控件——开关、滑块、
  下拉选项、单选、输入框、本页的操作按钮、（若活跃表面是下拉框）下拉里的选项项 等。

【第三步：只从"本页特有功能"提取 capability】
- 如果整页几乎全是导航/边缘元素、只有极少数本页特有控件，那就**只提取那极少数**。
- 一个本页特有控件都没有也没关系，capabilities 就给空列表。

接地（element_id）：尽量为每个功能从"元素清单"里找到对应的真实 id 填进 elements。
**清单不一定有**——找不到就把 elements 留空、并在 explain 里描述它在截图中的视觉位置
（如"右侧内容区第3行的下拉框"），**不要为了凑 id 而编造清单里没有的 id**。

**屏幕下方元素（重要）**：元素清单里标了 `[屏幕下方-需滚动才可见]` 的元素，截图里看不到
（在当前视口下方，要滚动才显示），但它们**确实是本页的真实控件**。如果它们是本页特有的
内容功能（不是导航），**也要提取**，用清单里的 id 接地，并在 explain 注明"需向下滚动可见"。
不要因为截图里看不到就漏掉它们。

输出两部分：

【page_breakdown】：一段给人阅读的散文，只描述**本页特有功能**，逐条说明干什么、
当前状态、后果、使用场景。不要写导航栏/窗口控件。

【capabilities】：结构化功能列表，规则：
1. 命名用动词短语（"调节屏幕分辨率""开启夜间模式"）。
2. 同模块内不同控件是不同功能（滑块=调值，开关=切状态，分开）。
3. **参数化归并**：多个功能**结构相同、只是作用对象不同**（"切换Files通知/切换Clocks通知/..."）
   必须合并成一个参数化功能：name用通用动词，param.type=enum，param.slot填对象语义名，
   param.values列对象名，param.element_map给{{对象名:[element_id...]}}。
   **语义不同的功能绝不能合并**。
4. 普通功能：param 填 type(continuous/boolean/enum/none)；boolean填current(on/off)；
   enum选项要点开才知道填source="discover_at_runtime"，否则填values。
5. explain 要详细（当前状态、后果、场景）。

只输出 JSON：
{{"active_surface":"一句话说明当前活跃表面是什么",
  "page_breakdown":"只讲本页特有功能的散文...",
  "capabilities":[
    {{"name":"...","elements":["真实id或留空"],"param":{{"type":"...","current":"...","values":[...],"source":"...","slot":"...","element_map":{{}}}},"explain":"...（含视觉位置）"}}
  ]}}

参考元素清单（可能不全，以截图为准；id 用于接地，找不到可留空）：
{elem_table}
"""


# placeholder values that older extractor emits for unnamed controls
_BAD_VALUE_SETS = (["slider"], ["toggle-button"])


class CapabilitySynthesizer:
    """Synthesize PageCapabilities for graph nodes from traversal artifacts.

    Independent of traversal (Plan X). Requires a VLM agent with
    ``predict_mm(text_prompt, [np.ndarray]) -> (response, ...)``.
    """

    def __init__(self, node_dir: str, agent: Any,
                 atom_extractor: Any = None):
        """
        :param node_dir: directory holding per-node artifacts (<node>/screenshot.png)
        :param agent: VLM agent (GUIGenAgent) for predict_mm
        :param atom_extractor: optional TaskAtomExtractor providing grounding atoms;
                               if None, falls back to reading elements.json directly
        """
        self.node_dir = node_dir
        self.agent = agent
        self.ext = atom_extractor

    # ── public API ────────────────────────────────────────────────────

    def synthesize_all(self, node_ids: List[str],
                       force: bool = False) -> Dict[str, PageCapabilities]:
        result: Dict[str, PageCapabilities] = {}
        for nid in node_ids:
            pc = self.synthesize_node(nid, force=force)
            if pc:
                result[nid] = pc
        logger.info("Synthesized capabilities for %d/%d nodes",
                    len(result), len(node_ids))
        return result

    def synthesize_node(self, node_id: str,
                        force: bool = False) -> Optional[PageCapabilities]:
        state_dir = os.path.join(self.node_dir, node_id)
        cache_path = os.path.join(state_dir, CAPABILITY_FILE)

        # cache (same strategy as llm_unseen_candidates.json)
        if not force and os.path.exists(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    return PageCapabilities.from_dict(json.load(f))
            except Exception:
                pass

        elem_table, valid_ids = self._build_element_table(node_id)
        if not elem_table:
            logger.warning("Node %s: no grounding elements, skip", node_id[:8])
            return None

        img = self._load_screenshot(node_id)
        if img is None:
            logger.warning("Node %s: no screenshot, skip", node_id[:8])
            return None

        prompt = _PROMPT_TEMPLATE.format(elem_table=elem_table)
        try:
            resp, *_ = self.agent.predict_mm(prompt, [img])
        except Exception as e:
            logger.warning("Node %s: VLM call failed: %s", node_id[:8], e)
            return None

        page_name = ""
        if self.ext is not None:
            try:
                page_name = self.ext.get_page_name(node_id)
            except Exception:
                page_name = ""

        pc = self._parse_response(resp, node_id, page_name)
        if pc is None:
            return None

        # ── 丢弃幻觉功能（active-surface 约束）────────────────────────────
        # VLM 可能无视元素清单、看截图把背景控件(被弹层盖住的)也提成功能，并
        # 编造清单外的 element_id。只保留 elements 全部落在 valid_ids 里的功能
        # （参数化功能则检查 element_map 的值）。这样"下拉框展开"节点只会保留
        # 它活跃表面对应的功能(选输入设备)，背景的调音量等被剔除——后者会在它们
        # 真正活跃的干净页节点上被正确提取。见 design_decisions D24。
        pc.capabilities = self._filter_hallucinated(
            pc.capabilities, valid_ids, node_id)
        if not pc.capabilities:
            logger.info("Node %s: all capabilities filtered as hallucinated",
                        node_id[:8])

        try:
            os.makedirs(state_dir, exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(pc.to_dict(), f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("Node %s: failed to write cache: %s", node_id[:8], e)
        return pc

    # ── internals ─────────────────────────────────────────────────────

    def _build_element_table(self, node_id: str):
        """Build the grounding element list fed to the VLM.

        Returns ``(table_text, valid_ids)`` where *valid_ids* is the set of
        real a11y element ids on this node's active surface. Capabilities whose
        elements reference ids outside this set are VLM hallucinations (e.g.
        background controls visible behind an open dropdown) and are dropped in
        ``synthesize_node``.

        Uses TaskAtomExtractor atoms when available (preferred: clean
        control_label + element_id). Filters out synthetic placeholder ids
        (e.g. ``<node>:setting:16:0``) so the VLM only sees real a11y ids.
        """
        lines: List[str] = []
        valid_ids: set = set()
        if self.ext is not None:
            atoms = self.ext.extract_all().get(node_id, [])
            seen = set()
            for a in atoms:
                eid = a.element_id or ""
                # skip synthetic placeholder ids from older value-option expansion
                if ":" in eid and eid.split(":", 1)[0] == node_id:
                    continue
                if eid in seen:
                    continue
                seen.add(eid)
                valid_ids.add(eid)
                cv = ""
                if a.candidate_values and a.candidate_values not in _BAD_VALUE_SETS:
                    cv = f" values={a.candidate_values[:6]}"
                label = a.control_label or a.element_name
                lines.append(
                    f"- id={eid} tag={a.element_tag} label={label!r} "
                    f"current={a.current_value!r}{cv}"
                )
        else:
            # fallback: read elements.json directly
            ep = os.path.join(self.node_dir, node_id, "elements.json")
            try:
                with open(ep, "r", encoding="utf-8") as f:
                    elements = json.load(f)
            except Exception:
                return "", set()
            # screenshot height → flag off-screen (below-fold) elements that the
            # single screenshot can't show but DO exist on the page (the a11y
            # tree exposes them with real coords). The visual-first prompt would
            # otherwise miss real below-fold content controls (e.g. 8 radios at
            # y=1295..1491 on the Multitasking page). We annotate them so the VLM
            # knows they exist beyond the visible fold. See design_decisions D24.
            screen_h = 0
            try:
                from PIL import Image
                sp = os.path.join(self.node_dir, node_id, "screenshot.png")
                if os.path.exists(sp):
                    screen_h = Image.open(sp).size[1]
            except Exception:
                screen_h = 0
            for e in elements:
                eid = e.get("id", "")
                valid_ids.add(eid)
                name = e.get("name") or e.get("text") or ""
                sy = e.get("screen_y")
                off = ""
                if screen_h and isinstance(sy, (int, float)) and sy >= screen_h:
                    off = " [屏幕下方-需滚动才可见]"
                ypos = f" y={sy}" if isinstance(sy, (int, float)) else ""
                lines.append(
                    f"- id={eid} tag={e.get('tag','')} label={name!r}{ypos}{off}")
        return "\n".join(lines), valid_ids

    @staticmethod
    def _filter_hallucinated(capabilities, valid_ids, node_id):
        """Clean grounding ids: strip ids not on the active surface (VLM-invented
        e.g. ``system_volume_slider``), but **keep** capabilities that have no
        real id — under the visual-first design a capability may be extracted
        purely from the screenshot with its location described in ``explain``,
        and the a11y list is only an optional grounding aid (it is unreliable /
        incomplete). So we no longer drop a capability just because it lacks a
        real id; we only remove fabricated ids so nothing points at a non-existent
        element. See design_decisions D24.
        """
        if not valid_ids:
            return capabilities
        kept = []
        for c in capabilities:
            real_elems = [e for e in c.elements if e in valid_ids]
            real_map = {
                k: [v for v in vs if v in valid_ids]
                for k, vs in c.element_map.items()
            }
            real_map = {k: vs for k, vs in real_map.items() if vs}
            fabricated = [e for e in c.elements if e not in valid_ids]
            if fabricated:
                logger.info(
                    "Node %s: capability %r — stripped fabricated ids %s "
                    "(keeping it; grounding via screenshot)",
                    node_id[:8], c.name, fabricated)
            # keep only the real ids; capability survives even with none
            c.elements = real_elems
            if c.element_map:
                c.element_map = real_map
            kept.append(c)
        return kept

    def _load_screenshot(self, node_id: str) -> Optional[np.ndarray]:
        from PIL import Image
        ss = os.path.join(self.node_dir, node_id, "screenshot.png")
        if not os.path.exists(ss):
            return None
        try:
            return np.array(Image.open(ss).convert("RGB"))
        except Exception:
            return None

    @staticmethod
    def _parse_response(resp: str, node_id: str,
                        page_name: str) -> Optional[PageCapabilities]:
        if not resp:
            return None
        raw = resp.strip()
        # strip markdown fences and isolate the JSON object
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            raw = m.group(0)
        try:
            d = json.loads(raw)
        except Exception as e:
            logger.warning("Node %s: capability JSON parse failed: %s",
                           node_id[:8], e)
            return None
        return PageCapabilities(
            node_id=node_id,
            page_name=page_name,
            page_breakdown=str(d.get("page_breakdown", "") or ""),
            capabilities=[Capability.from_raw(c)
                          for c in d.get("capabilities", []) if c.get("name")],
        )
