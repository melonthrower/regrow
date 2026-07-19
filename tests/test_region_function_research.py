from __future__ import annotations

import json
from pathlib import Path

from PIL import Image

from gui_rewalk.src.core.scenario.region_function_research import (
    RegionFunctionExtractor,
    read_region_artifacts,
    save_function_inventory,
)


def _write_node(
    root: Path,
    node_id: str,
    *,
    screenshot_color: str,
    with_region_image: bool,
) -> None:
    node = root / node_id
    node.mkdir(parents=True)
    Image.new("RGB", (8, 6), screenshot_color).save(node / "screenshot.png")
    if with_region_image:
        Image.new("RGB", (4, 3), "red").save(node / "region_system_volume.png")
    (node / "elements.json").write_text(json.dumps([{
        "id": "slider",
        "name": "System Volume",
        "el_type": "slider",
        "interactive": True,
        "region": "system_volume",
        "region_id": "r-volume",
    }, {
        "id": "gain",
        "name": "Over-Amplification",
        "el_type": "switch",
        "interactive": True,
        "region": "system_volume",
        "region_id": "r-volume",
    }]), encoding="utf-8")
    (node / "semantic_blocks.json").write_text(json.dumps([{
        "region_id": "r-volume",
        "role": "system_volume",
        "note": "System-wide output level",
        "element_ids": ["slider", "gain"],
    }]), encoding="utf-8")


class _ExtractorVLM:
    def __init__(self):
        self.calls = []

    def predict_mm(self, prompt, images):
        self.calls.append((prompt, images))
        return json.dumps({
            "functions": [{
                "name": "Adjust system volume",
                "description": "Changes the overall system output volume.",
                "region_id": "invented",
                "locations": ["invented-node"],
                "elements": ["slider"],
                "user_meaning": "turn it up",
                "parameters": [{
                    "name": "level",
                    "type": "ordinal",
                    "values": ["minimum", "middle", "maximum"],
                    "user_phrase": "maximum volume",
                }],
            }],
        }), 0, 0, 0


def test_region_aggregation_image_preference_and_minimal_output(tmp_path):
    root = tmp_path / "nodes"
    _write_node(root, "n1", screenshot_color="blue", with_region_image=True)
    _write_node(root, "n2", screenshot_color="green", with_region_image=False)

    regions = read_region_artifacts(root)
    assert list(regions) == ["r-volume"]
    assert regions["r-volume"]["locations"] == ["n1", "n2"]
    assert regions["r-volume"]["observations"][0]["image_path"].endswith(
        "region_system_volume.png")
    assert regions["r-volume"]["observations"][1]["image_path"] == ""

    vlm = _ExtractorVLM()
    functions = RegionFunctionExtractor(root, vlm).extract_all()
    assert len(vlm.calls) == 1
    assert [image.shape[:2] for image in vlm.calls[0][1]] == [(3, 4)]
    assert "System Volume" in vlm.calls[0][0]
    assert functions == [{
        "name": "Adjust system volume",
        "description": "Changes the overall system output volume.",
        "region_id": "r-volume",
        "parameters": [{
            "name": "level",
            "type": "ordinal",
            "values": ["minimum", "middle", "maximum"],
        }],
        "locations": ["n1", "n2"],
    }]
    assert "elements" not in functions[0]
    assert "user_meaning" not in functions[0]

    output = tmp_path / "function_inventory.json"
    save_function_inventory(functions, output)
    assert json.loads(output.read_text(encoding="utf-8")) == functions


def test_reader_falls_back_to_element_region_without_semantic_blocks(tmp_path):
    node = tmp_path / "nodes" / "n0"
    node.mkdir(parents=True)
    Image.new("RGB", (2, 2), "white").save(node / "screenshot.png")
    (node / "elements.json").write_text(json.dumps([{
        "id": 1,
        "name": "Balance",
        "el_type": "slider",
        "interactive": True,
        "region": "output",
        "region_id": "r-output",
    }]), encoding="utf-8")

    regions = read_region_artifacts(tmp_path / "nodes")
    assert regions["r-output"]["locations"] == ["n0"]
    assert regions["r-output"]["observations"][0]["members"][0]["name"] == "Balance"
