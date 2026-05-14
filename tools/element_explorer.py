"""
VM Element Explorer - Interactive GUI tool for visualizing actionable UI elements.

Connects to the VM, captures a screenshot + a11y tree, runs the project's
element-filtering pipeline (app_filter + exploration_memory), and draws
colour-coded bounding boxes on the screenshot.

Usage:
    python tools/element_explorer.py
    python tools/element_explorer.py --vm_ip 192.168.x.x --vm_port 5000
    python tools/element_explorer.py --no_vm   # offline: load image + a11y XML from files
"""

from __future__ import annotations

import sys
import os
import io
import json
import base64
import argparse
import threading
import xml.etree.ElementTree as ET
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Add project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from PIL import Image, ImageDraw, ImageFont, ImageTk

from gui_rewalk.src.core.graph.app_filter import (
    UIElement,
    filter_nodes_for_app,
    get_window_rect_from_a11y,
)
from gui_rewalk.src.core.graph.exploration_memory import (
    ExplorationMemory,
    compute_global_uid,
    is_system_ui_element,
)
from gui_rewalk.src.config.prompt import (
    STATE_UNSEEN_CANDIDATES_PROMPT,
    BROWSER_APPS,
)

# ---------------------------------------------------------------------------
# Colour scheme matching visualize_unvisited_elements.py
# ---------------------------------------------------------------------------
COLOR_ACTIONABLE = "#2ecc71"  # green
COLOR_INPUT      = "#3498db"  # blue  (input fields)
COLOR_ANCHOR     = "#9b59b6"  # purple (anchors / headings)
COLOR_BLACKLIST  = "#e74c3c"  # red
BOX_WIDTH = 2

# PIL colours (RGB tuples)
PIL_ACTIONABLE = (46, 204, 113)
PIL_INPUT      = (52, 152, 219)
PIL_ANCHOR     = (155, 89, 182)
PIL_BLACKLIST  = (231, 76, 60)

# VLM category colours
COLOR_NAV      = "#2ecc71"  # green  — navigation (will be explored)
COLOR_SHALLOW  = "#f39c12"  # orange — shallow (predictable, skip)
COLOR_DISPLAY  = "#95a5a6"  # gray   — display only
COLOR_DANGEROUS= "#e74c3c"  # red    — dangerous
COLOR_DISCOVERED="#00bcd4"  # cyan   — VLM-discovered (not in framework)

PIL_NAV       = (46, 204, 113)
PIL_SHALLOW   = (243, 156, 18)
PIL_DISPLAY   = (149, 165, 166)
PIL_DANGEROUS = (231, 76, 60)
PIL_DISCOVERED= (0, 188, 212)

# ---------------------------------------------------------------------------
# VM helpers (same pattern as state_comparator.py)
# ---------------------------------------------------------------------------

def boot_vm_and_get_controller(path_to_vm: str, provider_name: str = "vmware"):
    from gui_rewalk.env.osworld_reload import PythonController
    from OSWorld.desktop_env.providers import create_vm_manager_and_provider

    manager, provider = create_vm_manager_and_provider(provider_name, None, use_proxy=False)
    path_to_vm = os.path.abspath(os.path.expandvars(os.path.expanduser(path_to_vm)))
    provider.start_emulator(path_to_vm, False, "Ubuntu")

    vm_ip_ports = provider.get_ip_address(path_to_vm).split(":")
    vm_ip = vm_ip_ports[0]
    server_port = int(vm_ip_ports[1]) if len(vm_ip_ports) > 1 else 5000
    controller = PythonController(vm_ip=vm_ip, server_port=server_port)
    return controller, provider, path_to_vm


def connect_to_vm(vm_ip: str, vm_port: int):
    from gui_rewalk.env.osworld_reload import PythonController
    return PythonController(vm_ip=vm_ip, server_port=vm_port)


# ---------------------------------------------------------------------------
# a11y XML helpers
# ---------------------------------------------------------------------------

_SYSTEM_APPS = {
    "gsd-media-keys", "gsd-power", "gsd-color", "gsd-wacom",
    "gsd-xsettings", "gsd-keyboard", "gsd-sound", "gsd-screensaver-proxy",
    "gsd-sharing", "gsd-smartcard", "gsd-print-notifications",
    "gsd-a11y-settings", "gsd-datetime", "gsd-housekeeping",
    "gsd-rfkill", "ibus-ui-gtk3", "ibus-extension-gtk3",
    "xdg-desktop-portal-gtk", "xdg-desktop-portal-gnome",
    "gnome-shell", "gjs", "update-notifier",
}


