"""Re-run the unseen-candidates VLM analysis on existing Logs screenshots using Qwen.

Reuses everything except the model provider:
  - prompt:   gui_rewalk.src.config.prompt.STATE_UNSEEN_CANDIDATES_PROMPT
  - mapping:  gui_rewalk.src.core.graph.traversal._map_llm_candidates_to_framework
  - parser:   tools.element_explorer._safe_parse_json

Output schema is identical to llm_unseen_candidates.json so downstream comparison /
visualisation scripts work with just a --filename flag.

Usage:
  python tools/rerun_vlm_qwen.py                    # default: result_logs_0427_v3
  python tools/rerun_vlm_qwen.py --model qwen-vl-plus
  python tools/rerun_vlm_qwen.py --run <path-to-Doubao/0>
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

from PIL import Image  # noqa: E402

from gui_rewalk.src.config.prompt import STATE_UNSEEN_CANDIDATES_PROMPT  # noqa: E402
from gui_rewalk.src.core.graph.traversal import _map_llm_candidates_to_framework  # noqa: E402
from element_explorer import _safe_parse_json  # noqa: E402


DEFAULT_RUN = REPO_ROOT / "result_logs_0427_v3" / "gen_data" / "Doubao" / "0"
DEFAULT_MODEL = "qwen3-vl-plus"
OUT_FILENAME_PLAIN = "llm_unseen_candidates_qwen.json"
OUT_FILENAME_DEMO = "llm_unseen_candidates_qwen_demo.json"


def _img_to_b64_and_scale(path: Path, target_width: int) -> tuple[str, float, int, int]:
    """Open image, resize to target_width preserving aspect ratio, return base64 + scale.

    `scale` = original_width / target_width, used later to convert VLM output
    (in resized-image pixel space or in 1000-space) back to the original
    coordinate system.
    """
    img = Image.open(path).convert("RGB")
    orig_w, orig_h = img.size
    if target_width and 0 < target_width < orig_w:
        new_h = int(round(orig_h * target_width / orig_w))
        img = img.resize((target_width, new_h))
    new_w, new_h = img.size
    scale = orig_w / new_w
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode(), scale, new_w, new_h


def _scale_framework(framework: List[Dict[str, Any]], inv_scale: float) -> List[Dict[str, Any]]:
    """Scale framework bbox values down by inv_scale (= new_w/orig_w)."""
    out = []
    for fw in framework:
        bb = fw.get("bbox", {})
        out.append({
            **fw,
            "bbox": {
                "x": int(round(bb.get("x", 0) * inv_scale)),
                "y": int(round(bb.get("y", 0) * inv_scale)),
                "w": int(round(bb.get("w", 0) * inv_scale)),
                "h": int(round(bb.get("h", 0) * inv_scale)),
            },
        })
    return out


def _make_client(api_key: str, base_url: str):
    from openai import OpenAI
    import httpx
    return OpenAI(api_key=api_key, base_url=base_url, http_client=httpx.Client())


def call_qwen(client, model: str, prompt: str, screenshot_b64: str, timeout: int = 300) -> str:
    resp = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{screenshot_b64}"},
                    },
                ],
            }
        ],
        max_tokens=4000,
        temperature=0.3,
        timeout=timeout,
    )
    return resp.choices[0].message.content or ""


def _summary_match_modes(mapped: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {"id": 0, "iou": 0, "none": 0}
    for m in mapped:
        mode = m.get("match_mode", "none")
        out[mode] = out.get(mode, 0) + 1
    return out


def process_node(
    client,
    model: str,
    sid: str,
    run_dir: Path,
    out_filename: str,
    target_width: int,
    force: bool = False,
) -> Optional[Dict[str, int]]:
    node_dir = run_dir / "nodes" / sid
    src_path = node_dir / "llm_unseen_candidates.json"
    out_path = node_dir / out_filename
    shot_path = run_dir / "screenshots" / f"{sid}.png"

    if not src_path.exists() or not shot_path.exists():
        return None
    if out_path.exists() and not force:
        try:
            existing = json.load(open(out_path, encoding="utf-8"))
            return _summary_match_modes(existing.get("llm_unseen_candidates_mapped", []))
        except Exception:
            pass

    src = json.load(open(src_path, encoding="utf-8"))
    framework = src.get("framework_unseen_candidates", [])

    b64, scale, new_w, new_h = _img_to_b64_and_scale(shot_path, target_width)
    orig_w = int(round(new_w * scale))
    orig_h = int(round(new_h * scale))
    inv_scale = 1.0 / scale  # new_w / orig_w

    # Scale framework bbox to the resized image's coord space so prompt + image agree.
    framework_for_prompt = _scale_framework(framework, inv_scale) if scale != 1.0 else framework

    prompt = STATE_UNSEEN_CANDIDATES_PROMPT.format(
        os_type="ubuntu",
        framework_unseen_json=json.dumps(framework_for_prompt, ensure_ascii=False, indent=2),
    )

    t0 = time.time()
    try:
        raw = call_qwen(client, model, prompt, b64)
    except Exception as e:
        print(f"  [{sid[:8]}] API error: {e}")
        return None
    dt = time.time() - t0

    parsed = _safe_parse_json(raw)
    if not parsed:
        print(f"  [{sid[:8]}] failed to parse JSON ({dt:.1f}s). Raw head: {raw[:200]!r}")
        return None

    llm_cands = parsed.get("llm_unseen_candidates", []) or []

    # Qwen outputs bbox in [0,1000] normalized space. Map back to ORIGINAL image pixels.
    sx_back = orig_w / 1000.0
    sy_back = orig_h / 1000.0
    for c in llm_cands:
        bb = c.get("bbox")
        if isinstance(bb, dict):
            c["bbox"] = {
                "x": int(round(bb.get("x", 0) * sx_back)),
                "y": int(round(bb.get("y", 0) * sy_back)),
                "w": int(round(bb.get("w", 0) * sx_back)),
                "h": int(round(bb.get("h", 0) * sy_back)),
            }

    mapped = _map_llm_candidates_to_framework(llm_cands, framework)

    out = {
        "state_id": sid,
        "app_name": src.get("app_name", ""),
        "annotated_screenshot": src.get("annotated_screenshot", ""),
        "framework_unseen_candidates_raw": src.get("framework_unseen_candidates_raw", []),
        "framework_unseen_candidates": framework,
        "duplicate_groups": src.get("duplicate_groups", []),
        "llm_unseen_candidates": llm_cands,
        "llm_unseen_candidates_mapped": mapped,
        "page_summary": parsed.get("page_summary", ""),
        "possible_tasks": parsed.get("possible_tasks", []),
        "needs_scroll": parsed.get("needs_scroll", False),
        "is_external_content": parsed.get("is_external_content", False),
        "has_modal_dialog": parsed.get("has_modal_dialog", False),
        "raw_response": raw,
        "vlm_discovered_elements": src.get("vlm_discovered_elements", []) or [],
        "_meta": {
            "model": model,
            "elapsed_s": round(dt, 2),
            "orig_size": [orig_w, orig_h],
            "resized_to": [new_w, new_h],
            "scale": round(scale, 4),
            "bbox_post_norm_1000": True,
        },
    }
    json.dump(out, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    summary = _summary_match_modes(mapped)
    print(f"  [{sid[:8]}] {dt:5.1f}s  vlm={len(llm_cands):>2}  match: id={summary['id']:>2} iou={summary['iou']:>2} none={summary['none']:>2}  -> {out_filename}")
    return summary


def main(argv: List[str]) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--run", type=Path, default=DEFAULT_RUN)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--force", action="store_true", help="Re-run even if output exists")
    p.add_argument("--api-key", default=os.environ.get("API_KEY"))
    p.add_argument("--api-base", default=os.environ.get("API_BASE_URL"))
    p.add_argument("--resize-width", type=int, default=0,
                   help="Resize screenshot to this width (preserve aspect) before sending to VLM. "
                        "0 = no resize (default). Use 1080 to mimic MobileDemo.")
    p.add_argument("--out-filename", default=None,
                   help="Override output filename. Default: qwen.json (no resize) / qwen_demo.json (with resize).")
    args = p.parse_args(argv)

    if not args.api_key or not args.api_base:
        print("ERROR: need API_KEY and API_BASE_URL (env or --api-key/--api-base)")
        return 2

    if args.out_filename:
        out_filename = args.out_filename
    else:
        out_filename = OUT_FILENAME_DEMO if args.resize_width > 0 else OUT_FILENAME_PLAIN

    client = _make_client(args.api_key, args.api_base)

    nodes_dir = args.run / "nodes"
    sids = sorted(p.name for p in nodes_dir.iterdir() if p.is_dir())
    print(f"Run: {args.run}")
    print(f"Model: {args.model}  Endpoint: {args.api_base}")
    print(f"Resize width: {args.resize_width or 'no resize'}")
    print(f"Output filename: {out_filename}")
    print(f"Candidate nodes: {len(sids)}")
    print()

    totals = {"id": 0, "iou": 0, "none": 0}
    n_done = 0
    for sid in sids:
        s = process_node(
            client,
            args.model,
            sid,
            args.run,
            out_filename=out_filename,
            target_width=args.resize_width,
            force=args.force,
        )
        if s is None:
            continue
        for k, v in s.items():
            totals[k] = totals.get(k, 0) + v
        n_done += 1

    total_mapped = sum(totals.values())
    print()
    print(f"Done: {n_done} nodes")
    if total_mapped:
        print(f"Aggregate mapping: id={totals['id']}  iou={totals['iou']}  "
              f"none={totals['none']} ({100 * totals['none'] / total_mapped:.1f}% un-grounded)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
