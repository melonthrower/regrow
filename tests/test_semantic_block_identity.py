from __future__ import annotations

import io
import json
from types import SimpleNamespace

from PIL import Image, ImageDraw

from gui_rewalk.src.core.visual_traversal.grounding.region.registry import RegionRegistry
from gui_rewalk.src.core.visual_traversal.navigation.frontier import (
    FrontierContext, unvisited_candidates,
)
from gui_rewalk.src.core.visual_traversal.state.block_identity import (
    resolve_semantic_blocks, semantic_region_set,
)
from gui_rewalk.src.core.visual_traversal.state.registry import VisualStateRegistry
from gui_rewalk.src.core.visual_traversal.state.identity import signature_names
from gui_rewalk.src.core.visual_traversal.prompts.identity_candidates import (
    build_candidate_block_identity_prompt,
)
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualElement


def _frame(color="white"):
    stream = io.BytesIO()
    image = Image.new("RGB", (300, 300), color)
    if color != "white":
        ImageDraw.Draw(image).rectangle((180, 20, 290, 180), fill="black")
    image.save(stream, "PNG")
    return stream.getvalue()


def _observation(specs, *, selected="Clock", anchor=True):
    blocks = []
    elements = []
    for index, (role, names) in enumerate(specs):
        local_id = f"b{index}"
        ids = []
        for name in names:
            element = VisualElement(
                id=len(elements), name=name, bbox_xywh=[0, 0, 0, 0], center=[0, 0],
                el_type="tab" if role == "primary_navigation" else "button",
                category="navigation", selected=(name == selected),
                region=role, region_id=local_id, source="semantic_inventory",
                identity_anchor=anchor, geometry_status="semantic_only")
            ids.append(element.id)
            elements.append(element)
        blocks.append({
            "local_id": local_id, "role": role, "element_ids": ids,
            "element_names": list(names), "note": "", "scrollable": False,
            "page_identity": role == "content",
        })
    return blocks, elements


