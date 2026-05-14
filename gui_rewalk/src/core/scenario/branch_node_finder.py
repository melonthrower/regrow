"""
Branch Node Finder: identify graph nodes with observable state differences
that can serve as decision points in conditional tasks.

Step 3 of the bottom-up task generation pipeline.

Observable states include:
  - Toggle ON/OFF (toggle-button, check-box)
  - Current dropdown value (combo-box)
  - Selected option (radio-button)
  - Status text (Connected/Disconnected, Enabled/Disabled, ...)
  - Numeric values with units (1000 Mb/s, 75%, ...)
  - Presence/absence (list empty, item exists, ...)
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Set

from ..graph.state_graph import StateGraph

logger = logging.getLogger("desktopenv.scenario.branch_finder")


@dataclass
class BranchPoint:
    """A decision point with an observable condition on a graph node."""
    node_id: str
    page_name: str
    condition: str              # "Bluetooth toggle is ON or OFF"
    condition_type: str         # boolean / value / presence / threshold / state
    observable_element: str     # element name to observe
    element_tag: str
    possible_values: List[str]  # e.g. ["ON", "OFF"]
    screenshot_path: Optional[str] = None


# ── pattern tables ───────────────────────────────────────────────────

_STATEFUL_TAGS: Dict[str, tuple] = {
    # tag -> (condition_type, template, default_values)
    "toggle-button": ("boolean",
                      '"{name}" toggle is ON or OFF',
                      ["ON", "OFF"]),
    "check-box":     ("boolean",
                      '"{name}" is checked or unchecked',
                      ["checked", "unchecked"]),
    "combo-box":     ("value",
                      'Dropdown currently shows "{name}"',
                      []),          # values are dynamic
    "radio-button":  ("value",
                      '"{name}" option is selected or not',
                      ["selected", "not selected"]),
}

_STATE_KEYWORDS: Dict[str, tuple] = {
    # keyword (case-insensitive) -> (condition_type, possible_values)
    "connected":    ("state",    ["Connected", "Disconnected"]),
    "disconnected": ("state",    ["Connected", "Disconnected"]),
    "enabled":      ("state",    ["Enabled", "Disabled"]),
    "disabled":     ("state",    ["Enabled", "Disabled"]),
    "on":           ("boolean",  ["On", "Off"]),
    "off":          ("boolean",  ["On", "Off"]),
    "not set up":   ("presence", ["configured", "Not set up"]),
    "active":       ("state",    ["Active", "Inactive"]),
    "inactive":     ("state",    ["Active", "Inactive"]),
}

_NUMERIC_RE = re.compile(r"\d+\s*(%|Mb/s|GB|MB|KB|Hz|ms|px|dpi)")

# Names to always skip (ubiquitous navigation)
_SKIP_NAMES = {"Primary Menu", "Search", "Settings"}


class BranchNodeFinder:
    """Scans graph nodes for elements with observable variable state."""

    def __init__(
        self,
        graph: StateGraph,
        node_dir: str,
        page_names: Dict[str, str],
        nav_uids: Set[str],
    ):
        self.graph = graph
        self.G = graph.graph
        self.node_dir = node_dir
        self.page_names = page_names
        self.nav_uids = nav_uids

    # ── public API ────────────────────────────────────────────────────

    def find_branches(self) -> List[BranchPoint]:
        branches: List[BranchPoint] = []
        for node_id, ndata in self.G.nodes(data=True):
            elements = ndata.get("elements", [])
            page_name = self.page_names.get(node_id, "")
            screenshot = self._screenshot(node_id)
            branches.extend(
                self._scan_node(node_id, page_name, elements, screenshot))
        branches = self._deduplicate(branches)
        logger.info("Found %d branch points in %d nodes",
                     len(branches),
                     len(set(b.node_id for b in branches)))
        return branches

    # ── per-node scan ────────────────────────────────────────────────

    def _scan_node(
        self,
        node_id: str,
        page_name: str,
        elements: list,
        screenshot: Optional[str],
    ) -> List[BranchPoint]:
        out: List[BranchPoint] = []
        for e in elements:
            if e.get("global_uid", "") in self.nav_uids:
                continue
            tag = e.get("tag", "")
            name = e.get("name", "")
            if not name or name in _SKIP_NAMES:
                continue

            # 1. Stateful element types
            if tag in _STATEFUL_TAGS:
                ctype, tmpl, defaults = _STATEFUL_TAGS[tag]
                cond = tmpl.format(name=name)
                values = defaults if defaults else [name, "other"]
                out.append(BranchPoint(
                    node_id=node_id, page_name=page_name,
                    condition=cond, condition_type=ctype,
                    observable_element=name, element_tag=tag,
                    possible_values=values,
                    screenshot_path=screenshot,
                ))

            # 2. Labels with state-indicating keywords
            if tag == "label":
                name_lower = name.lower()
                for kw, (ctype, values) in _STATE_KEYWORDS.items():
                    if kw in name_lower:
                        out.append(BranchPoint(
                            node_id=node_id, page_name=page_name,
                            condition=f'"{name}" indicates current state',
                            condition_type=ctype,
                            observable_element=name, element_tag=tag,
                            possible_values=values,
                            screenshot_path=screenshot,
                        ))
                        break

            # 3. Labels with numeric/measurable values
            if tag == "label" and _NUMERIC_RE.search(name):
                out.append(BranchPoint(
                    node_id=node_id, page_name=page_name,
                    condition=f'Value "{name}" is above or below a threshold',
                    condition_type="threshold",
                    observable_element=name, element_tag=tag,
                    possible_values=["above threshold", "below threshold"],
                    screenshot_path=screenshot,
                ))
        return out

    # ── helpers ───────────────────────────────────────────────────────

    def _screenshot(self, node_id: str) -> Optional[str]:
        p = os.path.join(self.node_dir, node_id, "screenshot.png")
        return p if os.path.exists(p) else None

    @staticmethod
    def _deduplicate(branches: List[BranchPoint]) -> List[BranchPoint]:
        seen: set = set()
        out: List[BranchPoint] = []
        for b in branches:
            key = (b.node_id, b.observable_element, b.condition_type)
            if key not in seen:
                seen.add(key)
                out.append(b)
        return out
