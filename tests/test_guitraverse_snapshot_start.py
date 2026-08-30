from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from gui_rewalk import run_visual_traversal
from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "ops" / "run_guitraverse_seeded_mobile.ps1"


def _env(*, snapshot_name="init_state", boot_from_snapshot=False):
    env = object.__new__(AndroidGUIGenEnv)
    env.emulator_path = "emulator"
    env.avd_name = "guitraverse_mobile_seed"
    env.console_port = 5612
    env.grpc_port = 8612
    env.snapshot_name = snapshot_name
    env.boot_from_snapshot = boot_from_snapshot
    env.headless = True
    return env


def test_default_android_emulator_command_does_not_force_snapshot_load():
    command = _env()._emulator_command()

    assert command[:3] == ["emulator", "-avd", "guitraverse_mobile_seed"]
    assert "-read-only" in command
    assert "-no-snapshot-save" in command
    assert "-snapshot" not in command


def test_explicit_android_snapshot_is_loaded_into_read_only_overlay():
    command = _env(
        snapshot_name="guitraverse_mobile_seed_v1",
        boot_from_snapshot=True,
    )._emulator_command()

    assert "-read-only" in command
    assert "-no-snapshot-save" in command
    feature_index = command.index("-feature")
    assert command[feature_index + 1] == "-Vulkan"
    index = command.index("-snapshot")
    assert command[index + 1] == "guitraverse_mobile_seed_v1"


def test_existing_serial_with_wrong_avd_fails_before_controller_attach():
    env = _env(
        snapshot_name="guitraverse_mobile_seed_v1",
        boot_from_snapshot=True,
    )
    env.serial = "emulator-5612"
    env._device_online = lambda: True
    env._boot_completed = lambda: True
    env._adb = lambda *_args, **_kwargs: "Small_Phone_seeded\nOK\n"

    with pytest.raises(RuntimeError, match="AVD mismatch"):
        env._start_emulator()


def test_android_env_step_forwards_controller_action_error(monkeypatch):
    env = object.__new__(AndroidGUIGenEnv)
    env.action_space = "gen_data"
    env.is_environment_used = False
    env._step_no = 0

    class _Controller:
        last_action_error = ""

        def execute_gui_action(self, _action):
            self.last_action_error = "input_text_unsupported_non_ascii"

    env.controller = _Controller()
    env._get_obs = lambda: {"screenshot": b"after", "terminal": None}
    monkeypatch.setattr(
        "gui_rewalk.env.android_gui_gen_env.time.sleep", lambda _seconds: None)

    observation = env.step({"action_type": "input_text", "text": "闹钟"})

    assert observation["action_error"] == "input_text_unsupported_non_ascii"


def test_traversal_cli_accepts_explicit_android_snapshot(monkeypatch):
    monkeypatch.setattr(sys, "argv", [
        "run_visual_traversal.py",
        "--vm_provider", "android",
        "--android_snapshot_name", "guitraverse_mobile_seed_v1",
    ])

    args = run_visual_traversal.parse_args()

    assert args.android_snapshot_name == "guitraverse_mobile_seed_v1"


def test_traversal_cli_keeps_empty_snapshot_as_existing_default(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_visual_traversal.py"])

    args = run_visual_traversal.parse_args()

    assert args.android_snapshot_name == ""


def test_invalid_android_snapshot_name_is_rejected_before_emulator_start(
    monkeypatch,
):
    monkeypatch.setattr(sys, "argv", [
        "run_visual_traversal.py",
        "--vm_provider", "android",
        "--android_snapshot_name", "../default boot",
    ])

    with pytest.raises(SystemExit) as exc:
        run_visual_traversal.parse_args()

    assert exc.value.code == 2


def test_seeded_runner_plan_is_read_only_and_never_requests_clean_start():
    result = subprocess.run([
        "powershell.exe", "-NoProfile", "-File", str(RUNNER),
        "-PlanOnly",
        "-AppName", "android_clock",
        "-SnapshotName", "guitraverse_mobile_seed_v1",
        "-ConsolePort", "5612",
        "-GrpcPort", "8612",
    ], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    arguments = payload["arguments"]
    assert arguments[0].endswith("gui_rewalk\\run_visual_traversal.py")
    assert arguments[arguments.index("--avd_name") + 1] == (
        "guitraverse_mobile_seed")
    assert arguments[arguments.index("--android_snapshot_name") + 1] == (
        "guitraverse_mobile_seed_v1")
    assert "--modular-explore" in arguments
    assert "--clean_start" not in arguments
