"""Offline completion analysis for an explored StateGraph.

Pure-function module - operates on a serialized graph (loaded via
``StateGraph.load``) without depending on any live ``ExplorationMemory``
state.  Used both by the offline analyzer CLI and (in a later step) by
``traversal.py`` at end-of-run, so a single implementation is the source
of truth for completion judgement and there is no live/offline drift.

Completion is a 5-bucket partition over the graph nodes:

    executed_reachable        - verified path from root via executed edges
    inferred_only_reachable   - reachable only via inferred edges
    unreachable               - explicitly marked (bfs_backtrack_failed, ...)
    no_explore (explained)    - no_explore_reason in whitelist
    no_explore (unexplained)  - no_explore set but reason missing / unknown

Plus a sanity bucket ``orphan`` for nodes not accounted for by the five
primary buckets above.  The five exclusive buckets plus orphan must sum
to ``graph_nodes``; this is asserted at the end of
``evaluate_completion``.  Membership in ``orphan`` is not by itself a
bug - it can mean either a hard-reset side effect, a blocked path, or a
true integrity warning.  The sub-categories below distinguish the three.

The orphan bucket is further subdivided to make the report actionable:

    disconnected_root_nodes   - other empty-path zero-in-degree nodes
                                (sibling roots created by hard resets;
                                NOT a graph-integrity bug)
    blocked_descendant_nodes  - reachable from the selected root only via
                                paths that pass through an unreachable /
                                no_explore node (a diagnostic, not a bug)
    true_orphan_nodes         - no path of any kind from the selected root
                                (the only sub-category that is a genuine
                                graph-integrity warning)

Status is offline-only: ``complete`` requires every partial-triggering
bucket to be empty.  ``blocked`` is reserved for live runs that observe a
recovery-failure end_reason; the offline analyzer never emits it.
"""

from __future__ import annotations

import logging
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .exploration_memory import is_system_ui_element

logger = logging.getLogger("desktopenv.graph.completion")


# -- no_explore reason whitelist (explained vs unexplained) ------------------
# Reasons in this set are considered legitimate skips and do NOT trigger
# partial.  Anything outside (including empty / missing) is treated as
# unexplained and contributes to partial so we can audit it later.
EXPLAINED_NO_EXPLORE_REASONS: Set[str] = {
    "modal_fade",
    "screenshot_unusable",
    "vlm_classified_dialog",
    "dangerous_action",
}

# -- Filter version (offline_conservative_v1) --------------------------------
FILTER_VERSION = "offline_conservative_v1"
FILTER_RULES: List[str] = [
    "exclude elements with visited=True",
    "exclude is_system_ui_element(element) == True (name blacklist only; "
    "corner-button heuristic skipped because window_rect is not stored "
    "per-node)",
    "do NOT exclude selected / dangerous / record_only / focus-label "
    "(deferred to v2 once candidate pre-filter lands)",
]


# ============================================================================
# Edge classifier
# ============================================================================

def classify_edge(action: Any) -> str:
    """Return ``"inferred"``, ``"executed"``, or ``"other"`` for an edge action.

    Inferred is defined positively (``action.type == "inferred"``).  Anything
    that looks like a real action - a compound list or a dict carrying an
    ``action_type`` / ``type`` - is executed.  Unrecognised shapes return
    ``"other"`` so future schema drift is visible instead of silently
    bucketed into executed.
    """
    if isinstance(action, list) and action:
        return "executed"
    if isinstance(action, dict):
        if action.get("type") == "inferred":
            return "inferred"
        if action.get("action_type") or action.get("type"):
            return "executed"
    return "other"


# ============================================================================
# Reports
# ============================================================================

@dataclass
class PendingNodeEntry:
    state_id: str
    page_name: str
    reachable_via: str          # "executed" | "inferred_only"
    unexplored_count: int
    example_labels: List[str]   # up to 5


@dataclass
class RootCandidate:
    """A node that could plausibly be treated as the graph root.

    ``executed_reachable_if_root`` is the size of the executed-only BFS
    reachable set if this candidate were chosen as the root.  Surfaces
    in the report so readers can see how much the bucket counts depend
    on root selection (the analyzer's selection is conservative on
    purpose - readers should be able to compare).
    """
    state_id: str
    in_degree: int
    visit_count: int
    executed_reachable_if_root: int
    selected: bool
    selection_reason: str


