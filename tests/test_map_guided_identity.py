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


def test_button_containment_cannot_cross_selected_primary_tabs():
    registry = VisualStateRegistry()
    shared = {"chats", "contacts", "explore", "me"}
    registry._buttons = {
        "chats": frozenset(shared | {"selected:chats", "open chat"}),
        "contacts": frozenset(shared | {"selected:contacts", "open alex"}),
        "explore": frozenset(shared | {
            "selected:explore", "saved messages", "moments", "scan"}),
        "chat": frozenset({"back", "message", "info"}),
        "info": frozenset({"back", "members", "clear history"}),
        "contact": frozenset({"back", "send message", "favorite"}),
        "sheet": frozenset({"close", "photo", "camera"}),
    }
    current_me = [
        "selected:Me", "Chats", "Contacts", "Explore", "Me",
        "Saved messages", "Settings",
    ]

    assert registry.identify_by_buttons(current_me) is None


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
    assert [item["sid"] for item in calls[0][1]] == ["b"]


def test_local_identity_sends_only_the_same_name_neighbor():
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
    assert calls == [[neighbors[-1]]]


def test_which_page_compares_one_same_name_full_screenshot(monkeypatch, tmp_path):
    captured = {}
    candidate_path = tmp_path / "candidate.png"
    candidate_path.write_bytes(b"CANDIDATE")
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)

    def predict(_agent, role, prompt, images, _ledger):
        captured.update(role=role, prompt=prompt, images=images)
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
    assert captured["images"] == [b"CANDIDATE", b"CURRENT"]
    assert "atlas" not in captured["prompt"]
    assert "registered interface" in captured["prompt"]
    assert "frontmost interface that currently owns interaction" in captured["prompt"]
    assert "provides its own functional entry points" in captured["prompt"]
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


def test_which_page_refuses_ambiguous_same_name_without_model_call(monkeypatch):
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        lambda *_a, **_k: pytest.fail("ambiguous names must be repaired first"))
    judge = PageIdentityJudge(object())
    candidates = [
        {"sid": "a", "descriptor": {"name": "Clock"}},
        {"sid": "b", "descriptor": {"name": "Clock"}},
    ]
    assert judge.which_page(
        b"CURRENT", candidates,
        current_observation={"page": "Clock"}) == "NEW"
    assert judge.last_reason == "same-name candidate is not unique"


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
    assert decision["action"] == {"action_type": "CLICK"}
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
        page_judge=SimpleNamespace(distinguish_names=lambda *_a, **_k: (
            "Clock main", "Clock options")),
    )

    current_name = registration._disambiguate_new_page_name(
        host, "new", b"NEW", "Clock")

    assert current_name == "Clock options"
    assert state_data["old"]["page_name"] == "Clock main"
    assert state_data["old"]["page_id"] == "page-old"
    assert state_data["old"]["variant_id"] == "variant-old"
    assert graph.nodes["old"]["page_name"] == "Clock main"
    assert registry._page_names == {
        "old": "Clock main", "new": "Clock options"}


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
    registry.identify_by_buttons = lambda _names: "remote"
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
    assert calls == [[], ["remote"]]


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
    assert [item["sid"] for item in payloads] == ["a"]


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
        _scroll_to_steps=lambda _steps: {"screenshot": b"shot"},
    )
    cursor = RunCursor("old", {"screenshot": b"shot"}, [{"old": 1}], [])
    outcome = execute_candidate(host, cursor, plan)
    assert outcome.directive == StageDirective.CONTINUE
    assert outcome.cursor.state_id == "corrected"
    assert outcome.cursor.path == [{"fixed": 1}]
    assert len(registrations) == 1
    assert failures == []
    assert host._map_guided_inherited is None


def test_below_fold_replay_starts_from_registered_top_view():
    elem = _element("View weekly summary")
    elem.scroll_steps = 2
    elem.center = [0, 0]
    plan = CandidateContext(
        element=elem, decision_reason="test", is_seed=False,
        is_stateful=False, is_restore=False, mutation_id="",
        stateful_evidence={}, active_mutation=None, pre_click_id=None)
    calls = []

    class Env:
        def step(self, action, pause=None):
            calls.append(("env", action.get("action_type")))
            return {"screenshot": b"clicked"}

    host = SimpleNamespace(
        _map_guided_inherited=None, _is_touch=False,
        _screen_wh=lambda _obs: (1365, 900), env=Env(),
        _router_restore_canonical_top=lambda state, obs, steps: (
            calls.append(("restore", state, steps))
            or {"screenshot": b"top"}),
        _scroll_to_steps=lambda steps: (
            calls.append(("scroll", steps))
            or {"screenshot": b"scrolled"}),
        _live_center_for=lambda _elem, obs: (
            calls.append(("ground", obs["screenshot"])) or [700, 720]),
        _verify_navigation_effect=False, review_debug=_Debug(),
        _edge_label=lambda *_a: "View weekly summary",
        _portable_graph_action=lambda action, _elem: action,
        _stateful_edge_label=lambda _elem: "",
        _stateful_inflight=None, _action_count=0,
        graph=SimpleNamespace(), _settle_enabled=False,
        _ensure_on_app=lambda obs: (obs, False, True),
        _record_click_failure=lambda *_a: pytest.fail("unexpected failure"),
        _retire_live_noninteractive_reclassification=lambda *_a: False,
        _maybe_save=lambda: None,
    )
    cursor = RunCursor("activity", {"screenshot": b"offset"}, [], [])
    outcome = execute_candidate(host, cursor, plan)

    assert outcome.directive == StageDirective.RECOVERY
    assert calls.index(("restore", "activity", 2)) < calls.index(("scroll", 2))
    assert ("ground", b"scrolled") in calls
    assert outcome.attempt.action["parameters"]["x"] == 700
    assert outcome.attempt.action["parameters"]["y"] == 720


def test_failed_forced_registration_does_not_loop_and_keeps_old_failure_policy():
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
