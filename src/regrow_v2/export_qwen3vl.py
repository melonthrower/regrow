"""Export completed regrow_v2 trajectories into graph-free Qwen3-VL SFT JSONL."""
import json
import re
from pathlib import Path

from PIL import Image

from regrow.runtime.qwen_actions import argument_schema

from .adapter import AndroidAdapter
from .collect import has_privileged_think_leak
from .prompts import android_swipe_points, validate_platform_action


def _system_prompt(platform: str, coord_mode: str) -> str:
    tool = "mobile_use" if platform == "android" else "computer_use"
    device = "Android device" if platform == "android" else "Linux desktop"
    coords = "screenshot pixels" if coord_mode == "pixel" else "0–999 normalized coordinates"
    return (f"Complete the user's instruction on the {device}. Use {coords}. "
            f"Write an Action: line, then one <tool_call> per executed {tool} operation. "
            "If the instruction asks a question, respond with action answer once verified on screen. "
            "For other instructions, terminate with status success when the goal is visibly complete. "
            f"Tool arguments: {json.dumps(argument_schema(platform, outcomes=True))}")


def _norm_point(point: list, width: int, height: int, coord_mode: str) -> list[int]:
    if (not isinstance(point, list) or len(point) != 2 or any(type(n) is not int for n in point)
            or not 0 <= point[0] < width or not 0 <= point[1] < height):
        raise ValueError("Invalid screenshot coordinate")
    if coord_mode == "pixel":
        return point
    return [min(998, round(n * 999 / size)) for n, size in zip(point, (width, height))]


def _is_ineffective_step(step: dict) -> bool:
    return step.get("status") not in ("done", "failed") and step.get("effective") is False


def _action_calls(action: dict, platform: str, size: tuple[int, int], coord_mode: str) -> list[dict]:
    """Translate the primitives issued by the v2 adapters in their original order."""
    kind = action["action"]
    mobile = platform == "android"
    if mobile and kind == "open":
        return [{"action": "open", "text": action["text"]}]
    click = "click" if mobile else "left_click"
    point = action.get("coordinate", [])
    if point:
        point = _norm_point(point, *size, coord_mode)
    if kind in ("left_click", "right_click", "double_click", "mouse_move", "left_click_drag"):
        if not point:
            raise ValueError("Missing pointer position")
        if not mobile:
            return [{"action": kind, "coordinate": point}]
        if kind == "right_click":
            return [{"action": "long_press", "coordinate": point, "time": 0.6}]
        if kind in ("left_click", "double_click"):
            return [{"action": click, "coordinate": point}] * (2 if kind == "double_click" else 1)
    elif kind in ("scroll", "hscroll"):
        pixels = action["pixels"]
        if type(pixels) is not int or not pixels:
            raise ValueError("Invalid scroll distance")
        if mobile:
            x1, y1, x2, y2 = android_swipe_points(action, size)
            return [{"action": "swipe", "coordinate": [x1, y1], "coordinate2": [x2, y2]}]
        # DesktopAdapter.execute sends this many wheel ticks to pyautogui.
        ticks = (1 if pixels > 0 else -1) * max(1, min(8, round(abs(pixels) / 100)))
        move = [{"action": "mouse_move", "coordinate": point}] if point else []
        return [*move, {"action": kind, "pixels": ticks}]
    elif kind == "type":
        if not isinstance(action["text"], str) or not action["text"]:
            raise ValueError("Missing typed text")
        focus = [{"action": click, "coordinate": point}] if point else []
        return [*focus, {"action": kind, "text": action["text"]}]
    elif kind == "key":
        keys = action["keys"]
        if (not isinstance(keys, list) or not keys
                or not all(isinstance(k, str) and k.strip() for k in keys)):
            raise ValueError("Invalid key action")
        if not mobile:
            return [{"action": kind, "keys": [k.strip().lower() for k in keys]}]
        if len(keys) == 1:
            key = keys[0].strip().upper().removeprefix("KEYCODE_")
            key = AndroidAdapter._KEY_ALIASES.get(key, key)
            button = {"BACK": "Back", "HOME": "Home", "ENTER": "Enter", "APP_SWITCH": "Menu"}.get(key)
            if button:
                return [{"action": "system_button", "button": button}]
            return [{"action": kind, "text": key}]
    elif kind == "wait":
        return [{"action": kind, "time": 1.2}]
    raise ValueError(f"No exact {platform} tool action for {action!r}")


_POINTER_VERBS = {
    "click": "Tap", "left_click": "Click", "right_click": "Right-click", "middle_click": "Middle-click",
    "double_click": "Double-click", "triple_click": "Triple-click", "long_press": "Long-press",
    "mouse_move": "Move to", "left_click_drag": "Drag to",
}