@dataclass
class CompletionReport:
    # -- Status --------------------------------------------------------------
    status: str                 # "complete" | "partial"
    status_reasons: List[str]   # human-readable list of partial triggers
    root_state_id: str

    # -- Node-bucket counts (5 mutually exclusive + orphan sanity bucket) ----
    graph_nodes: int
    executed_reachable_nodes: int
    inferred_only_reachable_nodes: int
    unreachable_nodes: int
    explained_no_explore_nodes: int
    unexplained_no_explore_nodes: int
    orphan_nodes: int

    # -- Edge counts ---------------------------------------------------------
    total_edges: int
    executed_edges: int
    inferred_edges: int
    other_edges: int
    inferred_edge_ratio: float  # inferred / total (0..1)

    # -- Unreachable reason breakdown ----------------------------------------
    unreachable_reasons: Dict[str, int] = field(default_factory=dict)

    # -- No-explore breakdown ------------------------------------------------
    explained_no_explore_reasons: Dict[str, int] = field(default_factory=dict)
    unexplained_no_explore_state_ids: List[str] = field(default_factory=list)

    # -- Pending work --------------------------------------------------------
    verified_nodes: int = 0         # executed_reachable with 0 unexplored
    pending_nodes: int = 0          # any reachable (executed or inferred-only) with >0 unexplored
    unexplored_actionable_count: int = 0  # SUM across all reachable
    pending_breakdown: List[PendingNodeEntry] = field(default_factory=list)

    # -- Orphan sanity warnings (union of the 3 sub-buckets below) ----------
    orphan_state_ids: List[str] = field(default_factory=list)

    # -- Orphan sub-categories ----------------------------------------------
    disconnected_root_nodes: int = 0
    disconnected_root_state_ids: List[str] = field(default_factory=list)
    blocked_descendant_nodes: int = 0
    blocked_descendant_state_ids: List[str] = field(default_factory=list)
    true_orphan_nodes: int = 0
    true_orphan_state_ids: List[str] = field(default_factory=list)

    # -- Root selection transparency ----------------------------------------
    root_candidates: List[RootCandidate] = field(default_factory=list)
    root_selection_reason: str = ""

    # -- Filter self-description --------------------------------------------
    filter: Dict[str, Any] = field(default_factory=dict)


# ============================================================================
# Reachability helpers
# ============================================================================

def _reachable_from(
    graph,                          # networkx DiGraph
    root: str,
    edge_filter: Callable[[Any], bool],
    blocked: Set[str],
) -> Set[str]:
    """BFS from *root* through edges where ``edge_filter(action)`` is True.

    Nodes in *blocked* are not entered and not enqueued.  *root* itself is
    included in the result even when blocked - callers can post-filter.
    """
    if root not in graph:
        return set()
    visited: Set[str] = {root}
    queue: deque = deque([root])
    while queue:
        n = queue.popleft()
        for _, dst, data in graph.out_edges(n, data=True):
            if dst in visited:
                continue
            if dst in blocked:
                continue
            if not edge_filter(data.get("action")):
                continue
            visited.add(dst)
            queue.append(dst)
    return visited


def _collect_empty_path_candidates(graph) -> List[Tuple[str, int, int]]:
    """Return all empty-path nodes as (state_id, in_degree, visit_count)."""
    out: List[Tuple[str, int, int]] = []
    for nid, data in graph.nodes(data=True):
        path = data.get("action_path_from_root", None)
        if isinstance(path, list) and len(path) == 0:
            in_deg = graph.in_degree(nid)
            visits = int(data.get("visit_count", 0) or 0)
            out.append((nid, in_deg, visits))
    return out


