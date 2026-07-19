from __future__ import annotations

import base64
import copy
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from gui_rewalk.src.config.config import (
    APP_BINARY_MAP,
    APP_CACHE_CLEAR_CMDS,
    APP_WINDOW_NAME_MAP,
)
from gui_rewalk.src.core import app_lifecycle
from gui_rewalk.src.core.visual_traversal.prompts.grounding import (
    SEMANTIC_INVENTORY_PROMPT,
)
from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception
from synthetic_app.qwen_responses import build_responses
from synthetic_app.qwen_stub import QwenFixtureStub
from synthetic_app.validate_graph import validate


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "synthetic_app"


def _oracle() -> dict:
    return json.loads((FIXTURE / "oracle.json").read_text(encoding="utf-8"))


def _elements(labels: list[str]) -> list[dict]:
    return [
        {
            "id": str(index),
            "name": label,
            "interactive": True,
            "category": "navigation",
        }
        for index, label in enumerate(labels)
    ]


def _happy_graph() -> dict:
    oracle = _oracle()
    nodes = []
    state_for_page = {}
    for page in oracle["pages"]:
        state_id = f"s_{page['id']}"
        state_for_page[page["id"]] = state_id
        labels = list(page["anchors"])
        for control in page.get("controls") or []:
            labels.append(control["label"])
            if control.get("alternate_label"):
                labels.append(control["alternate_label"])
        nodes.append({
            "state_id": state_id,
            "page_id": f"observed_{page['id']}",
            "variant_id": page["variants"][0]["id"],
            "page_name": page["title"],
            "elements": _elements(labels),
        })

    surface_state = {}
    for surface in oracle["surfaces"]:
        host = surface["host_pages"][0]
        state_id = f"s_surface_{surface['id'].replace('.', '_')}"
        surface_state[surface["id"]] = state_id
        nodes.append({
            "state_id": state_id,
            "page_id": f"observed_{host}",
            "variant_id": surface["id"],
            "page_name": surface["anchors"][0],
            "elements": _elements(
                list(surface["anchors"])
                + [control["label"] for control in surface["controls"]]
            ),
        })

    def label_for(transition: dict) -> str:
        if transition.get("action_label"):
            return transition["action_label"]
        if transition.get("action_labels"):
            return transition["action_labels"][0]
        return transition["action_label_pattern"] + "01"

    edges = []
    for index, transition in enumerate(oracle["transitions"], start=1):
        source_page = transition.get("source_page") or transition["source_pages"][0]
        target_page = transition["target_page"]
        if target_page == "$source":
            target_page = source_page
        source_state = state_for_page[source_page]
        if transition.get("source_surface"):
            source_state = surface_state[transition["source_surface"]]
        target_state = state_for_page[target_page]
        if transition.get("target_surface"):
            target_state = surface_state[transition["target_surface"]]
        label = label_for(transition)
        edges.append({
            "action_edge_id": f"ae_{index}",
            "source": source_state,
            "target": target_state,
            "action": {
                "action_type": "CLICK",
                "selector": {"element_label": label},
            },
            "element_label": label,
            "routing_verified": True,
            "attempts": [{
                "attempt_id": f"fixture:{index}",
                "committed": True,
                "landing_verified": True,
            }],
        })

    ledgers = []
    for page in oracle["pages"]:
        scroll = page["scroll"]
        if scroll["classification"] != "scrollable":
            continue
        ledgers.append({
            "scope_id": f"state:{state_for_page[page['id']]}:page",
            "state_ids": [state_for_page[page["id"]]],
            "role": "page",
            "classification": "scrollable",
            "termination": "viewport_stable",
            "bottom_reached": True,
            "top_restored": True,
            "steps": scroll["min_scroll_steps"],
            "complete": True,
        })
    return {
        "graph_schema_version": 3,
        "nodes": nodes,
        "action_edges": edges,
        "scroll_ledger": ledgers,
    }


