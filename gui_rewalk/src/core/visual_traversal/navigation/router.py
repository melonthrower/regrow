"""[M1 graph router — §11 grilling 定稿, 2026-07-03] Shortest-hop navigation over
the node-region-button graph, shared by in-traversal backtrack (M1) and, later,
collection navigation (M2). Platform-agnostic: all execution primitives are
INJECTED by the engine, so this module holds only the graph/plan logic.

§11 decisions implemented here:
  Q1  optimize = fewest hops (tie-break by measured edge success — TODO once stats
      are persisted; v1 uses first-found shortest).
  Q2  edge model = button->node. Shared regions expose button inventory on every
      containing node, but Phase 1 routes destinations only from verified direct
      edges on the current source. Cross-host destinations remain pending until
      the later action-sharing protocol verifies their scope.
  Q6  execute = already-at short-circuit -> BFS route -> per-hop (region-scoped
      name resolve + click) -> per-hop identify verify -> derail => replan
      (budget) -> no route/over budget => hard reset + route from root.

The engine always constructs this router. Shared coverage remains region-keyed;
explicit peer-navigation regions may borrow a unique target hint, but the first
real traversal is still identity-verified and then persisted source-locally.
"""
from __future__ import annotations

import logging
import re
from collections import deque
from dataclasses import dataclass
from inspect import Parameter, signature
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_TOK = re.compile(r"[0-9a-z一-鿿]+")


def _norm(s: Optional[str]) -> str:
    return " ".join(_TOK.findall((s or "").lower()))


_PEER_NAVIGATION_ROLES = frozenset({
    "tab bar", "tabbar", "tabs", "bottom navigation", "bottom nav",
    "navigation bar", "nav bar", "navigation sidebar", "nav sidebar",
    "sidebar", "primary navigation",
})

# Back is a platform navigation affordance, not a visual element and not a
# Region member.  The sentinel only gives the verified graph edge a stable key;
# it must never enter element coverage or target grounding.
VIRTUAL_BACK_LABEL = "__NAVIGATE_BACK__"


def _virtual_back_step(source_id: str, effect_kind: str) -> Dict[str, Any]:
    """Describe one verified, regionless platform-navigation hop."""
    return {
        "name": VIRTUAL_BACK_LABEL,
        "region": "",
        "source_region_id": "",
        "effect_kind": effect_kind,
        "provenance": "natural_return",
        "virtual_action": True,
    }


def is_peer_navigation_role(role: Optional[str]) -> bool:
    """Whether a shared region represents peer page selection.

    Overflow/top-app-bar actions are deliberately excluded: their destinations
    are host-relative overlays and must remain pending until clicked locally.
    """
    normalized = " ".join(
        str(role or "").replace("_", " ").replace("-", " ").casefold().split()
    )
    return normalized in _PEER_NAVIGATION_ROLES


def _routing_verified(edge: Dict[str, Any]) -> bool:
    """Whether an observed transition is allowed in the replay route view.

    Schema-v3 edges carry an explicit flag.  Historical graphs predate that
    field, so only their positive landing/effect evidence is accepted; an
    absent/uncertain verdict is never silently upgraded.
    """
    if "routing_verified" in edge:
        return edge.get("routing_verified") is True
    if edge.get("landing_verified") is True:
        return True
    return str(edge.get("effect_verdict") or "").strip().lower() in {
        "success", "verified", "transitioned_consistent"
    }


def _replay_selector_value(edge: Dict[str, Any], key: str) -> str:
    action = edge.get("action") if isinstance(edge.get("action"), dict) else {}
    selector = (action.get("selector")
                if isinstance(action.get("selector"), dict) else {})
    return str(selector.get(key) or edge.get(key) or "")


def _is_router_replayable(edge: Dict[str, Any]) -> bool:
    """VisualRouter can replay one semantic click or one return primitive."""
    if str(edge.get("transition_kind") or "").strip().casefold() \
            == "prerequisite_setup":
        return False
    try:
        if int(edge.get("action_steps", 1) or 1) != 1:
            return False
    except (TypeError, ValueError):
        return False
    sequence = edge.get("action_sequence") or []
    if isinstance(sequence, list) and len(sequence) > 1:
        return False
    action = edge.get("action") if isinstance(edge.get("action"), dict) else {}
    action_type = str(
        action.get("action_type") or action.get("type") or ""
    ).strip().upper()
    effect_kind = str(edge.get("effect_kind") or "").strip().casefold()
    if effect_kind in {"return", "dismiss_overlay"}:
        return action_type in {"BACK", "PRESS"}
    # Empty means a verified legacy topology edge. Other non-click primitives
    # still need a recipe executor and remain unavailable to this router.
    return not action_type or action_type == "CLICK"


