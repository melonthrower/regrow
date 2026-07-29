"""Offline contracts for flag-gated map-guided post-click identity."""
from __future__ import annotations

from types import SimpleNamespace

import networkx as nx
import pytest
from PIL import Image

from gui_rewalk.src.core.visual_traversal.agents.identity import PageIdentityJudge
from gui_rewalk.src.core.visual_traversal.navigation.router import VisualRouter
from gui_rewalk.src.core.visual_traversal.runtime.contracts import (
    CandidateContext, PerceptionUnavailable, RunCursor, StageDirective,
)
from gui_rewalk.src.core.visual_traversal.runtime.execution import execute_candidate
from gui_rewalk.src.core.visual_traversal.runtime.landing import (
    _clear_stale_inherited_marker, _known_return_failure_landing,
    _refresh_verified_return_landing, register_landing,
)
from gui_rewalk.src.core.visual_traversal.state.map_guided import confirm_arrival
from gui_rewalk.src.core.visual_traversal.state import registration
from gui_rewalk.src.core.visual_traversal.visual_state import VisualStateRegistry


class _Debug:
    enabled = False

    def __init__(self):
        self.events = []

    def record_event(self, event, **payload):
        self.events.append((event, payload))


def _element(name, template=None):
    return SimpleNamespace(
        name=name, _template=template, center=[10, 10], scroll_steps=0,
        region_bbox=None, id=1, uid=f"uid-{name}", region="content",
    )


def test_button_containment_page_identity_is_removed():
    registry = VisualStateRegistry()
    assert not hasattr(registry, "identify_by_buttons")


class _Registry:
    def __init__(self, paths=None):
        self.paths = paths or {}
        self.region_sets = {}

    def known_path(self, sid):
        return self.paths.get(sid)

    def common_buttons(self):
        return frozenset({"shared"})

    def region_set_of(self, sid):
        return set(self.region_sets.get(sid, set()))

    def record_page_variant(self, sid, page_name, **kwargs):
        return f"page-{sid}", f"variant-{sid}"


def test_expected_destinations_orders_direct_source_and_dedupes():
    router = object.__new__(VisualRouter)
    router.node_out_edges = lambda _sid: {
        "zeta": {"dst": "z"},
        "network": {"dst": "target"},
        "alpha": {"dst": "target"},
        "unknown": {"dst": None},
    }
    assert router.expected_destinations("source", " Network ") == [
        "target", "source", "z"]
    assert router.expected_destinations("source", "missing") == [
        "source", "target", "z"]


def test_expected_destinations_excludes_unverified_real_graph_edge():
    graph = SimpleNamespace(graph=nx.DiGraph())
    graph.graph.add_edge(
        "source", "verified", element_label="Network", region="content",
        routing_verified=True, landing_verified=True)
    graph.graph.add_edge(
        "source", "unverified", element_label="Bluetooth", region="content",
        routing_verified=False, landing_verified=None)
    router = VisualRouter(
        graph, SimpleNamespace(_regions={}), {}, lambda _obs: None,
        lambda _name, _region, obs: obs)
    assert router.expected_destinations("source", "Bluetooth") == [
        "source", "verified"]


def test_template_support_does_not_bypass_page_identity_vlm():
    state_data = {
        "a": {"elements": [_element("one", "t1"), _element("two", "t2")]},
        "b": {"elements": [_element("other", "t3")]},
    }
    reloc = SimpleNamespace(relocate_unique=lambda template, _shot: (
        (1, 1, 0.95, 0.2) if template in {"t1", "t2"} else None))
    judge = SimpleNamespace(
        last_reason="live surface matches b",
        which_page=lambda *_a, **_k: "b")
    sid, reason = confirm_arrival(
        state_data, _Registry(), reloc, ["a", "b"], b"shot", judge,
        lambda sid: {"name": "Target" if sid == "b" else "Other"},
        current_observation={"page": "Target"})
    assert sid == "b"
    assert reason.startswith("vlm:b:")


def test_ambiguous_template_evidence_calls_vlm(tmp_path):
    paths = {}
    for sid in ("a", "b"):
        path = tmp_path / f"{sid}.png"
        path.write_bytes(sid.encode())
        paths[sid] = str(path)
    state_data = {
        "a": {"elements": [_element("one", "ta")]},
        "b": {"elements": [_element("two", "tb")]},
    }
    calls = []
    judge = SimpleNamespace(
        last_reason="content matches b",
        which_page=lambda shot, candidates, transition=None, **_kwargs: (
            calls.append((shot, candidates, transition)) or "b"),
    )
    sid, reason = confirm_arrival(
        state_data, _Registry(paths),
        SimpleNamespace(relocate_unique=lambda *_a, **_k: (1, 1, .9, .2)),
        ["a", "b"], b"shot", judge,
        lambda sid: {"name": "Target" if sid == "b" else "Other"},
        current_observation={"page": "Target"},
        transition={"source_id": "s", "clicked_label": "go"})
    assert sid == "b"
    assert reason.startswith("vlm:b:")
    assert [item["sid"] for item in calls[0][1]] == ["a", "b"]