def test_oracle_ids_and_generated_pages_are_consistent() -> None:
    oracle = _oracle()
    page_ids = [page["id"] for page in oracle["pages"]]
    assert len(page_ids) == len(set(page_ids)) == 8
    assert sum(page["scroll"]["classification"] == "scrollable" for page in oracle["pages"]) == 3
    assert {surface["kind"] for surface in oracle["surfaces"]} == {"popup_menu", "dialog"}

    known_pages = set(page_ids)
    for transition in oracle["transitions"]:
        sources = transition.get("source_pages") or [transition.get("source_page")]
        assert set(sources) <= known_pages
        assert transition["target_page"] == "$source" or transition["target_page"] in known_pages

    for name in ("index.html", "inspector.html"):
        rendered = (FIXTURE / name).read_text(encoding="utf-8")
        assert "__REWALK_ORACLE_JSON__" not in rendered
        match = re.search(
            r'<script type="application/json" id="fixture-oracle">(.*?)</script>',
            rendered,
            flags=re.DOTALL,
        )
        assert match
        assert json.loads(match.group(1)) == oracle


def test_qwen_shaped_responses_reuse_current_inventory_contract() -> None:
    responses = build_responses()
    persisted = json.loads((FIXTURE / "qwen_responses.json").read_text(encoding="utf-8"))
    assert persisted == responses
    assert len(responses) == 15
    required_top = {
        "page", "surface_kind", "surface_scrollable", "is_system_dialog",
        "is_interruption", "blocks",
    }
    required_element = {
        "name", "type", "interactive", "category", "selected", "group",
        "back", "enabled", "requires_permission", "blocked_reason", "stateful",
        "state_key", "state_value", "effect_scope", "reversible", "risk",
        "identity_anchor",
    }
    forbidden = {"bbox", "box", "center", "point", "x", "y", "width", "height"}

    def check_no_geometry(value) -> None:
        if isinstance(value, dict):
            assert not (forbidden & {str(key).lower() for key in value})
            for child in value.values():
                check_no_geometry(child)
        elif isinstance(value, list):
            for child in value:
                check_no_geometry(child)

    for response in responses.values():
        assert set(response) == required_top
        assert response["surface_kind"] in {"page", "dialog", "popup_menu"}
        check_no_geometry(response)
        for block in response["blocks"]:
            assert set(block) == {"role", "note", "scrollable", "elements"}
            for item in block["elements"]:
                assert set(item) == required_element
                assert item["category"] in {"navigation", "shallow", "dangerous", "display"}

    for field in required_top | required_element:
        assert field in SEMANTIC_INVENTORY_PROMPT

    stream = io.BytesIO()
    Image.new("RGB", (1365, 900), "white").save(stream, "PNG")
    stub = QwenFixtureStub("settings.tips_on")
    perception = VisualPerception(None, agent=stub, use_ocr=False)
    elements = perception.semantic_inventory(stream.getvalue())
    daily_tips = next(item for item in elements if item.name == "Daily digest")
    assert perception.last_page_name == "Settings"
    assert perception.last_surface_kind == "page"
    assert daily_tips.stateful is True and daily_tips.state_value == "on"


