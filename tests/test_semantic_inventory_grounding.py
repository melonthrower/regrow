from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from gui_rewalk.src.core.visual_traversal import visual_cache
from gui_rewalk.src.core.visual_traversal.agents.review import AnnotationReviewer
from gui_rewalk.src.core.visual_traversal.artifacts import ArtifactWriter
from gui_rewalk.src.core.visual_traversal.live_targeting import LiveTargeting
from gui_rewalk.src.core.visual_traversal.visual_perception import (
    ACTIVE_SURFACE_POPUP_MENU,
    VisualElement,
    VisualPerception,
)


def _frame(width=200, height=120):
    stream = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(stream, "PNG")
    return stream.getvalue()


def test_inventory_is_bbox_free_and_region_ids_are_local(monkeypatch):
    response = {
        "page": "Alarm", "surface_kind": "page", "blocks": [{
            "id": "untrusted-b0", "role": "primary_navigation",
            "page_identity": True, "elements": [
                {"name": "Alarm", "type": "tab", "category": "navigation",
                 "interactive": True, "selected": True, "identity_anchor": True},
                {"name": "Clock", "type": "tab", "category": "navigation",
                 "interactive": True, "selected": False, "identity_anchor": True,
                 "stateful": True, "state_key": "nav_selection",
                 "state_value": "on", "effect_scope": "function_set",
                 "reversible": True, "risk": "none"},
                {"name": "Vibrate", "type": "switch", "category": "navigation",
                 "interactive": True, "selected": False, "identity_anchor": True,
                 "stateful": True, "state_key": "vibrate",
                 "state_value": "off", "effect_scope": "function_set",
                 "reversible": True, "risk": "none"},
            ]}]
    }
    monkeypatch.setattr(
        visual_cache, "predict_mm_role",
        lambda *args, **kwargs: (json.dumps(response), None, None))
    perception = VisualPerception(None, agent=object(), use_ocr=False)
    elements = perception.semantic_inventory(_frame())
    assert [item.name for item in elements] == ["Alarm", "Clock", "Vibrate"]
    assert all(item.bbox_xywh == [0, 0, 0, 0] for item in elements)
    assert all(item.center == [0, 0] for item in elements)
    assert all(item.geometry_status == "semantic_only" for item in elements)
    block = perception.last_semantic_blocks[0]
    assert block["local_id"] == "b0"
    assert "bbox" not in json.dumps(block).casefold()
    assert "region_id" not in block
    assert all(item.region_id == "b0" for item in elements)
    clock = elements[1]
    assert clock.selected is False and clock.stateful is False
    assert clock.el_type == "target" and clock.category == "navigation"
    assert (clock.state_key, clock.state_value, clock.effect_scope,
            clock.reversible, clock.risk) == ("", "", "", None, "")
    switch = elements[2]
    assert switch.stateful is False and switch.state_key == ""


def test_fixture_inventory_provider_bypasses_semantic_model(monkeypatch):
    monkeypatch.setattr(
        visual_cache, "predict_mm_role",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("semantic inventory model must be bypassed")))
    perception = VisualPerception(None, agent=object(), use_ocr=False)
    perception.fixture_inventory_provider = lambda: {
        "page": "Chats", "surface_kind": "page", "blocks": [{
            "role": "top_app_bar", "fixture_oracle": True,
            "scrollable": False, "elements": [{
                "name": "Search chats", "type": "button",
                "category": "navigation", "interactive": True,
                "enabled": True, "identity_anchor": True,
            }],
        }],
    }
    elements = perception.semantic_inventory(_frame())
    assert [element.name for element in elements] == ["Search chats"]
    assert perception.last_page_name == "Chats"
    assert perception.last_semantic_blocks[0]["fixture_oracle"] is True
    assert elements[0].geometry_status == "semantic_only"


def test_semantic_inventory_receives_navigation_context(monkeypatch):
    captured = {}
    response = {
        "page": "Screen saver", "surface_kind": "page", "blocks": [{
            "role": "content", "elements": [{
                "name": "12:30", "type": "text", "category": "display",
                "interactive": False,
            }],
        }],
    }

    def predict(_agent, _role, prompt, *_args, **_kwargs):
        captured["prompt"] = prompt
        return json.dumps(response), None, None

    monkeypatch.setattr(visual_cache, "predict_mm_role", predict)
    VisualPerception(None, agent=object(), use_ocr=False).semantic_inventory(
        _frame(), navigation_context=(
            "Previous page: Fullscreen Mode Instruction\n"
            "Action/control that opened the current frame: Got it\n"
            "The previous page itself was reached via Screen saver."))

    assert "NAVIGATION CONTEXT" in captured["prompt"]
    assert "Screen saver" in captured["prompt"]
    assert "do not discard a clear source/action chain" in captured["prompt"]


