from io import BytesIO
from types import SimpleNamespace

from PIL import Image

from gui_rewalk.src.core.visual_traversal.agents.observer import ObserverAgent
from gui_rewalk.src.core.visual_traversal.prompts.observation import (
    build_coverage_observer_prompt,
    build_transition_observer_prompt,
)
from gui_rewalk.src.core.visual_traversal.runtime.landing import (
    _observe_navigation_effect,
    _observer_effect_evidence,
)


def _png(color):
    buffer = BytesIO()
    Image.new("RGB", (4, 4), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_transition_prompt_is_compact_and_exposes_local_semantic_evidence():
    prompt = build_transition_observer_prompt({
        "activated_control": "Bedtime",
        "control_purpose": "Open bedtime scheduling",
        "expected_immediate_effect": "Show bedtime schedule controls",
        "source_page": "Clock",
        "source_region_controls": ["Alarm", "Clock", "Bedtime"],
        "landing_page": "Bedtime",
        "landing_visible_controls": ["Schedule", "Done"],
    })

    assert len(prompt) < 2200
    assert "Bedtime" in prompt
    assert "Show bedtime schedule controls" in prompt
    assert "same function" in prompt
    assert "state_id" not in prompt
    assert "global graph" not in prompt


def test_transition_prompt_caps_oversized_control_context():
    prompt = build_transition_observer_prompt({
        "activated_control": "Open " + "feature " * 100,
        "source_region_controls": ["source " * 100] * 100,
        "landing_visible_controls": ["landing " * 100] * 100,
    })

    assert len(prompt) < 4000


def test_observer_parses_semantic_mismatch(monkeypatch):
    def predict(*_args, **_kwargs):
        return (
            '{"verdict":"mismatched",'
            '"observed_result":"World clock tab is selected",'
            '"reason":"The Add alarm function did not open"}',
            None,
        )

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict,
    )
    result = ObserverAgent(object()).observe_transition(
        _png("black"), _png("white"), {"activated_control": "Add alarm"})

    assert result["verdict"] == "mismatched"
    assert _observer_effect_evidence(result)["verdict"] == \
        "transitioned_inconsistent"


def test_transition_observer_retries_same_evidence_up_to_three_times(
        monkeypatch):
    calls = []

    def predict(_agent, _role, _prompt, images, _ledger, **kwargs):
        calls.append((images, kwargs))
        if len(calls) == 1:
            raise RuntimeError("temporary request failure")
        if len(calls) == 2:
            return ("not-json", None)
        return (
            '{"verdict":"matched",'
            '"observed_result":"Shortcuts dialog opened",'
            '"reason":"The requested dialog is visible"}',
            None,
        )

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict,
    )
    result = ObserverAgent(object()).observe_transition(
        _png("black"), _png("white"),
        {"activated_control": "Keyboard Shortcuts"},
    )

    assert result["verdict"] == "matched"
    assert len(calls) == 3
    assert [call[1]["max_attempts"] for call in calls] == [1, 1, 1]
    assert [call[1]["use_response_cache"] for call in calls] == [
        True, False, False,
    ]
    assert calls[0][0] is calls[1][0] is calls[2][0]


def test_transition_observer_returns_uncertain_after_three_judgments(
        monkeypatch):
    calls = []

    def predict(*_args, **_kwargs):
        calls.append(1)
        return (
            '{"verdict":"uncertain","observed_result":"Dialog visible",'
            '"reason":"The destination cannot be confirmed"}',
            None,
        )

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict,
    )
    result = ObserverAgent(object()).observe_transition(
        _png("black"), _png("white"), {"activated_control": "Help"})

    assert result["verdict"] == "uncertain"
    assert result["observed_result"] == "Dialog visible"
    assert len(calls) == 3


def test_transition_observer_bounds_repeated_request_failures(monkeypatch):
    calls = []

    def predict(*_args, **_kwargs):
        calls.append(1)
        raise RuntimeError("adapter unavailable")

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict,
    )
    result = ObserverAgent(object()).observe_transition(
        _png("black"), _png("white"), {"activated_control": "Help"})

    assert result == {
        "verdict": "uncertain",
        "observed_result": "",
        "reason": "transition observer request failed",
    }
    assert len(calls) == 3


def test_coverage_observer_allows_aliases_but_rejects_shared_placement(
        monkeypatch):
    prompt = build_coverage_observer_prompt({
        "current_interface": "Clock",
        "pending_control": "Bedtime",
        "pending_purpose": "Open bedtime scheduling",
        "pending_expected_effect": "Show bedtime schedule controls",
        "representative_control": "Sleep schedule",
        "representative_actual_results": ["Bedtime Clock"],
    })
    assert len(prompt) < 1800
    assert "Exact wording is not required" in prompt
    assert "shared placement" in prompt
    assert "different parameter value or data instance" in prompt
    assert "state_id" not in prompt

    captured = {}

    def predict(_agent, role, sent_prompt, images, _ledger, **_kwargs):
        captured.update(role=role, prompt=sent_prompt, images=images)
        return (
            '{"verdict":"different_result",'
            '"reason":"The controls identify different destinations"}',
            None,
        )

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    result = ObserverAgent(object()).compare_coverage(
        _png("blue"), {
            "current_interface": "Chats",
            "pending_control": "Me",
            "pending_purpose": "Open the user's profile",
            "pending_expected_effect": "Show profile controls",
            "representative_control": "Contacts",
            "representative_actual_results": ["Contacts"],
        })

    assert result["verdict"] == "different_result"
    assert captured["role"] == "observer_coverage"
    assert len(captured["images"]) == 1


def test_transition_context_contains_region_siblings_without_ids():
    captured = {}

    class Observer:
        def observe_transition(self, _before, _after, context):
            captured.update(context)
            return {
                "verdict": "matched",
                "observed_result": "Bedtime tab opened",
                "reason": "The destination exposes bedtime controls",
            }

    siblings = [
        SimpleNamespace(name="Alarm", region="r-tabs"),
        SimpleNamespace(name="Bedtime", region="r-tabs"),
        SimpleNamespace(name="Help", region="r-menu"),
    ]
    host = SimpleNamespace(
        observer=Observer(),
        _state_data={
            "source": {"page_name": "Clock", "elements": siblings},
            "target": {
                "page_name": "Bedtime",
                "elements": [SimpleNamespace(name="Schedule", region="r-main")],
            },
        },
    )
    element = SimpleNamespace(
        name="Bedtime", category="navigation", region="r-tabs")

    result = _observe_navigation_effect(
        host,
        source_id="source",
        target_id="target",
        element=element,
        before_shot=b"before",
        after_shot=b"after",
        live_elements=None,
    )

    assert result["verdict"] == "matched"
    assert captured["source_region_controls"] == ["Alarm", "Bedtime"]
    assert captured["landing_visible_controls"] == ["Schedule"]
    assert "source" not in captured.values()
    assert "target" not in captured.values()
