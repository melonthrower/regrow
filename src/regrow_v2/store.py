import json
import os
import re
from pathlib import Path


_SUFFIX = re.compile(r"(?:按钮|入口|图标|button|btn|icon)$")


def normalize_control_name(name: str) -> str:
    name = " ".join(name.lower().split())
    while match := _SUFFIX.search(name):
        base = name[:match.start()].rstrip()
        if not base:
            break
        name = base
    return name


class GraphStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if self.path.exists():
            with self.path.open(encoding="utf-8") as stream:
                self.data = json.load(stream)
            if "first_action_done" not in self.data:
                self.data["first_action_done"] = bool(self.data.get("entry_regions")) and any(
                    t.get("attempts") or t.get("status") != "pending" for t in self.data.get("tasks", {}).values())
            if "visible_regions" not in self.data:
                cur = self.data.get("current_region")
                self.data["visible_regions"] = [cur] if cur in self.data.get("regions", {}) else []
        else:
            self.data = {
                "regions": {}, "controls": {}, "tasks": {}, "visible_regions": [],
                "next_ids": {"r": 1, "c": 1, "t": 1}, "first_action_done": False,
            }
        self.data.setdefault("entry_regions", [])
        self.data.setdefault("action_seq", 0)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.urandom(12).hex()}.tmp")
        stream = tmp.open("x", encoding="utf-8")
        try:
            with stream:
                json.dump(self.data, stream, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def _alloc(self, prefix: str) -> str:
        number = self.data["next_ids"][prefix]
        self.data["next_ids"][prefix] = number + 1
        return f"{prefix}{number:04d}"

    def add_or_get_region(self, name: str, role: str = "", region_id: str | None = None) -> dict:
        regions = self.data["regions"]
        name = re.sub(r"^r\d{4}\s+", "", name.strip())
        role = role.strip()
        if region_id in regions:
            region = regions[region_id]
            if name:
                region["name"] = name
            if role:
                region["role"] = role
            region.setdefault("proposed", False)
            return region
        for region in regions.values():
            if region["name"].strip().casefold() == name.casefold():
                if role:
                    region["role"] = role
                region.setdefault("proposed", False)
                return region
        rid = self._alloc("r")
        regions[rid] = {
            "id": rid, "name": name, "role": role, "inspected": False, "proposed": False,
            "controls": [], "transitions": [],
        }
        return regions[rid]

    def merge_placeholder_region(self, drop_id: str, keep_id: str) -> None:
        regions = self.data["regions"]
        if drop_id == keep_id or drop_id not in regions or keep_id not in regions:
            return
        for r in regions.values():
            dedup = {}
            for edge in r["transitions"]:
                to_rid = keep_id if edge["to_region"] == drop_id else edge["to_region"]
                if to_rid != r["id"]:
                    key = (edge["from_control"], edge.get("action", ""), to_rid)
                    dedup.setdefault(key, {**edge, "to_region": to_rid})
            r["transitions"] = list(dedup.values())
        for key in ("visible_regions", "entry_regions"):
            self.data[key] = list(dict.fromkeys(
                keep_id if rid == drop_id else rid for rid in self.data.get(key, [])
            ))
        if not regions[drop_id]["controls"]:
            for task in self.data["tasks"].values():
                if task.get("continuation_region") == drop_id:
                    if task["region_id"] == keep_id:
                        task.pop("continuation_region")
                    else:
                        task["continuation_region"] = keep_id
            del regions[drop_id]

    def add_or_merge_control(
        self, region_id: str, name: str, *, features: str = "", usage: str = "",
        parameters: dict | None = None, conditions: list[str] | None = None,
        bbox: list[int] | None = None, control_id: str | None = None, replace_conditions: bool = False,
        replace_usage: bool = False,
    ) -> dict:
        controls = self.data["controls"]
        existing = controls.get(control_id)
        if existing is None:
            members = self.data["regions"][region_id]["controls"]
            normalized = normalize_control_name(name)
            for cid in members:
                candidate = controls[cid]
                if normalize_control_name(candidate["name"]) == normalized:
                    existing = candidate
                    break
        merged_conditions = existing["conditions"] if existing is not None and not replace_conditions else []
        keys = {c.strip().rstrip("。.;；") for c in merged_conditions}
        for condition in conditions or []:
            condition = condition.strip()
            key = condition.rstrip("。.;；")
            if condition and key not in keys:
                merged_conditions.append(condition)
                keys.add(key)

        if existing is None:
            cid = self._alloc("c")
            controls[cid] = {
                "id": cid, "region_id": region_id, "name": name.strip(),
                "features": features.strip(), "usage": usage.strip(),
                "parameters": dict(parameters or {}),
                "conditions": merged_conditions, "bbox": bbox,
            }
            members.append(cid)
            return controls[cid]

        existing["conditions"] = merged_conditions
        if features.strip():
            existing["features"] = features.strip()
        renamed = control_id is not None and name.strip() and name.strip() != existing["name"]
        if renamed:
            existing["name"] = name.strip()
        new_usage, old_usage = usage.strip(), existing["usage"].strip()
        if new_usage:
            if replace_usage or renamed or not old_usage or old_usage in new_usage:
                existing["usage"] = new_usage
            elif new_usage not in old_usage:
                existing["usage"] = f"{old_usage}；{new_usage}"
        if bbox:
            existing["bbox"] = bbox
        params = existing["parameters"]
        for key, value in (parameters or {}).items():
            if isinstance(value, list):
                previous = params.get(key)
                merged = []
                for item in (previous if isinstance(previous, list) else []) + value:
                    if item not in merged:
                        merged.append(item)
                value = merged
            params[key] = value
        return existing

    def add_transition(
        self, from_region: str, from_control: str | None, to_region: str, *,
        action: str = "", note: str = "",
    ) -> None:
        regions = self.data["regions"]
        if from_region == to_region or from_region not in regions or to_region not in regions:
            return
        edges = regions[from_region]["transitions"]
        if note == "return":
            for e in edges.copy():
                if e.get("note") == note and e["to_region"] == to_region and e["action"] == action:
                    if from_control is None and e["from_control"] is not None:
                        return
                    if from_control is not None and e["from_control"] is None:
                        edges.remove(e)
        if any(e["from_control"] == from_control and e["action"] == action and e["to_region"] == to_region for e in edges):
            return
        edges.append({
            "from_control": from_control, "to_region": to_region, "action": action, "note": note,
        })

    def add_task(self, region_id: str, question: str, control_id: str | None = None, *,
                 phase: str = "normal", defer: bool | None = None, deferred_while: list[str] | None = None,
                 initial_action: dict | None = None, proposed_frame: str = "") -> dict:
        question = question.strip()
        for task in self.pending_tasks(region_id):
            if task["control_id"] == control_id and task["question"] == question:
                return task
        # Newly discovered work invalidates an earlier empty audit even under the same scope.
        self.data.pop("gap_audits_complete", None)
        self.data.pop("gap_audit_scope", None)
        if defer is True and phase == "normal":
            phase = "cleanup"
        tid = self._alloc("t")
        task = {
            "id": tid, "region_id": region_id, "control_id": control_id,
            "question": question, "phase": phase, "defer": phase == "cleanup",
            "deferred_while": list(deferred_while or []),
            "status": "pending", "answer": "",
            "initial_action": initial_action, "proposed_frame": proposed_frame,
        }
        if initial_action is not None:
            task["proposed_visible_regions"] = list(self.data["visible_regions"])
        self.data["tasks"][tid] = task
        return task

    def finish_task(self, task_id: str, status: str = "done", answer: str = "") -> None:
        task = self.data["tasks"].get(task_id)
        if task is not None:
            task.update(status=status, answer=answer)
            for key in (
                "continuation_region", "continuation_steps", "deferred_skip_pending",
                "deferred_skip_frame", "deferred_skip_vis", "deferred_skip_reason", "deferred_skip_seq",
            ):
                task.pop(key, None)

    def pending_tasks(self, region_id: str | None = None) -> list[dict]:
        return [
            task for task in self.data["tasks"].values()
            if task["status"] == "pending" and (region_id is None or task["region_id"] == region_id)
        ]
