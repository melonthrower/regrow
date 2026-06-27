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

"""Android-side app lifecycle operations for the traversal engine.

桌面端的 wmctrl / pkill / dconf / Activities-search 等操作在手机端的对应实现，
全部集中在这个模块，traversal.py 仅做一行委托：

    if _is_android(env):
        return mobile_ops.launch_app(env, app_name)

约定：``env`` 是 :class:`AndroidGUIGenEnv`，``env.controller`` 是
:class:`AndroidController`。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, Optional

from ...config.config import (
    ANDROID_CLEAR_DATA_APPS,
    get_android_activity,
    get_android_package,
)

logger = logging.getLogger("desktopenv.graph.mobile")

# 一次回溯里最多按几次 BACK（再多说明返回栈对不上，直接走 hard reset）
MAX_BACK_PRESSES = 5
BACK_SETTLE_S = 1.5


def is_android_env(env) -> bool:
    return getattr(env, "platform", "") == "android"


def is_android_app(app_name: str) -> bool:
    return bool(get_android_package(app_name))


# ── App lifecycle ──────────────────────────────────────────────────────────

def launch_app(env, app_name: str) -> None:
    """am start / monkey 拉起应用（对应桌面端 Activities 搜索启动）。"""
    package = get_android_package(app_name)
    if not package:
        logger.warning("launch_app: '%s' not in APP_PACKAGE_MAP", app_name)
        return
    activity = get_android_activity(app_name)
    ok = env.controller.launch_app_android(package, activity)
    if ok:
        logger.debug("Launched Android app: %s (%s)", app_name, package)
    time.sleep(2.0)


def kill_app(env, app_name_or_package: str) -> None:
    """am force-stop（对应桌面端 pkill -f）。"""
    package = get_android_package(app_name_or_package) or app_name_or_package
    env.controller.force_stop(package)
    logger.debug("Force-stopped Android app: %s", package)


def clear_app_cache(env, app_name: str) -> None:
    """回溯前清应用状态（对应桌面端 dconf reset）。

    只有 ANDROID_CLEAR_DATA_APPS 白名单内的应用才执行 ``pm clear``；
    国内 App 清数据会丢登录态，默认只 force-stop（已由调用方完成）。
    """
    if app_name not in ANDROID_CLEAR_DATA_APPS:
        logger.debug("clear_app_cache: '%s' not whitelisted; skip pm clear", app_name)
        return
    package = get_android_package(app_name)
    if package:
        env.controller.clear_app_data(package)
        logger.debug("Cleared app data: %s", package)


def close_all_windows(env) -> None:
    """对应桌面端关闭多余窗口：手机端没有自由窗口，关掉最近任务即可。

    保守实现：no-op。系统弹窗（权限请求等）由探索循环的 foreign-app
    检测处理，误按 BACK 反而可能改变目标应用状态。
    """
    return


# In-app sub-packages that belong to the same logical app and must NOT trigger
# a relaunch. The Settings in-app Search ("Search settings" bar) opens
# com.google.android.settings.intelligence — a different package but the same
# app flow. Without this, every search attempt is bounced back to Settings home,
# trapping the agent in a click-search→relaunch loop (→ impossible episodes).
_ANDROID_RELATED_PACKAGES = {
    "com.android.settings": {"com.google.android.settings.intelligence"},
}


def _is_in_app_activity(current: str, package: str) -> bool:
    if not current:
        return False
    if package in current:
        return True
    for rel in _ANDROID_RELATED_PACKAGES.get(package, ()):  # in-app sub-packages
        if rel in current:
            return True
    return False


def focus_app_window(env, app_name: str) -> bool:
    """对应桌面端 wmctrl -a：检查前台 activity，不对则重新拉起。
    放行同一应用的内嵌子包(如 Settings 的应用内搜索 settings.intelligence)，
    避免点搜索→被弹回主页的死循环。"""
    package = get_android_package(app_name)
    if not package:
        return False
    current = env.controller.current_activity()
    if _is_in_app_activity(current, package):
        return True
    logger.info(
        "Foreground activity '%s' is not '%s'; relaunching", current, package
    )
    activity = get_android_activity(app_name)
    env.controller.launch_app_android(package, activity)
    time.sleep(2.0)
    current = env.controller.current_activity()
    return _is_in_app_activity(current, package)


def maximize_app_window(env, app_name: str) -> None:
    """手机应用天然全屏；确保前台即可。"""
    focus_app_window(env, app_name)


def wait_for_app(env, app_name: str, timeout: float = 12.0) -> bool:
    """对应桌面端 wait_for_app：轮询【前台 activity】判断应用是否拉起。

    桌面端 ``wait_for_app`` 靠 a11y 树里 ``filter_nodes_for_app`` 是否非空判定
    “应用出现了”。但纯视觉遍历跑的模拟器 accessibilityforwarder 崩溃 → a11y 树
    恒空 → 该判据永远超时 → 每次 relaunch 都误报 “did not appear”，把整轮 wall
    clock 烧在假失败的 relaunch 超时上（root cause #3）。手机端改用前台包名判据：
    ``current_activity()`` 落在目标包（含同应用内嵌子包，如 Settings 的
    settings.intelligence）即视为已出现，与 a11y 完全无关。
    """
    package = get_android_package(app_name)
    if not package:
        return False
    start = time.time()
    while time.time() - start < timeout:
        try:
            current = env.controller.current_activity()
        except Exception:
            current = ""
        if _is_in_app_activity(current, package):
            return True
        time.sleep(1.0)
    return False


def run_vm_command(env, command, timeout: float = 10) -> str:
    """对应桌面端 /execute 通道：转成 adb shell。"""
    if isinstance(command, (list, tuple)):
        command = " ".join(str(c) for c in command)
    return env.controller.adb_shell(str(command), timeout=timeout)


# ── BACK-key backtracking tier ─────────────────────────────────────────────

def try_back_navigation(
    env,
    app_name: str,
    target_state: str,
    compute_state_id: Callable[[Dict[str, Any]], Optional[str]],
    visual_match: Callable[[str, str], bool],
) -> tuple[bool, Optional[Dict[str, Any]]]:
    """利用 Android 返回栈回溯：按 BACK 并核对状态，命中目标则免去
    hard-reset + 重放（手机端最大的遍历加速点）。

    Args:
        env: AndroidGUIGenEnv。
        app_name: 目标应用逻辑名。
        target_state: 目标状态 ID。
        compute_state_id: obs → state_id 的回调（由 traversal 传入，
            避免本模块反向依赖 traversal）。
        visual_match: (state_id, target_state) → bool 的模糊匹配回调。

    Returns:
        (success, obs)；失败时 obs 为最后一次观察（可能为 None）。
    """
    package = get_android_package(app_name)
    obs: Optional[Dict[str, Any]] = None

    for press in range(MAX_BACK_PRESSES):
        env.controller.press_back()
        time.sleep(BACK_SETTLE_S)

        current = env.controller.current_activity()
        if package and current and package not in current:
            # BACK 把应用退出了 → 返回栈走完，交给 hard reset
            logger.info(
                "BACK navigation left the app after %d presses (now '%s')",
                press + 1, current,
            )
            return False, None

        obs = env._get_obs()
        state_id = compute_state_id(obs)
        if not state_id:
            continue
        if state_id == target_state or visual_match(state_id, target_state):
            logger.info(
                "BACK navigation reached target %s after %d press(es)",
                target_state[:8], press + 1,
            )
            return True, obs

    logger.info(
        "BACK navigation did not reach %s within %d presses",
        target_state[:8], MAX_BACK_PRESSES,
    )
    return False, obs
