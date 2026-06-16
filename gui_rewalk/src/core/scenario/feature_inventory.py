"""
Feature Inventory: extract structured feature maps and open frontiers from
explored state graphs.

Usage (standalone test):
    python -m gui_rewalk.src.core.scenario.feature_inventory \
        --graph_path result/gen_data/Doubao/graphs/0_graph.json \
        --node_dir   result/gen_data/Doubao/0/nodes
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from ..graph.state_graph import StateGraph

logger = logging.getLogger("desktopenv.scenario.inventory")

# Element tags that imply TYPE interaction is possible
INPUT_TAGS = {"entry", "textfield", "text", "searchbox", "password-text",
              "spin-button", "combo-box"}
# Element tags that imply SCROLL interaction is possible
SCROLL_TAGS = {"scroll-bar", "scroll-pane", "viewport"}
# Element names that hint at deeper, unexplored features
DEEP_FEATURE_KEYWORDS = {"more", "advanced", "filter", "sort", "options",
                         "details", "expand", "show all", "view all",
                         "settings", "preferences", "configure"}


@dataclass
class FrontierItem:
    """An unexplored interaction point at the graph boundary."""
    state_id: str
    page_name: str
    element_name: str
    element_tag: str
    frontier_type: str  # "input_unexplored" | "scroll_unexplored" | "deep_feature"
    context: str        # page summary for LLM context


@dataclass
class PageFeature:
    """Feature summary for a single graph node (page)."""
    state_id: str
    page_name: str
    page_summary: str
    possible_tasks: List[str]
    task_affordances: List[str]
    element_names: List[str]
    input_fields: List[str]               # names of input-capable elements
    action_types_present: Set[str]        # action types on outgoing edges
    action_types_possible: Set[str]       # inferred from element tags
    coverage_gaps: List[str]              # human-readable gap descriptions
    connected_pages: List[Tuple[str, str]]  # (target_state_id, edge_label)
    frontier_items: List[FrontierItem] = field(default_factory=list)


@dataclass
class AppFeatures:
    """Aggregated features for one application."""
    app_name: str
    pages: Dict[str, PageFeature] = field(default_factory=dict)  # state_id -> PageFeature
    total_nodes: int = 0
    total_edges: int = 0
    action_type_distribution: Counter = field(default_factory=Counter)
    all_frontier_items: List[FrontierItem] = field(default_factory=list)


class FeatureInventory:
    """Builds a structured feature inventory from one or more state graphs."""

    def __init__(self):
        self._graphs: Dict[str, StateGraph] = {}
        self._node_dirs: Dict[str, str] = {}  # app_name -> node artifact dir
        self._apps: Dict[str, AppFeatures] = {}
        self._covered_pages: Set[str] = set()

    # ── Loading ───────────────────────────────────────────────────────────

    def load_graph(
        self,
        graph_path: str,
        app_name: str,
        node_artifact_dir: Optional[str] = None,
    ) -> None:
        """Load a StateGraph JSON and optional node artifacts."""
        sg = StateGraph.load(graph_path)
        self._graphs[app_name] = sg

        if node_artifact_dir is None:
            # Infer: graphs/0_graph.json -> 0/nodes/
            base = os.path.dirname(os.path.dirname(graph_path))
            idx = os.path.basename(graph_path).split("_")[0]
            node_artifact_dir = os.path.join(base, idx, "nodes")
        self._node_dirs[app_name] = node_artifact_dir

        logger.info("Loaded graph for %s: %d nodes, %d edges (node_dir=%s)",
                     app_name, sg.num_nodes, sg.num_edges, node_artifact_dir)

    # ── Inventory construction ────────────────────────────────────────────

    def build_inventory(self) -> Dict[str, AppFeatures]:
        """Build feature inventory for all loaded graphs."""
        for app_name, sg in self._graphs.items():
            self._apps[app_name] = self._build_app_features(app_name, sg)
        return self._apps

    def _build_app_features(self, app_name: str, sg: StateGraph) -> AppFeatures:
        G = sg.graph
        app = AppFeatures(app_name=app_name,
                          total_nodes=sg.num_nodes,
                          total_edges=sg.num_edges)

        # Collect outgoing action types per node
        node_out_actions: Dict[str, Set[str]] = {}
        node_connections: Dict[str, List[Tuple[str, str]]] = {}
        for src, dst, edata in G.edges(data=True):
            action = edata.get("action", {})
            atype = action.get("action_type", "CLICK") if isinstance(action, dict) else "CLICK"
            app.action_type_distribution[atype] += 1
            node_out_actions.setdefault(src, set()).add(atype)
            label = edata.get("element_label", "")
            node_connections.setdefault(src, []).append((dst, label))

        node_dir = self._node_dirs.get(app_name, "")

        for node_id, ndata in G.nodes(data=True):
            # Skip runtime instance pages (e.g. a "search umbrella" results
            # page registered during live rollout).  They are concrete
            # instances of an already-recorded capability, not new functions,
            # so listing them would inflate the feature view with data
            # instances.  They remain in the graph for path-finding.
            if ndata.get("instance_node"):
                continue
            elements = ndata.get("elements", [])

            # Load page_summary from artifacts if available
            page_summary, possible_tasks = self._load_node_artifacts(
                node_dir, node_id)
            task_affordances = self._summarize_node_local_functions(ndata)

            # Derive page name from summary or heading element
            page_name = self._extract_page_name(page_summary, elements, node_id)

            # D12: prefer synthesized capabilities when available — they give
            # clean human-oriented function names + parameter specs + a short
            # page name, replacing the noisier element-derived view.
            caps = self._load_capabilities(node_dir, node_id)
            if caps:
                if caps["possible_tasks"]:
                    possible_tasks = caps["possible_tasks"]
                if caps["task_affordances"]:
                    task_affordances = caps["task_affordances"]
                cap_page_name = self._extract_page_name(
                    caps["page_name"], elements, node_id)
                if cap_page_name:
                    page_name = cap_page_name

            # Identify element capabilities
            elem_names = [e.get("name", "") for e in elements if e.get("name")]
            input_fields = [
                e.get("name", e.get("tag", ""))
                for e in elements
                if e.get("is_input_field") or e.get("tag", "") in INPUT_TAGS
            ]
            possible_atypes: Set[str] = {"CLICK"}
            if input_fields:
                possible_atypes.add("TYPE")
            if any(e.get("tag", "") in SCROLL_TAGS for e in elements):
                possible_atypes.add("SCROLL")

            # Outgoing action types actually present
            present_atypes = node_out_actions.get(node_id, set())

            # Coverage gaps
            gaps = []
            if "TYPE" in possible_atypes and "TYPE" not in present_atypes:
                gap_fields = ", ".join(input_fields[:3])
                gaps.append(f"Input fields [{gap_fields}] never received TYPE")
            if "SCROLL" in possible_atypes and "SCROLL" not in present_atypes:
                gaps.append("Scrollable content never scrolled")

            # Frontier items
            frontiers: List[FrontierItem] = []
            if "TYPE" in possible_atypes and "TYPE" not in present_atypes:
                for fname in input_fields[:3]:  # Cap to avoid noise
                    frontiers.append(FrontierItem(
                        state_id=node_id,
                        page_name=page_name,
                        element_name=fname,
                        element_tag="input",
                        frontier_type="input_unexplored",
                        context=page_summary[:200] if page_summary else "",
                    ))
            if "SCROLL" in possible_atypes and "SCROLL" not in present_atypes:
                frontiers.append(FrontierItem(
                    state_id=node_id,
                    page_name=page_name,
                    element_name="scrollable_area",
                    element_tag="scroll",
                    frontier_type="scroll_unexplored",
                    context=page_summary[:200] if page_summary else "",
                ))
            # Deep feature hints (unvisited buttons with suggestive names)
            for e in elements:
                ename = (e.get("name", "") or "").lower()
                if (not e.get("visited", True)
                        and any(kw in ename for kw in DEEP_FEATURE_KEYWORDS)
                        and e.get("tag", "") in {"push-button", "toggle-button",
                                                  "menu-item", "label"}):
                    frontiers.append(FrontierItem(
                        state_id=node_id,
                        page_name=page_name,
                        element_name=e.get("name", ""),
                        element_tag=e.get("tag", ""),
                        frontier_type="deep_feature",
                        context=page_summary[:200] if page_summary else "",
                    ))

            pf = PageFeature(
                state_id=node_id,
                page_name=page_name,
                page_summary=page_summary,
                possible_tasks=possible_tasks,
                task_affordances=task_affordances,
                element_names=elem_names,
                input_fields=input_fields,
                action_types_present=present_atypes,
                action_types_possible=possible_atypes,
                coverage_gaps=gaps,
                connected_pages=node_connections.get(node_id, []),
                frontier_items=frontiers,
            )
            app.pages[node_id] = pf
            app.all_frontier_items.extend(frontiers)

        logger.info("App %s: %d pages, %d frontier items, action distribution: %s",
                     app_name, len(app.pages), len(app.all_frontier_items),
                     dict(app.action_type_distribution))
        return app

    def _load_node_artifacts(
        self, node_dir: str, state_id: str,
    ) -> Tuple[str, List[str]]:
        """Load page_summary and possible_tasks from llm_unseen_candidates.json."""
        candidates_path = os.path.join(
            node_dir, state_id, "llm_unseen_candidates.json")
        if os.path.exists(candidates_path):
            try:
                with open(candidates_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return (
                    data.get("page_summary", ""),
                    data.get("possible_tasks", []),
                )
            except Exception:
                pass
        return "", []

    def _load_capabilities(
        self, node_dir: str, state_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Load synthesized page capabilities (D12) if present.

        Returns a dict with keys: page_name, page_breakdown, possible_tasks
        (capability names), task_affordances (param-annotated descriptions).
        None when no page_capabilities.json exists, so callers fall back to
        the older llm_unseen_candidates-derived view.
        """
        cap_path = os.path.join(node_dir, state_id, "page_capabilities.json")
        if not os.path.exists(cap_path):
            return None
        try:
            with open(cap_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None

        caps = data.get("capabilities", []) or []
        possible_tasks: List[str] = []
        affordances: List[str] = []
        for c in caps:
            name = str(c.get("name", "") or "").strip()
            if not name:
                continue
            possible_tasks.append(name)
            p = c.get("param", {}) or {}
            ptype = str(p.get("type", "none") or "none")
            slot = str(p.get("slot", "") or "")
            current = str(p.get("current", "") or "")
            values = [str(v) for v in (p.get("values") or [])]
            if slot:
                opts = list((p.get("element_map") or {}).keys()) or values
                opt_text = ", ".join(opts[:6]) + ("..." if len(opts) > 6 else "")
                affordances.append(f"{name} [{slot}: {opt_text}]")
            elif ptype == "enum" and values:
                opt_text = ", ".join(values[:6]) + ("..." if len(values) > 6 else "")
                affordances.append(f"{name} (options: {opt_text})")
            elif ptype == "boolean":
                affordances.append(f"{name} (current: {current or 'unknown'})")
            elif ptype == "continuous":
                affordances.append(f"{name} (adjustable)")
            else:
                affordances.append(name)
        return {
            "page_name": str(data.get("page_name", "") or ""),
            "page_breakdown": str(data.get("page_breakdown", "") or ""),
            "possible_tasks": possible_tasks,
            "task_affordances": affordances,
        }

    @staticmethod
    def _summarize_node_local_functions(ndata: Dict[str, Any]) -> List[str]:
        """Summarize node-local affordances for scenario generation prompts."""
        functions = (
            ndata.get("node_local_functions")
            or ndata.get("shallow_node_local_functions")
            or []
        )
        summaries: List[str] = []
        seen: Set[str] = set()
        for fn in functions:
            if not isinstance(fn, dict):
                continue
            scope = str(fn.get("function_scope", "") or "").strip().lower()
            category = str(fn.get("vlm_category", "") or "").strip().lower()
            group_type = str(fn.get("list_group_type", "") or "").strip().lower()
            if scope == "node-local-group":
                continue

            label = str(
                fn.get("control_label")
                or fn.get("name")
                or fn.get("element_name")
                or ""
            ).strip()
            current = str(
                fn.get("current_value")
                or fn.get("option_value")
                or fn.get("text")
                or ""
            ).strip()
            options = FeatureInventory._dedupe_strings(
                fn.get("option_values") or fn.get("options") or []
            )

            summary = ""
            if scope == "node-local-visible-setting" or group_type == "value_option_group":
                if label and options:
                    opt_text = ", ".join(options[:6])
                    more = "..." if len(options) > 6 else ""
                    if current:
                        summary = f'Set {label} (current: {current}; options: {opt_text}{more})'
                    else:
                        summary = f'Set {label} (options: {opt_text}{more})'
                elif label:
                    summary = f'Change {label}'
            elif scope == "node-local-value-option" or group_type == "value_option":
                value = current or label
                if value:
                    summary = f'Select {value}'
            elif category == "shallow" or scope.startswith("node-local"):
                if label:
                    summary = f'Use {label}'

            key = summary.lower()
            if summary and key not in seen:
                seen.add(key)
                summaries.append(summary)
            if len(summaries) >= 20:
                break
        return summaries

    @staticmethod
    def _dedupe_strings(values: Any) -> List[str]:
        if not isinstance(values, list):
            values = [values] if values else []
        seen: Set[str] = set()
        result: List[str] = []
        for value in values:
            text = str(value or "").strip()
            key = text.lower()
            if not text or key in seen:
                continue
            seen.add(key)
            result.append(text)
        return result

    @staticmethod
    def _extract_page_name(
        page_summary: str,
        elements: List[Dict],
        fallback: str,
    ) -> str:
        """Derive a short page name from the summary or heading elements."""
        if page_summary:
            # Take the first clause (up to first period or comma)
            first = page_summary.split(".")[0].split(",")[0]
            if len(first) <= 80:
                return first.strip()
            return first[:80].strip() + "..."
        # Fallback: look for heading elements
        for e in elements:
            if e.get("tag") in ("heading", "frame") and e.get("name"):
                return e["name"]
        return ""  # no meaningful name found; avoid exposing hash IDs

    # ── Querying ──────────────────────────────────────────────────────────

    @property
    def apps(self) -> Dict[str, AppFeatures]:
        return self._apps

    @property
    def graphs(self) -> Dict[str, StateGraph]:
        return self._graphs

    def get_all_frontier_items(self) -> List[FrontierItem]:
        """All frontier items across all apps."""
        items = []
        for app in self._apps.values():
            items.extend(app.all_frontier_items)
        return items

    def get_uncovered_pages(self) -> List[Tuple[str, str, str]]:
        """Return (app_name, state_id, page_name) for uncovered pages."""
        uncovered = []
        for app_name, app in self._apps.items():
            for sid, pf in app.pages.items():
                if sid not in self._covered_pages:
                    uncovered.append((app_name, sid, pf.page_name))
        return uncovered

    def mark_page_covered(self, state_id: str) -> None:
        self._covered_pages.add(state_id)

    # ── Prompt formatting ─────────────────────────────────────────────────

    def get_prompt_summary(self, max_tokens: int = 4000) -> str:
        """Format the inventory as a structured text block for LLM."""
        lines = []
        for app_name, app in self._apps.items():
            lines.append(f"APP: {app_name} ({app.total_nodes} pages, "
                         f"{app.total_edges} edges)")
            lines.append(f"  Action types used: "
                         f"{dict(app.action_type_distribution)}")

            # Group pages by connectivity (show top-level first)
            for sid, pf in app.pages.items():
                tasks_str = "; ".join(pf.possible_tasks[:2]) if pf.possible_tasks else "N/A"
                aff_str = "; ".join(pf.task_affordances[:4]) if pf.task_affordances else "none"
                inputs_str = (", ".join(pf.input_fields[:3])
                              if pf.input_fields else "none")
                gaps_str = "; ".join(pf.coverage_gaps) if pf.coverage_gaps else "none"
                connections = len(pf.connected_pages)

                lines.append(f"  [{pf.page_name}] (id={sid[:8]})")
                lines.append(f"    Tasks: {tasks_str}")
                lines.append(f"    Node-local affordances: {aff_str}")
                lines.append(f"    Input fields: {inputs_str}")
                lines.append(f"    Coverage gaps: {gaps_str}")
                lines.append(f"    Connections: {connections} outgoing edges")

            # Frontier summary
            if app.all_frontier_items:
                lines.append(f"\n  OPEN FRONTIERS ({len(app.all_frontier_items)} items):")
                by_type = Counter(fi.frontier_type for fi in app.all_frontier_items)
                for ft, count in by_type.items():
                    lines.append(f"    {ft}: {count}")
                for fi in app.all_frontier_items[:10]:
                    lines.append(f"    - [{fi.frontier_type}] {fi.page_name} / "
                                 f"{fi.element_name}")

            lines.append("")

        text = "\n".join(lines)
        # Rough truncation if too long
        if len(text) > max_tokens * 4:
            text = text[:max_tokens * 4] + "\n... (truncated)"
        return text

    def get_frontier_prompt(self) -> str:
        """Format frontier items for the frontier predictor LLM."""
        lines = []
        for app_name, app in self._apps.items():
            if not app.all_frontier_items:
                continue
            lines.append(f"APP: {app_name}")
            for fi in app.all_frontier_items:
                lines.append(f"  [{fi.frontier_type}] Page: {fi.page_name}")
                lines.append(f"    Element: {fi.element_name} ({fi.element_tag})")
                if fi.context:
                    lines.append(f"    Context: {fi.context}")
        return "\n".join(lines)


# ── CLI test ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    import sys

    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    parser = argparse.ArgumentParser(description="Feature Inventory Builder")
    parser.add_argument("--graph_path", required=True)
    parser.add_argument("--app_name", default="setting")
    parser.add_argument("--node_dir", default=None,
                        help="Node artifact dir (auto-inferred if omitted)")
    args = parser.parse_args()

    inv = FeatureInventory()
    inv.load_graph(args.graph_path, args.app_name, args.node_dir)
    inv.build_inventory()

    # Print summary
    print("=" * 60)
    print("FEATURE INVENTORY SUMMARY")
    print("=" * 60)
    print(inv.get_prompt_summary(max_tokens=8000))

    # Print frontier items
    frontiers = inv.get_all_frontier_items()
    print(f"\n{'=' * 60}")
    print(f"OPEN FRONTIER ITEMS: {len(frontiers)}")
    print("=" * 60)
    by_type = Counter(fi.frontier_type for fi in frontiers)
    for ft, cnt in by_type.items():
        print(f"  {ft}: {cnt}")
    for fi in frontiers[:20]:
        print(f"  [{fi.frontier_type}] {fi.page_name} / {fi.element_name}")

    # Print uncovered pages
    uncovered = inv.get_uncovered_pages()
    print(f"\nUncovered pages: {len(uncovered)}")
