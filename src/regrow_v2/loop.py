import hashlib
import json
import os
import re
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageChops, ImageDraw

from .prompts import (
    _valid_point, android_cache_action_error, build_request, build_retry_request, normalize_action_coordinate,
    parse_reply, pointer_target_error,
)
from .store import GraphStore
from .tree import (
    compute_entry_depths, find_region_path, format_region_path, render_context, render_global_audit_context,
)

_RID_PREFIX = re.compile(r"^(r\d{4})(?:\b|\s)")
_MAX_EXTERNAL_RETURN_ATTEMPTS = 5
_MAX_AUDIT_TASKS = 10
_ANDROID_PICKER_PACKAGES = frozenset({"com.android.documentsui", "com.google.android.documentsui"})
_POINT_ACTIVATIONS = ("left_click", "right_click", "double_click", "click", "long_press")
_SCROLL_ACTIONS = ("scroll", "hscroll", "swipe")
_KEY_ACTIONS = ("key", "system_button")
_ACTION_ARGUMENTS = ("coordinate", "coordinate2", "keys", "text", "pixels", "time", "button")
_UNCONFIRMED_ANDROID_RETURN = "Android 前台仍是 "
_REPEATED_EXTERNAL_CLICK = (
    "此点击会在当前条件下重复已经两次离开应用且未回答原问题的同一操作。"
    "请选择可取得新证据的其他操作；已有证据足以回答时选 none，当前无法继续时选 skip 并说明前提。"
)
_REPEATED_EXTERNAL_REASON = "调度防重：纠正后的点击仍将重复已证实的同一外部落点，未取得回答原问题的证据。"


def _task_phase(task: dict) -> str:
    phase = task.get("phase")
    if phase in ("setup", "normal", "cleanup"):
        return phase
    return "cleanup" if task.get("defer") else "normal"


def _nav_stalled(task: dict, current_dist: int | None) -> bool:
    recent = task.get("history", [])[-5:]
    if len(recent) < 5 or not all(
        "nav_dist_before" in h and h["nav_dist_before"] != 0 for h in recent
    ):
        return False
    best_dist = min(
        h["nav_dist_before"] if h["nav_dist_before"] is not None else float("inf") for h in recent
    )
    return (current_dist if current_dist is not None else float("inf")) >= best_dist


def _measure_effect(before_path: str, after_path: str, coordinate: list | None) -> dict | None:
    try:
        with Image.open(before_path) as before, Image.open(after_path) as after:
            if before.size != after.size:
                return None
            identical = ImageChops.difference(before.convert("RGB"), after.convert("RGB")).getbbox() is None
            diff = ImageChops.difference(before.convert("L"), after.convert("L"))
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return None

    width, height = diff.size
    top_margin = min(100, int(height * 0.05))
    content_diff = diff.crop((0, top_margin, width, height)) if height > top_margin else diff
    changed_pixels = int(sum(content_diff.histogram()[16:]))
    screen_ratio = changed_pixels / (content_diff.width * content_diff.height)
    local_changed = None
    if coordinate and len(coordinate) == 2 and all(type(value) is int for value in coordinate):
        x, y = coordinate
        left, top = max(0, x - 40), max(top_margin, y - 40)
        right, bottom = min(width, x + 40), min(height, y + 40)
        local_changed = False
        if left < right and top < bottom:
            crop = diff.crop((left, top, right, bottom))
            local_changed = sum(crop.histogram()[16:]) / (crop.width * crop.height) >= 0.01
    return {"screen_change_pct": screen_ratio,
            "changed_pixels": changed_pixels, "local_changed": local_changed, "identical": identical}