def test_popup_surface_conflict_retries_whole_frame_instead_of_selecting_block(
    monkeypatch,
):
    inconsistent = {
        "page": "Clock", "surface_kind": "page", "surface_scrollable": False,
        "blocks": [{
            "role": "popup_menu", "scrollable": False,
            "elements": [
                {"name": "Screen saver", "type": "menu_item",
                 "category": "navigation", "interactive": True},
                {"name": "Settings", "type": "menu_item",
                 "category": "navigation", "interactive": True},
            ],
        }, {
            "role": "primary_navigation", "scrollable": False,
            "elements": [{"name": "Clock", "type": "tab",
                          "category": "navigation", "interactive": True,
                          "selected": True}],
        }],
    }
    corrected = {
        "page": "Clock", "surface_kind": "popup_menu",
        "surface_scrollable": False,
        "blocks": [{
            "role": "popup_menu", "scrollable": False,
            "elements": [
                {"name": "Screen saver", "type": "menu_item",
                 "category": "navigation", "interactive": True},
                {"name": "Settings", "type": "menu_item",
                 "category": "navigation", "interactive": True},
            ],
        }],
    }
    responses = iter([inconsistent, corrected])
    prompts = []

    def predict(_agent, _role, prompt, *_args, **_kwargs):
        prompts.append(prompt)
        return json.dumps(next(responses)), None, None

    monkeypatch.setattr(
        visual_cache, "predict_mm_role", predict)
    perception = VisualPerception(None, agent=object(), use_ocr=False)

    elements = perception.semantic_inventory(_frame())

    assert [element.name for element in elements] == ["Screen saver", "Settings"]
    assert perception.last_surface_kind == ACTIVE_SURFACE_POPUP_MENU
    assert perception.last_is_modal is True
    assert [block["role"] for block in perception.last_semantic_blocks] == [
        "popup_menu"]
    assert all(element.surface_kind == ACTIVE_SURFACE_POPUP_MENU
               for element in elements)
    assert len(prompts) == 2
    assert "Do not repair or select the surface from a block role" in prompts[1]


def test_compound_control_keeps_stable_name_and_live_action_alias(monkeypatch):
    response = {
        "page": "Settings", "surface_kind": "page", "blocks": [{
            "role": "content", "elements": [{
                "name": "Cloud sync", "action_label": "Sign in",
                "type": "button", "category": "navigation",
                "interactive": True, "enabled": False,
                "requires_permission": True,
                "blocked_reason": "application_login",
                "identity_anchor": True,
            }, {
                "name": "About Dayline", "action_label": "About Dayline",
                "type": "button", "category": "navigation",
                "interactive": True, "enabled": True,
            }, {
                "name": "Alex Lee", "action_label": "Personal workspace",
                "type": "text", "category": "display",
                "interactive": False,
            }],
        }],
    }
    monkeypatch.setattr(
        visual_cache, "predict_mm_role",
        lambda *args, **kwargs: (json.dumps(response), None, None))
    elements = VisualPerception(
        None, agent=object(), use_ocr=False).semantic_inventory(_frame())
    element = elements[0]
    assert element.name == "Cloud sync"
    assert element.action_label == ""
    assert element.enabled is None
    assert element.requires_permission is False
    assert element.blocked_reason == ""
    assert elements[1].action_label == ""
    assert elements[2].action_label == ""


def test_all_inventory_prompts_share_effect_and_safety_classification():
    from gui_rewalk.src.core.visual_traversal.prompts.block_inventory import (
        build_block_inventory_prompt,
    )
    from gui_rewalk.src.core.visual_traversal.prompts.grounding import (
        SEMANTIC_INVENTORY_PROMPT,
        VLM_GROUNDING_PROMPT,
        VLM_NAMING_PROMPT,
    )

    block_prompt = build_block_inventory_prompt({
        "page": "Workspace", "local_id": "b0", "role": "content",
    })
    marker = "Shared feature-entry classification"
    for prompt in (VLM_NAMING_PROMPT, VLM_GROUNDING_PROMPT, block_prompt):
        assert marker in prompt
        assert "previously unseen page, panel, dialog, menu, detail" in prompt
        assert "safety itself is uncertain, use dangerous" in prompt
    assert marker not in SEMANTIC_INVENTORY_PROMPT
    assert "Each target contains only a name" in SEMANTIC_INVENTORY_PROMPT


def test_inventory_prompts_choose_active_surface_before_blocks():
    from gui_rewalk.src.core.visual_traversal.prompts.block_inventory import (
        BLOCK_DISCOVERY_PROMPT,
    )
    from gui_rewalk.src.core.visual_traversal.prompts.grounding import (
        SEMANTIC_INVENTORY_PROMPT,
    )

    for prompt in (SEMANTIC_INVENTORY_PROMPT, BLOCK_DISCOVERY_PROMPT):
        lowered = prompt.casefold()
        assert ("before" in lowered or "first" in lowered) and "block" in lowered
        assert "frontmost" in lowered
        assert "inactive" in lowered


