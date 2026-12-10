import argparse
import json
from pathlib import Path

from .store import GraphStore
from .tree import render_skeleton_tree


def main() -> None:
    parser = argparse.ArgumentParser(prog="python3 -m regrow_v2")
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="Print the graph tree and counts")
    show.add_argument("graph", type=Path, metavar="graph.json")
    desktop_run = commands.add_parser("run-desktop", help="Run a desktop traversal")
    desktop_run.add_argument("--controller", required=True)
    desktop_run.add_argument("--container", default=None)
    android_run = commands.add_parser("run-android", help="Run an Android traversal")
    android_run.add_argument("--serial", required=True)
    android_run.add_argument("--target-package", help="Known Android target package for external recovery")
    android_run.add_argument("--adb", default="adb")
    for run in (desktop_run, android_run):
        run.add_argument("--work-dir", type=Path, required=True)
        run.add_argument("--app", required=True)
        run.add_argument("--scope", default="")
        run.add_argument("--max-calls", type=int, default=15)
        run.add_argument("--max-steps", type=int, default=15)

    consolidate = commands.add_parser("consolidate", help="Clean a graph and synthesize its functions")
    consolidate.add_argument("graph", type=Path, metavar="graph.json")
    consolidate.add_argument("--out", type=Path, required=True)
    consolidate.add_argument("--max-chunk-regions", type=int, default=5)
    consolidate.add_argument("--max-chunk-controls", type=int, default=30)
    generate = commands.add_parser("generate", help="Generate user tasks from frozen functions")
    generate.add_argument("graphs", type=Path, nargs="+", metavar="frozen_graph.json")
    generate.add_argument("--out", type=Path, required=True)
    generate.add_argument("--count", type=int, default=6)
    generate.add_argument("--mode", choices=["mixed", "osworld", "wave1", "wave2"], default="mixed")
    generate.add_argument("--lang", choices=("en", "zh", "mixed"), default="en")
    generate.add_argument("--structures", nargs="+", default=None)
    generate.add_argument("--min-ops", type=int, default=None)
    generate.add_argument("--max-ops", type=int, default=None)
    generate.add_argument("--screenshots", type=Path, nargs="*", default=())
    generate.add_argument("--base-env", type=Path, default=None)
    generate.add_argument("--prev-trajectories", type=Path, nargs="*", default=())
    generate.add_argument("--review", action="store_true", help="Review generated tasks before saving")
    review = commands.add_parser("review-tasks", help="Review candidate tasks before collection")
    review.add_argument("tasks", type=Path)
    review.add_argument("--out", type=Path, required=True)
    review.add_argument("--base-env", type=Path)
    seed_env = commands.add_parser("seed-env", help="Seed Wave 0 assets and write a generation environment")
    seed_env.add_argument("--platform", choices=("desktop", "android"), required=True)
    seed_source = seed_env.add_mutually_exclusive_group(required=True)
    seed_source.add_argument("--scenario", type=Path)
    seed_source.add_argument("--theme")
    seed_env.add_argument("--apps", nargs="*", default=())
    seed_env.add_argument("--save-scenario", type=Path)
    seed_env.add_argument("--out-env", type=Path, required=True)
    seed_env.add_argument("--controller")
    seed_env.add_argument("--serial")
    seed_env.add_argument("--adb", default="adb")
    seed_env.add_argument("--dry-run", action="store_true", help="Print the injection plan without applying it")
    collect = commands.add_parser("collect", help="Execute one generated task and save its trajectory")
    collect.add_argument("graphs", type=Path, nargs="+", metavar="frozen_graph.json")
    collect.add_argument("--tasks", type=Path, required=True)
    collect.add_argument("--task-id", required=True)
    collect.add_argument("--out-dir", type=Path, required=True)
    device = collect.add_mutually_exclusive_group(required=True)
    device.add_argument("--controller")
    collect.add_argument("--container")
    device.add_argument("--serial")
    collect.add_argument("--adb", default="adb")
    collect.add_argument("--max-steps", type=int, default=35,
                         help="Maximum collection steps before stopping (default: 35)")
    collect.add_argument("--verify-outcome", action="store_true",
                         help="Verify completion independently from the final screenshot")
    export = commands.add_parser("export-qwen3vl", help="Export done trajectories to Qwen3-VL SFT JSONL")
    export.add_argument("inputs", type=Path, nargs="+", metavar="path")
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--coord-mode", choices=("norm1000", "pixel"), default="norm1000")
    export.add_argument("--format", dest="sample_format", choices=("multiturn", "step"), default="multiturn")
    export.add_argument("--with-think", action="store_true")
    export.add_argument("--keep-noop-steps", action="store_true")
    export.add_argument("--max-history-images", type=int, default=3)
    export.add_argument("--allow-unverified", action="store_true",
                        help="Offline debugging only: admit done trajectories without positive verification")
    args = parser.parse_args()

    if args.command == "export-qwen3vl":
        from .export_qwen3vl import export_qwen3vl

        stats = export_qwen3vl(args.inputs, args.out, coord_mode=args.coord_mode,
                               sample_format=args.sample_format, with_think=args.with_think,
                               drop_noop_steps=not args.keep_noop_steps,
                               max_history_images=args.max_history_images,
                               allow_unverified=args.allow_unverified)
        print(json.dumps(stats, ensure_ascii=False))
        return

    if args.command == "seed-env":
        from .consolidate import _write_json
        from .seed_env import apply_android_scenario, apply_desktop_scenario, build_base_env, generate_scenario_pack

        target = "controller" if args.platform == "desktop" else "serial"
        if not args.dry_run and not getattr(args, target):
            parser.error(f"seed-env --platform {args.platform} requires --{target} for live injection")
        try:
            if args.scenario:
                scenario = json.loads(args.scenario.read_text(encoding="utf-8"))
            else:
                from .adapter import LunaAdapter

                scenario = generate_scenario_pack(args.theme, args.platform, list(args.apps),
                                                  LunaAdapter(max_output_tokens=32768))
            env = build_base_env(scenario, args.apps)
            if args.save_scenario:
                _write_json(args.save_scenario, scenario)
            if args.platform == "desktop":
                planned = apply_desktop_scenario(scenario, controller_url=args.controller or "<controller>",
                                                 dry_run=args.dry_run, apps=args.apps)
            else:
                planned = apply_android_scenario(scenario, serial=args.serial or "<serial>", adb_bin=args.adb,
                                                 dry_run=args.dry_run, apps=args.apps)
        except ValueError as error:
            parser.error(str(error))
        _write_json(args.out_env, env)
        if args.dry_run:
            print(json.dumps(planned, ensure_ascii=False, indent=2))
        return

    if args.command != "show":
        from .adapter import AndroidAdapter, DesktopAdapter, LunaAdapter

    if args.command == "consolidate":
        from .consolidate import consolidate_graph

        data = consolidate_graph(
            args.graph, args.out, LunaAdapter(max_output_tokens=8192),
            max_chunk_regions=args.max_chunk_regions, max_chunk_controls=args.max_chunk_controls,
        )
        print(json.dumps(data["stats"], ensure_ascii=False))
        return
    if args.command in ("generate", "review-tasks"):
        from .consolidate import _write_json
        from .generate import extract_env_summary, generate_tasks, review_tasks

        env_summary = json.loads(args.base_env.read_text(encoding="utf-8")) if args.base_env else None
        if args.command == "review-tasks":
            tasks_data = json.loads(args.tasks.read_text(encoding="utf-8"))
            data = review_tasks(tasks_data, LunaAdapter(reasoning_effort="high", max_output_tokens=8192), env_summary=env_summary)
            _write_json(args.out, data)
            print(json.dumps(data["review_stats"]))
            return
        if args.prev_trajectories:
            session_entities = extract_env_summary(args.prev_trajectories)
            env_summary = ({"base_fixtures": env_summary, "session_entities": session_entities}
                           if args.base_env else session_entities)
        data = generate_tasks(
            args.graphs, None if args.review else args.out, LunaAdapter(max_output_tokens=32768),
            count=args.count, mode=args.mode,
            env_screenshots=args.screenshots, env_summary=env_summary, lang=args.lang,
            structures=args.structures, min_ops=args.min_ops, max_ops=args.max_ops,
        )
        if args.review:
            data = review_tasks(data, LunaAdapter(reasoning_effort="high", max_output_tokens=8192), env_summary=env_summary)
            _write_json(args.out, data)
        print(f"Saved {len(data['tasks'])} tasks to {args.out}")
        return
    if args.command == "collect":
        from .collect import run_collection

        if args.serial:
            platform = "android"
            adapter = AndroidAdapter(args.serial, adb_bin=args.adb)
        elif args.controller:
            platform = "desktop"
            adapter = DesktopAdapter(args.controller, container=args.container)
        else:
            parser.error("collect requires --serial or --controller")
        tasks = json.loads(args.tasks.read_text(encoding="utf-8"))["tasks"]
        task = next((item for item in tasks if item["id"] == args.task_id), None)
        if task is None:
            parser.error(f"Unknown task ID: {args.task_id}")
        result = run_collection(args.graphs, task, args.out_dir, platform=platform, call_model=LunaAdapter(),
                                screenshot_fn=adapter.screenshot, execute_action_fn=adapter.execute_qwen,
                                read_file_fn=adapter.read_guest_file, max_steps=args.max_steps,
                                verify_outcome=args.verify_outcome)
        print(json.dumps({k: result[k] for k in ("status", "reason", "calls_used", "steps_executed")},
                         ensure_ascii=False))
        if result["status"] != "done":
            raise SystemExit(1)
        return
    if args.command in ("run-desktop", "run-android"):
        from .adapter import local_patch_unchanged
        from .loop import TraversalLoop

        if args.command == "run-android":
            adapter = AndroidAdapter(args.serial, adb_bin=args.adb)
        else:
            adapter = DesktopAdapter(args.controller, container=args.container)
        loop = TraversalLoop(
            args.work_dir,
            app_name=args.app,
            scope=args.scope,
            call_model=LunaAdapter(single_attempt=True, transient_retries=3),
            android=args.command == "run-android",
            target_package=getattr(args, "target_package", None),
            recovery_capture_fn=adapter.recovery_screenshot if args.command == "run-android" else None,
            pointer_limits_fn=adapter.pointer_limits,
            screenshot_fn=adapter.screenshot,
            execute_action_fn=adapter.execute_qwen if args.command == "run-android" else adapter.execute,
            focus_dialog_fn=adapter.focus_background_dialog if args.command == "run-desktop" else None,
            anchor_check_fn=local_patch_unchanged,
            max_calls=args.max_calls,
        )
        results = loop.run(max_steps=args.max_steps)
        actions_executed = sum(result.get("actions_executed", 0) for result in results)
        cache_hits = sum(result.get("cache_hit", False) for result in results)
        print(json.dumps({"calls_used": loop.calls_used, "actions_executed": actions_executed,
                          "cache_hits": cache_hits, "results": results}, ensure_ascii=False, indent=2))
        data = loop.store.data
        print(render_skeleton_tree(data))
        return

    store = GraphStore(args.graph)
    data = store.data
    print(render_skeleton_tree(data))
    print(f"regions: {len(data['regions'])}")
    print(f"controls: {len(data['controls'])}")
    print(f"pending tasks: {len(store.pending_tasks())}")


if __name__ == "__main__":
    main()
