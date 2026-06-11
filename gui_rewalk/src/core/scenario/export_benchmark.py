"""
Export executed scenario trajectories to mobilebenchmark-compatible format.

Converts real VM execution results (screenshots + actions) into:
  result_data/
    annotations/{episode_id}.json
    screenshots/data_{episode_id}/{episode_id}_{step}.png
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from typing import Dict, List, Optional

logger = logging.getLogger("desktopenv.scenario.export")

_DEVICE_INFO = {
    "product": "Ubuntu 22.04 VM",
    "release_version": "22.04",
    "sdk_version": "VMware",
}


def _convert_action(traj_step: Dict) -> List[Dict]:
    """Convert an executor trajectory step to benchmark action format."""
    action = traj_step.get("action", "").upper()
    action_json_str = traj_step.get("action_json", "{}")
    try:
        action_json = json.loads(action_json_str)
    except (json.JSONDecodeError, TypeError):
        action_json = {}

    params = action_json.get("parameters", {})
    bbox = traj_step.get("element_bbox")

    if action == "FINISHED":
        return [{"action_type": "complete"}]

    if action == "STEP_DONE":
        return [{"action_type": "step_done"}]

    if action == "IMPOSSIBLE":
        reason = params.get("reason") or traj_step.get("impossible_reason", "")
        out = {"action_type": "impossible"}
        if reason:
            out["reason"] = reason
        return [out]

    if action in ("CLICK", "LEFT_DOUBLE", "RIGHT_SINGLE"):
        if bbox:
            loc = [bbox["x"], bbox["y"],
                   bbox["x"] + bbox["w"], bbox["y"] + bbox["h"]]
        elif "x" in params and "y" in params:
            x, y = params["x"], params["y"]
            loc = [x - 20, y - 20, x + 20, y + 20]
        else:
            loc = [0, 0, 0, 0]
        return [{"action_type": "Click", "location": loc}]

    if action == "TYPE":
        text = params.get("text", "")
        return [{"action_type": "type", "text": text}]

    if action == "SCROLL":
        point = params.get("point", {})
        x = point.get("x", 500)
        y = point.get("y", 500)
        direction = params.get("direction", "down")
        amount = params.get("amount", 3)
        dy = amount * 80
        if direction == "down":
            return [{"action_type": "scroll",
                     "coordinate": [x, y, x, y - dy]}]
        elif direction == "up":
            return [{"action_type": "scroll",
                     "coordinate": [x, y, x, y + dy]}]
        elif direction == "left":
            return [{"action_type": "scroll",
                     "coordinate": [x, y, x + dy, y]}]
        else:
            return [{"action_type": "scroll",
                     "coordinate": [x, y, x - dy, y]}]

    if action == "DRAG":
        x1 = params.get("x1", 0)
        y1 = params.get("y1", 0)
        x2 = params.get("x2", 0)
        y2 = params.get("y2", 0)
        return [{"action_type": "scroll", "coordinate": [x1, y1, x2, y2]}]

    if action == "HOTKEY":
        keys = params.get("keys", [])
        return [{"action_type": "key", "keys": keys}]

    if action == "WAIT":
        return [{"action_type": "wait"}]

    # navigate_back
    if action == "NAVIGATE_BACK":
        return [{"action_type": "navigate_back"}]

    return [{"action_type": action.lower()}]


def _copy_screenshot(src_path: str, dst_path: str) -> bool:
    """Copy a screenshot file, return True if successful."""
    if not src_path or not os.path.exists(src_path):
        return False
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    shutil.copy2(src_path, dst_path)
    return True


def _build_step_instruction(traj_step: Dict) -> str:
    """Build a human-readable step instruction from trajectory data."""
    # Prefer reverse inference result (semantic description of what happened)
    reverse = traj_step.get("reverse_sub_instruction", "")
    if reverse and len(reverse) > 10:
        return reverse

    thought = traj_step.get("sub_instruction", "")
    action = traj_step.get("action", "")
    elem_name = traj_step.get("element_name", "")

    if thought and thought != action:
        return thought

    if action == "FINISHED":
        return "Task completed"
    if action == "STEP_DONE":
        thought = traj_step.get("sub_instruction", "")
        return thought or "Current sub-goal already satisfied"
    if action == "IMPOSSIBLE":
        reason = traj_step.get("impossible_reason", "")
        return f"Task impossible: {reason}" if reason else "Task impossible"
    if action == "CLICK" and elem_name:
        return f"Click '{elem_name}'"
    if action == "TYPE":
        try:
            aj = json.loads(traj_step.get("action_json", "{}"))
            text = aj.get("parameters", {}).get("text", "")
            return f"Type '{text}'" if text else "Type text"
        except Exception:
            return "Type text"
    if action == "SCROLL":
        return f"Scroll {'on ' + elem_name if elem_name else 'the page'}"

    return f"{action} {elem_name}".strip() or action


def export_from_trajectories(
    exec_results: List[Dict],
    output_dir: str,
    screen_w: int = 1920,
    screen_h: int = 1080,
) -> None:
    """Export VM execution results to mobilebenchmark format.

    Args:
        exec_results: list of dicts from ScenarioExecutor.execute_all()
        output_dir: root output directory (e.g. "result_data")
    """
    ann_dir = os.path.join(output_dir, "annotations")
    ss_dir = os.path.join(output_dir, "screenshots")
    output_name = os.path.basename(os.path.normpath(output_dir)) or "result_data"
    os.makedirs(ann_dir, exist_ok=True)

    for result in exec_results:
        scenario_id = result.get("scenario_id", "UNKNOWN")
        eid = scenario_id.replace("TASK-", "")
        trajectory = result.get("trajectory", [])

        if not trajectory:
            logger.warning("Scenario %s has empty trajectory, skipping", scenario_id)
            continue

        data_dir = os.path.join(ss_dir, f"data_{eid}")
        os.makedirs(data_dir, exist_ok=True)

        # Filter out non-action entries and failed steps
        action_steps = [t for t in trajectory
                        if t.get("type") != "condition_evaluation"
                        and t.get("action") != "WAIT"
                        and t.get("action") != "STEP_DONE"
                        and not t.get("no_effect")]  # remove no-effect steps

        steps_out = []
        for i, traj_step in enumerate(action_steps):
            # Copy screenshot
            ss_src = traj_step.get("screen_before", "")
            ss_name = f"{eid}_{i}.png"
            ss_dst = os.path.join(data_dir, ss_name)
            _copy_screenshot(ss_src, ss_dst)
            ss_rel = f"./{output_name}/screenshots/data_{eid}/{ss_name}"

            # Build step
            step_instruction = _build_step_instruction(traj_step)
            actions = _convert_action(traj_step)

            steps_out.append({
                "screenshot": ss_rel,
                "step_instruction": step_instruction,
                "thinking": traj_step.get("thinking", ""),
                "actions": actions,
                "step_instruction_cn": "",
            })

        # Ensure a "complete" step at the end, except when the trajectory
        # intentionally ended with an impossible action.
        terminal_action = steps_out[-1]["actions"][0].get("action_type") if steps_out else ""
        if steps_out and terminal_action not in ("complete", "impossible"):
            last_ss = steps_out[-1]["screenshot"] if steps_out else ""
            steps_out.append({
                "screenshot": last_ss,
                "step_instruction": "Task completed",
                "thinking": "",
                "actions": [{"action_type": "complete"}],
                "step_instruction_cn": "",
            })

        # Build atomic_instructions from scenario atomic_instructions
        atomic_map = {}
        ai_list = result.get("atomic_instructions", [])
        for ai in ai_list:
            inst = ai.get("instruction", "")
            node_id = ai.get("node_id", "")
            # Find which action_steps belong to this atomic instruction
            indices = [j for j, t in enumerate(action_steps)
                       if t.get("node_id") == node_id]
            if indices:
                atomic_map[inst] = [indices]

        # Build seq
        task_structure = result.get("task_structure", "sequential")
        all_indices = list(range(len(steps_out)))

        if task_structure == "conditional":
            # Split based on scenario_step grouping
            # Decision step = first, then look at branch prefixes
            seq = _build_conditional_seqs(action_steps, steps_out)
        else:
            seq = {"seq_0": all_indices}

        # Category
        if task_structure == "conditional":
            category = "selection"
        elif len(steps_out) <= 3:
            category = "single"
        else:
            category = "chain"

        annotation = {
            "episode_id": eid,
            "w": screen_w,
            "h": screen_h,
            "device_info": _DEVICE_INFO,
            "instruction": result.get("instruction", ""),
            "category": category,
            "APP": result.get("apps_involved", []),
            "steps": steps_out,
            "atomic_instructions": atomic_map,
            "seq": seq,
            "instruction_cn": "",
        }

        if category == "selection" and "seq_1" in seq:
            if len(seq.get("seq_0", [])) > 1 and len(seq.get("seq_1", [])) > 1:
                annotation["seq_step"] = [seq["seq_0"][1], seq["seq_1"][1]]

        out_path = os.path.join(ann_dir, f"{eid}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(annotation, f, indent=4, ensure_ascii=False)

    logger.info("Exported %d trajectories to %s", len(exec_results), output_dir)


def _build_conditional_seqs(
    action_steps: List[Dict],
    steps_out: List[Dict],
) -> Dict:
    """Build seq_0 / seq_1 for conditional tasks based on branch tags.

    The executor tags each trajectory step with "branch": "seq_0" or "seq_1".
    Steps without a branch tag (e.g. shared pre-decision navigation) are
    included in both sequences.
    """
    seq_0 = []
    seq_1 = []
    shared = []  # steps with no branch tag (pre-decision, condition eval)

    for i, traj_step in enumerate(action_steps):
        branch = traj_step.get("branch", "")
        if branch == "seq_0":
            seq_0.append(i)
        elif branch == "seq_1":
            seq_1.append(i)
        else:
            shared.append(i)

    # If no branch tags found, fall back to instruction-prefix parsing
    if not seq_0 and not seq_1:
        first_prefix = None
        for i, traj_step in enumerate(action_steps):
            instr = traj_step.get("scenario_instruction", "")
            if instr.startswith("[If "):
                prefix = instr.split("]")[0] + "]"
                if first_prefix is None:
                    first_prefix = prefix
                if prefix == first_prefix:
                    seq_0.append(i)
                else:
                    seq_1.append(i)
            else:
                shared.append(i)

    result = {"seq_0": shared + seq_0}
    if seq_1:
        result["seq_1"] = shared + seq_1

    if not result.get("seq_0"):
        result["seq_0"] = list(range(len(steps_out)))

    return result