def list_applications(a11y_xml: str) -> List[str]:
    """Return all <application name=...> names, user apps first."""
    if not a11y_xml:
        return []
    try:
        root = ET.fromstring(a11y_xml)
    except ET.ParseError:
        return []
    user_apps = []
    system_apps = []
    for node in root.iter():
        if node.tag == "application":
            name = (node.get("name") or "").strip()
            if name:
                if name.lower() in _SYSTEM_APPS:
                    system_apps.append(name)
                else:
                    user_apps.append(name)
    return user_apps + system_apps


def _elem_to_dict(e: UIElement) -> Dict[str, Any]:
    return {
        "id": e.id, "tag": e.tag, "name": e.name, "text": e.text,
        "role": e.role, "screen_x": e.screen_x, "screen_y": e.screen_y,
        "width": e.width, "height": e.height,
        "is_anchor": e.is_anchor, "is_input_field": e.is_input_field,
        "global_uid": e.global_uid,
    }


def analyse_elements(
    a11y_xml: str,
    app_name: str,
    platform: str = "ubuntu",
) -> Tuple[List[Dict], List[Dict], List[Dict], Optional[Tuple[int,int,int,int]]]:
    """Run the full filtering pipeline and return (actionable, input_fields, blacklisted, window_rect)."""
    elements = filter_nodes_for_app(a11y_xml, app_name, platform=platform)
    window_rect = get_window_rect_from_a11y(a11y_xml, app_name, platform=platform)

    # Compute global UIDs
    dicts: List[Dict[str, Any]] = []
    for elem in elements:
        uid = compute_global_uid(
            app_name=app_name, role=elem.role, name=elem.name, text=elem.text,
            screen_x=elem.screen_x, screen_y=elem.screen_y,
            width=elem.width, height=elem.height, window_rect=window_rect,
        )
        elem.global_uid = uid
        dicts.append(_elem_to_dict(elem))

    # Partition using ExplorationMemory (no visited UIDs — everything is fresh)
    memory = ExplorationMemory()
    actionable, _, blacklisted, _ = memory.filter_unvisited(dicts, window_rect)

    # Sub-partition actionable into normal / input / anchor
    normal, inputs, anchors = [], [], []
    for e in actionable:
        if e.get("is_input_field"):
            inputs.append(e)
        elif e.get("is_anchor"):
            anchors.append(e)
        else:
            normal.append(e)

    return normal, inputs, anchors, blacklisted, window_rect


def draw_annotated_image(
    base_image: Image.Image,
    normal: List[Dict],
    inputs: List[Dict],
    anchors: List[Dict],
    blacklisted: List[Dict],
) -> Image.Image:
    """Draw colour-coded bounding boxes on a copy of the image."""
    canvas = base_image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)

    try:
        font = ImageFont.truetype("arial.ttf", 13)
    except (OSError, IOError):
        font = ImageFont.load_default()

    groups = [
        (normal,      PIL_ACTIONABLE, "A"),
        (inputs,      PIL_INPUT,      "I"),
        (anchors,     PIL_ANCHOR,     "H"),
        (blacklisted, PIL_BLACKLIST,  "X"),
    ]

    for items, color, prefix in groups:
        for idx, elem in enumerate(items):
            x = int(elem["screen_x"])
            y = int(elem["screen_y"])
            w = int(elem["width"])
            h = int(elem["height"])
            draw.rectangle([x, y, x + w, y + h], outline=color, width=BOX_WIDTH)

            label_text = elem.get("name") or elem.get("text") or elem.get("tag", "")
            label = f"{prefix}{idx}: {label_text[:25]}"
            # Background for readability
            draw.rectangle([x, max(0, y - 15), x + len(label) * 7, max(0, y - 15) + 14],
                           fill=(0, 0, 0, 180))
            draw.text((x + 2, max(0, y - 15)), label, fill=color, font=font)

    # Legend
    legend_lines = [
        "Green(A) = Actionable",
        "Blue(I) = Input Field",
        "Purple(H) = Anchor/Heading",
        "Red(X) = Blacklisted",
    ]
    lx, ly = 10, 10
    draw.rectangle([lx, ly, lx + 240, ly + 70], fill=(0, 0, 0))
    for i, line in enumerate(legend_lines):
        color_map = [PIL_ACTIONABLE, PIL_INPUT, PIL_ANCHOR, PIL_BLACKLIST]
        draw.text((lx + 5, ly + 4 + i * 16), line, fill=color_map[i], font=font)

    return canvas


# ---------------------------------------------------------------------------
# VLM analysis (full pipeline)
# ---------------------------------------------------------------------------

