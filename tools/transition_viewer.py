#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import tkinter as tk
from tkinter import ttk, messagebox

from PIL import Image, ImageDraw, ImageTk


@dataclass
class Transition:
    src: str
    dst: str
    element_id: str
    element_label: str
    action: Any
    action_index: int


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _load_transitions(path: Path) -> List[Transition]:
    rows: List[Transition] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rows.append(
                Transition(
                    src=str(obj.get("src", "")),
                    dst=str(obj.get("dst", "")),
                    element_id=str(obj.get("element_id", "")),
                    element_label=str(obj.get("element_label", "")),
                    action=obj.get("action", {}),
                    action_index=int(obj.get("action_index", 0)),
                )
            )
    return rows


def _contains_type_action(action: Any) -> bool:
    if isinstance(action, dict):
        return str(action.get("action_type", "")).upper() == "TYPE"
    if isinstance(action, list):
        for item in action:
            if isinstance(item, dict) and str(item.get("action_type", "")).upper() == "TYPE":
                return True
    return False


def _find_click_point(action: Any) -> Optional[Tuple[int, int]]:
    def _extract(a: Dict[str, Any]) -> Optional[Tuple[int, int]]:
        params = a.get("parameters", {}) if isinstance(a, dict) else {}
        if not isinstance(params, dict):
            return None
        x = params.get("x")
        y = params.get("y")
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            return int(x), int(y)
        return None

    if isinstance(action, dict):
        if str(action.get("action_type", "")).upper() == "CLICK":
            return _extract(action)
        return None

    if isinstance(action, list):
        for item in action:
            if not isinstance(item, dict):
                continue
            if str(item.get("action_type", "")).upper() == "CLICK":
                point = _extract(item)
                if point:
                    return point
    return None


def _resolve_screenshot_path(nodes_dir: Path, state_id: str) -> Optional[Path]:
    state_dir = nodes_dir / state_id
    local_img = state_dir / "screenshot.png"
    if local_img.exists():
        return local_img

    meta_path = state_dir / "state_meta.json"
    if meta_path.exists():
        try:
            meta = _load_json(meta_path)
            raw = str(meta.get("screenshot_path", "")).replace("\\", "/")
            if raw:
                p = Path(raw)
                if p.exists():
                    return p
                joined = nodes_dir.parent / p.name
                if joined.exists():
                    return joined
        except Exception:
            return None
    return None


