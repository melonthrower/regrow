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
Scroll-discovery: detect and aggregate elements across scroll positions.

Implements Design Decision D8 (macro-states for scrollable content).
"""

from __future__ import annotations

import logging
import time
from typing import Dict, List, Optional

from .app_filter import UIElement, filter_nodes_for_app

logger = logging.getLogger("desktopenv.graph.scroll")


def _element_key(elem: UIElement) -> str:
    """Deduplication key — ignores exact y-position to merge across scrolls."""
    return f"{elem.tag}::{elem.name}::{elem.text}"


def _has_scrollbar(elements: List[UIElement]) -> bool:
    """Check if any element suggests scrollable content."""
    for e in elements:
        if "scroll" in e.tag.lower():
            return True
    return False


def discover_scrollable_elements(
    env,
    ocr,
    elements_so_far: List[UIElement],
    a11y_xml: Optional[str],
    app_name: str,
    platform: str = "ubuntu",
    max_scrolls: int = 10,
) -> List[UIElement]:
    """Aggregate all elements across scroll positions into a single list.

    **A11y shortcut (preferred):** If the a11y tree is available, call
    ``filter_nodes_for_app`` with ``include_offscreen=True`` to discover
    off-screen elements in a single pass — no physical scrolling needed.

    **YOLO fallback:** Physically scroll down page-by-page, re-detect, and
    merge newly discovered elements.  Scroll back to top when done.

    Parameters
    ----------
    env : DesktopGUIGenEnv
        Environment instance for executing scroll actions and fetching obs.
    ocr : GUIDecorator
        YOLO / OCR detector (only used in YOLO fallback path).
    elements_so_far : list of UIElement
        Elements already discovered in the initial viewport.
    a11y_xml : str or None
        Accessibility tree XML (None → YOLO fallback).
    app_name : str
        Target application name.
    platform : str
        "ubuntu" or "windows".
    max_scrolls : int
        Max physical scroll iterations for YOLO fallback.

    Returns
    -------
    list of UIElement
        Deduplicated union of all elements across scroll positions.
    """

    # ── A11y shortcut ────────────────────────────────────────────────────
    if a11y_xml:
        all_elements = filter_nodes_for_app(
            a11y_xml, app_name, platform, include_offscreen=True
        )
        if len(all_elements) > len(elements_so_far):
            logger.info(
                "Scroll-discovery (a11y_offscreen): %d → %d elements",
                len(elements_so_far), len(all_elements),
            )
            return all_elements
        # No additional off-screen elements found; return originals
        return elements_so_far

    # ── YOLO fallback — physical scrolling ───────────────────────────────
    seen_keys = {_element_key(e) for e in elements_so_far}
    merged = list(elements_so_far)
    scroll_count = 0

    for _ in range(max_scrolls):
        # Scroll down by one "page"
        scroll_action = {
            "action_type": "SCROLL",
            "parameters": {
                "x": 960,       # centre of a 1920-wide screen
                "y": 540,       # centre of a 1080-high screen
                "direction": "down",
                "amount": 3,
            },
        }
        env.controller.execute_gui_action(scroll_action)
        time.sleep(1.5)
        scroll_count += 1

        obs = env._get_obs()
        new_a11y = obs.get("accessibility_tree")

        if new_a11y:
            new_elements = filter_nodes_for_app(new_a11y, app_name, platform)
        else:
            # Pure YOLO detection — caller must handle externally
            new_elements = []

        newly_added = 0
        for e in new_elements:
            key = _element_key(e)
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(e)
                newly_added += 1

        logger.debug(
            "Scroll iteration %d: %d new elements", scroll_count, newly_added
        )
        if newly_added == 0:
            break

    # Scroll back to top
    _scroll_to_top(env)

    logger.info(
        "Scroll-discovery (physical_scroll): %d → %d elements, %d iterations",
        len(elements_so_far), len(merged), scroll_count,
    )
    return merged


def _scroll_to_top(env) -> None:
    """Send Ctrl+Home to return to the top of the page."""
    try:
        hotkey_action = {
            "action_type": "HOTKEY",
            "parameters": {"keys": ["ctrl", "Home"]},
        }
        env.controller.execute_gui_action(hotkey_action)
        time.sleep(1.0)
    except Exception as e:
        logger.warning("Failed to scroll back to top: %s", e)
