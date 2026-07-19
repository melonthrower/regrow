from __future__ import annotations

import sys
from types import ModuleType
from types import SimpleNamespace


def test_android_controller_executes_androidworld_swipe(monkeypatch):
    from gui_rewalk.env.android_controller import AndroidController

    issued = []
    adb_utils = ModuleType("android_world.env.adb_utils")
    adb_utils.generate_swipe_command = (
        lambda x1, y1, x2, y2, duration_ms=0:
        [x1, y1, x2, y2, duration_ms])
    adb_utils.issue_generic_request = (
        lambda command, env: issued.append((command, env)))
    env_module = ModuleType("android_world.env")
    env_module.adb_utils = adb_utils
    world_module = ModuleType("android_world")
    world_module.env = env_module
    monkeypatch.setitem(sys.modules, "android_world", world_module)
    monkeypatch.setitem(sys.modules, "android_world.env", env_module)
    monkeypatch.setitem(sys.modules, "android_world.env.adb_utils", adb_utils)
    controller = AndroidController.__new__(AndroidController)
    controller._ctrl = SimpleNamespace(env="android-env")
    controller.screen_size = (720, 1280)

    controller.execute_gui_action({
        "action_type": "swipe", "direction": "down"})

    assert issued == [([360, 106, 360, 1174, 500], "android-env")]


def test_desktop_controller_accepts_osworld_native_aliases(monkeypatch):
    from gui_rewalk.env import osworld_reload

    commands = []
    controller = osworld_reload.PythonController.__new__(
        osworld_reload.PythonController)
    controller.execute_python_command = commands.append
    monkeypatch.setattr(osworld_reload.time, "sleep", lambda _seconds: None)

    controller.execute_gui_action({
        "action_type": "TYPING", "parameters": {"text": "hello"}})
    controller.execute_gui_action({
        "action_type": "SCROLL", "parameters": {"dx": 2, "dy": -3}})

    assert any("typewrite('hello')" in command for command in commands)
    assert any("hscroll(2)" in command for command in commands)
    assert any("vscroll(-3)" in command for command in commands)