def test_semantic_revisit_identity_ignores_order_type_and_category_jitter():
    from gui_rewalk.src.core.visual_traversal.state.registration import (
        _merge_semantic_revisit,
        _semantic_key,
    )

    stored = VisualElement(
        8, "View recent activity", [0, 0, 0, 0], [0, 0],
        el_type="card_action", category="navigation", region="content",
        region_id="stable-content", geometry_status="semantic_only")
    stored.visited = True
    fresh = VisualElement(
        0, "View recent activity", [0, 0, 0, 0], [0, 0],
        el_type="link", category="shallow", region="content",
        region_id="response-b2", geometry_status="semantic_only")

    assert _semantic_key(stored) == _semantic_key(fresh)
    _merge_semantic_revisit(stored, fresh)
    assert stored.id == 8
    assert stored.visited is True
    assert stored.category == "navigation"
    assert stored.el_type == "card_action"


def test_semantic_revisit_keeps_below_fold_targets_but_not_stale_top_labels():
    from gui_rewalk.src.core.visual_traversal.state.registration import (
        _merge_semantic_revisit_elements,
    )

    top_old = VisualElement(
        0, "Mark reviewed", [0, 0, 0, 0], [0, 0], region="actions")
    below_fold = VisualElement(
        1, "View weekly summary", [0, 0, 0, 0], [0, 0],
        region="report_cta", scroll_steps=2)
    top_fresh = VisualElement(
        0, "Mark unreviewed", [0, 0, 0, 0], [0, 0], region="actions")

    merged = _merge_semantic_revisit_elements(
        [top_old, below_fold], [top_fresh])

    assert [element.name for element in merged] == [
        "Mark unreviewed", "View weekly summary"]
    assert merged[1].id == 1
    assert merged[1].scroll_steps == 2


def test_semantic_capabilities_reference_only_canonical_element_ids():
    from gui_rewalk.src.core.visual_traversal.capability_discovery import (
        discover_capabilities,
    )
    from gui_rewalk.src.core.visual_traversal.state.registration import (
        _merge_semantic_revisit,
        _semantic_key,
    )

    canonical = [
        VisualElement(
            7, "Browse documents", [0, 0, 0, 0], [0, 0],
            el_type="button", category="navigation", region="content",
            geometry_status="semantic_only"),
        VisualElement(
            8, "View recent activity", [0, 0, 0, 0], [0, 0],
            el_type="link", category="navigation", region="content",
            geometry_status="semantic_only"),
    ]
    replay = [
        VisualElement(
            14, "View recent activity", [0, 0, 0, 0], [0, 0],
            el_type="button", category="shallow", region="content",
            geometry_status="semantic_only"),
        VisualElement(
            13, "Browse documents", [0, 0, 0, 0], [0, 0],
            el_type="link", category="shallow", region="content",
            geometry_status="semantic_only"),
    ]
    by_key = {_semantic_key(element): element for element in canonical}
    for fresh in replay:
        _merge_semantic_revisit(by_key[_semantic_key(fresh)], fresh)

    capabilities = discover_capabilities(
        page_id="home", variant_id="default", state_id="home-state",
        elements=canonical)
    refs = {
        source["element_label"]: source["element_id"]
        for capability in capabilities
        for source in capability["source_elements"]
    }
    assert refs == {
        "Browse documents": "7",
        "View recent activity": "8",
    }
    assert {capability["semantic_key"] for capability in capabilities} == {
        "open browse documents", "open view recent activity",
    }


def test_single_target_grounding_converts_normalized_1000_to_pixels(monkeypatch):
    replies = iter([
        {"found": True, "coordinate_space": "normalized_1000",
         "bbox_1000": [19, 850, 177, 950],
         "click_point_1000": [98, 900], "reason": "Alarm tab"},
        {"found": True, "coordinate_space": "normalized_1000",
         "bbox_1000": [20, 800, 180, 940],
         "click_point_1000": [100, 880], "reason": "corrected"},
    ])
    prompts = []
    def predict(_agent, _role, prompt, *_args, **_kwargs):
        prompts.append(prompt)
        return json.dumps(next(replies)), None, None
    monkeypatch.setattr(
        visual_cache, "predict_mm_role", predict)
    perception = VisualPerception(None, agent=object(), use_ocr=False)
    target = VisualElement(
        1, "Clock", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation",
        region_id="semantic:primary_navigation:x", geometry_status="semantic_only",
        action_label="Open clock")
    grounded = perception.ground_target(_frame(720, 1280), target)
    assert grounded is not None
    assert grounded.bbox_xywh == [14, 1088, 113, 128]
    assert grounded.center == [71, 1152]
    assert grounded.geometry_status == "live_target"
    assert grounded.action_label == "Open clock"
    assert '"action_label": "Open clock"' in prompts[0]
    assert target.bbox_xywh == [0, 0, 0, 0]
    assert perception.last_target_grounding["bbox_1000"] == [19, 850, 177, 950]
    assert perception.last_target_grounding["bbox_px_xyxy"] == [14, 1088, 127, 1216]
    assert perception.ground_target(
        _frame(720, 1280), target, force_refresh=True,
        correction_hint="candidate was above the bottom navigation") is not None
    assert "candidate was above the bottom navigation" in prompts[1]


