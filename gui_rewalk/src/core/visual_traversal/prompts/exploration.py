"""Minimal platform-specific free-exploration prompt."""

from __future__ import annotations

import json


def build_explorer_prompt(context, *, platform: str) -> str:
    """Present only live choices and simple source-local exploration facts."""
    mobile = str(platform or "").strip().casefold() in {
        "android", "mobile", "androidworld", "mobileworld",
    }
    if mobile:
        actions = [
            "Use AndroidWorld/MobileWorld action names:",
            "- click, double_tap, long_press, or input_text act on one supplied choice_id.",
            "- navigate_back, navigate_home, keyboard_enter, swipe, or wait do not require a choice_id.",
            "- input_text requires text. swipe requires direction: left, right, up, or down.",
        ]
        example = (
            '{"decision":"EXECUTE","action":{"action_type":"click"},'
            '"choice_id":"c0"}'
        )
    else:
        actions = [
            "Use OSWorld computer_13 action names:",
            "- MOVE_TO, CLICK, RIGHT_CLICK, or DOUBLE_CLICK act on one supplied choice_id.",
            "- DRAG_TO, TYPING, PRESS, HOTKEY, SCROLL, or WAIT do not require a choice_id.",
            "- Put OSWorld arguments in action.parameters.",
        ]
        example = (
            '{"decision":"EXECUTE","action":{"action_type":"CLICK",'
            '"parameters":{}},"choice_id":"c0"}'
        )
    return "\n".join([
        "The image is the current live application frame.",
        "Freely choose one useful next action for exploring the application, using the current screenshot and the compact source-local facts below.",
        "The framework has already combined repeated observations, preserved actual results, and marked whether each target occurrence was explored on this source page.",
        "Choice ids are temporary for this request. Use only a supplied choice_id when the action targets a listed control.",
        *actions,
        f"Exploration facts: {json.dumps(context, ensure_ascii=False, sort_keys=True)}",
        "Return DONE only when no further action on this interface is useful. DONE defers remaining targets; it does not verify them.",
        f"Example executable response: {example}",
        'Output JSON only, either the executable shape above or {"decision":"DONE","action":{},"choice_id":""}.',
    ])


__all__ = ["build_explorer_prompt"]
