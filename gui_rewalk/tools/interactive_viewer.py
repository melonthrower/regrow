#!/usr/bin/env python3
"""Interactive dual-pane viewer for exploration states.

Left:  screenshot with colored bounding boxes (scrollable, zoomable)
Right: element table with classification, semantics, visibility

Usage:
  python -m gui_rewalk.tools.interactive_viewer \
      --result_dir result_libre_calc_0412_v3 --app_name "LibreOffice calc"
"""
import argparse
import json
import os
import sys
import tkinter as tk
from tkinter import ttk
from collections import defaultdict
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageTk

# Reuse classification logic from visualize_explorer
from gui_rewalk.tools.visualize_explorer import (
    classify_elements,
    compute_bfs_depth,
    find_result_nodes_dir,
    load_elements_from_dir,
    load_screenshot_from_dir,
    load_transitions,
    load_vlm_skip_uids,
    get_font,
    COLOR_ACTIONABLE,
    COLOR_BLACKLISTED,
    COLOR_BBOX_OVERLAP,
    COLOR_DATA_SKIP,
    COLOR_VLM_SKIP,
)

# Category display info: (label, fg color hex, bg color hex)
CAT_STYLE = {
    "actionable":   ("Actionable",   "#00cc00", "#0a2a0a"),
    "blacklisted":  ("Blacklisted",  "#ee3333", "#2a0a0a"),
    "vlm_skipped":  ("VLM-skip",     "#3c78ff", "#0a0a2a"),
    "data_skipped": ("Data-skip",    "#999999", "#1a1a1a"),
    "bbox_overlap": ("Overlap",      "#00dddd", "#0a2a2a"),
}


class StateData:
    """Holds all data for one exploration state."""

    def __init__(self, state_id: str, alias: str, meta: dict,
                 nodes_dir: str, app_name: str):
        self.state_id = state_id
        self.alias = alias
        self.meta = meta
        self.elem_count = meta.get("elements_count", 0)
        self.is_new = meta.get("is_new_state", False)

        state_dir = os.path.join(nodes_dir, state_id)
        self.screenshot_bytes = load_screenshot_from_dir(state_dir)
        self.elements = load_elements_from_dir(state_dir)
        vlm_uids = load_vlm_skip_uids(state_dir)
        self.classified = classify_elements(self.elements, vlm_uids, app_name)

        # Build flat list: (index, element, category)
        self.flat_list: List[Tuple[int, Dict, str]] = []
        overlap_ids = {e.get("id") for e in self.classified.get("bbox_overlap", [])}
        idx = 0
        for cat in ("actionable", "vlm_skipped", "blacklisted", "data_skipped"):
            for elem in self.classified.get(cat, []):
                idx += 1
                # Mark overlap as secondary category
                eid = elem.get("id")
                overlap = eid in overlap_ids
                self.flat_list.append((idx, elem, cat, overlap))

    @property
    def valid(self):
        return self.screenshot_bytes is not None and len(self.elements) > 0