@pytest.mark.parametrize("response, status", [
    ({"found": True, "bbox_px": [14, 1088, 127, 1216],
      "click_point_px": [71, 1152]}, "invalid_coordinate_space"),
    ({"found": True, "coordinate_space": "pixels",
      "bbox_1000": [19, 850, 177, 950], "click_point_1000": [98, 900]},
     "invalid_coordinate_space"),
    ({"found": True, "coordinate_space": "normalized_1000",
      "bbox_1000": [19, 850, 1001, 950], "click_point_1000": [98, 900]},
     "invalid_geometry"),
])
def test_target_grounding_rejects_wrong_coordinate_contract(
        monkeypatch, response, status):
    monkeypatch.setattr(
        visual_cache, "predict_mm_role",
        lambda *args, **kwargs: (json.dumps(response), None, None))
    perception = VisualPerception(None, agent=object(), use_ocr=False)
    target = VisualElement(
        1, "Alarm", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation",
        geometry_status="semantic_only")
    assert perception.ground_target(_frame(720, 1280), target) is None
    assert perception.last_target_grounding["status"] == status


class _SemanticPerception:
    use_semantic_inventory = True

    def __init__(self):
        self.calls = []
        self.last_target_grounding = {}

    def ground_target(self, shot, target, force_refresh=False, correction_hint=""):
        self.calls.append((force_refresh, correction_hint))
        self.last_target_grounding = {
            "status": "matched", "coordinate_space": "normalized_1000",
            "bbox_1000": [50, 167, 250, 333],
            "click_point_1000": [150, 250], "image_size": [200, 120],
            "bbox_px_xyxy": [10, 20, 50, 40],
            "click_point_px": [30, 30],
            "raw_response": "normalized grounding response",
        }
        return VisualElement(
            target.id, target.name, [10, 20, 40, 20], [30, 30],
            el_type=target.el_type, category=target.category,
            geometry_status="live_target")


class _Reviewer:
    def __init__(self, verdicts):
        self.verdicts = iter(verdicts)
        self.targets = []

    def review_target(self, shot, target, stored):
        self.targets.append((target, stored.name, stored.region))
        return next(self.verdicts)


def test_live_semantic_target_retries_review_once_without_mutation():
    perception = _SemanticPerception()
    reviewer = _Reviewer([
        {"accepted": False, "reason": "shifted"},
        {"accepted": True, "reason": "correct"},
    ])
    env = SimpleNamespace(_get_obs=lambda: {"screenshot": _frame()})
    resolver = LiveTargeting(
        env=env, perception=perception, reviewer=reviewer,
        normalize_name=lambda value: value.casefold(),
        name_matches=lambda left, right: left == right)
    stored = VisualElement(
        2, "Clock", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation",
        geometry_status="semantic_only")
    assert resolver.live_center_for(stored, {}) == [30, 30]
    assert perception.calls == [(False, ""), (True, "shifted")]
    assert stored.bbox_xywh == [0, 0, 0, 0]
    assert resolver.last_observation["status"] == "matched"


def test_live_semantic_target_ignores_legacy_availability_review_fields():
    perception = _SemanticPerception()
    reviewer = _Reviewer([
        {"accepted": False, "availability_blocked": True,
         "reason": "click point does not trigger target"},
        {"accepted": True, "enabled": False,
         "requires_permission": True, "blocked_reason": "application_login",
         "reason": "click point triggers target"},
    ])
    resolver = LiveTargeting(
        env=SimpleNamespace(_get_obs=lambda: {"screenshot": _frame()}),
        perception=perception, reviewer=reviewer,
        normalize_name=lambda value: value.casefold(),
        name_matches=lambda left, right: left == right)
    stored = VisualElement(
        2, "Cloud sync", [0, 0, 0, 0], [0, 0], el_type="button",
        category="navigation", region="content", geometry_status="semantic_only",
        action_label="Sign in", enabled=True, requires_permission=False,
        blocked_reason="")
    assert resolver.live_center_for(stored, {}) == [30, 30]
    assert perception.calls == [
        (False, ""), (True, "click point does not trigger target")]
    assert stored.enabled is True
    assert stored.requires_permission is False
    assert stored.blocked_reason == ""
    assert resolver.last_observation["status"] == "matched"


