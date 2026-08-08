"""Offline contracts for autonomous entry discovery and action evidence."""

from __future__ import annotations

import pytest

from gui_rewalk.src.core.visual_traversal.runtime.autonomous_entry_tools import (
    AutonomousEntryLedger,
    EntryStatus,
)


def _inspect(ledger, observations, *, region="List", frame="frame-1"):
    return ledger.inspect_region(
        page_name="Chats",
        region_name=region,
        frame_id=frame,
        observations=observations,
    )


def test_model_observation_cannot_mark_an_entry_verified_or_attempted() -> None:
    ledger = AutonomousEntryLedger()

    delta = _inspect(ledger, [
        {"target": "Search", "status": "verified"},
        {"target": "New chat", "status": "attempted"},
    ])

    assert [item.status for item in ledger.entries] == [
        EntryStatus.DISCOVERED,
        EntryStatus.DISCOVERED,
    ]
    assert [item.requested for item in delta.status_updates] == [
        "verified", "attempted",
    ]
    assert [item.reason for item in delta.status_updates] == [
        "observation_cannot_verify", "observation_cannot_record_action",
    ]


def test_inspection_updates_only_an_explicit_entry_id() -> None:
    ledger = AutonomousEntryLedger()
    first = _inspect(ledger, [{"target": "Open details"}], region="Rows")
    second = _inspect(
        ledger,
        [{
            "entry_id": "ae1",
            "target": " open   DETAILS ",
            "status": "unresolved",
        }],
        region="Rows",
        frame="frame-2",
    )
    third = _inspect(
        ledger, [{"target": "Open details"}], region="Sidebar", frame="frame-2")

    assert first.added == ["ae1"]
    assert second.matched == ["ae1"]
    assert second.status_updates[0].before == "discovered"
    assert second.status_updates[0].after == "unresolved"
    assert third.added == ["ae2"]
    assert third.matched == []
    assert third.possible_duplicates == []
    assert len(ledger.entries) == 2


def test_temporary_bbox_is_bound_to_exact_frame() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{
        "target": "Search",
        "temporary_bbox_1000": [100, 200, 300, 400],
    }], frame="frame-a")

    assert ledger.executable_target("ae1", frame_id="frame-a") == {
        "entry_id": "ae1",
        "target": "Search",
        "temporary_bbox_1000": [100.0, 200.0, 300.0, 400.0],
        "frame_id": "frame-a",
    }
    assert ledger.executable_target("ae1", frame_id="frame-b") is None
    with pytest.raises(ValueError, match="current frame"):
        ledger.begin_registered_action("ae1", frame_id="frame-b")


def test_toggle_value_changes_match_one_entry() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{
        "target": "Mute notifications",
        "control_type": "toggle",
        "current_value": "off",
    }])
    delta = _inspect(ledger, [{
        "entry_id": "ae1",
        "target": "mute notifications",
        "control_type": "toggle",
        "current_value": "on",
    }], frame="frame-2")

    assert delta.matched == ["ae1"]
    assert len(ledger.entries) == 1
    assert ledger.get("ae1").current_value == "on"


def test_same_text_in_different_regions_is_not_automatically_merged() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{"target": "More"}], region="Header")
    delta = _inspect(ledger, [{"target": "More"}], region="Card")

    assert [item.entry_id for item in ledger.entries] == ["ae1", "ae2"]
    assert delta.added == ["ae2"]
    assert delta.possible_duplicates == []


def test_direct_unregistered_action_backfills_pending_then_uses_real_result() -> None:
    ledger = AutonomousEntryLedger()
    pending = ledger.begin_direct_action(
        page_name="Chats",
        region_name="Header",
        target="New chat",
        frame_id="frame-1",
        temporary_bbox_1000=[800, 50, 950, 180],
    )

    assert pending.backfilled is True
    assert ledger.get(pending.entry_id).status == EntryStatus.ATTEMPTED
    assert ledger.get(pending.entry_id).discovery_source == "direct_action_backfill"
    finished = ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="composer opened",
    )
    assert finished.status == EntryStatus.VERIFIED
    assert finished.last_result == "composer opened"
    assert ledger.task_candidates() == ()
    assert ledger.agent_reference_view()[0]["entry_id"] == pending.entry_id


