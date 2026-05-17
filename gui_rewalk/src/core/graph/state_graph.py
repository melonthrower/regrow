# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
StateGraph 鈥?directed graph of UI states and transitions.

Implements Design Decisions D1 (skeleton hash with anchor retention), D4 (graph
data structure), and persistence via NetworkX ``node_link_data``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import imagehash
import networkx as nx
from PIL import Image

from .app_filter import UIElement, filter_nodes_for_app
from ...config.config import ANCHOR_TAGS

logger = logging.getLogger("desktopenv.graph.state")

# pHash: Hamming-distance threshold to consider two screenshots the same state.
PHASH_DISTANCE_THRESHOLD = 5

# Bottom-bar height to crop when computing pHash (taskbar).
TASKBAR_CROP_PX = 48

# Element tags whose accessible name identifies a user-facing control.  Passive
# content tags intentionally fall back to tag-only identity so dynamic copy
# (ads, timestamps, recommendations) does not split one functional page into
# many graph nodes.
_NAME_STABLE_TAGS = {
    "alert",
    "button",
    "check-box",
    "combo-box",
    "entry",
    "link",
    "list-item",
    "menu",
    "menu-item",
    "page-tab",
    "push-button",
    "radio-button",
    "row",
    "scroll-bar",
    "scrollbar",
    "slider",
    "switch",
    "tab",
    "table-cell",
    "textfield",
    "textbox",
    "toggle-button",
    "tree-item",
}

_NAME_STABLE_SUFFIXES = (
    "button",
    "item",
    "link",
    "menu",
    "searchbox",
    "tab",
    "textarea",
    "textfield",
    "textbox",
)


def _count_bucket(n: int) -> str:
    """Bucket an element count into a coarse range string.

    This ensures that e.g. 957 cells and 1048 cells hash identically
    (both 鈫?"500+") while genuinely different counts (50 vs 500) differ.
    """
    if n <= 10:
        return str(n)
    if n <= 50:
        return "10+"
    if n <= 100:
        return "50+"
    if n <= 500:
        return "100+"
    return "500+"


def _identity_name_for_state(e: UIElement) -> str:
    """Return the name contribution used by the a11y state hash.

    State identity should be stable for dynamic display content but still
    sensitive to real control-frontier changes.  Anchors are handled
    separately by ``compute_a11y_state_id``; this helper is for the duplicate
    count portion of the skeleton.
    """
    tag = (e.tag or "").lower()
    role = (e.role or "").lower()
    if e.is_input_field:
        return e.name
    if tag in _NAME_STABLE_TAGS or role in _NAME_STABLE_TAGS:
        return e.name
    if any(tag.endswith(suffix) or role.endswith(suffix) for suffix in _NAME_STABLE_SUFFIXES):
        return e.name
    return ""


