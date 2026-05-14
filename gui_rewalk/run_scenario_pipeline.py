"""
End-to-end scenario pipeline:
  1. Load traversal graph
  2. Generate scenarios (bottom-up: atoms → chains → branches → compose)
  3. Execute scenarios in VM (real screenshots + actions)
  4. Export to mobilebenchmark format

Usage:
  conda activate guiwalk
  set PYTHONPATH=C:/Users/Admin/Desktop/GUI agent/GUI-ReWalk
  python gui_rewalk/run_scenario_pipeline.py \
    --graph_path result/gen_data/Doubao/graphs/0_graph.json \
    --node_dir result/gen_data/Doubao/0/nodes \
    --output_dir result_data \
    --num_tasks 10
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

import dotenv
dotenv.load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("scenario_pipeline")


def parse_args():
    p = argparse.ArgumentParser(description="Scenario-driven trajectory collector")
    p.add_argument("--graph_path", type=str,
                   default="result/gen_data/Doubao/graphs/0_graph.json")
    p.add_argument("--node_dir", type=str,
                   default="result/gen_data/Doubao/0/nodes")
    p.add_argument("--output_dir", type=str, default="result_data")
    p.add_argument("--num_tasks", type=int, default=10)
    p.add_argument("--min_conditional", type=int, default=3)
    p.add_argument("--max_steps_per_scenario", type=int, default=30)
    # VM
    p.add_argument("--path_to_vm", type=str,
                   default="OSWorld/vmware_vm_data/Ubuntu0/Ubuntu0.vmx")
    p.add_argument("--vm_provider", type=str, default="vmware",
                   choices=["vmware", "virtualbox"])
    p.add_argument("--headless", action="store_true")
    p.add_argument("--screen_width", type=int, default=1920)
    p.add_argument("--screen_height", type=int, default=1080)
    # LLM
    p.add_argument("--use_ark", action="store_true", default=True)
    p.add_argument("--model", type=str, default="Doubao")
    p.add_argument("--model_version", type=str, default="doubao-seed-1-8-251228")
    p.add_argument("--max_tokens", type=int, default=4000)
    p.add_argument("--action_space", type=str, default="gen_data")
    p.add_argument("--observation_type", type=str, default="screenshot")
    p.add_argument("--enable_thinking", action="store_true", default=False)
    p.add_argument("--max_trajectory_length", type=int, default=50)
    # OCR
    p.add_argument("--ocr_model_path", type=str,
                   default="gui_rewalk/src/utils/ocr/weights/icon_detect/model.pt")
    # Skip execution (generate-only mode)
    p.add_argument("--generate_only", action="store_true",
                   help="Only generate scenarios, skip VM execution")
    return p.parse_args()


def main():
    args = parse_args()
    t0 = time.time()

    # ── 1. Load graph ────────────────────────────────────────────────
    logger.info("Loading graph from %s", args.graph_path)
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    graph = StateGraph.load(args.graph_path)
    logger.info("Graph: %d nodes, %d edges",
                graph.graph.number_of_nodes(), graph.graph.number_of_edges())

    # ── 2. Generate scenarios ────────────────────────────────────────
    logger.info("=== Phase: Scenario Generation ===")
    from gui_rewalk.src.core.scenario.task_atom_extractor import TaskAtomExtractor
    from gui_rewalk.src.core.scenario.subtask_chain_builder import SubtaskChainBuilder
    from gui_rewalk.src.core.scenario.branch_node_finder import BranchNodeFinder
    from gui_rewalk.src.core.scenario.task_composer import TaskComposer

    # LLM wrapper (text + image) — used for both VLM supplement and rewriting
    from volcenginesdkarkruntime import Ark

    class ArkLLM:
        """LLM wrapper for scenario composition (text + image)."""
        def __init__(self):
            self.client = Ark(
                api_key=os.environ.get("API_KEY"),
                base_url=os.environ.get("API_BASE_URL"),
            )
            self.model = os.environ.get("ARK_MODEL", "doubao-seed-1-8-251228")

        def predict_mm(self, prompt, images=None):
            import base64
            import numpy as np
            from PIL import Image as PILImage
            from io import BytesIO

            content = [{"type": "text", "text": prompt}]
            if images:
                for img in images:
                    if isinstance(img, np.ndarray):
                        pil_img = PILImage.fromarray(img)
                        buf = BytesIO()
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
                timeout=120,
            )
            text = resp.choices[0].message.content
            pt = resp.usage.prompt_tokens if resp.usage else 0
            ct = resp.usage.completion_tokens if resp.usage else 0
            return text, pt, ct, False

    rewrite_agent = ArkLLM()

    ext = TaskAtomExtractor(graph, args.node_dir, agent=rewrite_agent)
    atoms = ext.extract_all()

    builder = SubtaskChainBuilder(graph, ext, atoms)
    chains = builder.build_chains()

    finder = BranchNodeFinder(graph, args.node_dir, ext.page_names, ext.nav_uids)
    branches = finder.find_branches()

    composer = TaskComposer(chains, branches, agent=rewrite_agent, app_name=graph.app_name)
    scenarios = composer.compose(
        num_tasks=args.num_tasks,
        min_conditional=args.min_conditional,
    )

    logger.info("Generated %d scenarios", len(scenarios))
    for sc in scenarios:
        logger.info("  %s [%s] %d steps: %s",
                     sc.scenario_id, sc.task_structure,
                     len(sc.steps), sc.instruction[:80])

    # Save raw scenarios for reference
    os.makedirs(args.output_dir, exist_ok=True)
    raw_path = os.path.join(args.output_dir, "scenarios_raw.json")
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump([{
            "scenario_id": sc.scenario_id,
            "task_structure": sc.task_structure,
            "instruction": sc.instruction,
            "steps": [{"step_number": s.step_number,
                        "instruction": s.low_level_instruction,
                        "action_type": s.action_type,
                        "target_page": s.target_page}
                       for s in sc.steps],
            "apps_involved": sc.apps_involved,
            "covers_pages": sc.covers_pages,
        } for sc in scenarios], f, indent=2, ensure_ascii=False)
    logger.info("Raw scenarios saved to %s", raw_path)

    if args.generate_only:
        logger.info("--generate_only set, skipping VM execution")
        logger.info("Total time: %.1fs", time.time() - t0)
        return

    # ── 3. Execute in VM ─────────────────────────────────────────────
    logger.info("=== Phase: VM Execution ===")
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    from gui_rewalk.env.gui_detector import GUIDecorator
    from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
    from gui_rewalk.src.core.scenario.graph_supplement import GraphSupplement
    from gui_rewalk.src.core.scenario.feature_inventory import FeatureInventory

    agent = GUIGenAgent(
        model=args.model,
        model_version=args.model_version,
        max_tokens=args.max_tokens,
        top_p=0.9,
        temperature=0.7,
        action_space=args.action_space,
        observation_type=args.observation_type,
        enable_ocr=True,
        max_trajectory_length=args.max_trajectory_length,
        max_retry=3,
        enable_thinking=args.enable_thinking,
        use_ark=args.use_ark,
    )

    env = _get_env(args, agent)
    ocr = GUIDecorator(
        args.ocr_model_path,
        BOX_TRESHOLD=0.05, device="cpu", yolo_print=False,
    )

    # Graph supplement setup
    inventory = FeatureInventory()
    inventory.load_graph(args.graph_path, graph.app_name)
    inventory.build_inventory()

    graphs = {graph.app_name: graph}
    supplement = GraphSupplement(graphs, inventory)

    screenshot_dir = os.path.join(args.output_dir, "raw_screenshots")
    enrichment_dir = os.path.join(args.output_dir, "enrichments")
    os.makedirs(screenshot_dir, exist_ok=True)

    # Graph enricher: compares execution screenshots with graph nodes
    from gui_rewalk.src.core.scenario.graph_enricher import GraphEnricher
    enricher = GraphEnricher(
        graphs=graphs,
        node_dir=args.node_dir,
        enrichment_dir=enrichment_dir,
        agent=agent,
    )

    executor = ScenarioExecutor(
        agent=agent,
        env=env,
        ocr=ocr,
        supplement=supplement,
        screenshot_dir=screenshot_dir,
        max_steps_per_scenario=args.max_steps_per_scenario,
        default_app=graph.app_name,
    )
    executor.enricher = enricher  # attach enricher

    try:
        exec_results = executor.execute_all(scenarios)

        # Save raw execution results
        executor.save_results(os.path.join(args.output_dir, "exec_results.json"))

        # Save enrichment data and updated graph
        enricher.save_enrichments(
            os.path.join(args.output_dir, "enrichments.json"))
        supplement.save_all_graphs(
            os.path.join(args.output_dir, "graphs"))
        logger.info("Graph enrichment: %s", enricher.summary)

        # ── 4. Export to benchmark format ────────────────────────────────
        logger.info("=== Phase: Export ===")
        from gui_rewalk.src.core.scenario.export_benchmark import export_from_trajectories

        export_from_trajectories(exec_results, args.output_dir)

        # ── Summary ──────────────────────────────────────────────────────
        elapsed = time.time() - t0
        success = sum(1 for r in exec_results if r.get("scenario_success"))
        total_steps = sum(len(r.get("trajectory", [])) for r in exec_results)
        logger.info("=" * 60)
        logger.info("Pipeline complete in %.0fs", elapsed)
        logger.info("  Scenarios: %d generated, %d/%d executed successfully",
                    len(scenarios), success, len(exec_results))
        logger.info("  Total trajectory steps: %d", total_steps)
        logger.info("  Output: %s/", args.output_dir)
        logger.info("=" * 60)
    finally:
        logger.info("Cleaning up snapshots...")
        executor.cleanup_snapshots()
        logger.info("Closing VM environment...")
        env.close()
        logger.info("VM environment closed.")


def _get_env(args, agent):
    """Create desktop environment (same as run_random_walker.py)."""
    if args.vm_provider == "vmware":
        from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
        return DesktopGUIGenEnv(
            provider_name=args.vm_provider,
            path_to_vm=args.path_to_vm,
            action_space=agent.action_space,
            screen_size=(args.screen_width, args.screen_height),
            headless=args.headless,
            require_a11y_tree=True,
            os_type="Ubuntu",
        )
    else:
        raise ValueError(f"Unsupported vm_provider: {args.vm_provider}")


if __name__ == "__main__":
    main()