def test_semantic_grounding_attempt_artifacts_cover_accept_and_retry(tmp_path):
    stored = VisualElement(
        2, "Clock", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation",
        region_id="semantic:primary_navigation:clock",
        geometry_status="semantic_only")
    writer = ArtifactWriter(str(tmp_path / "run"))

    first = LiveTargeting(
        env=SimpleNamespace(_get_obs=lambda: {"screenshot": _frame()}),
        perception=_SemanticPerception(),
        reviewer=_Reviewer([{"accepted": True, "reason": "correct"}]),
        normalize_name=lambda value: value.casefold(),
        name_matches=lambda left, right: left == right,
        semantic_attempt_sink=writer.save_target_grounding_attempt)
    assert first.live_center_for(stored, {}) == [30, 30]

    retry = LiveTargeting(
        env=SimpleNamespace(_get_obs=lambda: {"screenshot": _frame()}),
        perception=_SemanticPerception(),
        reviewer=_Reviewer([
            {"accepted": False, "reason": "shifted"},
            {"accepted": True, "reason": "corrected"},
        ]),
        normalize_name=lambda value: value.casefold(),
        name_matches=lambda left, right: left == right,
        semantic_attempt_sink=writer.save_target_grounding_attempt)
    assert retry.live_center_for(stored, {}) == [30, 30]

    attempt_root = tmp_path / "run" / "target_grounding_attempts"
    attempts = sorted(path for path in attempt_root.iterdir() if path.is_dir())
    assert [path.name[:6] for path in attempts] == ["000001", "000002", "000003"]
    payloads = [json.loads((path / "result.json").read_text("utf-8"))
                for path in attempts]
    assert [payload["outcome"] for payload in payloads] == [
        "accepted", "rejected", "accepted"]
    assert [payload["target_attempt"] for payload in payloads] == [1, 1, 2]
    for path, payload in zip(attempts, payloads):
        assert (path / "input.png").read_bytes() == _frame()
        assert (path / "overlay.png").is_file()
        assert payload["target"]["region_id"] == stored.region_id
        assert payload["diagnostic"]["bbox_1000"] == [50, 167, 250, 333]
        assert payload["diagnostic"]["bbox_px_xyxy"] == [10, 20, 50, 40]
        assert payload["diagnostic"]["image_size"] == [200, 120]
        assert payload["grounded_geometry"]["click_point_px"] == [30, 30]
        overlay = Image.open(path / "overlay.png").convert("RGB")
        assert overlay.getpixel((10, 20))[0] > 200
        assert overlay.getpixel((30, 30))[2] > 200


def test_target_reviewer_sees_only_actual_click_marker(monkeypatch):
    captured = {}

    def predict(_agent, _role, prompt, images, *_args, **_kwargs):
        captured["prompt"] = prompt
        captured["image"] = Image.fromarray(images[0]).convert("RGB")
        return json.dumps({
            "accepted": True, "reason": "click point triggers target",
        }), None, None

    monkeypatch.setattr(visual_cache, "predict_mm_role", predict)
    stored = VisualElement(
        2, "Clock", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation",
        action_label="Open clock")
    grounded = VisualElement(
        2, "Clock", [10, 20, 40, 20], [30, 30], el_type="tab",
        category="navigation", geometry_status="live_target")
    review = AnnotationReviewer(object()).review_target(_frame(), grounded, stored)
    assert review["accepted"] is True
    assert captured["image"].getpixel((10, 20)) == (255, 255, 255)
    assert captured["image"].getpixel((30, 30))[2] > 200
    prompt_text = " ".join(captured["prompt"].split())
    assert "pixel that will be clicked" in prompt_text
    assert "would trigger that target action" in prompt_text
    assert "Current visible action label (may be empty): Open clock" in prompt_text
    assert "Target category/type" not in prompt_text
    assert "Prior inventory availability" not in prompt_text


def test_target_reviewer_ignores_out_of_contract_availability_fields(monkeypatch):
    def predict(*_args, **_kwargs):
        return json.dumps({
            "accepted": True, "enabled": True,
            "requires_permission": True,
            "blocked_reason": "authentication required to enable sync",
            "reason": "click point triggers target",
        }), None, None

    monkeypatch.setattr(visual_cache, "predict_mm_role", predict)
    stored = VisualElement(
        2, "Cloud sync", [0, 0, 0, 0], [0, 0], el_type="button",
        category="dangerous", region="content", action_label="Sign in")
    grounded = VisualElement(
        2, "Cloud sync", [10, 20, 40, 20], [30, 30], el_type="button",
        category="dangerous", geometry_status="live_target")
    review = AnnotationReviewer(object()).review_target(_frame(), grounded, stored)
    assert review["accepted"] is True
    assert set(review) == {"accepted", "reason", "raw_response"}


def test_attempt_artifact_failure_does_not_change_reviewed_click():
    def fail_sink(**_kwargs):
        raise OSError("disk unavailable")

    resolver = LiveTargeting(
        env=SimpleNamespace(_get_obs=lambda: {"screenshot": _frame()}),
        perception=_SemanticPerception(),
        reviewer=_Reviewer([{"accepted": True, "reason": "correct"}]),
        normalize_name=lambda value: value.casefold(),
        name_matches=lambda left, right: left == right,
        semantic_attempt_sink=fail_sink)
    stored = VisualElement(
        2, "Clock", [0, 0, 0, 0], [0, 0], el_type="tab",
        category="navigation", region="primary_navigation",
        geometry_status="semantic_only")
    assert resolver.live_center_for(stored, {}) == [30, 30]
    assert resolver.last_observation["status"] == "matched"


