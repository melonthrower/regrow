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
    ) -> str:
        """Register a newly discovered state node. Returns state_id."""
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
            logger.info("Registered new state %s for %s (total new: %d)",
                        state_id, app_name, self._new_nodes)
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
        """Register a newly discovered transition."""
        sg = self._ensure_graph(app_name)
        sg.add_transition(
            src=src,
            dst=dst,
            action=action,
            element_label=element_label,
            semantic_description=semantic_description,
        )
        self._new_edges += 1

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
