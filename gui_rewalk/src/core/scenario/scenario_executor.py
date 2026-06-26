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
try:
    from gui_rewalk.env.osworld_reload import VMUnreachableError
except Exception:  # pragma: no cover - keep importable in odd path setups
    class VMUnreachableError(Exception):
        pass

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
You are a desktop GUI automation agent. You see a SCREENSHOT of the current
screen and act by reading PIXEL POSITIONS directly off it. There is no element
list and no element ids — you locate every target visually in the screenshot.

Overall user request:
{overall_instruction}
{subtask_progress}
Current sub-goal:
{instruction}
{history_block}
Known graph context for the current page:
{graph_context}
{value_hint}
COORDINATE CONVENTION: give "x" and "y" in a 0-1000 normalized space where
(0,0) is the top-left of the screenshot and (1000,1000) the bottom-right. Look
at the screenshot and read the target control's position.

Keep "thought" to ONE short sentence (≤ ~25 words) — just the reason for this
action. Do NOT write long step-by-step reasoning; it wastes the response.
Output STRICTLY VALID JSON: both "x" and "y" must each have their own key and
numeric value (e.g. "x": 711, "y": 151) — never write a bare number like
"x": 711, 151, and add no trailing brackets.

Choose ONE action. Respond in JSON only (no markdown fences):
  Click:        {{"thought": "...", "action": "CLICK", "x": <0-1000>, "y": <0-1000>}}
  Double-click: {{"thought": "...", "action": "LEFT_DOUBLE", "x": .., "y": ..}}
  Right-click:  {{"thought": "...", "action": "RIGHT_SINGLE", "x": .., "y": ..}}
  Hover/move:   {{"thought": "...", "action": "HOVER", "x": .., "y": ..}}
  Type text:    {{"thought": "...", "action": "TYPE", "text": "query"}}
  Scroll:       {{"thought": "...", "action": "SCROLL", "x": .., "y": .., "direction": "down", "amount": 3}}
  Keyboard:     {{"thought": "...", "action": "HOTKEY", "keys": ["ctrl", "f"]}}
  Drag:         {{"thought": "...", "action": "DRAG", "x1": .., "y1": .., "x2": .., "y2": ..}}
  Whole task done: {{"thought": "...", "action": "FINISHED"}}
  Whole task impossible: {{"thought": "...", "action": "IMPOSSIBLE", "reason": "requested item or option is not available"}}
  App crashed/closed: {{"thought": "...", "action": "ABNORMAL", "reason": "the target app window is gone / a crash or error-report dialog is shown / a DIFFERENT application or the bare desktop is in front"}}

OPERATION RULES (read carefully — these prevent the most common failures):
- ABNORMAL — use ONLY when the target application has clearly crashed, closed,
  or been replaced by a different application or the bare desktop (e.g. a
  "closed unexpectedly" / "problem detected" crash dialog, or you are looking at
  the empty desktop with the app gone). Do NOT use ABNORMAL for an ordinary
  in-app dialog (a normal "save?" / "unable to open file" message is NOT a
  crash — the app is alive) or a large in-app view change. Reporting ABNORMAL
  triggers an automatic relaunch of the app; never try to relaunch it yourself.
- ALREADY DONE: if the current sub-goal's target state already holds (e.g. the
  toggle is already ON, the value is already set), respond FINISHED. Do NOT
  click anything "just in case" — a needless click flips it the wrong way.
- SUB-TASK FOCUS: the task is a checklist of sub-tasks (shown under "Progress"
  when present). Work ONLY on the one marked ▶ (current). Sub-tasks marked ✓ are
  already done — do NOT redo or touch their controls again. Two sub-tasks may
  use similar adjacent controls (e.g. a 'Font size' slider and a 'Display size'
  slider stacked together) — operate the one for the CURRENT sub-goal, not the
  one you already finished.
- DISABLED / GRAYED-OUT CONTROL: before clicking, judge whether the control is
  interactive. A control that is greyed-out, dimmed, faded, shown with reduced
  opacity, or labeled empty/unavailable (e.g. "No SIM", "Not available", an
  empty list where the item should be) is DISABLED — clicking it does nothing.
  If the control REQUIRED to accomplish the task is disabled and nothing on this
  screen can enable it first, do NOT click it (and do NOT click it repeatedly):
  respond IMPOSSIBLE immediately, naming the disabled control in "reason" (e.g.
  "the 'SIMs' entry is greyed-out — no SIM present, cannot toggle it"). Only
  click a disabled-looking control if there is a clear enabling step you can
  take first. Repeatedly clicking a control that produced no visible change on
  the previous turn is forbidden — treat the no-response as proof it is disabled
  and switch to IMPOSSIBLE.
- TYPING TEXT: you must FIRST click the target text field to focus it (one CLICK
  action), and only TYPE on the NEXT turn once it is focused. Never emit TYPE
  without having clicked into the field first.
- SCROLLING CONTENT: before scrolling, FIRST move the cursor onto the area you
  want to scroll by emitting a HOVER over that content (e.g. the right-hand
  content panel), THEN on the next turn SCROLL with x/y over that same area. If
  the cursor sits on the left category sidebar, scrolling moves the SIDEBAR, not
  the page content. Hover the content first.
- SETTING A NUMBER (spin-button / number field): CLICK the number field to focus
  it, then TYPE the number. Do not repeatedly click the tiny +/- arrows.

STAY INSIDE THE APP:
- You are ALREADY inside the target application. Do NOT reopen / relaunch it.
- NEVER press the Super/Win key — it opens Activities and takes you OUT of the app.
- Do NOT close the application window.
- If the target isn't visible, SCROLL (hover content first) to reveal it. Only
  use IMPOSSIBLE when the requested option genuinely does not exist after looking.
- SEARCH EXHAUSTION: scroll a list/page in ONE direction to cover it; do NOT
  oscillate up-and-down. Once you have seen the whole scrollable content (you
  reached the end, or a scroll revealed nothing new, or a message tells you the
  list has been fully viewed) and the target still is not there, it is NOT
  present — respond IMPOSSIBLE instead of scrolling again. Scrolling the same
  list back and forth makes no progress and is forbidden.

EFFICIENCY: when several ways reach the goal, pick the FEWEST-action path; prefer
a direct control over opening extra menus/dialogs you don't need.
"""


SYS_REVERSE_INFERENCE = """\
You are an expert at analyzing UI changes in desktop screenshots.

I provide two screenshots: BEFORE and AFTER executing an action.
Action performed: {action}
Clicked element: {element}
Agent's intent for this action (its own reasoning): {intent}
Step goal: {goal}

Analyze the visual difference and respond in JSON (no markdown fences):
{{
  "sub_instruction": "Concise description of what this action accomplished (e.g. 'Toggled Sunday repeat on for the alarm')",
  "analysis": "Brief description of what changed visually between the two screenshots",
  "had_effect": true,
  "intent_consistent": true,
  "step_completed": true,
  "value_expressible": true,
  "achieved_value": ""
}}

Rules:
- Focus on meaningful UI changes (toggle states, page transitions, dialogs, text changes)
- Ignore system changes (clock time, cursor position)
- sub_instruction should read like a step in a tutorial — describe the RESULT, not the intent
- If nothing meaningful changed, set had_effect to false
- intent_consistent: did the BEFORE→AFTER change move TOWARD the agent's stated intent
  (or correctly progress)? Set to FALSE ONLY when the action clearly did the WRONG
  thing — e.g. the intent was to open 'Sound' but it opened 'Display', or it clicked
  an unrelated control and landed on an off-topic page. A normal intermediate step
  that progresses correctly (even if the step goal is not yet fully done) is
  intent_consistent=true. Be conservative: when unsure, true.