def test_registration_flag_dispatches_before_legacy_detection(monkeypatch):
    from gui_rewalk.src.core.visual_traversal.state import registration

    host = SimpleNamespace(
        perception=SimpleNamespace(
            use_semantic_inventory=True,
            semantic_inventory=lambda *_args, **_kwargs: [object()],
            last_page_name="Page", last_surface_kind="page",
            last_semantic_blocks=[]),
        _map_guided_inherited=None,
    )
    called = []
    monkeypatch.setattr(
        registration, "_register_semantic_observation",
        lambda self, obs, path, replay_hints=None, arrival_elements=None:
        called.append(True) or ("s", True))
    assert registration.register_observation(host, {"screenshot": b"x"}, []) == ("s", True)
    assert called == [True]


def test_frame_identity_uses_semantic_regions_without_segmentation(tmp_path):
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine

    captured = {}
    frame_path = tmp_path / "frame.png"

    class Registry:
        def identify(self, shot, path, **kwargs):
            captured.update(kwargs)
            return "known"

    def write_frame(shot):
        frame_path.write_bytes(shot)
        return str(frame_path)

    host = SimpleNamespace(
        perception=SimpleNamespace(use_semantic_inventory=True),
        registry=Registry(), _judge_same_page=lambda *args: True,
        _screenshot_to_tmp=write_frame,
        _arrival_region_set=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("semantic identity must not segment geometry")),
    )
    element = VisualElement(
        0, "Clock", [0, 0, 0, 0], [0, 0], region="primary_navigation",
        region_id="semantic:primary_navigation:x", geometry_status="semantic_only")
    assert VisualTraversalEngine._frame_state_id(
        host, {"screenshot": _frame()}, [element]) == "known"
    assert captured["region_set"] == {"region:semantic:primary_navigation:x"}


def test_router_semantic_click_uses_durable_target_without_legacy_detection():
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine

    target = VisualElement(
        0, "More options", [0, 0, 0, 0], [0, 0], category="navigation",
        region="top_app_bar", region_id="r1", geometry_status="semantic_only")
    sent = []
    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    engine.perception = SimpleNamespace(
        use_semantic_inventory=True,
        detect_and_name=lambda _shot: (_ for _ in ()).throw(
            AssertionError("semantic Router click must not use detect_and_name")))
    engine._state_data = {"clock": {"elements": [target]}}
    engine._live_center_for = lambda element, obs: (
        [31, 42] if element is target else None)
    engine.env = SimpleNamespace(
        step=lambda action, pause: sent.append(action) or {"screenshot": _frame()})
    engine._settle_enabled = False
    engine._ensure_on_app = lambda obs: (obs, "", True)
    engine.review_debug = None

    result = engine._router_click_button(
        "clock", "More options", "r1", "top_app_bar",
        {"screenshot": _frame()})

    assert result.status == "action_dispatched"
    assert sent == [{"action_type": "CLICK", "parameters": {
        "x": 31, "y": 42, "button": "left"}}]


def test_router_semantic_identify_uses_same_name_global_candidate_only():
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine

    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    engine.perception = SimpleNamespace(
        use_semantic_inventory=True,
        semantic_inventory=lambda _shot: [],
        last_surface_kind="page", last_page_name="Alarm",
        detect_and_name=lambda _shot: (_ for _ in ()).throw(
            AssertionError("semantic identify must not use detect_and_name")))
    neighbors = ["source", *[f"neighbor-{index}" for index in range(6)]]
    engine._state_data = {
        **{sid: {"elements": [], "page_name": sid} for sid in neighbors},
        "actual": {"elements": [], "page_name": "Alarm",
                   "surface_kind": "popup_menu"},
        "remote": {"elements": [], "page_name": "Remote"},
    }
    engine.router = SimpleNamespace(
        expected_destinations=lambda _source, _label: list(neighbors))
    engine.registry = SimpleNamespace(known_path=lambda _sid: None)
    engine._node_descriptor = lambda sid: {
        "name": engine._state_data[sid]["page_name"]}
    seen = []
    def which_page(_shot, candidates, transition=None, current_observation=None):
        seen.append([item["sid"] for item in candidates])
        return "actual"
    engine.page_judge = SimpleNamespace(which_page=which_page)
    engine.review_debug = None
    engine._frame_state_id = lambda obs, elements=None: "fallback"

    assert engine._router_identify(
        {"screenshot": _frame()}, "source") == "actual"
    assert seen == [["actual"]]