def _edge_source_region_id(graph, source: str, edge: Dict[str, Any]) -> str:
    """Resolve a graph-local source region id without polluting portable actions.

    New node artifacts already persist ``region_id`` on elements.  Prefer an
    explicit edge sidecar when present, otherwise bind the edge's element id/name
    back to the source node.  Ambiguous name-only matches fail closed.
    """
    explicit = str(edge.get("source_region_id") or "").strip()
    if explicit:
        return explicit
    if source not in graph:
        return ""
    node = graph.nodes[source]
    elements = node.get("elements", []) if isinstance(node, dict) else []
    wanted_id = str(edge.get("element_id") or "").strip()
    wanted_name = _norm(_replay_selector_value(edge, "element_label"))
    wanted_role = _norm(_replay_selector_value(edge, "region"))
    exact = []
    named = []
    for element in elements or []:
        get = element.get if isinstance(element, dict) else \
            lambda key, default=None: getattr(element, key, default)
        rid = str(get("region_id", "") or "").strip()
        if not rid:
            continue
        ids = {str(get("id", "") or ""), str(get("uid", "") or "")}
        if wanted_id and wanted_id in ids:
            exact.append(rid)
            continue
        if wanted_name and _norm(str(get("name", "") or "")) == wanted_name:
            role = _norm(str(get("region", "") or ""))
            if not wanted_role or not role or role == wanted_role:
                named.append(rid)
    candidates = set(exact or named)
    return next(iter(candidates)) if len(candidates) == 1 else ""


@dataclass(frozen=True)
class RouterClickResult:
    """One Router click result.

    Neither ``not_attempted`` nor dispatch-uncertain ``dispatch_unknown`` permits
    compensating Back. Only ``action_dispatched`` has a reliable post-call result.
    """

    status: str
    observation: Any = None
    reason: str = ""

    @classmethod
    def not_attempted(cls, observation: Any, reason: str) -> "RouterClickResult":
        return cls("not_attempted", observation, reason)

    @classmethod
    def action_dispatched(cls, observation: Any,
                          reason: str = "") -> "RouterClickResult":
        return cls("action_dispatched", observation, reason)

    @classmethod
    def dispatch_unknown(cls, observation: Any,
                         reason: str) -> "RouterClickResult":
        return cls("dispatch_unknown", observation, reason)


