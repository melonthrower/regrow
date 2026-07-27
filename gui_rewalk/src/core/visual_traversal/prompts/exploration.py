"""Compact click-only Explorer prompts."""

from __future__ import annotations


def _click_name(platform: str) -> str:
    return "click" if str(platform or "").casefold() in {
        "android", "androidworld",
    } else "CLICK"


def _area_description(context) -> str:
    value = str(context.get("region_description") or "functional area")
    return " ".join(value.replace("_", " ").split())


def _attempt_summary(attempt) -> str:
    action = attempt.get("action") if isinstance(attempt, dict) else {}
    action_type = str((action or {}).get("action_type") or "action")
    outcome = str((attempt or {}).get("outcome") or "unknown result")
    actual = str((attempt or {}).get("actual_result") or "").strip()
    verified = "verified" if bool((attempt or {}).get("verified")) else "unverified"
    result = f"{action_type} -> {actual}" if actual else f"{action_type} -> {outcome}"
    return f"{result} ({verified})"


def _pending_lines(context) -> list[str]:
    rows = []
    for item in context.get("pending_buttons") or []:
        choice = str(item.get("choice_id") or "")
        name = str(item.get("name") or "button")
        category = str(item.get("category") or "").strip()
        group = str(item.get("group") or "").strip()
        selected = item.get("selected") is True
        attempts = [
            _attempt_summary(attempt) for attempt in item.get("attempts") or []
            if isinstance(attempt, dict)
        ]
        history = "; ".join(attempts) if attempts else "no recorded action"
        semantics = "; ".join(
            value for value in (
                f"category={category}" if category else "",
                f"group={group}" if group else "",
                "selected=true" if selected else "",
            ) if value)
        rows.append(
            f"- {choice}: {name}; "
            f"{semantics + '; ' if semantics else ''}{history}.")
    return rows or ["- none."]


def _verified_lines(context, key: str = "verified_buttons") -> list[str]:
    rows = []
    for item in context.get(key) or []:
        verified_id = str(item.get("verified_id") or "")
        name = str(item.get("name") or "button")
        source = str(item.get("source_interface") or "").strip()
        attempts = [
            _attempt_summary(attempt) for attempt in item.get("attempts") or []
            if isinstance(attempt, dict) and bool(attempt.get("verified"))
        ]
        if attempts:
            location = f" on {source}" if source else ""
            rows.append(
                f"- {verified_id}: {name}{location}; {'; '.join(attempts)}.")
    return rows or ["- none."]


def _result_contract(platform: str) -> list[str]:
    click = _click_name(platform)
    return [
        "Resolve buttons with these results:",
        "- covered: a different verified button establishes the same functional result. Reference its verified_id, compare the actual result, and give a concise reason.",
        "- semantic_only: visible semantics are sufficient and executing the control would not discover another functional interface or entry point. A navigation control may use this result only when selected=true and the screenshot confirms that clicking it would merely reselect the current interface. Give a concise reason.",
        f"- next_action: choose at most one {click} that may reveal or confirm a functional result. Give its choice_id and a concise reason.",
        "The framework, not you, decides when the area is complete. Return next_action=null only when covered and semantic_only resolve every supplied button.",
        "The same choice_id cannot appear in more than one result. Do not invent buttons, attempts, results, or verified evidence.",
        "Output JSON only:",
        '{"covered":[{"choice_ids":["c1"],"by_verified":"v0","reason":"..."}],"semantic_only":[{"choice_id":"c2","reason":"..."}],"next_action":{"action_type":"' + click + '","choice_id":"c0","reason":"..."}}',
    ]


def build_explorer_prompt(context, *, platform: str) -> str:
    """Present one human-readable area and its compact source-local ledger."""
    click = _click_name(platform)
    return "\n".join([
        f"Application: {context.get('application_name') or '(unknown)' }.",
        f"Platform: {platform}.",
        f"Current interface: {context.get('current_interface') or '(unknown)' }.",
        f"Current functional area: {_area_description(context)}.",
        "The screenshot shows the whole interface for context. Consider only the buttons listed below.",
        f"The only executable action in this exploration mode is {click}. Return a choice_id; live grounding adds coordinates.",
        "Choose only an action that may affect the selected button. Do not enumerate every possible action for every button.",
        "A non-empty group means perception judged those controls to be data alternatives of the same function or detail template. A verified member may cover other members of that group when the screenshot and recorded result remain consistent; group is evidence, not automatic proof.",
        "Buttons to judge:",
        *_pending_lines(context),
        "Verified buttons and actual edges on this interface:",
        *_verified_lines(context),
        "Verified buttons and actual edges from other interfaces in the same mapped functional area:",
        *_verified_lines(context, "shared_verified_buttons"),
        "Other-interface results are evidence, not automatic proof. Decide from the current screenshot and the recorded result whether they cover a listed current button.",
        *_result_contract(platform),
    ])


def build_explorer_repair_prompt(
        context, *, platform: str, errors, pending_buttons) -> str:
    """Ask only about choices left unresolved by an invalid first reply."""
    repair_context = dict(context)
    repair_context["pending_buttons"] = list(pending_buttons or [])
    return "\n".join([
        f"Application: {context.get('application_name') or '(unknown)' }.",
        f"Platform: {platform}.",
        f"Current interface: {context.get('current_interface') or '(unknown)' }.",
        "Correct the previous Explorer response for the same screenshot.",
        "Buttons that still need judgment:",
        *_pending_lines(repair_context),
        "Relevant verified buttons and actual edges on this interface:",
        *_verified_lines(context),
        "Relevant verified buttons and actual edges from other interfaces in the same mapped functional area:",
        *_verified_lines(context, "shared_verified_buttons"),
        "The previous response was invalid:",
        *[f"- {error}" for error in errors],
        "Do not invent evidence. Re-evaluate only the buttons listed above and return one complete corrected JSON response for them.",
        *_result_contract(platform),
    ])


__all__ = ["build_explorer_prompt", "build_explorer_repair_prompt"]
