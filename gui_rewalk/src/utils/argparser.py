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

import argparse

def get_config() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run GUI ReWalk to product GUI instructions"
    )

    # environment config
    parser.add_argument("--task_num", type=int, default=1)
    parser.add_argument("--path_to_vm", type=str, default=None)
    parser.add_argument(
        "--headless", action="store_true", help="Run in headless machine"
    )
    parser.add_argument(
        "--action_space", type=str, default="pyautogui", help="Action type"
    )
    parser.add_argument(
        "--observation_type",
        choices=["screenshot", "a11y_tree", "screenshot_a11y_tree", "som"],
        default="screenshot",
        help="Observation type",
    )
    parser.add_argument("--screen_width", type=int, default=1920)
    parser.add_argument("--screen_height", type=int, default=1080)
    parser.add_argument("--sleep_after_execution", type=float, default=0.0)
    parser.add_argument("--max_steps", type=int, default=15)
    
    # emulator config
    parser.add_argument(
        "--vm_provider", choices=["custom", "vmware", "docker", "aliyun", "android"], default="vmware", help="VM Provider"
    )
    parser.add_argument("--custom_vm_ip", type=str, default="127.0.0.1")
    parser.add_argument("--custom_vm_port", type=int, default=5000)

    # android (mobile) config — used when --vm_provider android
    parser.add_argument("--avd_name", type=str, default="", help="Android AVD name")
    parser.add_argument("--android_console_port", type=int, default=5554)
    parser.add_argument("--android_grpc_port", type=int, default=8554)
    parser.add_argument("--use_ark", action="store_true", help="Use Ark client (set to enable)")
    parser.add_argument("--parallel", type=int, default=1)

    # agent config
    parser.add_argument("--max_trajectory_length", type=int, default=0)
    parser.add_argument(
        "--test_config_base_dir", type=str, default="evaluation_examples"
    )

    # lm config
    parser.add_argument("--exc_init_action", type=str, default=None, choices=[None, "default", "chrome", "writer"])
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--model_version", type=str, default=None)
    parser.add_argument("--temperature", type=float, default=1.0)
    parser.add_argument("--top_p", type=float, default=0.9)
    parser.add_argument("--max_tokens", type=int, default=1500)
    parser.add_argument("--stop_token", type=str, default=None)
    parser.add_argument("--ocr_model_path", type=str, default=None)
    parser.add_argument("--random_walker", action="store_true", help="Run random walker")
    parser.add_argument("--enable_thinking", action="store_true", help="Enable thinking in chat template")

    # example config
    parser.add_argument("--domain", type=str, default="all")
    parser.add_argument(
        "--test_all_meta_path", type=str, default="evaluation_examples/test_all.json"
    )

    # random walker config
    parser.add_argument("--exce_task_completion", action="store_true", help="Enable exception task completion inference")
    parser.add_argument("--reverse_inference", action="store_true", help="Enable reverse inference")
    parser.add_argument("--summary_inference", action="store_true", help="Enable summary inference")
    parser.add_argument("--max_random_actions", type=int, default=3)
    parser.add_argument("--max_guided_actions", type=int, default=10)
    parser.add_argument("--random_walk_cross_app", type=int, default=1)
    parser.add_argument("--max_guided_actions_after_openapp", type=int, default=5)

    # graph exploration config
    parser.add_argument(
        "--exploration_mode",
        choices=["random", "graph", "scenario", "full_pipeline"],
        default="graph",
        help="Exploration strategy: 'random' (random walk), 'graph' (graph exploration), 'scenario' (scenario collection from existing graph), 'full_pipeline' (graph exploration + scenario generation + execution)",
    )
    parser.add_argument("--max_graph_states", type=int, default=50, help="Max states in graph exploration")
    parser.add_argument("--max_graph_actions", type=int, default=200, help="Max actions in graph exploration")
    parser.add_argument(
        "--resume_graph",
        action="store_true",
        help="Resume graph-level DFS from existing graph JSON and continue exploration",
    )
    parser.add_argument(
        "--save_node_artifacts",
        action="store_true",
        help="Save per-state debug artifacts (a11y XML, elements, metadata, screenshot)",
    )
    parser.add_argument(
        "--dfs_only_debug",
        action="store_true",
        help="DFS-only validation mode: skip trajectory composition, evaluation, and semantic edge inference",
    )
    parser.add_argument(
        "--online_transition_analysis",
        action="store_true",
        help="Run VLM transition analysis during graph exploration. By default it is deferred until after graph collection.",
    )
    parser.add_argument(
        "--compose_trajectories_after_graph",
        action="store_true",
        help="Compose legacy graph trajectories immediately after graph traversal. Disabled by default; scenario generation should normally run as a separate stage.",
    )
    parser.add_argument(
        "--app_name", type=str, default=None,
        help="App to explore (e.g. 'calculator', 'Chrome'). Auto-launches on the VM. Must match a key in APP_BINARY_MAP.",
    )
    parser.add_argument(
        "--force_rerun",
        action="store_true",
        help="Force rerun tasks even if random_actions already exist in example.json",
    )

    # scenario mode config
    parser.add_argument(
        "--scenario_graphs", type=str, default=None,
        help="Comma-separated graph JSON paths for scenario mode",
    )
    parser.add_argument("--num_scenarios", type=int, default=20, help="Number of scenarios to generate")
    parser.add_argument("--min_conditional", type=int, default=6, help="Min scenarios with conditional branches")
    parser.add_argument("--min_cross_app", type=int, default=6, help="Min cross-app scenarios")
    parser.add_argument("--max_steps_per_scenario", type=int, default=30, help="Max steps per scenario execution")
    parser.add_argument("--max_explore_steps", type=int, default=10, help="Max steps for online exploration")
    parser.add_argument("--skip_frontier_prediction", action="store_true", help="Skip LLM frontier prediction")

    # logging related
    parser.add_argument("--result_dir", type=str, default="./results")
    parser.add_argument("--pq_format", type=str, default="uitars")
    parser.add_argument("--score_threshold", type=int, default=3)
    parser.add_argument("--save_max_steps", type=int, default=25)

    args = parser.parse_args()

    return args