def test_local_identity_sends_all_variant_deduplicated_neighbors():
    neighbors = [f"page-{index}" for index in range(7)]
    calls = []
    judge = SimpleNamespace(
        last_reason="last neighbor matches",
        which_page=lambda _shot, candidates, transition=None, **_kwargs: (
            calls.append([item["sid"] for item in candidates])
            or neighbors[-1]),
    )
    sid, reason = confirm_arrival(
        {item: {"elements": []} for item in neighbors},
        _Registry(), SimpleNamespace(relocate_unique=lambda *_a: None),
        neighbors, b"shot", judge, lambda sid: {"name": sid},
        current_observation={"page": neighbors[-1]})
    assert sid == neighbors[-1]
    assert reason.startswith(f"vlm:{neighbors[-1]}:")
    assert calls == [neighbors]


def test_which_page_shortlists_by_text_then_compares_one_full_screenshot(
        monkeypatch, tmp_path):
    captured = []
    candidate_path = tmp_path / "candidate.png"
    candidate_path.write_bytes(b"CANDIDATE")
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)

    def predict(_agent, role, prompt, images, _ledger):
        captured.append({"role": role, "prompt": prompt, "images": images})
        if role == "page_identity_candidate_selection":
            return '{"candidate":"C2","reason":"Clock entry points"}', None
        return '{"same":true,"reason":"same active interface"}', None

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    judge = PageIdentityJudge(object())
    candidates = [
        {"sid": "a", "descriptor": {"name": "Clock"}},
        {"sid": "b", "descriptor": {"name": "Clock main"},
         "screenshot_path": str(candidate_path)},
    ]
    assert judge.which_page(
        b"CURRENT", candidates,
        transition={"source_name": "Screen saver",
                    "clicked_label": "Expected privacy destination"},
        current_observation={
            "page": "Clock main",
            "blocks": [{"role": "main_action_area",
                        "targets": ["Transient bedtime notice"]}],
        }) == "b"
    assert captured[0]["role"] == "page_identity_candidate_selection"
    assert captured[0]["images"] == []
    assert '"candidate": "C2"' in captured[0]["prompt"]
    assert "source_id" not in captured[0]["prompt"]
    assert captured[1]["images"] == [b"CANDIDATE", b"CURRENT"]
    assert "atlas" not in captured[1]["prompt"]
    assert "图 1 是已登记截图" in captured[1]["prompt"]
    assert "当前操作界面是截图中最前方、实际接收用户下一步操作的界面" in (
        captured[1]["prompt"])
    assert "same_page_variant" in captured[1]["prompt"]
    assert "最前方、实际接收用户下一步操作的界面" in captured[1]["prompt"]
    assert "页面、对话框或功能入口组织已经不同" in captured[1]["prompt"]
    assert "滚动位置" in captured[1]["prompt"]
    assert judge.last_reason == "same active interface"

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_a, **_k: ('{"same":false,"reason":"different"}', None))
    assert judge.which_page(
        b"CURRENT", candidates,
        current_observation={"page": "Clock main"}) == "NEW"
    assert judge.last_choice == "NEW"


def test_which_page_sends_registered_and_current_full_images_without_atlas(
        monkeypatch, tmp_path):
    captured = {}
    candidate_path = tmp_path / "candidate.png"
    Image.new("RGB", (30, 40), "navy").save(candidate_path)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)

    def predict(_agent, role, prompt, images, _ledger):
        captured.update(role=role, prompt=prompt, images=images)
        return '{"same":true,"reason":"same"}', None

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    judge = PageIdentityJudge(object())
    assert judge.which_page(b"CURRENT", [{
        "sid": "stable-secret-id",
        "descriptor": {"name": "Settings"},
        "screenshot_path": str(candidate_path),
    }], current_observation={"page": "Settings"}) == "stable-secret-id"
    assert len(captured["images"]) == 2
    assert captured["images"][1] == b"CURRENT"
    assert "atlas" not in captured["prompt"]
    assert "stable-secret-id" not in captured["prompt"]


def test_which_page_preserves_same_page_variant_relationship(
        monkeypatch, tmp_path):
    candidate_path = tmp_path / "empty.png"
    candidate_path.write_bytes(b"EMPTY")
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_args, **_kwargs: (
            '{"relationship":"same_page_variant",'
            '"reason":"a newly created item is visible"}',
            None,
        ))

    judge = PageIdentityJudge(object())
    result = judge.which_page(b"POPULATED", [{
        "sid": "alarm-empty",
        "screenshot_path": str(candidate_path),
    }])

    assert result == "VARIANT:alarm-empty"
    assert judge.last_comparison_status == "same_page_variant"


