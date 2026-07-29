import io
from collections import deque
from types import SimpleNamespace

import networkx as nx
from PIL import Image

from gui_rewalk.src.core.visual_traversal.runtime.region_observation import (
    observe_next_region,
    pending_region_ids,
    register_region_map,
    unresolved_region_ids,
)
from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.visual_traversal.artifacts import ArtifactWriter
from gui_rewalk.src.core.visual_traversal.state.registry import (
    VisualStateRegistry,
)


class _Experiment:
    def __init__(self, *, fail=False, regions=None, interface_name="Demo",
                 elements=None):
        self.fail = fail
        self.regions = regions
        self.interface_name = interface_name
        self.elements = elements
        self.located = []
        self.inventoried = []

    def discover(self, _shot, force_refresh=False):
        return {
            "status": "ok", "interface_name": self.interface_name,
            "regions": self.regions or [{
                "region_id": "r0", "name": "Main",
                "description": "Primary functions.",
            }],
        }

    def locate(self, _shot, _discovery, selected, force_refresh=False):
        self.located.append((selected["region_id"], force_refresh))
        if self.fail:
            return {"status": "not_found", "reason": "unstable frame"}
        return {
            "status": "ok", "region_id": selected["region_id"],
            "bbox_1000": [0, 0, 500, 1000], "scrollable": False,
        }

    def inventory(self, _shot, _discovery, selected, _localization,
                  force_refresh=False, image_mode="crop"):
        self.inventoried.append(
            (selected["region_id"], force_refresh, image_mode))
        return ({
            "status": "ok",
            "elements": self.elements or [{
                "id": "e0", "name": "Open details",
                "description": "Opens the visible detail surface.",
                "interaction": "activate", "enabled": True,
                "execution_safety": "safe", "state": None,
            }],
        }, Image.new("RGB", (20, 20), "white"))


class _Writer:
    def __init__(self):
        self.saved = []

    def save_region_image(self, state_id, region_id, payload):
        self.saved.append((state_id, region_id, payload))


class _RegionRegistry:
    def mark_seen(self, *_args):
        pass

    def record_mapped_elements(self, *_args):
        pass


class _Graph:
    def __init__(self):
        self.graph = nx.DiGraph()
        self.graph.add_node("s1")
        self.records = []
        self.scroll_ledger = {}

    def register_capability_candidates(self, _state_id, records):
        self.records = list(records)
        return [record["capability_id"] for record in self.records]

    def record_scroll_scope(self, **payload):
        record = dict(payload)
        record["state_ids"] = [str(payload.get("state_id") or "")]
        record["complete"] = (
            payload.get("classification") == "static"
            and payload.get("termination") == "static"
            and payload.get("top_restored") is True
        )
        self.scroll_ledger[payload["scope_id"]] = record
        return record


def _host(experiment):
    block = {
        "local_id": "r0", "region_id": "s1:r0", "role": "Main",
        "description": "Primary functions.", "element_ids": [],
        "element_names": [], "observation_status": "pending",
    }
    data = {
        "page_name": "Demo", "page_id": "p1", "variant_id": "v1",
        "observed_facts": {}, "visible_capabilities": [],
        "elements": [], "semantic_blocks": [block],
        "region_observation": {
            "s1:r0": {"status": "pending", "attempts": 0, "reason": ""},
        },
    }
    return SimpleNamespace(
        _state_data={"s1": data},
        _region_inventory_experiment=experiment,
        writer=_Writer(),
        registry=SimpleNamespace(set_buttons=lambda *_args: None),
        region_registry=_RegionRegistry(),
        graph=_Graph(),
        perception=SimpleNamespace(
            last_page_name="", last_semantic_blocks=[]),
        _last_live_observation_state_id="",
        _last_live_observation_elements=None,
        _persist_exploration_state=lambda *_args: None,
        _persist_online_capabilities=lambda *_args: None,
        review_debug=SimpleNamespace(record_event=lambda *_args, **_kwargs: None),
    )


def test_observes_only_one_selected_region_then_exposes_its_controls():
    experiment = _Experiment()
    host = _host(experiment)

    result = observe_next_region(
        host, "s1", {"screenshot": b"current"})

    assert result == "updated"
    assert pending_region_ids(host, "s1") == []
    assert [element.name for element in
            host._state_data["s1"]["elements"]] == ["Open details"]
    element = host._state_data["s1"]["elements"][0]
    assert element.el_type == "button"
    assert element.category == "control"
    assert element.execution_safety == "safe"
    assert element.semantic_evidence == ""
    assert experiment.located == [("r0", False)]
    assert experiment.inventoried == [("r0", False, "context_crop")]
    assert host.writer.saved[0][:2] == ("s1", "s1:r0")
    assert host.graph.scroll_ledger["region:s1:r0"]["complete"] is False
    assert host.graph.scroll_ledger["region:s1:r0"][
        "classification"] == "unknown"
    assert host._state_data["s1"]["semantic_blocks"][0][
        "viewport_bbox_1000"] == [0, 0, 500, 1000]


