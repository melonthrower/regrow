"""Focused contracts for exact, on-demand v2 mobile seed plans."""

from __future__ import annotations

import hashlib
from pathlib import Path

from tools.guitraverse_seed.v2_runtime import (
    apply_seed_plan,
    build_collection_seed_plan,
    build_traversal_seed_plan,
)


MANIFEST = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "dev_seed"
    / "guitraverse_explore_seed_v2.yaml"
)


def test_traversal_plan_selects_only_the_target_app_dataset() -> None:
    """A Broccoli run receives only its declared app dataset."""
    plan = build_traversal_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        app_id="broccoli",
    )

    assert plan["base_snapshot"] == "guitraverse_mobile_clean_base_v1"
    assert plan["apps"] == ["broccoli"]
    assert {item["dataset_id"] for item in plan["objects"]} == {"broccoli"}
    assert all(item["seed_id"].startswith("broccoli_") for item in plan["objects"])
    assert plan["objects"][0]["content"] == {
        "title": "Quick salad",
        "description": "A lunch recipe with 3 ingredients.",
        "servings": "2 servings",
        "ingredients": "3 ingredients",
        "directions": "Prepare the lunch recipe and serve.",
        "favorite": 1,
    }
    assert plan["manifest_digest"]
    assert len(plan["digest"]) == 64
def test_collection_plan_unions_exact_ref_objects_and_scenario_delta() -> None:
    """The instruction fixes the seed set; the model has no expansion channel."""
    plan = build_collection_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        capability_refs=[
            {
                "app_id": "simple_sms",
                "seed_objects": ["simple_sms_ref_01"],
            },
            {
                "app_id": "simple_gallery",
                "seed_objects": ["simple_gallery_ref_01"],
            },
        ],
        scenario_delta={
            "schema": "guitraverse.scenario_delta.v1",
            "task_id": "dining-copy",
            "base_snapshot": "guitraverse_mobile_clean_base_v1",
            "mutations": [{
                "kind": "text_file",
                "path": "Documents/GUITRAVERSE/dinner.txt",
                "content": "Friday 19:00",
            }],
            "assertions": [],
            "digest": "d" * 64,
        },
    )

    assert plan["apps"] == ["simple_gallery", "simple_sms"]
    assert [item["seed_id"] for item in plan["objects"]] == [
        "shared_files_03", "sms_01",
    ]
    assert plan["scenario_delta_digest"] == "d" * 64
    assert plan["scenario_delta"]["mutations"][0]["content"] == "Friday 19:00"


def test_collection_plan_allows_an_authoritative_capability_without_seed_data() -> None:
    plan = build_collection_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        capability_refs=[{"app_id": "broccoli"}],
    )

    assert plan["apps"] == ["broccoli"]
    assert plan["objects"] == []


def test_minimal_no_data_app_is_explicitly_verified_as_a_noop() -> None:
    plan = build_traversal_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        app_id="miniwob",
    )

    assert plan["datasets"] == ["miniwob"]

    class _Device:
        def run(self, *args, **_kwargs) -> str:
            assert args == (
                "shell", "pm", "path", "com.google.androidenv.miniwob")
            return "package:/data/app/miniwob.apk"

    report = apply_seed_plan(
        plan,
        _Device(),
        expected_snapshot="guitraverse_mobile_clean_base_v1",
    )

    assert report["dataset_checks"] == [{
        "dataset_id": "miniwob", "ok": True,
    }]


class _Device:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def run(self, *args, **_kwargs) -> str:
        if args[:3] == ("shell", "pm", "path"):
            return "package:/data/app/app.apk"
        if args[:3] == ("emu", "sms", "send"):
            self.sent.append((args[3], args[4]))
            return ""
        if args[:5] == ("shell", "content", "query", "--uri", "content://sms/inbox"):
            return "\n".join(
                f"Row: address={sender}, body={body}"
                for sender, body in self.sent)
        raise AssertionError(f"unexpected device command: {args}")


def test_apply_seed_plan_reads_back_each_declared_sms_object() -> None:
    plan = build_collection_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        capability_refs=[{
            "app_id": "simple_sms",
            "seed_objects": ["simple_sms_ref_01"],
        }],
    )
    device = _Device()

    report = apply_seed_plan(
        plan,
        device,
        expected_snapshot="guitraverse_mobile_clean_base_v1",
    )

    assert report["schema"] == "guitraverse.seed_setup.v1"
    assert report["ok"] is True
    assert report["digest"] == plan["digest"]
    assert report["items"] == [{
        "dataset_id": "sms",
        "seed_id": "sms_01",
        "ok": True,
    }]


def test_apply_seed_plan_uses_the_registered_app_dataset_adapter() -> None:
    plan = build_traversal_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        app_id="broccoli",
    )
    received: list[dict] = []

    report = apply_seed_plan(
        plan,
        object(),
        expected_snapshot="guitraverse_mobile_clean_base_v1",
        dataset_adapters={
            "broccoli": lambda objects, _device, _environment: (
                received.extend(objects) or [True] * len(objects)
            ),
        },
    )

    assert len(received) == 10
    assert received[0]["content"]["title"] == "Quick salad"
    assert report["ok"] is True
    assert {item["dataset_id"] for item in report["items"]} == {"broccoli"}


class _FileDevice:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def push(self, local: Path, remote: str) -> str:
        self.files[remote] = Path(local).read_bytes()
        return ""

    def run(self, *args, **_kwargs) -> str:
        if args[:3] == ("shell", "pm", "path"):
            return "package:/data/app/app.apk"
        if args[:2] == ("shell", "mkdir") or args[:3] == (
                "shell", "am", "broadcast"):
            return ""
        if args[:2] == ("shell", "sha256sum"):
            content = self.files[args[2]]
            return f"{hashlib.sha256(content).hexdigest()}  {args[2]}"
        raise AssertionError(f"unexpected device command: {args}")


def test_apply_seed_plan_pushes_and_hash_reads_back_gallery_media() -> None:
    plan = build_collection_seed_plan(
        MANIFEST,
        base_snapshot="guitraverse_mobile_clean_base_v1",
        capability_refs=[{
            "app_id": "simple_gallery",
            "seed_objects": ["simple_gallery_ref_01"],
        }],
    )

    report = apply_seed_plan(
        plan,
        _FileDevice(),
        expected_snapshot="guitraverse_mobile_clean_base_v1",
    )

    assert report["ok"] is True
    assert report["items"] == [{
        "dataset_id": "shared_files",
        "seed_id": "shared_files_03",
        "ok": True,
    }]