class InteractiveViewer:
    """Tkinter dual-pane viewer."""

    ZOOM_LEVELS = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0]

    def __init__(self, root: tk.Tk, states: List[StateData],
                 depth_map: Dict[str, int], transitions: Dict[str, List[Dict]],
                 edge_labels: Dict):
        self.root = root
        self.states = states
        self.depth_map = depth_map
        self.transitions = transitions
        self.edge_labels = edge_labels
        self.current_idx = 0
        self.zoom_idx = 2  # default 1.0x
        self.highlight_elem_id = None
        self._photo = None  # prevent GC

        # Filter state
        self.filters = {
            "actionable": tk.BooleanVar(value=True),
            "vlm_skipped": tk.BooleanVar(value=True),
            "blacklisted": tk.BooleanVar(value=True),
            "data_skipped": tk.BooleanVar(value=False),  # hidden by default
            "bbox_overlap": tk.BooleanVar(value=True),
        }

        self._build_ui()
        self._load_state(0)

    def _build_ui(self):
        self.root.title("Exploration State Viewer")
        self.root.geometry("1600x900")
        self.root.configure(bg="#1e1e1e")

        # ── Top bar: navigation + info ──
        top = tk.Frame(self.root, bg="#2d2d2d", height=40)
        top.pack(fill=tk.X, side=tk.TOP)
        top.pack_propagate(False)

        btn_style = {"bg": "#3c3c3c", "fg": "white", "relief": "flat",
                      "padx": 8, "pady": 2, "font": ("Consolas", 10)}

        self.btn_prev = tk.Button(top, text="< Prev", command=self._prev, **btn_style)
        self.btn_prev.pack(side=tk.LEFT, padx=4, pady=4)

        self.btn_next = tk.Button(top, text="Next >", command=self._next, **btn_style)
        self.btn_next.pack(side=tk.LEFT, padx=4, pady=4)

        # State selector dropdown
        self.state_var = tk.StringVar()
        self.state_combo = ttk.Combobox(top, textvariable=self.state_var,
                                         width=60, state="readonly",
                                         font=("Consolas", 10))
        combo_values = []
        for i, s in enumerate(self.states):
            d = self.depth_map.get(s.state_id, -1)
            d_str = f"D{d}" if d >= 0 else "UNREACH"
            combo_values.append(f"{d_str} | {s.alias} | {s.state_id[:12]} | {s.elem_count} elems")
        self.state_combo["values"] = combo_values
        self.state_combo.pack(side=tk.LEFT, padx=8, pady=4)
        self.state_combo.bind("<<ComboboxSelected>>", self._on_combo_select)

        # Zoom
        tk.Label(top, text="Zoom:", bg="#2d2d2d", fg="white",
                 font=("Consolas", 10)).pack(side=tk.LEFT, padx=(16, 2))
        self.btn_zoom_out = tk.Button(top, text="-", width=2,
                                       command=self._zoom_out, **btn_style)
        self.btn_zoom_out.pack(side=tk.LEFT, padx=2, pady=4)
        self.zoom_label = tk.Label(top, text="100%", bg="#2d2d2d", fg="#00cc00",
                                    font=("Consolas", 10, "bold"), width=5)
        self.zoom_label.pack(side=tk.LEFT)
        self.btn_zoom_in = tk.Button(top, text="+", width=2,
                                      command=self._zoom_in, **btn_style)
        self.btn_zoom_in.pack(side=tk.LEFT, padx=2, pady=4)

        # Info label
        self.info_label = tk.Label(top, text="", bg="#2d2d2d", fg="#cccccc",
                                    font=("Consolas", 9), anchor="e")
        self.info_label.pack(side=tk.RIGHT, padx=8, fill=tk.X, expand=True)

        # ── Main area: left image + right table ──
        main = tk.PanedWindow(self.root, orient=tk.HORIZONTAL,
                               bg="#1e1e1e", sashwidth=4, sashrelief=tk.FLAT)
        main.pack(fill=tk.BOTH, expand=True)

        # Left: canvas with scrollbars
        left_frame = tk.Frame(main, bg="#111111")
        self.canvas = tk.Canvas(left_frame, bg="#111111", highlightthickness=0)
        self.h_scroll = tk.Scrollbar(left_frame, orient=tk.HORIZONTAL,
                                      command=self.canvas.xview)
        self.v_scroll = tk.Scrollbar(left_frame, orient=tk.VERTICAL,
                                      command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=self.h_scroll.set,
                               yscrollcommand=self.v_scroll.set)
        self.h_scroll.pack(side=tk.BOTTOM, fill=tk.X)
        self.v_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Button-1>", self._on_canvas_click)
        self.canvas.bind("<MouseWheel>", self._on_mouse_wheel)
        main.add(left_frame, width=900)

        # Right: filter bar + treeview
        right_frame = tk.Frame(main, bg="#1e1e1e")

        # Filter bar
        filter_bar = tk.Frame(right_frame, bg="#2d2d2d", height=32)
        filter_bar.pack(fill=tk.X, side=tk.TOP)
        filter_bar.pack_propagate(False)
        tk.Label(filter_bar, text="Show:", bg="#2d2d2d", fg="white",
                 font=("Consolas", 9)).pack(side=tk.LEFT, padx=4)
        for cat, var in self.filters.items():
            label, fg, _ = CAT_STYLE[cat]
            cb = tk.Checkbutton(filter_bar, text=label, variable=var,
                                 bg="#2d2d2d", fg=fg, selectcolor="#1e1e1e",
                                 activebackground="#2d2d2d", activeforeground=fg,
                                 font=("Consolas", 9),
                                 command=self._refresh_table)
            cb.pack(side=tk.LEFT, padx=4)

        # Element count summary
        self.count_label = tk.Label(right_frame, text="", bg="#1e1e1e",
                                     fg="#888888", font=("Consolas", 9),
                                     anchor="w")
        self.count_label.pack(fill=tk.X, padx=4, pady=2)

        # Treeview
        tree_frame = tk.Frame(right_frame, bg="#1e1e1e")
        tree_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("idx", "cat", "tag", "name", "bbox", "overlap", "uid")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings",
                                  selectmode="browse")
        self.tree.heading("idx", text="#")
        self.tree.heading("cat", text="Classification")
        self.tree.heading("tag", text="Tag")
        self.tree.heading("name", text="Name / Text")
        self.tree.heading("bbox", text="BBox (x,y,w,h)")
        self.tree.heading("overlap", text="OVL")
        self.tree.heading("uid", text="UID")

        self.tree.column("idx", width=35, anchor="center")
        self.tree.column("cat", width=85, anchor="center")
        self.tree.column("tag", width=100)
        self.tree.column("name", width=200)
        self.tree.column("bbox", width=120)
        self.tree.column("overlap", width=35, anchor="center")
        self.tree.column("uid", width=80)

        tree_scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL,
                                     command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        # Detail panel at bottom
        self.detail_text = tk.Text(right_frame, height=6, bg="#1a1a1a",
                                    fg="#cccccc", font=("Consolas", 10),
                                    wrap=tk.WORD, state=tk.DISABLED,
                                    relief=tk.FLAT)
        self.detail_text.pack(fill=tk.X, padx=4, pady=4)

        main.add(right_frame, width=700)

        # Style treeview
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview",
                         background="#1e1e1e",
                         foreground="#cccccc",
                         fieldbackground="#1e1e1e",
                         rowheight=22,
                         font=("Consolas", 9))
        style.configure("Treeview.Heading",
                         background="#2d2d2d",
                         foreground="white",
                         font=("Consolas", 9, "bold"))
        style.map("Treeview", background=[("selected", "#264f78")])

        # Tag colors for treeview rows
        for cat, (_, fg, bg) in CAT_STYLE.items():
            self.tree.tag_configure(cat, foreground=fg, background=bg)

        # Key bindings
        self.root.bind("<Left>", lambda e: self._prev())
        self.root.bind("<Right>", lambda e: self._next())
        self.root.bind("<plus>", lambda e: self._zoom_in())
        self.root.bind("<minus>", lambda e: self._zoom_out())
        self.root.bind("<Escape>", lambda e: self._clear_highlight())

    def _load_state(self, idx: int):
        """Load and display state at given index."""
        if idx < 0 or idx >= len(self.states):
            return
        self.current_idx = idx
        self.highlight_elem_id = None
        state = self.states[idx]

        # Update combo
        self.state_combo.current(idx)

        # Update info
        d = self.depth_map.get(state.state_id, -1)
        d_str = f"D{d}" if d >= 0 else "UNREACH"
        new_mark = " [NEW]" if state.is_new else ""
        # Incoming edge label
        incoming = ""
        for (src, dst), labels in self.edge_labels.items():
            if dst == state.state_id and labels:
                incoming = f" via '{labels[0][:40]}'"
                break
        # Outgoing edges
        out = self.transitions.get(state.state_id, [])
        out_targets = len({t.get("dst", "") for t in out})
        self.info_label.config(
            text=f"{d_str} | {state.alias} | {state.state_id[:12]} | "
                 f"{state.elem_count} elems | {len(out)} edges -> {out_targets} states"
                 f"{incoming}{new_mark}")

        self._render_image(state)
        self._refresh_table()

    def _render_image(self, state: StateData, highlight_id=None):
        """Render screenshot with bounding boxes on canvas.

        Clean mode: thin 1px outlines only, no labels.
        When an element is selected (highlight_id), it gets a bright
        yellow border + a readable label with name/tag info.
        """
        if not state.screenshot_bytes:
            return

        zoom = self.ZOOM_LEVELS[self.zoom_idx]
        img = Image.open(BytesIO(state.screenshot_bytes)).convert("RGBA")

        # Semi-transparent overlay for data-skipped
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ov_draw = ImageDraw.Draw(overlay)
        for elem in state.classified.get("data_skipped", []):
            x, y = int(elem.get("screen_x", 0)), int(elem.get("screen_y", 0))
            w, h = int(elem.get("width", 0)), int(elem.get("height", 0))
            if w > 0 and h > 0:
                ov_draw.rectangle([x, y, x + w, y + h], fill=(80, 80, 80, 50))
        img = Image.alpha_composite(img, overlay)
        draw = ImageDraw.Draw(img)

        overlap_ids = {e.get("id") for e in state.classified.get("bbox_overlap", [])}

        cat_colors = {
            "blacklisted": COLOR_BLACKLISTED,
            "vlm_skipped": COLOR_VLM_SKIP,
            "actionable":  COLOR_ACTIONABLE,
        }

        # Thin 1px outlines only — no labels, no numbers
        for cat in ("blacklisted", "vlm_skipped", "actionable"):
            color = cat_colors[cat]
            for elem in state.classified.get(cat, []):
                x, y = int(elem.get("screen_x", 0)), int(elem.get("screen_y", 0))
                w, h = int(elem.get("width", 0)), int(elem.get("height", 0))
                if w <= 0 or h <= 0:
                    continue
                eid = elem.get("id")
                if eid == highlight_id:
                    continue  # drawn separately below
                draw.rectangle([x, y, x + w, y + h], outline=color, width=1)

        # Highlighted element: bright yellow + label
        if highlight_id:
            for item in state.flat_list:
                idx, elem, cat, ovl = item
                if elem.get("id") != highlight_id:
                    continue
                x = int(elem.get("screen_x", 0))
                y = int(elem.get("screen_y", 0))
                w = int(elem.get("width", 0))
                h = int(elem.get("height", 0))
                if w <= 0 or h <= 0:
                    break

                # Overlap cyan border
                if ovl:
                    for off in (5, 7):
                        draw.rectangle(
                            [x - off, y - off, x + w + off, y + h + off],
                            outline=COLOR_BBOX_OVERLAP, width=1)

                # Bright yellow border
                for off in range(0, 3):
                    draw.rectangle(
                        [x - off, y - off, x + w + off, y + h + off],
                        outline=(255, 255, 0), width=2)

                # Green crosshair at click target (center of a11y bbox)
                cx = x + w // 2
                cy = y + h // 2
                arm = max(12, min(w, h) // 3)
                draw.line([(cx - arm, cy), (cx + arm, cy)],
                          fill=(0, 255, 0), width=3)
                draw.line([(cx, cy - arm), (cx, cy + arm)],
                          fill=(0, 255, 0), width=3)
                # Center dot
                draw.ellipse([cx - 4, cy - 4, cx + 4, cy + 4],
                             fill=(0, 255, 0))
                # Coordinate label near crosshair
                click_label = f"CLICK ({cx},{cy})"
                cfont = get_font(12)
                cb = draw.textbbox((cx + 8, cy - 8), click_label, font=cfont)
                draw.rectangle(
                    [cb[0] - 2, cb[1] - 1, cb[2] + 2, cb[3] + 1],
                    fill=(0, 0, 0, 200))
                draw.text((cx + 8, cy - 8), click_label,
                          fill=(0, 255, 0), font=cfont)

                # Label with black pill background
                name = elem.get("name") or elem.get("text") or ""
                tag = elem.get("tag", "")
                cat_label = CAT_STYLE.get(cat, ("?",))[0]
                short = name[:30] if name else tag
                ovl_mark = " [OVL]" if ovl else ""
                label = f"#{idx} {cat_label}: {short}{ovl_mark}"
                font = get_font(14)
                text_y = max(0, y - 22)
                bbox = draw.textbbox((x, text_y), label, font=font)
                draw.rectangle(
                    [bbox[0] - 3, bbox[1] - 2, bbox[2] + 3, bbox[3] + 2],
                    fill=(0, 0, 0, 230))
                draw.text((x, text_y), label,
                          fill=(255, 255, 0), font=font)
                break

        # Resize
        if zoom != 1.0:
            new_size = (int(img.width * zoom), int(img.height * zoom))
            img = img.resize(new_size, Image.LANCZOS)

        self._photo = ImageTk.PhotoImage(img.convert("RGB"))
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor=tk.NW, image=self._photo)
        self.canvas.configure(scrollregion=(0, 0, img.width, img.height))

    def _refresh_table(self):
        """Refresh the element table based on current filters."""
        state = self.states[self.current_idx]
        self.tree.delete(*self.tree.get_children())

        overlap_ids = {e.get("id") for e in state.classified.get("bbox_overlap", [])}
        counts = defaultdict(int)
        shown = 0

        for idx, elem, cat, is_overlap in state.flat_list:
            counts[cat] += 1
            if is_overlap:
                counts["bbox_overlap"] += 1

            # Apply filters
            if not self.filters[cat].get():
                continue

            name = elem.get("name") or elem.get("text") or ""
            tag = elem.get("tag", "")
            x = int(elem.get("screen_x", 0))
            y = int(elem.get("screen_y", 0))
            w = int(elem.get("width", 0))
            h = int(elem.get("height", 0))
            uid = (elem.get("global_uid") or "")[:12]
            cat_label = CAT_STYLE[cat][0]
            ovl_mark = "!" if is_overlap else ""

            iid = str(elem.get("id", idx))
            self.tree.insert("", "end", iid=iid, values=(
                idx, cat_label, tag, name[:50],
                f"({x},{y},{w},{h})", ovl_mark, uid
            ), tags=(cat,))
            shown += 1

        # Update count label
        parts = []
        for cat in ("actionable", "vlm_skipped", "blacklisted", "data_skipped", "bbox_overlap"):
            c = counts.get(cat, 0)
            if c > 0:
                label, fg, _ = CAT_STYLE[cat]
                parts.append(f"{label}:{c}")
        self.count_label.config(
            text=f"Showing {shown}/{len(state.flat_list)} | " + " | ".join(parts))

    def _on_tree_select(self, event):
        """When user clicks a row in the table, highlight that element on the image."""
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        state = self.states[self.current_idx]

        # Find element by id
        for _, elem, cat, ovl in state.flat_list:
            if str(elem.get("id", "")) == iid:
                self.highlight_elem_id = elem.get("id")
                self._render_image(state, self.highlight_elem_id)
                self._show_detail(elem, cat, ovl)

                # Scroll canvas to show element
                zoom = self.ZOOM_LEVELS[self.zoom_idx]
                x = int(elem.get("screen_x", 0)) * zoom
                y = int(elem.get("screen_y", 0)) * zoom
                # Normalize to scrollregion
                sr = self.canvas.cget("scrollregion").split()
                if len(sr) == 4:
                    total_w = float(sr[2])
                    total_h = float(sr[3])
                    if total_w > 0 and total_h > 0:
                        self.canvas.xview_moveto(
                            max(0, (x - 200) / total_w))
                        self.canvas.yview_moveto(
                            max(0, (y - 200) / total_h))
                break

    def _on_canvas_click(self, event):
        """When user clicks on the image, find nearest element and select it in table."""
        state = self.states[self.current_idx]
        zoom = self.ZOOM_LEVELS[self.zoom_idx]

        # Convert canvas coords to image coords
        cx = self.canvas.canvasx(event.x) / zoom
        cy = self.canvas.canvasy(event.y) / zoom

        # Find element whose bbox contains the click
        best = None
        best_area = float("inf")
        for _, elem, cat, ovl in state.flat_list:
            if not self.filters[cat].get():
                continue
            x = int(elem.get("screen_x", 0))
            y = int(elem.get("screen_y", 0))
            w = int(elem.get("width", 0))
            h = int(elem.get("height", 0))
            if x <= cx <= x + w and y <= cy <= y + h:
                area = w * h
                if area < best_area:
                    best = elem
                    best_area = area

        if best:
            iid = str(best.get("id", ""))
            if self.tree.exists(iid):
                self.tree.selection_set(iid)
                self.tree.see(iid)
                # Trigger detail + highlight
                self._on_tree_select(None)

    def _show_detail(self, elem: Dict, cat: str, is_overlap: bool):
        """Show detailed element info in the bottom panel."""
        self.detail_text.config(state=tk.NORMAL)
        self.detail_text.delete("1.0", tk.END)

        name = elem.get("name") or ""
        text = elem.get("text") or ""
        tag = elem.get("tag", "")
        x, y = elem.get("screen_x", 0), elem.get("screen_y", 0)
        w, h = elem.get("width", 0), elem.get("height", 0)
        uid = elem.get("global_uid", "")
        cat_label = CAT_STYLE[cat][0]
        states_list = elem.get("states", [])

        cx, cy = x + w // 2, y + h // 2
        lines = [
            f"Tag: {tag}    Classification: {cat_label}"
            + ("    [BBOX OVERLAP]" if is_overlap else ""),
            f"Name: {name}",
            f"Text: {text}" if text and text != name else None,
            f"BBox: ({x}, {y}, {w}, {h})    Click target: ({cx}, {cy})",
            f"UID: {uid}",
            f"States: {', '.join(states_list)}" if states_list else None,
        ]
        self.detail_text.insert("1.0", "\n".join(l for l in lines if l is not None))
        self.detail_text.config(state=tk.DISABLED)

    def _on_combo_select(self, event):
        idx = self.state_combo.current()
        if idx >= 0:
            self._load_state(idx)

    def _prev(self):
        if self.current_idx > 0:
            self._load_state(self.current_idx - 1)

    def _next(self):
        if self.current_idx < len(self.states) - 1:
            self._load_state(self.current_idx + 1)

    def _zoom_in(self):
        if self.zoom_idx < len(self.ZOOM_LEVELS) - 1:
            self.zoom_idx += 1
            z = self.ZOOM_LEVELS[self.zoom_idx]
            self.zoom_label.config(text=f"{int(z*100)}%")
            self._render_image(self.states[self.current_idx], self.highlight_elem_id)

    def _zoom_out(self):
        if self.zoom_idx > 0:
            self.zoom_idx -= 1
            z = self.ZOOM_LEVELS[self.zoom_idx]
            self.zoom_label.config(text=f"{int(z*100)}%")
            self._render_image(self.states[self.current_idx], self.highlight_elem_id)

    def _on_mouse_wheel(self, event):
        """Scroll canvas vertically, or zoom with Ctrl."""
        if event.state & 0x4:  # Ctrl held
            if event.delta > 0:
                self._zoom_in()
            else:
                self._zoom_out()
        else:
            self.canvas.yview_scroll(-1 * (event.delta // 120), "units")

    def _clear_highlight(self):
        self.highlight_elem_id = None
        self.tree.selection_remove(*self.tree.selection())
        self._render_image(self.states[self.current_idx])


def main():
    parser = argparse.ArgumentParser(
        description="Interactive dual-pane exploration state viewer")
    parser.add_argument("--result_dir", required=True,
                        help="Path to result directory")
    parser.add_argument("--app_name", default="LibreOffice calc")
    parser.add_argument("--graph_json", help="Path to graph JSON")
    args = parser.parse_args()

    # Find data
    nodes_dir = find_result_nodes_dir(args.result_dir)
    if not nodes_dir:
        print(f"ERROR: Cannot find nodes directory in {args.result_dir}")
        sys.exit(1)
    print(f"Nodes: {nodes_dir}")

    node_index_path = os.path.join(nodes_dir, "node_index.json")
    with open(node_index_path, encoding="utf-8") as f:
        node_index = json.load(f)

    # Auto-discover graph
    graph_json = args.graph_json
    if not graph_json:
        import glob as g
        for pattern in [
            os.path.join(args.result_dir, "**", "graphs", "0_graph.json"),
        ]:
            matches = g.glob(pattern, recursive=True)
            if matches:
                graph_json = matches[0]
                break

    depth_map = {}
    edge_labels = {}
    if graph_json:
        root_id = None
        for sid, meta in node_index.items():
            if meta.get("node_alias") == "node_001":
                root_id = sid
                break
        if root_id:
            depth_map, edge_labels = compute_bfs_depth(graph_json, root_id)
        print(f"Graph: {graph_json} ({len(depth_map)} reachable)")

    transitions = load_transitions(nodes_dir)

    # Load all states sorted by depth
    def sort_key(item):
        sid, meta = item
        d = depth_map.get(sid, 999)
        return (d, meta.get("node_alias", ""))

    print("Loading states...")
    states = []
    for sid, meta in sorted(node_index.items(), key=sort_key):
        alias = meta.get("node_alias", sid[:8])
        sd = StateData(sid, alias, meta, nodes_dir, args.app_name)
        if sd.valid:
            states.append(sd)
        else:
            print(f"  skip {alias} (no screenshot/elements)")
    print(f"Loaded {len(states)} states")

    # Launch GUI
    root = tk.Tk()
    viewer = InteractiveViewer(root, states, depth_map, transitions, edge_labels)
    root.mainloop()


if __name__ == "__main__":
    main()
