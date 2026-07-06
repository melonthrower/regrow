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
Systematic graph-based UI exploration engine.

Implements Design Decisions D5 (action-replay backtracking), D9 (compound
actions for input fields), D10 (focus recovery), and the main exploration loop
described in Phase 2 of the implementation plan.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import deque
import xml.etree.ElementTree as ET
from dataclasses import asdict
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import requests
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont

from .app_filter import (
    UIElement,
    check_app_focused,
    extract_all_visible_elements,
    filter_elements_yolo_with_window_rect,
    filter_nodes_for_app,
    get_window_rect_from_a11y,
    _build_app_name_candidates,
    _normalize_app_name,
    _matches_candidate,
)
from ..reverse_inference import process_trajectory as _process_trajectory_raw
from .scroll_discovery import discover_scrollable_elements, _has_scrollbar
from .state_graph import StateGraph
from .exploration_memory import (
    ExplorationMemory,
    compute_global_uid,
    compute_structure_hash,
    detect_list_groups,
    needs_list_reflection,
    heuristic_skip_list_group,
    LIST_PROBE_SAMPLE_COUNT,
)
from . import exploration_logger as elog
from .cost_tracker import CostTracker
from ...config.config import (
    APP_A11Y_NAME_MAP,
    APP_BINARY_MAP,
    APP_CACHE_CLEAR_CMDS,
    APP_SEED_FILE,
    INPUT_DEFAULTS,
)
from . import mobile_ops
from ...config.graph_prompts import (
    BROWSER_APPS,
    ELEMENT_ACTION_PROMPT,
    STATE_UNSEEN_CANDIDATES_PROMPT,
    STATE_UNSEEN_CANDIDATES_PROMPT_BROWSER,
    TRANSITION_ANALYSIS_PROMPT,
    TRANSITION_ANALYSIS_PROMPT_NO_NEXT,
    VLM_BACK_BUTTON_PROMPT,
)

logger = logging.getLogger("desktopenv.graph.traversal")

# 鈹€鈹€ Constants 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
ACTION_WAIT_S = 3.0         # seconds to wait after executing an action
REPLAY_WAIT_S = 1.0         # reduced wait during action replay
# Popup/menu settle during replay: after a click that opens a menu/popup,
# poll the a11y tree for the next hop's target element instead of a fixed
# REPLAY_WAIT_S sleep.  Fixes click-driven overlays (VS Code Manage gear
# menu, Command Palette, profile sub-menus) whose items only enter the a11y
# tree after the parent opens — and which can lag past REPLAY_WAIT_S.
REPLAY_POPUP_SETTLE_MAX_S = 5.0   # max time to wait for next hop element
REPLAY_POPUP_POLL_INTERVAL_S = 0.4
SEARCH_PROBE_WAIT_S = 2.5   # wait after each controlled search query
SEARCH_PROBE_MAX_CANDIDATES = 3
# Master switch for the search-probe mechanism (typing controlled queries into
# a search box to *discover* more pages). Disabled per user decision (D14
# extension): the discovery phase should not type text into search boxes —
# search-result pages are query-generated, not the app's intrinsic feature
# pages, and they inject query-dependent noise. With this off, a search box is
# still discovered + marked visited but never typed into (it falls through the
# D14 input-field guard to the "discover-only, not operated" path).
SEARCH_PROBE_ENABLED = False
TRANSITION_EXTRA_WAIT_DEFAULT_S = 4.0
TRANSITION_EXTRA_WAIT_MAX_S = 12.0
MAX_BACKTRACK_RETRIES = 3   # attempts before marking a state unreachable
FOCUS_RECOVERY_ATTEMPTS = 2
APP_LAUNCH_TIMEOUT_S = 30.0
VISUAL_APPEAR_POLL_S = 3.0  # #39: a11y-free visual wait_for_app poll interval
VISUAL_LAUNCH_TIMEOUT_S = 45.0  # #39: visual wait budget (LibreOffice cold start)
GRAPH_SAVE_INTERVAL = 10    # save graph every N actions
MAX_HEURISTIC_BACK_ATTEMPTS = 5   # D11: cap heuristic-back retries
VLM_BACK_TIMEOUT_S = 30.0         # D11: VLM call timeout for back-button
HARD_RESET_SETTLE_S = 1.5         # D11: wait for process fully exit
A11Y_RETRY_ATTEMPTS = 3           # retries when a11y yields 鈮? elements
ESCAPE_SETTLE_S = 1.0             # wait after Escape in Tier 0.5 backtrack
A11Y_RETRY_INTERVAL_S = 2.0      # seconds between a11y retries
OBS_RECOVERY_ATTEMPTS = 3         # outer retries when OSWorld returns partial/empty obs
OBS_RECOVERY_INTERVAL_S = 5.0     # seconds between observation recovery retries
OBS_CONTROLLER_READY_TIMEOUT_S = 60.0
TRANSIENT_STATE_RETRY_LIMIT = 2   # retries before a transient observation miss becomes unreachable
SELF_LOOP_A11Y_RECAPTURE_DELAY_S = 0.8
# D18: how many consecutive no-new-element swipes to tolerate before treating
# the scroll as exhausted. >1 absorbs single-dump jitter where one swipe
# misses a row the next swipe finds (cause of same-page state_id splits).
_SCROLL_NO_NEW_PATIENCE = 2
NO_SUBTREE_DEBUG_DIR = os.path.join("logs", "no_subtree")
RESET_FAILURE_DEBUG_DIR = os.path.join("logs", "reset_failure")
RESET_FAILURE_JSON_PATH = os.path.join("logs", "reset_failure.json")
SETTINGS_HOME_ANCHORS = [
    "Network", "Bluetooth", "Background", "Notifications", "Search",
    "Multitasking", "Applications", "Privacy", "Online Accounts",
    "Sharing", "Sound", "Power", "Displays", "Mouse & Touchpad",
    "Keyboard", "Printers", "Removable Media",
]

# D11: a11y name patterns that indicate backward/home navigation
BACK_BUTTON_PATTERNS = [
    "back", "return", "go back", "all settings",
    "home", "previous", "navigate up",
]
BACK_BUTTON_ROLES = {"push-button", "link", "toggle-button", "button"}

# Window titles to keep alive during _close_all_windows()
PROTECTED_WINDOW_TITLES = {"desktop", "panel", "dock", "nautilus-desktop"}

# Periodic exploration reflection: every N actions, ask LLM if exploration
# is productive or stuck.
PERIODIC_REFLECT_INTERVAL = 20


def _find_root_state(graph: StateGraph) -> Optional[str]:
    """Return the graph root state, identified by an empty replay path."""
    for node_id, node_data in graph.graph.nodes(data=True):
        if not node_data.get("action_path_from_root"):
            return node_id
    return None


def _resolve_no_explore_recovery_target(
    graph: StateGraph,
    target_state: str,
) -> Optional[str]:
    """Map a non-explorable leaf to the nearest explorable ancestor.

    Non-app/modal leaves are useful graph facts, but they should not be
    hard-reset or replay targets.  If a traversal resync lands on such a
    leaf, recover to the closest ancestor that BFS is allowed to explore.
    """
    if target_state not in graph.graph:
        return None
    if not graph.graph.nodes[target_state].get("no_explore"):
        return target_state

    root_state = _find_root_state(graph)
    if root_state:
        path = graph.shortest_path(root_state, target_state)
        if path:
            for ancestor in reversed(path[:-1]):
                node_data = graph.graph.nodes.get(ancestor, {})
                if not node_data.get("no_explore") and not node_data.get("unreachable"):
                    return ancestor

    # Fallback for graphs without a root path: walk incoming edges.
    seen = {target_state}
    queue = deque(graph.graph.predecessors(target_state))
    while queue:
        candidate = queue.popleft()
        if candidate in seen:
            continue
        seen.add(candidate)
        node_data = graph.graph.nodes.get(candidate, {})
        if not node_data.get("no_explore") and not node_data.get("unreachable"):
            return candidate
        queue.extend(graph.graph.predecessors(candidate))
    return None


def _dismiss_no_explore_leaf(
    graph: StateGraph,
    env,
    ocr,
    app_name: str,
    leaf_state: str,
    parent_state: str,
    agent=None,
    tracker=None,
    memory: Optional[ExplorationMemory] = None,
) -> tuple[bool, Dict[str, Any]]:
    """Close a recorded non-app/modal leaf and return to its parent state."""
    logger.info(
        "Dismissing no_explore leaf %s and returning to parent %s",
        leaf_state[:8], parent_state[:8],
    )
    success, obs = _backtrack_to_state(
        graph, env, ocr, app_name,
        leaf_state, parent_state,
        agent=agent,
        tracker=tracker,
        memory=memory,
    )
    if success:
        return True, obs

    logger.warning(
        "Failed to dismiss no_explore leaf %s back to %s",
        leaf_state[:8], parent_state[:8],
    )
    return False, obs


def execute_graph_exploration(
    agent,
    env,
    ocr,
    obs: Dict[str, Any],
    app_name: str,
    max_states: int = 50,
    max_actions: int = 200,
    screenshot_dir: str = ".",
    graph_save_path: str = "graph.json",
    resume_graph: bool = False,
    node_artifact_dir: str = "",
    save_node_artifacts: bool = False,
    dfs_only_debug: bool = False,
    defer_transition_analysis: bool = True,
) -> StateGraph:
    """Run systematic graph-based exploration of *app_name*.

    Parameters
    ----------
    agent : GUIGenAgent
        LLM agent for action classification and reverse inference.
    env : DesktopGUIGenEnv
        Environment (VM controller).
    ocr : GUIDecorator
        YOLO / OCR detector.
    obs : dict
        Initial observation ``{screenshot, accessibility_tree, terminal}``.
    app_name : str
        Name of the target application.
    max_states, max_actions : int
        Budget limits for exploration.
    screenshot_dir : str
        Directory to save per-state screenshots.
    graph_save_path : str
        Path for persisting the graph JSON.

    Returns
    -------
    StateGraph
        The constructed state graph.
    """
    if resume_graph and os.path.exists(graph_save_path):
        try:
            graph = StateGraph.load(graph_save_path)
            if graph.app_name != app_name:
                logger.warning(
                    "Loaded graph app_name '%s' differs from requested '%s'",
                    graph.app_name,
                    app_name,
                )
            logger.info(
                "Resume graph enabled: loaded %d states / %d edges from %s",
                graph.num_nodes,
                graph.num_edges,
                graph_save_path,
            )
        except Exception as e:
            logger.warning(
                "Failed to load existing graph (%s), starting new graph: %s",
                graph_save_path,
                e,
            )
            graph = StateGraph(app_name)
    else:
        graph = StateGraph(app_name)

    memory = ExplorationMemory()
    actions_taken = graph.num_edges if resume_graph else 0
    total_elements_discovered = 0
    total_elements_explored = 0
    current_state_id: Optional[str] = None
    bfs_queue: deque = deque()     # BFS: states to visit next
    bfs_enqueued: set = set()      # BFS: states already enqueued
    consecutive_arrival_mismatches = 0  # Fix 1: track repeated failures
    coord_refresh_fail_counts: Dict[str, int] = {}
    mismatch_fail_counts: Dict[str, int] = {}
    transition_log_path = ""
    dashboard = elog.ExplorationDashboard(app_name, max_actions)
    cost_dir = os.path.join(
        "llm_cost",
        f"{app_name}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}",
    )
    tracker = CostTracker(cost_dir)
    if save_node_artifacts and node_artifact_dir:
        os.makedirs(node_artifact_dir, exist_ok=True)
        transition_log_path = os.path.join(node_artifact_dir, "transitions.ndjson")

    if resume_graph and graph.num_nodes > 0:
        # Rebuild visited marks FIRST 鈥?reset elements that have no outgoing
        # edge back to unvisited.  Then restore memory only from elements
        # that remain visited (i.e. those with actual edges).
        _rebuilt = _rebuild_visited_from_edges(graph)
        _restore_memory_from_graph(graph, memory)
        logger.info(
            "Restored global memory from graph: %d explored UIDs",
            len(memory.global_explored_uids),
        )
        # Rebuild BFS queue: enqueue states that still have unvisited elements
        for node_id in graph.graph.nodes:
            if graph.graph.nodes[node_id].get("unreachable"):
                continue
            if graph.graph.nodes[node_id].get("no_explore"):
                continue
            if graph.get_unvisited_elements(node_id):
                bfs_queue.append(node_id)
                bfs_enqueued.add(node_id)
        logger.info(
            "Resume: rebuilt visited marks (%d elements reset), "
            "BFS queue has %d states to explore",
            _rebuilt, len(bfs_queue),
        )

    # 鈹€鈹€ Initial state registration 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    tracker.start_phase("state_registration")
    # Recover an empty root a11y dump (window rendered but tree came back empty)
    # before registering — otherwise the root has nothing to explore → 1-node
    # graph regardless of budget. Desktop only; no-op on Android.
    obs = _ensure_nonempty_root_obs(env, app_name, obs)
    current_state_id, obs = _register_state(
        graph,
        obs,
        app_name,
        screenshot_dir,
        action_path=[],
        ocr=ocr,
        node_artifact_dir=node_artifact_dir,
        save_node_artifacts=save_node_artifacts,
        env=env,
    )
    if current_state_id is None:
        logger.error("Failed to register initial state 鈥?aborting exploration")
        return graph

    bfs_enqueued.add(current_state_id)

    # Learn a11y application name(s) from initial observation so that
    # foreign-app detection works even when the a11y <application> name
    # differs from the configured name (e.g. 'gjs' for gnome-control-center).
    _learn_a11y_app_names(obs, app_name, memory)

    # Track initial elements
    init_elems = graph.graph.nodes.get(current_state_id, {}).get("elements", [])
    total_elements_discovered += len(init_elems)

    # Periodic reflection tracker
    rtracker = _ReflectionTracker()

    dashboard.start()
    dashboard.update_state(
        state_id=current_state_id,
        elements=init_elems,
        actionable_count=len(init_elems),
        states_discovered=graph.num_nodes,
    )
    dashboard.update_progress(actions_taken, total_elements_explored, total_elements_discovered)

    # 鈹€鈹€ Main exploration loop 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    while actions_taken < max_actions and graph.num_nodes < max_states:
        # 1. Get unvisited elements 鈥?apply global memory + blacklist
        if current_state_id is None:
            logger.error("Current state is unknown; aborting exploration")
            break

        if graph.graph.nodes.get(current_state_id, {}).get("no_explore"):
            recovery_target = _resolve_no_explore_recovery_target(
                graph, current_state_id,
            )
            if recovery_target and recovery_target != current_state_id:
                logger.info(
                    "Current state %s is no_explore; recovering to ancestor %s",
                    current_state_id[:8], recovery_target[:8],
                )
                recovered, obs = _backtrack_to_state(
                    graph, env, ocr, app_name,
                    current_state_id, recovery_target,
                    agent=None if dfs_only_debug else agent,
                    tracker=tracker,
                    memory=memory,
                )
                if not recovered:
                    recovered, obs = _hard_reset_and_replay(
                        graph, env, app_name, recovery_target,
                    )
                if recovered:
                    current_state_id = recovery_target
                    continue
            logger.warning(
                "No-explore state %s has no recoverable ancestor; "
                "marking its local elements visited",
                current_state_id[:8],
            )
            for elem in graph.get_unvisited_elements(current_state_id):
                graph.mark_element_visited(current_state_id, elem["id"])

        tracker.start_phase("element_filtering")
        raw_unvisited = graph.get_unvisited_elements(current_state_id)
        window_rect = _current_window_rect(obs, app_name)
        actionable, mem_filtered, blk_filtered, unseen_count = memory.filter_unvisited(
            raw_unvisited, window_rect,
        )
        layer_blocked = _filter_actionable_to_active_top_layer(actionable)
        if layer_blocked:
            logger.info(
                "Top-layer BFS filter: skipped %d background elements at %s",
                len(layer_blocked),
                current_state_id[:8],
            )
            _mark_items_state_visited(layer_blocked, graph, current_state_id)
        selected_filtered = _filter_selected_ancestor_rows(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )
        if selected_filtered:
            logger.info(
                "Selected row filter: skipped %d already-selected navigation rows",
                selected_filtered,
            )
        shadowed_filtered = _filter_passive_labels_shadowed_by_child_controls(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )
        if shadowed_filtered:
            logger.info(
                "Child-control filter: skipped %d passive labels inside controlled rows",
                shadowed_filtered,
            )
        deduped_targets = _dedupe_same_execution_targets(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )
        if deduped_targets:
            logger.info(
                "Execution bbox dedupe: skipped %d duplicate click targets",
                deduped_targets,
            )
        # Rich log: state entry
        elog.log_state_entry(
            state_id=current_state_id,
            total_elements=len(raw_unvisited),
            actionable=len(actionable),
            memory_filtered=len(mem_filtered),
            blacklisted=len(blk_filtered),
            filtered_examples=[
                e.get("name") or e.get("tag", "?") for e in mem_filtered
            ],
            new_examples=[
                e.get("name") or e.get("tag", "?") for e in actionable
            ],
        )

        # Update dashboard with current state info
        all_state_elems = graph.graph.nodes.get(current_state_id, {}).get("elements", [])
        unreachable_count = sum(
            1 for _, d in graph.graph.nodes(data=True) if d.get("unreachable")
        )
        dashboard.update_state(
            state_id=current_state_id,
            elements=all_state_elems,
            actionable_count=len(actionable),
            states_discovered=graph.num_nodes,
            states_unreachable=unreachable_count,
        )

        # Mark blacklisted elements as visited at the state level too
        for be in blk_filtered:
            graph.mark_element_visited(current_state_id, be["id"])

        # 鈹€鈹€ Infer cross-state edges from memory-filtered elements 鈹€鈹€鈹€鈹€鈹€鈹€
        # State-machine model (refactor stage 1): inferred cross-state edges
        # have been removed.  Every graph edge must originate from a real
        # executed click that produced an observed state transition; we no
        # longer synthesise edges from memory.get_transition().  mem_filtered
        # elements are still marked visited at the state level below.

        # 1b. List isomorphism probing (Edge Case 5)
        #     When a large homogeneous group is detected, ask the LLM to
        #     reflect on whether it is data or functional before probing.
        tracker.start_phase("list_probing")
        vlm_report_path = (
            os.path.join(
                node_artifact_dir or "",
                current_state_id,
                "llm_unseen_candidates.json",
            )
            if save_node_artifacts and node_artifact_dir
            else ""
        )
        defer_list_probing_until_vlm = bool(
            save_node_artifacts
            and node_artifact_dir
            and agent is not None
            and not os.path.exists(vlm_report_path)
        )
        if defer_list_probing_until_vlm:
            logger.info(
                "List probing deferred until VLM semantic classification for state %s",
                current_state_id[:8],
            )
            list_groups = []
        else:
            list_groups = detect_list_groups(actionable)
        for group in list_groups:
            if memory.was_list_probed(group):
                continue

            # 鈹€鈹€ LLM reflection for suspicious groups 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
            if needs_list_reflection(group):
                list_tag = group[0].get("tag", "?") if group else "?"

                # Try LLM reflection first (agent available & not debug)
                skip = False
                reason = ""
                if agent is not None and not dfs_only_debug:
                    skip, reason = _llm_reflect_on_list_group(
                        agent, obs, group, app_name, tracker,
                    )
                else:
                    # No LLM 鈥?use cheap heuristic fallback
                    skip, reason = heuristic_skip_list_group(group)

                if skip:
                    logger.info(
                        "List reflection: skip %d '%s' items 鈥?%s",
                        len(group), list_tag, reason,
                    )
                    skipped = memory.mark_data_list_visited(
                        group, keep_first_n=LIST_PROBE_SAMPLE_COUNT,
                    )
                    for item in group[LIST_PROBE_SAMPLE_COUNT:]:
                        graph.mark_element_visited(current_state_id, item["id"])
                    elog.log_list_probing(list_tag, len(group), True, skipped)
                    memory.record_list_probed(group)
                    continue
                logger.info(
                    "List reflection: keep %d '%s' items as functional - %s",
                    len(group), list_tag,
                    reason or "reflection did not classify this group as data",
                )
                elog.log_list_probing(list_tag, len(group), False, 0)
                memory.record_list_probed(group)
                continue

            probe_actions, obs = _probe_list_group(
                memory, graph, env, ocr, obs, app_name,
                group, current_state_id, screenshot_dir,
            )
            actions_taken += probe_actions
            memory.record_list_probed(group)

        # Re-filter after probing may have marked data-list items
        window_rect = _current_window_rect(obs, app_name)
        raw_unvisited = graph.get_unvisited_elements(current_state_id)
        actionable, _, _, unseen_count = memory.filter_unvisited(raw_unvisited, window_rect)
        layer_blocked = _filter_actionable_to_active_top_layer(actionable)
        if layer_blocked:
            logger.info(
                "Top-layer BFS filter: skipped %d background elements at %s",
                len(layer_blocked),
                current_state_id[:8],
            )
            _mark_items_state_visited(layer_blocked, graph, current_state_id)
        _filter_selected_ancestor_rows(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )
        _filter_passive_labels_shadowed_by_child_controls(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )
        _dedupe_same_execution_targets(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )

        if save_node_artifacts and node_artifact_dir:
            _save_unseen_unvisited_annotations(
                obs=obs,
                state_id=current_state_id,
                node_artifact_dir=node_artifact_dir,
                actionable_elements=actionable,
                unvisited_elements=raw_unvisited,
                memory=memory,
            )

        if not actionable:
            # 鈹€鈹€ BFS: dequeue next state with unvisited elements 鈹€鈹€鈹€鈹€鈹€鈹€鈹€
            tracker.start_phase("bfs_dequeue")
            next_state = None
            while bfs_queue:
                candidate = bfs_queue.popleft()
                if graph.graph.nodes.get(candidate, {}).get("unreachable"):
                    continue
                if graph.graph.nodes.get(candidate, {}).get("no_explore"):
                    continue
                raw = graph.get_unvisited_elements(candidate)
                cand_act, _, _, _ = memory.filter_unvisited(raw, window_rect)
                _filter_actionable_to_active_top_layer(cand_act)
                if cand_act:
                    next_state = candidate
                    break

            # Fallback: edge inference may have added new actionable states
            if next_state is None:
                next_state = _find_globally_unvisited_state(
                    graph, memory, app_name, obs,
                )
                if next_state is not None:
                    bfs_enqueued.add(next_state)

            if next_state is None:
                logger.info("BFS exploration complete 鈥?all elements visited")
                break

            dashboard.update_phase("BFS dequeue")
            elog.log_backtrack(current_state_id, next_state, "bfs-dequeue")
            target_elems = graph.graph.nodes.get(next_state, {}).get("elements", [])
            src_name = elog.derive_page_name(all_state_elems, app_name, current_state_id)
            dst_name = elog.derive_page_name(target_elems, app_name, next_state)
            dashboard.record_backtrack(src_name, dst_name, "bfs-dequeue")
            logger.info(
                "BFS dequeue: %s 鈫?%s (queue remaining: %d)",
                current_state_id[:8], next_state[:8], len(bfs_queue),
            )
            # Direct continue: if next_state's elements are accessible
            # from our current position, skip the expensive backtrack.
            if _try_direct_continue(
                graph, memory, obs, app_name, next_state, window_rect,
            ):
                logger.info(
                    "BFS dequeue (direct): elements of %s accessible from current pos",
                    next_state[:8],
                )
                elog.log_backtrack(current_state_id, next_state, "bfs-direct")
                dashboard.record_backtrack(src_name, dst_name, "bfs-direct")
                current_state_id = next_state
                continue

            success, obs = _backtrack_to_state(
                graph, env, ocr, app_name, current_state_id, next_state,
                agent=None if dfs_only_debug else agent,
                tracker=tracker,
                memory=memory,
            )
            if not success:
                if _defer_transient_unreachable(
                    graph, bfs_queue, next_state, obs, env,
                    reason="bfs_backtrack_failed",
                ):
                    logger.warning(
                        "BFS backtrack to %s failed during transient observation outage; "
                        "deferred retry, resyncing",
                        next_state,
                    )
                else:
                    graph.mark_unreachable(next_state)
                    graph.graph.nodes[next_state]["unreachable_reason"] = "bfs_backtrack_failed"
                    logger.warning(
                        "BFS backtrack to %s failed; marked unreachable, resyncing",
                        next_state,
                    )
                current_state_id, obs = _resync_current_state(
                    graph, env, obs, app_name, screenshot_dir, ocr,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                )
                if current_state_id is None:
                    logger.error("Resync failed after BFS backtrack 鈥?aborting")
                    break
                continue

            # 鈹€鈹€ Fix 1: Verify we actually arrived at the target state 鈹€鈹€鈹€鈹€
            arrived_id = _compute_current_state_id(obs, app_name, env=env)
            arrived_matches_target = bool(
                arrived_id
                and (
                    arrived_id == next_state
                    or graph.visual_state_matches(arrived_id, next_state)
                    or _frontier_equivalent_options_accessible(
                        graph, memory, obs, app_name, next_state, window_rect,
                    )
                )
            )
            if arrived_id and not arrived_matches_target:
                consecutive_arrival_mismatches += 1
                logger.warning(
                    "BFS dequeue arrival mismatch #%d: expected %s, got %s",
                    consecutive_arrival_mismatches,
                    next_state[:8], arrived_id[:8],
                )

                if consecutive_arrival_mismatches >= 2:
                    # Repeated failures 鈥?try hard reset directly to target
                    logger.info(
                        "Consecutive mismatches >= 2 鈥?hard-resetting to %s",
                        next_state[:8],
                    )
                    reset_ok, obs = _hard_reset_and_replay(
                        graph, env, app_name, next_state,
                    )
                    if reset_ok:
                        post_id = _compute_current_state_id(obs, app_name, env=env)
                        post_matches_target = bool(
                            post_id
                            and (
                                post_id == next_state
                                or graph.visual_state_matches(post_id, next_state)
                                or _frontier_equivalent_options_accessible(
                                    graph, memory, obs, app_name, next_state, window_rect,
                                )
                            )
                        )
                        if post_matches_target:
                            logger.info("Hard reset reached target %s", next_state[:8])
                            consecutive_arrival_mismatches = 0
                            current_state_id = next_state
                            continue
                    # Hard reset also failed 鈥?mark unreachable and move on
                    if _defer_transient_unreachable(
                        graph, bfs_queue, next_state, obs, env,
                        reason="hard_reset_state_mismatch",
                    ):
                        logger.warning(
                            "Hard reset to %s failed during transient observation outage; "
                            "deferred retry",
                            next_state[:8],
                        )
                    else:
                        logger.warning(
                            "Hard reset to %s failed 鈥?marking unreachable",
                            next_state[:8],
                        )
                        graph.mark_unreachable(next_state)
                        graph.graph.nodes[next_state]["unreachable_reason"] = "hard_reset_state_mismatch"
                    consecutive_arrival_mismatches = 0
                    current_state_id, obs = _resync_current_state(
                        graph, env, obs, app_name, screenshot_dir, ocr,
                        node_artifact_dir=node_artifact_dir,
                        save_node_artifacts=save_node_artifacts,
                    )
                    if current_state_id is None:
                        logger.error("Resync failed after hard reset 鈥?aborting")
                        break
                    continue

                # First mismatch 鈥?re-queue and resync
                bfs_queue.append(next_state)
                current_state_id, obs = _resync_current_state(
                    graph, env, obs, app_name, screenshot_dir, ocr,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                )
                if current_state_id is None:
                    logger.error("Resync failed after arrival mismatch 鈥?aborting")
                    break
                continue

            consecutive_arrival_mismatches = 0
            current_state_id = next_state
            continue

        tracker.start_phase("llm_unseen_report")
        vlm_nav_scores: Dict[str, float] = {}
        if save_node_artifacts and node_artifact_dir and agent is not None:
            # The VLM pass owns semantic classification for all visible
            # candidates on the node.  Local prefilters such as list reflection
            # may already have removed calculator keys or other shallow/data
            # controls from the click queue; still include the full node
            # element list here so their node-local function semantics are
            # preserved in the final graph.
            vlm_candidate_elements = graph.graph.nodes.get(
                current_state_id, {}
            ).get("elements", actionable) or actionable
            vlm_candidate_elements = _elements_scoped_to_active_top_layer(
                vlm_candidate_elements
            )
            uc_pt, uc_ct, vlm_skip_uids, vlm_nav_scores, vlm_needs_scroll, vlm_is_external, vlm_has_modal, vlm_discovered, vlm_navigation_controls, vlm_node_local_functions, vlm_semantic_overrides = _maybe_generate_llm_unseen_candidates_report(
                agent=agent,
                obs=obs,
                app_name=app_name,
                state_id=current_state_id,
                unseen_candidates=vlm_candidate_elements,
                node_artifact_dir=node_artifact_dir,
            )
            if vlm_semantic_overrides:
                _apply_vlm_semantic_overrides(
                    actionable,
                    graph.graph.nodes[current_state_id].get("elements", []),
                    vlm_semantic_overrides,
                )
            if vlm_navigation_controls:
                graph.graph.nodes[current_state_id]["navigation_controls"] = vlm_navigation_controls
            if vlm_node_local_functions:
                graph.graph.nodes[current_state_id]["node_local_functions"] = vlm_node_local_functions
                graph.graph.nodes[current_state_id]["shallow_node_local_functions"] = vlm_node_local_functions
                setting_controls = _normalize_setting_controls_from_node_local_functions(
                    vlm_node_local_functions
                )
                if setting_controls:
                    graph.graph.nodes[current_state_id]["setting_controls"] = setting_controls
                    graph.graph.nodes[current_state_id]["value_controls"] = setting_controls
            if vlm_navigation_controls or vlm_node_local_functions:
                graph.save(graph_save_path)
            if uc_pt or uc_ct:
                tracker.record_llm_call(
                    "unseen_candidates", uc_pt, uc_ct,
                    action_index=actions_taken,
                )

            # 鈹€鈹€ VLM external content detection: skip entire state 鈹€鈹€鈹€鈹€
            if vlm_is_external:
                logger.info(
                    "VLM: external/third-party content detected at state %s 鈥?"
                    "marking all elements explored and backtracking",
                    current_state_id[:8],
                )
                for elem in actionable:
                    uid = elem.get("global_uid", "")
                    if uid:
                        memory.mark_explored(uid)
                    graph.mark_element_visited(current_state_id, elem["id"])
                actionable = []
                continue

            # VLM modal detection is metadata. A modal can be a real app
            # state, so do not close it before semantic filtering runs.
            if vlm_has_modal:
                logger.info(
                    "VLM: modal dialog detected at state %s; keeping it as "
                    "current state and reserving close controls for recovery",
                    current_state_id[:8],
                )

            # 鈹€鈹€ VLM-guided scroll discovery 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
            if vlm_needs_scroll:
                _vlm_scroll_expand(
                    graph, obs, app_name, current_state_id, memory,
                )

            # 鈹€鈹€ VLM-based filtering: skip dangerous/display/shallow 鈹€鈹€鈹€鈹€鈹€鈹€鈹€
            if vlm_skip_uids:
                for uid in vlm_skip_uids:
                    memory.mark_explored(uid)
                for elem in actionable:
                    if elem.get("global_uid", "") in vlm_skip_uids:
                        graph.mark_element_visited(current_state_id, elem["id"])
                actionable = [
                    e for e in actionable
                    if e.get("global_uid", "") not in vlm_skip_uids
                ]
                # State-machine model (stage 1): no inferred edges are created,
                # so there is nothing to clean up here anymore.

            # 鈹€鈹€ VLM-discovered elements: inject into actionable 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
            # Elements that VLM identified as navigation but couldn't map to
            # any framework candidate (filtered out by PASSIVE_CONTENT_TAGS
            # etc.).  We matched them to a11y tree entries by bbox IOU.
            if vlm_discovered:
                window_rect = _current_window_rect(obs, app_name)
                node_elements = graph.graph.nodes[current_state_id].get("elements", [])
                # Only skip if already in actionable (not in all node elements,
                # because elements may exist in the node but be filtered by
                # list-reflection or memory).
                actionable_coords = {
                    (e["screen_x"], e["screen_y"], e["width"], e["height"])
                    for e in actionable
                }
                for vd in vlm_discovered:
                    coord_key = (vd["screen_x"], vd["screen_y"],
                                 vd["width"], vd["height"])
                    if coord_key in actionable_coords:
                        continue
                    node_by_id = {
                        str(e.get("id", "")): e
                        for e in node_elements
                        if e.get("id")
                    }
                    mapped_id = str(vd.get("mapped_framework_id", "") or "")
                    mapped_existing = node_by_id.get(mapped_id) if mapped_id else None
                    mapped_existing_uid = (
                        str(mapped_existing.get("global_uid", "") or "")
                        if mapped_existing else ""
                    )
                    if mapped_existing_uid and memory.get_transition(mapped_existing_uid):
                        logger.info(
                            "VLM-discovered element skipped: %s already has "
                            "transition for mapped uid %s",
                            vd.get("vlm_element_name")
                            or vd.get("name")
                            or mapped_id,
                            mapped_existing_uid[:8],
                        )
                        continue

                    raw_name = str(vd.get("name") or "").strip()
                    raw_role = str(vd.get("role") or vd.get("tag") or "").strip().lower()
                    generic_names = {
                        "",
                        raw_role,
                        "push-button",
                        "toggle-button",
                        "label",
                        "icon",
                    }
                    vlm_name = str(vd.get("vlm_element_name") or "").strip()
                    is_row_container = raw_role in {"list-item", "row", "listitem"}
                    semantic_name = (
                        vlm_name
                        if (raw_name.lower() in generic_names or is_row_container)
                        else raw_name
                    )
                    if not semantic_name:
                        semantic_name = str(
                            vd.get("mapped_framework_name")
                            or vd.get("mapped_framework_text")
                            or raw_name
                            or ""
                        ).strip()
                    semantic_key = _normalize_identity(semantic_name)
                    semantic_existing = None
                    if semantic_key:
                        for ne in node_elements:
                            ne_name = str(
                                ne.get("vlm_semantic_name")
                                or ne.get("name")
                                or ne.get("text")
                                or ""
                            )
                            if _normalize_identity(ne_name) == semantic_key:
                                semantic_existing = ne
                                break
                    semantic_existing_uid = (
                        str(semantic_existing.get("global_uid", "") or "")
                        if semantic_existing else ""
                    )
                    if semantic_existing_uid and memory.get_transition(semantic_existing_uid):
                        logger.info(
                            "VLM-discovered element skipped: %s already has "
                            "transition for semantic uid %s",
                            semantic_name or vd.get("vlm_element_name", "?"),
                            semantic_existing_uid[:8],
                        )
                        continue
                    # Create element dict matching graph storage format
                    elem_id = str(uuid.uuid4())[:8]
                    guid = mapped_existing_uid or semantic_existing_uid or compute_global_uid(
                        app_name=app_name,
                        role=vd.get("role", vd.get("tag", "")),
                        name=semantic_name,
                        text="",
                        screen_x=vd["screen_x"],
                        screen_y=vd["screen_y"],
                        width=vd["width"],
                        height=vd["height"],
                        window_rect=window_rect,
                        container_chain=vd.get("container_chain", ""),
                    )
                    if guid and memory.get_transition(guid):
                        logger.info(
                            "VLM-discovered element skipped: %s already has "
                            "transition for uid %s",
                            semantic_name or vd.get("vlm_element_name", "?"),
                            guid[:8],
                        )
                        continue
                    # Permanent skips: system-dialog and foreign-app uids must
                    # never resurface via VLM rediscovery, otherwise we burn
                    # the action budget re-clicking dead-end elements.
                    if guid and memory.is_system_dialog(guid):
                        logger.info(
                            "VLM-discovered element skipped: %s triggers "
                            "system dialog (uid %s)",
                            semantic_name or vd.get("vlm_element_name", "?"),
                            guid[:8],
                        )
                        continue
                    if guid and memory.is_foreign_app(guid):
                        logger.info(
                            "VLM-discovered element skipped: %s leads to "
                            "foreign app (uid %s)",
                            semantic_name or vd.get("vlm_element_name", "?"),
                            guid[:8],
                        )
                        continue
                    # VLM explicitly identified this as navigation 鈥?override
                    # list-reflection's mark_explored if needed.  But only if
                    # this element has NEVER been truly clicked (no transition
                    # record).  If it has a recorded transition, it was already
                    # explored on another page and should stay explored.
                    failed_offscreen_uids = set(
                        graph.graph.nodes[current_state_id].get(
                            "offscreen_scroll_failed_uids", []
                        )
                        or []
                    )
                    if guid and guid in failed_offscreen_uids:
                        logger.info(
                            "VLM-discovered element skipped: %s previously "
                            "failed offscreen scroll on state %s",
                            semantic_name or vd.get("vlm_element_name", "?"),
                            current_state_id[:8],
                        )
                        continue
                    failed_coord_uids = set(
                        graph.graph.nodes[current_state_id].get(
                            "coord_refresh_failed_uids", []
                        )
                        or []
                    )
                    if guid and guid in failed_coord_uids:
                        logger.info(
                            "VLM-discovered element skipped: %s previously "
                            "failed live coordinate refresh on state %s",
                            semantic_name or vd.get("vlm_element_name", "?"),
                            current_state_id[:8],
                        )
                        continue
                    if memory.is_explored(guid) and not memory.get_transition(guid):
                        memory.unmark_explored(guid)
                    elem_dict = {
                        "id": elem_id,
                        "tag": vd.get("tag", "label"),
                        "name": semantic_name,
                        "text": "",
                        "role": vd.get("role", vd.get("tag", "label")),
                        "screen_x": vd["screen_x"],
                        "screen_y": vd["screen_y"],
                        "width": vd["width"],
                        "height": vd["height"],
                        "is_anchor": True,
                        "is_input_field": False,
                        "visited": False,
                        "global_uid": guid,
                        "vlm_discovered": True,
                        "vlm_semantic_name": semantic_name,
                        "vlm_category": vd.get("vlm_category", ""),
                        "vlm_element_name": vd.get("vlm_element_name", ""),
                        "vlm_score": vd.get("vlm_score", 0.5),
                        "vlm_exploration_priority": _normalize_exploration_priority(
                            vd.get("vlm_exploration_priority", None),
                            vd.get("vlm_score", 0.5),
                        ),
                        "vlm_entry_kind": vd.get("vlm_entry_kind", ""),
                        "vlm_exploration_policy": vd.get("vlm_exploration_policy", ""),
                        "vlm_group_id": vd.get("vlm_group_id", ""),
                        "execution_bbox_source": vd.get("execution_bbox_source", "a11y"),
                        "preserve_execution_bbox": bool(vd.get("preserve_execution_bbox", False)),
                        "a11y_bbox": vd.get("a11y_bbox", {}),
                        "vlm_bbox": vd.get("vlm_bbox", {}),
                        "mapped_framework_id": vd.get("mapped_framework_id", ""),
                        "mapped_framework_role": vd.get("mapped_framework_role", ""),
                        "mapped_framework_tag": vd.get("mapped_framework_tag", ""),
                        "mapped_framework_name": vd.get("mapped_framework_name", ""),
                        "mapped_framework_text": vd.get("mapped_framework_text", ""),
                    }
                    existing_by_uid = {
                        e.get("global_uid", ""): e
                        for e in node_elements
                        if e.get("global_uid")
                    }
                    if guid and guid in existing_by_uid:
                        elem_dict = dict(existing_by_uid[guid])
                        elem_dict["visited"] = False
                        elem_dict["vlm_discovered"] = True
                        elem_dict["vlm_semantic_name"] = semantic_name
                        elem_dict["vlm_category"] = vd.get("vlm_category", "")
                        elem_dict["vlm_score"] = vd.get("vlm_score", 0.5)
                        elem_dict["vlm_exploration_priority"] = _normalize_exploration_priority(
                            vd.get("vlm_exploration_priority", None),
                            vd.get("vlm_score", 0.5),
                        )
                        elem_dict["vlm_entry_kind"] = vd.get("vlm_entry_kind", "")
                        elem_dict["vlm_exploration_policy"] = vd.get("vlm_exploration_policy", "")
                        elem_dict["vlm_group_id"] = vd.get("vlm_group_id", "")
                        if vd.get("preserve_execution_bbox"):
                            elem_dict["screen_x"] = vd["screen_x"]
                            elem_dict["screen_y"] = vd["screen_y"]
                            elem_dict["width"] = vd["width"]
                            elem_dict["height"] = vd["height"]
                        elem_dict["execution_bbox_source"] = vd.get("execution_bbox_source", "a11y")
                        elem_dict["preserve_execution_bbox"] = bool(vd.get("preserve_execution_bbox", False))
                        elem_dict["a11y_bbox"] = vd.get("a11y_bbox", {})
                        elem_dict["vlm_bbox"] = vd.get("vlm_bbox", {})
                        elem_dict["mapped_framework_id"] = vd.get("mapped_framework_id", "")
                        elem_dict["mapped_framework_role"] = vd.get("mapped_framework_role", "")
                        elem_dict["mapped_framework_tag"] = vd.get("mapped_framework_tag", "")
                        elem_dict["mapped_framework_name"] = vd.get("mapped_framework_name", "")
                        elem_dict["mapped_framework_text"] = vd.get("mapped_framework_text", "")
                    # Add to graph node if not already there (by coords)
                    node_coords = {
                        (e["screen_x"], e["screen_y"], e["width"], e["height"])
                        for e in node_elements
                    }
                    if guid and guid in existing_by_uid:
                        pass
                    elif coord_key not in node_coords:
                        node_elements.append(elem_dict)
                    else:
                        # Element exists in node but was filtered (e.g. by
                        # list-reflection).  Find the existing dict to reuse
                        # its id/uid so graph tracking stays consistent.
                        for ne in node_elements:
                            if (ne["screen_x"], ne["screen_y"],
                                ne["width"], ne["height"]) == coord_key:
                                elem_dict = dict(ne)
                                elem_dict["visited"] = False
                                elem_dict["vlm_discovered"] = True
                                elem_dict["vlm_semantic_name"] = semantic_name
                                elem_dict["vlm_category"] = vd.get("vlm_category", "")
                                elem_dict["vlm_score"] = vd.get("vlm_score", 0.5)
                                elem_dict["vlm_exploration_priority"] = _normalize_exploration_priority(
                                    vd.get("vlm_exploration_priority", None),
                                    vd.get("vlm_score", 0.5),
                                )
                                elem_dict["vlm_entry_kind"] = vd.get("vlm_entry_kind", "")
                                elem_dict["vlm_exploration_policy"] = vd.get("vlm_exploration_policy", "")
                                elem_dict["vlm_group_id"] = vd.get("vlm_group_id", "")
                                elem_dict["execution_bbox_source"] = vd.get("execution_bbox_source", "a11y")
                                elem_dict["preserve_execution_bbox"] = bool(vd.get("preserve_execution_bbox", False))
                                elem_dict["a11y_bbox"] = vd.get("a11y_bbox", {})
                                elem_dict["vlm_bbox"] = vd.get("vlm_bbox", {})
                                elem_dict["mapped_framework_id"] = vd.get("mapped_framework_id", "")
                                elem_dict["mapped_framework_role"] = vd.get("mapped_framework_role", "")
                                elem_dict["mapped_framework_tag"] = vd.get("mapped_framework_tag", "")
                                elem_dict["mapped_framework_name"] = vd.get("mapped_framework_name", "")
                                elem_dict["mapped_framework_text"] = vd.get("mapped_framework_text", "")
                                break
                    actionable.append(elem_dict)
                    logger.info(
                        "VLM-discovered element injected: %s (tag=%s, iou=%.3f, score=%.1f)",
                        vd.get("vlm_element_name", vd.get("name", "?")),
                        vd.get("tag", "?"),
                        vd.get("match_iou", 0),
                        vd.get("vlm_score", 0.5),
                    )
                if vlm_discovered:
                    logger.info(
                        "VLM discovery: %d new elements injected at state %s",
                        len([e for e in actionable if e.get("vlm_discovered")]),
                        current_state_id[:8],
                    )
                    graph.save(graph_save_path)

        window_rect = _current_window_rect(obs, app_name)
        layer_blocked = _filter_actionable_to_active_top_layer(actionable)
        if layer_blocked:
            logger.info(
                "Top-layer BFS filter: skipped %d background elements at %s",
                len(layer_blocked),
                current_state_id[:8],
            )
            _mark_items_state_visited(layer_blocked, graph, current_state_id)
        value_entry_skipped = _filter_obvious_value_entry_controls(
            actionable,
            graph,
            memory,
            current_state_id,
        )
        if value_entry_skipped:
            logger.info(
                "Value-entry filter: skipped %d dense keypad controls at %s",
                value_entry_skipped,
                current_state_id[:8],
            )
        _filter_passive_labels_shadowed_by_child_controls(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )
        _dedupe_same_execution_targets(
            actionable,
            graph,
            memory,
            current_state_id,
            window_rect,
        )

        llm_framework_overlap = _compute_llm_framework_overlap(
            node_artifact_dir=node_artifact_dir,
            state_id=current_state_id,
            framework_unseen_candidates=actionable,
        )

        # Re-check actionable after VLM filtering
        if not actionable:
            continue

        if save_node_artifacts and node_artifact_dir and agent is not None:
            tracker.start_phase("vlm_click_region")
            graph_elements = graph.graph.nodes.get(current_state_id, {}).get("elements", [])
            cr_pt, cr_ct, click_regions = _maybe_generate_vlm_click_region_report(
                agent=agent,
                obs=obs,
                state_id=current_state_id,
                actionable=actionable,
                graph_elements=graph_elements,
                node_artifact_dir=node_artifact_dir,
            )
            if cr_pt or cr_ct:
                tracker.record_llm_call(
                    "click_region_selection",
                    cr_pt,
                    cr_ct,
                    action_index=actions_taken,
                )
            if click_regions:
                graph.save(graph_save_path)

        # 2. Pick the next element to interact with.
        #    Sort by exploration value.  VLM-injected sidebar rows are true
        #    navigation filters even when GTK exposes only the label bbox, so
        #    they should run before menus and shallow toolbar actions.
        actionable.sort(
            key=lambda e: _element_exploration_priority(e, vlm_nav_scores),
            reverse=True,
        )
        element = actionable[0]
        unseen_similarity = _compute_unseen_similarity_summary(
            selected=element,
            unseen_candidates=actionable,
        )

        # 3. Refresh element coordinates from live a11y tree, then build action
        tracker.start_phase("action_execution")
        element_identity = (
            element.get("global_uid")
            or element.get("mapped_framework_id")
            or element.get("id")
            or f"{element.get('tag')}:{element.get('name') or element.get('text')}"
        )
        element_bbox = tuple(element.get("bbox") or element.get("bounds") or ())
        coord_fail_key = f"{current_state_id}:{element_identity}:{element_bbox}"
        coord_ok = _refresh_element_coords(env, element, app_name)

        # D19: an offscreen-but-registered element is absent from the
        # first-viewport a11y tree, so the refresh above fails even though the
        # element is real and reachable by scrolling. Before treating this as a
        # lost element (hard reset), try to scroll it into view — which also
        # refreshes its live coords. Only the genuinely unrecoverable cases
        # fall through to the hard-reset path below.
        recovery_scroll_actions: List[Dict[str, Any]] = []
        if not coord_ok:
            recovered, obs, recovery_scroll_actions = _recover_coords_via_scroll(
                env, element, app_name, obs,
            )
            if recovered:
                coord_ok = True

        if not coord_ok:
            coord_refresh_fail_counts[coord_fail_key] = (
                coord_refresh_fail_counts.get(coord_fail_key, 0) + 1
            )
            fail_count = coord_refresh_fail_counts[coord_fail_key]
            element_name = element.get("name") or element.get("tag", "?")
            if fail_count >= _COORD_REFRESH_FAIL_LIMIT:
                logger.warning(
                    "Coord refresh failed for '%s' on state %s %d times; "
                    "marking stale element explored for this state",
                    element_name,
                    current_state_id[:8],
                    fail_count,
                )
                if element.get("id"):
                    graph.mark_element_visited(current_state_id, element["id"])
                _mark_state_failed_uid(
                    graph,
                    current_state_id,
                    element.get("global_uid", ""),
                    "coord_refresh_failed_uids",
                )
                total_elements_explored += 1
                dashboard.update_progress(
                    actions_taken,
                    total_elements_explored,
                    total_elements_discovered,
                )
                continue

            logger.warning(
                "Coord refresh failed for '%s' on state %s (%d/%d); "
                "attempting hard reset to recover",
                element_name,
                current_state_id[:8],
                fail_count,
                _COORD_REFRESH_FAIL_LIMIT,
            )
            reset_ok, obs = _hard_reset_and_replay(
                graph, env, app_name, current_state_id,
            )
            if reset_ok:
                coord_ok = _refresh_element_coords(env, element, app_name)
                if coord_ok:
                    coord_refresh_fail_counts.pop(coord_fail_key, None)
                else:
                    coord_refresh_fail_counts[coord_fail_key] = (
                        coord_refresh_fail_counts.get(coord_fail_key, 0) + 1
                    )
                    fail_count = coord_refresh_fail_counts[coord_fail_key]
                    logger.warning(
                        "Coord refresh still failed after hard reset for '%s' "
                        "on state %s (%d/%d)",
                        element_name,
                        current_state_id[:8],
                        fail_count,
                        _COORD_REFRESH_FAIL_LIMIT,
                    )
                    if fail_count >= _COORD_REFRESH_FAIL_LIMIT:
                        logger.warning(
                            "Coord refresh failure limit reached for '%s' on "
                            "state %s; marking stale element explored",
                            element_name,
                            current_state_id[:8],
                        )
                        if element.get("id"):
                            graph.mark_element_visited(current_state_id, element["id"])
                        _mark_state_failed_uid(
                            graph,
                            current_state_id,
                            element.get("global_uid", ""),
                            "coord_refresh_failed_uids",
                        )
                        total_elements_explored += 1
                        dashboard.update_progress(
                            actions_taken,
                            total_elements_explored,
                            total_elements_discovered,
                        )
                    continue
            else:
                logger.warning(
                    "Hard reset to %s failed; resyncing",
                    current_state_id[:8],
                )
                current_state_id, obs = _resync_current_state(
                    graph, env, obs, app_name, screenshot_dir, ocr,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                )
                if current_state_id is None:
                    logger.error("Resync failed after coord-refresh hard reset; aborting")
                    break
                continue

        visible_ok, obs, pre_scroll_actions = _ensure_element_visible_for_click(
            env=env,
            obs=obs,
            element=element,
            app_name=app_name,
        )
        if not visible_ok:
            logger.warning(
                "Element '%s' remains offscreen on state %s; marking it "
                "explored to avoid an offscreen no-op click",
                element.get("vlm_semantic_name")
                or element.get("name")
                or element.get("text")
                or element.get("tag", "?"),
                current_state_id[:8],
            )
            graph.mark_element_visited(current_state_id, element["id"])
            memory.mark_explored(element.get("global_uid", ""))
            _mark_state_failed_uid(
                graph,
                current_state_id,
                element.get("global_uid", ""),
                "offscreen_scroll_failed_uids",
            )
            element["offscreen_scroll_failed"] = True
            total_elements_explored += 1
            dashboard.update_progress(
                actions_taken,
                total_elements_explored,
                total_elements_discovered,
            )
            continue

        all_page_elements = graph.graph.nodes[current_state_id].get("elements", [])
        action, element_label = _build_action(
            agent, env, obs, element, app_name,
            all_elements=all_page_elements,
        )
        if action is None:
            graph.mark_element_visited(current_state_id, element["id"])
            memory.mark_explored(element.get("global_uid", ""))
            total_elements_explored += 1
            dashboard.update_progress(actions_taken, total_elements_explored, total_elements_discovered)
            continue

        before_screenshot_bytes = obs.get("screenshot")
        before_screenshot_path = graph.graph.nodes.get(current_state_id, {}).get(
            "screenshot_path", ""
        )
        if not before_screenshot_path:
            before_screenshot_path = _save_screenshot(
                before_screenshot_bytes, screenshot_dir,
                f"before_{current_state_id}_{element['id']}"
            )

        dashboard.update_next_action(element_label)
        dashboard.update_phase("Executing")
        search_probe_meta: Dict[str, Any] = {}
        post_action_obs: Optional[Dict[str, Any]] = None
        if _is_search_probe_element(element):
            action, post_action_obs, search_probe_meta = _execute_search_probe_action(
                env,
                obs,
                element,
                action,
            )
        else:
            _execute_action_sequence(env, action)
        if pre_scroll_actions:
            action = _prepend_action_sequence(pre_scroll_actions, action)
        elif recovery_scroll_actions:
            # D19: the element was scrolled into view during coord recovery
            # (not by the visibility check above, which then found it already
            # visible and returned no actions). Prepend the recovery scrolls so
            # replay reproduces the scroll-then-click sequence.
            action = _prepend_action_sequence(recovery_scroll_actions, action)
        actions_taken += 1
        tracker.start_phase("ui_wait")
        dashboard.update_phase("Waiting for UI")
        if post_action_obs is None:
            time.sleep(ACTION_WAIT_S)

        # Mark element globally visited immediately after clicking
        graph.mark_element_visited(current_state_id, element["id"])
        memory.mark_explored(element.get("global_uid", ""))
        total_elements_explored += 1

        # 4. Capture new observation
        tracker.start_phase("post_action_registration")
        obs = post_action_obs or _get_obs_resilient(
            env,
            previous_obs=obs,
            require_a11y=bool(getattr(env, "require_a11y_tree", True)),
        )

        # 4b. Foreign-app detection: if the action opened a window belonging
        # to another application, keep it as a graph leaf, then close it and
        # stay on the parent app page.
        if _detect_foreign_app(obs, app_name, memory=memory):
            elem_uid = element.get("global_uid", "")
            memory.mark_foreign_app(elem_uid)
            logger.info(
                "Foreign app detected after clicking '%s' (uid=%s) 鈥?"
                "recording leaf, closing, and blacklisting",
                element_label, elem_uid[:8] if elem_uid else "?",
            )
            parent_path = graph.get_action_path(current_state_id)
            new_action_entry = action if isinstance(action, list) else [action]
            child_path = parent_path + new_action_entry
            visual_change = _compute_self_loop_visual_change(
                before_screenshot_bytes,
                obs.get("screenshot"),
            )
            foreign_state_id = _register_visual_self_loop_state(
                graph=graph,
                obs=obs,
                app_name=app_name,
                screenshot_dir=screenshot_dir,
                action_path=child_path,
                node_artifact_dir=node_artifact_dir,
                save_node_artifacts=save_node_artifacts,
                parent_state_id=current_state_id,
                element_label=element_label,
                visual_change=visual_change,
            )
            semantic_desc = element_label
            page_description = "Foreign application/page opened by this action."
            should_create_node: Optional[bool] = True
            node_decision_reason = "Foreign app was opened; record it as a non-explored leaf."
            state_change_type = "new_page"
            screenshot_usable = True
            transition_should_explore = False
            visual_unusable_reason = ""
            visible_content_summary = ""
            transition_semantic_repair: Dict[str, Any] = {}
            sem_pt = sem_ct = 0
            if agent is not None and not dfs_only_debug:
                (
                    semantic_desc,
                    _can_continue_directly,
                    page_description,
                    sem_pt,
                    sem_ct,
                    _action_matched,
                    _vlm_should_create,
                    node_decision_reason,
                    state_change_type,
                    screenshot_usable,
                    transition_should_explore,
                    visual_unusable_reason,
                    visible_content_summary,
                    transition_semantic_repair,
                    _needs_wait,
                    _wait_seconds,
                    _wait_reason,
                ) = _get_transition_analysis(
                    agent,
                    before_screenshot_bytes,
                    obs.get("screenshot"),
                    element_label,
                    app_name,
                    next_element=None,
                )
                should_create_node = True
                if sem_pt or sem_ct:
                    tracker.record_llm_call(
                        "foreign_app_transition_analysis",
                        sem_pt,
                        sem_ct,
                        action_index=actions_taken,
                        meta={
                            "element_label": element_label,
                            "should_create_node": should_create_node,
                            "state_change_type": state_change_type,
                            "screenshot_usable": screenshot_usable,
                            "should_explore": transition_should_explore,
                        },
                    )
            if foreign_state_id:
                if transition_semantic_repair:
                    element_label = _apply_transition_semantic_repair(
                        graph=graph,
                        state_id=current_state_id,
                        element=element,
                        original_label=element_label,
                        semantic_repair=transition_semantic_repair,
                        node_artifact_dir=node_artifact_dir,
                        save_node_artifacts=save_node_artifacts,
                    )
                node_data = graph.graph.nodes.get(foreign_state_id, {})
                node_data["no_explore"] = True
                node_data["foreign_app_leaf"] = True
                node_data["visual_leaf_state"] = True
                node_data["page_description"] = page_description
                node_data["node_decision_reason"] = node_decision_reason
                node_data["state_change_type"] = state_change_type
                node_data["screenshot_usable"] = screenshot_usable
                node_data["should_explore"] = False
                node_data["visual_unusable_reason"] = visual_unusable_reason
                node_data["visible_content_summary"] = visible_content_summary
                if not screenshot_usable:
                    node_data["screenshot_unreliable"] = True
                    node_data["state_type"] = "visual_unreliable"
                graph.add_transition(
                    src=current_state_id,
                    dst=foreign_state_id,
                    action=action,
                    element_id=element["id"],
                    element_label=element_label,
                    semantic_description=semantic_desc,
                )
                if graph.graph.has_edge(current_state_id, foreign_state_id):
                    edge_data = graph.graph.edges[current_state_id, foreign_state_id]
                    edge_data["foreign_app"] = True
                    edge_data["semantic_deferred"] = False
                    edge_data["before_screenshot_path"] = before_screenshot_path
                    edge_data["after_screenshot_path"] = node_data.get("screenshot_path", "")
                    edge_data["visual_self_change"] = bool(visual_change)
                    edge_data["visual_change"] = visual_change or {}
                    edge_data["should_create_node"] = should_create_node
                    edge_data["node_decision_reason"] = node_decision_reason
                    edge_data["state_change_type"] = state_change_type
                    edge_data["screenshot_usable"] = screenshot_usable
                    edge_data["should_explore"] = transition_should_explore
                    edge_data["visual_unusable_reason"] = visual_unusable_reason
                    edge_data["visible_content_summary"] = visible_content_summary
                    edge_data["semantic_repair"] = transition_semantic_repair
                    edge_data["search_probe"] = search_probe_meta
                if save_node_artifacts and transition_log_path:
                    _append_transition_record(
                        transition_log_path=transition_log_path,
                        src=current_state_id,
                        dst=foreign_state_id,
                        element_id=element.get("id", ""),
                        element_label=element_label,
                        action=action,
                        semantic_description=semantic_desc,
                        action_index=actions_taken,
                        unseen_similarity=unseen_similarity,
                        llm_framework_overlap=llm_framework_overlap,
                        before_screenshot_path=before_screenshot_path,
                        after_screenshot_path=node_data.get("screenshot_path", ""),
                        semantic_deferred=False,
                        visual_self_change=bool(visual_change),
                        visual_change=visual_change,
                        should_create_node=should_create_node,
                        node_decision_reason=node_decision_reason,
                        state_change_type=state_change_type,
                        screenshot_usable=screenshot_usable,
                        should_explore=transition_should_explore,
                        visual_unusable_reason=visual_unusable_reason,
                        visible_content_summary=visible_content_summary,
                        semantic_repair=transition_semantic_repair,
                        search_probe=search_probe_meta,
                    )
                bfs_enqueued.add(foreign_state_id)
                rtracker.record_new_state()
                graph.save(graph_save_path)
            elog.log_action(
                actions_taken, current_state_id, foreign_state_id or current_state_id,
                element_label, "foreign-app",
            )
            _dismiss_foreign_window(env, app_name)
            obs = _get_obs_resilient(
                env,
                previous_obs=obs,
                require_a11y=bool(getattr(env, "require_a11y_tree", True)),
            )
            # Stay on current state
            continue

        # 4c. System-dialog detection: file pickers, color choosers, etc.
        # These are same-app dialogs that open a generic OS component.
        # Not worth exploring 鈥?dismiss and mark element as explored.
        if _detect_system_dialog(obs, app_name):
            elem_uid = element.get("global_uid", "")
            memory.mark_system_dialog(elem_uid)
            logger.info(
                "System dialog detected after clicking '%s' (uid=%s) 鈥?"
                "dismissing with Escape",
                element_label, elem_uid[:8] if elem_uid else "?",
            )
            elog.log_action(
                actions_taken, current_state_id, current_state_id,
                element_label, "system-dialog",
            )
            _execute_action_sequence(env, {
                "action_type": "PRESS",
                "parameters": {"key": "escape"},
            })
            time.sleep(ACTION_WAIT_S)
            obs = _get_obs_resilient(
                env,
                previous_obs=obs,
                require_a11y=bool(getattr(env, "require_a11y_tree", True)),
            )
            # Resync: Escape may have closed a transient overlay (dropdown
            # menu, popup) underneath the system dialog.  Re-capture the
            # live state so we don't keep clicking stale coordinates.
            resynced_id, obs = _register_state(
                graph, obs, app_name, screenshot_dir,
                action_path=graph.get_action_path(current_state_id),
                ocr=ocr,
                node_artifact_dir=node_artifact_dir,
                save_node_artifacts=save_node_artifacts,
                env=env,
            )
            if resynced_id and resynced_id != current_state_id:
                logger.info(
                    "System-dialog resync: state changed %s 鈫?%s",
                    current_state_id[:8], resynced_id[:8],
                )
                # Re-queue the old state so its remaining elements
                # get another chance (e.g. dropdown will be re-opened).
                bfs_queue.appendleft(current_state_id)
                current_state_id = resynced_id
            continue

        # 5. Focus recovery (D10)
        obs = _recover_focus(env, obs, app_name)

        # 6. Register the new state
        parent_path = graph.get_action_path(current_state_id)
        new_action_entry = action if isinstance(action, list) else [action]
        child_path = parent_path + new_action_entry

        new_state_id, obs = _register_state(
            graph,
            obs,
            app_name,
            screenshot_dir,
            action_path=child_path,
            ocr=ocr,
            node_artifact_dir=node_artifact_dir,
            save_node_artifacts=save_node_artifacts,
            env=env,
        )
        if new_state_id is None:
            logger.warning("State registration failed after action, resyncing")
            elem_uid = element.get("global_uid", "")
            graph.unmark_element_visited(current_state_id, element["id"])
            if elem_uid:
                memory.unmark_explored(elem_uid)
            total_elements_explored = max(0, total_elements_explored - 1)
            logger.info(
                "Registration rollback: unmarked '%s' (uid=%s); no transition was recorded",
                element_label, elem_uid[:8] if elem_uid else "?",
            )
            current_state_id, obs = _resync_current_state(
                graph, env, obs, app_name, screenshot_dir, ocr,
                node_artifact_dir=node_artifact_dir,
                save_node_artifacts=save_node_artifacts,
            )
            if current_state_id is None:
                logger.error("Resync failed after registration failure 鈥?aborting")
                break
            continue

        # Track element discovery for newly added states
        new_state_elems = graph.graph.nodes.get(new_state_id, {}).get("elements", [])
        if new_state_id != current_state_id:
            total_elements_discovered += len(new_state_elems)

        # 鈹€鈹€ D11: Self-loop pruning (state-diff gate) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
        # If the action did not change the UI state, record it as a no-op
        # self-loop and stay on the current state (skip DFS descent).
        is_self_loop = _states_equivalent_for_self_loop(
            graph, new_state_id, current_state_id,
        )

        after_screenshot_bytes = None
        visual_change = None
        visual_self_change = False
        promoted_visual_self_loop = False
        visual_should_create_node: Optional[bool] = None
        visual_node_decision_reason = ""
        visual_state_change_type = ""
        visual_semantic_desc = ""
        visual_page_description = ""
        visual_screenshot_usable = True
        visual_should_explore = True
        visual_unusable_reason = ""
        visual_visible_content_summary = ""
        visual_semantic_repair: Dict[str, Any] = {}
        visual_state_type = ""
        if is_self_loop:
            after_screenshot_bytes = obs.get("screenshot")
            visual_change = _compute_self_loop_visual_change(
                before_screenshot_bytes,
                after_screenshot_bytes,
            )
            visual_self_change = bool(visual_change)
            # NOTE: visual self-loop promotion is DISABLED. Once the a11y
            # skeleton says we are still on the same state, treat the action
            # as a no-op self-loop unconditionally. Data (setting, 2026-06-03)
            # showed the VLM "promote self-loop to node" path was 30:3 net
            # noise: it minted 31 spurious vsc_ sink nodes (e.g. re-clicking
            # the already-selected sidebar item / a static header label), with
            # ZERO cases where a11y-recapture or the VLM correctly rescued a
            # real transition that a11y had missed. The misleading driver was
            # _compute_pixel_diff_region drawing a half-screen bounding box
            # around ~212px of scattered hover/cursor noise, which fooled the
            # VLM into "new_page". Forcing visual_self_change=False short-
            # circuits the recapture (1743), the VLM call (1789), and the node
            # promotion (1845); the action is still recorded as a no-op
            # self-loop edge below (1924+).
            visual_self_change = False
            if (
                visual_self_change
                and env is not None
                and _should_recapture_visual_self_loop_a11y(element, vlm_nav_scores)
            ):
                logger.info(
                    "Visual self-loop after '%s'; recapturing a11y before "
                    "recording as self-loop",
                    element_label,
                )
                time.sleep(SELF_LOOP_A11Y_RECAPTURE_DELAY_S)
                retry_obs = _get_obs_resilient(
                    env,
                    previous_obs=obs,
                    require_a11y=bool(getattr(env, "require_a11y_tree", True)),
                    attempts=1,
                )
                retry_state_id, retry_obs = _register_state(
                    graph,
                    retry_obs,
                    app_name,
                    screenshot_dir,
                    action_path=child_path,
                    ocr=ocr,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                    env=env,
                )
                if retry_state_id and not _states_equivalent_for_self_loop(
                    graph, retry_state_id, current_state_id,
                ):
                    logger.info(
                        "A11y recapture resolved visual self-loop: %s -> %s",
                        current_state_id[:8],
                        retry_state_id[:8],
                    )
                    previous_new_state_id = new_state_id
                    new_state_id = retry_state_id
                    obs = retry_obs
                    new_state_elems = graph.graph.nodes.get(
                        new_state_id, {}
                    ).get("elements", [])
                    if previous_new_state_id == current_state_id:
                        total_elements_discovered += len(new_state_elems)
                    is_self_loop = False

            if (
                is_self_loop
                and visual_self_change
                and agent is not None
                and not dfs_only_debug
            ):
                (
                    visual_semantic_desc,
                    _can_continue_after_visual,
                    visual_page_description,
                    sem_pt,
                    sem_ct,
                    _visual_action_matched,
                    visual_should_create_node,
                    visual_node_decision_reason,
                    visual_state_change_type,
                    visual_screenshot_usable,
                    visual_should_explore,
                    visual_unusable_reason,
                    visual_visible_content_summary,
                    visual_semantic_repair,
                    visual_needs_wait,
                    visual_wait_seconds,
                    visual_wait_reason,
                ) = _get_transition_analysis(
                    agent,
                    before_screenshot_bytes,
                    after_screenshot_bytes,
                    element_label,
                    app_name,
                    next_element=None,
                )
                if sem_pt or sem_ct:
                    tracker.record_llm_call(
                        "visual_self_loop_node_decision",
                        sem_pt,
                        sem_ct,
                        action_index=actions_taken,
                        meta={
                            "element_label": element_label,
                            "should_create_node": visual_should_create_node,
                            "state_change_type": visual_state_change_type,
                            "screenshot_usable": visual_screenshot_usable,
                            "should_explore": visual_should_explore,
                        },
                    )
                logger.info(
                    "VLM visual-node decision for '%s': create=%s explore=%s usable=%s type=%s reason=%s",
                    element_label,
                    visual_should_create_node,
                    visual_should_explore,
                    visual_screenshot_usable,
                    visual_state_change_type,
                    visual_node_decision_reason,
                )

            if (
                is_self_loop
                and visual_self_change
                and (
                    visual_should_create_node
                    if visual_should_create_node is not None
                    else _should_promote_visual_self_loop_surface(
                        element, visual_change, window_rect,
                    )
                )
            ):
                visual_state_type = _visual_state_type_for_transition(
                    visual_state_change_type,
                    element,
                    visual_screenshot_usable,
                )
                visual_state_id = _register_visual_self_loop_state(
                    graph=graph,
                    obs=obs,
                    app_name=app_name,
                    screenshot_dir=screenshot_dir,
                    action_path=child_path,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                    parent_state_id=current_state_id,
                    element_label=element_label,
                    visual_change=visual_change,
                    opening_action=action,
                    before_screenshot_path=before_screenshot_path,
                    state_type=visual_state_type,
                    state_change_type=visual_state_change_type,
                    page_description=(
                        visual_page_description or visual_semantic_desc or element_label
                    ),
                    node_decision_reason=visual_node_decision_reason,
                    screenshot_usable=visual_screenshot_usable,
                    should_explore=visual_should_explore,
                    visual_unusable_reason=visual_unusable_reason,
                    visible_content_summary=visual_visible_content_summary,
                )
                if visual_state_id and visual_state_id != current_state_id:
                    logger.info(
                        "Visual self-loop promoted to deferred visual node: "
                        "%s -> %s via '%s'",
                        current_state_id[:8],
                        visual_state_id[:8],
                        element_label,
                    )
                    new_state_id = visual_state_id
                    new_state_elems = graph.graph.nodes.get(
                        new_state_id, {}
                    ).get("elements", [])
                    graph.graph.nodes[new_state_id]["page_description"] = (
                        visual_page_description or visual_semantic_desc or element_label
                    )
                    graph.graph.nodes[new_state_id]["node_decision_reason"] = (
                        visual_node_decision_reason
                    )
                    graph.graph.nodes[new_state_id]["state_change_type"] = (
                        visual_state_change_type
                    )
                    graph.graph.nodes[new_state_id]["screenshot_usable"] = (
                        visual_screenshot_usable
                    )
                    graph.graph.nodes[new_state_id]["should_explore"] = (
                        visual_should_explore
                    )
                    graph.graph.nodes[new_state_id]["visible_content_summary"] = (
                        visual_visible_content_summary
                    )
                    graph.graph.nodes[new_state_id]["state_type"] = visual_state_type
                    graph.graph.nodes[new_state_id]["visual_state_type"] = visual_state_type
                    if not visual_screenshot_usable:
                        graph.graph.nodes[new_state_id]["screenshot_unreliable"] = True
                        graph.graph.nodes[new_state_id]["state_type"] = "visual_unreliable"
                    total_elements_discovered += len(new_state_elems)
                    is_self_loop = False
                    promoted_visual_self_loop = True

        if is_self_loop:
            self_loop_semantic_deferred = bool(
                visual_self_change and defer_transition_analysis and not dfs_only_debug
            )
            self_loop_before_path = ""
            self_loop_after_path = ""
            self_loop_semantic_desc = "no-op (self-loop)"
            if visual_self_change:
                # The node screenshot may have been overwritten when the same
                # structural state was re-registered, so keep edge-level
                # screenshots for deferred analysis.
                edge_name = f"{actions_taken}_{current_state_id}_{element['id']}_self_change"
                self_loop_before_path = _save_screenshot(
                    before_screenshot_bytes, screenshot_dir, f"before_{edge_name}"
                )
                self_loop_after_path = _save_screenshot(
                    after_screenshot_bytes, screenshot_dir, f"after_{edge_name}"
                )
                self_loop_semantic_desc = element_label
                if visual_semantic_desc:
                    self_loop_semantic_desc = visual_semantic_desc

                if (
                    not visual_semantic_desc
                    and not dfs_only_debug
                    and not defer_transition_analysis
                ):
                    (
                        self_loop_semantic_desc,
                        _can_continue_directly,
                        page_description,
                        sem_pt,
                        sem_ct,
                        _action_matched,
                        _should_create_node,
                        _node_decision_reason,
                        _state_change_type,
                        _screenshot_usable,
                        _should_explore,
                        _visual_unusable_reason,
                        _visible_content_summary,
                        _semantic_repair,
                        _needs_wait,
                        _wait_seconds,
                        _wait_reason,
                    ) = _get_transition_analysis(
                        agent,
                        before_screenshot_bytes,
                        after_screenshot_bytes,
                        element_label,
                        app_name,
                        next_element=None,
                    )
                    if _semantic_repair:
                        visual_semantic_repair = _semantic_repair
                    if sem_pt or sem_ct:
                        tracker.record_llm_call(
                            "transition_analysis",
                            sem_pt,
                            sem_ct,
                            action_index=actions_taken,
                            meta={
                                "element_label": element_label,
                                "visual_self_change": True,
                            },
                        )
                    if page_description and current_state_id in graph.graph:
                        graph.graph.nodes[current_state_id]["page_description"] = page_description

            if visual_semantic_repair:
                element_label = _apply_transition_semantic_repair(
                    graph=graph,
                    state_id=current_state_id,
                    element=element,
                    original_label=element_label,
                    semantic_repair=visual_semantic_repair,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                )
            graph.add_transition(
                src=current_state_id,
                dst=current_state_id,
                action=action,
                element_id=element["id"],
                element_label=element_label,
                semantic_description=self_loop_semantic_desc,
            )
            if graph.graph.has_edge(current_state_id, current_state_id):
                edge_data = graph.graph.edges[current_state_id, current_state_id]
                edge_data["visual_self_change"] = visual_self_change
                if visual_self_change:
                    edge_data["visual_change"] = visual_change or {}
                    edge_data["before_screenshot_path"] = self_loop_before_path
                    edge_data["after_screenshot_path"] = self_loop_after_path
                    edge_data["semantic_deferred"] = self_loop_semantic_deferred
                    if self_loop_semantic_deferred:
                        edge_data["page_description"] = ""
                    edge_data["screenshot_usable"] = visual_screenshot_usable
                    edge_data["should_explore"] = visual_should_explore
                    edge_data["visual_unusable_reason"] = visual_unusable_reason
                    edge_data["visible_content_summary"] = visual_visible_content_summary
                    edge_data["semantic_repair"] = visual_semantic_repair
                    edge_data["search_probe"] = search_probe_meta
                    edge_data["visual_state_type"] = _visual_state_type_for_transition(
                        visual_state_change_type,
                        element,
                        visual_screenshot_usable,
                    )
                    edge_data["visual_parent_state_id"] = current_state_id
                    edge_data["opening_action"] = _action_as_sequence(action)
                    edge_data["recovery_action"] = _default_visual_recovery_action()
            # Record self-loop in transition map too
            elem_uid = element.get("global_uid", "")
            if elem_uid:
                memory.record_transition(elem_uid, current_state_id, element_label)
            if save_node_artifacts and transition_log_path:
                _append_transition_record(
                    transition_log_path=transition_log_path,
                    src=current_state_id,
                    dst=current_state_id,
                    element_id=element.get("id", ""),
                    element_label=element_label,
                    action=action,
                    semantic_description=self_loop_semantic_desc,
                    action_index=actions_taken,
                    unseen_similarity=unseen_similarity,
                    llm_framework_overlap=llm_framework_overlap,
                    before_screenshot_path=self_loop_before_path,
                    after_screenshot_path=self_loop_after_path,
                    semantic_deferred=self_loop_semantic_deferred,
                    visual_self_change=visual_self_change,
                    visual_change=visual_change,
                    should_create_node=visual_should_create_node,
                    node_decision_reason=visual_node_decision_reason,
                    state_change_type=visual_state_change_type,
                    screenshot_usable=visual_screenshot_usable,
                    should_explore=visual_should_explore,
                    visual_unusable_reason=visual_unusable_reason,
                    visible_content_summary=visual_visible_content_summary,
                    semantic_repair=visual_semantic_repair,
                    search_probe=search_probe_meta,
                    visual_state_type=(
                        _visual_state_type_for_transition(
                            visual_state_change_type,
                            element,
                            visual_screenshot_usable,
                        )
                        if visual_self_change
                        else ""
                    ),
                    visual_parent_state_id=current_state_id if visual_self_change else "",
                    opening_action=action if visual_self_change else None,
                    recovery_action=_default_visual_recovery_action() if visual_self_change else None,
                )
            elog.log_action(
                actions_taken, current_state_id, current_state_id,
                element_label, "visual-self-change" if visual_self_change else "no-op",
            )
            page_name = elog.derive_page_name(all_state_elems, app_name, current_state_id)
            dashboard.record_action(
                actions_taken,
                page_name,
                page_name,
                f"{element_label} (visual self-change)"
                if visual_self_change else f"{element_label} (self-loop)",
            )
            dashboard.update_progress(actions_taken, total_elements_explored, total_elements_discovered)
            if visual_self_change:
                logger.info(
                    ">>> Step #%d: [%s] --%s--> [same page] | "
                    "Visual change pixels=%.4f%% bbox_area=%.4f%% "
                    "density=%.4f%% bbox=%s",
                    actions_taken,
                    page_name,
                    element_label,
                    (visual_change or {}).get("changed_fraction", 0.0) * 100,
                    (visual_change or {}).get("bbox_fraction", 0.0) * 100,
                    (visual_change or {}).get("changed_density", 0.0) * 100,
                    (visual_change or {}).get("bbox", []),
                )
                logger.info(
                    "Self-loop visual change: action '%s' changed pixels in state %s",
                    element_label,
                    current_state_id[:8],
                )
            else:
                logger.info(
                    ">>> Step #%d: [%s] --%s--> [same page] | No state change",
                    actions_taken, page_name, element_label,
                )
                logger.info(
                    "Self-loop pruned: action '%s' did not change state %s",
                    element_label, current_state_id[:8],
                )
            rtracker.record_action(page_name, element_label, is_self_loop=not visual_self_change)
            graph.save(graph_save_path)

            continue  # Stay on current state 鈥?no DFS descent

        # 鈹€鈹€ D11: Element-delta propagation 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
        # When arriving at a genuinely different state, propagate semantic
        # overlap as "seen" (NOT explored) so DFS does not prematurely
        # skip still-unexplored elements in downstream states.
        src_elements = graph.graph.nodes.get(current_state_id, {}).get(
            "elements", []
        )
        if src_elements:
            src_uids = {
                e.get("global_uid", "") for e in src_elements
                if e.get("global_uid")
            }
            dst_elements = graph.graph.nodes.get(new_state_id, {}).get(
                "elements", []
            )
            inherited = 0
            for e in dst_elements:
                uid = e.get("global_uid", "")
                if uid and uid in src_uids:
                    memory.mark_seen(uid)
                    inherited += 1
            if inherited > 0:
                logger.debug(
                    "Element-delta: %d inherited elements auto-marked "
                    "seen in state %s",
                    inherited, new_state_id[:8],
                )

        # 7. Record transition.  Expensive VLM transition semantics are
        #    deferred by default so graph collection is not blocked by
        #    per-edge language calls.
        tracker.start_phase(
            "transition_recording" if defer_transition_analysis else "transition_analysis"
        )
        can_continue_directly = False
        page_description = ""
        action_matched = True
        should_create_node = True
        node_decision_reason = ""
        state_change_type = ""
        screenshot_usable = True
        transition_should_explore = True
        transition_unusable_reason = ""
        transition_visible_content_summary = ""
        transition_semantic_repair: Dict[str, Any] = {}
        needs_additional_wait = False
        additional_wait_seconds = 0.0
        additional_wait_reason = ""
        after_screenshot_bytes = obs.get("screenshot")
        after_screenshot_path = graph.graph.nodes.get(new_state_id, {}).get(
            "screenshot_path", ""
        )
        if not after_screenshot_path:
            after_screenshot_path = _save_screenshot(
                after_screenshot_bytes, screenshot_dir,
                f"after_{current_state_id}_{element['id']}_{new_state_id}"
            )
        semantic_deferred = False
        if dfs_only_debug or agent is None:
            semantic_deferred = bool(defer_transition_analysis and not dfs_only_debug)
            semantic_desc = element_label
            can_continue_directly = True
            if visual_semantic_desc:
                semantic_desc = visual_semantic_desc
            if visual_page_description:
                page_description = visual_page_description
        else:
            if visual_semantic_desc:
                semantic_desc = visual_semantic_desc
                page_description = visual_page_description
                should_create_node = (
                    visual_should_create_node
                    if visual_should_create_node is not None
                    else True
                )
                node_decision_reason = visual_node_decision_reason
                state_change_type = visual_state_change_type
                screenshot_usable = visual_screenshot_usable
                transition_should_explore = visual_should_explore
                transition_unusable_reason = visual_unusable_reason
                transition_visible_content_summary = visual_visible_content_summary
                can_continue_directly = True
            else:
                # Compute remaining actionable elements to inform side-effect LLM
                _remaining_raw = graph.get_unvisited_elements(current_state_id)
                _remaining_act, _, _, _ = memory.filter_unvisited(
                    _remaining_raw, window_rect,
                )
                _next_elem = _remaining_act[0] if _remaining_act else None

                (
                    semantic_desc,
                    can_continue_directly,
                    page_description,
                    sem_pt,
                    sem_ct,
                    action_matched,
                    should_create_node,
                    node_decision_reason,
                    state_change_type,
                    screenshot_usable,
                    transition_should_explore,
                    transition_unusable_reason,
                    transition_visible_content_summary,
                    transition_semantic_repair,
                    needs_additional_wait,
                    additional_wait_seconds,
                    additional_wait_reason,
                ) = (
                    _get_transition_analysis(
                        agent,
                        before_screenshot_bytes,
                        after_screenshot_bytes,
                        element_label,
                        app_name,
                        next_element=_next_elem,
                    )
                )
                if sem_pt or sem_ct:
                    tracker.record_llm_call(
                        "transition_analysis", sem_pt, sem_ct,
                        action_index=actions_taken,
                        meta={
                            "element_label": element_label,
                            "can_continue": can_continue_directly,
                            "action_matched": action_matched,
                            "should_create_node": should_create_node,
                            "state_change_type": state_change_type,
                            "screenshot_usable": screenshot_usable,
                            "should_explore": transition_should_explore,
                        },
                    )
                if needs_additional_wait:
                    wait_action = {
                        "action_type": "WAIT",
                        "parameters": {
                            "seconds": additional_wait_seconds,
                            "reason": additional_wait_reason or "transition_loading",
                        },
                    }
                    logger.info(
                        "Transition analysis requested wait %.1fs after '%s': %s",
                        additional_wait_seconds,
                        element_label,
                        additional_wait_reason or "loading/partial render",
                    )
                    _execute_action_sequence(env, wait_action)
                    action = _append_action_sequence(action, wait_action)
                    new_action_entry = action if isinstance(action, list) else [action]
                    child_path = parent_path + new_action_entry
                    obs = _get_obs_resilient(
                        env,
                        previous_obs=obs,
                        require_a11y=bool(getattr(env, "require_a11y_tree", True)),
                        attempts=1,
                    )
                    waited_state_id, obs = _register_state(
                        graph,
                        obs,
                        app_name,
                        screenshot_dir,
                        action_path=child_path,
                        ocr=ocr,
                        node_artifact_dir=node_artifact_dir,
                        save_node_artifacts=save_node_artifacts,
                        env=env,
                    )
                    if waited_state_id:
                        new_state_id = waited_state_id
                        new_state_elems = graph.graph.nodes.get(
                            new_state_id, {}
                        ).get("elements", [])
                        after_screenshot_bytes = obs.get("screenshot")
                        after_screenshot_path = graph.graph.nodes.get(
                            new_state_id, {}
                        ).get("screenshot_path", after_screenshot_path)
                        (
                            semantic_desc,
                            can_continue_directly,
                            page_description,
                            wait_sem_pt,
                            wait_sem_ct,
                            action_matched,
                            should_create_node,
                            node_decision_reason,
                            state_change_type,
                            screenshot_usable,
                            transition_should_explore,
                            transition_unusable_reason,
                            transition_visible_content_summary,
                            transition_semantic_repair,
                            _still_needs_wait,
                            _ignored_wait_seconds,
                            _ignored_wait_reason,
                        ) = _get_transition_analysis(
                            agent,
                            before_screenshot_bytes,
                            after_screenshot_bytes,
                            element_label,
                            app_name,
                            next_element=_next_elem,
                        )
                        if wait_sem_pt or wait_sem_ct:
                            tracker.record_llm_call(
                                "transition_analysis_after_wait",
                                wait_sem_pt,
                                wait_sem_ct,
                                action_index=actions_taken,
                                meta={
                                    "element_label": element_label,
                                    "can_continue": can_continue_directly,
                                    "action_matched": action_matched,
                                    "should_create_node": should_create_node,
                                    "state_change_type": state_change_type,
                                    "screenshot_usable": screenshot_usable,
                                    "should_explore": transition_should_explore,
                                    "initial_wait_seconds": additional_wait_seconds,
                                },
                            )
            # Store page description in the new state node
            if page_description and new_state_id in graph.graph:
                graph.graph.nodes[new_state_id]["page_description"] = page_description
            if new_state_id in graph.graph:
                if _is_collapse_or_dismiss_transition(
                    state_change_type,
                    semantic_desc,
                    node_decision_reason,
                ):
                    should_create_node = False
                    transition_should_explore = False
                    if not node_decision_reason:
                        node_decision_reason = (
                            "The action collapsed or dismissed a transient menu/panel; "
                            "record the edge but do not BFS-expand this state."
                        )
                graph.graph.nodes[new_state_id]["screenshot_usable"] = screenshot_usable
                graph.graph.nodes[new_state_id]["should_explore"] = transition_should_explore
                graph.graph.nodes[new_state_id]["visual_unusable_reason"] = transition_unusable_reason
                graph.graph.nodes[new_state_id]["visible_content_summary"] = transition_visible_content_summary
                if not screenshot_usable:
                    graph.graph.nodes[new_state_id]["screenshot_unreliable"] = True

        # 鈹€鈹€ Mismatch rollback: click hit the wrong element 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
        edge_semantic_repair = transition_semantic_repair or visual_semantic_repair
        if edge_semantic_repair:
            element_label = _apply_transition_semantic_repair(
                graph=graph,
                state_id=current_state_id,
                element=element,
                original_label=element_label,
                semantic_repair=edge_semantic_repair,
                node_artifact_dir=node_artifact_dir,
                save_node_artifacts=save_node_artifacts,
            )
            repaired_category_for_match = str(
                edge_semantic_repair.get("corrected_element_category") or ""
            ).strip().lower()
            normalized_state_change_type = str(state_change_type or "").strip().lower()
            if (
                not action_matched
                and new_state_id
                and new_state_id != current_state_id
                and screenshot_usable
                and normalized_state_change_type not in {
                    "collapse_or_dismiss", "visual_noise", "loading_or_blank",
                    "no_op", "unknown", "",
                }
            ):
                action_matched = True
                logger.info(
                    "Mismatch accepted by fact: '%s' produced state change "
                    "%s -> %s (state_change_type=%s); category=%s kept as provenance",
                    element_label,
                    current_state_id[:8],
                    new_state_id[:8],
                    normalized_state_change_type,
                    repaired_category_for_match,
                )

        if not action_matched:
            elem_uid = element.get("global_uid", "")
            mismatch_key = f"{current_state_id}:{elem_uid or element.get('id', '')}"
            mismatch_fail_counts[mismatch_key] = (
                mismatch_fail_counts.get(mismatch_key, 0) + 1
            )
            repaired_category = str(
                (edge_semantic_repair or {}).get("corrected_element_category") or ""
            ).strip().lower()
            state_actually_changed = bool(
                new_state_id and new_state_id != current_state_id
            )
            terminal_repair = (
                repaired_category in {"shallow", "display", "dangerous"}
                and not state_actually_changed
            )
            logger.warning(
                "Mismatch rollback: '%s' did not produce expected result. "
                "Pressing Escape%s.",
                element_label,
                " and marking handled" if terminal_repair else " and retrying later",
            )
            # Dismiss unintended UI (menu/dropdown/popup)
            try:
                env.controller.execute_gui_action(
                    {"action_type": "HOTKEY", "parameters": {"key": "Escape"}}
                )
                time.sleep(0.5)
            except Exception:
                pass

            if terminal_repair or mismatch_fail_counts[mismatch_key] >= 2:
                if elem_uid:
                    memory.mark_explored(elem_uid)
                    _mark_state_failed_uid(
                        graph,
                        current_state_id,
                        elem_uid,
                        (
                            "semantic_terminal_mismatch_uids"
                            if terminal_repair
                            else "action_mismatch_failed_uids"
                        ),
                    )
                graph.mark_element_visited(current_state_id, element["id"])
                if terminal_repair:
                    logger.info(
                        "Mismatch repair marked '%s' (uid=%s) handled as %s",
                        element_label,
                        elem_uid[:8] if elem_uid else "?",
                        repaired_category,
                    )
                else:
                    logger.warning(
                        "Mismatch rollback: '%s' (uid=%s) failed %d times on "
                        "state %s; marking handled to avoid retry loop",
                        element_label,
                        elem_uid[:8] if elem_uid else "?",
                        mismatch_fail_counts[mismatch_key],
                        current_state_id[:8],
                    )

                obs = env._get_obs()
                resynced_id, obs = _register_state(
                    graph, obs, app_name, screenshot_dir,
                    action_path=graph.get_action_path(current_state_id),
                    ocr=ocr,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                    env=env,
                )
                if resynced_id and resynced_id != current_state_id:
                    logger.info(
                        "Mismatch resync: state changed %s -> %s",
                        current_state_id[:8], resynced_id[:8],
                    )
                    bfs_queue.appendleft(current_state_id)
                    current_state_id = resynced_id
                continue

            # 鈹€鈹€ Fix 2b: Undo the premature visited/explored marks so the
            #    element gets another chance on a future visit.  Mismatch
            #    often means we weren't on the right page, not that the
            #    element itself is broken.
            elem_uid = element.get("global_uid", "")
            graph.unmark_element_visited(current_state_id, element["id"])
            if elem_uid:
                memory.unmark_explored(elem_uid)
            total_elements_explored -= 1
            logger.info(
                "Mismatch rollback: unmarked '%s' (uid=%s) 鈥?will retry later",
                element_label, elem_uid[:8] if elem_uid else "?",
            )

            # Re-observe after Escape and skip to next element.
            obs = env._get_obs()
            # Resync: Escape may have closed a transient overlay (dropdown
            # menu, popup).  Re-capture live state so we don't keep
            # clicking stale coordinates from the now-closed overlay.
            resynced_id, obs = _register_state(
                graph, obs, app_name, screenshot_dir,
                action_path=graph.get_action_path(current_state_id),
                ocr=ocr,
                node_artifact_dir=node_artifact_dir,
                save_node_artifacts=save_node_artifacts,
                env=env,
            )
            if resynced_id and resynced_id != current_state_id:
                logger.info(
                    "Mismatch resync: state changed %s 鈫?%s",
                    current_state_id[:8], resynced_id[:8],
                )
                bfs_queue.appendleft(current_state_id)
                current_state_id = resynced_id
            continue

        if visual_self_change and not visual_state_type:
            visual_state_type = _visual_state_type_for_transition(
                visual_state_change_type or state_change_type,
                element,
                visual_screenshot_usable if visual_self_change else screenshot_usable,
            )

        graph.add_transition(
            src=current_state_id,
            dst=new_state_id,
            action=action,
            element_id=element["id"],
            element_label=element_label,
            semantic_description=semantic_desc,
        )
        if graph.graph.has_edge(current_state_id, new_state_id):
            edge_data = graph.graph.edges[current_state_id, new_state_id]
            edge_data["should_create_node"] = should_create_node
            edge_data["node_decision_reason"] = node_decision_reason
            edge_data["state_change_type"] = state_change_type
            edge_data["screenshot_usable"] = screenshot_usable
            edge_data["should_explore"] = transition_should_explore
            edge_data["visual_unusable_reason"] = transition_unusable_reason
            edge_data["visible_content_summary"] = transition_visible_content_summary
            edge_data["semantic_repair"] = edge_semantic_repair
            edge_data["search_probe"] = search_probe_meta
            if needs_additional_wait:
                edge_data["additional_wait"] = {
                    "seconds": additional_wait_seconds,
                    "reason": additional_wait_reason,
                }
            if visual_self_change:
                edge_data["visual_self_change"] = True
                edge_data["visual_self_change_promoted"] = promoted_visual_self_loop
                edge_data["visual_change"] = visual_change or {}
                edge_data["visual_state_type"] = visual_state_type
                edge_data["visual_parent_state_id"] = current_state_id
                edge_data["opening_action"] = _action_as_sequence(action)
                edge_data["recovery_action"] = _default_visual_recovery_action()
                edge_data["before_screenshot_path"] = before_screenshot_path
                edge_data["after_screenshot_path"] = after_screenshot_path
        if semantic_deferred and graph.graph.has_edge(current_state_id, new_state_id):
            edge_data = graph.graph.edges[current_state_id, new_state_id]
            edge_data["semantic_deferred"] = True
            edge_data["before_screenshot_path"] = before_screenshot_path
            edge_data["after_screenshot_path"] = after_screenshot_path
            edge_data["page_description"] = ""
            if visual_self_change:
                edge_data["visual_self_change"] = True
                edge_data["visual_self_change_promoted"] = True
                edge_data["visual_change"] = visual_change or {}
                edge_data["should_create_node"] = (
                    visual_should_create_node
                    if visual_should_create_node is not None
                    else should_create_node
                )
                edge_data["node_decision_reason"] = (
                    visual_node_decision_reason or node_decision_reason
                )
                edge_data["state_change_type"] = (
                    visual_state_change_type or state_change_type
                )
                edge_data["screenshot_usable"] = visual_screenshot_usable
                edge_data["should_explore"] = visual_should_explore
                edge_data["visual_unusable_reason"] = visual_unusable_reason
                edge_data["visible_content_summary"] = visual_visible_content_summary
                edge_data["semantic_repair"] = edge_semantic_repair
        # Record in transition map for cross-state edge inference
        elem_uid = element.get("global_uid", "")
        if elem_uid:
            memory.record_transition(elem_uid, new_state_id, element_label)
        if save_node_artifacts and transition_log_path:
            _append_transition_record(
                transition_log_path=transition_log_path,
                src=current_state_id,
                dst=new_state_id,
                element_id=element.get("id", ""),
                element_label=element_label,
                action=action,
                semantic_description=semantic_desc,
                action_index=actions_taken,
                unseen_similarity=unseen_similarity,
                llm_framework_overlap=llm_framework_overlap,
                before_screenshot_path=before_screenshot_path,
                after_screenshot_path=after_screenshot_path,
                semantic_deferred=semantic_deferred,
                visual_self_change=visual_self_change,
                visual_change=visual_change,
                should_create_node=(
                    visual_should_create_node
                    if visual_should_create_node is not None
                    else should_create_node
                ),
                node_decision_reason=(
                    visual_node_decision_reason or node_decision_reason
                ),
                state_change_type=visual_state_change_type or state_change_type,
                screenshot_usable=(
                    visual_screenshot_usable
                    if visual_self_change
                    else screenshot_usable
                ),
                should_explore=(
                    visual_should_explore
                    if visual_self_change
                    else transition_should_explore
                ),
                visual_unusable_reason=(
                    visual_unusable_reason
                    if visual_self_change
                    else transition_unusable_reason
                ),
                visible_content_summary=(
                    visual_visible_content_summary
                    if visual_self_change
                    else transition_visible_content_summary
                ),
                semantic_repair=edge_semantic_repair,
                search_probe=search_probe_meta,
                additional_wait=(
                    {
                        "seconds": additional_wait_seconds,
                        "reason": additional_wait_reason,
                    }
                    if needs_additional_wait
                    else {}
                ),
                visual_state_type=visual_state_type if visual_self_change else "",
                visual_parent_state_id=current_state_id if visual_self_change else "",
                opening_action=action if visual_self_change else None,
                recovery_action=_default_visual_recovery_action() if visual_self_change else None,
            )

        action_type = "compound" if isinstance(action, list) else (
            action.get("action_type", "?") if isinstance(action, dict) else "?"
        )
        elog.log_action(
            actions_taken, current_state_id, new_state_id,
            element_label, action_type,
        )

        src_page = elog.derive_page_name(all_state_elems, app_name, current_state_id)
        dst_page = elog.derive_page_name(new_state_elems, app_name, new_state_id)
        dashboard.record_action(actions_taken, src_page, dst_page, element_label)
        dashboard.update_progress(actions_taken, total_elements_explored, total_elements_discovered)
        rtracker.record_action(dst_page, element_label, is_self_loop=False)

        # 鈹€鈹€ Human-readable exploration narrative 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
        _narrate_action(
            actions_taken, src_page, dst_page,
            element_label, semantic_desc, page_description,
            is_new=(new_state_id not in bfs_enqueued),
        )

        # 鈹€鈹€ BFS: enqueue new state, then return to current state 鈹€鈹€鈹€鈹€鈹€
        returned_from_no_explore_leaf = False
        if new_state_id not in bfs_enqueued:
            # Check if this page is worth exploring further.
            # Non-app pages (file pickers, system dialogs, etc.) are kept
            # as leaf nodes: the edge is recorded but BFS does not descend.
            node_data = graph.graph.nodes.get(new_state_id, {})
            visual_leaf_state = bool(
                promoted_visual_self_loop
                and "visual" in str(node_data.get("state_type", ""))
                and not node_data.get("elements")
            )
            if visual_leaf_state:
                # Visual self-change nodes preserve app state changes such as
                # radio/check selection, but with no captured element frontier
                # there is nothing useful to BFS-expand from that node.
                should_explore = False
                node_data["no_explore"] = True
                node_data["visual_leaf_state"] = True
            elif (
                should_create_node is False
                or not screenshot_usable
                or not transition_should_explore
            ):
                should_explore = False
                node_data["no_explore"] = True
                node_data["should_create_node"] = should_create_node
                node_data["screenshot_unreliable"] = not screenshot_usable
                node_data["visual_unusable_reason"] = transition_unusable_reason
                node_data["visible_content_summary"] = transition_visible_content_summary
                if not screenshot_usable:
                    node_data["state_type"] = "visual_unreliable"
            else:
                should_explore = _should_explore_state(
                    obs, app_name, graph, new_state_id,
                    agent=None if dfs_only_debug else agent,
                    tracker=tracker,
                )
            bfs_enqueued.add(new_state_id)
            rtracker.record_new_state()
            immediate_descend = should_explore and _should_prioritize_child_state(
                state_change_type,
            )
            if should_explore and not immediate_descend:
                bfs_queue.append(new_state_id)
                logger.info(
                    "BFS enqueued %s (queue size: %d)",
                    new_state_id[:8], len(bfs_queue),
                )
            elif immediate_descend:
                logger.info(
                    "BFS immediate descend into %s after %s transition",
                    new_state_id[:8], state_change_type or "unknown",
                )
            elif not visual_leaf_state:
                graph.graph.nodes[new_state_id]["no_explore"] = True
                for leaf_elem in graph.get_unvisited_elements(new_state_id):
                    graph.mark_element_visited(new_state_id, leaf_elem["id"])
                logger.info(
                    "BFS skip (non-app page): %s kept as leaf node",
                    new_state_id[:8],
                )
            else:
                logger.info(
                    "BFS skip (visual leaf state): %s kept as state node",
                    new_state_id[:8],
                )
            # Save immediately on new state discovery to prevent data loss
            graph.save(graph_save_path)

            if immediate_descend:
                if graph.get_unvisited_elements(current_state_id):
                    bfs_queue.appendleft(current_state_id)
                current_state_id = new_state_id
                continue

            if visual_leaf_state:
                returned_from_no_explore_leaf = True
            elif not should_explore and new_state_id != current_state_id:
                returned_from_no_explore_leaf, obs = _dismiss_no_explore_leaf(
                    graph,
                    env,
                    ocr,
                    app_name,
                    new_state_id,
                    current_state_id,
                    agent=None if dfs_only_debug else agent,
                    tracker=tracker,
                    memory=memory,
                )
                if not returned_from_no_explore_leaf:
                    current_state_id, obs = _resync_current_state(
                        graph, env, obs, app_name, screenshot_dir, ocr,
                        node_artifact_dir=node_artifact_dir,
                        save_node_artifacts=save_node_artifacts,
                    )
                    if current_state_id is None:
                        logger.error(
                            "Resync failed after no_explore leaf dismissal 鈥?aborting"
                        )
                        break

        # Return to current_state_id to continue exploring its elements.
        # Two-gate check: LLM says safe (can_continue_directly) AND
        # the next element is physically present in the live a11y tree.
        if returned_from_no_explore_leaf:
            logger.info(
                "Returned from no_explore leaf %s to %s; continuing parent BFS",
                new_state_id[:8], current_state_id[:8],
            )
        elif can_continue_directly and _try_direct_continue(
            graph, memory, obs, app_name, current_state_id, window_rect,
        ):
            elog.log_backtrack(new_state_id, current_state_id, "direct-continue")
            dashboard.record_backtrack(dst_page, src_page, "direct-continue")
        else:
            tracker.start_phase("bfs_return")
            dashboard.update_phase("BFS return")
            bfs_return_ok, obs = _backtrack_to_state(
                graph, env, ocr, app_name,
                new_state_id, current_state_id,
                agent=None if dfs_only_debug else agent,
                tracker=tracker,
                memory=memory,
            )
            if not bfs_return_ok:
                logger.warning(
                    "BFS return to %s failed after visiting %s 鈥?resyncing",
                    current_state_id[:8], new_state_id[:8],
                )
                current_state_id, obs = _resync_current_state(
                    graph, env, obs, app_name, screenshot_dir, ocr,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=save_node_artifacts,
                )
                if current_state_id is None:
                    logger.error("Resync failed after BFS return 鈥?aborting")
                    break
            else:
                # 鈹€鈹€ Fix 1b: Verify BFS return arrived at parent state 鈹€鈹€鈹€鈹€
                arrived_id = _compute_current_state_id(obs, app_name, env=env)
                if (
                    arrived_id
                    and arrived_id != current_state_id
                    and not graph.visual_state_matches(arrived_id, current_state_id)
                ):
                    logger.warning(
                        "BFS return arrival mismatch: expected %s, got %s 鈥?resyncing",
                        current_state_id[:8], arrived_id[:8],
                    )
                    current_state_id, obs = _resync_current_state(
                        graph, env, obs, app_name, screenshot_dir, ocr,
                        node_artifact_dir=node_artifact_dir,
                        save_node_artifacts=save_node_artifacts,
                    )
                    if current_state_id is None:
                        logger.error("Resync failed after BFS return mismatch 鈥?aborting")
                        break
        # Stay on current_state_id 鈥?do NOT descend (BFS)

        # Periodic save
        if actions_taken % GRAPH_SAVE_INTERVAL == 0:
            graph.save(graph_save_path)

        # 鈹€鈹€ Periodic exploration reflection 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
        window = actions_taken - rtracker.last_reflect_action
        if (window >= PERIODIC_REFLECT_INTERVAL
                and agent is not None
                and not dfs_only_debug):
            should_skip = _periodic_reflect(
                agent, obs, app_name, rtracker,
                current_state_id, graph, memory,
                actions_taken, tracker,
            )
            rtracker.reset(actions_taken)

            if should_skip:
                # Mark all remaining unvisited elements in current state
                # as visited so the next iteration triggers BFS dequeue.
                raw = graph.get_unvisited_elements(current_state_id)
                for elem in raw:
                    graph.mark_element_visited(current_state_id, elem["id"])
                    uid = elem.get("global_uid", "")
                    if uid:
                        memory.mark_explored(uid)
                logger.info(
                    "Reflection: skipping %d remaining elements in %s",
                    len(raw), current_state_id[:8],
                )

    # 鈹€鈹€ Final save & summary 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    tracker.stop_phase()
    tracker.save()
    dashboard.stop()
    graph.save(graph_save_path)
    elog.log_exploration_summary(
        states=graph.num_nodes,
        edges=graph.num_edges,
        actions=actions_taken,
        memory_filtered_total=memory.total_filtered,
        blacklisted_total=memory.total_blacklisted,
        list_skipped_total=memory.total_list_skipped,
    )
    logger.info(
        "Exploration finished: %d states, %d edges, %d actions",
        graph.num_nodes, graph.num_edges, actions_taken,
    )
    return graph


def _restore_memory_from_graph(graph: StateGraph, memory: ExplorationMemory) -> None:
    """Restore global explored UID memory and transition map from persisted graph."""
    # 1. Restore explored UIDs from visited elements
    for _node_id, data in graph.graph.nodes(data=True):
        for elem in data.get("elements", []):
            uid = elem.get("global_uid", "")
            if uid and elem.get("visited", False):
                memory.mark_explored(uid)

    # 2. Rebuild uid_transition_map from graph edges
    # State-machine model (stage 1): every edge is now a real executed
    # transition (no inferred edges exist), so no inferred-skip is needed.
    transitions_restored = 0
    for src, dst, edata in graph.graph.edges(data=True):
        if src == dst:
            continue
        eid = edata.get("element_id", "")
        label = edata.get("element_label", "")
        if not eid:
            continue
        # Find the element's global_uid from the source node
        src_data = graph.graph.nodes.get(src, {})
        for elem in src_data.get("elements", []):
            if elem.get("id") == eid:
                uid = elem.get("global_uid", "")
                if uid:
                    memory.record_transition(uid, dst, label)
                    transitions_restored += 1
                break
    logger.info(
        "Restored uid_transition_map: %d transitions from graph edges",
        transitions_restored,
    )


def _rebuild_visited_from_edges(graph: StateGraph) -> int:
    """Reset element visited marks to match actual outgoing edges.

    During a previous run every explored element was marked ``visited=True``
    and this flag was persisted in the graph JSON.  On resume we need to
    distinguish elements that were *actually clicked* (have an outgoing edge)
    from elements that were merely *filtered by memory* (marked visited but
    never produced an edge).  This function resets visited to False for
    elements without a corresponding edge, so exploration can continue.

    Returns the number of elements that were reset.
    """
    reset_count = 0
    for node_id, data in graph.graph.nodes(data=True):
        # Collect element IDs that have an outgoing edge from this state
        edge_element_ids: set = set()
        for _, _, edata in graph.graph.out_edges(node_id, data=True):
            eid = edata.get("element_id", "")
            if eid:
                edge_element_ids.add(eid)
        # Reset visited for elements without an edge
        for elem in data.get("elements", []):
            if elem.get("visited", False) and elem.get("id", "") not in edge_element_ids:
                elem["visited"] = False
                reset_count += 1
    return reset_count


# 鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺?
# Internal helpers
# 鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺愨晲鈺?


def _current_window_rect(obs, app_name):
    """Extract the app's window rectangle from the current observation."""
    a11y = obs.get("accessibility_tree")
    if a11y:
        return get_window_rect_from_a11y(a11y, app_name)
    return None


def _obs_has_required_payload(
    obs: Optional[Dict[str, Any]],
    require_a11y: bool = True,
) -> bool:
    """Return True when an observation is usable for graph traversal."""
    if not obs or not obs.get("screenshot"):
        return False
    if require_a11y and not obs.get("accessibility_tree"):
        return False
    return True


def _is_transient_observation_failure(
    obs: Optional[Dict[str, Any]],
    env=None,
) -> bool:
    require_a11y = bool(getattr(env, "require_a11y_tree", True)) if env is not None else True
    return not _obs_has_required_payload(obs, require_a11y=require_a11y)


def _defer_transient_unreachable(
    graph: StateGraph,
    bfs_queue: deque,
    state_id: str,
    obs: Optional[Dict[str, Any]],
    env=None,
    reason: str = "",
) -> bool:
    """Requeue a state when failure is caused by incomplete observation data."""
    if state_id not in graph.graph:
        return False
    if not _is_transient_observation_failure(obs, env=env):
        return False
    node_data = graph.graph.nodes[state_id]
    count = int(node_data.get("deferred_retry_count", 0) or 0) + 1
    node_data["deferred_retry_count"] = count
    node_data["transient_failure"] = True
    node_data["transient_failure_reason"] = reason or "observation_incomplete"
    node_data["last_retry_deferred_at"] = time.time()
    if count > TRANSIENT_STATE_RETRY_LIMIT:
        node_data["transient_failure_exhausted"] = True
        return False
    bfs_queue.append(state_id)
    return True


def _get_obs_resilient(
    env,
    previous_obs: Optional[Dict[str, Any]] = None,
    require_a11y: bool = True,
    attempts: int = OBS_RECOVERY_ATTEMPTS,
) -> Dict[str, Any]:
    """Fetch an observation, retrying through transient OSWorld 502 outages.

    OSWorld occasionally returns an empty screenshot/a11y response for several
    polling cycles.  A partial observation is useful for diagnostics but should
    not be treated as a complete graph state, so this helper keeps retrying and
    asks the environment to rebuild the controller connection once before
    giving up.
    """
    best = previous_obs or {}
    for attempt in range(max(1, attempts)):
        try:
            obs = env._get_obs()
        except Exception as exc:
            logger.warning("Observation fetch failed (%d/%d): %s", attempt + 1, attempts, exc)
            obs = {}

        if obs.get("screenshot") or obs.get("accessibility_tree"):
            best = dict(best, **obs)
        if _obs_has_required_payload(best, require_a11y=require_a11y):
            return best

        if attempt + 1 < attempts:
            time.sleep(OBS_RECOVERY_INTERVAL_S)

    wait_ready = getattr(env, "_wait_for_ready", None)
    if callable(wait_ready) and not _obs_has_required_payload(best, require_a11y=require_a11y):
        logger.warning("Observation incomplete after retries; rebuilding VM controller connection")
        try:
            wait_ready(timeout=OBS_CONTROLLER_READY_TIMEOUT_S)
            obs = env._get_obs()
            if obs.get("screenshot") or obs.get("accessibility_tree"):
                best = dict(best, **obs)
        except Exception as exc:
            logger.warning("Controller recovery failed: %s", exc)

    return best


def _resync_current_state(
    graph: StateGraph,
    env,
    obs: dict,
    app_name: str,
    screenshot_dir: str,
    ocr=None,
    node_artifact_dir: str = "",
    save_node_artifacts: bool = False,
) -> tuple[Optional[str], dict]:
    """Re-identify current state from live observation after a failure.

    Takes a fresh obs (or fetches one), runs ``_register_state()`` to
    compute the actual state ID, and returns ``(state_id, obs)``.
    Returns ``(None, obs)`` if the state cannot be identified.
    """
    obs = _get_obs_resilient(
        env,
        previous_obs=obs,
        require_a11y=bool(getattr(env, "require_a11y_tree", True)),
        attempts=OBS_RECOVERY_ATTEMPTS,
    )

    for attempt in range(OBS_RECOVERY_ATTEMPTS):
        state_id, obs = _register_state(
            graph, obs, app_name, screenshot_dir,
            action_path=[],
            ocr=ocr,
            env=env,
            node_artifact_dir=node_artifact_dir,
            save_node_artifacts=save_node_artifacts,
        )
        if state_id:
            logger.info("State resync: now at %s", state_id[:8])
            return state_id, obs
        if attempt + 1 < OBS_RECOVERY_ATTEMPTS:
            logger.warning(
                "State resync retry %d/%d: live state not identifiable yet",
                attempt + 1, OBS_RECOVERY_ATTEMPTS,
            )
            time.sleep(OBS_RECOVERY_INTERVAL_S)
            obs = _get_obs_resilient(
                env,
                previous_obs=obs,
                require_a11y=bool(getattr(env, "require_a11y_tree", True)),
                attempts=1,
            )

    logger.warning("State resync failed: could not identify live state")
    return None, obs


def _find_globally_unvisited_state(graph, memory, app_name, obs):
    """Find a reachable state that still has *globally* unvisited elements.

    Unlike ``graph.find_state_with_unvisited()`` this also consults the
    global memory so that elements already visited in other states are
    not counted.
    """
    window_rect = _current_window_rect(obs, app_name)
    for node_id, data in graph.graph.nodes(data=True):
        if data.get("unreachable"):
            continue
        if data.get("no_explore"):
            continue
        raw = graph.get_unvisited_elements(node_id)
        actionable, _, _, _ = memory.filter_unvisited(raw, window_rect)
        _filter_actionable_to_active_top_layer(actionable)
        if actionable:
            return node_id
    return None


_LIST_REFLECT_PROMPT = """You are helping an automated UI explorer decide which elements are worth clicking.

The explorer found {count} consecutive elements with the same UI tag "{tag}" in the "{app_name}" application.

Here are some sample element names from this group (up to 10):
{sample_names}

Looking at the current screenshot, answer:
1. Are these elements **functional entries** that each lead to a DIFFERENT page or feature? (e.g. a settings sidebar where "Network", "Sound", "Bluetooth" each open a different panel)
2. Or are these **data/content items** that are structurally repetitive? (e.g. spreadsheet cells, email rows, file list entries, calendar slots, table rows)

Functional entries 鈫?the explorer should click each one to discover new pages.
Data items 鈫?clicking them all would be wasteful; sampling 2 is enough.

Respond in JSON:
{{"is_data_list": true/false, "reason": "brief explanation", "confidence": 0.0-1.0}}"""


def _llm_reflect_on_list_group(
    agent,
    obs: Dict[str, Any],
    group: List[Dict[str, Any]],
    app_name: str,
    tracker=None,
) -> tuple[bool, str]:
    """Ask the LLM whether a list group is data (skip) or functional (explore).

    Returns ``(is_data, reason)``.  Falls back to ``(False, "")`` on any
    error so the explorer defaults to probing.
    """
    try:
        import numpy as np
        from PIL import Image
        from io import BytesIO

        screenshot = obs.get("screenshot")
        if not screenshot:
            return False, ""

        tag = group[0].get("tag", "?") if group else "?"
        names = [e.get("name", "").strip() or "(empty)" for e in group[:10]]
        sample_str = "\n".join(f"  - {n}" for n in names)
        if len(group) > 10:
            sample_str += f"\n  ... and {len(group) - 10} more"

        prompt = _LIST_REFLECT_PROMPT.format(
            count=len(group),
            tag=tag,
            app_name=app_name,
            sample_names=sample_str,
        )

        img = Image.open(BytesIO(screenshot))
        img_array = np.array(img)

        response, pt, ct, _ = agent.predict_mm(prompt, [img_array])
        if tracker and (pt or ct):
            tracker.record_llm_call("list_reflection", pt, ct)

        parsed = _safe_parse_json_response(response)
        if isinstance(parsed, dict):
            is_data = parsed.get("is_data_list", False)
            reason = parsed.get("reason", "")
            confidence = parsed.get("confidence", 0.0)
            logger.info(
                "LLM list reflection: %d '%s' items 鈫?%s (%.0f%%) 鈥?%s",
                len(group), tag,
                "DATA" if is_data else "FUNCTIONAL",
                confidence * 100, reason,
            )
            return is_data, reason

    except Exception as e:
        logger.debug("LLM list reflection failed: %s", e)

    return False, ""


# 鈹€鈹€ Periodic exploration reflection 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

_PERIODIC_REFLECT_PROMPT = """You are reviewing the progress of an automated UI explorer that is systematically discovering pages in the "{app_name}" application.

## Recent exploration stats (last {window} actions)
- New states discovered: {new_states}
- Self-loops (action had no visible effect): {self_loops}
- Unique pages visited: {unique_pages}
- Pages visited: {page_list}
- Elements clicked: {element_summary}

## Current state
- State ID: {state_id} (page: {current_page})
- Remaining unvisited elements in this state: {remaining}
- Sample remaining elements: {remaining_sample}

## Overall progress
- Total states: {total_states}, Total actions: {total_actions}

Looking at the screenshot of the current page, assess:
1. Is the recent exploration **productive** (discovering diverse new pages)?
2. Or is it **stuck/repetitive** (clicking similar elements, getting self-loops, revisiting known pages)?
3. Are the remaining elements in this state likely to lead to genuinely NEW functionality, or are they repetitive variants of what we've already seen?

Respond in JSON:
{{
  "assessment": "productive" | "repetitive" | "stuck",
  "action": "continue" | "skip_current_state",
  "reason": "brief explanation",
  "confidence": 0.0-1.0
}}

- "continue": keep exploring this state's remaining elements
- "skip_current_state": skip remaining elements here, move to a different state via BFS"""


class _ReflectionTracker:
    """Lightweight tracker for recent exploration stats between reflections."""

    __slots__ = ("new_states", "self_loops", "pages_visited",
                 "elements_clicked", "last_reflect_action")

    def __init__(self):
        self.reset(0)

    def reset(self, action_count: int):
        self.new_states = 0
        self.self_loops = 0
        self.pages_visited: list = []
        self.elements_clicked: list = []
        self.last_reflect_action = action_count

    def record_action(self, page_name: str, element_label: str, is_self_loop: bool):
        self.pages_visited.append(page_name)
        self.elements_clicked.append(element_label)
        if is_self_loop:
            self.self_loops += 1

    def record_new_state(self):
        self.new_states += 1


def _periodic_reflect(
    agent,
    obs: Dict[str, Any],
    app_name: str,
    rtracker: _ReflectionTracker,
    current_state_id: str,
    graph: StateGraph,
    memory: ExplorationMemory,
    actions_taken: int,
    tracker=None,
) -> bool:
    """Ask LLM to reflect on recent exploration progress.

    Returns True if the LLM recommends skipping the current state.
    """
    try:
        import numpy as np
        from PIL import Image
        from io import BytesIO

        screenshot = obs.get("screenshot")
        if not screenshot:
            return False

        # Gather context
        all_elems = graph.graph.nodes.get(current_state_id, {}).get("elements", [])
        current_page = elog.derive_page_name(all_elems, app_name, current_state_id)

        window_rect = _current_window_rect(obs, app_name)
        raw_unvisited = graph.get_unvisited_elements(current_state_id)
        remaining_elems, _, _, _ = memory.filter_unvisited(raw_unvisited, window_rect)

        remaining_names = [
            e.get("name", "") or e.get("tag", "?") for e in remaining_elems[:8]
        ]
        remaining_sample = ", ".join(remaining_names)
        if len(remaining_elems) > 8:
            remaining_sample += f" ... (+{len(remaining_elems) - 8} more)"

        unique_pages = list(set(rtracker.pages_visited))
        elem_counts: dict = {}
        for el in rtracker.elements_clicked:
            elem_counts[el] = elem_counts.get(el, 0) + 1
        top_elements = sorted(elem_counts.items(), key=lambda x: -x[1])[:6]
        element_summary = ", ".join(f"{name}(x{c})" for name, c in top_elements)

        window = actions_taken - rtracker.last_reflect_action

        prompt = _PERIODIC_REFLECT_PROMPT.format(
            app_name=app_name,
            window=window,
            new_states=rtracker.new_states,
            self_loops=rtracker.self_loops,
            unique_pages=len(unique_pages),
            page_list=", ".join(unique_pages[:10]),
            element_summary=element_summary or "(none)",
            state_id=current_state_id[:8],
            current_page=current_page,
            remaining=len(remaining_elems),
            remaining_sample=remaining_sample or "(none)",
            total_states=graph.num_nodes,
            total_actions=actions_taken,
        )

        img = Image.open(BytesIO(screenshot))
        img_array = np.array(img)

        response, pt, ct, _ = agent.predict_mm(prompt, [img_array])
        if tracker and (pt or ct):
            tracker.record_llm_call("periodic_reflection", pt, ct)

        parsed = _safe_parse_json_response(response)
        if isinstance(parsed, dict):
            assessment = parsed.get("assessment", "productive")
            action = parsed.get("action", "continue")
            reason = parsed.get("reason", "")
            confidence = parsed.get("confidence", 0.0)

            logger.info(
                "Periodic reflection @%d actions: %s 鈫?%s (%.0f%%) 鈥?%s",
                actions_taken, assessment, action,
                confidence * 100, reason,
            )

            return action == "skip_current_state"

    except Exception as e:
        logger.debug("Periodic reflection failed: %s", e)

    return False


def _probe_list_group(
    memory: ExplorationMemory,
    graph: StateGraph,
    env,
    ocr,
    obs,
    app_name: str,
    group,
    current_state_id: str,
    screenshot_dir: str,
) -> tuple[int, dict]:
    """Probe up to 2 items of a list group to decide data-vs-functional.

    Returns ``(actions_consumed, obs)``.

    Fix A: When selecting probe samples, skip elements whose
    ``global_uid`` duplicates an already-selected sample.  This prevents
    probing the same semantic element twice (e.g. two "Network" labels).

    Fix B: After each probe click, compare the resulting structure hash
    against the current state's hash.  If they match the click was a
    self-loop and tells us nothing 鈥?discard that probe.  If we cannot
    collect enough valid (non-self-loop) probes, default to "functional"
    (safe 鈥?keeps all items explorable).
    """
    actions_used = 0
    list_tag = group[0].get("tag", "?") if group else "?"

    # 鈹€鈹€ Fix A: build sample with unique global_uids 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    # Prefer actual row-backed labels over nearby decorative labels/headings.
    # GTK sidebars commonly expose both the page title label ("Network") and
    # a selected list row with the same visible name.  Probing both only
    # burns actions on self-loops; sampling distinct row labels gives a useful
    # functional-vs-data signal.
    candidate_items = list(group)
    if any(item.get("actionable_ancestor_bbox") for item in group):
        candidate_items = [
            item for item in group
            if item.get("actionable_ancestor_bbox")
        ]

    sample = []
    seen_uids: set = set()
    seen_names: set = set()
    for item in candidate_items:
        uid = item.get("global_uid", "")
        if uid and uid in seen_uids:
            continue
        name_key = _normalize_identity(
            item.get("name") or item.get("text") or item.get("tag", "")
        )
        if name_key and name_key in seen_names:
            continue
        sample.append(item)
        if uid:
            seen_uids.add(uid)
        if name_key:
            seen_names.add(name_key)
        if len(sample) >= LIST_PROBE_SAMPLE_COUNT:
            break

    if len(sample) < LIST_PROBE_SAMPLE_COUNT:
        # Not enough distinct elements to probe 鈥?assume functional
        elog.log_list_probing(list_tag, len(group), False, 0)
        return 0, obs

    # 鈹€鈹€ Compute current state's structure hash (for Fix B) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    current_elems = graph.graph.nodes.get(current_state_id, {}).get("elements", [])
    current_sh = compute_structure_hash(current_elems) if len(current_elems) > 2 else ""

    # 鈹€鈹€ Probe each sample item 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    valid_hashes = []
    for item in sample:
        _refresh_element_coords(env, item, app_name)
        window_rect = _current_window_rect(obs, app_name)
        exec_bbox = (
            _a11y_ancestor_bbox_for_candidate(item)
            if _should_use_a11y_ancestor_bbox_for_direct_action(item, window_rect)
            else {}
        )
        if exec_bbox:
            cx = exec_bbox["x"] + exec_bbox["w"] // 2
            cy = exec_bbox["y"] + exec_bbox["h"] // 2
        else:
            cx = item["screen_x"] + item["width"] // 2
            cy = item["screen_y"] + item["height"] // 2
        click = {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": cx, "y": cy},
        }
        _execute_action_sequence(env, click)
        actions_used += 1
        time.sleep(ACTION_WAIT_S)

        probe_obs = env._get_obs()
        a11y_xml = probe_obs.get("accessibility_tree")
        if a11y_xml:
            elems = filter_nodes_for_app(a11y_xml, app_name)
            sh = compute_structure_hash(elems) if len(elems) > 2 else ""
        else:
            sh = ""

        # Fix B: discard self-loop probes
        if sh and sh != current_sh:
            valid_hashes.append(sh)
        else:
            logger.debug(
                "List probe: %s self-looped (hash=%s), discarding",
                item.get("name", "?"), sh,
            )

        # Backtrack to current state (no VLM 鈥?probes should be cheap)
        success, obs = _backtrack_to_state(
            graph, env, ocr, app_name, "_probe", current_state_id,
            agent=None, memory=memory,
        )
        if not success:
            logger.warning("Probe backtrack failed 鈥?skipping list probe")
            return actions_used, obs

    # 鈹€鈹€ Decision 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    is_data = (
        len(valid_hashes) >= LIST_PROBE_SAMPLE_COUNT
        and len(set(valid_hashes)) == 1
    )

    skipped = 0
    if is_data:
        skipped = memory.mark_data_list_visited(group, keep_first_n=LIST_PROBE_SAMPLE_COUNT)
        # Also mark at state level
        for item in group[LIST_PROBE_SAMPLE_COUNT:]:
            graph.mark_element_visited(current_state_id, item["id"])

    elog.log_list_probing(list_tag, len(group), is_data, skipped)
    return actions_used, obs


def _vlm_scroll_expand(
    graph: StateGraph,
    obs: Dict[str, Any],
    app_name: str,
    state_id: str,
    memory,
) -> None:
    """Use offscreen a11y elements when VLM reports the page needs scrolling.

    Called after VLM returns ``needs_scroll=true``.  Re-parses the a11y tree
    with ``include_offscreen=True`` and merges any newly-found elements into
    the graph node so they can be discovered in subsequent iterations.
    """
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return

    expanded = filter_nodes_for_app(a11y_xml, app_name, include_offscreen=True)
    current_elems = graph.graph.nodes.get(state_id, {}).get("elements", [])
    if len(expanded) <= len(current_elems):
        return

    # Compute global_uid for new elements
    window_rect = get_window_rect_from_a11y(a11y_xml, app_name)
    for e in expanded:
        if not e.global_uid:
            e.global_uid = compute_global_uid(
                app_name=app_name,
                role=e.role,
                name=e.name,
                text=e.text,
                screen_x=e.screen_x,
                screen_y=e.screen_y,
                width=e.width,
                height=e.height,
                window_rect=window_rect,
                container_chain=getattr(e, "container_chain", ""),
            )

    new_dicts = [_elem_to_dict(e) for e in expanded]
    graph.graph.nodes[state_id]["elements"] = new_dicts
    logger.info(
        "VLM scroll hint: expanded %d 鈫?%d elements for state %s",
        len(current_elems), len(new_dicts), state_id[:8],
    )


def _android_scroll_aggregate_elements(
    env,
    app_name: str,
    initial_elements: list,
    debug_ss: str = "",
    max_scrolls: int = 8,
):
    """Reveal off-screen rows on Android by physically swiping.

    uiautomator only dumps the current viewport, so off-screen list rows are
    absent from the a11y tree. Swipe the content up one page at a time, re-dump
    after each swipe, and merge newly-seen elements (deduped by tag/name/text)
    until a swipe reveals nothing new or ``max_scrolls`` is hit. Finally swipe
    back to the top so downstream click coordinates match the initial frame.
    """
    from .scroll_discovery import _element_key

    merged = list(initial_elements)
    seen = {_element_key(e) for e in merged}
    scrolls_done = 0

    # D20: the initial viewport is NOT guaranteed to be at the top — BACK can
    # return to a page at the scroll offset it was left at. Scrolling only
    # down would then permanently miss every row ABOVE the entry point, and
    # make the aggregate depend on where we happened to enter (another
    # state_id instability). So first scroll UP to the top, collecting rows
    # along the way, then fall through to the downward sweep. Track net upward
    # swipes so the final "return to top" reset stays correct.
    up_scrolls = 0
    up_no_new_streak = 0
    for _ in range(max_scrolls):
        try:
            env.controller.execute_gui_action({
                "action_type": "SCROLL",
                "parameters": {"direction": "up", "amount": 1},
            })
        except Exception as exc:
            logger.warning("Android scroll-discovery up-swipe failed: %s", exc)
            break
        time.sleep(1.0)
        up_scrolls += 1

        obs = _get_obs_resilient(env, require_a11y=True)
        up_xml = obs.get("accessibility_tree") if obs else None
        if not up_xml:
            break
        up_elems = filter_nodes_for_app(
            up_xml, app_name, debug_screenshot_path=debug_ss,
        )
        added_up = 0
        for e in up_elems:
            k = _element_key(e)
            if k not in seen:
                seen.add(k)
                merged.append(e)
                added_up += 1
        # Same jitter-tolerant termination as the downward sweep: stop only
        # after _SCROLL_NO_NEW_PATIENCE consecutive empty passes (top reached).
        if added_up == 0:
            up_no_new_streak += 1
            if up_no_new_streak >= _SCROLL_NO_NEW_PATIENCE:
                break
        else:
            up_no_new_streak = 0

    # D18/D20 downward sweep. Termination must mean "the list bottomed out",
    # NOT "this swipe added nothing": after the upward sweep the first few
    # downward swipes re-traverse already-collected rows (added==0) yet we are
    # far from the bottom, so an added-based stop would quit early (verified by
    # the mid-start cases in tools/test_d18_aggregation.py). The reliable
    # bottom signal is the VIEWPORT no longer moving — i.e. the current dump is
    # identical to the previous one. We wrap that in _SCROLL_NO_NEW_PATIENCE to
    # absorb a single jittered repeat mid-list (one transient identical dump
    # while more rows lie below); a true bottom holds the viewport identical
    # for `patience` consecutive swipes and terminates.
    unchanged_streak = 0
    prev_fp = None
    for _ in range(max_scrolls):
        try:
            env.controller.execute_gui_action({
                "action_type": "SCROLL",
                "parameters": {"direction": "down", "amount": 1},
            })
        except Exception as exc:
            logger.warning("Android scroll-discovery swipe failed: %s", exc)
            break
        time.sleep(1.0)
        scrolls_done += 1

        obs = _get_obs_resilient(env, require_a11y=True)
        new_xml = obs.get("accessibility_tree") if obs else None
        if not new_xml:
            break
        new_elems = filter_nodes_for_app(
            new_xml, app_name, debug_screenshot_path=debug_ss,
        )
        for e in new_elems:
            k = _element_key(e)
            if k not in seen:
                seen.add(k)
                merged.append(e)

        fp = frozenset(_element_key(e) for e in new_elems)
        if prev_fp is not None and fp == prev_fp:
            unchanged_streak += 1
            if unchanged_streak >= _SCROLL_NO_NEW_PATIENCE:
                break
        else:
            unchanged_streak = 0
        prev_fp = fp

    # Return to the TOP of the list. After the up-sweep reached the top and
    # the down-sweep moved `scrolls_done` swipes to the bottom, scrolling up
    # `scrolls_done` times lands back at the top — a deterministic frame
    # independent of where we entered (D20). Offscreen rows are re-located by
    # scroll at click time (see _ensure_element_visible_for_click).
    for _ in range(scrolls_done):
        try:
            env.controller.execute_gui_action({
                "action_type": "SCROLL",
                "parameters": {"direction": "up", "amount": 1},
            })
            time.sleep(0.4)
        except Exception:
            break

    if len(merged) > len(initial_elements):
        logger.info(
            "Android scroll-discovery: %d -> %d elements (%d up + %d down swipes)",
            len(initial_elements), len(merged), up_scrolls, scrolls_done,
        )
    return merged


def _register_state(
    graph: StateGraph,
    obs: Dict[str, Any],
    app_name: str,
    screenshot_dir: str,
    action_path: List[Dict],
    ocr=None,
    node_artifact_dir: str = "",
    save_node_artifacts: bool = False,
    env=None,
) -> tuple[Optional[str], Dict[str, Any]]:
    """Compute state ID, discover elements (incl. scroll), add to graph.

    When the a11y tree yields 鈮? elements (often due to the GUI still
    rendering after an action), the function retries up to
    ``A11Y_RETRY_ATTEMPTS`` times with ``A11Y_RETRY_INTERVAL_S`` delays,
    re-fetching the observation each time.  If all retries are exhausted
    and the tree contains exactly one ``<application>`` node, a single-app
    fallback is attempted (handles modal dialogs under generic names).

    Returns ``(state_id, obs)`` or ``(None, obs)`` on failure.
    """
    a11y_xml = obs.get("accessibility_tree")
    screenshot_bytes = obs.get("screenshot")

    # 鈹€鈹€ A11y-aware retry loop 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    elements: list = []
    no_subtree_ss = ""
    max_retries = A11Y_RETRY_ATTEMPTS if env else 0

    for attempt in range(1 + max_retries):
        if a11y_xml:
            if not no_subtree_ss:
                no_subtree_ss = _save_no_subtree_screenshot(
                    screenshot_bytes, app_name, "register_state",
                )
            elements = filter_nodes_for_app(
                a11y_xml,
                app_name,
                debug_screenshot_path=no_subtree_ss,
            )

        if len(elements) > 2:
            break  # got enough elements

        if attempt < max_retries:
            logger.debug(
                "a11y retry %d/%d: got %d elements for '%s', re-fetching...",
                attempt + 1, max_retries, len(elements), app_name,
            )
            time.sleep(A11Y_RETRY_INTERVAL_S)
            fresh_obs = _get_obs_resilient(
                env,
                previous_obs=obs,
                require_a11y=bool(getattr(env, "require_a11y_tree", True)),
                attempts=1,
            )
            a11y_xml = fresh_obs.get("accessibility_tree")
            screenshot_bytes = fresh_obs.get("screenshot") or screenshot_bytes
            obs = dict(obs, **fresh_obs)

    # 鈹€鈹€ Single-app fallback (modal dialogs) 鈥?only after retries 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    if len(elements) <= 2 and a11y_xml:
        try:
            root = ET.fromstring(a11y_xml)
            app_nodes = [n for n in root.iter() if n.tag == "application"]
            if len(app_nodes) == 1:
                fallback_name = app_nodes[0].get("name", "")
                if fallback_name and fallback_name != app_name:
                    logger.info(
                        "Single-app fallback: using '%s' for target '%s' "
                        "after %d retries",
                        fallback_name, app_name, max_retries,
                    )
                    elements = filter_nodes_for_app(
                        a11y_xml,
                        fallback_name,
                        debug_screenshot_path=no_subtree_ss,
                    )
        except ET.ParseError:
            pass

    sparse_a11y_visual_fallback = False
    if len(elements) <= 2 and env is not None and getattr(env, "require_a11y_tree", False):
        # Some GTK surfaces expose a rich visible page but only a couple of
        # executable a11y nodes after filtering (for example Shortcuts/help
        # windows with pagination controls missing geometry).  Register these
        # by visual ID so VLM extra discovery can still find real controls.
        if screenshot_bytes and a11y_xml and get_window_rect_from_a11y(a11y_xml, app_name):
            sparse_a11y_visual_fallback = True
            logger.warning(
                "Register state sparse-a11y fallback: '%s' produced only %d "
                "filtered elements; registering visual-backed state",
                app_name, len(elements),
            )
        else:
            logger.warning(
                "Register state failed: a11y payload for '%s' produced only %d elements; "
                "refusing visual-only fallback during a11y graph traversal",
                app_name, len(elements),
            )
            return None, obs

    # 鈹€鈹€ Determine state ID 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    if len(elements) > 2:
        # Elements used for STATE IDENTITY: the on-screen (showing) set only.
        # Offscreen scroll-discovery below augments *elements* with rows that
        # are visible-but-not-showing so they can be explored, but those rows
        # are non-deterministic across visits (they depend on scrollbar
        # detection and the current scroll offset).  Including them in the
        # state hash splits one logical page into several nodes on repeat
        # visits (e.g. the Settings home page hashing to two different ids),
        # which breaks back-edge closure and backtrack replay.  Hash the
        # stable on-screen skeleton; keep offscreen rows only for exploration.
        id_elements = list(elements)
        # D18: when the Android physical-scroll aggregator runs to a
        # deterministic bottom (see _android_scroll_aggregate_elements), the
        # AGGREGATED full set is the scroll-stable identity — more stable than
        # the first-viewport snapshot, because the first viewport itself
        # jitters across visits (BACK lands at different scroll offsets). In
        # that case we hash the aggregated set so repeat visits to the same
        # page converge to one state_id. Desktop include_offscreen path keeps
        # the original first-viewport snapshot (D16) — unchanged.
        used_android_aggregate = False
        if a11y_xml:
            # Scroll-discovery (D8)
            _is_android = env is not None and mobile_ops.is_android_env(env)
            # On Android the scrollable containers (ScrollView / RecyclerView)
            # are non-interactive and get filtered out of `elements`, so
            # _has_scrollbar(elements) is always False. Detect scrollability
            # directly from the raw a11y XML instead.
            _android_scrollable = _is_android and 'scrollable="true"' in a11y_xml
            if (_has_scrollbar(elements) or _android_scrollable):
                if _is_android:
                    # uiautomator dumps only the current viewport, so the
                    # include_offscreen a11y shortcut finds nothing off-screen
                    # on Android. Physically swipe to reveal & aggregate rows.
                    elements = _android_scroll_aggregate_elements(
                        env, app_name, elements, no_subtree_ss,
                    )
                    used_android_aggregate = True
                else:
                    elements = filter_nodes_for_app(
                        a11y_xml,
                        app_name,
                        include_offscreen=True,
                        debug_screenshot_path=no_subtree_ss,
                    )

            # Compute global_uid for each element
            window_rect = get_window_rect_from_a11y(a11y_xml, app_name)
            for e in elements:
                e.global_uid = compute_global_uid(
                    app_name=app_name,
                    role=e.role,
                    name=e.name,
                    text=e.text,
                    screen_x=e.screen_x,
                    screen_y=e.screen_y,
                    width=e.width,
                    height=e.height,
                    window_rect=window_rect,
                    container_chain=getattr(e, "container_chain", ""),
                )

        # D18: hash the aggregated full set on Android scroll pages (stable
        # across visits now that aggregation converges deterministically);
        # otherwise hash the first-viewport snapshot (D16, desktop/no-scroll).
        id_source = elements if used_android_aggregate else id_elements
        state_id = StateGraph.compute_a11y_state_id(id_source)
        state_type = "a11y"
    elif sparse_a11y_visual_fallback:
        if a11y_xml:
            window_rect = get_window_rect_from_a11y(a11y_xml, app_name)
            for e in elements:
                e.global_uid = compute_global_uid(
                    app_name=app_name,
                    role=e.role,
                    name=e.name,
                    text=e.text,
                    screen_x=e.screen_x,
                    screen_y=e.screen_y,
                    width=e.width,
                    height=e.height,
                    window_rect=window_rect,
                    container_chain=getattr(e, "container_chain", ""),
                )
        state_id = _compute_visual_id(graph, screenshot_bytes)
        state_type = "visual_sparse_a11y"
    else:
        state_id = _compute_visual_id(graph, screenshot_bytes)
        state_type = "visual"
        elements = []

    if state_id is None:
        return None, obs

    # Save screenshot
    ss_path = _save_screenshot(screenshot_bytes, screenshot_dir, state_id)

    # Serialize elements for graph storage
    elem_dicts = [_elem_to_dict(e) for e in elements] if elements else []
    visual_fingerprint: Dict[str, Any] = {}
    if screenshot_bytes:
        try:
            visual_fingerprint = StateGraph.compute_visual_fingerprint(screenshot_bytes)
        except Exception as exc:
            logger.debug("Visual fingerprint computation failed for %s: %s", state_id, exc)

    is_new_state = graph.add_state(
        state_id=state_id,
        elements=elem_dicts,
        screenshot_path=ss_path,
        app_name=app_name,
        action_path_from_root=action_path,
        state_type=state_type,
        visual_fingerprint=visual_fingerprint,
    )
    visual_similarity_candidates = graph.find_visual_fingerprint_candidates(
        visual_fingerprint,
        state_id=state_id,
    )
    if state_id in graph.graph:
        node_data = graph.graph.nodes[state_id]
        node_data["visual_fingerprint"] = visual_fingerprint
        node_data["visual_similarity_candidates"] = visual_similarity_candidates
    if save_node_artifacts and node_artifact_dir:
        _save_state_artifacts(
            node_artifact_dir=node_artifact_dir,
            state_id=state_id,
            state_type=state_type,
            screenshot_bytes=screenshot_bytes,
            screenshot_path=ss_path,
            a11y_xml=a11y_xml,
            elements=elem_dicts,
            action_path=action_path,
            is_new_state=is_new_state,
            visual_fingerprint=visual_fingerprint,
            visual_similarity_candidates=visual_similarity_candidates,
        )
    return state_id, obs


def _compute_visual_id(
    graph: StateGraph, screenshot_bytes: Optional[bytes]
) -> Optional[str]:
    """Compute pHash and check for existing similar states."""
    if not screenshot_bytes:
        return None
    candidate = StateGraph.compute_visual_state_id(screenshot_bytes)
    existing = graph.find_matching_visual_state(candidate)
    return existing if existing else candidate


def _compute_visual_snapshot_id(screenshot_bytes: Optional[bytes]) -> Optional[str]:
    """Return an exact visual-state id for small app-state changes."""
    if not screenshot_bytes:
        return None
    return "vsc_" + hashlib.sha256(screenshot_bytes).hexdigest()[:12]


def _visual_state_type_for_transition(
    state_change_type: str,
    element: Optional[Dict[str, Any]] = None,
    screenshot_usable: bool = True,
) -> str:
    if not screenshot_usable:
        return "visual_unreliable"
    change_type = str(state_change_type or "").strip().lower()
    element = element or {}
    role = str(element.get("role") or element.get("tag") or "").strip().lower()
    label_text = " ".join(
        str(element.get(key, "") or "").strip().lower()
        for key in (
            "name", "text", "vlm_element_name", "tag", "role",
        )
        if element.get(key)
    )
    if change_type in {"no_op", "visual_noise"}:
        return "visual_noise"
    if change_type == "loading_or_blank":
        return "visual_unreliable"
    if change_type == "new_dialog":
        return "visual_dialog"
    if change_type == "new_page":
        return "visual_page"
    if change_type == "mode_or_tab_change":
        return "visual_mode_or_tab"
    if role in {"combo-box", "combobox"} or any(
        token in label_text for token in ("combo", "dropdown", "drop-down")
    ):
        return "visual_value_list"
    if change_type == "new_overlay":
        return "visual_overlay"
    if change_type == "local_state_change":
        return "visual_local_state"
    if change_type == "collapse_or_dismiss":
        return "visual_dismissed"
    return "visual_deferred"


def _action_as_sequence(action: Any) -> List[Dict[str, Any]]:
    if isinstance(action, list):
        return [a for a in action if isinstance(a, dict)]
    if isinstance(action, dict):
        return [action]
    return []


def _default_visual_recovery_action() -> Dict[str, Any]:
    return {"action_type": "PRESS", "parameters": {"key": "escape"}}


def _register_visual_self_loop_state(
    graph: StateGraph,
    obs: Dict[str, Any],
    app_name: str,
    screenshot_dir: str,
    action_path: List[Dict],
    node_artifact_dir: str = "",
    save_node_artifacts: bool = False,
    parent_state_id: str = "",
    element_label: str = "",
    visual_change: Optional[Dict[str, Any]] = None,
    opening_action: Any = None,
    before_screenshot_path: str = "",
    after_screenshot_path: str = "",
    state_type: str = "",
    state_change_type: str = "",
    page_description: str = "",
    node_decision_reason: str = "",
    screenshot_usable: bool = True,
    should_explore: bool = True,
    visual_unusable_reason: str = "",
    visible_content_summary: str = "",
    recovery_action: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Register a deferred visual node for a meaningful self-loop surface."""
    screenshot_bytes = obs.get("screenshot")
    if not screenshot_bytes:
        return None
    state_id = _compute_visual_snapshot_id(screenshot_bytes)
    if not state_id:
        return None
    try:
        visual_phash = StateGraph.compute_visual_state_id(screenshot_bytes)
    except Exception:
        visual_phash = ""
    try:
        visual_fingerprint = StateGraph.compute_visual_fingerprint(screenshot_bytes)
    except Exception as exc:
        logger.debug("Visual fingerprint computation failed for %s: %s", state_id, exc)
        visual_fingerprint = {}
    resolved_state_type = state_type or "visual_self_loop"

    a11y_xml = obs.get("accessibility_tree", "") or ""
    elem_dicts: List[Dict[str, Any]] = []
    if a11y_xml:
        try:
            elements = filter_nodes_for_app(a11y_xml, app_name)
            if elements:
                window_rect = get_window_rect_from_a11y(a11y_xml, app_name)
                for e in elements:
                    e.global_uid = compute_global_uid(
                        app_name=app_name,
                        role=e.role,
                        name=e.name,
                        text=e.text,
                        screen_x=e.screen_x,
                        screen_y=e.screen_y,
                        width=e.width,
                        height=e.height,
                        window_rect=window_rect,
                        container_chain=getattr(e, "container_chain", ""),
                    )
                elem_dicts = [_elem_to_dict(e) for e in elements]
        except Exception as exc:
            logger.debug(
                "Visual self-loop a11y frontier extraction failed for %s: %s",
                state_id[:8],
                exc,
            )

    ss_path = _save_screenshot(screenshot_bytes, screenshot_dir, state_id)
    is_new_state = graph.add_state(
        state_id=state_id,
        elements=elem_dicts,
        screenshot_path=ss_path,
        app_name=app_name,
        action_path_from_root=action_path,
        state_type=resolved_state_type,
        visual_fingerprint=visual_fingerprint,
    )
    visual_similarity_candidates = graph.find_visual_fingerprint_candidates(
        visual_fingerprint,
        state_id=state_id,
    )
    if state_id in graph.graph:
        if elem_dicts and not graph.graph.nodes[state_id].get("elements"):
            graph.graph.nodes[state_id]["elements"] = elem_dicts
        node_data = graph.graph.nodes[state_id]
        node_data["state_type"] = resolved_state_type
        node_data["visual_phash"] = visual_phash
        node_data["visual_fingerprint"] = visual_fingerprint
        node_data["visual_similarity_candidates"] = visual_similarity_candidates
        node_data["visual_exact_hash"] = state_id
        node_data["visual_parent_state"] = parent_state_id
        node_data["visual_parent_state_id"] = parent_state_id
        node_data["visual_trigger"] = element_label
        node_data["opening_action"] = _action_as_sequence(opening_action)
        node_data["visual_opening_action"] = _action_as_sequence(opening_action)
        node_data["recovery_action"] = recovery_action or _default_visual_recovery_action()
        node_data["visual_change"] = visual_change or {}
        node_data["semantic_deferred"] = True
        node_data["before_screenshot_path"] = before_screenshot_path
        node_data["after_screenshot_path"] = after_screenshot_path or ss_path
        node_data["state_change_type"] = state_change_type
        node_data["page_description"] = page_description
        node_data["node_decision_reason"] = node_decision_reason
        node_data["screenshot_usable"] = screenshot_usable
        node_data["should_explore"] = should_explore
        node_data["visual_unusable_reason"] = visual_unusable_reason
        node_data["visible_content_summary"] = visible_content_summary

    if save_node_artifacts and node_artifact_dir:
        _save_state_artifacts(
            node_artifact_dir=node_artifact_dir,
            state_id=state_id,
            state_type=resolved_state_type,
            screenshot_bytes=screenshot_bytes,
            screenshot_path=ss_path,
            a11y_xml=a11y_xml,
            elements=elem_dicts,
            action_path=action_path,
            is_new_state=is_new_state,
            visual_fingerprint=visual_fingerprint,
            visual_similarity_candidates=visual_similarity_candidates,
        )
    return state_id


def _elem_to_dict(e: UIElement) -> Dict[str, Any]:
    """Convert a UIElement dataclass to a plain dict for graph storage."""
    elem = {
        "id": e.id,
        "tag": e.tag,
        "name": e.name,
        "text": e.text,
        "role": e.role,
        "screen_x": e.screen_x,
        "screen_y": e.screen_y,
        "width": e.width,
        "height": e.height,
        "is_anchor": e.is_anchor,
        "is_input_field": e.is_input_field,
        "visited": e.visited,
        "global_uid": e.global_uid,
        "container_chain": getattr(e, "container_chain", ""),
    }
    if getattr(e, "extra", None):
        elem["extra"] = dict(e.extra)
        if e.extra.get("actionable_ancestor_bbox"):
            elem["actionable_ancestor_bbox"] = e.extra.get("actionable_ancestor_bbox")
            elem["actionable_ancestor_tag"] = e.extra.get("actionable_ancestor_tag", "")
            elem["actionable_ancestor_name"] = e.extra.get("actionable_ancestor_name", "")
            elem["actionable_ancestor_selected"] = bool(
                e.extra.get("actionable_ancestor_selected", False)
            )
            elem["actionable_ancestor_checked"] = bool(
                e.extra.get("actionable_ancestor_checked", False)
            )
            elem["actionable_ancestor_has_child_control"] = bool(
                e.extra.get("actionable_ancestor_has_child_control", False)
            )
            elem["actionable_ancestor_child_control_tags"] = e.extra.get(
                "actionable_ancestor_child_control_tags", []
            )
        if e.extra.get("top_layer_tag"):
            elem["top_layer_tag"] = e.extra.get("top_layer_tag", "")
            elem["top_layer_name"] = e.extra.get("top_layer_name", "")
            elem["top_layer_modal"] = bool(e.extra.get("top_layer_modal", False))
            elem["top_layer_depth"] = int(e.extra.get("top_layer_depth", 0) or 0)
            elem["top_layer_bbox"] = e.extra.get("top_layer_bbox", {})
    return elem


def _narrate_action(
    action_num: int,
    src_page: str,
    dst_page: str,
    element_label: str,
    semantic_desc: str,
    page_description: str,
    is_new: bool,
) -> None:
    """Print a human-readable one-liner describing the exploration step."""
    new_tag = " [NEW PAGE]" if is_new else ""
    desc_part = f" | {semantic_desc}" if semantic_desc and semantic_desc != element_label else ""
    page_part = f" | Page: {page_description}" if page_description else ""
    logger.info(
        ">>> Step #%d: [%s] --%s--> [%s]%s%s%s",
        action_num, src_page, element_label, dst_page,
        new_tag, desc_part, page_part,
    )


def _save_screenshot(
    data: Optional[bytes], directory: str, name: str
) -> str:
    """Save screenshot bytes to disk and return the path."""
    if not data:
        return ""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{name}.png")
    with open(path, "wb") as f:
        f.write(data)
    return path


def _save_state_artifacts(
    node_artifact_dir: str,
    state_id: str,
    state_type: str,
    screenshot_bytes: Optional[bytes],
    screenshot_path: str,
    a11y_xml: Optional[str],
    elements: List[Dict[str, Any]],
    action_path: List[Dict],
    is_new_state: bool,
    visual_fingerprint: Optional[Dict[str, Any]] = None,
    visual_similarity_candidates: Optional[List[Dict[str, Any]]] = None,
) -> None:
    os.makedirs(node_artifact_dir, exist_ok=True)
    state_dir = os.path.join(node_artifact_dir, state_id)
    os.makedirs(state_dir, exist_ok=True)

    if screenshot_bytes:
        with open(os.path.join(state_dir, "screenshot.png"), "wb") as f:
            f.write(screenshot_bytes)

    if a11y_xml:
        with open(os.path.join(state_dir, "a11y.xml"), "w", encoding="utf-8") as f:
            f.write(a11y_xml)

    with open(os.path.join(state_dir, "elements.json"), "w", encoding="utf-8") as f:
        json.dump(elements, f, ensure_ascii=False, indent=2)

    state_meta = {
        "state_id": state_id,
        "state_type": state_type,
        "screenshot_path": screenshot_path,
        "elements_count": len(elements),
        "is_new_state": is_new_state,
        "action_path": action_path,
        "visual_fingerprint": visual_fingerprint or {},
        "visual_similarity_candidates": visual_similarity_candidates or [],
    }
    with open(os.path.join(state_dir, "state_meta.json"), "w", encoding="utf-8") as f:
        json.dump(state_meta, f, ensure_ascii=False, indent=2)

    index_path = os.path.join(node_artifact_dir, "node_index.json")
    index_data: Dict[str, Any] = {}
    if os.path.exists(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                index_data = json.load(f)
        except Exception:
            index_data = {}

    if state_id in index_data:
        node_alias = index_data[state_id].get("node_alias", "")
    else:
        node_count = len(index_data) + 1
        node_alias = f"node_{node_count:03d}"

    index_data[state_id] = {
        "node_alias": node_alias,
        "state_dir": state_id,
        "state_type": state_type,
        "elements_count": len(elements),
        "is_new_state": is_new_state,
        "visual_similarity_candidate_count": len(visual_similarity_candidates or []),
    }
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index_data, f, ensure_ascii=False, indent=2)


def _element_bbox_for_click_region(element: Dict[str, Any]) -> Dict[str, int]:
    bbox = {
        "x": int(element.get("screen_x", 0) or 0),
        "y": int(element.get("screen_y", 0) or 0),
        "w": int(element.get("width", 0) or 0),
        "h": int(element.get("height", 0) or 0),
    }
    visible = element.get("visible_click_bbox")
    if _valid_bbox_dict(visible):
        bbox = {
            "x": int(visible.get("x", 0) or 0),
            "y": int(visible.get("y", 0) or 0),
            "w": int(visible.get("w", 0) or 0),
            "h": int(visible.get("h", 0) or 0),
        }
    return bbox


def _click_region_element_key(element: Dict[str, Any]) -> str:
    return (
        str(element.get("id") or "")
        or str(element.get("global_uid") or "")
        or (
            f"{element.get('tag','')}:{element.get('name') or element.get('text')}:"
            f"{element.get('screen_x',0)}:{element.get('screen_y',0)}:"
            f"{element.get('width',0)}:{element.get('height',0)}"
        )
    )


def _apply_cached_click_regions_to_elements(
    click_regions: Dict[str, Dict[str, Any]],
    elements: List[Dict[str, Any]],
) -> int:
    applied = 0
    for elem in elements:
        keys = [
            str(elem.get("id") or ""),
            str(elem.get("global_uid") or ""),
            _click_region_element_key(elem),
        ]
        rec = next((click_regions.get(k) for k in keys if k and click_regions.get(k)), None)
        if not rec:
            continue
        region = str(rec.get("choice") or rec.get("region") or "").strip().lower()
        if region not in _VLM_CLICK_REGION_CHOICES:
            continue
        elem["vlm_click_region"] = region
        elem["vlm_click_region_confidence"] = rec.get("confidence", 0.0)
        elem["vlm_click_region_reason"] = rec.get("reason", "")
        elem["vlm_click_region_source"] = rec.get("source", "vlm_click_region")
        applied += 1
    return applied


def _persist_node_elements_artifact(
    node_artifact_dir: str,
    state_id: str,
    elements: List[Dict[str, Any]],
) -> None:
    if not node_artifact_dir or not state_id:
        return
    state_dir = os.path.join(node_artifact_dir, state_id)
    if not os.path.isdir(state_dir):
        return
    try:
        with open(os.path.join(state_dir, "elements.json"), "w", encoding="utf-8") as f:
            json.dump(elements, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.debug("Failed to persist node elements artifact: %s", exc)


def _draw_click_region_chunk(
    screenshot: bytes,
    rows: List[Dict[str, Any]],
    out_path: str,
) -> Optional[np.ndarray]:
    try:
        img = Image.open(BytesIO(screenshot)).convert("RGB")
    except Exception:
        return None
    if not rows:
        return None

    min_x = max(0, min(r["bbox"]["x"] for r in rows) - 40)
    min_y = max(0, min(r["bbox"]["y"] for r in rows) - 40)
    max_x = min(img.width, max(r["bbox"]["x"] + r["bbox"]["w"] for r in rows) + 40)
    max_y = min(img.height, max(r["bbox"]["y"] + r["bbox"]["h"] for r in rows) + 40)
    crop = img.crop((min_x, min_y, max_x, max_y))

    scale = 2 if crop.height < 700 else 1
    if scale > 1:
        crop = crop.resize(
            (max(1, crop.width * scale), max(1, crop.height * scale)),
            Image.Resampling.NEAREST,
        )

    draw = ImageDraw.Draw(crop)
    try:
        font = ImageFont.truetype("arial.ttf", 16)
        small_font = ImageFont.truetype("arial.ttf", 12)
    except Exception:
        font = ImageFont.load_default()
        small_font = ImageFont.load_default()
    palette = [
        (230, 40, 40), (40, 120, 230), (30, 160, 80), (180, 80, 220),
        (210, 120, 20), (20, 150, 150), (170, 50, 80), (70, 70, 220),
    ]

    for idx, row in enumerate(rows):
        bbox = row["bbox"]
        label = row["label"]
        name = row.get("name", "")
        x = (bbox["x"] - min_x) * scale
        y = (bbox["y"] - min_y) * scale
        w = bbox["w"] * scale
        h = max(8, bbox["h"] * scale)
        color = palette[idx % len(palette)]
        draw.rectangle([x, y, x + w, y + h], outline=color, width=4)
        draw.line([x + w / 3, y, x + w / 3, y + h], fill=(255, 180, 0), width=2)
        draw.line([x + 2 * w / 3, y, x + 2 * w / 3, y + h], fill=(255, 180, 0), width=2)
        draw.text((x + 4, max(0, y - 18)), f"{label}: {name}", fill=color, font=font)
        draw.text((x + 6, y + 2), "LEFT", fill=(220, 0, 0), font=small_font)
        draw.text((x + w / 3 + 6, y + 2), "CENTER", fill=(210, 100, 0), font=small_font)
        draw.text((x + 2 * w / 3 + 6, y + 2), "RIGHT", fill=(210, 100, 0), font=small_font)

    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        crop.save(out_path)
    except Exception as exc:
        logger.debug("Failed to save click-region annotation: %s", exc)
    return np.array(crop)


def _maybe_generate_vlm_click_region_report(
    agent,
    obs: Dict[str, Any],
    state_id: str,
    actionable: List[Dict[str, Any]],
    graph_elements: List[Dict[str, Any]],
    node_artifact_dir: str,
) -> tuple[int, int, Dict[str, Dict[str, Any]]]:
    """Ask VLM which part of wide row-like controls should be clicked.

    The model chooses only ``left``/``center``/``right`` inside trusted A11y
    boxes.  It never supplies coordinates; traversal computes final points
    from the live A11y bbox.
    """
    empty: tuple[int, int, Dict[str, Dict[str, Any]]] = (0, 0, {})
    if not agent or not node_artifact_dir or not actionable:
        return empty
    screenshot = obs.get("screenshot")
    if not screenshot:
        return empty

    state_dir = os.path.join(node_artifact_dir, state_id)
    os.makedirs(state_dir, exist_ok=True)
    report_path = os.path.join(state_dir, "vlm_click_regions.json")
    cached_regions: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(report_path):
        try:
            with open(report_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            cached_regions = cached.get("click_regions", {}) or {}
            _apply_cached_click_regions_to_elements(cached_regions, actionable)
            _apply_cached_click_regions_to_elements(cached_regions, graph_elements)
            return 0, 0, cached_regions
        except Exception:
            cached_regions = {}

    rows: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    for elem in actionable:
        bbox = _element_bbox_for_click_region(elem)
        if not _row_like_click_region_candidate(elem, bbox):
            continue
        key = _click_region_element_key(elem)
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        rows.append({
            "key": key,
            "element_id": elem.get("id", ""),
            "global_uid": elem.get("global_uid", ""),
            "name": elem.get("vlm_semantic_name") or elem.get("name") or elem.get("text") or elem.get("tag", ""),
            "tag": elem.get("tag") or elem.get("role") or "",
            "bbox": bbox,
        })
    if not rows:
        return empty

    rows.sort(key=lambda r: (r["bbox"]["y"], r["bbox"]["x"], r.get("name", "")))
    prompt_tokens = 0
    completion_tokens = 0
    raw_responses: List[Dict[str, Any]] = []
    click_regions: Dict[str, Dict[str, Any]] = {}

    for chunk_index in range(0, len(rows), _VLM_CLICK_REGION_MAX_ROWS_PER_CALL):
        chunk = rows[chunk_index:chunk_index + _VLM_CLICK_REGION_MAX_ROWS_PER_CALL]
        for i, row in enumerate(chunk):
            row["label"] = _VLM_CLICK_REGION_LABELS[i]

        annotated_path = os.path.join(
            state_dir,
            f"vlm_click_regions_{chunk_index // _VLM_CLICK_REGION_MAX_ROWS_PER_CALL + 1:02d}.png",
        )
        img_array = _draw_click_region_chunk(screenshot, chunk, annotated_path)
        if img_array is None:
            continue

        label_payload = [
            {
                "label": row["label"],
                "element_id": row["element_id"],
                "name": row["name"],
                "tag": row["tag"],
            }
            for row in chunk
        ]
        prompt = (
            "You are deciding where to click inside wide desktop UI rows.\n"
            "The screenshot crop shows trusted A11y candidate row bounding boxes. "
            "Each row is divided into LEFT, CENTER, RIGHT regions by orange vertical lines.\n"
            "For each labeled row, choose the region most likely to activate, expand, "
            "select, or open that specific row. Do not output pixel coordinates.\n"
            "If a row has a disclosure arrow, checkbox, radio button, switch, or other "
            "activation glyph, choose the region containing that glyph. If the whole row "
            "is equally clickable, choose center. If the right side has the only visible "
            "activation control, choose right.\n\n"
            f"Rows:\n{json.dumps(label_payload, ensure_ascii=False, indent=2)}\n\n"
            "Return strict JSON only in this shape:\n"
            "{\"choices\":{\"A\":{\"choice\":\"left|center|right\",\"confidence\":0.0,"
            "\"reason\":\"brief visible evidence\"}}}"
        )
        try:
            response, pt, ct, _retry = agent.predict_mm(prompt, [img_array])
            prompt_tokens += int(pt or 0)
            completion_tokens += int(ct or 0)
            raw_responses.append({
                "chunk": chunk_index // _VLM_CLICK_REGION_MAX_ROWS_PER_CALL + 1,
                "annotated_path": os.path.basename(annotated_path),
                "response": response if isinstance(response, str) else "",
            })
            parsed = _safe_parse_json_response(response)
            choices = parsed.get("choices", parsed) if isinstance(parsed, dict) else {}
            if not isinstance(choices, dict):
                continue
            by_label = {row["label"]: row for row in chunk}
            for label, choice_obj in choices.items():
                row = by_label.get(str(label).strip().upper())
                if not row or not isinstance(choice_obj, dict):
                    continue
                region = str(choice_obj.get("choice", "")).strip().lower()
                if region not in _VLM_CLICK_REGION_CHOICES:
                    continue
                rec = {
                    "choice": region,
                    "confidence": choice_obj.get("confidence", 0.0),
                    "reason": choice_obj.get("reason", ""),
                    "source": "vlm_click_region",
                    "element_id": row["element_id"],
                    "global_uid": row["global_uid"],
                    "name": row["name"],
                    "tag": row["tag"],
                    "bbox": row["bbox"],
                }
                click_regions[row["key"]] = rec
                if row["element_id"]:
                    click_regions[str(row["element_id"])] = rec
                if row["global_uid"]:
                    click_regions[str(row["global_uid"])] = rec
        except Exception as exc:
            logger.warning("VLM click-region call failed: %s", exc)

    if click_regions:
        _apply_cached_click_regions_to_elements(click_regions, actionable)
        _apply_cached_click_regions_to_elements(click_regions, graph_elements)
        _persist_node_elements_artifact(node_artifact_dir, state_id, graph_elements)
        logger.info(
            "VLM click-region: classified %d row-like click targets at state %s",
            len({rec.get("element_id") or rec.get("global_uid") or rec.get("name")
                 for rec in click_regions.values()}),
            state_id[:8],
        )

    payload = {
        "state_id": state_id,
        "click_regions": click_regions,
        "row_count": len(rows),
        "raw_responses": raw_responses,
    }
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.debug("Failed to save VLM click-region report: %s", exc)
    return prompt_tokens, completion_tokens, click_regions


def _maybe_generate_llm_unseen_candidates_report(
    agent,
    obs: Dict[str, Any],
    app_name: str,
    state_id: str,
    unseen_candidates: List[Dict[str, Any]],
    node_artifact_dir: str,
) -> tuple[int, int, set, Dict[str, float], bool, bool, bool, List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Returns (prompt_tokens, completion_tokens, skip_uids, nav_scores, needs_scroll, is_external, has_modal, vlm_discovered, navigation_controls, node_local_functions, semantic_overrides).

    *skip_uids* is a set of ``global_uid`` strings that the VLM classified
    as non-navigational (dangerous, display-only, or shallow) and should be
    skipped during exploration.

    *nav_scores* maps ``global_uid`` 鈫?``likely_new_page_score`` for
    navigation candidates, so the caller can prioritize high-value elements.

    *needs_scroll* is True when VLM detects the page has content cut off
    below the visible area.

    *is_external* is True when VLM detects the page shows third-party /
    external content (e.g. OAuth login) that is a dead-end for exploration.

    *has_modal* is True when VLM detects a modal dialog (popup, overlay)
    covering the main UI.

    *vlm_discovered* is a list of executable navigation elements whose VLM
    semantics were bound to existing framework/a11y candidates.  Visual-only
    discoveries are preserved as report metadata but are not injected into BFS.

    *node_local_functions* are VLM-classified shallow controls: real
    page-local functions that should be preserved in the graph but not
    clicked during navigation traversal.
    """
    _empty = (0, 0, set(), {}, False, False, False, [], {}, [], {})
    state_dir = os.path.join(node_artifact_dir, state_id)
    report_path = os.path.join(state_dir, "llm_unseen_candidates.json")
    annotated_path = os.path.join(state_dir, "unseen_annotated.png")
    if os.path.exists(report_path):
        try:
            with open(report_path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            return _cached_unseen_candidate_semantics(cached)
        except Exception:
            return _empty

    screenshot = obs.get("screenshot")
    if not screenshot:
        return _empty

    llm_pt, llm_ct = 0, 0
    framework_unseen = []
    for cand in unseen_candidates:
        framework_unseen.append({
            "id": cand.get("id", ""),
            "global_uid": cand.get("global_uid", ""),
            "name": cand.get("name") or cand.get("text") or cand.get("tag", ""),
            "tag": cand.get("tag", ""),
            "role": cand.get("role", ""),
            "is_input_field": bool(cand.get("is_input_field", False)),
            "actionable_ancestor_bbox": cand.get("actionable_ancestor_bbox", {}),
            "actionable_ancestor_tag": cand.get("actionable_ancestor_tag", ""),
            "actionable_ancestor_name": cand.get("actionable_ancestor_name", ""),
            "actionable_ancestor_selected": bool(cand.get("actionable_ancestor_selected", False)),
            "actionable_ancestor_checked": bool(cand.get("actionable_ancestor_checked", False)),
            "actionable_ancestor_has_child_control": bool(
                cand.get("actionable_ancestor_has_child_control", False)
            ),
            "actionable_ancestor_child_control_tags": cand.get(
                "actionable_ancestor_child_control_tags", []
            ),
            "bbox": {
                "x": cand.get("screen_x", 0),
                "y": cand.get("screen_y", 0),
                "w": cand.get("width", 0),
                "h": cand.get("height", 0),
            },
        })

    framework_unseen_dedup, duplicate_groups = _dedupe_framework_unseen_candidates(
        framework_unseen,
    )
    framework_unseen_vlm, compressed_groups = _compress_framework_candidates_for_vlm(
        framework_unseen_dedup,
    )
    framework_unseen_vlm, capped_groups = _cap_framework_candidates_for_vlm(
        framework_unseen_vlm,
    )
    if capped_groups:
        compressed_groups.extend(capped_groups)

    os.makedirs(state_dir, exist_ok=True)
    annotated_saved = _save_unseen_annotated_screenshot(
        screenshot_bytes=screenshot,
        candidates=framework_unseen_vlm,
        out_path=annotated_path,
    )

    llm_result: Dict[str, Any] = {
        "llm_unseen_candidates": [],
        "llm_unseen_candidates_mapped": [],
        "page_summary": "",
        "possible_tasks": [],
        "raw_response": "",
        "navigation_controls": {},
        "unmatched_visual_candidates": [],
    }

    try:
        import numpy as np
        from PIL import Image
        from io import BytesIO

        img = Image.open(BytesIO(screenshot))
        img_array = np.array(img)
        base_prompt = (
            STATE_UNSEEN_CANDIDATES_PROMPT_BROWSER
            if app_name in BROWSER_APPS
            else STATE_UNSEEN_CANDIDATES_PROMPT
        )
        prompt_text = base_prompt.format(
            os_type="ubuntu",
            framework_unseen_json=json.dumps(
                framework_unseen_vlm,
                ensure_ascii=False,
                indent=2,
            ),
        )
        response, llm_pt, llm_ct, _retry = agent.predict_mm(prompt_text, [img_array])
        llm_result["raw_response"] = response if isinstance(response, str) else ""
        parsed = _safe_parse_json_response(response)
        if isinstance(parsed, dict):
            llm_result["llm_unseen_candidates"] = parsed.get("llm_unseen_candidates", [])
            llm_result["page_summary"] = parsed.get("page_summary", "")
            llm_result["possible_tasks"] = parsed.get("possible_tasks", [])
            llm_result["needs_scroll"] = bool(parsed.get("needs_scroll", False))
            llm_result["is_external_content"] = bool(parsed.get("is_external_content", False))
            llm_result["has_modal_dialog"] = bool(parsed.get("has_modal_dialog", False))
            llm_result["navigation_controls"] = _normalize_navigation_controls(
                parsed.get("navigation_controls", {}),
            )
            llm_result["unmatched_visual_candidates"] = (
                parsed.get("unmatched_visual_candidates", [])
                if isinstance(parsed.get("unmatched_visual_candidates", []), list)
                else []
            )
            llm_result["llm_unseen_candidates_mapped"] = _map_llm_candidates_to_framework(
                llm_result["llm_unseen_candidates"],
                framework_unseen_vlm,
            )
            _move_unbound_vlm_candidates_to_unmatched(
                llm_result["llm_unseen_candidates_mapped"],
                llm_result["unmatched_visual_candidates"],
            )
            _coerce_passive_content_labels_display(
                llm_result["llm_unseen_candidates_mapped"],
                framework_unseen_vlm,
                _current_window_rect(obs, app_name),
            )
            _coerce_value_entry_similar_groups_shallow(
                llm_result["llm_unseen_candidates_mapped"],
                framework_unseen_vlm,
            )
            _coerce_value_option_similar_groups_shallow(
                llm_result["llm_unseen_candidates_mapped"],
                framework_unseen_vlm,
            )
            _coerce_sidebar_similar_group_navigation(
                llm_result["llm_unseen_candidates_mapped"],
                framework_unseen_vlm,
                _current_window_rect(obs, app_name),
            )
            _coerce_active_navigation_options_record_only(
                llm_result["llm_unseen_candidates_mapped"],
                framework_unseen_vlm,
            )
            coverage_extra, supp_pt, supp_ct, supplemental_raw = (
                _complete_unseen_candidate_coverage(
                    agent=agent,
                    screenshot=screenshot,
                    app_name=app_name,
                    framework_candidates=framework_unseen_vlm,
                    mapped_candidates=llm_result["llm_unseen_candidates_mapped"],
                    page_summary=llm_result.get("page_summary", ""),
                )
            )
            if coverage_extra:
                llm_result["llm_unseen_candidates_mapped"].extend(coverage_extra)
                llm_result.setdefault("coverage_fallback_candidates", coverage_extra)
                _coerce_value_entry_similar_groups_shallow(
                    llm_result["llm_unseen_candidates_mapped"],
                    framework_unseen_vlm,
                )
                _coerce_value_option_similar_groups_shallow(
                    llm_result["llm_unseen_candidates_mapped"],
                    framework_unseen_vlm,
                )
                _move_unbound_vlm_candidates_to_unmatched(
                    llm_result["llm_unseen_candidates_mapped"],
                    llm_result["unmatched_visual_candidates"],
                )
                _coerce_active_navigation_options_record_only(
                    llm_result["llm_unseen_candidates_mapped"],
                    framework_unseen_vlm,
                )
            sampled_groups = _apply_sample_by_group_navigation_policy(
                llm_result["llm_unseen_candidates_mapped"],
            )
            if sampled_groups:
                llm_result["sampled_data_item_groups"] = sampled_groups
            if supplemental_raw:
                llm_result["supplemental_raw_response"] = supplemental_raw
            llm_pt += supp_pt
            llm_ct += supp_ct
            if llm_result.get("has_modal_dialog"):
                from gui_rewalk.src.core.graph.app_filter import extract_all_visible_elements
                modal_visible = extract_all_visible_elements(
                    obs.get("accessibility_tree", ""),
                    app_name,
                )
                _resolve_modal_close_navigation_control(
                    llm_result["navigation_controls"],
                    llm_result["llm_unseen_candidates_mapped"],
                    modal_visible,
                )
    except Exception as e:
        logger.warning("LLM unseen candidate report failed for state %s: %s", state_id[:8], e)

    node_local_functions = _extract_shallow_node_local_functions(
        llm_result.get("llm_unseen_candidates_mapped", []),
        framework_unseen_dedup,
    )
    node_local_functions.extend(
        _compressed_groups_node_local_functions(compressed_groups)
    )
    static_chooser_functions = _extract_static_unmatched_chooser_node_local_functions(
        unmatched_visual_candidates=llm_result.get("unmatched_visual_candidates", []),
        a11y_xml=obs.get("accessibility_tree", ""),
        app_name=app_name,
    )
    if static_chooser_functions:
        node_local_functions.extend(static_chooser_functions)
        llm_result["static_visible_setting_controls"] = static_chooser_functions
    a11y_combo_functions = _extract_a11y_combo_value_control_functions(
        a11y_xml=obs.get("accessibility_tree", ""),
        app_name=app_name,
    )
    if a11y_combo_functions:
        node_local_functions.extend(a11y_combo_functions)
        llm_result["a11y_combo_value_controls"] = a11y_combo_functions
    setting_controls = _normalize_setting_controls_from_node_local_functions(
        node_local_functions
    )
    unmatched_raw_a11y_match_hints = _build_unmatched_raw_a11y_match_hints(
        llm_result.get("unmatched_visual_candidates", []),
        obs.get("accessibility_tree", ""),
        app_name,
    )
    strong_unmatched_hints = [
        hint for hint in unmatched_raw_a11y_match_hints
        if hint.get("confidence") == "strong"
    ]
    if strong_unmatched_hints:
        samples = []
        for hint in strong_unmatched_hints[:5]:
            raw = hint.get("raw_a11y", {})
            samples.append(
                f"{hint.get('unmatched_name', '')} -> "
                f"{raw.get('tag', '')} {raw.get('name') or raw.get('text') or ''}"
            )
        logger.warning(
            "VLM unmatched candidates have raw A11y hints on %s: %s",
            state_id[:8],
            "; ".join(samples),
        )

    payload = {
        "state_id": state_id,
        "app_name": app_name,
        "annotated_screenshot": annotated_saved,
        "framework_unseen_candidates_raw": framework_unseen,
        "framework_unseen_candidates": framework_unseen_dedup,
        "vlm_framework_candidates": framework_unseen_vlm,
        "duplicate_groups": duplicate_groups,
        "compressed_candidate_groups": compressed_groups,
        "llm_unseen_candidates": llm_result.get("llm_unseen_candidates", []),
        "llm_unseen_candidates_mapped": llm_result.get("llm_unseen_candidates_mapped", []),
        "page_summary": llm_result.get("page_summary", ""),
        "possible_tasks": llm_result.get("possible_tasks", []),
        "needs_scroll": llm_result.get("needs_scroll", False),
        "is_external_content": llm_result.get("is_external_content", False),
        "has_modal_dialog": llm_result.get("has_modal_dialog", False),
        "navigation_controls": llm_result.get("navigation_controls", {}),
        "unmatched_visual_candidates": llm_result.get("unmatched_visual_candidates", []),
        "unmatched_raw_a11y_match_hints": unmatched_raw_a11y_match_hints,
        "llm_match_stats": _summarize_llm_match_stats(
            llm_result.get("llm_unseen_candidates_mapped", []),
        ),
        "node_local_functions": node_local_functions,
        "shallow_node_local_functions": node_local_functions,
        "setting_controls": setting_controls,
        "value_controls": setting_controls,
        "static_visible_setting_controls": llm_result.get("static_visible_setting_controls", []),
        "a11y_combo_value_controls": llm_result.get("a11y_combo_value_controls", []),
        "sampled_data_item_groups": llm_result.get("sampled_data_item_groups", []),
        "coverage_fallback_candidates": llm_result.get("coverage_fallback_candidates", []),
        "supplemental_raw_response": llm_result.get("supplemental_raw_response", ""),
        "raw_response": llm_result.get("raw_response", ""),
    }
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    # Extract non-navigation UIDs and navigation scores from mapped candidates
    skip_uids: set = set()
    nav_scores: Dict[str, float] = {}
    _skip_counts: dict[str, int] = {}  # category 鈫?count for logging
    semantic_overrides: Dict[str, Dict[str, Any]] = {}
    fw_by_id = {fc["id"]: fc for fc in framework_unseen_dedup}
    # Geometry-invariant signature index (stage 2): unique signatures only.
    _sig_counts: Dict[str, int] = {}
    for fc in framework_unseen_dedup:
        if not isinstance(fc, dict):
            continue
        _s = _element_signature(
            fc.get("role") or fc.get("tag", ""),
            fc.get("name") or fc.get("text", ""),
        )
        if _s:
            _sig_counts[_s] = _sig_counts.get(_s, 0) + 1
    _unique_sigs = {s for s, c in _sig_counts.items() if c == 1}
    compressed_skip_count = 0
    for group in compressed_groups:
        for uid in group.get("suppressed_uids", []) or []:
            if uid:
                skip_uids.add(str(uid))
                compressed_skip_count += 1
    if compressed_skip_count:
        _skip_counts["compressed_data"] = compressed_skip_count
    for mapped in llm_result.get("llm_unseen_candidates_mapped", []):
        category = (mapped.get("category") or "navigation").lower()
        policy = str(mapped.get("exploration_policy") or "").strip().lower()
        entry_kind = str(mapped.get("entry_kind") or "").strip().lower()
        fw_id = mapped.get("mapped_framework_id", "")
        if not fw_id or fw_id not in fw_by_id:
            continue
        uid = fw_by_id[fw_id].get("global_uid", "")
        if not uid:
            continue
        semantic_name = str(mapped.get("element_name") or "").strip()
        if semantic_name:
            override = {
                "vlm_semantic_name": semantic_name,
                "vlm_category": category,
                "vlm_reason": mapped.get("reason", ""),
                "vlm_score": mapped.get("likely_new_page_score", 0.5),
                "vlm_exploration_priority": _normalize_exploration_priority(
                    mapped.get("exploration_priority", None),
                    mapped.get("likely_new_page_score", 0.5),
                ),
                "vlm_entry_kind": mapped.get("entry_kind", ""),
                "vlm_exploration_policy": mapped.get("exploration_policy", ""),
                "vlm_group_id": mapped.get("group_id", ""),
                "vlm_list_group_type": mapped.get("list_group_type", ""),
                "vlm_option_value": mapped.get("option_value", ""),
                "vlm_navigation_kind": mapped.get("navigation_kind", ""),
                "vlm_target_view": mapped.get("target_view", ""),
                "vlm_current_click_effect": mapped.get(
                    "current_click_effect",
                    mapped.get("current_state_effect", ""),
                ),
                "vlm_current_state_effect": mapped.get(
                    "current_state_effect",
                    mapped.get("current_click_effect", ""),
                ),
                "visited_scope": mapped.get("visited_scope", ""),
                "skip_scope": mapped.get("skip_scope", ""),
                "mapped_framework_id": fw_id,
                "global_uid": uid,
                "vlm_action": mapped.get("action", ""),
                "vlm_interaction_kind": _normalize_interaction_kind(
                    mapped.get("interaction_kind", "")
                ),
                "vlm_input_text": mapped.get("text", ""),
                "is_search_probe_candidate": bool(
                    mapped.get("is_search_probe_candidate", False)
                ),
                "query_candidates": _normalize_query_candidates(
                    mapped.get("query_candidates", [])
                ),
                "search_success_criteria": mapped.get("search_success_criteria", ""),
            }
            semantic_overrides[uid] = override
            semantic_overrides[fw_id] = override
            _sig = _element_signature(
                fw_by_id[fw_id].get("role") or fw_by_id[fw_id].get("tag", ""),
                fw_by_id[fw_id].get("name") or fw_by_id[fw_id].get("text", ""),
            )
            if _sig and _sig in _unique_sigs:
                semantic_overrides[f"sig::{_sig}"] = override
        if _is_state_local_no_op_navigation(mapped):
            _skip_counts["state_local_no_op"] = (
                _skip_counts.get("state_local_no_op", 0) + 1
            )
            continue
        # VLM flagged this element as non-interactive (e.g. a static label such
        # as an IP/MAC address that the coarse "navigation" category wrongly
        # swept in).  Skip it regardless of category so we don't waste a click.
        if _normalize_interaction_kind(
            mapped.get("interaction_kind", "")
        ) == _NO_OP_INTERACTION_KIND:
            skip_uids.add(uid)
            _skip_counts["no_op"] = _skip_counts.get("no_op", 0) + 1
            continue
        if (
            category in ("dangerous", "display", "shallow")
            or policy in {"record_only", "recovery_only"}
            or entry_kind in {"destructive_action", "recovery_control"}
        ):
            skip_uids.add(uid)
            skip_label = category
            if category == "navigation" and policy:
                skip_label = policy
            _skip_counts[skip_label] = _skip_counts.get(skip_label, 0) + 1
        elif category == "navigation":
            score = _normalize_exploration_priority(
                mapped.get("exploration_priority", None),
                mapped.get("likely_new_page_score", 0.5),
            )
            nav_scores[uid] = float(score) if score else 0.5

    if skip_uids:
        parts = [f"{cnt} {cat}" for cat, cnt in _skip_counts.items()]
        logger.info(
            "VLM skip: %s (total %d elements globally skipped)",
            ", ".join(parts), len(skip_uids),
        )

    # 鈹€鈹€ VLM-discovered elements: navigation items not in framework 鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    # When VLM identifies a navigation element from the screenshot that
    # couldn't be mapped to any framework candidate, try to find it in the
    # full a11y tree (which includes elements filtered out by app_filter).
    vlm_discovered: List[Dict[str, Any]] = []
    fw_ids = {fc["id"] for fc in framework_unseen_dedup}
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_unseen_dedup}
    a11y_xml = obs.get("accessibility_tree", "")
    all_visible: Optional[List[Dict[str, Any]]] = None  # lazy loaded
    window_rect = _current_window_rect(obs, app_name)

    for mapped in llm_result.get("llm_unseen_candidates_mapped", []):
        category = (mapped.get("category") or "").lower()
        policy = str(mapped.get("exploration_policy") or "").strip().lower()
        entry_kind = str(mapped.get("entry_kind") or "").strip().lower()
        fw_id = mapped.get("mapped_framework_id", "")
        match_mode = mapped.get("match_mode", "")
        mapped_fw = fw_by_id.get(str(fw_id), {})

        # VLM supplies semantic interaction targets; a11y supplies executable
        # coordinates.  Snap both navigation and shallow controls, but keep
        # shallow candidates limited to common UI revealers such as search,
        # filter, menu, sort, and export/save controls.
        if category != "navigation":
            continue
        if policy in {"record_only", "recovery_only"} or entry_kind in {
            "destructive_action", "recovery_control",
        }:
            continue
        if _is_recovery_only_navigation_candidate(mapped):
            continue
        if not fw_id or fw_id not in fw_ids:
            logger.info(
                "VLM visual-only navigation retained as unmatched metadata, "
                "not injected into BFS: %s",
                mapped.get("element_name", "") or mapped.get("name", ""),
            )
            continue
        has_mapped_a11y_ancestor = bool(
            fw_id
            and fw_id in fw_ids
            and _a11y_ancestor_bbox_for_candidate(mapped)
        )
        if fw_id and fw_id in fw_ids and not has_mapped_a11y_ancestor:
            continue  # already matched and no alternate a11y ancestor target

        # Lazy-load the full a11y visible elements
        if all_visible is None and not mapped_fw:
            from gui_rewalk.src.core.graph.app_filter import extract_all_visible_elements
            all_visible = extract_all_visible_elements(a11y_xml, app_name)

        if not all_visible and not mapped_fw:
            break

        # Match VLM-discovered element to a11y tree.
        # Strategy 1: bbox IOU (try raw and 2脳 scale for resolution mismatch).
        # Strategy 2: name matching + nearest bbox centre (VLM bbox may be
        #             inaccurate, but element_name is usually reliable).
        vlm_bbox = _extract_bbox_dict(mapped)
        vlm_name = (mapped.get("element_name") or "").lower()

        best_a11y = None
        best_iou = 0.0

        # Strategy 1: bbox IOU with scale attempts
        if not mapped_fw and vlm_bbox["w"] > 0 and vlm_bbox["h"] > 0:
            for scale in (1, 2):
                sb = {
                    "x": vlm_bbox["x"] * scale,
                    "y": vlm_bbox["y"] * scale,
                    "w": vlm_bbox["w"] * scale,
                    "h": vlm_bbox["h"] * scale,
                }
                for a11y_elem in all_visible:
                    a11y_bbox = {"x": a11y_elem["x"], "y": a11y_elem["y"],
                                 "w": a11y_elem["w"], "h": a11y_elem["h"]}
                    iou = _bbox_iou(sb, a11y_bbox)
                    if iou > best_iou:
                        best_iou = iou
                        best_a11y = a11y_elem
                if best_iou >= 0.3:
                    break

        # Strategy 2: name match + nearest centre (fallback when bbox fails)
        if not mapped_fw and best_iou < 0.3 and vlm_name:
            vlm_cx = vlm_bbox["x"] + vlm_bbox["w"] // 2
            vlm_cy = vlm_bbox["y"] + vlm_bbox["h"] // 2
            best_dist = float("inf")
            for a11y_elem in all_visible:
                a_name = (a11y_elem["name"] or "").lower()
                if not a_name:
                    continue
                if a_name not in vlm_name and vlm_name not in a_name:
                    # Try word overlap (e.g. "Important Logs Category" vs "Important")
                    if not any(w in vlm_name for w in a_name.split() if len(w) > 2):
                        continue
                a_cx = a11y_elem["x"] + a11y_elem["w"] // 2
                a_cy = a11y_elem["y"] + a11y_elem["h"] // 2
                # Compare against both raw and 2脳 VLM coords
                for sx, sy in ((vlm_cx, vlm_cy), (vlm_cx * 2, vlm_cy * 2)):
                    dist = abs(sx - a_cx) + abs(sy - a_cy)
                    if dist < best_dist:
                        best_dist = dist
                        best_a11y = a11y_elem
                        best_iou = 0.5  # synthetic score for name-match

        if mapped_fw:
            # Keep the executable a11y identity when VLM already matched a
            # framework candidate.  Nearby semantic labels (for example
            # "Wired") are useful descriptions, but they are not stable
            # coord-refresh identities for nameless toggles/buttons.
            mapped_fw_bbox = _extract_bbox_dict(mapped_fw)
            best_a11y = {
                "name": mapped_fw.get("name", ""),
                "text": mapped_fw.get("text", ""),
                "tag": mapped_fw.get("tag", ""),
                "role": mapped_fw.get("role", mapped_fw.get("tag", "")),
                "x": mapped_fw_bbox["x"],
                "y": mapped_fw_bbox["y"],
                "w": mapped_fw_bbox["w"],
                "h": mapped_fw_bbox["h"],
                "selected": bool(mapped_fw.get("selected", False)),
                "checked": bool(mapped_fw.get("checked", False)),
                "actionable_ancestor_bbox": mapped_fw.get("actionable_ancestor_bbox", {}),
                "actionable_ancestor_tag": mapped_fw.get("actionable_ancestor_tag", ""),
                "actionable_ancestor_name": mapped_fw.get("actionable_ancestor_name", ""),
                "actionable_ancestor_selected": bool(
                    mapped_fw.get("actionable_ancestor_selected", False)
                ),
                "actionable_ancestor_checked": bool(
                    mapped_fw.get("actionable_ancestor_checked", False)
                ),
                "actionable_ancestor_has_child_control": bool(
                    mapped_fw.get("actionable_ancestor_has_child_control", False)
                ),
                "actionable_ancestor_child_control_tags": mapped_fw.get(
                    "actionable_ancestor_child_control_tags", []
                ),
            }
            best_iou = max(float(mapped.get("match_iou", 0.0) or 0.0), 1.0)

        if best_a11y is not None and best_iou >= 0.3:
            a11y_bbox = {
                "x": best_a11y["x"],
                "y": best_a11y["y"],
                "w": best_a11y["w"],
                "h": best_a11y["h"],
            }
            mapped_for_bbox = dict(mapped)
            if best_a11y.get("actionable_ancestor_bbox"):
                mapped_for_bbox["a11y_ancestor_bbox"] = best_a11y.get("actionable_ancestor_bbox")
                mapped_for_bbox["a11y_ancestor_tag"] = best_a11y.get("actionable_ancestor_tag", "")
                mapped_for_bbox["a11y_ancestor_name"] = best_a11y.get("actionable_ancestor_name", "")
                mapped_for_bbox["a11y_ancestor_selected"] = bool(
                    best_a11y.get("actionable_ancestor_selected", False)
                )
                mapped_for_bbox["a11y_ancestor_checked"] = bool(
                    best_a11y.get("actionable_ancestor_checked", False)
                )
                mapped_for_bbox["a11y_ancestor_has_child_control"] = bool(
                    best_a11y.get("actionable_ancestor_has_child_control", False)
                )
                mapped_for_bbox["a11y_ancestor_child_control_tags"] = best_a11y.get(
                    "actionable_ancestor_child_control_tags", []
                )
                mapped_for_bbox["mapped_framework_role"] = best_a11y.get("role", "")
                mapped_for_bbox["mapped_framework_tag"] = best_a11y.get("tag", "")
            exec_bbox, bbox_source = _execution_bbox_for_vlm_navigation(
                mapped=mapped_for_bbox,
                a11y_bbox=a11y_bbox,
                window_rect=window_rect,
            )
            if (
                best_a11y.get("actionable_container_has_child_control")
                and window_rect
                and not _bbox_in_left_navigation_band(a11y_bbox, window_rect)
            ):
                logger.info(
                    "VLM discovery skipped container row with child controls: %s",
                    mapped.get("element_name", "") or best_a11y.get("name", ""),
                )
                continue
            if (
                best_a11y.get("actionable_ancestor_selected")
                or best_a11y.get("actionable_ancestor_checked")
                or best_a11y.get("selected")
                or best_a11y.get("checked")
            ):
                logger.info(
                    "VLM discovery skipped already-selected row: %s",
                    mapped.get("element_name", "") or best_a11y.get("name", ""),
                )
                continue
            vlm_discovered.append({
                "name": best_a11y.get("name", ""),
                "tag": best_a11y.get("tag", ""),
                "role": best_a11y.get("role", best_a11y.get("tag", "")),
                "screen_x": exec_bbox["x"],
                "screen_y": exec_bbox["y"],
                "width": exec_bbox["w"],
                "height": exec_bbox["h"],
                "vlm_element_name": mapped.get("element_name", ""),
                "vlm_category": category,
                "vlm_entry_kind": mapped.get("entry_kind", ""),
                "vlm_exploration_policy": mapped.get("exploration_policy", ""),
                "vlm_group_id": mapped.get("group_id", ""),
                "vlm_action": mapped.get("action", ""),
                "vlm_interaction_kind": _normalize_interaction_kind(
                    mapped.get("interaction_kind", "")
                ),
                "vlm_input_text": mapped.get("text", ""),
                "is_search_probe_candidate": bool(
                    mapped.get("is_search_probe_candidate", False)
                ),
                "query_candidates": _normalize_query_candidates(
                    mapped.get("query_candidates", [])
                ),
                "search_success_criteria": mapped.get("search_success_criteria", ""),
                "vlm_score": (
                    max(float(mapped.get("likely_new_page_score", 0.5) or 0.5), 0.88)
                    if bbox_source == "a11y_ancestor_row"
                    else mapped.get("likely_new_page_score", 0.5)
                ),
                "vlm_exploration_priority": _normalize_exploration_priority(
                    mapped.get("exploration_priority", None),
                    mapped.get("likely_new_page_score", 0.5),
                ),
                "match_iou": round(best_iou, 4),
                "execution_bbox_source": bbox_source,
                "preserve_execution_bbox": bbox_source not in ("a11y", "a11y_tab"),
                "a11y_bbox": a11y_bbox,
                "vlm_bbox": vlm_bbox,
                "mapped_framework_id": fw_id,
                "mapped_framework_role": mapped_fw.get("role", "") if mapped_fw else best_a11y.get("role", ""),
                "mapped_framework_tag": mapped_fw.get("tag", "") if mapped_fw else best_a11y.get("tag", ""),
                "mapped_framework_name": mapped_fw.get("name", "") if mapped_fw else best_a11y.get("name", ""),
                "mapped_framework_text": mapped_fw.get("text", "") if mapped_fw else best_a11y.get("text", ""),
                "match_mode": match_mode,
                "bbox_expansion_reason": (
                    "mapped_a11y_ancestor"
                    if bbox_source == "a11y_ancestor_row"
                    else "unmapped_vlm_navigation"
                ),
            })

    if vlm_discovered:
        logger.info(
            "VLM/sidebar execution elements prepared (%d): %s",
            len(vlm_discovered),
            ", ".join(d.get("name") or d.get("vlm_element_name", "?") for d in vlm_discovered),
        )
    if vlm_discovered:
        # Save to report
        payload_path = os.path.join(state_dir, "llm_unseen_candidates.json")
        try:
            with open(payload_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            saved["vlm_discovered_elements"] = vlm_discovered
            saved["vlm_discovered_match_stats"] = _summarize_llm_match_stats(
                vlm_discovered,
            )
            with open(payload_path, "w", encoding="utf-8") as f:
                json.dump(saved, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    needs_scroll = llm_result.get("needs_scroll", False)
    is_external = llm_result.get("is_external_content", False)
    has_modal = llm_result.get("has_modal_dialog", False)
    nav_controls = llm_result.get("navigation_controls", {})
    return (
        llm_pt,
        llm_ct,
        skip_uids,
        nav_scores,
        needs_scroll,
        is_external,
        has_modal,
        vlm_discovered,
        nav_controls,
        node_local_functions,
        semantic_overrides,
    )


def _cached_unseen_candidate_semantics(
    cached: Dict[str, Any],
) -> tuple[int, int, set, Dict[str, float], bool, bool, bool, List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Rebuild traversal semantics from a saved VLM unseen-candidates report."""
    framework_candidates = (
        cached.get("framework_unseen_candidates")
        or cached.get("framework_unseen_candidates_raw")
        or []
    )
    fw_by_id = {
        str(fc.get("id", "")): fc
        for fc in framework_candidates
        if isinstance(fc, dict)
    }
    # State-machine model (stage 2): build a geometry-invariant role+name
    # signature index so cached semantics can rebind to live elements even
    # when window geometry changed the coordinate-derived global_uid.  Only
    # signatures that are UNIQUE among the cached candidates are eligible,
    # to avoid mis-binding two same-named controls.
    _sig_counts: Dict[str, int] = {}
    for fc in framework_candidates:
        if not isinstance(fc, dict):
            continue
        sig = _element_signature(
            fc.get("role") or fc.get("tag", ""),
            fc.get("name") or fc.get("text", ""),
        )
        if sig:
            _sig_counts[sig] = _sig_counts.get(sig, 0) + 1
    _unique_sigs = {s for s, c in _sig_counts.items() if c == 1}
    skip_uids: set = set()
    nav_scores: Dict[str, float] = {}
    semantic_overrides: Dict[str, Dict[str, Any]] = {}
    skip_counts: Dict[str, int] = {}
    compressed_skip_count = 0
    for group in cached.get("compressed_candidate_groups", []) or []:
        if not isinstance(group, dict):
            continue
        for uid in group.get("suppressed_uids", []) or []:
            if uid:
                skip_uids.add(str(uid))
                compressed_skip_count += 1
    if compressed_skip_count:
        skip_counts["compressed_data"] = compressed_skip_count

    for mapped in cached.get("llm_unseen_candidates_mapped", []) or []:
        if not isinstance(mapped, dict):
            continue
        category = str(mapped.get("category") or "navigation").lower()
        policy = str(mapped.get("exploration_policy") or "").strip().lower()
        entry_kind = str(mapped.get("entry_kind") or "").strip().lower()
        fw_id = str(
            mapped.get("mapped_framework_id", "")
            or mapped.get("element_id", "")
            or ""
        )
        fw = fw_by_id.get(fw_id, {})
        uid = str(fw.get("global_uid", "") or "")
        if not uid:
            continue
        semantic_name = str(mapped.get("element_name") or "").strip()
        if semantic_name:
            override = {
                "vlm_semantic_name": semantic_name,
                "vlm_category": category,
                "vlm_reason": mapped.get("reason", ""),
                "vlm_score": mapped.get("likely_new_page_score", 0.5),
                "vlm_exploration_priority": _normalize_exploration_priority(
                    mapped.get("exploration_priority", None),
                    mapped.get("likely_new_page_score", 0.5),
                ),
                "vlm_entry_kind": mapped.get("entry_kind", ""),
                "vlm_exploration_policy": mapped.get("exploration_policy", ""),
                "vlm_group_id": mapped.get("group_id", ""),
                "vlm_list_group_type": mapped.get("list_group_type", ""),
                "vlm_option_value": mapped.get("option_value", ""),
                "vlm_navigation_kind": mapped.get("navigation_kind", ""),
                "vlm_target_view": mapped.get("target_view", ""),
                "vlm_current_click_effect": mapped.get(
                    "current_click_effect",
                    mapped.get("current_state_effect", ""),
                ),
                "vlm_current_state_effect": mapped.get(
                    "current_state_effect",
                    mapped.get("current_click_effect", ""),
                ),
                "visited_scope": mapped.get("visited_scope", ""),
                "skip_scope": mapped.get("skip_scope", ""),
                "mapped_framework_id": fw_id,
                "global_uid": uid,
                "vlm_action": mapped.get("action", ""),
                "vlm_interaction_kind": _normalize_interaction_kind(
                    mapped.get("interaction_kind", "")
                ),
                "vlm_input_text": mapped.get("text", ""),
                "is_search_probe_candidate": bool(
                    mapped.get("is_search_probe_candidate", False)
                ),
                "query_candidates": _normalize_query_candidates(
                    mapped.get("query_candidates", [])
                ),
                "search_success_criteria": mapped.get("search_success_criteria", ""),
            }
            semantic_overrides[uid] = override
            semantic_overrides[fw_id] = override
            _sig = _element_signature(
                fw.get("role") or fw.get("tag", ""),
                fw.get("name") or fw.get("text", ""),
            )
            if _sig and _sig in _unique_sigs:
                semantic_overrides[f"sig::{_sig}"] = override
        if _is_state_local_no_op_navigation(mapped):
            skip_counts["state_local_no_op"] = (
                skip_counts.get("state_local_no_op", 0) + 1
            )
            continue
        # Mirror the fresh-prediction loop: a VLM-tagged no_op element is not
        # interactive (static label / read-only value) and must be skipped, or
        # it leaks into _build_action and gets clicked anyway.
        if _normalize_interaction_kind(
            mapped.get("interaction_kind", "")
        ) == _NO_OP_INTERACTION_KIND:
            skip_uids.add(uid)
            skip_counts["no_op"] = skip_counts.get("no_op", 0) + 1
            continue
        if (
            category in ("dangerous", "display", "shallow")
            or policy in {"record_only", "recovery_only"}
            or entry_kind in {"destructive_action", "recovery_control"}
        ):
            skip_uids.add(uid)
            skip_label = category
            if category == "navigation" and policy:
                skip_label = policy
            skip_counts[skip_label] = skip_counts.get(skip_label, 0) + 1
        elif category == "navigation":
            try:
                nav_scores[uid] = _normalize_exploration_priority(
                    mapped.get("exploration_priority", None),
                    mapped.get("likely_new_page_score", 0.5),
                )
            except (TypeError, ValueError):
                nav_scores[uid] = 0.5

    if skip_uids:
        parts = [f"{cnt} {cat}" for cat, cnt in skip_counts.items()]
        logger.info(
            "VLM cache restored skip: %s (total %d elements globally skipped)",
            ", ".join(parts), len(skip_uids),
        )

    nav_controls = _normalize_navigation_controls(
        cached.get("navigation_controls", {}),
    )
    node_local_functions = cached.get("node_local_functions") or cached.get(
        "shallow_node_local_functions", []
    )
    vlm_discovered_raw = (
        cached.get("vlm_discovered_elements")
        or cached.get("vlm_discovered")
        or []
    )
    if isinstance(vlm_discovered_raw, list):
        _repair_cached_modal_close_navigation_control(nav_controls, vlm_discovered_raw)
    vlm_discovered = vlm_discovered_raw
    if isinstance(vlm_discovered, list):
        vlm_discovered = [
            item for item in vlm_discovered
            if isinstance(item, dict)
            and not _is_recovery_only_navigation_candidate(item)
            and _is_bound_vlm_discovered_item(item)
            and str(
                item.get("vlm_category")
                or item.get("category")
                or ""
            ).strip().lower() == "navigation"
            and str(
                item.get("vlm_exploration_policy")
                or item.get("exploration_policy")
                or "explore_all"
            ).strip().lower() not in {"record_only", "recovery_only"}
            and str(
                item.get("vlm_entry_kind")
                or item.get("entry_kind")
                or ""
            ).strip().lower() not in {
                "destructive_action", "recovery_control", "value_option",
            }
        ]
    return (
        0,
        0,
        skip_uids,
        nav_scores,
        bool(cached.get("needs_scroll", False)),
        bool(cached.get("is_external_content", cached.get("is_external", False))),
        bool(cached.get("has_modal_dialog", cached.get("has_modal", False))),
        vlm_discovered if isinstance(vlm_discovered, list) else [],
        nav_controls,
        node_local_functions if isinstance(node_local_functions, list) else [],
        semantic_overrides,
    )


def _is_bound_vlm_discovered_item(item: Dict[str, Any]) -> bool:
    if str(item.get("execution_bbox_source") or "").lower() in {
        "vlm_only",
        "a11y_unmatched_visual_row",
        "a11y_sidebar_row",
        "a11y_row",
    }:
        return False
    if str(item.get("match_mode") or "").lower() in {
        "vlm_only",
        "unmatched_visual_a11y_row",
    }:
        return False
    if item.get("mapped_framework_id"):
        return True
    match_mode = str(item.get("match_mode", "") or "").lower()
    if match_mode in {"id", "bbox", "name"}:
        return True
    return False


def _apply_vlm_semantic_overrides(
    actionable: List[Dict[str, Any]],
    node_elements: List[Dict[str, Any]],
    semantic_overrides: Dict[str, Dict[str, Any]],
) -> int:
    """Attach VLM semantic labels without changing executable a11y identity."""
    if not semantic_overrides:
        return 0

    updated = 0
    seen_objects: set[int] = set()
    for elem in list(actionable) + list(node_elements):
        if not isinstance(elem, dict):
            continue
        keys = [
            str(elem.get("global_uid", "") or ""),
            str(elem.get("id", "") or ""),
            str(elem.get("mapped_framework_id", "") or ""),
        ]
        # Geometry-invariant fallback (stage 2): if none of the coordinate-
        # sensitive keys matched (e.g. window was resized since caching), try
        # the unique role+name signature.  Appended last so exact matches win.
        _sig = _element_signature(
            elem.get("role") or elem.get("tag", ""),
            elem.get("name") or elem.get("text", ""),
        )
        if _sig:
            keys.append(f"sig::{_sig}")
        override = next(
            (semantic_overrides[k] for k in keys if k and k in semantic_overrides),
            None,
        )
        if not override:
            continue
        elem.update({
            "vlm_semantic_name": override.get("vlm_semantic_name", ""),
            "vlm_category": override.get("vlm_category", ""),
            "vlm_reason": override.get("vlm_reason", ""),
            "vlm_score": override.get("vlm_score", 0.5),
            "vlm_exploration_priority": _normalize_exploration_priority(
                override.get("vlm_exploration_priority", None),
                override.get("vlm_score", 0.5),
            ),
            "vlm_entry_kind": override.get("vlm_entry_kind", ""),
            "vlm_exploration_policy": override.get("vlm_exploration_policy", ""),
            "vlm_group_id": override.get("vlm_group_id", ""),
            "vlm_list_group_type": override.get("vlm_list_group_type", ""),
            "vlm_option_value": override.get("vlm_option_value", ""),
            "vlm_action": override.get("vlm_action", ""),
            "vlm_interaction_kind": override.get("vlm_interaction_kind", ""),
            "vlm_input_text": override.get("vlm_input_text", ""),
            "is_search_probe_candidate": bool(
                override.get("is_search_probe_candidate", False)
            ),
            "query_candidates": _normalize_query_candidates(
                override.get("query_candidates", [])
            ),
            "search_success_criteria": override.get("search_success_criteria", ""),
        })
        if override.get("mapped_framework_id"):
            elem["mapped_framework_id"] = override.get("mapped_framework_id")
        obj_id = id(elem)
        if obj_id not in seen_objects:
            updated += 1
            seen_objects.add(obj_id)
    return updated


def _build_repaired_element_label(original_label: str, element: Dict[str, Any], corrected_name: str) -> str:
    """Preserve the action/role prefix while replacing only the semantic name."""
    corrected_name = str(corrected_name or "").strip()
    if not corrected_name:
        return original_label
    tag = str(element.get("tag") or element.get("role") or "").strip()
    if original_label.startswith("Type into "):
        return f"Type into {tag}: {corrected_name}" if tag else f"Type into {corrected_name}"
    if original_label.startswith("Click "):
        return f"Click {tag}: {corrected_name}" if tag else f"Click {corrected_name}"
    prefix = original_label.split(":", 1)[0].strip()
    return f"{prefix}: {corrected_name}" if prefix else corrected_name


def _apply_transition_semantic_repair(
    graph,
    state_id: str,
    element: Dict[str, Any],
    original_label: str,
    semantic_repair: Optional[Dict[str, Any]],
    node_artifact_dir: Optional[str] = None,
    save_node_artifacts: bool = False,
) -> str:
    """Write transition-time semantic corrections back to node-local data."""
    if not isinstance(semantic_repair, dict) or not semantic_repair:
        return original_label

    corrected_name = str(semantic_repair.get("corrected_element_name") or "").strip()
    if not corrected_name:
        return original_label

    corrected_category = str(
        semantic_repair.get("corrected_element_category") or "unknown"
    ).strip().lower()
    corrected_reason = str(semantic_repair.get("corrected_element_reason") or "").strip()
    actual_function = str(semantic_repair.get("actual_element_function") or "").strip()
    no_op_reason = str(semantic_repair.get("no_op_or_mismatch_reason") or "").strip()
    current_click_effect = str(
        semantic_repair.get("current_click_effect")
        or semantic_repair.get("current_state_effect")
        or ""
    ).strip()
    repaired_label = _build_repaired_element_label(
        original_label, element, corrected_name,
    )

    update = {
        "vlm_semantic_name": corrected_name,
        "vlm_category": corrected_category,
        "vlm_reason": corrected_reason,
        "vlm_actual_function": actual_function,
        "vlm_no_op_or_mismatch_reason": no_op_reason,
        "vlm_current_click_effect": current_click_effect,
        "vlm_current_state_effect": current_click_effect,
        "semantic_repair_source": "transition_analysis",
        "semantic_repair_original_label": original_label,
        "semantic_repair_label": repaired_label,
    }
    if current_click_effect == "already_active_no_op":
        update["visited_scope"] = "state_local"
        update["skip_scope"] = "state_local"
    element.update(update)

    node = graph.graph.nodes.get(state_id, {}) if state_id in graph.graph else {}
    keys = {
        str(element.get("id") or ""),
        str(element.get("global_uid") or ""),
        str(element.get("mapped_framework_id") or ""),
    }
    keys.discard("")
    for elem in node.get("elements", []) or []:
        if not isinstance(elem, dict):
            continue
        elem_keys = {
            str(elem.get("id") or ""),
            str(elem.get("global_uid") or ""),
            str(elem.get("mapped_framework_id") or ""),
        }
        if keys.intersection(elem_keys):
            elem.update(update)

    if save_node_artifacts and node_artifact_dir:
        report_path = os.path.join(
            node_artifact_dir, state_id, "llm_unseen_candidates.json"
        )
        if os.path.exists(report_path):
            try:
                with open(report_path, "r", encoding="utf-8") as f:
                    report = json.load(f)
                for list_key in (
                    "llm_unseen_candidates",
                    "llm_unseen_candidates_mapped",
                    "vlm_discovered_elements",
                ):
                    for cand in report.get(list_key, []) or []:
                        if not isinstance(cand, dict):
                            continue
                        cand_keys = {
                            str(cand.get("element_id") or ""),
                            str(cand.get("mapped_framework_id") or ""),
                            str(cand.get("id") or ""),
                            str(cand.get("global_uid") or ""),
                        }
                        if keys.intersection(cand_keys):
                            cand["element_name"] = corrected_name
                            cand["vlm_element_name"] = corrected_name
                            if corrected_category and corrected_category != "unknown":
                                cand["category"] = corrected_category
                                cand["vlm_category"] = corrected_category
                            cand["semantic_repair"] = {
                                "source": "transition_analysis",
                                "original_label": original_label,
                                "repaired_label": repaired_label,
                                "reason": corrected_reason,
                                "actual_function": actual_function,
                                "no_op_or_mismatch_reason": no_op_reason,
                                "current_click_effect": current_click_effect,
                                "mismatch_reason": semantic_repair.get(
                                    "mismatch_reason", ""
                                ),
                            }
                            if current_click_effect:
                                cand["current_click_effect"] = current_click_effect
                                cand["current_state_effect"] = current_click_effect
                            if current_click_effect == "already_active_no_op":
                                cand["visited_scope"] = "state_local"
                                cand["skip_scope"] = "state_local"
                report.setdefault("transition_semantic_repairs", []).append({
                    "element_id": element.get("id", ""),
                    "global_uid": element.get("global_uid", ""),
                    "original_label": original_label,
                    "repaired_label": repaired_label,
                    "corrected_element_name": corrected_name,
                    "corrected_element_category": corrected_category,
                    "reason": corrected_reason,
                    "actual_function": actual_function,
                    "no_op_or_mismatch_reason": no_op_reason,
                    "current_click_effect": current_click_effect,
                    "mismatch_reason": semantic_repair.get("mismatch_reason", ""),
                })
                with open(report_path, "w", encoding="utf-8") as f:
                    json.dump(report, f, ensure_ascii=False, indent=2)
            except Exception as exc:
                logger.debug("Failed to persist transition semantic repair: %s", exc)

    logger.info(
        "Applied transition semantic repair at %s: '%s' -> '%s'",
        state_id[:8],
        original_label,
        repaired_label,
    )
    return repaired_label


def _complete_unseen_candidate_coverage(
    agent,
    screenshot: Optional[bytes],
    app_name: str,
    framework_candidates: List[Dict[str, Any]],
    mapped_candidates: List[Dict[str, Any]],
    page_summary: str = "",
) -> tuple[List[Dict[str, Any]], int, int, str]:
    """Classify framework candidates omitted by the primary VLM response.

    The primary prompt asks the VLM to classify every candidate, but long
    calculator/keypad pages can still truncate near the tail of the JSON.  This
    helper makes the pass closed-world by sending omitted candidates through a
    compact supplemental VLM prompt instead of defaulting them to navigation.
    """
    mapped_ids = {
        str(item.get("mapped_framework_id") or item.get("element_id") or "")
        for item in mapped_candidates
        if isinstance(item, dict)
    }
    missing = [
        cand for cand in framework_candidates
        if str(cand.get("id", "") or "") and str(cand.get("id", "") or "") not in mapped_ids
    ]
    if not missing:
        return [], 0, 0, ""

    supplemental: List[Dict[str, Any]] = []
    supp_pt = supp_ct = 0
    supp_raw_parts: List[str] = []
    if missing and agent is not None and screenshot:
        try:
            img = Image.open(BytesIO(screenshot))
            img_array = np.array(img)
            for batch_start in range(0, len(missing), 12):
                batch = missing[batch_start:batch_start + 12]
                prompt = _missing_candidate_supplemental_prompt(
                    app_name,
                    batch,
                    page_summary=page_summary,
                    known_candidates=mapped_candidates,
                )
                response, pt, ct, _retry = agent.predict_mm(prompt, [img_array])
                supp_pt += pt
                supp_ct += ct
                if isinstance(response, str):
                    supp_raw_parts.append(response)
                parsed = _safe_parse_json_response(response)
                if isinstance(parsed, dict):
                    batch_mapped = _map_llm_candidates_to_framework(
                        parsed.get("llm_unseen_candidates", []),
                        batch,
                    )
                    supplemental.extend(batch_mapped)
        except Exception as exc:
            logger.warning("Supplemental VLM coverage pass failed: %s", exc)

    extra = supplemental
    if extra:
        logger.info(
            "VLM coverage: supplemental pass classified %d/%d missing framework candidates",
            len(extra),
            len(missing),
        )
    elif missing:
        logger.info(
            "VLM coverage: %d framework candidates remained unclassified",
            len(missing),
        )
    return extra, supp_pt, supp_ct, "\n\n--- supplemental batch ---\n\n".join(supp_raw_parts)


def _missing_candidate_supplemental_prompt(
    app_name: str,
    missing_candidates: List[Dict[str, Any]],
    page_summary: str = "",
    known_candidates: Optional[List[Dict[str, Any]]] = None,
) -> str:
    compact_candidates = [
        {
            "id": cand.get("id", ""),
            "name": cand.get("name", ""),
            "tag": cand.get("tag", ""),
            "role": cand.get("role", ""),
            "bbox": cand.get("bbox", {}),
        }
        for cand in missing_candidates
    ]
    known_context = _compact_known_candidate_context(known_candidates or [])
    return (
        "You are completing a missed-candidate classification pass for a "
        f"{app_name} desktop app page.\n"
        "Classify ONLY the framework candidates in the JSON below. Do not add "
        "extra screenshot-discovered elements. Return strict JSON with key "
        "`llm_unseen_candidates`.\n\n"
        f"Current page summary from the primary pass: {page_summary or '(not provided)'}\n\n"
        "Known classifications already made on this same screenshot:\n"
        f"{json.dumps(known_context, ensure_ascii=False, indent=2)}\n\n"
        "Categories:\n"
        "- navigation: opens/reveals a new page, menu, panel, mode, or controls.\n"
        "- shallow: predictable value/input/action that does not reveal new UI.\n"
        "- display: read-only/static content.\n"
        "- dangerous: power/logout/restart/quit/destructive session action, "
        "extra-window/external-flow action, or system-level/hard-to-recover "
        "configuration change (save/apply/remove/reset, network/account/"
        "privacy/security setting).\n\n"
        "Also include `entry_kind`, `exploration_policy`, `group_id`, and "
        "`exploration_priority` for each candidate. Use `app_function` + "
        "`explore_all` for finite app "
        "features such as menus, tabs, sidebars, categories, search, help, "
        "about, and settings pages. Use `data_item` + `sample_by_group` for "
        "repeated content records such as content cards, files, messages, "
        "record rows, or search results; set a shared `group_id`. "
        "Use `destructive_action` + `record_only` for install/update/"
        "uninstall/delete/remove/reset/apply/save system-level changes. "
        "Do not confuse structural category/filter/navigation entries with "
        "repeated content records: finite app-defined areas are app functions, "
        "while repeated records of the same content type are data items.\n\n"
        "Important: classify each candidate by its actual visible purpose, not "
        "just because it appears in the same menu/list as other items. Menus can "
        "mix actions like New File, Preferences, and Quit. Also do not mark a "
        "candidate dangerous merely because it selects a value for the current "
        "task/session or an ordinary app-local preference (for example a "
        "currency, unit, base, color, format, font, theme, or sort order); "
        "such value selections are normally shallow value options. Use "
        "`setting_effect: persistent_setting` for app-local persistent values "
        "without making them dangerous unless they are system-level, "
        "destructive, external-flow, or hard to recover.\n\n"
        "Help, About, Keyboard Shortcuts, Documentation, and similar "
        "informational commands are navigation when they open a dialog, page, "
        "help viewer, or other visible UI surface.\n\n"
        "`exploration_priority` is a 0.0-1.0 action-order score for the "
        "current screenshot. Assign it from the visible workflow dependency: "
        "inputs or selectors that unlock the next meaningful state should be "
        "higher than disabled or dependent confirmation buttons.\n\n"
        "For visible dropdown/listbox/menu options that select one value within "
        "a control, include `list_group_type: \"value_option\"`, `option_value`, "
        "`control_label` when inferable, and `setting_effect` (`session_only`, "
        "`none`, or `persistent_setting`). Use short reasons. Preserve each "
        "candidate id as `element_id`.\n\n"
        "Framework candidates JSON:\n"
        f"{json.dumps(compact_candidates, ensure_ascii=False, indent=2)}\n\n"
        "Return JSON exactly like:\n"
        "{\"llm_unseen_candidates\":[{\"element_id\":\"...\",\"element_name\":\"...\","
        "\"bbox\":{\"x\":0,\"y\":0,\"w\":0,\"h\":0},\"action\":\"CLICK\","
        "\"text\":\"\",\"category\":\"shallow\",\"list_group_type\":\"value_option\","
        "\"option_value\":\"...\",\"control_label\":\"...\",\"setting_effect\":\"none\","
        "\"entry_kind\":\"value_option\",\"exploration_policy\":\"record_only\","
        "\"group_id\":\"...\","
        "\"exploration_priority\":0.2,"
        "\"likely_new_page_score\":0.0,"
        "\"reason\":\"short reason\"}]}"
    )


def _compact_known_candidate_context(
    known_candidates: List[Dict[str, Any]],
    limit: int = 48,
) -> List[Dict[str, Any]]:
    context: List[Dict[str, Any]] = []
    for cand in known_candidates or []:
        if not isinstance(cand, dict):
            continue
        context.append({
            "element_name": cand.get("element_name") or cand.get("name") or "",
            "category": cand.get("category", ""),
            "list_group_type": cand.get("list_group_type", ""),
            "option_value": cand.get("option_value", ""),
            "control_label": cand.get("control_label", ""),
            "setting_effect": cand.get("setting_effect", ""),
            "reason": str(cand.get("reason", "") or "")[:160],
        })
        if len(context) >= limit:
            break
    return context


def _is_node_local_or_non_navigation_uid(
    node_data: Dict[str, Any],
    uid: str,
    element_id: str = "",
) -> bool:
    if not uid and not element_id:
        return False
    for elem in node_data.get("elements", []) or []:
        if not isinstance(elem, dict):
            continue
        same = (
            uid and str(elem.get("global_uid", "") or "") == uid
        ) or (
            element_id and str(elem.get("id", "") or "") == str(element_id)
        )
        if same and str(elem.get("vlm_category", "") or "").lower() in {
            "shallow", "display", "dangerous",
        }:
            return True

    for fn in (
        node_data.get("node_local_functions")
        or node_data.get("shallow_node_local_functions")
        or []
    ):
        if not isinstance(fn, dict):
            continue
        if uid and str(fn.get("global_uid", "") or "") == uid:
            return True
        if element_id and str(fn.get("element_id", "") or "") == str(element_id):
            return True
    return False


def _remove_inferred_edges_for_uids(
    graph: StateGraph,
    state_id: str,
    skip_uids: set,
) -> int:
    if state_id not in graph.graph or not skip_uids:
        return 0
    node_data = graph.graph.nodes.get(state_id, {})
    skip_ids = {
        str(elem.get("id", "") or "")
        for elem in node_data.get("elements", []) or []
        if str(elem.get("global_uid", "") or "") in skip_uids
    }
    skip_prefixes = {
        str(uid)[:8] for uid in skip_uids if uid
    }
    to_remove: List[tuple[str, str]] = []
    for _src, dst, data in list(graph.graph.out_edges(state_id, data=True)):
        action = data.get("action", {})
        if not isinstance(action, dict) or action.get("type") != "inferred":
            continue
        element_id = str(data.get("element_id", "") or "")
        semantic = str(data.get("semantic_description", "") or "")
        if element_id in skip_ids or any(prefix and prefix in semantic for prefix in skip_prefixes):
            to_remove.append((state_id, dst))

    for src, dst in to_remove:
        if graph.graph.has_edge(src, dst):
            graph.graph.remove_edge(src, dst)
    return len(to_remove)


DATA_ITEM_SAMPLE_LIMIT = 2


def _normalize_vlm_group_id(candidate: Dict[str, Any]) -> str:
    raw = str(candidate.get("group_id") or "").strip().lower()
    if raw:
        return re.sub(r"[^a-z0-9_-]+", "_", raw).strip("_")
    for key in ("list_group_type", "control_label"):
        value = str(candidate.get(key) or "").strip().lower()
        if value:
            return re.sub(r"[^a-z0-9_-]+", "_", value).strip("_")
    return "data_item"


def _apply_sample_by_group_navigation_policy(
    mapped_candidates: List[Dict[str, Any]],
    sample_limit: int = DATA_ITEM_SAMPLE_LIMIT,
) -> List[Dict[str, Any]]:
    """Keep only representative repeated content rows in the BFS frontier."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        category = str(cand.get("category") or "").strip().lower()
        policy = str(cand.get("exploration_policy") or "").strip().lower()
        entry_kind = str(cand.get("entry_kind") or "").strip().lower()
        list_group_type = str(cand.get("list_group_type") or "").strip().lower()
        if category != "navigation":
            continue
        if policy != "sample_by_group" and not (
            entry_kind == "data_item" and list_group_type in {
                "data_item", "repeated_detail_item",
            }
        ):
            continue
        group_id = _normalize_vlm_group_id(cand)
        cand["group_id"] = group_id
        cand.setdefault("entry_kind", "data_item")
        cand.setdefault("exploration_policy", "sample_by_group")
        groups.setdefault(group_id, []).append(cand)

    summaries: List[Dict[str, Any]] = []
    for group_id, items in groups.items():
        if len(items) <= sample_limit:
            summaries.append({
                "group_id": group_id,
                "policy": "sample_by_group",
                "kept": len(items),
                "skipped": 0,
            })
            continue
        for item in items[sample_limit:]:
            item["category"] = "display"
            item["action"] = ""
            item["likely_new_page_score"] = 0.0
            item.setdefault("list_group_type", "data_item")
            item.setdefault("entry_kind", "data_item")
            item["exploration_policy"] = "record_only"
            option_value = str(item.get("option_value") or item.get("element_name") or "").strip()
            if option_value:
                item["option_value"] = option_value
            item["reason"] = (
                f"{item.get('reason', '')}; "
                f"sample_by_group: group '{group_id}' already keeps "
                f"{sample_limit} representative data/content items"
            ).strip("; ")
        summaries.append({
            "group_id": group_id,
            "policy": "sample_by_group",
            "kept": min(sample_limit, len(items)),
            "skipped": max(0, len(items) - sample_limit),
            "kept_element_ids": [
                str(item.get("mapped_framework_id") or item.get("element_id") or "")
                for item in items[:sample_limit]
            ],
            "skipped_element_ids": [
                str(item.get("mapped_framework_id") or item.get("element_id") or "")
                for item in items[sample_limit:]
            ],
        })
    return summaries


def _extract_shallow_node_local_functions(
    mapped_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_candidates}
    functions: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for mapped in mapped_candidates:
        category = (mapped.get("category") or "").lower()
        list_group_type = str(mapped.get("list_group_type", "") or "").strip()
        setting_effect = str(mapped.get("setting_effect", "") or "").strip().lower()
        keep_display_list_item = (
            category == "display"
            and list_group_type in {"value_option", "repeated_detail_item", "data_item"}
        )
        keep_persistent_setting = (
            category == "dangerous"
            and (
                setting_effect == "persistent_setting"
                or list_group_type == "value_option"
                or bool(mapped.get("option_value"))
            )
        )
        if category != "shallow" and not keep_display_list_item and not keep_persistent_setting:
            continue
        fw_id = str(mapped.get("mapped_framework_id", "") or mapped.get("element_id", "") or "")
        fw = fw_by_id.get(fw_id, {})
        option_value = _extract_list_option_value(mapped, fw)
        name = option_value or str(
            mapped.get("element_name")
            or fw.get("name")
            or fw.get("text")
            or fw.get("tag")
            or ""
        ).strip()
        if not name:
            continue
        key = (fw_id, name.lower())
        if key in seen:
            continue
        seen.add(key)

        bbox = _extract_bbox_dict(mapped)
        if not _valid_bbox_dict(bbox) and fw:
            bbox = dict(fw.get("bbox", {}) or {})

        function_scope = "node-local"
        if keep_persistent_setting:
            function_scope = "node-local-persistent-setting"
        elif list_group_type == "value_option":
            function_scope = "node-local-value-option"
        elif list_group_type in {"repeated_detail_item", "data_item"}:
            function_scope = "node-local-list-item"

        functions.append({
            "function_scope": function_scope,
            "vlm_category": category,
            "setting_effect": setting_effect,
            "entry_kind": str(mapped.get("entry_kind") or "").strip(),
            "exploration_policy": str(mapped.get("exploration_policy") or "").strip(),
            "group_id": str(mapped.get("group_id") or "").strip(),
            "element_id": fw_id,
            "global_uid": fw.get("global_uid", ""),
            "name": name,
            "control_label": str(mapped.get("control_label") or "").strip(),
            "current_value": str(mapped.get("current_value") or "").strip(),
            "control_type": str(mapped.get("control_type") or "").strip(),
            "option_value": option_value,
            "list_group_type": list_group_type,
            "action": mapped.get("action", "CLICK"),
            "reason": mapped.get("reason", ""),
            "likely_new_page_score": mapped.get("likely_new_page_score", 0),
            "bbox": bbox if _valid_bbox_dict(bbox) else {},
            "mapped_framework_id": mapped.get("mapped_framework_id", ""),
            "match_mode": mapped.get("match_mode", ""),
        })
    return functions


def _extract_list_option_value(
    mapped: Dict[str, Any],
    framework_candidate: Dict[str, Any],
) -> str:
    for key in ("option_value", "element_name", "name", "text"):
        value = mapped.get(key)
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    for key in ("name", "text", "tag"):
        value = framework_candidate.get(key)
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return ""


def _is_modal_close_semantic(candidate: Dict[str, Any]) -> bool:
    name = " ".join(
        str(candidate.get(key, "") or "").strip().lower()
        for key in (
            "element_name", "name", "vlm_element_name",
            "mapped_framework_name", "text",
        )
        if candidate.get(key)
    )
    reason = str(candidate.get("reason", "") or "").strip().lower()
    text = re.sub(r"\s+", " ", f"{name} {reason}").strip()
    if not text:
        return False
    has_close_word = any(
        token in text
        for token in (
            "close", "cancel", "dismiss", "done", "back",
            "return", "exit dialog",
        )
    )
    has_modal_word = any(
        token in text
        for token in (
            "modal", "dialog", "popup", "pop-up", "preferences",
            "shortcuts", "overlay",
        )
    )
    return has_close_word and has_modal_word


def _is_collapse_or_dismiss_transition(
    state_change_type: str,
    semantic_description: str = "",
    node_decision_reason: str = "",
) -> bool:
    state_type = str(state_change_type or "").strip().lower()
    if state_type in {"collapse_or_dismiss", "collapse", "dismiss", "dismissed_overlay"}:
        return True
    text = " ".join(
        str(value or "").strip().lower()
        for value in (semantic_description, node_decision_reason)
        if value
    )
    if not text:
        return False
    has_dismiss = any(
        token in text
        for token in (
            "closed the menu",
            "closed its menu",
            "closed the dropdown",
            "collapsed the dropdown",
            "collapsed its submenu",
            "closed its dropdown",
            "dismissed the menu",
            "dismissed the dropdown",
        )
    )
    has_surface = any(token in text for token in ("menu", "dropdown", "submenu", "panel", "overlay"))
    return has_dismiss and has_surface


def _should_prioritize_child_state(state_change_type: str) -> bool:
    """Prefer exploring newly opened transient task surfaces immediately."""
    return str(state_change_type or "").strip().lower() in {
        "new_dialog",
        "new_overlay",
    }


def _looks_like_a11y_modal_close_control(item: Dict[str, Any]) -> bool:
    role = _normalize_identity(str(item.get("role") or item.get("tag") or ""))
    if role not in {
        "push button", "button", "toggle button", "menu item", "link",
    }:
        return False
    name = _normalize_identity(str(item.get("name") or item.get("text") or ""))
    if not name:
        return False
    dangerous = {
        "quit", "power", "restart", "reboot", "log out", "shutdown",
        "delete", "remove",
    }
    if any(token in name for token in dangerous):
        return False
    return name in {
        "close", "cancel", "dismiss", "done", "back", "go back",
    }


def _find_modal_close_a11y_control(
    modal_close_hint: Dict[str, Any],
    all_visible: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    candidates = [
        item for item in all_visible
        if isinstance(item, dict) and _looks_like_a11y_modal_close_control(item)
    ]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    hint_bbox = _extract_bbox_dict(modal_close_hint)
    if not _valid_bbox_dict(hint_bbox):
        return candidates[0]

    best = None
    best_dist = float("inf")
    for item in candidates:
        bbox = _a11y_control_bbox(item)
        if not _valid_bbox_dict(bbox):
            continue
        dist = _bbox_center_distance(hint_bbox, bbox)
        name = _normalize_identity(str(item.get("name") or item.get("text") or ""))
        if name == "close":
            dist *= 0.75
        if dist < best_dist:
            best = item
            best_dist = dist
    return best


def _a11y_control_bbox(item: Dict[str, Any]) -> Dict[str, int]:
    return {
        "x": int(item.get("x", 0) or 0),
        "y": int(item.get("y", 0) or 0),
        "w": int(item.get("w", 0) or 0),
        "h": int(item.get("h", 0) or 0),
    }


def _resolve_modal_close_navigation_control(
    nav_controls: Dict[str, Dict[str, Any]],
    mapped_candidates: List[Dict[str, Any]],
    all_visible: List[Dict[str, Any]],
) -> bool:
    close_control = nav_controls.get("close_modal", {})
    if not close_control.get("found"):
        return False
    if not _is_modal_close_semantic(close_control):
        return False

    best = _find_modal_close_a11y_control(close_control, all_visible)
    if not best:
        return False

    bbox = _a11y_control_bbox(best)
    if not _valid_bbox_dict(bbox):
        return False

    original_bbox = _extract_bbox_dict(close_control)
    close_control.update({
        "name": str(best.get("name") or best.get("text") or close_control.get("name") or ""),
        "bbox": bbox,
        "a11y_bbox": bbox,
        "vlm_bbox": original_bbox,
        "match_mode": "a11y_close_semantic",
        "mapped_framework_role": best.get("role", ""),
        "mapped_framework_tag": best.get("tag", ""),
        "mapped_framework_name": best.get("name", ""),
    })

    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        if not _is_modal_close_semantic(cand):
            continue
        if cand.get("mapped_framework_id"):
            continue
        cand["a11y_bbox"] = bbox
        cand["vlm_bbox"] = _extract_bbox_dict(cand)
        cand["match_mode"] = "a11y_close_semantic"
        cand["match_iou"] = 0.5
        cand["mapped_framework_role"] = best.get("role", "")
        cand["mapped_framework_tag"] = best.get("tag", "")
        cand["mapped_framework_name"] = best.get("name", "")
        cand["mapped_framework_text"] = best.get("text", "")
    return True


def _repair_cached_modal_close_navigation_control(
    nav_controls: Dict[str, Dict[str, Any]],
    vlm_discovered: List[Dict[str, Any]],
) -> bool:
    close_control = nav_controls.get("close_modal", {})
    if not close_control.get("found") or not _is_modal_close_semantic(close_control):
        return False
    for item in vlm_discovered:
        if not isinstance(item, dict) or not _is_modal_close_semantic(item):
            continue
        a11y_bbox = item.get("a11y_bbox", {})
        if not _valid_bbox_dict(a11y_bbox):
            continue
        close_control.update({
            "name": item.get("name") or close_control.get("name", ""),
            "bbox": dict(a11y_bbox),
            "a11y_bbox": dict(a11y_bbox),
            "vlm_bbox": item.get("vlm_bbox") or close_control.get("bbox", {}),
            "match_mode": (
                item.get("match_mode")
                if item.get("match_mode") and item.get("match_mode") != "none"
                else "cached_a11y_close_semantic"
            ),
            "mapped_framework_role": item.get("mapped_framework_role", ""),
            "mapped_framework_tag": item.get("mapped_framework_tag", ""),
            "mapped_framework_name": item.get("mapped_framework_name", ""),
        })
        return True
    return False


def _is_recovery_only_navigation_candidate(candidate: Dict[str, Any]) -> bool:
    """Return True for close/back controls used for recovery, not BFS."""
    name_text = " ".join(
        str(candidate.get(key, "") or "").strip().lower()
        for key in ("element_name", "name", "vlm_element_name")
        if candidate.get(key)
    )
    reason_text = " ".join(
        str(candidate.get(key, "") or "").strip().lower()
        for key in ("reason", "bbox_expansion_reason")
        if candidate.get(key)
    )
    text = re.sub(r"\s+", " ", f"{name_text} {reason_text}").strip()
    if not text:
        return False
    if _is_modal_close_semantic(candidate):
        return True

    recovery_phrases = (
        "close modal",
        "close dialog",
        "cancel dialog",
        "close preferences",
        "close shortcuts",
        "dismiss dialog",
        "dismiss modal",
        "dismisses the modal",
        "dismisses the open",
        "back to main",
        "back to the main",
        "back to all settings",
        "back to main settings",
        "return to main",
        "return to the main",
        "returning to the main",
        "return to all settings",
        "return to main settings",
        "go back",
        "navigate back",
        "navigate up",
        "previous page",
        "settings overview",
    )
    if any(phrase in text for phrase in recovery_phrases):
        return True

    compact_name = re.sub(r"[^a-z0-9]+", " ", name_text).strip()
    if compact_name in {
        "back",
        "go back",
        "return",
        "previous",
        "all settings",
        "main settings",
    }:
        return True
    if compact_name in {"home", "overview"} and any(
        token in reason_text
        for token in ("back", "return", "main", "settings", "previous", "overview")
    ):
        return True

    return False


def _normalize_navigation_controls(raw: Any) -> Dict[str, Dict[str, Any]]:
    controls: Dict[str, Dict[str, Any]] = {}
    if not isinstance(raw, dict):
        raw = {}
    for key in ("back", "home", "close_modal"):
        item = raw.get(key, {})
        if not isinstance(item, dict):
            item = {}
        bbox = _extract_bbox_dict(item)
        found = bool(item.get("found", False)) and _valid_bbox_dict(bbox)
        name = str(item.get("name", "") or "")
        reason = str(item.get("reason", "") or item.get("thoughts", "") or "")
        controls[key] = {
            "found": found,
            "name": name,
            "bbox": bbox if found else {"x": 0, "y": 0, "w": 0, "h": 0},
            "reason": reason,
        }
    return controls


def _save_unseen_annotated_screenshot(
    screenshot_bytes: Optional[bytes],
    candidates: List[Dict[str, Any]],
    out_path: str,
) -> str:
    if not screenshot_bytes:
        return ""
    try:
        from io import BytesIO
        from PIL import Image, ImageDraw

        img = Image.open(BytesIO(screenshot_bytes)).convert("RGB")
        draw = ImageDraw.Draw(img)
        for idx, cand in enumerate(candidates):
            box = cand.get("bbox", {})
            x = int(box.get("x", 0))
            y = int(box.get("y", 0))
            w = int(box.get("w", 0))
            h = int(box.get("h", 0))
            if w <= 0 or h <= 0:
                continue
            draw.rectangle([x, y, x + w, y + h], outline=(255, 0, 0), width=2)
            label = f"{idx + 1}:{cand.get('id', '')[:6]}"
            draw.text((x + 2, max(0, y - 14)), label, fill=(255, 0, 0))
        img.save(out_path)
        return out_path
    except Exception as e:
        logger.warning("Failed to save unseen annotated screenshot: %s", e)
        return ""


def _save_elements_annotated_screenshot(
    screenshot_bytes: Optional[bytes],
    elements: List[Dict[str, Any]],
    out_path: str,
    color: tuple = (255, 0, 0),
) -> str:
    if not screenshot_bytes:
        return ""
    try:
        from io import BytesIO
        from PIL import Image, ImageDraw

        img = Image.open(BytesIO(screenshot_bytes)).convert("RGB")
        draw = ImageDraw.Draw(img)
        for idx, elem in enumerate(elements):
            x = int(elem.get("screen_x", 0))
            y = int(elem.get("screen_y", 0))
            w = int(elem.get("width", 0))
            h = int(elem.get("height", 0))
            if w <= 0 or h <= 0:
                continue
            draw.rectangle([x, y, x + w, y + h], outline=color, width=2)
            label_name = elem.get("name") or elem.get("text") or elem.get("tag", "")
            label = f"{idx + 1}:{label_name}" if label_name else f"{idx + 1}"
            draw.text((x + 2, max(0, y - 14)), label, fill=color)
        img.save(out_path)
        return out_path
    except Exception as e:
        logger.warning("Failed to save elements annotated screenshot: %s", e)
        return ""


def _save_unseen_unvisited_annotations(
    obs: Dict[str, Any],
    state_id: str,
    node_artifact_dir: str,
    actionable_elements: List[Dict[str, Any]],
    unvisited_elements: List[Dict[str, Any]],
    memory: ExplorationMemory,
) -> None:
    screenshot = obs.get("screenshot")
    if not screenshot:
        return

    state_dir = os.path.join(node_artifact_dir, state_id)
    os.makedirs(state_dir, exist_ok=True)

    unseen_elements: List[Dict[str, Any]] = []
    for elem in actionable_elements:
        uid = str(elem.get("global_uid", ""))
        if not uid:
            unseen_elements.append(elem)
            continue
        if not memory.is_seen(uid):
            unseen_elements.append(elem)

    unseen_ids = {
        str(elem.get("id", "")) for elem in unseen_elements if elem.get("id", "")
    }
    unseen_uids = {
        str(elem.get("global_uid", ""))
        for elem in unseen_elements
        if elem.get("global_uid", "")
    }

    unvisited_only: List[Dict[str, Any]] = []
    for elem in unvisited_elements:
        elem_id = str(elem.get("id", ""))
        elem_uid = str(elem.get("global_uid", ""))
        if elem_id and elem_id in unseen_ids:
            continue
        if (not elem_id) and elem_uid and elem_uid in unseen_uids:
            continue
        unvisited_only.append(elem)

    unseen_path = os.path.join(state_dir, "unseen_buttons_annotated.png")
    unvisited_path = os.path.join(state_dir, "unvisited_buttons_annotated.png")

    _save_elements_annotated_screenshot(
        screenshot_bytes=screenshot,
        elements=unseen_elements,
        out_path=unseen_path,
        color=(255, 0, 0),
    )
    _save_elements_annotated_screenshot(
        screenshot_bytes=screenshot,
        elements=unvisited_only,
        out_path=unvisited_path,
        color=(255, 140, 0),
    )


def _append_transition_record(
    transition_log_path: str,
    src: str,
    dst: str,
    element_id: str,
    element_label: str,
    action: Any,
    semantic_description: str,
    action_index: int,
    unseen_similarity: Optional[Dict[str, Any]] = None,
    llm_framework_overlap: Optional[Dict[str, Any]] = None,
    before_screenshot_path: str = "",
    after_screenshot_path: str = "",
    semantic_deferred: bool = False,
    visual_self_change: bool = False,
    visual_change: Optional[Dict[str, Any]] = None,
    should_create_node: Optional[bool] = None,
    node_decision_reason: str = "",
    state_change_type: str = "",
    screenshot_usable: Optional[bool] = None,
    should_explore: Optional[bool] = None,
    visual_unusable_reason: str = "",
    visible_content_summary: str = "",
    semantic_repair: Optional[Dict[str, Any]] = None,
    visual_state_type: str = "",
    visual_parent_state_id: str = "",
    opening_action: Any = None,
    recovery_action: Optional[Dict[str, Any]] = None,
    search_probe: Optional[Dict[str, Any]] = None,
    additional_wait: Optional[Dict[str, Any]] = None,
) -> None:
    row = {
        "src": src,
        "dst": dst,
        "element_id": element_id,
        "element_label": element_label,
        "action": action,
        "semantic_description": semantic_description,
        "action_index": action_index,
        "unseen_similarity": unseen_similarity or {},
        "llm_framework_overlap": llm_framework_overlap or {},
        "before_screenshot_path": before_screenshot_path,
        "after_screenshot_path": after_screenshot_path,
        "semantic_deferred": semantic_deferred,
        "visual_self_change": visual_self_change,
        "visual_change": visual_change or {},
        "should_create_node": should_create_node,
        "node_decision_reason": node_decision_reason,
        "state_change_type": state_change_type,
        "screenshot_usable": screenshot_usable,
        "should_explore": should_explore,
        "visual_unusable_reason": visual_unusable_reason,
        "visible_content_summary": visible_content_summary,
        "semantic_repair": semantic_repair or {},
        "visual_state_type": visual_state_type,
        "visual_parent_state_id": visual_parent_state_id,
        "opening_action": _action_as_sequence(opening_action),
        "recovery_action": recovery_action or {},
        "search_probe": search_probe or {},
        "additional_wait": additional_wait or {},
    }
    with open(transition_log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _normalize_identity(value: str) -> str:
    if not value:
        return ""
    return " ".join([t for t in re.split(r"[^a-zA-Z0-9]+", value.lower()) if t])


def _element_signature(role: str, name: str) -> str:
    """Geometry-invariant element signature: role + normalized name.

    Unlike ``global_uid`` (which folds in a coordinate-derived zone), this
    signature is stable across window moves/resizes/maximize.  Used for
    same-page revisit matching and for rebinding cached VLM semantics to
    live elements when geometry changed.  Returns "" if there is no usable
    name (callers must skip empty signatures rather than collapse them).

    NOTE: we deliberately do NOT use ``_normalize_identity`` here.  That helper
    strips every non-alphanumeric character, which collapses symbol-only names
    (calculator keys like ``)`` ``(`` ``=`` ``x虏`` ``鈭哷` ``蟺``) to an empty
    string 鈥?precisely the elements this fix must cover.  Instead we only
    lowercase and collapse whitespace, preserving symbols as distinct.
    """
    role_n = " ".join(str(role or "").lower().split())
    name_n = " ".join(str(name or "").lower().split())
    if not name_n:
        return ""
    return f"{role_n}|{name_n}"


def _normalize_query_candidates(value: Any) -> List[str]:
    if isinstance(value, str):
        raw_items = [value]
    elif isinstance(value, list):
        raw_items = value
    else:
        raw_items = []
    queries: List[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = str(item or "").strip()
        if not text:
            continue
        # Keep probes short and single-line; they are UI inputs, not prompts.
        text = re.sub(r"[\r\n\t]+", " ", text).strip()
        if len(text) > 80:
            text = text[:80].strip()
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        queries.append(text)
        if len(queries) >= SEARCH_PROBE_MAX_CANDIDATES:
            break
    return queries


_VALID_INTERACTION_KINDS = {
    "click", "right_click", "double_click", "hover", "both",
}

# "no_op" is a distinct VLM signal meaning "this element is not interactive"
# (e.g. a static label such as an IP/MAC address that a coarse category like
# "navigation" wrongly swept in).  It is recognized but NOT a real action: the
# caller must route it to skip, never build a click from it.
_NO_OP_INTERACTION_KIND = "no_op"


def _normalize_interaction_kind(value: Any) -> str:
    """Normalize the VLM-provided interaction_kind to a known value.

    Recognizes the five real interaction kinds plus the "no_op" skip signal.
    Empty/unknown values default to "click" so behavior is unchanged unless the
    VLM explicitly flagged a non-click affordance or non-interactivity.
    """
    kind = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if kind in _VALID_INTERACTION_KINDS or kind == _NO_OP_INTERACTION_KIND:
        return kind
    return "click"


def _normalize_exploration_priority(value: Any, fallback: Any = 0.5) -> float:
    """Normalize a VLM-provided action-order priority to [0.0, 1.0]."""
    raw = value if value is not None and value != "" else fallback
    try:
        score = float(raw)
    except (TypeError, ValueError):
        score = 0.5
    if score > 1.0:
        score = score / 100.0 if score <= 100.0 else 1.0
    if score < 0.0:
        return 0.0
    if score > 1.0:
        return 1.0
    return score


def _summarize_llm_match_stats(candidates: Any) -> Dict[str, Any]:
    stats: Dict[str, Any] = {
        "total": 0,
        "by_match_mode": {},
        "by_category": {},
        "mapped_framework": 0,
        "unmapped": 0,
        "has_a11y_bbox": 0,
        "modal_close_semantic": 0,
    }
    if not isinstance(candidates, list):
        return stats

    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        stats["total"] += 1

        mode = str(cand.get("match_mode") or "missing")
        stats["by_match_mode"][mode] = stats["by_match_mode"].get(mode, 0) + 1

        category = str(cand.get("category") or cand.get("vlm_category") or "missing")
        stats["by_category"][category] = stats["by_category"].get(category, 0) + 1

        if cand.get("mapped_framework_id"):
            stats["mapped_framework"] += 1
        else:
            stats["unmapped"] += 1

        if _valid_bbox_dict(cand.get("a11y_bbox", {})):
            stats["has_a11y_bbox"] += 1

        if _is_modal_close_semantic(cand):
            stats["modal_close_semantic"] += 1

    return stats


def _candidate_quality_score(cand: Dict[str, Any]) -> float:
    name = _normalize_identity(str(cand.get("name", "")))
    role = _normalize_identity(str(cand.get("role", "")))
    tag = _normalize_identity(str(cand.get("tag", "")))
    box = _candidate_execution_bbox_for_dedupe(cand)
    w = max(0, int(box.get("w", 0)))
    h = max(0, int(box.get("h", 0)))
    area = w * h

    informative_name = 1.0 if name and name not in {"forward", "next", "icon"} else 0.0
    has_role = 1.0 if role else 0.0
    has_tag = 1.0 if tag else 0.0
    area_bonus = min(area / 50000.0, 1.0)
    return informative_name * 3.0 + has_role * 1.0 + has_tag * 0.5 + area_bonus


def _candidate_execution_bbox_for_dedupe(cand: Dict[str, Any]) -> Dict[str, Any]:
    """Return the actual click target bbox when a11y exposes child labels/icons."""
    ancestor = cand.get("actionable_ancestor_bbox", {})
    if _valid_bbox_dict(ancestor):
        return ancestor
    box = cand.get("bbox", {})
    return box if isinstance(box, dict) else {}


def _bbox_iou(a: Dict[str, Any], b: Dict[str, Any]) -> float:
    ax, ay, aw, ah = int(a.get("x", 0)), int(a.get("y", 0)), int(a.get("w", 0)), int(a.get("h", 0))
    bx, by, bw, bh = int(b.get("x", 0)), int(b.get("y", 0)), int(b.get("w", 0)), int(b.get("h", 0))
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ax2, ay2 = ax + aw, ay + ah
    bx2, by2 = bx + bw, by + bh

    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = aw * ah
    area_b = bw * bh
    union = area_a + area_b - inter
    return (inter / union) if union > 0 else 0.0


def _dedupe_framework_unseen_candidates(
    candidates: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    unique: List[Dict[str, Any]] = []
    duplicate_groups: Dict[str, Dict[str, Any]] = {}

    for cand in candidates:
        cand_id = str(cand.get("id", ""))
        cand_uid = str(cand.get("global_uid", ""))
        cand_name = _normalize_identity(cand.get("name", ""))
        cand_tag = _normalize_identity(cand.get("tag", ""))
        cand_key = f"{cand_name}|{cand_tag}"
        cand_bbox = _candidate_execution_bbox_for_dedupe(cand)

        duplicate_idx = -1
        duplicate_reason = ""
        for idx, keep in enumerate(unique):
            keep_uid = str(keep.get("global_uid", ""))
            keep_name = _normalize_identity(keep.get("name", ""))
            keep_tag = _normalize_identity(keep.get("tag", ""))
            keep_key = f"{keep_name}|{keep_tag}"

            if cand_uid and keep_uid and cand_uid == keep_uid:
                duplicate_idx = idx
                duplicate_reason = "global_uid"
                break

            iou = _bbox_iou(cand_bbox, _candidate_execution_bbox_for_dedupe(keep))
            if iou >= 0.7:
                duplicate_idx = idx
                duplicate_reason = "execution_bbox_iou"
                break

            if cand_key and cand_key == keep_key and iou >= 0.5:
                duplicate_idx = idx
                duplicate_reason = "name_tag_execution_bbox"
                break

        if duplicate_idx >= 0:
            keep = unique[duplicate_idx]
            keep_id = str(keep.get("id", ""))

            if _candidate_quality_score(cand) > _candidate_quality_score(keep):
                unique[duplicate_idx] = cand
                new_keep_id = cand_id
                old_keep_id = keep_id

                if new_keep_id not in duplicate_groups:
                    duplicate_groups[new_keep_id] = {
                        "kept_id": new_keep_id,
                        "reason": duplicate_reason,
                        "duplicates": [],
                    }
                duplicate_groups[new_keep_id]["duplicates"].append(old_keep_id)
                keep_id = new_keep_id

            if keep_id not in duplicate_groups:
                duplicate_groups[keep_id] = {
                    "kept_id": keep_id,
                    "reason": duplicate_reason,
                    "duplicates": [],
                }
            duplicate_groups[keep_id]["duplicates"].append(cand_id)
        else:
            unique.append(cand)

    return unique, list(duplicate_groups.values())


_DATA_GRID_ROLES = {
    "table-cell", "table cell", "cell", "grid-cell", "grid cell",
    "spreadsheet-cell", "spreadsheet cell",
}

_PASSIVE_DISPLAY_ROLES = {
    "static", "heading", "paragraph", "label", "document-web", "document-frame",
}


def _compress_framework_candidates_for_vlm(
    candidates: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Keep VLM candidate lists bounded for dense data grids.

    Spreadsheet/table cells can produce hundreds of homogeneous candidates.
    Sending every cell to the VLM makes the classification prompt slow and
    prone to truncation.  For obvious data-grid roles we keep a few
    representatives and record the rest as a compressed node-local group.
    """
    if len(candidates) < 30:
        return candidates, []

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for cand in candidates:
        role = _candidate_role_for_grouping(cand)
        groups.setdefault(role, []).append(cand)

    suppressed_ids: set[str] = set()
    compressed_groups: List[Dict[str, Any]] = []
    for role, items in groups.items():
        if not _should_compress_candidate_group(role, items):
            continue
        keep = _representative_candidates_for_group(items, keep_n=3)
        keep_ids = {str(item.get("id", "") or "") for item in keep}
        suppressed = [
            item for item in items
            if str(item.get("id", "") or "") not in keep_ids
        ]
        if not suppressed:
            continue
        suppressed_ids.update(
            str(item.get("id", "") or "") for item in suppressed if item.get("id")
        )
        compressed_groups.append(
            _candidate_group_summary(role, items, keep, suppressed)
        )

    if len(candidates) >= 60:
        for role, items in groups.items():
            if role not in _PASSIVE_DISPLAY_ROLES and role != "section":
                continue
            passive_items = [
                item for item in items
                if not item.get("is_input_field")
                and not _valid_bbox_dict(item.get("actionable_ancestor_bbox", {}))
            ]
            if len(passive_items) <= 4:
                continue
            keep = _representative_candidates_for_group(passive_items, keep_n=4)
            keep_ids = {str(item.get("id", "") or "") for item in keep}
            suppressed = [
                item for item in passive_items
                if str(item.get("id", "") or "") not in keep_ids
            ]
            if not suppressed:
                continue
            suppressed_ids.update(
                str(item.get("id", "") or "") for item in suppressed if item.get("id")
            )
            summary = _candidate_group_summary(role, passive_items, keep, suppressed)
            summary["group_type"] = "compressed_passive_display"
            summary["reason"] = (
                "passive display-only candidates without an actionable ancestor "
                "were compressed before VLM classification; representatives are "
                "classified, suppressed items are preserved as node-local display data"
            )
            compressed_groups.append(summary)

    if not suppressed_ids:
        return candidates, []

    compact = [
        cand for cand in candidates
        if str(cand.get("id", "") or "") not in suppressed_ids
    ]
    logger.info(
        "VLM candidate compression: %d -> %d candidates (%d compressed groups)",
        len(candidates),
        len(compact),
        len(compressed_groups),
    )
    return compact, compressed_groups


_VLM_CANDIDATE_LIMIT = 30


def _cap_framework_candidates_for_vlm(
    candidates: List[Dict[str, Any]],
    limit: int = _VLM_CANDIDATE_LIMIT,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Bound report-style VLM inputs without globally skipping omitted controls."""
    if len(candidates) <= limit:
        return candidates, []

    ranked = sorted(
        enumerate(candidates),
        key=lambda pair: (-_candidate_vlm_priority(pair[1]), pair[0]),
    )
    keep_indices = {idx for idx, _cand in ranked[:limit]}
    kept = [cand for idx, cand in enumerate(candidates) if idx in keep_indices]
    omitted = [cand for idx, cand in enumerate(candidates) if idx not in keep_indices]
    summary = _candidate_group_summary("vlm-capped", candidates, kept, omitted)
    summary["group_type"] = "capped_vlm_candidates"
    summary["suppressed_uids"] = []
    summary["reason"] = (
        "low-priority candidates were omitted from the report-style VLM prompt "
        "to avoid truncated JSON; they remain eligible for normal traversal and "
        "are not globally marked skipped"
    )
    logger.info(
        "VLM candidate cap: %d -> %d candidates (%d omitted without skip)",
        len(candidates),
        len(kept),
        len(omitted),
    )
    return kept, [summary]


def _candidate_vlm_priority(candidate: Dict[str, Any]) -> float:
    role = _candidate_role_for_grouping(candidate)
    tag = _normalize_identity(str(candidate.get("tag", "")))
    name = _normalize_identity(str(candidate.get("name", "")))
    priority = 0.0
    if candidate.get("is_input_field"):
        priority += 10.0
    if _valid_bbox_dict(candidate.get("actionable_ancestor_bbox", {})):
        priority += 6.0
    if role in {"push-button", "button", "page-tab", "tab", "check-box", "checkbox"}:
        priority += 5.0
    if role in {"combo-box", "menu-item", "menuitem", "radio-button", "switch"}:
        priority += 4.0
    if tag in {"push-button", "page-tab", "check-box"}:
        priority += 3.0
    if name:
        priority += 1.0
    if role in _PASSIVE_DISPLAY_ROLES or role == "section":
        priority -= 3.0
    return priority


def _candidate_role_for_grouping(candidate: Dict[str, Any]) -> str:
    return str(
        candidate.get("role")
        or candidate.get("tag")
        or ""
    ).strip().lower()


def _should_compress_candidate_group(
    role: str,
    items: List[Dict[str, Any]],
) -> bool:
    if len(items) < 20:
        return False
    names = [
        str(item.get("name") or item.get("text") or "").strip().lower()
        for item in items
    ]
    empty_ratio = sum(1 for name in names if not name) / max(len(names), 1)
    unique_names = {name for name in names if name}

    if role in _DATA_GRID_ROLES:
        return True
    if len(items) >= 50 and empty_ratio >= 0.8:
        return True
    if len(items) >= 50 and len(unique_names) <= max(2, len(items) // 20):
        return True
    return False


def _representative_candidates_for_group(
    items: List[Dict[str, Any]],
    keep_n: int = 3,
) -> List[Dict[str, Any]]:
    with_names = [
        item for item in items
        if str(item.get("name") or item.get("text") or "").strip()
    ]
    sample_source = with_names if with_names else items
    sample: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in sample_source:
        name = _normalize_identity(str(item.get("name") or item.get("text") or ""))
        if name and name in seen_names:
            continue
        sample.append(item)
        if name:
            seen_names.add(name)
        if len(sample) >= keep_n:
            break
    if len(sample) < keep_n:
        for item in items:
            if item in sample:
                continue
            sample.append(item)
            if len(sample) >= keep_n:
                break
    return sample


def _candidate_group_summary(
    role: str,
    items: List[Dict[str, Any]],
    kept: List[Dict[str, Any]],
    suppressed: List[Dict[str, Any]],
) -> Dict[str, Any]:
    names = [
        str(item.get("name") or item.get("text") or "").strip()
        for item in items
        if str(item.get("name") or item.get("text") or "").strip()
    ]
    sample_names = []
    for name in names:
        if name not in sample_names:
            sample_names.append(name)
        if len(sample_names) >= 8:
            break
    return {
        "group_type": "compressed_data_grid",
        "role": role,
        "count": len(items),
        "kept_ids": [item.get("id", "") for item in kept],
        "suppressed_ids": [item.get("id", "") for item in suppressed],
        "suppressed_uids": [
            item.get("global_uid", "") for item in suppressed
            if item.get("global_uid")
        ],
        "sample_names": sample_names,
        "bbox": _bbox_union([_extract_bbox_dict(item) for item in items]),
        "reason": (
            "dense homogeneous table/grid candidates were compressed before "
            "VLM classification; representatives are classified, suppressed "
            "items are preserved as group-level node-local data"
        ),
    }


def _compressed_groups_node_local_functions(
    compressed_groups: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    functions: List[Dict[str, Any]] = []
    for idx, group in enumerate(compressed_groups):
        count = int(group.get("count", 0) or 0)
        role = str(group.get("role", "") or "items")
        sample = ", ".join(group.get("sample_names", [])[:4])
        name = f"Compressed {role} data group ({count} items)"
        if sample:
            name = f"{name}: {sample}"
        functions.append({
            "function_scope": "node-local-group",
            "vlm_category": "display",
            "element_id": f"compressed_group_{idx}",
            "global_uid": "",
            "name": name,
            "action": "NONE",
            "reason": group.get("reason", ""),
            "likely_new_page_score": 0,
            "bbox": group.get("bbox", {}),
            "mapped_framework_id": "",
            "match_mode": "compressed_data_grid",
            "count": count,
            "kept_ids": group.get("kept_ids", []),
            "suppressed_ids": group.get("suppressed_ids", []),
        })
    return functions


def _bbox_union(boxes: List[Dict[str, int]]) -> Dict[str, int]:
    valid = [box for box in boxes if _valid_bbox_dict(box)]
    if not valid:
        return {}
    x1 = min(box["x"] for box in valid)
    y1 = min(box["y"] for box in valid)
    x2 = max(box["x"] + box["w"] for box in valid)
    y2 = max(box["y"] + box["h"] for box in valid)
    return {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}


def _extract_bbox_dict(obj: Dict[str, Any]) -> Dict[str, int]:
    bbox = obj.get("bbox", {}) if isinstance(obj.get("bbox", {}), dict) else {}

    x = bbox.get("x", obj.get("x", 0))
    y = bbox.get("y", obj.get("y", 0))
    w = bbox.get("w", obj.get("w", 0))
    h = bbox.get("h", obj.get("h", 0))

    return {
        "x": int(x or 0),
        "y": int(y or 0),
        "w": int(w or 0),
        "h": int(h or 0),
    }


_A11Y_RAW_HINT_CONTAINER_TAGS = {
    "application", "frame", "panel", "filler", "viewport", "scroll-pane",
    "split-pane", "layered-pane", "title-bar",
}
_A11Y_RAW_HINT_ROLE_SUFFIXES = {
    "button", "tab", "menu item", "menu", "toggle", "switch", "checkbox",
    "check box", "radio", "radio button", "link", "entry", "field",
    "text field", "combo box", "combobox", "dropdown", "drop down",
    "selector", "row", "item", "option",
}
_A11Y_RAW_HINT_WINDOW_CHROME_NAMES = {
    "close", "minimize", "maximize", "restore", "window menu",
}


def _strip_visual_role_suffix(value: str) -> str:
    normalized = _normalize_identity(value)
    if not normalized:
        return ""
    for suffix in sorted(_A11Y_RAW_HINT_ROLE_SUFFIXES, key=len, reverse=True):
        suffix_norm = _normalize_identity(suffix)
        if normalized == suffix_norm:
            return ""
        marker = f" {suffix_norm}"
        if normalized.endswith(marker):
            return normalized[: -len(marker)].strip()
    return normalized


def _a11y_node_text_for_hint(node: ET.Element) -> str:
    name = str(node.get("name") or "").strip()
    if name:
        return name
    text = str(node.text or "").strip()
    if text:
        return text
    return _first_descendant_text_value(node)


def _a11y_node_interactive_for_hint(node: ET.Element) -> bool:
    if not _a11y_state_true(node, "visible") or not _a11y_state_true(node, "showing"):
        return False
    if not _valid_bbox_dict(_a11y_node_bbox(node)):
        return False
    tag = _a11y_local_tag(node)
    if tag in _A11Y_RAW_HINT_CONTAINER_TAGS:
        return False
    if any(
        _a11y_state_true(node, key)
        for key in (
            "enabled", "focusable", "selectable", "selected", "expandable",
            "checkable", "checked", "editable", "sensitive",
        )
    ):
        return True
    return tag in {
        "push-button", "toggle-button", "check-box", "radio-button",
        "page-tab", "tab", "menu-item", "combo-box", "entry", "searchbox",
        "textbox", "link", "list-item", "row", "table-cell",
    }


def _find_app_a11y_node_for_hint(
    root: ET.Element,
    app_name: str,
) -> Optional[ET.Element]:
    app_names = _build_app_name_candidates(app_name)
    for node in root.iter():
        if _a11y_local_tag(node) != "application":
            continue
        name = _normalize_app_name(node.get("name", ""))
        if _matches_candidate(name, app_names):
            return node
    return None


def _raw_a11y_hint_surfaces(
    root: ET.Element,
    app_name: str,
) -> List[ET.Element]:
    surfaces: List[ET.Element] = []
    seen: set[int] = set()

    def _add(node: Optional[ET.Element]) -> None:
        if node is None or id(node) in seen:
            return
        seen.add(id(node))
        surfaces.append(node)

    active = _find_active_a11y_surface(root, app_name)
    _add(active)

    app_node = _find_app_a11y_node_for_hint(root, app_name)
    if app_node is None:
        return surfaces
    for node in app_node.iter():
        tag = _a11y_local_tag(node)
        if tag not in {"frame", "dialog", "alert", "menu", "popover", "popup-menu"}:
            continue
        if not _a11y_state_true(node, "visible") or not _a11y_state_true(node, "showing"):
            continue
        if _a11y_state_true(node, "modal") or tag in {"dialog", "alert", "menu", "popover", "popup-menu"}:
            _add(node)

    if not surfaces:
        _add(app_node)
    return surfaces


def _raw_hint_role_matches(unmatched_name: str, raw_tag: str) -> bool:
    name_norm = _normalize_identity(unmatched_name)
    tag_norm = _normalize_identity(raw_tag)
    if not name_norm or not tag_norm:
        return False
    if "tab" in name_norm.split() and tag_norm in {"tab", "page tab"}:
        return True
    if "button" in name_norm.split() and "button" in tag_norm:
        return True
    if "menu" in name_norm.split() and "menu" in tag_norm:
        return True
    if any(tok in name_norm.split() for tok in ("dropdown", "selector")) and (
        "combo" in tag_norm or "list" in tag_norm
    ):
        return True
    return False


def _score_raw_a11y_hint(
    unmatched_name: str,
    unmatched_bbox: Dict[str, int],
    raw_name: str,
    raw_tag: str,
    raw_bbox: Dict[str, int],
) -> tuple[float, List[str]]:
    reasons: List[str] = []
    score = 0.0

    unmatched_norm = _normalize_identity(unmatched_name)
    unmatched_core = _strip_visual_role_suffix(unmatched_name)
    raw_norm = _normalize_identity(raw_name)
    raw_core = _strip_visual_role_suffix(raw_name)

    if unmatched_norm and raw_norm and unmatched_norm == raw_norm:
        score += 5.0
        reasons.append("name_exact")
    elif unmatched_core and raw_core and unmatched_core == raw_core:
        score += 4.5
        reasons.append("name_exact_without_role_suffix")
    elif unmatched_core and raw_core and (
        unmatched_core in raw_core or raw_core in unmatched_core
    ):
        score += 2.0
        reasons.append("name_partial")

    if _raw_hint_role_matches(unmatched_name, raw_tag):
        score += 1.0
        reasons.append("role_suffix_matches_tag")

    if _valid_bbox_dict(unmatched_bbox) and _valid_bbox_dict(raw_bbox):
        iou = _bbox_iou(unmatched_bbox, raw_bbox)
        dist = _bbox_center_distance(unmatched_bbox, raw_bbox)
        if iou >= 0.35:
            score += 2.0
            reasons.append(f"bbox_iou={iou:.2f}")
        elif dist <= 40.0:
            score += 1.2
            reasons.append(f"bbox_center_distance={dist:.1f}")
        elif dist <= 120.0:
            score += 0.4
            reasons.append(f"bbox_center_distance={dist:.1f}")

    return score, reasons


def _build_unmatched_raw_a11y_match_hints(
    unmatched_visual_candidates: List[Dict[str, Any]],
    a11y_xml: str,
    app_name: str,
) -> List[Dict[str, Any]]:
    """Diagnose VLM-only visual candidates that likely exist in raw A11y.

    These hints are deliberately non-executable.  They help catch cases where
    framework filtering dropped an element that A11y did expose, without
    trusting VLM-generated names or boxes as BFS click targets.
    """
    if not unmatched_visual_candidates or not a11y_xml:
        return []
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []
    surfaces = _raw_a11y_hint_surfaces(root, app_name)
    if not surfaces:
        return []

    raw_nodes: List[Dict[str, Any]] = []
    seen_raw_nodes: set[int] = set()
    for surface in surfaces:
        for node in surface.iter():
            if id(node) in seen_raw_nodes:
                continue
            seen_raw_nodes.add(id(node))
            if not _a11y_node_interactive_for_hint(node):
                continue
            tag = _a11y_local_tag(node)
            text = _a11y_node_text_for_hint(node)
            if not text:
                continue
            bbox = _a11y_node_bbox(node)
            raw_nodes.append({
                "tag": tag,
                "name": str(node.get("name") or "").strip(),
                "text": str(node.text or "").strip(),
                "label": text,
                "bbox": bbox,
                "selected": _a11y_state_true(node, "selected"),
                "checked": _a11y_state_true(node, "checked"),
                "enabled": _a11y_state_true(node, "enabled"),
                "focusable": _a11y_state_true(node, "focusable"),
                "selectable": _a11y_state_true(node, "selectable"),
            })

    hints: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in unmatched_visual_candidates:
        if not isinstance(item, dict):
            continue
        unmatched_name = str(
            item.get("element_name")
            or item.get("name")
            or item.get("label")
            or ""
        ).strip()
        if not unmatched_name:
            continue
        unmatched_bbox = _extract_bbox_dict(item)
        scored: List[Dict[str, Any]] = []
        for raw in raw_nodes:
            raw_name = str(raw.get("label") or raw.get("name") or raw.get("text") or "")
            raw_bbox = raw.get("bbox", {})
            score, reasons = _score_raw_a11y_hint(
                unmatched_name,
                unmatched_bbox,
                raw_name,
                str(raw.get("tag") or ""),
                raw_bbox,
            )
            if score < 4.0:
                continue
            raw_name_norm = _normalize_identity(raw_name)
            raw_tag = str(raw.get("tag") or "")
            risk_flags: List[str] = []
            if raw_name_norm in _A11Y_RAW_HINT_WINDOW_CHROME_NAMES:
                risk_flags.append("window_chrome_name")
            if _valid_bbox_dict(unmatched_bbox) and _valid_bbox_dict(raw_bbox):
                dist = _bbox_center_distance(unmatched_bbox, raw_bbox)
                if dist > 180.0 and "name_exact" not in reasons:
                    risk_flags.append("large_bbox_distance")
            confidence = (
                "strong"
                if score >= 5.0 and "window_chrome_name" not in risk_flags
                else "weak"
            )
            scored.append({
                "score": round(score, 3),
                "confidence": confidence,
                "reason": ",".join(reasons),
                "risk_flags": risk_flags,
                "raw_a11y": {
                    "tag": raw_tag,
                    "name": raw.get("name", ""),
                    "text": raw.get("text", ""),
                    "bbox": raw_bbox,
                    "selected": raw.get("selected", False),
                    "checked": raw.get("checked", False),
                    "enabled": raw.get("enabled", False),
                    "focusable": raw.get("focusable", False),
                    "selectable": raw.get("selectable", False),
                },
            })
        scored.sort(key=lambda row: row.get("score", 0), reverse=True)
        for match in scored[:3]:
            raw = match.get("raw_a11y", {})
            key = (
                _normalize_identity(unmatched_name),
                str(raw.get("tag") or ""),
                _normalize_identity(str(raw.get("name") or raw.get("text") or "")),
            )
            if key in seen:
                continue
            seen.add(key)
            hints.append({
                "unmatched_name": unmatched_name,
                "unmatched_bbox": unmatched_bbox if _valid_bbox_dict(unmatched_bbox) else {},
                "unmatched_category": item.get("category", ""),
                "unmatched_reason": item.get("reason", ""),
                "score": match.get("score", 0),
                "confidence": match.get("confidence", "weak"),
                "match_reason": match.get("reason", ""),
                "risk_flags": match.get("risk_flags", []),
                "raw_a11y": raw,
                "would_inject": False,
                "diagnostic_only": True,
            })
    return hints


def _extract_static_unmatched_chooser_node_local_functions(
    unmatched_visual_candidates: List[Dict[str, Any]],
    a11y_xml: str,
    app_name: str,
) -> List[Dict[str, Any]]:
    """Save missed visible dropdowns as node-local data when a11y has options.

    GTK sometimes exposes closed preference dropdowns as anonymous rows, while
    their option list-boxes are already present in the same modal a11y subtree.
    In that case we can record the option values without probing/clicking.
    """
    labels = [
        item for item in unmatched_visual_candidates
        if isinstance(item, dict) and _looks_like_unmatched_value_chooser(item)
    ]
    if not labels:
        return []
    listboxes = (
        _extract_visible_a11y_listbox_options(a11y_xml, app_name)
        if a11y_xml
        else []
    )

    labels = sorted(
        labels,
        key=lambda item: (
            _extract_bbox_dict(item).get("y", 0),
            _extract_bbox_dict(item).get("x", 0),
        ),
    )
    functions: List[Dict[str, Any]] = []
    used_listboxes: set[int] = set()
    for index, item in enumerate(labels):
        item_bbox = _extract_bbox_dict(item)
        label = _unmatched_visual_control_label(item) or f"dropdown_{index + 1}"
        current_value = str(item.get("current_value") or "").strip()
        options_info = None
        options: List[str] = []
        if listboxes:
            options_info = _match_listbox_options_to_control(
                item_bbox,
                listboxes,
                used_listboxes,
                control_label=label,
                current_value=current_value,
            )
            if options_info:
                used_listboxes.add(int(options_info.get("index", -1)))
                options = options_info.get("options", []) or []
        functions.append({
            "id": f"static_chooser_{index}",
            "name": label,
            "text": current_value,
            "role": "selector-row",
            "tag": "list-box",
            "bbox": _extract_bbox_dict(item),
            "category": "display",
            "function_scope": "node-local-visible-setting",
            "list_group_type": "value_option_group",
            "option_value": current_value,
            "options": options,
            "option_values": options,
            "option_count": len(options),
            "control_label": label,
            "current_value": current_value,
            "control_type": str(item.get("control_type") or "dropdown"),
            "executable": False,
            "source": (
                "a11y_listbox_options+vlm_unmatched_visual"
                if options
                else "vlm_unmatched_visual"
            ),
            "reason": (
                "Visible chooser row was missing from framework candidates, "
                + (
                    "but its option values were present in the current a11y tree."
                    if options
                    else "so it is preserved as non-executable value-control metadata."
                )
            ),
        })
    return functions


def _extract_a11y_combo_value_control_functions(
    a11y_xml: str,
    app_name: str,
) -> List[Dict[str, Any]]:
    """Record closed combo-box values when A11y already exposes menu items."""
    if not a11y_xml:
        return []
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []
    subtree = _find_active_a11y_surface(root, app_name)
    if subtree is None:
        return []

    parent_map = {
        child: parent
        for parent in subtree.iter()
        for child in list(parent)
    }
    rows: List[Dict[str, Any]] = []
    for combo in subtree.iter("combo-box"):
        if not _a11y_state_true(combo, "visible") or not _a11y_state_true(combo, "showing"):
            continue
        values = _dedupe_text_keep_order(
            _first_descendant_text_value(item)
            for item in combo.iter("menu-item")
        )
        current_value = str(combo.get("name") or combo.text or "").strip()
        if not values and not current_value:
            continue
        label, section = _a11y_combo_label_and_section(combo, parent_map)
        if not label:
            label = current_value or f"combo_box_{len(rows) + 1}"
        rows.append({
            "combo": combo,
            "label": label,
            "section": section,
            "current_value": current_value,
            "values": values,
        })

    label_counts: Dict[str, int] = {}
    for row in rows:
        key = _normalize_identity(str(row.get("label") or ""))
        label_counts[key] = label_counts.get(key, 0) + 1

    functions: List[Dict[str, Any]] = []
    for index, row in enumerate(rows):
        label = str(row.get("label") or "").strip()
        section = str(row.get("section") or "").strip()
        label_key = _normalize_identity(label)
        if section and (
            label_counts.get(label_key, 0) > 1
            or label_key in {"image", "adjustment", "style", "mode", "type", "format"}
        ):
            label = f"{section} {label}"
        values = row.get("values", []) or []
        current_value = str(row.get("current_value") or "").strip()
        combo = row["combo"]
        functions.append({
            "id": f"a11y_combo_{index}",
            "name": label,
            "text": current_value,
            "role": "combo-box",
            "tag": "combo-box",
            "bbox": _a11y_node_bbox(combo),
            "category": "display",
            "function_scope": "node-local-visible-setting",
            "list_group_type": "value_option_group",
            "option_value": current_value,
            "options": values,
            "option_values": values,
            "option_count": len(values),
            "control_label": label,
            "current_value": current_value,
            "control_type": "combo-box",
            "executable": False,
            "source": "a11y_combo_children",
            "reason": (
                "A visible combo-box exposes its selectable menu-item values "
                "in the current a11y tree, so the values are preserved as "
                "node-local metadata without BFS expansion."
            ),
        })
    return functions


def _a11y_combo_label_and_section(
    combo: ET.Element,
    parent_map: Dict[ET.Element, ET.Element],
) -> tuple[str, str]:
    label = _a11y_preceding_sibling_label(combo, parent_map)
    row = _a11y_ancestor(combo, parent_map, "list-item")
    if not label and row is not None:
        label = _a11y_first_label_outside(row, excluded=combo)

    section = ""
    if row is not None:
        listbox = _a11y_ancestor(row, parent_map, "list-box")
        if listbox is not None:
            for child in list(listbox):
                if child is row:
                    break
                if _a11y_local_tag(child) != "list-item":
                    continue
                if any(_a11y_local_tag(desc) == "combo-box" for desc in child.iter()):
                    continue
                section_label = _a11y_first_label_outside(child, excluded=None)
                if section_label:
                    section = section_label
    return label, section


def _a11y_preceding_sibling_label(
    node: ET.Element,
    parent_map: Dict[ET.Element, ET.Element],
) -> str:
    parent = parent_map.get(node)
    if parent is None:
        return ""
    label = ""
    for child in list(parent):
        if child is node:
            break
        if _a11y_local_tag(child) == "label":
            child_label = _first_descendant_text_value(child)
            if child_label:
                label = child_label
    return label


def _a11y_ancestor(
    node: ET.Element,
    parent_map: Dict[ET.Element, ET.Element],
    tag: str,
) -> Optional[ET.Element]:
    cur = parent_map.get(node)
    while cur is not None:
        if _a11y_local_tag(cur) == tag:
            return cur
        cur = parent_map.get(cur)
    return None


def _a11y_first_label_outside(
    node: ET.Element,
    excluded: Optional[ET.Element],
) -> str:
    excluded_nodes = set(excluded.iter()) if excluded is not None else set()
    for child in node.iter():
        if child in excluded_nodes:
            continue
        if _a11y_local_tag(child) != "label":
            continue
        label = _first_descendant_text_value(child)
        if label:
            return label
    return ""


def _a11y_local_tag(node: ET.Element) -> str:
    return str(node.tag).rsplit("}", 1)[-1]


def _match_listbox_options_to_control(
    control_bbox: Dict[str, int],
    listboxes: List[Dict[str, Any]],
    used_indices: set[int],
    control_label: str = "",
    current_value: str = "",
) -> Optional[Dict[str, Any]]:
    """Bind option list-boxes to the visual control they belong to.

    Do not pair by order alone: Settings sidebars and other page lists often
    appear before the actual dropdown/options list in a11y, which pollutes
    value constraints with unrelated page names.
    """
    if not _valid_bbox_dict(control_bbox):
        return None
    cx1 = int(control_bbox.get("x", 0) or 0)
    cy1 = int(control_bbox.get("y", 0) or 0)
    cx2 = cx1 + int(control_bbox.get("w", 0) or 0)
    cy2 = cy1 + int(control_bbox.get("h", 0) or 0)
    best: Optional[Dict[str, Any]] = None
    best_score = -1.0
    for info in listboxes:
        idx = int(info.get("index", -1))
        if idx in used_indices:
            continue
        bbox = info.get("bbox", {})
        if not _valid_bbox_dict(bbox):
            continue
        options = [str(v).strip() for v in info.get("options", []) or [] if str(v).strip()]
        option_norms = {_normalize_identity(v) for v in options}
        control_tokens = _normalize_identity(control_label)
        current_tokens = _normalize_identity(current_value)
        # If the visual control carries label/value text, prefer option
        # lists that actually contain that text.  This rejects broad sidebars
        # whose geometry overlaps the content area but whose entries are
        # unrelated descriptions.
        text_match = bool(
            (control_tokens and control_tokens in option_norms)
            or (current_tokens and current_tokens in option_norms)
        )
        if not text_match:
            avg_len = (
                sum(len(v) for v in options) / len(options)
                if options else 0.0
            )
            if len(options) > 12 or avg_len > 35:
                continue
        lx1 = int(bbox.get("x", 0) or 0)
        ly1 = int(bbox.get("y", 0) or 0)
        lx2 = lx1 + int(bbox.get("w", 0) or 0)
        ly2 = ly1 + int(bbox.get("h", 0) or 0)
        x_overlap = max(0, min(cx2, lx2) - max(cx1, lx1))
        x_overlap_ratio = x_overlap / max(1, min(cx2 - cx1, lx2 - lx1))
        min_x_overlap = 0.15 if text_match else 0.30
        if x_overlap_ratio < min_x_overlap:
            continue
        y_gap = 0
        if ly1 > cy2:
            y_gap = ly1 - cy2
        elif cy1 > ly2:
            y_gap = cy1 - ly2
        if y_gap > 260:
            continue
        vertical_overlap = max(0, min(cy2, ly2) - max(cy1, ly1))
        score = x_overlap_ratio * 10.0 + (1.0 if vertical_overlap else 0.0) - (y_gap / 260.0)
        if score > best_score:
            best = info
            best_score = score
    return best


def _normalize_setting_controls_from_node_local_functions(
    node_local_functions: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Normalize node-local value controls into a stable node schema."""
    controls: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    value_option_groups: Dict[str, Dict[str, Any]] = {}

    for idx, fn in enumerate(node_local_functions or []):
        if not isinstance(fn, dict):
            continue
        list_group_type = str(fn.get("list_group_type") or "").strip().lower()
        option_value = str(fn.get("option_value") or "").strip()
        if list_group_type == "value_option" and option_value:
            label = str(
                fn.get("control_label")
                or fn.get("parent_control_label")
                or fn.get("group_label")
                or "visible value options"
            ).strip()
            group_key = _normalize_identity(label) or "visible_value_options"
            group = value_option_groups.setdefault(
                group_key,
                {
                    "label": label,
                    "values": [],
                    "bboxes": [],
                    "function_ids": [],
                    "setting_effects": set(),
                    "sources": set(),
                },
            )
            group["values"].append(option_value)
            bbox = fn.get("bbox") or fn.get("a11y_bbox") or fn.get("vlm_bbox") or {}
            if _valid_bbox_dict(bbox):
                group["bboxes"].append(bbox)
            fn_id = str(fn.get("id") or fn.get("element_id") or "")
            if fn_id:
                group["function_ids"].append(fn_id)
            setting_effect = str(fn.get("setting_effect") or "").strip()
            if setting_effect:
                group["setting_effects"].add(setting_effect)
            source = str(fn.get("source") or fn.get("match_mode") or "node_local_value_option")
            if source:
                group["sources"].add(source)

        values = _dedupe_text_keep_order(
            str(v).strip()
            for v in (
                fn.get("option_values")
                or fn.get("options")
                or fn.get("values")
                or []
            )
        )
        if _looks_like_sidebar_value_pollution(values):
            continue
        current_value = str(
            fn.get("current_value")
            or fn.get("option_value")
            or fn.get("text")
            or ""
        ).strip()
        control_type = str(
            fn.get("control_type")
            or fn.get("role")
            or fn.get("tag")
            or ""
        ).strip()
        label = str(
            fn.get("control_label")
            or fn.get("name")
            or fn.get("element_name")
            or fn.get("id")
            or f"control_{idx + 1}"
        ).strip()
        looks_like_value_control = bool(values) or control_type.lower() in {
            "dropdown",
            "drop-down",
            "combo",
            "combo-box",
            "combobox",
            "selector",
            "selector-row",
            "list-box",
            "radio-button",
            "check-box",
            "toggle-button",
        }
        if not looks_like_value_control:
            continue
        key = (
            _normalize_identity(label),
            current_value.lower(),
            "|".join(v.lower() for v in values),
        )
        if key in seen:
            continue
        seen.add(key)
        bbox = (
            fn.get("bbox")
            or fn.get("a11y_bbox")
            or fn.get("vlm_bbox")
            or {}
        )
        if not _valid_bbox_dict(bbox):
            bbox = {}
        controls.append({
            "control_id": str(
                fn.get("global_uid")
                or fn.get("element_id")
                or fn.get("id")
                or f"control_{idx + 1}"
            ),
            "label": label,
            "control_type": control_type or "other",
            "current_value": current_value,
            "values": values,
            "value_count": len(values),
            "source": str(fn.get("source") or fn.get("match_mode") or "node_local_function"),
            "bbox": bbox,
            "executable": bool(fn.get("executable", False)),
            "node_local_function_id": str(fn.get("id") or fn.get("element_id") or ""),
        })
    rich_value_controls: Dict[str, set[str]] = {}
    for control in controls:
        label_key = _normalize_identity(str(control.get("label") or ""))
        if not label_key:
            continue
        values = {
            str(v).strip().lower()
            for v in control.get("values", []) or []
            if str(v).strip()
        }
        if values:
            rich_value_controls.setdefault(label_key, set()).update(values)

    emitted_group_index = 0
    for group in value_option_groups.values():
        values = _dedupe_text_keep_order(group.get("values", []))
        if not values or _looks_like_sidebar_value_pollution(values):
            continue
        label_key = _normalize_identity(str(group.get("label") or ""))
        value_keys = {str(v).strip().lower() for v in values if str(v).strip()}
        if value_keys and value_keys.issubset(rich_value_controls.get(label_key, set())):
            continue
        emitted_group_index += 1
        effects = sorted(str(v) for v in group.get("setting_effects", set()) if str(v))
        persistent = "persistent_setting" in {v.lower() for v in effects}
        controls.append({
            "control_id": f"value_option_group_{emitted_group_index}",
            "label": group.get("label") or "visible value options",
            "control_type": "value-option-group",
            "current_value": "",
            "values": values,
            "value_count": len(values),
            "source": "+".join(sorted(group.get("sources", set()))) or "node_local_value_option",
            "bbox": _bbox_union(group.get("bboxes", [])),
            "executable": False,
            "node_local_function_ids": group.get("function_ids", []),
            "setting_effect": "persistent_setting" if persistent else (effects[0] if effects else "none"),
            "safe_to_select_values": not persistent,
        })
    return controls


def _looks_like_sidebar_value_pollution(values: List[str]) -> bool:
    if len(values) <= 12:
        return False
    avg_len = sum(len(str(v)) for v in values) / max(1, len(values))
    if avg_len <= 35:
        return False
    sidebar_terms = {
        "network",
        "bluetooth",
        "background",
        "appearance",
        "privacy",
        "sound",
        "power",
        "keyboard",
        "printers",
        "users",
    }
    joined = " ".join(str(v).lower() for v in values)
    hits = sum(1 for term in sidebar_terms if term in joined)
    return hits >= 4


def _extract_visible_a11y_listbox_options(
    a11y_xml: str,
    app_name: str,
) -> List[Dict[str, Any]]:
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []
    subtree = _find_active_a11y_surface(root, app_name)
    if subtree is None:
        return []
    groups: List[Dict[str, Any]] = []
    for idx, listbox in enumerate(subtree.iter("list-box")):
        options = _dedupe_text_keep_order(
            _first_descendant_text_value(item)
            for item in listbox.iter("list-item")
        )
        if options:
            groups.append({
                "index": idx,
                "options": options,
                "option_count": len(options),
                "bbox": _a11y_node_bbox(listbox),
            })
    return groups


def _a11y_node_bbox(node: ET.Element) -> Dict[str, int]:
    comp_ns = "https://accessibility.ubuntu.example.org/ns/component"

    def _parse_pair(raw: str) -> tuple[int, int]:
        try:
            vals = re.findall(r"-?\d+", raw or "")
            if len(vals) >= 2:
                return int(vals[0]), int(vals[1])
        except Exception:
            pass
        return -1, -1

    x, y = _parse_pair(node.get(f"{{{comp_ns}}}screencoord", ""))
    w, h = _parse_pair(node.get(f"{{{comp_ns}}}size", ""))
    bbox = {"x": x, "y": y, "w": w, "h": h}
    return bbox if _valid_bbox_dict(bbox) else {}


def _find_active_a11y_surface(root: ET.Element, app_name: str) -> Optional[ET.Element]:
    app_names = _build_app_name_candidates(app_name)
    app_node: Optional[ET.Element] = None
    for node in root.iter():
        if node.tag != "application":
            continue
        name = _normalize_app_name(node.get("name", ""))
        if _matches_candidate(name, app_names):
            app_node = node
            break
    if app_node is None:
        return None

    active_modal = [
        node for node in app_node.iter("frame")
        if _a11y_state_true(node, "active") and _a11y_state_true(node, "modal")
    ]
    if active_modal:
        return active_modal[0]
    active_frames = [
        node for node in app_node.iter("frame")
        if _a11y_state_true(node, "active")
    ]
    if active_frames:
        return active_frames[0]
    frames = [node for node in app_node.iter("frame")]
    return frames[0] if frames else app_node


def _a11y_state_true(node: ET.Element, key: str) -> bool:
    return node.get(
        f"{{https://accessibility.ubuntu.example.org/ns/state}}{key}",
        "false",
    ) == "true"


def _first_descendant_text_value(node: ET.Element) -> str:
    for child in node.iter():
        name = str(child.get("name") or "").strip()
        text = str(child.text or "").strip()
        if name:
            return name
        if text:
            return text
    return ""


def _dedupe_text_keep_order(values: Iterable[str]) -> List[str]:
    seen: set[str] = set()
    result: List[str] = []
    for value in values:
        value = str(value or "").strip()
        key = value.lower()
        if not value or key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _unmatched_visual_control_label(item: Dict[str, Any]) -> str:
    label = str(item.get("control_label") or "").strip()
    if not label:
        label = str(item.get("element_name") or item.get("name") or "").strip()
    label = re.sub(
        r"\s+(dropdown|drop-down|combo box|combobox|selector|chooser)\b",
        "",
        label,
        flags=re.I,
    )
    return label.strip(" :-")


def _looks_like_unmatched_value_chooser(item: Dict[str, Any]) -> bool:
    text = " ".join(
        str(item.get(k, "") or "").lower()
        for k in (
            "element_name", "name", "reason",
            "control_label", "current_value", "control_type",
        )
    )
    if not text:
        return False
    if any(token in text for token in (
        "close", "dismiss", "quit", "power off", "restart", "log out",
        "increase", "decrease", "increment", "decrement",
    )):
        return False
    return any(token in text for token in (
        "dropdown", "drop-down", "combo", "combobox", "chooser",
        "selector", "select", "option", "preference row", "setting row",
    ))


def _looks_like_sidebar_filter_candidate(candidate: Dict[str, Any]) -> bool:
    text = " ".join(
        str(candidate.get(k, "") or "").lower()
        for k in ("element_name", "name", "reason")
    )
    if "log entry" in text:
        return False
    return any(token in text for token in ("sidebar", "filter", "category"))


def _looks_like_row_interaction_candidate(candidate: Dict[str, Any]) -> bool:
    text = " ".join(
        str(candidate.get(k, "") or "").lower()
        for k in ("element_name", "name", "reason")
    )
    if "log entry" in text:
        return False
    return any(token in text for token in (
        "row", "list item", "sidebar", "filter", "category",
        "folder", "section", "navigation item",
    ))


def _looks_like_tab_candidate(candidate: Dict[str, Any]) -> bool:
    role_text = " ".join(
        str(candidate.get(k, "") or "").lower()
        for k in (
            "tag", "role", "mapped_framework_tag", "mapped_framework_role",
            "a11y_ancestor_tag", "actionable_ancestor_tag",
        )
    )
    role_tokens = {tok for tok in re.split(r"[^a-z0-9-]+", role_text) if tok}
    if role_tokens.intersection({"page-tab", "tab"}):
        return True
    semantic_text = " ".join(
        str(candidate.get(k, "") or "").lower()
        for k in ("element_name", "name", "reason")
    )
    return " tab" in f" {semantic_text}" or semantic_text.endswith("tab")


def _valid_bbox_dict(bbox: Any) -> bool:
    if not isinstance(bbox, dict):
        return False
    return (
        int(bbox.get("w", 0) or 0) > 0
        and int(bbox.get("h", 0) or 0) > 0
    )


def _a11y_ancestor_bbox_for_candidate(candidate: Dict[str, Any]) -> Dict[str, int]:
    bbox = candidate.get("a11y_ancestor_bbox") or candidate.get("actionable_ancestor_bbox")
    if not _valid_bbox_dict(bbox):
        return {}
    return {
        "x": int(bbox.get("x", 0) or 0),
        "y": int(bbox.get("y", 0) or 0),
        "w": int(bbox.get("w", 0) or 0),
        "h": int(bbox.get("h", 0) or 0),
    }


def _passive_label_role(candidate: Dict[str, Any]) -> bool:
    if candidate.get("is_input_field"):
        return False
    role = str(
        candidate.get("mapped_framework_role")
        or candidate.get("mapped_framework_tag")
        or candidate.get("role")
        or candidate.get("tag")
        or ""
    ).lower()
    return role in {"label", "static", "statictext", "text", "icon", "image"}


def _a11y_ancestor_has_child_control(candidate: Dict[str, Any]) -> bool:
    return bool(
        candidate.get("a11y_ancestor_has_child_control")
        or candidate.get("actionable_ancestor_has_child_control")
    )


def _a11y_ancestor_selected(candidate: Dict[str, Any]) -> bool:
    return bool(
        candidate.get("a11y_ancestor_selected")
        or candidate.get("actionable_ancestor_selected")
        or candidate.get("a11y_ancestor_checked")
        or candidate.get("actionable_ancestor_checked")
    )


def _candidate_self_selected(candidate: Dict[str, Any]) -> bool:
    return bool(
        candidate.get("selected")
        or candidate.get("checked")
        or candidate.get("is_selected")
        or candidate.get("is_checked")
    )


def _is_active_tab_or_mode_candidate(candidate: Dict[str, Any]) -> bool:
    """Return true for the currently selected tab/mode option.

    These controls are semantically navigation controls, but clicking the
    already-selected option in the current state is a no-op. They must be
    skipped state-locally without poisoning the global UID memory, because the
    same UID can be meaningful from another tab/page.
    """
    role_text = " ".join(
        str(candidate.get(k, "") or "").lower()
        for k in (
            "tag", "role", "mapped_framework_tag", "mapped_framework_role",
            "a11y_ancestor_tag", "actionable_ancestor_tag",
        )
    )
    role_tokens = {tok for tok in re.split(r"[^a-z0-9-]+", role_text) if tok}
    if not role_tokens.intersection(
        {"page-tab", "tab", "radio-button", "toggle-button"}
    ) and not _looks_like_tab_candidate(candidate):
        return False
    return _candidate_self_selected(candidate) or _a11y_ancestor_selected(candidate)


def _mark_current_state_no_op_navigation(
    graph: StateGraph,
    current_state_id: str,
    item: Dict[str, Any],
) -> None:
    """Persist state-local metadata for an already-active navigation option."""
    update = {
        "semantic_category": "navigation",
        "current_state_effect": "already_active_no_op",
        "vlm_current_state_effect": "already_active_no_op",
        "vlm_current_click_effect": "already_active_no_op",
        "vlm_exploration_policy": "record_only",
        "vlm_entry_kind": item.get("vlm_entry_kind") or "app_function",
        "visited_scope": "state_local",
        "skip_scope": "state_local",
        "skip_reason": "already_active_navigation_no_op",
    }
    item.update(update)
    node = graph.graph.nodes.get(current_state_id, {}) if current_state_id in graph.graph else {}
    keys = {
        str(item.get("id") or ""),
        str(item.get("global_uid") or ""),
        str(item.get("mapped_framework_id") or ""),
    }
    keys.discard("")
    for elem in node.get("elements", []) or []:
        if not isinstance(elem, dict):
            continue
        elem_keys = {
            str(elem.get("id") or ""),
            str(elem.get("global_uid") or ""),
            str(elem.get("mapped_framework_id") or ""),
        }
        if keys.intersection(elem_keys):
            elem.update(update)


def _filter_selected_ancestor_rows(
    actionable: List[Dict[str, Any]],
    graph: StateGraph,
    memory: ExplorationMemory,
    current_state_id: str,
    window_rect: Optional[tuple[int, int, int, int]],
) -> int:
    skipped_global: List[Dict[str, Any]] = []
    skipped_state_local: List[Dict[str, Any]] = []
    keep: List[Dict[str, Any]] = []
    for item in actionable:
        if _is_state_local_no_op_navigation(item):
            skipped_state_local.append(item)
            continue
        ancestor_bbox = _a11y_ancestor_bbox_for_candidate(item)
        item_bbox = {
            "x": int(item.get("screen_x", 0) or 0),
            "y": int(item.get("screen_y", 0) or 0),
            "w": int(item.get("width", 0) or 0),
            "h": int(item.get("height", 0) or 0),
        }
        item_role = str(item.get("role") or item.get("tag") or "").lower()
        item_selected = bool(
            item.get("selected")
            or item.get("checked")
            or item.get("is_selected")
            or item.get("is_checked")
        )
        if _is_active_tab_or_mode_candidate(item):
            skipped_state_local.append(item)
            continue
        if (
            item_selected
            and item_role in {"list-item", "row", "listitem"}
            and _candidate_in_left_navigation_band(item, item_bbox, window_rect)
        ):
            skipped_global.append(item)
            continue
        if (
            ancestor_bbox
            and _a11y_ancestor_selected(item)
            and _passive_label_role(item)
            and _candidate_in_left_navigation_band(item, ancestor_bbox, window_rect)
        ):
            skipped_global.append(item)
            continue
        keep.append(item)

    if not skipped_global and not skipped_state_local:
        return 0

    actionable[:] = keep
    for item in skipped_global:
        uid = item.get("global_uid", "")
        if uid:
            memory.mark_explored(uid)
        if item.get("id"):
            graph.mark_element_visited(current_state_id, item["id"])
    for item in skipped_state_local:
        _mark_current_state_no_op_navigation(graph, current_state_id, item)
        if item.get("id"):
            graph.mark_element_visited(current_state_id, item["id"])
    return len(skipped_global) + len(skipped_state_local)


def _mark_items_explored(
    items: List[Dict[str, Any]],
    graph: StateGraph,
    memory: ExplorationMemory,
    current_state_id: str,
) -> None:
    for item in items:
        uid = item.get("global_uid", "")
        if uid:
            memory.mark_explored(uid)
        if item.get("id"):
            graph.mark_element_visited(current_state_id, item["id"])


def _mark_items_state_visited(
    items: List[Dict[str, Any]],
    graph: StateGraph,
    current_state_id: str,
) -> None:
    """Mark items visited only within this state.

    Layer-blocked background controls are still valid on their base page, so
    they must not be added to global exploration memory.
    """
    for item in items:
        if item.get("id"):
            graph.mark_element_visited(current_state_id, item["id"])


def _mark_state_failed_uid(
    graph: StateGraph,
    state_id: str,
    uid: Any,
    field: str,
) -> None:
    """Record a state-local element failure without poisoning other states."""
    uid = str(uid or "")
    if not uid or state_id not in graph.graph:
        return
    failed = set(graph.graph.nodes[state_id].get(field, []) or [])
    failed.add(uid)
    graph.graph.nodes[state_id][field] = sorted(failed)


_VALUE_ENTRY_LABELS = {
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9",
    ".", ",", "+", "-", "\u2212", "\u2013", "\u2014", "*", "\u00d7", "x", "/", "\u00f7", "=",
    "%", "\u00b1", "+/-", "ce", "c", "ac", "clear", "delete", "backspace",
    "\u232b", "enter",
}

_VALUE_ENTRY_LABELS.update({
    "a", "b", "c", "d", "e", "f",
    "\u2212", "\u2013", "\u2014", "\u00d7", "\u00f7", "\u221a", "\u00b1",
    "\u232b",
})


def _candidate_label(item: Dict[str, Any]) -> str:
    return str(
        item.get("name")
        or item.get("text")
        or item.get("vlm_element_name")
        or ""
    ).strip()


def _is_obvious_value_entry_label(label: str) -> bool:
    lower = label.strip().lower()
    if not lower:
        return False
    if lower in _VALUE_ENTRY_LABELS:
        return True
    compact = re.sub(r"\s+", "", lower)
    if compact in _VALUE_ENTRY_LABELS:
        return True
    return bool(re.fullmatch(r"[0-9]+", compact))


def _filter_obvious_value_entry_controls(
    actionable: List[Dict[str, Any]],
    graph: StateGraph,
    memory: ExplorationMemory,
    current_state_id: str,
) -> int:
    """Skip dense keypad/value-entry controls that do not reveal new UI.

    This is intentionally generic: it only activates when a state contains a
    cluster of many short numeric/operator controls, which is typical of
    calculators, PIN pads, on-screen keyboards, quantity pads, and similar
    value-entry surfaces.  These clicks change data values, not the available
    feature surface, so they should not be treated as functional graph edges.
    """
    candidates: List[Dict[str, Any]] = []
    keypad_like = 0
    for item in actionable:
        role = str(item.get("role") or item.get("tag") or "").lower()
        if role not in {"push-button", "button", "toggle-button", "radio-button"}:
            continue
        label = _candidate_label(item)
        if not label or len(label) > 12:
            continue
        if _is_obvious_value_entry_label(label):
            candidates.append(item)
            keypad_like += 1

    if keypad_like < 6:
        return 0

    candidate_ids = {id(item) for item in candidates}
    keep: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for item in actionable:
        label = _candidate_label(item)
        if id(item) in candidate_ids and _is_obvious_value_entry_label(label):
            skipped.append(item)
        else:
            keep.append(item)

    if not skipped:
        return 0

    actionable[:] = keep
    _mark_items_explored(skipped, graph, memory, current_state_id)
    _append_heuristic_node_local_functions(
        graph,
        current_state_id,
        skipped,
        reason=(
            "heuristic_value_entry: dense keypad/value controls change the "
            "current value only and do not reveal a new UI surface"
        ),
    )
    return len(skipped)


def _append_heuristic_node_local_functions(
    graph: StateGraph,
    current_state_id: str,
    items: List[Dict[str, Any]],
    reason: str,
) -> None:
    node_data = graph.graph.nodes.get(current_state_id, {})
    existing = list(
        node_data.get("node_local_functions")
        or node_data.get("shallow_node_local_functions")
        or []
    )
    seen = {
        (
            str(item.get("global_uid", "")),
            str(item.get("element_id", "")),
            str(item.get("name", "")).lower(),
        )
        for item in existing
        if isinstance(item, dict)
    }
    for item in items:
        name = _candidate_label(item)
        if not name:
            continue
        key = (
            str(item.get("global_uid", "")),
            str(item.get("id", "")),
            name.lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        bbox = {
            "x": int(item.get("screen_x", 0) or 0),
            "y": int(item.get("screen_y", 0) or 0),
            "w": int(item.get("width", 0) or 0),
            "h": int(item.get("height", 0) or 0),
        }
        existing.append({
            "function_scope": "node-local",
            "vlm_category": "shallow",
            "element_id": item.get("id", ""),
            "global_uid": item.get("global_uid", ""),
            "name": name,
            "action": "CLICK",
            "reason": reason,
            "likely_new_page_score": 0,
            "bbox": bbox if _valid_bbox_dict(bbox) else {},
            "mapped_framework_id": item.get("id", ""),
            "match_mode": "heuristic_value_entry",
        })

    node_data["node_local_functions"] = existing
    node_data["shallow_node_local_functions"] = existing


def _filter_passive_labels_shadowed_by_child_controls(
    actionable: List[Dict[str, Any]],
    graph: StateGraph,
    memory: ExplorationMemory,
    current_state_id: str,
    window_rect: Optional[tuple[int, int, int, int]],
) -> int:
    skipped: List[Dict[str, Any]] = []
    keep: List[Dict[str, Any]] = []
    for item in actionable:
        ancestor_bbox = _a11y_ancestor_bbox_for_candidate(item)
        if (
            ancestor_bbox
            and _passive_label_role(item)
            and _a11y_ancestor_has_child_control(item)
            and not _candidate_in_left_navigation_band(item, ancestor_bbox, window_rect)
        ):
            skipped.append(item)
            continue
        keep.append(item)

    if not skipped:
        return 0

    actionable[:] = keep
    _mark_items_explored(skipped, graph, memory, current_state_id)
    return len(skipped)


def _execution_bbox_for_direct_candidate(
    candidate: Dict[str, Any],
    window_rect: Optional[tuple[int, int, int, int]],
) -> Dict[str, int]:
    ancestor_bbox = _a11y_ancestor_bbox_for_candidate(candidate)
    if ancestor_bbox and _should_use_a11y_ancestor_bbox_for_direct_action(
        candidate, window_rect
    ):
        return ancestor_bbox

    bbox = {
        "x": int(candidate.get("screen_x", 0) or 0),
        "y": int(candidate.get("screen_y", 0) or 0),
        "w": int(candidate.get("width", 0) or 0),
        "h": int(candidate.get("height", 0) or 0),
    }
    return bbox if bbox["w"] > 0 and bbox["h"] > 0 else {}


def _execution_bbox_key(
    candidate: Dict[str, Any],
    window_rect: Optional[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    bbox = _execution_bbox_for_direct_candidate(candidate, window_rect)
    if not bbox:
        return (0, 0, 0, 0)
    return (bbox["x"], bbox["y"], bbox["w"], bbox["h"])


def _candidate_semantic_quality(
    candidate: Dict[str, Any],
    window_rect: Optional[tuple[int, int, int, int]],
) -> int:
    name = str(candidate.get("name") or candidate.get("text") or "").strip()
    tag = str(candidate.get("tag", "") or "").lower()
    score = min(len(name), 40)
    if candidate.get("vlm_discovered"):
        score += 80
    if _should_use_a11y_ancestor_bbox_for_direct_action(candidate, window_rect):
        score += 50
    if not _passive_label_role(candidate):
        score += 30
    if tag in {"label", "text", "static"} and name:
        score += 10
    if tag in {"icon", "image"}:
        score -= 20
    if name.lower() in {"forward", "back", "next", "previous"}:
        score -= 30
    return score


def _dedupe_same_execution_targets(
    actionable: List[Dict[str, Any]],
    graph: StateGraph,
    memory: ExplorationMemory,
    current_state_id: str,
    window_rect: Optional[tuple[int, int, int, int]],
) -> int:
    best_by_bbox: Dict[tuple[int, int, int, int], Dict[str, Any]] = {}
    duplicates: List[Dict[str, Any]] = []

    for item in actionable:
        key = _execution_bbox_key(item, window_rect)
        if key == (0, 0, 0, 0):
            continue
        current = best_by_bbox.get(key)
        if current is None:
            best_by_bbox[key] = item
            continue
        if _candidate_semantic_quality(item, window_rect) > _candidate_semantic_quality(
            current, window_rect
        ):
            duplicates.append(current)
            best_by_bbox[key] = item
        else:
            duplicates.append(item)

    if not duplicates:
        return 0

    duplicate_ids = {id(item) for item in duplicates}
    actionable[:] = [item for item in actionable if id(item) not in duplicate_ids]
    _mark_items_explored(duplicates, graph, memory, current_state_id)
    return len(duplicates)


def _candidate_in_left_navigation_band(
    candidate: Dict[str, Any],
    bbox: Dict[str, int],
    window_rect: Optional[tuple[int, int, int, int]],
) -> bool:
    if window_rect and _bbox_in_left_navigation_band(bbox, window_rect):
        return True
    text = " ".join(
        str(candidate.get(k, "") or "").lower()
        for k in ("element_name", "name", "reason")
    )
    return any(token in text for token in ("sidebar", "side bar", "navigation item"))


def _should_use_a11y_ancestor_bbox_for_direct_action(
    candidate: Dict[str, Any],
    window_rect: Optional[tuple[int, int, int, int]],
) -> bool:
    ancestor_bbox = _a11y_ancestor_bbox_for_candidate(candidate)
    if not ancestor_bbox or not _passive_label_role(candidate):
        return False
    if _a11y_ancestor_selected(candidate):
        return False
    if _candidate_in_left_navigation_band(candidate, ancestor_bbox, window_rect):
        return True
    # Outside navigation regions, ancestor rows are often content containers.
    # If they contain explicit child controls, click those controls instead.
    if _a11y_ancestor_has_child_control(candidate):
        return False
    return _looks_like_row_interaction_candidate(candidate)


def _should_use_a11y_ancestor_bbox(
    candidate: Dict[str, Any],
    window_rect: Optional[tuple[int, int, int, int]] = None,
) -> bool:
    category = str(candidate.get("category", "") or "").lower()
    if category not in ("navigation", "shallow"):
        return False
    ancestor_bbox = _a11y_ancestor_bbox_for_candidate(candidate)
    if not ancestor_bbox:
        return False
    if _a11y_ancestor_selected(candidate):
        return False
    if _passive_label_role(candidate) and _candidate_in_left_navigation_band(
        candidate, ancestor_bbox, window_rect
    ):
        return True
    if _a11y_ancestor_has_child_control(candidate):
        # The row is likely a content container; keep explicit child controls.
        return False
    return _looks_like_row_interaction_candidate(candidate)


def _execution_bbox_for_vlm_navigation(
    mapped: Dict[str, Any],
    a11y_bbox: Dict[str, int],
    window_rect: Optional[tuple[int, int, int, int]],
) -> tuple[Dict[str, int], str]:
    if _looks_like_tab_candidate(mapped):
        return dict(a11y_bbox), "a11y_tab"
    ancestor_bbox = _a11y_ancestor_bbox_for_candidate(mapped)
    if ancestor_bbox and _should_use_a11y_ancestor_bbox(mapped, window_rect):
        return ancestor_bbox, "a11y_ancestor_row"
    return dict(a11y_bbox), "a11y"


def _coerce_passive_content_labels_display(
    mapped_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
    window_rect: Optional[tuple[int, int, int, int]],
) -> None:
    """Prevent passive main-content text from being explored as controls.

    This is intentionally conservative: it only demotes mapped framework
    labels that look like static content, while preserving labels with common
    navigation/control semantics such as links, product/details, tabs,
    filters, categories, sorting, and menus.
    """
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_candidates}
    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        category = str(cand.get("category", "") or "").lower()
        if category not in ("navigation", "shallow"):
            continue
        if _looks_like_sidebar_filter_candidate(cand):
            continue

        fw = fw_by_id.get(str(cand.get("mapped_framework_id", "")), {})
        if not fw:
            continue
        role = str(fw.get("role", "") or fw.get("tag", "") or "").lower()
        if role not in {"label", "static", "statictext", "text"}:
            continue

        name = str(cand.get("element_name", "") or fw.get("name", "") or "").strip()
        reason = str(cand.get("reason", "") or "").lower()
        semantic_text = f"{name.lower()} {reason}"
        interactive_terms = (
            "button", "link", "menu", "tab", "sidebar", "filter", "category",
            "sort", "search", "details", "detail page", "product", "opens",
            "navigate", "switch", "selects", "selector",
        )
        if any(term in semantic_text for term in interactive_terms):
            continue

        bbox = _extract_bbox_dict(fw)
        if bbox["w"] < 220 and len(name) < 40:
            continue
        if window_rect and _bbox_in_left_navigation_band(bbox, window_rect):
            continue

        cand["category"] = "display"
        cand["action"] = ""
        cand["likely_new_page_score"] = 0.0
        cand["reason"] = (
            f"{cand.get('reason', '')}; "
            "coerced_passive_content_label: mapped framework element is a "
            "static main-content label, not a control"
        )


def _bbox_in_left_navigation_band(
    bbox: Dict[str, int],
    window_rect: tuple[int, int, int, int],
) -> bool:
    wx, _wy, ww, _wh = window_rect
    x = int(bbox.get("x", 0))
    w = int(bbox.get("w", 0))
    cx = x + max(0, w) // 2
    return cx < wx + max(170, int(ww * 0.18))


def _coerce_value_entry_similar_groups_shallow(
    mapped_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
) -> None:
    """Keep value-entry buttons semantically shallow, not display.

    VLM often applies the generic ``similar_group`` rule to keypad-like
    controls.  They should still be skipped, but the reason is that they are
    predictable value-entry actions, not static display content.
    """
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_candidates}
    button_roles = {"push-button", "button", "toggle-button", "radio-button"}
    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        category = str(cand.get("category", "") or "").lower()
        reason = str(cand.get("reason", "") or "").lower()
        if category != "display" or "similar_group" not in reason:
            continue
        fw = fw_by_id.get(str(cand.get("mapped_framework_id", "")), {})
        role = str(fw.get("role", "") or fw.get("tag", "") or "").lower()
        if role not in button_roles:
            continue
        name = str(cand.get("element_name", "") or fw.get("name", "") or "").strip()
        label = str(fw.get("name", "") or fw.get("text", "") or name).strip()
        semantic = f"{name} {label}".lower()
        if not (
            _is_obvious_value_entry_label(label)
            or any(term in semantic for term in (
                "digit", "number", "operator", "parenthesis", "decimal",
                "calculator", "input", "entry",
            ))
        ):
            continue
        cand["category"] = "shallow"
        cand["action"] = cand.get("action") or "CLICK"
        cand["likely_new_page_score"] = 0.0
        cand["reason"] = (
            f"{cand.get('reason', '')}; "
            "coerced_value_entry: repeated keypad/control buttons are "
            "predictable input actions, not new UI surfaces"
        )


_VALUE_OPTION_ROLES = {
    "menu-item",
    "option",
    "list-option",
    "listbox-option",
    "combo-box-option",
}

_VALUE_OPTION_TEXT_HINTS = (
    "currency",
    "currencies",
    "unit",
    "units",
    "language",
    "locale",
    "region",
    "country",
    "font",
    "color",
    "colour",
    "sort",
    "order",
    "format",
    "decimal",
    "separator",
    "base",
    "timezone",
    "time zone",
    "value option",
    "value choice",
    "dropdown option",
    "drop-down option",
    "combo box option",
    "listbox option",
)


def _candidate_role_with_framework(
    candidate: Dict[str, Any],
    framework_candidate: Dict[str, Any],
) -> str:
    return str(
        framework_candidate.get("role")
        or framework_candidate.get("tag")
        or candidate.get("mapped_framework_role")
        or candidate.get("mapped_framework_tag")
        or candidate.get("role")
        or candidate.get("tag")
        or ""
    ).lower()


def _has_sidebar_navigation_context(
    candidate: Dict[str, Any],
    framework_candidate: Dict[str, Any],
) -> bool:
    semantic = " ".join(
        str(value or "").lower()
        for value in (
            candidate.get("element_name"),
            candidate.get("name"),
            candidate.get("reason"),
            framework_candidate.get("name"),
            framework_candidate.get("text"),
            framework_candidate.get("actionable_ancestor_name"),
            candidate.get("a11y_ancestor_name"),
        )
    )
    if any(token in semantic for token in ("sidebar", "side bar", "navigation item", "category", "filter")):
        return True

    ancestor_tag = str(
        candidate.get("a11y_ancestor_tag")
        or candidate.get("actionable_ancestor_tag")
        or framework_candidate.get("actionable_ancestor_tag")
        or ""
    ).lower()
    return ancestor_tag in {"list-item", "tree-item", "row"}


def _same_role_option_row_count(
    framework_candidate: Dict[str, Any],
    framework_candidates: List[Dict[str, Any]],
) -> int:
    role = str(
        framework_candidate.get("role")
        or framework_candidate.get("tag")
        or ""
    ).lower()
    if role not in _VALUE_OPTION_ROLES:
        return 0

    bbox = _extract_bbox_dict(framework_candidate)
    if bbox["w"] <= 0 or bbox["h"] <= 0:
        return 0

    count = 0
    for other in framework_candidates:
        other_role = str(other.get("role") or other.get("tag") or "").lower()
        if other_role != role:
            continue
        other_bbox = _extract_bbox_dict(other)
        if other_bbox["w"] <= 0 or other_bbox["h"] <= 0:
            continue
        same_column = abs(other_bbox["x"] - bbox["x"]) <= 16
        similar_width = abs(other_bbox["w"] - bbox["w"]) <= 32
        row_height = 12 <= other_bbox["h"] <= 60
        if same_column and similar_width and row_height:
            count += 1

    return count


def _looks_like_value_option_candidate(
    candidate: Dict[str, Any],
    framework_candidate: Dict[str, Any],
    framework_candidates: List[Dict[str, Any]],
) -> bool:
    role = _candidate_role_with_framework(candidate, framework_candidate)
    semantic = " ".join(
        str(value or "").lower()
        for value in (
            candidate.get("element_name"),
            candidate.get("name"),
            candidate.get("reason"),
            framework_candidate.get("name"),
            framework_candidate.get("text"),
        )
    )

    if any(term in semantic for term in _VALUE_OPTION_TEXT_HINTS):
        return True

    if role in _VALUE_OPTION_ROLES and not _has_sidebar_navigation_context(
        candidate,
        framework_candidate,
    ):
        return True

    if role in _VALUE_OPTION_ROLES and _same_role_option_row_count(
        framework_candidate,
        framework_candidates,
    ) >= 8:
        return True

    return False


def _coerce_value_option_similar_groups_shallow(
    mapped_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
) -> None:
    """Preserve repeated value choices as node-local values, not BFS targets."""
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_candidates}
    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        category = str(cand.get("category", "") or "").lower()
        reason = str(cand.get("reason", "") or "").lower()
        if category != "display" or "similar_group" not in reason:
            continue
        fw_id = str(cand.get("mapped_framework_id", "") or cand.get("element_id", "") or "")
        fw = fw_by_id.get(fw_id, {})
        if not _looks_like_value_option_candidate(cand, fw, framework_candidates):
            continue

        cand["category"] = "shallow"
        cand["action"] = cand.get("action") or "CLICK"
        cand["likely_new_page_score"] = 0.0
        cand["list_group_type"] = cand.get("list_group_type") or "value_option"
        cand["option_value"] = cand.get("option_value") or _extract_list_option_value(cand, fw)
        cand["reason"] = (
            f"{cand.get('reason', '')}; "
            "coerced_value_option: repeated options change a value within the "
            "current control and are saved as node-local values"
        )


def _coerce_sidebar_similar_group_navigation(
    mapped_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
    window_rect: Optional[tuple[int, int, int, int]] = None,
) -> None:
    """Undo over-aggressive LLM similar_group suppression for sidebar rows.

    This is intentionally a narrow fallback.  Opened value choosers such as
    currency/unit/language lists can also be left-aligned rows, but selecting
    each option only changes a value; those must not be promoted to graph
    navigation.
    """
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_candidates}
    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        category = str(cand.get("category", "") or "").lower()
        reason = str(cand.get("reason", "") or "").lower()
        name = str(cand.get("element_name", "") or cand.get("name", "") or "").strip()
        name_lower = name.lower()
        bbox = _extract_bbox_dict(cand)

        if category != "display" or "similar_group" not in reason:
            continue
        if not window_rect or not _bbox_in_left_navigation_band(bbox, window_rect):
            continue
        fw = fw_by_id.get(str(cand.get("mapped_framework_id", "")), {})
        if _looks_like_value_option_candidate(cand, fw, framework_candidates):
            continue
        fw_role = _candidate_role_with_framework(cand, fw)
        if fw_role not in {"label", "static", "statictext", "text", "list-item", "menu-item", "tree-item", "row"}:
            continue
        if not name or "log entry" in name_lower:
            continue
        if bbox["w"] <= 0 or bbox["h"] <= 0:
            continue
        if bbox["w"] > 350 or bbox["h"] > 60:
            continue
        if any(ch.isdigit() for ch in name) and len(name) <= 6:
            continue

        cand["category"] = "navigation"
        cand["action"] = cand.get("action") or "CLICK"
        if not cand.get("likely_new_page_score"):
            cand["likely_new_page_score"] = 0.55
        cand["reason"] = (
            f"{cand.get('reason', '')}; "
            "coerced_sidebar_filter: similar visual rows can be distinct navigation filters"
        )


def _current_click_effect(candidate: Dict[str, Any]) -> str:
    return str(
        candidate.get("current_click_effect")
        or candidate.get("current_state_effect")
        or candidate.get("vlm_current_click_effect")
        or candidate.get("vlm_current_state_effect")
        or ""
    ).strip().lower()


def _is_state_local_no_op_navigation(candidate: Dict[str, Any]) -> bool:
    effect = _current_click_effect(candidate)
    if effect not in {"already_active_no_op", "no_op"}:
        return False
    category = str(
        candidate.get("semantic_category")
        or candidate.get("category")
        or candidate.get("vlm_category")
        or ""
    ).strip().lower()
    return category == "navigation" or _looks_like_tab_candidate(candidate)


def _coerce_active_navigation_options_record_only(
    mapped_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
) -> None:
    """Keep active tab/mode semantics, but skip the current-state no-op click."""
    fw_by_id = {str(fc.get("id", "")): fc for fc in framework_candidates}
    for cand in mapped_candidates:
        if not isinstance(cand, dict):
            continue
        fw = fw_by_id.get(str(cand.get("mapped_framework_id", "")), {})
        merged = dict(fw)
        merged.update(cand)
        vlm_says_noop = _current_click_effect(cand) in {
            "already_active_no_op",
            "no_op",
        }
        if not vlm_says_noop and not _is_active_tab_or_mode_candidate(merged):
            continue
        cand["category"] = "navigation"
        cand["semantic_category"] = "navigation"
        cand["entry_kind"] = cand.get("entry_kind") or "app_function"
        cand["exploration_policy"] = "record_only"
        cand["visited_scope"] = "state_local"
        cand["skip_scope"] = "state_local"
        cand["navigation_kind"] = cand.get("navigation_kind") or "tab_switch"
        cand["target_view"] = (
            cand.get("target_view")
            or cand.get("option_value")
            or cand.get("element_name")
            or cand.get("name")
            or fw.get("name")
            or fw.get("text")
            or ""
        )
        cand["current_click_effect"] = "already_active_no_op"
        cand["current_state_effect"] = "already_active_no_op"
        reason = str(cand.get("reason") or "").strip()
        suffix = (
            "already_active_navigation: this control is still semantic "
            "navigation, but clicking it in the current state is a no-op; "
            "skip only in this state"
        )
        cand["reason"] = f"{reason}; {suffix}" if reason else suffix


def _bbox_center_distance(a: Dict[str, Any], b: Dict[str, Any]) -> float:
    ax = int(a.get("x", 0)) + int(a.get("w", 0)) / 2.0
    ay = int(a.get("y", 0)) + int(a.get("h", 0)) / 2.0
    bx = int(b.get("x", 0)) + int(b.get("w", 0)) / 2.0
    by = int(b.get("y", 0)) + int(b.get("h", 0)) / 2.0
    return ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5


def _copy_a11y_match_context(
    mapped: Dict[str, Any],
    framework_candidate: Dict[str, Any],
) -> None:
    ancestor_bbox = framework_candidate.get("actionable_ancestor_bbox")
    if isinstance(ancestor_bbox, dict) and ancestor_bbox:
        mapped["a11y_ancestor_bbox"] = ancestor_bbox
        mapped["a11y_ancestor_tag"] = framework_candidate.get("actionable_ancestor_tag", "")
        mapped["a11y_ancestor_name"] = framework_candidate.get("actionable_ancestor_name", "")
        mapped["a11y_ancestor_selected"] = bool(
            framework_candidate.get("actionable_ancestor_selected", False)
        )
        mapped["a11y_ancestor_checked"] = bool(
            framework_candidate.get("actionable_ancestor_checked", False)
        )
        mapped["a11y_ancestor_has_child_control"] = bool(
            framework_candidate.get("actionable_ancestor_has_child_control", False)
        )
        mapped["a11y_ancestor_child_control_tags"] = framework_candidate.get(
            "actionable_ancestor_child_control_tags", []
        )
    mapped["mapped_framework_role"] = framework_candidate.get("role", "")
    mapped["mapped_framework_tag"] = framework_candidate.get("tag", "")


def _map_single_llm_candidate_to_framework(
    llm_cand: Dict[str, Any],
    framework_candidates: List[Dict[str, Any]],
) -> Dict[str, Any]:
    mapped = dict(llm_cand)
    llm_id = str(llm_cand.get("element_id", ""))

    if llm_id:
        for fc in framework_candidates:
            if str(fc.get("id", "")) == llm_id:
                mapped["mapped_framework_id"] = llm_id
                mapped["match_mode"] = "id"
                mapped["match_iou"] = 1.0
                _copy_a11y_match_context(mapped, fc)
                return mapped

    llm_bbox = _extract_bbox_dict(llm_cand)
    best_fc: Optional[Dict[str, Any]] = None
    best_iou = 0.0
    best_dist = float("inf")

    if llm_bbox["w"] > 0 and llm_bbox["h"] > 0:
        for fc in framework_candidates:
            fc_bbox = _extract_bbox_dict(fc)
            if fc_bbox["w"] <= 0 or fc_bbox["h"] <= 0:
                continue
            iou = _bbox_iou(llm_bbox, fc_bbox)
            dist = _bbox_center_distance(llm_bbox, fc_bbox)
            if iou > best_iou or (abs(iou - best_iou) < 1e-6 and dist < best_dist):
                best_iou = iou
                best_dist = dist
                best_fc = fc

    if best_fc is not None and (best_iou >= 0.5 or best_dist <= 30.0):
        mapped["mapped_framework_id"] = str(best_fc.get("id", ""))
        mapped["match_mode"] = "bbox"
        mapped["match_iou"] = round(best_iou, 4)
        mapped["match_center_distance"] = round(best_dist, 2)
        _copy_a11y_match_context(mapped, best_fc)
        return mapped

    llm_name = _normalize_identity(str(llm_cand.get("element_name", "")))
    if llm_name:
        for fc in framework_candidates:
            fc_name = _normalize_identity(
                str(fc.get("name") or fc.get("text") or fc.get("tag", ""))
            )
            if llm_name and llm_name == fc_name:
                mapped["mapped_framework_id"] = str(fc.get("id", ""))
                mapped["match_mode"] = "name"
                mapped["match_iou"] = 0.0
                _copy_a11y_match_context(mapped, fc)
                return mapped

    mapped["mapped_framework_id"] = ""
    mapped["match_mode"] = "none"
    mapped["match_iou"] = 0.0
    return mapped


def _map_llm_candidates_to_framework(
    llm_candidates: List[Dict[str, Any]],
    framework_candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    output: List[Dict[str, Any]] = []
    if not isinstance(llm_candidates, list):
        return output

    for cand in llm_candidates:
        if not isinstance(cand, dict):
            continue
        output.append(
            _map_single_llm_candidate_to_framework(cand, framework_candidates)
        )

    return output


def _move_unbound_vlm_candidates_to_unmatched(
    mapped_candidates: List[Dict[str, Any]],
    unmatched_visual_candidates: List[Dict[str, Any]],
) -> None:
    """Remove VLM-only executable candidates from the mapped candidate list."""
    if not isinstance(mapped_candidates, list):
        return
    existing = {
        (
            str(item.get("element_name") or item.get("name") or "").strip().lower(),
            json.dumps(_extract_bbox_dict(item), sort_keys=True),
        )
        for item in unmatched_visual_candidates
        if isinstance(item, dict)
    }
    kept: List[Dict[str, Any]] = []
    for item in mapped_candidates:
        if not isinstance(item, dict):
            continue
        fw_id = str(item.get("mapped_framework_id", "") or "")
        elem_id = str(item.get("element_id", "") or "")
        match_mode = str(item.get("match_mode", "") or "").lower()
        unbound = not fw_id and (not elem_id or match_mode in {"none", "vlm_only"})
        if not unbound:
            kept.append(item)
            continue
        bbox = _extract_bbox_dict(item)
        name = str(item.get("element_name") or item.get("name") or "").strip()
        key = (name.lower(), json.dumps(bbox, sort_keys=True))
        if key not in existing:
            unmatched_visual_candidates.append({
                "element_name": name,
                "bbox": bbox if _valid_bbox_dict(bbox) else {},
                "category": item.get("category", ""),
                "likely_new_page_score": item.get("likely_new_page_score", 0),
                "reason": item.get("reason", ""),
                "source": "unbound_llm_candidate",
            })
            existing.add(key)
    mapped_candidates[:] = kept


def _compute_llm_framework_overlap(
    node_artifact_dir: str,
    state_id: Optional[str],
    framework_unseen_candidates: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if not node_artifact_dir or not state_id:
        return {}

    report_path = os.path.join(
        node_artifact_dir,
        state_id,
        "llm_unseen_candidates.json",
    )
    if not os.path.exists(report_path):
        return {}

    try:
        with open(report_path, "r", encoding="utf-8") as f:
            report = json.load(f)
    except Exception:
        return {}

    llm_candidates = report.get("llm_unseen_candidates", [])
    if not isinstance(llm_candidates, list):
        llm_candidates = []

    llm_candidates_mapped = report.get("llm_unseen_candidates_mapped", [])
    if not isinstance(llm_candidates_mapped, list):
        llm_candidates_mapped = []

    framework_source = report.get("framework_unseen_candidates")
    if not isinstance(framework_source, list) or len(framework_source) == 0:
        framework_source = framework_unseen_candidates

    framework_ids = {
        str(e.get("id", ""))
        for e in framework_source
        if str(e.get("id", ""))
    }
    framework_names = {
        _normalize_identity(e.get("name") or e.get("text") or e.get("tag", ""))
        for e in framework_source
    }
    framework_names = {n for n in framework_names if n}

    llm_ids: set[str] = set()
    llm_names: set[str] = set()
    source_candidates = llm_candidates_mapped if llm_candidates_mapped else llm_candidates
    for cand in source_candidates:
        if not isinstance(cand, dict):
            continue
        cid = str(cand.get("mapped_framework_id") or cand.get("element_id", ""))
        if cid:
            llm_ids.add(cid)
        cname = _normalize_identity(str(cand.get("element_name", "")))
        if cname:
            llm_names.add(cname)

    intersection_ids = framework_ids & llm_ids
    intersection_names = framework_names & llm_names
    intersection_count = len(intersection_ids)
    if intersection_count == 0 and len(intersection_names) > 0:
        intersection_count = len(intersection_names)

    llm_count = len(llm_ids) if len(llm_ids) > 0 else len(llm_names)
    framework_count = len(framework_ids) if len(framework_ids) > 0 else len(framework_names)

    union_count = llm_count + framework_count - intersection_count
    llm_overlap_pct = (intersection_count / llm_count * 100.0) if llm_count > 0 else 0.0
    framework_coverage_pct = (
        (intersection_count / framework_count * 100.0)
        if framework_count > 0 else 0.0
    )
    jaccard_pct = (intersection_count / union_count * 100.0) if union_count > 0 else 0.0

    return {
        "llm_candidate_count": llm_count,
        "framework_candidate_count": framework_count,
        "intersection_count": intersection_count,
        "llm_overlap_pct": round(llm_overlap_pct, 2),
        "framework_coverage_pct": round(framework_coverage_pct, 2),
        "jaccard_pct": round(jaccard_pct, 2),
        "match_mode": "id" if len(intersection_ids) > 0 else "name",
    }


def _save_no_subtree_screenshot(
    screenshot_bytes: Optional[bytes],
    app_name: str,
    context: str,
) -> str:
    if not screenshot_bytes:
        return ""
    os.makedirs(NO_SUBTREE_DEBUG_DIR, exist_ok=True)
    ts = int(time.time() * 1000)
    safe_app = re.sub(r"[^a-zA-Z0-9_-]", "_", app_name)
    safe_ctx = re.sub(r"[^a-zA-Z0-9_-]", "_", context)
    path = os.path.join(NO_SUBTREE_DEBUG_DIR, f"{safe_app}_{safe_ctx}_{ts}.png")
    with open(path, "wb") as f:
        f.write(screenshot_bytes)
    return path


def _save_reset_failure_screenshot(
    screenshot_bytes: Optional[bytes],
    app_name: str,
    context: str,
) -> str:
    if not screenshot_bytes:
        return ""
    os.makedirs(RESET_FAILURE_DEBUG_DIR, exist_ok=True)
    ts = int(time.time() * 1000)
    safe_app = re.sub(r"[^a-zA-Z0-9_-]", "_", app_name)
    safe_ctx = re.sub(r"[^a-zA-Z0-9_-]", "_", context)
    path = os.path.join(RESET_FAILURE_DEBUG_DIR, f"{safe_app}_{safe_ctx}_{ts}.png")
    with open(path, "wb") as f:
        f.write(screenshot_bytes)
    return path


def _append_reset_failure_record(
    app_name: str,
    target_state: str,
    before_got_state: str,
    after_got_state: str,
    before_screenshot_path: str,
    after_screenshot_path: str,
    replay_length: int,
    reason: str,
    backtrack_before_state: str = "",
    backtrack_before_screenshot_path: str = "",
) -> None:
    record = {
        "timestamp_ms": int(time.time() * 1000),
        "app_name": app_name,
        "target_state": target_state,
        "backtrack_before_state": backtrack_before_state,
        "backtrack_before_screenshot_path": backtrack_before_screenshot_path,
        "before_got_state": before_got_state,
        "after_got_state": after_got_state,
        "before_screenshot_path": before_screenshot_path,
        "after_screenshot_path": after_screenshot_path,
        "replay_length": replay_length,
        "reason": reason,
    }

    os.makedirs(os.path.dirname(RESET_FAILURE_JSON_PATH), exist_ok=True)
    payload: List[Dict[str, Any]] = []
    if os.path.exists(RESET_FAILURE_JSON_PATH):
        try:
            with open(RESET_FAILURE_JSON_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, list):
                payload = existing
        except Exception:
            payload = []

    payload.append(record)
    with open(RESET_FAILURE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def _tokenize_identity(text: str) -> set[str]:
    if not text:
        return set()
    return {t for t in re.split(r"[^a-zA-Z0-9]+", text.lower()) if t}


def _compute_unseen_similarity_summary(
    selected: Dict[str, Any],
    unseen_candidates: List[Dict[str, Any]],
) -> Dict[str, Any]:
    selected_name = selected.get("name") or selected.get("text") or selected.get("tag", "")
    selected_tokens = _tokenize_identity(selected_name)

    sims: List[float] = []
    for cand in unseen_candidates:
        if cand.get("id") == selected.get("id"):
            continue
        cand_name = cand.get("name") or cand.get("text") or cand.get("tag", "")
        cand_tokens = _tokenize_identity(cand_name)
        if not selected_tokens and not cand_tokens:
            sims.append(0.0)
            continue
        inter = len(selected_tokens & cand_tokens)
        union = len(selected_tokens | cand_tokens)
        sims.append(inter / union if union > 0 else 0.0)

    best_other = max(sims) if sims else 0.0
    mean_other = sum(sims) / len(sims) if sims else 0.0

    return {
        "selected_id": selected.get("id", ""),
        "selected_name": selected_name,
        "candidate_count": len(unseen_candidates),
        "best_other_jaccard": round(best_other, 4),
        "mean_other_jaccard": round(mean_other, 4),
    }


# 鈹€鈹€ Action construction (D9 compound actions) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _top_layer_signature(element: Dict[str, Any]) -> tuple:
    extra = element.get("extra") if isinstance(element.get("extra"), dict) else {}
    tag = str(element.get("top_layer_tag") or extra.get("top_layer_tag") or "")
    if not tag:
        return ()
    bbox = element.get("top_layer_bbox") or extra.get("top_layer_bbox") or {}
    if isinstance(bbox, dict):
        bbox_sig = (
            int(bbox.get("x", 0) or 0),
            int(bbox.get("y", 0) or 0),
            int(bbox.get("w", 0) or 0),
            int(bbox.get("h", 0) or 0),
        )
    else:
        bbox_sig = (0, 0, 0, 0)
    return (
        tag,
        str(element.get("top_layer_name") or extra.get("top_layer_name") or ""),
        bool(element.get("top_layer_modal") or extra.get("top_layer_modal")),
        bbox_sig,
    )


def _ui_element_top_layer_signature(element: UIElement) -> tuple:
    extra = getattr(element, "extra", {}) or {}
    if not isinstance(extra, dict):
        return ()
    return _top_layer_signature({
        "top_layer_tag": extra.get("top_layer_tag", ""),
        "top_layer_name": extra.get("top_layer_name", ""),
        "top_layer_modal": bool(extra.get("top_layer_modal", False)),
        "top_layer_bbox": extra.get("top_layer_bbox", {}),
    })


def _filter_fresh_elements_for_target_scope(
    fresh: List[UIElement],
    element: Dict[str, Any],
) -> Optional[List[UIElement]]:
    """Limit live-coordinate matching to the target's current top layer.

    If the cached graph element belongs to a menu/dialog/popover, matching it
    against the background app is unsafe: GTK keeps lower controls visible in
    the a11y tree, and the same screen point can mean a different widget after
    the overlay disappears.  Returning None means the expected top layer is not
    present in the live tree and the caller should recover/replay instead.
    """
    target_sig = _top_layer_signature(element)
    if not target_sig:
        return fresh

    scoped = [fe for fe in fresh if _ui_element_top_layer_signature(fe) == target_sig]
    if not scoped:
        logger.warning(
            "Coord refresh: expected top-layer %s for %s '%s' is not present "
            "in live a11y tree",
            target_sig,
            element.get("tag", ""),
            element.get("name") or element.get("text")
            or element.get("vlm_semantic_name") or "",
        )
        return None
    return scoped


def _elements_scoped_to_active_top_layer(
    elements: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return only candidates that belong to the active top-layer surface.

    GTK/AT-SPI often keeps background controls in the a11y tree while a menu
    or modal panel is open. Those controls are visible in the tree but clicking
    them only dismisses the overlay. If any candidate carries top-layer
    metadata, treat that layer as the currently executable surface.
    """
    signatures: Dict[tuple, int] = {}
    for item in elements:
        sig = _top_layer_signature(item)
        if sig:
            signatures[sig] = signatures.get(sig, 0) + 1

    if not signatures:
        return list(elements)

    def _rank(sig: tuple) -> tuple:
        tag, _name, is_modal, bbox = sig
        area = 0
        if isinstance(bbox, tuple) and len(bbox) == 4:
            area = max(0, int(bbox[2])) * max(0, int(bbox[3]))
        tag_priority = {
            "popup-menu": 5,
            "menu": 5,
            "popover": 5,
            "dialog": 4,
            "alert": 4,
            "panel": 3,
        }.get(str(tag), 1)
        return (1 if is_modal else 0, tag_priority, signatures[sig], -area)

    active_sig = max(signatures, key=_rank)
    return [item for item in elements if _top_layer_signature(item) == active_sig]


def _filter_actionable_to_active_top_layer(
    actionable: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    scoped = _elements_scoped_to_active_top_layer(actionable)
    if len(scoped) == len(actionable):
        return []

    scoped_ids = {id(item) for item in scoped}
    blocked = [item for item in actionable if id(item) not in scoped_ids]
    actionable[:] = scoped
    return blocked


def _resolve_bbox_overlap(
    element: Dict[str, Any],
    cx: int,
    cy: int,
    all_elements: List[Dict[str, Any]],
) -> tuple[int, int]:
    """Shift (cx, cy) out of any overlapping sibling bbox.

    When two a11y elements occupy overlapping screen regions (e.g. menu-bar
    items sitting directly above toolbar buttons in LibreOffice), clicking
    at the centre of the lower element may land inside the upper element's
    bbox and the window manager resolves it to the wrong widget.

    This helper detects the overlap and moves the click point to the
    non-overlapping sub-region of the target element.
    """
    eid = element.get("id", "")
    ex, ey = element["screen_x"], element["screen_y"]
    ew, eh = element["width"], element["height"]
    element_layer = _top_layer_signature(element)

    for other in all_elements:
        if other.get("id") == eid:
            continue
        other_layer = _top_layer_signature(other)
        if element_layer and other_layer != element_layer:
            logger.debug(
                "Bbox overlap: ignoring lower/different-layer element '%s' "
                "while targeting top-layer '%s'",
                other.get("name", ""),
                element.get("name", ""),
            )
            continue
        ox, oy = other["screen_x"], other["screen_y"]
        ow, oh = other["width"], other["height"]

        # Is our click point inside this other element's bbox?
        if not (ox <= cx <= ox + ow and oy <= cy <= oy + oh):
            continue

        # Compute the overlap rectangle between target and other
        ol = max(ex, ox)
        ot = max(ey, oy)
        orr = min(ex + ew, ox + ow)
        ob = min(ey + eh, oy + oh)
        if orr <= ol or ob <= ot:
            continue

        # Try shifting cy below the overlap zone
        if ob < ey + eh:
            margin = ey + eh - ob
            if margin >= 4:
                new_cy = ob + margin // 2
                logger.info(
                    "Bbox overlap: '%s' center (%d,%d) inside '%s'. "
                    "Shifting cy to %d (below overlap)",
                    element.get("name", ""), cx, cy,
                    other.get("name", ""), new_cy,
                )
                return cx, new_cy

        # Try shifting cy above the overlap zone
        if ot > ey:
            margin = ot - ey
            if margin >= 4:
                new_cy = ey + margin // 2
                logger.info(
                    "Bbox overlap: '%s' center (%d,%d) inside '%s'. "
                    "Shifting cy to %d (above overlap)",
                    element.get("name", ""), cx, cy,
                    other.get("name", ""), new_cy,
                )
                return cx, new_cy

        # Try shifting cx right of overlap
        if orr < ex + ew:
            margin = ex + ew - orr
            if margin >= 4:
                new_cx = orr + margin // 2
                logger.info(
                    "Bbox overlap: '%s' center (%d,%d) inside '%s'. "
                    "Shifting cx to %d (right of overlap)",
                    element.get("name", ""), cx, cy,
                    other.get("name", ""), new_cx,
                )
                return new_cx, cy

        # Try shifting cx left of overlap
        if ol > ex:
            margin = ol - ex
            if margin >= 4:
                new_cx = ex + margin // 2
                logger.info(
                    "Bbox overlap: '%s' center (%d,%d) inside '%s'. "
                    "Shifting cx to %d (left of overlap)",
                    element.get("name", ""), cx, cy,
                    other.get("name", ""), new_cx,
                )
                return new_cx, cy

        logger.warning(
            "Bbox overlap: '%s' fully inside '%s', cannot resolve",
            element.get("name", ""), other.get("name", ""),
        )

    return cx, cy


def _states_equivalent_for_self_loop(
    graph: StateGraph,
    state_a: str,
    state_b: str,
) -> bool:
    if state_a == state_b:
        return True
    type_a = graph.graph.nodes.get(state_a, {}).get("state_type", "a11y")
    type_b = graph.graph.nodes.get(state_b, {}).get("state_type", "a11y")
    if "visual" in type_a or "visual" in type_b:
        return graph.visual_state_matches(state_a, state_b)
    return False


def _should_recapture_visual_self_loop_a11y(
    element: Dict[str, Any],
    vlm_nav_scores: Dict[str, float],
) -> bool:
    """Retry a11y capture for visual self-loops that likely opened UI."""
    uid = element.get("global_uid", "")
    if uid and uid in vlm_nav_scores:
        return True

    role = str(element.get("role") or element.get("tag") or "").lower()
    text = " ".join(
        str(element.get(key, "") or "").lower()
        for key in (
            "name",
            "text",
            "vlm_element_name",
            "bbox_expansion_reason",
            "execution_bbox_source",
        )
    )
    if role in {
        "combo-box",
        "combo box",
        "dropdown",
        "menu",
        "menu-item",
        "tab",
    }:
        return True
    if role in {"button", "push-button", "toggle-button"}:
        return any(
            token in text
            for token in (
                "mode",
                "menu",
                "dropdown",
                "combo",
                "select",
                "selection",
                "show",
                "reveal",
                "switch",
                "more",
            )
        )
    return False


def _element_bbox_dict(element: Dict[str, Any]) -> Dict[str, int]:
    return {
        "x": int(element.get("screen_x", 0) or 0),
        "y": int(element.get("screen_y", 0) or 0),
        "w": int(element.get("width", 0) or 0),
        "h": int(element.get("height", 0) or 0),
    }


def _bbox_intersects_or_near(
    a: Dict[str, Any],
    b: Dict[str, Any],
    max_gap_px: int = 80,
) -> bool:
    if not _valid_bbox_dict(a) or not _valid_bbox_dict(b):
        return False
    ax1, ay1 = int(a["x"]), int(a["y"])
    ax2, ay2 = ax1 + int(a["w"]), ay1 + int(a["h"])
    bx1, by1 = int(b["x"]), int(b["y"])
    bx2, by2 = bx1 + int(b["w"]), by1 + int(b["h"])
    horizontal_gap = max(0, max(ax1, bx1) - min(ax2, bx2))
    vertical_gap = max(0, max(ay1, by1) - min(ay2, by2))
    return horizontal_gap <= max_gap_px and vertical_gap <= max_gap_px


def _should_promote_visual_self_loop_surface(
    element: Dict[str, Any],
    visual_change: Optional[Dict[str, Any]],
    window_rect=None,
) -> bool:
    """Decide whether a visual self-loop should become a visual node.

    A clicked control that visibly changes the app state should be represented
    as a graph node even when the a11y skeleton is unchanged.  Dynamic content
    such as ads is filtered by requiring the changed region to be local,
    non-noisy, and spatially tied to the clicked control.
    """
    if not visual_change:
        return False
    bbox = visual_change.get("bbox") or []
    if not isinstance(bbox, list) or len(bbox) != 4:
        return False
    x1, y1, x2, y2 = [int(v) for v in bbox]
    change_bbox = {"x": x1, "y": y1, "w": max(0, x2 - x1), "h": max(0, y2 - y1)}
    if not _valid_bbox_dict(change_bbox):
        return False

    bbox_fraction = float(visual_change.get("bbox_fraction", 0.0) or 0.0)
    changed_fraction = float(visual_change.get("changed_fraction", 0.0) or 0.0)
    density = float(visual_change.get("changed_density", 0.0) or 0.0)

    if bbox_fraction < 0.001:
        return False
    if changed_fraction < 0.00005:
        return False
    if density < 0.001 or density > 0.65:
        return False

    elem_bbox = _element_bbox_dict(element)
    if not _bbox_intersects_or_near(elem_bbox, change_bbox):
        return False

    if window_rect:
        wx, wy, ww, wh = window_rect
        cx = change_bbox["x"] + change_bbox["w"] / 2
        cy = change_bbox["y"] + change_bbox["h"] / 2
        margin = 12
        if not (wx - margin <= cx <= wx + ww + margin and wy - margin <= cy <= wy + wh + margin):
            return False

    return True


def _element_exploration_priority(
    element: Dict[str, Any],
    vlm_nav_scores: Dict[str, float],
) -> float:
    """Return the action ordering score for graph exploration."""
    name = str(
        element.get("name")
        or element.get("text")
        or element.get("vlm_element_name")
        or ""
    ).strip().lower()
    role = str(element.get("role") or element.get("tag") or "").strip().lower()
    uid = element.get("global_uid", "")

    base = vlm_nav_scores.get(uid)
    if base is None:
        base = _normalize_exploration_priority(
            element.get("vlm_exploration_priority", None),
            element.get("vlm_score", 0.5),
        )

    # Shallow toolbar actions are useful later, but in Logs they often open
    # transient dialogs and interrupt navigation coverage.
    if name in {"save", "export", "export logs"}:
        return min(base, 0.05)
    if name in {"search", "find"} and role in {"button", "toggle-button", "push-button"}:
        return min(base, 0.10)

    return base


def _visible_rect_for_click(
    obs: Dict[str, Any],
    app_name: str,
) -> Optional[tuple[int, int, int, int]]:
    window_rect = _current_window_rect(obs, app_name)
    screen_rect = _screen_rect_from_obs(obs)

    if window_rect and screen_rect:
        wx, wy, ww, wh = window_rect
        sx, sy, sw, sh = screen_rect
        x1 = max(wx, sx)
        y1 = max(wy, sy)
        x2 = min(wx + ww, sx + sw)
        y2 = min(wy + wh, sy + sh)
        if x2 > x1 and y2 > y1:
            return (x1, y1, x2 - x1, y2 - y1)
    return window_rect or screen_rect


def _screen_rect_from_obs(
    obs: Dict[str, Any],
) -> Optional[tuple[int, int, int, int]]:
    screenshot = obs.get("screenshot")
    if not screenshot:
        return None
    try:
        img = Image.open(BytesIO(screenshot))
        return (0, 0, int(img.width), int(img.height))
    except Exception:
        return None


def _coord_attr(node: ET.Element, suffix: str) -> tuple[int, int]:
    raw = ""
    for key, value in node.attrib.items():
        if key.endswith(suffix):
            raw = value
            break
    if not raw:
        return (-1, -1)
    match = re.match(r"\(?\s*(-?\d+)\s*,\s*(-?\d+)\s*\)?", raw)
    if not match:
        return (-1, -1)
    return int(match.group(1)), int(match.group(2))


def _state_attr_true(node: ET.Element, suffix: str) -> bool:
    for key, value in node.attrib.items():
        if key.endswith(suffix):
            return str(value).lower() == "true"
    return False


def _scroll_container_rect_for_click(
    obs: Dict[str, Any],
    app_name: str,
    fallback_rect: Optional[tuple[int, int, int, int]],
) -> Optional[tuple[int, int, int, int]]:
    """Return the visible scrollable content rect for wheel/PageDown actions."""
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return fallback_rect
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return fallback_rect

    candidates = _build_app_name_candidates(app_name)
    app_node = None
    for node in root.iter("application"):
        name = _normalize_app_name(node.get("name", "") or "")
        if _matches_candidate(name, candidates):
            app_node = node
            break
    if app_node is None:
        return fallback_rect

    best_rect: Optional[tuple[int, int, int, int]] = None
    best_score = float("-inf")
    for node in app_node.iter():
        tag = str(node.tag or "").lower()
        if tag not in {"scroll-pane", "viewport"}:
            continue
        if not _state_attr_true(node, "}visible") and not _state_attr_true(node, "visible"):
            continue
        if not _state_attr_true(node, "}showing") and not _state_attr_true(node, "showing"):
            continue
        x, y = _coord_attr(node, "}screencoord")
        w, h = _coord_attr(node, "}size")
        bbox = {"x": x, "y": y, "w": w, "h": h}
        clipped = _clip_bbox_to_rect(bbox, fallback_rect) if fallback_rect else bbox
        if not _valid_bbox_dict(clipped):
            continue
        area = clipped["w"] * clipped["h"]
        score = float(area)
        if tag == "scroll-pane":
            score += 100000.0
        if _state_attr_true(node, "}focused") or _state_attr_true(node, "focused"):
            score += 50000.0
        if score > best_score:
            best_score = score
            best_rect = (clipped["x"], clipped["y"], clipped["w"], clipped["h"])

    return best_rect or fallback_rect


def _element_bbox_dict(element: Dict[str, Any]) -> Dict[str, int]:
    return {
        "x": int(element.get("screen_x", 0) or 0),
        "y": int(element.get("screen_y", 0) or 0),
        "w": int(element.get("width", 0) or 0),
        "h": int(element.get("height", 0) or 0),
    }


def _bbox_center_in_rect(
    bbox: Dict[str, int],
    rect: Optional[tuple[int, int, int, int]],
    margin: int = 4,
) -> bool:
    if not rect or not _valid_bbox_dict(bbox):
        return True
    rx, ry, rw, rh = rect
    cx = bbox["x"] + bbox["w"] // 2
    cy = bbox["y"] + bbox["h"] // 2
    return (
        rx + margin <= cx <= rx + rw - margin
        and ry + margin <= cy <= ry + rh - margin
    )


def _clip_bbox_to_rect(
    bbox: Dict[str, int],
    rect: Optional[tuple[int, int, int, int]],
    margin: int = 4,
) -> Dict[str, int]:
    if not rect or not _valid_bbox_dict(bbox):
        return {}
    rx, ry, rw, rh = rect
    x1 = max(bbox["x"], rx + margin)
    y1 = max(bbox["y"], ry + margin)
    x2 = min(bbox["x"] + bbox["w"], rx + rw - margin)
    y2 = min(bbox["y"] + bbox["h"], ry + rh - margin)
    if x2 <= x1 or y2 <= y1:
        return {}
    return {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}


def _visible_click_bbox(
    bbox: Dict[str, int],
    rect: Optional[tuple[int, int, int, int]],
) -> Dict[str, int]:
    clipped = _clip_bbox_to_rect(bbox, rect)
    if not clipped:
        return {}
    if clipped["w"] < 12 or clipped["h"] < 12:
        return {}
    bbox_area = max(1, bbox["w"] * bbox["h"])
    clipped_area = clipped["w"] * clipped["h"]
    if clipped_area / bbox_area < 0.20 and clipped["h"] < 24:
        return {}
    return clipped


def _scroll_action_toward_bbox(
    bbox: Dict[str, int],
    rect: tuple[int, int, int, int],
    direction_override: str = "",
) -> Dict[str, Any]:
    rx, ry, rw, rh = rect
    target_cx = bbox["x"] + bbox["w"] // 2
    target_cy = bbox["y"] + bbox["h"] // 2
    if target_cy < ry:
        direction = "up"
        distance = ry - target_cy
        cy = ry + min(80, max(20, rh // 5))
    elif target_cy > ry + rh:
        direction = "down"
        distance = target_cy - (ry + rh)
        cy = ry + rh - min(80, max(20, rh // 5))
    elif target_cx < rx:
        direction = "left"
        distance = rx - target_cx
        cy = min(max(target_cy, ry + 20), ry + rh - 20)
    else:
        direction = "right"
        distance = target_cx - (rx + rw)
        cy = min(max(target_cy, ry + 20), ry + rh - 20)
    if direction_override:
        direction = direction_override
    cx = min(max(target_cx, rx + 20), rx + rw - 20)
    amount = max(8, min(20, int(distance / 80) + 8))
    return {
        "action_type": "SCROLL",
        "parameters": {
            "x": cx,
            "y": cy,
            "direction": direction,
            "amount": amount,
        },
    }


def _scroll_gap_to_rect(
    bbox: Dict[str, int],
    rect: Optional[tuple[int, int, int, int]],
) -> int:
    if not rect or not _valid_bbox_dict(bbox):
        return 0
    rx, ry, rw, rh = rect
    cx = bbox["x"] + bbox["w"] // 2
    cy = bbox["y"] + bbox["h"] // 2
    if cy < ry:
        return cy - ry
    if cy > ry + rh:
        return cy - (ry + rh)
    if cx < rx:
        return cx - rx
    if cx > rx + rw:
        return cx - (rx + rw)
    return 0


def _opposite_scroll_direction(direction: str) -> str:
    return {
        "up": "down",
        "down": "up",
        "left": "right",
        "right": "left",
    }.get(direction, "")


def _transient_popup_element_visible(
    obs: Dict[str, Any],
    element: Dict[str, Any],
) -> bool:
    """Return true when a popup/menu item is visible on the screen."""
    tag = str(
        element.get("top_layer_tag")
        or (element.get("extra") or {}).get("top_layer_tag", "")
        or ""
    ).lower()
    if tag not in {"menu", "popup-menu", "popover"}:
        return False
    bbox = _element_bbox_dict(element)
    return _bbox_center_in_rect(bbox, _screen_rect_from_obs(obs), margin=2)


def _recover_coords_via_scroll(
    env,
    element: Dict[str, Any],
    app_name: str,
    obs: Dict[str, Any],
) -> tuple[bool, Dict[str, Any], List[Dict[str, Any]]]:
    """D19: recover a registered-but-offscreen element's live coords by
    scrolling it into view, instead of failing coord-refresh -> hard reset.

    Root cause (design_decisions.md D19): the main loop refreshes element
    coords from the first-viewport a11y tree BEFORE scrolling the target into
    view. An element that is registered (carries a bbox from scroll-aggregated
    discovery) but currently below the fold is absent from that first tree, so
    the refresh fails and the element is abandoned via hard reset — the
    scroll-to-visible step never runs.

    This helper is called when the initial coord refresh fails. If the element
    carries a usable registered position, it invokes
    ``_ensure_element_visible_for_click`` (which scrolls toward the bbox and
    refreshes coords as each swipe lands). On success the element's live coords
    are populated and we can skip the hard reset entirely.

    Returns ``(recovered, obs, pre_scroll_actions)``. ``recovered`` is False
    when the element has no usable bbox or scrolling could not surface it, in
    which case the caller falls back to the existing hard-reset path.
    """
    bbox = _element_bbox_dict(element)
    # Need a real registered position to know where to scroll. A zero/empty
    # bbox means we have nothing to aim at -> let the caller hard reset.
    if not (bbox.get("w", 0) > 0 and bbox.get("h", 0) > 0):
        return False, obs, []
    try:
        visible_ok, obs, pre_scroll_actions = _ensure_element_visible_for_click(
            env=env,
            obs=obs,
            element=element,
            app_name=app_name,
        )
    except Exception as exc:  # defensive: scrolling must never crash the loop
        logger.debug("D19 coord recovery scroll raised: %s", exc)
        return False, obs, []
    if visible_ok:
        logger.info(
            "D19 coord recovery: scrolled offscreen '%s' into view; "
            "skipping hard reset",
            element.get("vlm_semantic_name")
            or element.get("name")
            or element.get("tag", "?"),
        )
    return bool(visible_ok), obs, pre_scroll_actions


def _ensure_element_visible_for_click(
    env,
    obs: Dict[str, Any],
    element: Dict[str, Any],
    app_name: str,
    max_scrolls: int = 5,
) -> tuple[bool, Dict[str, Any], List[Dict[str, Any]]]:
    """Scroll an offscreen a11y target into view before clicking it."""
    rect = _visible_rect_for_click(obs, app_name)
    bbox = _element_bbox_dict(element)
    if _transient_popup_element_visible(obs, element):
        element.pop("visible_click_bbox", None)
        return True, obs, []
    if _bbox_center_in_rect(bbox, rect):
        element.pop("visible_click_bbox", None)
        return True, obs, []
    clipped_click = _visible_click_bbox(bbox, rect)
    if clipped_click:
        element["visible_click_bbox"] = clipped_click
        logger.info(
            "Offscreen target '%s' has clickable visible intersection %s",
            element.get("vlm_semantic_name")
            or element.get("name")
            or element.get("text")
            or element.get("tag", "?"),
            clipped_click,
        )
        return True, obs, []
    if not rect:
        return False, obs, []

    scroll_rect = _scroll_container_rect_for_click(obs, app_name, rect)
    if scroll_rect != rect:
        logger.info(
            "Offscreen scroll using scroll container rect %s instead of window rect %s",
            scroll_rect,
            rect,
        )

    scroll_actions: List[Dict[str, Any]] = []
    direction_override = ""
    keyboard_scroll_key = ""
    for attempt in range(max_scrolls):
        gap_before = _scroll_gap_to_rect(bbox, scroll_rect or rect)
        if keyboard_scroll_key:
            action = {
                "action_type": "PRESS",
                "parameters": {"key": keyboard_scroll_key},
            }
            logger.info(
                "Offscreen target '%s' at %s; pressing %s (%d/%d)",
                element.get("vlm_semantic_name")
                or element.get("name")
                or element.get("text")
                or element.get("tag", "?"),
                bbox,
                keyboard_scroll_key,
                attempt + 1,
                max_scrolls,
            )
            keyboard_scroll_key = ""
        else:
            action = _scroll_action_toward_bbox(
                bbox,
                scroll_rect or rect,
                direction_override=direction_override,
            )
            direction_override = ""
            logger.info(
                "Offscreen target '%s' at %s; scrolling %s (%d/%d)",
                element.get("vlm_semantic_name")
                or element.get("name")
                or element.get("text")
                or element.get("tag", "?"),
                bbox,
                action.get("parameters", {}).get("direction", "?"),
                attempt + 1,
                max_scrolls,
            )
        try:
            _execute_action_sequence(env, action)
        except Exception as exc:
            logger.warning("Offscreen scroll failed: %s", exc)
            return False, obs, scroll_actions
        scroll_actions.append(action)
        time.sleep(0.5)
        obs = _get_obs_resilient(
            env,
            previous_obs=obs,
            require_a11y=bool(getattr(env, "require_a11y_tree", True)),
            attempts=1,
        )
        if not _refresh_element_coords(env, element, app_name):
            logger.info(
                "Offscreen scroll aborted for '%s': live coordinate refresh "
                "failed after scroll attempt; target surface is likely gone",
                element.get("vlm_semantic_name")
                or element.get("name")
                or element.get("text")
                or element.get("tag", "?"),
            )
            return False, obs, scroll_actions
        rect = _visible_rect_for_click(obs, app_name)
        scroll_rect = _scroll_container_rect_for_click(obs, app_name, rect)
        bbox = _element_bbox_dict(element)
        if _transient_popup_element_visible(obs, element):
            element.pop("visible_click_bbox", None)
            return True, obs, scroll_actions
        if _bbox_center_in_rect(bbox, rect):
            element.pop("visible_click_bbox", None)
            return True, obs, scroll_actions
        clipped_click = _visible_click_bbox(bbox, rect)
        if clipped_click:
            element["visible_click_bbox"] = clipped_click
            logger.info(
                "Offscreen target '%s' became partially clickable at %s",
                element.get("vlm_semantic_name")
                or element.get("name")
                or element.get("text")
                or element.get("tag", "?"),
                clipped_click,
            )
            return True, obs, scroll_actions
        gap_after = _scroll_gap_to_rect(bbox, scroll_rect or rect)
        direction = str(action.get("parameters", {}).get("direction", "") or "")
        if (
            attempt == 0
            and gap_before
            and gap_after
            and abs(gap_after) >= abs(gap_before)
        ):
            direction_override = _opposite_scroll_direction(direction)
            if direction_override:
                logger.info(
                    "Offscreen scroll made target no closer (%s -> %s); "
                    "trying opposite direction '%s'",
                    gap_before,
                    gap_after,
                    direction_override,
                )
        elif (
            gap_before
            and gap_after
            and abs(gap_after) >= abs(gap_before) - 2
            and not keyboard_scroll_key
        ):
            if gap_after > 0:
                keyboard_scroll_key = "pagedown"
            elif gap_after < 0:
                keyboard_scroll_key = "pageup"
            if keyboard_scroll_key:
                logger.info(
                    "Offscreen scroll still made no progress (%s -> %s); "
                    "trying keyboard %s",
                    gap_before,
                    gap_after,
                    keyboard_scroll_key,
                )
    return False, obs, scroll_actions


def _prepend_action_sequence(
    prefix: List[Dict[str, Any]],
    action: Any,
) -> Any:
    if not prefix:
        return action
    if isinstance(action, list):
        return list(prefix) + action
    return list(prefix) + [action]


def _append_action_sequence(
    action: Any,
    suffix: Dict[str, Any],
) -> Any:
    if isinstance(action, list):
        return action + [suffix]
    return [action, suffix]


def _refresh_element_coords(
    env,
    element: Dict[str, Any],
    app_name: str,
) -> bool:
    """Re-fetch the a11y tree and update *element*'s coordinates in-place.

    Matches the target element by ``(tag, name, text)``; for unnamed elements
    falls back to the closest positional match of the same tag.

    Returns True if coordinates were successfully refreshed.
    """
    preserve_execution_bbox = bool(element.get("preserve_execution_bbox"))
    if preserve_execution_bbox:
        logger.info(
            "Coord refresh: refreshing preserved execution bbox for %s '%s' (%s)",
            element.get("tag", ""),
            element.get("name") or element.get("text") or element.get("vlm_element_name", ""),
            element.get("execution_bbox_source", "vlm"),
        )

    try:
        a11y_xml = env.controller.get_accessibility_tree()
    except Exception as exc:
        logger.warning("Coord refresh: a11y fetch failed: %s", exc)
        return False

    if not a11y_xml:
        return False

    fused_or_deferred_identity = bool(
        element.get("vlm_discovered")
        or element.get("preserve_execution_bbox")
        or element.get("execution_bbox_source")
        or element.get("mapped_framework_id")
        or element.get("mapped_framework_name")
        or element.get("mapped_framework_text")
        or element.get("vlm_semantic_name")
        or element.get("a11y_bbox")
        or element.get("vlm_bbox")
    )
    fresh = filter_nodes_for_app(
        a11y_xml,
        app_name,
        include_offscreen=fused_or_deferred_identity,
    )
    if not fresh:
        return False
    scoped_fresh = _filter_fresh_elements_for_target_scope(fresh, element)
    if scoped_fresh is None:
        return False
    fresh = scoped_fresh

    tag = element.get("tag", "")
    name = element.get("name", "")
    text = element.get("text", "")
    old_cx = element["screen_x"] + element["width"] // 2
    old_cy = element["screen_y"] + element["height"] // 2
    strong_label_value = (
        name
        or text
        or element.get("vlm_semantic_name")
        or element.get("mapped_framework_name")
        or element.get("mapped_framework_text")
        or ""
    )
    has_strong_label = bool(str(strong_label_value).strip())
    strong_native_identity = bool((name or text).strip()) and not fused_or_deferred_identity

    # Primary match: same tag + name (or text for unnamed)
    best = None
    best_dist = float("inf")
    for fe in fresh:
        ft = getattr(fe, "tag", "")
        fn = getattr(fe, "name", "") or ""
        ftx = getattr(fe, "text", "") or ""
        fw = getattr(fe, "width", 0)
        fh = getattr(fe, "height", 0)
        if ft != tag or fw <= 0 or fh <= 0:
            continue

        if name and fn == name:
            fcx = getattr(fe, "screen_x", 0) + fw // 2
            fcy = getattr(fe, "screen_y", 0) + fh // 2
            dist = abs(fcx - old_cx) + abs(fcy - old_cy)
            if dist < best_dist:
                best = fe
                best_dist = dist
        elif not name and text and ftx == text:
            fcx = getattr(fe, "screen_x", 0) + fw // 2
            fcy = getattr(fe, "screen_y", 0) + fh // 2
            dist = abs(fcx - old_cx) + abs(fcy - old_cy)
            if dist < best_dist:
                best = fe
                best_dist = dist

    # Fallback for unnamed/textless: closest element with same tag
    if best is None and not name and not text:
        for fe in fresh:
            ft = getattr(fe, "tag", "")
            fw = getattr(fe, "width", 0)
            fh = getattr(fe, "height", 0)
            if ft != tag or fw <= 0 or fh <= 0:
                continue
            fcx = getattr(fe, "screen_x", 0) + fw // 2
            fcy = getattr(fe, "screen_y", 0) + fh // 2
            dist = abs(fcx - old_cx) + abs(fcy - old_cy)
            if dist < best_dist:
                best = fe
                best_dist = dist

    # Semantic fallback for VLM-labeled controls whose executable a11y node is
    # nameless or changes role after scrolling.  We exact-match the visible
    # label text, then click its actionable ancestor when a11y exposes one.
    if best is None and fused_or_deferred_identity:
        semantic_labels = {
            _normalize_identity(str(value or ""))
            for value in (
                element.get("vlm_semantic_name"),
                element.get("vlm_element_name"),
                element.get("mapped_framework_name"),
                element.get("mapped_framework_text"),
                name,
                text,
            )
            if str(value or "").strip()
        }
        if semantic_labels:
            best_visible: Optional[Dict[str, Any]] = None
            best_visible_bbox: Dict[str, int] = {}
            best_visible_dist = float("inf")
            visible_items = extract_all_visible_elements(a11y_xml, app_name)
            target_layer = _top_layer_signature(element)
            if target_layer:
                visible_items = [
                    item for item in visible_items
                    if _top_layer_signature(item) == target_layer
                ]
            for item in visible_items:
                item_label = _normalize_identity(
                    str(item.get("name") or item.get("text") or "")
                )
                if not item_label or item_label not in semantic_labels:
                    continue
                item_bbox = {
                    "x": int(item.get("x", 0) or 0),
                    "y": int(item.get("y", 0) or 0),
                    "w": int(item.get("w", 0) or 0),
                    "h": int(item.get("h", 0) or 0),
                }
                ancestor_bbox = item.get("actionable_ancestor_bbox")
                candidate_bbox = (
                    ancestor_bbox
                    if _valid_bbox_dict(ancestor_bbox)
                    else item_bbox
                )
                if not _valid_bbox_dict(candidate_bbox):
                    continue
                fcx = candidate_bbox["x"] + candidate_bbox["w"] // 2
                fcy = candidate_bbox["y"] + candidate_bbox["h"] // 2
                dist = abs(fcx - old_cx) + abs(fcy - old_cy)
                if dist < best_visible_dist:
                    best_visible = item
                    best_visible_bbox = dict(candidate_bbox)
                    best_visible_dist = dist

            if best_visible is not None and _valid_bbox_dict(best_visible_bbox):
                logger.info(
                    "Coord refresh: recovered semantic label '%s' via "
                    "visible a11y label/ancestor (tag=%s, dist=%s)",
                    element.get("vlm_semantic_name") or name or text,
                    best_visible.get("tag", ""),
                    int(best_visible_dist),
                )
                element["screen_x"] = int(best_visible_bbox["x"])
                element["screen_y"] = int(best_visible_bbox["y"])
                element["width"] = int(best_visible_bbox["w"])
                element["height"] = int(best_visible_bbox["h"])
                ancestor_bbox = best_visible.get("actionable_ancestor_bbox")
                if _valid_bbox_dict(ancestor_bbox):
                    element["actionable_ancestor_bbox"] = ancestor_bbox
                    element["actionable_ancestor_tag"] = best_visible.get(
                        "actionable_ancestor_tag", ""
                    )
                    element["actionable_ancestor_name"] = best_visible.get(
                        "actionable_ancestor_name", ""
                    )
                    element["actionable_ancestor_selected"] = bool(
                        best_visible.get("actionable_ancestor_selected", False)
                    )
                    element["actionable_ancestor_checked"] = bool(
                        best_visible.get("actionable_ancestor_checked", False)
                    )
                    element["actionable_ancestor_has_child_control"] = bool(
                        best_visible.get(
                            "actionable_ancestor_has_child_control", False
                        )
                    )
                    element["actionable_ancestor_child_control_tags"] = (
                        best_visible.get(
                            "actionable_ancestor_child_control_tags", []
                        )
                    )
                    element["execution_bbox_source"] = (
                        element.get("execution_bbox_source")
                        or "a11y_label_ancestor"
                    )
                return True

    # Contextual fallback for VLM/a11y fused controls.  Their visible semantic
    # label may differ from the executable a11y control name; e.g. a VLM
    # candidate "Wired Settings Toggle Button" maps to a nameless
    # toggle-button while nearby text says "Wired".  In that case, prefer the
    # same mapped role/tag near the old execution bbox instead of failing the
    # whole traversal on a label mismatch.
    allow_role_bbox_fallback = not has_strong_label
    if best is None and allow_role_bbox_fallback and (
        element.get("vlm_discovered")
        or element.get("mapped_framework_id")
        or element.get("a11y_bbox")
        or element.get("vlm_bbox")
    ):
        preferred_tags = {
            str(element.get("mapped_framework_tag", "") or ""),
            str(element.get("mapped_framework_role", "") or ""),
        }
        preferred_tags = {t for t in preferred_tags if t}
        if not preferred_tags:
            preferred_tags = {t for t in (tag, element.get("role", "")) if t}

        old_bbox = {
            "x": int(element.get("screen_x", 0) or 0),
            "y": int(element.get("screen_y", 0) or 0),
            "w": int(element.get("width", 0) or 0),
            "h": int(element.get("height", 0) or 0),
        }
        max_dist = max(90, old_bbox["w"] * 3, old_bbox["h"] * 3)
        best_score = float("-inf")
        for fe in fresh:
            ft = getattr(fe, "tag", "")
            fr = getattr(fe, "role", ft)
            fw = getattr(fe, "width", 0)
            fh = getattr(fe, "height", 0)
            if fw <= 0 or fh <= 0:
                continue
            if ft not in preferred_tags and fr not in preferred_tags:
                continue
            fb = {
                "x": getattr(fe, "screen_x", 0),
                "y": getattr(fe, "screen_y", 0),
                "w": fw,
                "h": fh,
            }
            fcx = fb["x"] + fw // 2
            fcy = fb["y"] + fh // 2
            dist = abs(fcx - old_cx) + abs(fcy - old_cy)
            iou = _bbox_iou(old_bbox, fb)
            if iou < 0.15 and dist > max_dist:
                continue
            score = iou * 1000.0 - dist
            if score > best_score:
                best = fe
                best_score = score
                best_dist = dist

        if best is not None:
            logger.info(
                "Coord refresh: recovered VLM/a11y fused control '%s' "
                "via role/bbox match (tag=%s, dist=%s)",
                element.get("vlm_element_name") or name or text,
                getattr(best, "tag", ""),
                int(best_dist),
            )

    if best is None:
        if strong_native_identity:
            logger.warning(
                "Coord refresh: no exact live match for named %s '%s'; "
                "refusing role/bbox fallback",
                tag, name or text,
            )
        logger.warning(
            "Coord refresh: no match for %s '%s' in fresh a11y tree",
            tag, name or text,
        )
        return False

    best_extra = getattr(best, "extra", {}) or {}
    new_x = getattr(best, "screen_x", 0)
    new_y = getattr(best, "screen_y", 0)
    new_w = getattr(best, "width", 0)
    new_h = getattr(best, "height", 0)
    if preserve_execution_bbox:
        element["a11y_bbox"] = {
            "x": int(new_x or 0),
            "y": int(new_y or 0),
            "w": int(new_w or 0),
            "h": int(new_h or 0),
        }
        live_ancestor = best_extra.get("actionable_ancestor_bbox")
        if _valid_bbox_dict(live_ancestor):
            new_x = int(live_ancestor.get("x", 0) or 0)
            new_y = int(live_ancestor.get("y", 0) or 0)
            new_w = int(live_ancestor.get("w", 0) or 0)
            new_h = int(live_ancestor.get("h", 0) or 0)
            element["execution_bbox_source"] = (
                element.get("execution_bbox_source") or "a11y_ancestor_row"
            )

    dx = abs(element["screen_x"] - new_x)
    dy = abs(element["screen_y"] - new_y)
    if dx > 0 or dy > 0:
        logger.info(
            "Coord refresh: %s '%s' moved (%+d, %+d) to (%d,%d) %dx%d",
            tag, name or text,
            new_x - element["screen_x"], new_y - element["screen_y"],
            new_x, new_y, new_w, new_h,
        )
    element["screen_x"] = new_x
    element["screen_y"] = new_y
    element["width"] = new_w
    element["height"] = new_h
    if best_extra.get("actionable_ancestor_bbox"):
        element["actionable_ancestor_bbox"] = best_extra.get("actionable_ancestor_bbox")
        element["actionable_ancestor_tag"] = best_extra.get("actionable_ancestor_tag", "")
        element["actionable_ancestor_name"] = best_extra.get("actionable_ancestor_name", "")
        element["actionable_ancestor_selected"] = bool(
            best_extra.get("actionable_ancestor_selected", False)
        )
        element["actionable_ancestor_checked"] = bool(
            best_extra.get("actionable_ancestor_checked", False)
        )
        element["actionable_ancestor_has_child_control"] = bool(
            best_extra.get("actionable_ancestor_has_child_control", False)
        )
        element["actionable_ancestor_child_control_tags"] = best_extra.get(
            "actionable_ancestor_child_control_tags", []
        )
    if best_extra.get("top_layer_tag"):
        element.setdefault("extra", {}).update({
            "top_layer_tag": best_extra.get("top_layer_tag", ""),
            "top_layer_name": best_extra.get("top_layer_name", ""),
            "top_layer_modal": bool(best_extra.get("top_layer_modal", False)),
            "top_layer_depth": int(best_extra.get("top_layer_depth", 0) or 0),
            "top_layer_bbox": best_extra.get("top_layer_bbox", {}),
        })
        element["top_layer_tag"] = best_extra.get("top_layer_tag", "")
        element["top_layer_name"] = best_extra.get("top_layer_name", "")
        element["top_layer_modal"] = bool(best_extra.get("top_layer_modal", False))
        element["top_layer_depth"] = int(best_extra.get("top_layer_depth", 0) or 0)
        element["top_layer_bbox"] = best_extra.get("top_layer_bbox", {})
    return True


_LEFT_BIASED_ROW_CLICK_TAGS = {
    "toggle-button", "radio-button", "check-box", "list-item", "tree-item",
    "row", "menu-item",
}

_VLM_CLICK_REGION_CHOICES = {"left", "center", "right"}
_VLM_CLICK_REGION_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_VLM_CLICK_REGION_MAX_ROWS_PER_CALL = 16


def _row_like_click_region_candidate(
    element: Dict[str, Any],
    bbox: Dict[str, Any],
) -> bool:
    tag = str(element.get("tag") or element.get("role") or "").strip().lower()
    if tag not in _LEFT_BIASED_ROW_CLICK_TAGS:
        return False
    if not _valid_bbox_dict(bbox):
        return False
    w = int(bbox.get("w", 0) or 0)
    h = int(bbox.get("h", 0) or 0)
    return h > 0 and w >= 120 and h <= 32 and (w / max(1, h)) >= 5.0


def _row_click_region_point(
    bbox: Dict[str, Any],
    region: str,
) -> Optional[tuple[int, int]]:
    if not _valid_bbox_dict(bbox):
        return None
    region = str(region or "").strip().lower()
    if region not in _VLM_CLICK_REGION_CHOICES:
        return None
    x = int(bbox.get("x", 0) or 0)
    y = int(bbox.get("y", 0) or 0)
    w = int(bbox.get("w", 0) or 0)
    h = int(bbox.get("h", 0) or 0)
    pad = max(8, min(18, h // 2 + 3))
    if region == "left":
        cx = x + pad
    elif region == "right":
        cx = x + max(1, w - pad)
    else:
        cx = x + max(1, w // 2)
    return cx, y + max(1, h // 2)


def _left_biased_row_click_point(
    element: Dict[str, Any],
    bbox: Dict[str, Any],
) -> Optional[tuple[int, int]]:
    """Click the leading glyph/text area for wide, short row-like controls."""
    if not _row_like_click_region_candidate(element, bbox):
        return None

    # GTK tree/radio/check rows often expose the whole row as the bbox while
    # the actionable disclosure/radio/check glyph is close to the left edge.
    return _row_click_region_point(bbox, "left")


def _vlm_row_click_region_point(
    element: Dict[str, Any],
    bbox: Dict[str, Any],
) -> Optional[tuple[int, int]]:
    if not _row_like_click_region_candidate(element, bbox):
        return None
    region = str(element.get("vlm_click_region", "") or "").strip().lower()
    if region not in _VLM_CLICK_REGION_CHOICES:
        return None
    return _row_click_region_point(bbox, region)


def _build_action(
    agent,
    env,
    obs: Dict[str, Any],
    element: Dict[str, Any],
    app_name: str,
    all_elements: Optional[List[Dict[str, Any]]] = None,
) -> tuple[Any, str]:
    """Decide what action to perform on *element*.

    For input fields (D9): generate a compound action ``[CLICK, TYPE, ...]``.
    For regular elements: ask the LLM for the appropriate action type.

    Returns ``(action, element_label)`` where ``action`` can be a dict or list.
    """
    tag = element.get("tag", "")
    name = element.get("name", "")
    text = element.get("text", "")
    window_rect = _current_window_rect(obs, app_name)
    visible_exec_bbox = element.get("visible_click_bbox")
    exec_bbox = (
        visible_exec_bbox
        if _valid_bbox_dict(visible_exec_bbox)
        else (
        _a11y_ancestor_bbox_for_candidate(element)
        if _should_use_a11y_ancestor_bbox_for_direct_action(element, window_rect)
        else {}
        )
    )
    if exec_bbox:
        cx = exec_bbox["x"] + exec_bbox["w"] // 2
        cy = exec_bbox["y"] + exec_bbox["h"] // 2
        element["last_execution_bbox_source"] = (
            "visible_click_bbox"
            if _valid_bbox_dict(visible_exec_bbox)
            else "actionable_ancestor_bbox"
        )
        element["last_execution_bbox"] = exec_bbox
    else:
        cx = element["screen_x"] + element["width"] // 2
        cy = element["screen_y"] + element["height"] // 2

    click_bbox = exec_bbox or {
        "x": int(element.get("screen_x", 0) or 0),
        "y": int(element.get("screen_y", 0) or 0),
        "w": int(element.get("width", 0) or 0),
        "h": int(element.get("height", 0) or 0),
    }
    row_point = _vlm_row_click_region_point(element, click_bbox)
    if row_point:
        cx, cy = row_point
        element["last_execution_click_point_source"] = (
            f"vlm_row_region:{element.get('vlm_click_region')}"
        )
    else:
        row_point = _left_biased_row_click_point(element, click_bbox)
        if row_point:
            cx, cy = row_point
            element["last_execution_click_point_source"] = "row_left_glyph_fallback"

    # Resolve overlapping bounding boxes (e.g. menu-bar vs toolbar)
    if all_elements and not exec_bbox and not row_point:
        cx, cy = _resolve_bbox_overlap(element, cx, cy, all_elements)

    display_name = element.get("vlm_semantic_name") or name or text
    label = f"{tag}: {display_name}" if display_name else f"{tag}: {text}"

    if element.get("is_input_field"):
        # Discovery-phase guard: an input field is a *modifying* affordance
        # (rename, form entry, ...). Typing into it changes app state, which
        # violates the "discover pages, don't operate features" principle.
        # Only type when the VLM has explicitly authorised input for this
        # element:
        #   • search probes — controlled queries used to *discover* more pages
        #     (handled by the dedicated _execute_search_probe_action path), or
        #   • an explicit vlm_input_text the VLM decided to enter.
        # Otherwise return None so the caller marks the field as discovered and
        # skips it WITHOUT clicking or typing (per design: "完全不碰").
        # When search probing is disabled, a search-box candidate must NOT type
        # even if the VLM supplied vlm_input_text — searching is off entirely.
        _is_search_box = bool(element.get("is_search_probe_candidate"))
        _vlm_text = str(element.get("vlm_input_text", "") or "").strip()
        if _is_search_probe_element(element) or (
            _vlm_text and not (_is_search_box and not SEARCH_PROBE_ENABLED)
        ):
            return _build_compound_input_action(element, cx, cy), f"Type into {label}"
        return None, f"input field (discover-only, not operated): {label}"

    # Non-click interactions predicted by the VLM (right-click context menus,
    # double-click open, hover-driven submenus). Defaults to "click".
    interaction_kind = _normalize_interaction_kind(
        element.get("vlm_interaction_kind", "")
    )
    if interaction_kind == _NO_OP_INTERACTION_KIND:
        # A no_op element should have been filtered out before reaching here
        # (see the VLM-skip loop).  If one slips through, fall back to a click
        # rather than emitting an invalid action, but flag it for diagnosis.
        logger.warning(
            "no_op element reached _build_action (should have been skipped): %s",
            label,
        )
        interaction_kind = "click"
    if interaction_kind == "right_click":
        return (
            {"action_type": "RIGHT_SINGLE", "parameters": {"x": cx, "y": cy}},
            f"Right-click {label}",
        )
    if interaction_kind == "double_click":
        return (
            {"action_type": "LEFT_DOUBLE", "parameters": {"x": cx, "y": cy}},
            f"Double-click {label}",
        )
    if interaction_kind == "hover":
        return (
            {"action_type": "HOVER",
             "parameters": {"x": cx, "y": cy, "dwell_ms": 700}},
            f"Hover {label}",
        )
    if interaction_kind == "both":
        # Hover reveals a submenu AND click performs an action: record both.
        return (
            [
                {"action_type": "HOVER",
                 "parameters": {"x": cx, "y": cy, "dwell_ms": 700}},
                {"action_type": "CLICK",
                 "parameters": {"button": "left", "x": cx, "y": cy}},
            ],
            f"Hover+click {label}",
        )

    # Regular click action 鈥?use centre of the element
    click_action = {
        "action_type": "CLICK",
        "parameters": {"button": "left", "x": cx, "y": cy},
    }
    return click_action, f"Click {label}"


def _build_compound_input_action(
    element: Dict[str, Any], cx: int, cy: int
) -> List[Dict]:
    """Build a compound ``[CLICK, TYPE, 鈥`` for a text-input field (D9)."""
    input_text = _input_text_for_element(element)

    actions = [
        {"action_type": "CLICK", "parameters": {"button": "left", "x": cx, "y": cy}},
        {"action_type": "TYPE", "parameters": {"text": input_text}},
    ]

    logger.info(
        "Compound action: field='%s', text='%s' (source=dictionary)",
        element.get("name", ""), input_text,
    )
    return actions


# 鈹€鈹€ Action execution 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _input_text_for_element(element: Dict[str, Any]) -> str:
    candidates = _normalize_query_candidates(element.get("query_candidates", []))
    if bool(element.get("is_search_probe_candidate", False)) and candidates:
        return candidates[0]
    vlm_text = str(element.get("vlm_input_text", "") or "").strip()
    if vlm_text:
        return vlm_text

    name_lower = " ".join(
        str(element.get(key, "") or "").lower()
        for key in ("name", "text", "vlm_semantic_name", "tag", "role")
    )
    input_text = INPUT_DEFAULTS.get("default", "hello world")
    for key, value in INPUT_DEFAULTS.items():
        if key != "default" and key in name_lower:
            input_text = value
            break
    return input_text


def _is_search_probe_element(element: Dict[str, Any]) -> bool:
    if not SEARCH_PROBE_ENABLED:
        # Search probing disabled (D14 extension): never treat a search box as
        # a probe target, so it falls through the input-field guard to the
        # "discover-only, not operated" path (discovered + marked visited, but
        # never typed into).
        return False
    return bool(
        element.get("is_input_field")
        and element.get("is_search_probe_candidate")
        and _normalize_query_candidates(element.get("query_candidates", []))
    )


def _click_point_from_action(action: Any, element: Dict[str, Any]) -> tuple[int, int]:
    if isinstance(action, list):
        for item in action:
            if isinstance(item, dict) and item.get("action_type") == "CLICK":
                params = item.get("parameters", {})
                return int(params.get("x", 0) or 0), int(params.get("y", 0) or 0)
    if isinstance(action, dict) and action.get("action_type") == "CLICK":
        params = action.get("parameters", {})
        return int(params.get("x", 0) or 0), int(params.get("y", 0) or 0)
    return (
        int(element.get("screen_x", 0) or 0) + int(element.get("width", 0) or 0) // 2,
        int(element.get("screen_y", 0) or 0) + int(element.get("height", 0) or 0) // 2,
    )


def _build_search_probe_action(cx: int, cy: int, query: str) -> List[Dict[str, Any]]:
    return [
        {"action_type": "CLICK", "parameters": {"button": "left", "x": cx, "y": cy}},
        {"action_type": "HOTKEY", "parameters": {"keys": ["ctrl", "a"]}},
        {"action_type": "PRESS", "parameters": {"key": "backspace"}},
        {"action_type": "TYPE", "parameters": {"text": query}},
        {
            "action_type": "WAIT",
            "parameters": {"seconds": SEARCH_PROBE_WAIT_S, "reason": "search_probe_results"},
        },
    ]


def _a11y_text_blob(obs: Dict[str, Any]) -> str:
    return re.sub(r"\s+", " ", str(obs.get("accessibility_tree", "") or "")).lower()


def _search_probe_has_result(
    before_obs: Dict[str, Any],
    after_obs: Dict[str, Any],
    query: str,
) -> bool:
    blob = _a11y_text_blob(after_obs)
    if not blob:
        return False
    if any(
        marker in blob
        for marker in (
            "no results", "no matches", "not found", "nothing found",
            "no clocks", "no alarms", "empty",
        )
    ):
        return False
    tokens = [t for t in re.split(r"[^a-zA-Z0-9]+", query.lower()) if len(t) >= 3]
    if tokens and any(token in blob for token in tokens):
        return True
    before_id = (
        StateGraph.compute_visual_state_id(before_obs.get("screenshot"))
        if before_obs.get("screenshot")
        else ""
    )
    after_id = (
        StateGraph.compute_visual_state_id(after_obs.get("screenshot"))
        if after_obs.get("screenshot")
        else ""
    )
    return bool(before_id and after_id and before_id != after_id)


def _execute_search_probe_action(
    env,
    previous_obs: Dict[str, Any],
    element: Dict[str, Any],
    base_action: Any,
) -> tuple[Any, Optional[Dict[str, Any]], Dict[str, Any]]:
    """Try VLM-suggested search queries and keep only the first successful one."""
    queries = _normalize_query_candidates(element.get("query_candidates", []))
    if not queries:
        return base_action, None, {}

    cx, cy = _click_point_from_action(base_action, element)
    last_action: Any = base_action
    last_obs: Optional[Dict[str, Any]] = None
    attempted: List[str] = []
    for query in queries:
        attempted.append(query)
        action = _build_search_probe_action(cx, cy, query)
        logger.info("Search probe: trying query '%s'", query)
        _execute_action_sequence(env, action)
        obs = _get_obs_resilient(
            env,
            previous_obs=previous_obs,
            require_a11y=bool(getattr(env, "require_a11y_tree", True)),
            attempts=1,
        )
        last_action = action
        last_obs = obs
        if _search_probe_has_result(previous_obs, obs, query):
            element["search_probe_selected_query"] = query
            element["search_probe_attempted_queries"] = attempted
            logger.info("Search probe: query '%s' produced visible results", query)
            return action, obs, {
                "enabled": True,
                "selected_query": query,
                "attempted_queries": attempted,
                "success": True,
                "success_criteria": element.get("search_success_criteria", ""),
            }
        logger.info("Search probe: query '%s' produced no visible result", query)

    element["search_probe_attempted_queries"] = attempted
    return last_action, last_obs, {
        "enabled": True,
        "selected_query": "",
        "attempted_queries": attempted,
        "success": False,
        "success_criteria": element.get("search_success_criteria", ""),
    }


def _execute_action_sequence(env, action) -> None:
    """Execute a single action dict or a list of action dicts."""
    if isinstance(action, list):
        for a in action:
            _execute_one_action(env, a)
    else:
        _execute_one_action(env, action)


def _execute_one_action(env, action: Dict[str, Any]) -> None:
    if isinstance(action, dict) and action.get("action_type") == "WAIT":
        params = action.get("parameters", {})
        time.sleep(_bounded_wait_seconds(params.get("seconds", 0), default=0.5))
        return
    env.controller.execute_gui_action(action)
    time.sleep(0.5)


def _bounded_wait_seconds(value: Any, default: float = TRANSITION_EXTRA_WAIT_DEFAULT_S) -> float:
    try:
        seconds = float(value)
    except Exception:
        seconds = default
    if seconds <= 0:
        seconds = default
    return min(seconds, TRANSITION_EXTRA_WAIT_MAX_S)


# 鈹€鈹€ Reverse-inference edge semantics (Phase 5) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _get_semantic_description(
    agent,
    before_screenshot_path: str,
    after_screenshot_path: str,
    element_label: str,
    action: Any,
    app_name: str,
) -> tuple[str, int, int]:
    """Call the reverse-inference pipeline to get a semantic description.

    Returns (description, prompt_tokens, completion_tokens).
    Falls back to the element label if reverse inference fails.
    """
    if not before_screenshot_path or not after_screenshot_path:
        return element_label, 0, 0

    action_main = action[0] if isinstance(action, list) else action
    action_type = action_main.get("action_type", "CLICK") if isinstance(action_main, dict) else "CLICK"
    action_json_str = json.dumps(action_main) if isinstance(action_main, dict) else "{}"

    traj_step = {
        "action_type": action_type,
        "action_json": action_json_str,
        "screen_before": before_screenshot_path,
        "screen_after": after_screenshot_path,
    }

    try:
        results = _process_trajectory_raw(
            [traj_step], app_name, agent=agent,
            screenshot_dir=os.path.dirname(before_screenshot_path),
        )
        if results and len(results) > 0:
            r = results[0]
            pt = r.get("reverse_prompt_token", 0)
            ct = r.get("reverse_completion_token", 0)
            desc = r.get("high_level_instruction", "")
            if desc:
                return desc, pt, ct
            return element_label, pt, ct
    except Exception as e:
        logger.debug("Reverse inference failed: %s", e)

    return element_label, 0, 0


# 鈹€鈹€ Pixel-diff transition analysis (replaces _get_semantic_description) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€

# Pixel-diff: minimum changed-area fraction to be considered meaningful
_DIFF_THRESHOLD = 30  # per-channel intensity
_DIFF_PAD_PX = 20     # padding around bounding box
_SELF_LOOP_DIFF_MIN_PIXELS = 100
_SELF_LOOP_DIFF_MIN_FRACTION = 0.0001
_SELF_LOOP_DIFF_IGNORE_TOP_PX = 32
_COORD_REFRESH_FAIL_LIMIT = 2


def _compute_pixel_diff_region(
    before_bytes: bytes,
    after_bytes: bytes,
    threshold: int = _DIFF_THRESHOLD,
    padding: int = _DIFF_PAD_PX,
) -> tuple[Optional[np.ndarray], Optional[tuple]]:
    """Compute pixel diff between before/after screenshots.

    Returns ``(annotated_image_array, bbox)`` where *annotated_image_array*
    is the after-image with a red rectangle drawn around the changed region
    (as a numpy array suitable for ``agent.predict_mm``), and *bbox* is
    ``(x1, y1, x2, y2)``.  Returns ``(None, None)`` when no change is
    detected.
    """
    try:
        img_before = Image.open(BytesIO(before_bytes)).convert("RGB")
        img_after = Image.open(BytesIO(after_bytes)).convert("RGB")
    except Exception:
        return None, None

    # Resize to same dimensions if needed
    if img_before.size != img_after.size:
        img_before = img_before.resize(img_after.size)

    arr_b = np.array(img_before, dtype=np.int16)
    arr_a = np.array(img_after, dtype=np.int16)
    diff = np.abs(arr_a - arr_b)
    mask = np.max(diff, axis=2) > threshold

    if not mask.any():
        return None, None

    rows = np.where(np.any(mask, axis=1))[0]
    cols = np.where(np.any(mask, axis=0))[0]
    y1 = max(0, int(rows[0]) - padding)
    y2 = min(img_after.height, int(rows[-1]) + padding)
    x1 = max(0, int(cols[0]) - padding)
    x2 = min(img_after.width, int(cols[-1]) + padding)

    # NOTE: the red diff-rectangle is intentionally NOT drawn anymore.
    # Visualization (setting, 2026-06-03) showed the min-bounding-box over
    # changed pixels covered 49-59% of the screen on real page transitions
    # (framing the whole window = zero focus value) and sprawled over
    # scattered hover/cursor noise on no-ops (actively misleading the VLM
    # into "new_page"). The VLM judges the transition by comparing the clean
    # BEFORE/AFTER pair directly. The bbox is still returned for callers that
    # only need to know a change occurred / where it roughly is.
    return np.array(img_after), (x1, y1, x2, y2)


def _compute_self_loop_visual_change(
    before_bytes: Optional[bytes],
    after_bytes: Optional[bytes],
    threshold: int = _DIFF_THRESHOLD,
    padding: int = _DIFF_PAD_PX,
) -> Optional[Dict[str, Any]]:
    """Return diff metadata when a structural self-loop changed pixels.

    The top desktop chrome is ignored to avoid false positives from clock or
    screen-recording indicators changing while the app surface itself did not.
    """
    if not before_bytes or not after_bytes:
        return None
    try:
        img_before = Image.open(BytesIO(before_bytes)).convert("RGB")
        img_after = Image.open(BytesIO(after_bytes)).convert("RGB")
    except Exception:
        return None

    if img_before.size != img_after.size:
        img_before = img_before.resize(img_after.size)

    arr_b = np.array(img_before, dtype=np.int16)
    arr_a = np.array(img_after, dtype=np.int16)
    diff = np.abs(arr_a - arr_b)
    mask = np.max(diff, axis=2) > threshold
    if _SELF_LOOP_DIFF_IGNORE_TOP_PX > 0:
        mask[: min(_SELF_LOOP_DIFF_IGNORE_TOP_PX, mask.shape[0]), :] = False

    changed_pixels = int(mask.sum())
    total_pixels = int(mask.shape[0] * mask.shape[1])
    changed_fraction = changed_pixels / total_pixels if total_pixels else 0.0
    if (
        changed_pixels < _SELF_LOOP_DIFF_MIN_PIXELS
        or changed_fraction < _SELF_LOOP_DIFF_MIN_FRACTION
    ):
        return None

    rows = np.where(np.any(mask, axis=1))[0]
    cols = np.where(np.any(mask, axis=0))[0]
    if rows.size == 0 or cols.size == 0:
        return None

    y1 = max(0, int(rows[0]) - padding)
    y2 = min(img_after.height, int(rows[-1]) + padding)
    x1 = max(0, int(cols[0]) - padding)
    x2 = min(img_after.width, int(cols[-1]) + padding)
    bbox_width = max(0, x2 - x1)
    bbox_height = max(0, y2 - y1)
    bbox_area = int(bbox_width * bbox_height)
    bbox_fraction = bbox_area / total_pixels if total_pixels else 0.0
    changed_density = changed_pixels / bbox_area if bbox_area else 0.0
    return {
        "bbox": [x1, y1, x2, y2],
        "bbox_area": bbox_area,
        "bbox_fraction": round(bbox_fraction, 6),
        "changed_pixels": changed_pixels,
        "changed_fraction": round(changed_fraction, 6),
        "changed_density": round(changed_density, 6),
        "threshold": threshold,
    }


def _get_transition_analysis(
    agent,
    before_screenshot_bytes: Optional[bytes],
    after_screenshot_bytes: Optional[bytes],
    element_label: str,
    app_name: str,
    next_element: Optional[Dict[str, Any]] = None,
) -> tuple[str, bool, str, int, int, bool, Optional[bool], str, str, bool, bool, str, str, Dict[str, Any], bool, float, str]:
    """Analyse a UI transition via pixel-diff + single LLM call.

    Combines transition semantics, direct-continue judgment, graph-node
    decision, and screenshot usability into one call:
    1. **action_matched** 鈥?did the click hit the intended element?
    2. **semantic_description** 鈥?what the action accomplished
    3. **can_continue** 鈥?is it safe to skip backtrack?
    4. **page_description** 鈥?functional summary of the new state
    5. **should_create_node** 鈥?whether the visual state is graph-worthy
    6. **screenshot_usable / should_explore** 鈥?whether the screenshot is
       usable for screenshot-grounded GUI-agent trajectory collection

    Returns ``(semantic_desc, can_continue, page_description,
    prompt_tokens, completion_tokens, action_matched, should_create_node,
    node_decision_reason, state_change_type, screenshot_usable,
    should_explore, visual_unusable_reason, visible_content_summary,
    semantic_repair, needs_additional_wait, wait_seconds, wait_reason)``.
    """
    if not before_screenshot_bytes or not after_screenshot_bytes:
        return element_label, False, "", 0, 0, True, False, "", "no_op", False, False, "missing screenshot", "", {}, False, 0.0, ""

    # Compute pixel diff
    annotated, bbox = _compute_pixel_diff_region(
        before_screenshot_bytes, after_screenshot_bytes,
    )
    if annotated is None or bbox is None:
        # No visual change 鈥?self-loop, no LLM needed
        return element_label, True, "", 0, 0, True, False, "no visual change", "no_op", True, False, "", "", {}, False, 0.0, ""

    x1, y1, x2, y2 = bbox

    # Build image list: [before, after_with_diff_rect]
    before_arr = np.array(
        Image.open(BytesIO(before_screenshot_bytes)).convert("RGB")
    )
    image_list = [before_arr, annotated]

    # Build prompt
    if next_element is not None:
        next_label = next_element.get("tag", "") + ": " + (
            next_element.get("name", "") or next_element.get("text", "")
        )
        next_x = next_element["screen_x"] + next_element["width"] // 2
        next_y = next_element["screen_y"] + next_element["height"] // 2
        prompt = TRANSITION_ANALYSIS_PROMPT.format(
            os_type="ubuntu",
            app_name=app_name,
            element_label=element_label,
            x1=x1, y1=y1, x2=x2, y2=y2,
            next_element_label=next_label,
            next_x=next_x, next_y=next_y,
        )
    else:
        prompt = TRANSITION_ANALYSIS_PROMPT_NO_NEXT.format(
            os_type="ubuntu",
            app_name=app_name,
            element_label=element_label,
            x1=x1, y1=y1, x2=x2, y2=y2,
        )

    try:
        response, pt, ct, _ = agent.predict_mm(prompt, image_list)
        parsed = agent.parse_json(response)
        if parsed is None:
            return element_label, False, "", pt, ct, True, None, "parse failed", "unknown", True, True, "", "", {}, False, 0.0, ""

        def _json_bool(value, default=False):
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "yes", "1"}:
                    return True
                if lowered in {"false", "no", "0"}:
                    return False
            return default

        desc = parsed.get("semantic_description", "") or element_label
        can_cont = _json_bool(parsed.get("can_continue", False), False)
        page_desc = parsed.get("page_description", "")
        matched = _json_bool(parsed.get("action_matched", True), True)
        mismatch_reason = str(parsed.get("mismatch_reason", "") or "")
        corrected_name = str(
            parsed.get("actual_element_name")
            or parsed.get("corrected_element_name")
            or ""
        ).strip()
        corrected_category = str(
            parsed.get("actual_element_category")
            or parsed.get("corrected_element_category")
            or ""
        ).strip().lower()
        if corrected_category not in {"navigation", "shallow", "display", "dangerous", "unknown"}:
            corrected_category = "unknown" if corrected_name else ""
        corrected_reason = str(
            parsed.get("actual_element_reason")
            or parsed.get("corrected_element_reason")
            or ""
        ).strip()
        actual_function = str(parsed.get("actual_element_function", "") or "").strip()
        no_op_reason = str(parsed.get("no_op_or_mismatch_reason", "") or "").strip()
        semantic_repair: Dict[str, Any] = {}
        if corrected_name:
            semantic_repair = {
                "corrected_element_name": corrected_name,
                "corrected_element_category": corrected_category or "unknown",
                "corrected_element_reason": corrected_reason or mismatch_reason,
                "actual_element_function": actual_function,
                "no_op_or_mismatch_reason": no_op_reason,
                "mismatch_reason": mismatch_reason,
            }
        raw_should_create = parsed.get("should_create_node", None)
        should_create_node = (
            None
            if raw_should_create is None
            else _json_bool(raw_should_create, True)
        )
        node_decision_reason = str(parsed.get("node_decision_reason", "") or "")
        state_change_type = str(parsed.get("state_change_type", "") or "unknown")
        if semantic_repair:
            effect_by_change = {
                "new_dialog": "opens_dialog",
                "new_overlay": "opens_overlay",
                "new_page": "opens_page",
                "mode_or_tab_change": "switches_view",
                "no_op": "already_active_no_op",
            }
            click_effect = effect_by_change.get(state_change_type, "")
            if click_effect:
                semantic_repair["current_click_effect"] = click_effect
                semantic_repair["current_state_effect"] = click_effect
            if state_change_type in {
                "new_dialog",
                "new_overlay",
                "new_page",
                "mode_or_tab_change",
            }:
                semantic_repair["corrected_element_category"] = "navigation"
        screenshot_usable = _json_bool(parsed.get("screenshot_usable", True), True)
        should_explore = _json_bool(
            parsed.get("should_explore", screenshot_usable),
            screenshot_usable,
        )
        visual_unusable_reason = str(parsed.get("visual_unusable_reason", "") or "")
        visible_content_summary = str(parsed.get("visible_content_summary", "") or "")
        needs_wait = _json_bool(parsed.get("needs_additional_wait", False), False)
        wait_seconds = (
            _bounded_wait_seconds(parsed.get("wait_seconds", 0))
            if needs_wait
            else 0.0
        )
        wait_reason = str(parsed.get("wait_reason", "") or "")
        if not screenshot_usable and state_change_type in {"", "unknown"}:
            state_change_type = "loading_or_blank"
        if not matched:
            logger.warning(
                "Action mismatch detected: intended '%s', reason: %s",
                element_label, mismatch_reason or "unknown",
            )
        if semantic_repair:
            logger.info(
                "Transition semantic override: '%s' -> '%s' (%s)",
                element_label,
                corrected_name,
                semantic_repair.get("corrected_element_category", "unknown"),
            )

        return (
            desc,
            can_cont,
            page_desc,
            pt,
            ct,
            matched,
            should_create_node,
            node_decision_reason,
            state_change_type,
            screenshot_usable,
            should_explore,
            visual_unusable_reason,
            visible_content_summary,
            semantic_repair,
            needs_wait,
            wait_seconds,
            wait_reason,
        )

    except Exception as e:
        logger.debug("Transition analysis failed: %s", e)
        return element_label, False, "", 0, 0, True, None, "transition analysis failed", "unknown", True, True, "", "", {}, False, 0.0, ""


# 鈹€鈹€ Hierarchical backtracking (D5 + D11) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _backtrack_to_state(
    graph: StateGraph,
    env,
    ocr,
    app_name: str,
    current_state: str,
    target_state: str,
    agent=None,
    tracker=None,
    memory: Optional[ExplorationMemory] = None,
) -> tuple[bool, Dict[str, Any]]:
    """Navigate from *current_state* to *target_state* using a tiered
    hierarchy designed to minimise cost while maximising reliability.

    Tier 0    鈥?Lazy path: replay known graph edges (鈮? hops).
    Tier 0.5  鈥?Escape key: dismiss overlay/modal/dialog.
    Tier 0.75 鈥?Known-transition nav: click a visible element whose
                recorded transition destination is *target_state*
                (works for sidebars, tabs, breadcrumbs 鈥?any persistent
                navigation element).
    Tier 1    鈥?Heuristic back: scan a11y tree for "Back"/"Home" buttons.
    Tier 2    鈥?VLM-guided back: ask the VLM to locate a back button.
    Tier 3    鈥?Hard reset: kill + clear cache + relaunch + action-replay.

    Returns ``(success, new_obs)``.
    """
    resolved_target = _resolve_no_explore_recovery_target(graph, target_state)
    if resolved_target and resolved_target != target_state:
        logger.info(
            "Backtrack target %s is no_explore; using ancestor %s",
            target_state[:8], resolved_target[:8],
        )
        target_state = resolved_target

    obs = _get_obs_resilient(
        env,
        require_a11y=bool(getattr(env, "require_a11y_tree", True)),
    )
    backtrack_before_screenshot = obs.get("screenshot")
    backtrack_before_state = _compute_current_state_id(obs, app_name, env=env) or current_state

    # ── Tier 0: Lazy path (existing graph edges) ──────────────────────
    path = graph.shortest_path(current_state, target_state)
    if path and len(path) <= 5:
        all_have_labels = all(
            graph.graph.edges[path[i], path[i + 1]].get("element_label")
            for i in range(len(path) - 1)
        )

        # Unified live-first replay: for every hop, click the element located
        # in the *current* a11y tree (re-locating by name/role, polling for
        # popups to open), and fall back to recorded coordinates only when no
        # live match exists.  This replaces the old pure-coordinate blind
        # replay that broke on VS Code's click-driven menus.  We still require
        # labels so live matching has something to match on.
        if all_have_labels:
            logger.info(
                "Backtrack (lazy_path_live): %s → %s (%d hops)",
                current_state[:8], target_state[:8], len(path) - 1,
            )
            success = True
            for i in range(len(path) - 1):
                hop = _build_replay_hop(graph, path[i], path[i + 1])
                if not _replay_hop_live_first(env, app_name, hop):
                    success = False
                    break
                # Direction 2: verify we actually reached this hop's expected
                # intermediate state before issuing the next click.  If we
                # drifted, abort the lazy path and let the higher tiers (escape
                # / VLM back / hard reset) take over rather than blindly
                # clicking the next coordinate into the wrong screen.
                expected_next = path[i + 1]
                hop_obs = env._get_obs()
                arrived = _compute_current_state_id(hop_obs, app_name, env=env)
                if arrived and arrived != expected_next and not (
                    graph.visual_state_matches(arrived, expected_next)
                ):
                    logger.info(
                        "Backtrack (lazy_path_live) hop %d drifted: expected %s, "
                        "got %s — abandoning lazy path",
                        i, expected_next[:8], arrived[:8],
                    )
                    success = False
                    break
            if success:
                obs = env._get_obs()
                return True, obs

    # 鈹€鈹€ Tier 0.5: Escape key (dismiss overlay/modal/dialog) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    _execute_action_sequence(env, {
        "action_type": "PRESS",
        "parameters": {"key": "escape"},
    })
    time.sleep(ESCAPE_SETTLE_S)
    obs = _get_obs_resilient(
        env,
        require_a11y=bool(getattr(env, "require_a11y_tree", True)),
    )
    arrived = _compute_current_state_id(obs, app_name, env=env)
    if arrived == target_state or (
        arrived and graph.visual_state_matches(arrived, target_state)
    ):
        logger.info("Backtrack (escape): arrived at %s", target_state[:8])
        return True, obs

    # 鈹€鈹€ Tier 0.75: Known-transition navigation 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    # Scan the current a11y tree for elements whose global_uid has a
    # recorded transition destination matching *target_state*.  This
    # handles sidebar / tab / breadcrumb navigation without LLM cost.
    if memory is not None:
        success, obs = _try_known_transition_nav(
            graph, memory, env, app_name, target_state, obs,
        )
        if success:
            logger.info(
                "Backtrack (known_transition): arrived at %s",
                target_state[:8],
            )
            return True, obs

    success, obs = _try_heuristic_back(graph, env, app_name, target_state)
    if success:
        logger.info("Backtrack (heuristic_back): arrived at %s", target_state[:8])
        return True, obs

    success, obs = _try_cached_navigation_controls(
        graph, env, app_name, current_state, target_state, obs,
    )
    if success:
        logger.info("Backtrack (cached_navigation_control): arrived at %s", target_state[:8])
        return True, obs

    if agent is not None:
        success, obs = _try_vlm_back(
            graph, env, agent, app_name, target_state, tracker=tracker,
        )
        if success:
            logger.info("Backtrack (vlm_back): arrived at %s", target_state[:8])
            return True, obs

    # 鈹€鈹€ Tier 3: Hard reset (kill + cache-clear + relaunch + replay) 鈹€鈹€鈹€鈹€鈹€鈹€
    success, obs = _hard_reset_and_replay(
        graph,
        env,
        app_name,
        target_state,
        backtrack_before_state=backtrack_before_state,
        backtrack_before_screenshot=backtrack_before_screenshot,
    )
    if success:
        logger.info("Backtrack (hard_reset): arrived at %s", target_state[:8])
    else:
        logger.warning(
            "Backtrack failed at all tiers for target=%s", target_state[:8],
        )
    return success, obs


# 鈹€鈹€ Tier 0.75: Known-transition navigation 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _try_known_transition_nav(
    graph: StateGraph,
    memory: ExplorationMemory,
    env,
    app_name: str,
    target_state: str,
    obs: Dict[str, Any],
) -> tuple[bool, Dict[str, Any]]:
    """Click a visible element whose ``uid_transition_map`` destination
    matches *target_state*.

    Works for any persistent navigation pattern: sidebars, tab bars,
    breadcrumbs, hamburger menus, etc.  Zero LLM cost 鈥?purely
    data-driven from previously recorded transitions.

    Returns ``(success, obs)``.
    """
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return False, obs

    try:
        elements = filter_nodes_for_app(a11y_xml, app_name)
    except Exception:
        return False, obs

    if not elements:
        return False, obs

    window_rect = get_window_rect_from_a11y(a11y_xml, app_name)

    # Build list of clickable elements that lead to target_state
    nav_candidates = []
    for e in elements:
        uid = compute_global_uid(
            app_name=app_name,
            role=e.role,
            name=e.name,
            text=e.text,
            screen_x=e.screen_x,
            screen_y=e.screen_y,
            width=e.width,
            height=e.height,
            window_rect=window_rect,
            container_chain=getattr(e, "container_chain", ""),
        )
        transition = memory.get_transition(uid)
        if transition is not None:
            dst_state, label = transition
            if dst_state == target_state:
                nav_candidates.append((e, label))

    if not nav_candidates:
        return False, obs

    # Try clicking each candidate (usually only 1 match)
    for elem, label in nav_candidates:
        cx = elem.screen_x + elem.width // 2
        cy = elem.screen_y + elem.height // 2
        click = {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": cx, "y": cy},
        }
        logger.debug(
            "Known-transition nav: clicking '%s' at (%d, %d) 鈫?target %s",
            label, cx, cy, target_state[:8],
        )
        _execute_action_sequence(env, click)
        time.sleep(ACTION_WAIT_S)

        obs = env._get_obs()
        arrived = _compute_current_state_id(obs, app_name, env=env)
        if arrived == target_state or (
            arrived and graph.visual_state_matches(arrived, target_state)
        ):
            return True, obs
        if _frontier_equivalent_options_accessible(
            graph, memory, obs, app_name, target_state,
        ):
            logger.info(
                "Known-transition nav: live option frontier matches target %s",
                target_state[:8],
            )
            return True, obs

    return False, obs


def _frontier_equivalent_options_accessible(
    graph: StateGraph,
    memory: Optional[ExplorationMemory],
    obs: Dict[str, Any],
    app_name: str,
    target_state_id: str,
    window_rect=None,
) -> bool:
    """Return True when a different live state exposes the same option frontier.

    Some transient option panels change their a11y hash when the selected value
    changes, while the remaining options are still the same actionable frontier.
    Keep this restricted to option groups so popup/menu mismatches do not turn
    into broad direct-click permission.
    """
    if memory is None:
        return False

    remaining_raw = graph.get_unvisited_elements(target_state_id)
    remaining_act, _, _, _ = memory.filter_unvisited(remaining_raw, window_rect)
    if not remaining_act:
        return False

    option_roles = {
        "radio-button", "radio button", "menu-item", "menu item",
        "check-menu-item", "check menu item", "list-item", "list item",
        "tree-item", "tree item", "row",
    }

    def _role(elem: Dict[str, Any]) -> str:
        return str(elem.get("role") or elem.get("tag") or "").lower()

    next_uid = remaining_act[0].get("global_uid", "")
    if not next_uid or _role(remaining_act[0]) not in option_roles:
        return False

    node_data = graph.graph.nodes.get(target_state_id, {})
    original_options = [
        elem for elem in node_data.get("elements", [])
        if _role(elem) in option_roles
    ]
    if len(original_options) < 2:
        return False

    a11y_xml = obs.get("accessibility_tree", "")
    if not a11y_xml:
        return False
    try:
        live_elems = filter_nodes_for_app(a11y_xml, app_name)
    except Exception:
        return False
    if not live_elems:
        return False

    live_window_rect = get_window_rect_from_a11y(a11y_xml, app_name)
    live_by_uid: Dict[str, UIElement] = {}
    for elem in live_elems:
        uid = compute_global_uid(
            app_name=app_name,
            role=elem.role,
            name=elem.name,
            text=elem.text,
            screen_x=elem.screen_x,
            screen_y=elem.screen_y,
            width=elem.width,
            height=elem.height,
            window_rect=live_window_rect,
            container_chain=getattr(elem, "container_chain", ""),
        )
        live_by_uid[uid] = elem

    if next_uid not in live_by_uid:
        return False

    remaining_uids = [
        elem.get("global_uid", "")
        for elem in remaining_act
        if _role(elem) in option_roles and elem.get("global_uid")
    ]
    matched = sum(1 for uid in remaining_uids if uid in live_by_uid)
    required = min(2, len(remaining_uids))
    if matched < required:
        return False

    logger.info(
        "Option frontier equivalent: target=%s matched=%d/%d next=%s",
        target_state_id[:8],
        matched,
        len(remaining_uids),
        next_uid[:8],
    )
    return True


def _try_cached_navigation_controls(
    graph: StateGraph,
    env,
    app_name: str,
    current_state: str,
    target_state: str,
    obs: Dict[str, Any],
) -> tuple[bool, Dict[str, Any]]:
    """Use page-level cached VLM navigation controls before a fresh VLM call."""
    node_data = graph.graph.nodes.get(current_state, {})
    controls = _normalize_navigation_controls(node_data.get("navigation_controls", {}))
    if not any(item.get("found") for item in controls.values()):
        return False, obs

    screenshot = obs.get("screenshot")
    screen_w = screen_h = 0
    if screenshot:
        try:
            img = Image.open(BytesIO(screenshot))
            screen_w, screen_h = img.size
        except Exception:
            pass

    for key in ("close_modal", "back", "home"):
        item = controls.get(key, {})
        if not item.get("found"):
            continue
        name = str(item.get("name", "") or "").lower()
        if any(token in name for token in ("quit", "power", "restart", "reboot", "log out", "shutdown")):
            continue
        bbox = item.get("bbox", {})
        if not _valid_bbox_dict(bbox):
            continue
        cx = int(bbox["x"] + bbox["w"] // 2)
        cy = int(bbox["y"] + bbox["h"] // 2)
        if screen_w and screen_h and not (0 < cx < screen_w and 0 < cy < screen_h):
            continue

        logger.info(
            "Cached navigation control: clicking %s '%s' at (%d, %d)",
            key, item.get("name", ""), cx, cy,
        )
        _execute_action_sequence(env, {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": cx, "y": cy},
        })
        time.sleep(ACTION_WAIT_S)
        obs = _get_obs_resilient(
            env,
            require_a11y=bool(getattr(env, "require_a11y_tree", True)),
        )
        arrived = _compute_current_state_id(obs, app_name, env=env)
        if arrived == target_state or (
            arrived and graph.visual_state_matches(arrived, target_state)
        ):
            return True, obs

    return False, obs


# 鈹€鈹€ Direct continue: skip backtrack when elements are still accessible 鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _try_direct_continue(
    graph: StateGraph,
    memory: ExplorationMemory,
    obs: Dict[str, Any],
    app_name: str,
    current_state_id: str,
    window_rect=None,
) -> bool:
    """Check if the next unvisited element of *current_state_id* is still
    accessible from the current a11y tree position.

    When a click opens a transient overlay (dropdown menu, popup, tooltip)
    the parent elements (menu bar, toolbar, sidebar) remain visible and
    clickable.  In these cases we can skip the expensive backtrack and
    click the next element directly.

    Also refreshes stored element coordinates from the live tree so that
    the next ``_build_action`` call uses accurate positions.

    Returns True if the caller should skip the backtrack.
    """
    remaining_raw = graph.get_unvisited_elements(current_state_id)
    remaining_act, _, _, _ = memory.filter_unvisited(remaining_raw, window_rect)

    if not remaining_act:
        # The caller still tracks current_state_id as the source state.  If
        # the live UI is now a child/menu state, claiming direct-continue here
        # leaves logical and physical state out of sync.
        return False

    a11y_xml = obs.get("accessibility_tree", "")
    if not a11y_xml:
        return False

    try:
        live_elems = filter_nodes_for_app(a11y_xml, app_name)
    except Exception:
        return False

    if not live_elems:
        return False

    live_window_rect = get_window_rect_from_a11y(a11y_xml, app_name)
    live_state_id = StateGraph.compute_a11y_state_id(live_elems)
    if (
        not _states_equivalent_for_self_loop(graph, live_state_id, current_state_id)
        and not _frontier_equivalent_options_accessible(
            graph, memory, obs, app_name, current_state_id, live_window_rect,
        )
    ):
        logger.info(
            "Direct continue blocked: live state %s does not match current "
            "state %s",
            live_state_id[:8],
            current_state_id[:8],
        )
        return False

    live_window_rect = get_window_rect_from_a11y(a11y_xml, app_name)

    # Build global_uid 鈫?live UIElement map
    live_by_uid: Dict[str, UIElement] = {}
    # Geometry-invariant fallback (stage 2): role+name signature 鈫?live element.
    # Only unique signatures are kept so a window resize (which changes the
    # coordinate-derived global_uid) can still match by stable identity without
    # mis-binding two same-named controls.
    _sig_to_elems: Dict[str, List[UIElement]] = {}
    for le in live_elems:
        uid = compute_global_uid(
            app_name=app_name,
            role=le.role,
            name=le.name,
            text=le.text,
            screen_x=le.screen_x,
            screen_y=le.screen_y,
            width=le.width,
            height=le.height,
            window_rect=live_window_rect,
            container_chain=getattr(le, "container_chain", ""),
        )
        live_by_uid[uid] = le
        _sig = _element_signature(le.role, le.name)
        if _sig:
            _sig_to_elems.setdefault(_sig, []).append(le)
    live_by_sig: Dict[str, UIElement] = {
        s: els[0] for s, els in _sig_to_elems.items() if len(els) == 1
    }

    def _live_match(stored: Dict[str, Any]) -> Optional[UIElement]:
        uid = stored.get("global_uid", "")
        if uid and uid in live_by_uid:
            return live_by_uid[uid]
        sig = _element_signature(
            stored.get("role") or stored.get("tag", ""),
            stored.get("name") or stored.get("text", ""),
        )
        if sig and sig in live_by_sig:
            return live_by_sig[sig]
        return None

    # The next element must be in the live tree (by uid or stable signature)
    if _live_match(remaining_act[0]) is None:
        return False
    next_uid = remaining_act[0].get("global_uid", "")

    # Refresh stored coordinates for all accessible unvisited elements
    stored_elements = graph.graph.nodes.get(current_state_id, {}).get("elements", [])
    refreshed = 0
    for se in stored_elements:
        if se.get("visited", False):
            continue
        le = _live_match(se)
        if le is not None:
            se["screen_x"] = le.screen_x
            se["screen_y"] = le.screen_y
            se["width"] = le.width
            se["height"] = le.height
            refreshed += 1

    logger.info(
        "Direct continue: next element '%s' accessible, "
        "%d coordinates refreshed from live tree",
        next_uid[:8], refreshed,
    )
    return True


# 鈹€鈹€ Tier 1: Heuristic back-button detection (D11) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _find_back_button_heuristic(
    obs: Dict[str, Any], app_name: str,
) -> Optional[Dict[str, Any]]:
    """Scan the a11y tree for an element whose name matches back-navigation
    patterns.  Returns element dict with screen coordinates, or None.

    Defensive: never returns system-chrome buttons (Close/Minimize/Maximize).
    """
    a11y = obs.get("accessibility_tree")
    if not a11y:
        return None

    try:
        elements = filter_nodes_for_app(a11y, app_name)
    except Exception:
        return None

    for e in elements:
        name_lower = (getattr(e, "name", "") or "").lower()
        role_lower = (getattr(e, "role", "") or getattr(e, "tag", "") or "").lower()

        # Must match a known back-navigation pattern
        if not any(pat in name_lower for pat in BACK_BUTTON_PATTERNS):
            continue

        # Must be an interactive control
        if role_lower not in BACK_BUTTON_ROLES and "button" not in role_lower:
            continue

        # Reject system-chrome (Close/Minimize/Maximize)
        if any(kw in name_lower for kw in ("close", "minimize", "maximize", "quit")):
            continue

        return {
            "screen_x": e.screen_x,
            "screen_y": e.screen_y,
            "width": e.width,
            "height": e.height,
            "name": e.name,
        }
    return None


def _try_heuristic_back(
    graph: StateGraph,
    env,
    app_name: str,
    target_state: str,
) -> tuple[bool, Dict[str, Any]]:
    """Repeatedly click heuristic back buttons (capped at
    MAX_HEURISTIC_BACK_ATTEMPTS) and check if we arrive at *target_state*.
    """
    obs = env._get_obs()

    for attempt in range(MAX_HEURISTIC_BACK_ATTEMPTS):
        back_elem = _find_back_button_heuristic(obs, app_name)
        if back_elem is None:
            break

        cx = back_elem["screen_x"] + back_elem["width"] // 2
        cy = back_elem["screen_y"] + back_elem["height"] // 2
        click = {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": cx, "y": cy},
        }
        logger.debug(
            "Heuristic back attempt %d: clicking '%s' at (%d, %d)",
            attempt + 1, back_elem.get("name", "?"), cx, cy,
        )
        _execute_action_sequence(env, click)
        time.sleep(ACTION_WAIT_S)

        obs = env._get_obs()
        arrived_id = _compute_current_state_id(obs, app_name, env=env)
        if arrived_id is None:
            continue
        if arrived_id == target_state or graph.visual_state_matches(
            arrived_id, target_state
        ):
            return True, obs

    return False, obs


# 鈹€鈹€ Tier 2: VLM-guided back-button detection (D11) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _try_vlm_back(
    graph: StateGraph,
    env,
    agent,
    app_name: str,
    target_state: str,
    tracker=None,
) -> tuple[bool, Dict[str, Any]]:
    """Ask the VLM to locate a "Back" button in the current screenshot.

    Defensive measures:
    - Single attempt (no retry loops to avoid hallucination cascades).
    - Validates returned coordinates are within screen bounds.
    - Falls through to hard-reset on any failure.
    """
    obs = env._get_obs()
    screenshot = obs.get("screenshot")
    if not screenshot:
        return False, obs

    try:
        import numpy as np
        from PIL import Image
        from io import BytesIO

        img = Image.open(BytesIO(screenshot))
        img_array = np.array(img)
        screen_w, screen_h = img.size

        prompt_text = VLM_BACK_BUTTON_PROMPT.format(os_type="ubuntu")
        response, vlm_pt, vlm_ct, _retry = agent.predict_mm(
            prompt_text, [img_array],
        )
        if tracker:
            tracker.record_llm_call("vlm_back_button", vlm_pt, vlm_ct, _retry)

        if not response or response == "ERROR_CALLING_LLM":
            logger.warning("VLM back-button call failed (no response)")
            return False, obs

        # Parse the JSON response
        parsed = _safe_parse_vlm_back_response(response)
        if parsed is None or not parsed.get("found", False):
            logger.debug("VLM reports no back button on current screen")
            return False, obs

        x = int(parsed.get("x", 0))
        y = int(parsed.get("y", 0))

        # Validate coordinates are within screen bounds (defensive)
        if not (0 < x < screen_w and 0 < y < screen_h):
            logger.warning(
                "VLM returned out-of-bounds coords (%d, %d) for %dx%d screen",
                x, y, screen_w, screen_h,
            )
            return False, obs

        click = {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": x, "y": y},
        }
        logger.info(
            "VLM-guided back: clicking '%s' at (%d, %d)",
            parsed.get("name", "?"), x, y,
        )
        _execute_action_sequence(env, click)
        time.sleep(ACTION_WAIT_S)

        obs = env._get_obs()
        arrived_id = _compute_current_state_id(obs, app_name, env=env)
        if arrived_id is None:
            return False, obs
        if arrived_id == target_state or graph.visual_state_matches(
            arrived_id, target_state
        ):
            return True, obs

    except Exception as e:
        logger.warning("VLM back-button detection failed: %s", e)

    return False, obs


def _safe_parse_vlm_back_response(response: str) -> Optional[Dict[str, Any]]:
    """Extract JSON from VLM response, tolerating markdown fences and
    extra text.  Returns None on any parse failure 鈥?never raises.
    """
    if not isinstance(response, str):
        return None
    try:
        # Strip markdown code fences if present
        text = response.strip()
        if "```json" in text:
            text = text.split("```json", 1)[1]
        if "```" in text:
            text = text.split("```", 1)[0]
        return json.loads(text.strip())
    except (json.JSONDecodeError, IndexError, ValueError):
        return None


def _safe_parse_json_response(response: Any) -> Optional[Dict[str, Any]]:
    """Parse a JSON object from LLM output, with truncation recovery."""
    if not isinstance(response, str):
        return None

    text = response.strip()

    # Strip markdown code fences
    if "```json" in text:
        text = text.split("```json", 1)[1]
    if "```" in text:
        text = text.split("```", 1)[0]
    text = text.strip()

    # 1. Direct parse
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except (json.JSONDecodeError, IndexError, ValueError):
        pass

    # 2. Truncation recovery: scan for last safe-cut position
    if not text.startswith("{"):
        return None

    depth = 0
    in_string = False
    escape_next = False
    # safe_cuts: positions after a `}` or `]` at depth 1 (top-level value boundary)
    #   or after `}` at depth 2 (last complete element inside a nested array)
    safe_cuts_d1: list[int] = []   # depth==1 after `}` or `]`
    safe_cuts_d2: list[int] = []   # depth==2 after `}`

    for i, ch in enumerate(text):
        if escape_next:
            escape_next = False
            continue
        if ch == '\\' and in_string:
            escape_next = True
            continue
        if ch == '"' and not escape_next:
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch in '{[':
            depth += 1
        elif ch in '}]':
            depth -= 1
            if depth == 1:
                safe_cuts_d1.append(i)
            elif depth == 2 and ch == '}':
                safe_cuts_d2.append(i)

    # Try depth-2 cuts first (recover partial array inside the object)
    for end_pos in reversed(safe_cuts_d2):
        candidate = text[:end_pos + 1] + "\n]}"
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                logger.info(
                    "JSON truncation recovery (d2): used %d of %d chars",
                    end_pos + 1, len(text),
                )
                return parsed
        except json.JSONDecodeError:
            continue

    # Try depth-1 cuts (recover partial top-level object)
    for end_pos in reversed(safe_cuts_d1):
        candidate = text[:end_pos + 1] + "\n}"
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                logger.info(
                    "JSON truncation recovery (d1): used %d of %d chars",
                    end_pos + 1, len(text),
                )
                return parsed
        except json.JSONDecodeError:
            continue

    return None


# 鈹€鈹€ Tier 3: Hard reset with cache clearing (D11) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _hard_reset_and_replay(
    graph: StateGraph,
    env,
    app_name: str,
    target_state: str,
    backtrack_before_state: str = "",
    backtrack_before_screenshot: Optional[bytes] = None,
) -> tuple[bool, Dict[str, Any]]:
    """Kill the app, clear its cached UI state, relaunch, and replay the
    action path to *target_state*.

    Compared to the previous _backtrack_to_state Phase 2, this version:
    - Runs per-app cache-clear commands from APP_CACHE_CLEAR_CMDS
    - Waits longer for process termination to avoid orphan children
    - Verifies arrival with fuzzy matching
    """
    resolved_target = _resolve_no_explore_recovery_target(graph, target_state)
    if resolved_target and resolved_target != target_state:
        logger.info(
            "Hard reset target %s is no_explore; using ancestor %s",
            target_state[:8], resolved_target[:8],
        )
        target_state = resolved_target

    action_path = graph.get_action_path(target_state)
    logger.info(
        "Hard reset: target=%s, replay_length=%d",
        target_state[:8], len(action_path),
    )

    # Android: try the cheap BACK-stack tier before kill+relaunch+replay.
    if mobile_ops.is_android_env(env):
        back_ok, back_obs = mobile_ops.try_back_navigation(
            env,
            app_name,
            target_state,
            compute_state_id=lambda o: _compute_current_state_id(
                o, app_name, env=env
            ),
            visual_match=graph.visual_state_matches,
        )
        if back_ok and back_obs is not None:
            return True, back_obs

    process_name = _get_process_name(app_name)

    # 1. Kill the app (SIGTERM first, then SIGKILL after grace period)
    _kill_app(env, process_name)
    time.sleep(HARD_RESET_SETTLE_S)

    # 1b. Wipe all extraneous windows (PolicyKit dialogs, file pickers, etc.)
    _close_all_windows(env)

    # 2. Clear cached UI state (the key fix for Issue 2)
    _clear_app_cache(env, app_name)

    # 3. Relaunch the app
    launch_app(env, app_name)

    before_fail_state = ""
    before_fail_screenshot = ""
    after_fail_state = ""
    backtrack_before_screenshot_path = ""

    def _ensure_backtrack_before_ss() -> str:
        nonlocal backtrack_before_screenshot_path
        if backtrack_before_screenshot_path:
            return backtrack_before_screenshot_path
        backtrack_before_screenshot_path = _save_reset_failure_screenshot(
            backtrack_before_screenshot,
            app_name,
            f"before_backtrack_to_{target_state[:8]}",
        )
        return backtrack_before_screenshot_path

    if not wait_for_app(env, app_name):
        logger.warning("App '%s' did not appear after hard reset", app_name)
        obs = env._get_obs()
        after_ss = _save_reset_failure_screenshot(
            obs.get("screenshot"), app_name, "app_not_appeared",
        )
        _append_reset_failure_record(
            app_name=app_name,
            target_state=target_state,
            before_got_state="",
            after_got_state="",
            before_screenshot_path="",
            after_screenshot_path=after_ss,
            replay_length=len(action_path),
            reason="app_not_appeared_after_hard_reset",
            backtrack_before_state=backtrack_before_state,
            backtrack_before_screenshot_path=_ensure_backtrack_before_ss(),
        )
        return False, obs
    _maximize_app_window(env, app_name)

    # 4a. Try semantic replay first (match elements by label in live a11y tree)
    success, obs = _semantic_replay_to_target(graph, env, app_name, target_state)
    if success:
        return True, obs
    logger.info("Semantic replay failed, falling back to coordinate replay")

    # 4b. Semantic replay failed 鈥?re-kill and relaunch for clean state
    _kill_app(env, _get_process_name(app_name))
    time.sleep(HARD_RESET_SETTLE_S)
    _close_all_windows(env)
    _clear_app_cache(env, app_name)
    launch_app(env, app_name)
    if not wait_for_app(env, app_name):
        obs = env._get_obs()
        return False, obs
    _maximize_app_window(env, app_name)

    for attempt in range(2):
        # 4c. Fallback: replay raw coordinates from action_path_from_root
        for action in action_path:
            _execute_action_sequence(env, action)
            time.sleep(REPLAY_WAIT_S)

        # 5. Verify arrival
        obs = env._get_obs()
        arrived_id = _compute_current_state_id(obs, app_name, env=env)

        if arrived_id == target_state:
            return True, obs
        if arrived_id and graph.visual_state_matches(arrived_id, target_state):
            logger.info("Hard reset fuzzy-verified (pHash): arrived at %s", target_state[:8])
            return True, obs

        logger.warning(
            "Hard reset mismatch: expected=%s, got=%s",
            target_state[:8], (arrived_id or "None")[:8],
        )

        mismatch_ss = _save_reset_failure_screenshot(
            obs.get("screenshot"), app_name, f"attempt_{attempt}_mismatch",
        )
        if attempt == 0:
            before_fail_state = arrived_id or ""
            before_fail_screenshot = mismatch_ss
        after_fail_state = arrived_id or ""

        if attempt == 0 and app_name == "setting":
            logger.info("Hard reset retry: enforcing Settings home anchor before replay")
            if not _enforce_settings_home_anchor(env, app_name):
                break
            continue
        break

    after_fail_screenshot = _save_reset_failure_screenshot(
        obs.get("screenshot"), app_name, "final_failure",
    )
    _append_reset_failure_record(
        app_name=app_name,
        target_state=target_state,
        before_got_state=before_fail_state,
        after_got_state=after_fail_state,
        before_screenshot_path=before_fail_screenshot,
        after_screenshot_path=after_fail_screenshot,
        replay_length=len(action_path),
        reason="hard_reset_state_mismatch",
        backtrack_before_state=backtrack_before_state,
        backtrack_before_screenshot_path=_ensure_backtrack_before_ss(),
    )

    return False, obs


_GENERIC_REPLAY_LABELS = {
    "",
    "button",
    "push-button",
    "toggle-button",
    "combo-box",
    "menu",
    "menu-item",
    "radio-button",
    "check-box",
    "label",
}


def _find_replay_source_element(
    graph: StateGraph,
    source_state: str,
    element_id: str,
) -> Dict[str, Any]:
    if not element_id or source_state not in graph.graph:
        return {}
    for elem in graph.graph.nodes[source_state].get("elements", []):
        if str(elem.get("id", "")) == str(element_id):
            return elem
    return {}


def _semantic_replay_can_use_raw_action(action: Any) -> bool:
    """Non-click actions do not need a live element match."""
    if isinstance(action, list):
        return True
    if not isinstance(action, dict):
        return False
    return str(action.get("action_type", "")).upper() not in ("", "CLICK")


def _replay_source_display_name(elem: Dict[str, Any]) -> str:
    for key in ("name", "vlm_semantic_name", "text"):
        value = str(elem.get(key, "") or "").strip()
        if value:
            return value
    return ""


def _role_matches_replay(candidate_role: str, expected_role: str) -> bool:
    candidate = (candidate_role or "").lower()
    expected = (expected_role or "").lower()
    if not expected:
        return True
    if candidate == expected:
        return True
    if expected.endswith("button") and candidate.endswith("button"):
        return True
    return expected in candidate or candidate in expected


def _live_global_uid(
    elem: UIElement,
    app_name: str,
    window_rect,
) -> str:
    try:
        return compute_global_uid(
            app_name=app_name,
            role=elem.role,
            name=elem.name,
            text=elem.text,
            screen_x=elem.screen_x,
            screen_y=elem.screen_y,
            width=elem.width,
            height=elem.height,
            window_rect=window_rect,
            container_chain=getattr(elem, "container_chain", ""),
        )
    except Exception:
        return ""


def _source_bbox_center(elem: Dict[str, Any]) -> tuple[Optional[float], Optional[float]]:
    try:
        return (
            float(elem.get("screen_x", 0)) + float(elem.get("width", 0)) / 2.0,
            float(elem.get("screen_y", 0)) + float(elem.get("height", 0)) / 2.0,
        )
    except Exception:
        return None, None


def _edge_action_point(action: Any) -> tuple[Optional[float], Optional[float]]:
    if not isinstance(action, dict):
        return None, None
    params = action.get("parameters", {}) or {}
    try:
        if "x" in params and "y" in params:
            return float(params["x"]), float(params["y"])
    except Exception:
        return None, None
    return None, None


def _candidate_distance_to_source(
    cand: UIElement,
    source_elem: Dict[str, Any],
    edge_action: Any,
) -> float:
    cx = cand.screen_x + cand.width / 2.0
    cy = cand.screen_y + cand.height / 2.0
    ax, ay = _edge_action_point(edge_action)
    sx, sy = _source_bbox_center(source_elem)
    targets = []
    if ax is not None and ay is not None:
        targets.append((ax, ay))
    if sx is not None and sy is not None:
        targets.append((sx, sy))
    if not targets:
        return 1e9
    return min(abs(cx - tx) + abs(cy - ty) for tx, ty in targets)


def _find_semantic_replay_element(
    live_elements: List[UIElement],
    app_name: str,
    window_rect,
    source_elem: Dict[str, Any],
    elem_name: str,
    elem_role: str,
    edge_action: Any,
) -> Optional[UIElement]:
    source_uid = str(source_elem.get("global_uid", "") or "")
    if source_uid:
        for cand in live_elements:
            if _live_global_uid(cand, app_name, window_rect) == source_uid:
                return cand

    source_role = str(
        source_elem.get("role") or source_elem.get("tag") or elem_role or ""
    )
    source_name = str(source_elem.get("name", "") or "").strip()
    parsed_name = str(elem_name or "").strip()
    semantic_name = str(source_elem.get("vlm_semantic_name", "") or "").strip()

    exact_names = []
    if source_name:
        exact_names.append(source_name)
    if parsed_name and parsed_name.lower() not in _GENERIC_REPLAY_LABELS:
        exact_names.append(parsed_name)

    for name in exact_names:
        for cand in live_elements:
            if (
                (cand.name or "").strip() == name
                and _role_matches_replay(cand.role, source_role)
            ):
                return cand

    for name in exact_names:
        for cand in live_elements:
            cand_name = (cand.name or "").strip()
            if (
                cand_name
                and (name in cand_name or cand_name in name)
                and _role_matches_replay(cand.role, source_role)
            ):
                return cand

    # Positional fallback: only for elements WITHOUT a concrete name. When the
    # target has a real name (e.g. an "All apps" row "Chrome"/"Clock") and
    # neither exact nor substring name match found it above, the target is
    # genuinely absent from the current screen — almost always an off-screen
    # row in a scrollable list. Returning a nearest-by-coordinate same-role
    # candidate here would click the WRONG row (the bug behind phone backtrack
    # failures); instead return None so the caller's scroll-search can hunt for
    # it. Positional matching stays enabled only for unnamed / generic-label
    # elements where coordinate proximity is the only signal available.
    has_concrete_name = bool(source_name) or (
        bool(parsed_name) and parsed_name.lower() not in _GENERIC_REPLAY_LABELS
    )
    positional: List[UIElement] = []
    if not has_concrete_name:
        for cand in live_elements:
            if not _role_matches_replay(cand.role, source_role):
                continue
            if parsed_name.lower() in _GENERIC_REPLAY_LABELS or semantic_name:
                positional.append(cand)

    if positional:
        positional.sort(
            key=lambda c: _candidate_distance_to_source(c, source_elem, edge_action)
        )
        best = positional[0]
        if _candidate_distance_to_source(best, source_elem, edge_action) <= 96:
            return best

    return None


def _semantic_replay_click_point(
    match: UIElement,
    source_elem: Dict[str, Any],
    edge_action: Any,
) -> tuple[int, int]:
    """Preserve the original click offset when possible."""
    replay_element = {
        "tag": getattr(match, "tag", "") or source_elem.get("tag", ""),
        "role": getattr(match, "role", "") or source_elem.get("role", ""),
        "vlm_click_region": source_elem.get("vlm_click_region", ""),
    }
    replay_bbox = {
        "x": int(getattr(match, "screen_x", 0) or 0),
        "y": int(getattr(match, "screen_y", 0) or 0),
        "w": int(getattr(match, "width", 0) or 0),
        "h": int(getattr(match, "height", 0) or 0),
    }
    row_point = _vlm_row_click_region_point(replay_element, replay_bbox)
    if row_point:
        return row_point
    row_point = _left_biased_row_click_point(replay_element, replay_bbox)
    if row_point:
        return row_point

    ax, ay = _edge_action_point(edge_action)
    try:
        sx = float(source_elem.get("screen_x", 0))
        sy = float(source_elem.get("screen_y", 0))
        sw = max(1.0, float(source_elem.get("width", 0)))
        sh = max(1.0, float(source_elem.get("height", 0)))
        if ax is not None and ay is not None:
            rx = min(1.0, max(0.0, (ax - sx) / sw))
            ry = min(1.0, max(0.0, (ay - sy) / sh))
            return (
                int(match.screen_x + rx * max(1, match.width)),
                int(match.screen_y + ry * max(1, match.height)),
            )
    except Exception:
        pass
    return (
        int(match.screen_x + match.width // 2),
        int(match.screen_y + match.height // 2),
    )


def _wait_for_replay_hop_element(
    env,
    app_name: str,
    hop: Dict[str, Any],
    max_wait_s: float = REPLAY_POPUP_SETTLE_MAX_S,
) -> tuple[Optional[UIElement], Dict[str, Any]]:
    """Poll the live a11y tree until *hop*'s target element appears.

    Used between replay hops: after clicking a trigger that opens a
    click-driven menu/popup (VS Code Manage gear, Command Palette, profile
    sub-menus), the menu-item only enters the a11y tree once the parent is
    open — which can lag past the fixed REPLAY_WAIT_S sleep.  Instead of a
    blind sleep + click, poll up to *max_wait_s* for the element.

    Returns ``(matched_element_or_None, last_obs)``.  Falls back gracefully:
    callers should keep their existing coordinate replay when None is
    returned.
    """
    deadline_polls = max(1, int(max_wait_s / max(0.1, REPLAY_POPUP_POLL_INTERVAL_S)))
    last_obs: Dict[str, Any] = {}
    for _ in range(deadline_polls):
        last_obs = env._get_obs()
        a11y_xml = last_obs.get("accessibility_tree")
        if a11y_xml:
            try:
                elements = filter_nodes_for_app(a11y_xml, app_name)
            except Exception:
                elements = []
            if elements:
                match = _find_semantic_replay_element(
                    live_elements=elements,
                    app_name=app_name,
                    window_rect=get_window_rect_from_a11y(a11y_xml, app_name),
                    source_elem=hop.get("source_elem") or {},
                    elem_name=hop.get("elem_name", ""),
                    elem_role=hop.get("elem_role", ""),
                    edge_action=hop.get("edge_action"),
                )
                if match is not None:
                    return match, last_obs
        time.sleep(REPLAY_POPUP_POLL_INTERVAL_S)
    return None, last_obs


def _scroll_search_replay_element(
    env,
    app_name: str,
    hop: Dict[str, Any],
    max_scrolls: int = 6,
) -> tuple[Optional[UIElement], Dict[str, Any]]:
    """Scroll the current page hunting for *hop*'s target element.

    Used when neither the live a11y tree nor the popup-settle poll finds the
    hop's target.  On a phone, the most common cause is a long scrollable list
    (e.g. Settings "All apps") where the target row (Chrome, Clock, ...) is
    simply off-screen and therefore absent from the current a11y tree, so a
    name-based match returns None and coordinate fallback clicks the wrong row.

    Strategy: use the *recorded* source element bbox to guess the scroll
    direction (recorded y below the visible area -> scroll down, above ->
    scroll up), scroll one step, re-parse the live tree, and retry the
    name-based match.  Sweep the guessed direction first; if that is exhausted
    without a hit, sweep the opposite direction (the recorded position can be
    stale).  Returns ``(matched_element_or_None, last_obs)`` like
    :func:`_wait_for_replay_hop_element`; callers keep their coordinate
    fallback when None is returned.
    """
    source_elem = hop.get("source_elem") or {}
    obs = env._get_obs()
    rect = _visible_rect_for_click(obs, app_name)
    if not rect:
        return None, obs

    scroll_rect = _scroll_container_rect_for_click(obs, app_name, rect) or rect
    bbox = _element_bbox_dict(source_elem)
    # Decide the initial sweep direction from the recorded bbox. When the
    # recorded position is missing/zero, default to scrolling down (lists grow
    # downward), then the opposite sweep covers the up case.
    rx, ry, rw, rh = scroll_rect
    if _valid_bbox_dict(bbox):
        target_cy = bbox["y"] + bbox["h"] // 2
        first_dir = "up" if target_cy < ry else "down"
    else:
        first_dir = "down"
    opposite = "up" if first_dir == "down" else "down"

    display_name = (
        _replay_source_display_name(source_elem)
        or hop.get("elem_name", "")
        or "?"
    )

    for direction in (first_dir, opposite):
        for attempt in range(max_scrolls):
            action = _scroll_action_toward_bbox(
                {"x": rx + rw // 2,
                 "y": (ry - 1) if direction == "up" else (ry + rh + 1),
                 "w": 1, "h": 1},
                scroll_rect,
                direction_override=direction,
            )
            try:
                _execute_action_sequence(env, action)
            except Exception as exc:
                logger.warning(
                    "Replay scroll-search failed for '%s': %s", display_name, exc
                )
                return None, obs
            time.sleep(0.5)
            obs = _get_obs_resilient(
                env,
                previous_obs=obs,
                require_a11y=bool(getattr(env, "require_a11y_tree", True)),
                attempts=1,
            )
            a11y_xml = obs.get("accessibility_tree")
            if not a11y_xml:
                continue
            try:
                elements = filter_nodes_for_app(a11y_xml, app_name)
            except Exception:
                elements = []
            if not elements:
                continue
            match = _find_semantic_replay_element(
                live_elements=elements,
                app_name=app_name,
                window_rect=get_window_rect_from_a11y(a11y_xml, app_name),
                source_elem=source_elem,
                elem_name=hop.get("elem_name", ""),
                elem_role=hop.get("elem_role", ""),
                edge_action=hop.get("edge_action"),
            )
            if match is not None:
                logger.info(
                    "Replay scroll-search found '%s' after scrolling %s "
                    "(%d step(s))",
                    display_name, direction, attempt + 1,
                )
                return match, obs
        logger.debug(
            "Replay scroll-search: '%s' not found scrolling %s within %d steps",
            display_name, direction, max_scrolls,
        )
    return None, obs


def _build_replay_hop(
    graph: StateGraph,
    source_state: str,
    target_state: str,
) -> Dict[str, Any]:
    """Build a single-hop descriptor (same shape used by semantic replay)
    from the edge ``source_state -> target_state``."""
    edata = graph.graph.edges.get((source_state, target_state), {})
    label = edata.get("element_label", "")
    elem_name = ""
    elem_role = ""
    if ": " in label:
        prefix, elem_name = label.split(": ", 1)
        parts = prefix.split(" ", 1)
        if len(parts) == 2:
            elem_role = parts[1].strip()
    return {
        "source_state": source_state,
        "expected_next": target_state,
        "label": label,
        "elem_name": elem_name,
        "elem_role": elem_role,
        "source_elem": _find_replay_source_element(
            graph, source_state, edata.get("element_id", "")
        ),
        "edge_action": edata.get("action"),
    }


def _replay_hop_live_first(env, app_name: str, hop: Dict[str, Any]) -> bool:
    """Replay one hop by clicking the element located *live* in the current
    a11y tree, falling back to the recorded raw coordinates only when no
    live match is found.

    This is the core of "click the current button, not the old pixel": for
    click-driven popups (VS Code Manage gear, Command Palette, profile
    sub-menus) the recorded coordinate is fragile because the popup's
    position/timing drifts on replay.  Re-locating the element by name/role
    in the live tree — and polling for it to appear if a parent menu is
    still opening — is far more robust.

    Returns True if a click (live or coordinate) was issued.
    """
    edge_action = hop.get("edge_action")

    # Non-click actions (TYPE/PRESS/scroll/...) don't need a live element.
    if _semantic_replay_can_use_raw_action(edge_action):
        _execute_action_sequence(env, edge_action)
        time.sleep(REPLAY_WAIT_S)
        return True

    obs = env._get_obs()
    a11y_xml = obs.get("accessibility_tree")
    match = None
    if a11y_xml:
        try:
            elements = filter_nodes_for_app(a11y_xml, app_name)
        except Exception:
            elements = []
        if elements:
            match = _find_semantic_replay_element(
                live_elements=elements,
                app_name=app_name,
                window_rect=get_window_rect_from_a11y(a11y_xml, app_name),
                source_elem=hop.get("source_elem") or {},
                elem_name=hop.get("elem_name", ""),
                elem_role=hop.get("elem_role", ""),
                edge_action=edge_action,
            )
    # Element not visible yet — it may live in a popup the previous hop is
    # still opening.  Poll for it before falling back to coordinates.
    if match is None:
        match, _ = _wait_for_replay_hop_element(env, app_name, hop)

    # Still not found — on a phone the target may be an off-screen row in a
    # long scrollable list.  Scroll to hunt for it before the (fragile)
    # coordinate fallback, which would click whatever row sits at the old
    # pixel position.
    if match is None:
        match, scroll_obs = _scroll_search_replay_element(env, app_name, hop)
        if match is not None:
            obs = scroll_obs or obs

    if match is not None:
        cx, cy = _semantic_replay_click_point(
            match, hop.get("source_elem") or {}, edge_action
        )
        _execute_action_sequence(env, {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": cx, "y": cy},
        })
        time.sleep(REPLAY_WAIT_S)
        return True

    # Fallback: recorded raw coordinates (legacy behaviour).
    if isinstance(edge_action, (dict, list)) and edge_action:
        logger.debug(
            "Replay hop: live match for '%s' failed, using recorded coordinates",
            hop.get("elem_name", "") or hop.get("label", ""),
        )
        _execute_action_sequence(env, edge_action)
        time.sleep(REPLAY_WAIT_S)
        return True
    return False


def _semantic_replay_to_target(
    graph: StateGraph,
    env,
    app_name: str,
    target_state: str,
) -> tuple[bool, Dict[str, Any]]:
    """Navigate to a target state by matching each edge's source element live."""
    root_state = _find_root_state(graph)
    if root_state is None:
        logger.debug("Semantic replay: no root state found")
        return False, env._get_obs()

    if target_state == root_state:
        return True, env._get_obs()

    path = graph.shortest_path(root_state, target_state)
    if not path or len(path) < 2:
        logger.debug("Semantic replay: no path from root to %s", target_state[:8])
        return False, env._get_obs()

    hops = []
    for i in range(len(path) - 1):
        edata = graph.graph.edges.get((path[i], path[i + 1]), {})
        label = edata.get("element_label", "")
        elem_name = ""
        elem_role = ""
        if ": " in label:
            prefix, elem_name = label.split(": ", 1)
            parts = prefix.split(" ", 1)
            if len(parts) == 2:
                elem_role = parts[1].strip()
        hops.append({
            "source_state": path[i],
            "expected_next": path[i + 1],
            "label": label,
            "elem_name": elem_name,
            "elem_role": elem_role,
            "source_elem": _find_replay_source_element(
                graph, path[i], edata.get("element_id", "")
            ),
            "edge_action": edata.get("action"),
        })

    logger.info(
        "Semantic replay: root=%s 閳?target=%s (%d hops): %s",
        root_state[:8], target_state[:8], len(hops),
        " 閳?".join(h["label"] for h in hops),
    )

    for hop_idx, hop in enumerate(hops):
        obs = env._get_obs()
        a11y_xml = obs.get("accessibility_tree")
        if not a11y_xml:
            logger.debug("Semantic replay: no a11y tree at hop %d", hop_idx)
            return False, obs

        try:
            elements = filter_nodes_for_app(a11y_xml, app_name)
        except Exception:
            logger.debug("Semantic replay: filter failed at hop %d", hop_idx)
            return False, obs

        edge_action = hop.get("edge_action")
        if _semantic_replay_can_use_raw_action(edge_action):
            _execute_action_sequence(env, edge_action)
            time.sleep(REPLAY_WAIT_S)
            continue

        match = _find_semantic_replay_element(
            live_elements=elements,
            app_name=app_name,
            window_rect=get_window_rect_from_a11y(a11y_xml, app_name),
            source_elem=hop.get("source_elem") or {},
            elem_name=hop.get("elem_name", ""),
            elem_role=hop.get("elem_role", ""),
            edge_action=edge_action,
        )
        if match is None:
            display_name = (
                _replay_source_display_name(hop.get("source_elem") or {})
                or hop.get("elem_name", "")
            )
            # Direction 1: the element may belong to a click-driven menu/popup
            # opened by the previous hop that has not rendered into the a11y
            # tree yet (VS Code Manage gear, Command Palette, profile menus).
            # Poll for it before giving up instead of failing immediately.
            match, poll_obs = _wait_for_replay_hop_element(env, app_name, hop)
            if match is not None:
                obs = poll_obs or obs
                logger.info(
                    "Semantic replay: element '%s' appeared after popup settle "
                    "at hop %d", display_name, hop_idx,
                )
            else:
                # Direction 2: on a phone the element may be an off-screen row
                # in a long scrollable list (Settings "All apps").  Scroll to
                # hunt for it before declaring the hop a failure.
                match, scroll_obs = _scroll_search_replay_element(
                    env, app_name, hop
                )
                if match is not None:
                    obs = scroll_obs or obs
                    logger.info(
                        "Semantic replay: element '%s' found by scroll-search "
                        "at hop %d", display_name, hop_idx,
                    )
                else:
                    logger.debug(
                        "Semantic replay: element '%s' not found at hop %d "
                        "(%d candidates, popup settle + scroll exhausted)",
                        display_name, hop_idx, len(elements),
                    )
                    return False, obs

        cx, cy = _semantic_replay_click_point(
            match, hop.get("source_elem") or {}, edge_action
        )
        logger.debug(
            "Semantic replay hop %d: clicking '%s' at (%d, %d)",
            hop_idx,
            _replay_source_display_name(hop.get("source_elem") or {})
            or hop.get("elem_name", ""),
            cx, cy,
        )
        _execute_action_sequence(env, {
            "action_type": "CLICK",
            "parameters": {"button": "left", "x": cx, "y": cy},
        })
        time.sleep(REPLAY_WAIT_S)

    obs = _get_obs_resilient(
        env,
        require_a11y=bool(getattr(env, "require_a11y_tree", True)),
    )
    arrived = _compute_current_state_id(obs, app_name, env=env)
    if arrived == target_state or (
        arrived and graph.visual_state_matches(arrived, target_state)
    ):
        logger.info("Semantic replay succeeded: arrived at %s", target_state[:8])
        return True, obs

    logger.debug(
        "Semantic replay: arrived at %s instead of %s",
        (arrived or "None")[:8], target_state[:8],
    )
    return False, obs


def _enforce_settings_home_anchor(env, app_name: str) -> bool:
    """Try to move Settings to home/sidebar page and verify anchor labels."""
    for _ in range(3):
        obs = env._get_obs()
        a11y = obs.get("accessibility_tree")
        if not a11y:
            time.sleep(1.0)
            continue

        no_subtree_ss = _save_no_subtree_screenshot(
            obs.get("screenshot"), app_name, "enforce_home_anchor",
        )
        elems = filter_nodes_for_app(
            a11y,
            app_name,
            debug_screenshot_path=no_subtree_ss,
        )
        if not elems:
            time.sleep(1.0)
            continue

        names = {e.name for e in elems if e.name}
        if any(anchor in names for anchor in SETTINGS_HOME_ANCHORS):
            return True

        back_elem = next((e for e in elems if (e.name or "") == "All Settings"), None)
        if back_elem is not None:
            click = {
                "action_type": "CLICK",
                "parameters": {
                    "button": "left",
                    "x": back_elem.screen_x + back_elem.width // 2,
                    "y": back_elem.screen_y + back_elem.height // 2,
                },
            }
            _execute_action_sequence(env, click)
            time.sleep(ACTION_WAIT_S)
            continue

        break
    return False


# 鈹€鈹€ Process management helpers 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _compute_current_state_id(
    obs: Dict[str, Any], app_name: str,
    env=None,
) -> Optional[str]:
    """Compute the state ID from the current observation.

    When *env* is provided, retries up to ``A11Y_RETRY_ATTEMPTS`` times if
    the a11y tree yields 鈮? elements (transient rendering delay).  Falls
    back to visual pHash only on the final attempt.  Returns None on
    failure 鈥?never raises.
    """
    max_retries = A11Y_RETRY_ATTEMPTS if env else 0
    for attempt in range(1 + max_retries):
        try:
            a11y_xml = obs.get("accessibility_tree")
            if a11y_xml:
                no_subtree_ss = _save_no_subtree_screenshot(
                    obs.get("screenshot"), app_name, "compute_state_id",
                )
                elements = filter_nodes_for_app(
                    a11y_xml,
                    app_name,
                    debug_screenshot_path=no_subtree_ss,
                )
                if len(elements) > 2:
                    return StateGraph.compute_a11y_state_id(elements)
                if (
                    getattr(env, "require_a11y_tree", False)
                    and obs.get("screenshot")
                    and get_window_rect_from_a11y(a11y_xml, app_name)
                ):
                    return StateGraph.compute_visual_state_id(obs.get("screenshot"))
            # Visual fallback only on the final attempt, and only when this
            # run is not expected to be a11y-backed. Mixing pHash IDs with
            # a11y skeleton IDs creates false arrival mismatches.
            if attempt >= max_retries and not getattr(env, "require_a11y_tree", False):
                ss = obs.get("screenshot")
                if ss:
                    return StateGraph.compute_visual_state_id(ss)
        except Exception as e:
            if attempt >= max_retries:
                logger.debug("Failed to compute state ID: %s", e)
                return None
        # Retry: re-fetch observation
        if attempt < max_retries and env:
            logger.debug(
                "a11y retry %d/%d in _compute_current_state_id for '%s'",
                attempt + 1, max_retries, app_name,
            )
            time.sleep(A11Y_RETRY_INTERVAL_S)
            obs = _get_obs_resilient(
                env,
                previous_obs=obs,
                require_a11y=bool(getattr(env, "require_a11y_tree", True)),
                attempts=1,
            )
    return None


def _get_process_name(app_name: str) -> str:
    """Derive a process name for pkill from the app name."""
    binary = APP_BINARY_MAP.get(app_name, app_name.lower())
    return binary.split()[0].split("/")[-1]


def _window_focus_candidates(app_name: str) -> List[str]:
    """Return likely wmctrl title/class candidates for an app."""
    candidates: List[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in candidates:
            candidates.append(text)

    binary = APP_BINARY_MAP.get(app_name, "")
    if binary:
        binary_name = binary.split()[0].split("/")[-1]
        add(binary_name)
        add(binary_name.replace("-", " "))
    for alias in APP_A11Y_NAME_MAP.get(app_name, []):
        add(alias)
    add(_APP_SEARCH_NAME.get(app_name, ""))
    add(app_name)
    return candidates


def _run_vm_command(env, command: List[str], timeout: float = 10) -> str:
    if mobile_ops.is_android_env(env):
        return mobile_ops.run_vm_command(env, command, timeout=timeout)
    payload = json.dumps({
        "command": command,
        "shell": False,
    })
    resp = requests.post(
        env.controller.http_server + "/execute",
        headers={"Content-Type": "application/json"},
        data=payload,
        timeout=timeout,
    )
    try:
        body = resp.json()
    except Exception:
        return ""
    return str(body.get("output", "") or "")


def _focus_app_window(env, app_name: str) -> bool:
    """Raise the target app window using title/class aliases."""
    if mobile_ops.is_android_env(env):
        return mobile_ops.focus_app_window(env, app_name)
    for candidate in _window_focus_candidates(app_name):
        try:
            _run_vm_command(env, ["wmctrl", "-a", candidate], timeout=10)
            time.sleep(0.5)
            obs = env._get_obs()
            a11y = obs.get("accessibility_tree")
            if a11y and check_app_focused(a11y, app_name):
                logger.info("Focus recovered via wmctrl candidate '%s'", candidate)
                return True
        except Exception as exc:
            logger.debug(
                "wmctrl focus candidate '%s' failed for '%s': %s",
                candidate,
                app_name,
                exc,
            )
    return False


def _maximize_app_window(env, app_name: str) -> None:
    """Best-effort maximize of the target window after launch/focus."""
    if mobile_ops.is_android_env(env):
        mobile_ops.maximize_app_window(env, app_name)
        return
    try:
        if not _focus_app_window(env, app_name):
            # a11y-free visual route (#39): the a11y tree is empty, so
            # _focus_app_window (which consults it) always fails and maximize was
            # silently skipped — leaving Settings a small window that exposes the
            # Dock + wallpaper, which the visual app-focus guard then reads as
            # OFF-APP → endless kill/relaunch (settings 19x reset, 2026-07-03).
            # Fall back to the a11y-free surface (wmctrl -l title match) which
            # already un-hides + maximizes + activates the window by id.
            if _surface_app_window(env, app_name):
                logger.info("Maximized app window for '%s' (a11y-free surface)", app_name)
            else:
                logger.debug("Maximize skipped: could not focus '%s'", app_name)
            return
        _run_vm_command(
            env,
            ["wmctrl", "-r", ":ACTIVE:", "-b", "add,maximized_vert,maximized_horz"],
            timeout=10,
        )
        time.sleep(0.5)
        logger.info("Maximized app window for '%s'", app_name)
    except Exception as exc:
        logger.debug("Maximize failed for '%s': %s", app_name, exc)


def _surface_app_window(env, app_name: str) -> bool:
    """a11y-free: force the target app window to be VISIBLE on screen.

    Some apps (LibreOffice in the docker VM) map their window MINIMISED/hidden on
    launch, so the screenshot stays on the desktop and the visual app-focus judge
    reports off-app forever — the launch then loops / aborts with 0 nodes even
    though the window exists (calc/impress, 2026-06-30 #39). Unlike
    ``_focus_app_window``, this does NOT consult the a11y tree (empty in route B):
    it enumerates windows via ``wmctrl -l``, matches the target by title alias,
    and un-minimises + un-shades + maximises + activates it by window id.
    Returns True if a matching window was surfaced.
    """
    if mobile_ops.is_android_env(env):
        return False
    try:
        listing = _run_vm_command(env, ["wmctrl", "-l"], timeout=10)
    except Exception as exc:
        logger.debug("surface: wmctrl -l failed for '%s': %s", app_name, exc)
        return False
    cands = [c.lower() for c in _window_focus_candidates(app_name) if c]
    for line in listing.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        wid, title = parts[0], parts[3]
        tl = title.lower()
        if not any(c in tl for c in cands):
            continue
        for args in (["-ir", wid, "-b", "remove,hidden"],
                     ["-ir", wid, "-b", "remove,shaded"],
                     ["-ir", wid, "-b", "add,maximized_vert,maximized_horz"],
                     ["-ia", wid]):
            try:
                _run_vm_command(env, ["wmctrl"] + args, timeout=10)
            except Exception:
                pass
        logger.debug("surface: raised '%s' window id=%s (%s)", app_name, wid, title)
        return True
    return False


def _get_app_window_bbox(env, app_name: str):
    """a11y-free: the target window's REAL pixel rect via ``wmctrl -lG``, matched by
    title alias. Returns [x, y, w, h] px, or None to fall back to the VLM window bbox.

    Used to crop grounding to the actual app window so the GNOME **Dock (left column)**
    and **top bar (time / Activities)** — which sit OUTSIDE the window — get dropped
    instead of clicked. Clicking them opens the clock/other apps and leaves Settings,
    which the app-focus guard then reads as off-app → relaunch loop (2026-07-03:
    28 resets in one run, the dominant reset source). ``wmctrl -lG`` line format:
    ``wid desktop x y w h host title``. NOTE: under some WMs x/y can carry a small
    decoration offset — callers apply WINDOW_MARGIN, and Dock/top-bar sit well
    outside the window so the margin never clips real rows."""
    if mobile_ops.is_android_env(env):
        return None
    try:
        listing = _run_vm_command(env, ["wmctrl", "-lG"], timeout=10)
    except Exception as exc:
        logger.debug("window-bbox: wmctrl -lG failed for '%s': %s", app_name, exc)
        return None
    cands = [c.lower() for c in _window_focus_candidates(app_name) if c]
    for line in (listing or "").splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        title = parts[7].lower()
        if not any(c in title for c in cands):
            continue
        try:
            x, y, w, h = int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5])
        except ValueError:
            continue
        if w > 0 and h > 0:
            logger.info("window-bbox '%s' = [x=%d y=%d w=%d h=%d] (wmctrl -lG)",
                        app_name, x, y, w, h)
            return [x, y, w, h]
    logger.debug("window-bbox: no matching window for '%s'", app_name)
    return None


def _count_app_elements(obs: Dict[str, Any], app_name: str) -> int:
    """Number of app-relevant a11y elements in *obs* (0 if tree missing)."""
    a11y = obs.get("accessibility_tree")
    if not a11y:
        return 0
    try:
        return len(filter_nodes_for_app(a11y, app_name))
    except Exception:
        return 0


def _ensure_nonempty_root_obs(
    env, app_name: str, obs: Dict[str, Any],
    min_elements: int = 1, max_tries: int = 3,
) -> Dict[str, Any]:
    """Recover an empty root a11y dump (text_editor-type failure).

    Symptom: the app window is rendered (screenshot is a full UI) but the
    accessibility tree comes back with 0 elements because the dump raced the
    window paint or the window was never focused/maximized. Without this the
    root state registers with nothing to explore → 1-node graph regardless of
    budget. Re-focus + re-maximize + settle + re-dump until elements appear.

    Desktop only — Android has its own scroll-aggregate path and self-heal
    guard, so it is returned unchanged.
    """
    if mobile_ops.is_android_env(env):
        return obs
    n = _count_app_elements(obs, app_name)
    if n >= min_elements:
        return obs
    for attempt in range(max_tries):
        logger.warning(
            "Root a11y empty (%d elements) for '%s'; "
            "refocus+remaximize+redump (try %d/%d)",
            n, app_name, attempt + 1, max_tries,
        )
        _focus_app_window(env, app_name)
        _maximize_app_window(env, app_name)
        time.sleep(2.0)
        obs = _get_obs_resilient(env, require_a11y=True)
        n = _count_app_elements(obs, app_name)
        if n >= min_elements:
            logger.info(
                "Root a11y recovered: %d elements for '%s' after %d retr%s",
                n, app_name, attempt + 1, "y" if attempt == 0 else "ies",
            )
            return obs
    logger.warning(
        "Root a11y still empty (%d) for '%s' after %d tries; "
        "registering as-is", n, app_name, max_tries,
    )
    return obs


def _active_window_wm_class(env) -> str:
    """Return the WM_CLASS of the currently-active (foreground) X window.

    Used to verify the target app is actually the raised/foreground window —
    the a11y subtree being present only proves the app launched, not that it is
    on top (the 'wrong-app collection' bug: app launches in the background while
    a stale Calc/VLC stays raised, so the VLM operates on the wrong screenshot).
    xprop is reliable in the VM (xdotool returns nothing). Best-effort: returns
    "" on any failure.
    """
    if mobile_ops.is_android_env(env):
        return ""
    try:
        payload = json.dumps({
            "command": ["bash", "-lc",
                        "xprop -id $(xprop -root _NET_ACTIVE_WINDOW | "
                        "grep -o '0x[0-9a-f]*') WM_CLASS"],
            "shell": False,
        })
        resp = requests.post(
            env.controller.http_server + "/execute",
            headers={"Content-Type": "application/json"},
            data=payload, timeout=10,
        )
        out = resp.json().get("output", "") or ""
        # out like: WM_CLASS(STRING) = "gimp", "Gimp"
        if "=" in out:
            return out.split("=", 1)[1].strip()
        return out.strip()
    except Exception as e:
        logger.debug("_active_window_wm_class failed: %s", e)
        return ""


def _close_all_windows(env) -> None:
    """Close every visible window except desktop/panel/dock.

    Uses ``wmctrl -l`` to enumerate windows, then ``wmctrl -ic <id>`` to
    force-close each non-protected window.  Called during hard-reset and
    startup-reset to wipe extraneous popups (PolicyKit dialogs, file
    pickers, etc.) that survive killing the target app process.
    """
    if mobile_ops.is_android_env(env):
        mobile_ops.close_all_windows(env)
        return
    try:
        list_payload = json.dumps({
            "command": ["wmctrl", "-l"],
            "shell": False,
        })
        resp = requests.post(
            env.controller.http_server + "/execute",
            headers={"Content-Type": "application/json"},
            data=list_payload,
            timeout=10,
        )
        output = resp.json().get("output", "")

        for line in output.strip().splitlines():
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            wid = parts[0]
            title = parts[3].lower()

            if any(p in title for p in PROTECTED_WINDOW_TITLES):
                continue

            close_payload = json.dumps({
                "command": ["wmctrl", "-ic", wid],
                "shell": False,
            })
            requests.post(
                env.controller.http_server + "/execute",
                headers={"Content-Type": "application/json"},
                data=close_payload,
                timeout=5,
            )

        time.sleep(0.5)
    except Exception as e:
        logger.warning("_close_all_windows failed: %s", e)


def _kill_app(env, process_name: str) -> None:
    """Kill application via the /execute endpoint."""
    if mobile_ops.is_android_env(env):
        mobile_ops.kill_app(env, process_name)
        return
    try:
        payload = json.dumps({
            "command": ["pkill", "-f", process_name],
            "shell": False,
        })
        requests.post(
            env.controller.http_server + "/execute",
            headers={"Content-Type": "application/json"},
            data=payload,
            timeout=10,
        )
        logger.debug("Killed process: %s", process_name)
    except Exception as e:
        logger.warning("Failed to kill %s: %s", process_name, e)


def _clear_app_cache(env, app_name: str) -> None:
    """Run per-app cache/state clearing commands.

    These commands remove session-restore data (e.g. dconf last-panel)
    so the app opens fresh on next launch.
    """
    if mobile_ops.is_android_env(env):
        mobile_ops.clear_app_cache(env, app_name)
        return
    cmds = APP_CACHE_CLEAR_CMDS.get(app_name, [])
    for cmd in cmds:
        try:
            payload = json.dumps({
                "command": ["bash", "-c", cmd],
                "shell": False,
            })
            requests.post(
                env.controller.http_server + "/execute",
                headers={"Content-Type": "application/json"},
                data=payload,
                timeout=10,
            )
            logger.debug("Cache cleared: %s 鈫?%s", app_name, cmd)
        except Exception as e:
            logger.warning("Cache clear failed for %s (%s): %s", app_name, cmd, e)


_APP_SEARCH_NAME: Dict[str, str] = {
    "setting": "Settings",
    "Chrome": "Chrome",
    "LibreOffice writer": "LibreOffice Writer",
    "LibreOffice calc": "LibreOffice Calc",
    "GNU image": "GIMP",
    "calendar": "Calendar",
    "calculator": "Calculator",
    "terminal": "Terminal",
    "mines": "Mines",
    "text editor": "Text Editor",
    "system monitor": "System Monitor",
    "tweaks": "Tweaks",
    "clocks": "Clocks",
    "characters": "Characters",
    "font viewer": "Fonts",
    "disk usage": "Disk Usage",
    "document viewer": "Document Viewer",
    "image viewer": "Image Viewer",
    "logs": "Logs",
    "firefox": "Firefox",
    "thunderbird": "Thunderbird",
    "vlc": "VLC",
    "shotwell": "Shotwell",
    "rhythmbox": "Rhythmbox",
    "inkscape": "Inkscape",
    "transmission": "Transmission",
    "cheese": "Cheese",
    "scanner": "Document Scanner",
    "vs_code": "Visual Studio Code",
}


def _ensure_seed_file(env, vm_path: str, kind: str) -> bool:
    """Create a sample file inside the VM (idempotent) so an empty-content app
    has something to display. ``kind`` ∈ {txt, png, pdf}.

    txt is written directly; png/pdf are rendered with Pillow (present in the
    OSWorld VM). If Pillow is missing the snippet leaves the file absent and we
    fall back to launching the app empty (no worse than before).
    Returns True if the file exists in the VM after the call.
    """
    sample_text = (
        "GUI ReWalk sample document\\n\\n"
        "Line one of sample content.\\n"
        "Line two of sample content.\\n"
        "Line three of sample content.\\n"
    )
    script = (
        "import os\n"
        f"p = {vm_path!r}\n"
        "os.makedirs(os.path.dirname(p), exist_ok=True)\n"
        "ok = os.path.exists(p)\n"
        "if not ok:\n"
        f"    kind = {kind!r}\n"
        "    try:\n"
        "        if kind == 'txt':\n"
        f"            open(p, 'w').write({sample_text!r})\n"
        "            ok = True\n"
        "        else:\n"
        "            from PIL import Image, ImageDraw\n"
        "            img = Image.new('RGB', (1000, 760), 'white')\n"
        "            d = ImageDraw.Draw(img)\n"
        "            d.rectangle([40, 40, 960, 720], outline='black', width=4)\n"
        "            for i in range(6):\n"
        "                y = 120 + i * 90\n"
        "                d.line([90, y, 910, y], fill=(60, 60, 60), width=3)\n"
        "            d.text((110, 60), 'GUI ReWalk sample', fill='black')\n"
        "            img.save(p)\n"
        "            ok = True\n"
        "    except Exception as e:\n"
        "        print('seed_err', e)\n"
        "        ok = False\n"
        "print('seed_ok' if ok else 'seed_fail')\n"
    )
    try:
        env.controller.execute_python_command("exec(%r)" % script)
        return True
    except Exception as e:  # best-effort; launch will just open empty
        logger.warning("Seed file %s (%s) failed: %s", vm_path, kind, e)
        return False


def launch_app(env, app_name: str, appear_check=None) -> None:
    """Launch an application by simulating Activities search 鈥?the same
    way a human user would open it on the GNOME desktop.

    Steps: click Activities 鈫?type app name 鈫?Enter.
    This ensures the launched process inherits the full desktop session
    environment, avoiding crashes caused by missing env vars.
    """
    if mobile_ops.is_android_env(env):
        mobile_ops.launch_app(env, app_name)
        return
    search_name = _APP_SEARCH_NAME.get(app_name, app_name)
    binary = APP_BINARY_MAP.get(app_name, "")
    # Seed empty-content apps with a sample file so the real UI (toolbars,
    # menus, content actions) appears instead of an "Open"-only dead-end root.
    launch_target = binary
    seed = APP_SEED_FILE.get(app_name)
    if binary and seed:
        if _ensure_seed_file(env, seed[0], seed[1]):
            launch_target = f"{binary} {seed[0]}"
            logger.info("Seeded '%s' with %s", app_name, seed[0])
    if binary:
        # [REGION-SCROLL CHANGE 16] DETACH the launched app: without redirecting the
        # child's std streams + a new session, the app INHERITS the `python -c`
        # process's stdout/stderr pipe, and the guest /execute server blocks reading
        # that pipe until it closes — which never happens while the app runs, so every
        # launch hung the full execute timeout (~90s, measured every startup in real
        # collection logs). DEVNULL + start_new_session lets the command return in
        # ~0.5s. revert: drop the DEVNULL/start_new_session kwargs.
        script = (
            "import shlex, subprocess, time\n"
            f"subprocess.Popen(shlex.split({launch_target!r}), "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL, start_new_session=True)\n"
            "time.sleep(0.5)\n"
        )
        try:
            env.controller.execute_python_command("exec(%r)" % script)
            # The Popen status is unreliable (returns None even on success), so
            # don't trust it — poll for the window to actually appear. If it
            # shows up, we're done and must NOT fall through to the Super-key
            # Activities search (that fallback often strands us in an empty
            # Activities overview when its typing/Enter misfires under
            # automation — the "empty desktop" collection bug, 20250618).
            # Visual route (#39): give the direct launch a real budget so slow
            # apps (LibreOffice cold start ~15-30s) are detected instead of being
            # declared dead at 12s and triggering a fallback/relaunch loop that
            # kills the still-painting instance. a11y route keeps the short 12s.
            _direct_to = VISUAL_LAUNCH_TIMEOUT_S if appear_check is not None else 12
            if wait_for_app(env, app_name, timeout=_direct_to, appear_check=appear_check):
                logger.debug("Launched app directly: %s (%s)", app_name, binary)
                return
            logger.warning("Direct launch of %s did not surface a window in %ss; "
                           "falling back to Activities search", app_name, _direct_to)
        except Exception as e:
            logger.warning("Failed to launch %s directly: %s", app_name, e)

    try:
        ctrl = env.controller

        # 1. Press Super key to open Activities overview
        ctrl.execute_gui_action({
            "action_type": "PRESS",
            "parameters": {"key": "win"},
        })
        time.sleep(1.5)

        # 2. Type the app search name (typewrite only supports ASCII)
        ctrl.execute_gui_action({
            "action_type": "TYPE",
            "parameters": {"text": search_name},
        })
        time.sleep(1.5)

        # 3. Press Enter to launch the top result
        ctrl.execute_gui_action({
            "action_type": "PRESS",
            "parameters": {"key": "enter"},
        })

        logger.debug("Launched app via Activities search: %s (%s)",
                      app_name, search_name)
    except Exception as e:
        logger.warning("Failed to launch %s via Activities: %s", app_name, e)


def wait_for_app(env, app_name: str, timeout: float = APP_LAUNCH_TIMEOUT_S,
                 appear_check=None) -> bool:
    """Poll until the app appears.

    Desktop: poll until ``filter_nodes_for_app`` finds elements in the a11y tree.
    Android: the pure-visual emulator's accessibilityforwarder crashes, so the
    a11y tree is permanently empty and the a11y-based check would ALWAYS time out
    — every relaunch then falsely reports 'did not appear' and burns the whole
    wall-clock on bogus relaunch timeouts (root cause #3). On Android we instead
    verify the app actually surfaced via the foreground package/activity, with no
    a11y dependency.

    ``appear_check``: optional ``callable(screenshot_bytes) -> bool``. Supplied by
    the a11y-free DESKTOP visual route (#39), where the a11y tree is permanently
    empty so the a11y poll below would ALWAYS time out — making every launch wait
    the full ~90s and, worse, declare slow apps (LibreOffice cold start) "did not
    appear" so the caller relaunches and kills the still-painting instance in a
    loop (calc/impress 0-node abort, 2026-06-30). When given, we poll the
    SCREENSHOT through this check and return True the moment the target app is
    judged on-screen — removing the tax and giving slow apps time to paint.
    """
    if mobile_ops.is_android_env(env):
        return mobile_ops.wait_for_app(env, app_name, timeout=timeout)
    if appear_check is not None:
        # a11y-free visual route: judge the screenshot, not the (empty) a11y tree.
        start = time.time()
        while time.time() - start < timeout:
            try:
                # Force the window visible first: some apps (LibreOffice) map their
                # window minimised/hidden, so without this the judge sees only the
                # desktop forever and the launch loops/aborts (#39).
                _surface_app_window(env, app_name)
                obs = env._get_obs()
                ss = obs.get("screenshot")
                if ss and appear_check(ss):
                    return True
            except Exception as e:  # never let a flaky judge hang the launch
                logger.debug("wait_for_app visual check error: %s", e)
            time.sleep(VISUAL_APPEAR_POLL_S)
        return False
    start = time.time()
    while time.time() - start < timeout:
        obs = env._get_obs()
        a11y = obs.get("accessibility_tree")
        if a11y:
            no_subtree_ss = _save_no_subtree_screenshot(
                obs.get("screenshot"), app_name, "wait_for_app",
            )
            elements = filter_nodes_for_app(
                a11y,
                app_name,
                debug_screenshot_path=no_subtree_ss,
            )
            if len(elements) > 0:
                return True
        time.sleep(1.0)
    return False


def startup_reset_app(env, app_name: str, appear_check=None) -> bool:
    """Perform a clean startup reset identical to a hard-reset during exploration.

    Kills any existing instance, clears cached UI state (e.g. dconf last-panel
    for Settings), then relaunches and waits for the app to appear.  This
    ensures the initial page after VM boot matches what is seen after every
    subsequent rollback during exploration.

    Returns True if the app appeared within the timeout, False otherwise.
    """
    process_name = _get_process_name(app_name)
    logger.info("Startup reset: killing '%s' (if running)", app_name)
    _kill_app(env, process_name)
    time.sleep(HARD_RESET_SETTLE_S)

    logger.info("Startup reset: closing extraneous windows")
    _close_all_windows(env)

    logger.info("Startup reset: clearing cached state for '%s'", app_name)
    _clear_app_cache(env, app_name)

    logger.info("Startup reset: launching '%s'", app_name)
    launch_app(env, app_name, appear_check=appear_check)

    ready = wait_for_app(env, app_name, appear_check=appear_check)
    if ready:
        _maximize_app_window(env, app_name)
        logger.info("Startup reset: '%s' is ready", app_name)
    else:
        logger.warning("Startup reset: '%s' did not appear within timeout", app_name)
    return ready


# 鈹€鈹€ Foreign-app detection & dismissal 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _learn_a11y_app_names(
    obs: Dict[str, Any],
    app_name: str,
    memory: ExplorationMemory,
) -> None:
    """Extract ``<application>`` names from the a11y tree and register them
    in *memory* so that foreign-app detection recognises wrappers like
    ``gjs`` hosting ``gnome-control-center``.

    Heuristic: any ``<application>`` node that contains a ``<frame>`` or
    ``<window>`` whose elements overlap with ``filter_nodes_for_app`` output
    is considered the target app.  In practice, this simply registers the
    ``<application>`` name of the subtree that ``filter_nodes_for_app``
    matched.
    """
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return

    candidates = _build_app_name_candidates(app_name)

    for app_node in root.iter():
        if app_node.tag != "application":
            continue
        raw_name = (app_node.get("name", "") or "").strip()
        normalised = _normalize_app_name(raw_name)
        if not normalised:
            continue
        # If already a known candidate, nothing to learn
        if _matches_candidate(normalised, candidates):
            continue
        # Check whether this application node has frames with enough
        # interactive elements to be the target app (simple child count)
        frame_count = sum(
            1 for ch in app_node.iter()
            if ch.tag in ("frame", "window")
        )
        if frame_count > 0:
            # It has frames 鈥?check if filter_nodes_for_app would have
            # found elements here.  We use a lightweight check: if the
            # main filter returned elements, this is likely the right app.
            elements = filter_nodes_for_app(a11y_xml, app_name)
            if elements:
                memory.register_a11y_app_name(raw_name)
            break  # only learn from the first matching app node

# 鈹€鈹€ Page-relevance detection 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
# Two-layer check: (1) free heuristics, (2) VLM fallback.
# A page classified as "non-app" is kept as a leaf node in the graph:
# edges point to it, but BFS does not explore its elements.

_PAGE_RELEVANCE_PROMPT = """You are analyzing a UI screenshot during automated exploration of the "{app_name}" application on Ubuntu desktop.

Determine whether this page is a CORE page of "{app_name}" that should be explored further, or a NON-APP page that should be skipped.

NON-APP pages include:
- File picker / file manager dialogs (Open, Save, Select a picture, etc.)
- Color chooser / font picker dialogs
- Login / authentication forms for external services
- Web browser pages opened by the app
- Print dialogs
- "About" or license text windows
- Any OS-level system dialog not part of the app's main functionality
- Desktop / taskbar (the app lost focus)

CORE pages include:
- Settings panels, preference pages, configuration screens
- Any page that is part of the app's primary navigation structure

Respond in JSON: {{"is_core_page": true/false, "reason": "brief explanation"}}"""


def _should_explore_state(
    obs: Dict[str, Any],
    app_name: str,
    graph: StateGraph,
    state_id: str,
    agent=None,
    tracker=None,
) -> bool:
    """Decide whether a newly discovered state should be explored by BFS.

    Returns True for core app pages, False for system dialogs, file pickers,
    and other non-app pages (which are kept as leaf nodes).
    """
    # 鈹€鈹€ Layer 1: Free heuristics 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    if _detect_system_dialog(obs, app_name):
        logger.info("Page relevance (heuristic): non-app page for state %s", state_id[:8])
        return False

    # Check if state has zero elements (e.g. desktop).
    # When VLM is available, let it inspect the screenshot instead of
    # hard-skipping 鈥?popup menus may have 0 elements if the a11y
    # filter couldn't match the transient window structure.
    elems = graph.graph.nodes.get(state_id, {}).get("elements", [])
    if len(elems) == 0:
        if agent is None:
            logger.info("Page relevance: 0 elements for state %s 鈥?skip (no VLM)", state_id[:8])
            return False
        logger.info(
            "Page relevance: 0 elements for state %s 鈥?deferring to VLM",
            state_id[:8],
        )

    # 鈹€鈹€ Layer 2: VLM classification (1 call per new state) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€
    if agent is not None:
        screenshot = obs.get("screenshot")
        if screenshot:
            try:
                import numpy as np
                from PIL import Image
                from io import BytesIO

                img = Image.open(BytesIO(screenshot))
                img_array = np.array(img)
                prompt = _PAGE_RELEVANCE_PROMPT.format(app_name=app_name)
                response, pt, ct, _ = agent.predict_mm(prompt, [img_array])
                if tracker and (pt or ct):
                    tracker.record_llm_call(
                        "page_relevance", pt, ct,
                    )
                parsed = _safe_parse_json_response(response)
                if isinstance(parsed, dict):
                    is_core = parsed.get("is_core_page", True)
                    reason = parsed.get("reason", "")
                    if not is_core:
                        logger.info(
                            "Page relevance (VLM): non-app page for state %s 鈥?%s",
                            state_id[:8], reason,
                        )
                        return False
                    logger.debug(
                        "Page relevance (VLM): core page for state %s 鈥?%s",
                        state_id[:8], reason,
                    )
            except Exception as e:
                logger.debug("Page relevance VLM check failed: %s", e)

    # 鈹€鈹€ Layer 3: Duplicate-page dedup via coarse signature + VLM 鈹€鈹€鈹€鈹€鈹€鈹€
    # Representatives are "unique page types" confirmed by VLM within each
    # coarse-signature group.  A new state only needs to compare against
    # representatives, not every node in the group.
    candidates = graph.find_coarse_candidates(state_id)
    if candidates and agent is not None:
        # Collect representative nodes: those that were explored (or are
        # queued for exploration) 鈥?i.e. NOT marked no_explore.
        reps = [
            nid for nid in candidates
            if not graph.graph.nodes[nid].get("no_explore", False)
        ]
        # Compare against each representative; stop if any is a duplicate.
        for rep_id in reps:
            is_dup = _vlm_duplicate_page_check(
                graph, state_id, rep_id, agent, tracker,
            )
            if is_dup:
                logger.info(
                    "Duplicate page (VLM): %s same as %s 鈥?skip exploration",
                    state_id[:8], rep_id[:8],
                )
                return False

    return True


def _vlm_duplicate_page_check(
    graph: StateGraph,
    new_state_id: str,
    ref_state_id: str,
    agent,
    tracker=None,
) -> bool:
    """Ask VLM whether *new_state_id* is a duplicate page of *ref_state_id*.

    Returns True if the VLM says the pages have the same interactive
    elements and no new exploration is needed.
    """
    import numpy as np
    from PIL import Image

    def _load_screenshot(sid: str):
        ss_path = graph.graph.nodes[sid].get("screenshot_path", "")
        if not ss_path or not os.path.exists(ss_path):
            return None
        return np.array(Image.open(ss_path))

    img_new = _load_screenshot(new_state_id)
    img_ref = _load_screenshot(ref_state_id)
    if img_new is None or img_ref is None:
        return False

    try:
        response, pt, ct, _ = agent.predict_mm(
            _DUPLICATE_PAGE_PROMPT, [img_ref, img_new],
        )
        if tracker and (pt or ct):
            tracker.record_llm_call("duplicate_page_check", pt, ct)
        parsed = _safe_parse_json_response(response)
        if isinstance(parsed, dict):
            is_dup = parsed.get("is_duplicate", False)
            reason = parsed.get("reason", "")
            logger.info(
                "Duplicate page VLM: new=%s ref=%s dup=%s reason=%s",
                new_state_id[:8], ref_state_id[:8], is_dup, reason,
            )
            return bool(is_dup)
    except Exception as e:
        logger.debug("Duplicate page VLM check failed: %s", e)
    return False


_DUPLICATE_PAGE_PROMPT = """\
You are comparing two screenshots of a desktop application during automated UI exploration.

Image 1 (reference): A page that has ALREADY been discovered and will be explored.
Image 2 (new): A newly encountered page.

Determine whether the NEW page (Image 2) has the **same set of interactive elements** \
(buttons, sidebar items, menus, tabs, input fields, toggles) as the REFERENCE page (Image 1).

Pages should be considered DUPLICATES if:
- They are the same view/section of the app (same sidebar selection, same tab, same panel)
- The only differences are dynamic content (timestamps, log entries, counter values, list items)
- All navigation options and interactive controls are identical

Pages should be considered DIFFERENT if:
- A different sidebar item / tab / menu is selected
- New buttons, toggles, or navigation options appear
- The page layout or structure is noticeably different
- One page has a dialog/popup/search bar open while the other doesn't

Respond in JSON: {"is_duplicate": true/false, "reason": "brief explanation"}"""


# Patterns that identify system dialogs (file pickers, color choosers, etc.)
# These are same-app dialogs wrapping generic OS components 鈥?not worth exploring.
_SYSTEM_DIALOG_TITLES = {
    "select a picture", "select a file", "select a folder",
    "open", "save", "save as", "choose a file", "choose a folder",
    "select background picture", "select wallpaper",
    "choose a color", "select color",
    "add a printer", "select device",
}


def _node_is_showing(node: "ET.Element", state_ns: str) -> bool:
    """True when an a11y node is actually on-screen (showing/visible)."""
    for attr in ("showing", "visible"):
        v = node.get(attr) or node.get(f"{{{state_ns}}}{attr}")
        if str(v).strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _node_is_modal_or_active(node: "ET.Element", state_ns: str) -> bool:
    for attr in ("modal", "active"):
        v = node.get(attr) or node.get(f"{{{state_ns}}}{attr}")
        if str(v).strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _detect_system_dialog(obs: Dict[str, Any], app_name: str) -> bool:
    """Return True if the current screen shows a system dialog (file picker, etc.).

    Structural, content-agnostic detection (no per-app keyword lists):
    a genuine system dialog is a dedicated ``<dialog>`` / ``<file-chooser>`` /
    ``<color-chooser>`` window that has actually POPPED UP — i.e. it is
    ``showing``/``visible`` and is modal or the active surface.

    This deliberately does NOT key on sidebar labels (Recent/Documents/...):
    a file manager such as nautilus carries that sidebar on *every* page, so a
    keyword rule mistook normal folder navigation for a dialog and suppressed
    the real state transition (0-edge bug). Out-of-process pickers (modern GTK
    ``xdg-desktop-portal``) are already caught earlier by ``_detect_foreign_app``;
    this only needs to catch same-process modal dialogs.

    A background ``gnome-shell`` ``<dialog>`` placeholder (not showing) must NOT
    count — hence the showing/visible gate.
    """
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return False

    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return False

    state_ns = "https://accessibility.ubuntu.example.org/ns/state"
    dialog_tags = {
        "dialog", "file-chooser", "filechooser",
        "colorchooser", "color-chooser", "color-selection",
    }

    for node in root.iter():
        tag = node.tag.split("}")[-1].lower()
        if tag not in dialog_tags:
            continue
        if not _node_is_showing(node, state_ns):
            continue
        # showing + (modal or active or it's a chooser tag) => a real popup.
        if tag != "dialog" or _node_is_modal_or_active(node, state_ns):
            logger.debug(
                "System dialog detected structurally: <%s name=%r>",
                tag, (node.get("name") or "")[:40],
            )
            return True

    # Secondary: an explicitly-titled picker frame that is showing.
    for node in root.iter():
        tag = node.tag.split("}")[-1].lower()
        if tag in ("frame", "window", "dialog", "file-chooser"):
            title = (node.get("name") or "").strip().lower()
            if title in _SYSTEM_DIALOG_TITLES and _node_is_showing(node, state_ns):
                logger.debug("System dialog detected by title: '%s'", title)
                return True

    return False


def _detect_foreign_app(
    obs: Dict[str, Any],
    app_name: str,
    memory: Optional[ExplorationMemory] = None,
) -> bool:
    """Return True if the active window does NOT belong to *app_name*.

    Checks the a11y tree for the currently active ``<frame>``.  If the
    active frame lives under a different ``<application>`` than the
    target, the action has opened a foreign window (e.g. OAuth login,
    file picker, another app's dialog).

    When *memory* is provided, also checks against runtime-learned a11y
    application names (handles wrappers like ``gjs`` hosting
    ``gnome-control-center``).
    """
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return False

    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return False

    state_ns = "https://accessibility.ubuntu.example.org/ns/state"
    candidates = _build_app_name_candidates(app_name)

    # Merge runtime-learned names into candidates
    runtime_names = memory.known_a11y_app_names if memory else set()

    for app_node in root.iter():
        if app_node.tag != "application":
            continue
        for frame in app_node.iter():
            if frame.tag not in ("frame", "window"):
                continue
            if frame.get(f"{{{state_ns}}}active", "false") != "true":
                continue
            # Found the active frame 鈥?check its parent application
            owner = _normalize_app_name(app_node.get("name", ""))
            if _matches_candidate(owner, candidates):
                return False  # active window belongs to target app
            # Also check frame title (some apps use generic app names)
            frame_name = _normalize_app_name(frame.get("name", ""))
            if _matches_candidate(frame_name, candidates):
                return False
            # Check runtime-learned names (e.g. 'gjs' learned at startup)
            if owner in runtime_names:
                return False
            logger.info(
                "Foreign app detected: active frame '%s' under "
                "application '%s' (target='%s')",
                frame.get("name", ""), app_node.get("name", ""), app_name,
            )
            return True

    # No active frame found at all 鈥?ambiguous, don't flag
    return False


def _dismiss_foreign_window(env, app_name: str) -> None:
    """Close the foreground foreign window and refocus the target app.

    Uses ``xdotool`` to send Alt+F4 to the active window, then
    ``wmctrl`` to raise the target app.
    """
    try:
        # Alt+F4 to close the active (foreign) window
        _run_vm_command(env, ["xdotool", "key", "alt+F4"], timeout=10)
        time.sleep(1.5)

        _focus_app_window(env, app_name)
        time.sleep(0.5)
        logger.debug("Dismissed foreign window, refocused '%s'", app_name)
    except Exception as e:
        logger.warning("Failed to dismiss foreign window: %s", e)


# 鈹€鈹€ Focus recovery (D10) 鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€鈹€

def _recover_focus(
    env, obs: Dict[str, Any], app_name: str
) -> Dict[str, Any]:
    """Re-focus the target app if it lost focus after an action."""
    a11y_xml = obs.get("accessibility_tree")
    if not a11y_xml:
        return obs

    if check_app_focused(a11y_xml, app_name):
        return obs

    for attempt in range(FOCUS_RECOVERY_ATTEMPTS):
        if _focus_app_window(env, app_name):
            time.sleep(1.0)
            obs = env._get_obs()
            new_a11y = obs.get("accessibility_tree")
            if new_a11y and check_app_focused(new_a11y, app_name):
                logger.info(
                    "Focus recovered (wmctrl, attempt %d)", attempt + 1
                )
                return obs

    logger.warning(
        "Focus recovery failed after %d attempts for '%s'",
        FOCUS_RECOVERY_ATTEMPTS, app_name,
    )
    return obs
