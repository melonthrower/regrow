"""独立的 capability 合成入口（D19 会话新增）。

从遍历产出的 node artifacts 合成每页的「应用功能」(page_capabilities.json)，
作为指令采集(capability → 指令 → 执行)的前置。纯离线，用 Qwen，不碰模拟器，
可与遍历并行。

用法:
  export DASHSCOPE_API_KEY=...   # 或 source server_env.sh
  python gui_rewalk/run_capability_synth.py \
      --graph_path result_android_d18_verify/gen_data/Qwen/graphs/0_graph.json \
      --node_dir   result_android_d18_verify/gen_data/Qwen/0/nodes
"""
import argparse
import logging
import os
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "gui_rewalk")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("capability_synth")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph_path", required=True)
    ap.add_argument("--node_dir", required=True)
    ap.add_argument("--model", default="Qwen")
    ap.add_argument("--model_version", default="qwen3.7-plus")
    ap.add_argument("--use_ark", action="store_true",
                    help="用火山ARK(Doubao,桌面);默认False走DashScope(Qwen,移动端)")
    ap.add_argument("--force", action="store_true",
                    help="忽略已有 page_capabilities.json 缓存,强制重新合成")
    ap.add_argument("--limit", type=int, default=0,
                    help="只合成前 N 个 a11y 节点(0=全部),用于冒烟")
    args = ap.parse_args()

    from gui_rewalk.src.core.graph.state_graph import StateGraph
    from gui_rewalk.src.core.scenario.capability_synthesizer import (
        CapabilitySynthesizer)
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent

    graph = StateGraph.load(args.graph_path)
    logger.info("Graph: %d nodes", graph.graph.number_of_nodes())

    # Qwen via DashScope compatible-mode (use_ark=False). predict_mm provides
    # the (text, [image]) -> (resp, ...) surface CapabilitySynthesizer needs.
    agent = GUIGenAgent(
        model=args.model, model_version=args.model_version,
        max_tokens=8000, top_p=0.9, temperature=0.4,
        action_space="gen_data", observation_type="screenshot",
        enable_ocr=False, max_trajectory_length=0, max_retry=2,
        enable_thinking=False, use_ark=args.use_ark)

    synth = CapabilitySynthesizer(args.node_dir, agent=agent)

    # Nodes worth synthesizing. The synthesizer is SCREENSHOT-driven (VLM looks at
    # node_dir/<id>/screenshot.png + an element list from elements.json; grounding
    # element_ids are optional — it can describe a control's visual position from
    # the screenshot alone). So pure-VISUAL nodes (state_type="visual", a11y-free
    # traversal) are equally synthesizable — they have the same screenshot.png +
    # elements.json. Accept both; only state-less/transient nodes are skipped.
    node_ids = [n for n, d in graph.graph.nodes(data=True)
                if d.get("state_type") in ("a11y", "visual")]
    if args.limit:
        node_ids = node_ids[:args.limit]
    logger.info("Synthesizing capabilities for %d a11y nodes...", len(node_ids))

    caps = synth.synthesize_all(node_ids, force=args.force)
    logger.info("Done: %d nodes got page_capabilities.json", len(caps))
    # quick sanity: count total capabilities
    total = sum(len(getattr(pc, "capabilities", []) or []) for pc in caps.values())
    logger.info("Total capabilities synthesized: %d", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
