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
from typing import Any, Mapping, Sequence

from .contracts import TraversalSeedDataset, TraversalSeedObject
from .manifest_v2 import load_v2_manifest


SEED_PLAN_SCHEMA = "guitraverse.seed_plan.v1"


def build_traversal_seed_plan(
    manifest_path: str | Path,
    *,
    base_snapshot: str,
    app_id: str,
) -> dict[str, Any]:
    """Select one app's declared traversal dataset and required shared data."""
    profile, digest = _profile_and_digest(manifest_path)
    selected = _select_traversal_objects(profile, app_id)
    return _make_plan(
        base_snapshot=base_snapshot,
        manifest_digest=digest,
        apps=[app_id],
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
    for index, ref in enumerate(capability_refs):
        if not isinstance(ref, Mapping):
            raise ValueError(f"capability_refs[{index}] must be an object")
        app_id = _required_text(ref.get("app_id"), f"capability_refs[{index}].app_id")
        apps.add(app_id)
        object_ids = ref.get("seed_objects")
        if not isinstance(object_ids, list) or not object_ids:
            raise ValueError(
                f"capability_refs[{index}] must declare non-empty seed_objects")
        for raw_seed_id in object_ids:
            seed_id = _required_text(raw_seed_id, "seed_objects entry")
            dataset, obj = _object_for_app(profile, app_id, seed_id)
            selected[obj.seed_id] = (dataset.dataset_id, obj)
    delta_payload = _scenario_payload(scenario_delta)
    return _make_plan(
        base_snapshot=base_snapshot,
        manifest_digest=digest,
        apps=sorted(apps),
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
    adapters = {
        "sms": _apply_sms,
        "broccoli": _apply_broccoli,
        "shared_files": _apply_shared_files,
    }
    adapters.update(dict(dataset_adapters or {}))
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in validated["objects"]:
        grouped.setdefault(item["dataset_id"], []).append(item)
    items = []
    for dataset_id, objects in grouped.items():
        adapter = adapters.get(dataset_id)
        if adapter is None:
            raise ValueError(
                f"no on-demand injector is registered for dataset {dataset_id!r}")
        outcomes = list(adapter(objects, device, environment))
        if len(outcomes) != len(objects) or not all(isinstance(value, bool) for value in outcomes):
            raise ValueError(f"{dataset_id!r} injector must return one boolean per object")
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
        "ok": all(item["ok"] for item in items),
        "items": items,
    }


def _profile_and_digest(path: str | Path) -> tuple[Any, str]:
    manifest = Path(path).expanduser().resolve()
    if not manifest.is_file():
        raise ValueError(f"v2 manifest does not exist: {manifest}")
    return load_v2_manifest(manifest), hashlib.sha256(manifest.read_bytes()).hexdigest()


def _select_traversal_objects(profile: Any, app_id: str) -> list[tuple[str, TraversalSeedObject]]:
    apps = _datasets(profile.app_datasets)
    if app_id not in apps:
        raise ValueError(f"v2 manifest has no traversal dataset for {app_id!r}")
    dataset = apps[app_id]
    if not dataset.reference_only:
        return [(dataset.dataset_id, item) for item in dataset.objects]
    return [
        _resolve_reference(profile, dataset, item)
        for item in dataset.objects
    ]


def _object_for_app(
    profile: Any,
    app_id: str,
    seed_id: str,
) -> tuple[TraversalSeedDataset, TraversalSeedObject]:
    apps = _datasets(profile.app_datasets)
    if app_id not in apps:
        raise ValueError(f"v2 manifest has no dataset for {app_id!r}")
    dataset = apps[app_id]
    ref_dataset, ref_object = _find_object(dataset, seed_id)
    if not dataset.reference_only:
        return ref_dataset, ref_object
    resolved_dataset, resolved_object = _resolve_reference(profile, dataset, ref_object)
    return resolved_dataset, resolved_object


def _resolve_reference(
    profile: Any,
    dataset: TraversalSeedDataset,
    reference: TraversalSeedObject,
) -> tuple[TraversalSeedDataset, TraversalSeedObject]:
    target_id = _plain(dict(reference.data).get("shared_seed_id"))
    if not isinstance(target_id, str):
        raise ValueError(f"{dataset.dataset_id} reference has no shared_seed_id")
    for shared in profile.shared_datasets:
        for item in shared.objects:
            if item.seed_id == target_id:
                return shared, item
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
        "scenario_delta_digest", "scenario_delta", "digest",
    }
    if set(plan) != expected_fields:
        raise ValueError("seed plan fields must match schema v1 exactly")
    if plan["schema"] != SEED_PLAN_SCHEMA:
        raise ValueError("unsupported seed plan schema")
    _required_text(plan["base_snapshot"], "base_snapshot")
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
