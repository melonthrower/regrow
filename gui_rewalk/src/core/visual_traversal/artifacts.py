"""Artifact writer — StateGraph-compatible output for the visual traversal.

Mirrors the directory layout produced by the a11y traversal so the existing
``trajectory_composer`` can read it unchanged:

  <output_root>/
  ├── graph.json                 # StateGraph.save() (nx node_link_data)
  ├── screenshots/<state_id>.png
  └── node_artifacts/
      ├── node_index.json
      └── <state_id>/
          ├── screenshot.png
          ├── som_labeled.png    # numbered Set-of-Mark image (visual-only extra)
          ├── elements.json      # detected+named visual elements
          └── state_meta.json    # state_id, state_type, pHash fingerprint, ...

There is no ``a11y.xml`` (this is the whole point of route B); downstream code
treats it as optional.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)


class ArtifactWriter:
    def __init__(self, output_root: str):
        self.root = output_root
        self.screenshots_dir = os.path.join(output_root, "screenshots")
        self.nodes_dir = os.path.join(output_root, "node_artifacts")
        os.makedirs(self.screenshots_dir, exist_ok=True)
        os.makedirs(self.nodes_dir, exist_ok=True)
        self._index: Dict[str, Dict[str, Any]] = {}

    # ── screenshots ──────────────────────────────────────────────────────
    def save_screenshot(self, state_id: str, screenshot_bytes: bytes) -> str:
        path = os.path.join(self.screenshots_dir, f"{state_id}.png")
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(screenshot_bytes)
        return path

    def save_fullpage(self, state_id: str, image_bytes: bytes) -> str:
        """Save a FULL-PAGE composite (STITCH_NODE_IMAGE) to a SEPARATE file and
        return its path. Kept distinct from ``save_screenshot``'s
        ``<state_id>.png`` so the registry's SSIM identity file (the top viewport
        frame) is never overwritten by the tall composite — only the graph / node
        artifact image is upgraded to the full page."""
        path = os.path.join(self.screenshots_dir, f"{state_id}__fullpage.png")
        with open(path, "wb") as f:
            f.write(image_bytes)
        return path

    def save_region_composite(self, state_id: str, role: str, image_bytes: bytes) -> str:
        """[REGION-SCROLL CHANGE 14] Save a scrollable REGION's stitched full composite
        (e.g. the whole nav sidebar) as a per-node artifact, so downstream capability
        synthesis / instruction construction can see the full region, not just the top
        viewport. One file per region role under the node dir."""
        node_dir = os.path.join(self.nodes_dir, state_id)
        os.makedirs(node_dir, exist_ok=True)
        safe = "".join(c if (c.isalnum() or c == "_") else "_" for c in (role or "region").lower())
        path = os.path.join(node_dir, f"region_{safe}.png")
        with open(path, "wb") as f:
            f.write(image_bytes)
        return path

    # ── per-node artifacts ───────────────────────────────────────────────
    def save_node(
        self,
        state_id: str,
        screenshot_bytes: bytes,
        elements: List[Dict[str, Any]],
        visual_fingerprint: Dict[str, Any],
        som_image: Optional[np.ndarray] = None,
        action_path_from_root: Optional[List[Dict[str, Any]]] = None,
        state_type: str = "visual",
        node_local_functions: Optional[List[Dict[str, Any]]] = None,
        page_name: str = "",
    ) -> str:
        node_dir = os.path.join(self.nodes_dir, state_id)
        os.makedirs(node_dir, exist_ok=True)

        with open(os.path.join(node_dir, "screenshot.png"), "wb") as f:
            f.write(screenshot_bytes)

        if som_image is not None:
            try:
                Image.fromarray(som_image).save(os.path.join(node_dir, "som_labeled.png"))
            except Exception as e:
                logger.debug("som image save failed: %s", e)

        with open(os.path.join(node_dir, "elements.json"), "w", encoding="utf-8") as f:
            json.dump(elements, f, ensure_ascii=False, indent=2)

        meta = {
            "state_id": state_id,
            "state_type": state_type,
            "elements_count": len(elements),
            "visual_fingerprint": visual_fingerprint,
            "action_path_from_root": action_path_from_root or [],
            "node_local_functions": node_local_functions or [],
            "page_name": page_name or "",
        }
        with open(os.path.join(node_dir, "state_meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)

        self._index[state_id] = {
            "state_id": state_id,
            "state_type": state_type,
            "elements_count": len(elements),
            "page_name": page_name or "",
        }
        self._flush_index()
        return node_dir

    def _flush_index(self) -> None:
        with open(os.path.join(self.nodes_dir, "node_index.json"), "w", encoding="utf-8") as f:
            json.dump(list(self._index.values()), f, ensure_ascii=False, indent=2)
