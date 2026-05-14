#!/usr/bin/env python3
"""Interactive visual debugger for graph exploration.

Usage examples:

  # 1) Live: connect to running VM, show what the explorer would see
  python -m gui_rewalk.tools.visualize_explorer \
      --vm_ip 192.168.190.128 --app_name "LibreOffice calc" --live

  # 2) Offline: load saved state from a result directory
  python -m gui_rewalk.tools.visualize_explorer \
      --result_dir result_libre_calc_0413_v4 \
      --state_id ea243525d1f6e8df

  # 3) Offline: browse ALL saved states interactively
  python -m gui_rewalk.tools.visualize_explorer \
      --result_dir result_libre_calc_0413_v4 --browse

Output: annotated PNG saved to --out (default: explorer_debug.png)

Color legend:
  GREEN  = actionable (will be explored by BFS)
  YELLOW = memory-filtered (already explored from another state)
  RED    = blacklisted (system UI: Close/Minimize/Maximize)
  BLUE   = VLM-skipped (shallow/display-only, if VLM data exists)
  GRAY   = data-list skipped (homogeneous list items)
  CYAN   = bbox-overlap affected (would be coordinate-shifted)
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont


def get_font(size=12):
    """Try to load a monospace font, fall back to default."""
    for name in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/cour.ttf",
    ]:
        if os.path.exists(name):
            try:
                return ImageFont.truetype(name, size)
            except Exception:
                pass
    return ImageFont.load_default()


# ── Colors ────────────────────────────────────────────────────────────────────
COLOR_ACTIONABLE   = (0, 200, 0)       # green
COLOR_MEMORY_FILT  = (255, 200, 0)     # yellow
COLOR_BLACKLISTED  = (220, 0, 0)       # red
COLOR_VLM_SKIP     = (60, 120, 255)    # blue
COLOR_DATA_SKIP    = (160, 160, 160)   # gray
COLOR_BBOX_OVERLAP = (0, 220, 220)     # cyan
COLOR_PREFILTERED  = (255, 145, 0)     # orange


def load_elements_from_dir(state_dir: str) -> List[Dict[str, Any]]:
    """Load elements.json from a saved state directory."""
    path = os.path.join(state_dir, "elements.json")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_screenshot_from_dir(state_dir: str) -> Optional[bytes]:
    """Load screenshot.png as bytes."""
    path = os.path.join(state_dir, "screenshot.png")
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def load_vlm_skip_uids(state_dir: str) -> set:
    """Load VLM-skipped element keys from llm_unseen_candidates.json.

    Older artifacts used ``classification``. Current artifacts use
    ``category`` / ``vlm_category`` and may store shallow controls under
    ``node_local_functions``.
    """
    path = os.path.join(state_dir, "llm_unseen_candidates.json")
    if not os.path.exists(path):
        return set()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        skip = set()
        for list_name in (
            "llm_unseen_candidates_mapped",
            "node_local_functions",
            "shallow_node_local_functions",
        ):
            for item in data.get(list_name, []) or []:
                classification = (
                    item.get("classification")
                    or item.get("category")
                    or item.get("vlm_category")
                    or ""
                )
                if str(classification).lower() not in ("dangerous", "display", "shallow"):
                    continue
                for key_name in ("global_uid", "uid", "element_id", "mapped_framework_id"):
                    key = item.get(key_name, "")
                    if key:
                        skip.add(key)
        return skip
    except Exception:
        return set()


def find_result_nodes_dir(result_dir: str) -> str:
    """Find the nodes directory inside a result dir (handles pyautogui/Doubao/0 or gen_data/Doubao/0)."""
    for pattern in [
        os.path.join(result_dir, "pyautogui", "*", "0", "nodes"),
        os.path.join(result_dir, "gen_data", "*", "0", "nodes"),
    ]:
        import glob as g
        matches = g.glob(pattern)
        if matches:
            return matches[0]
    # Direct check
    direct = os.path.join(result_dir, "nodes")
    if os.path.isdir(direct):
        return direct
    return ""


def classify_elements(
    elements: List[Dict[str, Any]],
    vlm_skip_uids: set,
    app_name: str = "",
) -> Dict[str, List[Dict[str, Any]]]:
    """Classify elements into categories matching the explorer's logic."""
    # Import exploration memory for blacklist check
    try:
        from gui_rewalk.src.core.graph.exploration_memory import (
            is_system_ui_element,
            detect_list_groups,
            ExplorationMemory,
        )
        has_memory = True
    except ImportError:
        has_memory = False

    result = {
        "actionable": [],
        "blacklisted": [],
        "vlm_skipped": [],
        "data_skipped": [],
        "prefiltered": [],
        "bbox_overlap": [],
    }

    # Step 1: blacklist check
    non_blacklisted = []
    for elem in elements:
        if has_memory and is_system_ui_element(elem, None):
            result["blacklisted"].append(elem)
        else:
            non_blacklisted.append(elem)

    # Step 2: VLM skip check
    non_vlm = []
    for elem in non_blacklisted:
        uid = elem.get("global_uid", "")
        elem_id = elem.get("id", "")
        if (uid and uid in vlm_skip_uids) or (elem_id and elem_id in vlm_skip_uids):
            result["vlm_skipped"].append(elem)
        else:
            non_vlm.append(elem)

    # Step 3: detect data lists
    data_skipped_ids = set()
    if has_memory:
        list_groups = detect_list_groups(non_vlm)
        for group in list_groups:
            if len(group) >= 15:
                # Large group — likely data, mark all but first 2 as skipped
                for item in group[2:]:
                    data_skipped_ids.add(item.get("id", ""))

    for elem in non_vlm:
        if elem.get("id", "") in data_skipped_ids:
            result["data_skipped"].append(elem)
        else:
            result["actionable"].append(elem)

    # Step 4: mirror traversal prefilters for passive labels:
    # - selected sidebar rows are already active
    # - content-row labels shadowed by explicit child controls are not targets
    result["prefiltered"].extend(_extract_passive_prefiltered(result["actionable"], elements))

    # Step 5: check bbox overlaps among actionable
    _check_bbox_overlaps(result["actionable"], result["bbox_overlap"])

    return result


