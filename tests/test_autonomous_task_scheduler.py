"""Focused contracts for autonomous task-pool scheduling."""

from __future__ import annotations

import io

from PIL import Image

from gui_rewalk.src.core.visual_traversal.runtime import autonomous_loop as loop
from gui_rewalk.src.core.visual_traversal.runtime.autonomous_runtime import (
    AutonomousTraversalRuntime,
)
from gui_rewalk.src.core.visual_traversal.runtime.autonomous_completion import (
    _completion_gaps,
    _region_exploration_status,
)
from gui_rewalk.src.core.visual_traversal.runtime.autonomous_scheduling import (
    _defer_current_task,
    _sync_exploration_task,
)
from gui_rewalk.src.core.visual_traversal.runtime.autonomous_turn import (
    AutonomousDecision,
    AutonomousTurn,
    PreviousAssessment,
    SurfaceRegistration,
)


def _png(color: str) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (20, 20), color).save(stream, format="PNG")
    return stream.getvalue()


class _Env:
    vm_platform = "desktop"


class _Agent:
    model = "scheduler-fixture"
    backend_runs = []


def _turn(page_name: str, *, identity: str) -> AutonomousTurn:
    return AutonomousTurn(
        screen_name=page_name,
        previous=PreviousAssessment(
            outcome="not_applicable", reason="fixture observation"),
        decision=AutonomousDecision(
            action="NONE", target="", point_1000=None, direction="",
            reason="fixture observation"),
        registration=SurfaceRegistration(
            identity=identity,
            matched_page_name=page_name if identity == "known" else "",
            variant_name="default",
            variant_identity="new" if identity == "new" else "known",
        ),
    )


def _runtime(tmp_path) -> AutonomousTraversalRuntime:
    return AutonomousTraversalRuntime(
        env=_Env(),
        decision_agent=_Agent(),
        app_name="fixture",
        output_root=str(tmp_path),
        max_states=20,
        max_actions=20,
        enable_region_probes=False,
    )


def _register_complete_page(
    runtime: AutonomousTraversalRuntime,
    page_name: str,
    screenshot: bytes,
    *,
    identity: str,
    coverage_complete: bool = True,
    entry_review_complete: bool = True,
):
    canonical, issue = runtime.protocol_map.observe(
        name=page_name,
        summary=f"Visible {page_name}",
        identity=identity,
        matched_page_name=page_name if identity == "known" else "",
        surface_kind="page",
        regions=(),
        screenshot=screenshot,
        variant_name="default",
        variant_identity="new" if identity == "new" else "known",
        visible_predicates=[],
        commit_regions=False,
    )
    assert (canonical, issue) == (page_name, "")
    scene = loop._register_scene(runtime, screenshot, _turn(
        page_name, identity=identity), page_name)
    state = loop._region_state(runtime, page_name)
    frame_id = loop.screenshot_frame_id(screenshot)
    state.observe_frame(frame_id, scene.state_id)
    state.apply_agent_update([{
        "name": "Main",
        "summary": "Fixture controls",
        "coverage_complete": coverage_complete,
    }], frame_id=frame_id)
    region_ref, _ = runtime.region_registry.bind(
        page_name=page_name,
        region_name="Main",
        state_id=scene.state_id,
        summary="Fixture controls",
    )
    state.set_region_ref("Main", region_ref)
    runtime.entry_review_audits.setdefault("main" if page_name == "Main" else page_name.casefold(), {})[
        "main"
    ] = {
        "page_name": page_name,
        "region_name": "Main",
        "status": "complete" if entry_review_complete else "pending",
    }
    runtime.protocol_map.upsert_regions(
        page_name, state.snapshot().get("regions") or [])
    return scene


def _add_region(
    runtime: AutonomousTraversalRuntime,
    page_name: str,
    state_id: str,
    name: str,
    *,
    coverage_complete: bool,
) -> None:
    state = loop._region_state(runtime, page_name)
    frame_id = f"{page_name.casefold()}-{name.casefold()}-frame"
    state.observe_frame(frame_id, state_id)
    state.apply_agent_update([{
        "name": name,
        "summary": f"{name} controls",
        "coverage_complete": coverage_complete,
    }], frame_id=frame_id)
    region_ref, _ = runtime.region_registry.bind(
        page_name=page_name,
        region_name=name,
        state_id=state_id,
        summary=f"{name} controls",
    )
    state.set_region_ref(name, region_ref)
    runtime.entry_review_audits.setdefault(page_name.casefold(), {})[
        name.casefold()
    ] = {"page_name": page_name, "region_name": name, "status": "complete"}
    runtime.protocol_map.upsert_regions(
        page_name, state.snapshot().get("regions") or [])


