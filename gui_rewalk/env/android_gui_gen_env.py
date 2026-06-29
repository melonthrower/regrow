# Copyright (c) 2026
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""AndroidGUIGenEnv — mobile counterpart of ``DesktopGUIGenEnv``.

Presents the same surface the traversal engine relies on:

* ``env.controller``  → :class:`AndroidController`
* ``env._get_obs()``  → {"screenshot", "accessibility_tree", "terminal"}
* ``env.reset()`` / ``env.close()``
* ``env.provider.save_state / revert_to_snapshot`` → AVD snapshots
* ``env.platform == "android"`` lets traversal pick mobile code paths

The Android emulator must be created beforehand (an AVD name is required);
this class starts it with gRPC enabled, waits for boot, and connects
android_world's controller on top.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

import gymnasium as gym

from gui_rewalk.env.android_controller import AndroidController

logger = logging.getLogger("desktopenv.android.env")


def _default_sdk_root() -> str:
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(var)
        if value and os.path.isdir(value):
            return value
    guess = os.path.join(
        os.path.expanduser("~"), "AppData", "Local", "Android", "Sdk"
    )
    if os.path.isdir(guess):
        return guess
    return os.path.join(os.path.expanduser("~"), "Android", "Sdk")


class AndroidVirtualDeviceProvider:
    """Snapshot/lifecycle provider backed by the emulator console.

    Mirrors the OSWorld provider interface (``save_state``,
    ``revert_to_snapshot``, ``stop_emulator``) used by the scenario pipeline
    so conditional-branch collection works on mobile too.
    """

    def __init__(self, adb_path: str, serial: str):
        self.adb_path = adb_path
        self.serial = serial

    def _emu(self, *args: str, timeout: float = 120) -> str:
        cmd = [self.adb_path, "-s", self.serial, "emu", *args]
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        return (result.stdout or "") + (result.stderr or "")

    def save_state(self, path_to_vm: str = "", snapshot_name: str = "init_state"):
        out = self._emu("avd", "snapshot", "save", snapshot_name)
        logger.info("AVD snapshot save '%s': %s", snapshot_name, out.strip()[:200])

    def revert_to_snapshot(self, path_to_vm: str = "", snapshot_name: str = "init_state"):
        out = self._emu("avd", "snapshot", "load", snapshot_name)
        logger.info("AVD snapshot load '%s': %s", snapshot_name, out.strip()[:200])
        return path_to_vm

    def delete_snapshot(self, path_to_vm: str = "", snapshot_name: str = ""):
        out = self._emu("avd", "snapshot", "delete", snapshot_name)
        logger.info("AVD snapshot delete '%s': %s", snapshot_name, out.strip()[:200])

    def list_snapshots(self) -> str:
        return self._emu("avd", "snapshot", "list")

    def start_emulator(self, *args, **kwargs):
        # Lifecycle is owned by AndroidGUIGenEnv._start_emulator
        pass

    def stop_emulator(self, path_to_vm: str = ""):
        try:
            out = self._emu("kill", timeout=30)
            logger.info("Emulator kill: %s", out.strip()[:200])
        except Exception as exc:
            logger.warning("Failed to stop emulator: %s", exc)

    def get_ip_address(self, path_to_vm: str = "") -> str:
        return self.serial