@contextmanager
def _marked_action_frame(frame: str, coordinate: list | None):
    marked = None
    if _valid_point(coordinate):
        x, y = map(int, coordinate)
        with suppress(OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
            with Image.open(frame) as source:
                if x < source.width and y < source.height:
                    marked = source.convert("RGB")
    if marked is None:
        yield frame
        return

    with marked, NamedTemporaryFile(suffix=".png") as temp:
        draw = ImageDraw.Draw(marked)
        radius = min(26, max(6, min(marked.size) // 3))
        guide_start, guide_end = radius + 9, radius + 18
        guides = [(x + dx * guide_start, y + dy * guide_start,
                   x + dx * guide_end, y + dy * guide_end)
                  for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1))]
        for color, r, width in (("white", radius + 3, min(10, radius)), ("#ff2020", radius, 4)):
            draw.ellipse((x - r, y - r, x + r, y + r), outline=color, width=width)
            for guide in guides:
                draw.line(guide, fill=color, width=width)
        marked.save(temp, format="PNG")
        temp.flush()
        yield temp.name


def _frames_identical(path_a: str, path_b: str) -> bool:
    if not path_a or not path_b:
        return False
    effect = _measure_effect(path_a, path_b, None)
    return effect is not None and effect["identical"]


def _json_digest(value: dict) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _action_intent_digest(lock: dict) -> str:
    return _json_digest({k: lock[k] for k in ("task_id", "region_id", "action", "before_frame", "action_seq_before")})


def _verified_effect_observation(lock: dict) -> dict | None:
    """Load an explicit, immutable observation tied to this pending action and both frames."""
    try:
        ref = lock["effect_observation"]
        raw = Path(ref["path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
            return None
        record = json.loads(raw)
        if (record["effect_confirmed"] is not True or record["intent_sha256"] != _action_intent_digest(lock)
                or not isinstance(record["source"], str) or not record["source"].strip()):
            return None
        stamp = datetime.fromisoformat(record["observed_at"])
        if stamp.utcoffset() is None or stamp > datetime.now(timezone.utc):
            return None
        for key in ("before_frame", "after_frame"):
            if (record[key] != lock[key] or
                    hashlib.sha256(Path(lock[key]).read_bytes()).hexdigest() != record[key + "_sha256"]):
                return None
        effect = _measure_effect(lock["before_frame"], lock["after_frame"], None)
        if effect is None or effect["identical"]:
            return None
        return {"path": ref["path"], "sha256": ref["sha256"], "observed_at": record["observed_at"],
                "source": record["source"]}
    except (KeyError, TypeError, ValueError, OSError):
        return None


def _visually_unchanged(effect: dict | None) -> bool:
    return effect is not None and effect["changed_pixels"] < 40 and not effect["local_changed"]


def _execution_feedback(previous: dict) -> str:
    if previous.get("no_change") is not True:
        return ""
    action, coord = previous["action"], previous.get("coordinate", [])
    if action in ("scroll", "hscroll"):
        return f"\n\n执行反馈：上一步动作（{action} {coord} pixels={previous.get('pixels')}）执行后画面无实质变化。"
    return f"\n\n执行反馈：上一步动作（{action} {coord}）执行后画面无实质变化。"


def _matching_task_exits(history: list[dict], current: str) -> tuple[list[dict], bool]:
    # Navigation between attempts may reopen the menu that owns the task.
    attempts = [entry for entry in history if entry.get("nav_dist_before") == 0]
    if len(attempts) < 2:
        return [], False
    previous, latest = attempts[-2:]
    if (not previous.get("before_frame") or not latest.get("before_frame")
            or not previous.get("after_frame") or not latest.get("after_frame")
            or not latest.get("control_id")
            or any(previous.get(key) != latest.get(key) for key in ("action", "change", "control_id"))):
        return [], False
    point = latest.get("coordinate")
    for key in ("before_frame", "after_frame"):
        if not _visually_unchanged(_measure_effect(previous[key], latest[key], point)):
            return [], False
    source_matches = _visually_unchanged(_measure_effect(latest["before_frame"], current, point))
    if source_matches or _visually_unchanged(_measure_effect(latest["after_frame"], current, point)):
        return [previous, latest], source_matches
    return [], False


def _unique_control_at(data: dict, region_ids: list[str], point: list) -> str | None:
    if len(point) != 2:
        return None
    x, y = point
    match = None
    for rid in region_ids:
        for cid in data["regions"][rid]["controls"]:
            box = data["controls"][cid].get("bbox")
            if box and box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                if match is not None:
                    return None
                match = cid
    return match


def _repeats_external_click(data: dict, task: dict, exits: list[dict], act: dict) -> bool:
    cid = task.get("control_id")
    owner = task["region_id"]
    if (not exits or not cid or data["controls"].get(cid, {}).get("region_id") != owner
            or act.get("control_id") != cid or act.get("action") not in _POINT_ACTIVATIONS
            or any(h.get("change") != "external" or h.get("task_done") is True or h.get("control_id") != cid
                   or h.get("action") != act["action"] for h in exits)):
        return False
    points = [h.get("coordinate") for h in (*exits, act)]
    if not all(isinstance(p, list) and len(p) == 2 and all(type(v) is int for v in p) for p in points):
        return False
    if points[0] == points[1] == points[2]:
        return True
    # A shared ID on its own cannot establish which item/parameter a shifted click targets.
    return all(_unique_control_at(data, [owner], point) == cid for point in points)


def _is_return_key(keys: list[str]) -> bool:
    shortcut = "+".join(part.strip().casefold() for key in keys for part in key.split("+"))
    return shortcut in {"esc", "escape", "back", "keycode_back", "alt+f4", "alt+left",
                        "ctrl+w", "ctrl+q", "cmd+w", "cmd+q"}


def _action_keys(act: dict) -> list[str]:
    if act["action"] == "system_button":
        return [act["button"]]
    if act["action"] == "key":
        return act.get("keys") or ([act["text"]] if act.get("text") else [])
    return []


def _keep_foreground(previous: list[str], visible: list[str]) -> list[str]:
    if previous and previous[0] in visible:
        return [previous[0], *(rid for rid in visible if rid != previous[0])]
    return visible


def _should_record_return_edge(close_rid: str, dest_rid: str, vis_before: list[str],
                               reported_vis: list[str]) -> bool:
    return (bool(close_rid) and close_rid != dest_rid and close_rid not in reported_vis
            and (dest_rid not in vis_before or len(reported_vis) <= 1))


def _return_control(data: dict, close_rid: str, act: dict, explicit_ctrl: str | None) -> str | None:
    if act["action"] in _KEY_ACTIONS:
        return None
    if explicit_ctrl is not None:
        return explicit_ctrl if data["controls"][explicit_ctrl]["region_id"] == close_rid else None
    if act["action"] in ("left_click", "double_click", "click"):
        return _unique_control_at(data, [close_rid], act.get("coordinate") or [])
    return None


class TraversalLoop:
    def __init__(self, work_dir: str | Path, *, app_name: str, call_model,
                 screenshot_fn, execute_action_fn, max_calls: int = 50, max_task_attempts: int = 10,
                 anchor_check_fn=None, max_gap_audits: int | None = None, enable_local_audit: bool = False,
                 scope: str = "", android: bool = False, pointer_limits_fn=None,
                 target_package: str | None = None, recovery_capture_fn=None, focus_dialog_fn=None):
        self.work_dir = Path(work_dir)
        self.store = GraphStore(self.work_dir / "graph.json")
        self.store.data.setdefault("external_overlay", False)
        if app_name and not self.store.data.get("app"):
            self.store.data["app"] = app_name
            self.store.save()
        self.lock_path = self.work_dir / "action_in_flight.json"
        self.trace_path = self.work_dir / "trace.jsonl"
        self._step_seq: int | None = 0
        try:
            with self.trace_path.open("rb") as stream:
                self._step_seq = sum(bool(line.strip()) for line in stream)
        except FileNotFoundError:
            pass
        except OSError:
            # Avoid restarting the sequence when the existing ledger cannot be read.
            self._step_seq = None
        self.app_name = app_name
        self.scope = scope.strip()
        self.android = android
        self.pointer_limits_fn = pointer_limits_fn
        self.target_package = target_package if android else None
        self.recovery_capture_fn = recovery_capture_fn
        self.focus_dialog_fn = None if android else focus_dialog_fn
        self._unchanged_desktop_actions = 0
        self._has_saved_regions = bool(self.store.data["regions"])
        self.call_model = call_model
        self.screenshot_fn = screenshot_fn
        self.execute_action_fn = execute_action_fn
        self.anchor_check_fn = anchor_check_fn if anchor_check_fn is not None else (
            lambda pa, pb, **_: bool(pa and pb and Path(pa).resolve() == Path(pb).resolve()))
        self.max_calls = max_calls
        self.max_task_attempts = max_task_attempts
        self.max_gap_audits = max_gap_audits
        self.enable_local_audit = enable_local_audit
        self.calls_used = 0
        self._last_open_edge = None
        frames = (self.work_dir / "frames").glob("frame_[0-9]*.png")
        self._frame_seq = max((int(p.stem[6:]) for p in frames if p.stem[6:].isdecimal()), default=0)
        calls = (self.work_dir / "calls").glob("[0-9]*_*.json")
        self._call_seq = max(
            (int(p.name.split("_", 1)[0]) for p in calls if p.name.split("_", 1)[0].isdecimal()),
            default=0,
        )

    def _append_trace(self, entry: dict) -> None:
        if self._step_seq is None:
            return
        entry["step"] = self._step_seq + 1
        entry["ts"] = datetime.now(timezone.utc).isoformat()
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self.trace_path.open("a", encoding="utf-8") as stream:
            stream.write(line)
        self._step_seq += 1

    def _capture(self, *, recovery: bool = False) -> str:
        self._frame_seq += 1
        path = self.work_dir / "frames" / f"frame_{self._frame_seq:04d}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        if recovery and self.target_package and self.recovery_capture_fn:
            observed = self.recovery_capture_fn(path)
            self._write_atomic(path.with_suffix(".foreground.json"), observed)
        else:
            self.screenshot_fn(path)
        return str(path)

    def _recovery_foreground(self, frame: str) -> dict:
        image = Path(frame)
        resumed = focused = None
        try:
            observed = json.loads(image.with_suffix(".foreground.json").read_text(encoding="utf-8"))
            if (observed["frame"] == str(image.resolve())
                    and observed["frame_sha256"] == hashlib.sha256(image.read_bytes()).hexdigest()):
                resumed, focused = observed["resumed_package"], observed["focused_package"]
        except (OSError, KeyError, TypeError, ValueError):
            pass
        relation = "unknown"
        if isinstance(resumed, str) and resumed and resumed == focused:
            relation = "target" if resumed == self.target_package or resumed in _ANDROID_PICKER_PACKAGES else "other"
        return {"target_package": self.target_package, "resumed_package": resumed,
                "focused_package": focused, "relation": relation}

    def _write_atomic(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.urandom(12).hex()}.tmp")
        try:
            with tmp.open("x", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _call(self, request: dict) -> str | dict:
        if self.calls_used >= self.max_calls:
            raise RuntimeError("Model call budget exhausted")
        self._call_seq += 1
        stage = request["stage"]
        path = self.work_dir / "calls" / f"{self._call_seq:04d}_{stage}.json"
        # Reserve the model call on disk before dispatch, including any transport retries.
        entry = {**request, "started_at": datetime.now(timezone.utc).isoformat(), "status": "pending", "raw": None}
        self._write_atomic(path, entry)
        self.calls_used += 1
        try:
            raw = self.call_model(request)
        except Exception as exc:
            error = type(exc).__name__
            http_status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(http_status, int):
                error += f" (HTTP {http_status})"
            self._write_atomic(path, {**entry, "status": "failed", "error": error})
            # Transport exceptions may include credentials or private URLs.
            raise RuntimeError(f"Model call {path.stem} failed: {error}") from None
        self._write_atomic(path, {**entry, "status": "succeeded", "raw": raw})
        return raw

    def _ask(self, stage: str, *, context: str, screenshots: list[str],
             task: dict | None = None, action_summary: str = "",
             proposal_controls: list[str] | None = None, repeated_click=None,
             recovery: bool = False) -> tuple[dict | None, str | None]:
        if self.calls_used >= self.max_calls:
            return None, "budget_exhausted"
        limits = None
        foreground = None
        if recovery:
            prior = self.store.data.get("external_return", {}).get("last_action")
            if prior:
                context += "\n上次恢复采取的操作及其实际观察：" + json.dumps(prior, ensure_ascii=False)
        if recovery and self.target_package:
            foreground = self._recovery_foreground(screenshots[-1])
            context += "\nAndroid 外部恢复，本次末张原图的系统前台记录：" + json.dumps(foreground, ensure_ascii=False)
            context += ("。relation=other 表示仍在其它应用，回到该应用的另一个页面也仍须继续返回目标；"
                        "target 时还需看是否有临时窗口遮挡，unknown 时只依据当前可见证据。")
            if (stage == "act" and foreground["relation"] == "target"
                    and foreground["resumed_package"] in _ANDROID_PICKER_PACKAGES):
                context += "若截图显示目标应用调起的系统文件或目录选择器，填 action=none 结束外部恢复，继续识别选择器。"
        if self.pointer_limits_fn and stage in ("act", "propose_tasks"):
            limits = self.pointer_limits_fn(screenshots[0])
        req = build_request(stage, context=context, screenshots=screenshots, app_name=self.app_name,
                            task=task, action_summary=action_summary, scope=self.scope, android=self.android,
                            proposal_controls=proposal_controls, pointer_limits=limits)
        for attempt in range(2):
            raw = self._call(req)
            parsed, err = parse_reply(stage, raw, schema=req["schema"])
            if parsed is not None:
                still_outside = foreground is not None and foreground["relation"] == "other"
                claims_return = stage == "act" and parsed.get("action") == "none"
                if stage == "update":
                    claims_return = (parsed["change"] not in ("same", "external") or parsed["task_done"]
                                     or any(parsed[k] for k in ("dest_region", "visible_regions", "learned",
                                                                 "regions_with_new_controls")))
                if still_outside and claims_return:
                    err = (_UNCONFIRMED_ANDROID_RETURN + foreground["resumed_package"] + "，目标包是 " + self.target_package
                           + "。请按截图纠正恢复判断；保留实际发生的变化，尚不能认作已返回或登记目标的区块、控件。")
                elif repeated_click is not None and repeated_click(parsed):
                    err = _REPEATED_EXTERNAL_CLICK
                else:
                    return parsed, None
            if attempt:
                return None, err
            if self.calls_used >= self.max_calls:
                return None, "budget_exhausted" if err == _REPEATED_EXTERNAL_CLICK else err
            req = build_retry_request(req, str(raw), err)

    def _resolve_region_ref(self, ref: str, *, create: bool = True) -> str | None:
        ref = ref.strip()
        if not ref:
            return None
        regions = self.store.data["regions"]
        if ref in regions:
            return ref
        m = _RID_PREFIX.match(ref)
        if m and m.group(1) in regions:
            rid = m.group(1)
            ref = ref[m.end():].strip()
            if ref.casefold() == regions[rid]["name"].strip().casefold():
                return rid
        for rid, region in regions.items():
            if region["name"].strip().casefold() == ref.casefold():
                return rid
        return self.store.add_or_get_region(ref)["id"] if create else None

    def _add_controls(self, rid: str, controls: list[dict]) -> None:
        for ctrl in controls:
            if ctrl.get("name", "").strip():
                self.store.add_or_merge_control(
                    rid, ctrl["name"], features=ctrl["features"], usage=ctrl["usage"],
                    parameters=ctrl["parameters"], conditions=ctrl["conditions"], replace_conditions=True,
                )

    def _other_visible_regions(self, reply: dict, focus_rid: str | None) -> list[str]:
        other_ids = []
        for ref in reply["other_visible_regions"]:
            oid = self._resolve_region_ref(ref)
            if oid and oid != focus_rid and oid not in other_ids:
                other_ids.append(oid)
        return other_ids

    def _save_inspection(self) -> None:
        data = self.store.data
        if not data.get("first_action_done") and data["visible_regions"]:
            data["entry_regions"] = list(dict.fromkeys([*data["entry_regions"], *data["visible_regions"]]))
        self.store.save()

    def _inspect(self, rid: str | None, frame: str) -> dict:
        data = self.store.data
        regions = data["regions"]
        placeholder = rid in regions and not regions[rid]["inspected"] and not regions[rid]["controls"]
        locked_re_inspect = rid in regions and not placeholder
        ctx = render_context(data, focus_region=rid, mode="inspect")
        reply, err = self._ask("inspect", context=ctx, screenshots=[frame])
        for attempt in range(2):
            if reply is None:
                return {"status": "inspect_failed", "error": err, "calls_used": self.calls_used}
            match = reply["region_match"].strip()
            if prefix := _RID_PREFIX.match(match):
                match = prefix.group(1)
            if reply["is_external"] or match not in regions or match == rid:
                break
            if locked_re_inspect:
                focus = f"[{rid}] {regions[rid]['name']}"
            elif placeholder and any(e["to_region"] == rid for e in regions[match]["transitions"]):
                if attempt and not reply["controls"]:
                    break
                focus = f"新打开的浮层或子页面 [{rid}] {regions[rid]['name']}"
            else:
                break
            if attempt or self.calls_used >= self.max_calls:
                return {"status": "inspect_failed", "error": f"region_match_drift:{match}!= {rid}",
                        "calls_used": self.calls_used}
            request = build_request("inspect", context=ctx, screenshots=[frame], app_name=self.app_name,
                                    scope=self.scope)
            correction = f"region_match 填成了 {match}。请只识别 {focus}，并将 region_match 填为 {rid}"
            retry = build_retry_request(request, str(reply), correction)
            reply, err = parse_reply("inspect", self._call(retry))

        if reply["is_external"] or (placeholder and not reply["controls"] and match in regions and match != rid):
            self._last_open_edge = None
            visible = [] if reply["is_external"] else self._other_visible_regions(reply, rid)
            data["visible_regions"] = _keep_foreground(data["visible_regions"], visible)
            if placeholder:
                del regions[rid]
                data["entry_regions"] = [entry for entry in data["entry_regions"] if entry != rid]
                for region in regions.values():
                    region["transitions"] = [edge for edge in region["transitions"] if edge["to_region"] != rid]
            if reply["is_external"]:
                data["external_overlay"] = True
            self._save_inspection()
            if reply["is_external"]:
                return {"status": "external_skipped", "calls_used": self.calls_used}
            return {"status": "inspected", "region": match if match in regions else "", "calls_used": self.calls_used}

        name, role = reply["region_name"].strip(), reply["region_role"].strip()

        if locked_re_inspect and match != rid:
            region = regions[rid]
        elif placeholder:
            if match in regions and match != rid:
                self.store.merge_placeholder_region(rid, match)
                region = self.store.add_or_get_region(name, role, region_id=match)
            else:
                region = self.store.add_or_get_region(
                    name or regions[rid]["name"], role, region_id=rid
                )
        elif match in regions:
            region = self.store.add_or_get_region(name, role, region_id=match)
        else:
            region = self.store.add_or_get_region(name or "未命名区块", role)

        actual_rid = region["id"]
        region["inspected"] = True
        had_controls = bool(region["controls"])
        was_proposed = bool(region.get("proposed"))
        before_cids = set(region["controls"])
        self._add_controls(actual_rid, reply["controls"])
        added_cids = [cid for cid in region["controls"] if cid not in before_cids]
        if not had_controls:
            region["proposed"] = False
            region.pop("new_controls", None)
        elif added_cids:
            if was_proposed or "new_controls" in region:
                previous_new_controls = region.get("new_controls", [])
                region["new_controls"] = list(dict.fromkeys([*previous_new_controls, *added_cids]))
            region["proposed"] = False

        pre_existing = set(data["regions"])
        other_ids = self._other_visible_regions(reply, actual_rid)
        if self._last_open_edge is not None:
            edge_src_rid, edge_src_ctrl, edge_action, opened_rid = self._last_open_edge
            if actual_rid == opened_rid and data.get("first_action_done"):
                for oid in other_ids:
                    if oid not in pre_existing and oid != edge_src_rid:
                        self.store.add_transition(edge_src_rid, edge_src_ctrl, oid, action=edge_action)
            self._last_open_edge = None

        visible = [actual_rid, *other_ids]
        data["visible_regions"] = _keep_foreground(data["visible_regions"], visible)
        if not region["controls"]:
            region["proposed"] = True
        self._save_inspection()
        return {"status": "inspected", "region": actual_rid, "calls_used": self.calls_used}

    def _propose(self, rid: str, frame: str) -> dict:
        data = self.store.data
        region = data["regions"][rid]
        if not region["controls"]:
            region.pop("new_controls", None)
            region["proposed"] = True
            self.store.save()
            return {"status": "proposed", "region": rid, "tasks_added": 0, "calls_used": self.calls_used}
        ctx = render_context(data, focus_region=rid, mode="propose_tasks")
        new_controls = [cid for cid in region.get("new_controls", []) if cid in region["controls"]]
        if new_controls:
            control_names = "、".join(f"{cid} {data['controls'][cid]['name']}" for cid in new_controls)
            ctx += (
                "\n\n提示：本区块已提过题，本次重识仅新增以下控件，请只针对这些新增控件提题（旧控件勿重复提题）："
                + control_names
            )
        proposal, err = self._ask("propose_tasks", context=ctx, screenshots=[frame],
                                  proposal_controls=new_controls or region["controls"])
        if proposal is None:
            return {"status": "propose_failed", "region": rid, "error": err, "calls_used": self.calls_used}
        vis = [r for r in data.get("visible_regions", []) if r in data["regions"]]
        peers = [r for r in vis if r != rid]
        added = 0
        for item in proposal["tasks"]:
            cid = item["control_id"]
            control = data["controls"][cid]
            targets_control = item["action"] not in (*_SCROLL_ACTIONS, *_KEY_ACTIONS, "wait", "none", "skip")
            if targets_control and len(item["bbox"]) == 4 and (not control.get("bbox") or not any(
                isinstance(v, list) and len(v) > 1 for v in control.get("parameters", {}).values()
            )):
                control["bbox"] = item["bbox"]
            phase = item["phase"]
            initial_action = None
            if phase != "cleanup" and item["action"] not in ("none", "skip"):
                initial_action = {key: item[key] for key in ("action", "control_id", "bbox", *_ACTION_ARGUMENTS)
                                  if key in item}
                initial_action["target"] = item["question"]
            self.store.add_task(
                rid, item["question"], cid, phase=phase,
                deferred_while=peers if phase == "cleanup" else [],
                initial_action=initial_action, proposed_frame=frame,
            )
            added += 1
        region.pop("new_controls", None)
        region["proposed"] = True
        self.store.save()
        return {"status": "proposed", "region": rid, "tasks_added": added, "calls_used": self.calls_used}

    def _audit_gaps(self, *, scope_regions: list[str] | None = None) -> dict:
        data = self.store.data
        scope = set(scope_regions or ())
        audits_done = data.get("gap_audits_done", 0)
        if not scope:
            if data.get("gap_audits_complete") and data.get("gap_audit_scope") == self.scope:
                return {"status": "complete", "calls_used": self.calls_used}
            if self.max_gap_audits is not None and audits_done >= self.max_gap_audits:
                return {"status": "budget_exhausted", "error": "gap_audit_limit", "calls_used": self.calls_used}

        context = render_global_audit_context(data, scope_regions=scope_regions)
        reply, err = self._ask("audit_gaps", context=context, screenshots=[])
        if reply is None:
            return {"status": "audit_failed", "error": err, "calls_used": self.calls_used}

        regions = data["regions"]
        allowed_regions = scope or regions.keys()
        vis = [r for r in data.get("visible_regions", []) if r in regions]
        previous_count = len(data["tasks"])
        for item in reply["tasks"]:
            rid, cid, question = (item[key].strip() for key in ("region_id", "control_id", "question"))
            if rid in allowed_regions and cid in data["controls"] and cid in regions[rid]["controls"] and question:
                phase = item["phase"]
                self.store.add_task(
                    rid, question, cid, phase=phase,
                    deferred_while=[r for r in vis if r != rid] if phase == "cleanup" else [],
                )
                if len(data["tasks"]) - previous_count >= _MAX_AUDIT_TASKS:
                    break
        added = len(data["tasks"]) - previous_count

        if scope:
            for rid in scope:
                regions[rid]["audited"] = True
        else:
            data["gap_audits_done"] = audits_done + 1
            if not reply["tasks"]:
                data["gap_audits_complete"] = True
                data["gap_audit_scope"] = self.scope
            else:
                data.pop("gap_audits_complete", None)
                data.pop("gap_audit_scope", None)
        self.store.save()
        if scope:
            return {"status": "audited_local", "tasks_added": added, "calls_used": self.calls_used}
        if added:
            return {"status": "audited", "tasks_added": added, "calls_used": self.calls_used}
        if reply["tasks"]:
            return {"status": "audit_failed", "error": "no_proposed_gap_registered", "calls_used": self.calls_used}
        return {"status": "complete", "calls_used": self.calls_used}

    def _audit_local_on_departure(self, focus_rid: str, vis_set: set[str], task: dict,
                                  all_pending: list[dict]) -> dict | None:
        data = self.store.data
        regions = data["regions"]
        focus_region = regions.get(focus_rid)
        if not (focus_region and focus_region["inspected"] and focus_region.get("proposed")
                and focus_region["controls"] and not focus_region.get("audited", False)):
            return None

        branch_rids = {focus_rid}
        branch_rids.update(edge["to_region"] for edge in focus_region["transitions"])
        branch_rids.intersection_update(regions)
        # Co-visible navigation regions can link several otherwise separate branches.
        branch_rids.update(
            rid for rid, region in regions.items()
            if rid not in vis_set and any(edge["to_region"] == focus_rid for edge in region["transitions"])
        )
        if task["region_id"] in branch_rids or any(
            pending["region_id"] in branch_rids and _task_phase(pending) != "cleanup"
            for pending in all_pending
        ):
            return None
        if not any(t["region_id"] in branch_rids and t["status"] == "done" for t in data["tasks"].values()):
            return None

        result = self._audit_gaps(scope_regions=sorted(branch_rids))
        if result["status"] == "audit_failed":
            return result
        if result["tasks_added"] or self.calls_used >= self.max_calls:
            return {**result, "region": focus_rid}
        return None

    def _settle_update(self, *, tid: str, act_focus: str, act: dict, frame: str,
                       after_frame: str, receipt: dict | None, cache_hit: bool,
                       nav_dist_before: int | None, attempts_before: int | None,
                       already_executed: bool = False, action_seq_before: int | None = None,
                       trace: dict | None = None, action_lock: dict | None = None,
                       effect_observation: dict | None = None) -> dict:
        self._last_open_edge = None
        if effect_observation is None and (not isinstance(receipt, dict) or type(receipt.get("exit_code")) is not int):
            return {"status": "paused_unconfirmed_action", "lock": str(self.lock_path)}
        if receipt is not None and receipt["exit_code"] != 0:
            self.lock_path.unlink(missing_ok=True)
            return {"status": "paused_execution_failed", "task": tid, "receipt": receipt,
                    "calls_used": self.calls_used}
        data = self.store.data
        if effect_observation is not None:
            if type(action_seq_before) is not int or data["action_seq"] not in (action_seq_before, action_seq_before + 1):
                return {"status": "paused_unconfirmed_action", "lock": str(self.lock_path)}
            before_digest = _json_digest(data)
            # A restart between graph publication and lock removal must not re-apply the update.
            publication = action_lock.get("observed_settlement", {})
            if publication.get("after") == before_digest:
                self.lock_path.unlink(missing_ok=True)
                return {"status": "step_done", "task": tid, "actions_executed": 0, "calls_used": self.calls_used}
            if publication and publication.get("before") != before_digest:
                return {"status": "paused_unconfirmed_action", "lock": str(self.lock_path)}
        # Use the sequence captured before delivery so settlement retries count the action once.
        if action_seq_before is None:
            action_seq_before = data["action_seq"]
        data["action_seq"] = max(data["action_seq"], action_seq_before + 1)
        recovering = not act_focus
        src_ctrl = act.get("control_id")
        if recovering or src_ctrl not in data["controls"]:
            src_ctrl = None
        explicit_ctrl = src_ctrl
        src_rid = data["controls"][src_ctrl]["region_id"] if src_ctrl else act_focus
        task = data["tasks"].get(tid) if tid else None
        if task is not None and attempts_before is not None and nav_dist_before == 0:
            # Use the pre-action count so retrying settlement accounts for this action only once.
            task["attempts"] = attempts_before + 1
        ctx = render_context(data, focus_region=src_rid, mode="update", source_control=src_ctrl)
        coordinate = act.get("coordinate")
        source_usage = data["controls"].get(explicit_ctrl, {}).get("usage", "")
        summary = {
            "action": act["action"], "control_id": src_ctrl, "target": act.get("target", ""),
            **{key: act[key] for key in _ACTION_ARGUMENTS if key in act},
            "reason": act.get("reason", ""), "receipt": receipt,
            **({"effect_observation": effect_observation} if effect_observation is not None else {}),
        }
        if source_control := data["controls"].get(act.get("control_id")):
            rid = source_control["region_id"]
            summary["source_control_region"] = f"{rid} {data['regions'][rid]['name']}"
        if source_usage:
            summary["source_control_usage"] = source_usage
        with _marked_action_frame(frame, coordinate) as marked_frame:
            if marked_frame != frame:
                summary["before_frame"] = frame
                summary["target_match_note"] = "图1红圈圆心为实际落点，声称的目标控件仅代表原操作意图，请先核实 target_matched"
            ask_update = partial(self._ask, "update", context=ctx, task=task, recovery=recovering,
                                 action_summary=json.dumps(summary, ensure_ascii=False))
            upd, err = ask_update(screenshots=[marked_frame, after_frame])
            effect = _measure_effect(frame, after_frame, coordinate)
            if (effect_observation is None and action_lock is not None and not action_lock.get("checked_after_frame")
                    and upd is not None and upd["change"] == "same" and not upd["effective"]
                    and _visually_unchanged(effect)):
                # The GUI can finish a transition while the first update is in progress.
                later_frame = self._capture(recovery=True) if recovering else self._capture()
                later_effect = _measure_effect(frame, later_frame, coordinate)
                action_lock["checked_after_frame"] = later_frame
                if later_effect is not None and not _visually_unchanged(later_effect):
                    after_frame, effect = later_frame, later_effect
                    action_lock["after_frame"] = after_frame
                self._write_atomic(self.lock_path, action_lock)
                if after_frame == later_frame:
                    if trace is not None:
                        trace["after_frame"] = after_frame
                    upd, err = ask_update(screenshots=[marked_frame, after_frame])
        counts = {
            "actions_executed": 0 if already_executed else 1,
            "cache_hit": cache_hit,
            "calls_used": self.calls_used,
        }
        if upd is None:
            self.store.save()
            status = "budget_exhausted" if err == "budget_exhausted" else "update_failed"
            if recovering and (err or "").startswith(_UNCONFIRMED_ANDROID_RETURN):
                status = "external_return_failed"
            return {"status": status, "error": err, **counts}

        target_matched = upd.get("target_matched", True) is not False
        task_done = target_matched and upd["task_done"]
        if not target_matched:
            src_rid = act_focus
        vis_before = data["visible_regions"]
        allowed_rids = {src_rid, act_focus, *vis_before}
        change = upd["change"]
        identical_frame = bool(effect and effect.get("identical"))
        if trace is not None:
            trace.update(change=change, answer=upd["answer"], task_done=task_done,
                         target_matched=target_matched, effect=effect)
        if change == "return" or (change == "open" and not identical_frame):
            data["consecutive_stalled_tasks"] = 0
        if task is not None or recovering:
            entry = {
                "action": act["action"],
                "target": (act.get("target") or "")[:60],
                "change": change,
                "answer": (upd.get("answer") or "")[:120],
                "nav_dist_before": nav_dist_before,
            }
            entry.update({key: act[key] for key in _ACTION_ARGUMENTS if act.get(key)})
            if not target_matched:
                entry["target_matched"] = False
            elif (task is not None and nav_dist_before == 0 and explicit_ctrl
                    and explicit_ctrl == task.get("control_id") and change in ("return", "external")
                    and act["action"] in _POINT_ACTIVATIONS
                    and not upd["task_done"]):
                entry.update(control_id=explicit_ctrl, before_frame=frame, after_frame=after_frame)
            semantic_no_change = change == "same" and upd.get("effective") is False
            pixel_no_change = _visually_unchanged(effect)
            if act["action"] != "wait" and (semantic_no_change or pixel_no_change):
                entry["no_change"] = True
            if task is not None:
                task["total_steps"] = task.get("total_steps", 0) + 1
                task["history"] = [*task.get("history", []), entry][-5:]
            elif "external_return" in data:
                data["external_return"]["last_action"] = entry

        if act["action"] in _SCROLL_ACTIONS and src_rid:
            for pending in self.store.pending_tasks(src_rid):
                pending["initial_action"] = None

        dest_rid = None
        if change == "external":
            data["visible_regions"] = []
            data["external_overlay"] = True
        else:
            dest_raw = upd["dest_region"].strip()
            edge_action = act["action"]
            keys = _action_keys(act)
            non_return_key = edge_action in _KEY_ACTIONS and not _is_return_key(keys)
            if keys:
                edge_action = f"key:{'+'.join(keys)}"
            if change in ("open", "return") and dest_raw:
                dest_rid = self._resolve_region_ref(dest_raw, create=change == "open" and not recovering)
                if change == "return" and dest_rid is None and not recovering and not upd.get("visible_regions"):
                    dest_rid = self._resolve_region_ref(dest_raw, create=True)

            edge_src_rid = edge_src_ctrl = None
            if change == "open" and not identical_frame:
                actual_cid = upd.get("actual_control_id", "").strip()
                actual_rid = data["controls"].get(actual_cid, {}).get("region_id")
                if (actual_rid in vis_before and actual_cid != explicit_ctrl
                        and (not target_matched or not act.get("control_id"))):
                    edge_src_rid, edge_src_ctrl = actual_rid, actual_cid
                elif target_matched:
                    if src_ctrl is None and act["action"] in _POINT_ACTIVATIONS:
                        ordered_vis = sorted(vis_before, key=lambda rid: rid != src_rid)
                        src_ctrl = _unique_control_at(data, ordered_vis, act.get("coordinate") or [])
                        if src_ctrl is not None:
                            src_rid = data["controls"][src_ctrl]["region_id"]
                    if act["action"] in _KEY_ACTIONS and src_rid and src_rid != dest_rid:
                        edge_src_rid = src_rid
                    elif src_ctrl is not None:
                        edge_src_rid, edge_src_ctrl = src_rid, src_ctrl
            verified_open = edge_src_rid in data["regions"] and (act["action"] in _KEY_ACTIONS or edge_src_ctrl is not None)
            if verified_open and dest_rid:
                self.store.add_transition(edge_src_rid, edge_src_ctrl, dest_rid, action=edge_action)

            reported_vis = []
            # A confirmed no-op leaves the previous foreground and its return path intact.
            preserve_visibility = target_matched and change == "same" and upd["effective"] is False and identical_frame
            pre_existing = set(data["regions"])
            create_visible = change == "open" and not recovering and not preserve_visibility
            for raw_v in (() if preserve_visibility else upd.get("visible_regions", [])):
                vid = self._resolve_region_ref(raw_v, create=create_visible)
                if vid:
                    reported_vis.append(vid)
            if verified_open:
                for vid in reported_vis:
                    if vid == dest_rid or vid == edge_src_rid or vid in vis_before:
                        continue
                    if vid not in pre_existing or vid not in data.get("entry_regions", []):
                        self.store.add_transition(edge_src_rid, edge_src_ctrl, vid, action=edge_action)
                if dest_rid:
                    self._last_open_edge = (edge_src_rid, edge_src_ctrl, edge_action, dest_rid)
            if change == "return" and dest_rid and not non_return_key:
                close_rid = src_rid
                if vis_before and vis_before[0] in data["regions"] and vis_before[0] != dest_rid:
                    close_rid = vis_before[0]
                if _should_record_return_edge(close_rid, dest_rid, vis_before, reported_vis):
                    close_ctrl = _return_control(data, close_rid, act, explicit_ctrl) if target_matched else None
                    self.store.add_transition(close_rid, close_ctrl, dest_rid, action=edge_action, note="return")
            if (change == "same" and upd["effective"] and vis_before and reported_vis
                    and act["action"] != "type" and not non_return_key):
                close_rid = vis_before[0]
                if target_matched and explicit_ctrl is not None and src_rid in vis_before and src_rid not in reported_vis:
                    close_rid = src_rid
                if (close_rid in data["regions"]
                        and _should_record_return_edge(close_rid, reported_vis[0], vis_before, reported_vis)):
                    close_ctrl = _return_control(data, close_rid, act, explicit_ctrl) if target_matched else None
                    self.store.add_transition(close_rid, close_ctrl, reported_vis[0], action=edge_action, note="return")
                    data["consecutive_stalled_tasks"] = 0
            allowed_rids.update(reported_vis)
            if dest_rid:
                allowed_rids.add(dest_rid)
                data["visible_regions"] = list(dict.fromkeys([dest_rid, *reported_vis]))
            elif reported_vis:
                lead = [src_rid] if change == "same" and src_rid in reported_vis else []
                visible = list(dict.fromkeys([*lead, *reported_vis]))
                data["visible_regions"] = _keep_foreground(vis_before, visible) if change == "same" else visible
            if data["visible_regions"]:
                data["external_overlay"] = False
                data.pop("external_return", None)

            for raw_nr in upd.get("regions_with_new_controls", []):
                nrid = self._resolve_region_ref(raw_nr, create=False)
                if nrid:
                    data["regions"][nrid]["inspected"] = False

        for item in upd["learned"]:
            cid = item["control_id"]
            if not target_matched and cid == act.get("control_id"):
                continue
            ctrl = data["controls"].get(cid)
            if ctrl is not None and ctrl["region_id"] in allowed_rids:
                self.store.add_or_merge_control(
                    ctrl["region_id"], item["name"] or ctrl["name"], control_id=cid,
                    usage=item["usage"], parameters=item["parameters"], conditions=item["conditions"],
                    replace_usage=cid == explicit_ctrl and bool(source_usage and item["usage"].strip()),
                )

        if trace is not None and (dest_region := dest_rid or upd["dest_region"].strip()):
            trace["dest_region"] = dest_region
        dialog_focused = False
        if self.focus_dialog_fn is not None and not already_executed:
            if change != "external" and not recovering and act["action"] != "wait" and _visually_unchanged(effect):
                self._unchanged_desktop_actions += 1
                if self._unchanged_desktop_actions == 2:
                    self._unchanged_desktop_actions = 0
                    with suppress(Exception):
                        dialog_focused = bool(self.focus_dialog_fn())
                    if trace is not None:
                        trace["background_dialog_focused"] = dialog_focused
            else:
                self._unchanged_desktop_actions = 0
        if dialog_focused:
            # Window activation is separate from the action just settled. Inspect it on the next step.
            self._last_open_edge = None
            data["visible_regions"] = []
            data["consecutive_stalled_tasks"] = 0
        primary = dest_rid or (data["visible_regions"][0] if data["visible_regions"] else src_rid)
        if (task is not None and task_done
                and (nav_dist_before == 0 or src_rid == task["region_id"] or task.get("attempts", 0) > 0)):
            self.store.finish_task(tid, status="done", answer=upd["answer"])
            data["active_task_id"] = None
            data["consecutive_stalled_tasks"] = 0
        result = {"status": "step_done", "region": primary, "visible_regions": data["visible_regions"]}
        if not dialog_focused and task is not None and task["status"] == "pending" and nav_dist_before == 0:
            history = task["history"]
            if len(history) >= 3 and all(
                h.get("no_change") is True and h.get("nav_dist_before", 0) == 0 for h in history[-3:]
            ):
                if data.get("consecutive_stalled_tasks", 0) >= 1:
                    data["consecutive_stalled_tasks"] = 0
                    result = {"status": "paused_window_unresponsive"}
                else:
                    self.store.finish_task(tid, status="skipped", answer="consecutive_no_change_limit_reached")
                    data["consecutive_stalled_tasks"] = 1
                    data["active_task_id"] = None
                    result = {"status": "task_skipped", "error": "consecutive_no_change"}
        if (task is not None and task["status"] == "pending" and not upd["task_done"]
                and upd["effective"] and dest_rid in data["regions"]):
            if upd["continue_in_dest"] and dest_rid != task["region_id"]:
                task["continuation_region"] = dest_rid
            elif upd["continue_in_dest"] or change == "return":
                task.pop("continuation_region", None)
        if effect_observation is not None:
            action_lock["observed_settlement"] = {"before": before_digest, "after": _json_digest(data)}
            self._write_atomic(self.lock_path, action_lock)
        self.store.save()
        self.lock_path.unlink(missing_ok=True)
        return {**result, "task": tid, **counts}

    def _execute_and_settle(self, *, tid: str, act_focus: str, act: dict, frame: str, trace: dict,
                            cache_hit: bool = False, nav_dist_before: int | None = 0,
                            attempts_before: int | None = None) -> dict:
        lock = {
            "task_id": tid, "region_id": act_focus, "action": act, "before_frame": frame,
            "nav_dist_before": nav_dist_before, "attempts_before": attempts_before,
            "action_seq_before": self.store.data["action_seq"],
        }
        self._write_atomic(self.lock_path, lock)
        if act_focus and not self.store.data.get("first_action_done"):
            self.store.data["first_action_done"] = True
            self.store.save()
        trace.update(action=act, before_frame=frame)
        receipt = self.execute_action_fn(act)
        lock["receipt"] = receipt
        self._write_atomic(self.lock_path, lock)
        trace["receipt"] = receipt
        after_frame = self._capture(recovery=True) if not act_focus else self._capture()
        trace["after_frame"] = after_frame
        lock["after_frame"] = after_frame
        self._write_atomic(self.lock_path, lock)
        return self._settle_update(
            tid=tid, act_focus=act_focus, act=act, frame=frame,
            after_frame=after_frame, receipt=receipt, cache_hit=cache_hit,
            nav_dist_before=nav_dist_before, attempts_before=attempts_before,
            action_seq_before=lock["action_seq_before"], trace=trace, action_lock=lock,
        )

    def _return_from_external(self, frame: str, trace: dict) -> dict:
        if self.max_calls - self.calls_used < 2:
            return {"status": "budget_exhausted", "task": "", "calls_used": self.calls_used}

        data = self.store.data
        recovery = data.get("external_return", {})
        attempts = recovery.get("attempts", 0)
        if attempts >= _MAX_EXTERNAL_RETURN_ATTEMPTS:
            return {"status": "external_return_failed", "calls_used": self.calls_used}

        task = {
            "id": "", "region_id": "", "control_id": None,
            "question": (
                "回到目标应用可继续探索的界面。根据当前截图选择下一步：若目标应用页面上覆盖着已读说明或临时窗口，"
                "用可见的关闭、取消或仅确认已读的按钮收起它。若已切到其他应用或系统界面，"
                "用当前设备的返回或应用切换功能回到目标应用。若外部服务要求接受条款、登录或授权，"
                "保留其现状，通过系统导航返回。"
            ),
        }
        ctx = render_context(data, focus_region=None, mode="act")
        ctx += _execution_feedback(recovery.get("last_action", {}))
        act, err = self._ask("act", context=ctx, screenshots=[frame], task=task, recovery=True)
        if act is None and (err or "").startswith(_UNCONFIRMED_ANDROID_RETURN):
            return {"status": "external_return_failed", "error": err, "calls_used": self.calls_used}
        if act is not None and act["action"] == "skip":
            return {"status": "external_return_failed", "error": "model_skip", "calls_used": self.calls_used}
        if act is not None and act["action"] == "none":
            data["external_overlay"] = False
            data.pop("external_return", None)
            data["consecutive_stalled_tasks"] = 0
            self.store.save()
            return {"status": "task_done_no_action", "task": "", "calls_used": self.calls_used}

        if err == "budget_exhausted" or (act is not None and self.calls_used >= self.max_calls):
            return {"status": "budget_exhausted", "task": "", "calls_used": self.calls_used}

        recovery["attempts"] = attempts + 1
        data["external_return"] = recovery
        self.store.save()
        if act is None:
            return {"status": "task_skipped", "task": "", "error": err, "calls_used": self.calls_used}
        return self._execute_and_settle(tid="", act_focus="", act=act, frame=frame, trace=trace)

    def step(self, *, refresh_saved_visibility: bool = False) -> dict:
        calls_before = self.calls_used
        data = self.store.data
        saved_visibility = list(data["visible_regions"])
        trace = {"status": "exception", "vis_before": saved_visibility}
        refresh = refresh_saved_visibility and self._has_saved_regions
        self._has_saved_regions = False
        try:
            if (refresh and saved_visibility and not self.lock_path.exists()
                    and set(saved_visibility).isdisjoint(data["entry_regions"])):
                # The saved view may belong to a previous emulator session.
                trace["visibility_refreshed"] = True
                data["visible_regions"] = []
                self.store.save()
            result = self._step(trace)
        except Exception as exc:
            trace["error"] = exc
            raise
        else:
            trace.update((key, result[key]) for key in ("status", "region", "tasks_added", "error") if key in result)
            return result
        finally:
            # Telemetry failures must not interrupt a step or mask its original error.
            with suppress(Exception):
                self._record_step_trace(trace, calls_before)

    def _record_step_trace(self, trace: dict, calls_before: int) -> None:
        data = self.store.data
        trace.update(
            calls_delta=self.calls_used - calls_before, calls_used=self.calls_used,
            vis_after=list(data["visible_regions"]), entry_regions_count=len(data["entry_regions"]),
            regions_count=len(data["regions"]), controls_count=len(data["controls"]),
            pending_count=sum(task["status"] == "pending" for task in data["tasks"].values()),
        )
        task = trace.pop("task", None)
        if task:
            trace.update(task_phase=_task_phase(task), task_region=task["region_id"],
                         task_question=task["question"][:120])
            if task["id"]:
                trace.update(task_id=task["id"], attempts=task.get("attempts", 0), task_status=task["status"])
        if answer := trace.pop("answer", "") or (task or {}).get("answer"):
            trace["answer"] = answer[:160]
        if error := trace.pop("error", None):
            trace["error"] = str(error)[:120]
        if action := trace.get("action"):
            trace["action"] = {
                key: action[key] for key in ("action", "control_id", "coordinate", "bbox", "keys", "text", "pixels")
                if action.get(key)
            }
            for key, limit in (("target", 80), ("reason", 120)):
                if action.get(key):
                    trace["action"][key] = action[key][:limit]
            if "effect" not in trace and trace.get("after_frame"):
                trace["effect"] = _measure_effect(
                    trace["before_frame"], trace["after_frame"], action.get("coordinate"),
                )
            if (effect := trace.pop("effect", None)) is not None:
                trace["effect"] = {key: effect[key] for key in ("changed_pixels", "local_changed")}
            if trace["status"] == "step_done":
                trace.pop("frame", None)
        if isinstance(receipt := trace.get("receipt"), dict):
            trace["receipt"] = {"exit_code": receipt.get("exit_code")}
            if receipt.get("error"):
                trace["receipt"]["error"] = str(receipt["error"])[:120]
        self._append_trace(trace)

    def _step(self, trace: dict) -> dict:
        if self.lock_path.exists():
            lock = json.loads(self.lock_path.read_text(encoding="utf-8"))
            trace.update(
                task=self.store.data["tasks"].get(lock.get("task_id")), region=lock.get("region_id"),
                action=lock.get("action"), before_frame=lock.get("before_frame"),
                nav_dist_before=lock.get("nav_dist_before", 0), cache_hit=False,
            )
            receipt = lock.get("receipt")
            trace["receipt"] = receipt
            observation = None
            if receipt is None:
                observation = _verified_effect_observation(lock)
                if observation is None:
                    return {"status": "paused_unconfirmed_action", "lock": str(self.lock_path)}
                trace["effect_observation"] = observation
            elif not isinstance(receipt, dict) or type(receipt.get("exit_code")) is not int:
                return {"status": "paused_unconfirmed_action", "lock": str(self.lock_path)}
            elif receipt["exit_code"] != 0:
                self.lock_path.unlink(missing_ok=True)
                return {"status": "paused_execution_failed", "task": lock.get("task_id"), "receipt": receipt,
                        "calls_used": self.calls_used}
            after = lock.get("after_frame", "")
            if not after:
                bp = Path(lock["before_frame"])
                if bp.stem.startswith("frame_") and bp.stem[6:].isdecimal():
                    cand = bp.with_name(f"frame_{int(bp.stem[6:]) + 1:04d}.png")
                    if cand.is_file():
                        after = str(cand)
            if not after or not Path(after).is_file():
                return {"status": "paused_unconfirmed_action", "lock": str(self.lock_path)}
            trace["after_frame"] = after
            if "action_seq_before" not in lock:
                lock["action_seq_before"] = self.store.data["action_seq"]
                self._write_atomic(self.lock_path, lock)
            return self._settle_update(
                tid=lock.get("task_id", ""),
                act_focus=lock.get("region_id", ""),
                act=lock["action"],
                frame=lock["before_frame"],
                after_frame=after,
                receipt=receipt,
                cache_hit=False,
                nav_dist_before=lock.get("nav_dist_before", 0),
                attempts_before=lock.get("attempts_before"),
                already_executed=True, action_seq_before=lock.get("action_seq_before"), trace=trace, action_lock=lock,
                effect_observation=observation,
            )
        frame = self._capture(recovery=True) if self.store.data.get("external_overlay") else self._capture()
        trace["frame"] = frame
        data = self.store.data
        vis = [r for r in data.get("visible_regions", []) if r in data["regions"]]
        data["visible_regions"] = vis

        if data.get("external_overlay"):
            return self._return_from_external(frame, trace)

        # 1. Inspect ALL currently visible regions before proposing tasks on any of them.
        if not vis:
            return self._inspect(None, frame)
        uninspected_vis = next((r for r in vis if not data["regions"][r]["inspected"]), None)
        if uninspected_vis is not None:
            trace["region"] = uninspected_vis
            return self._inspect(uninspected_vis, frame)

        # 2. Once every visible region on screen is inspected, propose tasks for each non-empty one.
        for r in vis:
            if not data["regions"][r]["controls"]:
                data["regions"][r]["proposed"] = True
        unproposed_vis = next((r for r in vis if not data["regions"][r].get("proposed", False)), None)
        if unproposed_vis is not None:
            return self._propose(unproposed_vis, frame)

        # 3. Select next task over the rootless graph using live visible_regions.
        trace["region"] = vis[0]
        vis_order = {r: idx for idx, r in enumerate(vis)}
        vis_set = set(vis)
        entry_depths = compute_entry_depths(data["regions"], data.get("entry_regions", []))
        band_size = 2
        visible_band = min((entry_depths[r] // band_size for r in vis if r in entry_depths), default=0)

        def _task_band(task: dict) -> int | float:
            rid = task["region_id"]
            if rid in entry_depths:
                return entry_depths[rid] // band_size
            return visible_band if rid in vis_set else float("inf")

        all_pending = self.store.pending_tasks()
        active_tid = data.get("active_task_id")
        dist_by_rid: dict[str, int | None] = {}
        runnable = []
        continuing_task = None
        for pending in all_pending:
            if pending.get("deferred_skip_pending"):
                if data["action_seq"] <= pending.get("deferred_skip_seq", 0) or (
                    vis == pending.get("deferred_skip_vis")
                    and _frames_identical(pending.get("deferred_skip_frame", ""), frame)
                ):
                    continue
                pending.pop("deferred_skip_pending", None)

            rid = pending["region_id"]
            if pending["id"] == active_tid and pending.get("continuation_region") in vis_set:
                continuing_task = pending
            elif rid not in vis_set:
                if rid not in dist_by_rid:
                    path = find_region_path(data["regions"], vis, rid)
                    dist_by_rid[rid] = len(path) if path else None
                if _nav_stalled(pending, dist_by_rid[rid]):
                    continue
            runnable.append(pending)

        if all_pending and not runnable:
            deferred = [t for t in all_pending if t.get("deferred_skip_pending")]
            if deferred:
                for task in deferred:
                    self.store.finish_task(task["id"], status="skipped", answer=task["deferred_skip_reason"])
                    if active_tid == task["id"]:
                        data["active_task_id"] = None
                self.store.save()
                trace["task"] = deferred[0]
                cause = "repeated_external_click" if deferred[0]["answer"] == _REPEATED_EXTERNAL_REASON else "model_skip"
                return {"status": "task_skipped", "task": deferred[0]["id"], "error": cause,
                        "calls_used": self.calls_used}

        setup_tasks = [t for t in runnable if _task_phase(t) == "setup"]
        normal_tasks = [t for t in runnable if _task_phase(t) == "normal"]
        # Choose the runnable phase and depth band before ranking by visibility and route.
        ready_tasks = setup_tasks or normal_tasks
        candidates = []
        if continuing_task is not None:
            candidates = [continuing_task]
        elif ready_tasks:
            min_band = min(_task_band(t) for t in ready_tasks)
            if (not setup_tasks and min_band >= 1 and (self.max_gap_audits is None or self.max_gap_audits > 0)
                    and not data.get("shallow_audit_done")):
                band0_rids = sorted(
                    rid for rid, depth in entry_depths.items()
                    if depth < band_size and data["regions"][rid].get("inspected")
                    and data["regions"][rid].get("controls")
                )
                if band0_rids:
                    result = self._audit_gaps(scope_regions=band0_rids)
                    if result["status"] != "audit_failed":
                        data["shallow_audit_done"] = True
                        self.store.save()
                    if (result["status"] == "audit_failed" or result.get("tasks_added")
                            or self.calls_used >= self.max_calls):
                        return result

            band_ready = [t for t in ready_tasks if _task_band(t) == min_band]
            active_task = next((t for t in band_ready if t["id"] == active_tid), None)
            if active_task is not None:
                # Continue the trip even when a peer's region becomes visible along the route.
                candidates = [active_task]
            else:
                vis_ready = sorted(
                    (t for t in band_ready if t["region_id"] in vis_set),
                    key=lambda t: vis_order[t["region_id"]],
                )
                candidates = vis_ready or sorted(
                    band_ready,
                    key=lambda t: (
                        distance if (distance := dist_by_rid[t["region_id"]]) is not None else float("inf")
                    ),
                )
        cleanup_ready = sorted(
            (t for t in runnable if _task_phase(t) == "cleanup"),
            # Prefer switched-away tabs, but co-visible peers can persist for cleanup tasks.
            key=lambda t: (
                t["id"] != active_tid,
                bool(t.get("deferred_while")) and set(t["deferred_while"]).issubset(vis_set),
                t["region_id"] not in vis_set,
                vis_order.get(t["region_id"], len(vis)),
            ),
        )
        candidates = candidates or cleanup_ready
        if all_pending and not candidates:
            data["active_task_id"] = None
            self.store.save()
            return {"status": "paused_navigation_stalled", "calls_used": self.calls_used}

        focus_rid = vis[0]
        if candidates:
            task = candidates[0]
        else:
            next_uninspected = next((
                r for r in data["regions"].values()
                if not r["inspected"] and not r.get("external")
                and find_region_path(data["regions"], vis, r["id"])
            ), None)
            if next_uninspected is None:
                result = self._audit_gaps()
                if result["status"] == "complete":
                    trace["tasks_added"] = 0
                return result
            task = {
                "id": "", "region_id": next_uninspected["id"], "control_id": None,
                "question": f"关闭当前弹窗或沿已知访问边前往未识别区块（{next_uninspected['id']} {next_uninspected['name']}）",
            }

        tid = task["id"]
        exec_rid = task.get("continuation_region")
        if exec_rid not in data["regions"]:
            exec_rid = task["region_id"]
        nav_path = []
        nav_dist_before = 0
        if exec_rid not in vis_set:
            nav_path = find_region_path(data["regions"], vis, exec_rid)
            nav_dist_before = len(nav_path) if nav_path else None
        act_focus = exec_rid if exec_rid in vis_set else focus_rid
        trace.update(task=task, nav_dist_before=nav_dist_before, cache_hit=False)
        if tid and self.enable_local_audit and task is not continuing_task:
            local_audit = self._audit_local_on_departure(focus_rid, vis_set, task, all_pending)
            if local_audit is not None:
                return local_audit

        remaining_calls = self.max_calls - self.calls_used
        cached = task.get("initial_action") if remaining_calls >= 1 else None
        can_check_cache = (bool(cached) and _task_phase(task) != "cleanup"
                           and exec_rid == task["region_id"] and exec_rid in vis_set)
        cache_hit = False
        if can_check_cache and cached.get("action") not in (None, "none"):
            coordinate = cached.get("coordinate") if self.android else normalize_action_coordinate(cached)
            proposed_frame = task.get("proposed_frame", "")
            prior_visibility = task.get("proposed_visible_regions")
            same_context = (prior_visibility == vis if prior_visibility is not None
                            else _frames_identical(proposed_frame, frame))
            limits = self.pointer_limits_fn(frame) if self.pointer_limits_fn else None
            target_error = (android_cache_action_error(cached, limits) if self.android
                            else pointer_target_error(cached, limits))
            if coordinate and same_context and not target_error:
                cache_hit = bool(self.anchor_check_fn(proposed_frame, frame, bbox=cached.get("bbox"),
                                                      coordinate=coordinate))
        history = task.get("history", [])
        exits, at_source = _matching_task_exits(history, frame)
        repeated_click = None
        if (exits and at_source and tid and nav_dist_before == 0 and act_focus == task["region_id"]
                and exits[-1].get("change") == "external"):
            repeated_click = partial(_repeats_external_click, data, task, exits)
            if cache_hit and repeated_click({**cached, "coordinate": coordinate}):
                cache_hit = False
        trace["cache_hit"] = cache_hit
        attempts_before = task.get("attempts", 0) if tid else None
        if attempts_before is not None and attempts_before >= self.max_task_attempts:
            self.store.finish_task(tid, status="skipped", answer="max_task_attempts_reached")
            if data.get("active_task_id") == tid:
                data["active_task_id"] = None
            self.store.save()
            return {"status": "task_skipped", "task": tid, "error": "max_task_attempts", "calls_used": self.calls_used}
        if not cache_hit and remaining_calls < 2:
            return {"status": "budget_exhausted", "task": tid, "calls_used": self.calls_used}

        if can_check_cache:
            task["initial_action"] = None
            self.store.save()

        trace["region"] = act_focus
        repeat_rejected = False
        if cache_hit:
            act = {**cached, "coordinate": coordinate}
        else:
            ctx = render_context(data, focus_region=act_focus, mode="act",
                                 task_region=task["region_id"], task_control=task.get("control_id"))
            if nav_dist_before != 0:
                dst_name = data["regions"].get(exec_rid, {}).get("name", "")
                ctx += f"\n\n导航提示：目标区块 [{exec_rid}] {dst_name} 当前不可见。"
                if nav_path:
                    hop = nav_path[0]
                    cid = hop["from_control"]
                    control_name = data["controls"].get(cid, {}).get("name") or "未登记名称"
                    ctx += (
                        f"\n已登记最短路径：{format_region_path(data, nav_path)}"
                        f"\n候选下一跳：from_region={hop['from_region']}，"
                        f"from_control={cid or '未登记 ID'} {control_name}，action={hop['action'] or '未登记'}。"
                        '若到达入口页后确认无法在当前画面建立进入目标所需的前置对象或状态，填 action="skip" 并在 reason 中说明原因。'
                    )
                else:
                    ctx += (
                        "从当前可见区块暂无已登记正向路径。若位于无出边弹窗或子页，"
                        "按活跃任务选择出口，以露出底层导航区块。"
                        '若确认目标无法到达或前置条件无法在当前画面建立，填 action="skip" 并在 reason 中说明原因。'
                    )
                ctx += (
                    "\n若为补齐活跃任务的必要前提而进入并填写了表单，先保存或确认使前提生效，再继续原任务。"
                    "仅在误入或只需只读查看时，用不提交的取消或返回离开表单。"
                )
            if history:
                ctx += _execution_feedback(history[-1])
            exit_frames = []
            if exits:
                exit_frames = [exits[-1]["before_frame"], exits[-1]["after_frame"]]
                ctx += (
                    f"\n\n本任务最近两次在目标区块对 {task['control_id']} 的同一操作均离开该界面，"
                    "两组动作前图彼此相似，后图也彼此相似，两次更新均未确认原问题的答案。"
                    "图1是当前画面，用于本步定位；图2和图3是最近一次这项操作的前图和后图，"
                    "供核对已有结果及当前条件是否发生变化。"
                )
                if repeated_click is not None:
                    ctx += "请选能取得不同证据的本地路径；若已有证据回答了原题选 none，若缺少可建立的前提选 skip 并说明原因。"
            act, err = self._ask("act", context=ctx, screenshots=[frame, *exit_frames], task=task,
                                 repeated_click=repeated_click)
            repeat_rejected = err == _REPEATED_EXTERNAL_CLICK
            if act is None and not repeat_rejected:
                if err == "budget_exhausted":
                    return {"status": "budget_exhausted", "task": tid, "calls_used": self.calls_used}
                if tid:
                    self.store.finish_task(tid, status="skipped", answer=f"act_failed: {err}")
                    data["active_task_id"] = None
                self.store.save()
                return {"status": "task_skipped", "task": tid, "error": err, "calls_used": self.calls_used}

        if repeat_rejected or act["action"] == "skip":
            reason = _REPEATED_EXTERNAL_REASON if repeat_rejected else act["reason"]
            if (tid and nav_dist_before == 0 and not task.get("deferred_skip_used")
                    and any(other["id"] != tid for other in self.store.pending_tasks())):
                task.update(
                    deferred_skip_used=True, deferred_skip_pending=True, deferred_skip_frame=frame,
                    deferred_skip_vis=list(vis), deferred_skip_reason=reason,
                    deferred_skip_seq=data["action_seq"],
                )
                task.pop("continuation_region", None)
                if data.get("active_task_id") == tid:
                    data["active_task_id"] = None
                self.store.save()
                if repeat_rejected:
                    trace["error"] = "repeated_external_click"
                return {"status": "task_deferred", "task": tid, "reason": reason,
                        "calls_used": self.calls_used}
            self.store.finish_task(tid, status="skipped", answer=reason)
            if data.get("active_task_id") == tid:
                data["active_task_id"] = None
            self.store.save()
            cause = "repeated_external_click" if repeat_rejected else "model_skip"
            return {"status": "task_skipped", "task": tid, "error": cause, "calls_used": self.calls_used}
        if act["action"] == "none":
            if tid:
                self.store.finish_task(tid, status="done", answer=act["reason"])
                data["active_task_id"] = None
            data["consecutive_stalled_tasks"] = 0
            self.store.save()
            return {"status": "task_done_no_action", "task": tid, "calls_used": self.calls_used}

        # A retry while choosing the action can spend the call needed for update.
        if self.calls_used >= self.max_calls:
            return {"status": "budget_exhausted", "task": tid, "calls_used": self.calls_used}

        if tid:
            data["active_task_id"] = tid
            self.store.save()
        return self._execute_and_settle(
            tid=tid, act_focus=act_focus, act=act, frame=frame, cache_hit=cache_hit,
            nav_dist_before=nav_dist_before, attempts_before=attempts_before, trace=trace,
        )

    def run(self, max_steps: int = 50) -> list[dict]:
        results = []
        stop = {
            "complete", "paused_unconfirmed_action", "paused_execution_failed", "paused_navigation_stalled",
            "inspect_failed", "propose_failed", "audit_failed",
            "external_return_failed", "budget_exhausted", "paused_window_unresponsive",
        }
        for _ in range(max_steps):
            result = self.step(refresh_saved_visibility=True)
            results.append(result)
            if result["status"] in stop or self.calls_used >= self.max_calls:
                break
        return results