class ArkLLM:
    """Lightweight LLM wrapper for VLM calls."""
    def __init__(self):
        from volcenginesdkarkruntime import Ark
        self.client = Ark(
            api_key=os.environ.get("API_KEY"),
            base_url=os.environ.get("API_BASE_URL"),
        )
        self.model = os.environ.get("ARK_MODEL", "doubao-seed-1-8-251228")

    def predict_mm(self, prompt, images=None):
        import base64
        import numpy as np
        from PIL import Image as PILImage
        from io import BytesIO as BIO

        content = [{"type": "text", "text": prompt}]
        if images:
            for img in images:
                if isinstance(img, np.ndarray):
                    pil_img = PILImage.fromarray(img)
                    buf = BIO()
                    pil_img.save(buf, format="JPEG", quality=90)
                    b64 = base64.b64encode(buf.getvalue()).decode()
                elif isinstance(img, bytes):
                    b64 = base64.b64encode(img).decode()
                else:
                    continue
                content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                })

        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": content}],
            max_tokens=4000, temperature=0.3,
            timeout=300,
        )
        text = resp.choices[0].message.content
        pt = resp.usage.prompt_tokens if resp.usage else 0
        ct = resp.usage.completion_tokens if resp.usage else 0
        return text, pt, ct, False


def _safe_parse_json(response: str) -> Optional[Dict]:
    """Parse JSON from LLM response, handling markdown fences."""
    import json
    text = response.strip()
    if "```json" in text:
        text = text.split("```json", 1)[1]
    if "```" in text:
        text = text.split("```", 1)[0]
    text = text.strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except (json.JSONDecodeError, ValueError):
        # Try to find JSON object
        start = text.find("{")
        end = text.rfind("}") + 1
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end])
            except (json.JSONDecodeError, ValueError):
                pass
    return None


def run_vlm_analysis(
    screenshot_bytes: bytes,
    a11y_xml: str,
    app_name: str,
    agent: ArkLLM,
) -> Tuple[List[Dict], str, List[str]]:
    """Run full VLM pipeline: filter → dedup → VLM classify.

    Returns (classified_elements, page_summary, possible_tasks).
    Each element dict has: name, tag, bbox, category, reason, score, source ('framework'/'discovered').
    """
    import json
    import numpy as np

    # Step 1: app_filter
    elements = filter_nodes_for_app(a11y_xml, app_name, platform="ubuntu")
    window_rect = get_window_rect_from_a11y(a11y_xml, app_name, platform="ubuntu")

    # Compute global UIDs
    dicts: List[Dict[str, Any]] = []
    for elem in elements:
        uid = compute_global_uid(
            app_name=app_name, role=elem.role, name=elem.name, text=elem.text,
            screen_x=elem.screen_x, screen_y=elem.screen_y,
            width=elem.width, height=elem.height, window_rect=window_rect,
        )
        elem.global_uid = uid
        dicts.append(_elem_to_dict(elem))

    # Step 2: ExplorationMemory filter (everything is unvisited)
    memory = ExplorationMemory()
    actionable, _, blacklisted, _ = memory.filter_unvisited(dicts, window_rect)

    # Step 3: Build framework unseen candidates (same format as traversal)
    framework_unseen = []
    for cand in actionable:
        framework_unseen.append({
            "id": cand.get("id", ""),
            "global_uid": cand.get("global_uid", ""),
            "name": cand.get("name") or cand.get("text") or cand.get("tag", ""),
            "tag": cand.get("tag", ""),
            "role": cand.get("role", ""),
            "is_input_field": bool(cand.get("is_input_field", False)),
            "bbox": {
                "x": cand.get("screen_x", 0),
                "y": cand.get("screen_y", 0),
                "w": cand.get("width", 0),
                "h": cand.get("height", 0),
            },
        })

    # Step 4: Call VLM
    img = Image.open(BytesIO(screenshot_bytes))
    img_array = np.array(img)

    prompt_text = STATE_UNSEEN_CANDIDATES_PROMPT.format(
        os_type="ubuntu",
        framework_unseen_json=json.dumps(framework_unseen, ensure_ascii=False, indent=2),
    )

    response, pt, ct, _ = agent.predict_mm(prompt_text, [img_array])
    parsed = _safe_parse_json(response)

    if not parsed:
        return [], "", []

    page_summary = parsed.get("page_summary", "")
    possible_tasks = parsed.get("possible_tasks", [])
    llm_candidates = parsed.get("llm_unseen_candidates", [])

    # Step 5: Map VLM results back to framework candidates
    fw_by_id = {c["id"]: c for c in framework_unseen}
    classified = []

    for lc in llm_candidates:
        elem_id = lc.get("element_id", "")
        elem_name = lc.get("element_name", "")
        category = (lc.get("category") or "navigation").lower()
        reason = lc.get("reason", "")
        score = lc.get("likely_new_page_score", 0.5)
        vlm_bbox = lc.get("bbox", {})

        # Try to match to framework candidate
        matched_fw = None
        if elem_id and elem_id in fw_by_id:
            matched_fw = fw_by_id[elem_id]
        else:
            # Try bbox matching
            best_iou = 0
            for fc in framework_unseen:
                fb = fc.get("bbox", {})
                iou = _bbox_iou_simple(vlm_bbox, fb)
                if iou > best_iou:
                    best_iou = iou
                    if iou >= 0.3:
                        matched_fw = fc

        entry = {
            "name": elem_name,
            "category": category,
            "reason": reason,
            "score": score,
            "action": lc.get("action", "CLICK"),
        }

        if matched_fw:
            entry["source"] = "framework"
            entry["tag"] = matched_fw.get("tag", "")
            bbox = matched_fw.get("bbox", {})
            entry["screen_x"] = bbox.get("x", 0)
            entry["screen_y"] = bbox.get("y", 0)
            entry["width"] = bbox.get("w", 0)
            entry["height"] = bbox.get("h", 0)
        else:
            entry["source"] = "discovered"
            entry["tag"] = ""
            entry["screen_x"] = vlm_bbox.get("x", 0)
            entry["screen_y"] = vlm_bbox.get("y", 0)
            entry["width"] = vlm_bbox.get("w", 0)
            entry["height"] = vlm_bbox.get("h", 0)

        classified.append(entry)

    return classified, page_summary, possible_tasks


