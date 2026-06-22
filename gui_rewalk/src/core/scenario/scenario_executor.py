"""
Scenario Executor: execute generated scenarios online in the VM,
collect trajectories, handle conditions, trigger exploration,
and supplement graphs.

Uses a11y-tree driven execution: LLM selects UI elements by index,
coordinates come from the OS accessibility layer (precise), not from
LLM pixel prediction.

Reuses:
- gui_gen_agent.py: predict_mm()
- traversal.py: startup_reset_app()
- state_graph.py: StateGraph
- app_filter.py: filter_nodes_for_app() → UIElement with exact bbox
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from ...utils.utils import save_image
from ..graph.app_filter import UIElement, filter_nodes_for_app
from ..graph.traversal import startup_reset_app
from .graph_supplement import GraphSupplement
from .graph_enricher import GraphEnricher
from .scenario_generator import Scenario, ScenarioStep, Constraint
from OSWorld.desktop_env.actions import KEYBOARD_KEYS

logger = logging.getLogger("desktopenv.scenario.executor")

# ── HOTKEY key normalization ───────────────────────────────────────────
# LLMs often produce key names that differ from pyautogui's expected set.
_KEY_ALIASES: Dict[str, str] = {
    "control": "ctrl", "control_l": "ctrl", "control_r": "ctrlright",
    "super": "win", "super_l": "win", "super_r": "winright", "meta": "win",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left",
    "arrowright": "right", "page_up": "pageup", "page_down": "pagedown",
    "caps_lock": "capslock", "num_lock": "numlock", "scroll_lock": "scrolllock",
    "print_screen": "printscreen", "backspace_key": "backspace",
    "space": " ", "spacebar": " ",
}


def _normalize_key(key: str) -> Optional[str]:
    """Normalize an LLM-generated key name to a valid pyautogui key.

    Returns the normalized key string, or None if unmappable.
    """
    k = key.strip().lower()
    # direct match
    if k in KEYBOARD_KEYS:
        return k
    # alias lookup
    if k in _KEY_ALIASES:
        return _KEY_ALIASES[k]
    # strip trailing _l / _r and retry
    for suffix in ("_l", "_r", "left", "right"):
        base = k.removesuffix(suffix)
        if base and base in KEYBOARD_KEYS:
            return base
    return None

# ── Condition evaluation prompt ─────────────────────────────────────────

SYS_CONDITION_EVALUATOR = """\
Observe the current screenshot and determine whether the following condition
is true or false:

Condition: "{condition}"

Judge based on visible UI elements (toggle states, list contents, text
presence, etc.).

Respond in JSON (no markdown fences):
{{"result": true, "reasoning": "your reasoning", "confidence": 0.85}}
"""

SYS_EXPLORATION_GUIDE = """\
You are exploring a desktop application to discover new features.

Exploration goal: {hint}
Application: {app_name}