def _bbox_bucket(value: Any) -> str:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    if n <= 0:
        return "0"
    return str((n // 50) * 50)


def _top_layer_identity_for_state(e: UIElement) -> Tuple:
    extra = getattr(e, "extra", {}) or {}
    tag = str(extra.get("top_layer_tag") or "").lower()
    name = str(extra.get("top_layer_name") or "").strip()
    if not tag and not name:
        return ()
    bbox = extra.get("top_layer_bbox") or {}
    return (
        "top-layer",
        tag,
        name,
        bool(extra.get("top_layer_modal", False)),
        _bbox_bucket(bbox.get("w")),
        _bbox_bucket(bbox.get("h")),
    )


class StateGraph:
    """Directed graph recording (state, action, next_state) transitions."""

    def __init__(self, app_name: str):
        self.graph = nx.DiGraph()
        self.app_name = app_name
        self._action_counter = 0

    # 鈹€鈹€ State identity 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    # Cap for duplicate (tag, name) pairs in skeleton hash.  When a pair
    # appears more than this many times (e.g. 900 table-cells) the exact
    # count is bucketed so that minor fluctuations don't change the hash.
    _SKELETON_DUP_CAP = 10

    @staticmethod
    def compute_a11y_state_id(
        elements: List[UIElement],
    ) -> str:
        """Skeleton hash with anchor retention (D1).

        * Anchor nodes contribute ``(tag, name, text)``.
        * Control nodes contribute ``(tag, name)`` so frontier changes split
          states.
        * Passive content contributes tag-only identity so dynamic copy
          does not split states.
        * To avoid state explosion in apps with variable-count homogeneous
          elements (e.g. spreadsheet cells), duplicate ``(tag, name)``
          pairs beyond ``_SKELETON_DUP_CAP`` are bucketed into coarse
          count ranges instead of being enumerated individually.

        Returns a 16-char hex digest.
        """
        from collections import Counter

        cap = StateGraph._SKELETON_DUP_CAP

        # Count occurrences of each state-identity pair.  Passive content
        # contributes tag-only identity, while real controls keep their names.
        pair_counts: Counter = Counter()
        anchors = []
        top_layers = set()
        for e in elements:
            if e.is_anchor:
                anchors.append((e.tag, e.name, e.text))
            top_layer_identity = _top_layer_identity_for_state(e)
            if top_layer_identity:
                top_layers.add(top_layer_identity)
            pair_counts[(e.tag, _identity_name_for_state(e))] += 1

        # Build canonical list: anchors verbatim, content pairs with
        # capped counts to absorb fluctuations
        canonical = sorted(anchors) + sorted(top_layers)
        for (tag, name), count in sorted(pair_counts.items()):
            if count <= cap:
                # Low-cardinality: include each occurrence
                canonical.extend([(tag, name)] * count)
            else:
                # High-cardinality: bucket the count
                bucket = _count_bucket(count)
                canonical.append((tag, name, f"x{bucket}"))

        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    @staticmethod
    def compute_coarse_signature(elements: List[Dict]) -> str:
        """Tag-only signature that ignores element names/text.

        Two pages with the same set of widget types (and roughly the same
        counts) produce the same signature, even if the displayed content
        (e.g. log timestamps, list items) differs.  Used as a cheap
        pre-filter before asking a VLM whether a new state is a duplicate
        of an already-known one.
        """
        from collections import Counter
        tag_counts: Counter = Counter()
        top_layers = set()
        for e in elements:
            tag = e.get("tag", "") if isinstance(e, dict) else getattr(e, "tag", "")
            tag_counts[tag] += 1
            extra = e.get("extra", {}) if isinstance(e, dict) else getattr(e, "extra", {})
            if not isinstance(extra, dict):
                extra = {}
            top_tag = str(extra.get("top_layer_tag") or "").lower()
            top_name = str(extra.get("top_layer_name") or "").strip()
            if top_tag or top_name:
                bbox = extra.get("top_layer_bbox") or {}
                top_layers.add(
                    (
                        top_tag,
                        top_name,
                        bool(extra.get("top_layer_modal", False)),
                        _bbox_bucket(bbox.get("w") if isinstance(bbox, dict) else 0),
                        _bbox_bucket(bbox.get("h") if isinstance(bbox, dict) else 0),
                    )
                )
        # Bucket counts so minor fluctuations don't matter
        parts = []
        for top_layer in sorted(top_layers):
            parts.append("top-layer:" + ":".join(str(v) for v in top_layer))
        for tag, cnt in sorted(tag_counts.items()):
            parts.append(f"{tag}:{_count_bucket(cnt)}")
        raw = "|".join(parts)
        return hashlib.md5(raw.encode()).hexdigest()[:12]

    @staticmethod
    def compute_visual_state_id(screenshot_bytes: bytes) -> str:
        """pHash fallback for visual-only mode (D1).

        Crops the bottom taskbar and returns the hex string of the pHash.
        """
        img = Image.open(BytesIO(screenshot_bytes))
        w, h = img.size
        cropped = img.crop((0, 0, w, max(1, h - TASKBAR_CROP_PX)))
        return str(imagehash.phash(cropped))

    def visual_state_matches(self, id_a: str, id_b: str) -> bool:
        """Check if two pHash state IDs are within the similarity threshold."""
        def _resolve_visual_hash(state_id: str) -> str:
            data = self.graph.nodes.get(state_id, {}) if state_id in self.graph else {}
            visual_hash = str(data.get("visual_phash") or "").strip()
            return visual_hash or state_id

        id_a = _resolve_visual_hash(id_a)
        id_b = _resolve_visual_hash(id_b)
        try:
            ha = imagehash.hex_to_hash(id_a)
            hb = imagehash.hex_to_hash(id_b)
            return (ha - hb) <= PHASH_DISTANCE_THRESHOLD
        except Exception:
            return id_a == id_b

    def find_matching_visual_state(self, candidate_id: str) -> Optional[str]:
        """Find an existing node whose pHash is close to *candidate_id*."""
        for node_id, data in self.graph.nodes(data=True):
            if "visual" in str(data.get("state_type", "")):
                if self.visual_state_matches(node_id, candidate_id):
                    return node_id
        return None

    def find_coarse_candidates(self, state_id: str) -> List[str]:
        """Find all existing nodes with the same coarse signature as *state_id*.

        Returns a list of node_ids (excluding *state_id* itself) that share
        the same coarse tag-distribution signature.  The caller should compare
        the new state against these candidates (e.g. via VLM) to decide
        whether it is a true duplicate.
        """
        node_data = self.graph.nodes.get(state_id)
        if node_data is None:
            return []
        sig = node_data.get("coarse_sig")
        if not sig:
            return []
        candidates = []
        for nid, data in self.graph.nodes(data=True):
            if nid == state_id:
                continue
            if data.get("coarse_sig") == sig:
                candidates.append(nid)
        return candidates

    # 鈹€鈹€ Node management 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    def add_state(
        self,
        state_id: str,
        elements: List[Dict],
        screenshot_path: str,
        app_name: str,
        action_path_from_root: Optional[List[Dict]] = None,
        state_type: str = "a11y",
    ) -> bool:
        """Add a state node. Returns True if the node was new."""
        if state_id in self.graph:
            self.graph.nodes[state_id]["visit_count"] += 1
            return False

        coarse_sig = StateGraph.compute_coarse_signature(elements)
        self.graph.add_node(
            state_id,
            state_id=state_id,
            state_type=state_type,
            screenshot_path=screenshot_path,
            elements=elements,
            app_name=app_name,
            visit_count=1,
            action_path_from_root=action_path_from_root or [],
            unreachable=False,
            coarse_sig=coarse_sig,
        )
        logger.info(
            "New state %s (type=%s, elements=%d, graph: %d nodes / %d edges)",
            state_id, state_type, len(elements),
            self.graph.number_of_nodes(), self.graph.number_of_edges(),
        )
        return True

    def mark_unreachable(self, state_id: str) -> None:
        if state_id in self.graph:
            self.graph.nodes[state_id]["unreachable"] = True

    # 鈹€鈹€ Edge management 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    def add_transition(
        self,
        src: str,
        dst: str,
        action: Any,
        element_id: str = "",
        element_label: str = "",
        semantic_description: str = "",
    ) -> None:
        """Add a directed edge (transition) from *src* to *dst*.

        ``action`` can be a single action dict or a list of dicts (compound).
        """
        self._action_counter += 1
        self.graph.add_edge(
            src,
            dst,
            action=action if isinstance(action, list) else action,
            element_id=element_id,
            element_label=element_label,
            semantic_description=semantic_description,
            timestamp=time.time(),
            action_index=self._action_counter,
        )

    # 鈹€鈹€ Element visit tracking 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    def get_unvisited_elements(self, state_id: str) -> List[Dict]:
        """Return element dicts that have not yet been visited."""
        if state_id not in self.graph:
            return []
        return [
            e for e in self.graph.nodes[state_id]["elements"]
            if not e.get("visited", False)
        ]

    def mark_element_visited(self, state_id: str, element_id: str) -> None:
        if state_id not in self.graph:
            return
        for e in self.graph.nodes[state_id]["elements"]:
            if e.get("id") == element_id:
                e["visited"] = True
                return

    def unmark_element_visited(self, state_id: str, element_id: str) -> None:
        """Reset an element back to unvisited (e.g. after popup dismissal)."""
        if state_id not in self.graph:
            return
        for e in self.graph.nodes[state_id]["elements"]:
            if e.get("id") == element_id:
                e["visited"] = False
                return

    # 鈹€鈹€ Path finding 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    def find_paths(
        self, src: str, dst: str, max_length: int = 10
    ) -> List[List[str]]:
        """Return all simple paths from *src* to *dst* up to *max_length* edges."""
        if src not in self.graph or dst not in self.graph:
            return []
        return list(
            nx.all_simple_paths(self.graph, src, dst, cutoff=max_length)
        )

    def shortest_path(self, src: str, dst: str) -> Optional[List[str]]:
        try:
            return nx.shortest_path(self.graph, src, dst)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return None

    def find_state_with_unvisited(self) -> Optional[str]:
        """Find any reachable state that still has unvisited elements."""
        for node_id, data in self.graph.nodes(data=True):
            if data.get("unreachable"):
                continue
            if self.get_unvisited_elements(node_id):
                return node_id
        return None

    # 鈹€鈹€ Persistence 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    def save(self, path: str) -> None:
        """Atomically persist the graph as JSON."""
        data = nx.node_link_data(self.graph)
        data["app_name"] = self.app_name
        data["action_counter"] = self._action_counter

        dir_name = os.path.dirname(path) or "."
        os.makedirs(dir_name, exist_ok=True)

        tmp_fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            # Atomic rename
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    @classmethod
    def load(cls, path: str) -> "StateGraph":
        """Load a graph from JSON."""
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        app_name = data.pop("app_name", "unknown")
        action_counter = data.pop("action_counter", 0)

        sg = cls(app_name)
        sg.graph = nx.node_link_graph(data, edges="links")
        sg._action_counter = action_counter
        return sg

    # 鈹€鈹€ Convenience 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    @property
    def num_nodes(self) -> int:
        return self.graph.number_of_nodes()

    @property
    def num_edges(self) -> int:
        return self.graph.number_of_edges()

    def get_action_path(self, state_id: str) -> List[Dict]:
        """Return the ``action_path_from_root`` for a given state."""
        if state_id not in self.graph:
            return []
        return self.graph.nodes[state_id].get("action_path_from_root", [])
