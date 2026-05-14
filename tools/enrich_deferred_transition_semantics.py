from __future__ import annotations

import argparse
from pathlib import Path

from gui_rewalk.env.gui_gen_agent import GUIGenAgent
from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.graph.traversal import _get_transition_analysis


def _read_bytes(path_value: str, graph_path: Path) -> bytes | None:
    if not path_value:
        return None
    path = Path(path_value)
    candidates = [path]
    if not path.is_absolute():
        candidates.append((graph_path.parent / path).resolve())
        candidates.append((Path.cwd() / path).resolve())
    for candidate in candidates:
        if candidate.exists():
            return candidate.read_bytes()
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fill deferred graph transition semantic descriptions offline."
    )
    parser.add_argument("--graph", required=True, help="Path to *_graph.json")
    parser.add_argument("--out", default="", help="Output graph path. Defaults to in-place update.")
    parser.add_argument("--model", required=True)
    parser.add_argument("--model_version", required=True)
    parser.add_argument("--use_ark", action="store_true")
    parser.add_argument("--enable_thinking", action="store_true")
    parser.add_argument("--max_tokens", type=int, default=1500)
    parser.add_argument("--top_p", type=float, default=0.9)
    parser.add_argument("--temperature", type=float, default=1.0)
    parser.add_argument("--limit", type=int, default=0, help="Max deferred edges to enrich; 0 means all.")
    args = parser.parse_args()

    graph_path = Path(args.graph).resolve()
    out_path = Path(args.out).resolve() if args.out else graph_path
    graph = StateGraph.load(str(graph_path))
    agent = GUIGenAgent(
        model=args.model,
        model_version=args.model_version,
        max_tokens=args.max_tokens,
        top_p=args.top_p,
        temperature=args.temperature,
        action_space="gen_data",
        observation_type="screenshot",
        enable_ocr=True,
        max_trajectory_length=0,
        max_retry=3,
        enable_thinking=args.enable_thinking,
        use_ark=args.use_ark,
    )

    enriched = 0
    skipped = 0
    for src, dst, data in list(graph.graph.edges(data=True)):
        if args.limit and enriched >= args.limit:
            break
        if not data.get("semantic_deferred"):
            continue
        before = _read_bytes(str(data.get("before_screenshot_path", "")), graph_path)
        after = _read_bytes(str(data.get("after_screenshot_path", "")), graph_path)
        if not before or not after:
            skipped += 1
            continue
        label = data.get("element_label", "") or "transition"
        desc, _can_continue, page_desc, _pt, _ct, _matched = _get_transition_analysis(
            agent,
            before,
            after,
            label,
            graph.app_name,
            next_element=None,
        )
        data["semantic_description"] = desc or label
        data["semantic_deferred"] = False
        if page_desc:
            data["page_description"] = page_desc
            if dst in graph.graph:
                graph.graph.nodes[dst]["page_description"] = page_desc
        enriched += 1
        print(f"[{enriched}] {src[:8]} -> {dst[:8]}: {data['semantic_description']}")

    graph.save(str(out_path))
    print(f"Saved {out_path}; enriched={enriched}, skipped={skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