Navigate the UI to find and interact with the described feature. When you
have found and interacted with it (or determined it doesn't exist), output
the FINISHED action.
"""

SYS_A11Y_ACTION = """\
You are a desktop GUI automation agent. You see a screenshot and a numbered
list of interactive UI elements detected by the OS accessibility layer.
Prefer picking elements by index — coordinates are computed automatically.
If the element you want is NOT in the list (the accessibility layer misses
some controls), you may act directly by pixel coordinates read from the
screenshot instead: add "x" and "y" to the action. Do not give up or call
IMPOSSIBLE merely because a target is absent from the list — look at the
screenshot and click its coordinates.

Overall user request:
{overall_instruction}

Current sub-goal:
{instruction}
{history_block}
Known graph context for the current page:
{graph_context}
{value_hint}
Interactive elements:
{element_list}

Choose ONE action. Respond in JSON only (no markdown fences). For any action
that targets an element you may use EITHER "element_id" (from the list) OR
"x"/"y" pixel coordinates (when the target is not listed):
  Click:       {{"thought": "...", "action": "CLICK", "element_id": 5}}
  Click (coord):{{"thought": "...", "action": "CLICK", "x": 640, "y": 320}}
  Double-click:{{"thought": "...", "action": "LEFT_DOUBLE", "element_id": 3}}
  Right-click: {{"thought": "...", "action": "RIGHT_SINGLE", "element_id": 7}}
  Hover:       {{"thought": "...", "action": "HOVER", "element_id": 4}}
  Type text:   {{"thought": "...", "action": "TYPE", "text": "query"}}
  Scroll:      {{"thought": "...", "action": "SCROLL", "element_id": 3, "direction": "down", "amount": 3}}
  Keyboard:    {{"thought": "...", "action": "HOTKEY", "keys": ["ctrl", "c"]}}
  Drag:        {{"thought": "...", "action": "DRAG", "start_element_id": 5, "end_element_id": 8}}
  Whole task done: {{"thought": "...", "action": "FINISHED"}}
  Whole task impossible: {{"thought": "...", "action": "IMPOSSIBLE", "reason": "requested item or option is not available"}}

Use FINISHED when the current goal is achieved (the page already shows the
target state, or your action this turn completes it). Sub-goal boundaries within
a multi-step task are recorded automatically — you do NOT emit any special
"step done" action; just keep acting until the goal is met, then FINISHED.
Use IMPOSSIBLE only when the entire overall user request has been proven
impossible after checking the relevant UI evidence. Do not use IMPOSSIBLE just
because one optional path failed if another reasonable path remains.

IMPORTANT — stay inside the target app:
- You are ALREADY inside the target application. Do NOT try to "reopen" or
  "relaunch" it.
- NEVER press the Super/Win key (alone or as a hotkey). It opens the system
  Activities overview and takes you OUT of the app — you will get stuck.
- Do NOT close the application window.
- If you cannot find the target in the element list, FIRST look at the
  screenshot and click its pixel coordinates directly; or SCROLL to reveal
  more elements; or pick a navigation element. Only if it is genuinely absent
  after looking, use IMPOSSIBLE. Never wander out of the app.

EFFICIENCY — when several ways reach the goal, pick the one with the FEWEST
total actions:
- A numeric value with +/- stepper buttons AND a text field: if the target is
  1-2 steps from the current value (e.g. 3 → 4), click the +/- button; if it's
  far (e.g. 3 → 9) or arbitrary, type the number directly. Choose whichever
  takes fewer actions.
- Prefer a direct control over a multi-step detour. Don't open menus/dialogs
  you don't need. Count the clicks and choose the shortest path to the goal.
"""


SYS_REVERSE_INFERENCE = """\
You are an expert at analyzing UI changes in desktop screenshots.

I provide two screenshots: BEFORE and AFTER executing an action.
Action performed: {action}
Clicked element: {element}
Step goal: {goal}

Analyze the visual difference and respond in JSON (no markdown fences):
{{
  "sub_instruction": "Concise description of what this action accomplished (e.g. 'Toggled Sunday repeat on for the alarm')",
  "analysis": "Brief description of what changed visually between the two screenshots",
  "had_effect": true,
  "step_completed": true
}}

Rules:
- Focus on meaningful UI changes (toggle states, page transitions, dialogs, text changes)
- Ignore system changes (clock time, cursor position)
- sub_instruction should read like a step in a tutorial — describe the RESULT, not the intent
- If nothing meaningful changed, set had_effect to false
- step_completed: true if the step goal has been achieved by this action (or was already achieved), false if more actions are needed
"""


class ScenarioExecutor:
    """Execute scenarios in the VM and collect trajectories."""

    def __init__(
        self,
        agent,
        env,
        ocr,
        supplement: GraphSupplement,
        screenshot_dir: str,
        max_steps_per_scenario: int = 30,
        max_explore_steps: int = 10,
        default_app: str = "setting",
        graph_grounded_actions: bool = False,
        enable_graph_nav: bool = True,
    ):
        self.agent = agent
        self.env = env
        self.ocr = ocr
        self.supplement = supplement
        self.screenshot_dir = screenshot_dir
        self.max_steps_per_scenario = max_steps_per_scenario
        self.max_explore_steps = max_explore_steps
        self.default_app = default_app
        self.graph_grounded_actions = graph_grounded_actions
        self.enable_graph_nav = enable_graph_nav
        self.enricher: Optional[GraphEnricher] = None
        self._results: List[Dict] = []
        self._global_step_id: int = 0
        self._pending_snapshots: List[str] = []  # track snapshots for cleanup
        # Crash recovery: relaunch + retry a step at most this many times when
        # the target app appears to have crashed mid-step.
        self.max_crash_retries: int = 2
        # A single action changing >= this fraction of the screen AND leaving
        # the agent ungrounded is treated as a likely crash / window loss.
        self.crash_change_ratio: float = 0.6

    def execute_all(
        self, scenarios: List[Scenario],
    ) -> List[Dict]:
        """Execute all scenarios sequentially."""
        for i, scenario in enumerate(scenarios):
            logger.info("Executing scenario %d/%d: %s",
                        i + 1, len(scenarios), scenario.scenario_id)
            try:
                result = self.execute_scenario(scenario)
            except Exception as e:
                logger.error("Scenario %s crashed: %s", scenario.scenario_id, e)
                result = {
                    "scenario_id": scenario.scenario_id,
                    "task_structure": scenario.task_structure,
                    "instruction": scenario.instruction,
                    "apps_involved": scenario.apps_involved,
                    "atomic_instructions": [],
                    "trajectory": [],
                    "scenario_success": False,
                    "new_nodes_discovered": 0,
                    "nodes_visited": [],
                    "covers_pages": scenario.covers_pages,
                    "elapsed_seconds": 0,
                    "error": str(e),
                }
            self._results.append(result)
            logger.info("Scenario %s: %s, %d steps recorded",
                        scenario.scenario_id,
                        "success" if result.get("scenario_success") else "failed",
                        len(result.get("trajectory", [])))
        return self._results

    def execute_scenario(self, scenario: Scenario) -> Dict:
        """Execute one scenario, handling conditions and exploration.

        For conditional scenarios, collects both branches:
          1. Save VM snapshot at the decision point
          2. Execute the first branch (matching current condition)
          3. Revert to snapshot, flip condition, execute second branch
          4. Delete temporary snapshot
        Each branch's trajectory is tagged with "branch": "seq_0" / "seq_1".
        """
        start_time = time.time()
        current_app = ""
        obs = self._switch_app(self.default_app)
        current_app = self.default_app
        scenario_success = True
        new_nodes_discovered = 0
        nodes_visited: List[str] = []

        if scenario.task_structure == "conditional":
            trajectory = self._execute_conditional(
                scenario, obs, current_app, nodes_visited)
            new_nodes_discovered = sum(
                1 for t in trajectory if t.get("new_state_discovered"))
        else:
            trajectory = self._execute_sequential(
                scenario, obs, current_app, nodes_visited)

        elapsed = time.time() - start_time
        impossible_detected = any(
            t.get("action") == "IMPOSSIBLE" for t in trajectory)
        return {
            "scenario_id": scenario.scenario_id,
            "task_structure": scenario.task_structure,
            "instruction": scenario.instruction,
            "apps_involved": scenario.apps_involved,
            "atomic_instructions": [
                {"node_id": a.node_id, "instruction": a.instruction}
                for a in scenario.atomic_instructions
            ],
            "trajectory": trajectory,
            "scenario_success": scenario_success,
            "final_status": "impossible" if impossible_detected else "complete",
            "new_nodes_discovered": new_nodes_discovered,
            "nodes_visited": nodes_visited,
            "covers_pages": scenario.covers_pages,
            "elapsed_seconds": round(elapsed, 1),
        }

    # ── Sequential scenario execution ────────────────────────────────────

    def _execute_sequential(
        self,
        scenario: Scenario,
        obs: Any,
        current_app: str,
        nodes_visited: List[str],
    ) -> List[Dict]:
        """Execute steps sequentially (for non-conditional scenarios)."""
        trajectory: List[Dict] = []
        prev_state_id = ""  # last known graph state, for edge registration

        for step in scenario.steps:
            if len(trajectory) >= self.max_steps_per_scenario:
                logger.warning("Scenario %s: hit max steps limit (%d)",
                               scenario.scenario_id,
                               self.max_steps_per_scenario)
                break

            if (step.app_name and step.app_name != current_app
                    and step.app_name in self.supplement.graphs):
                obs = self._switch_app(step.app_name)
                current_app = step.app_name
                prev_state_id = ""  # crossing apps: no edge across the switch

            # Graph-guided deterministic replay (D21): if this step's target
            # page is a known graph node and reachable from where we are now,
            # navigate there by replaying the shortest path's edges (click by
            # element name in the live a11y tree) — NO VLM calls. The VLM is
            # only needed once we're ON the target page for the in-page action.
            target_node = getattr(step, "graph_node_id", "") or getattr(step, "node_id", "")
            if target_node and getattr(self, "enable_graph_nav", True):
                nav_traj, obs = self._graph_navigate(
                    target_node, obs, current_app)
                if nav_traj:
                    trajectory.extend(nav_traj)
                    last = nav_traj[-1]
                    m = last.get("arrived_node_id", "")
                    if m:
                        nodes_visited.append(m)
                        prev_state_id = m

            step_traj, obs, done = self._execute_step(
                step,
                obs,
                current_app,
                overall_instruction=scenario.instruction,
                is_final_step=(step == scenario.steps[-1]),
            )

            # Crash detection + retry: a CLICK that wipes most of the screen and
            # leaves the agent ungrounded usually means the target app crashed /
            # the window vanished (back to desktop). Continuing would just emit
            # blind actions into the void. Relaunch the app and retry the step.
            crash_retries = 0
            while (self._looks_like_crash(step_traj, current_app, obs)
                   and crash_retries < self.max_crash_retries):
                crash_retries += 1
                logger.warning("Scenario %s: suspected app crash after step "
                               "%s (retry %d/%d) — relaunching %s",
                               scenario.scenario_id, step.step_number,
                               crash_retries, self.max_crash_retries,
                               current_app)
                obs = self._switch_app(current_app)
                prev_state_id = ""
                step_traj, obs, done = self._execute_step(
                    step,
                    obs,
                    current_app,
                    overall_instruction=scenario.instruction,
                    is_final_step=(step == scenario.steps[-1]),
                )
            if (self._looks_like_crash(step_traj, current_app, obs)
                    and crash_retries >= self.max_crash_retries):
                logger.error("Scenario %s: app %s kept crashing after %d "
                             "retries — aborting scenario cleanly",
                             scenario.scenario_id, current_app,
                             self.max_crash_retries)
                for t in step_traj:
                    t["crash_aborted"] = True
                trajectory.extend(step_traj)
                break

            trajectory.extend(step_traj)

            # Loss-of-grounding detection: if the recent steps have NO grounded
            # element (a11y tree came back empty), the agent has fallen out of
            # the target app's UI (e.g. focus lost → win key → Activities, then
            # blind TYPE/WAIT). Abort instead of letting it thrash outside the app.
            if len(trajectory) >= 4:
                tail = trajectory[-4:]
                grounded = sum(1 for t in tail
                               if t.get("element_name") or t.get("element_center"))
                if grounded == 0:
                    logger.warning("Scenario %s: 4 consecutive steps with no "
                                   "grounded element (likely lost app focus), "
                                   "aborting", scenario.scenario_id)
                    break

            # Global loop detection across steps: if the recent action window is
            # dominated by repeats (agent thrashing between steps, e.g. repeated
            # win+i / TYPE with no progress), abort the whole scenario early
            # instead of burning all max_steps on a dead loop.
            if len(trajectory) >= 6:
                recent = [f"{t.get('action','')}|{t.get('action_json','')}"
                          for t in trajectory[-6:]]
                if len(set(recent)) <= 2:
                    logger.warning("Scenario %s: global loop detected (recent "
                                   "actions highly repetitive), aborting",
                                   scenario.scenario_id)
                    break

            if obs is not None:
                last_ss = step_traj[-1].get("screen_after", "") if step_traj else ""
                matched = self._try_match_state(
                    current_app, obs, last_ss,
                    prev_state_id=prev_state_id, step_traj=step_traj)
                if matched:
                    nodes_visited.append(matched)
                    prev_state_id = matched

            terminal_action = (
                step_traj[-1].get("action", "") if step_traj else "")
            if done and (step == scenario.steps[-1]
                         or terminal_action == "IMPOSSIBLE"):
                break

        return trajectory

    # ── Graph-guided deterministic replay (D21) ──────────────────────────

    def _graph_navigate(self, target_node: str, obs: Any,
                        app_name: str, max_hops: int = 6):
        """Navigate to target_node by replaying the graph's shortest path.

        Deterministic, NO VLM: match current live state to a graph node, take
        the shortest path to target, and for each hop click the edge's element
        (located in the LIVE a11y tree by its semantic name — graph element_ids
        are stale across runs). Returns (nav_trajectory, new_obs). Empty traj
        if already there / no path / unmatched (caller falls back to VLM).
        """
        import networkx as nx
        sg = self.supplement.graphs.get(app_name)
        if sg is None or target_node not in sg.graph:
            return [], obs
        G = sg.graph
        nav: List[Dict] = []
        for _ in range(max_hops):
            a11y = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
            ss = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
            elements = filter_nodes_for_app(a11y, app_name, full_window=True) if a11y else []
            cur, conf = sg.match_live_state(elements=elements, screenshot_bytes=ss)
            if not cur:
                break                      # off-graph → let VLM take over
            if cur == target_node:
                break                      # arrived
            try:
                path = nx.shortest_path(G, cur, target_node)
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                break                      # unreachable → VLM
            if len(path) < 2:
                break
            edge = G.edges[path[0], path[1]]
            want = self._edge_target_name(edge)
            if not want:
                break
            # locate the element in the LIVE a11y tree by semantic name
            hit = None
            for e in elements:
                en = (e.name or e.text or "").strip().lower()
                if en and (en == want.lower() or want.lower() in en):
                    hit = e
                    break
            if hit is None:
                break                      # name not found live → VLM fallback
            x = hit.screen_x + hit.width // 2
            y = hit.screen_y + hit.height // 2
            ss_before = ss
            obs = self.env.step(
                {"action_type": "CLICK",
                 "parameters": {"x": x, "y": y, "button": "left"}}, pause=2)
            step_id = self._global_step_id
            self._global_step_id += 1
            new_a11y = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
            new_elems = filter_nodes_for_app(new_a11y, app_name, full_window=True) if new_a11y else []
            ss_after = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
            arrived, _ = sg.match_live_state(
                elements=new_elems, screenshot_bytes=ss_after)
            # Persist the decision frame (screen BEFORE this nav click) so the
            # graph-navigation step has a real observation in the trajectory —
            # it executes a real click and must not be a blank frame. Write the
            # pre-click screenshot bytes to a temp png and hand its path to the
            # collection writer via screen_before (same contract as VLM steps).
            nav_before = ""
            try:
                if ss and self.screenshot_dir:
                    os.makedirs(self.screenshot_dir, exist_ok=True)
                    nav_before = os.path.join(
                        self.screenshot_dir, f"navframe_{step_id}.png")
                    with open(nav_before, "wb") as _f:
                        _f.write(ss)
            except Exception:
                nav_before = ""
            nav.append({
                "step": step_id,
                "action": "CLICK",
                "action_json": json.dumps(
                    {"action_type": "CLICK",
                     "parameters": {"x": x, "y": y, "button": "left"}}),
                "element_name": hit.name or hit.text or want,
                "element_role": hit.role or hit.tag or "",
                "source": "graph_replay",
                "graph_context_node_id": cur,
                "arrived_node_id": arrived or "",
                "scenario_instruction": f"导航: 点击 {want}",
                "screen_before": nav_before,
                "reverse_had_effect": True,
            })
            logger.info("Graph replay: clicked '%s' (%s -> %s)",
                        want, cur[:8], (arrived or "?")[:8])
            # Abort graph replay if the hop produced no state change AND we still
            # can't match a node — the stored coordinate likely missed (window
            # not maximized / shifted). Let the VLM take over from here rather
            # than blindly replaying more stale coordinates.
            if not arrived:
                logger.info("Graph replay: hop didn't land on a known node — "
                            "handing off to VLM from current screen")
                break
        return nav, obs

    @staticmethod
    def _edge_target_name(edge: Dict) -> str:
        """Extract the clickable element's human name from a graph edge label.

        edge.element_label looks like 'Click label: Sound' / 'Click combo-box:
        Input Device combo' → return 'Sound' / 'Input Device combo'.
        """
        label = str(edge.get("element_label", "") or "")
        if ":" in label:
            return label.split(":", 1)[1].strip()
        # fallback: semantic_repair corrected name
        sr = edge.get("semantic_repair") or {}
        if isinstance(sr, dict):
            n = sr.get("corrected_element_name", "")
            if n:
                return str(n).strip()
        return label.replace("Click", "").strip()

    # ── Conditional (dual-branch) scenario execution ─────────────────────

    def _execute_conditional(
        self,
        scenario: Scenario,
        obs: Any,
        current_app: str,
        nodes_visited: List[str],
    ) -> List[Dict]:
        """Execute conditional scenario by collecting both branches.

        Flow:
          1. Execute pre-decision steps (navigate to decision page)
          2. Save VM snapshot
          3. Evaluate condition → determines branch order
          4. Execute first branch → tag as seq_0
          5. Revert snapshot → re-navigate → flip condition
          6. Execute second branch → tag as seq_1
          7. Delete snapshot
        """
        trajectory: List[Dict] = []
        snapshot_name = f"branch_{scenario.scenario_id}"

        # Split steps into: decision_step, branch_a steps, branch_b steps
        decision_step = None
        branch_a_steps: List[ScenarioStep] = []  # first [If X] group
        branch_b_steps: List[ScenarioStep] = []  # second [If Y] group
        pre_steps: List[ScenarioStep] = []        # steps before decision
        first_prefix = None

        for step in scenario.steps:
            if step.decision_point:
                decision_step = step
            elif step.low_level_instruction.startswith("[If "):
                pfx = step.low_level_instruction.split("]")[0] + "]"
                if first_prefix is None:
                    first_prefix = pfx
                if pfx == first_prefix:
                    branch_a_steps.append(step)
                else:
                    branch_b_steps.append(step)
            elif decision_step is None:
                pre_steps.append(step)

        if not decision_step or not branch_a_steps:
            logger.warning("Conditional scenario %s has no valid branches, "
                           "falling back to sequential",
                           scenario.scenario_id)
            return self._execute_sequential(
                scenario, obs, current_app, nodes_visited)

        # ── Execute pre-decision steps (navigate to decision page) ──
        for step in pre_steps:
            step_traj, obs, _ = self._execute_step(step, obs, current_app)
            trajectory.extend(step_traj)

        # ── Save VM snapshot at the decision point ──
        logger.info("Saving VM snapshot '%s' at decision point", snapshot_name)
        self.env._save_state(snapshot_name)
        self._pending_snapshots.append(snapshot_name)

        try:
            # ── Evaluate condition ──
            cond_result = self._evaluate_condition(
                decision_step.constraint.observable_condition, obs)
            cond_is_true = cond_result.get("result", True)
            trajectory.append({
                "step": self._global_step_id,
                "type": "condition_evaluation",
                "constraint_type": decision_step.constraint.constraint_type,
                "observable_condition":
                    decision_step.constraint.observable_condition,
                "result": cond_is_true,
                "reasoning": cond_result.get("reasoning", ""),
                "confidence": cond_result.get("confidence", 0.0),
                "scenario_step": decision_step.step_number,
                "node_id": decision_step.node_id,
            })
            self._global_step_id += 1

            # Determine branch order: first_branch matches current condition
            # branch_a = steps with first_prefix (possible_values[0])
            # If condition is true → branch_a is first, else branch_b is first
            if cond_is_true:
                first_branch, second_branch = branch_a_steps, branch_b_steps
            else:
                first_branch, second_branch = branch_b_steps, branch_a_steps

            logger.info("Condition '%s' → %s. Executing matching branch "
                        "first (%d steps), then other branch (%d steps)",
                        decision_step.constraint.observable_condition,
                        cond_is_true, len(first_branch), len(second_branch))

            # ── Execute first branch (seq_0) ──
            for step in first_branch:
                step_traj, obs, done = self._execute_step(
                    step, obs, current_app)
                for t in step_traj:
                    t["branch"] = "seq_0"
                trajectory.extend(step_traj)

            # ── Revert to snapshot for second branch ──
            if second_branch:
                logger.info("Reverting VM to snapshot '%s' for second branch",
                            snapshot_name)
                old_snapshot = self.env.snapshot_name
                self.env.snapshot_name = snapshot_name
                self.env._revert_to_snapshot()
                self.env.snapshot_name = old_snapshot

                # Wait for VM controller to reconnect after revert
                self.env._wait_for_ready(timeout=60)

                # Re-initialize: get fresh observation
                obs = self._switch_app(self.default_app)

                # Re-execute pre-decision steps to navigate back
                for step in pre_steps:
                    step_traj, obs, _ = self._execute_step(
                        step, obs, current_app)
                    # Pre-steps in second pass are shared, tag as seq_1
                    for t in step_traj:
                        t["branch"] = "seq_1"
                    trajectory.extend(step_traj)

                # Flip the condition: execute the decision step's action
                # to change the state (e.g. toggle the switch)
                flip_instruction = (
                    f"Change the state so that: "
                    f"{decision_step.constraint.observable_condition} "
                    f"becomes the opposite of its current value. "
                    f"For example, if a toggle is ON, click it to turn it OFF."
                )
                flip_step = ScenarioStep(
                    step_number=0,
                    node_id=decision_step.node_id,
                    app_name=decision_step.app_name,
                    low_level_instruction=flip_instruction,
                    action_type="CLICK",
                    target_page=decision_step.target_page,
                    graph_node_id=decision_step.graph_node_id,
                )
                flip_traj, obs, _ = self._execute_step(
                    flip_step, obs, current_app)
                for t in flip_traj:
                    t["branch"] = "seq_1"
                    t["is_condition_flip"] = True
                trajectory.extend(flip_traj)

                # ── Execute second branch (seq_1) ──
                for step in second_branch:
                    step_traj, obs, done = self._execute_step(
                        step, obs, current_app)
                    for t in step_traj:
                        t["branch"] = "seq_1"
                    trajectory.extend(step_traj)

        finally:
            # ── Always delete the temporary snapshot ──
            logger.info("Deleting temporary snapshot '%s'", snapshot_name)
            try:
                self.env._delete_snapshot(snapshot_name)
                self._pending_snapshots.remove(snapshot_name)
            except Exception as e:
                logger.warning("Failed to delete snapshot '%s': %s",
                               snapshot_name, e)

        return trajectory

    def cleanup_snapshots(self):
        """Delete any leftover temporary snapshots (call on pipeline exit)."""
        for name in list(self._pending_snapshots):
            logger.info("Cleaning up leftover snapshot '%s'", name)
            try:
                self.env._delete_snapshot(name)
                self._pending_snapshots.remove(name)
            except Exception as e:
                logger.warning("Failed to clean up snapshot '%s': %s", name, e)


    # ── Visual change detection ──────────────────────────────────────────

    @staticmethod
    def _has_visual_change(
        before_path: str, after_path: str,
        exclude_top: int = 30,
        intensity_threshold: int = 30,
        min_changed_pixels: int = 200,
    ) -> Tuple[bool, int]:
        """Pixel diff on the app window area (excluding taskbar).

        Returns (has_change, changed_pixel_count).
        - *exclude_top*: crop out top N pixels (system clock, taskbar)
        - *intensity_threshold*: per-channel diff must exceed this
        - *min_changed_pixels*: ignore ≤ this many pixels (cursor noise)
        """
        try:
            img_b = Image.open(before_path).convert("RGB")
            img_a = Image.open(after_path).convert("RGB")
            if img_b.size != img_a.size:
                img_b = img_b.resize(img_a.size)
            arr_b = np.array(img_b, dtype=np.int16)[exclude_top:, :, :]
            arr_a = np.array(img_a, dtype=np.int16)[exclude_top:, :, :]
            diff = np.abs(arr_a - arr_b)
            changed = int(np.sum(np.max(diff, axis=2) > intensity_threshold))
            return changed > min_changed_pixels, changed
        except Exception:
            return False, 0

    @staticmethod
    def _change_ratio(
        before_path: str, after_path: str,
        exclude_top: int = 30,
        intensity_threshold: int = 30,
    ) -> float:
        """Fraction (0..1) of the compared area whose pixels changed.

        Used to flag catastrophic full-screen changes (app crash / window
        disappearing / return-to-desktop), which a raw pixel count cannot
        distinguish from a large-but-normal page transition.
        """
        try:
            img_b = Image.open(before_path).convert("RGB")
            img_a = Image.open(after_path).convert("RGB")
            if img_b.size != img_a.size:
                img_b = img_b.resize(img_a.size)
            arr_b = np.array(img_b, dtype=np.int16)[exclude_top:, :, :]
            arr_a = np.array(img_a, dtype=np.int16)[exclude_top:, :, :]
            diff = np.abs(arr_a - arr_b)
            changed = int(np.sum(np.max(diff, axis=2) > intensity_threshold))
            total = arr_a.shape[0] * arr_a.shape[1]
            return (changed / total) if total else 0.0
        except Exception:
            return 0.0

    def _looks_like_crash(
        self, step_traj: List[Dict], app_name: str, obs: Any,
    ) -> bool:
        """Heuristic: did the target app crash / window vanish during this step?

        Two independent signals must agree to avoid false positives on normal
        large page transitions:
          1. The step's last action changed a catastrophic fraction of the
             screen (>= crash_change_ratio), e.g. window closed → desktop.
          2. The live a11y tree no longer yields the app's UI (almost no
             groundable elements), i.e. the window is gone after the action.

        Note we probe the POST-step observation, not within-step grounding:
        the crashing click in CAP002 was itself grounded (clicked "Sound"),
        so the crash only shows up as an empty UI afterwards.
        """
        if not step_traj:
            return False
        last = step_traj[-1]
        if last.get("action", "") in ("IMPOSSIBLE", "FINISHED", "WAIT"):
            return False
        if last.get("sub_task_complete") or last.get("marker_only"):
            return False
        before = last.get("screen_before", "")
        after = last.get("screen_after", "")
        if not before or not after or before == after:
            return False
        ratio = self._change_ratio(before, after)
        if ratio < self.crash_change_ratio:
            return False
        # Probe the live observation: can we still ground the app's UI?
        a11y_xml = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        live_count = 0
        if a11y_xml:
            try:
                live_count = len(filter_nodes_for_app(a11y_xml, app_name))
            except Exception:
                live_count = 0
        if live_count >= 5:
            return False  # app UI still present → normal big transition
        logger.warning("Crash signal: change_ratio=%.2f and only %d live "
                       "a11y elements for %s", ratio, live_count, app_name)
        return True

    # ── Reverse inference ────────────────────────────────────────────────

    def _reverse_inference(
        self, step_data: Dict, goal: str = "",
    ) -> Dict[str, Any]:
        """Call VLM with before+after screenshots to get semantic description
        and judge whether the step goal has been completed."""
        before_path = step_data.get("screen_before", "")
        after_path = step_data.get("screen_after", "")
        if not before_path or not after_path:
            return {}

        action = step_data.get("action", "CLICK")
        elem_name = step_data.get("element_name", "")
        elem_role = step_data.get("element_role", "")
        element_desc = f"{elem_role}: {elem_name}" if elem_name else elem_role or "unknown"

        prompt = SYS_REVERSE_INFERENCE.format(
            action=action, element=element_desc, goal=goal or "N/A",
        )

        try:
            before_arr = np.array(Image.open(before_path).convert("RGB"))
            after_arr = np.array(Image.open(after_path).convert("RGB"))
            response, *_ = self.agent.predict_mm(prompt, [before_arr, after_arr])

            # Parse JSON response (don't use agent.parse_json — it has
            # a group(1) bug when JSON lacks markdown fences)
            text = response.strip()
            # Strip markdown fences if present
            fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
            if fence_match:
                text = fence_match.group(1)
            else:
                bare_match = re.search(r"\{.*\}", text, re.DOTALL)
                if bare_match:
                    text = bare_match.group(0)
            parsed = json.loads(text)

            if parsed:
                return {
                    "reverse_sub_instruction": parsed.get("sub_instruction", ""),
                    "reverse_analysis": parsed.get("analysis", ""),
                    "reverse_had_effect": parsed.get("had_effect", True),
                    "reverse_step_completed": parsed.get("step_completed", False),
                }
        except Exception as e:
            logger.warning("Reverse inference failed: %s", e)

        return {}

    # ── A11y helpers ────────────────────────────────────────────────────

    @staticmethod
    def _build_element_list(
        elements: List[UIElement],
        graph_node: Optional[Dict] = None,
        screen_size: Optional[Tuple[int, int]] = None,
    ) -> str:
        """Format UIElements as a numbered list for the LLM prompt.

        Each element shows its center coordinate ``@(x,y)`` so the agent can
        disambiguate same-named / nameless controls that the a11y layer cannot
        distinguish by label alone (e.g. a "Network" page title in the top bar
        vs a "Network" sidebar nav item — identical names, very different
        positions). When *screen_size* is given, a coarse region tag
        (titlebar / sidebar / content) is added as an extra cue.
        """
        sw, sh = (screen_size or (0, 0))

        def _region(cx: int, cy: int) -> str:
            if not (sw and sh):
                return ""
            if cy <= sh * 0.07:
                return "titlebar"
            if cx <= sw * 0.18:
                return "sidebar"
            return "content"
        graph_elements = (graph_node or {}).get("elements", [])
        sem_by_uid = {
            ge.get("global_uid"): ge for ge in graph_elements
            if ge.get("global_uid")
        }
        sem_by_id = {
            ge.get("id"): ge for ge in graph_elements
            if ge.get("id")
        }
        sem_by_label = {}
        for ge in graph_elements:
            label = (
                ge.get("name")
                or ge.get("text")
                or ge.get("vlm_semantic_name")
                or ""
            ).strip().lower()
            if label:
                sem_by_label.setdefault(label, ge)

        lines = []
        for i, e in enumerate(elements):
            label = e.name or e.text or ""
            if e.name and e.text and e.name != e.text:
                label = f"{e.name} | {e.text}"
            role = e.role or e.tag or "unknown"
            extra = ""
            if e.is_input_field:
                extra = " [input]"
            graph_elem = (
                sem_by_uid.get(getattr(e, "global_uid", ""))
                or sem_by_id.get(getattr(e, "id", ""))
                or sem_by_label.get((e.name or e.text or "").strip().lower())
            )
            if graph_elem:
                # Only surface a semantic name when it adds information beyond
                # the visible label. The traversal-time vlm_category /
                # vlm_reason are intentionally NOT injected: category is an
                # internal exploration tag (redundant for execution), and the
                # reasons are batch templates ("Navigates to a distinct
                # settings page.") repeated across every nav item — noise that
                # does not help the agent pick the right element.
                semantic = graph_elem.get("vlm_semantic_name", "")
                if semantic and semantic != label:
                    extra += f" [semantic={semantic}]"
            cx = e.screen_x + e.width // 2
            cy = e.screen_y + e.height // 2
            region = _region(cx, cy)
            pos = f" @({cx},{cy})"
            if region:
                pos = f" @({cx},{cy},{region})"
            lines.append(f"[{i}] {role}: \"{label}\"{pos}{extra}")
        return "\n".join(lines) if lines else "(no interactive elements found)"

    @staticmethod
    def _build_graph_context(
        graph_node_id: str,
        graph_node: Optional[Dict],
    ) -> str:
        """Summarize graph-derived page/function semantics for the prompt."""
        if not graph_node:
            return ("(no matching explored graph node — rely on the screenshot "
                    "and the live interactive elements below; use your own "
                    "judgment freely)")

        # Human-readable page label only — the 16-hex node_id is a machine ID
        # that means nothing to the VLM (verified: agents ignore it / it's pure
        # noise). Lead with the page summary instead.
        lines = []
        summary = (
            graph_node.get("visible_content_summary")
            or graph_node.get("page_description")
            or ""
        )
        if summary:
            lines.append(f"current_page: {summary[:500]}")

        nav = graph_node.get("navigation_controls") or []
        if isinstance(nav, dict):
            nav = list(nav.values())
        elif not isinstance(nav, list):
            nav = list(nav) if nav else []
        if nav:
            lines.append("known_navigation_controls:")
            for ctrl in nav[:12]:
                if isinstance(ctrl, dict):
                    label = (
                        ctrl.get("name")
                        or ctrl.get("label")
                        or ctrl.get("element_name")
                        or ctrl.get("element_id")
                        or ""
                    )
                    category = ctrl.get("vlm_category") or ctrl.get("category") or ""
                    if label:
                        lines.append(f"- {label}" + (f" ({category})" if category else ""))
                else:
                    lines.append(f"- {ctrl}")

        recovery = graph_node.get("recovery_actions") or []
        if isinstance(recovery, dict):
            recovery = list(recovery.values())
        if recovery:
            lines.append("known_recovery_actions:")
            for action in recovery[:8]:
                if not isinstance(action, dict):
                    continue
                label = action.get("label") or action.get("action_type") or ""
                source = action.get("source") or ""
                target = action.get("target_node") or ""
                if label:
                    suffix = f" via {source}" if source else ""
                    if target:
                        suffix += f" -> {str(target)[:8]}"
                    lines.append(f"- {label}{suffix}")

        offscreen = graph_node.get("offscreen_targets") or []
        if isinstance(offscreen, dict):
            offscreen = list(offscreen.values())
        if offscreen:
            lines.append("known_offscreen_targets:")
            for target in offscreen[:8]:
                if not isinstance(target, dict):
                    continue
                label = target.get("label") or target.get("element_id") or ""
                direction = target.get("scroll_direction") or "down"
                distance = target.get("distance_px", "")
                if label:
                    lines.append(
                        f"- {label}: scroll {direction}"
                        + (f" about {distance}px" if distance != "" else "")
                    )

        backtracks = graph_node.get("backtrack_candidates") or []
        if isinstance(backtracks, dict):
            backtracks = list(backtracks.values())
        if backtracks:
            lines.append("known_backtrack_cases:")
            for case in backtracks[:6]:
                if not isinstance(case, dict):
                    continue
                wrong = case.get("wrong_label") or ""
                target = case.get("target_label") or ""
                if wrong and target:
                    lines.append(
                        f"- if {wrong} is wrong, recover and choose {target}"
                    )

        return "\n".join(lines)

    def _build_nav_suggestion(self, sg, current_node, target_node):
        """Graph navigation advice for the prompt: from the matched current
        node to the step's target node, which element to click next.

        Returns a one-line hint like
            "GRAPH SUGGESTION: to reach the target page, click 'Accessibility'
             next (then continue toward the goal)."
        or "" when no advice applies (already there / unreachable / unknown).
        The graph replay clicks this deterministically when matching succeeds;
        surfacing it in the prompt means the VLM still has the graph's guidance
        when replay is skipped (unstable a11y match → VLM takeover).
        """
        import networkx as nx
        if sg is None or not current_node or not target_node:
            return ""
        G = getattr(sg, "graph", None)
        if G is None or current_node not in G or target_node not in G:
            return ""
        if current_node == target_node:
            return ("GRAPH SUGGESTION: you are already on the target page — "
                    "perform the page-local action for the sub-goal here.")
        try:
            path = nx.shortest_path(G, current_node, target_node)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return ""
        if len(path) < 2:
            return ""
        want = self._edge_target_name(G.edges[path[0], path[1]])
        if not want:
            return ""
        hops = len(path) - 1
        return (f"GRAPH SUGGESTION (from the explored map): the target page is "
                f"{hops} hop(s) away; to head there, click the element named "
                f"\"{want}\" next. Prefer this unless the screenshot clearly "
                f"shows a better direct route.")

    @staticmethod
    def _parse_a11y_response(response: str) -> Optional[Dict]:
        """Parse LLM JSON response for a11y action selection."""
        if not response:
            return None
        # Try direct JSON parse
        try:
            parsed = json.loads(response.strip())
            if isinstance(parsed, dict) and "action" in parsed:
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
        # Fallback: extract first JSON object containing "action"
        match = re.search(
            r'\{[^{}]*"action"\s*:\s*"[A-Z_]+"[^{}]*\}', response)
        if match:
            try:
                return json.loads(match.group(0))
            except (json.JSONDecodeError, ValueError):
                pass
        return None

    def _build_value_hint(self, step: "Optional[ScenarioStep]") -> str:
        """Per-step value/candidate hint injected into the action prompt.

        - candidate_values: tell the LLM the allowed set for a discrete
          control so it picks the right option (and uses IMPOSSIBLE when the
          required value is absent).
        - current_value: state the target value decided at generation time.
        - reachability: if the step's target page is a KNOWN graph node, the
          feature provably exists — tell the agent not to give up easily (D21:
          tighten IMPOSSIBLE when reachable).
        Returns "" (no extra line) when the step carries nothing.
        """
        if step is None:
            return ""
        lines: List[str] = []
        candidates = getattr(step, "candidate_values", None) or []
        if candidates:
            shown = ", ".join(str(c) for c in candidates[:30])
            lines.append(
                "Allowed values for the target control: [" + shown + "]. "
                "Choose only among these; if the required value is absent, "
                "respond with IMPOSSIBLE."
            )
        current = getattr(step, "current_value", "") or ""
        exploration_needed = getattr(step, "exploration_needed", False)
        hint = getattr(step, "exploration_hint", "") or ""
        RUNTIME = "<runtime>"
        if exploration_needed or current == RUNTIME:
            # Runtime parameter: the concrete value must be discovered live by
            # looking at the page's real options — NOT the literal "<runtime>".
            slot = f"(参数槽: {hint})" if hint else ""
            lines.append(
                f"此步的参数值需要你查看当前页面的真实可选项后,自己选/填一个具体值{slot}。"
                "从页面上实际可见的选项里挑一个合理的(如真实的设备名/选项名/数值),"
                "绝不要输出占位符\"<runtime>\"本身。"
            )
        elif current:
            lines.append(f'Target value for this step: "{current}".')
        # reachability-based anti-give-up hint
        target_node = getattr(step, "graph_node_id", "") or getattr(step, "node_id", "")
        app = getattr(step, "app_name", "") or self.default_app
        sg = self.supplement.graphs.get(app)
        if target_node and sg is not None and target_node in sg.graph:
            lines.append(
                "This feature EXISTS on the current page (confirmed by the "
                "explored app graph). Find and operate it. Do NOT use IMPOSSIBLE "
                "unless you have scrolled and inspected the whole page and the "
                "control is genuinely absent."
            )
        if not lines:
            return ""
        return "Value guidance:\n" + "\n".join(lines) + "\n"

    @staticmethod
    def _offscreen_scroll_hint(
        step: "Optional[ScenarioStep]",
        elements: List[UIElement],
        graph_node: Optional[Dict],
    ) -> str:
        """Proactive hint: if the step's target is NOT in the visible elements
        but the matched graph node knows it is off-screen, tell the agent
        up-front to scroll the right direction instead of waiting for it to
        fail and infer scrolling on its own.

        Returns a one-line hint (to prepend to the sub-goal) or "".
        """
        if step is None or not graph_node:
            return ""
        target = (getattr(step, "control_label", "")
                  or getattr(step, "exploration_hint", "")).strip().lower()
        if not target:
            return ""
        # Already visible? Then no scroll hint needed.
        for e in elements:
            name = (getattr(e, "name", "") or getattr(e, "text", "")).strip().lower()
            if name and (target in name or name in target):
                return ""
        offscreen = graph_node.get("offscreen_targets") or []
        if isinstance(offscreen, dict):
            offscreen = list(offscreen.values())
        for t in offscreen:
            if not isinstance(t, dict):
                continue
            label = (t.get("label") or "").strip().lower()
            if not label or not (target in label or label in target):
                continue
            direction = t.get("scroll_direction") or "down"
            distance = t.get("distance_px", "")
            dist_str = f" about {distance}px" if distance not in ("", None) else ""
            return (f"NOTE: the target '{t.get('label')}' is currently OFF-SCREEN. "
                    f"Scroll {direction}{dist_str} over the content area to reveal "
                    f"it before trying anything else.")
        return ""

    def _target_visible(
        self, step: "ScenarioStep", obs: Any, app_name: str,
    ) -> bool:
        """Is the step's target control currently present in the live UI?

        Used to distinguish "scrolled to the bottom and found the target" from
        "scrolled to the bottom and the target is simply not here". Matches the
        step's control_label / exploration_hint against visible a11y element
        names (case-insensitive substring, both directions). If the step has no
        explicit target, we cannot verify and conservatively return True (don't
        block normal flow).
        """
        target = (getattr(step, "control_label", "")
                  or getattr(step, "exploration_hint", "")
                  or getattr(step, "element_name", "")).strip().lower()
        if not target:
            return True  # no explicit target → nothing to verify against
        a11y_xml = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        if not a11y_xml:
            return False
        try:
            elements = filter_nodes_for_app(a11y_xml, app_name)
        except Exception:
            return False
        for e in elements:
            name = (getattr(e, "name", "") or getattr(e, "text", "")).strip().lower()
            if not name:
                continue
            if target in name or name in target:
                return True
        return False

    @staticmethod
    def _content_scroll_point(
        elements: List[UIElement],
        screen_w: int = 1920,
        screen_h: int = 1080,
        title_bar_h: int = 60,
    ) -> Tuple[int, int]:
        """Pick a safe (x, y) to place the cursor over before scrolling.

        Settings-style apps have a narrow nav sidebar on the left and the
        scrollable content pane on the right. Scrolling must happen over the
        content pane, not the title bar or sidebar. Strategy:
          - Drop elements in the title-bar band (y < title_bar_h).
          - Take the right-hand cluster (x beyond the median x) as the content
            pane and return its bounding-box center.
          - Fall back to screen center if we cannot infer a pane.
        """
        fallback = (screen_w // 2, screen_h // 2)
        usable = [
            e for e in elements
            if getattr(e, "screen_y", -1) >= title_bar_h
            and getattr(e, "width", 0) > 0 and getattr(e, "height", 0) > 0
        ]
        if not usable:
            return fallback
        xs = sorted((e.screen_x + e.width // 2) for e in usable)
        median_x = xs[len(xs) // 2]
        # Content pane = elements whose center is at or right of the median.
        content = [e for e in usable if (e.screen_x + e.width // 2) >= median_x]
        if not content:
            content = usable
        x0 = min(e.screen_x for e in content)
        x1 = max(e.screen_x + e.width for e in content)
        y0 = min(e.screen_y for e in content)
        y1 = max(e.screen_y + e.height for e in content)
        cx = (x0 + x1) // 2
        cy = (y0 + y1) // 2
        # Clamp inside screen and below the title bar.
        cx = max(0, min(cx, screen_w - 1))
        cy = max(title_bar_h, min(cy, screen_h - 1))
        return cx, cy

    @staticmethod
    def _action_from_a11y_response(
        resp: Dict, elements: List[UIElement],
        step: "Optional[ScenarioStep]" = None,
        screen_size: "Optional[Tuple[int, int]]" = None,
    ) -> Tuple[Dict, Optional[UIElement]]:
        """Convert parsed LLM response to env action_json dict.

        Returns (action_json, chosen_element_or_None).

        VLM coordinate convention: Qwen2.5/3-VL AND Doubao both return click
        coords in a **0-1000 normalized space** (verified by calibration:
        asking either model for the Sound sidebar item returns ~(100,548);
        normalizing (÷1000×screen) lands on the true pixel (205,594) within a
        few px, whereas using the raw value clicks ~half-way up-left). So any
        VLM-supplied x/y must be de-normalized to pixels here. element_id
        path is unaffected (uses real a11y pixel coords).
        """
        action = resp.get("action", "").upper()
        sw, sh = (screen_size or (1920, 1080))

        def _denorm(vx, vy):
            # VLM gives 0-1000 normalized; map to real pixels.
            return int(round(vx / 1000.0 * sw)), int(round(vy / 1000.0 * sh))

        if action in ("FINISHED", "IMPOSSIBLE"):
            return {"action_type": action, "parameters": {}}, None

        # No grounded elements this frame: any element_id would be out of range.
        # Return a safe no-op (WAIT) instead of indexing into an empty list.
        if not elements and action not in ("WAIT", "HOTKEY", "TYPE"):
            return {"action_type": "WAIT", "parameters": {}}, None

        if action in ("CLICK", "LEFT_DOUBLE", "RIGHT_SINGLE"):
            button = "right" if action == "RIGHT_SINGLE" else "left"
            eid = resp.get("element_id", None)
            # 1) valid element_id → use that element's center (preferred).
            if isinstance(eid, int) and 0 <= eid < len(elements):
                elem = elements[eid]
                x = elem.screen_x + elem.width // 2
                y = elem.screen_y + elem.height // 2
                return {"action_type": action,
                        "parameters": {"x": x, "y": y, "button": button}}, elem
            # 2) VLM gave pixel coords (prompt allows coord actions for targets
            #    not in the a11y list / visual-only controls) → use them as-is.
            vx, vy = resp.get("x"), resp.get("y")
            if isinstance(vx, (int, float)) and isinstance(vy, (int, float)):
                px, py = _denorm(vx, vy)
                return {"action_type": action,
                        "parameters": {"x": px, "y": py,
                                       "button": button}}, None
            # 3) Neither valid id nor coords → DO NOT fall back to elements[0]
            #    (that blindly clicks the first list item — top-bar buttons like
            #    Keyboard Shortcuts — and was the CAP001 "wrong click" root
            #    cause). Return a no-op so the VLM retries next frame.
            logger.warning("CLICK has no valid element_id(%r) nor coords — "
                           "WAIT no-op (no blind eid=0 fallback)", eid)
            return {"action_type": "WAIT", "parameters": {},
                    "_grounding_failed": True}, None

        if action == "HOVER":
            eid = resp.get("element_id", None)
            if isinstance(eid, int) and 0 <= eid < len(elements):
                elem = elements[eid]
                x = elem.screen_x + elem.width // 2
                y = elem.screen_y + elem.height // 2
                return {"action_type": "HOVER",
                        "parameters": {"x": x, "y": y, "dwell_ms": 700}}, elem
            vx, vy = resp.get("x"), resp.get("y")
            if isinstance(vx, (int, float)) and isinstance(vy, (int, float)):
                px, py = _denorm(vx, vy)
                return {"action_type": "HOVER",
                        "parameters": {"x": px, "y": py,
                                       "dwell_ms": 700}}, None
            return {"action_type": "WAIT", "parameters": {},
                    "_grounding_failed": True}, None

        if action == "TYPE":
            # Prefer the value decided at generation time (reproducible);
            # fall back to the LLM-improvised text only when none was pinned.
            # A "<runtime>" placeholder is NOT a real value — never type it;
            # use the VLM's text (it chose by looking at the live page).
            pinned = getattr(step, "current_value", "") if step else ""
            if pinned == "<runtime>":
                pinned = ""
            text = pinned or resp.get("text", "")
            return {
                "action_type": "TYPE",
                "parameters": {"text": text},
            }, None

        if action == "SCROLL":
            direction = resp.get("direction", "down")
            amount = resp.get("amount", 3)
            eid = resp.get("element_id")
            elem = None
            if isinstance(eid, int) and 0 <= eid < len(elements):
                elem = elements[eid]
            # Scroll point: do NOT use the picked element's center — the VLM
            # often points at a title/header label (e.g. "Multitasking" at the
            # very top), which lands the cursor outside the scrollable content
            # and scrolls the wrong pane (e.g. the left sidebar). Always scroll
            # over the center of the content region instead.
            x, y = ScenarioExecutor._content_scroll_point(elements)
            # NOTE: both controllers (osworld_reload.execute_gui_action for
            # desktop, android_controller._scroll for mobile) read FLAT
            # parameters["x"]/["y"] to position the cursor/swipe before
            # scrolling. A nested {"point": {...}} is silently ignored, so the
            # desktop moveTo is skipped (scrolls at the last cursor position —
            # the CAP003 "wrong pane" bug) and mobile falls back to screen
            # center. Emit flat x/y; keep "point" for any other consumer.
            return {
                "action_type": "SCROLL",
                "parameters": {"x": x, "y": y,
                               "point": {"x": x, "y": y},
                               "direction": direction,
                               "amount": int(amount)},
            }, elem

        if action == "HOTKEY":
            keys = resp.get("keys", [])
            if isinstance(keys, str):
                keys = keys.split("+")
            # Normalize each key; drop any that can't be mapped
            normalized = []
            for k in keys:
                nk = _normalize_key(str(k))
                if nk:
                    normalized.append(nk)
                else:
                    logger.warning("Dropping invalid HOTKEY key: %r", k)
            if not normalized:
                logger.warning("All HOTKEY keys invalid, falling back to WAIT")
                return {"action_type": "WAIT", "parameters": {}}, None
            # Reject window-leaving hotkeys: 'win'/'super' opens the GNOME
            # Activities overview (leaves the target app). Agents mis-use this
            # as a "reopen the app" self-rescue when they misjudge the state,
            # which is exactly how trajectories derail into blind off-app
            # actions (CAP001/CAP002). The agent's capability should come from
            # in-app exploration + graph knowledge, NOT from reopening the app.
            if any(k in ("win", "winright") for k in normalized):
                logger.warning("Blocked window-leaving HOTKEY %s (super/win "
                                "opens Activities); forcing WAIT", normalized)
                return {"action_type": "WAIT", "parameters": {}}, None
            return {
                "action_type": "HOTKEY",
                "parameters": {"keys": normalized},
            }, None

        if action == "DRAG":
            sid = resp.get("start_element_id", None)
            eid_end = resp.get("end_element_id", None)
            ok_s = isinstance(sid, int) and 0 <= sid < len(elements)
            ok_e = isinstance(eid_end, int) and 0 <= eid_end < len(elements)
            if not (ok_s and ok_e) or sid == eid_end:
                # invalid / degenerate drag (0→0 was the old blind fallback)
                logger.warning("DRAG invalid ids (s=%r e=%r) — WAIT no-op",
                               sid, eid_end)
                return {"action_type": "WAIT", "parameters": {},
                        "_grounding_failed": True}, None
            se, ee = elements[sid], elements[eid_end]
            return {
                "action_type": "DRAG",
                "parameters": {
                    "x1": se.screen_x + se.width // 2,
                    "y1": se.screen_y + se.height // 2,
                    "x2": ee.screen_x + ee.width // 2,
                    "y2": ee.screen_y + ee.height // 2,
                },
            }, se

        # Unknown action → WAIT
        return {"action_type": "WAIT", "parameters": {}}, None

    # ── Single a11y step ─────────────────────────────────────────────────

    def _a11y_step(
        self,
        instruction: str,
        obs: Any,
        app_name: str,
        history: List[str],
        overall_instruction: str = "",
        is_final_step: bool = False,
        step: "Optional[ScenarioStep]" = None,
    ) -> Tuple[Dict, Any, bool]:
        """Execute one a11y-tree-driven action.

        Returns (step_data_dict, new_obs, is_finished).
        """
        step_id = self._global_step_id
        self._global_step_id += 1

        # 1. Screenshot
        screen_bytes = (obs.get("screenshot", b"")
                        if isinstance(obs, dict) else b"")
        if not screen_bytes:
            return {
                "step": step_id, "action": "WAIT",
                "error": "no_screenshot",
            }, obs, False

        screen = Image.open(BytesIO(screen_bytes))
        screen_before = save_image(screen, self.screenshot_dir,
                                   step_id, "before")
        screen_array = np.array(screen)

        # 2. Parse a11y tree
        a11y_xml = (obs.get("accessibility_tree", "")
                    if isinstance(obs, dict) else "")
        elements: List[UIElement] = []
        if a11y_xml:
            try:
                elements = filter_nodes_for_app(a11y_xml, app_name)
            except Exception as e:
                logger.warning("a11y parse failed: %s", e)

        # Window self-heal (D19 follow-up): if the a11y tree is suspiciously
        # empty/tiny, the app window was likely closed/minimized/unfocused
        # (e.g. agent mis-clicked the close button — the CAP002 failure mode).
        # GTK only reports the content area when the window is focused &
        # maximized, so re-focus+maximize and re-grab once before deciding.
        if len(elements) < 5:
            try:
                from ..graph.traversal import _maximize_app_window, launch_app, wait_for_app
                import time as _t
                _maximize_app_window(self.env, app_name)
                obs = self.env.step(
                    {"action_type": "WAIT", "parameters": {}}, pause=2)
                a11y_xml = (obs.get("accessibility_tree", "")
                            if isinstance(obs, dict) else "")
                healed = filter_nodes_for_app(a11y_xml, app_name, full_window=True) if a11y_xml else []
                # Still empty after maximize → window is likely GONE (agent
                # closed it / launch never really took). Relaunch the app and
                # wait, then re-grab. Without this the VLM keeps seeing an empty
                # desktop and goes rogue (clicks top-bar tray icons).
                if len(healed) < 5:
                    logger.info("Window self-heal: still %d elements after "
                                "maximize — relaunching %s", len(healed), app_name)
                    launch_app(self.env, app_name)
                    wait_for_app(self.env, app_name)
                    _t.sleep(2)
                    _maximize_app_window(self.env, app_name)
                    obs = self.env.step(
                        {"action_type": "WAIT", "parameters": {}}, pause=2)
                    a11y_xml = (obs.get("accessibility_tree", "")
                                if isinstance(obs, dict) else "")
                    healed = filter_nodes_for_app(a11y_xml, app_name, full_window=True) if a11y_xml else []
                if len(healed) > len(elements):
                    logger.info("Window self-heal: a11y elements %d -> %d",
                                len(elements), len(healed))
                    elements = healed
                    new_ss = (obs.get("screenshot", b"")
                              if isinstance(obs, dict) else b"")
                    if new_ss:
                        screen_bytes = new_ss
                        screen = Image.open(BytesIO(screen_bytes))
                        screen_array = np.array(screen)
            except Exception as e:
                logger.debug("Window self-heal failed: %s", e)

        graph_node_id = ""
        graph_node = None
        match_conf = "none"
        if elements or screen_bytes:
            try:
                from ..graph.state_graph import StateGraph
                sg = self.supplement.graphs.get(app_name)
                if sg is not None:
                    # Layered match (D15): exact a11y hash → visual fingerprint.
                    graph_node_id, match_conf = sg.match_live_state(
                        elements=elements, screenshot_bytes=screen_bytes)
                    if graph_node_id and graph_node_id in sg.graph:
                        graph_node = sg.graph.nodes[graph_node_id]
                    if match_conf == "visual":
                        logger.info("Graph node matched via VISUAL fallback: %s",
                                    graph_node_id[:8] if graph_node_id else "-")
            except Exception as e:
                logger.info("Graph context unavailable: %s", e)

        try:
            _scr_size = screen.size  # actual screenshot resolution
        except Exception:
            _scr_size = getattr(self.env, "screen_size", None)
        element_list_str = self._build_element_list(
            elements, graph_node, screen_size=_scr_size)
        graph_context = self._build_graph_context(graph_node_id, graph_node)

        # Inject graph navigation suggestion into the prompt: when the matched
        # current node can reach the step's target node, tell the VLM which
        # element to click next (the shortest-path next hop). The graph replay
        # clicks this deterministically when matching succeeds, but if replay is
        # skipped (a11y match unstable / handed off to VLM), the VLM otherwise
        # had no idea where to go. Now it always sees the graph's advice.
        try:
            target_node = (getattr(step, "graph_node_id", "")
                           or getattr(step, "node_id", ""))
            sg = self.supplement.graphs.get(app_name)
            nav_sugg = self._build_nav_suggestion(sg, graph_node_id, target_node)
            if nav_sugg:
                graph_context = (graph_context + "\n" + nav_sugg).strip()
        except Exception as e:
            logger.debug("nav suggestion skipped: %s", e)

        # Proactive off-screen scroll hint: if the target isn't visible yet but
        # the graph knows it's off-screen, tell the agent which way to scroll
        # up-front instead of waiting for it to fail and guess.
        scroll_hint = self._offscreen_scroll_hint(step, elements, graph_node)
        instruction_for_prompt = (
            f"{scroll_hint}\n{instruction}" if scroll_hint else instruction
        )

        # 3. Build prompt with action history
        history_block = ""
        if history:
            recent = history[-5:]
            history_block = ("\nPrevious actions:\n"
                             + "\n".join(f"  {i+1}. {h}"
                                        for i, h in enumerate(recent))
                             + "\n")

        prompt = SYS_A11Y_ACTION.format(
            overall_instruction=overall_instruction or instruction,
            instruction=instruction_for_prompt,
            history_block=history_block,
            graph_context=graph_context,
            value_hint=self._build_value_hint(step),
            element_list=element_list_str,
        )

        # 4. Call LLM (screenshot + element list)
        response, *_ = self.agent.predict_mm(prompt, [screen_array])

        # 5. Parse response
        parsed = self._parse_a11y_response(response)
        if not parsed:
            logger.warning("Failed to parse a11y response: %.200s",
                           response or "")
            obs_new = self.env.step(
                {"action_type": "WAIT", "parameters": {}}, pause=2)
            screen_after = save_image(
                obs_new.get("screenshot", b"") if isinstance(obs_new, dict)
                else b"",
                self.screenshot_dir, step_id, "after")
            return {
                "step": step_id,
                "action": "WAIT",
                "action_json": json.dumps(
                    {"action_type": "WAIT", "parameters": {}}),
                "screen_before": screen_before,
                "screen_after": screen_after,
                "sub_instruction": "",
                "thinking": "",
                "goal": instruction,
                "graph_context_node_id": graph_node_id,
                "error": "parse_failed",
            }, obs_new, False

        action_type = parsed.get("action", "").upper()
        thought = parsed.get("thought", "")
        # Sub-task boundary: when the VLM declares FINISHED on a non-final step,
        # it means THIS sub-task (capability_ref / scenario step) is done — not
        # the whole task. We do NOT emit a STEP_DONE action (no wasted step):
        # signal completion via reverse_step_completed=True so the step loop
        # ends and the outer loop advances to the next sub-task. Trajectory is
        # segmented by the existing per-step `scenario_step` tag. Only a final-
        # step FINISHED is a real terminal record.
        sub_task_done = (action_type == "FINISHED" and not is_final_step)
        if sub_task_done:
            return {
                "step": step_id,
                "action": "WAIT",
                "action_json": json.dumps({"action_type": "WAIT", "parameters": {}}),
                "screen_before": screen_before,
                "screen_after": screen_before,
                "sub_instruction": thought,
                "thinking": thought,
                "goal": instruction,
                "graph_context_node_id": graph_node_id,
                "reverse_step_completed": True,
                "sub_task_complete": True,
                "marker_only": True,
            }, obs, False
        if action_type not in {
            "CLICK", "LEFT_DOUBLE", "RIGHT_SINGLE", "TYPE", "SCROLL",
            "HOTKEY", "DRAG", "FINISHED", "IMPOSSIBLE",
        }:
            action_type = "WAIT"

        # 6. Terminal actions: no env step (whole task done / impossible)
        if action_type in ("FINISHED", "IMPOSSIBLE"):
            reason = parsed.get("reason", "") if isinstance(parsed, dict) else ""
            action_payload = {"action_type": action_type, "parameters": {}}
            if reason:
                action_payload["parameters"]["reason"] = reason
            return {
                "step": step_id,
                "action": action_type,
                "action_json": json.dumps(action_payload),
                "screen_before": screen_before,
                "screen_after": screen_before,
                "sub_instruction": thought,
                "thinking": thought,
                "goal": instruction,
                "graph_context_node_id": graph_node_id,
                "impossible_reason": reason,
            }, obs, True

        # 7. Convert to env action using element coordinates
        action_json, chosen_elem = self._action_from_a11y_response(
            parsed, elements, step=step)

        # 8. Execute in VM (with safety net for invalid actions)
        try:
            obs_new = self.env.step(action_json, pause=6)
        except Exception as e:
            logger.warning("env.step failed for %s: %s — treating as WAIT",
                           action_type, e)
            obs_new = self.env.step(
                {"action_type": "WAIT", "parameters": {}}, pause=2)
            action_type = "WAIT"
            action_json = {"action_type": "WAIT", "parameters": {}}

        screen_after_bytes = (obs_new.get("screenshot", b"")
                              if isinstance(obs_new, dict) else b"")
        screen_after = save_image(screen_after_bytes,
                                  self.screenshot_dir, step_id, "after")

        # 9. Build trajectory record with element metadata
        # Observability: record what the VLM actually asked for (element_id /
        # coords) and how we grounded it, so "why did it click there" is
        # answerable from the trajectory alone (no guessing from thinking).
        _vlm_eid = parsed.get("element_id", None)
        _vlm_x, _vlm_y = parsed.get("x", None), parsed.get("y", None)
        if action_json.get("_grounding_failed"):
            _gsrc = "failed"
        elif chosen_elem is not None:
            _gsrc = "by_element_id"
        elif isinstance(_vlm_x, (int, float)):
            _gsrc = "by_coord"
        else:
            _gsrc = "other"
        _gfail = bool(action_json.pop("_grounding_failed", False))
        step_data: Dict[str, Any] = {
            "step": step_id,
            "action": action_type,
            "action_json": json.dumps(action_json),
            "screen_before": screen_before,
            "screen_after": screen_after,
            "sub_instruction": thought,
            "thinking": thought,
            "goal": instruction,
            "graph_context_node_id": graph_node_id,
            "vlm_action_raw": {"element_id": _vlm_eid, "x": _vlm_x, "y": _vlm_y},
            "grounding_source": _gsrc,
        }
        if _gfail:
            step_data["grounding_failed"] = True
        # Runtime backfill: if this step needed a value discovered live, record
        # what the VLM actually chose/typed so the trajectory carries the
        # resolved concrete value (not "<runtime>"). From TYPE text or the
        # clicked option's name.
        if getattr(step, "exploration_needed", False):
            rv = ""
            ap = action_json.get("parameters", {}) if isinstance(action_json, dict) else {}
            if action_type == "TYPE":
                rv = ap.get("text", "")
            elif chosen_elem is not None:
                rv = chosen_elem.name or chosen_elem.text or ""
            if rv and rv != "<runtime>":
                step_data["resolved_value"] = rv
                step_data["exploration_hint"] = getattr(step, "exploration_hint", "")
        if chosen_elem:
            step_data["element_name"] = chosen_elem.name
            step_data["element_role"] = chosen_elem.role
            step_data["element_bbox"] = {
                "x": chosen_elem.screen_x, "y": chosen_elem.screen_y,
                "w": chosen_elem.width, "h": chosen_elem.height,
            }
            step_data["element_center"] = {
                "x": chosen_elem.screen_x + chosen_elem.width // 2,
                "y": chosen_elem.screen_y + chosen_elem.height // 2,
            }

        return step_data, obs_new, False

    # ── Step execution (a11y-driven) ─────────────────────────────────────

    def _execute_step(
        self,
        step: ScenarioStep,
        obs: Any,
        current_app: str,
        overall_instruction: str = "",
        is_final_step: bool = False,
    ) -> Tuple[List[Dict], Any, bool]:
        """Execute a scenario step using a11y-tree-driven actions."""
        instruction = step.low_level_instruction
        if not instruction:
            return [], obs, False

        if step.action_type == "COMPLETE":
            return [], obs, True

        if (step.action_type == "IMPOSSIBLE"
                and step.function_scope == "graph-known-impossible"):
            terminal = self._build_impossible_terminal_step(
                step=step,
                obs=obs,
                instruction=instruction,
                reason=(
                    f"Target '{step.control_label or step.exploration_hint or instruction}' "
                    "is absent from the explored Settings graph at this page."
                ),
            )
            terminal["scenario_step"] = step.step_number
            terminal["node_id"] = step.node_id
            terminal["action_type_hint"] = step.action_type
            terminal["scenario_instruction"] = instruction
            return [terminal], obs, True

        if self.graph_grounded_actions:
            grounded = self._execute_graph_grounded_step(
                step, obs, current_app, instruction)
            if grounded is not None:
                step_data, obs_new = grounded
                step_data["scenario_step"] = step.step_number
                step_data["node_id"] = step.node_id
                step_data["action_type_hint"] = step.action_type
                step_data["scenario_instruction"] = instruction
                return [step_data], obs_new, False

        # Strip branch prefix for cleaner VLM instruction
        clean_instruction = instruction
        if clean_instruction.startswith("[If "):
            clean_instruction = clean_instruction.split("] ", 1)[-1]

        trajectory: List[Dict] = []
        history: List[str] = []
        is_done = False
        no_effect_count = 0  # consecutive no-effect actions
        action_sigs: List[str] = []  # action signatures for loop detection

        for _ in range(8):  # max 8 sub-actions per step
            step_data, obs, finished = self._a11y_step(
                clean_instruction,
                obs,
                current_app,
                history,
                overall_instruction=overall_instruction,
                is_final_step=is_final_step,
                step=step,
            )

            # Annotate with scenario metadata
            step_data["scenario_step"] = step.step_number
            step_data["node_id"] = step.node_id
            step_data["action_type_hint"] = step.action_type
            step_data["scenario_instruction"] = instruction  # keep original for export

            # Sub-task completion: the VLM said FINISHED on a non-final step
            # (sub_task_complete) → this capability_ref is done. Do NOT add a
            # standalone marker step. Flag the LAST real action of this sub-task
            # (so the trajectory segments by sub-task), then end the step loop;
            # the outer loop advances to the next sub-task. If the sub-task was
            # already satisfied on arrival (no action taken yet), there is
            # nothing to flag — just end, the per-step `scenario_step` tag on
            # the next sub-task's actions still segments cleanly.
            if step_data.get("sub_task_complete"):
                if trajectory and trajectory[-1].get("scenario_step") == step.step_number:
                    trajectory[-1]["sub_task_complete"] = True
                is_done = True
                break

            trajectory.append(step_data)

            # Track history for LLM context (include the thought behind each
            # action so the VLM sees its own prior reasoning, not just the act).
            act = step_data.get("action", "")
            elem_name = step_data.get("element_name", "")
            thought = (step_data.get("thinking", "")
                       or step_data.get("sub_instruction", "")).strip()
            act_desc = f'{act} on "{elem_name}"' if elem_name else act
            if thought:
                history.append(f'{act_desc}  (思路: {thought})')
            else:
                history.append(act_desc)

            # Loop detection: same action signature repeated => spinning in place
            # (catches repeated win+i / repeated TYPE that DO change pixels but
            # make no goal progress — the no_effect check misses these).
            sig = f"{act}|{step_data.get('action_json','')}"
            action_sigs.append(sig)
            if len(action_sigs) >= 3 and len(set(action_sigs[-3:])) == 1:
                logger.info("Loop detected: action %r repeated 3x, aborting step", act[:30])
                step_data["loop_aborted"] = True
                break

            if finished:
                is_done = True
                break

            # Pixel diff check: action had no visible effect?
            if (act not in ("FINISHED", "WAIT", "HOTKEY")
                    and step_data.get("screen_before")
                    and step_data.get("screen_after")):
                has_change, changed_px = self._has_visual_change(
                    step_data["screen_before"], step_data["screen_after"])
                step_data["changed_pixels"] = changed_px
                if not has_change:
                    no_effect_count += 1
                    step_data["no_effect"] = True
                    # No visual change == the action did not take effect. Record
                    # this as fact from pixel evidence; do NOT let had_effect
                    # default to True downstream (collection_writer) or hinge on
                    # a VLM call we are about to skip.
                    step_data["reverse_had_effect"] = False
                    step_data["reverse_step_completed"] = False
                    # Scroll-to-bottom is NOT task completion. If this no-effect
                    # action was a SCROLL (can't scroll further) and the step's
                    # target is still not visible, mark the step as unmet so it
                    # is not silently recorded as done.
                    if act == "SCROLL":
                        found = self._target_visible(step, obs, current_app)
                        step_data["target_found"] = found
                        if not found:
                            step_data["target_not_found"] = True
                            logger.info("Scroll exhausted but target '%s' not "
                                        "found — step unmet, not complete",
                                        step.control_label
                                        or step.exploration_hint or "?")
                    if no_effect_count >= 2:
                        logger.info("No visual change (%d px), %d consecutive "
                                    "no-effect actions, giving up this step",
                                    changed_px, no_effect_count)
                        break
                    clean_instruction = (
                        "The previous action had no effect. "
                        "Try a COMPLETELY different element or approach: "
                        + clean_instruction)
                    logger.info("No visual change (%d px), modifying "
                                "instruction", changed_px)
                    continue
                else:
                    no_effect_count = 0  # reset on success
                    # Reverse inference: VLM semantic annotation + completion check
                    rev = self._reverse_inference(step_data, goal=clean_instruction)
                    if rev:
                        step_data.update(rev)
                        logger.info("Reverse: %s (completed=%s)",
                                    rev.get("reverse_sub_instruction", "")[:70],
                                    rev.get("reverse_step_completed", "?"))
                        if rev.get("reverse_step_completed"):
                            logger.info("Step goal achieved, moving to next step")
                            break

        if (
            step.action_type == "IMPOSSIBLE"
            and trajectory
            and not any(t.get("action") == "IMPOSSIBLE" for t in trajectory)
        ):
            terminal = self._build_impossible_terminal_step(
                step=step,
                obs=obs,
                instruction=clean_instruction,
                reason=(
                    f"Target '{step.control_label or step.exploration_hint or instruction}' "
                    "was not found after searching the relevant UI."
                ),
            )
            terminal["scenario_step"] = step.step_number
            terminal["node_id"] = step.node_id
            terminal["action_type_hint"] = step.action_type
            terminal["scenario_instruction"] = instruction
            trajectory.append(terminal)
            is_done = True

        return trajectory, obs, is_done

    def _build_impossible_terminal_step(
        self,
        step: ScenarioStep,
        obs: Any,
        instruction: str,
        reason: str,
    ) -> Dict:
        """Create an IMPOSSIBLE terminal record without taking an env action."""
        step_id = self._global_step_id
        self._global_step_id += 1
        screen_bytes = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
        screen_path = ""
        if screen_bytes:
            try:
                screen = Image.open(BytesIO(screen_bytes))
                screen_path = save_image(
                    screen, self.screenshot_dir, step_id, "before")
            except Exception:
                screen_path = ""
        action_payload = {
            "action_type": "IMPOSSIBLE",
            "parameters": {"reason": reason},
        }
        return {
            "step": step_id,
            "action": "IMPOSSIBLE",
            "action_json": json.dumps(action_payload),
            "screen_before": screen_path,
            "screen_after": screen_path,
            "sub_instruction": reason,
            "thinking": reason,
            "goal": instruction,
            "impossible_reason": reason,
            "impossible_fallback": True,
        }

    def _execute_graph_grounded_step(
        self,
        step: ScenarioStep,
        obs: Any,
        current_app: str,
        instruction: str,
    ) -> Optional[Tuple[Dict, Any]]:
        """Execute a graph-grounded click using live a11y coordinates."""
        if step.action_type not in {"CLICK"}:
            return None
        if not step.graph_node_id or not step.element_id:
            return None

        sg = self.supplement.graphs.get(current_app)
        if sg is None or step.graph_node_id not in sg.graph:
            return None

        screen_bytes = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
        a11y_xml = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        if not screen_bytes or not a11y_xml:
            return None

        try:
            live_elements = filter_nodes_for_app(a11y_xml, current_app)
            from ..graph.state_graph import StateGraph
            live_state_id = StateGraph.compute_a11y_state_id(live_elements)
        except Exception as e:
            logger.info("Graph-grounded step skipped: live parse failed: %s", e)
            return None

        if live_state_id != step.graph_node_id:
            logger.info(
                "Graph-grounded step skipped: live state %s != graph step %s",
                live_state_id[:8], step.graph_node_id[:8])
            return None

        node_data = sg.graph.nodes[step.graph_node_id]
        graph_elem = None
        for elem in node_data.get("elements", []):
            if elem.get("id") == step.element_id:
                graph_elem = elem
                break
        if not graph_elem:
            return None

        chosen = self._match_live_element_from_graph(graph_elem, live_elements)
        if chosen is None:
            logger.info(
                "Graph-grounded step skipped: could not match element %s",
                step.element_id)
            return None

        step_id = self._global_step_id
        self._global_step_id += 1

        screen = Image.open(BytesIO(screen_bytes))
        screen_before = save_image(screen, self.screenshot_dir, step_id, "before")

        x = chosen.screen_x + chosen.width // 2
        y = chosen.screen_y + chosen.height // 2
        action_json = {
            "action_type": "CLICK",
            "parameters": {"x": x, "y": y, "button": "left"},
        }

        obs_new = self.env.step(action_json, pause=6)
        screen_after_bytes = (
            obs_new.get("screenshot", b"") if isinstance(obs_new, dict) else b"")
        screen_after = save_image(
            screen_after_bytes, self.screenshot_dir, step_id, "after")

        label = (
            graph_elem.get("vlm_semantic_name")
            or graph_elem.get("name")
            or graph_elem.get("text")
            or step.element_name
            or step.element_id
        )
        step_data: Dict[str, Any] = {
            "step": step_id,
            "action": "CLICK",
            "action_json": json.dumps(action_json),
            "screen_before": screen_before,
            "screen_after": screen_after,
            "sub_instruction": f'Click "{label}"',
            "thinking": "",
            "goal": instruction,
            "graph_grounded": True,
            "graph_node_id": step.graph_node_id,
            "graph_element_id": step.element_id,
            "graph_element_label": label,
            "element_name": chosen.name or chosen.text or label,
            "element_role": chosen.role,
            "element_bbox": {
                "x": chosen.screen_x, "y": chosen.screen_y,
                "w": chosen.width, "h": chosen.height,
            },
            "element_center": {"x": x, "y": y},
        }
        return step_data, obs_new

    @staticmethod
    def _match_live_element_from_graph(
        graph_elem: Dict,
        live_elements: List[UIElement],
    ) -> Optional[UIElement]:
        graph_uid = graph_elem.get("global_uid", "")
        if graph_uid:
            for elem in live_elements:
                if elem.global_uid == graph_uid:
                    return elem

        graph_id = graph_elem.get("id", "")
        if graph_id:
            for elem in live_elements:
                if elem.id == graph_id:
                    return elem

        graph_role = graph_elem.get("role") or graph_elem.get("tag") or ""
        labels = {
            str(graph_elem.get("name", "")).strip().lower(),
            str(graph_elem.get("text", "")).strip().lower(),
            str(graph_elem.get("vlm_semantic_name", "")).strip().lower(),
        }
        labels.discard("")
        for elem in live_elements:
            live_label = (elem.name or elem.text or "").strip().lower()
            live_role = elem.role or elem.tag or ""
            if live_label in labels and (not graph_role or live_role == graph_role):
                return elem
        return None

    # ── Condition evaluation ────────────────────────────────────────────

    def _evaluate_condition(self, condition: str, obs: Any) -> Dict:
        """Use LLM to evaluate a condition from the current screenshot."""
        screen_byte = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
        if not screen_byte:
            return {"result": True, "reasoning": "No screenshot available",
                    "confidence": 0.0}

        screen = Image.open(BytesIO(screen_byte))
        screen_array = np.array(screen)

        prompt = SYS_CONDITION_EVALUATOR.format(condition=condition)
        response, *_ = self.agent.predict_mm(prompt, [screen_array])

        try:
            parsed = self.agent.parse_json(response)
            if parsed and isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        # Fallback: try simple JSON extraction
        match = re.search(r'\{[^{}]*"result"\s*:\s*(true|false)[^{}]*\}',
                          response or "", re.IGNORECASE)
        if match:
            try:
                return json.loads(match.group(0))
            except (json.JSONDecodeError, ValueError):
                pass

        return {"result": True, "reasoning": "Parse failed, defaulting to true",
                "confidence": 0.0}

    # ── Online exploration ──────────────────────────────────────────────

    def _online_explore(
        self,
        hint: str,
        app_name: str,
        obs: Any,
    ) -> List[Dict]:
        """Explore to find a feature using a11y-tree-driven actions."""
        instruction = f"Explore and find: {hint}"
        logger.info("Online exploration: %s in %s", hint, app_name)

        trajectory: List[Dict] = []
        history: List[str] = []

        for _ in range(self.max_explore_steps):
            step_data, obs, finished = self._a11y_step(
                instruction, obs, app_name, history)

            step_data["exploration"] = True
            step_data["exploration_hint"] = hint
            trajectory.append(step_data)

            act = step_data.get("action", "")
            elem_name = step_data.get("element_name", "")
            thought = (step_data.get("thinking", "")
                       or step_data.get("sub_instruction", "")).strip()
            act_desc = f'{act} on "{elem_name}"' if elem_name else act
            if thought:
                history.append(f'{act_desc}  (思路: {thought})')
            else:
                history.append(act_desc)

            if finished:
                break

        return trajectory

    # ── App switching ───────────────────────────────────────────────────

    def _switch_app(self, app_name: str) -> Any:
        """Switch to a different application.

        Robust against the "launch failed but reported ready" failure mode seen
        after a fresh snapshot revert (empty desktop → VLM sees no app → goes
        rogue clicking the top bar). We verify the app window actually rendered
        (its a11y subtree has real interactive elements) and retry the launch up
        to 3 times before giving up. See 20250618 collection notes.
        """
        from ..graph.traversal import startup_reset_app, launch_app, _maximize_app_window
        from ..graph.app_filter import filter_nodes_for_app
        logger.info("Switching to app: %s", app_name)
        self.agent.reset()
        obs = None
        for attempt in range(1, 4):
            try:
                startup_reset_app(self.env, app_name)
            except Exception as e:
                logger.warning("startup_reset_app failed for %s (attempt %d): %s",
                               app_name, attempt, e)
            obs = self.env.step({"action_type": "WAIT", "parameters": {}}, pause=3)
            a11y = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
            els = filter_nodes_for_app(a11y, app_name, full_window=True) if a11y else []
            if len(els) >= 5:
                logger.info("App %s ready: %d interactive elements (attempt %d)",
                            app_name, len(els), attempt)
                return obs
            logger.warning("App %s NOT ready after attempt %d (only %d elements) "
                           "— relaunching", app_name, attempt, len(els))
            # explicit relaunch + maximize before next verification
            try:
                launch_app(self.env, app_name)
                import time as _t; _t.sleep(3)
                _maximize_app_window(self.env, app_name)
            except Exception as e:
                logger.warning("Relaunch %s failed: %s", app_name, e)
        logger.error("App %s failed to render after 3 attempts — proceeding anyway",
                     app_name)
        return obs if obs is not None else self.env.step(
            {"action_type": "WAIT", "parameters": {}}, pause=3)

    # ── State matching ──────────────────────────────────────────────────

    def _try_match_state(
        self, app_name: str, obs: Any,
        screenshot_path: str = "",
        prev_state_id: str = "",
        step_traj: Optional[List[Dict]] = None,
    ) -> Optional[str]:
        """Match current observation to a known graph state, or register it.

        If matched and enricher is attached, compares screenshots to
        detect dynamic content and enrich the graph node.

        If the state is NOT in the graph, it is registered as a live instance
        page (A): a runtime page reached by a concrete injected value, kept
        for path-finding but flagged ``instance_node`` / ``no_explore``.  When
        ``prev_state_id`` is known, the executed transition into this state is
        also registered, which heals a matching inferred edge to executed (D).
        """
        a11y_tree = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        if not a11y_tree:
            return None

        try:
            from ..graph.app_filter import filter_nodes_for_app
            from ..graph.state_graph import StateGraph
            elements = filter_nodes_for_app(a11y_tree, app_name)
            sg = self.supplement.graphs.get(app_name)
            # Layered match (D15): exact a11y hash → visual fingerprint, so a
            # slightly drifted a11y tree still resolves to the known node
            # instead of being mis-registered as a new instance page.
            ss_bytes = b""
            if screenshot_path and os.path.exists(screenshot_path):
                try:
                    with open(screenshot_path, "rb") as f:
                        ss_bytes = f.read()
                except Exception:
                    ss_bytes = b""
            state_id, match_conf = (None, "none")
            if sg is not None:
                state_id, match_conf = sg.match_live_state(
                    elements=elements, screenshot_bytes=ss_bytes)
            is_known = bool(state_id and sg and state_id in sg.graph)
            if not is_known:
                state_id = StateGraph.compute_a11y_state_id(elements)
                state_id = self._register_live_state(
                    app_name, elements, screenshot_path, step_traj)
                if not state_id:
                    return None
            else:
                self.supplement.inventory.mark_page_covered(state_id)
                # Enrich graph node with real execution data
                if self.enricher and screenshot_path:
                    self.enricher.on_visit(
                        app_name, state_id, screenshot_path, elements)
            # Register the executed transition into this state (heals an
            # inferred edge if one exists; never clobbers an executed one).
            if prev_state_id and prev_state_id != state_id:
                action, label = self._executed_action_from_traj(step_traj)
                if action is not None:
                    self.supplement.register_transition(
                        app_name, prev_state_id, state_id,
                        action=action, element_label=label)
            return state_id
        except Exception:
            logger.debug("state match/register failed", exc_info=True)
        return None

    def _register_live_state(
        self, app_name: str, elements: List[UIElement],
        screenshot_path: str, step_traj: Optional[List[Dict]],
    ) -> str:
        """Register a live-discovered page as an instance node (A).

        Converts UIElements to the canonical graph dict form and back-derives
        the concrete typed value (e.g. a search query) from the step's
        executed actions, since runtime parameter injection is not wired.
        """
        from ..graph.traversal import _elem_to_dict
        elem_dicts = [_elem_to_dict(e) for e in elements]
        _, _, typed = self._executed_action_from_traj(step_traj, want_typed=True)
        return self.supplement.register_new_state(
            app_name, elem_dicts, screenshot_path,
            instance_node=True, instance_value=typed,
            instance_reason="live_instance_page",
        )

    @staticmethod
    def _executed_action_from_traj(
        step_traj: Optional[List[Dict]], want_typed: bool = False,
    ):
        """Extract the real executed action(s) and label from a step's traj.

        Returns ``(action, label)`` -- or ``(action, label, typed_text)`` when
        ``want_typed`` -- where ``action`` is the compound list of executed
        action dicts (so ``classify_edge`` reads it as executed) and
        ``typed_text`` is the text of the last TYPE action, if any.
        """
        actions: List[Dict] = []
        label = ""
        typed = ""
        for sd in (step_traj or []):
            raw = sd.get("action_json", "")
            if raw:
                try:
                    aj = json.loads(raw)
                except (ValueError, TypeError):
                    aj = None
                if isinstance(aj, dict):
                    actions.append(aj)
                    if str(aj.get("action_type", "")).upper() == "TYPE":
                        params = aj.get("parameters", {})
                        if isinstance(params, dict) and params.get("text"):
                            typed = str(params["text"])
            label = sd.get("element_name", "") or sd.get("graph_element_label", "") or label
        action = actions if actions else None
        if want_typed:
            return action, label, typed
        return action, label

    # ── Helpers ─────────────────────────────────────────────────────────

    @staticmethod
    def _dict_to_step(d: Dict, fallback: ScenarioStep) -> ScenarioStep:
        """Convert a dict to a ScenarioStep (for dynamic branch creation)."""
        if not d:
            return fallback
        return ScenarioStep(
            step_number=d.get("step_number", fallback.step_number),
            node_id=d.get("node_id", fallback.node_id),
            app_name=d.get("app_name", fallback.app_name),
            low_level_instruction=d.get("low_level_instruction",
                                        d.get("instruction", "")),
            action_type=d.get("action_type", fallback.action_type),
            target_page=d.get("target_page", ""),
            exploration_needed=d.get("exploration_needed", False),
            exploration_hint=d.get("exploration_hint", ""),
        )

    @property
    def results(self) -> List[Dict]:
        return self._results

    def save_results(self, output_path: str) -> None:
        """Save all execution results to JSON."""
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

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(self._results, f, indent=2, ensure_ascii=False,
                      cls=_NumpyEncoder)
        logger.info("Saved %d results to %s", len(self._results), output_path)
