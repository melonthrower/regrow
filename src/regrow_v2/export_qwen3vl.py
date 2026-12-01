"""Export completed regrow_v2 trajectories into graph-free Qwen3-VL SFT JSONL."""
import json
import re
from pathlib import Path

from PIL import Image, ImageChops

_SYSTEM_PROMPT = (
    "You are a GUI agent operating a Linux desktop. Given the user's instruction and the current "
    "screenshot, output the next desktop action using the `computer_use` tool. "
    "Coordinates are normalized to [0, 1000] relative to the image width and height. "
    "When the user's goal is visibly completed on screen, call `computer_use` with "
    "`{\"action\": \"terminate\", \"status\": \"success\"}`.\n\n"
    "Tool definition:\n"
    '{"type": "function", "function": {"name": "computer_use", "description": "Control mouse and keyboard.", '
    '"parameters": {"type": "object", "properties": {'
    '"action": {"type": "string", "enum": ["left_click", "right_click", "double_click", "mouse_move", '
    '"left_click_drag", "type", "key", "scroll", "hscroll", "wait", "terminate"]}, '
    '"coordinate": {"type": "array", "items": {"type": "integer"}}, '
    '"text": {"type": "string"}, "keys": {"type": "array", "items": {"type": "string"}}, '
    '"pixels": {"type": "integer"}, "status": {"type": "string", "enum": ["success", "failure"]}'
    '}, "required": ["action"]}}}'
)

_ID_LEAK_RE = re.compile(r"\b(?:r|c|f|sg|g)\d{1,4}\b")
_PRIVILEGED_PATTERNS = (
    re.compile(r"对比图\s*1\s*与图\s*2[^，。；]*[，。；]?"),
    re.compile(r"对比(?:两图|前后(?:画面|截图))[^，。；]*[，。；]?"),
    re.compile(r"(?:当前|该|上一步)?(?:子目标|检查点)[^，。；]*[，。；]?"),
    _ID_LEAK_RE,
    re.compile(r"local_changed\s*=\s*\w+"),
)


def _norm_point(point: list, width: int, height: int, coord_mode: str) -> list[int]:
    x, y = int(point[0]), int(point[1])
    if coord_mode == "pixel":
        return [x, y]
    nx = min(1000, max(0, round(x * 1000 / max(1, width))))
    ny = min(1000, max(0, round(y * 1000 / max(1, height))))
    return [nx, ny]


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


def _format_arguments(step: dict, width: int, height: int, coord_mode: str) -> dict | None:
    if step.get("status") == "done":
        return {"action": "terminate", "status": "success"}
    if step.get("status") == "failed":
        return {"action": "terminate", "status": "failure"}
    action = step.get("action")
    if not isinstance(action, dict) or not action.get("action"):
        return None
    kind = action["action"]
    args: dict = {"action": kind}
    point = action.get("coordinate")
    if isinstance(point, list) and len(point) == 2:
        args["coordinate"] = _norm_point(point, width, height, coord_mode)
    if kind == "type":
        args["text"] = action.get("text", "")
    elif kind == "key":
        args["keys"] = [str(k).strip().lower() for k in action.get("keys", []) if str(k).strip()]
    elif kind in ("scroll", "hscroll"):
        args["pixels"] = int(action.get("pixels", 0))
    return args


def _assistant_text(arguments: dict, think: str | None) -> str:
    payload = json.dumps({"name": "computer_use", "arguments": arguments}, ensure_ascii=False)
    call = f"<tool_call>\n{payload}\n</tool_call>"
    return f"<think>\n{think}\n</think>\n{call}" if think else call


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


def convert_trajectory(traj_path: Path, *, coord_mode: str = "norm1000",
                       sample_format: str = "multiturn", with_think: bool = False,
                       drop_noop_steps: bool = True, max_history_images: int = 3) -> tuple[list[dict], int]:
    data = json.loads(Path(traj_path).read_text(encoding="utf-8"))
    steps = data.get("steps", [])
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
    turns: list[tuple[str, dict, str | None]] = []
    for step in steps:
        before = step.get("before") or step.get("frame_before")
        if not before or not Path(before).is_file():
            continue
        with Image.open(before) as img:
            width, height = img.size
        if data.get("status") == "unverified" and step.get("status") == "done":
            step = {"status": "failed", "reason": data.get("verification", {}).get("reason", "")}
        args = _format_arguments(step, width, height, coord_mode)
        if args is None:
            continue
        think = _clean_think(step) if with_think else None
        turns.append((str(Path(before).resolve()), args, think))
    if not turns:
        return []

    if sample_format == "step":
        samples: list[dict] = []
        keep_imgs = max(1, max_history_images) if max_history_images > 0 else len(turns)
        for idx in range(len(turns)):
            messages: list[dict] = [{"role": "system", "content": _SYSTEM_PROMPT}]
            images: list[str] = []
            img_start = max(0, idx - keep_imgs + 1)
            for j in range(idx + 1):
                img_path, args, think = turns[j]
                user_content: list[dict] = []
                if j == 0:
                    user_content.append({"type": "text", "text": f"Instruction: {instruction}"})
                if j >= img_start:
                    user_content.append({"type": "image", "image": img_path})
                    images.append(img_path)
                elif not user_content:
                    user_content.append({"type": "text", "text": "(earlier screenshot omitted)"})
                messages.append({"role": "user", "content": user_content})
                messages.append({"role": "assistant", "content": _assistant_text(args, think)})
            samples.append({
                "messages": messages,
                "images": images,
                "meta": {"task_id": task_id, "step": idx + 1, "coord_mode": coord_mode,
                         "with_think": with_think, "source": str(Path(traj_path).resolve())},
            })
        return samples

    messages = [{"role": "system", "content": _SYSTEM_PROMPT}]
    images = []
    for idx, (img_path, args, think) in enumerate(turns):
        user_content = [{"type": "image", "image": img_path}]
        if idx == 0:
            user_content.insert(0, {"type": "text", "text": f"Instruction: {instruction}"})
        messages.append({"role": "user", "content": user_content})
        messages.append({"role": "assistant", "content": _assistant_text(args, think)})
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
                   include_failed: bool = False, prune_loops: bool = True) -> dict:
    paths = _discover_trajectories(inputs)
    records: list[dict] = []
    exported_trajs = skipped_trajs = pruned_steps = loop_steps_pruned = 0
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not include_failed and data.get("status") != "done":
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
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"trajectories_found": len(paths), "trajectories_exported": exported_trajs,
            "trajectories_skipped": skipped_trajs, "noop_steps_pruned": pruned_steps,
            "loop_steps_pruned": loop_steps_pruned,
            "samples_written": len(records), "output": str(output_path)}
