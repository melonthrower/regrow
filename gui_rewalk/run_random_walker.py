# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
from gui_rewalk.env.gui_gen_agent import GUIGenAgent
from gui_rewalk.env.gui_detector import GUIDecorator
from gui_rewalk.src.core.random_walker.walker import execute_random_actions
from gui_rewalk.src.config.config import setup_environment
from gui_rewalk.src.core.reward_evaluator import evaluate_random_walker_trajectory
from gui_rewalk.src.utils.static_token import sum_tokens
from gui_rewalk.src.utils.argparser import get_config
from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.graph.traversal import execute_graph_exploration, launch_app, wait_for_app, startup_reset_app
from gui_rewalk.src.core.graph.trajectory_composer import compose_trajectories, format_trajectory_for_output
from gui_rewalk.src.config.config import APP_BINARY_MAP
import argparse
import datetime
import json
import traceback
import logging
import os
import sys
import time

os.makedirs("logs", exist_ok=True)
logger = logging.getLogger()
logger.setLevel(logging.DEBUG)

datetime_str: str = datetime.datetime.now().strftime("%Y%m%d@%H%M%S")

file_handler = logging.FileHandler(
    os.path.join("logs", "normal-{:}.log".format(datetime_str)), encoding="utf-8"
)
debug_handler = logging.FileHandler(
    os.path.join("logs", "debug-{:}.log".format(datetime_str)), encoding="utf-8"
)
stdout_handler = logging.StreamHandler(sys.stdout)
sdebug_handler = logging.FileHandler(
    os.path.join("logs", "sdebug-{:}.log".format(datetime_str)), encoding="utf-8"
)

file_handler.setLevel(logging.INFO)
debug_handler.setLevel(logging.DEBUG)
stdout_handler.setLevel(logging.INFO)
sdebug_handler.setLevel(logging.DEBUG)

formatter = logging.Formatter(
    fmt="\x1b[1;33m[%(asctime)s \x1b[31m%(levelname)s \x1b[32m%(module)s/%(lineno)d-%(processName)s\x1b[1;33m] \x1b[0m%(message)s"
)
file_handler.setFormatter(formatter)
debug_handler.setFormatter(formatter)
stdout_handler.setFormatter(formatter)
sdebug_handler.setFormatter(formatter)

stdout_handler.addFilter(logging.Filter("desktopenv"))
sdebug_handler.addFilter(logging.Filter("desktopenv"))

logger.addHandler(file_handler)
logger.addHandler(debug_handler)
logger.addHandler(stdout_handler)
logger.addHandler(sdebug_handler)
#  }}} Logger Configs #

logger = logging.getLogger("desktopenv.experiment")


def get_desktop_env(cfg_args, agent):
    if cfg_args.vm_provider in {"vmware", "docker"}:
        return DesktopGUIGenEnv(
        provider_name=cfg_args.vm_provider,
        path_to_vm=cfg_args.path_to_vm,
        action_space=agent.action_space,
        screen_size=(cfg_args.screen_width, cfg_args.screen_height),
        headless=cfg_args.headless,
        require_a11y_tree=True,
        os_type = "Ubuntu",
    )
    elif cfg_args.vm_provider == "android":
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        from gui_rewalk.src.config.config import (
            ANDROID_DEFAULT_AVD,
            ANDROID_DEFAULT_CONSOLE_PORT,
            ANDROID_DEFAULT_GRPC_PORT,
            ANDROID_STATUS_BAR_CROP_PX,
            ANDROID_NAV_BAR_CROP_PX,
            android_package_aliases,
        )
        from gui_rewalk.src.core.graph import state_graph as _sg
        # Android 截图顶部状态栏（时钟/电量）是动态内容，参与 pHash 会把
        # 同一页面拆成多个节点；底部手势条同理。
        _sg.set_visual_crop(ANDROID_STATUS_BAR_CROP_PX, ANDROID_NAV_BAR_CROP_PX)
        avd_name = getattr(cfg_args, "avd_name", "") or ANDROID_DEFAULT_AVD
        return AndroidGUIGenEnv(
            avd_name=avd_name,
            console_port=getattr(cfg_args, "android_console_port", ANDROID_DEFAULT_CONSOLE_PORT),
            grpc_port=getattr(cfg_args, "android_grpc_port", ANDROID_DEFAULT_GRPC_PORT),
            action_space=agent.action_space,
            headless=cfg_args.headless,
            require_a11y_tree=True,
            package_aliases=android_package_aliases(),
        )
    else:
        raise ValueError(f"Unsupported vm_provider: {cfg_args.vm_provider}")