def _select_root(
    graph,
    candidates: List[Tuple[str, int, int]],
    override: Optional[str],
) -> Tuple[str, str]:
    """Choose a root state_id from the candidates.  Returns (root, reason).

    Precedence:
      1. CLI / caller override
      2. zero-in-degree empty-path node with highest visit_count
      3. empty-path node (relaxed) with highest visit_count
      4. first node iterated

    A graph may legitimately contain multiple zero-in-degree empty-path
    nodes when hard resets created disconnected sub-components.  The extras
    surface as ``disconnected_root_nodes`` relative to the chosen root.

    Returns empty string + ``"empty_graph"`` if the graph has no nodes.
    """
    if override and override in graph:
        return override, "override (user-supplied)"
    if override:
        logger.warning("Provided root %s not in graph; falling back", override)

    # Tier 1: empty-path AND zero in-edges
    zero_in = [t for t in candidates if t[1] == 0]
    if zero_in:
        zero_in.sort(key=lambda t: (-t[2], t[0]))  # highest visits, then id
        n = len(zero_in)
        if n > 1:
            logger.warning(
                "Graph has %d disconnected components (zero-in-degree roots: %s); "
                "using %s (visit_count=%d).  Other component roots will appear "
                "as disconnected_root_nodes.",
                n, [t[0][:8] for t in zero_in],
                zero_in[0][0][:8], zero_in[0][2],
            )
        reason = (
            f"tier1: highest visit_count among {n} zero-in-degree empty-path "
            f"node{'s' if n > 1 else ''}"
        )
        return zero_in[0][0], reason

    # Tier 2: empty-path with some incoming edges (older runs may have this)
    if candidates:
        cs = sorted(candidates, key=lambda t: (-t[2], t[0]))
        logger.warning(
            "No zero-in-degree root found; falling back to highest-visit "
            "empty-path node %s",
            cs[0][0][:8],
        )
        return cs[0][0], (
            "tier2: highest visit_count among empty-path nodes "
            "(no zero-in-degree candidates)"
        )

    # Tier 3: first node in the graph
    for nid in graph.nodes():
        logger.warning(
            "No empty-path node found; falling back to first iterated node %s",
            nid[:8],
        )
        return nid, "tier3: first iterated node (no empty-path candidates)"
    return "", "empty_graph"


# ============================================================================
# Element-level filter (offline_conservative_v1)
# ============================================================================

def _is_unexplored_actionable(element: Dict[str, Any]) -> bool:
    """offline_conservative_v1 filter - see FILTER_RULES."""
    if element.get("visited", False):
        return False
    # window_rect unavailable in saved graph -> name-blacklist subset still works
    if is_system_ui_element(element, window_rect=None):
        return False
    return True


def _count_unexplored_actionable(
    node_data: Dict[str, Any],
) -> Tuple[int, List[str]]:
    """Return (count, up-to-5 example labels) for one node."""
    elems = node_data.get("elements", []) or []
    surviving = [e for e in elems if _is_unexplored_actionable(e)]
    examples = []
    for e in surviving[:5]:
        label = (e.get("name") or e.get("text") or e.get("tag") or "?").strip()
        if label:
            examples.append(label[:60])
    return len(surviving), examples


def _derive_page_name(node_data: Dict[str, Any]) -> str:
    """Mirror of exploration_logger.derive_page_name without the import."""
    for e in node_data.get("elements", []) or []:
        tag = (e.get("tag", "") or "").lower()
        name = e.get("name", "") or ""
        if tag in ("heading", "frame") and name:
            return name
    app = node_data.get("app_name", "") or ""
    sid = node_data.get("state_id", "") or ""
    if app:
        return f"{app} ({sid[:8]})" if sid else app
    return sid[:8] if sid else "Unknown"


# ============================================================================
# Top-level evaluation
# ============================================================================

