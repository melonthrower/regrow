"""[M1 graph router — §11 grilling 定稿, 2026-07-03] Shortest-hop navigation over
the node-region-button graph, shared by in-traversal backtrack (M1) and, later,
collection navigation (M2). Platform-agnostic: all execution primitives are
INJECTED by the engine, so this module holds only the graph/plan logic.

§11 decisions implemented here:
  Q1  optimize = fewest hops (tie-break by measured edge success — TODO once stats
      are persisted; v1 uses first-found shortest).
  Q2  edge model = button->node; a node's out-edges = the UNION of its regions'
      button edges. A SHARED region (sidebar/tab-bar, seen on >1 node) contributes
      its button edges to EVERY node that contains it — so "click Sound -> Sound
      page", observed once from any page, is inherited by all pages (the insight
      the user pinned: in-place click builds 2->3 and 1->3 is inherited, no回父页).
  Q6  execute = already-at short-circuit -> BFS route -> per-hop (region-scoped
      name resolve + click) -> per-hop identify verify -> derail => replan
      (budget) -> no route/over budget => hard reset + route from root.

Flag: the engine only constructs+uses this when GUIWALK_GRAPH_ROUTER is on.
Gate (§11): needs the G2 region data (node<->region<->button) to be reliable —
without it node_out_edges' inheritance is wrong. Verify G2 before trusting routes.
"""
from __future__ import annotations

import logging
import re
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_TOK = re.compile(r"[0-9a-z一-鿿]+")


def _norm(s: Optional[str]) -> str:
    return " ".join(_TOK.findall((s or "").lower()))