def test_known_node_answers_survive_reordered_category_jitter_without_stale_refs() -> None:
    from gui_rewalk.src.core.visual_traversal.capability_discovery import (
        discover_capabilities,
    )
    from gui_rewalk.src.core.visual_traversal.state.registration import (
        _merge_semantic_revisit,
        _semantic_key,
    )
    from gui_rewalk.src.core.visual_traversal.navigation.frontier import (
        FrontierContext,
        unvisited_candidates,
    )
    from gui_rewalk.src.core.visual_traversal.navigation.router import (
        is_peer_navigation_role,
    )

    stream = io.BytesIO()
    Image.new("RGB", (1365, 900), "white").save(stream, "PNG")
    frame = stream.getvalue()

    def parse(payload: dict):
        perception = VisualPerception(None, agent=None, use_ocr=False)
        perception.fixture_inventory_provider = lambda: copy.deepcopy(payload)
        return perception.semantic_inventory(frame)

    for response_key, payload in build_responses().items():
        canonical = parse(payload)
        canonical_by_key = {_semantic_key(element): element for element in canonical}
        stable_ids = {
            key: element.id for key, element in canonical_by_key.items()
        }

        replay = list(reversed(parse(payload)))
        for element in replay:
            if element.category == "navigation":
                element.category = "shallow"
            if element.el_type not in {"text", "label"}:
                element.el_type = "button" if element.el_type != "button" else "link"
            key = _semantic_key(element)
            assert key in canonical_by_key, (response_key, element.name)
            _merge_semantic_revisit(canonical_by_key[key], element)

        assert {
            key: element.id for key, element in canonical_by_key.items()
        } == stable_ids
        expected_navigation = {
            str(item.get("name") or "")
            for block in payload.get("blocks") or []
            for item in block.get("elements") or []
            if item.get("interactive") is True
            and item.get("category") == "navigation"
        }
        assert expected_navigation <= {
            element.name for element in canonical
            if element.category == "navigation"
        }, response_key

        capabilities = discover_capabilities(
            page_id=response_key.split(".", 1)[0],
            variant_id=response_key,
            state_id=response_key,
            elements=canonical,
        )
        canonical_by_id = {str(element.id): element for element in canonical}
        for capability in capabilities:
            for source in capability.get("source_elements") or []:
                element = canonical_by_id.get(str(source.get("element_id") or ""))
                assert element is not None, (response_key, source)
                assert element.name == source.get("element_label"), (
                    response_key, source, element.name)

        expected_frontier = set()
        seen_groups = set()
        for block in payload.get("blocks") or []:
            for item in block.get("elements") or []:
                if not (
                    item.get("interactive") is True
                    and item.get("category") == "navigation"
                    and item.get("selected") is not True
                    and item.get("back") is not True
                    and item.get("enabled") is not False
                    and item.get("requires_permission") is not True
                ):
                    continue
                group = ("" if is_peer_navigation_role(block.get("role") or "")
                         else str(item.get("group") or ""))
                if group and group in seen_groups:
                    continue
                if group:
                    seen_groups.add(group)
                expected_frontier.add(str(item.get("name") or ""))
        context = FrontierContext(
            state_data={response_key: {"elements": canonical}},
            region_registry=None,
            memory=SimpleNamespace(
                is_explored=lambda _name: False,
                is_explored_in_state=lambda _state, _name: False,
            ),
            explored_groups=set(),
            debug_sink=SimpleNamespace(
                enabled=False,
                record_candidate_breakdown=lambda *_args, **_kwargs: None,
            ),
            stateful_discover_only=False,
            record_abnormal_button=lambda *_args, **_kwargs: None,
            is_abnormal_button=lambda *_args, **_kwargs: False,
            stateful_scope_candidates=lambda _state, candidates: candidates,
            is_generic_name=lambda _name: False,
            is_chrome_name=lambda _name: False,
        )
        assert {element.name for element in unvisited_candidates(
            response_key, context)} == expected_frontier, response_key


def test_framework_fixture_launch_configuration_and_guest_install(monkeypatch, tmp_path) -> None:
    fixture = tmp_path / "index.html"
    fixture.write_bytes(b"<title>fixture sentinel</title>")
    commands = []

    class Controller:
        def execute_python_command(self, command: str):
            commands.append(command)
            return {"output": "fixture_ready"}

    class Env:
        controller = Controller()

    monkeypatch.setattr(app_lifecycle, "_fixture_asset_path", lambda: fixture)
    assert app_lifecycle._install_embedded_fixture_app(Env()) is True
    assert len(commands) == 1
    encoded = base64.b64encode(fixture.read_bytes()).decode("ascii")
    assert encoded in commands[0]
    assert app_lifecycle.FIXTURE_GUEST_DIR in commands[0]

    command = APP_BINARY_MAP[app_lifecycle.FIXTURE_APP_NAME]
    assert "file:///tmp/gui_rewalk_fixture/index.html" in command
    assert "--user-data-dir=/tmp/gui_rewalk_fixture/profile" in command
    assert app_lifecycle.FIXTURE_APP_NAME == "dayline"
    assert "Dayline" in APP_WINDOW_NAME_MAP[app_lifecycle.FIXTURE_APP_NAME]
    assert "rewalk fixture" in app_lifecycle.FIXTURE_APP_NAMES
    assert APP_BINARY_MAP["rewalk fixture"]
    assert APP_CACHE_CLEAR_CMDS[app_lifecycle.FIXTURE_APP_NAME] == [
        "rm -rf /tmp/gui_rewalk_fixture/profile"
    ]


def test_oracle_validator_accepts_complete_graph_and_explains_breakage() -> None:
    oracle = _oracle()
    graph = _happy_graph()
    report = validate(oracle, graph)
    assert report["status"] == "pass", report["findings"]

    graph["nodes"] = [
        node for node in graph["nodes"]
        if node["page_id"] != "observed_activity"
    ]
    graph["scroll_ledger"] = []
    broken = validate(oracle, graph)
    assert broken["status"] == "fail"
    codes = {finding["code"] for finding in broken["findings"]}
    assert "missing_page" in codes
    assert "missing_verified_transition" in codes
    assert "incomplete_scroll_scope" in codes