def test_region_inventory_elements_keep_the_localized_region_guard():
    experiment = _Experiment()
    host = _host(experiment)
    image = Image.new("RGB", (200, 120), "white")
    payload = io.BytesIO()
    image.save(payload, format="PNG")

    assert observe_next_region(
        host, "s1", {"screenshot": payload.getvalue()}) == "updated"

    assert host._state_data["s1"]["elements"][0].region_bbox == [
        0, 0, 100, 120]
    assert host._state_data["s1"]["elements"][0].to_dict()["region_bbox"] == [
        0, 0, 100, 120]
    from gui_rewalk.src.core.visual_traversal.visual_perception import (
        VisualElement,
    )
    from gui_rewalk.src.core.visual_traversal.visual_resume import (
        element_from_dict,
    )
    restored = element_from_dict(
        host._state_data["s1"]["elements"][0].to_dict(), VisualElement)
    assert restored.region_bbox == [0, 0, 100, 120]


def test_region_affordances_reach_existing_portable_capability_recipes():
    def row(index, name, interaction):
        return {
            "id": f"e{index}", "name": name,
            "description": f"Visible {name} control.",
            "interaction": interaction, "enabled": True,
            "execution_safety": "safe", "state": None,
        }

    host = _host(_Experiment(elements=[
        row(0, "Open details", "activate"),
        row(1, "Search", "text_input"),
        row(2, "Timezone", "value_select"),
        row(3, "Volume", "value_adjust"),
    ]))

    assert observe_next_region(
        host, "s1", {"screenshot": b"current"}) == "updated"

    elements = {
        element.name: element
        for element in host._state_data["s1"]["elements"]
    }
    assert {name: element.el_type for name, element in elements.items()} == {
        "Open details": "button",
        "Search": "input",
        "Timezone": "dropdown",
        "Volume": "slider",
    }
    capabilities = {
        record["source_elements"][0]["element_label"]: record
        for record in host.graph.records
    }
    assert capabilities["Open details"]["execution_recipe"][0][
        "action_type"] == "CLICK"
    assert capabilities["Search"]["execution_recipe"][0][
        "action_type"] == "TYPE"
    assert capabilities["Timezone"]["execution_recipe"][0][
        "runtime_options"]["source"] == "discover_at_runtime"
    assert capabilities["Volume"]["execution_recipe"][0][
        "action_type"] == "SET_SLIDER"
    assert {
        record["status"] for record in capabilities.values()
    } == {"discovered"}


def test_confirmed_new_state_registers_region_directory_without_controls(
        tmp_path):
    image = Image.new("RGB", (20, 20), "white")
    payload = io.BytesIO()
    image.save(payload, format="PNG")
    screenshot = payload.getvalue()
    temp_shot = tmp_path / "registration.png"

    def screenshot_to_tmp(value):
        temp_shot.write_bytes(value)
        return str(temp_shot)

    host = SimpleNamespace(
        app_name="demo", agent=object(), vlm_ledger=None,
        _region_inventory_experiment=_Experiment(),
        registry=VisualStateRegistry(namespace="demo"),
        writer=ArtifactWriter(str(tmp_path / "artifacts")),
        graph=StateGraph("demo"), _state_data={}, _bfs_queue=deque(),
        _screenshot_to_tmp=screenshot_to_tmp,
        perception=SimpleNamespace(
            last_page_name="", last_semantic_blocks=[]),
        review_debug=SimpleNamespace(
            record_event=lambda *_args, **_kwargs: None),
    )

    state_id, is_new = register_region_map(
        host, {"screenshot": screenshot}, [], [])

    assert is_new is True
    assert host._state_data[state_id]["elements"] == []
    assert pending_region_ids(host, state_id) == [f"{state_id}:r0"]
    node = host.graph.graph.nodes[state_id]
    assert node["perception_mode"] == "region_lazy"
    assert node["region_observation"][f"{state_id}:r0"]["status"] == "pending"


def test_region_failure_retries_three_times_then_stays_unresolved():
    host = _host(_Experiment(fail=True))

    results = [
        observe_next_region(host, "s1", {"screenshot": b"current"})
        for _ in range(3)
    ]

    assert results == ["retry", "retry", "unresolved"]
    assert pending_region_ids(host, "s1") == []
    assert unresolved_region_ids(host) == ["s1:s1:r0"]