def _passive_label_role(elem: Dict[str, Any]) -> bool:
    role = str(elem.get("role") or elem.get("tag") or "").lower()
    return role in {"label", "text", "static", "statictext"}


def _ancestor_bbox(elem: Dict[str, Any]) -> Dict[str, int]:
    raw = elem.get("actionable_ancestor_bbox") or (elem.get("extra") or {}).get("actionable_ancestor_bbox") or {}
    if not isinstance(raw, dict):
        return {}
    bbox = {
        "x": int(raw.get("x", 0) or 0),
        "y": int(raw.get("y", 0) or 0),
        "w": int(raw.get("w", 0) or 0),
        "h": int(raw.get("h", 0) or 0),
    }
    return bbox if bbox["w"] > 0 and bbox["h"] > 0 else {}


def _ancestor_selected(elem: Dict[str, Any]) -> bool:
    extra = elem.get("extra") or {}
    return bool(
        elem.get("actionable_ancestor_selected")
        or elem.get("actionable_ancestor_checked")
        or extra.get("actionable_ancestor_selected")
        or extra.get("actionable_ancestor_checked")
    )


def _ancestor_has_child_control(elem: Dict[str, Any]) -> bool:
    extra = elem.get("extra") or {}
    return bool(
        elem.get("actionable_ancestor_has_child_control")
        or extra.get("actionable_ancestor_has_child_control")
    )


