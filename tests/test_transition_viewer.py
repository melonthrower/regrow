import json

from tools.transition_viewer import (
    Transition,
    TransitionViewerApp,
    _load_transitions_from_graph,
)


def test_graph_loader_preserves_parallel_action_edges(tmp_path):
    graph_path = tmp_path / "graph.json"
    graph_path.write_text(
        json.dumps(
            {
                "edges": [
                    {
                        "source": "home",
                        "target": "docs",
                        "element_label": "Documents",
                    }
                ],
                "action_edges": [
                    {
                        "source": "home",
                        "target": "docs",
                        "element_id": "2",
                        "element_label": "Browse documents",
                        "action": {"action_type": "CLICK"},
                        "routing_verified": True,
                        "attempts": [
                            {
                                "action_index": 2,
                                "committed": True,
                                "landing_verified": True,
                            }
                        ],
                    },
                    {
                        "source": "home",
                        "target": "docs",
                        "element_id": "7",
                        "element_label": "Documents",
                        "action": {"action_type": "CLICK"},
                        "routing_verified": True,
                        "attempts": [
                            {
                                "action_index": 3,
                                "committed": True,
                                "landing_verified": True,
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    rows = _load_transitions_from_graph(graph_path)

    assert [(row.element_label, row.dst) for row in rows] == [
        ("Browse documents", "docs"),
        ("Documents", "docs"),
    ]


def test_element_rows_use_source_local_evidence_and_skip_non_gaps(tmp_path):
    state_dir = tmp_path / "home"
    state_dir.mkdir()
    (state_dir / "elements.json").write_text(
        json.dumps(
            [
                {"name": "Direct", "interactive": True, "category": "navigation"},
                {"name": "Grouped sibling", "interactive": True, "category": "navigation", "visited": True},
                {"name": "Cloud sync", "interactive": True, "category": "navigation", "enabled": False, "blocked_reason": "login_required"},
                {"name": "Home", "interactive": True, "category": "navigation", "selected": True},
                {"name": "Description", "interactive": True, "category": "display"},
                {"name": "Real gap", "interactive": True, "category": "navigation"},
            ]
        ),
        encoding="utf-8",
    )
    app = TransitionViewerApp.__new__(TransitionViewerApp)
    app.nodes_dir = tmp_path
    app.elements_cache = {}
    app.outgoing = {
        "home": [
            Transition(
                src="home",
                dst="docs",
                element_id="1",
                element_label="Direct",
                action={},
                action_index=1,
            )
        ]
    }

    rows = {row["name"]: row for row in app._element_rows("home")}

    assert rows["Direct"]["kind"] == "direct"
    assert rows["Grouped sibling"]["kind"] == "covered"
    assert rows["Cloud sync"]["kind"] == "skip"
    assert rows["Cloud sync"]["reason"] == "login_required"
    assert rows["Home"]["kind"] == "skip"
    assert rows["Description"]["kind"] == "skip"
    assert rows["Real gap"]["kind"] == "unexplored"