def test_which_page_prefers_later_same_state_over_earlier_variant(
        monkeypatch, tmp_path):
    variant_path = tmp_path / "variant.png"
    same_path = tmp_path / "same.png"
    variant_path.write_bytes(b"VARIANT")
    same_path.write_bytes(b"SAME")
    replies = iter([
        ('{"relationship":"same_page_variant",'
         '"reason":"same page with another tab active"}', None),
        ('{"relationship":"same_state",'
         '"reason":"this registered state is the exact interface"}', None),
    ])
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_args, **_kwargs: next(replies))

    judge = PageIdentityJudge(object())
    result = judge.which_page(b"CURRENT", [
        {"sid": "source-variant", "screenshot_path": str(variant_path)},
        {"sid": "existing-state", "screenshot_path": str(same_path)},
    ])

    assert result == "existing-state"
    assert judge.last_comparison_status == "same_state"


def test_which_page_text_selector_chooses_one_candidate_for_pair_check(
        monkeypatch, tmp_path):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    first.write_bytes(b"FIRST")
    second.write_bytes(b"SECOND")
    calls = []
    replies = iter([
        ('{"candidate":"C2","reason":"best semantic match"}', None),
        ('{"same":true,"reason":"matched second"}', None),
    ])
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda _agent, _role, _prompt, images, _ledger: (
            calls.append(images) or next(replies)))
    judge = PageIdentityJudge(object())
    candidates = [
        {"sid": "a", "descriptor": {"name": "Clock"},
         "screenshot_path": str(first)},
        {"sid": "b", "descriptor": {"name": "Clock"},
         "screenshot_path": str(second)},
    ]
    assert judge.which_page(
        b"CURRENT", candidates,
        current_observation={"page": "Clock"}) == "b"
    assert calls == [[], [b"SECOND", b"CURRENT"]]
    assert judge.last_reason == "matched second"


def test_which_page_retries_remaining_candidates_after_bad_shortlist(
        monkeypatch, tmp_path):
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    first.write_bytes(b"FIRST")
    second.write_bytes(b"SECOND")
    calls = []
    replies = iter([
        ('{"candidate":"C1","reason":"first guess"}', None),
        ('{"same":false,"reason":"different controls"}', None),
        ('{"same":true,"reason":"same controls, different data"}', None),
    ])
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda _agent, role, _prompt, images, _ledger: (
            calls.append((role, images)) or next(replies)))
    judge = PageIdentityJudge(object())
    assert judge.which_page(b"CURRENT", [
        {"sid": "wrong", "descriptor": {"name": "Timer keypad"},
         "screenshot_path": str(first)},
        {"sid": "right", "descriptor": {"name": "Timer start control"},
         "screenshot_path": str(second)},
    ], current_observation={"name": "Timer start button"}) == "right"
    assert calls == [
        ("page_identity_candidate_selection", []),
        ("page_identity", [b"FIRST", b"CURRENT"]),
        ("page_identity", [b"SECOND", b"CURRENT"]),
    ]


def test_page_name_disambiguation_uses_two_full_screenshots(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)

    def predict(_agent, role, prompt, images, _ledger):
        captured.update(role=role, prompt=prompt, images=images)
        return ('{"image1_name":"Clock main",'
                '"image2_name":"Clock options"}', None)

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    result = PageIdentityJudge(object()).distinguish_names(
        b"OLD", b"NEW", shared_name="Clock", reserved_names=["Alarm"])
    assert result == ("Clock main", "Clock options")
    assert captured["role"] == "page_name_disambiguation"
    assert captured["images"] == [b"OLD", b"NEW"]
    assert "Clock" in captured["prompt"]


def test_page_name_disambiguation_accepts_existing_semantic_display_name(
        monkeypatch):
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_args, **_kwargs: (
            '{"image1_name":"Documents List View",'
            '"image2_name":"Workspace Menu Modal"}', None))

    judge = PageIdentityJudge(object())
    assert judge.distinguish_names(
        b"DOCUMENTS", b"MENU", shared_name="Documents",
        reserved_names=["Workspace Menu Modal"]) == (
            "Documents List View", "Workspace Menu Modal")
    assert "Workspace Menu Modal" in judge.last_name_disambiguation_response


def test_return_path_judge_uses_two_images_and_bounded_control(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)

    def predict(_agent, role, prompt, images, _ledger):
        captured.update(role=role, prompt=prompt, images=images)
        return ('{"decision":"EXECUTE","action":{"action_type":"CLICK"},'
                '"choice_id":"c1",'
                '"reason":"Chats returns to the previous page"}', None)

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    judge = PageIdentityJudge(object())
    decision = judge.choose_return(
        b"SOURCE", b"TARGET", source_name="Chats", target_name="Contacts",
        transition="Open Contacts", candidates=[
            {"choice_id": "c0", "name": "Add contact"},
            {"choice_id": "c1", "name": "Chats"},
        ])

    assert decision["decision"] == "EXECUTE"
    assert decision["action"] == {
        "action_type": "CLICK", "parameters": {}}
    assert decision["choice_id"] == "c1"
    assert captured["role"] == "return_path"
    assert captured["images"] == [b"SOURCE", b"TARGET"]

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_a, **_k: (
            '{"decision":"EXECUTE","action":{"action_type":"CLICK"},'
            '"choice_id":"not-allowed","reason":"bad"}',
            None))
    rejected = judge.choose_return(
        b"SOURCE", b"TARGET", source_name="Chats", target_name="Contacts",
        transition="Open Contacts",
        candidates=[{"choice_id": "c0", "name": "Chats"}])
    assert rejected["decision"] == "DEFER"


