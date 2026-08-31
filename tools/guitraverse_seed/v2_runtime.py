"""Exact, on-demand selections from the frozen v2 seed inventory.

This module deliberately plans *which* declared records belong to one run.  It
does not turn capability text into new data, nor does it treat the historical
full v2 development snapshot as a runtime input.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Mapping, Sequence
import uuid

from .contracts import TraversalSeedDataset, TraversalSeedObject
from .manifest_v2 import load_v2_manifest
from .runtime_apps import dataset_id_for_runtime_app


SEED_PLAN_SCHEMA = "guitraverse.seed_plan.v1"
_NO_OBJECT_DATASETS = frozenset({
    "miniwob", "simple_gallery", "simple_sms", "vlc", "retro_music",
})


def build_traversal_seed_plan(
    manifest_path: str | Path,
    *,
    base_snapshot: str,
    app_id: str,
) -> dict[str, Any]:
    """Select one app's declared traversal dataset and required shared data."""
    profile, digest = _profile_and_digest(manifest_path)
    dataset_id = dataset_id_for_runtime_app(app_id)
    selected = _select_traversal_objects(profile, dataset_id)
    return _make_plan(
        base_snapshot=base_snapshot,
        manifest_digest=digest,
        apps=[app_id],
        datasets=[dataset_id],
        objects=selected,
        scenario_delta=None,
    )


def build_collection_seed_plan(
    manifest_path: str | Path,
    *,
    base_snapshot: str,
    capability_refs: Sequence[Mapping[str, Any]],
    scenario_delta: Any = None,
) -> dict[str, Any]:
    """Select only the object IDs explicitly declared by instruction refs.

    A capability may carry ``seed_objects`` in its immutable authority record.
    The runner copies that list into the hydrated ref; neither this function nor
    a model may infer extra records from capability wording.
    """
    profile, digest = _profile_and_digest(manifest_path)
    selected: dict[str, tuple[str, TraversalSeedObject]] = {}
    apps: set[str] = set()
    datasets: set[str] = set()
    for index, ref in enumerate(capability_refs):
        if not isinstance(ref, Mapping):
            raise ValueError(f"capability_refs[{index}] must be an object")
        app_id = _required_text(ref.get("app_id"), f"capability_refs[{index}].app_id")
        apps.add(app_id)
        dataset_id = dataset_id_for_runtime_app(app_id)
        datasets.add(dataset_id)
        object_ids = ref.get("seed_objects")
        if object_ids is None:
            continue
        if not isinstance(object_ids, list) or not object_ids:
            raise ValueError(
                f"capability_refs[{index}] must declare non-empty seed_objects")
        for raw_seed_id in object_ids:
            seed_id = _required_text(raw_seed_id, "seed_objects entry")
            object_dataset_id, obj = _object_for_app(
                profile, dataset_id, seed_id)
            selected[obj.seed_id] = (object_dataset_id, obj)
    delta_payload = _scenario_payload(scenario_delta)
    return _make_plan(
        base_snapshot=base_snapshot,
        manifest_digest=digest,
        apps=sorted(apps),
        datasets=sorted(datasets),
        objects=list(selected.values()),
        scenario_delta=delta_payload,
    )


def write_seed_plan(path: str | Path, plan: Mapping[str, Any]) -> Path:
    """Persist a self-digested plan for environment provenance."""
    validated = _validate_plan(plan)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(
        json.dumps(validated, ensure_ascii=False, sort_keys=True, indent=2),
        encoding="utf-8",
    )
    temporary.replace(output)
    return output