def test_scheduler_requires_verified_route_and_keeps_selected_entry_task(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    detail = _register_complete_page(
        runtime, "Detail", _png("blue"), identity="new")
    _register_complete_page(runtime, "Home", _png("white"), identity="known")

    remote_entry = runtime.entry_ledger.record_agent_update(
        page_name="Detail",
        region_name="Main",
        frame_id="detail-frame",
        observations=[{"target": "Remote control"}],
        source_state_id=detail.state_id,
    ).added[0]

    _sync_exploration_task(runtime)

    assert runtime.exploration_task is None
    assert runtime.graph.stop_reason == "unverified_route_remaining"

    runtime.graph.add_transition(
        home.state_id,
        detail.state_id,
        {"action_type": "CLICK", "selector": {"element_label": "Detail"}},
        element_id="fixture-detail-route",
        element_label="Detail",
        landing_verified=True,
        target_page_name="Detail",
        effect_verdict="observed_change",
    )
    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == remote_entry
    assert runtime.exploration_task.phase == "route_to_source"
    assert len(runtime.exploration_task.route_hint) == 1

    local_entry = runtime.entry_ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="home-frame",
        observations=[{"target": "Closer control"}],
        source_state_id=home.state_id,
    ).added[0]
    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == remote_entry

    pending = runtime.entry_ledger.begin_explicit_action(
        remote_entry, frame_id="detail-frame", page_name="Detail")
    runtime.entry_ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Remote control opened its verified destination.",
        destination_page="Detail",
        destination_state_id=detail.state_id,
    )
    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == local_entry
    assert runtime.exploration_task.phase == "locate_entry"


