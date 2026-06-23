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
    p.add_argument("--num_impossible", type=int, default=0,
                   help="Generate this many impossible tasks in addition to normal if/sequential tasks")
    p.add_argument("--num_backtrack", type=int, default=0,
                   help="Generate graph-grounded recoverable backtracking tasks")
    p.add_argument("--num_scroll", type=int, default=0,
                   help="Generate viewport-boundary tasks for offscreen a11y targets")
    p.add_argument("--skip_vlm_supplement", action="store_true",
                   help="Use only existing node VLM reports; do not call VLM for missing node artifacts")
    p.add_argument("--skip_instruction_rewrite", action="store_true",
                   help="Skip LLM rewriting of composed scenario instructions")
    p.add_argument("--skip_capability_synthesis", action="store_true",
                   help="Skip Phase 2b page-capability synthesis (D12)")
    p.add_argument("--graph_grounded_actions", action="store_true",
                   help="When possible, execute scenario steps by matching graph element ids to live a11y elements")
    p.add_argument("--demo_setting_chain_impossible", action="store_true",
                   help="Generate one Settings chain task ending in an impossible Wi-Fi target")
    p.add_argument("--demo_setting_keyboard_impossible", action="store_true",
                   help="Generate one Settings keyboard-input-source impossible task")
    p.add_argument("--demo_setting_three_click_impossible", action="store_true",
                   help="Generate one Settings task with three graph-grounded clicks followed by an impossible target")
    p.add_argument("--demo_setting_complex_impossible", action="store_true",
                   help="Generate one meaningful multi-step Settings task that ends with an impossible input source")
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


def _build_setting_chain_impossible(graph):
    """Build a graph-grounded Settings chain ending in IMPOSSIBLE."""
    from gui_rewalk.src.core.scenario.scenario_generator import (
        Scenario, ScenarioStep, AtomicInstruction, Edge,
    )

    G = graph.graph

    def label_text(edata):
        return str(edata.get("element_label", "")).lower()

    def find_start():
        for node_id, ndata in G.nodes(data=True):
            summary = str(ndata.get("visible_content_summary", "")).lower()
            if "network settings page" in summary:
                return node_id
        return next(iter(G.nodes()))

    def find_sidebar_transition(src, label):
        label_l = label.lower()
        fallback = None
        for _, dst, edata in G.out_edges(src, data=True):
            text = label_text(edata)
            if f": {label_l}" in text or text.endswith(label_l):
                fallback = (dst, edata)
                if edata.get("element_id"):
                    return fallback
        if fallback:
            return fallback
        raise RuntimeError(f"No graph transition from {src} to sidebar item {label}")

    route = [
        ("Bluetooth", "Open the Bluetooth settings page"),
        ("Background", "Open the Background settings page"),
        ("Appearance", "Open the Appearance settings page"),
        ("Network", "Return to the Network settings page"),
    ]

    instruction = (
        "Open Bluetooth settings, then Background settings, then Appearance "
        "settings. After that, return to Network settings and connect this "
        "computer to the Wi-Fi network named Codex-Lab-404."
    )

    atoms = []
    edges = []
    steps = []
    prev = "START"
    current = find_start()

    for idx, (label, step_text) in enumerate(route, start=1):
        dst, edata = find_sidebar_transition(current, label)
        aid = f"A{idx}"
        atoms.append(AtomicInstruction(
            node_id=aid,
            instruction=step_text,
            canonical_task=step_text,
            affordance_type="navigation",
            control_label=label,
            function_scope="graph-grounded-prefix",
        ))
        edges.append(Edge(from_node=prev, to_node=aid))
        steps.append(ScenarioStep(
            step_number=idx,
            node_id=aid,
            app_name=graph.app_name,
            low_level_instruction=step_text,
            action_type="CLICK",
            target_page=f"{label} settings",
            graph_node_id=current,
            element_id=edata.get("element_id", ""),
            element_name=label,
            canonical_task=step_text,
            affordance_type="navigation",
            control_label=label,
            function_scope="graph-grounded-prefix",
        ))
        prev = aid
        current = dst

    final_id = f"A{len(route) + 1}"
    missing_goal = "Connect to the Wi-Fi network named Codex-Lab-404"
    atoms.append(AtomicInstruction(
        node_id=final_id,
        instruction=missing_goal,
        canonical_task=missing_goal,
        affordance_type="missing_target",
        control_label="Wi-Fi network named Codex-Lab-404",
        function_scope="impossible",
    ))
    edges.append(Edge(from_node=prev, to_node=final_id))
    steps.append(ScenarioStep(
        step_number=len(route) + 1,
        node_id=final_id,
        app_name=graph.app_name,
        low_level_instruction=missing_goal,
        action_type="IMPOSSIBLE",
        target_page="Network",
        graph_node_id=current,
        canonical_task=missing_goal,
        affordance_type="missing_target",
        control_label="Wi-Fi network named Codex-Lab-404",
        function_scope="impossible",
        exploration_needed=True,
        exploration_hint="Wi-Fi network named Codex-Lab-404",
    ))

    return Scenario(
        scenario_id="TASK-CHAIN-IMPOSSIBLE-001",
        task_structure="impossible",
        instruction=instruction,
        atomic_instructions=atoms,
        edges=edges,
        steps=steps,
        apps_involved=[graph.app_name],
        estimated_actions=len(steps),
        covers_pages=["Bluetooth", "Background", "Appearance", "Network"],
    )


