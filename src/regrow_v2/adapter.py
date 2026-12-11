import base64
import hashlib
import json
from io import BytesIO
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

import requests
from PIL import Image, ImageChops

from regrow.runtime.qwen_actions import desktop_commands, mobile_commands

from .prompts import ANDROID_ACTIONS, android_swipe_points
from .seed_env import validate_guest_rel_path

_POINTER_COMMANDS = {
    "left_click": "pyautogui.click({x}, {y})",
    "right_click": "pyautogui.click({x}, {y}, button='right')",
    "double_click": "pyautogui.doubleClick({x}, {y}, interval=0.1)",
    "mouse_move": "pyautogui.moveTo({x}, {y})",
    "left_click_drag": "pyautogui.dragTo({x}, {y}, duration=0.5)",
}


def local_patch_unchanged(path_a: str | Path, path_b: str | Path, *, bbox: list[int] | None = None,
                          coordinate: list[int] | None = None, threshold: float = 0.05) -> bool:
    if Path(path_a).resolve() == Path(path_b).resolve():
        return True
    if (isinstance(bbox, (tuple, list)) and len(bbox) == 4 and all(type(v) is int for v in bbox)
            and bbox[2] > bbox[0] and bbox[3] > bbox[1]):
        x1, y1, x2, y2 = bbox
    elif isinstance(coordinate, (tuple, list)) and len(coordinate) == 2 and all(type(v) is int for v in coordinate):
        x, y = coordinate
        x1, y1, x2, y2 = x - 60, y - 24, x + 60, y + 24
    else:
        return False
    try:
        with Image.open(path_a) as a, Image.open(path_b) as b:
            box = (max(0, x1), max(0, y1), min(a.width, b.width, x2), min(a.height, b.height, y2))
            if box[2] <= box[0] or box[3] <= box[1]:
                return False
            diff = ImageChops.difference(a.crop(box).convert("L"), b.crop(box).convert("L"))
    except OSError:
        return False
    changed = sum(diff.histogram()[16:])
    return changed / (diff.width * diff.height) < threshold


