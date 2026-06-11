"""Run trajectory collection: load composed scenarios, execute in the VM.

Reuses the exact VM/executor setup from run_scenario_pipeline.py, but feeds it
the scenarios produced by tools/compose_instructions.py instead of the old
TaskComposer.

Models: Qwen/DashScope for both instruction (already done) and VM element
selection (use_ark=False).

Usage:
  export PYTHONPATH='.;OSWorld'
  export DASHSCOPE_API_KEY='...'
  python.exe tools/run_collection.py --limit 2            # smoke: first 2
  python.exe tools/run_collection.py --ids SETTING-006    # specific scenario(s)
"""
import argparse
import json
import logging
import os
import time

import dotenv
dotenv.load_dotenv()

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s  %(message)s",
                    datefmt="%H:%M:%S")
logger = logging.getLogger("collection")

COMPOSED = "result_setting_qwen_0603_noopfix/composed_scenarios.json"
GRAPH = "result_setting_qwen_0603_noopfix/gen_data/Qwen/graphs/0_graph.json"
NODE_DIR = "result_setting_qwen_0603_noopfix/gen_data/Qwen/0/nodes"


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--composed", default=COMPOSED)
    p.add_argument("--graph_path", default=GRAPH)
    p.add_argument("--node_dir", default=NODE_DIR)
    p.add_argument("--output_dir", default="result_setting_qwen_0603_noopfix/collection")
    p.add_argument("--limit", type=int, default=0, help="run first N scenarios (0=all)")
    p.add_argument("--ids", nargs="*", default=None, help="run only these scenario_ids")
    p.add_argument("--lang", default="en", choices=["en", "zh"],
                   help="which instruction language to execute")
    # VM
    p.add_argument("--path_to_vm",
                   default="OSWorld/vmware_vm_data/Ubuntu0/Ubuntu0.vmx")
    p.add_argument("--vm_provider", default="vmware",
                   help="vmware | custom (custom = direct-connect to a host "
                        "already running the OSWorld server, no VM)")
    p.add_argument("--custom_vm_ip", default="127.0.0.1",
                   help="custom provider: host running the OSWorld server")
    p.add_argument("--custom_vm_port", type=int, default=5000,
                   help="custom provider: OSWorld server port")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--screen_width", type=int, default=1920)
    p.add_argument("--screen_height", type=int, default=1080)
    # model (Qwen)
    p.add_argument("--model", default="Qwen")
    p.add_argument("--model_version", default="qwen3.7-plus")
    p.add_argument("--max_tokens", type=int, default=4000)
    p.add_argument("--action_space", default="gen_data")
    p.add_argument("--observation_type", default="screenshot")
    p.add_argument("--max_trajectory_length", type=int, default=50)
    p.add_argument("--max_steps_per_scenario", type=int, default=30)
    p.add_argument("--ocr_model_path",
                   default="OmniParser/weights/icon_detect/model.pt")
    p.add_argument("--skip_ocr", action="store_true",
                   help="Skip OCR decorator initialization when using a11y/graph-grounded execution")
    p.add_argument("--graph_grounded_actions", action="store_true")
    p.add_argument("--no_ocr_agent", action="store_true",
                   help="also disable enable_ocr in the agent (pairs with "
                        "--skip_ocr to avoid torch/ultralytics deps)")
    return p.parse_args()


def to_scenario(d, lang):
    """Convert a composed-scenario dict into a Scenario dataclass object."""
    from gui_rewalk.src.core.scenario.scenario_generator import (
        Scenario, ScenarioStep)
    steps = []
    for s in d["steps"]:
        steps.append(ScenarioStep(
            step_number=s["step_number"],
            node_id=d["scenario_id"],
            app_name="setting",
            low_level_instruction=s["low_level_instruction"],
            action_type=s.get("action_type", "CLICK"),
            target_page=s.get("target_page", ""),
            graph_node_id=s.get("graph_node_id", ""),
            element_id=s.get("element_id", ""),
            element_name=s.get("element_name", ""),
            control_label=s.get("control_label", ""),
            current_value=s.get("current_value", ""),
            candidate_values=s.get("candidate_values", []),
            function_scope=s.get("function_scope", "node-local"),
        ))
    instr = d.get(f"instruction_{lang}") or d.get("instruction_en", "")
    return Scenario(
        scenario_id=d["scenario_id"],
        task_structure=d.get("task_structure", "sequential"),
        instruction=instr,
        steps=steps,
        apps_involved=d.get("apps_involved", ["setting"]),
        covers_pages=d.get("covers_pages", []),
        estimated_actions=len(steps),
        metadata={"features": d.get("features"), "targets": d.get("targets")},
    )


