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


_PROMPT_TEMPLATE = """你是 GUI 功能分析专家。下面是一个应用设置页面的截图和它的可交互元素清单。
请模拟人类理解界面的方式，输出这个页面的功能(capability)拆解。

输出两部分：

【第一部分 page_breakdown】：一段给人阅读的模块化散文拆解（像帮助文档/说明书）。
按页面视觉模块组织，逐条说明每个功能是干什么、当前状态、开启/关闭的后果、典型使用场景。
要信息丰富、好读，可以写副作用和注意事项。

【第二部分 capabilities】：结构化功能列表，供程序消费。规则：
1. 每个功能命名用动词短语（"调节系统音量""打开音量超限增益"）。
2. 同一模块内不同元素是不同功能（滑块=调音量，喇叭=设静音，分开）。
3. **参数化归并（重要）**：如果多个功能**结构完全相同、只是作用对象不同**（如"切换Files通知/切换Clocks通知/..."、"启用Files搜索/启用Clocks搜索/..."），
   必须合并成**一个**参数化功能：name用通用动词（"切换应用通知权限"），param.type=enum，param.slot填对象的语义名（如"app_name"），
   param.values列出所有对象名，param.element_map给出{{对象名: [element_id...]}}的映射。
   **但语义不同的功能绝不能合并**（"调节系统音量"和"调节系统提示音量"是两个不同功能，不准并）。
4. 非重复的普通功能：param 填 type(continuous/boolean/enum/none)；boolean填current(on/off)；
   enum若选项要点开下拉才知道填source="discover_at_runtime"，否则填values。elements填[element_id...]。
5. 每个功能的 explain 要详细（可包含当前状态、后果、使用场景），不要压成一句话。

只输出 JSON：
{{"page_breakdown":"模块化散文...",
  "capabilities":[
    {{"name":"...","elements":["id"],"param":{{"type":"...","current":"...","values":[...],"source":"...","slot":"...","element_map":{{}}}},"explain":"..."}}
  ]}}

元素清单：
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

    def synthesize_all(self, node_ids: List[str]) -> Dict[str, PageCapabilities]:
        result: Dict[str, PageCapabilities] = {}
        for nid in node_ids:
            pc = self.synthesize_node(nid)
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

        elem_table = self._build_element_table(node_id)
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

        try:
            os.makedirs(state_dir, exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(pc.to_dict(), f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning("Node %s: failed to write cache: %s", node_id[:8], e)
        return pc

    # ── internals ─────────────────────────────────────────────────────

    def _build_element_table(self, node_id: str) -> str:
        """Build the grounding element list fed to the VLM.

        Uses TaskAtomExtractor atoms when available (preferred: clean
        control_label + element_id). Filters out synthetic placeholder ids
        (e.g. ``<node>:setting:16:0``) so the VLM only sees real a11y ids.
        """
        lines: List[str] = []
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
                return ""
            for e in elements:
                eid = e.get("id", "")
                name = e.get("name") or e.get("text") or ""
                lines.append(f"- id={eid} tag={e.get('tag','')} label={name!r}")
        return "\n".join(lines)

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