def _bbox_iou_simple(a: Dict, b: Dict) -> float:
    ax, ay = int(a.get("x", 0)), int(a.get("y", 0))
    aw, ah = int(a.get("w", 0)), int(a.get("h", 0))
    bx, by = int(b.get("x", 0)), int(b.get("y", 0))
    bw, bh = int(b.get("w", 0)), int(b.get("h", 0))
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def draw_vlm_annotated_image(
    base_image: Image.Image,
    classified: List[Dict],
) -> Image.Image:
    """Draw VLM-classified bounding boxes: nav=green, shallow=orange, display=gray, dangerous=red."""
    canvas = base_image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)

    try:
        font = ImageFont.truetype("arial.ttf", 13)
    except (OSError, IOError):
        font = ImageFont.load_default()

    category_colors = {
        "navigation": PIL_NAV,
        "shallow": PIL_SHALLOW,
        "display": PIL_DISPLAY,
        "dangerous": PIL_DANGEROUS,
    }
    category_prefix = {
        "navigation": "NAV",
        "shallow": "SHW",
        "display": "DIS",
        "dangerous": "DNG",
    }

    for idx, elem in enumerate(classified):
        x = int(elem.get("screen_x", 0))
        y = int(elem.get("screen_y", 0))
        w = int(elem.get("width", 0))
        h = int(elem.get("height", 0))
        if w <= 0 or h <= 0:
            continue

        cat = elem.get("category", "navigation")
        color = category_colors.get(cat, PIL_NAV)
        prefix = category_prefix.get(cat, "???")
        is_disc = elem.get("source") == "discovered"

        if is_disc:
            color = PIL_DISCOVERED
            prefix = "NEW"

        draw.rectangle([x, y, x + w, y + h], outline=color, width=BOX_WIDTH)

        label_text = elem.get("name", "")[:30]
        label = f"{prefix}{idx}: {label_text}"
        draw.rectangle([x, max(0, y - 15), x + len(label) * 7, max(0, y - 15) + 14],
                       fill=(0, 0, 0, 180))
        draw.text((x + 2, max(0, y - 15)), label, fill=color, font=font)

    # Legend
    legend_lines = [
        ("Green(NAV) = Navigation (explore)", PIL_NAV),
        ("Orange(SHW) = Shallow (skip)", PIL_SHALLOW),
        ("Gray(DIS) = Display only", PIL_DISPLAY),
        ("Red(DNG) = Dangerous", PIL_DANGEROUS),
        ("Cyan(NEW) = VLM Discovered", PIL_DISCOVERED),
    ]
    lx, ly = 10, 10
    draw.rectangle([lx, ly, lx + 280, ly + 86], fill=(0, 0, 0))
    for i, (line, color) in enumerate(legend_lines):
        draw.text((lx + 5, ly + 4 + i * 16), line, fill=color, font=font)

    return canvas