def _infer_window_rect(elements: List[Dict[str, Any]]) -> Tuple[int, int, int, int]:
    boxes = []
    for elem in elements:
        x = int(elem.get("screen_x", 0) or 0)
        y = int(elem.get("screen_y", 0) or 0)
        w = int(elem.get("width", 0) or 0)
        h = int(elem.get("height", 0) or 0)
        if w > 0 and h > 0:
            boxes.append((x, y, x + w, y + h))
    if not boxes:
        return (0, 0, 1920, 1080)
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[2] for b in boxes)
    y1 = max(b[3] for b in boxes)
    return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def _in_left_navigation_band(bbox: Dict[str, int], window_rect: Tuple[int, int, int, int]) -> bool:
    wx, _wy, ww, _wh = window_rect
    cx = int(bbox.get("x", 0)) + max(0, int(bbox.get("w", 0))) // 2
    return cx < wx + max(170, int(ww * 0.18))


def _extract_passive_prefiltered(
    actionable: List[Dict[str, Any]],
    all_elements: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    window_rect = _infer_window_rect(all_elements)
    skipped: List[Dict[str, Any]] = []
    keep: List[Dict[str, Any]] = []
    for elem in actionable:
        ancestor = _ancestor_bbox(elem)
        should_skip = False
        if ancestor and _passive_label_role(elem):
            in_left_nav = _in_left_navigation_band(ancestor, window_rect)
            if _ancestor_selected(elem) and in_left_nav:
                should_skip = True
            elif _ancestor_has_child_control(elem) and not in_left_nav:
                should_skip = True
        if should_skip:
            skipped.append(elem)
        else:
            keep.append(elem)
    actionable[:] = keep
    return skipped


def _check_bbox_overlaps(
    actionable: List[Dict[str, Any]],
    overlap_list: List[Dict[str, Any]],
):
    """Flag elements whose center falls inside another element's bbox."""
    for i, elem in enumerate(actionable):
        cx = elem.get("screen_x", 0) + elem.get("width", 0) // 2
        cy = elem.get("screen_y", 0) + elem.get("height", 0) // 2
        for j, other in enumerate(actionable):
            if i == j:
                continue
            ox = other.get("screen_x", 0)
            oy = other.get("screen_y", 0)
            ow = other.get("width", 0)
            oh = other.get("height", 0)
            if ox <= cx <= ox + ow and oy <= cy <= oy + oh:
                overlap_list.append(elem)
                break


def draw_annotated(
    screenshot_bytes: bytes,
    classified: Dict[str, List[Dict[str, Any]]],
    title: str = "",
    actionable_only: bool = False,
) -> Image.Image:
    """Draw color-coded bounding boxes on screenshot.

    - Data-skipped: light semi-transparent overlay, no per-element labels
    - VLM/blacklisted: thin outline + small label
    - Actionable: thick outline + large readable label with background
    - Bbox-overlap: extra cyan dashed border on actionable elements
    """
    img = Image.open(BytesIO(screenshot_bytes)).convert("RGBA")
    # Semi-transparent overlay layer for data regions
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)

    draw = ImageDraw.Draw(img)
    font = get_font(14)
    small_font = get_font(11)

    overlap_ids = {e.get("id") for e in classified.get("bbox_overlap", [])}

    # ── Pass 1: Data-skipped — just a dim overlay, no labels ──────────
    if not actionable_only:
        for elem in classified.get("data_skipped", []):
            x = int(elem.get("screen_x", 0))
            y = int(elem.get("screen_y", 0))
            w = int(elem.get("width", 0))
            h = int(elem.get("height", 0))
            if w > 0 and h > 0:
                ov_draw.rectangle([x, y, x + w, y + h], fill=(80, 80, 80, 60))

    img = Image.alpha_composite(img, overlay)
    draw = ImageDraw.Draw(img)

    # ── Pass 2: VLM-skipped / Blacklisted — thin outline + small label ─
    if not actionable_only:
        for cat_name, color, prefix in [
            ("vlm_skipped",  COLOR_VLM_SKIP,   "VLM"),
            ("blacklisted",  COLOR_BLACKLISTED, "BLK"),
            ("prefiltered",  COLOR_PREFILTERED, "PRE"),
        ]:
            for elem in classified.get(cat_name, []):
                x = int(elem.get("screen_x", 0))
                y = int(elem.get("screen_y", 0))
                w = int(elem.get("width", 0))
                h = int(elem.get("height", 0))
                if w <= 0 or h <= 0:
                    continue
                draw.rectangle([x, y, x + w, y + h], outline=color, width=1)
                name = elem.get("name") or elem.get("text") or ""
                label = f"[{prefix}] {name}"[:25]
                draw.text((x + 2, max(0, y - 12)), label, fill=color, font=small_font)

    # ── Pass 3: Actionable — prominent labels ─────────────────────────
    idx = 0
    for elem in classified.get("actionable", []):
        x = int(elem.get("screen_x", 0))
        y = int(elem.get("screen_y", 0))
        w = int(elem.get("width", 0))
        h = int(elem.get("height", 0))
        if w <= 0 or h <= 0:
            continue

        eid = elem.get("id")
        is_overlap = eid in overlap_ids

        # Cyan outer border for bbox-overlap warning
        if is_overlap:
            for offset in (3, 5):
                draw.rectangle(
                    [x - offset, y - offset, x + w + offset, y + h + offset],
                    outline=COLOR_BBOX_OVERLAP, width=1,
                )

        # Main green border
        draw.rectangle([x, y, x + w, y + h],
                       outline=COLOR_ACTIONABLE, width=2)

        # Label
        idx += 1
        name = elem.get("name") or elem.get("text") or ""
        tag = elem.get("tag", "")
        short_name = name[:20] if name else tag
        overlap_mark = " !OVL" if is_overlap else ""
        label = f"{idx}.{short_name}{overlap_mark}"

        # Pill-shaped label background
        text_y = max(0, y - 18)
        bbox = draw.textbbox((x + 2, text_y), label, font=font)
        draw.rectangle(
            [bbox[0] - 2, bbox[1] - 1, bbox[2] + 2, bbox[3] + 1],
            fill=(0, 0, 0, 220),
        )
        fill_color = COLOR_BBOX_OVERLAP if is_overlap else (255, 255, 255)
        draw.text((x + 2, text_y), label, fill=fill_color, font=font)

    # ── Legend ─────────────────────────────────────────────────────────
    _draw_legend(draw, img.width, font, actionable_only=actionable_only)

    # ── Title bar ─────────────────────────────────────────────────────
    if title:
        draw.rectangle([0, 0, img.width, 24], fill=(0, 0, 0))
        draw.text((10, 4), title, fill=(255, 255, 255), font=font)

    return img.convert("RGB")


