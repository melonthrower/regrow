"""Fresh per-application environment helpers for bounded coverage batches.

The helpers never reuse a running desktop container or emulator process. They
start disposable instances from the seeded image/AVD and return the exact
runtime endpoints to the caller. Call ``cleanup`` in a finally block.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


ANDROID_SDK = Path("/data/shenghonghui/android-sdk")
EMULATOR = ANDROID_SDK / "emulator/emulator"
ADB = ANDROID_SDK / "platform-tools/adb"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait(predicate, timeout: float, description: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(2)
    raise TimeoutError(description)


@dataclass
class FreshEnvironment:
    kind: str
    control_port: int
    grpc_port: Optional[int] = None
    container: str = ""
    process: Optional[subprocess.Popen] = None

    def config(self) -> Dict[str, object]:
        result = {"platform": "desktop" if self.kind == "desktop" else "android",
                  "port": self.control_port}
        if self.grpc_port is not None:
            result["grpc"] = self.grpc_port
        if self.container:
            result["container"] = self.container
        return result

    def cleanup(self) -> None:
        if self.kind == "desktop" and self.container:
            subprocess.run(["docker", "rm", "-f", self.container],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False)
        if self.kind == "android" and self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=15)


def start_fresh_desktop(*, name: str, qcow: str = "/tmp/System_seeded_v2.qcow2",
                        image: str = "happysixd/osworld-docker", timeout: float = 180) -> FreshEnvironment:
    """Start a new seeded desktop container with a new storage volume."""
    control, vnc, vlc, chrome = (_free_port() for _ in range(4))
    command = ["docker", "run", "-d", "--rm", "--name", name,
               "--mount", f"type=bind,src={qcow},dst=/System.qcow2,readonly",
               "--mount", "type=volume,dst=/storage",
               "-p", f"127.0.0.1:{control}:5000", "-p", f"127.0.0.1:{vnc}:8006",
               "-p", f"127.0.0.1:{vlc}:8080", "-p", f"127.0.0.1:{chrome}:9222", image]
    container = subprocess.check_output(command, text=True).strip()
    environment = FreshEnvironment("desktop", control, container=container)
    try:
        import requests
        _wait(lambda: requests.get(f"http://127.0.0.1:{control}/screenshot", timeout=5).status_code == 200,
              timeout, "fresh desktop controller did not become ready")
    except Exception:
        environment.cleanup()
        raise
    return environment


def start_fresh_android(*, avd: str = "guitraverse_mobile_seed", feature_vulkan: bool = True,
                        timeout: float = 180) -> FreshEnvironment:
    """Start a disposable read-only emulator process from the seeded AVD."""
    port = _free_port()
    while port % 2:
        port = _free_port()
    grpc = port + 3000
    command = [str(EMULATOR), "-avd", avd, "-read-only", "-no-snapshot-save",
               "-no-window", "-no-audio", "-no-boot-anim", "-gpu", "swiftshader_indirect",
               "-port", str(port), "-grpc", str(grpc)]
    if feature_vulkan:
        command.extend(["-feature", "-Vulkan"])
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    environment = FreshEnvironment("android", port, grpc_port=grpc, process=process)
    serial = f"emulator-{port}"
    try:
        _wait(lambda: subprocess.run([str(ADB), "-s", serial, "shell", "getprop", "sys.boot_completed"],
                                     capture_output=True, text=True, check=False,
                                     timeout=10).stdout.strip() == "1", timeout,
              f"fresh Android emulator {serial} did not boot")
        subprocess.run([str(ADB), "-s", serial, "shell", "settings", "put", "system", "pointer_location", "0"], check=False)
        subprocess.run([str(ADB), "-s", serial, "shell", "settings", "put", "system", "show_touches", "0"], check=False)
    except Exception:
        environment.cleanup()
        raise
    return environment


__all__ = ["FreshEnvironment", "start_fresh_android", "start_fresh_desktop"]