# ---------------------------------------------------------------------------
# Main GUI
# ---------------------------------------------------------------------------

class ElementExplorerApp:
    THUMB_W = 960
    THUMB_H = 540

    def __init__(self, root: tk.Tk, controller, provider=None, path_to_vm=None):
        self.root = root
        self.controller = controller
        self.provider = provider
        self.path_to_vm = path_to_vm

        self.root.title("VM Element Explorer")
        self.root.configure(bg="#2c3e50")

        # State
        self.screenshot_bytes: Optional[bytes] = None
        self.a11y_xml: Optional[str] = None
        self.annotated_image: Optional[Image.Image] = None
        self.photo_ref = None
        self.current_elements: Dict[str, List[Dict]] = {}

        # VLM agent (lazy init)
        self._vlm_agent: Optional[ArkLLM] = None

        self._build_ui()

    def _build_ui(self):
        # ── Top bar ──
        top = tk.Frame(self.root, bg="#34495e", pady=8)
        top.pack(fill=tk.X)
        tk.Label(top, text="VM Element Explorer", font=("Segoe UI", 16, "bold"),
                 fg="white", bg="#34495e").pack()

        # ── Control bar ──
        ctrl = tk.Frame(self.root, bg="#2c3e50", pady=5)
        ctrl.pack(fill=tk.X, padx=10)

        # App name selector
        tk.Label(ctrl, text="App:", font=("Segoe UI", 11), fg="white",
                 bg="#2c3e50").pack(side=tk.LEFT, padx=(0, 5))
        self.app_var = tk.StringVar(value="(auto-detect)")
        self.app_combo = ttk.Combobox(ctrl, textvariable=self.app_var, width=25,
                                       font=("Segoe UI", 10))
        self.app_combo.pack(side=tk.LEFT, padx=(0, 15))

        # Capture button
        self.capture_btn = tk.Button(
            ctrl, text="Capture & Analyse",
            font=("Segoe UI", 11, "bold"), bg="#27ae60", fg="white",
            activebackground="#2ecc71", padx=15, pady=4,
            command=self._on_capture,
        )
        self.capture_btn.pack(side=tk.LEFT, padx=5)

        # Refresh apps button
        self.refresh_btn = tk.Button(
            ctrl, text="Refresh App List",
            font=("Segoe UI", 10), bg="#2980b9", fg="white",
            command=self._on_refresh_apps,
        )
        self.refresh_btn.pack(side=tk.LEFT, padx=5)

        # Save annotated image
        self.save_btn = tk.Button(
            ctrl, text="Save Image",
            font=("Segoe UI", 10), bg="#7f8c8d", fg="white",
            command=self._on_save, state=tk.DISABLED,
        )
        self.save_btn.pack(side=tk.LEFT, padx=5)

        # Full VLM Analysis button
        self.vlm_btn = tk.Button(
            ctrl, text="Full Analysis (VLM)",
            font=("Segoe UI", 11, "bold"), bg="#8e44ad", fg="white",
            activebackground="#9b59b6", padx=15, pady=4,
            command=self._on_vlm_analyse,
        )
        self.vlm_btn.pack(side=tk.LEFT, padx=5)

        # Load offline files
        self.load_btn = tk.Button(
            ctrl, text="Load Files (Offline)",
            font=("Segoe UI", 10), bg="#7f8c8d", fg="white",
            command=self._on_load_offline,
        )
        self.load_btn.pack(side=tk.LEFT, padx=5)

        # ── Main content: image + element list ──
        main = tk.PanedWindow(self.root, orient=tk.HORIZONTAL, bg="#2c3e50",
                              sashwidth=6, sashrelief=tk.RAISED)
        main.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        # Left: image canvas
        img_frame = tk.Frame(main, bg="#1a252f")
        self.canvas = tk.Canvas(img_frame, bg="#1a252f", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        main.add(img_frame, width=980)

        # Right: element tree view
        list_frame = tk.Frame(main, bg="#34495e")
        main.add(list_frame, width=420)

        tk.Label(list_frame, text="Detected Elements", font=("Segoe UI", 12, "bold"),
                 fg="white", bg="#34495e").pack(pady=(5, 0))

        cols = ("idx", "type", "tag", "name", "pos")
        self.tree = ttk.Treeview(list_frame, columns=cols, show="headings", height=25)
        self.tree.heading("idx", text="#")
        self.tree.heading("type", text="Type")
        self.tree.heading("tag", text="Tag")
        self.tree.heading("name", text="Name/Text")
        self.tree.heading("pos", text="Position")
        self.tree.column("idx", width=35, anchor=tk.CENTER)
        self.tree.column("type", width=55, anchor=tk.CENTER)
        self.tree.column("tag", width=80)
        self.tree.column("name", width=140)
        self.tree.column("pos", width=100)

        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        # ── Bottom status bar ──
        bottom = tk.Frame(self.root, bg="#34495e", pady=6)
        bottom.pack(fill=tk.X)
        self.status_var = tk.StringVar(value="Ready. Click 'Capture & Analyse' to scan the VM screen.")
        self.status_label = tk.Label(bottom, textvariable=self.status_var,
                                      font=("Segoe UI", 11), fg="#ecf0f1", bg="#34495e")
        self.status_label.pack()

    # ── Actions ──

    def _on_capture(self):
        if not self.controller:
            messagebox.showwarning("No VM", "No VM connection. Use 'Load Files' for offline mode.")
            return

        self.status_var.set("Capturing screenshot and a11y tree...")
        self.capture_btn.config(state=tk.DISABLED)
        self.root.update_idletasks()

        def do_capture():
            try:
                raw = self.controller.get_screenshot()
                a11y = self.controller.get_accessibility_tree()
                if raw is None:
                    self.root.after(0, lambda: messagebox.showerror("Error", "Failed to get screenshot."))
                    return
                if a11y is None:
                    self.root.after(0, lambda: messagebox.showerror("Error", "Failed to get a11y tree."))
                    return

                self.screenshot_bytes = raw
                self.a11y_xml = a11y

                # Update app list
                apps = list_applications(a11y)
                self.root.after(0, lambda: self._update_app_list(apps))

                # Determine app name
                app_name = self.app_var.get()
                if app_name == "(auto-detect)" or not app_name:
                    app_name = apps[0] if apps else "Unknown"
                    self.root.after(0, lambda: self.app_var.set(app_name))

                self._run_analysis(raw, a11y, app_name)
            except Exception as e:
                self.root.after(0, lambda: messagebox.showerror("Error", str(e)))
            finally:
                self.root.after(0, lambda: self.capture_btn.config(state=tk.NORMAL))

        threading.Thread(target=do_capture, daemon=True).start()

    def _on_refresh_apps(self):
        """Re-fetch a11y tree just to refresh the app list dropdown."""
        if not self.controller:
            return
        self.status_var.set("Fetching a11y tree...")

        def do_refresh():
            try:
                a11y = self.controller.get_accessibility_tree()
                if a11y:
                    self.a11y_xml = a11y
                    apps = list_applications(a11y)
                    self.root.after(0, lambda: self._update_app_list(apps))
                    self.root.after(0, lambda: self.status_var.set(f"Found {len(apps)} app(s): {', '.join(apps)}"))
            except Exception as e:
                self.root.after(0, lambda: self.status_var.set(f"Error: {e}"))

        threading.Thread(target=do_refresh, daemon=True).start()

    def _on_load_offline(self):
        """Load screenshot image + a11y XML from local files."""
        img_path = filedialog.askopenfilename(
            title="Select screenshot image",
            filetypes=[("Image files", "*.png *.jpg *.jpeg *.bmp")],
        )
        if not img_path:
            return

        xml_path = filedialog.askopenfilename(
            title="Select a11y XML file",
            filetypes=[("XML files", "*.xml *.txt"), ("All files", "*.*")],
        )
        if not xml_path:
            return

        with open(img_path, "rb") as f:
            self.screenshot_bytes = f.read()
        with open(xml_path, "r", encoding="utf-8") as f:
            self.a11y_xml = f.read()

        apps = list_applications(self.a11y_xml)
        self._update_app_list(apps)

        app_name = self.app_var.get()
        if app_name == "(auto-detect)" or not app_name:
            app_name = apps[0] if apps else "Unknown"
            self.app_var.set(app_name)

        self._run_analysis(self.screenshot_bytes, self.a11y_xml, app_name)

    def _on_save(self):
        if self.annotated_image is None:
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            filetypes=[("PNG", "*.png")],
            initialfile=f"elements_{datetime.now().strftime('%H%M%S')}.png",
        )
        if path:
            self.annotated_image.save(path)
            self.status_var.set(f"Saved to {path}")

    # ── VLM full analysis ──

    def _on_vlm_analyse(self):
        """Capture + run full VLM classification pipeline."""
        if not self.controller:
            messagebox.showwarning("No VM", "No VM connection.")
            return

        self.status_var.set("Capturing + running VLM analysis (may take 30-60s)...")
        self.vlm_btn.config(state=tk.DISABLED)
        self.capture_btn.config(state=tk.DISABLED)
        self.root.update_idletasks()

        def do_vlm():
            try:
                # Capture
                raw = self.controller.get_screenshot()
                a11y = self.controller.get_accessibility_tree()
                if raw is None or a11y is None:
                    self.root.after(0, lambda: messagebox.showerror(
                        "Error", "Failed to get screenshot or a11y tree."))
                    return

                self.screenshot_bytes = raw
                self.a11y_xml = a11y

                apps = list_applications(a11y)
                self.root.after(0, lambda: self._update_app_list(apps))

                app_name = self.app_var.get()
                if app_name == "(auto-detect)" or not app_name:
                    app_name = apps[0] if apps else "Unknown"
                    self.root.after(0, lambda: self.app_var.set(app_name))

                # Lazy init VLM agent
                if self._vlm_agent is None:
                    self.root.after(0, lambda: self.status_var.set(
                        "Initializing VLM agent..."))
                    self._vlm_agent = ArkLLM()

                self.root.after(0, lambda: self.status_var.set(
                    f"Calling VLM for {app_name}... (this takes 30-60s)"))

                classified, page_summary, possible_tasks = run_vlm_analysis(
                    raw, a11y, app_name, self._vlm_agent,
                )

                base_img = Image.open(io.BytesIO(raw))
                annotated = draw_vlm_annotated_image(base_img, classified)
                self.annotated_image = annotated

                # Count by category
                cats = {}
                for e in classified:
                    c = e.get("category", "?")
                    if e.get("source") == "discovered":
                        c = "discovered"
                    cats[c] = cats.get(c, 0) + 1

                cat_str = "  |  ".join(f"{k}: {v}" for k, v in sorted(cats.items()))
                status = f"VLM Done | {cat_str} | Total: {len(classified)}"
                if page_summary:
                    status += f"\nPage: {page_summary[:80]}"

                self.root.after(0, lambda: self._display_result(annotated, status))
                self.root.after(0, lambda: self._populate_vlm_tree(
                    classified, page_summary, possible_tasks))
                self.root.after(0, lambda: self.save_btn.config(state=tk.NORMAL))
            except Exception as e:
                import traceback
                traceback.print_exc()
                self.root.after(0, lambda: self.status_var.set(f"VLM error: {e}"))
                self.root.after(0, lambda: messagebox.showerror("VLM Error", str(e)))
            finally:
                self.root.after(0, lambda: self.vlm_btn.config(state=tk.NORMAL))
                self.root.after(0, lambda: self.capture_btn.config(state=tk.NORMAL))

        threading.Thread(target=do_vlm, daemon=True).start()

    def _populate_vlm_tree(self, classified, page_summary, possible_tasks):
        for item in self.tree.get_children():
            self.tree.delete(item)

        cat_tags = {
            "navigation": "nav",
            "shallow": "shw",
            "display": "dis",
            "dangerous": "dng",
        }
        cat_colors = {
            "nav": COLOR_NAV,
            "shw": COLOR_SHALLOW,
            "dis": COLOR_DISPLAY,
            "dng": COLOR_DANGEROUS,
            "new": COLOR_DISCOVERED,
        }

        for idx, elem in enumerate(classified):
            cat = elem.get("category", "?")
            source = elem.get("source", "framework")
            tag_key = "new" if source == "discovered" else cat_tags.get(cat, "nav")
            name = elem.get("name", "")[:30]
            reason = elem.get("reason", "")[:40]
            pos = f"({elem.get('screen_x', 0)},{elem.get('screen_y', 0)})"
            score = elem.get("score", "")
            score_str = f"{score:.1f}" if isinstance(score, (int, float)) else ""
            display_cat = "NEW" if source == "discovered" else cat.upper()

            self.tree.insert("", tk.END,
                             values=(idx, display_cat, name, reason, pos),
                             tags=(tag_key,))

        for tag_key, color in cat_colors.items():
            self.tree.tag_configure(tag_key, foreground=color)

        # Update tree columns for VLM mode
        self.tree["columns"] = ("idx", "cat", "name", "reason", "pos")
        self.tree.heading("idx", text="#")
        self.tree.heading("cat", text="Category")
        self.tree.heading("name", text="Name")
        self.tree.heading("reason", text="Reason")
        self.tree.heading("pos", text="Position")
        self.tree.column("idx", width=35, anchor=tk.CENTER)
        self.tree.column("cat", width=55, anchor=tk.CENTER)
        self.tree.column("name", width=160)
        self.tree.column("reason", width=200)
        self.tree.column("pos", width=80)

    # ── Analysis pipeline ──

    def _run_analysis(self, raw_bytes: bytes, a11y_xml: str, app_name: str):
        def do_analysis():
            try:
                base_img = Image.open(io.BytesIO(raw_bytes))
                normal, inputs, anchors, blacklisted, window_rect = analyse_elements(
                    a11y_xml, app_name,
                )

                annotated = draw_annotated_image(base_img, normal, inputs, anchors, blacklisted)
                self.annotated_image = annotated
                self.current_elements = {
                    "actionable": normal,
                    "input": inputs,
                    "anchor": anchors,
                    "blacklisted": blacklisted,
                }

                total = len(normal) + len(inputs) + len(anchors)
                status = (
                    f"App: {app_name}  |  "
                    f"Actionable: {len(normal)}  |  Input Fields: {len(inputs)}  |  "
                    f"Anchors: {len(anchors)}  |  Blacklisted: {len(blacklisted)}  |  "
                    f"Total Interactive: {total}"
                )

                self.root.after(0, lambda: self._display_result(annotated, status))
                self.root.after(0, lambda: self._populate_tree(normal, inputs, anchors, blacklisted))
                self.root.after(0, lambda: self.save_btn.config(state=tk.NORMAL))
            except Exception as e:
                self.root.after(0, lambda: self.status_var.set(f"Analysis error: {e}"))

        threading.Thread(target=do_analysis, daemon=True).start()

    def _display_result(self, img: Image.Image, status: str):
        cw = self.canvas.winfo_width() or self.THUMB_W
        ch = self.canvas.winfo_height() or self.THUMB_H
        display = img.copy()
        display.thumbnail((cw, ch), Image.LANCZOS)

        photo = ImageTk.PhotoImage(display)
        self.photo_ref = photo
        self.canvas.delete("all")
        self.canvas.create_image(cw // 2, ch // 2, image=photo, anchor=tk.CENTER)
        self.status_var.set(status)

    def _populate_tree(self, normal, inputs, anchors, blacklisted):
        for item in self.tree.get_children():
            self.tree.delete(item)

        type_map = [
            (normal, "A"),
            (inputs, "I"),
            (anchors, "H"),
            (blacklisted, "X"),
        ]
        global_idx = 0
        for items, prefix in type_map:
            for i, elem in enumerate(items):
                name_text = elem.get("name") or elem.get("text") or ""
                pos = f"({elem['screen_x']},{elem['screen_y']}) {elem['width']}x{elem['height']}"
                tag_str = "act" if prefix == "A" else "inp" if prefix == "I" else "anc" if prefix == "H" else "blk"
                self.tree.insert("", tk.END,
                                 values=(f"{prefix}{i}", prefix, elem["tag"], name_text[:30], pos),
                                 tags=(tag_str,))
                global_idx += 1

        # Color rows
        self.tree.tag_configure("act", foreground=COLOR_ACTIONABLE)
        self.tree.tag_configure("inp", foreground=COLOR_INPUT)
        self.tree.tag_configure("anc", foreground=COLOR_ANCHOR)
        self.tree.tag_configure("blk", foreground=COLOR_BLACKLIST)

    def _update_app_list(self, apps: List[str]):
        self.app_combo["values"] = ["(auto-detect)"] + apps

    def on_close(self):
        self.root.destroy()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(description="VM Element Explorer GUI")
    parser.add_argument(
        "--path_to_vm", type=str,
        default=r"C:\Users\Admin\Desktop\GUI agent\GUI-ReWalk\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx",
    )
    parser.add_argument("--vm_provider", type=str, default="vmware")
    parser.add_argument("--vm_ip", type=str, default=None,
                        help="Connect directly to a running VM (skip boot)")
    parser.add_argument("--vm_port", type=int, default=5000)
    parser.add_argument("--no_vm", action="store_true",
                        help="Offline mode: load local files only")
    return parser.parse_args()


def main():
    args = parse_args()

    controller = None
    provider = None
    path_to_vm = None

    if args.no_vm:
        print("[INFO] Offline mode - use 'Load Files' to open local image + a11y XML.")
    elif args.vm_ip:
        print(f"[INFO] Connecting to running VM at {args.vm_ip}:{args.vm_port}...")
        controller = connect_to_vm(args.vm_ip, args.vm_port)
        print("[INFO] Connected.")
    else:
        print(f"[INFO] Booting VM from {args.path_to_vm} ...")
        controller, provider, path_to_vm = boot_vm_and_get_controller(
            args.path_to_vm, args.vm_provider
        )
        print("[INFO] VM is running.")

    root = tk.Tk()
    root.geometry("1500x800")
    app = ElementExplorerApp(root, controller, provider, path_to_vm)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