def _draw_legend(draw: ImageDraw.Draw, img_width: int, font, actionable_only: bool = False):
    """Draw color legend in top-right corner."""
    if actionable_only:
        legend_items = [
            (COLOR_ACTIONABLE, "Final actionable candidates only"),
            (COLOR_BBOX_OVERLAP, "Bbox overlap (coord shift risk)"),
        ]
    else:
        legend_items = [
            (COLOR_ACTIONABLE,  "Actionable (BFS will explore)"),
            (COLOR_MEMORY_FILT, "Memory-filtered (explored elsewhere)"),
            (COLOR_BLACKLISTED, "Blacklisted (system UI)"),
            (COLOR_VLM_SKIP,    "VLM-skipped (shallow/display)"),
            (COLOR_DATA_SKIP,   "Data-list skipped"),
            (COLOR_PREFILTERED, "Prefiltered passive label"),
            (COLOR_BBOX_OVERLAP,"Bbox overlap (coord shift risk)"),
        ]
    lx = img_width - 310
    ly = 30
    draw.rectangle([lx - 5, ly - 5, img_width - 5, ly + len(legend_items) * 18 + 5],
                    fill=(0, 0, 0, 200))
    for i, (color, text) in enumerate(legend_items):
        y = ly + i * 18
        draw.rectangle([lx, y + 2, lx + 12, y + 14], fill=color, outline=color)
        draw.text((lx + 16, y), text, fill=(255, 255, 255), font=font)