def test_direct_action_binds_only_the_explicit_entry_id() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{
        "target": "8:30 AM Expand Button",
        "control_type": "button",
        "current_value": "collapsed",
        "temporary_bbox_1000": [800, 100, 950, 200],
    }], region="Alarm List")

    pending = ledger.begin_direct_action(
        page_name="Chats",
        region_name="Alarm List",
        target="8:30 AM Expand Button",
        frame_id="frame-1",
        control_type="control",
        current_value="collapsed",
        temporary_bbox_1000=[800, 100, 950, 200],
        entry_id="ae1",
    )

    assert pending.entry_id == "ae1"
    assert pending.backfilled is False
    assert len(ledger.entries) == 1
    assert ledger.get("ae1").control_type == "button"


def test_inspection_can_refine_a_direct_full_screen_placeholder_region() -> None:
    ledger = AutonomousEntryLedger()
    pending = ledger.begin_direct_action(
        page_name="Settings",
        region_name="full_screen",
        target="Home time zone",
        frame_id="frame-1",
    )
    ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Time-zone dialog opened",
    )

    delta = ledger.inspect_region(
        page_name="Settings",
        region_name="Clock Settings Group",
        frame_id="frame-2",
        source_state_id="state-settings",
        observations=[{
            "entry_id": pending.entry_id,
            "target": "Home time zone",
            "status": "discovered",
        }],
    )

    record = ledger.get(pending.entry_id)
    assert delta.matched == [pending.entry_id]
    assert record.region_name == "Clock Settings Group"
    assert record.source_state_id == "state-settings"
    assert record.task_eligible is False


def test_inspection_cannot_move_a_registered_entry_between_real_regions() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{"target": "Search"}], region="Header")

    with pytest.raises(ValueError, match="inspected Region"):
        _inspect(ledger, [{
            "entry_id": "ae1",
            "target": "Search",
        }], region="Footer", frame="frame-2")


def test_without_executed_verified_result_action_remains_unresolved() -> None:
    ledger = AutonomousEntryLedger()
    pending = ledger.begin_direct_action(
        page_name="Chats",
        region_name="Header",
        target="New chat",
        frame_id="frame-1",
    )

    finished = ledger.finish_action(
        pending.action_id,
        action_executed=False,
        outcome_verified=True,
        result="dispatch failed",
    )

    assert finished.status == EntryStatus.UNRESOLVED


def test_independently_unsafe_entry_stays_unresolved_but_is_not_rescheduled() -> None:
    ledger = AutonomousEntryLedger()
    entry_id = _inspect(ledger, [{"target": "Delete Button"}]).added[0]

    record = ledger.mark_unsafe_to_execute(
        entry_id, reason="The click itself may delete user data.")

    assert record.status == EntryStatus.UNRESOLVED
    assert record.task_eligible is False
    assert record.last_result == "The click itself may delete user data."
    assert ledger.task_candidates() == ()


def test_exact_no_effect_probe_stays_unresolved_without_redispatch() -> None:
    ledger = AutonomousEntryLedger()
    entry_id = _inspect(ledger, [{"target": "Recipe card"}]).added[0]

    record = ledger.mark_no_effect_probe(
        entry_id,
        result="Exact target probed; no visible effect.",
        classification="not_interactive",
    )

    assert record.status == EntryStatus.UNRESOLVED
    assert record.task_eligible is False
    assert record.last_result == "Exact target probed; no visible effect."
    assert record.recent_results[-1]["classification"] == "not_interactive"
    assert ledger.task_candidates() == ()


def test_agent_can_report_one_group_with_equivalent_occurrences() -> None:
    ledger = AutonomousEntryLedger()
    delta = _inspect(ledger, [
        {
            "target": "Open a conversation detail",
            "control_type": "data_item",
            "current_value": "Alice",
            "equivalent_occurrences": [
                {"target": "Bob", "current_value": "Bob"},
                {"target": "Carol", "current_value": "Carol"},
            ],
        },
    ])

    assert delta.added == ["ae1"]
    assert delta.matched == []
    assert len(ledger.entries) == 1
    entry = ledger.get("ae1")
    assert entry.observation_count == 1
    assert entry.current_value == "Alice"
    assert [item["target"] for item in entry.equivalent_occurrences] == [
        "Bob", "Carol",
    ]