def test(args: argparse.Namespace,) -> None:
    logger.info("Args: %s", args)

    agent = GUIGenAgent(
            model=args.model,
            model_version=args.model_version,  
            max_tokens=args.max_tokens,
            top_p=args.top_p,
            temperature=args.temperature,
            action_space=args.action_space,
            observation_type=args.observation_type,
            enable_ocr=True,
            max_trajectory_length=args.max_trajectory_length,
            max_retry=3,
            enable_thinking=args.enable_thinking,
            use_ark=args.use_ark
        )

    env = get_desktop_env(args, agent)
    
    ocr = GUIDecorator(args.ocr_model_path, BOX_TRESHOLD = 0.05, device = 'cpu', yolo_print=False)
    
    result_dir = os.path.join(
        args.result_dir,
        args.action_space,
        args.model
    )
    os.makedirs(result_dir, exist_ok=True)

    # Validate --app_name against APP_BINARY_MAP (desktop) / APP_PACKAGE_MAP (android)
    from gui_rewalk.src.config.config import APP_PACKAGE_MAP
    if args.app_name and args.app_name not in APP_BINARY_MAP and args.app_name not in APP_PACKAGE_MAP:
        logger.warning(
            "--app_name '%s' not in APP_BINARY_MAP/APP_PACKAGE_MAP. Known apps: %s",
            args.app_name,
            ", ".join(list(APP_BINARY_MAP.keys()) + list(APP_PACKAGE_MAP.keys())),
        )

    example_json_path = os.path.join(result_dir, "example.json")
    if not os.path.exists(example_json_path):
        default_app = args.app_name or "Unknown App"
        example_content = [{"task_id": f"{i}", "app_name": default_app} for i in range(args.task_num)]
        with open(example_json_path, 'w', encoding='utf-8') as f:
            json.dump(example_content, f, ensure_ascii=False, indent=4)
    aw_instructions = json.load(open(example_json_path, "r"))

    # 执行任务
    trajectorys = []
    time_list = []
    for task_item in aw_instructions:
        screenshot_dir = os.path.join(result_dir, task_item["task_id"], "screenshots")
        os.makedirs(screenshot_dir, exist_ok=True)
        
        show_task_stats(aw_instructions) # 显示total task，annotation tasks
        time_start = time.time()

        if "random_actions" in task_item:
            if args.resume_graph and args.exploration_mode == "graph":
                logger.info(
                    "Task %s has existing random_actions, but --resume_graph is enabled. Continuing graph-level exploration...",
                    task_item["task_id"],
                )
            elif args.dfs_only_debug and args.exploration_mode == "graph":
                logger.info(
                    "Task %s has existing random_actions, but --dfs_only_debug is enabled in graph mode. Continuing DFS validation run...",
                    task_item["task_id"],
                )
            elif args.force_rerun:
                logger.info(
                    "Task %s has existing random_actions, but --force_rerun is enabled. Re-running and overwriting...",
                    task_item["task_id"],
                )
                task_item.pop("random_actions", None)
                task_item.pop("evaluation_result", None)
                task_item.pop("prompt_token_cost", None)
                task_item.pop("completion_token_cost", None)
                task_item.pop("time", None)
                task_item.pop("task_fail", None)
            else:
                trajectorys = trajectorys + task_item["random_actions"]["trajectory"]
                print(f"Task {task_item['task_id']} already has random actions, skipping...")
                continue
        
        try:
            random_results = None

            runtime_logger = setup_logger(result_dir)
            agent.reset(runtime_logger)
            env.reset()
            if args.vm_provider != "android":
                time.sleep(60) # Wait for the environment to be ready
            env.controller.start_recording()
            
            # logger.info("初始化..点击取消系统软件更新")
            # init_action = {"action_type": "CLICK", "parameters": {"button": "left", "x": 1299, "y": 479}}
            # env.controller.execute_action(init_action)
            time.sleep(2)

            # ── Auto-launch app if --app_name is specified ───────────
            app_name = args.app_name or task_item.get("app_name", "Unknown App")
            if args.app_name:
                # Use startup_reset_app (kill → clear cache → relaunch) so the
                # initial page after VM boot matches what is seen after every
                # subsequent hard-reset rollback during exploration.
                logger.info("Startup-resetting app '%s' on VM...", app_name)
                if not startup_reset_app(env, app_name):
                    logger.warning("App '%s' did not appear within timeout — continuing anyway", app_name)
                time.sleep(2)

            obs = env._get_obs()

            if args.exploration_mode == "graph":
                # ── Graph-based exploration (D7) ─────────────────────────
                graph_dir = os.path.join(result_dir, "graphs")
                os.makedirs(graph_dir, exist_ok=True)
                graph_save_path = os.path.join(graph_dir, f"{task_item['task_id']}_graph.json")
                node_artifact_dir = os.path.join(result_dir, task_item["task_id"], "nodes")

                logger.info("Starting graph exploration for '%s'", app_name)
                graph = execute_graph_exploration(
                    agent=agent,
                    env=env,
                    ocr=ocr,
                    obs=obs,
                    app_name=app_name,
                    max_states=args.max_graph_states,
                    max_actions=args.max_graph_actions,
                    screenshot_dir=screenshot_dir,
                    graph_save_path=graph_save_path,
                    resume_graph=args.resume_graph,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=args.save_node_artifacts,
                    dfs_only_debug=args.dfs_only_debug,
                    defer_transition_analysis=not args.online_transition_analysis,
                )

                if args.dfs_only_debug or not args.compose_trajectories_after_graph:
                    if args.dfs_only_debug:
                        logger.info("DFS-only debug mode enabled: skipping trajectory composition")
                    else:
                        logger.info(
                            "Graph traversal completed; skipping legacy trajectory composition "
                            "(enable --compose_trajectories_after_graph to run it)"
                        )
                    random_results = {
                        "trajectory": [],
                        "summary": "Graph exploration completed",
                        "graph_path": graph_save_path,
                    }
                    composed = []
                else:
                    # Compose trajectories from graph
                    composed = compose_trajectories(
                        graph=graph,
                        agent=agent,
                        max_path_length=args.max_trajectory_length if args.max_trajectory_length > 0 else 10,
                    )

                    # Format into example.json-compatible output
                    graph_trajectory = []
                    for ct in composed:
                        formatted = format_trajectory_for_output(ct, graph)
                        graph_trajectory.extend(formatted)

                    random_results = {
                        "trajectory": graph_trajectory,
                        "summary": composed[0]["instruction"] if composed else "Graph exploration completed",
                        "graph_path": graph_save_path,
                    }
                    trajectorys = trajectorys + graph_trajectory
                logger.info(
                    "Graph exploration done: %d states, %d edges%s",
                    graph.num_nodes,
                    graph.num_edges,
                    (
                        f", {len(composed)} trajectories"
                        if args.compose_trajectories_after_graph and not args.dfs_only_debug
                        else ""
                    ),
                )

            elif args.exploration_mode == "scenario":
                # ── Scenario-driven online collection ─────────────────
                from gui_rewalk.src.core.scenario.feature_inventory import FeatureInventory
                from gui_rewalk.src.core.scenario.frontier_predictor import FrontierPredictor
                from gui_rewalk.src.core.scenario.scenario_generator import ScenarioGenerator
                from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
                from gui_rewalk.src.core.scenario.graph_supplement import GraphSupplement

                # 1. Load graphs and build feature inventory
                inventory = FeatureInventory()
                graphs = {}
                graph_paths = []
                if args.scenario_graphs:
                    graph_paths = [p.strip() for p in args.scenario_graphs.split(",")]
                else:
                    # Default: look for existing graphs in result_dir
                    graph_dir = os.path.join(result_dir, "graphs")
                    if os.path.isdir(graph_dir):
                        graph_paths = [
                            os.path.join(graph_dir, f)
                            for f in os.listdir(graph_dir)
                            if f.endswith("_graph.json")
                        ]

                for gp in graph_paths:
                    gname = app_name or os.path.basename(gp).replace("_graph.json", "")
                    inventory.load_graph(gp, gname)
                    graphs[gname] = inventory.graphs[gname]

                inventory.build_inventory()
                logger.info("Feature inventory: %s", inventory.get_prompt_summary(max_tokens=500))

                # 2. Frontier prediction (optional)
                frontier_summary = ""
                if not args.skip_frontier_prediction and inventory.get_all_frontier_items():
                    logger.info("Running frontier prediction on %d items...",
                                len(inventory.get_all_frontier_items()))
                    predictor = FrontierPredictor(agent, max_depth=2, batch_size=10)
                    predictions = predictor.predict_all(inventory)
                    frontier_summary = predictor.get_prompt_summary()
                    logger.info("Frontier predictions: %d items", len(predictions))

                # 3. Generate scenarios
                generator = ScenarioGenerator(agent, inventory, frontier_summary)
                scenarios = generator.generate_scenarios(
                    num_scenarios=args.num_scenarios,
                    batch_size=5,
                    min_conditional=args.min_conditional,
                    min_cross_app=args.min_cross_app,
                )
                logger.info("Generated %d scenarios", len(scenarios))

                # Save scenarios
                scenario_path = os.path.join(result_dir, task_item["task_id"], "scenarios.json")
                os.makedirs(os.path.dirname(scenario_path), exist_ok=True)
                with open(scenario_path, "w", encoding="utf-8") as f:
                    json.dump(generator.to_json(), f, indent=2, ensure_ascii=False)

                # 4. Execute scenarios online
                supplement = GraphSupplement(graphs, inventory)
                executor = ScenarioExecutor(
                    agent=agent,
                    env=env,
                    ocr=ocr,
                    supplement=supplement,
                    screenshot_dir=screenshot_dir,
                    max_steps_per_scenario=args.max_steps_per_scenario,
                    max_explore_steps=args.max_explore_steps,
                    default_app=app_name,
                )
                results = executor.execute_all(scenarios)

                # 5. Save results and supplemented graphs
                executor.save_results(
                    os.path.join(result_dir, task_item["task_id"], "scenario_results.json"))
                graph_out_dir = os.path.join(result_dir, "graphs_supplemented")
                supplement.save_all_graphs(graph_out_dir)

                # Build random_results for compatibility
                all_traj = []
                for r in results:
                    all_traj.extend(r["trajectory"])
                random_results = {
                    "trajectory": all_traj,
                    "summary": f"Scenario collection: {len(scenarios)} scenarios, "
                               f"{len(all_traj)} steps, "
                               f"{supplement.stats['new_nodes']} new nodes",
                }
                trajectorys = trajectorys + all_traj
                logger.info(
                    "Scenario collection done: %d scenarios, %d steps, "
                    "%d new nodes, %d new edges",
                    len(scenarios), len(all_traj),
                    supplement.stats["new_nodes"], supplement.stats["new_edges"],
                )

            elif args.exploration_mode == "full_pipeline":
                # ── Full pipeline: graph exploration → scenario generation → execution
                from gui_rewalk.src.core.scenario.feature_inventory import FeatureInventory
                from gui_rewalk.src.core.scenario.scenario_generator import ScenarioGenerator
                from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
                from gui_rewalk.src.core.scenario.graph_supplement import GraphSupplement

                # Phase 1: Graph exploration
                graph_dir = os.path.join(result_dir, "graphs")
                os.makedirs(graph_dir, exist_ok=True)
                graph_save_path = os.path.join(graph_dir, f"{task_item['task_id']}_graph.json")
                node_artifact_dir = os.path.join(result_dir, task_item["task_id"], "nodes")

                logger.info("=== Phase 1: Graph exploration for '%s' ===", app_name)
                graph = execute_graph_exploration(
                    agent=agent,
                    env=env,
                    ocr=ocr,
                    obs=obs,
                    app_name=app_name,
                    max_states=args.max_graph_states,
                    max_actions=args.max_graph_actions,
                    screenshot_dir=screenshot_dir,
                    graph_save_path=graph_save_path,
                    resume_graph=args.resume_graph,
                    node_artifact_dir=node_artifact_dir,
                    save_node_artifacts=args.save_node_artifacts,
                    dfs_only_debug=True,  # skip trajectory composition — scenarios replace it
                    defer_transition_analysis=True,
                )
                logger.info("Graph exploration done: %d states, %d edges",
                            graph.num_nodes, graph.num_edges)

                # Phase 2: Build feature inventory from the freshly built graph
                logger.info("=== Phase 2: Feature inventory + scenario generation ===")
                inventory = FeatureInventory()
                inventory.load_graph(graph_save_path, app_name, node_artifact_dir)
                inventory.build_inventory()
                logger.info("Inventory: %d pages, %d frontier items",
                            len(inventory.apps[app_name].pages),
                            len(inventory.get_all_frontier_items()))

                # Phase 3: Generate scenarios
                generator = ScenarioGenerator(agent, inventory)
                scenarios = generator.generate_scenarios(
                    num_scenarios=args.num_scenarios,
                    batch_size=5,
                    min_conditional=args.min_conditional,
                    min_cross_app=args.min_cross_app,
                )
                logger.info("Generated %d scenarios", len(scenarios))

                # Save scenarios
                scenario_path = os.path.join(result_dir, task_item["task_id"], "scenarios.json")
                os.makedirs(os.path.dirname(scenario_path), exist_ok=True)
                with open(scenario_path, "w", encoding="utf-8") as f:
                    json.dump(generator.to_json(), f, indent=2, ensure_ascii=False)
                logger.info("Scenarios saved to %s", scenario_path)

                # Phase 4: Execute scenarios in VM
                logger.info("=== Phase 3: Online scenario execution ===")
                graphs_dict = {app_name: graph}
                supplement = GraphSupplement(graphs_dict, inventory)
                executor = ScenarioExecutor(
                    agent=agent,
                    env=env,
                    ocr=ocr,
                    supplement=supplement,
                    screenshot_dir=screenshot_dir,
                    max_steps_per_scenario=args.max_steps_per_scenario,
                    max_explore_steps=args.max_explore_steps,
                    default_app=app_name,
                )
                results = executor.execute_all(scenarios)

                # Save results and supplemented graphs
                executor.save_results(
                    os.path.join(result_dir, task_item["task_id"], "scenario_results.json"))
                graph_out_dir = os.path.join(result_dir, "graphs_supplemented")
                supplement.save_all_graphs(graph_out_dir)

                # Build random_results for compatibility
                all_traj = []
                for r in results:
                    all_traj.extend(r["trajectory"])
                random_results = {
                    "trajectory": all_traj,
                    "summary": f"Full pipeline: {graph.num_nodes} states explored, "
                               f"{len(scenarios)} scenarios, {len(all_traj)} steps, "
                               f"{supplement.stats['new_nodes']} new nodes",
                    "graph_path": graph_save_path,
                }
                trajectorys = trajectorys + all_traj
                logger.info(
                    "Full pipeline done: %d states, %d scenarios, %d steps, "
                    "%d new nodes, %d new edges",
                    graph.num_nodes, len(scenarios), len(all_traj),
                    supplement.stats["new_nodes"], supplement.stats["new_edges"],
                )

            elif args.random_walker:
                for i in range(0, args.random_walk_cross_app):
                    logger.info(f'Check structure: No.{i} walking step, waiting for filling...')
                    # 执行随机动作并生成指令
                    random_results, obs = execute_random_actions(
                        agent,
                        env,
                        ocr,
                        obs,
                        app_name=app_name,
                        max_num_actions=args.max_random_actions,
                        max_num_guided_actions=args.max_guided_actions,
                        max_num_guided_actions_after_openapp=args.max_guided_actions_after_openapp,
                        exce_task_completion=args.exce_task_completion, 
                        reverse_inference=args.reverse_inference,
                        summary_inference=args.summary_inference,
                        evaluate_trajectory=True,
                        random_results=random_results,
                        screenshot_dir=screenshot_dir,
                        task_num=i
                    )
            
                
            evaluation_result = None
            if (
                random_results
                and random_results.get("trajectory")
                and not args.dfs_only_debug
            ):
                try:
                    print("\nEvaluating trajectory effectiveness ...")
                    instruction = random_results["summary"]
                    score, reason, prompt_tokens, completion_tokens, retry_counter = evaluate_random_walker_trajectory(agent, random_results["trajectory"], instruction)
                    
                    evaluation_result = {
                        "score": score,
                        "reason": reason,
                        "instruction": instruction,
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "retry_counter": retry_counter
                    }
                    
                    print(f"Trajectory Evaluation - Score: {score}/5")
                    print(f"Reason: {reason}")
                    task_item["evaluation_result"] = evaluation_result
                    
                except Exception as e:
                    print(f"Error during trajectory evaluation: {e}")
                    evaluation_result = {
                        "score": None,
                        "reason": f"Evaluation failed: {str(e)}",
                        "instruction": instruction
                    }

            if random_results and args.dfs_only_debug:
                task_item["random_actions"] = random_results
                time_end = time.time()
                total_seconds = time_end - time_start
                minutes, seconds = divmod(total_seconds, 60)
                task_item["time"] = f"{int(minutes)}min {int(seconds)}s"
                with open(example_json_path, 'w', encoding='utf-8') as f:
                    json.dump(aw_instructions, f, ensure_ascii=False, indent=4)

            # 如果随机动作执行成功，更新任务项
            if random_results and not args.dfs_only_debug:
                static_token = sum_tokens(random_results["trajectory"])
                print(f"Static token sum: {static_token}")
                trajectorys = trajectorys + random_results["trajectory"]
                time_end = time.time()
                total_seconds = time_end - time_start
                # 使用 divmod 函数计算分钟和剩余秒数
                minutes, seconds = divmod(total_seconds, 60)
                formatted_time = f"{int(minutes)}min {int(seconds)}s"
                task_item["random_actions"] = random_results
                task_item["prompt_token_cost"] = static_token["prompt_token_sum"]
                task_item["completion_token_cost"] = static_token["completion_token_sum"]
                task_item["time"] = formatted_time
                # 修改 json.dump 写入方式，解决中文乱码问题
                with open(example_json_path, 'w', encoding='utf-8') as f:
                    json.dump(aw_instructions, f, ensure_ascii=False, indent=4)
        except Exception as e:
            logger.error("An error occurred: %s", e, exc_info=True)
            print(f"An error occurred: {e}")
            traceback.print_exc()
            time_end = time.time()
            total_seconds = time_end - time_start
            # 使用 divmod 函数计算分钟和剩余秒数
            minutes, seconds = divmod(total_seconds, 60)
            formatted_time = f"{int(minutes)}min {int(seconds)}s"
            task_item["task_fail"] = "fail"
            task_item["time"] = formatted_time
            # 修改 json.dump 写入方式，解决中文乱码问题
            with open(example_json_path, 'w', encoding='utf-8') as f:
                json.dump(aw_instructions, f, ensure_ascii=False, indent=4)
            time.sleep(10)
            
       
        time_list.append(time_end - time_start)
        logger.info(f"Task {task_item['task_id']} of {len(aw_instructions)} time: {time_end - time_start}s")
        
        
    env.close()
        


def setup_logger(result_dir):
    runtime_logger = logging.getLogger(f"desktopenv.gen_data")
    runtime_logger.setLevel(logging.DEBUG)
    runtime_logger.addHandler(logging.FileHandler(os.path.join(result_dir, "runtime.log")))
    return runtime_logger

def show_task_stats(aw_instructions):
    """显示任务状态统计信息"""
    total_tasks = len(aw_instructions)
    annotated_tasks = len([item for item in aw_instructions if "random_actions" in item])
    logger.info(f"Total task: {total_tasks} --- Annotated task: {annotated_tasks}")

    failed_tasks = len([item for item in aw_instructions if "task_fail" in item])
    logger.info(f"Total task: {total_tasks} --- Failed task: {failed_tasks}")

if __name__ == "__main__":
    ####### The complete version of the list of examples #######
    args = get_config()
    setup_environment()
    test(args)