class _Perception:
    last_surface_kind = "page"

    def __init__(self):
        self.localization_calls = 0
        self.last_block_localization = {}

    def localize_semantic_blocks(self, _shot, blocks):
        self.localization_calls += 1
        result = {}
        height = max(1, 1000 // len(blocks))
        for index, block in enumerate(blocks):
            y0 = index * height
            y1 = 1000 if index == len(blocks) - 1 else (index + 1) * height
            result[block["local_id"]] = [0, y0, 1000, y1]
        self.last_block_localization = {
            "status": "ok", "coordinate_space": "normalized_1000",
            "bboxes_1000": result,
        }
        return result


class _Judge:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.pending = {}
        self.calls = 0
        self.last_raw_response = ""

    def align(self, _current, _candidate, current, candidates, allowed):
        self.calls += 1
        if self.responses:
            response = self.responses.pop(0)
            self.last_raw_response = json.dumps(response)
            return response
        by_role = {candidate["role"]: candidate["concept_id"]
                   for candidate in candidates}
        return {"mappings": [
            {"local_id": block["local_id"],
             "choice": (by_role.get(block["role"])
                        if by_role.get(block["role"]) in allowed[block["local_id"]]
                        else "NEW"),
             "reason": "same persistent cohort"}
            for block in current
        ]}

    def which_block(self, _screenshot, _crop, _atlas, current, candidates):
        self.calls += 1
        local_id = current["local_id"]
        if not self.pending and self.responses:
            response = self.responses.pop(0)
            self.last_raw_response = json.dumps(response)
            self.pending = {
                item["local_id"]: item["choice"]
                for item in response.get("mappings", [])
            }
        if local_id in self.pending:
            choice = self.pending.pop(local_id)
            return None if choice == "NEW" else choice
        by_role = {candidate["role"]: candidate["concept_id"]
                   for candidate in candidates}
        return by_role.get(current["role"])


class _Writer:
    def __init__(self):
        self.rows = []

    def save_block_identity_attempt(self, **kwargs):
        self.rows.append(kwargs)


def _resolve(registry, perception, judge, writer, specs, *, state_data=None,
             transition=None, selected="Clock", anchor=True, page_name="Clock"):
    blocks, elements = _observation(specs, selected=selected, anchor=anchor)
    audit, _region_crops = resolve_semantic_blocks(
        screenshot=_frame(), blocks=blocks, elements=elements,
        perception=perception, judge=judge, region_registry=registry,
        writer=writer, state_data=state_data or {},
        pending_transition=transition, page_name=page_name)
    return blocks, elements, audit


def test_base_popup_base_reuses_visual_concepts_and_popup_is_new(tmp_path):
    registry, perception, judge, writer = (
        RegionRegistry(), _Perception(), _Judge(), _Writer())
    base = [("top_app_bar", ["Clock", "More options"]),
            ("content", ["20:12", "Add"]),
            ("primary_navigation", ["Alarm", "Clock", "Timer"])]
    first_blocks, first_elements, _ = _resolve(
        registry, perception, judge, writer, base, anchor=True)
    first_ids = [block["region_id"] for block in first_blocks]
    for rid in first_ids:
        registry.mark_seen(rid, "base")
    state_data = {"base": {"page_name": "Clock", "elements": first_elements}}

    popup_specs = base + [("popup_menu", ["Screen saver", "Settings"])]
    popup_blocks, popup_elements, popup_audit = _resolve(
        registry, perception, judge, writer, popup_specs,
        state_data=state_data, transition={"source_id": "base"}, anchor=False)
    assert [block["region_id"] for block in popup_blocks[:3]] == first_ids
    popup_id = popup_blocks[3]["region_id"]
    assert popup_id not in first_ids
    assert popup_audit["created_concepts"] == [popup_id]
    assert "raw_model_response" in popup_audit
    for block in popup_blocks:
        registry.mark_seen(block["region_id"], "popup")
    state_data["popup"] = {"page_name": "Clock", "elements": popup_elements}

    final_blocks, _final_elements, _ = _resolve(
        registry, perception, judge, writer, base,
        state_data=state_data, transition={"source_id": "popup"},
        selected="Clock", anchor=True)
    assert [block["region_id"] for block in final_blocks] == first_ids
    assert {f"region:{value}" for value in first_ids} != {
        f"region:{value}" for value in first_ids + [popup_id]}
    assert perception.localization_calls == 3
    assert judge.calls == 6
    assert all("bbox" not in json.dumps(block).casefold()
               for block in final_blocks)

    page_registry = VisualStateRegistry(namespace="clock")
    screenshot = _frame()
    image_path = tmp_path / "frame.png"
    image_path.write_bytes(screenshot)
    popup_screenshot = _frame("gray")
    popup_path = tmp_path / "popup.png"
    popup_path.write_bytes(popup_screenshot)
    base_set = semantic_region_set(first_blocks, first_elements)
    popup_set = semantic_region_set(popup_blocks, popup_elements)
    first_state, first_new = page_registry.register(
        screenshot, str(image_path), button_names=signature_names(first_elements),
        region_set=base_set, page_name="Clock",
        judge=lambda *_args: False)
    page_registry.set_buttons(first_state, first_elements)
    popup_state, popup_new = page_registry.register(
        popup_screenshot, str(popup_path), button_names=signature_names(popup_elements),
        region_set=popup_set, page_name="Clock",
        judge=lambda *_args: False)
    page_registry.set_buttons(popup_state, popup_elements)
    final_state, final_new = page_registry.register(
        screenshot, str(image_path), button_names=signature_names(first_elements),
        region_set=base_set, page_name="Clock",
        judge=lambda *_args: False)
    assert first_new is True and popup_new is True and final_new is False
    assert final_state == first_state and popup_state != first_state
    assert len(page_registry._states) == 2
    assert page_registry.page_id_of(first_state) == page_registry.page_id_of(popup_state)


def test_role_label_drift_is_soft_and_selected_tab_is_page_state():
    registry, perception, writer = RegionRegistry(), _Perception(), _Writer()
    first, elements, _ = _resolve(
        registry, perception, _Judge(), writer,
        [("top_app_bar", ["Clock", "More options"]),
         ("primary_navigation", ["Alarm", "Clock", "Timer"])])
    top_id, nav_id = [block["region_id"] for block in first]
    for rid in (top_id, nav_id):
        registry.mark_seen(rid, "base")
    state_data = {"base": {"page_name": "Clock", "elements": elements}}
    judge = _Judge([{"mappings": [
        {"local_id": "b0", "choice": top_id, "reason": "same visual app bar"},
        {"local_id": "b1", "choice": nav_id, "reason": "same navigation"},
    ]}])
    drifted, drifted_elements, _ = _resolve(
        registry, perception, judge, writer,
        [("toolbar", ["Clock", "More options"]),
         ("primary_navigation", ["Alarm", "Clock", "Timer"])],
        state_data=state_data, transition={"source_id": "base"}, selected="Timer")
    assert [block["region_id"] for block in drifted] == [top_id, nav_id]
    old_set = semantic_region_set(first, elements)
    new_set = semantic_region_set(drifted, drifted_elements)
    assert {value for value in old_set if value.startswith("region:")} == {
        value for value in new_set if value.startswith("region:")}
    assert "tab_selected:clock" in old_set
    assert "tab_selected:timer" in new_set
    assert old_set != new_set
    prompt = build_candidate_block_identity_prompt(
        current_observation={"role": "toolbar", "members": ["Clock"]},
        candidates=[{"choice": "b0", "role": "top_app_bar"}],
    )
    assert "functional and visual organization unit" in prompt


def test_materially_different_and_invalid_mapping_fail_closed_to_new():
    registry, perception, writer = RegionRegistry(), _Perception(), _Writer()
    seed_judge = _Judge()
    first, elements, _ = _resolve(
        registry, perception, seed_judge, writer,
        [("content", ["Clock list", "Add"])])
    registry.mark_seen(first[0]["region_id"], "base")
    state_data = {"base": {"page_name": "Clock", "elements": elements}}

    different_judge = _Judge([{"mappings": [
        {"local_id": "b0", "choice": "NEW", "reason": "different cohort"}]}])
    different, _different_elements, _ = _resolve(
        registry, perception, different_judge, writer,
        [("content", ["Timer keypad", "Start"])], state_data=state_data,
        transition={"source_id": "base"})
    assert different[0]["region_id"] != first[0]["region_id"]
    invalid_judge = _Judge([{"mappings": [
        {"local_id": "b0", "choice": "unknown-id", "reason": "bad"}]}])
    invalid, _, audit = _resolve(
        registry, perception, invalid_judge, writer,
        [("content", ["Clock list", "Add"])], state_data=state_data,
        transition={"source_id": "base"})
    assert invalid[0]["region_id"] != first[0]["region_id"]
    assert audit["validated_mapping"]["b0"]["judge_choice"] == "NEW"


def test_peer_navigation_coverage_does_not_prune_source_local_transition():
    registry = RegionRegistry()
    rid = registry.mint_semantic_concept(
        role="primary_navigation", names=["Alarm", "Clock"],
        action_names=["Alarm", "Clock"], surface_kind="page")
    registry.mark_clicked(rid, "Alarm")
    later = VisualElement(
        0, "Alarm", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation", region_id=rid,
        geometry_status="semantic_only")
    memory = SimpleNamespace(
        is_explored=lambda _name: False,
        is_explored_in_state=lambda _state, _name: False)
    debug = SimpleNamespace(
        enabled=False, record_candidate_breakdown=lambda *args, **kwargs: None)
    context = FrontierContext(
        state_data={"later": {"elements": [later]}},
        region_registry=registry, memory=memory, explored_groups=set(),
        debug_sink=debug, stateful_discover_only=False,
        record_abnormal_button=lambda *args, **kwargs: None,
        is_abnormal_button=lambda *args: False,
        stateful_scope_candidates=lambda _sid, values: values,
        is_generic_name=lambda _name: False,
        is_chrome_name=lambda _name: False)
    assert unvisited_candidates("later", context) == [later]


def test_duplicate_concept_assignment_fails_closed_for_all_blocks():
    registry, perception, writer = RegionRegistry(), _Perception(), _Writer()
    first, elements, _ = _resolve(
        registry, perception, _Judge(), writer,
        [("content", ["A", "B"])])
    rid = first[0]["region_id"]
    registry.mark_seen(rid, "base")
    state_data = {"base": {"page_name": "Clock", "elements": elements}}
    judge = _Judge([{"mappings": [
        {"local_id": "b0", "choice": rid, "reason": "same"},
        {"local_id": "b1", "choice": rid, "reason": "same"},
    ]}])
    blocks, _, _ = _resolve(
        registry, perception, judge, writer,
        [("content", ["A", "B"]), ("content", ["A", "B"])],
        state_data=state_data, transition={"source_id": "base"})
    assert all(block["region_id"] != rid for block in blocks)


def test_fixture_oracle_blocks_skip_localization_and_identity_judge():
    registry, perception, judge, writer = (
        RegionRegistry(), _Perception(), _Judge(), _Writer())
    blocks, elements = _observation([
        ("top_app_bar", ["Chats", "Search chats"]),
        ("primary_navigation", ["Contacts", "Explore", "Me"]),
    ])
    for block in blocks:
        block["fixture_oracle"] = True

    audit, crops = resolve_semantic_blocks(
        screenshot=_frame(), blocks=blocks, elements=elements,
        perception=perception, judge=judge, region_registry=registry,
        writer=writer, state_data={}, page_name="Chats")

    assert audit["method"] == "fixture_oracle_inventory"
    assert crops == {}
    assert perception.localization_calls == 0
    assert judge.calls == 0
    assert all(block.get("region_id") for block in blocks)
    assert all(element.region_id.startswith("r") for element in elements)


def test_shared_overlay_definition_has_host_scoped_runtime_identity(tmp_path):
    blocks, elements = _observation([
        ("popup_menu", ["Workspace menu", "About Dayline", "Close menu"]),
    ], selected="", anchor=False)
    blocks[0]["region_id"] = "shared.more_menu"
    for element in elements:
        element.region_id = "shared.more_menu"

    home = semantic_region_set(
        blocks, elements, surface_kind="popup_menu", page_name="Home")
    documents = semantic_region_set(
        blocks, elements, surface_kind="popup_menu", page_name="Documents")
    assert "region:shared.more_menu" in home & documents
    assert "surface_host:home" in home
    assert "surface_host:documents" in documents
    assert home != documents

    registry = VisualStateRegistry(namespace="dayline")
    home_path = tmp_path / "home-menu.png"
    documents_path = tmp_path / "documents-menu.png"
    home_path.write_bytes(_frame("gray"))
    documents_path.write_bytes(_frame("black"))
    home_state, home_new = registry.register(
        home_path.read_bytes(), str(home_path), button_names=signature_names(elements),
        region_set=home, page_name="Home", region_set_authoritative=True)
    documents_state, documents_new = registry.register(
        documents_path.read_bytes(), str(documents_path),
        button_names=signature_names(elements), region_set=documents,
        page_name="Documents", region_set_authoritative=True)
    assert home_new is True and documents_new is True
    assert home_state != documents_state

    home_page, _ = registry.record_page_variant(
        "home-page", "Home", elements=["Home"], namespace="dayline")
    mounted_page, _ = registry.record_page_variant(
        home_state, "Home", elements=elements, namespace="dayline",
        persisted_page_id=home_page)
    assert mounted_page == home_page, \
        "the host-scoped runtime State must remain a Variant of its host Page"
