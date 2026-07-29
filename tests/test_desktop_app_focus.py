from __future__ import annotations

from types import SimpleNamespace

from gui_rewalk.src.core import app_lifecycle
from gui_rewalk.src.core.visual_traversal.visual_engine import (
    VisualTraversalEngine,
)


SETTINGS_WINDOW = """\
WINDOW_ID=0x3400011
WM_CLASS(STRING) = "gnome-control-center", "Gnome-control-center"
_NET_WM_NAME(UTF8_STRING) = "Settings"
WM_NAME(STRING) = "Settings"
_NET_WM_PID(CARDINAL) = 2758
WM_TRANSIENT_FOR:  not found.
"""


def test_desktop_window_owner_binds_launch_and_rejects_external_window(
    monkeypatch,
) -> None:
    active = {"output": SETTINGS_WINDOW}
    monkeypatch.setattr(
        app_lifecycle.mobile_ops, "is_android_env", lambda _env: False)
    monkeypatch.setattr(
        app_lifecycle, "_run_vm_command",
        lambda _env, _command, timeout=10: active["output"])

    owner = app_lifecycle.DesktopWindowOwner(object())
    assert owner.bind_active("setting") is True
    assert owner.is_foreground() is True

    active["output"] = """\
WINDOW_ID=0x4200001
WM_CLASS(STRING) = "firefox", "Firefox"
_NET_WM_NAME(UTF8_STRING) = "Mozilla Firefox"
_NET_WM_PID(CARDINAL) = 9001
WM_TRANSIENT_FOR:  not found.
"""
    assert owner.is_foreground() is False


def test_desktop_window_owner_accepts_owned_dialog(monkeypatch) -> None:
    active = {"output": SETTINGS_WINDOW}
    monkeypatch.setattr(
        app_lifecycle.mobile_ops, "is_android_env", lambda _env: False)
    monkeypatch.setattr(
        app_lifecycle, "_run_vm_command",
        lambda _env, _command, timeout=10: active["output"])

    owner = app_lifecycle.DesktopWindowOwner(object())
    assert owner.bind_active("setting") is True
    active["output"] = """\
WINDOW_ID=0x3400099
WM_CLASS(STRING) = "dialog", "Dialog"
_NET_WM_NAME(UTF8_STRING) = "Confirm"
_NET_WM_PID(CARDINAL) = 2758
WM_TRANSIENT_FOR(WINDOW): window id # 0x3400011
"""
    assert owner.is_foreground() is True


def test_wait_for_app_uses_desktop_owner_before_visual_fallback(
    monkeypatch,
) -> None:
    class Owner:
        def __init__(self):
            self.binds = 0

        def bind_active(self, app_name, verified=False):
            self.binds += 1
            assert app_name == "setting"
            assert verified is False
            return True

    class Env:
        def _get_obs(self):
            raise AssertionError("screenshot/VLM fallback should not run")

    owner = Owner()
    monkeypatch.setattr(
        app_lifecycle.mobile_ops, "is_android_env", lambda _env: False)
    monkeypatch.setattr(
        app_lifecycle, "_surface_app_window", lambda _env, _app: True)

    assert app_lifecycle.wait_for_app(
        Env(),
        "setting",
        appear_check=lambda _shot: (_ for _ in ()).throw(
            AssertionError("visual focus judge should not run")),
        desktop_window_owner=owner,
    ) is True
    assert owner.binds == 1


def test_wait_for_app_retries_window_bind_before_visual_fallback(
    monkeypatch,
) -> None:
    class Owner:
        def __init__(self):
            self.binds = 0

        def bind_active(self, app_name, verified=False):
            self.binds += 1
            return self.binds == 2

    class Env:
        def _get_obs(self):
            raise AssertionError("screenshot/VLM fallback should not run")

    owner = Owner()
    monkeypatch.setattr(
        app_lifecycle.mobile_ops, "is_android_env", lambda _env: False)
    monkeypatch.setattr(
        app_lifecycle, "_surface_app_window", lambda _env, _app: True)
    monkeypatch.setattr(app_lifecycle.time, "sleep", lambda _seconds: None)

    assert app_lifecycle.wait_for_app(
        Env(),
        "setting",
        appear_check=lambda _shot: (_ for _ in ()).throw(
            AssertionError("visual focus judge should not run")),
        desktop_window_owner=owner,
    ) is True
    assert owner.binds == 2


def test_wait_for_app_retries_until_window_is_listed(
    monkeypatch,
) -> None:
    surfaces = iter((False, True))

    class Owner:
        def __init__(self):
            self.binds = 0

        def bind_active(self, app_name, verified=False):
            self.binds += 1
            return True

    class Env:
        def _get_obs(self):
            raise AssertionError("screenshot/VLM fallback should not run")

    owner = Owner()
    monkeypatch.setattr(
        app_lifecycle.mobile_ops, "is_android_env", lambda _env: False)
    monkeypatch.setattr(
        app_lifecycle, "_surface_app_window",
        lambda _env, _app: next(surfaces))
    monkeypatch.setattr(app_lifecycle.time, "sleep", lambda _seconds: None)

    assert app_lifecycle.wait_for_app(
        Env(),
        "setting",
        appear_check=lambda _shot: (_ for _ in ()).throw(
            AssertionError("visual focus judge should not run")),
        desktop_window_owner=owner,
    ) is True
    assert owner.binds == 1


def test_engine_uses_desktop_owner_and_only_falls_back_when_unknown() -> None:
    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    engine._is_touch = False
    engine.app_name = "setting"
    engine.env = object()
    calls = []
    engine.focus_guard = SimpleNamespace(
        last_kind="", last_reason="",
        on_app=lambda _shot, context=None: calls.append(context) or True,
    )
    engine.desktop_window_owner = SimpleNamespace(
        last_reason="desktop active window belongs to target",
        is_foreground=lambda: True,
    )

    assert engine._is_target_app_foreground(b"frame") is True
    assert calls == []
    assert engine.focus_guard.last_reason == (
        "desktop active window belongs to target")

    engine.desktop_window_owner = SimpleNamespace(
        last_reason="desktop active window unavailable",
        is_foreground=lambda: None,
    )
    assert engine._is_target_app_foreground(
        b"frame", focus_context={"action": "click"}) is True
    assert calls == [{"action": "click"}]


def test_window_crop_refresh_is_read_only(monkeypatch) -> None:
    engine = VisualTraversalEngine.__new__(VisualTraversalEngine)
    engine._is_touch = False
    engine.app_name = "setting"
    engine.env = object()
    engine.perception = SimpleNamespace(window_px_override=None)
    bbox = [140, 54, 1210, 773]

    monkeypatch.setattr(
        "gui_rewalk.src.core.visual_traversal.visual_engine."
        "_get_app_window_bbox",
        lambda _env, _app_name: bbox,
    )

    engine._refresh_window_crop()

    assert engine.perception.window_px_override == bbox