def test_router_env_error_is_dispatch_unknown():
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine

    target = VisualElement(
        0, "More options", [0, 0, 0, 0], [0, 0], category="navigation",
        region="top_app_bar", region_id="r1", geometry_status="semantic_only")
    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    engine.perception = SimpleNamespace(use_semantic_inventory=True)
    engine._state_data = {"clock": {"elements": [target]}}
    engine._live_center_for = lambda _element, _obs: [31, 42]
    engine.env = SimpleNamespace(
        step=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("delivery uncertain")))
    engine.review_debug = None
    obs = {"screenshot": _frame()}

    result = engine._router_click_button(
        "clock", "More options", "r1", "top_app_bar", obs)

    assert result.status == "dispatch_unknown"
    assert result.observation is obs
    assert result.reason == "env_error"


def test_router_semantic_touch_page_without_control_tries_system_back():
    from gui_rewalk.src.core.visual_traversal.visual_engine import VisualTraversalEngine

    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    perception = SimpleNamespace(
        use_semantic_inventory=True, last_surface_kind="page")
    perception.semantic_inventory = lambda _shot: [VisualElement(
        0, "Clock", [0, 0, 0, 0], [0, 0], interactive=False,
        region="top_app_bar", region_id="b0", geometry_status="semantic_only")]
    perception.detect_and_name = lambda _shot: (_ for _ in ()).throw(
        AssertionError("semantic Router Back must not use detect_and_name"))
    engine.perception = perception
    engine._is_touch = True
    calls = []
    next_obs = {"screenshot": _frame()}
    engine.env = SimpleNamespace(
        step=lambda action, **_kwargs: calls.append(action) or next_obs)
    engine._ensure_on_app = lambda value: (value, None, True)
    engine.review_debug = None
    obs = {"screenshot": _frame()}

    assert engine._router_back(obs) is next_obs
    assert calls == [{"action_type": "navigate_back"}]


@pytest.mark.parametrize("target_id, expected_path_key", [
    ("source", "source"),
    ("target", "new"),
])
def test_landing_commit_preserves_correct_cursor_for_same_and_new_state(
        target_id, expected_path_key):
    from gui_rewalk.src.core.visual_traversal.runtime.landing import (
        LandingCommitContext, commit_landing,
    )

    transitions = []
    host = SimpleNamespace(
        _commit_explored=lambda *_args: None,
        _state_data={"source": {"page_name": "Alarm"},
                     "target": {"page_name": "Clock"}},
        graph=SimpleNamespace(
            add_transition=lambda **kwargs: transitions.append(kwargs)),
        _persist_online_capabilities=lambda *_args: None,
        review_debug=SimpleNamespace(enabled=False),
        _maybe_save=lambda: None,
    )
    element = SimpleNamespace(
        id=1, name="Clock", region="primary_navigation")
    source_obs, new_obs = {"frame": "source"}, {"frame": "new"}
    source_path, source_hints = [{"source": 1}], [{"source_hint": 1}]
    new_path, new_hints = [{"new": 1}], [{"new_hint": 1}]
    committed = commit_landing(host, LandingCommitContext(
        source_id="source", target_id=target_id, element=element,
        is_seed=False, click_effect=None, verify_effect=False,
        ledger_action={"type": "CLICK"}, event_index=1,
        is_stateful=False, is_restore=False, mutation_id="",
        before_value="", after_value="", edge_label="Clock",
        source_path=source_path, source_hints=source_hints,
        source_observation=source_obs, new_path=new_path,
        new_hints=new_hints, observation=new_obs))
    if expected_path_key == "source":
        assert committed.state_id == "source"
        assert committed.path == source_path
        assert committed.replay_hints == source_hints
        assert committed.observation is new_obs
    else:
        assert committed.state_id == "target"
        assert committed.path == new_path
        assert committed.replay_hints == new_hints
        assert committed.observation is new_obs
    assert len(transitions) == 1


def test_landing_commit_keeps_pre_click_state_snapshot_after_live_merge():
    from gui_rewalk.src.core.visual_traversal.runtime.landing import (
        LandingCommitContext, commit_landing,
    )

    host = SimpleNamespace(
        _commit_explored=lambda *_args: None,
        _state_data={"source": {"page_name": "Settings"}},
        graph=SimpleNamespace(add_transition=lambda **_kwargs: None),
        _persist_online_capabilities=lambda *_args: None,
        review_debug=SimpleNamespace(enabled=False),
        _maybe_save=lambda: None,
        _stateful_inflight=object(), _active_state_mutation=None,
        _stateful_probe_count=0, _stateful_probe_sources=set(),
    )
    # Registration already refreshed the canonical object to the live value.
    element = SimpleNamespace(
        id=1, name="Daily digest", region="settings_list",
        state_key="settings.daily_tips", state_value="on")
    committed = commit_landing(host, LandingCommitContext(
        source_id="source", target_id="source", element=element,
        is_seed=False,
        click_effect={"verdict": "transitioned_consistent", "note": "off->on"},
        verify_effect=True, ledger_action={"type": "CLICK"}, event_index=1,
        is_stateful=True, is_restore=False, mutation_id="m1",
        before_value="off", after_value="on", edge_label="Daily digest",
        source_path=[], source_hints=[], source_observation={"frame": "before"},
        new_path=[], new_hints=[], observation={"frame": "after"}))
    assert committed.observation == {"frame": "after"}
    assert host._active_state_mutation["before_value"] == "off"
    assert host._active_state_mutation["after_value"] == "on"
    assert ("source", "settings.daily_tips", "off") in host._stateful_probe_sources