def load_seed_plan(path: str | Path) -> dict[str, Any]:
    """Load a plan only when its content still matches its declared digest."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"unable to load seed plan: {exc}") from exc
    if not isinstance(value, Mapping):
        raise ValueError("seed plan root must be an object")
    return _validate_plan(value)


def apply_seed_plan(
    plan: Mapping[str, Any],
    device: Any,
    *,
    expected_snapshot: str,
    environment: Any = None,
    dataset_adapters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply declared records and read them back before any GUI runtime starts.

    A dataset without a registered adapter is a hard setup failure rather than
    permission to fall back to the old full snapshot.
    """
    validated = _validate_plan(plan)
    if validated["base_snapshot"] != expected_snapshot:
        raise ValueError("seed plan base_snapshot does not match the live snapshot")
    adapters = _default_dataset_adapters()
    adapters.update(dict(dataset_adapters or {}))
    grouped: dict[str, list[dict[str, Any]]] = {
        dataset_id: [] for dataset_id in validated["datasets"]
    }
    for item in validated["objects"]:
        grouped.setdefault(item["dataset_id"], []).append(item)
    items = []
    dataset_checks = []
    for dataset_id, objects in grouped.items():
        if not objects and dataset_id not in _NO_OBJECT_DATASETS:
            dataset_checks.append({"dataset_id": dataset_id, "ok": True})
            continue
        adapter = adapters.get(dataset_id)
        if adapter is None:
            raise ValueError(
                f"no on-demand injector is registered for dataset {dataset_id!r}")
        outcomes = list(adapter(objects, device, environment))
        if len(outcomes) != len(objects) or not all(isinstance(value, bool) for value in outcomes):
            raise ValueError(f"{dataset_id!r} injector must return one boolean per object")
        dataset_checks.append({
            "dataset_id": dataset_id,
            "ok": all(outcomes) if objects else True,
        })
        items.extend({
            "dataset_id": item["dataset_id"],
            "seed_id": item["seed_id"],
            "ok": ok,
        } for item, ok in zip(objects, outcomes))
    return {
        "schema": "guitraverse.seed_setup.v1",
        "base_snapshot": validated["base_snapshot"],
        "manifest_digest": validated["manifest_digest"],
        "digest": validated["digest"],
        "ok": all(item["ok"] for item in items) and all(
            item["ok"] for item in dataset_checks),
        "items": items,
        "dataset_checks": dataset_checks,
    }


def _profile_and_digest(path: str | Path) -> tuple[Any, str]:
    manifest = Path(path).expanduser().resolve()
    if not manifest.is_file():
        raise ValueError(f"v2 manifest does not exist: {manifest}")
    return load_v2_manifest(manifest), hashlib.sha256(manifest.read_bytes()).hexdigest()


def _select_traversal_objects(
    profile: Any, dataset_id: str,
) -> list[tuple[str, TraversalSeedObject]]:
    apps = _datasets(profile.app_datasets)
    if dataset_id not in apps:
        raise ValueError(f"v2 manifest has no traversal dataset for {dataset_id!r}")
    dataset = apps[dataset_id]
    if not dataset.reference_only:
        return [(dataset.dataset_id, item) for item in dataset.objects]
    return [
        _resolve_reference(profile, dataset, item)
        for item in dataset.objects
    ]


def _object_for_app(
    profile: Any,
    dataset_id: str,
    seed_id: str,
) -> tuple[str, TraversalSeedObject]:
    apps = _datasets(profile.app_datasets)
    if dataset_id not in apps:
        raise ValueError(f"v2 manifest has no dataset for {dataset_id!r}")
    dataset = apps[dataset_id]
    ref_dataset, ref_object = _find_object(dataset, seed_id)
    if not dataset.reference_only:
        return ref_dataset.dataset_id, ref_object
    resolved_dataset, resolved_object = _resolve_reference(profile, dataset, ref_object)
    return resolved_dataset, resolved_object


def _resolve_reference(
    profile: Any,
    dataset: TraversalSeedDataset,
    reference: TraversalSeedObject,
) -> tuple[str, TraversalSeedObject]:
    target_id = _plain(dict(reference.data).get("shared_seed_id"))
    if not isinstance(target_id, str):
        raise ValueError(f"{dataset.dataset_id} reference has no shared_seed_id")
    for shared in profile.shared_datasets:
        for item in shared.objects:
            if item.seed_id == target_id:
                return shared.dataset_id, item
    raise ValueError(f"{dataset.dataset_id} reference targets unknown {target_id!r}")