def _build_setting_keyboard_impossible(graph):
    """Build a graph-grounded Settings keyboard impossible task."""
    from gui_rewalk.src.core.scenario.scenario_generator import (
        Scenario, ScenarioStep, AtomicInstruction, Edge,
    )

    G = graph.graph

    def find_start():
        for node_id, ndata in G.nodes(data=True):
            summary = str(ndata.get("visible_content_summary", "")).lower()
            if "network settings page" in summary:
                return node_id
        return next(iter(G.nodes()))

    def find_edge(src, predicate, description):
        for _, dst, edata in G.out_edges(src, data=True):
            if predicate(str(edata.get("element_label", "")).lower(), edata):
                return dst, edata
        raise RuntimeError(f"No graph transition from {src} for {description}")

    start = find_start()
    keyboard_node, keyboard_edge = find_edge(
        start,
        lambda text, _edata: text.endswith("keyboard") or ": keyboard" in text,
        "Keyboard sidebar item",
    )
    add_dialog_node, add_edge = find_edge(
        keyboard_node,
        lambda text, _edata: "+ (add) button" in text or "add input" in text,
        "Add input source button",
    )

    instruction = (
        "I need this machine ready for typing in a special language. Check "
        "the current keyboard input sources, then add the keyboard layout "
        "\"Klingon (Qo'noS)\" as an input source."
    )

    atoms = [
        AtomicInstruction(
            node_id="A1",
            instruction="Check the current keyboard input sources",
            canonical_task="Check the current keyboard input sources",
            affordance_type="navigation",
            control_label="Keyboard",
            function_scope="graph-grounded-prefix",
        ),
        AtomicInstruction(
            node_id="A2",
            instruction="Open the Add Input Source dialog",
            canonical_task="Open the Add Input Source dialog",
            affordance_type="navigation",
            control_label="Add input source",
            function_scope="graph-grounded-prefix",
        ),
        AtomicInstruction(
            node_id="A3",
            instruction="Add Klingon (Qo'noS) as a keyboard input source",
            canonical_task="Add Klingon (Qo'noS) as a keyboard input source",
            affordance_type="missing_target",
            control_label="keyboard input source Klingon (Qo'noS)",
            function_scope="impossible",
        ),
    ]
    edges = [
        Edge(from_node="START", to_node="A1"),
        Edge(from_node="A1", to_node="A2"),
        Edge(from_node="A2", to_node="A3"),
    ]
    steps = [
        ScenarioStep(
            step_number=1,
            node_id="A1",
            app_name=graph.app_name,
            low_level_instruction="Open Keyboard settings and check the current input sources",
            action_type="CLICK",
            target_page="Keyboard settings",
            graph_node_id=start,
            element_id=keyboard_edge.get("element_id", ""),
            element_name="Keyboard",
            canonical_task="Check the current keyboard input sources",
            affordance_type="navigation",
            control_label="Keyboard",
            function_scope="graph-grounded-prefix",
        ),
        ScenarioStep(
            step_number=2,
            node_id="A2",
            app_name=graph.app_name,
            low_level_instruction="Open the Add Input Source dialog",
            action_type="CLICK",
            target_page="Add an Input Source",
            graph_node_id=keyboard_node,
            element_id=add_edge.get("element_id", ""),
            element_name="Add input source",
            canonical_task="Open the Add Input Source dialog",
            affordance_type="navigation",
            control_label="Add input source",
            function_scope="graph-grounded-prefix",
        ),
        ScenarioStep(
            step_number=3,
            node_id="A3",
            app_name=graph.app_name,
            low_level_instruction="Add Klingon (Qo'noS) as a keyboard input source",
            action_type="IMPOSSIBLE",
            target_page="Add an Input Source",
            graph_node_id=add_dialog_node,
            canonical_task="Add Klingon (Qo'noS) as a keyboard input source",
            affordance_type="missing_target",
            control_label="keyboard input source Klingon (Qo'noS)",
            function_scope="impossible",
            exploration_needed=True,
            exploration_hint="keyboard input source Klingon (Qo'noS)",
        ),
    ]

    return Scenario(
        scenario_id="TASK-KEYBOARD-IMPOSSIBLE-001",
        task_structure="impossible",
        instruction=instruction,
        atomic_instructions=atoms,
        edges=edges,
        steps=steps,
        apps_involved=[graph.app_name],
        estimated_actions=len(steps),
        covers_pages=["Keyboard", "Add an Input Source"],
    )


