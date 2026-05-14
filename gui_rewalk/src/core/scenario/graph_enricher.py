"""
Graph Enricher: compare real execution screenshots with existing graph nodes
to detect dynamic pages, supplement node info, and enhance page understanding.

During execution, each visited state is compared against its graph node:
  - SSIM high (>0.95): same static page, increment visit count
  - SSIM medium (0.5~0.95): same page but dynamic content (e.g. news feed)
    → mark as dynamic, store multiple screenshots, ask LLM to analyze
  - SSIM low (<0.5) or no match: completely new state → register new node

This enriches the graph so future task generation can produce better tasks
(e.g. "scroll the recommendation feed" for dynamic pages).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, Dict, List, Optional, Set

import numpy as np
from PIL import Image

from ..graph.state_graph import StateGraph
from ..graph.app_filter import UIElement, filter_nodes_for_app
from ..reverse.image_ssim_calculator import get_image_ssim
from ...utils.utils import save_image

logger = logging.getLogger("desktopenv.scenario.graph_enricher")

# SSIM thresholds
SSIM_STATIC = 0.95   # above → identical static page
SSIM_DYNAMIC = 0.50  # between DYNAMIC and STATIC → same page, different content
# below DYNAMIC → likely a different page entirely

# LLM prompt for analyzing page differences
_PAGE_ANALYSIS_PROMPT = """\
You are analyzing two screenshots of the same application page taken at different times.

Page name: {page_name}
App: {app_name}
SSIM similarity: {ssim:.2f}

The screenshots show the same page but with different content.
Analyze the differences and determine:
1. What type of page is this? (static settings, dynamic feed/timeline, list with changing items, status display, etc.)
2. Which parts of the page change between visits? (main content area, sidebar, specific widgets)
3. What does this tell us about the page's purpose?
4. What interesting tasks could a user perform on this page given its dynamic nature?

Respond in JSON:
{{"page_type": "dynamic_feed|status_display|list_view|settings|other",
  "dynamic_regions": ["description of what changes"],
  "page_purpose": "one sentence summary",
  "suggested_tasks": ["task 1", "task 2"],
  "content_variability": "high|medium|low"}}