def _find_object(
    dataset: TraversalSeedDataset,
    seed_id: str,
) -> tuple[TraversalSeedDataset, TraversalSeedObject]:
    for item in dataset.objects:
        if item.seed_id == seed_id:
            return dataset, item
    raise ValueError(f"{seed_id!r} is not declared for dataset {dataset.dataset_id!r}")


def _datasets(values: Sequence[TraversalSeedDataset]) -> dict[str, TraversalSeedDataset]:
    return {item.dataset_id: item for item in values}


def _make_plan(
    *,
    base_snapshot: str,
    manifest_digest: str,
    apps: Sequence[str],
    datasets: Sequence[str],
    objects: Sequence[tuple[str, TraversalSeedObject]],
    scenario_delta: Mapping[str, Any] | None,
) -> dict[str, Any]:
    snapshot = _required_text(base_snapshot, "base_snapshot")
    entries = [
        {
            "dataset_id": dataset_id,
            "seed_id": item.seed_id,
            "display_name": item.display_name,
            "shape_tags": list(item.shape_tags),
            "data": _plain(dict(item.data)),
            "content": _concrete_content(dataset_id, item),
        }
        for dataset_id, item in objects
    ]
    entries.sort(key=lambda item: (item["dataset_id"], item["seed_id"]))
    payload: dict[str, Any] = {
        "schema": SEED_PLAN_SCHEMA,
        "base_snapshot": snapshot,
        "manifest_digest": manifest_digest,
        "apps": sorted(set(apps)),
        "datasets": sorted(set(datasets)),
        "objects": entries,
        "scenario_delta_digest": (
            str(scenario_delta["digest"]) if scenario_delta is not None else ""
        ),
        "scenario_delta": scenario_delta,
    }
    payload["digest"] = _digest(payload)
    return payload


def _scenario_payload(value: Any) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        payload = dict(value)
    else:
        payload = {
            "schema": getattr(value, "schema", ""),
            "task_id": getattr(value, "task_id", ""),
            "base_snapshot": getattr(value, "base_snapshot", ""),
            "mutations": [vars(item) for item in getattr(value, "mutations", ())],
            "assertions": [vars(item) for item in getattr(value, "assertions", ())],
            "digest": getattr(value, "digest", ""),
        }
    digest = payload.get("digest")
    if not isinstance(digest, str) or len(digest) != 64:
        raise ValueError("scenario delta must carry a 64-character digest")
    return _plain(payload)


def _validate_plan(value: Mapping[str, Any]) -> dict[str, Any]:
    plan = _plain(dict(value))
    expected_fields = {
        "schema", "base_snapshot", "manifest_digest", "apps", "objects",
        "datasets", "scenario_delta_digest", "scenario_delta", "digest",
    }
    if set(plan) != expected_fields:
        raise ValueError("seed plan fields must match schema v1 exactly")
    if plan["schema"] != SEED_PLAN_SCHEMA:
        raise ValueError("unsupported seed plan schema")
    _required_text(plan["base_snapshot"], "base_snapshot")
    if (
        not isinstance(plan["datasets"], list)
        or not plan["datasets"]
        or any(not isinstance(item, str) or not item for item in plan["datasets"])
        or len(set(plan["datasets"])) != len(plan["datasets"])
    ):
        raise ValueError("seed plan datasets must be a unique non-empty string list")
    for field in ("manifest_digest", "digest"):
        if not isinstance(plan[field], str) or len(plan[field]) != 64:
            raise ValueError(f"seed plan {field} must be a SHA-256 digest")
    if _digest({key: value for key, value in plan.items() if key != "digest"}) != plan["digest"]:
        raise ValueError("seed plan digest mismatch")
    return plan


