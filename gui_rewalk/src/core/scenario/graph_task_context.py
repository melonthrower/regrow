"""
Graph task context: derive task-generation annotations from an explored graph.

This module does not change traversal policy.  It reads the existing
StateGraph and derives higher-level signals used by scenario generation:

- recovery actions: known ways to return from a page or modal;
- offscreen targets: actionable elements present in a11y but outside viewport;
- backtrack cases: sibling graph edges where one branch is a plausible wrong
  attempt and another branch is the target path.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set

from ..graph.state_graph import StateGraph

logger = logging.getLogger("desktopenv.scenario.graph_task_context")


@dataclass
class RecoveryAction:
    node_id: str
    action_type: str
    label: str
    source: str
    target_node: str = ""
    cost: int = 1
    element_id: str = ""


@dataclass
class OffscreenTarget:
    node_id: str
    page_name: str
    element_id: str
    label: str
    role: str
    category: str
    bbox: Dict[str, int]
    scroll_direction: str
    distance_px: int
    target_node: str = ""


@dataclass
class BacktrackCase:
    source_node: str
    source_page: str
    wrong_node: str
    wrong_page: str
    wrong_element_id: str
    wrong_label: str
    target_node: str
    target_page: str
    target_element_id: str
    target_label: str
    recovery_action: RecoveryAction
    reason: str
    metrics: Dict[str, int] = field(default_factory=dict)


class GraphTaskContext:
    """Computed task-generation context for one explored graph."""

    def __init__(
        self,
        graph: StateGraph,
        page_names: Optional[Dict[str, str]] = None,
        screen_width: int = 1920,
        screen_height: int = 1080,
    ):
        self.graph = graph
        self.G = graph.graph
        self.page_names = page_names or {}
        self.screen_width = screen_width
        self.screen_height = screen_height
        self.recovery_actions: Dict[str, List[RecoveryAction]] = {}
        self.offscreen_targets: List[OffscreenTarget] = []
        self.backtrack_cases: List[BacktrackCase] = []

    def build(self) -> "GraphTaskContext":
        self.recovery_actions = self._build_recovery_actions()
        self.offscreen_targets = self._build_offscreen_targets()
        self.backtrack_cases = self._build_backtrack_cases()
        self.annotate_graph()
        logger.info(
            "Graph task context: %d recovery nodes, %d offscreen targets, "
            "%d backtrack cases",
            len(self.recovery_actions),
            len(self.offscreen_targets),
            len(self.backtrack_cases),
        )
        return self

    def annotate_graph(self) -> None:
        """Attach derived annotations to graph nodes for executor prompts."""
        for node_id, actions in self.recovery_actions.items():
            if node_id in self.G:
                self.G.nodes[node_id]["recovery_actions"] = [
                    asdict(a) for a in actions[:8]
                ]

        by_node: Dict[str, List[OffscreenTarget]] = {}
        for target in self.offscreen_targets:
            by_node.setdefault(target.node_id, []).append(target)
        for node_id, targets in by_node.items():
            if node_id in self.G:
                self.G.nodes[node_id]["offscreen_targets"] = [
                    asdict(t) for t in targets[:12]
                ]

        by_source: Dict[str, List[BacktrackCase]] = {}
        for case in self.backtrack_cases:
            by_source.setdefault(case.source_node, []).append(case)
        for node_id, cases in by_source.items():
            if node_id in self.G:
                self.G.nodes[node_id]["backtrack_candidates"] = [
                    asdict(c) for c in cases[:8]
                ]

    def to_json(self) -> Dict[str, Any]:
        return {
            "screen_width": self.screen_width,
            "screen_height": self.screen_height,
            "recovery_actions": {
                node_id: [asdict(a) for a in actions]
                for node_id, actions in self.recovery_actions.items()
            },
            "offscreen_targets": [asdict(t) for t in self.offscreen_targets],
            "backtrack_cases": [asdict(c) for c in self.backtrack_cases],
        }

    def _build_recovery_actions(self) -> Dict[str, List[RecoveryAction]]:
        out: Dict[str, List[RecoveryAction]] = {}

        for node_id, ndata in self.G.nodes(data=True):
            actions: List[RecoveryAction] = []

            nav_controls = ndata.get("navigation_controls") or {}
            if isinstance(nav_controls, dict):
                for kind, ctrl in nav_controls.items():
                    if not isinstance(ctrl, dict) or not ctrl.get("found"):
                        continue
                    label = str(ctrl.get("name") or kind).strip() or kind
                    actions.append(RecoveryAction(
                        node_id=node_id,
                        action_type=kind,
                        label=label,
                        source="navigation_controls",
                        cost=1,
                    ))

            for pred, _, edata in self.G.in_edges(node_id, data=True):
                if pred == node_id:
                    continue
                label = str(edata.get("element_label") or "previous page").strip()
                actions.append(RecoveryAction(
                    node_id=node_id,
                    action_type="graph_backtrack",
                    label=f"Return from {self._page_name(node_id)} to {self._page_name(pred)}",
                    source="incoming_graph_edge",
                    target_node=pred,
                    cost=1,
                    element_id=str(edata.get("element_id") or ""),
                ))
                if len(actions) >= 8:
                    break

            if actions:
                out[node_id] = self._dedupe_recovery(actions)
        return out

    def _build_offscreen_targets(self) -> List[OffscreenTarget]:
        out: List[OffscreenTarget] = []
        edge_targets = self._edge_targets_by_element()

        for node_id, ndata in self.G.nodes(data=True):
            for elem in ndata.get("elements", []) or []:
                if not isinstance(elem, dict):
                    continue
                category = str(
                    elem.get("vlm_category") or elem.get("category") or ""
                ).lower()
                if category in {"display", "dangerous"}:
                    continue
                if category and category not in {"navigation", "shallow"}:
                    continue

                bbox = self._element_bbox(elem)
                if not bbox or self._is_visible(bbox):
                    continue

                label = self._element_label(elem)
                if not label:
                    continue
                if label.strip().lower() in {
                    "on", "off", "enabled", "disabled", "selected",
                    "unselected", "true", "false",
                }:
                    continue

                direction, distance = self._scroll_hint(bbox)
                out.append(OffscreenTarget(
                    node_id=node_id,
                    page_name=self._page_name(node_id),
                    element_id=str(elem.get("id") or ""),
                    label=label,
                    role=str(elem.get("role") or elem.get("tag") or ""),
                    category=category or "unknown",
                    bbox=bbox,
                    scroll_direction=direction,
                    distance_px=distance,
                    target_node=edge_targets.get(node_id, {}).get(
                        str(elem.get("id") or ""), ""
                    ),
                ))

        out.sort(key=lambda t: (
            0 if t.target_node else 1,
            0 if t.category == "navigation" else 1,
            t.distance_px,
            t.label.lower(),
        ))
        return out

    def _build_backtrack_cases(self) -> List[BacktrackCase]:
        cases: List[BacktrackCase] = []
        seen: Set[tuple] = set()

        for src in self.G.nodes():
            outgoing = [
                (dst, edata) for _, dst, edata in self.G.out_edges(src, data=True)
                if (
                    dst != src
                    and self._edge_label(edata)
                    and self._is_backtrack_edge_candidate(edata)
                )
            ]
            if len(outgoing) < 2:
                continue

            scored = sorted(
                outgoing,
                key=lambda item: self._edge_score(item[1]),
                reverse=True,
            )
            limit = min(8, len(scored))
            for i in range(limit):
                target_dst, target_edata = scored[i]
                for j in range(limit):
                    if i == j:
                        continue
                    wrong_dst, wrong_edata = scored[j]
                    if wrong_dst == target_dst:
                        continue
                    key = (src, wrong_dst, target_dst)
                    if key in seen:
                        continue
                    seen.add(key)

                    recovery = self._best_recovery(wrong_dst, src)
                    wrong_label = self._edge_label(wrong_edata)
                    target_label = self._edge_label(target_edata)
                    metrics = {
                        "wrong_branch_hops": 1,
                        "recovery_hops": recovery.cost,
                        "target_hops": 1,
                        "optimal_target_distance": 1,
                        "executed_path_hops": 2 + recovery.cost,
                    }
                    metrics["candidate_quality"] = self._case_quality(
                        src, wrong_edata, target_edata
                    )
                    cases.append(BacktrackCase(
                        source_node=src,
                        source_page=self._page_name(src),
                        wrong_node=wrong_dst,
                        wrong_page=self._page_name(wrong_dst),
                        wrong_element_id=str(wrong_edata.get("element_id") or ""),
                        wrong_label=wrong_label,
                        target_node=target_dst,
                        target_page=self._page_name(target_dst),
                        target_element_id=str(target_edata.get("element_id") or ""),
                        target_label=target_label,
                        recovery_action=recovery,
                        reason=(
                            f"'{wrong_label}' is a plausible sibling choice, "
                            f"but the target path is '{target_label}'."
                        ),
                        metrics=metrics,
                    ))
                    break

        cases.sort(
            key=lambda c: (
                -c.metrics.get("candidate_quality", 0),
                c.target_label.lower(),
                c.wrong_label.lower(),
            )
        )
        return cases[:200]

    def _best_recovery(self, node_id: str, source_node: str) -> RecoveryAction:
        for action in self.recovery_actions.get(node_id, []):
            if action.target_node == source_node:
                return action
        for action in self.recovery_actions.get(node_id, []):
            if action.action_type in {"back", "graph_backtrack", "close_modal"}:
                return action
        return RecoveryAction(
            node_id=node_id,
            action_type="navigate_back",
            label="Go back to the previous page",
            source="fallback",
            target_node=source_node,
            cost=1,
        )

    def _edge_targets_by_element(self) -> Dict[str, Dict[str, str]]:
        out: Dict[str, Dict[str, str]] = {}
        for src, dst, edata in self.G.edges(data=True):
            eid = str(edata.get("element_id") or "")
            if eid:
                out.setdefault(src, {})[eid] = dst
        return out

    def _page_name(self, node_id: str) -> str:
        if node_id in self.page_names and self.page_names[node_id]:
            return self.page_names[node_id]
        if node_id in self.G:
            ndata = self.G.nodes[node_id]
            for key in ("visible_content_summary", "page_description"):
                value = str(ndata.get(key) or "").strip()
                if value:
                    return value.split(".")[0].split(",")[0][:80]
            for elem in ndata.get("elements", []) or []:
                if elem.get("tag") in {"heading", "frame"} and elem.get("name"):
                    return str(elem.get("name"))[:80]
        return node_id[:8]

    @staticmethod
    def _dedupe_recovery(actions: List[RecoveryAction]) -> List[RecoveryAction]:
        out: List[RecoveryAction] = []
        seen: Set[tuple] = set()
        for action in actions:
            key = (action.action_type, action.label.lower(), action.target_node)
            if key in seen:
                continue
            seen.add(key)
            out.append(action)
        return out

    @staticmethod
    def _edge_label(edata: Dict[str, Any]) -> str:
        label = str(edata.get("element_label") or "").strip()
        for prefix in ("Click ", "click "):
            if label.startswith(prefix):
                label = label[len(prefix):]
        return label

    @staticmethod
    def _edge_score(edata: Dict[str, Any]) -> float:
        label = GraphTaskContext._edge_label(edata).lower()
        score = 0.0
        if any(token in label for token in ("settings", "search", "add", "open")):
            score += 1.0
        if edata.get("semantic_description"):
            score += 0.5
        if edata.get("element_id"):
            score += 0.3
        return score

    @staticmethod
    def _is_backtrack_edge_candidate(edata: Dict[str, Any]) -> bool:
        label = GraphTaskContext._edge_label(edata).lower()
        if not label:
            return False
        noisy_tokens = {
            "combo-box:", "radio-button:", "check-box:", "toggle-button:",
            "spin-button:", "entry:", "text:", "scroll-bar:", "scroll-pane:",
        }
        if any(token in label for token in noisy_tokens):
            return False
        if len(label) > 90:
            return False
        state_type = str(edata.get("state_change_type") or "").lower()
        if state_type in {"collapse_or_dismiss", "no_op", "visual_noise"}:
            return False
        if edata.get("should_create_node") is False:
            return False
        return True

    def _case_quality(
        self,
        source_node: str,
        wrong_edata: Dict[str, Any],
        target_edata: Dict[str, Any],
    ) -> int:
        source_page = self._page_name(source_node).lower()
        labels = (
            self._edge_label(wrong_edata).lower(),
            self._edge_label(target_edata).lower(),
        )
        quality = min(int(self.G.out_degree(source_node)), 12)
        if "modal" not in source_page and "dialog" not in source_page:
            quality += 5
        if any("label:" in label for label in labels):
            quality += 4
        if any("settings" in label for label in labels):
            quality += 2
        if all("push-button:" in label for label in labels):
            quality += 1
        return quality

    @staticmethod
    def _element_label(elem: Dict[str, Any]) -> str:
        return str(
            elem.get("vlm_semantic_name")
            or elem.get("name")
            or elem.get("text")
            or elem.get("id")
            or ""
        ).strip()

    @staticmethod
    def _element_bbox(elem: Dict[str, Any]) -> Dict[str, int]:
        bbox = elem.get("last_execution_bbox") or elem.get("actionable_ancestor_bbox")
        if not isinstance(bbox, dict):
            bbox = {
                "x": elem.get("screen_x"),
                "y": elem.get("screen_y"),
                "w": elem.get("width"),
                "h": elem.get("height"),
            }
        try:
            return {
                "x": int(bbox.get("x", 0)),
                "y": int(bbox.get("y", 0)),
                "w": int(bbox.get("w", 0)),
                "h": int(bbox.get("h", 0)),
            }
        except Exception:
            return {}

    def _is_visible(self, bbox: Dict[str, int]) -> bool:
        x, y, w, h = bbox["x"], bbox["y"], bbox["w"], bbox["h"]
        if w <= 0 or h <= 0:
            return False
        return (
            x + w > 0
            and y + h > 0
            and x < self.screen_width
            and y < self.screen_height
        )

    def _scroll_hint(self, bbox: Dict[str, int]) -> tuple[str, int]:
        x, y, w, h = bbox["x"], bbox["y"], bbox["w"], bbox["h"]
        if y >= self.screen_height:
            return "down", y - self.screen_height + h
        if y + h <= 0:
            return "up", abs(y + h)
        if x >= self.screen_width:
            return "right", x - self.screen_width + w
        if x + w <= 0:
            return "left", abs(x + w)
        return "down", 0