def main():
    args = parse_args()
    t0 = time.time()

    raw = json.load(open(args.composed, encoding="utf-8"))
    if args.ids:
        raw = [d for d in raw if d["scenario_id"] in set(args.ids)]
    if args.limit:
        raw = raw[:args.limit]
    scenarios = [to_scenario(d, args.lang) for d in raw]
    logger.info("Loaded %d scenarios to execute", len(scenarios))
    for sc in scenarios:
        logger.info("  %s [%s] %d steps: %s", sc.scenario_id,
                    sc.task_structure, len(sc.steps), sc.instruction[:70])

    # ── VM + executor setup (mirrors run_scenario_pipeline.py) ──
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    graph = StateGraph.load(args.graph_path)

    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
    from gui_rewalk.src.core.scenario.graph_supplement import GraphSupplement
    from gui_rewalk.src.core.scenario.feature_inventory import FeatureInventory

    agent = GUIGenAgent(
        model=args.model, model_version=args.model_version,
        max_tokens=args.max_tokens, top_p=0.9, temperature=0.7,
        action_space=args.action_space, observation_type=args.observation_type,
        enable_ocr=not args.no_ocr_agent,
        max_trajectory_length=args.max_trajectory_length,
        max_retry=3, enable_thinking=False, use_ark=False,
    )

    from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
    env_kwargs = dict(
        provider_name=args.vm_provider,
        action_space=agent.action_space,
        screen_size=(args.screen_width, args.screen_height),
        headless=args.headless, require_a11y_tree=True, os_type="Ubuntu",
    )
    if args.vm_provider == "custom":
        # direct-connect: the desktop IS the target host already running the
        # OSWorld server; no VM to boot, no snapshots.
        env_kwargs["custom_vm_ip"] = args.custom_vm_ip
        env_kwargs["custom_vm_port"] = args.custom_vm_port
        logger.info("custom provider -> %s:%d (no VM)",
                    args.custom_vm_ip, args.custom_vm_port)
    else:
        env_kwargs["path_to_vm"] = args.path_to_vm
    env = DesktopGUIGenEnv(**env_kwargs)
    if args.skip_ocr:
        ocr = None
    else:
        from gui_rewalk.env.gui_detector import GUIDecorator
        ocr = GUIDecorator(args.ocr_model_path, BOX_TRESHOLD=0.05,
                           device="cpu", yolo_print=False)

    inventory = FeatureInventory()
    inventory.load_graph(args.graph_path, graph.app_name)
    inventory.build_inventory()
    graphs = {graph.app_name: graph}
    supplement = GraphSupplement(graphs, inventory)

    screenshot_dir = os.path.join(args.output_dir, "raw_screenshots")
    os.makedirs(screenshot_dir, exist_ok=True)

    executor = ScenarioExecutor(
        agent=agent, env=env, ocr=ocr, supplement=supplement,
        screenshot_dir=screenshot_dir,
        max_steps_per_scenario=args.max_steps_per_scenario,
        default_app=graph.app_name,
        graph_grounded_actions=args.graph_grounded_actions,
    )

    logger.info("=== Executing %d scenarios in VM ===", len(scenarios))
    exec_results = executor.execute_all(scenarios)

    os.makedirs(args.output_dir, exist_ok=True)
    out_path = os.path.join(args.output_dir, "exec_results.json")
    json.dump(exec_results, open(out_path, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2, default=str)

    elapsed = time.time() - t0
    ok = sum(1 for r in exec_results if r.get("scenario_success"))
    total_steps = sum(len(r.get("trajectory", [])) for r in exec_results)
    logger.info("=" * 56)
    logger.info("Collection done in %.0fs", elapsed)
    logger.info("  %d/%d scenarios succeeded, %d trajectory steps",
                ok, len(exec_results), total_steps)
    logger.info("  results: %s", out_path)
    logger.info("=" * 56)

    try:
        executor.cleanup_snapshots()
    except Exception:
        pass
    try:
        env.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()