def _action_description(call: dict, target: str) -> str:
    kind = call["action"]
    if kind in _POINTER_VERBS:
        verb = _POINTER_VERBS[kind]
        if target:
            label = re.sub(r"^(?:click|tap|(?:right-|middle-|double-|triple-)click|long-press|move to|drag to)\s+",
                           "", target, flags=re.I)
            return f"{verb} {label}"
        if "coordinate" in call:
            x, y = call["coordinate"]
            return f"{verb} ({x}, {y})"
        return f"{verb} at the current pointer position"
    if kind == "swipe":
        x, y = call["coordinate"]
        end_x, end_y = call["coordinate2"]
        dx, dy = end_x - x, end_y - y
        if not (dx or dy):
            return f"Swipe at ({x}, {y})"
        direction = ("right" if dx > 0 else "left") if abs(dx) > abs(dy) else ("down" if dy > 0 else "up")
        return f"Swipe {direction}"
    if kind in {"scroll", "hscroll"}:
        positive, negative = ("up", "down") if kind == "scroll" else ("right", "left")
        return f"Scroll {positive if call['pixels'] > 0 else negative}" if call["pixels"] else "Scroll in place"
    if kind == "type":
        return "Type " + json.dumps(call["text"], ensure_ascii=False)
    if kind == "key":
        return "Press " + ("+".join(call["keys"]) if "keys" in call else call["text"])
    if kind == "wait":
        return "Wait"
    verb, field = {"open": ("Open", "text"), "system_button": ("Press", "button"),
                   "answer": ("Answer", "text"), "terminate": ("Terminate with", "status")}[kind]
    return f"{verb} {' '.join(call[field].split())}"


def _assistant_text(calls: list[dict], think: str | None, tool: str, target: str = "") -> str:
    target = " ".join(target.split()) if isinstance(target, str) else ""
    if not target.isascii() or has_privileged_think_leak(target) or any(char in target for char in "<>"):
        target = ""
    parts = ["Action: " + ", then ".join(_action_description(call, target) for call in calls)]
    if think:
        parts.insert(0, f"<think>\n{think}\n</think>")
    for arguments in calls:
        payload = json.dumps({"name": tool, "arguments": arguments}, ensure_ascii=False)
        parts.append(f"<tool_call>\n{payload}\n</tool_call>")
    return "\n".join(parts)


def _discover_trajectories(inputs: list[Path]) -> list[Path]:
    found: list[Path] = []
    for raw in inputs:
        path = Path(raw)
        if path.is_file() and path.name == "trajectory.json":
            found.append(path)
        elif path.is_dir():
            found.extend(sorted(path.rglob("trajectory.json")))
    return list(dict.fromkeys(found))


def _without_noops(steps: list[dict]) -> list[dict]:
    return [step for step in steps if not _is_ineffective_step(step)]


def _qwen_action_calls(action: dict, platform: str, size: tuple[int, int], coord_mode: str) -> list[dict]:
    validate_platform_action(action, platform)
    return [{key: _norm_point(value, *size, coord_mode) if key in ("coordinate", "coordinate2") else value
             for key, value in action.items()}]


