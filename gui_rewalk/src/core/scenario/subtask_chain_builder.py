"""
Subtask Chain Builder: compose atomic tasks into multi-step subtask chains
by following validated graph edges.

Step 2 of the bottom-up task generation pipeline.

Strategy:
  1. Identify "target atoms" — non-trivial interactions (TYPE, SCROLL, DRAG,
     or stateful CLICKs like toggle/combo-box/check-box).
  2. For each target, build a chain: [navigate to page] + [perform action].
  3. Optionally extend chains by visiting a second nearby target.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

import networkx as nx

from ..graph.state_graph import StateGraph
from .task_atom_extractor import AtomicTask, TaskAtomExtractor

logger = logging.getLogger("desktopenv.scenario.chain_builder")


@dataclass
class SubtaskChain:
    """A validated multi-step subtask composed of atomic tasks."""
    chain_id: str
    description: str
    steps: List[AtomicTask]
    action_types: Set[str] = field(default_factory=set)
    node_path: List[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.action_types:
            self.action_types = {s.action_type for s in self.steps}
        if not self.node_path:
            seen: List[str] = []
            for s in self.steps:
                if not seen or seen[-1] != s.node_id:
                    seen.append(s.node_id)
            self.node_path = seen


# Tags whose CLICK counts as a "stateful" (interesting) action
_STATEFUL_CLICK_TAGS = {"toggle-button", "check-box", "combo-box",
                         "radio-button", "spin-button"}


class SubtaskChainBuilder:
    """Builds subtask chains by following graph edges."""

    def __init__(
        self,
        graph: StateGraph,
        extractor: TaskAtomExtractor,
        atoms_by_node: Dict[str, List[AtomicTask]],
    ):
        self.graph = graph
        self.G = graph.graph
        self.extractor = extractor
        self.atoms = atoms_by_node
        self._counter = 0

    # ── public API ────────────────────────────────────────────────────

    def build_chains(
        self,
        max_nav_depth: int = 2,
        max_chains: int = 200,
    ) -> List[SubtaskChain]:
        targets = self._find_targets()
        logger.info("Target atoms: %d", len(targets))

        chains: List[SubtaskChain] = []

        # single-target chains: one nav step + one action
        for t in targets:
            c = self._single_target_chain(t)
            if c:
                chains.append(c)

        # two-target chains: nav → act → nav → act
        chains.extend(self._two_target_chains(targets))

        # deep path chains: 3-5+ hop journeys from hub nodes to deep targets
        chains.extend(self._build_path_chains(targets))

        chains = self._deduplicate(chains)
        # prioritise diverse action types, then longer chains
        chains.sort(key=lambda c: (len(c.action_types), len(c.steps)),
                    reverse=True)
        if len(chains) > max_chains:
            chains = chains[:max_chains]

        logger.info("Built %d subtask chains", len(chains))
        return chains

    # ── target identification ────────────────────────────────────────

    def _find_targets(self) -> List[AtomicTask]:
        targets: List[AtomicTask] = []
        for atoms in self.atoms.values():
            for a in atoms:
                if a.action_type != "CLICK":
                    # Non-CLICK actions (TYPE, SCROLL, DRAG) are always targets
                    targets.append(a)
                elif a.element_tag in _STATEFUL_CLICK_TAGS:
                    # Stateful CLICK tags (toggle, checkbox, combo-box, etc.)
                    targets.append(a)
                elif (a.affordance_type.startswith("setting")
                      or a.affordance_type == "node_local_shallow"
                      or str(a.function_scope).startswith("node-local")):
                    # Node-local affordances are page-internal targets even
                    # when they do not correspond to a graph transition.
                    targets.append(a)
                elif a.element_tag == "push-button" and a.destination_node:
                    # Navigation push-buttons with known destination
                    targets.append(a)
                elif (a.element_tag == "push-button"
                      and a.vlm_category == "shallow"):
                    # VLM-classified shallow push-buttons (page-internal interaction)
                    targets.append(a)
        return targets

    # ── single-target chains ─────────────────────────────────────────

    def _single_target_chain(self, target: AtomicTask) -> Optional[SubtaskChain]:
        """[nav to target's page] + [target action]."""
        preds = [p for p in self.G.predecessors(target.node_id)
                 if p != target.node_id]
        if not preds:
            # island node — just the action itself
            return self._make(
                steps=[target],
                desc=target.description,
            )

        # pick predecessor that is a different page (prefer one with own atoms)
        best = self._pick_predecessor(preds)
        nav = self._nav_atom(best, target.node_id)
        if not nav:
            return self._make(steps=[target], desc=target.description)

        desc = (f"From {nav.page_name}, {nav.description.lower()}, "
                f"then {target.description.lower()}")
        return self._make(steps=[nav, target], desc=desc)

    # ── two-target chains ────────────────────────────────────────────

    def _two_target_chains(
        self, targets: List[AtomicTask],
    ) -> List[SubtaskChain]:
        """Chains visiting two targets in sequence."""
        by_node: Dict[str, List[AtomicTask]] = {}
        for t in targets:
            by_node.setdefault(t.node_id, []).append(t)

        chains: List[SubtaskChain] = []

        for t1 in targets:
            if not t1.destination_node:
                continue
            t2_list = by_node.get(t1.destination_node, [])
            for t2 in t2_list[:2]:
                # t1's action leads to the page where t2 lives
                desc = f"{t1.description}, then {t2.description.lower()}"
                chains.append(self._make(steps=[t1, t2], desc=desc))
            if len(chains) > 500:
                break

        # Also: explicit A→B→C via edges
        for node_b, b_targets in by_node.items():
            preds = [p for p in self.G.predecessors(node_b)
                     if p != node_b]
            succs_edges = list(self.G.out_edges(node_b, data=True))
            for tb in b_targets[:2]:
                for _, node_c, _ in succs_edges[:10]:
                    if node_c == node_b:
                        continue
                    c_targets = by_node.get(node_c, [])
                    for tc in c_targets[:1]:
                        nav_bc = self._nav_atom(node_b, node_c)
                        if nav_bc:
                            desc = (f"{tb.description} on {tb.page_name}, "
                                    f"then navigate to {tc.page_name} and "
                                    f"{tc.description.lower()}")
                            chains.append(self._make(
                                steps=[tb, nav_bc, tc], desc=desc))
                if len(chains) > 500:
                    break
            if len(chains) > 500:
                break

        return chains

    # ── deep path chains ──────────────────────────────────────────────

    def _find_roots(self) -> List[str]:
        """Identify hub/root nodes with high out-degree (entry points)."""
        scored = []
        for n in self.G.nodes():
            out_deg = self.G.out_degree(n)
            in_deg = self.G.in_degree(n)
            score = out_deg - in_deg * 0.3
            scored.append((score, n))
        scored.sort(reverse=True)
        count = max(3, len(scored) // 10)
        return [n for _, n in scored[:count]]

    def _build_path_chains(
        self, targets: List[AtomicTask],
    ) -> List[SubtaskChain]:
        """Build deep multi-hop chains (3-5+ hops) from roots to deep targets."""
        roots = self._find_roots()
        by_node: Dict[str, List[AtomicTask]] = {}
        for t in targets:
            by_node.setdefault(t.node_id, []).append(t)
        target_nodes = set(by_node.keys())

        chains: List[SubtaskChain] = []
        seen: set = set()

        # Strategy 1: root → deep target via shortest path
        for root in roots:
            try:
                lengths = nx.single_source_shortest_path_length(
                    self.G, root, cutoff=6)
            except Exception:
                continue

            deep = [(dist, node) for node, dist in lengths.items()
                    if dist >= 2 and node in target_nodes]
            deep.sort(reverse=True)

            for dist, dst in deep:
                key = (root, dst)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    path = nx.shortest_path(self.G, root, dst)
                except nx.NetworkXNoPath:
                    continue
                if len(path) < 3:
                    continue

                # Variant A: pure navigation + final action
                ca = self._path_to_chain(path, by_node, mid_actions=False)
                if ca:
                    chains.append(ca)

                # Variant B: navigation + intermediate actions
                if len(path) >= 4:
                    cb = self._path_to_chain(path, by_node, mid_actions=True)
                    if cb:
                        chains.append(cb)

                if len(chains) > 300:
                    break
            if len(chains) > 300:
                break

        # Strategy 2: target → distant target (multi-hop between interesting nodes)
        tnodes = list(target_nodes)
        for i, src_n in enumerate(tnodes):
            if len(chains) > 400:
                break
            for dst_n in tnodes[i + 1:]:
                if src_n == dst_n:
                    continue
                key2 = (src_n, dst_n)
                if key2 in seen:
                    continue
                try:
                    path = nx.shortest_path(self.G, src_n, dst_n)
                except nx.NetworkXNoPath:
                    continue
                if len(path) < 3:
                    continue
                seen.add(key2)
                c = self._path_to_chain(path, by_node, mid_actions=True)
                if c:
                    chains.append(c)
                if len(chains) > 400:
                    break

        logger.info("Deep path chains: %d", len(chains))
        return chains

    def _path_to_chain(
        self,
        path: List[str],
        by_node: Dict[str, List[AtomicTask]],
        mid_actions: bool = False,
    ) -> Optional[SubtaskChain]:
        """Convert a node path into a SubtaskChain with nav steps and actions."""
        steps: List[AtomicTask] = []
        action_descs: List[str] = []

        for i in range(len(path) - 1):
            src, dst = path[i], path[i + 1]

            # Intermediate action at current node (skip starting node)
            if mid_actions and i > 0:
                mid_atoms = by_node.get(src, [])
                if mid_atoms:
                    steps.append(mid_atoms[0])
                    action_descs.append(
                        f"{mid_atoms[0].description} on "
                        f"{mid_atoms[0].page_name}")

            # Navigate to next node
            nav = self._nav_atom(src, dst)
            if nav:
                steps.append(nav)

        # Final target action at destination
        final_atoms = by_node.get(path[-1], [])
        if final_atoms:
            steps.append(final_atoms[0])
            action_descs.append(final_atoms[0].description)

        if len(steps) < 3:
            return None

        # Build description from page sequence
        page_seq: List[str] = []
        for nid in path:
            pn = self.extractor.get_page_name(nid)
            if not pn:
                return None  # skip chains involving unnamed pages
            if not page_seq or page_seq[-1] != pn:
                page_seq.append(pn)

        if action_descs:
            nav_part = " → ".join(page_seq)
            desc = f"Go through {nav_part}: " + "; ".join(action_descs)
        else:
            desc = (f"Navigate from {page_seq[0]} to {page_seq[-1]}")
            if final_atoms:
                desc += f", then {final_atoms[0].description.lower()}"

        return self._make(steps=steps, desc=desc)

    # ── helpers ───────────────────────────────────────────────────────

    def _pick_predecessor(self, preds: List[str]) -> str:
        """Pick a predecessor that itself has interesting atoms."""
        scored = []
        for p in preds:
            patoms = self.atoms.get(p, [])
            score = sum(1 for a in patoms if a.action_type != "CLICK")
            scored.append((score, p))
        scored.sort(reverse=True)
        return scored[0][1]

    def _nav_atom(self, src: str, dst: str) -> Optional[AtomicTask]:
        """Create a navigation AtomicTask for a graph edge src→dst."""
        dst_page = self.extractor.get_page_name(dst)
        if not dst_page:
            return None  # skip navigation to unnamed pages (hash IDs)
        for _, d, edata in self.G.out_edges(src, data=True):
            if d != dst:
                continue
            label = edata.get("element_label", "")
            return AtomicTask(
                node_id=src,
                page_name=self.extractor.get_page_name(src),
                element_id=edata.get("element_id", ""),
                element_name=label,
                element_tag="navigation",
                action_type="CLICK",
                description=f"Navigate to {dst_page}",
                destination_node=dst,
                destination_page=dst_page,
            )
        return None

    def _make(self, steps: List[AtomicTask], desc: str) -> SubtaskChain:
        self._counter += 1
        return SubtaskChain(
            chain_id=f"chain_{self._counter:03d}",
            description=desc,
            steps=steps,
        )

    @staticmethod
    def _deduplicate(chains: List[SubtaskChain]) -> List[SubtaskChain]:
        seen: set = set()
        out: List[SubtaskChain] = []
        for c in chains:
            key = tuple(
                (s.node_id, s.element_id, s.action_type) for s in c.steps)
            if key not in seen:
                seen.add(key)
                out.append(c)
        return out
