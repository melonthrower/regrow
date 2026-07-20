from __future__ import annotations

from types import SimpleNamespace

from gui_rewalk.src.core.visual_traversal.agents.explorer import ExplorerAgent
from gui_rewalk.src.core.visual_traversal.agents.identity import BlockIdentityJudge
from gui_rewalk.src.core.visual_traversal.runtime.contracts import (
    RunCursor, StageDirective,
)
from gui_rewalk.src.core.visual_traversal.runtime.scheduling import plan_candidate


def test_block_identity_uses_prompt_local_choice(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.identity._img_arr",
        lambda value: value)

    def predict(_agent, role, prompt, images, _ledger, **_kwargs):
        captured.update(role=role, prompt=prompt, images=images)
        return '{"choice":"b0"}', None

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    choice = BlockIdentityJudge(object()).which_block(
        b"screen", b"current", b"candidates",
        {"local_id": "response-b7", "role": "toolbar",
         "members": ["Search", "More"]},
        [{"concept_id": "stable-region-123", "role": "top_app_bar",
          "names": ["Search", "More"]}],
    )
    assert choice == "stable-region-123"
    assert captured["images"] == [b"screen", b"current", b"candidates"]
    assert "stable-region-123" not in captured["prompt"]
    assert "response-b7" not in captured["prompt"]
    assert '"choice": "b0"' in captured["prompt"]


def test_explorer_validates_mobile_and_desktop_action_spaces(monkeypatch):
    replies = iter([
        '{"decision":"EXECUTE","action":{"action_type":"click"},'
        '"choice_id":"c0"}',
        '{"decision":"EXECUTE","action":{"action_type":"PRESS",'
        '"parameters":{"key":"esc"}},"choice_id":""}',
        '{"decision":"EXECUTE","action":{"action_type":"MOVE_TO",'
        '"parameters":{}},"choice_id":"c0"}',
    ])
    prompts = []
    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.agents.explorer._img_arr",
        lambda value: value)

    def predict(_agent, _role, prompt, _images, _ledger, **_kwargs):
        prompts.append(prompt)
        return next(replies), None

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_cache.predict_mm_role",
        predict)
    explorer = ExplorerAgent(object())
    context = {"choices": [{"choice_id": "c0", "name": "Settings",
                             "status": "pending"}]}
    mobile = explorer.choose(b"screen", context, platform="android")
    desktop = explorer.choose(b"screen", context, platform="desktop")
    desktop_move = explorer.choose(b"screen", context, platform="desktop")
    assert mobile == {
        "decision": "EXECUTE", "action": {"action_type": "click"},
        "choice_id": "c0",
    }
    assert desktop["action"]["action_type"] == "PRESS"
    assert desktop["choice_id"] == ""
    assert desktop_move["action"]["action_type"] == "MOVE_TO"
    assert desktop_move["choice_id"] == "c0"
    assert "AndroidWorld/MobileWorld" in prompts[0]
    assert "OSWorld computer_13" in prompts[1]
    assert "DRAG_TO" in prompts[2]


def test_explorer_done_defers_without_verifying_candidates():
    element = SimpleNamespace(
        name="Settings", visited=False, abnormal_reason="",
        abnormal_detail="")
    records = []
    host = SimpleNamespace(
        _is_touch=False,
        explorer=SimpleNamespace(choose=lambda *_args, **_kwargs: {
            "decision": "DONE", "action": {}, "choice_id": ""}),
        _state_data={"state": {"page_name": "Home"}},
        _action_count=0,
        review_debug=SimpleNamespace(
            record_agent=lambda *args, **kwargs: records.append((args, kwargs))),
    )
    outcome = plan_candidate(
        host, RunCursor("state", {"screenshot": b"screen"}), [element])
    assert outcome.directive is StageDirective.CONTINUE
    assert outcome.candidate is None
    assert element.visited is True
    assert element.abnormal_reason == "agent_deferred"
    assert records