def print_summary(classified: Dict[str, List[Dict[str, Any]]]):
    """Print element classification summary to stdout."""
    print("\n=== Element Classification Summary ===")
    total = sum(len(v) for v in classified.values() if isinstance(v, list))
    for cat, elems in classified.items():
        if not isinstance(elems, list):
            continue
        if elems:
            print(f"  {cat:20s}: {len(elems):4d}")
            # Show tag distribution
            tags = Counter(e.get("tag", "?") for e in elems)
            for tag, cnt in tags.most_common(5):
                print(f"    {tag}: {cnt}")
    print(f"  {'TOTAL':20s}: {total:4d}")

    # Show actionable elements in BFS order
    actionable = classified.get("actionable", [])
    if actionable:
        print(f"\n=== Actionable Elements (BFS order, {len(actionable)} items) ===")
        for i, e in enumerate(actionable[:30]):
            name = e.get("name") or e.get("text") or ""
            tag = e.get("tag", "?")
            x = e.get("screen_x", 0) + e.get("width", 0) // 2
            y = e.get("screen_y", 0) + e.get("height", 0) // 2
            uid = e.get("global_uid", "")[:8]
            overlap_ids = {oe.get("id") for oe in classified.get("bbox_overlap", [])}
            marker = " [OVERLAP]" if e.get("id") in overlap_ids else ""
            print(f"  {i+1:3d}. {tag:20s} | {name:30s} | ({x:4d},{y:4d}) | uid={uid}{marker}")
        if len(actionable) > 30:
            print(f"  ... and {len(actionable) - 30} more")


def live_capture(vm_ip: str, app_name: str, port: int = 5000) -> Tuple[bytes, List[Dict]]:
    """Connect to running VM and capture live state."""
    # Reuse existing infrastructure
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
    from gui_rewalk.env.osworld_reload import DesktopGUIGenEnvController
    from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app

    controller = DesktopGUIGenEnvController(vm_ip, port)
    print(f"Connecting to VM at {vm_ip}:{port}...")

    screenshot = controller.get_screenshot()
    if not screenshot:
        print("ERROR: Failed to get screenshot from VM")
        sys.exit(1)
    print("  Screenshot captured.")

    a11y_xml = controller.get_accessibility_tree()
    if not a11y_xml:
        print("ERROR: Failed to get accessibility tree from VM")
        sys.exit(1)
    print("  Accessibility tree captured.")

    elements = filter_nodes_for_app(a11y_xml, app_name)
    print(f"  Filtered elements for '{app_name}': {len(elements)}")

    return screenshot, elements


def compute_bfs_depth(graph_json_path: str, root_id: str) -> Dict[str, int]:
    """Compute BFS depth from root for all reachable nodes in the graph."""
    from collections import deque

    with open(graph_json_path, encoding="utf-8") as f:
        g = json.load(f)

    adj = defaultdict(set)
    edge_labels = defaultdict(list)  # (src, dst) -> [label, ...]
    for link in g.get("links", []):
        src = link["source"] if isinstance(link["source"], str) else link["source"]["id"]
        dst = link["target"] if isinstance(link["target"], str) else link["target"]["id"]
        label = link.get("element_label", "") or link.get("label", "")
        if src != dst:
            adj[src].add(dst)
            edge_labels[(src, dst)].append(label)

    depth = {root_id: 0}
    queue = deque([root_id])
    while queue:
        node = queue.popleft()
        for nb in adj[node]:
            if nb not in depth:
                depth[nb] = depth[node] + 1
                queue.append(nb)

    return depth, edge_labels


def load_transitions(nodes_dir: str) -> Dict[str, List[Dict]]:
    """Load transitions.ndjson grouped by source state."""
    path = os.path.join(nodes_dir, "transitions.ndjson")
    by_src = defaultdict(list)
    if not os.path.exists(path):
        return by_src
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                t = json.loads(line)
                by_src[t.get("src", "")].append(t)
            except json.JSONDecodeError:
                pass
    return by_src


