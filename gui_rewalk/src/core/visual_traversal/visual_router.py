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
                 replan_budget: int = 3):
        self.graph = graph                     # StateGraph (has .graph = networkx DiGraph)
        self.regions = region_registry         # RegionRegistry (._regions: id->Region)
        self.state_data = state_data           # state_id -> {"elements","path",...}
        self._identify = identify_fn
        self._click_button = click_button_fn
        self._back = back_fn
        self._hard_reset_root = hard_reset_root_fn
        self._replan_budget = max(0, int(replan_budget))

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
                logger.info("router: no path %s -> %s (attempt %d)", cur, target_id, attempt)
                break
            if not route:
                # plan returned [] = cur already IS target (a hop landed on target
                # early, or a BACK/derail resync moved cur to target). An empty
                # route into _run_route does route[-1] on [] -> IndexError (crashed
                # verify18 at 15 nodes). We are there — done.
                return True, obs
            logger.info("router: plan %s -> %s = %d hop(s)", cur, target_id, len(route))
            ok, obs, new_cur = self._run_route(route, obs)
            if ok:
                return True, obs
            logger.info("router: no-progress check: new_cur=%s cur=%s eq=%s back=%s",
                        new_cur, cur, new_cur == cur, self._back is not None)
            if new_cur == cur:
                # No progress: the planned button click did NOT leave this page.
                # The dominant cause is a MODAL/dialog state — a dialog is open over
                # the page, so clicking the sidebar behind it does nothing. §11 Q4
                # BACK hop: press Esc/BACK to close the dialog → the background page,
                # then re-identify and continue from there.
                if self._back is not None:
                    obs = self._back(obs) or obs
                    back_cur = self._identify(obs)
                    if back_cur == target_id:
                        logger.info("router: BACK dismissed dialog → reached target %s",
                                    target_id)
                        return True, obs
                    if back_cur and back_cur != cur:
                        logger.info("router: BACK closed a dialog %s -> %s — continue",
                                    cur, back_cur)
                        cur = back_cur
                        continue
                logger.info("router: no progress + BACK didn't help at %s — abort route "
                            "to %s", cur, target_id)
                break
            # derailed: _run_route synced new_cur to the real landing; replan there
            cur = new_cur
        # no route or over budget → hard reset + route from root (§11 step 3)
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
                return False, obs, cur or step["dst"]
            obs = obs2
            landed = self._identify(obs)
            if landed != step["dst"]:
                logger.info("router: hop '%s' expected %s got %s — replan",
                            step["name"], step["dst"], landed)
                return False, obs, landed or step["dst"]
            cur = landed
        return True, obs, cur or route[-1]["dst"]