class AndroidGUIGenEnv(gym.Env):
    """Android environment with the DesktopGUIGenEnv interface."""

    platform = "android"

    def __init__(
        self,
        avd_name: str,
        console_port: int = 5554,
        grpc_port: int = 8554,
        sdk_root: str = "",
        snapshot_name: str = "init_state",
        action_space: str = "gen_data",
        screen_size: Tuple[int, int] = (1080, 2400),
        headless: bool = False,
        require_a11y_tree: bool = True,
        package_aliases: Optional[Dict[str, str]] = None,
        boot_timeout: float = 300.0,
        **_: Any,
    ):
        self.avd_name = avd_name
        self.console_port = console_port
        self.grpc_port = grpc_port
        self.sdk_root = sdk_root or _default_sdk_root()
        self.adb_path = os.path.join(self.sdk_root, "platform-tools", "adb.exe")
        if not os.path.exists(self.adb_path):
            self.adb_path = os.path.join(self.sdk_root, "platform-tools", "adb")
        self.emulator_path = os.path.join(self.sdk_root, "emulator", "emulator.exe")
        if not os.path.exists(self.emulator_path):
            self.emulator_path = os.path.join(self.sdk_root, "emulator", "emulator")
        self.serial = f"emulator-{console_port}"
        self.snapshot_name = snapshot_name
        self.headless = headless
        self.require_a11y_tree = require_a11y_tree
        self.require_terminal = False
        self.os_type = "Android"
        self.action_space = action_space
        self.screen_size = screen_size
        self.package_aliases = dict(package_aliases or {})
        self.boot_timeout = boot_timeout
        self._emulator_proc: Optional[subprocess.Popen] = None
        self._aw_env = None

        self.provider = AndroidVirtualDeviceProvider(self.adb_path, self.serial)
        self.provider_name = "android"
        self.path_to_vm = avd_name  # interface parity with desktop env
        self.is_environment_used = False

        self.instruction = None
        self._traj_no: int = -1
        self._step_no: int = 0
        self.action_history: List[Dict[str, Any]] = []

        logger.info("Initializing Android environment (AVD=%s)...", avd_name)
        self._start_emulator()
        self._connect_controller()

    # ── Emulator lifecycle ───────────────────────────────────────────────

    def _adb(self, *args: str, timeout: float = 30) -> str:
        result = subprocess.run(
            [self.adb_path, "-s", self.serial, *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return (result.stdout or "") + (result.stderr or "")

    def _device_online(self) -> bool:
        try:
            result = subprocess.run(
                [self.adb_path, "devices"],
                capture_output=True, text=True, timeout=15,
            )
            for line in result.stdout.splitlines():
                if line.startswith(self.serial) and "device" in line.split():
                    return True
        except Exception:
            pass
        return False

    def _boot_completed(self) -> bool:
        try:
            return self._adb(
                "shell", "getprop", "sys.boot_completed", timeout=10
            ).strip() == "1"
        except Exception:
            return False

    def _start_emulator(self):
        if self._device_online() and self._boot_completed():
            logger.info("Emulator %s already running", self.serial)
            return

        cmd = [
            self.emulator_path,
            "-avd", self.avd_name,
            "-port", str(self.console_port),
            "-grpc", str(self.grpc_port),
            "-no-audio",
            # -read-only lets many emulator instances boot off the SAME AVD
            # image concurrently (each gets an ephemeral writable overlay that
            # is discarded on exit) — required for W-way parallel collection
            # from a single AVD without per-worker AVD copies. Implies cold
            # boot / no snapshot write-back, which is also the cleanest per-run
            # state for trajectory collection.
            "-read-only",
            "-no-snapshot-save",
            "-no-boot-anim",
            # software GPU: headless servers have no display for host GPU.
            "-gpu", "swiftshader_indirect",
        ]
        if self.headless:
            cmd.append("-no-window")
        logger.info("Starting emulator: %s", " ".join(cmd))
        self._emulator_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        deadline = time.time() + self.boot_timeout
        while time.time() < deadline:
            if self._device_online() and self._boot_completed():
                logger.info("Emulator booted (%s)", self.serial)
                time.sleep(5)
                return
            time.sleep(3)
        raise RuntimeError(
            f"Emulator '{self.avd_name}' did not boot within {self.boot_timeout}s"
        )

    _A11Y_FORWARDER_PACKAGE = "com.google.androidenv.accessibilityforwarder"
    _A11Y_FORWARDER_APK_URL = (
        "https://storage.googleapis.com/android_env-tasks/"
        "2024.05.13-accessibility_forwarder.apk"
    )

    def _ensure_a11y_forwarder_installed(self):
        """预装 a11y forwarder APK。

        android_env 自带的安装路径在 Windows 上有两个坑：stdlib urllib 读
        系统证书报 ssl 错误、NamedTemporaryFile 句柄未关导致 adb 读不到。
        这里用 requests 下载到本地缓存再 `adb install`，之后让 controller
        以 install_a11y_forwarding_app=False 跳过它的安装步骤。
        """
        installed = self._adb("shell", "pm", "list", "packages",
                              self._A11Y_FORWARDER_PACKAGE)
        if self._A11Y_FORWARDER_PACKAGE in installed:
            logger.debug("a11y forwarder already installed")
            return

        cache_path = os.path.join(
            os.path.expanduser("~"), ".cache", "android_env",
            "accessibility_forwarder.apk",
        )
        if not os.path.exists(cache_path):
            import requests

            logger.info("Downloading accessibility forwarder APK...")
            resp = requests.get(self._A11Y_FORWARDER_APK_URL, timeout=180)
            resp.raise_for_status()
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "wb") as f:
                f.write(resp.content)

        out = self._adb("install", "-r", "-t", "-g", cache_path, timeout=120)
        logger.info("a11y forwarder install: %s", out.strip()[-200:])

    def _connect_controller(self):
        self._ensure_a11y_forwarder_installed()

        # NOTE: 不用 env_launcher / get_controller（前者的 import 链经
        # task_evals 依赖未编译的 proto；后者不透传 install 开关），直接
        # 构建 AndroidWorldController。
        from android_env import loader
        from android_env.components import config_classes
        from android_world.env import android_world_controller
        from android_world.env import interface

        config = config_classes.AndroidEnvConfig(
            task=config_classes.FilesystemTaskConfig(
                path=android_world_controller._write_default_task_proto()
            ),
            simulator=config_classes.EmulatorConfig(
                emulator_launcher=config_classes.EmulatorLauncherConfig(
                    emulator_console_port=self.console_port,
                    adb_port=self.console_port + 1,
                    grpc_port=self.grpc_port,
                ),
                adb_controller=config_classes.AdbControllerConfig(
                    adb_path=self.adb_path
                ),
            ),
        )
        env_instance = loader.load(config)
        aw_controller = android_world_controller.AndroidWorldController(
            env_instance,
            install_a11y_forwarding_app=False,
        )
        self._aw_env = interface.AsyncAndroidEnv(aw_controller)
        self.controller = AndroidController(
            aw_controller,
            package_aliases=self.package_aliases,
        )
        logger.info("AndroidController connected (grpc=%d)", self.grpc_port)

    def _wait_for_ready(self, timeout: int = 180):
        """Re-establish the controller after a snapshot load.

        Loading an AVD snapshot drops the adb and gRPC connections, so the
        android_world env must be rebuilt — mirrors the desktop
        ``_wait_for_ready`` contract used by the scenario pipeline.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._device_online() and self._boot_completed():
                break
            time.sleep(3)
        else:
            logger.warning("Device not ready after snapshot load")

        try:
            if self._aw_env is not None:
                self._aw_env.close()
        except Exception:
            pass
        # gRPC service needs a moment after snapshot restore
        time.sleep(5)
        self._connect_controller()

        deadline = time.time() + 60
        while time.time() < deadline:
            if self.controller.get_screenshot():
                logger.info("Android controller is ready")
                return
            time.sleep(3)
        logger.warning("Android controller not ready after snapshot load")

    # ── Snapshot API (desktop parity) ────────────────────────────────────

    def _save_state(self, snapshot_name: Optional[str] = None):
        self.provider.save_state(self.path_to_vm, snapshot_name or self.snapshot_name)

    def _revert_to_snapshot(self):
        self.provider.revert_to_snapshot(self.path_to_vm, self.snapshot_name)
        self._wait_for_ready()

    def _delete_snapshot(self, snapshot_name: str):
        self.provider.delete_snapshot(self.path_to_vm, snapshot_name)

    # ── Gym interface ────────────────────────────────────────────────────

    def reset(self, task_config: Optional[Dict[str, Any]] = None, seed=None,
              options=None) -> Dict[str, Any]:
        logger.info("Resetting Android environment...")
        self._traj_no += 1
        self._step_no = 0
        self.action_history.clear()

        if not (self._device_online() and self._boot_completed()):
            self._start_emulator()
            self._connect_controller()

        if self.is_environment_used:
            snapshots = self.provider.list_snapshots()
            if self.snapshot_name in snapshots:
                logger.info("Reverting to AVD snapshot '%s'", self.snapshot_name)
                self._revert_to_snapshot()
                self.is_environment_used = False
            else:
                logger.info(
                    "Snapshot '%s' not found; going home instead", self.snapshot_name
                )
                self.controller.press_home()
        else:
            self.controller.press_home()
        time.sleep(2)
        return self._get_obs()

    def _get_obs(self):
        a11y_tree = None
        if self.require_a11y_tree:
            try:
                a11y_tree = self.controller.get_accessibility_tree()
            except Exception as e:
                logger.warning("Failed to fetch accessibility tree: %s", e)
        screenshot = None
        try:
            screenshot = self.controller.get_screenshot()
        except Exception as e:
            logger.warning("Failed to fetch screenshot: %s", e)
        return {
            "screenshot": screenshot,
            "accessibility_tree": a11y_tree,
            "terminal": None,
        }

    def step(self, action_json_dict, pause=2):
        self._step_no += 1
        self.is_environment_used = True

        action_type = action_json_dict["action_type"]
        if action_type == "WAIT":
            time.sleep(3)
        if self.action_space == "gen_data":
            self.controller.execute_gui_action(action_json_dict)
        time.sleep(pause)
        return self._get_obs()

    def close(self):
        try:
            if self._aw_env is not None:
                self._aw_env.close()
        except Exception:
            pass
        # Keep the emulator running by default so repeated runs are fast;
        # set GUI_REWALK_KILL_EMULATOR=1 to shut it down on close.
        if os.environ.get("GUI_REWALK_KILL_EMULATOR") == "1":
            self.provider.stop_emulator()

    @property
    def vm_platform(self):
        return "Android"

    @property
    def vm_screen_size(self):
        return self.controller.get_vm_screen_size()