def test_return_path_judge_accepts_androidworld_swipe(monkeypatch):
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_a, **_k: (
            '{"decision":"EXECUTE","action":'
            '{"action_type":"swipe","direction":"down"},'
            '"choice_id":"","reason":"The screen says swipe down to exit"}',
            None))

    decision = PageIdentityJudge(object()).choose_return(
        b"SOURCE", b"TARGET", source_name="Fullscreen Mode Instruction",
        target_name="Screen saver", transition="Got it", candidates=[],
        platform="android")

    assert decision["decision"] == "EXECUTE"
    assert decision["action"] == {
        "action_type": "swipe", "direction": "down"}


def test_return_path_judge_normalizes_choice_nested_inside_action(monkeypatch):
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_a, **_k: (
            '{"decision":"EXECUTE","action":'
            '{"action_type":"click","choice_id":"c0"},'
            '"reason":"Close the current search view"}', None))

    decision = PageIdentityJudge(object()).choose_return(
        b"CHATS", b"SEARCH", source_name="Chats",
        target_name="Chat Search", transition="Search chats",
        candidates=[{"choice_id": "c0", "name": "Search chats"}],
        platform="android")

    assert decision == {
        "decision": "EXECUTE",
        "action": {"action_type": "click"},
        "choice_id": "c0",
        "reason": "Close the current search view",
    }


def test_return_path_judge_can_explicitly_choose_no_action(monkeypatch):
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_a, **_k: (
            '{"decision":"NO_ACTION","action":{},"choice_id":"",'
            '"reason":"The observed transition was already Back"}', None))

    decision = PageIdentityJudge(object()).choose_return(
        b"SOUND", b"ALARMS", source_name="Alarm sound",
        target_name="Alarm list", transition="Back", candidates=[],
        platform="android")

    assert decision["decision"] == "NO_ACTION"
    assert decision["action"] == {}


def _map_host(registry, state_data, router, judge):
    host = SimpleNamespace(
        registry=registry, _state_data=state_data, router=router,
        page_judge=judge, _pending_transition={
            "source_id": "source", "clicked_label": "Network"},
        _map_guided_bypass_once=False, review_debug=_Debug(),
        _node_descriptor=lambda sid: {
            "name": str((state_data.get(sid) or {}).get("page_name") or sid)},
        app_name="demo",
        perception=SimpleNamespace(use_vlm_grounding=True),
    )
    return host


def test_new_page_name_collision_repairs_labels_without_changing_ids(tmp_path):
    old_path = tmp_path / "old.png"
    old_path.write_bytes(b"OLD")
    registry = SimpleNamespace(
        _page_names={"old": "Clock"},
        variant_id_of=lambda sid: "variant-old" if sid == "old" else None,
        states_for_variant=lambda variant: (
            ("old",) if variant == "variant-old" else ()),
        known_path=lambda sid: str(old_path) if sid == "old" else None,
    )
    graph = nx.DiGraph()
    graph.add_node("old", page_name="Clock", page_id="page-old",
                   variant_id="variant-old")
    state_data = {"old": {
        "elements": [], "page_name": "Clock", "page_id": "page-old",
        "variant_id": "variant-old", "observed_facts": {},
    }}
    host = SimpleNamespace(
        registry=registry, graph=SimpleNamespace(graph=graph), writer=None,
        _state_data=state_data, review_debug=_Debug(),
        page_judge=SimpleNamespace(
            same_page=lambda *_a, **_k: False,
            distinguish_names=lambda *_a, **_k: (
                "Clock main", "Clock options")),
    )

    reused, current_name = registration._resolve_page_name_collision(
        host, b"NEW", "Clock")

    assert reused == ""
    assert current_name == "Clock options"
    assert state_data["old"]["page_name"] == "Clock main"
    assert state_data["old"]["page_id"] == "page-old"
    assert state_data["old"]["variant_id"] == "variant-old"
    assert graph.nodes["old"]["page_name"] == "Clock main"
    assert registry._page_names == {"old": "Clock main"}