class DesktopAdapter:
    def __init__(self, controller_url: str, *, action_wait: float = 1.2, container: str | None = None,
                 failsafe: bool = True):
        self.controller_url = controller_url.rstrip("/")
        self.action_wait = action_wait
        self.container = container
        self.failsafe = failsafe
        self._pointer_size = None
        self._pointer_limits = None

    def read_guest_file(self, rel_path: str) -> bytes | None:
        validate_guest_rel_path(rel_path)
        program = """import base64, sys
from pathlib import Path
root = Path('/home/user').resolve()
path = (root / sys.argv[1]).resolve()
if root not in path.parents:
    raise ValueError("Guest path escapes home")
try:
    raw = path.read_bytes()
except FileNotFoundError:
    sys.exit(44)
print(base64.b64encode(raw).decode('ascii'))
"""
        response = requests.post(f"{self.controller_url}/execute", timeout=30,
                                 json={"command": ["python3", "-c", program, rel_path], "shell": False})
        response.raise_for_status()
        result = response.json()
        if result.get("returncode") == 44:
            return None
        if result.get("returncode") != 0:
            raise RuntimeError(result.get("error") or f"Could not read guest file {rel_path}")
        return base64.b64decode(result["output"].strip(), validate=True)

    def pointer_limits(self, frame: str) -> dict:
        with Image.open(frame) as image:
            size = image.size
        if self._pointer_size != size:
            probe = ("import json, pyautogui as p; "
                     "print(json.dumps([p.size(), p.FAILSAFE_POINTS if p.FAILSAFE else []]))")
            response = requests.post(f"{self.controller_url}/execute",
                                     json={"command": ["python", "-c", probe], "shell": False}, timeout=20)
            response.raise_for_status()
            body = response.json()
            if body.get("returncode") != 0:
                raise RuntimeError("Could not read desktop pointer limits")
            observed_size, points = json.loads(body["output"])
            if tuple(observed_size) != size:
                raise RuntimeError("Desktop screenshot and pointer dimensions differ")
            self._pointer_limits = {
                "prefixItems": [{"minimum": 0, "maximum": n - 1} for n in size],
                "description": "填写目标的屏幕像素坐标；向已聚焦的输入框键入文本时填 []。保留点用于桌面急停。",
            }
            if self.failsafe and points:
                self._pointer_limits["not"] = {"enum": points}
            self._pointer_size = size
        return self._pointer_limits

    def screenshot(self, path: Path) -> None:
        if self.container:
            from regrow.runtime.desktop_capture import display_capture
            Path(path).write_bytes(display_capture(self.container))
            return
        resp = requests.get(f"{self.controller_url}/screenshot", timeout=20)
        resp.raise_for_status()
        Path(path).write_bytes(resp.content)

    def focus_background_dialog(self) -> bool:
        """Bring a likely native file dialog to the foreground."""
        probe = r"""
import re
import subprocess
import time

def active_window():
    output = subprocess.check_output(
        ["xprop", "-root", "_NET_ACTIVE_WINDOW"], text=True, timeout=2)
    return int(re.search(r"0x[0-9a-f]+", output, re.I).group(), 16)

active = active_window()
listing = subprocess.check_output(["wmctrl", "-l"], text=True, timeout=2)
dialog_title = re.compile(r"\b(?:Open File|Open Folder|Save As|Select|Install from VSIX|Choose)\b", re.I)
dialogs = []
for line in listing.splitlines():
    fields = line.split(maxsplit=3)
    if len(fields) == 4 and dialog_title.search(fields[3]):
        dialogs.append(fields[0])
if dialogs and all(int(wid, 16) != active for wid in dialogs):
    wid = dialogs[-1]
    subprocess.run(["wmctrl", "-i", "-a", wid], check=True, timeout=2)
    time.sleep(0.2)
    print(active_window() == int(wid, 16))
"""
        try:
            resp = requests.post(
                f"{self.controller_url}/execute",
                json={"command": ["python", "-c", probe], "shell": False},
                timeout=10,
            )
            resp.raise_for_status()
            body = resp.json()
            return body.get("returncode") == 0 and body.get("output", "").strip() == "True"
        except Exception:
            return False

    def execute(self, action: dict) -> dict:
        kind = action["action"]
        if kind == "none":
            return {"exit_code": 0, "skipped": True}
        if kind == "wait":
            time.sleep(self.action_wait)
            return {"exit_code": 0}
        if kind in _POINTER_COMMANDS:
            x, y = action["coordinate"]
            code = _POINTER_COMMANDS[kind].format(x=int(x), y=int(y))
        elif kind in ("scroll", "hscroll"):
            pixels = action["pixels"]
            ticks = (1 if pixels > 0 else -1) * max(1, min(8, round(abs(pixels) / 100)))
            code = f"pyautogui.{kind}({ticks})"
            if len(action.get("coordinate", [])) == 2:
                x, y = action["coordinate"]
                code = f"pyautogui.moveTo({int(x)}, {int(y)}); " + code
        elif kind == "type":
            text = action["text"]
            if not text.isascii():
                return {"exit_code": 1, "error": "non_ascii_unsupported"}
            interval = 0.004 if len(text) > 80 else 0.03
            code = f"pyautogui.write({text!r}, interval={interval})"
            if len(action.get("coordinate", [])) == 2:
                x, y = action["coordinate"]
                code = f"pyautogui.click({int(x)}, {int(y)}); " + code
        elif kind == "key":
            keys = [key.strip().lower() for key in action["keys"] if key.strip()]
            if len(keys) == 1:
                code = f"pyautogui.press({keys[0]!r})"
            else:
                code = f"pyautogui.hotkey({', '.join(map(repr, keys))})"
        else:
            raise ValueError(f"Unsupported action: {kind!r}")

        point = action.get("coordinate") if kind in (*_POINTER_COMMANDS, "scroll", "hscroll", "type") else None
        return self._run_pyautogui(code, point)

    def execute_qwen(self, action: dict) -> dict:
        if action["action"] == "wait":
            time.sleep(action["time"])
            return {"exit_code": 0}
        commands = desktop_commands(action)
        if action["action"] == "type" and len(action["text"]) > 80:
            # Each line is a separate write call, including empty lines.
            commands = []
            for line in action["text"].split("\n"):
                command, = desktop_commands({**action, "text": line})
                commands.append(command.removesuffix(",interval=0.03)") + ",interval=0.004)")
            commands = ["; pyautogui.press('enter'); ".join(commands)]
        return self._run_pyautogui("; ".join(commands), action.get("coordinate"))

    def _run_pyautogui(self, code: str, point: list[int] | None) -> dict:
        if not self.failsafe:
            code = "pyautogui.FAILSAFE = False; " + code
        if point and len(point) == 2:
            x, y = map(int, point)
            # Recheck in the executing process in case the display changed since capture.
            guard = (f"if not pyautogui.onScreen({x}, {y}): raise ValueError('target outside desktop')\n")
            if self.failsafe:
                guard += (f"if pyautogui.FAILSAFE and ({x}, {y}) in pyautogui.FAILSAFE_POINTS: "
                          "raise ValueError('reserved desktop pointer target')\n")
            code = "\n" + guard + code
        resp = requests.post(
            f"{self.controller_url}/execute",
            json={"command": ["python", "-c", "import pyautogui, time; " + code], "shell": False},
            timeout=30 if len(code) <= 200 else min(120, 30 + len(code) // 20),
        )
        resp.raise_for_status()
        body = resp.json()
        time.sleep(self.action_wait)
        return {"exit_code": body.get("returncode", -1), "error": body.get("error", "")}


class AndroidAdapter:
    _APP_PACKAGES = {
        alias: package for package, aliases in (
            ("net.gsantner.markor", ("markor", "androidmarkor")),
            ("com.google.android.documentsui", ("files", "androidfiles")),
            ("com.android.settings", ("settings", "androidsettings")),
            ("com.google.android.deskclock", ("clock", "androidclock")),
            ("com.simplemobiletools.smsmessenger", ("simplesmsmessenger", "simplesms", "smsmessenger", "androidsimplesms")),
            ("com.google.android.apps.messaging", ("messages", "androidmessages")),
            ("com.simplemobiletools.gallery.pro", ("simplegallerypro", "gallery", "androidgallery")),
            ("com.simplemobiletools.calendar.pro", ("simplecalendarpro", "calendar", "androidcalendar")),
            ("com.simplemobiletools.draw.pro", ("simpledrawpro", "draw", "androiddraw")),
            ("com.arduia.expense", ("proexpense", "expense", "androidexpense")),
            ("com.flauschcode.broccoli", ("broccoli", "broccolirecipe", "androidbroccoli")),
            ("org.tasks", ("tasks", "tasks.org", "androidtasks")),
            ("net.cozic.joplin", ("joplin", "androidjoplin")),
            ("org.videolan.vlc", ("vlc", "androidvlc")),
            ("net.osmand", ("osmand", "androidosmand")),
            ("de.dennisguse.opentracks", ("opentracks", "androidopentracks")),
            ("code.name.monkey.retromusic", ("retromusic", "androidretromusic")),
            ("com.dimowner.audiorecorder", ("audiorecorder", "androidaudiorecorder")),
        ) for alias in aliases
    }
    _KEY_ALIASES = {
        "ESC": "BACK", "ESCAPE": "BACK", "RETURN": "ENTER", "BACKSPACE": "DEL", "DELETE": "DEL",
        "UP": "DPAD_UP", "DOWN": "DPAD_DOWN", "LEFT": "DPAD_LEFT", "RIGHT": "DPAD_RIGHT",
        "PAGEUP": "PAGE_UP", "PAGEDOWN": "PAGE_DOWN", "END": "MOVE_END",
        "CTRL": "CTRL_LEFT", "ALT": "ALT_LEFT", "SHIFT": "SHIFT_LEFT",
    }

    def __init__(self, serial: str, *, adb_bin: str = "adb", action_wait: float = 1.2):
        self._adb = [adb_bin, "-s", serial]
        self.action_wait = action_wait
        self._size: tuple[int, int] | None = None

    def read_guest_file(self, rel_path: str) -> bytes | None:
        path = "/sdcard/" + validate_guest_rel_path(rel_path)
        # /sdcard itself is a platform symlink. Refuse symlinks below that root.
        probe = (
            f"p={shlex.quote(path)}; while [ \"$p\" != /sdcard ]; do "
            '[ ! -L "$p" ] || exit 45; p=${p%/*}; done; '
            f"sha256sum {shlex.quote(path)}"
        )
        digest = subprocess.run([*self._adb, "shell", probe], capture_output=True, timeout=30)
        if digest.returncode == 1 and (digest.stderr + digest.stdout).rstrip().endswith(b"No such file or directory"):
            return None
        digest.check_returncode()
        raw = subprocess.run([*self._adb, "exec-out", f"cat {shlex.quote(path)}"],
                             capture_output=True, check=True, timeout=30).stdout
        if hashlib.sha256(raw).hexdigest().encode() != digest.stdout.split(maxsplit=1)[0]:
            raise RuntimeError(f"Android file read failed integrity check for {rel_path}")
        return raw

    def pointer_limits(self, frame: str) -> dict:
        with Image.open(frame) as observed:
            self._size = observed.size
        return {"prefixItems": [{"minimum": 0, "maximum": n - 1} for n in self._size]}

    def _read_screen(self) -> bytes:
        for attempt in range(3):
            proc = subprocess.run([*self._adb, "exec-out", "screencap", "-p"], capture_output=True)
            if proc.returncode:
                error = f"exit {proc.returncode}: {proc.stderr.decode(errors='replace').strip()}"
            elif not proc.stdout:
                error = "empty output"
            else:
                try:
                    stream = BytesIO(proc.stdout)
                    with Image.open(stream, formats=["PNG"]) as observed:
                        observed.load()
                        # Pillow can finish decoding pixels before the final PNG chunk arrives.
                        if not proc.stdout.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
                            raise ValueError("missing PNG end chunk")
                        size = observed.size
                    with Image.open(stream, formats=["PNG"]) as observed:
                        observed.verify()
                    self._size = size
                    return proc.stdout
                except (OSError, SyntaxError, ValueError) as exc:
                    error = str(exc)
            if attempt < 2:
                time.sleep(0.4)
        raise RuntimeError(f"ADB screencap failed after 3 attempts: {error}")

    def screenshot(self, path: Path) -> None:
        data = self._read_screen()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _foreground_packages(self) -> tuple[str | None, str | None]:
        # Extract only window owners; dump contents, activities and intent payloads are not recorded.
        query = ("dumpsys activity activities | grep -m 1 -E 'topResumedActivity=|mResumedActivity:'; "
                 "dumpsys window | grep -m 1 'mCurrentFocus='")
        try:
            result = subprocess.run([*self._adb, "shell", query], capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            return None, None
        resumed = focused = None
        for line in result.stdout.splitlines():
            match = re.search(r"\bu\d+\s+([a-zA-Z][\w.]*)/", line)
            if match:
                if "topResumedActivity=" in line or "mResumedActivity:" in line:
                    resumed = match[1]
                elif "mCurrentFocus=" in line:
                    focused = match[1]
        return resumed, focused

    def recovery_screenshot(self, path: Path) -> dict:
        before = self._foreground_packages()
        data = self._read_screen()
        after = self._foreground_packages()
        path.write_bytes(data)
        return {
            "frame": str(path.resolve()), "frame_sha256": hashlib.sha256(data).hexdigest(),
            "resumed_package": after[0] if after[0] == before[0] else None,
            "focused_package": after[1] if after[1] == before[1] else None,
        }

    def execute(self, action: dict) -> dict:
        kind = action["action"]
        if kind == "none":
            return {"exit_code": 0, "skipped": True}
        if kind == "wait":
            time.sleep(self.action_wait)
            return {"exit_code": 0}

        point = action.get("coordinate") or []
        commands = []
        if kind not in ANDROID_ACTIONS:
            return {"exit_code": 1, "error": f"unsupported_android_action: {kind}"}
        if kind == "open":
            return self._open_app(action["text"])
        if kind in ("left_click", "double_click", "right_click"):
            x, y = map(str, map(int, point))
            if kind == "right_click":
                commands = [["swipe", x, y, x, y, "600"]]
            else:
                commands = [["tap", x, y]] * (2 if kind == "double_click" else 1)
        elif kind in ("scroll", "hscroll"):
            try:
                if self._size is None:
                    self._read_screen()
                segment = android_swipe_points(action, self._size)
            except (OSError, RuntimeError, ValueError) as exc:
                return {"exit_code": 1, "error": str(exc)}
            commands = [["swipe", *map(str, segment), "300"]]
        elif kind == "type":
            value = action["text"]
            if not value.isascii():
                return {"exit_code": 1, "error": "non_ascii_unsupported"}
            if len(point) == 2:
                commands.append(["tap", *(str(int(v)) for v in point)])
            # Keep literal percent signs separate where Android would parse them as escapes.
            parts = re.split(r"(?<=%)(?=[%s ])", value)
            commands.extend(["text", shlex.quote(part.replace(" ", "%s"))] for part in parts)
        elif kind == "key":
            keys = [key.strip().upper().removeprefix("KEYCODE_") for key in action["keys"]]
            if not keys or any(not re.fullmatch(r"[A-Z0-9_]+", key) for key in keys):
                return {"exit_code": 1, "error": "invalid_android_key"}
            command = "keycombination" if len(keys) > 1 else "keyevent"
            commands = [[command, *(f"KEYCODE_{self._KEY_ALIASES.get(key, key)}" for key in keys)]]
        else:
            raise ValueError(f"Unsupported action: {kind!r}")

        return self._run_adb([["shell", "input", *command] for command in commands],
                             double_click=kind == "double_click")

    def execute_qwen(self, action: dict) -> dict:
        if action["action"] == "wait":
            time.sleep(action["time"])
            return {"exit_code": 0}
        if action["action"] == "open":
            return self._open_app(action["text"])
        return self._run_adb(mobile_commands(action))

    def _open_app(self, name: str) -> dict:
        text = name.strip()
        package = self._APP_PACKAGES.get(re.sub(r"[\s_-]+", "", text.casefold()))
        if not package and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", text):
            package = text
        if not package:
            return {"exit_code": 1, "error": f"unknown_android_app: {text}"}
        receipt = self._run_adb([["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"]])
        return {**receipt, "package": package}

    def _run_adb(self, commands: list[list[str]], *, double_click: bool = False) -> dict:
        for index, command in enumerate(commands):
            if index and double_click:
                time.sleep(0.1)
            proc = subprocess.run([*self._adb, *command], capture_output=True, text=True)
            if proc.returncode:
                break
        time.sleep(self.action_wait)
        return {"exit_code": proc.returncode, "error": proc.stderr.strip()}


class LunaAdapter:
    def __init__(self, *, reasoning_effort: str = "medium", max_output_tokens: int = 16384,
                 single_attempt: bool = False, transient_retries: int = 0):
        self.backend = (os.environ.get("REGROW_LLM_BACKEND") or "api").strip().casefold()
        if self.backend not in {"api", "codex"}:
            raise ValueError("REGROW_LLM_BACKEND must be 'api' or 'codex'")

        repo_root = str(Path(__file__).resolve().parents[2])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from gui_rewalk.src.core.explore.api_config import (
            load_explore_api_config,
            local_explore_api_config_path,
        )

        if self.backend == "codex":
            import yaml

            config_path = local_explore_api_config_path()
            try:
                config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            except FileNotFoundError:
                config = {}
            settings = config.get("explore_api") or {}
            self.model = os.environ.get("REGROW_CODEX_MODEL") or settings.get("model", "gpt-6-luna")
            self.timeout = settings.get("timeout_seconds") or 300
            fallback_bin = Path("/data/shenghonghui/.local/bin/codex")
            self.codex_bin = (os.environ.get("REGROW_CODEX_BIN") or shutil.which("codex")
                              or (str(fallback_bin) if fallback_bin.is_file() else "codex"))
        else:
            cfg = load_explore_api_config(local_explore_api_config_path())
            self.base_url = cfg.base_url.rstrip("/")
            self.api_key = cfg.api_key
            self.model = cfg.model
            self.timeout = cfg.timeout_seconds
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = max_output_tokens
        self.single_attempt = single_attempt
        self.transient_retries = transient_retries

    def __call__(self, request: dict) -> str:
        if self.backend == "codex":
            return self._call_codex(request)

        prompt_lines = [request["user_prompt"]]
        images = []
        for index, path in enumerate(request["screenshots"], start=1):
            with Image.open(path) as image:
                width, height = image.size
            prompt_lines.append(f"图{index}原图 {width}x{height} 像素")
            data = Path(path).read_bytes()
            mime = "image/jpeg" if data.startswith(b"\xff\xd8") else "image/png"
            encoded = base64.b64encode(data).decode("ascii")
            images.append({"type": "input_image", "image_url": f"data:{mime};base64,{encoded}"})

        content = [{"type": "input_text", "text": "\n".join(prompt_lines)}, *images]
        payload = {
            "model": self.model,
            "instructions": request["system_prompt"],
            "input": [{"role": "user", "content": content}],
            "reasoning": {"effort": self.reasoning_effort},
            "max_output_tokens": self.max_output_tokens,
            "text": {"format": {"type": "json_object"}},
            "store": False,
        }
        if self.single_attempt:
            attempts = 1 + max(0, self.transient_retries)
            retryable_errors = (requests.exceptions.SSLError, requests.exceptions.ProxyError,
                                requests.exceptions.ConnectionError, requests.exceptions.Timeout)
            max_backoff = 8
        else:
            attempts = 8
            retryable_errors = requests.RequestException
            max_backoff = 15
        for attempt in range(attempts):
            try:
                resp = requests.post(
                    f"{self.base_url}/responses",
                    headers={"Authorization": f"Bearer {self.api_key}", "Connection": "close"},
                    json=payload,
                    timeout=self.timeout,
                    allow_redirects=not self.single_attempt,
                )
                if self.single_attempt and 300 <= resp.status_code < 400:
                    raise requests.HTTPError("Unexpected model endpoint redirect", response=resp)
                resp.raise_for_status()
                break
            except retryable_errors:
                if attempt + 1 == attempts:
                    raise
                time.sleep(min(max_backoff, 2 * (attempt + 1)))
        body = resp.json()
        return body.get("output_text") or "".join(
            block["text"]
            for item in body.get("output") or []
            for block in item.get("content") or []
            if block.get("type") == "output_text"
        )

    def _call_codex(self, request: dict) -> str:
        prompt_lines = [request["user_prompt"]]
        image_args = []
        for index, path in enumerate(request["screenshots"], start=1):
            screenshot = Path(path).resolve()
            with Image.open(screenshot) as image:
                width, height = image.size
            prompt_lines.append(f"图{index}原图 {width}x{height} 像素")
            image_args.extend(["-i", str(screenshot)])

        instruction = (
            "Do NOT call any tools, do NOT inspect files, and do NOT run any shell commands. "
            "Answer directly from the prompt and attached screenshots. "
            "Return ONLY a single valid JSON object with no markdown fences and no extra prose."
        )
        prompt = "\n\n".join([request["system_prompt"], instruction, "\n".join(prompt_lines)])
        with tempfile.TemporaryDirectory(prefix="regrow_codex_") as temp_dir:
            empty_dir = Path(temp_dir) / "work"
            empty_dir.mkdir()
            out_file = Path(temp_dir) / "output.txt"
            command = [
                self.codex_bin, "exec", "-m", self.model, "-C", str(empty_dir),
                "--skip-git-repo-check", "-s", "read-only", "--ephemeral", "--ignore-rules",
                "-c", f'model_reasoning_effort="{self.reasoning_effort}"',
                *image_args, "-o", str(out_file), "-",
            ]
            for attempt in range(3):
                if attempt:
                    time.sleep(2 * attempt)
                    out_file.unlink(missing_ok=True)
                try:
                    proc = subprocess.run(command, input=prompt, capture_output=True,
                                          encoding="utf-8", timeout=self.timeout)
                except subprocess.TimeoutExpired:
                    failure = f"timed out after {self.timeout} seconds"
                    continue
                if proc.returncode:
                    failure = f"exited with status {proc.returncode}"
                    continue

                try:
                    raw = out_file.read_text(encoding="utf-8").strip()
                except FileNotFoundError:
                    raw = ""
                fenced = re.fullmatch(r"```(?:json)?\s*(.*?)```", raw, re.IGNORECASE | re.DOTALL)
                if fenced:
                    raw = fenced.group(1).strip()
                if raw:
                    return raw
                failure = "returned empty output"

        raise RuntimeError(f"Codex CLI failed after 3 attempts: {failure}")