def test_same_words_do_not_imply_equivalence_without_agent_relation() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{"target": "Settings"}], region="Header")
    _inspect(ledger, [{"target": "Settings"}], region="Footer")

    assert [item.entry_id for item in ledger.entries] == ["ae1", "ae2"]
    assert all(not item.representative_entry_id for item in ledger.entries)


def test_agent_explicit_equivalence_closes_only_the_linked_occurrence() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{
        "target": "Settings",
        "temporary_bbox_1000": [10, 20, 30, 40],
    }], region="Header")
    delta = _inspect(ledger, [{
        "target": "Settings",
        "equivalent_to_entry_id": "ae1",
        "equivalence_reason": "Agent observed the same destination and role",
        "equivalent_destination_page": "Settings",
    }], region="Footer", frame="frame-2")

    linked = ledger.get(delta.added[0])
    assert linked.status == EntryStatus.INFERRED
    assert linked.task_eligible is False
    assert linked.representative_entry_id == "ae1"
    assert linked.equivalence_reason.startswith("Agent observed")
    assert [item.entry_id for item in ledger.task_candidates()] == ["ae1"]

    pending = ledger.begin_explicit_action(
        "ae1", frame_id="frame-2", page_name="Chats")
    ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Settings opened",
        destination_page="Settings",
        destination_state_id="state-settings",
    )
    assert ledger.get("ae1").task_eligible is False
    assert ledger.task_candidates() == ()


def test_resume_reopens_only_registered_interrupted_entry_as_a_task() -> None:
    ledger = AutonomousEntryLedger()
    direct = ledger.begin_direct_action(
        page_name="Chats",
        region_name="Header",
        target="Transient navigation",
        frame_id="frame-1",
    )
    registered_delta = _inspect(
        ledger,
        [{"target": "Open details"}],
        region="Conversation list",
        frame="frame-1",
    )
    registered_id = registered_delta.added[0]
    ledger.begin_explicit_action(
        registered_id, frame_id="frame-1", page_name="Chats")
    payload = ledger.snapshot()

    restored = AutonomousEntryLedger.from_snapshot(
        payload, prior_action_ids=["aa7"])

    record = restored.get(direct.entry_id)
    assert record.status == EntryStatus.UNRESOLVED
    assert record.task_eligible is False
    assert record.temporary_bbox_1000 is None
    assert [item.entry_id for item in restored.task_candidates()] == [
        registered_id,
    ]
    retried = restored.begin_explicit_action(
        registered_id, frame_id="frame-2", page_name="Chats")
    assert retried.action_id == "aa8"


def test_resume_clears_every_legacy_direct_backfill_task_flag() -> None:
    ledger = AutonomousEntryLedger()
    direct = ledger.begin_direct_action(
        page_name="Settings",
        region_name="full_screen",
        target="Back Button",
        frame_id="frame-1",
    )
    payload = ledger.snapshot()
    payload["pending_actions"] = []
    payload["entries"][0]["status"] = "verified"
    payload["entries"][0]["task_eligible"] = True
    payload["entries"][0]["last_result"] = "Returned to Clock"
    payload["entries"][0]["destination_page"] = "Clock"

    restored = AutonomousEntryLedger.from_snapshot(payload)

    assert restored.get(direct.entry_id).task_eligible is False
    assert restored.task_candidates() == ()


def test_registered_entry_needs_real_attempt_before_verification() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{
        "target": "Search",
        "temporary_bbox_1000": [10, 20, 30, 40],
    }])

    pending = ledger.begin_registered_action("ae1", frame_id="frame-1")
    assert ledger.get("ae1").status == EntryStatus.ATTEMPTED
    assert ledger.get("ae1").attempt_count == 1

    result = ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=False,
        result="no relevant change",
    )
    assert result.status == EntryStatus.UNRESOLVED


def test_agent_page_update_allocates_entry_id_without_model_id() -> None:
    ledger = AutonomousEntryLedger()

    delta = ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="frame-1",
        observations=[{
            "region_name": "Main",
            "target": "Open details",
            "bbox_1000": [100, 200, 300, 400],
        }],
    )

    assert delta.added == ["ae1"]
    assert ledger.get("ae1").target == "Open details"


