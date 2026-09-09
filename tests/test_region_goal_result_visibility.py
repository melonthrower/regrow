"""A completed function may replace its source Region with a result surface."""

from types import SimpleNamespace

import pytest

from gui_rewalk.src.core.scenario.function_collection_research import RegionGuidedCollector
from .explore_fixtures import _contextual_region_route_ledger, _png


@pytest.mark.parametrize("final_verified", [True, False])
def test_goal_completion_can_outlive_its_source_region(final_verified):
    ledger = _contextual_region_route_ledger()
    replies = [
        {"region_visible": True, "complete": False, "action": {
            "kind": "click", "owner_ref": "", "target": "Submit the visible form",
            "point_1000": [500, 500], "text": None, "direction": None, "amount": None}},
        {"region_visible": False, "complete": True, "action": None},
    ]
    final_calls = []

    class Agent:
        def _call(self, **kwargs):
            if kwargs["role"] == "region_collection_final":
                final_calls.append(kwargs)
                return {"complete": final_verified, "reason": "Check the actual result evidence"}
            reply = replies.pop(0) if replies else {"region_visible": False, "complete": False, "action": None}
            return {"app_scope": "target_app", "visible_region_refs": ["r-nav"],
                    "previous_action_outcome": "success", "condition_value": None,
                    "reason": "The form disappeared and the requested result is visible", **reply}

    class Env:
        frame = _png("white")

        def _get_obs(self):
            return {"screenshot": self.frame}

        def step(self, _action, pause=0):
            self.frame = _png("blue")
            return self._get_obs()

    instruction = {"instruction": "Submit the form and preserve the result", "before": [
        {"region_ref": "r-world-dialog", "goal": "Submit the completed form"}],
        "condition": None, "if_true": [], "if_false": [], "after": []}
    result = RegionGuidedCollector(ledger, Agent(), Env(),
        SimpleNamespace(check=lambda: "target", app_name="fixture"), max_turns=3).execute(instruction)

    assert len(final_calls) == 1
    assert result["success"] is final_verified
    assert result["ref_results"][0]["complete"] is True
    assert len(result["trajectory"]) == 1
    assert result["trajectory"][0]["committed"] is True


def test_pending_navigation_requires_an_explicit_outcome():
    ledger = _contextual_region_route_ledger()
    enums = []

    class Agent:
        def _call(self, **kwargs):
            enums.append(list(kwargs["response_schema"]["properties"]["previous_action_outcome"]["enum"]))
            return {"app_scope": "target_app", "visible_region_refs": [], "region_visible": False,
                    "complete": False, "condition_value": None, "previous_action_outcome": "none",
                    "reason": "No result supplied", "action": {
                        "kind": "click", "owner_ref": "", "target": "Navigation", "point_1000": [500, 500]}}

    class Env:
        def _get_obs(self):
            return {"screenshot": _png("blue")}

        def step(self, _action, pause=0):
            return self._get_obs()

    instruction = {"instruction": "Reach and use the form", "before": [
        {"region_ref": "r-world-dialog", "goal": "Use the form"}],
        "condition": None, "if_true": [], "if_false": [], "after": []}
    result = RegionGuidedCollector(ledger, Agent(), Env(),
        SimpleNamespace(check=lambda: "target", app_name="fixture"), max_turns=3).execute(instruction)

    assert enums == [["none"], ["success", "no_effect", "uncertain"]]
    assert result["success"] is False
    assert len(result["trajectory"]) == 1
    assert any("GUI action outcome" in error for error in result["errors"])
