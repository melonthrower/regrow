"""命令规划器：自由命令 → VLM 拆功能 → 节点定位 → 拓扑+优先级+最短路径调度。

调试台/采集用：用户输入一句自然语言命令，VLM 结合「功能清单」把它拆成若干
目标功能，每个带 priority(高/普通) 和 depends_on(前置功能)。再把功能名解析回
状态图节点 id，按下列规则排出执行顺序：

  - 不同优先级：高优先级整体先于普通优先级（高优先级里有依赖也先在高层内解决）。
  - 同优先级、无相互依赖：按「从当前位置遍历访问所有目标节点的近似最短总路径」
    排序（贪心：每次跳到图距离最近的未访问目标）。
  - depends_on：被依赖者必须排在依赖者之前（拓扑约束，优先于最短路径）。

产出一个有序的子目标列表，交给调试台逐个图回放推进。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("desktopenv.scenario.command_planner")


_DECOMPOSE_PROMPT = """你是 GUI 任务规划专家。用户给你一句自然语言命令，下面是该应用
状态图里已探明的【功能清单】（每条含所属页面、功能名、参数）。

请把用户命令拆成若干要执行的【目标功能】，每个目标：
1. capability：原样抄功能清单里的「页面::功能名」。
2. priority：high 或 normal。命令中明显更重要/必须先做/带"首先""务必"的给 high，
   其余 normal。多数情况下都是 normal。
3. depends_on：该功能必须在哪些其他目标功能之后做（用它们的「页面::功能名」），
   没有就空列表。例如"先关掉历史记录，再改保存时长"则改时长 depends_on 关历史。
4. value：如果命令指定了具体参数值就填，需运行时看页面再定就填 "<runtime>"。

重要：只能从下面的功能清单里挑功能（capability 必须原样抄清单里的「页面::功能名」）。
如果命令里的某个意图在清单里**找不到对应的具体功能**，就直接忽略它、不要勉强套到
其它功能上（宁可少拆一个，也不要错配）。清单里都是具体设置操作，页面间的跳转/导航
不需要你列，会由系统自动规划最短路径。

只输出 JSON：
{{"goals":[
  {{"capability":"页面::功能名","priority":"high|normal",
    "depends_on":["页面::功能名"],"value":"值或<runtime>或空"}}
]}}

用户命令：
{command}