def test_same_page_variant_records_region_introduced_by_the_action(tmp_path):
    def screenshot(color):
        image = Image.new("RGB", (20, 20), color)
        payload = io.BytesIO()
        image.save(payload, format="PNG")
        return payload.getvalue()

    temp_shot = tmp_path / "registration.png"

    def screenshot_to_tmp(value):
        temp_shot.write_bytes(value)
        return str(temp_shot)

    host = SimpleNamespace(
        app_name="clock", agent=object(), vlm_ledger=None,
        _region_inventory_experiment=_Experiment(regions=[{
            "region_id": "r0", "name": "Alarm list",
            "description": "Shows alarms or the empty state.",
        }], interface_name="Alarm"),
        registry=VisualStateRegistry(namespace="clock"),
        writer=ArtifactWriter(str(tmp_path / "artifacts")),
        graph=StateGraph("clock"), _state_data={}, _bfs_queue=deque(),
        _screenshot_to_tmp=screenshot_to_tmp,
        perception=SimpleNamespace(
            last_page_name="", last_semantic_blocks=[]),
        review_debug=SimpleNamespace(
            record_event=lambda *_args, **_kwargs: None),
    )
    empty_id, _ = register_region_map(
        host, {"screenshot": screenshot("white")}, [], [])

    class PartitionJudge:
        last_raw_response = '{"matches":[]}'

        @staticmethod
        def align_region_partitions(*_args):
            return {
                "matches": [{
                    "known_regions": ["A1"],
                    "current_regions": ["B1"],
                    "reason": "same alarm container",
                }],
                "new_current_regions": ["B2"],
                "unresolved_current_regions": [],
                "unmatched_known_regions": [],
            }

    host.block_identity_judge = PartitionJudge()
    host._region_inventory_experiment = _Experiment(
        interface_name="Alarm",
        regions=[
            {
                "region_id": "r0", "name": "Alarm list",
                "description": "Shows alarms or the empty state.",
            },
            {
                "region_id": "r1", "name": "New alarm details",
                "description": "Configures the newly created alarm.",
            },
        ],
    )
    event = host.graph.record_action_event(
        source=empty_id, action={"action_type": "CLICK"},
        element_label="Create alarm")
    host._pending_transition = {
        "source_id": empty_id,
        "clicked_label": "Create alarm",
        "event_index": event,
    }

    populated_id, _ = register_region_map(
        host, {"screenshot": screenshot("gray")}, [], [],
        variant_of_state_id=empty_id)

    source = host._state_data[empty_id]
    target = host._state_data[populated_id]
    transition = target["region_transition"]
    assert target["page_id"] == source["page_id"]
    assert target["variant_id"] != source["variant_id"]
    assert transition["relationship"] == "same_page_variant"
    assert transition["persisted_region_ids"] == [
        source["semantic_blocks"][0]["region_id"]]
    assert len(transition["introduced_regions"]) == 1
    introduced = transition["introduced_regions"][0]
    assert introduced["name"] == "New alarm details"
    assert introduced["introduced_by_attempt_id"] == "clock:1"
    assert transition["result_binding"] == {
        "kind": "introduced_region",
        "status": "bound",
        "attempt_id": "clock:1",
        "region_ids": [introduced["region_id"]],
    }