def test_page_name_collision_visually_reuses_existing_node(tmp_path):
    first_path = tmp_path / "home-menu.png"
    second_path = tmp_path / "documents-menu.png"
    first_path.write_bytes(b"HOME MENU")
    second_path.write_bytes(b"DOCUMENTS MENU")
    registry = SimpleNamespace(
        known_path=lambda sid: str(
            first_path if sid == "home-menu" else second_path),
        variant_id_of=lambda sid: sid,
        states_for_variant=lambda variant: (variant,),
    )
    compared = []

    def same_page(known, current):
        compared.append((known, current))
        return known == b"DOCUMENTS MENU"

    host = SimpleNamespace(
        registry=registry,
        _state_data={
            "home-menu": {"page_name": "Workspace Menu"},
            "documents-menu": {"page_name": "Workspace Menu"},
        },
        review_debug=_Debug(),
        page_judge=SimpleNamespace(
            same_page=same_page,
            distinguish_names=lambda *_a, **_k: pytest.fail(
                "a visual match must be reused before renaming")),
    )

    reused, page_name = registration._resolve_page_name_collision(
        host, b"CURRENT MENU", "Workspace Menu")

    assert reused == "documents-menu"
    assert page_name == "Workspace Menu"
    assert compared == [
        (b"HOME MENU", b"CURRENT MENU"),
        (b"DOCUMENTS MENU", b"CURRENT MENU"),
    ]


def test_flag_off_never_calls_map_judge(monkeypatch):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "0")
    judge = SimpleNamespace(which_page=lambda *_a, **_k: pytest.fail("judge called"))
    host = _map_host(_Registry(), {}, SimpleNamespace(
        expected_destinations=lambda *_a: pytest.fail("router called")), judge)
    assert registration._try_map_guided(host, b"shot") == (None, None, None)


def test_semantic_unknown_action_still_uses_two_layer_candidates(monkeypatch):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "1")
    router = SimpleNamespace(expected_destinations=lambda *_a: ["source"])
    host = _map_host(
        _Registry(), {}, router,
        SimpleNamespace(which_page=lambda *_a, **_k: "NEW", last_reason="new"))
    host._pending_transition = {
        "source_id": "source", "clicked_label": " More Options "}
    host.perception.use_semantic_inventory = True
    assert registration._try_map_guided(host, b"shot") == (None, None, None)
    assert any(name == "map_guided_decision" for name, _ in host.review_debug.events)


def test_semantic_known_direct_destination_keeps_fast_path(monkeypatch):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "1")
    from gui_rewalk.src.core.visual_traversal.state import map_guided

    registry = _Registry()
    registry.region_sets["network"] = {"semantic:content:x"}
    data = {"network": {"elements": [_element("Wired")],
                        "page_name": "Network"}}
    router = SimpleNamespace(
        node_out_edges=lambda _sid: {
            "network": {"dst": "network", "provenance": "direct_verified"}},
        expected_destinations=lambda *_a: ["network"])
    host = _map_host(registry, data, router, SimpleNamespace())
    host.perception.use_semantic_inventory = True
    monkeypatch.setattr(
        map_guided, "confirm_arrival",
        lambda *_a, **_k: ("network", "verified-direct"))
    result, arrival, names = registration._try_map_guided(host, b"shot")
    assert result is None
    assert arrival is None and names is None
    assert host._map_guided_preferred_state == "network"
    assert getattr(host, "_map_guided_inherited", None) is None


@pytest.mark.parametrize("transition", [
    {"source_id": "network", "clicked_label": "Bluetooth",
     "requires_fresh_observation": True},
    {"source_id": "network", "clicked_label": "Expand",
     "visual_changed": True},
])
def test_effectful_same_page_match_requires_fresh_observation(
        monkeypatch, transition):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "1")
    from gui_rewalk.src.core.visual_traversal.state import map_guided

    data = {"network": {
        "elements": [_element("Bluetooth")], "page_name": "Network"}}
    host = _map_host(
        _Registry(), data,
        SimpleNamespace(expected_destinations=lambda *_a: ["network"]),
        SimpleNamespace())
    host._pending_transition = transition
    monkeypatch.setattr(
        map_guided, "confirm_arrival",
        lambda *_a, **_k: ("network", "known-same-page"))

    assert registration._try_map_guided(host, b"live-after") == \
        (None, None, None)
    assert getattr(host, "_map_guided_inherited", None) is None


def test_page_vlm_can_reuse_without_running_perception(monkeypatch):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "1")
    old_reloc = registration._reloc
    registration._reloc = SimpleNamespace(
        relocate_unique=lambda template, _shot: (1, 1, .95, .2))
    try:
        registry = _Registry()
        registry.region_sets["network"] = {"region:content"}
        data = {"network": {"elements": [
            _element("wired", "t1"), _element("proxy", "t2")],
            "page_name": "Network"}}
        host = _map_host(
            registry, data,
            SimpleNamespace(expected_destinations=lambda *_a: ["network"]),
            SimpleNamespace(
                last_reason="same live interface",
                which_page=lambda *_a, **_k: "network"),
        )
        host.perception.detect_and_name = lambda *_a: pytest.fail("grounding called")
        result, _elements, _names = registration._try_map_guided(
            host, b"shot", current_observation={"page": "Network"})
        assert result == ("network", False)
        assert host._map_guided_inherited["state_id"] == "network"
        assert host._last_arrival_rset == {"region:content"}
        assert set(host._last_arrival_names) == {"wired", "proxy"}
    finally:
        registration._reloc = old_reloc


