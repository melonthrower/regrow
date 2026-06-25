"""正式实机采集入口：capability → 长链指令 → VM 执行 → collection_writer 落盘。

替代临时探针。支持：
- 多 capability 串联的长链指令（目标 10-20 步）
- runtime 留空参数
- 自动按 collections/<platform>/<date>/<app>/ 落盘 + 图距离标注
"""
import sys, os, json, argparse, uuid, logging
sys.path.insert(0, ".")
sys.path.insert(0, "gui_rewalk")

# Configure logging so executor / startup_reset_app INFO logs are visible.
# Without this, reset + a11y-fetch diagnostics are silently swallowed.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)

os.environ.setdefault("API_KEY", "91dceba0-68b7-4575-b78f-25a52b823171")
os.environ.setdefault("API_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")

from gui_rewalk.src.core.graph.state_graph import StateGraph
from gui_rewalk.src.core.scenario.capability_instruction_gen import (
    CapabilityInstructionGenerator)
from gui_rewalk.src.core.scenario.collection_writer import CollectionWriter
from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
from gui_rewalk.src.core.scenario.feature_inventory import FeatureInventory
from gui_rewalk.src.core.scenario.graph_supplement import GraphSupplement
from gui_rewalk.env.gui_gen_agent import GUIGenAgent
from gui_rewalk.env.gui_detector import GUIDecorator
from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph_path", required=True)
    ap.add_argument("--node_dir", required=True)
    ap.add_argument("--path_to_vm", default="",
                    help="desktop vmware/docker only; not needed for android")
    ap.add_argument("--vm_provider", default="vmware",
                    choices=["vmware", "docker", "android"])
    ap.add_argument("--avd_name", default="")
    ap.add_argument("--android_console_port", type=int, default=5554)
    ap.add_argument("--android_grpc_port", type=int, default=8554)
    ap.add_argument("--model", default="",
                    help="LLM for the executor agent; default Doubao on "
                         "desktop, Qwen on android")
    ap.add_argument("--platform", default="OS")
    ap.add_argument("--date", default="260614")
    ap.add_argument("--collections_root", default="collections")
    ap.add_argument("--num_instructions", type=int, default=3)
    ap.add_argument("--max_steps_per_scenario", type=int, default=20)
    ap.add_argument("--instructions_file", default="",
                    help="reuse a previously generated instructions json")
    ap.add_argument("--generate_only", action="store_true")
    ap.add_argument("--no_graph_nav", action="store_true",
                    help="[deprecated] 图回放现已默认关闭, 此开关保留为兼容(无副作用)")
    ap.add_argument("--enable_graph_replay", action="store_true",
                    help="(D27默认关)opt-in 恢复图导航确定性回放; 默认走纯VLM+图软提示,"
                         "每步都有思维链, 不再产生空thinking的'导航:点击X'步")
    ap.add_argument("--skip_vlm_score", action="store_true",
                    help="只跑规则质量分,跳过 VLM 整条轨迹评分(省调用)")
    ap.add_argument("--long_chain", action="store_true",
                    help="generate complex multi-page chains (~10+ steps each)")
    ap.add_argument("--screen_width", type=int, default=1920)
    ap.add_argument("--screen_height", type=int, default=1080)
    ap.add_argument("--docker_recycle_every", type=int, default=1,
                    help="docker: 每 N 条 episode 重建一次容器(1=每条, 越大越快但隔离越弱)")
    ap.add_argument("--no_episode_reset", action="store_true",
                    help="(D27默认开重置)关闭 episode 间 VM 快照 revert。默认每条 episode "
                         "前 revert 到 init_state, 防止上条设置(如L010开屏幕缩放)泄漏污染后续")
    args = ap.parse_args()

    graph = StateGraph.load(args.graph_path)
    app = graph.app_name or "setting"

    # ── 1. instructions (generate or reuse) ──────────────────────────
    gen = CapabilityInstructionGenerator(args.node_dir, agent=None, graph=graph)
    gen.load_capabilities()
    if args.instructions_file and os.path.exists(args.instructions_file):
        from gui_rewalk.src.core.scenario.capability_instruction_gen import (
            Instruction, CapabilityRef)
        raw = json.load(open(args.instructions_file, encoding="utf-8"))
        instrs = [Instruction(
            instruction_id=x["instruction_id"], type=x["type"],
            instruction=x["instruction"],
            capability_refs=[CapabilityRef(**r) for r in x["capability_refs"]],
            runtime_slots=x["runtime_slots"], params=x["params"]) for x in raw]
        # Backfill nav target_node for instruction files written before the
        # navigation-resolution fix (target_node missing → control's own page
        # was used as the graph-nav goal → "already at target", no nav). Old
        # files load with target_node="" — recompute it from the graph here so
        # reused instructions get the same landing-page targeting as fresh ones.
        _bf = 0
        for _ins in instrs:
            for _r in _ins.capability_refs:
                if not getattr(_r, "target_node", "") and _r.value:
                    _t = gen._resolve_nav_target(_r.node_id, _r.value)
                    if _t and _t != _r.node_id:
                        _r.target_node = _t
                        _bf += 1
        if _bf:
            print(f"[nav-fix] backfilled target_node for {_bf} navigation refs",
                  flush=True)
    else:
        _is_android = args.vm_provider == "android"
        _gen_model = args.model or ("Qwen" if _is_android else "Doubao")
        _gen_ver = ("qwen3.7-plus" if _gen_model == "Qwen"
                    else "doubao-seed-1-8-251228")
        gen_agent = GUIGenAgent(
            model=_gen_model, model_version=_gen_ver,
            max_tokens=8000, top_p=0.9, temperature=0.6,
            action_space="gen_data", observation_type="screenshot",
            enable_ocr=False, max_trajectory_length=0, max_retry=2,
            enable_thinking=False, use_ark=_gen_model != "Qwen")
        gen.agent = gen_agent
        instrs = gen.generate(n=args.num_instructions, long_chain=args.long_chain)
        gen.save(instrs, f"_instructions_{args.date}.json")

    scenarios = gen.to_scenarios(instrs, app_name=app)
    # map scenario_id -> instruction meta (for provenance)
    instr_meta = {ins.instruction_id: {
        "capability_refs": [r.to_dict() for r in ins.capability_refs],
        "runtime_slots": ins.runtime_slots, "params": ins.params,
    } for ins in instrs}
    # target node = last capability_ref's LANDING page (target_node when the
    # ref is a resolved navigation, else its own node) — the real final sub-goal
    def _tnode(r):
        return getattr(r, "target_node", "") or r.node_id
    targets = {ins.instruction_id: (_tnode(ins.capability_refs[-1])
               if ins.capability_refs else "") for ins in instrs}
    # full sub-goal sequence (each ref's landing node) for segmented distance
    target_seqs = {ins.instruction_id: [_tnode(r) for r in ins.capability_refs
                   if _tnode(r)] for ins in instrs}

    print(f"[instructions] {len(scenarios)} scenarios; "
          f"steps={[len(s.steps) for s in scenarios]}")
    for s in scenarios:
        print(f"  {s.scenario_id} [{s.task_structure}] {len(s.steps)}步: {s.instruction[:50]}")

    if args.generate_only:
        print("[generate_only] skip VM execution")
        return

    # ── 2. VM execution ──────────────────────────────────────────────
    is_android = args.vm_provider == "android"
    # Agent: Qwen on android (server only has DashScope key), Doubao on desktop.
    if args.model:
        exec_model = args.model
    else:
        exec_model = "Qwen" if is_android else "Doubao"
    # use_ark follows the MODEL, not the platform: Qwen → DashScope (use_ark
    # =False), Doubao → ARK (use_ark=True). Keying off is_android broke Qwen on
    # desktop (it would be sent to ARK). Qwen needs DASHSCOPE_API_KEY in env.
    exec_use_ark = exec_model != "Qwen"
    exec_model_version = ("qwen3.7-plus" if exec_model == "Qwen"
                          else "doubao-seed-1-8-251228")
    agent = GUIGenAgent(
        model=exec_model, model_version=exec_model_version,
        max_tokens=1500, top_p=0.9, temperature=0.3,
        action_space="gen_data", observation_type="screenshot",
        enable_ocr=False, max_trajectory_length=0, max_retry=3,
        enable_thinking=False, use_ark=exec_use_ark)
    print(f"[VM] starting ({args.vm_provider}, model={exec_model}) ...",
          flush=True)
    if is_android:
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        from gui_rewalk.src.config.config import (
            ANDROID_DEFAULT_AVD, ANDROID_STATUS_BAR_CROP_PX,
            ANDROID_NAV_BAR_CROP_PX, android_package_aliases,
        )
        from gui_rewalk.src.core.graph import state_graph as _sg
        # crop dynamic status/nav bars out of the visual hash (same as traversal)
        _sg.set_visual_crop(ANDROID_STATUS_BAR_CROP_PX, ANDROID_NAV_BAR_CROP_PX)
        env = AndroidGUIGenEnv(
            avd_name=args.avd_name or ANDROID_DEFAULT_AVD,
            console_port=args.android_console_port,
            grpc_port=args.android_grpc_port,
            action_space=agent.action_space,
            headless=True,
            require_a11y_tree=True,
            package_aliases=android_package_aliases(),
        )
    else:
        env = DesktopGUIGenEnv(
            provider_name=args.vm_provider, path_to_vm=args.path_to_vm,
            action_space=agent.action_space,
            screen_size=(args.screen_width, args.screen_height),
            headless=False, require_a11y_tree=True, os_type="Ubuntu")
    ocr = GUIDecorator("OmniParser/weights/icon_detect/model.pt",
                       BOX_TRESHOLD=0.05, device="cpu", yolo_print=False)
    inv = FeatureInventory(); inv.load_graph(args.graph_path, app); inv.build_inventory()
    supp = GraphSupplement({app: graph}, inv)

    # D31: per-process temp screenshot dir. The shared "_tmp_screens" + the
    # per-process _global_step_id (both start at 0) made parallel workers write
    # the SAME filenames ({step}_before.png) into one dir; the deferred copy at
    # write_episode then grabbed whatever a sibling process last overwrote ->
    # cross-episode frame contamination (trajectory.json was fine, screenshots
    # were swapped). Isolate by pid so concurrent workers never collide.
    ss_tmp = os.path.join(args.collections_root, f"_tmp_screens_{os.getpid()}")
    os.makedirs(ss_tmp, exist_ok=True)
    executor = ScenarioExecutor(
        agent=agent, env=env, ocr=ocr, supplement=supp,
        screenshot_dir=ss_tmp, max_steps_per_scenario=args.max_steps_per_scenario,
        default_app=app, graph_grounded_actions=False,
        enable_graph_nav=args.enable_graph_replay)
    executor.docker_recycle_every = args.docker_recycle_every

    writer = CollectionWriter(args.collections_root, args.platform, args.date,
                              app, graph=graph, node_dir=args.node_dir)
    writer.write_instructions([i.to_dict() for i in instrs])

    from gui_rewalk.env.osworld_reload import VMUnreachableError
    all_nodes = set()
    for s in scenarios:
        # D27/E组: revert to a clean snapshot before EVERY episode (incl. the
        # first — a prior run may have left the VM dirty, e.g. Zoom on) so
        # settings mutations never leak across episodes. android skips内部.
        if not args.no_episode_reset:
            executor.reset_environment()
        print(f"[exec] {s.scenario_id} ...", flush=True)
        try:
            result = executor.execute_scenario(s)
        except VMUnreachableError as e:
            # VM died mid-episode: skip this scenario, recreate a fresh VM, and
            # continue with the next one (don't crash the whole chunk).
            print(f"   !! VM unreachable on {s.scenario_id}: {e} — "
                  f"recreating VM, skipping this episode", flush=True)
            try:
                executor.reset_environment()
            except Exception as re:
                print(f"   !! recreate after VM death failed: {re}", flush=True)
            continue
        uid = uuid.uuid4().hex[:8]
        writer.write_episode(result, uid=uid,
                             target_node=targets.get(s.scenario_id, ""),
                             target_nodes=target_seqs.get(s.scenario_id, []),
                             instruction_meta=instr_meta.get(s.scenario_id))
        all_nodes.update(result.get("nodes_visited", []))
        print(f"   -> {result.get('final_status')}, "
              f"{len(result.get('trajectory',[]))} steps", flush=True)

    writer.snapshot_capabilities(list(all_nodes))
    mp = writer.finalize()
    print(f"[done] manifest: {mp}")

    # ── 3. Quality scoring (rule-based + optional VLM trajectory reward) ──
    # GUI-ReWalk-style quality gate: score each episode and write a report.
    import glob as _glob
    from gui_rewalk.src.core.scenario.trajectory_verifier import TrajectoryVerifier
    ver = TrajectoryVerifier(agent=agent if not args.skip_vlm_score else None)
    quality = []
    base = os.path.join(args.collections_root, args.platform, args.date, app)
    for tj in sorted(_glob.glob(os.path.join(base, "episodes", "*", "trajectory.json"))):
        try:
            rep = ver.verify_file(tj)
            quality.append(rep.to_dict())
            print(f"[score] {rep.instruction_id}: rule={rep.overall:.2f} "
                  f"vlm={rep.vlm_score} flags={rep.flags}", flush=True)
        except Exception as e:
            print(f"[score] {tj}: failed {e}", flush=True)
    with open(os.path.join(base, "quality_report.json"), "w", encoding="utf-8") as f:
        json.dump(quality, f, ensure_ascii=False, indent=2)
    print(f"[done] quality_report: {os.path.join(base, 'quality_report.json')}")
    try: env.close()
    except Exception: pass
    # D31: remove this process's private temp screenshot dir (frames already
    # copied into each episode's screenshots/ by write_episode).
    try:
        import shutil as _sh
        _sh.rmtree(ss_tmp, ignore_errors=True)
    except Exception: pass


if __name__ == "__main__":
    main()
