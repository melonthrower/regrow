"""Run-owned Android checkpoint pairs must never mix ledger and environment."""

from __future__ import annotations

from pathlib import Path

from gui_rewalk.src.core.explore.artifacts import ArtifactStore
from gui_rewalk.src.core.explore.run_checkpoint import RunCheckpointStore


class _Snapshots:
    def __init__(self) -> None:
        self.saved: list[str] = []
        self.deleted: list[str] = []

    def save(self, name: str) -> None:
        self.saved.append(name)

    def delete(self, name: str) -> None:
        self.deleted.append(name)

    def exists(self, name: str) -> bool:
        return name in self.saved and name not in self.deleted


def _ledger(outcome: str = "success") -> dict:
    return {
        "attempts": [{"attempt_id": "a1", "outcome": outcome}],
        "events": [],
    }


def test_checkpoint_recovers_latest_complete_matching_pair(tmp_path: Path) -> None:
    snapshots = _Snapshots()
    store = RunCheckpointStore(tmp_path, run_id="clock-01", keep=2)
    first = store.save(
        _ledger(),
        app_id="clock",
        package_versions={"com.google.android.deskclock": "1"},
        seed_plan_digest="a" * 64,
        save_environment=snapshots.save,
        delete_environment=snapshots.delete,
    )
    second = store.save(
        {"attempts": [{"attempt_id": "a2", "outcome": "no_effect"}], "events": []},
        app_id="clock",
        package_versions={"com.google.android.deskclock": "1"},
        seed_plan_digest="a" * 64,
        save_environment=snapshots.save,
        delete_environment=snapshots.delete,
    )

    Path(second["ledger_path"]).write_text("{}", encoding="utf-8")
    restored = store.latest(environment_exists=snapshots.exists)

    assert restored["generation"] == first["generation"]
    assert restored["ledger_digest"] == first["ledger_digest"]
    assert restored["last_settled_attempt"] == "a1"


def test_checkpoint_refuses_an_unsettled_action(tmp_path: Path) -> None:
    snapshots = _Snapshots()
    store = RunCheckpointStore(tmp_path, run_id="clock-01")

    result = store.save(
        _ledger(outcome=""),
        app_id="clock",
        package_versions={"com.google.android.deskclock": "1"},
        seed_plan_digest="a" * 64,
        save_environment=snapshots.save,
        delete_environment=snapshots.delete,
    )

    assert result is None
    assert snapshots.saved == []


def test_checkpoint_keeps_two_pairs_and_removes_them_after_completion(tmp_path: Path) -> None:
    snapshots = _Snapshots()
    store = RunCheckpointStore(tmp_path, run_id="clock-01", keep=2)
    for index in range(3):
        store.save(
            {"attempts": [{"attempt_id": f"a{index}", "outcome": "success"}], "events": []},
            app_id="clock",
            package_versions={"com.google.android.deskclock": "1"},
            seed_plan_digest="a" * 64,
            save_environment=snapshots.save,
            delete_environment=snapshots.delete,
        )

    assert len(list((tmp_path / "checkpoints").glob("checkpoint_*.json"))) == 2
    store.clear(delete_environment=snapshots.delete)

    assert not list((tmp_path / "checkpoints").glob("checkpoint_*.json"))
    assert snapshots.deleted == [
        "guitraverse_run_clock-01_000001",
        "guitraverse_run_clock-01_000002",
        "guitraverse_run_clock-01_000003",
    ]


def test_artifact_checkpoint_notifies_run_checkpoint_after_writing_ledger(tmp_path: Path) -> None:
    class _PersistableLedger:
        events: list[dict] = []

        def save(self, path: Path) -> None:
            path.write_text("{}", encoding="utf-8")

    observed: list[bool] = []
    artifacts = ArtifactStore(
        str(tmp_path),
        checkpoint_callback=lambda _ledger: observed.append(
            (tmp_path / "exploration_ledger.json").is_file()),
    )

    artifacts.checkpoint(_PersistableLedger())

    assert observed == [True]