def test_global_fallback_adds_every_page_before_grounding(monkeypatch, tmp_path):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "1")
    local = tmp_path / "local.png"; local.write_bytes(b"local")
    remote_path = tmp_path / "remote.png"; remote_path.write_bytes(b"remote")
    registry = _Registry({"local": str(local), "remote": str(remote_path)})
    calls = []

    class Judge:
        last_reason = ""
        def which_page(self, _shot, candidates, transition=None):
            calls.append([item["sid"] for item in candidates])
            self.last_reason = "new locally" if len(calls) == 1 else "remote match"
            return "NEW" if len(calls) == 1 else "remote"

    data = {
        "local": {"elements": [], "page_name": "Local"},
        "remote": {"elements": [_element("remote action")],
                   "page_name": "Remote"},
    }
    host = _map_host(registry, data, SimpleNamespace(
        expected_destinations=lambda *_a: ["local"]), Judge())
    host.perception.detect_and_name = lambda _shot: pytest.fail(
        "known all-page match must skip grounding")
    result, pregrounded, names = registration._try_map_guided(
        host, b"shot", current_observation={"page": "Remote"})
    assert result == ("remote", False)
    assert pregrounded is None and names is None
    assert calls == [["local"], ["local", "remote"]]


def test_vlm_overlay_choice_is_not_rejected_by_framework_labels(monkeypatch):
    monkeypatch.setenv("GUIWALK_MAP_GUIDED_ID", "1")
    from gui_rewalk.src.core.visual_traversal.state import map_guided

    data = {
        "documents": {"elements": [], "page_name": "Documents",
                      "surface_kind": "page"},
        "home_menu": {"elements": [_element("Close menu")],
                      "page_name": "Home", "surface_kind": "popup_menu"},
    }
    host = _map_host(
        _Registry(), data,
        SimpleNamespace(expected_destinations=lambda *_a: ["home_menu"]),
        SimpleNamespace())
    host.perception.use_semantic_inventory = True
    host._pending_transition = {
        "source_id": "documents", "clicked_label": "More options"}
    monkeypatch.setattr(
        map_guided, "confirm_arrival",
        lambda *_a, **_k: ("home_menu", "same shared menu"))

    assert registration._try_map_guided(host, b"documents-menu") == \
        (None, None, None)
    assert host._map_guided_preferred_state == "home_menu"


def test_candidate_payloads_deduplicate_registered_variant(tmp_path):
    from gui_rewalk.src.core.visual_traversal.state.map_guided import \
        candidate_payloads

    registry = _Registry()
    registry.variant_id_of = lambda sid: {
        "a": "shared", "a-copy": "shared", "b": "other"}[sid]
    payloads = candidate_payloads(
        ["a", "a-copy", "b"], registry,
        lambda sid: {"name": "Same" if sid != "b" else "Other"},
        page_name="Same")
    assert [item["sid"] for item in payloads] == ["a", "b"]


def test_global_fallback_skips_duplicate_variant_round():
    registry = _Registry()
    registry.variant_id_of = lambda _sid: "shared"
    calls = []
    judge = SimpleNamespace(
        last_reason="no match",
        which_page=lambda _shot, candidates, **_kwargs:
        calls.append([item["sid"] for item in candidates]) or "NEW",
    )
    state_id, reason = confirm_arrival(
        {}, registry, None, ["a"], b"shot", judge,
        lambda _sid: {"name": "Same"},
        current_observation={"page": "Same"},
        fallback_candidate_ids=["a", "a-copy"])
    assert state_id is None
    assert calls == [["a"]]
    assert reason.startswith("vlm:NEW:")


@pytest.mark.parametrize("raises", [False, True])
def test_pending_transition_is_scoped_and_restored(raises):
    seen = []
    host = SimpleNamespace(_pending_transition={"prior": True})
    def register(*_args):
        seen.append(dict(host._pending_transition))
        if raises:
            raise RuntimeError("boom")
        return "sid", False
    host._register = register
    if raises:
        with pytest.raises(RuntimeError):
            register_landing(host, {}, [], [], {"source_id": "s"})
    else:
        assert register_landing(
            host, {}, [], [], {"source_id": "s"}).state_id == "sid"
    assert seen == [{"source_id": "s"}]
    assert host._pending_transition == {"prior": True}


def test_landing_carries_fresh_elements_separately_from_node_history():
    fresh = _element("Live switch")
    fresh.state_key = "setting.enabled"
    fresh.state_value = "on"
    host = SimpleNamespace()

    def register(*_args):
        host._last_live_observation_elements = [fresh]
        return "old-node", False

    host._register = register
    result = register_landing(host, {}, [], [], {"source_id": "old-node"})

    assert result.observation_fresh is True
    assert result.live_elements == [fresh]