def _admit_trajectory(path: Path, allow_unverified: bool, coord_mode: str, *,
                      with_think: bool = False, drop_noop_steps: bool = True) -> dict | None:
    """Check the complete manifest and decode its evidence before any pruning."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("status") != "done":
            return None
        if not allow_unverified and (data.get("verification") or {}).get("verified") is not True:
            return None
        platform = data["platform"]
        if platform not in ("android", "desktop") or not isinstance(data["task"]["instruction"], str):
            return None
        action_format = data.get("action_format")
        if action_format not in (None, "qwen3vl"):
            return None
        convert_action = _qwen_action_calls if action_format == "qwen3vl" else _action_calls
        steps = data["steps"]
        if not isinstance(steps, list) or not steps or steps[-1].get("status") != "done":
            return None
        sizes = {}
        for index, step in enumerate(steps):
            for field in ("before", "after", "frame_before", "frame_after"):
                if field in step:
                    frame = (path.parent / step[field]).resolve()
                    if frame not in sizes:
                        with Image.open(frame) as img:
                            img.load()
                            sizes[frame] = img.size
                    step[field] = str(frame)
            before = step.get("before") or step["frame_before"]
            if index == len(steps) - 1:
                if "action" in step or "receipt" in step:
                    return None
                answer = step.get("answer")
                if isinstance(answer, str) and answer.strip():
                    calls = [{"action": "answer", "text": answer.strip()}]
                else:
                    calls = [{"action": "terminate", "status": "success"}]
            else:
                if step.get("status") not in (None, "continue"):
                    return None
                code = step["receipt"]["exit_code"]
                if type(code) is not int or code != 0:
                    return None
                mode = "pixel" if platform == "android" else coord_mode
                calls = convert_action(step["action"], platform, sizes[Path(before)], mode)
            step["calls"] = calls
        if with_think:
            kept = _without_noops(steps) if drop_noop_steps else steps
            for step in kept:
                think = step.get("think")
                if not isinstance(think, str) or not think.strip() or has_privileged_think_leak(think):
                    return None
        return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError, Image.DecompressionBombError):
        return None


def convert_trajectory(traj_path: Path, *, coord_mode: str = "norm1000",
                       sample_format: str = "multiturn", with_think: bool = False,
                       drop_noop_steps: bool = True, max_history_images: int = 3,
                       allow_unverified: bool = False) -> tuple[list[dict], int]:
    data = _admit_trajectory(Path(traj_path), allow_unverified, coord_mode,
                             with_think=with_think, drop_noop_steps=drop_noop_steps)
    if data is None:
        return [], 0
    steps = data["steps"]
    kept = _without_noops(steps) if drop_noop_steps else steps
    samples = _convert_steps(
        traj_path, data, kept, coord_mode=coord_mode, sample_format=sample_format,
        with_think=with_think, max_history_images=max_history_images,
    )
    return samples, len(steps) - len(kept)


def _convert_steps(traj_path: Path, data: dict, steps: list[dict], *, coord_mode: str,
                   sample_format: str, with_think: bool, max_history_images: int) -> list[dict]:
    instruction = data["task"]["instruction"]
    task_id = data["task"].get("id", "")
    platform = data["platform"]
    if platform == "android":
        coord_mode = "pixel"
    system = _system_prompt(platform, coord_mode)
    tool = "mobile_use" if platform == "android" else "computer_use"
    turns = [(step.get("before") or step["frame_before"],
              _assistant_text(step["calls"], step["think"].strip() if with_think else None, tool, step.get("target", "")))
             for step in steps]

    if sample_format == "step":
        samples: list[dict] = []
        keep_imgs = max(1, max_history_images) if max_history_images > 0 else len(turns)
        for idx in range(len(turns)):
            messages: list[dict] = [{"role": "system", "content": system}]
            images: list[str] = []
            img_start = max(0, idx - keep_imgs + 1)
            for j in range(idx + 1):
                img_path, assistant = turns[j]
                user_content: list[dict] = []
                if j == 0:
                    user_content.append({"type": "text", "text": f"Instruction: {instruction}"})
                if j >= img_start:
                    user_content.append({"type": "image", "image": img_path})
                    images.append(img_path)
                elif not user_content:
                    user_content.append({"type": "text", "text": "(earlier screenshot omitted)"})
                messages.append({"role": "user", "content": user_content})
                messages.append({"role": "assistant", "content": assistant})
            samples.append({
                "messages": messages,
                "images": images,
                "meta": {"task_id": task_id, "step": idx + 1, "coord_mode": coord_mode,
                         "with_think": with_think, "source": str(Path(traj_path).resolve())},
            })
        return samples

    messages = [{"role": "system", "content": system}]
    images = []
    for idx, (img_path, assistant) in enumerate(turns):
        user_content = [{"type": "image", "image": img_path}]
        if idx == 0:
            user_content.insert(0, {"type": "text", "text": f"Instruction: {instruction}"})
        messages.append({"role": "user", "content": user_content})
        messages.append({"role": "assistant", "content": assistant})
        images.append(img_path)
    return [{
        "messages": messages,
        "images": images,
        "meta": {"task_id": task_id, "steps": len(turns), "coord_mode": coord_mode,
                 "with_think": with_think, "source": str(Path(traj_path).resolve())},
    }]


def export_qwen3vl(inputs: list[Path], output_path: Path, *, coord_mode: str = "norm1000",
                   sample_format: str = "multiturn", with_think: bool = False,
                   drop_noop_steps: bool = True, max_history_images: int = 3,
                   allow_unverified: bool = False) -> dict:
    paths = _discover_trajectories(inputs)
    output_path = Path(output_path)
    if any(output_path.resolve() == path.resolve() or
           (output_path.exists() and output_path.samefile(path)) for path in paths):
        raise ValueError("Output would overwrite an input trajectory.json")
    records: list[dict] = []
    exported_trajs = skipped_trajs = pruned_steps = 0
    for path in paths:
        data = _admit_trajectory(path, allow_unverified, coord_mode,
                                 with_think=with_think, drop_noop_steps=drop_noop_steps)
        if data is None:
            skipped_trajs += 1
            continue
        steps = data.get("steps", [])
        if drop_noop_steps:
            kept = _without_noops(steps)
            pruned_steps += len(steps) - len(kept)
            steps = kept
        samples = _convert_steps(
            path, data, steps, coord_mode=coord_mode, sample_format=sample_format,
            with_think=with_think, max_history_images=max_history_images,
        )
        if samples:
            exported_trajs += 1
            records.extend(samples)
    if records:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"trajectories_found": len(paths), "trajectories_exported": exported_trajs,
            "trajectories_skipped": skipped_trajs, "noop_steps_pruned": pruned_steps,
            "samples_written": len(records), "output": str(output_path)}
