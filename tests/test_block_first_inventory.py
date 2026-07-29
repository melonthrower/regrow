import io
import json

import numpy as np
from PIL import Image

from gui_rewalk.src.core.visual_traversal.block_first_inventory import (
    BlockFirstInventoryExperiment,
)
from gui_rewalk.src.core.visual_traversal.prompts.block_inventory import (
    PAGE_MAP_PROMPT,
)
from gui_rewalk.src.core.visual_traversal.visual_cache import VLMCallLedger


def _png(width=200, height=100):
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, : width // 2] = (10, 20, 30)
    image[:, width // 2 :] = (200, 210, 220)
    out = io.BytesIO()
    Image.fromarray(image).save(out, format="PNG")
    return out.getvalue()


class _Agent:
    model = "fake"
    model_version = "fake-v1"
    max_tokens = 100
    top_p = 0.9
    temperature = 0
    enable_thinking = False
    max_retry = 1

    def __init__(self, *, invalid_interaction=False, bbox=None,
                 active_region_ids=None):
        self.calls = []
        self.invalid_interaction = invalid_interaction
        self.bbox = bbox or [0, 200, 1000, 900]
        self.active_region_ids = active_region_ids or ["r0", "r1"]

    def predict_mm_with_policy(self, prompt, images, max_attempts, timeout_seconds=None):
        self.calls.append((prompt, [image.shape for image in images]))
        if "建立简洁的区块目录" in prompt:
            return json.dumps({
                "interface_name": "Contacts",
                "regions": [
                    {"region_id": "r0", "name": "Header",
                     "description": "Primary page commands."},
                    {"region_id": "r1", "name": "Contacts",
                     "description": "Scrollable collection of people."},
                ],
            }), 10, 5, 1
        if '"active_region_ids"' in prompt:
            return json.dumps({
                "interface_name": "Contacts",
                "active_region_ids": self.active_region_ids,
                "reason": "Selected candidates belong to the active interface.",
            }), 6, 3, 1
        if "GUI Region locator" in prompt:
            return json.dumps({
                "region_id": "r1",
                "found": True,
                "bbox_1000": self.bbox,
                "scrollable": True,
                "reason": "The selected container is visually distinct.",
            }), 8, 4, 1
        return json.dumps({
            "region_id": "r1",
            "elements": [
                {"id": "e0", "name": "Alex Chen",
                 "description": "Visible contact row opening person details.",
                 "interaction": ("click" if self.invalid_interaction
                                 else "activate"),
                 "enabled": True, "execution_safety": "safe",
                 "state": None},
            ],
        }), 8, 4, 1


def _run_to_location(experiment, screenshot):
    discovery = experiment.discover(screenshot)
    selected = experiment.choose(discovery["regions"], "Contacts")
    localization = experiment.locate(screenshot, discovery, selected)
    return discovery, selected, localization


def test_maps_page_then_locates_and_inventories_only_selected_crop():
    agent = _Agent()
    ledger = VLMCallLedger()
    experiment = BlockFirstInventoryExperiment(agent, ledger=ledger)
    screenshot = _png()

    discovery, selected, localization = _run_to_location(
        experiment, screenshot)
    inventory, crop = experiment.inventory(
        screenshot, discovery, selected, localization)

    assert discovery["status"] == "ok"
    assert [(r["region_id"], r["name"]) for r in discovery["regions"]] == [
        ("r0", "Header"), ("r1", "Contacts")]
    assert localization["status"] == "ok"
    assert localization["scrollable"] is True
    assert inventory["status"] == "ok"
    assert [item["name"] for item in inventory["elements"]] == ["Alex Chen"]
    assert inventory["elements"][0]["enabled"] is True
    assert inventory["elements"][0]["interaction"] == "activate"
    assert inventory["elements"][0]["execution_safety"] == "safe"
    assert inventory["elements"][0]["state"] is None
    assert crop.size == (200, 70)
    assert '"peer_regions": [{"description": "Primary page commands.",' in (
        agent.calls[3][0])
    assert '"name": "Header", "region_id": "r0"' in agent.calls[3][0]
    assert len(agent.calls) == 4
    assert agent.calls[0][1] == [(100, 200, 3)]
    assert agent.calls[1][1] == [(100, 200, 3)]
    assert agent.calls[2][1] == [(100, 200, 3)]
    assert agent.calls[3][1] == [(70, 200, 3)]
    roles = ledger.snapshot()["roles"]
    assert roles["semantic_page_map"]["calls"] == 1
    assert roles["semantic_active_region_filter"]["calls"] == 1
    assert roles["semantic_region_localization"]["calls"] == 1
    assert roles["semantic_region_inventory"]["calls"] == 1


def test_rejects_invalid_region_geometry_and_ambiguous_names():
    regions = [
        {"region_id": "r0", "name": "Content"},
        {"region_id": "r1", "name": "Content"},
    ]
    experiment = BlockFirstInventoryExperiment(_Agent(bbox=[0, 0, 0, 900]))
    assert experiment.choose(regions, "Content") is None
    selected = experiment.choose(regions, "r1")
    discovery = {"interface_name": "Demo", "regions": regions}
    assert experiment.locate(_png(), discovery, selected)["status"] == "not_found"


def test_prompt_or_image_change_invalidates_persistent_page_map_cache(tmp_path):
    cache = tmp_path / "cache"
    screenshot = _png()
    first_agent = _Agent()
    first = BlockFirstInventoryExperiment(
        first_agent, VLMCallLedger(response_cache_dir=str(cache)))
    first.discover(screenshot)
    assert len(first_agent.calls) == 2

    replay_agent = _Agent()
    replay = BlockFirstInventoryExperiment(
        replay_agent, VLMCallLedger(response_cache_dir=str(cache)))
    replay.discover(screenshot)
    assert replay_agent.calls == []

    changed_agent = _Agent()
    changed = BlockFirstInventoryExperiment(
        changed_agent, VLMCallLedger(response_cache_dir=str(cache)))
    changed.discover(_png(width=201))
    assert len(changed_agent.calls) == 2


def test_full_image_mode_keeps_context_and_uses_located_bbox():
    agent = _Agent()
    experiment = BlockFirstInventoryExperiment(agent)
    screenshot = _png()
    discovery, selected, localization = _run_to_location(
        experiment, screenshot)
    inventory, model_input = experiment.inventory(
        screenshot, discovery, selected, localization, image_mode="full")

    assert inventory["status"] == "ok"
    assert inventory["image_mode"] == "full"
    assert model_input.size == (200, 100)
    prompt, shapes = agent.calls[-1]
    assert shapes == [(100, 200, 3)]
    assert "附图是完整截图" in prompt
    assert '"bbox_1000": [0, 200, 1000, 900]' in prompt
    assert "视觉中心位于所选 Region bbox 内" in prompt


def test_context_crop_mode_sends_full_then_located_crop():
    agent = _Agent()
    experiment = BlockFirstInventoryExperiment(agent)
    screenshot = _png()
    discovery, selected, localization = _run_to_location(
        experiment, screenshot)
    inventory, saved_input = experiment.inventory(
        screenshot, discovery, selected, localization,
        image_mode="context_crop")

    assert inventory["status"] == "ok"
    assert inventory["input_image_count"] == 2
    assert saved_input.size == (200, 70)
    prompt, shapes = agent.calls[-1]
    assert shapes == [(100, 200, 3), (70, 200, 3)]
    assert "图 1 是完整界面上下文" in prompt
    assert "图 2 是所选 Region 的完整裁图" in prompt


def test_extreme_aspect_region_still_uses_one_complete_crop():
    agent = _Agent(bbox=[0, 0, 1000, 400])
    ledger = VLMCallLedger()
    experiment = BlockFirstInventoryExperiment(agent, ledger=ledger)
    screenshot = _png(width=1200, height=100)
    discovery, selected, localization = _run_to_location(
        experiment, screenshot)

    inventory, crop = experiment.inventory(
        screenshot, discovery, selected, localization)

    assert crop.size == (1200, 40)
    assert inventory["input_image_count"] == 1
    prompt, shapes = agent.calls[-1]
    assert shapes[0] == (40, 1200, 3)
    assert len(shapes) == 1
    assert "overlapping enlarged" not in prompt
    assert "left-to-right" not in prompt
    assert ledger.snapshot()["roles"]["semantic_region_inventory"]["calls"] == 1


def test_invalid_interaction_is_rejected_without_a_second_model_call():
    agent = _Agent(invalid_interaction=True)
    experiment = BlockFirstInventoryExperiment(agent)
    screenshot = _png()
    discovery, selected, localization = _run_to_location(
        experiment, screenshot)
    inventory, _ = experiment.inventory(
        screenshot, discovery, selected, localization)

    assert inventory["status"] == "partial"
    assert inventory["elements"] == []
    assert inventory["rejected_elements"][0]["reason"] == \
        "invalid interaction: click"
    assert len(agent.calls) == 4


def test_active_region_filter_keeps_only_current_interface_candidates():
    agent = _Agent(active_region_ids=["r1"])
    discovery = BlockFirstInventoryExperiment(agent).discover(_png())

    assert discovery["status"] == "ok"
    assert discovery["interface_name"] == "Contacts"
    assert [region["region_id"] for region in discovery["regions"]] == ["r1"]
    assert discovery["active_surface_raw_response"]


def test_page_map_boundary_is_generic_not_application_specific():
    lowered = PAGE_MAP_PROMPT.casefold()
    assert "standard toolbar" not in lowered
    assert "worksheet" not in lowered
    assert "status bar" not in lowered
    assert "surface_kind" not in lowered
    assert "识别截图中当前承载用户下一步操作的界面范围" in PAGE_MAP_PROMPT
    assert "当前界面既可以是完整应用页面，也可以是覆盖其上的独立交互界面" in PAGE_MAP_PROMPT
    assert "一个区块表示一组预计在同一界面状态下共同呈现的内容" in PAGE_MAP_PROMPT
    assert "预计共同出现、共同消失的内容归入同一区块" in PAGE_MAP_PROMPT
    assert "能够独立出现、消失或被替换的部分分别识别为不同区块" in PAGE_MAP_PROMPT
    assert "直接可交互的功能区" not in PAGE_MAP_PROMPT