def browse_states(nodes_dir: str, app_name: str, out_dir: str,
                  graph_json_path: str = ""):
    """Generate annotated screenshots for ALL states in a result directory."""
    node_index_path = os.path.join(nodes_dir, "node_index.json")
    if not os.path.exists(node_index_path):
        print(f"No node_index.json found in {nodes_dir}")
        return

    with open(node_index_path, encoding="utf-8") as f:
        node_index = json.load(f)

    # Compute BFS depth if graph is available
    depth = {}
    edge_labels = {}
    if graph_json_path and os.path.exists(graph_json_path):
        root_id = None
        for sid, meta in node_index.items():
            if meta.get("node_alias") == "node_001":
                root_id = sid
                break
        if root_id:
            depth, edge_labels = compute_bfs_depth(graph_json_path, root_id)
            reachable = sum(1 for s in node_index if s in depth)
            print(f"Graph loaded: {reachable}/{len(node_index)} nodes reachable from root")

    # Load transitions for edge info
    transitions = load_transitions(nodes_dir)

    os.makedirs(out_dir, exist_ok=True)

    # Sort by depth then alias
    def sort_key(item):
        sid, meta = item
        d = depth.get(sid, 999)
        return (d, meta.get("node_alias", ""))

    sorted_nodes = sorted(node_index.items(), key=sort_key)
    print(f"Generating annotated screenshots for {len(sorted_nodes)} states (sorted by depth)...\n")

    # Group by depth for display
    current_depth = -999
    for state_id, meta in sorted_nodes:
        alias = meta.get("node_alias", state_id[:8])
        elem_count = meta.get("elements_count", 0)
        is_new = meta.get("is_new_state", False)
        state_dir = os.path.join(nodes_dir, state_id)
        d = depth.get(state_id, -1)

        # Print depth header
        if d != current_depth:
            current_depth = d
            depth_label = f"D{d}" if d >= 0 else "UNREACHABLE"
            print(f"\n--- {depth_label} ---")

        screenshot = load_screenshot_from_dir(state_dir)
        elements = load_elements_from_dir(state_dir)
        if not screenshot or not elements:
            print(f"  {alias} ({state_id[:8]}): skipped (no screenshot/elements)")
            continue

        vlm_uids = load_vlm_skip_uids(state_dir)
        classified = classify_elements(elements, vlm_uids, app_name)

        # Build title with depth, edges info
        depth_str = f"D{d}" if d >= 0 else "UNREACH"
        # Count outgoing edges from transitions
        out_edges = transitions.get(state_id, [])
        out_targets = {t.get("dst", "") for t in out_edges}
        edge_info = f"{len(out_edges)} edges -> {len(out_targets)} states"
        # Incoming edge label (how did we get here?)
        incoming = ""
        for (src, dst), labels in edge_labels.items():
            if dst == state_id and labels:
                incoming = labels[0][:30]
                break
        via_str = f" via '{incoming}'" if incoming else ""

        title = (f"{depth_str} | {alias} | {state_id[:12]} | "
                 f"{elem_count} elems | {edge_info}{via_str}")
        img = draw_annotated(screenshot, classified, title)

        # Filename includes depth for sorting in file explorer
        depth_prefix = f"D{d}" if d >= 0 else "D9_unreach"
        out_path = os.path.join(out_dir, f"{depth_prefix}_{alias}_{state_id[:8]}.png")
        img.save(out_path)

        n_act = len(classified["actionable"])
        n_blk = len(classified["blacklisted"])
        n_vlm = len(classified["vlm_skipped"])
        n_data = len(classified["data_skipped"])
        n_ovlp = len(classified["bbox_overlap"])
        new_mark = " [NEW]" if is_new else ""
        print(f"  {alias} ({state_id[:8]}): {n_act} act, "
              f"{n_vlm} vlm, {n_data} data, {n_ovlp} overlap | "
              f"{edge_info}{via_str}{new_mark}")

    print(f"\nDone! {len(sorted_nodes)} annotated screenshots saved to {out_dir}/")