def test_region_mapping_uses_the_vlm_candidate_with_persisted_correspondence(
        tmp_path):
    def screenshot(color):
        image = Image.new("RGB", (20, 20), color)
        payload = io.BytesIO()
        image.save(payload, format="PNG")
        return payload.getvalue()

    temp_shot = tmp_path / "registration.png"

    def screenshot_to_tmp(value):
        temp_shot.write_bytes(value)
        return str(temp_shot)

    host = SimpleNamespace(
        app_name="clock", agent=object(), vlm_ledger=None,
        _region_inventory_experiment=_Experiment(
            interface_name="New Alarm",
            regions=[{
                "region_id": "r0", "name": "Dialog controls",
                "description": "Controls for creating one alarm.",
            }]),
        registry=VisualStateRegistry(namespace="clock"),
        writer=ArtifactWriter(str(tmp_path / "artifacts")),
        graph=StateGraph("clock"), _state_data={}, _bfs_queue=deque(),
        _screenshot_to_tmp=screenshot_to_tmp,
        perception=SimpleNamespace(
            last_page_name="", last_semantic_blocks=[]),
        review_debug=SimpleNamespace(
            record_event=lambda *_args, **_kwargs: None),
    )
    dialog_id, _ = register_region_map(
        host, {"screenshot": screenshot("white")}, [], [])
    host._region_inventory_experiment = _Experiment(
        interface_name="Alarms",
        regions=[{
            "region_id": "r0", "name": "Top navigation",
            "description": "Alarm navigation and creation entry.",
        }])
    list_id, _ = register_region_map(
        host, {"screenshot": screenshot("gray")}, [], [])

    class CandidateJudge:
        last_raw_response = '{"matches":[]}'

        def align_region_partitions(
                self, _known_name, known_rows, _current_name, _current_rows,
                _screenshots, _action):
            if known_rows[0]["name"] == "Top navigation":
                return {
                    "matches": [{
                        "known_regions": ["A1"],
                        "current_regions": ["B1"],
                        "reason": "same stable navigation region",
                    }],
                    "new_current_regions": [],
                    "unresolved_current_regions": [],
                    "unmatched_known_regions": [],
                }
            return {
                "matches": [],
                "new_current_regions": ["B1"],
                "unresolved_current_regions": [],
                "unmatched_known_regions": ["A1"],
            }

    host.block_identity_judge = CandidateJudge()
    host._pending_transition = {
        "source_id": dialog_id,
        "clicked_label": "Add",
    }
    host._region_inventory_experiment = _Experiment(
        interface_name="Alarms",
        regions=[{
            "region_id": "r0", "name": "Alarm navigation",
            "description": "Current alarm navigation and creation entry.",
        }])

    target_id, _ = register_region_map(
        host, {"screenshot": screenshot("black")}, [], [],
        variant_of_state_id=dialog_id,
        variant_candidate_state_ids=(dialog_id, list_id))

    target = host._state_data[target_id]
    assert target["region_partition_mapping"][
        "mapping_source_state_id"] == list_id
    assert target["semantic_blocks"][0]["region_id"] == (
        host._state_data[list_id]["semantic_blocks"][0]["region_id"])
    assert target["page_id"] == host._state_data[list_id]["page_id"]


def test_different_page_keeps_region_identity_page_scoped(tmp_path):
    def screenshot(color):
        image = Image.new("RGB", (20, 20), color)
        payload = io.BytesIO()
        image.save(payload, format="PNG")
        return payload.getvalue()

    temp_shot = tmp_path / "registration.png"

    def screenshot_to_tmp(value):
        temp_shot.write_bytes(value)
        return str(temp_shot)

    host = SimpleNamespace(
        app_name="clock", agent=object(), vlm_ledger=None,
        _region_inventory_experiment=_Experiment(regions=[{
            "region_id": "r0", "name": "Alarm list",
            "description": "Shows alarms or the empty state.",
        }], interface_name="Alarms"),
        registry=VisualStateRegistry(namespace="clock"),
        writer=ArtifactWriter(str(tmp_path / "artifacts")),
        graph=StateGraph("clock"), _state_data={}, _bfs_queue=deque(),
        _screenshot_to_tmp=screenshot_to_tmp,
        perception=SimpleNamespace(
            last_page_name="", last_semantic_blocks=[]),
        review_debug=SimpleNamespace(
            record_event=lambda *_args, **_kwargs: None),
    )
    source_id, _ = register_region_map(
        host, {"screenshot": screenshot("white")}, [], [])

    class UnexpectedJudge:
        last_raw_response = ""

        @staticmethod
        def align_region_partitions(*_args):
            raise AssertionError(
                "different-page Regions must not inherit source identities")

    host.block_identity_judge = UnexpectedJudge()
    host._region_inventory_experiment = _Experiment(
        interface_name="New Alarm",
        regions=[
            {
                "region_id": "r0", "name": "Dialog header",
                "description": "Cancel and Add actions.",
            },
            {
                "region_id": "r1", "name": "Time selector",
                "description": "Hour and minute controls.",
            },
        ],
    )
    event = host.graph.record_action_event(
        source=source_id, action={"action_type": "CLICK"},
        element_label="Add Alarm")
    host._pending_transition = {
        "source_id": source_id,
        "clicked_label": "Add Alarm",
        "event_index": event,
    }

    target_id, _ = register_region_map(
        host, {"screenshot": screenshot("gray")}, [], [])

    target = host._state_data[target_id]
    transition = target["region_transition"]
    assert target["region_partition_mapping"]["status"] == "page_scoped_new"
    assert [block["mapping_status"] for block in target["semantic_blocks"]] == [
        "new", "new"]
    assert transition["persisted_region_ids"] == []
    assert [item["name"] for item in transition["introduced_regions"]] == [
        "Dialog header", "Time selector"]
    assert transition["removed_region_ids"] == [
        host._state_data[source_id]["semantic_blocks"][0]["region_id"]]