def test_scheduler_uses_stable_creation_order_for_equal_verified_distances(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    detail = _register_complete_page(
        runtime, "Detail", _png("blue"), identity="new")
    other = _register_complete_page(runtime, "Other", _png("green"), identity="new")
    _register_complete_page(runtime, "Home", _png("white"), identity="known")
    first = runtime.entry_ledger.record_agent_update(
        page_name="Detail",
        region_name="Main",
        frame_id="detail-frame",
        observations=[{"target": "First discovered"}],
        source_state_id=detail.state_id,
    ).added[0]
    runtime.entry_ledger.record_agent_update(
        page_name="Other",
        region_name="Main",
        frame_id="other-frame",
        observations=[{"target": "Second discovered"}],
        source_state_id=other.state_id,
    )
    for destination, label in ((detail, "Detail"), (other, "Other")):
        runtime.graph.add_transition(
            home.state_id,
            destination.state_id,
            {"action_type": "CLICK", "selector": {"element_label": label}},
            element_id=f"fixture-{label.casefold()}-route",
            element_label=label,
            landing_verified=True,
            target_page_name=label,
            effect_verdict="observed_change",
        )

    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == first


def test_deferred_entry_waits_for_unlock_then_becomes_runnable_again(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    input_entry, unlock_entry = runtime.entry_ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="home-frame",
        observations=[{"target": "Disabled input"}, {"target": "Unlock"}],
        source_state_id=home.state_id,
    ).added

    _sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == input_entry
    assessment = PreviousAssessment(
        outcome="no_visible_change",
        reason="The input is visibly disabled until Unlock is used.",
        matches_intent=False,
    )
    assert _defer_current_task(
        runtime,
        {
            "prerequisite_target": "Unlock",
            "reason": "Disabled input is visibly locked; Unlock is the adjacent enable control.",
        },
        assessment=assessment,
    ) == ""

    _sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == unlock_entry

    pending = runtime.entry_ledger.begin_explicit_action(
        unlock_entry, frame_id="home-frame", page_name="Home")
    runtime.entry_ledger.finish_action(
        pending.action_id,
        action_executed=True,
        outcome_verified=True,
        result="Unlock visibly enabled the input.",
        destination_page="Home",
        destination_state_id=home.state_id,
    )
    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == input_entry
    assert runtime.task_dependencies[f"explore:{input_entry}"]["status"] == "resolved"


def test_defer_rejects_empty_and_cyclic_prerequisites_and_propagates_blocker(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    input_entry, unlock_entry = runtime.entry_ledger.record_agent_update(
        page_name="Home",
        region_name="Main",
        frame_id="home-frame",
        observations=[{"target": "Disabled input"}, {"target": "Unlock"}],
        source_state_id=home.state_id,
    ).added
    assessment = PreviousAssessment(
        outcome="no_visible_change",
        reason="The input is disabled.",
        matches_intent=False,
    )
    _sync_exploration_task(runtime)
    assert _defer_current_task(
        runtime, {"prerequisite_target": "", "reason": "No control named."},
        assessment=assessment,
    ).startswith("defer_current_task requires")
    assert _defer_current_task(
        runtime,
        {"prerequisite_target": "Unlock", "reason": "Unlock is visibly required."},
        assessment=assessment,
    ) == ""
    _sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == unlock_entry
    assert _defer_current_task(
        runtime,
        {"prerequisite_target": "Disabled input", "reason": "Input is required."},
        assessment=assessment,
    ) == "prerequisite dependency would create a cycle"

    runtime.entry_ledger.mark_no_effect_probe(
        unlock_entry,
        result="Unlock is visibly disabled too.",
        classification="temporarily_unavailable",
    )
    gaps = _completion_gaps(runtime)

    assert any(
        f"explore:{input_entry}: prerequisite “Unlock” was skipped or blocked"
        in gap for gap in gaps
    )


def test_entry_waits_for_owner_survey_then_releases_after_review(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(
        runtime, "Home", _png("white"), identity="new",
        coverage_complete=False, entry_review_complete=False)
    entry = runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="home-frame",
        observations=[{"target": "Open detail"}], source_state_id=home.state_id,
    ).added[0]

    _sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.task_type == "survey_page"
    assert runtime.exploration_task.region_name == "Main"

    state = loop._region_state(runtime, "Home")
    state.observe_frame("home-reviewed-frame", home.state_id)
    state.apply_agent_update([{
        "name": "Main", "summary": "Fixture controls",
        "coverage_complete": True,
    }], frame_id="home-reviewed-frame")
    runtime.entry_review_audits["home"]["main"]["status"] = "complete"
    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == entry


def test_equal_distance_current_page_survey_precedes_ready_entry(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    _register_complete_page(runtime, "Home", _png("white"), identity="known")
    entry = runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="home-frame",
        observations=[{"target": "Ready entry"}], source_state_id=home.state_id,
    ).added[0]
    _add_region(runtime, "Home", home.state_id, "Later", coverage_complete=False)

    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.task_type == "survey_page"
    assert runtime.exploration_task.region_name == "Later"
    assert runtime.exploration_task.entry_id != entry


def test_remote_survey_does_not_block_local_ready_entry(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    detail = _register_complete_page(
        runtime, "Detail", _png("blue"), identity="new", coverage_complete=False)
    _register_complete_page(runtime, "Home", _png("white"), identity="known")
    entry = runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="home-frame",
        observations=[{"target": "Ready entry"}], source_state_id=home.state_id,
    ).added[0]

    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == entry
    assert detail.state_id


def test_held_entry_is_not_preempted_by_new_current_page_survey(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    _register_complete_page(runtime, "Home", _png("white"), identity="known")
    entry = runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="home-frame",
        observations=[{"target": "Held entry"}], source_state_id=home.state_id,
    ).added[0]
    _sync_exploration_task(runtime)
    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == entry

    _add_region(runtime, "Home", home.state_id, "New area", coverage_complete=False)
    _sync_exploration_task(runtime)

    assert runtime.exploration_task is not None
    assert runtime.exploration_task.entry_id == entry


def test_region_closure_is_derived_from_owned_entry_terminal_states(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    first, second = runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="home-frame",
        observations=[{"target": "First"}, {"target": "Second"}],
        source_state_id=home.state_id,
    ).added

    assert _region_exploration_status(runtime, "Home", "Main") == "open"
    for entry_id in (first, second):
        pending = runtime.entry_ledger.begin_explicit_action(
            entry_id, frame_id="home-frame", page_name="Home")
        runtime.entry_ledger.finish_action(
            pending.action_id, action_executed=True, outcome_verified=True,
            result="Verified.", destination_page="Home",
            destination_state_id=home.state_id)
    assert _region_exploration_status(runtime, "Home", "Main") == "complete"

    runtime = _runtime(tmp_path / "partial")
    home = _register_complete_page(runtime, "Home", _png("white"), identity="new")
    entry = runtime.entry_ledger.record_agent_update(
        page_name="Home", region_name="Main", frame_id="home-frame",
        observations=[{"target": "Unavailable"}], source_state_id=home.state_id,
    ).added[0]
    runtime.entry_ledger.mark_no_effect_probe(
        entry, result="Disabled.", classification="temporarily_unavailable")

    assert _region_exploration_status(runtime, "Home", "Main") == "partial"