def _digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _plain(value: Any) -> Any:
    if isinstance(value, tuple):
        if all(isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str) for item in value):
            return {key: _plain(item) for key, item in value}
        return [_plain(item) for item in value]
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    return value


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _concrete_content(dataset_id: str, item: TraversalSeedObject) -> dict[str, Any]:
    data = _plain(dict(item.data))
    if dataset_id == "shared_files":
        content = dict(data)
        kind = _required_text(content.get("kind"), f"{item.seed_id}.kind")
        if kind == "text":
            content["text"] = item.display_name + "\n"
        elif kind in {"pdf", "image", "video"}:
            content["label"] = item.display_name
        return content
    if dataset_id != "broccoli":
        return data
    category = _required_text(data.get("category"), f"{item.seed_id}.category")
    ingredient_count = data.get("ingredients")
    if not isinstance(ingredient_count, int) or ingredient_count < 1:
        raise ValueError(f"{item.seed_id}.ingredients must be a positive integer")
    return {
        "title": item.display_name,
        "description": f"A {category} recipe with {ingredient_count} ingredients.",
        "servings": "2 servings",
        "ingredients": f"{ingredient_count} ingredients",
        "directions": f"Prepare the {category} recipe and serve.",
        "favorite": int("favorite" in item.shape_tags),
    }


def _apply_sms(
    objects: Sequence[Mapping[str, Any]], device: Any, _environment: Any,
) -> list[bool]:
    outcomes = []
    for item in objects:
        data = item["content"]
        sender = _required_text(data.get("sender"), f"{item['seed_id']}.sender")
        body = _required_text(data.get("body"), f"{item['seed_id']}.body")
        device.run("emu", "sms", "send", sender, body, timeout=30, check=True)
        observed = device.run(
            "shell", "content", "query", "--uri", "content://sms/inbox",
            "--projection", "address:body", timeout=30, check=True,
        )
        outcomes.append(_sms_row_contains(str(observed), sender, body))
    return outcomes