def test_agent_page_update_exact_repeat_is_idempotent() -> None:
    ledger = AutonomousEntryLedger()
    first = ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="frame-1",
        observations=[{
            "region_name": "Main",
            "target": "Open details",
            "bbox_1000": [100, 200, 300, 400],
        }],
    )
    repeated = ledger.record_agent_update(
        page_name=" home ",
        region_name=" main ",
        frame_id="frame-2",
        observations=[{
            "region_name": "main",
            "target": " open   DETAILS ",
            "bbox_1000": [110, 210, 310, 410],
        }],
    )
    other_region = ledger.record_agent_update(
        page_name="Home",
        region_name="Footer",
        frame_id="frame-2",
        observations=[{
            "region_name": "Footer", "target": "Open details",
        }],
    )

    assert first.added == ["ae1"]
    assert repeated.added == []
    assert repeated.matched == ["ae1"]
    assert ledger.get("ae1").temporary_bbox_1000 == (
        110.0, 210.0, 310.0, 410.0)
    assert ledger.get("ae1").observation_count == 2
    assert other_region.added == ["ae2"]
    assert [entry.entry_id for entry in ledger.entries] == ["ae1", "ae2"]


def test_agent_page_update_exact_repeat_preserves_retired_state_and_occurrences(
) -> None:
    ledger = AutonomousEntryLedger()
    ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="frame-1",
        observations=[{
            "target": "Open details",
            "bbox_1000": [100, 200, 300, 400],
            "equivalent_occurrences": [{
                "target": "Second details card",
                "bbox_1000": [500, 200, 700, 400],
            }],
        }],
    )
    ledger.mark_no_effect_probe(
        "ae1",
        result="Exact target probed; no visible effect.",
        classification="temporarily_unavailable",
    )

    repeated = ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="frame-2",
        observations=[{
            "target": "Open details",
            "bbox_1000": [110, 210, 310, 410],
        }],
    )

    record = ledger.get("ae1")
    assert repeated.matched == ["ae1"]
    assert record.status == EntryStatus.UNRESOLVED
    assert record.task_eligible is False
    assert record.last_result == "Exact target probed; no visible effect."
    assert record.recent_results[-1]["classification"] == (
        "temporarily_unavailable"
    )
    assert record.equivalent_occurrences == [{
        "target": "Second details card",
        "bbox_1000": [500.0, 200.0, 700.0, 400.0],
    }]


def test_agent_page_update_near_synonym_remains_a_new_entry() -> None:
    ledger = AutonomousEntryLedger()
    ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="frame-1",
        observations=[{"target": "Open details"}],
    )

    second = ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="frame-2",
        observations=[{"target": "Open detail panel"}],
    )

    assert second.added == ["ae2"]
    assert second.matched == []
    assert [entry.target for entry in ledger.entries] == [
        "Open details", "Open detail panel",
    ]


def test_agent_page_update_rejects_model_supplied_entry_id() -> None:
    ledger = AutonomousEntryLedger()

    with pytest.raises(ValueError, match="unsupported fields.*entry_id"):
        ledger.record_agent_update(
            page_name="Home",
            region_name="Main",
            frame_id="frame-1",
            observations=[{
                "region_name": "Main",
                "target": "Open details",
                "entry_id": "ae13",
            }],
        )

    assert ledger.entries == ()


def test_agent_page_update_can_link_to_preexisting_representative() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{"target": "Open details"}], region="Main")
    pending = ledger.begin_explicit_action(
        "ae1", frame_id="frame-1", page_name="Chats")
    ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Details opened",
        destination_page="Details",
        destination_state_id="state-details",
    )

    delta = ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="frame-2",
        observations=[{
            "region_name": "Main",
            "target": "Open the same details from the footer",
            "equivalent_to_entry_id": "ae1",
        }],
    )

    assert delta.added == ["ae2"]
    linked = ledger.get("ae2")
    assert linked.representative_entry_id == "ae1"
    assert linked.status == EntryStatus.INFERRED
    assert linked.destination_page == "Details"


def test_agent_page_update_does_not_reuse_an_unverified_representative() -> None:
    ledger = AutonomousEntryLedger()
    _inspect(ledger, [{"target": "Open details"}], region="Main")

    with pytest.raises(ValueError, match="must reference a verified entry"):
        ledger.record_agent_update(
            page_name="Home",
            region_name="Main",
            frame_id="frame-2",
            observations=[{
                "region_name": "Main",
                "target": "Open the same details from the footer",
                "equivalent_to_entry_id": "ae1",
            }],
        )

    assert [entry.entry_id for entry in ledger.entries] == ["ae1"]
