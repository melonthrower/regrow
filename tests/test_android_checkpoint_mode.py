"""Android run checkpoints need one writable overlay, not the shared read-only mode."""

from __future__ import annotations

from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv


def test_run_checkpoint_mode_omits_read_only_emulator_flag() -> None:
    env = object.__new__(AndroidGUIGenEnv)
    env.emulator_path = "emulator"
    env.avd_name = "guitraverse_mobile_seed"
    env.console_port = 5612
    env.grpc_port = 8612
    env.boot_from_snapshot = True
    env.snapshot_name = "guitraverse_mobile_clean_base_v1"
    env.headless = True
    env.allow_snapshot_writes = True

    command = env._emulator_command()

    assert "-read-only" not in command
    assert command[-1] == "-no-window"
