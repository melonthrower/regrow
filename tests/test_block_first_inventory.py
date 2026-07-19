import io
import json

import numpy as np
from PIL import Image

from gui_rewalk.src.core.visual_traversal.block_first_inventory import (
    BlockFirstInventoryExperiment,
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

    def __init__(self):
        self.calls = []

    def predict_mm_with_policy(self, prompt, images, max_attempts, timeout_seconds=None):
        self.calls.append((prompt, [image.shape for image in images]))
        if "first stage discovers blocks" in " ".join(prompt.split()):
            return json.dumps({
                "page": "Contacts",
                "surface_kind": "page",
                "surface_scrollable": True,
                "is_system_dialog": False,
                "is_interruption": False,
                "blocks": [
                    {"local_id": "b0", "role": "top_app_bar", "note": "header",
                     "scrollable": False, "bbox_1000": [0, 0, 1000, 200]},
                    {"local_id": "b1", "role": "contact_list", "note": "people",
                     "scrollable": True, "bbox_1000": [0, 200, 1000, 900]},
                ],
            }), 10, 5, 1
        return json.dumps({
            "local_id": "b1",
            "role": "contact_list",
            "elements": [
                {"name": "Alex Chen", "type": "list_item",
                 "interactive": True, "category": "navigation",
                 "selected": False, "group": "contact_item", "back": False,
                 "enabled": True, "requires_permission": False,
                 "blocked_reason": "", "stateful": False, "state_key": "",
                 "state_value": "unknown", "effect_scope": "unknown",
                 "reversible": None, "risk": "none", "identity_anchor": True},
            ],
        }), 8, 4, 1


def test_discovers_blocks_then_inventories_only_selected_crop():
    agent = _Agent()
    ledger = VLMCallLedger()
    experiment = BlockFirstInventoryExperiment(agent, ledger=ledger)
    screenshot = _png()

    discovery = experiment.discover(screenshot)
    assert discovery["status"] == "ok"
    assert [(b["local_id"], b["role"]) for b in discovery["blocks"]] == [
        ("b0", "top_app_bar"), ("b1", "contact_list")]
    selected = experiment.choose(discovery["blocks"], "contact_list")
    inventory, crop = experiment.inventory(screenshot, discovery, selected)

    assert inventory["status"] == "ok"
    assert [item["name"] for item in inventory["elements"]] == ["Alex Chen"]
    assert crop.size == (200, 70)
    assert len(agent.calls) == 2
    assert agent.calls[0][1] == [(100, 200, 3)]
    assert agent.calls[1][1] == [(70, 200, 3)]
    assert ledger.snapshot()["roles"]["semantic_block_discovery"]["calls"] == 1
    assert ledger.snapshot()["roles"]["semantic_block_inventory"]["calls"] == 1


def test_rejects_invalid_block_geometry_and_ambiguous_roles():
    experiment = BlockFirstInventoryExperiment(_Agent())
    blocks = [
        {"local_id": "b0", "role": "content", "bbox_1000": [0, 0, 500, 500]},
        {"local_id": "b1", "role": "content", "bbox_1000": [500, 0, 1000, 500]},
    ]
    assert experiment.choose(blocks, "content") is None
    assert experiment.choose(blocks, "b1") is blocks[1]


def test_prompt_or_crop_change_invalidates_persistent_stage_cache(tmp_path):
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


def test_full_image_mode_keeps_context_and_scopes_prompt_to_bbox():
    agent = _Agent()
    experiment = BlockFirstInventoryExperiment(agent)
    screenshot = _png()
    discovery = experiment.discover(screenshot)
    selected = experiment.choose(discovery["blocks"], "b1")
    inventory, model_input = experiment.inventory(
        screenshot, discovery, selected, image_mode="full")

    assert inventory["status"] == "ok"
    assert inventory["image_mode"] == "full"
    assert model_input.size == (200, 100)
    prompt, shapes = agent.calls[-1]
    assert shapes == [(100, 200, 3)]
    assert "complete GUI screenshot" in prompt
    assert '"bbox_1000": [0, 200, 1000, 900]' in prompt
    assert "visual center lies inside" in prompt


def test_context_crop_mode_sends_full_then_crop_and_scopes_to_second_image():
    agent = _Agent()
    experiment = BlockFirstInventoryExperiment(agent)
    screenshot = _png()
    discovery = experiment.discover(screenshot)
    selected = experiment.choose(discovery["blocks"], "b1")
    inventory, saved_input = experiment.inventory(
        screenshot, discovery, selected, image_mode="context_crop")

    assert inventory["status"] == "ok"
    assert inventory["image_mode"] == "context_crop"
    assert inventory["input_image_count"] == 2
    assert saved_input.size == (200, 70)
    prompt, shapes = agent.calls[-1]
    assert shapes == [(100, 200, 3), (70, 200, 3)]
    assert "Image 1 is the complete GUI screenshot" in prompt
    assert "Image 2 is the exact selected-block crop" in prompt
    assert "never return an element visible only in Image 1" in prompt