"""


@dataclass
class VisitRecord:
    """Record of a single visit to a graph node."""
    timestamp: float
    screenshot_path: str
    ssim_vs_original: float
    elements_snapshot: List[str]  # element names seen this visit


@dataclass
class NodeEnrichment:
    """Enrichment data accumulated for a graph node."""
    node_id: str
    visit_count: int = 0
    is_dynamic: bool = False
    page_type: str = ""            # from LLM analysis
    page_purpose: str = ""         # from LLM analysis
    content_variability: str = ""  # high/medium/low
    dynamic_regions: List[str] = field(default_factory=list)
    suggested_tasks: List[str] = field(default_factory=list)
    visit_records: List[VisitRecord] = field(default_factory=list)
    extra_screenshots: List[str] = field(default_factory=list)
    new_elements: List[str] = field(default_factory=list)  # elements not in original


class GraphEnricher:
    """Enriches graph nodes by comparing execution screenshots with stored ones."""

    def __init__(
        self,
        graphs: Dict[str, StateGraph],
        node_dir: str,
        enrichment_dir: str,
        agent=None,  # optional LLM for page analysis
    ):
        self.graphs = graphs
        self.node_dir = node_dir
        self.enrichment_dir = enrichment_dir
        self.agent = agent
        self._enrichments: Dict[str, NodeEnrichment] = {}
        self._analyzed: Set[str] = set()  # nodes already analyzed by LLM

        os.makedirs(enrichment_dir, exist_ok=True)

    def on_visit(
        self,
        app_name: str,
        state_id: str,
        screenshot_path: str,
        elements: List[UIElement],
    ) -> Optional[NodeEnrichment]:
        """Called each time execution visits a graph node.

        Compares the current screenshot against the stored one,
        detects dynamic content, and enriches the node.

        Returns NodeEnrichment if the node exists in the graph.
        """
        sg = self.graphs.get(app_name)
        if not sg or state_id not in sg.graph:
            return None

        ndata = sg.graph.nodes[state_id]
        original_ss = ndata.get("screenshot_path", "")

        # Get or create enrichment record
        enrichment = self._enrichments.get(state_id)
        if enrichment is None:
            enrichment = NodeEnrichment(node_id=state_id)
            self._enrichments[state_id] = enrichment
        enrichment.visit_count += 1

        # Compare screenshots via SSIM
        ssim = self._compare_screenshots(original_ss, screenshot_path)

        # Record this visit
        elem_names = [e.name for e in elements if e.name]
        enrichment.visit_records.append(VisitRecord(
            timestamp=time.time(),
            screenshot_path=screenshot_path,
            ssim_vs_original=ssim,
            elements_snapshot=elem_names,
        ))

        # Detect dynamic content
        if SSIM_DYNAMIC <= ssim < SSIM_STATIC:
            enrichment.is_dynamic = True
            # Save the new screenshot as an alternate view
            alt_path = self._save_alt_screenshot(state_id, screenshot_path,
                                                  enrichment.visit_count)
            if alt_path:
                enrichment.extra_screenshots.append(alt_path)

            # Detect new elements not in the original
            original_elements = ndata.get("elements", [])
            original_names = {e.get("name", "") for e in original_elements}
            for e in elements:
                if e.name and e.name not in original_names:
                    if e.name not in enrichment.new_elements:
                        enrichment.new_elements.append(e.name)

            # LLM analysis (once per node)
            if (self.agent and state_id not in self._analyzed
                    and enrichment.visit_count >= 2):
                self._analyze_dynamic_page(
                    app_name, state_id, enrichment,
                    original_ss, screenshot_path, ssim)
                self._analyzed.add(state_id)

        elif ssim < SSIM_DYNAMIC:
            # Very different — might be a mismatched state_id
            logger.info("Node %s: SSIM %.2f (very low), possible state mismatch",
                        state_id[:12], ssim)

        # Update visit count in the graph itself
        ndata["visit_count"] = ndata.get("visit_count", 0) + 1

        logger.debug("Visit node %s: SSIM=%.2f, dynamic=%s, visits=%d",
                     state_id[:12], ssim, enrichment.is_dynamic,
                     enrichment.visit_count)
        return enrichment

    def get_enrichment(self, state_id: str) -> Optional[NodeEnrichment]:
        return self._enrichments.get(state_id)

    # ── Screenshot comparison ────────────────────────────────────────────

    def _compare_screenshots(
        self, path_a: str, path_b: str,
    ) -> float:
        """Compare two screenshots via SSIM. Returns 0.0 if either is missing."""
        if not path_a or not path_b:
            return 0.0
        if not os.path.exists(path_a) or not os.path.exists(path_b):
            return 0.0
        try:
            return get_image_ssim(path_a, path_b)
        except Exception as e:
            logger.warning("SSIM comparison failed: %s", e)
            return 0.0

    def _save_alt_screenshot(
        self, state_id: str, src_path: str, visit_num: int,
    ) -> Optional[str]:
        """Save an alternate screenshot for a dynamic page."""
        if not src_path or not os.path.exists(src_path):
            return None
        dst_dir = os.path.join(self.enrichment_dir, state_id[:16])
        os.makedirs(dst_dir, exist_ok=True)
        ext = os.path.splitext(src_path)[1] or ".png"
        dst = os.path.join(dst_dir, f"visit_{visit_num}{ext}")
        shutil.copy2(src_path, dst)
        return dst

    # ── LLM page analysis ────────────────────────────────────────────────

    def _analyze_dynamic_page(
        self,
        app_name: str,
        state_id: str,
        enrichment: NodeEnrichment,
        original_ss: str,
        new_ss: str,
        ssim: float,
    ) -> None:
        """Use LLM to analyze differences between original and new screenshot."""
        if not self.agent:
            return

        sg = self.graphs.get(app_name)
        page_name = ""
        if sg and state_id in sg.graph:
            ndata = sg.graph.nodes[state_id]
            page_name = ndata.get("page_name", state_id[:12])

        prompt = _PAGE_ANALYSIS_PROMPT.format(
            page_name=page_name,
            app_name=app_name,
            ssim=ssim,
        )

        try:
            # Send both screenshots to LLM
            images = []
            for ss_path in [original_ss, new_ss]:
                if ss_path and os.path.exists(ss_path):
                    img = Image.open(ss_path)
                    images.append(np.array(img))

            resp, *_ = self.agent.predict_mm(prompt, images)
            parsed = self._parse_json(resp)

            if parsed:
                enrichment.page_type = parsed.get("page_type", "")
                enrichment.page_purpose = parsed.get("page_purpose", "")
                enrichment.content_variability = parsed.get(
                    "content_variability", "")
                enrichment.dynamic_regions = parsed.get(
                    "dynamic_regions", [])
                enrichment.suggested_tasks = parsed.get(
                    "suggested_tasks", [])

                logger.info(
                    "Node %s analyzed: type=%s, variability=%s, tasks=%d",
                    state_id[:12], enrichment.page_type,
                    enrichment.content_variability,
                    len(enrichment.suggested_tasks))

                # Write analysis back to graph node metadata
                if sg and state_id in sg.graph:
                    ndata = sg.graph.nodes[state_id]
                    ndata["is_dynamic"] = True
                    ndata["page_type"] = enrichment.page_type
                    ndata["page_purpose"] = enrichment.page_purpose
                    ndata["content_variability"] = enrichment.content_variability
                    ndata["dynamic_regions"] = enrichment.dynamic_regions
                    ndata["suggested_tasks"] = enrichment.suggested_tasks

        except Exception as e:
            logger.warning("LLM analysis failed for node %s: %s",
                          state_id[:12], e)

    @staticmethod
    def _parse_json(text: str) -> Optional[Dict]:
        if not text:
            return None
        import re
        # Try direct parse
        try:
            return json.loads(text.strip())
        except (json.JSONDecodeError, ValueError):
            pass
        # Extract JSON block
        match = re.search(r'\{[^{}]*\}', text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except (json.JSONDecodeError, ValueError):
                pass
        return None

    # ── Persistence ──────────────────────────────────────────────────────

    def save_enrichments(self, path: str) -> None:
        """Save all enrichment data to JSON."""
        data = {}
        for sid, en in self._enrichments.items():
            data[sid] = {
                "node_id": en.node_id,
                "visit_count": en.visit_count,
                "is_dynamic": en.is_dynamic,
                "page_type": en.page_type,
                "page_purpose": en.page_purpose,
                "content_variability": en.content_variability,
                "dynamic_regions": en.dynamic_regions,
                "suggested_tasks": en.suggested_tasks,
                "new_elements": en.new_elements,
                "extra_screenshots": en.extra_screenshots,
                "visits": [{
                    "timestamp": v.timestamp,
                    "screenshot": v.screenshot_path,
                    "ssim": v.ssim_vs_original,
                    "elements": v.elements_snapshot[:20],
                } for v in en.visit_records],
            }
        import numpy as np

        class _NumpyEncoder(json.JSONEncoder):
            def default(self, obj):
                if isinstance(obj, (np.floating,)):
                    return float(obj)
                if isinstance(obj, (np.integer,)):
                    return int(obj)
                if isinstance(obj, np.ndarray):
                    return obj.tolist()
                return super().default(obj)

        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False,
                      cls=_NumpyEncoder)
        logger.info("Saved enrichments for %d nodes to %s",
                    len(data), path)

    @property
    def summary(self) -> Dict:
        """Summary statistics."""
        dynamic = sum(1 for e in self._enrichments.values() if e.is_dynamic)
        total_visits = sum(e.visit_count for e in self._enrichments.values())
        return {
            "nodes_visited": len(self._enrichments),
            "dynamic_pages_detected": dynamic,
            "total_visits": total_visits,
            "nodes_with_new_elements": sum(
                1 for e in self._enrichments.values() if e.new_elements),
            "nodes_analyzed_by_llm": len(self._analyzed),
        }
