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

    def __init__(self, *, invalid_category=False, bbox=None):
        self.calls = []
        self.invalid_category = invalid_category
        self.bbox = bbox or [0, 200, 1000, 900]

    def predict_mm_with_policy(self, prompt, images, max_attempts, timeout_seconds=None):
        self.calls.append((prompt, [image.shape for image in images]))
        if "semantic table of contents" in prompt:
            return json.dumps({
                "interface_name": "Contacts",
                "regions": [
                    {"region_id": "r0", "name": "Header",
                     "description": "Primary page commands."},
                    {"region_id": "r1", "name": "Contacts",
                     "description": "Scrollable collection of people."},
                ],
            }), 10, 5, 1
        if "GUI Region locator" in prompt:
            return json.dumps({
                "region_id": "r1",
                "found": True,
                "bbox_1000": self.bbox,
                "scrollable": True,
                "reason": "The selected container is visually distinct.",
            }), 8, 4, 1
        if "output-contract repair specialist" in prompt:
            return json.dumps({
                "elements": [
                    {"id": "e0", "name": "Changed name must be ignored",
                     "description": "Changed description must be ignored.",
                     "category": "navigation", "risk": "none",
                     "enabled": False, "state": {"changed": True}},
                ],
            }), 4, 3, 1
        return json.dumps({
            "region_id": "r1",
            "elements": [
                {"id": "e0", "name": "Alex Chen",
                 "description": "Visible contact row opening person details.",
                 "category": ("connectivity" if self.invalid_category
                              else "navigation"),
                 "risk": "none", "enabled": True, "state": None},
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
    assert inventory["elements"][0]["state"] is None
    assert crop.size == (200, 70)
    assert len(agent.calls) == 3
    assert agent.calls[0][1] == [(100, 200, 3)]
    assert agent.calls[1][1] == [(100, 200, 3)]
    assert agent.calls[2][1] == [(70, 200, 3)]
    roles = ledger.snapshot()["roles"]
    assert roles["semantic_page_map"]["calls"] == 1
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
    assert len(first_agent.calls) == 1

    replay_agent = _Agent()
    replay = BlockFirstInventoryExperiment(
        replay_agent, VLMCallLedger(response_cache_dir=str(cache)))
    replay.discover(screenshot)
    assert replay_agent.calls == []

    changed_agent = _Agent()
    changed = BlockFirstInventoryExperiment(
        changed_agent, VLMCallLedger(response_cache_dir=str(cache)))
    changed.discover(_png(width=201))
    assert len(changed_agent.calls) == 1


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
    assert "complete screenshot" in prompt
    assert '"bbox_1000": [0, 200, 1000, 900]' in prompt
    assert "visual center belongs" in prompt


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
    assert "Image 1 is complete-screen context" in prompt
    assert "Image 2 is the complete selected Region crop" in prompt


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


def test_invalid_category_gets_one_text_only_contract_repair():
    agent = _Agent(invalid_category=True)
    experiment = BlockFirstInventoryExperiment(agent)
    screenshot = _png()
    discovery, selected, localization = _run_to_location(
        experiment, screenshot)
    inventory, _ = experiment.inventory(
        screenshot, discovery, selected, localization)

    assert inventory["status"] == "ok"
    assert [item["name"] for item in inventory["elements"]] == ["Alex Chen"]
    assert inventory["rejected_elements"] == []
    assert inventory["repair_attempted"] is True
    assert len(agent.calls) == 4
    assert agent.calls[-1][1] == []


def test_page_map_boundary_is_generic_not_application_specific():
    lowered = PAGE_MAP_PROMPT.casefold()
    assert "standard toolbar" not in lowered
    assert "worksheet" not in lowered
    assert "status bar" not in lowered
    assert "surface_kind" in lowered  # explicitly forbidden output, not a field