def evaluate_completion(
    state_graph,                # StateGraph (we only touch .graph, .app_name)
    root_state_id: Optional[str] = None,
) -> CompletionReport:
    """Build a CompletionReport from a saved StateGraph.

    *root_state_id* is optional; falls back to ``action_path_from_root==[]``
    detection then to the first node.  Empty graph -> returns a report with
    status ``"partial"`` and reason ``empty_graph``.
    """
    G = state_graph.graph

    if G.number_of_nodes() == 0:
        return CompletionReport(
            status="partial",
            status_reasons=["empty_graph"],
            root_state_id="",
            graph_nodes=0,
            executed_reachable_nodes=0,
            inferred_only_reachable_nodes=0,
            unreachable_nodes=0,
            explained_no_explore_nodes=0,
            unexplained_no_explore_nodes=0,
            orphan_nodes=0,
            total_edges=0,
            executed_edges=0,
            inferred_edges=0,
            other_edges=0,
            inferred_edge_ratio=0.0,
            root_selection_reason="empty_graph",
            filter={"version": FILTER_VERSION, "rules": list(FILTER_RULES)},
        )

    candidates_meta = _collect_empty_path_candidates(G)
    root, selection_reason = _select_root(G, candidates_meta, root_state_id)

    # -- Edge classification -------------------------------------------------
    exec_edges = inf_edges = other_edges = 0
    for _, _, data in G.edges(data=True):
        kind = classify_edge(data.get("action"))
        if kind == "executed":
            exec_edges += 1
        elif kind == "inferred":
            inf_edges += 1
        else:
            other_edges += 1
    total_edges = exec_edges + inf_edges + other_edges
    inferred_ratio = (inf_edges / total_edges) if total_edges else 0.0

    # -- Node-level fixed buckets (unreachable + no_explore) -----------------
    unreachable_set: Set[str] = set()
    unreach_reasons: Counter = Counter()
    explained_ne: Set[str] = set()
    unexplained_ne: Set[str] = set()
    explained_ne_reasons: Counter = Counter()

    for nid, data in G.nodes(data=True):
        if data.get("unreachable"):
            unreachable_set.add(nid)
            reason = data.get("unreachable_reason") or "<empty>"
            unreach_reasons[reason] += 1
            continue  # unreachable wins over no_explore for accounting
        if data.get("no_explore"):
            reason = (data.get("no_explore_reason") or "").strip()
            if reason and reason in EXPLAINED_NO_EXPLORE_REASONS:
                explained_ne.add(nid)
                explained_ne_reasons[reason] += 1
            else:
                unexplained_ne.add(nid)

    # -- Reachability via edges ---------------------------------------------
    blocked = unreachable_set | explained_ne | unexplained_ne
    all_reachable = _reachable_from(
        G, root,
        edge_filter=lambda a: classify_edge(a) in ("executed", "inferred"),
        blocked=blocked,
    ) - blocked
    executed_reachable = _reachable_from(
        G, root,
        edge_filter=lambda a: classify_edge(a) == "executed",
        blocked=blocked,
    ) - blocked
    inferred_only_reachable = all_reachable - executed_reachable

    # -- Orphans: in graph but not in any of the 5 buckets ------------------
    all_ids = set(G.nodes())
    accounted = (
        executed_reachable
        | inferred_only_reachable
        | unreachable_set
        | explained_ne
        | unexplained_ne
    )
    orphans = all_ids - accounted

    # -- Orphan sub-classification ------------------------------------------
    # Use an unblocked BFS to distinguish "no path at all" from
    # "path exists but every path goes through a blocked node".
    unblocked_reachable = _reachable_from(
        G, root,
        edge_filter=lambda a: classify_edge(a) in ("executed", "inferred"),
        blocked=set(),
    )
    disconnected_roots: Set[str] = set()
    blocked_descendants: Set[str] = set()
    true_orphans: Set[str] = set()
    for nid in orphans:
        data = G.nodes[nid]
        path = data.get("action_path_from_root", None)
        is_empty_path = isinstance(path, list) and len(path) == 0
        in_deg = G.in_degree(nid)
        if is_empty_path and in_deg == 0:
            disconnected_roots.add(nid)
        elif nid in unblocked_reachable:
            blocked_descendants.add(nid)
        else:
            true_orphans.add(nid)

    # -- Root candidate stats -----------------------------------------------
    # Surface the spread so readers can see how much the bucket counts
    # depend on root selection.  Each candidate's executed_reachable_if_root
    # uses the SAME blocked set as the main analysis (so the comparison
    # is apples-to-apples).
    root_candidates_out: List[RootCandidate] = []
    seen_cand_ids: Set[str] = set()
    for sid, in_deg, visits in candidates_meta:
        er = _reachable_from(
            G, sid,
            edge_filter=lambda a: classify_edge(a) == "executed",
            blocked=blocked,
        )
        er -= blocked
        is_selected = (sid == root)
        sel_reason = selection_reason if is_selected else "not_selected"
        root_candidates_out.append(RootCandidate(
            state_id=sid,
            in_degree=in_deg,
            visit_count=visits,
            executed_reachable_if_root=len(er),
            selected=is_selected,
            selection_reason=sel_reason,
        ))
        seen_cand_ids.add(sid)
    # Edge case: tier-3 fallback picked a non-empty-path node.
    if root and root not in seen_cand_ids:
        er = _reachable_from(
            G, root,
            edge_filter=lambda a: classify_edge(a) == "executed",
            blocked=blocked,
        )
        er -= blocked
        root_data = G.nodes[root]
        root_candidates_out.append(RootCandidate(
            state_id=root,
            in_degree=G.in_degree(root),
            visit_count=int(root_data.get("visit_count", 0) or 0),
            executed_reachable_if_root=len(er),
            selected=True,
            selection_reason=selection_reason,
        ))
    # Sort: selected first, then by executed_reachable_if_root desc
    root_candidates_out.sort(
        key=lambda c: (not c.selected, -c.executed_reachable_if_root, c.state_id)
    )

    # -- Pending / verified accounting --------------------------------------
    pending_entries: List[PendingNodeEntry] = []
    verified = 0
    total_unexplored = 0
    for nid in executed_reachable | inferred_only_reachable:
        data = G.nodes[nid]
        count, examples = _count_unexplored_actionable(data)
        if count > 0:
            total_unexplored += count
            pending_entries.append(PendingNodeEntry(
                state_id=nid,
                page_name=_derive_page_name(data),
                reachable_via=("executed" if nid in executed_reachable else "inferred_only"),
                unexplored_count=count,
                example_labels=examples,
            ))
        elif nid in executed_reachable:
            verified += 1
    pending_entries.sort(key=lambda e: e.unexplored_count, reverse=True)

    # -- Status judgement ---------------------------------------------------
    reasons: List[str] = []
    if unreachable_set:
        reasons.append(f"{len(unreachable_set)} unreachable nodes")
    if inferred_only_reachable:
        reasons.append(
            f"{len(inferred_only_reachable)} inferred-only-reachable nodes"
        )
    if unexplained_ne:
        reasons.append(f"{len(unexplained_ne)} unexplained no_explore nodes")
    if pending_entries:
        reasons.append(
            f"{len(pending_entries)} pending nodes with "
            f"{total_unexplored} unexplored actionable elements"
        )
    if disconnected_roots:
        reasons.append(
            f"{len(disconnected_roots)} disconnected_root nodes "
            f"(hard-reset side effect; other component roots)"
        )
    if blocked_descendants:
        reasons.append(
            f"{len(blocked_descendants)} blocked_descendant nodes "
            f"(reachable only via blocked paths)"
        )
    if true_orphans:
        reasons.append(
            f"{len(true_orphans)} true_orphan nodes (graph-integrity warning)"
        )
    status = "complete" if not reasons else "partial"

    # -- Sanity assertion: 5 exclusive buckets + orphan == graph_nodes ------
    expected_total = (
        len(executed_reachable)
        + len(inferred_only_reachable)
        + len(unreachable_set)
        + len(explained_ne)
        + len(unexplained_ne)
        + len(orphans)
    )
    if expected_total != G.number_of_nodes():
        logger.error(
            "Bucket sum mismatch: %d != graph_nodes %d "
            "(executed=%d inferred=%d unreach=%d expl_ne=%d unexpl_ne=%d orphan=%d)",
            expected_total, G.number_of_nodes(),
            len(executed_reachable), len(inferred_only_reachable),
            len(unreachable_set), len(explained_ne), len(unexplained_ne),
            len(orphans),
        )

    return CompletionReport(
        status=status,
        status_reasons=reasons,
        root_state_id=root,
        graph_nodes=G.number_of_nodes(),
        executed_reachable_nodes=len(executed_reachable),
        inferred_only_reachable_nodes=len(inferred_only_reachable),
        unreachable_nodes=len(unreachable_set),
        explained_no_explore_nodes=len(explained_ne),
        unexplained_no_explore_nodes=len(unexplained_ne),
        orphan_nodes=len(orphans),
        total_edges=total_edges,
        executed_edges=exec_edges,
        inferred_edges=inf_edges,
        other_edges=other_edges,
        inferred_edge_ratio=inferred_ratio,
        unreachable_reasons=dict(unreach_reasons),
        explained_no_explore_reasons=dict(explained_ne_reasons),
        unexplained_no_explore_state_ids=sorted(unexplained_ne),
        verified_nodes=verified,
        pending_nodes=len(pending_entries),
        unexplored_actionable_count=total_unexplored,
        pending_breakdown=pending_entries,
        orphan_state_ids=sorted(orphans),
        disconnected_root_nodes=len(disconnected_roots),
        disconnected_root_state_ids=sorted(disconnected_roots),
        blocked_descendant_nodes=len(blocked_descendants),
        blocked_descendant_state_ids=sorted(blocked_descendants),
        true_orphan_nodes=len(true_orphans),
        true_orphan_state_ids=sorted(true_orphans),
        root_candidates=root_candidates_out,
        root_selection_reason=selection_reason,
        filter={"version": FILTER_VERSION, "rules": list(FILTER_RULES)},
    )