def _apply_broccoli(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    if environment is None or getattr(environment, "_aw_env", None) is None:
        raise ValueError("broccoli injection requires an attached AndroidWorld environment")
    try:
        from android_world.task_evals.single.recipe import _RecipeApp
        from android_world.task_evals.utils.sqlite_schema_utils import Recipe
    except ImportError as exc:
        raise ValueError("broccoli injection requires the AndroidWorld seed adapter") from exc
    app = _RecipeApp({})
    app._clear_db(environment._aw_env)
    rows = [Recipe(**dict(item["content"])) for item in objects]
    app.add_rows(rows, environment._aw_env)
    observed = app.list_rows(environment._aw_env)
    return [
        any(
            row.title == expected.title
            and row.description == expected.description
            and row.servings == expected.servings
            and row.ingredients == expected.ingredients
            and row.directions == expected.directions
            and row.favorite == expected.favorite
            for row in observed
        )
        for expected in rows
    ]


def _default_dataset_adapters() -> dict[str, Any]:
    """The literal v2 dataset set; each handler owns its native storage tier."""
    return {
        "markor": _apply_markor,
        "clipper": _apply_clipper,
        "simple_calendar": _apply_simple_calendar,
        "tasks_org": _apply_tasks_org,
        "simple_draw": _apply_simple_draw,
        "audio_recorder": _apply_audio_recorder,
        "pro_expense": _apply_pro_expense,
        "broccoli": _apply_broccoli,
        "osmand": _apply_osmand,
        "open_tracks": _apply_open_tracks,
        "joplin": _apply_joplin,
        "miniwob": _no_data_adapter("miniwob"),
        "simple_gallery": _no_data_adapter("simple_gallery"),
        "simple_sms": _no_data_adapter("simple_sms"),
        "vlc": _no_data_adapter("vlc"),
        "retro_music": _no_data_adapter("retro_music"),
        "sms": _apply_sms,
        "shared_files": _apply_shared_files,
    }


def _require_androidworld(environment: Any, dataset_id: str) -> Any:
    aw_env = getattr(environment, "_aw_env", None) if environment is not None else None
    if aw_env is None:
        raise ValueError(
            f"{dataset_id} injection requires an attached AndroidWorld environment")
    return aw_env


def _no_data_adapter(dataset_id: str) -> Any:
    return lambda objects, device, environment: _apply_no_data_app(
        dataset_id, objects, device, environment)


def _apply_no_data_app(
    dataset_id: str,
    objects: Sequence[Mapping[str, Any]], device: Any, _environment: Any,
) -> list[bool]:
    if objects:
        raise ValueError("no-data app adapter received unexpected objects")
    from .runtime_apps import package_for_dataset
    package = package_for_dataset(dataset_id)
    output = device.run("shell", "pm", "path", package, timeout=30, check=True)
    if "package:" not in str(output):
        raise ValueError(f"no-data app package is not installed: {package}")
    return []


def _apply_markor(
    objects: Sequence[Mapping[str, Any]], device: Any, _environment: Any,
) -> list[bool]:
    results = []
    for item in objects:
        data = dict(item["data"])
        folder = _safe_filename(data.get("folder"), f"{item['seed_id']}.folder")
        name = _safe_filename(item["seed_id"], "seed_id") + ".md"
        remote = f"/sdcard/Documents/Markor/{folder}/{name}"
        text = "# " + str(item["display_name"]) + "\n\n" + _required_text(
            data.get("text"), f"{item['seed_id']}.text") + "\n"
        results.append(_push_text_and_readback(device, remote, text))
    return results


def _apply_clipper(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "clipper")
    try:
        from android_world.env import adb_utils
    except ImportError as exc:
        raise ValueError("clipper injection requires the AndroidWorld adapter") from exc
    results = []
    for item in objects:
        text = _required_text(item["data"].get("text"), f"{item['seed_id']}.text")
        adb_utils.set_clipboard_contents(text, aw_env.controller)
        results.append(adb_utils.get_clipboard_contents(aw_env.controller) == text)
    return results


def _apply_simple_calendar(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "simple_calendar")
    try:
        from android_world.task_evals.single.calendar import calendar_utils
        from android_world.task_evals.utils import sqlite_schema_utils
    except ImportError as exc:
        raise ValueError("calendar injection requires the AndroidWorld adapter") from exc
    now = int(time.time())
    rows = []
    for item in objects:
        data = dict(item["data"])
        relative_day = data.get("relative_day", 0)
        if not isinstance(relative_day, int):
            raise ValueError(f"{item['seed_id']}.relative_day must be an integer")
        start = now + relative_day * 86400 + 12 * 3600
        rows.append(sqlite_schema_utils.CalendarEvent(
            start_ts=start,
            end_ts=start + 3600,
            title=str(item["display_name"]),
            repeat_interval=1 if data.get("recurrence") == "weekly" else 0,
            repeat_rule=1 if data.get("recurrence") == "weekly" else 0,
        ))
    calendar_utils.clear_calendar_db(aw_env)
    calendar_utils.add_events(rows, aw_env)
    from android_world.task_evals.utils import sqlite_utils
    observed = sqlite_utils.get_rows_from_remote_device(
        calendar_utils.EVENTS_TABLE,
        calendar_utils.DB_PATH,
        sqlite_schema_utils.CalendarEvent,
        aw_env,
    )
    return [any(row.title == expected.title for row in observed) for expected in rows]


def _apply_tasks_org(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "tasks_org")
    try:
        from android_world.task_evals.information_retrieval import task_app_utils
        from android_world.task_evals.utils import sqlite_schema_utils
    except ImportError as exc:
        raise ValueError("tasks injection requires the AndroidWorld adapter") from exc
    rows = []
    for item in objects:
        shapes = set(item["shape_tags"])
        rows.append(sqlite_schema_utils.Task(
            title=str(item["display_name"]),
            importance=3 if "priority" in shapes else 0,
            completed=1 if "complete" in shapes else 0,
            remoteId=uuid.uuid4().hex,
        ))
    task_app_utils.clear_task_db(aw_env)
    task_app_utils.add_tasks(rows, aw_env)
    observed = task_app_utils.list_rows(aw_env)
    return [any(row.title == expected.title for row in observed) for expected in rows]


def _apply_simple_draw(
    objects: Sequence[Mapping[str, Any]], device: Any, _environment: Any,
) -> list[bool]:
    color_map = {
        "blue": "#2e5d9f", "red": "#a94848", "green": "#4d8c57",
        "yellow": "#b99a32", "white": "#eeeeee",
    }
    outcomes = []
    for item in objects:
        data = dict(item["data"])
        relative = _safe_device_path(data.get("path"), item["seed_id"])
        remote = "/sdcard/" + relative
        with tempfile.TemporaryDirectory(prefix="guitraverse_draw_") as directory:
            local = Path(directory) / Path(relative).name
            from .shared_v1 import _make_image
            _make_image(local, str(item["display_name"]), color_map.get(str(data.get("color")), "#385170"))
            device.run("shell", "mkdir", "-p", remote.rsplit("/", 1)[0], timeout=30, check=True)
            device.push(local, remote)
            digest = hashlib.sha256(local.read_bytes()).hexdigest()
        outcomes.append(_sha256sum_matches(
            str(device.run("shell", "sha256sum", remote, timeout=30, check=True)), digest))
    return outcomes


def _apply_audio_recorder(
    objects: Sequence[Mapping[str, Any]], device: Any, _environment: Any,
) -> list[bool]:
    try:
        from pydub import AudioSegment
    except ImportError as exc:
        raise ValueError("audio recorder injection requires pydub and ffmpeg") from exc
    outcomes = []
    for item in objects:
        data = dict(item["data"])
        remote = "/sdcard/" + _safe_device_path(data.get("path"), item["seed_id"])
        duration = int(data["duration_seconds"]) * 1000
        with tempfile.TemporaryDirectory(prefix="guitraverse_recorder_") as directory:
            local = Path(directory) / Path(remote).name
            AudioSegment.silent(duration=duration).export(local, format="ipod")
            device.run("shell", "mkdir", "-p", remote.rsplit("/", 1)[0], timeout=30, check=True)
            device.push(local, remote)
            digest = hashlib.sha256(local.read_bytes()).hexdigest()
        outcomes.append(_sha256sum_matches(
            str(device.run("shell", "sha256sum", remote, timeout=30, check=True)), digest))
        device.run(
            "shell", "am", "broadcast", "-a",
            "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d",
            f"file://{remote}", timeout=30, check=False,
        )
    return outcomes


def _apply_pro_expense(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "pro_expense")
    try:
        from android_world.task_evals.single import expense
        from android_world.task_evals.utils import sqlite_schema_utils, sqlite_utils
    except ImportError as exc:
        raise ValueError("expense injection requires the AndroidWorld adapter") from exc
    category_ids = {
        "food": 3, "transit": 7, "supplies": 1, "archive": 1,
        "media": 6, "routes": 7, "notes": 1, "empty": 1,
    }
    rows = [
        sqlite_schema_utils.Expense(
            name=str(item["display_name"]),
            amount=int(item["data"]["amount_cents"]),
            category=category_ids.get(str(item["data"].get("category")), 1),
            note=str(item["data"].get("category") or ""),
        )
        for item in objects
    ]
    sqlite_utils.delete_all_rows_from_table(
        expense._TABLE_NAME, expense._DB_PATH, aw_env, expense._APP_NAME)
    sqlite_utils.insert_rows_to_remote_db(
        rows, expense._DB_KEY, expense._TABLE_NAME, expense._DB_PATH,
        expense._APP_NAME, aw_env)
    observed = sqlite_utils.get_rows_from_remote_device(
        expense._TABLE_NAME, expense._DB_PATH, sqlite_schema_utils.Expense, aw_env)
    return [
        any(row.name == expected.name and row.amount == expected.amount for row in observed)
        for expected in rows
    ]


def _apply_osmand(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "osmand")
    try:
        from android_world.task_evals.single.osmand import OsmAndMarker
        from android_world.task_evals.utils import sqlite_schema_utils
    except ImportError as exc:
        raise ValueError("OsmAnd injection requires the AndroidWorld adapter") from exc
    app = OsmAndMarker({"location": "Balzers, Liechtenstein"})
    app._clear_db(aw_env)
    rows = [
        sqlite_schema_utils.OsmAndMapMarker(
            marker_id=str(item["data"]["marker_id"]),
            marker_lat=float(item["data"]["latitude"]),
            marker_lon=float(item["data"]["longitude"]),
            marker_description=str(item["data"]["serialized_description"]),
            group_name=str(item["data"]["group_name"]),
            group_key=item["data"].get("group_key"),
            marker_next_key=item["data"].get("marker_next_key"),
            title=str(item["display_name"]),
        )
        for item in objects
    ]
    app.add_rows(rows, aw_env)
    observed = app.list_rows(aw_env)
    return [any(row.marker_id == expected.marker_id for row in observed) for expected in rows]


def _apply_open_tracks(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "open_tracks")
    try:
        from android_world.task_evals.information_retrieval import activity_app_utils
        from android_world.task_evals.utils import sqlite_schema_utils
    except ImportError as exc:
        raise ValueError("OpenTracks injection requires the AndroidWorld adapter") from exc
    now = int(time.time() * 1000)
    rows = []
    for index, item in enumerate(objects):
        duration = int(item["data"]["duration_minutes"]) * 60 * 1000
        distance = float(item["data"]["distance_meters"])
        start = now - (index + 1) * 86400000
        rows.append(sqlite_schema_utils.SportsActivity(
            name=str(item["display_name"]),
            category="walking",
            activity_type="walking",
            totaldistance=distance,
            starttime=start,
            stoptime=start + duration,
            totaltime=duration,
            movingtime=duration,
            avgspeed=distance / max(duration / 1000.0, 1.0),
            avgmovingspeed=distance / max(duration / 1000.0, 1.0),
        ))
    activity_app_utils.clear_db(aw_env)
    activity_app_utils._add_activities(rows, aw_env)
    observed = activity_app_utils.list_rows(aw_env)
    return [any(row.name == expected.name for row in observed) for expected in rows]


def _apply_joplin(
    objects: Sequence[Mapping[str, Any]], _device: Any, environment: Any,
) -> list[bool]:
    aw_env = _require_androidworld(environment, "joplin")
    try:
        from android_world.task_evals.information_retrieval import joplin_app_utils
    except ImportError as exc:
        raise ValueError("Joplin injection requires the AndroidWorld adapter") from exc
    joplin_app_utils.clear_dbs(aw_env)
    folders: dict[str, str] = {}
    rows = []
    for item in objects:
        data = dict(item["data"])
        title = str(item["display_name"])
        body = title + "\n"
        rows.append(joplin_app_utils.create_note(
            str(data["folder"]), title, body, folders, aw_env,
            is_todo=bool(data.get("todo")),
            todo_completed="complete" in set(item["shape_tags"]),
        ))
    joplin_app_utils.add_notes(rows, aw_env)
    observed = joplin_app_utils.list_notes(aw_env)
    return [any(row.title == expected.title for row in observed) for expected in rows]


def _apply_shared_files(
    objects: Sequence[Mapping[str, Any]], device: Any, environment: Any,
) -> list[bool]:
    outcomes = []
    for item in objects:
        content = dict(item["content"])
        relative = _safe_device_path(content.get("path"), item["seed_id"])
        kind = _required_text(content.get("kind"), f"{item['seed_id']}.kind")
        remote = "/sdcard/" + relative
        if kind == "audio":
            outcomes.append(_apply_audio(content, remote, device, environment))
            continue
        if kind == "video":
            outcomes.append(_apply_video(content, remote, device, environment))
            continue
        with tempfile.TemporaryDirectory(prefix="guitraverse_seed_plan_") as directory:
            local = Path(directory) / Path(relative).name
            if kind == "text":
                local.write_text(
                    _required_text(content.get("text"), f"{item['seed_id']}.text"),
                    encoding="utf-8",
                )
            elif kind == "pdf":
                from .shared_v1 import _make_pdf
                _make_pdf(local, _required_text(content.get("label"), f"{item['seed_id']}.label"))
            elif kind == "image":
                from .shared_v1 import _make_image
                _make_image(
                    local,
                    _required_text(content.get("label"), f"{item['seed_id']}.label"),
                    "#385170",
                )
            else:
                raise ValueError(f"unsupported shared file kind: {kind!r}")
            device.run("shell", "mkdir", "-p", remote.rsplit("/", 1)[0], timeout=30, check=True)
            device.push(local, remote)
            expected_digest = hashlib.sha256(local.read_bytes()).hexdigest()
        observed = device.run("shell", "sha256sum", remote, timeout=30, check=True)
        outcomes.append(_sha256sum_matches(str(observed), expected_digest))
        device.run(
            "shell", "am", "broadcast", "-a",
            "android.intent.action.MEDIA_SCANNER_SCAN_FILE", "-d",
            f"file://{remote}", timeout=30, check=False,
        )
    return outcomes


def _apply_audio(
    content: Mapping[str, Any], remote: str, device: Any, environment: Any,
) -> bool:
    if environment is None or getattr(environment, "_aw_env", None) is None:
        raise ValueError("audio injection requires an attached AndroidWorld environment")
    try:
        from android_world.task_evals.utils import user_data_generation
    except ImportError as exc:
        raise ValueError("audio injection requires the AndroidWorld media adapter") from exc
    title = _required_text(content.get("title"), "audio.title")
    artist = _required_text(content.get("artist"), "audio.artist")
    duration = content.get("duration_seconds")
    if not isinstance(duration, int) or duration < 1:
        raise ValueError("audio.duration_seconds must be a positive integer")
    user_data_generation.write_mp3_file_to_device(
        remote, environment._aw_env, artist=artist, title=title,
        duration_milliseconds=duration * 1000,
    )
    observed = device.run(
        "shell", "content", "query", "--uri", "content://media/external/audio/media",
        "--projection", "_display_name:title:artist", timeout=30, check=True,
    )
    return _media_row_contains(str(observed), Path(remote).name, title, artist)


def _apply_video(
    content: Mapping[str, Any], remote: str, device: Any, environment: Any,
) -> bool:
    if environment is None or getattr(environment, "_aw_env", None) is None:
        raise ValueError("video injection requires an attached AndroidWorld environment")
    try:
        from android_world.task_evals.utils import user_data_generation
    except ImportError as exc:
        raise ValueError("video injection requires the AndroidWorld media adapter") from exc
    user_data_generation.write_video_file_to_device(
        Path(remote).name,
        remote.rsplit("/", 1)[0],
        environment._aw_env,
        messages=[_required_text(content.get("label"), "video.label")],
    )
    observed = device.run(
        "shell", "content", "query", "--uri", "content://media/external/video/media",
        "--projection", "_display_name", timeout=30, check=True,
    )
    return Path(remote).name in str(observed)


def _safe_device_path(value: Any, label: str) -> str:
    path = _required_text(value, f"{label}.path")
    if not path.isascii() or path.startswith("/") or "\\" in path:
        raise ValueError(f"{label}.path must be a relative ASCII POSIX path")
    parts = path.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError(f"{label}.path has unsafe segments")
    return path


def _sha256sum_matches(output: str, expected: str) -> bool:
    for line in output.splitlines():
        if line.strip().split(maxsplit=1)[:1] == [expected]:
            return True
    return False


def _media_row_contains(output: str, filename: str, title: str, artist: str) -> bool:
    return any(
        filename in line and title in line and artist in line
        for line in output.splitlines()
    )


def _sms_row_contains(output: str, sender: str, body: str) -> bool:
    for line in output.splitlines():
        sender_match = re.search(r"(?:^|[\s,])address=([^,\s]+)(?=,|$)", line)
        body_match = re.search(r"(?:^|[\s,])body=(.*)$", line)
        if (
            sender_match is not None
            and body_match is not None
            and sender_match.group(1) == sender
            and body_match.group(1) == body
        ):
            return True
    return False


__all__ = [
    "SEED_PLAN_SCHEMA",
    "apply_seed_plan",
    "build_collection_seed_plan",
    "build_traversal_seed_plan",
    "load_seed_plan",
    "write_seed_plan",
]
