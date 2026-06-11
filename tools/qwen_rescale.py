"""Re-scale Qwen-VL bbox output from its native [0,1000] space to actual pixels.

Qwen-VL's official convention is normalised coordinates in [0,1000] (cf.
MobileDemo/mobile_agent/visualization.py: normalize_1000_to_pixel). Our prompt
asked for pixel bboxes so Qwen returned numbers in pixel *format*, but the
underlying values are still in 1000-space — the right-half of a 1920×1080
screenshot ends up squeezed to x≈700.

This script reads existing llm_unseen_candidates_qwen.json files, multiplies
every bbox by (W/1000, H/1000), re-runs the framework mapping, and writes
llm_unseen_candidates_qwen_rs.json. No new API calls.

Run:
  python tools/qwen_rescale.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from PIL import Image  # noqa: E402

from gui_rewalk.src.core.graph.traversal import _map_llm_candidates_to_framework  # noqa: E402


DEFAULT_RUN = REPO_ROOT / "result_logs_0427_v3" / "gen_data" / "Doubao" / "0"


def rescale_bbox(bb: dict, sx: float, sy: float) -> dict:
    return {
        "x": int(round(bb.get("x", 0) * sx)),
        "y": int(round(bb.get("y", 0) * sy)),
        "w": int(round(bb.get("w", 0) * sx)),
        "h": int(round(bb.get("h", 0) * sy)),
    }


def main(run_dir: Path) -> int:
    nodes_dir = run_dir / "nodes"
    screenshots = run_dir / "screenshots"

    n_done = 0
    totals = {"id": 0, "iou": 0, "none": 0}
    for sub in sorted(nodes_dir.iterdir()):
        if not sub.is_dir():
            continue
        src = sub / "llm_unseen_candidates_qwen.json"
        shot = screenshots / f"{sub.name}.png"
        if not src.exists() or not shot.exists():
            continue

        W, H = Image.open(shot).size
        sx, sy = W / 1000.0, H / 1000.0

        data = json.load(open(src, encoding="utf-8"))
        cands = data.get("llm_unseen_candidates", []) or []
        for c in cands:
            if "bbox" in c and isinstance(c["bbox"], dict):
                c["bbox"] = rescale_bbox(c["bbox"], sx, sy)

        framework = data.get("framework_unseen_candidates", [])
        mapped = _map_llm_candidates_to_framework(cands, framework)
        data["llm_unseen_candidates_mapped"] = mapped
        data.setdefault("_meta", {})["rescaled_from_1000"] = {
            "screenshot_size": [W, H], "sx": sx, "sy": sy,
        }

        out = sub / "llm_unseen_candidates_qwen_rs.json"
        json.dump(data, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

        modes = {"id": 0, "iou": 0, "none": 0}
        for m in mapped:
            mode = m.get("match_mode", "none")
            modes[mode] = modes.get(mode, 0) + 1
        for k, v in modes.items():
            totals[k] = totals.get(k, 0) + v
        n_done += 1
        print(f"  [{sub.name[:8]}]  vlm={len(cands):>2}  match: id={modes['id']:>2} iou={modes['iou']:>2} none={modes['none']:>2}  -> {out.name}")

    total = sum(totals.values())
    print(f"\nDone: {n_done} nodes")
    if total:
        print(f"Aggregate mapping: id={totals['id']}  iou={totals['iou']}  "
              f"none={totals['none']} ({100 * totals['none'] / total:.1f}% un-grounded)")
    return 0


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_RUN
    sys.exit(main(target))