def test_perception_only_semantic_writes_bbox_free_artifacts(tmp_path, monkeypatch):
    import gui_rewalk.run_visual_traversal as entry

    image_path = tmp_path / "shot.png"
    image_path.write_bytes(_frame())
    monkeypatch.setattr(
        "gui_rewalk.env.gui_gen_agent.GUIGenAgent", lambda **kwargs: object())

    def inventory(self, shot):
        self.last_page_name = "Alarm"
        self.last_surface_kind = "page"
        self.last_semantic_blocks = [{"region_id": "semantic:content:x",
                                      "role": "content", "element_ids": [0]}]
        return [VisualElement(
            0, "Add alarm", [0, 0, 0, 0], [0, 0], category="navigation",
            region="content", region_id="semantic:content:x",
            geometry_status="semantic_only")]

    monkeypatch.setattr(VisualPerception, "semantic_inventory", inventory)
    args = SimpleNamespace(
        image=str(image_path), model="x", model_version="x", max_tokens=10,
        temperature=0, enable_thinking=False,
        semantic_inventory=True, vlm_grounding=True, caption_weights="",
        ocr_model_path="unused", box_threshold=.1, iou_threshold=.5,
        no_ocr=True, ocr_engine="easyocr", ocr_lang="en",
        result_dir=str(tmp_path / "out"), target_element="")
    assert entry.run_perception_only(args) == 0
    assert (tmp_path / "out" / "semantic_inventory.json").is_file()
    assert not (tmp_path / "out" / "som_labeled.png").exists()
    elements = json.loads((tmp_path / "out" / "elements.json").read_text("utf-8"))
    assert elements[0]["geometry_status"] == "semantic_only"


def test_perception_only_retries_rejected_target_with_correction(tmp_path, monkeypatch):
    import gui_rewalk.run_visual_traversal as entry
    from gui_rewalk.src.core.visual_traversal.agents.review import AnnotationReviewer

    image_path = tmp_path / "shot.png"
    image_path.write_bytes(_frame())
    monkeypatch.setattr(
        "gui_rewalk.env.gui_gen_agent.GUIGenAgent", lambda **kwargs: object())

    def inventory(self, shot):
        self.last_page_name, self.last_surface_kind = "Alarm", "page"
        self.last_semantic_blocks = [{"region_id": "semantic:content:x",
                                      "role": "content", "element_ids": [0]}]
        return [VisualElement(
            0, "Add alarm", [0, 0, 0, 0], [0, 0], category="navigation",
            region="content", region_id="semantic:content:x",
            geometry_status="semantic_only")]

    calls = []
    def ground(self, shot, target, force_refresh=False, correction_hint=""):
        calls.append((force_refresh, correction_hint))
        center = [30, 30] if not force_refresh else [80, 80]
        self.last_target_grounding = {
            "status": "matched", "correction_hint": correction_hint,
            "click_point_px": center}
        return VisualElement(
            target.id, target.name, [center[0] - 10, center[1] - 10, 20, 20], center,
            category=target.category, geometry_status="live_target")

    verdicts = iter([
        {"accepted": False, "reason": "box is on neighbor"},
        {"accepted": True, "reason": "correct target"},
    ])
    monkeypatch.setattr(VisualPerception, "semantic_inventory", inventory)
    monkeypatch.setattr(VisualPerception, "ground_target", ground)
    monkeypatch.setattr(
        AnnotationReviewer, "review_target",
        lambda self, shot, candidate, stored: next(verdicts))
    args = SimpleNamespace(
        image=str(image_path), model="x", model_version="x", max_tokens=10,
        temperature=0, enable_thinking=False,
        semantic_inventory=True, vlm_grounding=False, caption_weights="",
        ocr_model_path="unused", box_threshold=.1, iou_threshold=.5,
        no_ocr=True, ocr_engine="easyocr", ocr_lang="en",
        result_dir=str(tmp_path / "out"), target_element="Add alarm")
    assert entry.run_perception_only(args) == 0
    evidence = json.loads(
        (tmp_path / "out" / "target_grounding.json").read_text("utf-8"))
    assert calls == [(False, ""), (True, "box is on neighbor")]
    assert len(evidence["attempts"]) == 2
    assert evidence["review"]["accepted"] is True
    assert evidence["grounded"]["center"] == [80, 80]
    assert (tmp_path / "out" / "target_overlay.png").is_file()
