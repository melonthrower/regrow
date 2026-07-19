from __future__ import annotations

import io
import json

from PIL import Image

from gui_rewalk.src.core.scenario.region_function_research import (
    RegionFunctionExtractor,
    read_region_artifacts,
)
from gui_rewalk.src.core.visual_traversal.artifacts import ArtifactWriter
from gui_rewalk.src.core.visual_traversal.grounding.region.registry import (
    RegionRegistry,
)
from gui_rewalk.src.core.visual_traversal.state.block_identity import (
    resolve_semantic_blocks,
)
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement


def _png(color: str = "white", size=(100, 100)) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", size, color).save(stream, "PNG")
    return stream.getvalue()


def test_save_region_image_uses_stable_ids_without_role_collisions(tmp_path):
    writer = ArtifactWriter(str(tmp_path))

    paths = [
        writer.save_region_image("state", "r1", _png("red")),
        writer.save_region_image("state", "r2", _png("green")),
        writer.save_region_image("state", "r3", _png("blue")),
    ]

    assert all(paths)
    assert {path.name for path in (tmp_path / "node_artifacts" / "state").iterdir()} == {
        "region_r1.png", "region_r2.png", "region_r3.png",
    }
    assert len({(tmp_path / "node_artifacts" / "state" / name).read_bytes()
                for name in ("region_r1.png", "region_r2.png")}) == 2
    assert writer.save_region_image("state", "", _png()) is None
    assert writer.save_region_image("state", "r4", b"") is None


class _Perception:
    last_surface_kind = "page"

    def __init__(self, bboxes):
        self.bboxes = bboxes
        self.calls = 0
        self.last_block_localization = {}

    def localize_semantic_blocks(self, _screenshot, _blocks):
        self.calls += 1
        self.last_block_localization = {"bboxes_1000": self.bboxes}
        return self.bboxes


class _Judge:
    last_raw_response = ""

    def align(self, *_args, **_kwargs):
        raise AssertionError("an empty registry must not invoke alignment")


class _IdentityWriter:
    def __init__(self):
        self.rows = []

    def save_block_identity_attempt(self, **kwargs):
        self.rows.append(kwargs)


def _semantic_inputs():
    blocks = []
    elements = []
    for index in range(3):
        local_id = f"b{index}"
        blocks.append({
            "local_id": local_id,
            "role": "content",
            "note": f"block {index}",
            "element_ids": [index],
            "element_names": [f"Action {index}"],
        })
        elements.append(VisualElement(
            id=index,
            name=f"Action {index}",
            bbox_xywh=[0, 0, 0, 0],
            center=[0, 0],
            el_type="button",
            category="shallow",
            region="content",
            region_id=local_id,
            geometry_status="semantic_only",
        ))
    return blocks, elements


def test_resolve_returns_crops_by_stable_region_id_and_skips_invalid_bbox():
    blocks, elements = _semantic_inputs()
    perception = _Perception({
        "b0": [0, 0, 500, 500],
        "b1": [500, 500, 1000, 1000],
        "b2": [1200, 0, 1300, 100],
    })
    writer = _IdentityWriter()

    audit, region_crops = resolve_semantic_blocks(
        screenshot=_png(),
        blocks=blocks,
        elements=elements,
        perception=perception,
        judge=_Judge(),
        region_registry=RegionRegistry(),
        writer=writer,
        state_data={},
    )

    assert perception.calls == 1
    assert set(region_crops) == {
        blocks[0]["region_id"], blocks[1]["region_id"],
    }
    assert blocks[2]["region_id"] not in region_crops
    assert all(Image.open(io.BytesIO(payload)).size == (50, 50)
               for payload in region_crops.values())
    assert len(writer.rows) == 1
    json.dumps(audit)


def _write_region_node(root, node_id, *, region_image=False, legacy_image=False):
    node = root / node_id
    node.mkdir(parents=True)
    Image.new("RGB", (20, 20), "black").save(node / "screenshot.png")
    if region_image:
        Image.new("RGB", (8, 6), "red").save(node / "region_r_1.png")
    if legacy_image:
        Image.new("RGB", (4, 3), "green").save(node / "region_content.png")
    (node / "elements.json").write_text(json.dumps([{
        "id": "action",
        "name": "Do thing",
        "el_type": "button",
        "interactive": True,
        "region": "content",
        "region_id": "r-1",
    }]), encoding="utf-8")
    (node / "semantic_blocks.json").write_text(json.dumps([{
        "local_id": "b0",
        "region_id": "r-1",
        "role": "content",
        "element_ids": ["action"],
    }]), encoding="utf-8")


def test_reader_prefers_region_id_then_legacy_and_never_full_page(tmp_path):
    root = tmp_path / "nodes"
    _write_region_node(root, "n1", region_image=True, legacy_image=True)
    _write_region_node(root, "n2", legacy_image=True)
    _write_region_node(root, "n3")

    observations = read_region_artifacts(root)["r-1"]["observations"]

    assert observations[0]["image_path"].endswith("region_r_1.png")
    assert observations[1]["image_path"].endswith("region_content.png")
    assert observations[2]["image_path"] == ""
    assert all(not item["image_path"].endswith("screenshot.png")
               for item in observations)


class _NeverCalledVLM:
    def __init__(self):
        self.calls = 0

    def predict_mm(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("a Region with no image must not call the VLM")


def test_extractor_skips_region_without_any_image_and_warns(tmp_path, caplog):
    root = tmp_path / "nodes"
    _write_region_node(root, "n1")
    vlm = _NeverCalledVLM()

    with caplog.at_level("WARNING"):
        functions = RegionFunctionExtractor(root, vlm).extract_all()

    assert functions == []
    assert vlm.calls == 0
    assert "region r-1 has no region image" in caplog.text
    assert "no member-text / full-page synthesis" in caplog.text
