"""
Graph Supplement: register newly discovered states and transitions back
into the state graph during online scenario execution.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from ..graph.state_graph import StateGraph
from ..graph.app_filter import UIElement, filter_nodes_for_app
from ..graph.completion import classify_edge
from .feature_inventory import FeatureInventory

logger = logging.getLogger("desktopenv.scenario.graph_supplement")


def _dicts_to_ui_elements(elements: List[Dict]) -> List[UIElement]:
    """Convert element dicts to UIElement dataclass instances."""
    result = []
    for e in elements:
        result.append(UIElement(
            id=e.get("id", ""),
            tag=e.get("tag", ""),
            name=e.get("name", ""),
            text=e.get("text", ""),
            role=e.get("role", ""),
            screen_x=e.get("screen_x", e.get("bbox", {}).get("x", 0)),
            screen_y=e.get("screen_y", e.get("bbox", {}).get("y", 0)),
            width=e.get("width", e.get("bbox", {}).get("w", 0)),
            height=e.get("height", e.get("bbox", {}).get("h", 0)),
            is_anchor=e.get("is_anchor", False),
            is_input_field=e.get("is_input_field", False),
            visited=e.get("visited", False),
            global_uid=e.get("global_uid", ""),
            # ``extra`` carries top_layer_* / actionable_ancestor_* metadata
            # that ``compute_a11y_state_id`` reads to distinguish overlay
            # states (open menu/modal) from their base page.  Dropping it
            # would make a re-hashed live state collide with the base page.
            extra=e.get("extra", {}) or {},
        ))
    return result


class GraphSupplement:
    """Thin wrapper that registers new states/transitions into StateGraphs."""

    def __init__(
        self,
        graphs: Dict[str, StateGraph],
        inventory: FeatureInventory,
    ):
        self.graphs = graphs            # app_name -> StateGraph
        self.inventory = inventory
        self._new_nodes: int = 0
        self._new_edges: int = 0

    # ── State matching ──────────────────────────────────────────────────

    def match_current_state(
        self,
        app_name: str,
        elements: List[Dict],
    ) -> Optional[str]:
        """Try to match current a11y elements to an existing graph node.

        Returns the state_id if found, None otherwise.
        Also marks the page as covered in the inventory.
        """
        sg = self.graphs.get(app_name)
        if sg is None:
            return None

        try:
            ui_elements = _dicts_to_ui_elements(elements)
            state_id = StateGraph.compute_a11y_state_id(ui_elements)
        except Exception:
            return None

        if state_id in sg.graph:
            self.inventory.mark_page_covered(state_id)
            return state_id
        return None

    # ── Registration ────────────────────────────────────────────────────

    def register_new_state(
        self,
        app_name: str,
        elements: List[Dict],
        screenshot_path: str,
        action_path_from_root: Optional[List[Dict]] = None,
        instance_node: bool = False,
        instance_value: str = "",
        instance_reason: str = "",
    ) -> str:
        """Register a newly discovered state node. Returns state_id.

        When ``instance_node`` is set, the node is flagged as a runtime
        instance page (e.g. a search-results page produced by a concrete
        injected value).  Such nodes are kept reachable for path-finding but
        marked ``no_explore`` so later traversal does not treat their
        data-instance elements as an exploration frontier, and are excluded
        from the capability/feature view.  ``instance_value`` records the
        concrete value that produced it (back-derived from the executed
        action, since runtime parameter injection is not yet wired).
        """
        sg = self._ensure_graph(app_name)
        ui_elements = _dicts_to_ui_elements(elements)
        state_id = StateGraph.compute_a11y_state_id(ui_elements)

        is_new = sg.add_state(
            state_id=state_id,
            elements=elements,
            screenshot_path=screenshot_path,
            app_name=app_name,
            action_path_from_root=action_path_from_root,
        )
        if is_new:
            self._new_nodes += 1
            self.inventory.mark_page_covered(state_id)
            if instance_node:
                node = sg.graph.nodes[state_id]
                node["instance_node"] = True
                node["no_explore"] = True
                node["no_explore_reason"] = "live_instance_page"
                node["instance_value"] = instance_value
                node["instance_reason"] = instance_reason or "live_instance_page"
            logger.info("Registered new state %s for %s (instance=%s, total new: %d)",
                        state_id, app_name, instance_node, self._new_nodes)
        return state_id

    def register_transition(
        self,
        app_name: str,
        src: str,
        dst: str,
        action: Any,
        element_label: str = "",
        semantic_description: str = "",
    ) -> None:
        """Register a newly discovered transition.

        If an edge ``src -> dst`` already exists as an *inferred* edge (added
        during traversal without re-clicking), a live run that just traversed
        it for real upgrades it to this executed ``action`` -- self-healing the
        graph so path-finding can trust the hop.  An already-*executed* edge is
        left untouched (we don't clobber a traversal-recorded action), and a
        genuinely new edge between two known nodes is added as executed.
        """
        sg = self._ensure_graph(app_name)
        healed = False
        if sg.graph.has_edge(src, dst):
            existing_kind = classify_edge(sg.graph.edges[src, dst].get("action"))
            new_kind = classify_edge(action)
            if existing_kind == "executed" and new_kind != "executed":
                return  # never downgrade a verified executed edge
            healed = existing_kind == "inferred" and new_kind == "executed"
        sg.add_transition(
            src=src,
            dst=dst,
            action=action,
            element_label=element_label,
            semantic_description=semantic_description,
        )
        self._new_edges += 1
        if healed:
            logger.info("Healed inferred edge %s -> %s to executed (%s)",
                        src, dst, app_name)

    # ── Persistence ─────────────────────────────────────────────────────

    def save_all_graphs(self, output_dir: str) -> None:
        """Save all graphs to JSON files."""
        os.makedirs(output_dir, exist_ok=True)
        for app_name, sg in self.graphs.items():
            path = os.path.join(output_dir, f"{app_name}_graph.json")
            sg.save(path)
            logger.info("Saved graph for %s: %d nodes, %d edges -> %s",
                        app_name, sg.num_nodes, sg.num_edges, path)

    # ── Helpers ─────────────────────────────────────────────────────────

    def _ensure_graph(self, app_name: str) -> StateGraph:
        """Get or create a StateGraph for the app."""
        if app_name not in self.graphs:
            self.graphs[app_name] = StateGraph(app_name)
            logger.info("Created new graph for %s", app_name)
        return self.graphs[app_name]

    @property
    def stats(self) -> Dict[str, int]:
        return {"new_nodes": self._new_nodes, "new_edges": self._new_edges}