def test_source_local_occurrence_reuses_page_but_forces_new_state():
    from gui_rewalk.src.core.visual_traversal.state import registration

    live = _element("Visible app")
    host = SimpleNamespace(
        _pending_transition={
            "source_id": "storage-apps",
            "clicked_label": "Search",
            "force_new_occurrence": True,
            "matched_page_state_id": "all-apps-search",
        },
        _state_data={
            "storage-apps": {"page_id": "page-storage-apps"},
            "all-apps-search": {"page_id": "page-search"},
        },
        router=SimpleNamespace(
            expected_destinations=lambda *_args: ["all-apps-search"]),
        page_judge=SimpleNamespace(
            which_page=lambda *_args, **_kwargs:
            pytest.fail("page identity should not run twice")),
        registry=SimpleNamespace(),
        review_debug=_Debug(),
        _map_guided_bypass_once=False,
        perception=SimpleNamespace(use_semantic_inventory=True),
    )

    fast, arrival, names = registration._try_map_guided(
        host, b"same-search", arrival_elements=[live],
        current_observation={"name": "Search", "targets": ["Visible app"]})

    assert fast is None
    assert arrival == [live]
    assert names == ["Visible app"]
    assert host._map_guided_preferred_state is None
    assert host._map_guided_force_new is True
    assert host._map_guided_occurrence_page_state == "all-apps-search"


def test_verified_return_refreshes_live_registration_before_reconcile():
    calls = []
    host = SimpleNamespace(
        _state_data={
            "target": {"path": [{"target": 1}], "replay_hints": [None]},
        },
        _register=lambda obs, path, hints: (
            calls.append((obs, path, hints)) or ("target", False)),
    )

    state_id, path, hints = _refresh_verified_return_landing(
        host, {"screenshot": b"restored"}, "target")

    assert state_id == "target"
    assert path == [{"target": 1}]
    assert hints == [None]
    assert calls == [(
        {"screenshot": b"restored"}, [{"target": 1}], [None])]


def test_failed_return_refresh_discards_stale_reconcile_evidence():
    def fail_register(*_args):
        raise PerceptionUnavailable("temporary VLM failure")

    host = SimpleNamespace(
        _state_data={"target": {"path": [], "replay_hints": []}},
        _register=fail_register,
        _last_arrival_rset={"stale-root"},
        _last_arrival_names=["stale"],
        _last_arrival_page_name="Stale root",
    )

    assert _refresh_verified_return_landing(
        host, {"screenshot": b"restored"}, "target") == (
            "target", [], [])
    assert host._last_arrival_rset == set()
    assert host._last_arrival_names == []
    assert host._last_arrival_page_name == ""


def test_return_restore_failure_continues_from_known_actual_landing():
    host = SimpleNamespace(
        _state_data={
            "actual": {"path": [{"actual": 1}], "replay_hints": [None]},
        },
        _route_blocked_targets=set(),
    )
    result = SimpleNamespace(
        action_dispatched=True, landed_id="actual",
        failure_kind="target_restore_failed",
    )

    assert _known_return_failure_landing(host, result, "target") == (
        "actual", [{"actual": 1}], [None])
    assert host._route_blocked_targets == {"target"}


def test_unknown_return_failure_still_fails_closed():
    host = SimpleNamespace(_state_data={}, _route_blocked_targets=set())
    result = SimpleNamespace(
        action_dispatched=True, landed_id=None,
        failure_kind="return_identity_unknown",
    )

    assert _known_return_failure_landing(host, result, "target") is None
    assert host._route_blocked_targets == set()


def test_unattempted_return_probe_stays_on_known_target():
    host = SimpleNamespace(
        _state_data={"target": {"path": [], "replay_hints": []}},
        _route_blocked_targets=set(),
    )
    result = SimpleNamespace(
        action_dispatched=False, landed_id="target",
        failure_kind="return_control_not_attempted",
    )

    assert _known_return_failure_landing(host, result, "target") == (
        "target", [], [])
    assert host._route_blocked_targets == set()


def test_landing_outcome_clears_marker_for_noninherited_current_state():
    host = SimpleNamespace(
        _map_guided_inherited={"state_id": "fast-target"})
    _clear_stale_inherited_marker(host, "source")
    assert host._map_guided_inherited is None

    host._map_guided_inherited = {"state_id": "fast-target"}
    _clear_stale_inherited_marker(host, "fast-target")
    assert host._map_guided_inherited == {"state_id": "fast-target"}


@pytest.mark.parametrize("scroll_steps", [0, 1])
def test_inherited_target_failure_recovers_before_retire(scroll_steps):
    elem = _element("Network Proxy")
    elem.scroll_steps = scroll_steps
    plan = CandidateContext(
        element=elem, decision_reason="test", is_seed=False,
        is_stateful=False, is_restore=False, mutation_id="",
        stateful_evidence={}, active_mutation=None, pre_click_id=None)
    debug = _Debug(); registrations = []; failures = []
    host = SimpleNamespace(
        _map_guided_inherited={"state_id": "old"},
        _map_guided_bypass_once=False,
        _live_center_for=lambda *_a: None,
        _retire_live_noninteractive_reclassification=lambda *_a: pytest.fail(
            "historical inherited element retired before identity recovery"),
        _register=lambda obs, path, hints: (
            registrations.append((obs, path, hints)) or ("corrected", False)),
        _state_data={"corrected": {"path": [{"fixed": 1}],
                                   "replay_hints": [{"hint": 1}]}},
        _record_click_failure=lambda *_a: failures.append(1),
        _maybe_save=lambda: None, review_debug=debug, _is_touch=False,
    )
    cursor = RunCursor("old", {"screenshot": b"shot"}, [{"old": 1}], [])
    outcome = execute_candidate(host, cursor, plan)
    assert outcome.directive == StageDirective.CONTINUE
    assert outcome.cursor.state_id == "corrected"
    assert outcome.cursor.path == [{"fixed": 1}]
    assert len(registrations) == 1
    assert failures == []
    assert host._map_guided_inherited is None