- step_completed: true if the step goal has been achieved by this action (or was already achieved), false if more actions are needed
- value_expressible / achieved_value — ADAPTIVE VALUE HANDLING. If the step goal
  asks for a SPECIFIC value (e.g. "120%", "Larger", "50%"):
    * If the control CAN express that exact value (an option/percentage/field that
      matches), set value_expressible=true; step_completed reflects whether it was
      actually set to that value.
    * If the control CANNOT express the requested value — e.g. the goal says "120%"
      but the control is a stepwise slider with named steps and NO percentage at
      all, or the unit simply does not exist in this UI — set value_expressible=
      false. In that case, if the action moved the control toward the requested
      intent to the CLOSEST reasonable setting, accept it: set step_completed=true.
      Do NOT keep the step incomplete forever over a value the UI can never show.
    * achieved_value: the value actually reached/selected now (read it off the
      AFTER screenshot — e.g. the slider's named step, the selected option, the
      percentage shown). "" if the goal requested no specific value.
  When the goal requests NO specific value, value_expressible=true and
  achieved_value="".
"""


SYS_TASK_VERIFY = """\
You are verifying, sub-task by sub-task, whether a desktop GUI task is fully done.

Overall user request:
{overall_instruction}

SUB-TASK CHECKLIST (every item must be satisfied for the task to be complete):
{checklist}

Look at the CURRENT screenshot. For EACH numbered sub-task, decide whether its
END STATE is visibly satisfied right now (toggle ON/OFF as asked, the target
value shown/selected, the option chosen). Respond JSON only (no markdown fences):
{{"remaining": [<numbers of sub-tasks NOT yet satisfied>], "reason": "what is still missing, one short phrase"}}

Be STRICT:
- Reaching the right page is NOT completing a sub-task — the actual change must
  be visible on screen.
- If a value is requested (e.g. workspaces = 6) and the control CAN show that
  exact value but you cannot see it applied, the sub-task is NOT satisfied.
- ADAPTIVE VALUE: but if the requested value simply CANNOT be expressed by the
  control (e.g. the goal says "120%" yet the control is a stepwise slider with
  named steps and no percentage at all, or uses a unit this UI does not have),
  then the sub-task counts as satisfied once the control has been moved toward
  that intent (e.g. the display/font size is visibly enlarged). Do NOT hold a
  sub-task open forever over an exact value the UI can never display.