class TransitionViewerApp:
    def __init__(self, root: tk.Tk, nodes_dir: Path, transitions_path: Path, start_state: Optional[str]):
        self.root = root
        self.root.title("GUI-ReWalk Transition Viewer")
        self.nodes_dir = nodes_dir
        self.transitions_path = transitions_path

        self.node_index_path = nodes_dir / "node_index.json"
        if not self.node_index_path.exists():
            raise FileNotFoundError(f"Missing node index: {self.node_index_path}")

        self.node_index: Dict[str, Any] = _load_json(self.node_index_path)
        self.elements_cache: Dict[str, List[Dict[str, Any]]] = {}
        self.transitions = sorted(_load_transitions(transitions_path), key=lambda x: x.action_index)

        self.outgoing: Dict[str, List[Transition]] = {}
        for t in self.transitions:
            self.outgoing.setdefault(t.src, []).append(t)

        ordered_ids = list(self.node_index.keys())
        self.current_state = start_state if start_state in self.node_index else (ordered_ids[0] if ordered_ids else "")
        self.history: List[str] = []

        self._image_ref = None
        self._build_ui()
        self._refresh()

    def _build_ui(self) -> None:
        self.root.geometry("1400x900")

        main = ttk.Frame(self.root)
        main.pack(fill=tk.BOTH, expand=True)

        left = ttk.Frame(main)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        right = ttk.Frame(main, width=460)
        right.pack(side=tk.RIGHT, fill=tk.Y)

        top_bar = ttk.Frame(left)
        top_bar.pack(fill=tk.X, padx=10, pady=8)

        self.state_var = tk.StringVar()
        self.meta_var = tk.StringVar()

        ttk.Label(top_bar, textvariable=self.state_var, font=("Segoe UI", 12, "bold")).pack(anchor=tk.W)
        ttk.Label(top_bar, textvariable=self.meta_var).pack(anchor=tk.W, pady=(4, 0))

        self.image_label = ttk.Label(left)
        self.image_label.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        right_top = ttk.Frame(right)
        right_top.pack(fill=tk.X, padx=10, pady=10)

        ttk.Button(right_top, text="跳转到所选操作", command=self._jump_selected).pack(side=tk.LEFT)
        ttk.Button(right_top, text="回退", command=self._go_back).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(right_top, text="刷新", command=self._refresh).pack(side=tk.LEFT, padx=(8, 0))

        self.listbox = tk.Listbox(right, font=("Consolas", 10), width=70)
        self.listbox.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self.listbox.bind("<Double-Button-1>", lambda _e: self._jump_selected())
        self.listbox.bind("<Return>", lambda _e: self._jump_selected())

        tip = (
            "标注规则:\n"
            "- 点击操作: 画红点(落点)\n"
            "- 输入操作: 画蓝框(文本框)\n"
            "- 编号与右侧列表序号一致\n"
            "双击右侧一行即可跳转到目标节点"
        )
        ttk.Label(right, text=tip, justify=tk.LEFT).pack(fill=tk.X, padx=10, pady=(0, 10))

    def _load_elements(self, state_id: str) -> List[Dict[str, Any]]:
        if state_id in self.elements_cache:
            return self.elements_cache[state_id]

        path = self.nodes_dir / state_id / "elements.json"
        if path.exists():
            try:
                data = _load_json(path)
                if isinstance(data, list):
                    self.elements_cache[state_id] = data
                    return data
            except Exception:
                pass

        self.elements_cache[state_id] = []
        return []

    def _build_annotations(self, state_id: str, transitions: List[Transition]) -> List[Dict[str, Any]]:
        elements = self._load_elements(state_id)
        elem_by_id = {str(e.get("id", "")): e for e in elements}

        annotations: List[Dict[str, Any]] = []
        for idx, t in enumerate(transitions, start=1):
            if _contains_type_action(t.action):
                elem = elem_by_id.get(t.element_id, {})
                x = int(elem.get("screen_x", 0))
                y = int(elem.get("screen_y", 0))
                w = int(elem.get("width", 0))
                h = int(elem.get("height", 0))
                if w > 0 and h > 0:
                    annotations.append(
                        {
                            "kind": "type",
                            "idx": idx,
                            "bbox": (x, y, x + w, y + h),
                            "label": t.element_label,
                        }
                    )
                    continue

            point = _find_click_point(t.action)
            if point:
                annotations.append(
                    {
                        "kind": "click",
                        "idx": idx,
                        "point": point,
                        "label": t.element_label,
                    }
                )

        return annotations

    def _render_state_image(self, state_id: str, transitions: List[Transition]) -> Optional[Image.Image]:
        img_path = _resolve_screenshot_path(self.nodes_dir, state_id)
        if not img_path or not img_path.exists():
            return None

        img = Image.open(img_path).convert("RGB")
        draw = ImageDraw.Draw(img)

        for ann in self._build_annotations(state_id, transitions):
            idx = ann["idx"]
            if ann["kind"] == "click":
                x, y = ann["point"]
                r = 7
                draw.ellipse((x - r, y - r, x + r, y + r), outline=(255, 60, 60), width=3)
                draw.text((x + 10, y - 12), str(idx), fill=(255, 60, 60))
            else:
                x1, y1, x2, y2 = ann["bbox"]
                draw.rectangle((x1, y1, x2, y2), outline=(70, 130, 255), width=3)
                draw.text((x1 + 3, max(0, y1 - 14)), f"{idx}", fill=(70, 130, 255))

        return img

    def _fit_for_panel(self, img: Image.Image) -> Image.Image:
        panel_w = max(self.image_label.winfo_width(), 900)
        panel_h = max(self.image_label.winfo_height(), 700)

        work_w = panel_w - 20
        work_h = panel_h - 20

        ratio = min(work_w / img.width, work_h / img.height)
        ratio = max(ratio, 0.1)

        new_w = int(img.width * ratio)
        new_h = int(img.height * ratio)
        return img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    def _refresh(self) -> None:
        if not self.current_state:
            messagebox.showerror("错误", "没有可用节点")
            return

        outgoing = self.outgoing.get(self.current_state, [])
        outgoing = sorted(outgoing, key=lambda x: x.action_index)

        alias = self.node_index.get(self.current_state, {}).get("node_alias", "")
        self.state_var.set(f"当前节点: {self.current_state[:8]} ({alias})")
        self.meta_var.set(f"出边数量: {len(outgoing)} | 历史步数: {len(self.history)}")

        self.listbox.delete(0, tk.END)
        if not outgoing:
            self.listbox.insert(tk.END, "(该节点无可用跳转)")
        else:
            for idx, t in enumerate(outgoing, start=1):
                label = t.element_label or "(no label)"
                item = f"[{idx:02d}] a#{t.action_index:03d}  {label}  -> {t.dst[:8]}"
                self.listbox.insert(tk.END, item)
            self.listbox.selection_set(0)

        rendered = self._render_state_image(self.current_state, outgoing)
        if rendered is None:
            self.image_label.configure(text=f"截图不存在: {self.current_state}")
            self.image_label.image = None
            self._image_ref = None
            return

        fitted = self._fit_for_panel(rendered)
        tk_img = ImageTk.PhotoImage(fitted)
        self.image_label.configure(image=tk_img, text="")
        self.image_label.image = tk_img
        self._image_ref = tk_img

    def _jump_selected(self) -> None:
        outgoing = sorted(self.outgoing.get(self.current_state, []), key=lambda x: x.action_index)
        if not outgoing:
            return

        sel = self.listbox.curselection()
        if not sel:
            return

        idx = sel[0]
        if idx >= len(outgoing):
            return

        target = outgoing[idx].dst
        if target not in self.node_index:
            messagebox.showwarning("提示", f"目标节点不在 node_index: {target}")
            return

        self.history.append(self.current_state)
        self.current_state = target
        self._refresh()

    def _go_back(self) -> None:
        if not self.history:
            return
        self.current_state = self.history.pop()
        self._refresh()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Interactive transition viewer for GUI-ReWalk graph results")
    parser.add_argument(
        "--nodes-dir",
        default=r"C:\Users\Admin\Desktop\result\gen_data\Doubao\0\nodes",
        help="Path to nodes directory containing node_index.json and state folders",
    )
    parser.add_argument(
        "--transitions",
        default="",
        help="Path to transitions.ndjson (default: <nodes-dir>/transitions.ndjson)",
    )
    parser.add_argument(
        "--start-state",
        default="",
        help="Optional state id to start from",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    nodes_dir = Path(args.nodes_dir)
    transitions_path = Path(args.transitions) if args.transitions else nodes_dir / "transitions.ndjson"

    if not nodes_dir.exists():
        raise FileNotFoundError(f"nodes-dir not found: {nodes_dir}")
    if not transitions_path.exists():
        raise FileNotFoundError(f"transitions file not found: {transitions_path}")

    root = tk.Tk()
    app = TransitionViewerApp(
        root=root,
        nodes_dir=nodes_dir,
        transitions_path=transitions_path,
        start_state=args.start_state or None,
    )

    def _on_resize(_event):
        app._refresh()

    root.bind("<Configure>", _on_resize)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
