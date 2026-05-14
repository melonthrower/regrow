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
Pick elements by index — coordinates are computed automatically.

Task: {instruction}
{history_block}
Interactive elements:
{element_list}

Choose ONE action. Respond in JSON only (no markdown fences):
  Click:       {{"thought": "...", "action": "CLICK", "element_id": 5}}
  Double-click:{{"thought": "...", "action": "LEFT_DOUBLE", "element_id": 3}}
  Right-click: {{"thought": "...", "action": "RIGHT_SINGLE", "element_id": 7}}
  Type text:   {{"thought": "...", "action": "TYPE", "text": "query"}}
  Scroll:      {{"thought": "...", "action": "SCROLL", "element_id": 3, "direction": "down", "amount": 3}}
  Keyboard:    {{"thought": "...", "action": "HOTKEY", "keys": ["ctrl", "c"]}}
  Drag:        {{"thought": "...", "action": "DRAG", "start_element_id": 5, "end_element_id": 8}}
  Task done:   {{"thought": "...", "action": "FINISHED"}}

If the task is already accomplished (e.g. you are already on the target page),
output FINISHED immediately instead of performing another action.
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
    ):
        self.agent = agent
        self.env = env
        self.ocr = ocr
        self.supplement = supplement
        self.screenshot_dir = screenshot_dir
        self.max_steps_per_scenario = max_steps_per_scenario
        self.max_explore_steps = max_explore_steps
        self.default_app = default_app
        self.enricher: Optional[GraphEnricher] = None
        self._results: List[Dict] = []
        self._global_step_id: int = 0
        self._pending_snapshots: List[str] = []  # track snapshots for cleanup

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

            step_traj, obs, done = self._execute_step(step, obs, current_app)
            trajectory.extend(step_traj)

            if obs is not None:
                last_ss = step_traj[-1].get("screen_after", "") if step_traj else ""
                matched = self._try_match_state(current_app, obs, last_ss)
                if matched:
                    nodes_visited.append(matched)

            if done and step == scenario.steps[-1]:
                break

        return trajectory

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
    def _build_element_list(elements: List[UIElement]) -> str:
        """Format UIElements as a numbered list for the LLM prompt."""
        lines = []
        for i, e in enumerate(elements):
            label = e.name or e.text or ""
            if e.name and e.text and e.name != e.text:
                label = f"{e.name} | {e.text}"
            role = e.role or e.tag or "unknown"
            extra = ""
            if e.is_input_field:
                extra = " [input]"
            lines.append(f"[{i}] {role}: \"{label}\"{extra}")
        return "\n".join(lines) if lines else "(no interactive elements found)"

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

    @staticmethod
    def _action_from_a11y_response(
        resp: Dict, elements: List[UIElement],
    ) -> Tuple[Dict, Optional[UIElement]]:
        """Convert parsed LLM response to env action_json dict.

        Returns (action_json, chosen_element_or_None).
        """
        action = resp.get("action", "").upper()

        if action == "FINISHED":
            return {"action_type": "FINISHED", "parameters": {}}, None

        if action in ("CLICK", "LEFT_DOUBLE", "RIGHT_SINGLE"):
            eid = resp.get("element_id", 0)
            if not isinstance(eid, int) or eid < 0 or eid >= len(elements):
                eid = 0
            elem = elements[eid]
            x = elem.screen_x + elem.width // 2
            y = elem.screen_y + elem.height // 2
            button = "right" if action == "RIGHT_SINGLE" else "left"
            return {
                "action_type": action,
                "parameters": {"x": x, "y": y, "button": button},
            }, elem

        if action == "TYPE":
            text = resp.get("text", "")
            return {
                "action_type": "TYPE",
                "parameters": {"text": text},
            }, None

        if action == "SCROLL":
            eid = resp.get("element_id")
            direction = resp.get("direction", "down")
            amount = resp.get("amount", 3)
            elem = None
            if isinstance(eid, int) and 0 <= eid < len(elements):
                elem = elements[eid]
                x = elem.screen_x + elem.width // 2
                y = elem.screen_y + elem.height // 2
            else:
                x, y = 960, 540  # screen center fallback
            return {
                "action_type": "SCROLL",
                "parameters": {"point": {"x": x, "y": y},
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
            return {
                "action_type": "HOTKEY",
                "parameters": {"keys": normalized},
            }, None

        if action == "DRAG":
            sid = resp.get("start_element_id", 0)
            eid_end = resp.get("end_element_id", 0)
            if not isinstance(sid, int) or sid < 0 or sid >= len(elements):
                sid = 0
            if (not isinstance(eid_end, int) or eid_end < 0
                    or eid_end >= len(elements)):
                eid_end = 0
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

        element_list_str = self._build_element_list(elements)

        # 3. Build prompt with action history
        history_block = ""
        if history:
            recent = history[-5:]
            history_block = ("\nPrevious actions:\n"
                             + "\n".join(f"  {i+1}. {h}"
                                        for i, h in enumerate(recent))
                             + "\n")

        prompt = SYS_A11Y_ACTION.format(
            instruction=instruction,
            history_block=history_block,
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
                "goal": instruction,
                "error": "parse_failed",
            }, obs_new, False

        action_type = parsed.get("action", "").upper()
        thought = parsed.get("thought", "")

        # 6. FINISHED — no env step
        if action_type == "FINISHED":
            return {
                "step": step_id,
                "action": "FINISHED",
                "action_json": json.dumps(
                    {"action_type": "FINISHED", "parameters": {}}),
                "screen_before": screen_before,
                "screen_after": screen_before,
                "sub_instruction": thought,
                "goal": instruction,
            }, obs, True

        # 7. Convert to env action using element coordinates
        action_json, chosen_elem = self._action_from_a11y_response(
            parsed, elements)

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
        step_data: Dict[str, Any] = {
            "step": step_id,
            "action": action_type,
            "action_json": json.dumps(action_json),
            "screen_before": screen_before,
            "screen_after": screen_after,
            "sub_instruction": thought,
            "goal": instruction,
        }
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
    ) -> Tuple[List[Dict], Any, bool]:
        """Execute a scenario step using a11y-tree-driven actions."""
        instruction = step.low_level_instruction
        if not instruction:
            return [], obs, False

        if step.action_type == "COMPLETE":
            return [], obs, True

        # Strip branch prefix for cleaner VLM instruction
        clean_instruction = instruction
        if clean_instruction.startswith("[If "):
            clean_instruction = clean_instruction.split("] ", 1)[-1]

        trajectory: List[Dict] = []
        history: List[str] = []
        is_done = False
        no_effect_count = 0  # consecutive no-effect actions

        for _ in range(8):  # max 8 sub-actions per step
            step_data, obs, finished = self._a11y_step(
                clean_instruction, obs, current_app, history)

            # Annotate with scenario metadata
            step_data["scenario_step"] = step.step_number
            step_data["node_id"] = step.node_id
            step_data["action_type_hint"] = step.action_type
            step_data["scenario_instruction"] = instruction  # keep original for export
            trajectory.append(step_data)

            # Track history for LLM context
            act = step_data.get("action", "")
            elem_name = step_data.get("element_name", "")
            if elem_name:
                history.append(f'{act} on "{elem_name}"')
            else:
                history.append(act)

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

        return trajectory, obs, is_done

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
            if elem_name:
                history.append(f'{act} on "{elem_name}"')
            else:
                history.append(act)

            if finished:
                break

        return trajectory

    # ── App switching ───────────────────────────────────────────────────

    def _switch_app(self, app_name: str) -> Any:
        """Switch to a different application."""
        logger.info("Switching to app: %s", app_name)
        self.agent.reset()
        try:
            startup_reset_app(self.env, app_name)
        except Exception as e:
            logger.warning("startup_reset_app failed for %s: %s", app_name, e)
        # Get fresh observation
        obs = self.env.step({"action_type": "WAIT", "parameters": {}}, pause=3)
        return obs

    # ── State matching ──────────────────────────────────────────────────

    def _try_match_state(
        self, app_name: str, obs: Any,
        screenshot_path: str = "",
    ) -> Optional[str]:
        """Try to match current observation to a known graph state.

        If matched and enricher is attached, compares screenshots to
        detect dynamic content and enrich the graph node.
        """
        a11y_tree = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        if not a11y_tree:
            return None

        try:
            from ..graph.app_filter import filter_nodes_for_app
            from ..graph.state_graph import StateGraph
            elements = filter_nodes_for_app(a11y_tree, app_name)
            state_id = StateGraph.compute_a11y_state_id(elements)
            sg = self.supplement.graphs.get(app_name)
            if sg and state_id in sg.graph:
                self.supplement.inventory.mark_page_covered(state_id)
                # Enrich graph node with real execution data
                if self.enricher and screenshot_path:
                    self.enricher.on_visit(
                        app_name, state_id, screenshot_path, elements)
                return state_id
        except Exception:
            pass
        return None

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
