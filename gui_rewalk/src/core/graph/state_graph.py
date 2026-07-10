# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Pure-visual UI state graph and JSON persistence.

The graph deliberately knows nothing about accessibility trees.  Visual state
identity is owned by :mod:`visual_traversal.visual_state`; this module provides
only screenshot fingerprints, node/edge storage, and stable node-link JSON.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from io import BytesIO
from typing import Any, Dict, List, Optional

import imagehash
import networkx as nx
from PIL import Image


logger = logging.getLogger("desktopenv.graph.state")

TASKBAR_CROP_PX = 48
TOP_CROP_PX = 0


def set_visual_crop(top_px: int, bottom_px: int) -> None:
    """Configure platform-specific screenshot hash crop margins."""
    global TOP_CROP_PX, TASKBAR_CROP_PX
    TOP_CROP_PX = max(0, int(top_px))
    TASKBAR_CROP_PX = max(0, int(bottom_px))


def _cropped_image(screenshot_bytes: bytes) -> Image.Image:
    image = Image.open(BytesIO(screenshot_bytes)).convert("RGB")
    width, height = image.size
    top = min(TOP_CROP_PX, max(0, height - 1))
    bottom = max(top + 1, height - TASKBAR_CROP_PX)
    return image.crop((0, top, width, bottom))


class StateGraph:
    """Directed graph of visual UI states and executed transitions."""

    def __init__(self, app_name: str):
        self.graph = nx.DiGraph()
        self.app_name = app_name
        self._action_counter = 0
        self.stop_reason = "incomplete"
        self.abnormal_buttons: List[Dict[str, Any]] = []
        self._live_sync = None

    @staticmethod
    def compute_visual_state_id(screenshot_bytes: bytes) -> str:
        """Return the cropped screenshot perceptual hash."""
        return str(imagehash.phash(_cropped_image(screenshot_bytes)))

    @staticmethod
    def compute_visual_fingerprint(screenshot_bytes: bytes) -> Dict[str, Any]:
        """Return complementary hashes used as persisted visual evidence."""
        original = Image.open(BytesIO(screenshot_bytes)).convert("RGB")
        cropped = _cropped_image(screenshot_bytes)
        width, height = original.size
        return {
            "version": "visual_fingerprint_v1",
            "phash": str(imagehash.phash(cropped)),
            "dhash": str(imagehash.dhash(cropped)),
            "ahash": str(imagehash.average_hash(cropped)),
            "width": width,
            "height": height,
            "crop_top_px": TOP_CROP_PX,
            "crop_bottom_px": TASKBAR_CROP_PX,
        }

    def add_state(
        self,
        state_id: str,
        elements: List[Dict[str, Any]],
        screenshot_path: str,
        app_name: str,
        action_path_from_root: Optional[List[Dict[str, Any]]] = None,
        state_type: str = "visual",
        visual_fingerprint: Optional[Dict[str, Any]] = None,
        page_name: str = "",
    ) -> bool:
        """Add a visual node; return ``True`` only when it is new."""
        if state_id in self.graph:
            node = self.graph.nodes[state_id]
            node["visit_count"] = int(node.get("visit_count", 0)) + 1
            if visual_fingerprint and not node.get("visual_fingerprint"):
                node["visual_fingerprint"] = visual_fingerprint
            if page_name and not node.get("page_name"):
                node["page_name"] = page_name
            return False

        self.graph.add_node(
            state_id,
            state_id=state_id,
            state_type=state_type or "visual",
            screenshot_path=screenshot_path,
            elements=elements,
            app_name=app_name,
            visit_count=1,
            action_path_from_root=list(action_path_from_root or []),
            unreachable=False,
            visual_fingerprint=visual_fingerprint or {},
            page_name=page_name or "",
        )
        logger.info(
            "New visual state %s (elements=%d, graph=%d nodes/%d edges)",
            state_id,
            len(elements),
            self.graph.number_of_nodes(),
            self.graph.number_of_edges(),
        )
        return True

    def mark_unreachable(self, state_id: str) -> None:
        if state_id in self.graph:
            self.graph.nodes[state_id]["unreachable"] = True

    def add_transition(
        self,
        src: str,
        dst: str,
        action: Any,
        element_id: str = "",
        element_label: str = "",
        semantic_description: str = "",
        region: str = "",
        effect_verdict: str = "",
        effect_note: str = "",
        landing_verified: Optional[bool] = None,
        target_page_name: str = "",
    ) -> None:
        """Record one executed visual transition."""
        self._action_counter += 1
        self.graph.add_edge(
            src,
            dst,
            action=action,
            element_id=element_id,
            element_label=element_label,
            semantic_description=semantic_description,
            region=region,
            effect_verdict=effect_verdict,
            effect_note=effect_note,
            landing_verified=landing_verified,
            target_page_name=target_page_name,
            timestamp=time.time(),
            action_index=self._action_counter,
        )

    def record_abnormal_button(
        self,
        *,
        state_id: str,
        element_id: str,
        element_uid: str,
        element_name: str,
        region: str,
        region_id: str,
        reason: str,
        detail: str = "",
        action: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Persist a terminal button failure without fabricating a graph edge."""
        key = (state_id, element_uid or element_id or element_name, reason)
        now = time.time()
        for record in self.abnormal_buttons:
            existing = (
                record.get("state_id", ""),
                record.get("element_uid") or record.get("element_id")
                or record.get("element_name", ""),
                record.get("reason", ""),
            )
            if existing == key:
                record["occurrences"] = int(record.get("occurrences", 1)) + 1
                record["last_timestamp"] = now
                if detail:
                    record["detail"] = detail
                return record
        record = {
            "state_id": state_id,
            "element_id": str(element_id or ""),
            "element_uid": str(element_uid or ""),
            "element_name": str(element_name or ""),
            "region": str(region or ""),
            "region_id": str(region_id or ""),
            "reason": str(reason or "unknown"),
            "detail": str(detail or ""),
            "action": action or {},
            "occurrences": 1,
            "first_timestamp": now,
            "last_timestamp": now,
        }
        self.abnormal_buttons.append(record)
        return record

    def save(self, path: str) -> None:
        """Atomically persist the graph as node-link JSON."""
        if self._live_sync is not None:
            try:
                self._live_sync(self)
            except Exception:
                logger.exception("live_sync before save failed; saving stale snapshot")

        data = nx.node_link_data(self.graph, edges="edges")
        data["app_name"] = self.app_name
        data["action_counter"] = self._action_counter
        data["stop_reason"] = self.stop_reason
        data["abnormal_buttons"] = list(self.abnormal_buttons)

        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, path)
        except Exception:
            if os.path.exists(temporary):
                os.remove(temporary)
            raise

    @classmethod
    def load(cls, path: str) -> "StateGraph":
        """Load current ``edges`` JSON and older ``links`` JSON."""
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)

        app_name = data.pop("app_name", "unknown")
        action_counter = data.pop("action_counter", 0)
        stop_reason = data.pop("stop_reason", "incomplete")
        abnormal_buttons = data.pop("abnormal_buttons", [])
        edges_key = "edges" if "edges" in data else "links"

        graph = cls(app_name)
        graph.graph = nx.node_link_graph(data, edges=edges_key)
        graph._action_counter = int(action_counter or 0)
        graph.stop_reason = str(stop_reason or "incomplete")
        graph.abnormal_buttons = list(abnormal_buttons or [])
        return graph

    @property
    def num_nodes(self) -> int:
        return self.graph.number_of_nodes()

    @property
    def num_edges(self) -> int:
        return self.graph.number_of_edges()
