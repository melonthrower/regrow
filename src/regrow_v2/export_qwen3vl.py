"""Export completed regrow_v2 trajectories into graph-free Qwen3-VL SFT JSONL."""
import json
import re
from pathlib import Path

from PIL import Image, ImageChops

from regrow.runtime.qwen_actions import argument_schema

from .adapter import AndroidAdapter
from .prompts import android_swipe_points


def _system_prompt(platform: str, coord_mode: str) -> str:
    tool = "mobile_use" if platform == "android" else "computer_use"
    device = "Android device" if platform == "android" else "Linux desktop"
    coords = "screenshot pixels" if coord_mode == "pixel" else "OSWorld's 0–999 relative coordinates"
    return (f"Complete the user's instruction on the {device}. Use {coords}. "
            f"Write an Action: line, then one <tool_call> per executed {tool} operation. "
            "When the goal is visibly complete, terminate with status success. "
            f"Tool arguments: {json.dumps(argument_schema(platform, outcomes=True))}")


_ID_LEAK_RE = re.compile(r"\b(?:r|c|f|sg|g)\d{1,4}\b")
_PRIVILEGED_PATTERNS = (
    re.compile(r"对比图\s*1\s*与图\s*2[^，。；]*[，。；]?"),
    re.compile(r"对比(?:两图|前后(?:画面|截图))[^，。；]*[，。；]?"),
    re.compile(r"(?:当前|该|上一步)?(?:子目标|检查点)[^，。；]*[，。；]?"),
    _ID_LEAK_RE,
    re.compile(r"local_changed\s*=\s*\w+"),
)


def _norm_point(point: list, width: int, height: int, coord_mode: str) -> list[int]:
    if (not isinstance(point, list) or len(point) != 2 or any(type(n) is not int for n in point)
            or not 0 <= point[0] < width or not 0 <= point[1] < height):
        raise ValueError("Invalid screenshot coordinate")
    if coord_mode == "pixel":
        return point
    return [min(998, round(n * 999 / size)) for n, size in zip(point, (width, height))]


def _is_noop_step(step: dict) -> bool:
    if step.get("status") in ("done", "failed"):
        return False
    action = step.get("action") or {}
    if action.get("action") in ("wait", "none", None):
        return False
    effect = step.get("effect")
    if not isinstance(effect, dict):
        return False
    local_changed = effect.get("local_changed")
    screen_pct = effect.get("screen_change_pct")
    if not isinstance(screen_pct, (int, float)):
        return False
    if local_changed is False:
        return screen_pct < 0.0005
    return local_changed is None and screen_pct == 0.0


def _frames_visually_equal(path_a: Path, path_b: Path, *, threshold: float = 0.003,
                           top_crop: int = 32) -> bool:
    try:
        with Image.open(path_a) as a, Image.open(path_b) as b:
            if a.size != b.size:
                return False
            diff = ImageChops.difference(a.convert("L"), b.convert("L"))
            if diff.height > top_crop * 2:
                diff = diff.crop((0, top_crop, diff.width, diff.height))
            changed = sum(diff.histogram()[16:])
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
    return changed / (diff.width * diff.height) < threshold


def _prune_loops(steps: list[dict], *, threshold: float = 0.003) -> tuple[list[dict], int]:
    end = len(steps)
    if steps and steps[-1].get("status") in ("done", "failed"):
        end -= 1
    kept = []
    i = 0
    while i < end:
        before = steps[i].get("before") or steps[i].get("frame_before")
        next_i = i + 1
        if before:
            for j in range(end - 1, i, -1):
                after = steps[j].get("after") or steps[j].get("frame_after")
                if after and _frames_visually_equal(Path(before), Path(after), threshold=threshold):
                    next_i = j + 1
                    break
        if next_i == i + 1:
            kept.append(steps[i])
        i = next_i
    kept.extend(steps[end:])
    return kept, len(steps) - len(kept)


def _clean_think(step: dict) -> str:
    for field in ("think", "reason"):
        text = (step.get(field) or "").strip()
        for pattern in _PRIVILEGED_PATTERNS:
            text = pattern.sub("", text)
        text = re.sub(r"\s{2,}", " ", text)
        text = re.sub(r"[，、；]{2,}", "，", text).lstrip(" ，。；、,.;").rstrip(" ，；、,;")
        if text:
            return text
    target = (step.get("action") or {}).get("target", "").strip()
    return f"执行下一步操作：{target}。" if target else "推进当前任务。"


def _action_calls(action: dict, platform: str, size: tuple[int, int], coord_mode: str) -> list[dict]:
    """Translate the primitives issued by the v2 adapters in their original order."""
    kind = action["action"]
    mobile = platform == "android"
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


def _assistant_text(calls: list[dict], think: str | None, tool: str) -> str:
    parts = [f"Action: {', '.join(call['action'] for call in calls)}"]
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
    return [step for step in steps if not _is_noop_step(step)]


def _admit_trajectory(path: Path, allow_unverified: bool, coord_mode: str) -> dict | None:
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
                calls = [{"action": "terminate", "status": "success"}]
            else:
                if step.get("status") not in (None, "continue"):
                    return None
                code = step["receipt"]["exit_code"]
                if type(code) is not int or code != 0:
                    return None
                mode = "pixel" if platform == "android" else coord_mode
                calls = _action_calls(step["action"], platform, sizes[Path(before)], mode)
            step["calls"] = calls
        return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError, Image.DecompressionBombError):
        return None


def convert_trajectory(traj_path: Path, *, coord_mode: str = "norm1000",
                       sample_format: str = "multiturn", with_think: bool = False,
                       drop_noop_steps: bool = True, max_history_images: int = 3,
                       allow_unverified: bool = False) -> tuple[list[dict], int]:
    data = _admit_trajectory(Path(traj_path), allow_unverified, coord_mode)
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
              _assistant_text(step["calls"], _clean_think(step) if with_think else None, tool))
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
                   allow_unverified: bool = False, prune_loops: bool = True) -> dict:
    paths = _discover_trajectories(inputs)
    output_path = Path(output_path)
    if any(output_path.resolve() == path.resolve() or
           (output_path.exists() and output_path.samefile(path)) for path in paths):
        raise ValueError("Output would overwrite an input trajectory.json")
    records: list[dict] = []
    exported_trajs = skipped_trajs = pruned_steps = loop_steps_pruned = 0
    for path in paths:
        data = _admit_trajectory(path, allow_unverified, coord_mode)
        if data is None:
            skipped_trajs += 1
            continue
        steps = data.get("steps", [])
        if drop_noop_steps:
            kept = _without_noops(steps)
            pruned_steps += len(steps) - len(kept)
            steps = kept
        if prune_loops:
            steps, pruned = _prune_loops(steps)
            loop_steps_pruned += pruned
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
            "loop_steps_pruned": loop_steps_pruned,
            "samples_written": len(records), "output": str(output_path)}
