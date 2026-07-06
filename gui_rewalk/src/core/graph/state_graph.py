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
from .completion import classify_edge
from ...config.config import ANCHOR_TAGS

logger = logging.getLogger("desktopenv.graph.state")

# pHash: Hamming-distance threshold to consider two screenshots the same state.
PHASH_DISTANCE_THRESHOLD = 5

# Bottom-bar height to crop when computing pHash (taskbar).
TASKBAR_CROP_PX = 48

# Top crop for pHash. 0 on desktop; Android sets the status-bar height here
# (clock/battery icons change between screenshots) via set_visual_crop().
TOP_CROP_PX = 0


def set_visual_crop(top_px: int, bottom_px: int) -> None:
    """Configure platform-specific pHash crop margins (e.g. Android status
    bar on top + gesture nav bar on bottom)."""
    global TOP_CROP_PX, TASKBAR_CROP_PX
    TOP_CROP_PX = max(0, int(top_px))
    TASKBAR_CROP_PX = max(0, int(bottom_px))

# Candidate retrieval is intentionally wider than the hard pHash equality
# threshold.  These candidates are evidence for a later VLM equivalence check,
# not automatic merges.
VISUAL_FINGERPRINT_MIN_SCORE = 0.78
VISUAL_FINGERPRINT_RECALL_MIN_SCORE = 0.72
VISUAL_FINGERPRINT_TOP_K = 4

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
        top = min(TOP_CROP_PX, h - 1)
        cropped = img.crop((0, top, w, max(top + 1, h - TASKBAR_CROP_PX)))
        return str(imagehash.phash(cropped))

    @staticmethod
    def compute_visual_fingerprint(screenshot_bytes: bytes) -> Dict[str, Any]:
        """Return a compact visual fingerprint for nearest-neighbor lookup.

        The fingerprint deliberately combines complementary perceptual hashes:
        pHash is robust to small visual noise, dHash tracks gradients/layout,
        and aHash adds a coarse brightness/layout signal.  It is used to rank
        likely duplicate UI states before asking a VLM for the final decision.
        """
        img = Image.open(BytesIO(screenshot_bytes)).convert("RGB")
        w, h = img.size
        top = min(TOP_CROP_PX, h - 1)
        cropped = img.crop((0, top, w, max(top + 1, h - TASKBAR_CROP_PX)))
        return {
            "version": "visual_fingerprint_v1",
            "phash": str(imagehash.phash(cropped)),
            "dhash": str(imagehash.dhash(cropped)),
            "ahash": str(imagehash.average_hash(cropped)),
            "width": w,
            "height": h,
            "crop_top_px": TOP_CROP_PX,
            "crop_bottom_px": TASKBAR_CROP_PX,
        }

    @staticmethod
    def compare_visual_fingerprints(
        fingerprint_a: Dict[str, Any],
        fingerprint_b: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Compare two visual fingerprints and return a normalized score."""
        weights = {"phash": 0.5, "dhash": 0.3, "ahash": 0.2}
        weighted_score = 0.0
        used_weight = 0.0
        distances: Dict[str, int] = {}
        similarities: Dict[str, float] = {}

        for key, weight in weights.items():
            raw_a = str(fingerprint_a.get(key) or "").strip()
            raw_b = str(fingerprint_b.get(key) or "").strip()
            if not raw_a or not raw_b:
                continue
            try:
                hash_a = imagehash.hex_to_hash(raw_a)
                hash_b = imagehash.hex_to_hash(raw_b)
                distance = hash_a - hash_b
                bit_count = max(1, hash_a.hash.size)
            except Exception:
                continue
            similarity = max(0.0, 1.0 - (float(distance) / float(bit_count)))
            distances[key] = int(distance)
            similarities[key] = round(similarity, 4)
            weighted_score += similarity * weight
            used_weight += weight

        score = weighted_score / used_weight if used_weight else 0.0
        return {
            "score": round(score, 4),
            "distances": distances,
            "similarities": similarities,
        }

    @staticmethod
    def _state_type_family(state_type: Any) -> str:
        value = str(state_type or "").strip().lower()
        if not value:
            return "unknown"
        if "dialog" in value or "modal" in value:
            return "dialog"
        if "overlay" in value or "popover" in value or "menu" in value:
            return "overlay"
        if value.startswith("visual"):
            return "visual"
        if value.startswith("a11y"):
            return "a11y"
        return value

    @staticmethod
    def _top_layer_signature_from_elements(elements: Any) -> str:
        if not isinstance(elements, list):
            return ""
        signatures = set()
        for element in elements:
            if not isinstance(element, dict):
                continue
            extra = element.get("extra") or {}
            if not isinstance(extra, dict):
                continue
            tag = str(extra.get("top_layer_tag") or "").strip().lower()
            name = str(extra.get("top_layer_name") or "").strip().lower()
            if not tag and not name:
                continue
            bbox = extra.get("top_layer_bbox") or {}
            if not isinstance(bbox, dict):
                bbox = {}
            signatures.add(
                "|".join(
                    [
                        tag,
                        name,
                        str(bool(extra.get("top_layer_modal", False))),
                        _bbox_bucket(bbox.get("w")),
                        _bbox_bucket(bbox.get("h")),
                    ]
                )
            )
        return "||".join(sorted(signatures))

    @staticmethod
    def _parent_state_hint(data: Dict[str, Any]) -> str:
        for key in ("visual_parent_state_id", "visual_parent_state", "parent_state_id"):
            value = str(data.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _visual_candidate_cluster_key(data: Dict[str, Any]) -> str:
        """Bucket visually similar nodes so one repeated cluster cannot dominate."""
        return "|".join(
            [
                StateGraph._state_type_family(data.get("state_type")),
                str(data.get("coarse_sig") or ""),
                StateGraph._top_layer_signature_from_elements(data.get("elements")),
                StateGraph._parent_state_hint(data)[:16],
            ]
        )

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

    def _nav_chrome_pairs(self, threshold: float = 0.3) -> set:
        """(tag,name) pairs that appear in >= threshold fraction of nodes.

        These are shared navigation chrome (e.g. the settings sidebar) — they
        are identical across pages and must be excluded when comparing element
        sets, or functionally-different pages look identical. Cached per graph.
        """
        cached = getattr(self, "_nav_chrome_cache", None)
        if cached is not None:
            return cached
        from collections import Counter
        df: Counter = Counter()
        n_nodes = 0
        for _, data in self.graph.nodes(data=True):
            n_nodes += 1
            seen = set()
            for e in data.get("elements", []) or []:
                if isinstance(e, dict) and e.get("name"):
                    seen.add((e.get("tag", ""), e.get("name")))
            for p in seen:
                df[p] += 1
        cutoff = max(3, n_nodes * threshold)
        chrome = {p for p, c in df.items() if c >= cutoff}
        self._nav_chrome_cache = chrome
        return chrome

    def match_live_state(
        self,
        elements: Optional[List] = None,
        screenshot_bytes: Optional[bytes] = None,
        visual_min_score: float = 0.82,
        jaccard_min: float = 0.5,
    ) -> Tuple[Optional[str], str]:
        """Match a live execution observation to a known graph node.

        Layered fallback (D15): exact a11y hash → a11y element-set Jaccard →
        visual fingerprint nearest neighbour. The exact hash is strict (one
        differing element changes the hash); the Jaccard layer tolerates a11y
        drift between exploration and rollout using element *semantics*
        (tag,name), which is far more stable than pixels and distinguishes
        visually-similar-but-functionally-different pages; the visual layer is
        a last resort when the a11y tree is empty/unreliable.

        Returns ``(node_id, confidence)`` where confidence is one of
        ``"exact"`` / ``"jaccard"`` / ``"visual"`` / ``"none"``.
        """
        # Layer 1: exact a11y skeleton hash
        live_pairs = set()
        if elements:
            try:
                sid = StateGraph.compute_a11y_state_id(elements)
                if sid in self.graph:
                    return sid, "exact"
            except Exception:
                pass
            # build live (tag,name) set for Jaccard
            for e in elements:
                name = getattr(e, "name", None)
                tag = getattr(e, "tag", None)
                if name is None and isinstance(e, dict):
                    name, tag = e.get("name"), e.get("tag")
                if name:
                    live_pairs.add((tag or "", name))

        # Layer 2: a11y element-set Jaccard (semantic, drift-tolerant).
        # Exclude shared navigation chrome (elements appearing in >=30% of
        # nodes, e.g. the GNOME settings left sidebar) — those are identical
        # across pages and would make functionally-different pages look alike
        # (raw Jaccard had 398/861 confusable pairs; excluding chrome → 13).
        if live_pairs:
            nav_chrome = self._nav_chrome_pairs()
            live_content = live_pairs - nav_chrome
            if len(live_content) >= 3:
                best_id, best_metric = None, 0.0
                for node_id, data in self.graph.nodes(data=True):
                    node_pairs = set()
                    for e in data.get("elements", []) or []:
                        if isinstance(e, dict) and e.get("name"):
                            node_pairs.add((e.get("tag", ""), e.get("name")))
                    node_content = node_pairs - nav_chrome
                    if not node_content:
                        continue
                    inter = len(live_content & node_content)
                    union = len(live_content | node_content)
                    jac = inter / union if union else 0.0
                    # Coverage: how much of the LIVE page is explained by this
                    # node. Handles the common case where the live a11y tree is
                    # a subset of the explored node (window not maximized / not
                    # scrolled to bottom → fewer elements), e.g. Notifications
                    # live=8 ⊂ graph=17: jaccard=0.47 (misses) but coverage=1.0.
                    cov = inter / len(live_content) if live_content else 0.0
                    # combined score favours either a balanced overlap (jaccard)
                    # or a clean subset (high coverage with enough absolute hits)
                    metric = max(jac, cov if inter >= 3 else 0.0)
                    if metric > best_metric:
                        best_id, best_metric = node_id, metric
                if best_id and best_metric >= jaccard_min:
                    return best_id, "jaccard"

        # Layer 3: visual fingerprint nearest neighbour
        if screenshot_bytes:
            try:
                fp = StateGraph.compute_visual_fingerprint(screenshot_bytes)
            except Exception:
                fp = None
            if fp:
                best_id, best_score = None, 0.0
                for node_id, data in self.graph.nodes(data=True):
                    node_fp = data.get("visual_fingerprint")
                    if not node_fp:
                        continue
                    cmp = StateGraph.compare_visual_fingerprints(fp, node_fp)
                    score = cmp.get("score", 0.0)
                    if score > best_score:
                        best_id, best_score = node_id, score
                if best_id and best_score >= visual_min_score:
                    return best_id, "visual"

        return None, "none"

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

    def find_visual_fingerprint_candidates(
        self,
        fingerprint: Dict[str, Any],
        state_id: str = "",
        top_k: int = VISUAL_FINGERPRINT_TOP_K,
        min_score: float = VISUAL_FINGERPRINT_MIN_SCORE,
        recall_min_score: float = VISUAL_FINGERPRINT_RECALL_MIN_SCORE,
    ) -> List[Dict[str, Any]]:
        """Return diverse visual-neighbor candidates for a possible VLM check.

        Candidate retrieval intentionally has two thresholds: a wider recall
        threshold that keeps lower-scoring but structurally useful neighbors,
        and a preferred threshold recorded in metadata.  The final list is
        cluster-diverse so repeated screenshots of one modal/search state do
        not crowd out an underlying page candidate.
        """
        if not fingerprint:
            return []

        candidate_pool: List[Dict[str, Any]] = []
        current_data = self.graph.nodes.get(state_id, {}) if state_id in self.graph else {}
        current_coarse = current_data.get("coarse_sig")
        current_type = str(current_data.get("state_type") or "")
        current_top_layer = StateGraph._top_layer_signature_from_elements(
            current_data.get("elements")
        )
        current_parent = StateGraph._parent_state_hint(current_data)
        preferred_score = float(min_score)
        recall_score = min(float(min_score), float(recall_min_score))

        for node_id, data in self.graph.nodes(data=True):
            if node_id == state_id:
                continue
            if data.get("app_name") and data.get("app_name") != self.app_name:
                continue
            other_fp = data.get("visual_fingerprint")
            if not isinstance(other_fp, dict) or not other_fp:
                continue
            comparison = StateGraph.compare_visual_fingerprints(fingerprint, other_fp)
            score = float(comparison.get("score") or 0.0)
            if score < recall_score:
                continue
            candidate_top_layer = StateGraph._top_layer_signature_from_elements(
                data.get("elements")
            )
            candidate_parent = StateGraph._parent_state_hint(data)
            candidate_pool.append(
                {
                    "state_id": node_id,
                    "score": round(score, 4),
                    "above_preferred_threshold": bool(score >= preferred_score),
                    "state_type": data.get("state_type", ""),
                    "state_family": StateGraph._state_type_family(data.get("state_type")),
                    "same_coarse_sig": bool(
                        current_coarse and current_coarse == data.get("coarse_sig")
                    ),
                    "same_state_type": bool(
                        current_type and current_type == str(data.get("state_type") or "")
                    ),
                    "same_top_layer": bool(
                        current_top_layer and current_top_layer == candidate_top_layer
                    ),
                    "same_parent_state": bool(
                        current_parent and current_parent == candidate_parent
                    ),
                    "cluster_key": StateGraph._visual_candidate_cluster_key(data),
                    "screenshot_path": data.get("screenshot_path", ""),
                    "phash": other_fp.get("phash", ""),
                    "distances": comparison.get("distances", {}),
                    "similarities": comparison.get("similarities", {}),
                }
            )

        candidate_pool.sort(
            key=lambda item: (
                float(item.get("score") or 0.0),
                bool(item.get("same_coarse_sig")),
                bool(item.get("same_top_layer")),
                bool(item.get("same_parent_state")),
                bool(item.get("same_state_type")),
            ),
            reverse=True,
        )

        limit = max(0, int(top_k))
        selected: List[Dict[str, Any]] = []
        selected_ids = set()
        selected_clusters = set()

        def _add_candidate(item: Dict[str, Any], reason: str) -> None:
            if len(selected) >= limit:
                return
            node_id = item.get("state_id")
            cluster_key = item.get("cluster_key")
            if node_id in selected_ids or cluster_key in selected_clusters:
                return
            enriched = dict(item)
            enriched["selection_reason"] = reason
            selected.append(enriched)
            selected_ids.add(node_id)
            selected_clusters.add(cluster_key)

        if candidate_pool:
            _add_candidate(candidate_pool[0], "best_visual_score")

        lanes = [
            ("same_coarse_signature", lambda item: bool(item.get("same_coarse_sig"))),
            ("same_top_layer", lambda item: bool(item.get("same_top_layer"))),
            ("same_parent_state", lambda item: bool(item.get("same_parent_state"))),
            ("preferred_score_diverse_cluster", lambda item: bool(item.get("above_preferred_threshold"))),
        ]
        for reason, predicate in lanes:
            for candidate in candidate_pool:
                if predicate(candidate):
                    _add_candidate(candidate, reason)
                    break

        for candidate in candidate_pool:
            _add_candidate(candidate, "diverse_visual_cluster")

        return selected

    # 鈹€鈹€ Node management 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

    def add_state(
        self,
        state_id: str,
        elements: List[Dict],
        screenshot_path: str,
        app_name: str,
        action_path_from_root: Optional[List[Dict]] = None,
        state_type: str = "a11y",
        visual_fingerprint: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Add a state node. Returns True if the node was new."""
        if state_id in self.graph:
            self.graph.nodes[state_id]["visit_count"] += 1
            if visual_fingerprint and not self.graph.nodes[state_id].get("visual_fingerprint"):
                self.graph.nodes[state_id]["visual_fingerprint"] = visual_fingerprint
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
            visual_fingerprint=visual_fingerprint or {},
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
        region: str = "",
    ) -> None:
        """Add a directed edge (transition) from *src* to *dst*.

        ``action`` can be a single action dict or a list of dicts (compound).
        ``region`` = the sub-region (role) the clicked button belongs to, so the
        graph router (M1, §11 Q2) can compute "a node's out-edges = the union of its
        regions' button edges": a shared-sidebar edge (e.g. Sound->Sound-page) is
        then inherited by every node that contains that region. Empty when unknown.
        """
        self._action_counter += 1
        self.graph.add_edge(
            src,
            dst,
            action=action if isinstance(action, list) else action,
            element_id=element_id,
            element_label=element_label,
            semantic_description=semantic_description,
            region=region,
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

    def annotate_path(self, path: Optional[List[str]]) -> List[Dict[str, Any]]:
        """Annotate each hop of a node *path* with its edge trust kind.

        Returns one entry per hop: ``{"from", "to", "kind"}`` where ``kind``
        is ``"executed"`` / ``"inferred"`` / ``"other"`` (see
        ``completion.classify_edge``).  Lets a path consumer (e.g. live
        rollout) see which hops were actually executed during traversal vs
        merely inferred and therefore unverified.  The path itself is still
        the shortest over the full graph - this does NOT drop inferred edges.
        Missing edges (path not from this graph) are reported as ``"other"``.
        """
        if not path or len(path) < 2:
            return []
        hops: List[Dict[str, Any]] = []
        for src, dst in zip(path, path[1:]):
            if self.graph.has_edge(src, dst):
                kind = classify_edge(self.graph.edges[src, dst].get("action"))
            else:
                kind = "other"
            hops.append({"from": src, "to": dst, "kind": kind})
        return hops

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
        # Pin the edges key explicitly. NetworkX < 3.something defaulted the
        # edge array key to "links"; 3.6+ defaults to "edges" and warns/changes
        # behavior otherwise. Pinning keeps save/load symmetric across versions.
        data = nx.node_link_data(self.graph, edges="edges")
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
        # Detect which edge key the JSON actually uses. Graphs saved by older
        # code (or older NetworkX) store edges under "links"; newer ones under
        # "edges". Pick whichever is present so we can load both formats.
        edges_key = "edges" if "edges" in data else "links"
        sg.graph = nx.node_link_graph(data, edges=edges_key)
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