功能清单：
{inventory}
"""


@dataclass
class PlannedGoal:
    """一个规划出的目标（功能 + 节点 + 调度元信息）。"""
    capability: str          # 页面::功能名
    node_id: str             # 解析出的状态图节点
    page_name: str
    name: str                # 功能名
    priority: str = "normal"
    depends_on: List[str] = field(default_factory=list)
    value: str = ""
    order: int = 0           # 调度后的执行序号

    def to_dict(self) -> Dict[str, Any]:
        return {
            "capability": self.capability,
            "node_id": self.node_id,
            "page_name": self.page_name,
            "name": self.name,
            "priority": self.priority,
            "depends_on": self.depends_on,
            "value": self.value,
            "order": self.order,
        }


class CommandPlanner:
    """把自由命令规划成有序子目标链。"""

    def __init__(self, generator: Any, graph: Any):
        """generator: CapabilityInstructionGenerator(已 load_capabilities)。
        graph: StateGraph。"""
        self.gen = generator
        self.sg = graph
        self.G = graph.graph if hasattr(graph, "graph") else graph
        self.last_unresolved: List[str] = []

    # ── VLM 拆解 ──────────────────────────────────────────────────────
    # 泛化"导航类"功能名特征：这类功能只是"跳到某页"，不是具体设置操作。
    # 把它们从给 VLM 的清单里剔除——导航交给图最短路径，VLM 只挑要执行的
    # 具体功能。否则 VLM 会把"打开蓝牙"等无对应具体功能的请求，错套到
    # "切换系统设置页面"这类泛化导航功能上。
    _NAV_CAP_PATTERNS = (
        "切换系统设置页面", "切换到指定设置页面", "切换设置导航",
        "切换系统设置", "切换到指定应用的设置页面",
    )

    def _is_nav_cap(self, name: str) -> bool:
        n = (name or "")
        # "切换...页面" / "切换到...设置页面" 这类纯导航
        if "切换" in n and ("页面" in n or "导航" in n):
            return True
        return any(p in n for p in self._NAV_CAP_PATTERNS)

    def _filtered_inventory_text(self) -> str:
        """构造排除泛化导航功能后的功能清单文本(复用 generator 的格式)。"""
        caps = self.gen._caps
        kept = [c for c in caps if not self._is_nav_cap(c.name)]
        # 临时替换 generator 的 _caps 以复用其 _inventory_text 格式化
        orig = self.gen._caps
        try:
            self.gen._caps = kept
            return self.gen._inventory_text()
        finally:
            self.gen._caps = orig

    def decompose(self, command: str) -> List[Dict[str, Any]]:
        """调 VLM 把命令拆成 goals 原始列表(未解析节点)。"""
        prompt = _DECOMPOSE_PROMPT.format(
            command=command, inventory=self._filtered_inventory_text())
        resp, *_ = self.gen.agent.predict_mm(prompt, [])
        raw = resp.strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            raw = m.group(0)
        try:
            data = json.loads(raw)
        except Exception as e:
            logger.warning("decompose JSON parse failed: %s", e)
            return []
        return data.get("goals", []) or []

    # ── 功能名 → 节点 ─────────────────────────────────────────────────
    def _resolve_cap(self, cap_name: str):
        """把「页面::功能名」解析成 _Cap。

        收紧匹配，避免把清单里**不存在**的功能(如"打开蓝牙",若无此 capability)
        模糊套到一个泛化功能上(曾错配到 Keyboard Shortcuts)。优先级：
          1. 整键精确（"页面::功能名"）
          2. 去页前缀后的功能名精确
          3. 高重叠模糊：仅当候选名与目标名**互为子串且较短者占较长者≥60%长度**
             才接受；否则视为未解析返回 None。
        """
        key = str(cap_name).strip()
        if not key:
            return None
        # 1) 整键精确
        cap = self.gen._by_key.get(key)
        if cap is not None:
            return cap
        # 2) 去页前缀功能名精确
        bare = key.split("::", 1)[1] if "::" in key else key
        cap = self.gen._by_key.get(bare)
        if cap is not None:
            return cap
        # 3) 高重叠模糊(收紧：不再是任意子串包含)
        best = None
        best_ratio = 0.0
        for k, c in self.gen._by_key.items():
            kb = k.split("::", 1)[1] if "::" in k else k
            if not kb or not bare:
                continue
            if bare in kb or kb in bare:
                shorter = min(len(bare), len(kb))
                longer = max(len(bare), len(kb))
                ratio = shorter / longer if longer else 0.0
                if ratio > best_ratio:
                    best_ratio, best = ratio, c
        if best is not None and best_ratio >= 0.6:
            return best
        return None

    # ── 调度：拓扑 + 优先级 + 最短路径 ────────────────────────────────
    def _node_dist(self, src: str, dst: str) -> Optional[int]:
        if not src or not dst:
            return None
        try:
            p = self.sg.shortest_path(src, dst)
            return (len(p) - 1) if p else None
        except Exception:
            return None

    def schedule(self, goals: List[PlannedGoal],
                 start_node: str = "") -> List[PlannedGoal]:
        """按 优先级层 → 拓扑约束 → 层内最短路径贪心 排出顺序。"""
        if not goals:
            return []
        # 1) 优先级分层：high 在前
        prio_rank = {"high": 0, "normal": 1}
        layers: Dict[int, List[PlannedGoal]] = {}
        for g in goals:
            layers.setdefault(prio_rank.get(g.priority, 1), []).append(g)

        ordered: List[PlannedGoal] = []
        cur = start_node
        for rank in sorted(layers.keys()):
            layer = layers[rank]
            ordered.extend(self._order_layer(layer, cur))
            if ordered:
                cur = ordered[-1].node_id
        for i, g in enumerate(ordered):
            g.order = i + 1
        return ordered

    def _order_layer(self, layer: List[PlannedGoal],
                     start_node: str) -> List[PlannedGoal]:
        """层内：先满足 depends_on(拓扑)，可选集合里取离当前最近的(贪心最短路径)。"""
        by_cap = {g.capability: g for g in layer}
        remaining = list(layer)
        done_caps: set = set()
        out: List[PlannedGoal] = []
        cur = start_node
        guard = 0
        while remaining and guard < 1000:
            guard += 1
            # 依赖已满足的候选（依赖项不在本层的视为外部已处理，忽略）
            ready = []
            for g in remaining:
                deps = [d for d in g.depends_on if d in by_cap]
                if all(d in done_caps for d in deps):
                    ready.append(g)
            if not ready:           # 依赖成环兜底：全部放开
                ready = list(remaining)
            # 贪心取离 cur 最近的
            def keyfn(g):
                d = self._node_dist(cur, g.node_id) if cur else None
                return d if d is not None else 1_000_000
            ready.sort(key=keyfn)
            pick = ready[0]
            out.append(pick)
            done_caps.add(pick.capability)
            remaining.remove(pick)
            if pick.node_id:
                cur = pick.node_id
        return out

    # ── 一站式：命令 → 有序子目标 ─────────────────────────────────────
    def plan(self, command: str, start_node: str = "") -> List[PlannedGoal]:
        raw_goals = self.decompose(command)
        planned: List[PlannedGoal] = []
        unresolved: List[str] = []
        for rg in raw_goals:
            cap_name = str(rg.get("capability", "")).strip()
            cap = self._resolve_cap(cap_name)
            if cap is None:
                logger.info("plan: capability not resolved: %s", cap_name)
                if cap_name:
                    unresolved.append(cap_name)
                continue
            planned.append(PlannedGoal(
                capability=f"{cap.page_name}::{cap.name}",
                node_id=cap.node_id,
                page_name=cap.page_name,
                name=cap.name,
                priority=str(rg.get("priority", "normal") or "normal").lower(),
                depends_on=[str(d) for d in (rg.get("depends_on") or [])],
                value=str(rg.get("value", "") or ""),
            ))
        # 暴露未解析功能名，供 UI 提示用户(清单里没有该功能 → 不静默错配)
        self.last_unresolved = unresolved
        return self.schedule(planned, start_node=start_node)