class VisualRouter:
    """Fewest-hop router over the node-region-button graph (§11 Q1/Q2/Q6).

    Injected primitives (engine-provided, platform-agnostic):
      identify_fn(obs) -> state_id | None            # G1 registry identity
      click_button_fn(name, region, obs) -> obs|None # region-scoped name resolve+click
                                                      # (desktop = CHANGE 18 map goto)
      back_fn(obs) -> obs | None                     # __BACK__ hop (Esc/BACK)
      hard_reset_root_fn() -> (root_id|None, obs)    # last resort, land at app root
    """

    def __init__(self, graph, region_registry, state_data,
                 identify_fn: Callable, click_button_fn: Callable,
                 back_fn: Optional[Callable] = None,
                 hard_reset_root_fn: Optional[Callable] = None,
                 replan_budget: int = 3,
                 quarantined_edges: Optional[set] = None):
        self.graph = graph                     # StateGraph (has .graph = networkx DiGraph)
        self.regions = region_registry         # RegionRegistry (._regions: id->Region)
        self.state_data = state_data           # state_id -> {"elements","path",...}
        self._identify = identify_fn
        self._click_button = click_button_fn
        self._back = back_fn
        self._hard_reset_root = hard_reset_root_fn
        self._replan_budget = max(0, int(replan_budget))
        # [2026-07-07 用户 问题1] 串页自纠隔离的 (from,to) 转移集(engine 传引用, 会随
        # 震荡增长)。plan_route 规划时绕开这些反复串页的边。
        self._quarantined = quarantined_edges if quarantined_edges is not None else set()

    # ── Q2 edge model ──────────────────────────────────────────────────────
    def node_out_edges(self, node_id: str) -> Dict[str, Dict[str, Any]]:
        """[§11 Q2 — three-part graph: page → region → button → page]
        A page's out-edges = for every REGION the page contains (region.seen_on ∋
        page, ①), every BUTTON that region contains (region.names, ② — INCLUDING
        ones not yet clicked), mapped to that button's dest page (any click edge
        labeled with the button, ③). Because a SHARED region (the sidebar) is one
        node seen on many pages, a sidebar button's dest is the same viewed from any
        page — so every page inherits the whole sidebar. Buttons with NO click edge
        yet (e.g. 'Network' = the return-to-home item, never clicked from the home
        page it opens) carry dst=None: they are the "registered but unexplored" edges
        the explorer still has to CLICK to build the button→page edge (the补点 the
        user described). Direct edges observed from THIS page override on collision."""
        g = getattr(self.graph, "graph", None)
        if g is None:
            return {}
        # ③ button → dest, aggregated over ALL pages (shared region ⇒ same dest)
        label_dst: Dict[str, str] = {}
        for _u, v, d in g.edges(data=True):
            k = _norm(d.get("element_label", ""))
            if k and k not in label_dst:
                label_dst[k] = v
        edges: Dict[str, Dict[str, Any]] = {}
        # ①② page → its regions (seen_on) → their buttons (names, incl. unclicked)
        for r in getattr(self.regions, "_regions", {}).values():
            if node_id not in getattr(r, "seen_on", ()):
                continue
            for btn in getattr(r, "names", ()):
                k = _norm(btn)
                if not k or k in edges:
                    continue
                edges[k] = {"label": btn, "region": r.role,
                            "dst": label_dst.get(k)}   # None ⇒ registered, unexplored
        # direct out-edges (observed from THIS page) win
        if node_id in g:
            for _u, v, d in g.out_edges(node_id, data=True):
                k = _norm(d.get("element_label", ""))
                if k:
                    edges[k] = {"label": d.get("element_label", ""),
                                "region": d.get("region", ""), "dst": v}
        return edges

    # ── Q1 plan ────────────────────────────────────────────────────────────
    def plan_route(self, current: str, target: str) -> Optional[List[Dict[str, Any]]]:
        """BFS fewest-hops over edges whose dest is KNOWN (button clicked somewhere
        already). Registered-but-unexplored buttons (dst=None) are skipped here — the
        explorer clicks them to build their button→page edge, then the route opens
        up. Each step = {'name','region','dst'} (a button hop). None if no known path
        yet; empty list when already at target."""
        if current == target:
            return []
        seen = {current}
        q: deque = deque([(current, [])])
        while q:
            node, path = q.popleft()
            for _k, e in self.node_out_edges(node).items():
                dst = e["dst"]
                if dst is None:            # registered but unexplored → not routable
                    continue
                if (node, dst) in self._quarantined:   # 反复串页的边 → 绕开
                    continue
                step = {"name": e["label"], "region": e["region"], "dst": dst}
                if dst == target:
                    return path + [step]
                if dst not in seen:
                    seen.add(dst)
                    q.append((dst, path + [step]))
        return None

    # ── Q6 execute ─────────────────────────────────────────────────────────
    def route_to(self, current_obs: Any, current_id: str,
                 target_id: str) -> Tuple[bool, Any]:
        """Navigate to ``target_id`` from ``current_id``. Returns (arrived, obs)."""
        obs = current_obs
        if current_id == target_id:
            return True, obs
        cur = current_id
        for attempt in range(self._replan_budget + 1):
            route = self.plan_route(cur, target_id)
            if route is None:
                # [2026-07-07 用户] No FORWARD path (backtracking to an ANCESTOR — the
                # graph has only forward edges, so plan_route can't route UP). The
                # reliable way up is the grounder-flagged back control (‹/Back), NOT
                # hard-reset (GNOME Settings reopens to the LAST page, not root). Click
                # back, verify by ACTUAL region-set identity, replan from where we
                # really landed. This is the fix for "no path + back key not in graph".
                if self._back is not None:
                    obs = self._back(obs) or obs
                    back_cur = self._identify(obs)
                    if back_cur == target_id:
                        logger.info("router: back-ascent reached target %s", target_id)
                        return True, obs
                    if back_cur and back_cur != cur:
                        logger.info("router: back-ascent %s -> %s — replan", cur, back_cur)
                        cur = back_cur
                        continue
                logger.info("router: no path %s -> %s and back didn't help (attempt %d)",
                            cur, target_id, attempt)
                break
            if not route:
                return True, obs           # plan_route [] = cur already IS target
            logger.info("router: plan %s -> %s = %d hop(s) [路径: %s]",
                        cur, target_id, len(route),
                        " → ".join(str(s.get("name", "?")) for s in route))
            ok, obs, new_cur = self._run_route(route, obs)
            if ok:
                return True, obs           # every hop VERIFIED by region-set identity
            logger.info("router: derail: new_cur=%s cur=%s", new_cur, cur)
            # Derail or lost. Made real progress to a KNOWN different node -> replan
            # there. Otherwise (no progress, or identity UNKNOWN=None) -> BACK hop
            # (dismiss a dialog / ascend one level), verify by ACTUAL identity, replan.
            if new_cur is not None and new_cur != cur:
                cur = new_cur
                continue
            if self._back is not None:
                obs = self._back(obs) or obs
                back_cur = self._identify(obs)
                if back_cur == target_id:
                    return True, obs
                if back_cur and back_cur != cur:
                    cur = back_cur
                    continue
            logger.info("router: no progress + back didn't help at %s — abort to %s",
                        cur, target_id)
            break
        # Last resort: hard reset to root + route from there. _hard_reset_root returns
        # the ACTUAL identified landing (it may reopen to the last page, not root), so
        # only claim success when the landing TRULY equals the target — no optimism.
        if self._hard_reset_root is None:
            return False, obs
        root_id, obs = self._hard_reset_root()
        if root_id is None:
            return False, obs
        if root_id == target_id:
            return True, obs
        route = self.plan_route(root_id, target_id)
        if not route:
            return False, obs
        ok, obs, _cur = self._run_route(route, obs)
        return ok, obs

    def _run_route(self, route: List[Dict[str, Any]], obs: Any) -> Tuple[bool, Any, str]:
        """Execute a planned route hop-by-hop, verifying arrival each hop. Returns
        (ok, obs, current_id_after) — on a derail, ok=False and current_id_after is
        where we ACTUALLY landed so the caller can replan from there."""
        if not route:                       # defensive: empty route = nothing to do
            return True, obs, None
        cur = None
        for step in route:
            obs2 = self._click_button(step["name"], step["region"], obs)
            if obs2 is None:
                logger.info("router: hop click '%s' failed", step["name"])
                return False, obs, cur            # ACTUAL last-confirmed (may be None)
            obs = obs2
            landed = self._identify(obs)
            if landed != step["dst"]:
                # [2026-07-07 用户: 去掉乐观拐杖] NO optimism — report the ACTUAL
                # region-set identity (None = "don't know where I am"), NEVER assume
                # the planned dst. The old `landed or step["dst"]` fallback (a pHash-
                # era crutch for identify() returning None on sparse pages) made the
                # router claim it arrived when it had strayed — the stranded-click
                # desync. Region-set identity is reliable now, so require real proof.
                logger.info("router: hop '%s' expected %s got %s — replan",
                            step["name"], step["dst"], landed)
                return False, obs, landed
            cur = landed
        return True, obs, cur                     # all hops VERIFIED -> cur == dst