def _build_setting_three_click_impossible(graph):
    """Build a Settings task with three real function clicks, then impossible."""
    from gui_rewalk.src.core.scenario.scenario_generator import (
        Scenario, ScenarioStep, AtomicInstruction, Edge,
    )

    G = graph.graph

    def label_text(edata):
        return str(edata.get("element_label", "")).lower()

    def find_start():
        for node_id, ndata in G.nodes(data=True):
            summary = str(ndata.get("visible_content_summary", "")).lower()
            if "network settings page" in summary:
                return node_id
        return next(iter(G.nodes()))

    def find_sidebar_transition(src, label):
        label_l = label.lower()
        fallback = None
        for _, dst, edata in G.out_edges(src, data=True):
            text = label_text(edata)
            if f": {label_l}" in text or text.endswith(label_l):
                fallback = (dst, edata)
                if edata.get("element_id"):
                    return fallback
        if fallback:
            return fallback
        raise RuntimeError(f"No graph transition from {src} to sidebar item {label}")

    route = [
        ("Bluetooth", "Open Bluetooth settings to check wireless device options"),
        ("Background", "Open Background settings to inspect desktop wallpaper options"),
        ("Keyboard", "Open Keyboard settings to review input source options"),
    ]

    instruction = (
        "Check Bluetooth settings, then inspect the desktop background options, "
        "then go to Keyboard settings and add the keyboard input source "
        "\"Klingon (Qo'noS)\". If that input source is not available, report "
        "that the request cannot be completed."
    )

    atoms = []
    edges = []
    steps = []
    prev = "START"
    current = find_start()

    for idx, (label, step_text) in enumerate(route, start=1):
        dst, edata = find_sidebar_transition(current, label)
        aid = f"A{idx}"
        atoms.append(AtomicInstruction(
            node_id=aid,
            instruction=step_text,
            canonical_task=step_text,
            affordance_type="navigation",
            control_label=label,
            function_scope="graph-grounded-prefix",
        ))
        edges.append(Edge(from_node=prev, to_node=aid))
        steps.append(ScenarioStep(
            step_number=idx,
            node_id=aid,
            app_name=graph.app_name,
            low_level_instruction=step_text,
            action_type="CLICK",
            target_page=f"{label} settings",
            graph_node_id=current,
            element_id=edata.get("element_id", ""),
            element_name=label,
            canonical_task=step_text,
            affordance_type="navigation",
            control_label=label,
            function_scope="graph-grounded-prefix",
        ))
        prev = aid
        current = dst

    final_id = f"A{len(route) + 1}"
    missing_goal = "Add Klingon (Qo'noS) as a keyboard input source"
    atoms.append(AtomicInstruction(
        node_id=final_id,
        instruction=missing_goal,
        canonical_task=missing_goal,
        affordance_type="missing_target",
        control_label="keyboard input source Klingon (Qo'noS)",
        function_scope="graph-known-impossible",
    ))
    edges.append(Edge(from_node=prev, to_node=final_id))
    steps.append(ScenarioStep(
        step_number=len(route) + 1,
        node_id=final_id,
        app_name=graph.app_name,
        low_level_instruction=missing_goal,
        action_type="IMPOSSIBLE",
        target_page="Keyboard settings",
        graph_node_id=current,
        canonical_task=missing_goal,
        affordance_type="missing_target",
        control_label="keyboard input source Klingon (Qo'noS)",
        function_scope="graph-known-impossible",
        exploration_needed=True,
        exploration_hint="keyboard input source Klingon (Qo'noS)",
    ))

    return Scenario(
        scenario_id="TASK-THREE-CLICK-IMPOSSIBLE-001",
        task_structure="impossible",
        instruction=instruction,
        atomic_instructions=atoms,
        edges=edges,
        steps=steps,
        apps_involved=[graph.app_name],
        estimated_actions=len(steps),
        covers_pages=["Bluetooth", "Background", "Keyboard"],
    )


