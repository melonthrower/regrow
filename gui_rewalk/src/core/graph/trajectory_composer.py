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
Trajectory composition: enumerate multi-hop paths through the state graph
and synthesise high-level instructions via the LLM.

Implements Design Decision D6.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

import networkx as nx
import numpy as np
from PIL import Image
from io import BytesIO

from .state_graph import StateGraph
from ...config.prompt import SYS_TASK_SUMMARY

logger = logging.getLogger("desktopenv.graph.composer")

# Minimum out-degree for a state to be considered "interesting"
MIN_OUTDEGREE = 1


def compose_trajectories(
    graph: StateGraph,
    agent,
    max_path_length: int = 10,
    max_trajectories: int = 50,
    os_type: str = "ubuntu",
) -> List[Dict[str, Any]]:
    """Enumerate paths and synthesise trajectory instructions.

    Parameters
    ----------
    graph : StateGraph
        Fully explored state graph.
    agent : GUIGenAgent
        LLM agent for instruction synthesis.
    max_path_length : int
        Maximum number of edges per trajectory.
    max_trajectories : int
        Cap on the total number of composed trajectories.
    os_type : str
        Platform string for prompt formatting.

    Returns
    -------
    list of dict
        Each dict: ``{instruction, trajectory, graph_path}``.
    """
    G = graph.graph

    # Select "interesting" states — those with multiple outgoing edges
    interesting = [
        n for n in G.nodes
        if G.out_degree(n) >= MIN_OUTDEGREE
        and not G.nodes[n].get("unreachable", False)
    ]

    if len(interesting) < 2:
        logger.warning("Too few interesting states (%d) — skipping composition", len(interesting))
        return []

    composed: List[Dict[str, Any]] = []

    for src in interesting:
        for dst in interesting:
            if src == dst:
                continue
            if len(composed) >= max_trajectories:
                break

            # Find the shortest path
            try:
                path = nx.shortest_path(G, src, dst)
            except nx.NetworkXNoPath:
                continue

            if len(path) - 1 > max_path_length:
                continue

            # Build step-by-step narrative from edge semantics
            steps = []
            for i in range(len(path) - 1):
                edge = G.edges[path[i], path[i + 1]]
                label = edge.get("element_label", "")
                desc = edge.get("semantic_description", "")
                action = edge.get("action", {})

                step_text = desc if desc else label
                steps.append({
                    "step": i + 1,
                    "from_state": path[i],
                    "to_state": path[i + 1],
                    "action": action,
                    "element_label": label,
                    "semantic_description": desc,
                    "step_text": step_text,
                })

            narrative = "\n".join(
                f"Step {s['step']}: {s['step_text']}" for s in steps
            )

            # Synthesise instruction via LLM
            instruction = _synthesise_instruction(
                agent, narrative, graph, path, os_type
            )

            composed.append({
                "instruction": instruction,
                "trajectory": steps,
                "graph_path": path,
            })

        if len(composed) >= max_trajectories:
            break

    logger.info("Composed %d trajectories from %d interesting states", len(composed), len(interesting))
    return composed


def _synthesise_instruction(
    agent,
    narrative: str,
    graph: StateGraph,
    path: List[str],
    os_type: str,
) -> str:
    """Call the LLM to produce a single high-level instruction from a step narrative."""
    prompt = SYS_TASK_SUMMARY.format(os_type=os_type)
    prompt += f"\n\nAction sequence:\n{narrative}\n\nSynthesise a single high-level task instruction."

    # Collect screenshots for context (first and last state)
    images = []
    for state_id in [path[0], path[-1]]:
        ss_path = graph.graph.nodes[state_id].get("screenshot_path", "")
        if ss_path:
            try:
                img = np.array(Image.open(ss_path))
                images.append(img)
            except Exception:
                pass

    try:
        response, _, _, _ = agent.predict_mm(prompt, images)
        parsed = agent.parse_json(response)
        if parsed and "task" in parsed:
            return parsed["task"]
        return response.strip()
    except Exception as e:
        logger.warning("LLM instruction synthesis failed: %s", e)
        return narrative


# ── Output formatting ────────────────────────────────────────────────────────

def format_trajectory_for_output(
    composed: Dict[str, Any],
    graph: StateGraph,
) -> List[Dict[str, Any]]:
    """Convert a composed trajectory into the ``example.json`` step-dict format.

    Each step dict contains the keys expected by the existing pipeline:
    ``step, action_type, action_json, screen_before, screen_after,
    sub_instruction, high_level_instruction``.

    Compound actions (D9) are expanded into individual steps.
    """
    steps = composed.get("trajectory", [])
    output: List[Dict[str, Any]] = []
    step_counter = 0

    for s in steps:
        from_state = s["from_state"]
        to_state = s["to_state"]
        action = s.get("action", {})
        description = s.get("semantic_description", s.get("step_text", ""))

        screen_before = graph.graph.nodes.get(from_state, {}).get("screenshot_path", "")
        screen_after = graph.graph.nodes.get(to_state, {}).get("screenshot_path", "")

        # Expand compound actions into separate steps
        action_list = action if isinstance(action, list) else [action]
        for a in action_list:
            step_counter += 1
            action_type = a.get("action_type", "CLICK") if isinstance(a, dict) else "CLICK"
            output.append({
                "step": step_counter,
                "action_type": action_type,
                "action_json": json.dumps(a) if isinstance(a, dict) else json.dumps({}),
                "screen_before": screen_before,
                "screen_after": screen_after,
                "sub_instruction": description,
                "high_level_instruction": composed.get("instruction", ""),
            })

    return output
