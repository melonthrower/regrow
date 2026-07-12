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

import copy
import json
import logging
import os
import tempfile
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
        index_path = os.path.join(self.nodes_dir, "node_index.json")
        if os.path.isfile(index_path):
            try:
                with open(index_path, "r", encoding="utf-8") as stream:
                    stored = json.load(stream)
                rows = stored.values() if isinstance(stored, dict) else stored
                self._index = {
                    str(row.get("state_id")): dict(row)
                    for row in (rows or [])
                    if isinstance(row, dict) and row.get("state_id")
                }
            except Exception as exc:
                logger.warning("node artifact index could not be loaded: %s", exc)

    @staticmethod
    def _write_json_atomic(path: str, payload: Any) -> None:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".artifact-", suffix=".json.tmp", dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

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
        app_id: str = "",
        page_id: str = "",
        variant_id: str = "",
        page_identity_version: str = "",
        variant_signature: Optional[Any] = None,
        observed_facts: Optional[Dict[str, Any]] = None,
        visible_capabilities: Optional[List[str]] = None,
        capability_records: Optional[List[Dict[str, Any]]] = None,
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

        self._write_json_atomic(
            os.path.join(node_dir, "elements.json"), elements)

        meta = {
            "state_id": state_id,
            "state_type": state_type,
            "elements_count": len(elements),
            "visual_fingerprint": visual_fingerprint,
            "action_path_from_root": action_path_from_root or [],
            "node_local_functions": node_local_functions or [],
            "page_name": page_name or "",
            "page_id": page_id or "",
            "variant_id": variant_id or state_id,
            "page_identity_version": str(page_identity_version or ""),
            "variant_signature": copy.deepcopy(variant_signature),
            "observed_facts": dict(observed_facts or {}),
            "visible_capabilities": list(visible_capabilities or []),
        }
        self._write_json_atomic(
            os.path.join(node_dir, "state_meta.json"), meta)

        if capability_records is not None:
            self.save_capabilities(
                state_id,
                app_id=app_id,
                page_name=page_name,
                page_id=page_id,
                variant_id=variant_id or state_id,
                capabilities=capability_records,
            )

        self._index[state_id] = {
            "state_id": state_id,
            "state_type": state_type,
            "elements_count": len(elements),
            "page_name": page_name or "",
            "page_id": page_id or "",
            "variant_id": variant_id or state_id,
        }
        self._flush_index()
        return node_dir

    def update_node_observation(
        self,
        state_id: str,
        *,
        elements: List[Dict[str, Any]],
        page_name: str,
        page_id: str,
        variant_id: str,
        variant_signature: Optional[Any],
        observed_facts: Dict[str, Any],
        visible_capabilities: List[str],
        node_local_functions: Optional[List[Dict[str, Any]]] = None,
        page_identity_version: str = "semantic_page_variant_v1",
    ) -> None:
        """Atomically refresh mutable sidecars after a revisit/top-up.

        The canonical screenshot remains the original observation used for visual
        identity.  Elements, Page/Variant metadata and the index must nevertheless
        track graph truth so offline enrichment cannot silently lose controls first
        discovered on a later visit.
        """
        node_dir = os.path.join(self.nodes_dir, state_id)
        os.makedirs(node_dir, exist_ok=True)
        meta_path = os.path.join(node_dir, "state_meta.json")
        meta: Dict[str, Any] = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as stream:
                    loaded = json.load(stream)
                if isinstance(loaded, dict):
                    meta = loaded
            except Exception as exc:
                logger.warning("state_meta refresh starts from empty for %s: %s",
                               state_id, exc)
        functions = list(meta.get("node_local_functions") or [])
        for function in node_local_functions or []:
            if function not in functions:
                functions.append(copy.deepcopy(function))
        meta.update({
            "state_id": state_id,
            "state_type": str(meta.get("state_type") or "visual"),
            "elements_count": len(elements),
            "node_local_functions": functions,
            "page_name": str(page_name or ""),
            "page_id": str(page_id or ""),
            "variant_id": str(variant_id or state_id),
            "page_identity_version": str(page_identity_version or ""),
            "variant_signature": copy.deepcopy(variant_signature),
            "observed_facts": copy.deepcopy(observed_facts or {}),
            "visible_capabilities": list(visible_capabilities or []),
        })
        self._write_json_atomic(
            os.path.join(node_dir, "elements.json"), elements)
        self._write_json_atomic(meta_path, meta)
        current = dict(self._index.get(state_id) or {})
        current.update({
            "state_id": state_id,
            "state_type": str(meta.get("state_type") or "visual"),
            "elements_count": len(elements),
            "page_name": str(page_name or ""),
            "page_id": str(page_id or ""),
            "variant_id": str(variant_id or state_id),
        })
        self._index[state_id] = current
        self._flush_index()

    def save_capabilities(
        self,
        state_id: str,
        *,
        app_id: str,
        page_name: str,
        page_id: str,
        variant_id: str,
        capabilities: List[Dict[str, Any]],
    ) -> str:
        """Persist the online discovered/verified capability snapshot."""
        node_dir = os.path.join(self.nodes_dir, state_id)
        os.makedirs(node_dir, exist_ok=True)
        path = os.path.join(node_dir, "page_capabilities.json")
        payload = {
            "schema_version": "capability.discovery.v1",
            "node_id": state_id,
            "app_id": str(app_id or ""),
            "page_name": str(page_name or ""),
            "page_id": str(page_id or ""),
            "variant_id": str(variant_id or state_id),
            "capabilities": copy.deepcopy(capabilities or []),
        }
        self._write_json_atomic(path, payload)
        return path

    def discard_node_index(self, state_id: str) -> None:
        """Remove a provisional node from the authoritative artifact index.

        Diagnostic files already written for the rejected observation are kept;
        they are not graph inputs and can help post-run debugging.  Consumers of
        ``node_index.json`` see only live graph nodes.
        """
        if self._index.pop(str(state_id or ""), None) is not None:
            self._flush_index()

    def _flush_index(self) -> None:
        self._write_json_atomic(
            os.path.join(self.nodes_dir, "node_index.json"),
            list(self._index.values()),
        )