def main():
    parser = argparse.ArgumentParser(description="Visual debugger for graph exploration")
    parser.add_argument("--vm_ip", default="192.168.190.128", help="VM IP address")
    parser.add_argument("--vm_port", type=int, default=5000)
    parser.add_argument("--app_name", default="LibreOffice calc")
    parser.add_argument("--live", action="store_true", help="Connect to running VM")
    parser.add_argument("--result_dir", help="Path to result directory (offline mode)")
    parser.add_argument("--state_id", help="Specific state ID to visualize (offline)")
    parser.add_argument("--browse", action="store_true", help="Generate all states")
    parser.add_argument("--graph_json", help="Path to graph JSON (for depth sorting)")
    parser.add_argument("--out", default="explorer_debug.png", help="Output image path")
    parser.add_argument("--out_dir", default="explorer_debug", help="Output dir for --browse")
    parser.add_argument(
        "--actionable_only",
        action="store_true",
        help="Draw only final actionable candidates; hide VLM/data/prefiltered boxes",
    )
    args = parser.parse_args()

    if args.live:
        # Live mode: connect to VM
        screenshot, elements = live_capture(args.vm_ip, args.app_name, args.vm_port)
        vlm_uids = set()  # No VLM data in live mode
        classified = classify_elements(elements, vlm_uids, args.app_name)
        print_summary(classified)
        title = f"LIVE | {args.app_name} | {len(elements)} elements"
        img = draw_annotated(screenshot, classified, title, actionable_only=args.actionable_only)
        img.save(args.out)
        print(f"\nSaved annotated screenshot to {args.out}")

    elif args.result_dir:
        nodes_dir = find_result_nodes_dir(args.result_dir)
        if not nodes_dir:
            print(f"ERROR: Cannot find nodes directory in {args.result_dir}")
            sys.exit(1)
        print(f"Nodes directory: {nodes_dir}")

        if args.browse:
            # Auto-discover graph JSON
            graph_json = args.graph_json
            if not graph_json:
                for pattern in [
                    os.path.join(args.result_dir, "**", "graphs", "0_graph.json"),
                ]:
                    import glob as g
                    matches = g.glob(pattern, recursive=True)
                    if matches:
                        graph_json = matches[0]
                        print(f"Auto-discovered graph: {graph_json}")
                        break
            browse_states(nodes_dir, args.app_name, args.out_dir, graph_json or "")
            return

        # Single state mode
        if args.state_id:
            state_id = args.state_id
        else:
            # Pick first state from node_index
            idx_path = os.path.join(nodes_dir, "node_index.json")
            with open(idx_path, encoding="utf-8") as f:
                node_index = json.load(f)
            state_id = next(iter(node_index))
            print(f"No --state_id given, using first state: {state_id[:12]}")

        state_dir = os.path.join(nodes_dir, state_id)
        screenshot = load_screenshot_from_dir(state_dir)
        elements = load_elements_from_dir(state_dir)
        if not screenshot:
            print(f"ERROR: No screenshot for state {state_id}")
            sys.exit(1)
        if not elements:
            print(f"ERROR: No elements for state {state_id}")
            sys.exit(1)

        vlm_uids = load_vlm_skip_uids(state_dir)
        classified = classify_elements(elements, vlm_uids, args.app_name)
        print_summary(classified)

        title = f"{state_id[:12]} | {len(elements)} elements"
        img = draw_annotated(screenshot, classified, title, actionable_only=args.actionable_only)
        img.save(args.out)
        print(f"\nSaved annotated screenshot to {args.out}")

    else:
        parser.print_help()
        print("\nUse --live for VM connection or --result_dir for offline analysis.")


if __name__ == "__main__":
    main()