def test_failed_forced_registration_records_one_failure_per_scheduled_attempt():
    elem = _element("Missing")
    plan = CandidateContext(
        element=elem, decision_reason="test", is_seed=False,
        is_stateful=False, is_restore=False, mutation_id="",
        stateful_evidence={}, active_mutation=None, pre_click_id=None)
    registrations = []; failures = []
    def fail_register(*_args):
        registrations.append(1)
        raise RuntimeError("offline failure")
    host = SimpleNamespace(
        _map_guided_inherited={"state_id": "old"},
        _map_guided_bypass_once=False,
        _live_center_for=lambda *_a: None,
        _retire_live_noninteractive_reclassification=lambda *_a: False,
        _register=fail_register, _state_data={},
        _record_click_failure=lambda *_a: failures.append(1),
        _maybe_save=lambda: None, review_debug=_Debug(), _is_touch=False,
    )
    cursor = RunCursor("old", {"screenshot": b"shot"}, [], [])
    first = execute_candidate(host, cursor, plan)
    second = execute_candidate(host, first.cursor, plan)
    assert first.directive == second.directive == StageDirective.CONTINUE
    assert len(registrations) == 1
    assert len(failures) == 2
    assert host._map_guided_inherited is None


def test_visible_target_rebind_failure_returns_to_scheduler_with_history():
    elem = _element("Settings")
    plan = CandidateContext(
        element=elem, decision_reason="test", is_seed=False,
        is_stateful=False, is_restore=False, mutation_id="",
        stateful_evidence={}, active_mutation=None, pre_click_id="settings",
        action={"action_type": "CLICK"}, targeted=True)
    failures = []

    class Env:
        def step(self, _action, pause=None):
            pytest.fail("an ungrounded target must not be clicked")

    host = SimpleNamespace(
        _map_guided_inherited=None, _is_touch=False,
        _live_center_for=lambda *_a: None,
        _retire_live_noninteractive_reclassification=lambda *_a: False,
        _record_click_failure=lambda *_a: failures.append(1) or len(failures),
        _verify_navigation_effect=False, review_debug=_Debug(),
        _edge_label=lambda *_a: "Settings",
        _portable_graph_action=lambda action, _elem: action,
        _stateful_edge_label=lambda _elem: "",
        _stateful_inflight=None, _action_count=0,
        graph=SimpleNamespace(), _settle_enabled=False,
        _ensure_on_app=lambda obs: (obs, False, True),
        env=Env(), _maybe_save=lambda: None,
    )

    outcome = execute_candidate(
        host, RunCursor("settings", {"screenshot": b"before"}), plan)

    assert outcome.directive is StageDirective.CONTINUE
    assert failures == [1]


def test_registration_scoped_preferred_does_not_leak_between_landings(monkeypatch):
    from gui_rewalk.src.core.visual_traversal.state import registration

    observed = {}
    host = SimpleNamespace(
        perception=SimpleNamespace(
            use_semantic_inventory=True, last_page_name="Clock"),
        _registration_preferred_state_once="clock",
        _map_guided_preferred_state="stale-dialog",
        _map_guided_force_new=True,
    )
    monkeypatch.setattr(
        registration, "_semantic_inventory_for_landing",
        lambda _host, _shot: ["live"])

    def try_identity(current, _shot, **_kwargs):
        observed["preferred_before_identity"] = (
            current._map_guided_preferred_state)
        return None, None, None

    def register_semantic(current, *_args, **_kwargs):
        observed["preferred_at_registration"] = (
            current._map_guided_preferred_state)
        return "clock", False

    monkeypatch.setattr(registration, "_try_map_guided", try_identity)
    monkeypatch.setattr(
        registration, "_register_semantic_observation", register_semantic)

    assert registration.register_observation(
        host, {"screenshot": b"current"}, []) == ("clock", False)
    assert observed == {
        "preferred_before_identity": "clock",
        "preferred_at_registration": "clock",
    }
    assert not hasattr(host, "_registration_preferred_state_once")


def test_known_fixture_revisit_keeps_registered_readable_name(monkeypatch):
    """A coarse live fixture label must not rename an identified old node."""
    host = SimpleNamespace(
        _state_data={"menu": {"page_name": "Workspace Menu Overlay"}},
        perception=SimpleNamespace(last_page_name="Home"),
        _map_guided_preferred_state="menu",
    )

    assert registration._preferred_page_name(host, "Home") == (
        "Workspace Menu Overlay")