- Return "remaining": [] only when truly EVERY sub-task is satisfied.
"""


class ScenarioExecutor:
    """Execute scenarios in the VM and collect trajectories."""

    # B组(D27): after the last sub-goal, drive the task to a definite terminal
    # state via the checklist gate (D28). Up to this many verify→act-on-earliest
    # -remaining rounds so any sub-task left undone by the main loop gets
    # finished (in order) instead of the task false-completing.
    _FINALIZE_MAX_ROUNDS = 5

    # 误点重采 (用户): on a wrong click (reverse intent_consistent=False) discard
    # the contaminated attempt and re-run the whole episode this many times,
    # feeding past misclicks into the prompt. After this, the intent-gate
    # falls back to in-place course-correction.
    _MAX_RECOLLECT = 2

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
        enable_graph_nav: bool = False,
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
        self._subtask_progress = ""   # reset checklist for this scenario
        self._recollect_enabled = False  # only sequential enables 误点重采
        self._recollect_mistakes = []
        self._needs_recollect = False
        self._recollect_attempt = 0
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
            # Re-collect on wrong click (用户): a misclick contaminates the
            # trajectory, so instead of course-correcting forward we DISCARD the
            # attempt and re-run the whole episode from a clean state, feeding the
            # past mistake(s) into the action prompt so the agent avoids them.
            # Bounded; after the budget the intent-gate falls back to in-place
            # course-correction so the episode still produces something.
            self._recollect_mistakes = []
            self._recollect_enabled = True
            for _attempt in range(self._MAX_RECOLLECT + 1):
                self._needs_recollect = False
                self._recollect_attempt = _attempt
                if _attempt > 0:
                    logger.warning("Scenario %s: wrong click — re-collecting "
                                   "from scratch (attempt %d/%d) with %d past "
                                   "mistake hint(s)", scenario.scenario_id,
                                   _attempt, self._MAX_RECOLLECT,
                                   len(self._recollect_mistakes))
                    self._subtask_progress = ""
                    nodes_visited.clear()
                    obs = self._switch_app(self.default_app)
                    current_app = self.default_app
                trajectory = self._execute_sequential(
                    scenario, obs, current_app, nodes_visited)
                if not self._needs_recollect:
                    break

        elapsed = time.time() - start_time
        if scenario.task_structure == "conditional":
            # Conditional path has its own dual-branch structure and no single
            # finalize terminal — keep the original lenient status.
            final_status = ("impossible" if any(
                t.get("action") == "IMPOSSIBLE" for t in trajectory)
                else "complete")
        else:
            # final_status from the explicit terminal step (D27/B组). Project
            # rule: a sequential trajectory ALWAYS ends FINISHED (→ complete) or
            # IMPOSSIBLE (→ impossible). There is no "incomplete" terminal — if
            # completion could not be confirmed, finalize already closed it as
            # IMPOSSIBLE. A missing terminal (shouldn't happen) is treated as
            # impossible, never a clean success.
            last_t = trajectory[-1] if trajectory else {}
            last_action = last_t.get("action", "")
            if last_action == "FINISHED":
                final_status = "complete"
            else:
                final_status = "impossible"
            scenario_success = scenario_success and (final_status == "complete")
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
            "final_status": final_status,
            "new_nodes_discovered": new_nodes_discovered,
            "nodes_visited": nodes_visited,
            "covers_pages": scenario.covers_pages,
            "elapsed_seconds": round(elapsed, 1),
        }

    # ── Sequential scenario execution ────────────────────────────────────

    @staticmethod
    def _subtask_name(step: "ScenarioStep") -> str:
        """Human label for a sub-task (one capability function = one step)."""
        nm = (getattr(step, "control_label", "")
              or getattr(step, "low_level_instruction", "") or "").strip()
        # low_level_instruction may be "name → value"; keep it as-is (informative)
        return nm[:60] if nm else "(sub-task)"

    def _render_subtask_progress(
        self, steps: "List[ScenarioStep]", current_idx: int,
        done: "List[bool]",
    ) -> str:
        """Render the sub-task checklist (✓ done / ▶ current / ☐ pending) so the
        action agent knows which capability function it is on and never redoes a
        finished one (the CAP0047 font-vs-display mix-up)."""
        if len(steps) <= 1:
            return ""          # single sub-task: the overall instruction suffices
        lines = []
        for i, st in enumerate(steps):
            if done[i]:
                mark = "[✓]"
            elif i == current_idx:
                mark = "[▶]"
            else:
                mark = "[ ]"
            suffix = "  ← current" if i == current_idx else ""
            lines.append(f"  {mark} {i+1}. {self._subtask_name(st)}{suffix}")
        return "Progress (sub-tasks — do ONLY the ▶ one; ✓ are already done):\n" \
               + "\n".join(lines) + "\n"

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
        # Sub-task progress checklist fed to the action agent (each capability
        # function = one sub-task). Marked ✓ as each step completes.
        _steps = scenario.steps
        _done = [False] * len(_steps)

        # The initial _switch_app (in execute_scenario) flags when the target app
        # never reached the foreground. Collecting anyway would record steps on
        # whatever wrong window is up (the GIMP→Calc / Inkscape→VLC bug). Close
        # the episode as IMPOSSIBLE instead of polluting the dataset.
        if getattr(self, "_switch_failed", False):
            logger.error("Scenario %s: target app never reached foreground — "
                         "marking IMPOSSIBLE (not collecting wrong-app steps)",
                         scenario.scenario_id)
            self._append_terminal(
                trajectory, obs, "IMPOSSIBLE", scenario.instruction,
                "target application did not come to the foreground")
            return trajectory

        for _si, step in enumerate(scenario.steps):
            if len(trajectory) >= self.max_steps_per_scenario:
                logger.warning("Scenario %s: hit max steps limit (%d)",
                               scenario.scenario_id,
                               self.max_steps_per_scenario)
                break

            # Update the checklist fed to the action agent for THIS sub-task.
            self._subtask_progress = self._render_subtask_progress(
                _steps, _si, _done)

            if (step.app_name and step.app_name != current_app
                    and step.app_name in self.supplement.graphs):
                obs = self._switch_app(step.app_name)
                current_app = step.app_name
                prev_state_id = ""  # crossing apps: no edge across the switch

            # Graph-guided deterministic replay (D21) — OPT-IN ONLY (D27).
            # Default is OFF: forced replay emitted empty-thinking "导航: 点击 X"
            # steps with no chain-of-thought and could loop (L006 clicked
            # Printers 6×). The graph's guidance is now surfaced to the VLM as a
            # SOFT hint inside the action prompt (_build_nav_suggestion), so the
            # VLM decides every action with reasoning while still being pointed
            # the right way. Set enable_graph_nav=True to restore deterministic
            # replay for special cases.
            target_node = getattr(step, "graph_node_id", "") or getattr(step, "node_id", "")
            if target_node and getattr(self, "enable_graph_nav", False):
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
            # Mark this sub-task ✓ for the checklist if it completed (the next
            # sub-task's action prompt will show it as done).
            if done:
                _done[_si] = True

            # Wrong click → abort this whole attempt; execute_scenario re-collects
            # the episode clean. Skip finalize: this trajectory is discarded.
            if getattr(self, "_needs_recollect", False):
                trajectory.extend(step_traj)
                return trajectory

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

        # B组(D27): drive to an explicit terminal FINISHED/IMPOSSIBLE and save
        # the settled post-action frame, so trajectories never stop one action
        # short and always carry a real terminal record + final.png of the
        # completed state.
        obs = self._finalize_task(scenario, obs, current_app, trajectory)
        return trajectory

    # ── Task finalization (B组 / D27) ────────────────────────────────────

    def _finalize_task(
        self, scenario: "Scenario", obs: Any, current_app: str,
        trajectory: List[Dict],
    ) -> Any:
        """Drive the task to a definite terminal state and capture the
        post-action frame (D27 / B组).

        Many trajectories used to end the moment the per-step completion judge
        fired — which could be one action too early (L008) or skip a sub-goal
        entirely (L003), leaving the episode marked complete without the setting
        actually applied, and with no explicit terminal record. Here we:
          1. verify (VLM) whether the WHOLE request is satisfied on the live
             screen — not just that we reached the right page;
          2. if not, let the VLM take up to _FINALIZE_MAX_ROUNDS more concrete
             actions toward the goal (continuing on the last sub-goal's page);
          3. always append an explicit FINISHED or IMPOSSIBLE terminal step
             whose frame is the settled post-action screenshot → collection
             writer copies it to final.png.

        Returns the latest obs.
        """
        if not trajectory:
            return obs
        last = trajectory[-1]
        # Already terminal — nothing to do.
        if last.get("action") in ("FINISHED", "IMPOSSIBLE"):
            return obs
        # Crash / lost-grounding aborts: the env is in a bad state, a VLM verify
        # would just see a broken screen. Emit an IMPOSSIBLE terminal directly.
        if last.get("crash_aborted"):
            self._append_terminal(
                trajectory, obs, "IMPOSSIBLE", scenario.instruction,
                "App crashed during the task; could not complete.")
            return obs

        for _ in range(self._FINALIZE_MAX_ROUNDS):
            verdict = self._verify_task_complete(scenario, obs, current_app)
            remaining = verdict.get("remaining", [])
            reason = verdict.get("reason", "")
            if not remaining:
                # 用户规则: 只有所有子任务都满足才算正确 FINISH。
                rr = self._resolve_runtime_on_final(scenario, obs, trajectory)
                self._append_terminal(
                    trajectory, obs, "FINISHED", scenario.instruction,
                    "all sub-tasks satisfied", resolved_runtime=rr)
                return obs
            # Work the EARLIEST unsatisfied sub-task (complete sub-tasks IN ORDER,
            # per the graph/instruction sequence — 用户要求按顺序完成).
            idx = remaining[0]
            target_step = (scenario.steps[idx]
                           if 0 <= idx < len(scenario.steps) else None)
            sub = (getattr(target_step, "low_level_instruction", "")
                   if target_step else "") or scenario.instruction
            fin_instr = (
                f"{scenario.instruction}\n"
                f"(按顺序完成子任务。当前还差第 {idx + 1} 项: {sub}"
                + (f"；缺: {reason}" if reason else "")
                + " 把这一项做完——要输入数值先点文本框再 TYPE；弹窗设好后关闭它。)")
            step_data, obs, finished = self._a11y_step(
                fin_instr, obs, current_app, history=[],
                overall_instruction=scenario.instruction,
                is_final_step=True, step=target_step,
            )
            step_data["scenario_step"] = (
                getattr(target_step, "step_number", -1) if target_step else -1)
            step_data["scenario_instruction"] = "完成任务收尾(finalize)"
            step_data["finalize_action"] = True
            if step_data.get("action") == "IMPOSSIBLE":
                trajectory.append(step_data)
                return obs
            if not step_data.get("marker_only"):
                trajectory.append(step_data)

        # Budget exhausted with sub-tasks still unsatisfied. Project rule: a
        # trajectory MUST end FINISHED (ALL sub-tasks done) or IMPOSSIBLE — never
        # a half-done "complete". Not all sub-tasks satisfied → IMPOSSIBLE.
        rr = self._resolve_runtime_on_final(scenario, obs, trajectory)
        self._append_terminal(
            trajectory, obs, "IMPOSSIBLE", scenario.instruction,
            f"Not all sub-tasks completed within budget ({reason})".strip(),
            resolved_runtime=rr)
        return obs

    def _verify_task_complete(
        self, scenario: "Scenario", obs: Any, current_app: str,
    ) -> Dict[str, Any]:
        """Checklist-gated verification (用户规则: 所有子任务都完成才算 FINISH).

        Builds a checklist from the scenario's sub-goals and asks the VLM which
        are NOT yet visibly satisfied on the live screen. Returns
        {"remaining": [sub-goal indices, in order], "reason": str}. Empty
        remaining == every sub-task done. On any failure returns all indices as
        remaining (strict — never a false-complete)."""
        steps = list(scenario.steps or [])
        all_idx = list(range(len(steps)))
        if not steps:
            return {"remaining": [], "reason": ""}
        screen_bytes = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
        if not screen_bytes:
            return {"remaining": all_idx, "reason": "no screenshot"}
        lines = []
        for i, st in enumerate(steps, 1):
            desc = (getattr(st, "low_level_instruction", "")
                    or getattr(st, "control_label", "") or f"sub-task {i}")
            lines.append(f"{i}. {desc}")
        prompt = SYS_TASK_VERIFY.format(
            overall_instruction=scenario.instruction,
            checklist="\n".join(lines),
        )
        try:
            arr = np.array(Image.open(BytesIO(screen_bytes)).convert("RGB"))
            response, *_ = self.agent.predict_mm(prompt, [arr])
            parsed = self._parse_json_object(response)
            if parsed and isinstance(parsed.get("remaining"), list):
                rem = []
                for n in parsed["remaining"]:
                    try:
                        j = int(n) - 1
                        if 0 <= j < len(steps):
                            rem.append(j)
                    except (ValueError, TypeError):
                        continue
                return {"remaining": sorted(set(rem)),
                        "reason": str(parsed.get("reason", ""))}
        except Exception as e:
            logger.warning("task verify failed: %s", e)
        return {"remaining": all_idx, "reason": "verification inconclusive"}

    def _append_terminal(
        self, trajectory: List[Dict], obs: Any, action: str,
        goal: str, reason: str, uncertain: bool = False,
        resolved_runtime: "Optional[Dict[str, str]]" = None,
    ) -> None:
        """Append an explicit FINISHED/IMPOSSIBLE terminal step whose frame is a
        freshly captured (settled) post-action screenshot. This guarantees both
        a real terminal record and that final.png shows the completed state.

        resolved_runtime: {slot: concrete_value} discovered on the final screen;
        carried on the terminal so collection_writer backfills params + the
        instruction text (D27/C组)."""
        step_id = self._global_step_id
        self._global_step_id += 1
        # Settle, then grab the true post-action frame.
        try:
            obs = self.env.step({"action_type": "WAIT", "parameters": {}}, pause=1)
        except Exception:
            pass
        screen_bytes = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
        screen_path = ""
        if screen_bytes:
            try:
                screen_path = save_image(
                    Image.open(BytesIO(screen_bytes)), self.screenshot_dir,
                    step_id, "after")
            except Exception:
                screen_path = ""
        payload = {"action_type": action, "parameters": {}}
        if action == "IMPOSSIBLE" and reason:
            payload["parameters"]["reason"] = reason
        rec = {
            "step": step_id,
            "action": action,
            "action_json": json.dumps(payload),
            "screen_before": screen_path,
            "screen_after": screen_path,
            "sub_instruction": reason,
            "thinking": reason,
            "goal": goal,
            "scenario_step": -1,
            "scenario_instruction": "任务终止(finalize)",
            "finalize_terminal": True,
        }
        if action == "IMPOSSIBLE":
            rec["impossible_reason"] = reason
        if uncertain:
            rec["completion_uncertain"] = True
        if resolved_runtime:
            rec["resolved_runtime"] = dict(resolved_runtime)
        trajectory.append(rec)

    def _resolve_runtime_on_final(
        self, scenario: "Scenario", obs: Any, trajectory: List[Dict],
    ) -> Dict[str, str]:
        """Read back concrete values for the scenario's runtime slots from the
        FINAL screen (D27/C组). Runs at task end so the value reflects what was
        actually applied (a value set across several finalize actions would be
        missed by the per-step read-back). Skips slots already resolved earlier
        in the trajectory. Returns {slot: value}."""
        # gather the scenario's runtime slots
        slots = []
        for st in (scenario.steps or []):
            if (getattr(st, "exploration_needed", False)
                    or getattr(st, "current_value", "") == "<runtime>"):
                h = getattr(st, "exploration_hint", "") or ""
                if h and h not in slots:
                    slots.append(h)
        for s in ((scenario.metadata or {}).get("runtime_slots", []) or []):
            if s and s not in slots:
                slots.append(s)
        if not slots:
            return {}
        already = set()
        for t in trajectory:
            if t.get("resolved_value") and t.get("exploration_hint"):
                already.add(t["exploration_hint"])
            for k in (t.get("resolved_runtime") or {}):
                already.add(k)
        todo = [s for s in slots if s not in already]
        if not todo:
            return {}
        screen_bytes = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
        if not screen_bytes:
            return {}
        out: Dict[str, str] = {}
        try:
            arr = np.array(Image.open(BytesIO(screen_bytes)).convert("RGB"))
        except Exception:
            return {}
        for slot in todo:
            prompt = (
                f"任务: {scenario.instruction}\n"
                f"看当前截图, 说出现在为「{slot}」**实际被选中/高亮/已生效**的那个具体值"
                "(如壁纸名、缩放比例像\"200%\"、设备名、尺寸名)。"
                "注意: 是当前真正选中/打勾/高亮的那一项, 不是默认项也不是列表里随便一项。"
                "只回答这个值本身, 不要别的字。确实看不出就回答: UNKNOWN。"
            )
            try:
                response, *_ = self.agent.predict_mm(prompt, [arr])
                val = (response or "").strip().splitlines()[0].strip().strip('"').strip()
                if val and val.upper() != "UNKNOWN" and val != "<runtime>" and len(val) <= 80:
                    out[slot] = val
                    logger.info("Runtime slot %r resolved on final screen -> %r",
                                slot, val)
            except Exception as e:
                logger.warning("final runtime read-back failed for %r: %s", slot, e)
        return out

    @staticmethod
    def _parse_json_object(response: str) -> Optional[Dict]:
        """Parse the first JSON object from an LLM response (fence-tolerant)."""
        if not response:
            return None
        text = response.strip()
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if m:
            text = m.group(1)
        else:
            m2 = re.search(r"\{.*\}", text, re.DOTALL)
            if m2:
                text = m2.group(0)
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except (json.JSONDecodeError, ValueError):
            return None

    def _visible_content_keys(self, obs: Any, app_name: str) -> set:
        """Semantic names of the elements currently on screen (for coverage).

        Used by the search-exhaustion tracker to tell whether a scroll surfaced
        anything new. Names (not coords) so the same item before/after a scroll
        counts once. Empty set on an unparseable tree (treated as 'no signal').
        """
        a11y = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        if not a11y:
            return set()
        try:
            els = filter_nodes_for_app(a11y, app_name, full_window=True)
        except Exception:
            return set()
        keys = set()
        for e in els:
            nm = (getattr(e, "name", "") or getattr(e, "text", "") or "").strip()
            if nm:
                keys.add(nm)
        return keys

    # ── Graph-guided deterministic replay (D21) ──────────────────────────

    def _scroll_to_find(self, want: str, obs: Any, app_name: str,
                        max_scrolls: int = 8):
        """Bring an off-screen graph-nav hop target into view by scrolling.

        Graph replay clicks the next edge's element located in the LIVE a11y
        tree; if that element is below the fold (e.g. 'Sound & vibration', 7th
        in the Settings home list) the viewport dump misses it and replay
        aborts to the VLM, which then oscillates up/down without committing
        (the CAP0254 / user '上下滑动循环' failure). Scroll the content area
        down — re-dumping each time — until the element appears or the page
        stops changing. Returns (element_or_None, new_obs, new_elements,
        scroll_steps); scroll_steps are nav-trajectory dicts so the replayed
        scrolls are persisted faithfully.
        """
        wl = (want or "").strip().lower()
        sw, sh = getattr(self.env, "screen_size", (1080, 1920)) or (1080, 1920)
        steps: List[Dict] = []
        elements: List = []
        prev_names = None

        def _match(els):
            for e in els:
                en = (getattr(e, "name", "") or getattr(e, "text", "") or "").strip().lower()
                if en and (en == wl or wl in en):
                    return e
            return None

        unchanged = 0
        for _i in range(max_scrolls):
            a11y = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
            elements = filter_nodes_for_app(a11y, app_name, full_window=True) if a11y else []
            found = _match(elements)
            cur_names = [(getattr(e, "name", "") or getattr(e, "text", "") or "")
                         for e in elements]
            logger.debug("scroll_to_find[%d] want=%r found=%s elems=%s",
                         _i, want, bool(found),
                         [n[:16] for n in cur_names if n][:10])
            if found is not None:
                return found, obs, elements, steps
            names = tuple(sorted(cur_names))
            # Patience (D18/D20): a single unchanged dump can be swipe-animation
            # jitter, not the real bottom. Only stop after 2 consecutive
            # unchanged viewports.
            if names == prev_names:
                unchanged += 1
                if unchanged >= 2:
                    break
            else:
                unchanged = 0
            prev_names = names
            sx, sy = ScenarioExecutor._content_scroll_point(elements, sw, sh)
            ss_before = obs.get("screenshot", b"") if isinstance(obs, dict) else b""
            # amount=1 (small step): amount=3 scrolls ~3 viewports and skips the
            # middle band entirely — e.g. it jumped Settings home straight from
            # the top (…Battery) to the bottom (Safety…Tips), hopping clean over
            # 'Sound & vibration' (item 7) so it never appeared. Step one screen
            # at a time so every item is observed.
            obs = self.env.step(
                {"action_type": "SCROLL",
                 "parameters": {"x": sx, "y": sy, "point": {"x": sx, "y": sy},
                                "direction": "down", "amount": 1}}, pause=2)
            step_id = self._global_step_id
            self._global_step_id += 1
            nav_before = ""
            try:
                if ss_before and self.screenshot_dir:
                    os.makedirs(self.screenshot_dir, exist_ok=True)
                    nav_before = os.path.join(
                        self.screenshot_dir, f"navscroll_{step_id}.png")
                    with open(nav_before, "wb") as _f:
                        _f.write(ss_before)
            except Exception:
                nav_before = ""
            steps.append({
                "step": step_id,
                "action": "SCROLL",
                "action_json": json.dumps(
                    {"action_type": "SCROLL",
                     "parameters": {"x": sx, "y": sy,
                                    "direction": "down", "amount": 1}}),
                "element_name": f"scroll to find {want}",
                "element_role": "",
                "source": "graph_replay_scroll",
                "scenario_instruction": f"导航: 滚动寻找 {want}",
                "screen_before": nav_before,
                "reverse_had_effect": True,
            })
        # one last dump after the final scroll
        a11y = obs.get("accessibility_tree", "") if isinstance(obs, dict) else ""
        elements = filter_nodes_for_app(a11y, app_name, full_window=True) if a11y else []
        return _match(elements), obs, elements, steps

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
            logger.info("Graph nav: cur=%s/%s target=%s (%d live elems)",
                        (cur or "-")[:8], conf, target_node[:8], len(elements))
            if not cur:
                break                      # off-graph → let VLM take over
            if cur == target_node:
                break                      # arrived
            try:
                path = nx.shortest_path(G, cur, target_node)
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                logger.info("Graph nav: no path %s -> %s", cur[:8], target_node[:8])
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
                # Off-screen hop target (D19-class): the wanted nav element is
                # below the fold. Scroll it into view before giving up to the
                # VLM (which oscillates without clicking — CAP0254). Persist the
                # scroll steps into the replay trajectory.
                hit, obs, elements, scroll_steps = self._scroll_to_find(
                    want, obs, app_name)
                nav.extend(scroll_steps)
                if hit is None:
                    break                  # truly not found → VLM fallback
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

    def reset_environment(self) -> bool:
        """Revert the VM to its clean snapshot so each episode starts isolated
        (D27 / E组).

        Why: episodes mutate global OS state and nothing reset between them.
        L010 turned ON the Accessibility screen magnifier (Zoom); with no reset,
        every later episode rendered zoomed-in — that is the real cause of the
        "L12+ screenshots are huge" report (pixels stayed 1920×1080, the desktop
        was magnified). Leftover dialogs / open search boxes / wrong pages from
        a prior episode also drove the L004-style flailing. Reverting to
        ``init_state`` guarantees a known clean desktop before each run.

        execute_scenario() relaunches the target app via _switch_app() right
        after this, so we only need to revert + wait here.

        Returns True if a revert happened; False if skipped (provider has no
        snapshot revert, e.g. android) or on failure (logged, non-fatal — the
        run continues rather than aborting the whole batch).
        """
        provider = getattr(self.env, "provider_name", "")
        # Docker has NO snapshot revert: a long-lived container accumulates OS
        # state across episodes until the guest VM destabilizes and dies (port
        # 5000 connection-refused). 用户选定: recreate the container per episode
        # — stop+remove the old one and boot a fresh overlay (= init_state).
        # The provider's FileLock serializes the (fast) container.run; the boot
        # wait happens outside the lock, so parallel workers still boot at once.
        if provider == "docker":
            # Recycle cadence: recreating the container every episode is the
            # cleanest but costs a ~2-4 min boot each time. docker_recycle_every
            # (default 1) lets callers recreate only every N episodes — the VM
            # was empirically stable for ~16 min before drifting, so a small N
            # (e.g. 5 ≈ 10 min) keeps it clean while amortizing the boot. Between
            # recreates, execute_scenario's _switch_app still relaunches the app.
            self._docker_episode_count = getattr(self, "_docker_episode_count", 0) + 1
            n = max(1, getattr(self, "docker_recycle_every", 1))
            if (self._docker_episode_count - 1) % n != 0:
                logger.info("reset_environment(docker): episode %d, recycle "
                            "every %d — app-relaunch only this episode",
                            self._docker_episode_count, n)
                return False
            try:
                logger.info("reset_environment(docker): recreating container "
                            "for a clean episode")
                self.env.close()           # stop + remove current container
                self.env._start_emulator()  # fresh container + controller
                return True
            except Exception as e:
                logger.warning("reset_environment(docker) failed: %s", e)
                return False
        if provider == "android":
            # Android has no snapshot revert here, and previously did NOTHING
            # between episodes — so system-level mutations LEAKED across episodes
            # (a prior task that bumped font size / display size / volume left the
            # next task starting dirty: instructions like "set volume to 50%" are
            # judged against a polluted baseline, and "display size 120%" tasks
            # inherited a changed font_scale). Restore the commonly-mutated
            # settings to defaults before each episode. Best-effort: each command
            # is independent so one failing (image-specific) doesn't abort.
            ctrl = getattr(self.env, "controller", None)
            if ctrl is None or not hasattr(ctrl, "adb_shell"):
                return False
            reset_cmds = [
                "settings put system font_scale 1.0",          # font size
                "wm density reset",                             # display size
                "cmd media_session volume --stream 3 --set 7",  # media volume → mid
                "cmd media_session volume --stream 2 --set 5",  # ring volume → mid
                "settings put system screen_brightness 128",    # brightness
                "settings put system accelerometer_rotation 0", # rotation lock off-state
            ]
            done = 0
            for c in reset_cmds:
                try:
                    ctrl.adb_shell(c); done += 1
                except Exception as e:
                    logger.debug("android reset cmd failed (%s): %s", c[:30], e)
            logger.info("reset_environment(android): reset %d/%d system settings "
                        "(font/density/volume/brightness)", done, len(reset_cmds))
            return done > 0
        if provider not in {"vmware", "virtualbox"}:
            logger.info("reset_environment: provider %r has no snapshot revert "
                        "— skipping (relying on app relaunch)", provider)
            return False
        snap = getattr(self.env, "snapshot_name", "init_state")
        try:
            logger.info("reset_environment: reverting VM to snapshot '%s' for a "
                        "clean episode", snap)
            self.env._revert_to_snapshot()
            self.env._wait_for_ready(timeout=90)
            try:
                self.env.is_environment_used = False
            except Exception:
                pass
            return True
        except Exception as e:
            logger.warning("reset_environment failed (continuing without "
                           "revert): %s", e)
            return False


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
        # D30: VLM self-reported the app is in an abnormal state (crashed/closed/
        # replaced). Trust it directly — OR it in BEFORE the WAIT guard below,
        # because the abnormal marker carries action="WAIT" and would otherwise
        # be skipped. Validated near-zero false-positive across three axes
        # (wrong_app / desktop_blank / crash_dialog); see design D30.
        if last.get("vlm_abnormal"):
            logger.warning("Crash signal: VLM self-reported abnormal app state (%s)",
                           last.get("vlm_abnormal_reason", ""))
            return True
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

        intent = (step_data.get("thinking", "")
                  or step_data.get("sub_instruction", "") or goal or "N/A")
        prompt = SYS_REVERSE_INFERENCE.format(
            action=action, element=element_desc, goal=goal or "N/A",
            intent=str(intent)[:300],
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
                    "reverse_intent_consistent": parsed.get("intent_consistent", True),
                    "reverse_step_completed": parsed.get("step_completed", False),
                    "reverse_value_expressible": parsed.get("value_expressible", True),
                    "reverse_achieved_value": str(
                        parsed.get("achieved_value", "") or "").strip(),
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

    def _build_nav_suggestion(self, sg, current_node, target_node,
                              elements=None, screen_size=None):
        """Graph navigation advice for the prompt (D28: coordinate-primary).

        From the matched current node to the step's target node, name the next
        element to click AND — by matching that name in the LIVE a11y tree —
        give its location as a 0-1000 normalized box, so the VLM (which acts by
        coordinates, not element ids) knows exactly where to click. Falls back
        to a name-only hint if the element isn't found live.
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
        # Locate "want" in the live a11y elements → give a 0-1000 box.
        loc = ""
        sw, sh = (screen_size or (1920, 1080))
        if elements:
            wl = want.strip().lower()
            for e in elements:
                en = (getattr(e, "name", "") or getattr(e, "text", "")).strip().lower()
                if en and (en == wl or wl in en):
                    cx = (e.screen_x + e.width / 2) / sw * 1000
                    cy = (e.screen_y + e.height / 2) / sh * 1000
                    loc = (f" It is located around (x={int(cx)}, y={int(cy)}) in "
                           f"0-1000 coords — click there.")
                    break
        return (f"GRAPH SUGGESTION (from the explored map): the target page is "
                f"{hops} hop(s) away. The next element to click is \"{want}\".{loc} "
                f"Find it directly on screen (e.g. the sidebar / nav list) and "
                f"click it; do NOT use the search box or wander through unrelated "
                f"pages — the map already proved \"{want}\" is the correct next "
                f"step. Only deviate if the screenshot clearly shows a better route.")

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
        # Fallback 1: extract first well-formed JSON object containing "action"
        match = re.search(
            r'\{[^{}]*"action"\s*:\s*"[A-Z_]+"[^{}]*\}', response)
        if match:
            try:
                return json.loads(match.group(0))
            except (json.JSONDecodeError, ValueError):
                pass
        # Fallback 2: scavenge fields from MALFORMED JSON. Coordinate-primary
        # models often botch the coord pair — e.g. '"x": 711, 151' (the "y" key
        # dropped, bare number) or stray brackets '"x": 711, 342]}'. Rather than
        # discard a clearly-intended action (→ WAIT loop → abort), recover it.
        am = re.search(r'"action"\s*:\s*"?([A-Za-z_]+)"?', response)
        if not am:
            return None
        out: Dict[str, Any] = {"action": am.group(1).upper()}
        tm = re.search(r'"thought"\s*:\s*"([^"]*)"', response)
        if tm:
            out["thought"] = tm.group(1)
        txt = re.search(r'"text"\s*:\s*"([^"]*)"', response)
        if txt:
            out["text"] = txt.group(1)
        dm = re.search(r'"direction"\s*:\s*"(\w+)"', response)
        if dm:
            out["direction"] = dm.group(1)
        km = re.search(r'"keys"\s*:\s*\[([^\]]*)\]', response)
        if km:
            out["keys"] = [k.strip().strip('"\'')
                           for k in km.group(1).split(",") if k.strip()]
        for fld in ("x", "y", "x1", "y1", "x2", "y2", "amount", "element_id"):
            m = re.search(r'"%s"\s*:\s*(-?\d+(?:\.\d+)?)' % fld, response)
            if m:
                v = float(m.group(1))
                out[fld] = int(v) if v == int(v) else v
        # recover a missing "y" from '"x": A, B' (bare second number)
        if "x" in out and "y" not in out:
            m = re.search(r'"x"\s*:\s*-?\d+(?:\.\d+)?\s*,\s*(-?\d+(?:\.\d+)?)',
                          response)
            if m:
                out["y"] = int(float(m.group(1)))
        if "x1" in out and "y1" not in out:
            m = re.search(r'"x1"\s*:\s*-?\d+(?:\.\d+)?\s*,\s*(-?\d+(?:\.\d+)?)',
                          response)
            if m:
                out["y1"] = int(float(m.group(1)))
        return out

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
            lines.append(
                f'Target value for this step: "{current}". If the control can '
                f'express this exact value (a matching option/percentage/field), '
                f'set it precisely. If the control CANNOT express it (e.g. the '
                f'goal is a percentage but this is a stepwise slider with named steps '
                f'and no percentage), do NOT give up — operate the control toward '
                f'the requested intent to the closest reasonable setting; the '
                f'judge will accept the closest achievable value.')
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

    def _recollect_mistake_hint(
        self, step: "Optional[ScenarioStep]", instruction: str,
    ) -> str:
        """Hint listing wrong clicks made in prior aborted attempts at THIS
        sub-goal, so the re-collected run does not repeat them (误点重采)."""
        mistakes = getattr(self, "_recollect_mistakes", None)
        if not mistakes:
            return ""
        sub = (getattr(step, "low_level_instruction", "") if step else "") \
            or instruction or ""
        relevant = [m for m in mistakes if m.get("sub_goal", "") == sub]
        if not relevant:
            return ""
        lines = ["⚠ AVOID PAST MISTAKES — in an earlier attempt at this same "
                 "sub-goal you clicked the WRONG control here:"]
        for m in relevant[-3:]:
            el = m.get("wrong_element", "") or "?"
            xy = m.get("wrong_xy", "")
            why = (m.get("what_happened", "") or "").strip()
            why = f" — it {why[:80]}" if why else ""
            lines.append(f"  • clicking \"{el}\" {xy} was WRONG{why}.")
        lines.append("Do NOT click those again — identify the CORRECT target for "
                     "the sub-goal and click it instead.")
        return "\n".join(lines)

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

        COORDINATE-PRIMARY grounding (D28): the VLM acts purely by 0-1000
        normalized coordinates read off the screenshot — there is no element_id
        path anymore (the a11y element list is no longer shown to the model; it
        is kept only for background state matching). Qwen2.5/3-VL grounds pixel
        positions well; the old "pick element_id from a list" indirection caused
        wrong/empty clicks on nameless controls (CAP001/003/004). VLM x/y are
        de-normalized to real pixels here (÷1000×screen, calibration-verified).
        chosen_element is always None now (we don't bind to an a11y element).
        """
        action = resp.get("action", "").upper()
        sw, sh = (screen_size or (1920, 1080))

        def _denorm(vx, vy):
            # VLM gives 0-1000 normalized; map to real pixels.
            return int(round(vx / 1000.0 * sw)), int(round(vy / 1000.0 * sh))

        def _xy(default=None):
            vx, vy = resp.get("x"), resp.get("y")
            if isinstance(vx, (int, float)) and isinstance(vy, (int, float)):
                return _denorm(vx, vy)
            return default

        if action in ("FINISHED", "IMPOSSIBLE"):
            return {"action_type": action, "parameters": {}}, None

        if action in ("CLICK", "LEFT_DOUBLE", "RIGHT_SINGLE"):
            button = "right" if action == "RIGHT_SINGLE" else "left"
            xy = _xy()
            if xy is None:
                logger.warning("%s has no coords — WAIT no-op", action)
                return {"action_type": "WAIT", "parameters": {},
                        "_grounding_failed": True}, None
            return {"action_type": action,
                    "parameters": {"x": xy[0], "y": xy[1], "button": button}}, None

        if action == "HOVER":
            xy = _xy()
            if xy is None:
                return {"action_type": "WAIT", "parameters": {},
                        "_grounding_failed": True}, None
            return {"action_type": "HOVER",
                    "parameters": {"x": xy[0], "y": xy[1], "dwell_ms": 700}}, None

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
            # Scroll position: prefer the VLM's x/y (the prompt tells it to hover
            # the content area first, then scroll there). Fall back to the a11y
            # content-region center if no coords were given, so we never scroll
            # the left sidebar by accident (CAP003).
            xy = _xy()
            if xy is None:
                xy = ScenarioExecutor._content_scroll_point(elements)
            x, y = xy
            # Both controllers read FLAT parameters["x"]/["y"] to position the
            # cursor/swipe before scrolling; a nested {"point"} is ignored. Emit
            # flat x/y (keep "point" for any other consumer).
            return {
                "action_type": "SCROLL",
                "parameters": {"x": x, "y": y,
                               "point": {"x": x, "y": y},
                               "direction": direction,
                               "amount": int(amount)},
            }, None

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
            # Coordinate-primary drag (sliders etc.): VLM gives start/end in
            # 0-1000 normalized. Used for volume/mic sliders (CAP004) which the
            # element_id path could never ground.
            x1, y1 = resp.get("x1"), resp.get("y1")
            x2, y2 = resp.get("x2"), resp.get("y2")
            if all(isinstance(v, (int, float)) for v in (x1, y1, x2, y2)):
                px1, py1 = _denorm(x1, y1)
                px2, py2 = _denorm(x2, y2)
                return {"action_type": "DRAG",
                        "parameters": {"x1": px1, "y1": py1,
                                       "x2": px2, "y2": py2}}, None
            logger.warning("DRAG missing coords — WAIT no-op")
            return {"action_type": "WAIT", "parameters": {},
                    "_grounding_failed": True}, None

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
        #
        # ANDROID GUARD (D29): this is a DESKTOP window-management heuristic.
        # On mobile, many perfectly valid screens (in-app Search, a single-
        # toggle page, a confirm dialog) legitimately expose <5 a11y elements,
        # so the "<5 → relaunch the app" rule mis-fires on every such screen and
        # bounces the agent back to the app home → infinite click→relaunch loop
        # (the dark-mode/search failure: agent taps Search → SearchActivity has
        # ~2 elements → self-heal relaunches Settings home → repeat). Mobile
        # apps are always fullscreen/focused; the window-loss concept does not
        # apply. Skip self-heal entirely on android.
        _is_android = "android" in type(self.env).__name__.lower()
        if len(elements) < 5 and not _is_android:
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
        # D28: the a11y element list is NO LONGER shown to the VLM (it acts by
        # coordinates read off the screenshot). `elements` is still parsed above
        # for background graph state matching + the nav-suggestion bbox lookup.
        graph_context = self._build_graph_context(graph_node_id, graph_node)

        # Graph navigation suggestion (coordinate-primary): name the next hop AND
        # give its 0-1000 box from the live a11y tree so the VLM clicks the right
        # spot. Background state-match drives which node we're on; this only
        # advises where to go next.
        try:
            target_node = (getattr(step, "graph_node_id", "")
                           or getattr(step, "node_id", ""))
            sg = self.supplement.graphs.get(app_name)
            nav_sugg = self._build_nav_suggestion(
                sg, graph_node_id, target_node,
                elements=elements, screen_size=_scr_size)
            if nav_sugg:
                graph_context = (graph_context + "\n" + nav_sugg).strip()
        except Exception as e:
            logger.debug("nav suggestion skipped: %s", e)

        # Proactive off-screen scroll hint: if the target isn't visible yet but
        # the graph knows it's off-screen, tell the agent which way to scroll
        # up-front instead of waiting for it to fail and guess.
        scroll_hint = self._offscreen_scroll_hint(step, elements, graph_node)
        # 误点重采: surface mistakes made in PRIOR aborted attempts at this same
        # sub-goal so the re-collected run avoids the wrong target.
        mistake_hint = self._recollect_mistake_hint(step, instruction)
        parts = [p for p in (mistake_hint, scroll_hint, instruction) if p]
        instruction_for_prompt = "\n".join(parts) if parts else instruction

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
            subtask_progress=getattr(self, "_subtask_progress", "") or "",
            instruction=instruction_for_prompt,
            history_block=history_block,
            graph_context=graph_context,
            value_hint=self._build_value_hint(step),
        )

        # 4. Call LLM (screenshot only; coordinate-primary, no element list)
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
        # D30: VLM self-reported the app crashed / closed / was replaced. This is
        # NOT a terminal — it feeds the existing crash-retry loop (relaunch + redo
        # the step, abort cleanly after max_crash_retries). We execute no env
        # action and return a non-collected marker carrying vlm_abnormal; the
        # retry overwrites this step_traj, so the marker never reaches the dataset.
        # action="WAIT" is intentional but _looks_like_crash checks vlm_abnormal
        # BEFORE its WAIT guard, so the signal is not swallowed.
        if action_type == "ABNORMAL":
            reason = parsed.get("reason", "") if isinstance(parsed, dict) else ""
            logger.warning("VLM self-reported ABNORMAL app state: %s", reason)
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
                "vlm_abnormal": True,
                "vlm_abnormal_reason": reason,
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

        # 7. Convert to env action using element coordinates. Pass the REAL
        # screenshot size so the 0-1000 normalized coords Qwen/Doubao return are
        # de-normalized against the true resolution (not the (1920,1080)
        # default). Coord output must land on real pixels for grounding.
        action_json, chosen_elem = self._action_from_a11y_response(
            parsed, elements, step=step, screen_size=_scr_size)

        # 8. Execute in VM (with safety net for invalid actions)
        # D28: a TYPE replaces, never appends. The model kept typing into a
        # focused number field that still held its old value → "4"+"3"="43"+...
        # ="433" (CAP001M). Select-all (ctrl+a) right before typing makes the
        # typed text overwrite whatever is there; on an empty field ctrl+a is a
        # harmless no-op. This pre-action is not recorded as its own step.
        if action_type == "TYPE":
            try:
                self.env.step({"action_type": "HOTKEY",
                               "parameters": {"keys": ["ctrl", "a"]}}, pause=1)
            except VMUnreachableError:
                raise
            except Exception as e:
                logger.debug("pre-TYPE select-all failed: %s", e)
        try:
            obs_new = self.env.step(action_json, pause=6)
        except VMUnreachableError:
            # VM died mid-episode → abort this episode immediately (don't limp
            # through dozens of slow timeouts). The collection driver recreates
            # the container and moves on.
            raise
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
        # D28 coord-primary: bind element_center to the executed pixel so the
        # downstream "lost grounding" check and the trajectory viewer (red dot)
        # still work even though we no longer pick an a11y element.
        _p = action_json.get("parameters", {}) if isinstance(action_json, dict) else {}
        if isinstance(_p.get("x"), (int, float)) and isinstance(_p.get("y"), (int, float)):
            step_data["element_center"] = {"x": int(_p["x"]), "y": int(_p["y"])}
        elif isinstance(_p.get("x1"), (int, float)) and isinstance(_p.get("y1"), (int, float)):
            step_data["element_center"] = {"x": int(_p["x1"]), "y": int(_p["y1"])}
        # Runtime backfill: if this step needed a value discovered live, record
        # what the VLM actually chose/typed so the trajectory carries the
        # resolved concrete value (not "<runtime>"). From TYPE text or the
        # clicked option's name.
        _is_runtime_step = (getattr(step, "exploration_needed", False)
                            or getattr(step, "current_value", "") == "<runtime>")
        if _is_runtime_step and action_type == "TYPE":
            # Only TYPE is captured inline: the typed text IS the value, decided
            # this instant. A CLICK is NOT trusted as the value — an early click
            # on a candidate name (e.g. "Default") may be overridden by later
            # actions that actually apply a different option (L012: clicked
            # around, ended on "Largest"). Click-set values are read back from
            # the FINAL screen by _resolve_runtime_on_final, which reflects what
            # was actually applied. Inline click-capture used to shadow that read
            # -back and record the wrong value.
            ap = action_json.get("parameters", {}) if isinstance(action_json, dict) else {}
            rv = ap.get("text", "")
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
        wrong_count = 0  # 意图闸: "有变化但走错方向" 的重试计数 (preemptive correction)
        action_sigs: List[str] = []  # action signatures for loop detection
        # Search-exhaustion tracker (general, not target-specific): accumulate
        # the content the agent has seen across scrolls. When a scroll reveals
        # nothing new, the whole scrollable area has been covered — the agent
        # tends NOT to realize this across turns and oscillates up/down forever
        # (CAP0553: scrolled the app list 20+ times hunting an app that isn't
        # installed). We feed back an explicit "you've now seen the whole list"
        # hint so the VLM can decide IMPOSSIBLE, rather than hard-coding any
        # particular target.
        seen_content: set = set()
        scroll_no_new = 0
        search_exhausted = False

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

            # Search-exhaustion tracking: after a SCROLL, measure how much NEW
            # content it revealed. Once two scrolls in a row surface nothing new,
            # the whole scrollable area has been covered — tell the VLM so it can
            # conclude IMPOSSIBLE instead of oscillating. General, target-free:
            # we never look for a specific item, only whether the view is still
            # producing unseen content.
            if act == "SCROLL":
                cur = self._visible_content_keys(obs, current_app)
                new = cur - seen_content
                seen_content |= cur
                if cur and not new:
                    scroll_no_new += 1
                else:
                    scroll_no_new = 0
                # Inject the "you've seen everything" note ONCE on transition;
                # clean_instruction persists across turns so a single prepend
                # carries forward (no stacking).
                if scroll_no_new >= 2 and not search_exhausted:
                    search_exhausted = True
                    logger.info("Search exhausted: scrolled the whole view "
                                "(%d items seen, no new content) — prompting "
                                "the agent to decide/IMPOSSIBLE", len(seen_content))
                    clean_instruction = (
                        "NOTE: you have now scrolled through the ENTIRE list/page "
                        "and no new items are appearing — you have seen everything "
                        "here. If the target is not among what you have seen, it is "
                        "NOT present: respond IMPOSSIBLE. Do NOT scroll again.\n"
                        + clean_instruction)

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
                            # Adaptive value repair: the step's requested value
                            # was inexpressible on this control and reverse
                            # accepted the closest achieved value. Record the
                            # achieved value (backfilled into the instruction by
                            # _resolve_runtime_on_final via resolved_value) and
                            # flag value_relaxed so QC can see it was not exact.
                            av = rev.get("reverse_achieved_value", "")
                            if rev.get("reverse_value_expressible") is False and av:
                                step_data["value_relaxed"] = True
                                step_data["resolved_value"] = av
                                step_data["exploration_hint"] = (
                                    getattr(step, "exploration_hint", "")
                                    or getattr(step, "control_label", ""))
                                logger.info("Value relaxed: requested value not "
                                            "expressible on control — accepted "
                                            "closest achieved '%s'", av[:40])
                            logger.info("Step goal achieved, moving to next step")
                            break
                        # 误点重采 (用户): a wrong click contaminates the run.
                        # While re-collect budget remains, record the mistake and
                        # ABORT the whole attempt so execute_scenario re-runs the
                        # episode clean with this misclick fed into the prompt.
                        if (rev.get("reverse_intent_consistent") is False
                                and getattr(self, "_recollect_enabled", False)
                                and getattr(self, "_recollect_attempt", 0)
                                    < self._MAX_RECOLLECT):
                            xy = ""
                            try:
                                aj = json.loads(step_data.get("action_json", "{}"))
                                p = aj.get("parameters", {})
                                if "x" in p and "y" in p:
                                    xy = f"(x≈{int(p['x'])}, y≈{int(p['y'])})"
                            except Exception:
                                xy = ""
                            self._recollect_mistakes.append({
                                "sub_goal": (getattr(step, "low_level_instruction", "")
                                             or instruction),
                                "wrong_element": step_data.get("element_name", ""),
                                "wrong_xy": xy,
                                "what_happened": rev.get("reverse_analysis", "")
                                or rev.get("reverse_sub_instruction", ""),
                            })
                            logger.warning("Wrong click detected (clicked '%s' %s) "
                                           "— discarding attempt, will re-collect",
                                           step_data.get("element_name", "?"), xy)
                            self._needs_recollect = True
                            step_data["wrong_click_aborted"] = True
                            return trajectory, obs, False
                        # 意图闸 (preemptive correction, fallback after re-collect
                        # budget): 动作改变了屏幕, 但 reverse 判"走错方向"——当场拦下、
                        # 追加纠正提示重试 (有界, 防过度重试), 重试上限内不接受这一步。
                        if rev.get("reverse_intent_consistent") is False:
                            wrong_count += 1
                            if wrong_count <= 2:
                                logger.info("Intent gate: action changed screen but "
                                            "went the WRONG way (%d/2), retrying with "
                                            "corrective hint", wrong_count)
                                step_data["intent_retry"] = wrong_count
                                clean_instruction = (
                                    "The previous action changed the screen but did "
                                    "the WRONG thing (it did not progress toward the "
                                    "goal — likely the wrong element/control). Pick a "
                                    "DIFFERENT element or approach to accomplish: "
                                    + clean_instruction)
                                continue
                            logger.info("Intent gate: %d wrong-way retries exhausted, "
                                        "accepting step as-is", wrong_count)
                        else:
                            wrong_count = 0  # reset when a step goes the right way

        # C组(D27): runtime-slot values set by CLICK are resolved from the FINAL
        # screen in _finalize_task (_resolve_runtime_on_final), which reflects
        # what was actually applied. A mid-step read-back here would capture too
        # early (before later actions change the value) and then shadow the final
        # one — that caused L012 to record "Default" while "Largest" was applied.
        # So no mid-step read-back; TYPE values are already captured inline above.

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
        from ..graph.traversal import (startup_reset_app, launch_app,
                                        _maximize_app_window, _focus_app_window)
        # Diagnostic-only (logs the active window's wm class). Optional: older
        # traversal.py builds (e.g. some deployed servers) predate it, so degrade
        # to a placeholder rather than fail the whole import/episode.
        try:
            from ..graph.traversal import _active_window_wm_class
        except ImportError:
            def _active_window_wm_class(_env):
                return "?"
        from ..graph.app_filter import filter_nodes_for_app, check_app_focused
        import time as _t
        logger.info("Switching to app: %s", app_name)
        self.agent.reset()
        self._switch_failed = False
        is_android = "android" in type(self.env).__name__.lower()

        def _ready(o):
            """Both conditions: target has real elements AND is the FOREGROUND
            window. The element check alone passed wrong-app episodes (GIMP's
            background subtree had 59 elements while Calc stayed raised); the
            focus check closes that hole. Android verifies foreground activity
            inside focus_app_window already, so element count suffices there."""
            a = o.get("accessibility_tree", "") if isinstance(o, dict) else ""
            n = len(filter_nodes_for_app(a, app_name, full_window=True)) if a else 0
            foc = True if is_android else check_app_focused(a, app_name)
            return n, foc

        obs = None
        for attempt in range(1, 4):
            try:
                startup_reset_app(self.env, app_name)
            except Exception as e:
                logger.warning("startup_reset_app failed for %s (attempt %d): %s",
                               app_name, attempt, e)
            obs = self.env.step({"action_type": "WAIT", "parameters": {}}, pause=3)
            n, foc = _ready(obs)
            if n >= 5 and foc:
                logger.info("App %s ready & foreground: %d elements (attempt %d)",
                            app_name, n, attempt)
                return obs
            if n >= 5 and not foc:
                # Launched but NOT raised — a stale window (Calc/VLC) is on top.
                # Bring the target to the front and re-verify before giving up.
                logger.warning("App %s launched but NOT foreground (%d elems, "
                               "active=%s) — raising to front",
                               app_name, n, _active_window_wm_class(self.env))
                try:
                    _focus_app_window(self.env, app_name)
                    _maximize_app_window(self.env, app_name)
                except Exception as e:
                    logger.warning("Raise %s failed: %s", app_name, e)
                obs = self.env.step({"action_type": "WAIT", "parameters": {}}, pause=2)
                n, foc = _ready(obs)
                if n >= 5 and foc:
                    logger.info("App %s raised to foreground: %d elements (attempt %d)",
                                app_name, n, attempt)
                    return obs
            logger.warning("App %s NOT ready/foreground after attempt %d "
                           "(elems=%d, focused=%s) — relaunching",
                           app_name, attempt, n, foc)
            try:
                launch_app(self.env, app_name)
                _t.sleep(3)
                _maximize_app_window(self.env, app_name)
            except Exception as e:
                logger.warning("Relaunch %s failed: %s", app_name, e)
        # Never reached the target as foreground → do NOT collect on whatever
        # wrong window is up. Flag the episode so the executor closes it as
        # IMPOSSIBLE instead of polluting the dataset with wrong-app steps.
        logger.error("App %s never reached foreground after 3 attempts — "
                     "marking episode IMPOSSIBLE (active=%s)",
                     app_name, _active_window_wm_class(self.env))
        self._switch_failed = True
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