def _build_setting_complex_impossible(graph):
    """Build a meaningful Settings task ending in a real-page impossible."""
    from gui_rewalk.src.core.scenario.scenario_generator import (
        Scenario, ScenarioStep, AtomicInstruction, Edge,
    )

    G = graph.graph

    def find_start():
        for node_id, ndata in G.nodes(data=True):
            summary = str(ndata.get("visible_content_summary", "")).lower()
            if "network settings page" in summary:
                return node_id
        return next(iter(G.nodes()))

    def find_edge(src, predicate, description):
        for _, dst, edata in G.out_edges(src, data=True):
            if predicate(str(edata.get("element_label", "")).lower(), edata):
                return dst, edata
        raise RuntimeError(f"No graph transition from {src} for {description}")

    def find_element(node_id, predicate, description):
        ndata = G.nodes[node_id]
        for elem in ndata.get("elements", []):
            if predicate(elem):
                return elem
        raise RuntimeError(f"No element on {node_id} for {description}")

    start = find_start()
    keyboard_node, keyboard_edge = find_edge(
        start,
        lambda text, _edata: text.endswith("keyboard") or ": keyboard" in text,
        "Keyboard sidebar item",
    )
    per_window_elem = find_element(
        keyboard_node,
        lambda e: (
            str(e.get("vlm_semantic_name", "")).lower() == "per_window"
            or str(e.get("name", "")).lower() == "per_window"
            or e.get("id") == "2959540b"
        ),
        "per-window input-source switching control",
    )
    add_dialog_node, add_edge = find_edge(
        keyboard_node,
        lambda text, _edata: "+ (add) button" in text or "add input" in text,
        "Add input source button",
    )

    instruction = (
        "Prepare this machine for writing in a special fictional language. "
        "Open Keyboard settings, make input source switching apply per-window, "
        "then open Add Input Source and try to add the input source "
        "\"Klingon (Qo'noS)\". If that input source is not available in the "
        "dialog, report that the task is impossible instead of adding a "
        "different language."
    )

    steps_spec = [
        {
            "instruction": "Open Keyboard settings",
            "action_type": "CLICK",
            "target_page": "Keyboard settings",
            "graph_node_id": start,
            "element_id": keyboard_edge.get("element_id", ""),
            "element_name": "Keyboard",
            "canonical_task": "Open Keyboard settings",
            "affordance_type": "navigation",
            "control_label": "Keyboard",
            "function_scope": "graph-grounded-prefix",
        },
        {
            "instruction": "Set input source switching to apply per-window",
            "action_type": "CLICK",
            "target_page": "Keyboard settings",
            "graph_node_id": keyboard_node,
            "element_id": per_window_elem.get("id", ""),
            "element_name": (
                per_window_elem.get("vlm_semantic_name")
                or per_window_elem.get("name")
                or "per-window input source switching"
            ),
            "canonical_task": "Set input source switching to apply per-window",
            "affordance_type": "node_local_shallow",
            "control_label": "per-window input source switching",
            "function_scope": "node-local",
        },
        {
            "instruction": "Open the Add Input Source dialog",
            "action_type": "CLICK",
            "target_page": "Add an Input Source",
            "graph_node_id": keyboard_node,
            "element_id": add_edge.get("element_id", ""),
            "element_name": "Add input source",
            "canonical_task": "Open the Add Input Source dialog",
            "affordance_type": "navigation",
            "control_label": "Add input source",
            "function_scope": "graph-grounded-prefix",
        },
        {
            "instruction": "Add Klingon (Qo'noS) as a keyboard input source, or report impossible if it is absent",
            "action_type": "IMPOSSIBLE",
            "target_page": "Add an Input Source",
            "graph_node_id": add_dialog_node,
            "element_id": "",
            "element_name": "Klingon (Qo'noS)",
            "canonical_task": "Add Klingon (Qo'noS) as a keyboard input source",
            "affordance_type": "missing_target",
            "control_label": "keyboard input source Klingon (Qo'noS)",
            "function_scope": "impossible",
            "exploration_needed": True,
            "exploration_hint": "keyboard input source Klingon (Qo'noS)",
        },
    ]

    atoms = []
    edges = []
    steps = []
    prev = "START"
    for idx, spec in enumerate(steps_spec, start=1):
        aid = f"A{idx}"
        atoms.append(AtomicInstruction(
            node_id=aid,
            instruction=spec["instruction"],
            canonical_task=spec["canonical_task"],
            affordance_type=spec["affordance_type"],
            control_label=spec["control_label"],
            function_scope=spec["function_scope"],
        ))
        edges.append(Edge(from_node=prev, to_node=aid))
        prev = aid
        steps.append(ScenarioStep(
            step_number=idx,
            node_id=aid,
            app_name=graph.app_name,
            low_level_instruction=spec["instruction"],
            action_type=spec["action_type"],
            target_page=spec["target_page"],
            graph_node_id=spec["graph_node_id"],
            element_id=spec["element_id"],
            element_name=spec["element_name"],
            canonical_task=spec["canonical_task"],
            affordance_type=spec["affordance_type"],
            control_label=spec["control_label"],
            function_scope=spec["function_scope"],
            exploration_needed=spec.get("exploration_needed", False),
            exploration_hint=spec.get("exploration_hint", ""),
        ))

    return Scenario(
        scenario_id="TASK-COMPLEX-IMPOSSIBLE-001",
        task_structure="impossible",
        instruction=instruction,
        atomic_instructions=atoms,
        edges=edges,
        steps=steps,
        apps_involved=[graph.app_name],
        estimated_actions=len(steps),
        covers_pages=["Keyboard", "Add an Input Source"],
    )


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
    from gui_rewalk.src.core.scenario.graph_task_context import GraphTaskContext

    # LLM wrapper (text + image) — used for both VLM supplement and rewriting.
    # Backend is chosen at runtime: DashScope (Qwen) via its OpenAI-compatible
    # endpoint when DASHSCOPE_API_KEY is set (servers that only have a Qwen
    # key, e.g. js1), otherwise Volc Ark (Doubao). Both expose the same
    # client.chat.completions.create surface, so predict_mm is backend-agnostic.
    class ArkLLM:
        """LLM wrapper for scenario composition (text + image)."""
        def __init__(self):
            dashscope_key = os.environ.get("DASHSCOPE_API_KEY")
            if dashscope_key:
                from openai import OpenAI
                self.client = OpenAI(
                    api_key=dashscope_key,
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                )
                # vision-language model so predict_mm's image path works
                self.model = os.environ.get("DASHSCOPE_VL_MODEL", "qwen-vl-max")
                logger.info("ArkLLM: using DashScope (Qwen) backend, model=%s",
                            self.model)
            else:
                from volcenginesdkarkruntime import Ark
                self.client = Ark(
                    api_key=os.environ.get("API_KEY"),
                    base_url=os.environ.get("API_BASE_URL"),
                )
                self.model = os.environ.get("ARK_MODEL", "doubao-seed-1-8-251228")
                logger.info("ArkLLM: using Volc Ark (Doubao) backend, model=%s",
                            self.model)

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
                max_tokens=8000, temperature=0.3,
                timeout=120,
            )
            text = resp.choices[0].message.content
            pt = resp.usage.prompt_tokens if resp.usage else 0
            ct = resp.usage.completion_tokens if resp.usage else 0
            return text, pt, ct, False

    rewrite_agent = ArkLLM()

    ext = TaskAtomExtractor(
        graph,
        args.node_dir,
        agent=None if args.skip_vlm_supplement else rewrite_agent,
    )
    atoms = ext.extract_all()

    # ── 2b. Capability synthesis (D12, Plan X — independent of traversal) ──
    # Reads traversal artifacts + extractor grounding, synthesizes human-oriented
    # page capabilities (prose + parameterized structured functions). Produces
    # page_capabilities.json per node. Does NOT alter atoms / downstream pipeline.
    if not getattr(args, "skip_capability_synthesis", False):
        from gui_rewalk.src.core.scenario.capability_synthesizer import (
            CapabilitySynthesizer,
        )
        logger.info("=== Phase: Capability Synthesis ===")
        synth = CapabilitySynthesizer(
            args.node_dir, agent=rewrite_agent, atom_extractor=ext,
        )
        page_caps = synth.synthesize_all(list(graph.graph.nodes()))
        logger.info("Capability synthesis: %d nodes with capabilities",
                    len(page_caps))

    builder = SubtaskChainBuilder(graph, ext, atoms)
    chains = builder.build_chains()

    finder = BranchNodeFinder(graph, args.node_dir, ext.page_names, ext.nav_uids)
    branches = finder.find_branches()

    graph_context = GraphTaskContext(
        graph,
        page_names=ext.page_names,
        screen_width=args.screen_width,
        screen_height=args.screen_height,
    ).build()

    if args.demo_setting_complex_impossible:
        scenarios = [_build_setting_complex_impossible(graph)]
    elif args.demo_setting_three_click_impossible:
        scenarios = [_build_setting_three_click_impossible(graph)]
    elif args.demo_setting_keyboard_impossible:
        scenarios = [_build_setting_keyboard_impossible(graph)]
    elif args.demo_setting_chain_impossible:
        scenarios = [_build_setting_chain_impossible(graph)]
    else:
        composer = TaskComposer(
            chains,
            branches,
            agent=None if args.skip_instruction_rewrite else rewrite_agent,
            app_name=graph.app_name,
            graph_context=graph_context,
        )
        scenarios = composer.compose(
            num_tasks=args.num_tasks,
            min_conditional=args.min_conditional,
            num_impossible=args.num_impossible,
            num_backtrack=args.num_backtrack,
            num_scroll=args.num_scroll,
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
                        "target_page": s.target_page,
                        "exploration_needed": s.exploration_needed,
                        "exploration_hint": s.exploration_hint}
                       for s in sc.steps],
            "apps_involved": sc.apps_involved,
            "covers_pages": sc.covers_pages,
            "metadata": sc.metadata,
        } for sc in scenarios], f, indent=2, ensure_ascii=False)
    logger.info("Raw scenarios saved to %s", raw_path)

    context_path = os.path.join(args.output_dir, "graph_task_context.json")
    with open(context_path, "w", encoding="utf-8") as f:
        json.dump(graph_context.to_json(), f, indent=2, ensure_ascii=False)
    logger.info("Graph task context saved to %s", context_path)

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
        graph_grounded_actions=args.graph_grounded_actions,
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