class VisualRouter:
    """Fewest-hop router over the node-region-button graph (§11 Q1/Q2/Q6).

    Injected primitives (engine-provided, platform-agnostic):
      identify_fn(obs, expected_state_id=None) -> state_id | None
      click_button_fn(source_id, name, region_id, region_role, obs)
          -> RouterClickResult
      back_fn(obs, source_id=None) -> obs | None      # regionless platform Back
      hard_reset_root_fn() -> (root_id|None, obs)    # last resort, land at app root
    """

    def __init__(self, graph, region_registry, state_data,
                 identify_fn: Callable, click_button_fn: Callable,
                 back_fn: Optional[Callable] = None,
                 hard_reset_root_fn: Optional[Callable] = None,
                 verified_transition_fn: Optional[Callable] = None,
                 replan_budget: int = 3,
                 quarantined_edges: Optional[set] = None):
        self.graph = graph                     # StateGraph (has .graph = networkx DiGraph)
        self.regions = region_registry         # RegionRegistry (._regions: id->Region)
        self.state_data = state_data           # state_id -> {"elements","path",...}
        self._identify = identify_fn
        self._legacy_identify_callback = self._uses_legacy_context_signature(
            identify_fn)
        self._click_button = click_button_fn
        self._legacy_click_callback = self._uses_legacy_click_signature(
            click_button_fn)
        self._back = back_fn
        self._legacy_back_callback = (
            back_fn is not None and self._uses_legacy_context_signature(back_fn))
        self._hard_reset_root = hard_reset_root_fn
        self._record_verified_transition = verified_transition_fn
        self._replan_budget = max(0, int(replan_budget))
        # [2026-07-07 用户 问题1] 串页自纠隔离的 (from,to) 转移集(engine 传引用, 会随
        # 震荡增长)。plan_route 规划时绕开这些反复串页的边。
        self._quarantined = quarantined_edges if quarantined_edges is not None else set()

    @staticmethod
    def _uses_legacy_click_signature(callback: Callable) -> bool:
        """Recognize the old three-argument callback without masking TypeErrors."""
        try:
            params = list(signature(callback).parameters.values())
        except (TypeError, ValueError):
            return False
        if any(param.kind == Parameter.VAR_POSITIONAL for param in params):
            return False
        positional = [param for param in params if param.kind in {
            Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD}]
        return len(positional) <= 3

    @staticmethod
    def _uses_legacy_context_signature(callback: Callable) -> bool:
        """Recognize callbacks that accept only the observation argument."""
        try:
            params = list(signature(callback).parameters.values())
        except (TypeError, ValueError):
            return False
        if any(param.kind == Parameter.VAR_POSITIONAL for param in params):
            return False
        positional = [param for param in params if param.kind in {
            Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD}]
        return len(positional) <= 1

    def _invoke_identify(self, obs: Any, expected_state_id: str = ""):
        if self._legacy_identify_callback:
            return self._identify(obs)
        return self._identify(obs, expected_state_id or None)

    def _invoke_back(self, obs: Any, source_id: str = ""):
        if self._back is None:
            return None
        if self._legacy_back_callback:
            return self._back(obs)
        return self._back(obs, source_id or None)

    def _invoke_click(self, step: Dict[str, Any], obs: Any) -> RouterClickResult:
        if self._legacy_click_callback:
            value = self._click_button(step["name"], step["region"], obs)
        else:
            value = self._click_button(
                step["source_id"], step["name"], step.get("source_region_id", ""),
                step["region"], obs)
        if isinstance(value, RouterClickResult):
            return value
        if value is None:
            return RouterClickResult.not_attempted(obs, "legacy_callback_none")
        return RouterClickResult.action_dispatched(value, "legacy_callback_observation")

    @staticmethod
    def _element_value(element: Any, key: str, default: Any = "") -> Any:
        if isinstance(element, dict):
            return element.get(key, default)
        return getattr(element, key, default)

    def _selected_peer_target(self, region_id: str, label: str) -> Optional[str]:
        """Use a selected tab/sidebar occurrence as a unique target hint."""
        wanted = _norm(label)
        candidates = set()
        for state_id, data in self.state_data.items():
            for element in (data or {}).get("elements", []) or []:
                if str(self._element_value(element, "region_id") or "") != region_id:
                    continue
                if _norm(str(self._element_value(element, "name") or "")) != wanted:
                    continue
                if self._element_value(element, "selected", False) is True:
                    candidates.add(str(state_id))
        return next(iter(candidates)) if len(candidates) == 1 else None

    def _verified_peer_target(self, graph, region_id: str,
                              label: str) -> Optional[str]:
        """Find a unique target verified for this button on another host."""
        wanted = _norm(label)
        candidates = set()
        region = getattr(self.regions, "_regions", {}).get(region_id)
        for source in getattr(region, "seen_on", ()):
            if source not in graph:
                continue
            for _u, target, edge in graph.out_edges(source, data=True):
                if not _routing_verified(edge) or not _is_router_replayable(edge):
                    continue
                if str(edge.get("effect_kind") or "").casefold() in {
                        "return", "dismiss_overlay"}:
                    continue
                if _norm(_replay_selector_value(edge, "element_label")) != wanted:
                    continue
                if _edge_source_region_id(graph, source, edge) != region_id:
                    continue
                candidates.add(str(target))
        return next(iter(candidates)) if len(candidates) == 1 else None

    def has_direct_edge(self, source_id: str, label: str,
                        region_id: str = "") -> bool:
        """Whether this source owns a verified direct action for the control."""
        edge = self.node_out_edges(source_id).get(_norm(label))
        if not edge or edge.get("provenance") != "direct_verified":
            return False
        return not region_id or str(edge.get("source_region_id") or "") == str(region_id)

    # ── Q2 edge model ──────────────────────────────────────────────────────
    def node_out_edges(self, node_id: str) -> Dict[str, Dict[str, Any]]:
        """[§11 Q2 — three-part graph: page → region → button → page]
        A page's out-edges = for every REGION the page contains (region.seen_on ∋
        page, ①), every BUTTON that region contains (region.names, ② — INCLUDING
        ones not yet clicked). A shared occurrence exposes that inventory with
        dst=None and pending provenance; it does not inherit another source's
        destination. Direct verified edges observed from THIS page override it."""
        # StateGraph's compact topology can reference several semantic
        # ActionEdges for the same source/target pair.  Its display attributes
        # are therefore not a replay contract: the most recently observed,
        # unverified action may coexist with an older verified one.  Route from
        # the derived view, which selects a verified ActionEdge representative.
        g = getattr(self.graph, "routing_graph", None)
        if callable(g):
            g = g()
        if g is None:
            # Tiny/legacy graph adapters do not expose a derived route view;
            # retain the explicit per-edge verification filter below.
            g = getattr(self.graph, "graph", None)
        if g is None:
            return {}
        # Shared occurrences expose inventory. Only explicit peer navigation may
        # borrow a unique target hint; host-relative menus stay pending.
        edges: Dict[str, Dict[str, Any]] = {}
        # ①② page → its regions (seen_on) → their buttons (names, incl. unclicked)
        for region_id, r in getattr(self.regions, "_regions", {}).items():
            if node_id not in getattr(r, "seen_on", ()):
                continue
            buttons = getattr(r, "action_names", None)
            if buttons is None:
                buttons = getattr(r, "names", ())
            for btn in buttons:
                k = _norm(btn)
                if not k or k in edges:
                    continue
                edges[k] = {
                    "label": btn, "region": r.role,
                    "source_id": node_id, "source_region_id": region_id,
                    "provenance": "shared_pending", "dst": None,
                }
                if is_peer_navigation_role(getattr(r, "role", "")):
                    inferred = (
                        self._verified_peer_target(g, region_id, btn)
                        or self._selected_peer_target(region_id, btn)
                    )
                    if inferred is not None and inferred != node_id:
                        edges[k].update({
                            "dst": inferred,
                            "provenance": "peer_inferred",
                            "effect_kind": "peer_navigation",
                        })
        # direct out-edges (observed from THIS page) win
        if node_id in g:
            for _u, v, d in g.out_edges(node_id, data=True):
                if not _routing_verified(d):
                    continue
                if not _is_router_replayable(d):
                    continue
                effect_kind = str(d.get("effect_kind") or "forward")
                is_return = effect_kind.casefold() in {
                    "return", "dismiss_overlay"}
                replay_label = (
                    VIRTUAL_BACK_LABEL if is_return else
                    _replay_selector_value(d, "element_label"))
                replay_region = (
                    "" if is_return else _replay_selector_value(d, "region"))
                k = _norm(replay_label)
                if k:
                    edges[k] = {
                        "label": replay_label, "region": replay_region, "dst": v,
                        "source_id": node_id,
                        "source_region_id": _edge_source_region_id(g, node_id, d),
                        "provenance": "direct_verified",
                        "effect_kind": effect_kind,
                    }
        return edges

    def expected_destinations(self, source_id: str,
                              clicked_label: str) -> List[str]:
        """Return the deterministic, verified one-hop arrival candidate set.

        The clicked label's known destination is strongest evidence and is
        therefore first.  The source follows because a click can legitimately
        leave the page unchanged.  Remaining verified/replayable destinations
        are sorted by normalized selector and state id.  ``node_out_edges`` is
        the canonical replay view, so unverified, ambiguous, and recipe-only
        edges never enter this read-only candidate query.
        """
        edges = self.node_out_edges(source_id)
        wanted = _norm(clicked_label)
        ordered: List[str] = []

        direct = edges.get(wanted)
        if direct and direct.get("dst") is not None:
            ordered.append(str(direct["dst"]))
        ordered.append(str(source_id))

        siblings = sorted(
            ((key, str(edge["dst"])) for key, edge in edges.items()
             if edge.get("dst") is not None and key != wanted),
            key=lambda item: (item[0], item[1]),
        )
        ordered.extend(dst for _key, dst in siblings)
        owner = getattr(self, "graph", None)
        graph = getattr(owner, "routing_graph", None)
        graph = graph() if callable(graph) else graph
        if graph is None:
            graph = getattr(owner, "graph", None)
        if graph is not None and source_id in graph:
            ordered.extend(sorted(str(node) for node in graph.predecessors(source_id)))
        return list(dict.fromkeys(ordered))

    # ── Q1 plan ────────────────────────────────────────────────────────────
    def plan_route(self, current: str, target: str) -> Optional[List[Dict[str, Any]]]:
        """BFS fewest-hops over direct verified destinations.

        Shared/pending and registered-but-unexplored buttons (dst=None) are
        skipped. Steps retain source, region, and provenance for the semantic
        execution primitive. None means no known path; [] means already there.
        """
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
                step = {
                    "source_id": node,
                    "source_region_id": e.get("source_region_id", ""),
                    "name": e["label"], "region": e["region"], "dst": dst,
                    "provenance": e.get("provenance", "direct_verified"),
                }
                effect_kind = str(e.get("effect_kind") or "forward")
                if effect_kind != "forward":
                    step["effect_kind"] = effect_kind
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
                    back_source = cur
                    obs = self._invoke_back(obs, back_source) or obs
                    back_cur = self._invoke_identify(obs, target_id)
                    if back_cur and back_cur != back_source:
                        self._persist_verified_hop(
                            back_source, back_cur,
                            _virtual_back_step(
                                back_source,
                                self._back_effect_kind(back_source)))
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
            ok, obs, new_cur, click_status = self._run_route(route, obs)
            if ok:
                return True, obs           # every hop VERIFIED by region-set identity
            logger.info("router: derail: new_cur=%s cur=%s", new_cur, cur)
            # Derail or lost. Made real progress to a KNOWN different node -> replan
            # there. Otherwise (no progress, or identity UNKNOWN=None) -> BACK hop
            # (dismiss a dialog / ascend one level), verify by ACTUAL identity, replan.
            if new_cur is not None and new_cur != cur:
                cur = new_cur
                continue
            if click_status in {"not_attempted", "dispatch_unknown"}:
                logger.info(
                    "router: click status %s at %s; compensating Back is forbidden",
                    click_status, cur)
                break
            if self._back is not None:
                back_source = cur
                obs = self._invoke_back(obs, back_source) or obs
                back_cur = self._invoke_identify(obs, target_id)
                if back_cur and back_cur != back_source:
                    self._persist_verified_hop(
                        back_source, back_cur,
                        _virtual_back_step(
                            back_source,
                            self._back_effect_kind(back_source)))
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
        ok, obs, _cur, _status = self._run_route(route, obs)
        return ok, obs

    def _back_effect_kind(self, source_id: str) -> str:
        data = self.state_data.get(source_id) or {}
        kinds = {
            str(self._element_value(element, "surface_kind") or "").strip().casefold()
            for element in (data.get("elements") or [])
        }
        return "dismiss_overlay" if kinds & {
            "dialog", "popup", "popup_menu", "menu", "overlay", "drawer",
            "bottom_sheet"} \
            else "return"

    def _persist_verified_hop(self, source_id: str, target_id: str,
                              step: Dict[str, Any]) -> None:
        if self._record_verified_transition is None:
            return
        try:
            self._record_verified_transition(source_id, target_id, dict(step))
        except Exception as exc:
            logger.warning("router: failed to persist verified hop %s -> %s: %s",
                           source_id, target_id, exc)

    def _run_route(self, route: List[Dict[str, Any]], obs: Any
                   ) -> Tuple[bool, Any, Optional[str], str]:
        """Execute a planned route hop-by-hop, verifying arrival each hop. Returns
        (ok, obs, current_id_after) — on a derail, ok=False and current_id_after is
        where we ACTUALLY landed so the caller can replan from there."""
        if not route:                       # defensive: empty route = nothing to do
            return True, obs, None, "not_attempted"
        cur = None
        for step in route:
            if str(step.get("effect_kind") or "").casefold() in {
                    "return", "dismiss_overlay"}:
                if self._back is None:
                    return False, obs, cur, "not_attempted"
                value = self._invoke_back(obs, str(step.get("source_id") or ""))
                result = RouterClickResult.action_dispatched(
                    value if value is not None else obs, "return_primitive")
            else:
                result = self._invoke_click(step, obs)
            if result.status == "not_attempted":
                logger.info("router: hop click '%s' not attempted (%s)",
                            step["name"], result.reason)
                return False, result.observation or obs, cur, result.status
            if result.status == "dispatch_unknown":
                logger.info("router: hop click '%s' dispatch unknown (%s)",
                            step["name"], result.reason)
                return False, result.observation or obs, cur, result.status
            if result.status != "action_dispatched":
                logger.info("router: hop click '%s' returned invalid status %s",
                            step["name"], result.status)
                return False, result.observation or obs, cur, "not_attempted"
            obs = result.observation if result.observation is not None else obs
            landed = self._invoke_identify(obs, str(step.get("dst") or ""))
            if landed != step["dst"]:
                # [2026-07-07 用户: 去掉乐观拐杖] NO optimism — report the ACTUAL
                # region-set identity (None = "don't know where I am"), NEVER assume
                # the planned dst. The old `landed or step["dst"]` fallback (a pHash-
                # era crutch for identify() returning None on sparse pages) made the
                # router claim it arrived when it had strayed — the stranded-click
                # desync. Region-set identity is reliable now, so require real proof.
                logger.info("router: hop '%s' expected %s got %s — replan",
                            step["name"], step["dst"], landed)
                return False, obs, landed, result.status
            cur = landed
            if step.get("provenance") != "direct_verified":
                self._persist_verified_hop(step["source_id"], landed, step)
        return True, obs, cur, "action_dispatched"  # all hops VERIFIED -> cur == dst
