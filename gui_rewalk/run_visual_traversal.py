"""Entry point for screenshot-only visual traversal.

Builds the environment and agent for the active ``visual_traversal`` engine.
Two modes:

  --perception-only --image <png>   Run VLM grounding or legacy YOLO+VLM
                                     perception on ONE screenshot,
                                     write som_labeled.png + elements.json so a
                                     human can eyeball detection/naming quality.
                                     No VM is started.

  (default)                          Full BFS visual traversal on the VM.

"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("visual_traversal.entry")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Visual-driven (VLM+OmniParser) traversal")
    # perception-only mode
    p.add_argument("--perception-only", action="store_true",
                   help="Run perception on a single image and exit (no VM)")
    p.add_argument("--image", type=str, default="",
                   help="Screenshot path for --perception-only")
    # VM / app
    p.add_argument("--vm_provider", default="vmware")
    p.add_argument("--path_to_vm", default="")
    p.add_argument("--screen_width", type=int, default=1920)
    p.add_argument("--screen_height", type=int, default=1080)
    p.add_argument("--headless", action="store_true")
    p.add_argument("--app_name", default="calculator")
    p.add_argument(
        "--clean_start",
        action="store_true",
        help="Explicitly clear target-app state before a fresh traversal. "
             "Default preserves existing data so additional page variants remain visible.")
    # android (route B on a phone — pure visual, never reads the a11y tree)
    p.add_argument("--android_console_port", type=int, default=5554)
    p.add_argument("--android_grpc_port", type=int, default=8554)
    p.add_argument("--avd_name", default="")
    # models
    p.add_argument("--model", default="Qwen")
    p.add_argument("--model_version", default="qwen3.7-plus")
    p.add_argument("--max_tokens", type=int, default=1500)
    p.add_argument("--temperature", type=float, default=0.5)
    p.add_argument("--enable_thinking", action="store_true")
    p.add_argument("--ocr_model_path", default="OmniParser/weights/icon_detect/model.pt")
    p.add_argument("--caption_weights", default="",
                   help="Florence-2 dir for caption fallback (optional)")
    p.add_argument("--no_ocr", action="store_true",
                   help="Disable OCR text recovery (YOLO-only detection)")
    p.add_argument("--ocr_engine", default="easyocr", choices=["easyocr", "paddleocr"],
                   help="OCR engine (OmniParser default = easyocr)")
    p.add_argument("--ocr_lang", default="en,ch_sim",
                   help="Comma-separated easyocr languages (e.g. 'en' for English-only)")
    # traversal limits / output
    p.add_argument("--max_states", type=int, default=30)
    p.add_argument("--max_actions", type=int, default=100)
    p.add_argument(
        "--require_complete", action="store_true",
        help="Return a non-zero exit code unless the persisted schema-v3 graph "
             "passes the traversal completion certificate (frontier, scrolling, "
             "controls, state restoration, Page/Variant, routing and capability "
             "checks)")
    p.add_argument(
        "--no_navigation_effect_verify", dest="verify_navigation_effect",
        action="store_false", default=True,
        help="Disable semantic before/after verification for frontier actions")
    p.add_argument("--result_dir", default="artifacts/runs",
                   help="base dir for graph output; each run is saved under "
                        "<result_dir>/<YYYYMMDD>/<app_name>/ (date / app / files)")
    p.add_argument("--resume", default=None, metavar="GRAPH_JSON",
                   help="Continue an existing traversal: path to a prior "
                        "graph.json. Its dir becomes the output dir (writes back "
                         "into the SAME graph), the in-memory dedup/identity ledgers "
                         "are rebuilt from it, and exploration picks up where it "
                         "stopped (already-clicked buttons/sidebars are not re-"
                         "explored). Invalid, missing, or incompatible graphs fail "
                         "closed and are never replaced by a fresh run.")
    p.add_argument("--box_threshold", type=float, default=0.05)
    p.add_argument("--iou_threshold", type=float, default=0.7)
    p.add_argument("--region_dedup", action="store_true",
                   help="Desktop: VLM region segmentation + region tagging + "
                        "cross-node region dedup (node-region-button data for "
                        "the graph router; G2 round)")
    p.add_argument("--stitch_node_image", action="store_true",
                   help="STITCH_NODE_IMAGE: stitch a scrollable page's frames into "
                        "one full-page composite, name it ONCE (fewer VLM calls), "
                        "and use it as the node image. Android-only; identity is "
                        "unchanged (element-set). Default off = per-viewport.")
    p.add_argument("--vlm_grounding", action="store_true",
                   help="VLM_GROUNDING: source elements from ONE VLM call that "
                        "returns name+type+category+bbox directly (no YOLO/OCR). "
                        "Recovers prominent rows YOLO misses (Settings 'Network & "
                        "internet') and emits no OCR garbage. This mode does not "
                        "load or fall back to OmniParser; empty grounding fails "
                        "closed. Legacy mode still uses YOLO+OCR.")
    p.add_argument(
        "--semantic_inventory", action="store_true",
        help="Experimental bbox-free semantic blocks/elements; geometry is produced "
             "only by single-target live grounding. Takes priority over --vlm_grounding "
             "and does not load OmniParser.")
    p.add_argument(
        "--target_element", default="", metavar="NAME",
        help="Perception-only semantic mode: ground and review this one inventory element.")
    p.add_argument("--live_monitor", dest="live_monitor", action="store_true",
                   default=True, help="Auto-open the natural-language live status "
                        "window (tools/live_status.py) in a new console at start.")
    p.add_argument("--no_live_monitor", dest="live_monitor", action="store_false",
                   help="Disable the auto-opened live status window.")
    return p.parse_args()


def setup_live_monitor(args) -> None:
    """[2026-07-07 用户] Tee engine logs to a clean UTF-8 file and auto-open the
    natural-language status window (tools/live_status.py) in a NEW console, so
    starting a traversal pops the monitor automatically. Best-effort: any failure
    (headless box, no console) just skips it — the run is never affected."""
    try:
        os.makedirs("_scratch", exist_ok=True)
        # [2026-07-08 用户] tag by RESULT_DIR + APP + PID, not result_dir alone.
        # Before: every app under one --result_dir (e.g. `graphs`) wrote the SAME
        # `live_graphs.log` in mode="w", so parallel/sequential apps CLOBBERED each
        # other's log — clipper's file ended up full of clock's output, wrecking
        # per-app debugging. app_name + pid make each traversal's log unique.
        _rd = os.path.basename(str(getattr(args, "result_dir", "") or "run").rstrip("/\\"))
        _app = str(getattr(args, "app_name", "") or "app")
        _safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in _app)[:40]
        tag = f"{_rd}_{_safe}_{os.getpid()}"
        log_path = os.path.join("_scratch", f"live_{tag}.log")
        # clean UTF-8 file handler on the root logger (Chinese never mangled)
        fh = logging.FileHandler(log_path, mode="w", encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(fh)
        logger.info("live log -> %s", log_path)
        if not getattr(args, "live_monitor", True):
            return
        mon = os.path.join(REPO_ROOT, "tools", "live_status.py")
        if not os.path.exists(mon):
            return
        kwargs = {}
        if os.name == "nt":                       # own window, doesn't block the run
            kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        # Pass the supervised traversal PID explicitly.  The monitor must not
        # infer completion from a quiet log because one grounding request may be
        # silent for up to 150 seconds.
        subprocess.Popen(
            [sys.executable, mon, log_path, "--pid", str(os.getpid())],
            **kwargs,
        )
        logger.info("live monitor window opened (tools/live_status.py)")
    except Exception as e:
        logger.warning("live monitor setup skipped (%s)", e)


def write_completion_certificate(graph, output_root: str) -> dict:
    """Derive and atomically persist the fail-closed traversal certificate."""
    from gui_rewalk.src.core.graph.traversal_completion import (
        evaluate_traversal_completion,
    )

    certificate = evaluate_traversal_completion(graph)
    destination = os.path.join(output_root, "completion.json")
    temporary = destination + ".tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(certificate, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.replace(temporary, destination)
    failed = [
        check_id for check_id, check in certificate.get("checks", {}).items()
        if check.get("passed") is not True
    ]
    logger.info(
        "traversal completion certificate: status=%s failed_checks=%s -> %s",
        certificate.get("status"), failed, destination)
    return certificate


def _build_perception(args):
    # Direct VLM grounding locates and names elements itself. Loading OmniParser
    # here consumed memory/startup time but could never contribute a fallback:
    # the grounding path deliberately fails closed on an empty response.
    if (getattr(args, "semantic_inventory", False)
            or getattr(args, "vlm_grounding", False)):
        yolo = None
    else:
        from gui_rewalk.env.utils import get_yolo_model
        yolo = get_yolo_model(args.ocr_model_path)
    caption_mp = None
    if args.caption_weights and os.path.isdir(args.caption_weights):
        try:
            from gui_rewalk.env.utils import get_caption_model_processor
            caption_mp = get_caption_model_processor(model_path=args.caption_weights)
        except Exception as e:
            logger.warning("caption model load failed (%s); proceeding VLM-only", e)
    return yolo, caption_mp


def run_perception_only(args) -> int:
    import numpy as np
    from PIL import Image
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception

    if not args.image or not os.path.exists(args.image):
        logger.error("--perception-only requires a valid --image path")
        return 2

    agent = GUIGenAgent(model=args.model, model_version=args.model_version,
                        max_tokens=args.max_tokens, temperature=args.temperature,
                        enable_thinking=args.enable_thinking)
    yolo, caption_mp = _build_perception(args)
    perception = VisualPerception(yolo, agent=agent, caption_mp=caption_mp,
                                  box_threshold=args.box_threshold,
                                  iou_threshold=args.iou_threshold,
                                  use_ocr=not args.no_ocr,
                                  ocr_engine=args.ocr_engine,
                                  ocr_languages=[s for s in args.ocr_lang.split(",") if s])
    perception.use_vlm_grounding = getattr(args, "vlm_grounding", False)
    perception.use_semantic_inventory = getattr(args, "semantic_inventory", False)

    with open(args.image, "rb") as f:
        shot = f.read()
    elements = (perception.semantic_inventory(shot)
                if perception.use_semantic_inventory
                else perception.detect_and_name(shot))

    os.makedirs(args.result_dir, exist_ok=True)
    if not perception.use_semantic_inventory and perception.last_som_image is not None:
        Image.fromarray(perception.last_som_image).save(
            os.path.join(args.result_dir, "som_labeled.png"))
    out = [e.to_dict() for e in elements]
    with open(os.path.join(args.result_dir, "elements.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    if perception.use_semantic_inventory:
        with open(os.path.join(args.result_dir, "semantic_inventory.json"),
                  "w", encoding="utf-8") as f:
            json.dump({"page": perception.last_page_name,
                       "surface_kind": perception.last_surface_kind,
                       "blocks": perception.last_semantic_blocks},
                      f, ensure_ascii=False, indent=2)
        target_name = str(getattr(args, "target_element", "") or "").strip().casefold()
        if target_name:
            candidates = [e for e in elements if e.name.strip().casefold() == target_name]
            target = candidates[0] if len(candidates) == 1 else None
            grounded = perception.ground_target(shot, target) if target is not None else None
            review = {"accepted": False,
                      "reason": "target absent or ambiguous in semantic inventory"}
            attempts = []
            if grounded is not None:
                from gui_rewalk.src.core.visual_traversal.agents.review import AnnotationReviewer
                reviewer = AnnotationReviewer(agent)
                review = reviewer.review_target(shot, grounded, target)
                attempts.append({"diagnostic": dict(perception.last_target_grounding),
                                 "review": dict(review)})
                if review.get("accepted") is not True:
                    grounded = perception.ground_target(
                        shot, target, force_refresh=True,
                        correction_hint=str(review.get("reason") or ""))
                    if grounded is not None:
                        review = reviewer.review_target(shot, grounded, target)
                    else:
                        review = {"accepted": False,
                                  "reason": "corrected target not found"}
                    attempts.append({
                        "diagnostic": dict(perception.last_target_grounding),
                        "review": dict(review)})
            elif target is not None:
                attempts.append({"diagnostic": dict(perception.last_target_grounding),
                                 "review": dict(review)})
            if grounded is not None:
                image = Image.open(args.image).convert("RGB")
                from PIL import ImageDraw
                draw = ImageDraw.Draw(image)
                x, y, width, height = grounded.bbox_xywh
                draw.rectangle([x, y, x + width, y + height], outline="red", width=4)
                image.save(os.path.join(args.result_dir, "target_overlay.png"))
            with open(os.path.join(args.result_dir, "target_grounding.json"),
                      "w", encoding="utf-8") as f:
                json.dump({"target": target.to_dict() if target else None,
                           "grounded": grounded.to_dict() if grounded else None,
                           "diagnostic": perception.last_target_grounding,
                           "review": review,
                           "attempts": attempts}, f, ensure_ascii=False, indent=2)
    logger.info("perception-only: %d elements -> %s/{som_labeled.png,elements.json}",
                len(elements), args.result_dir)
    for e in elements:
        logger.info("  [%2d] %-20s %-8s %s int=%s", e.id, e.name, e.el_type,
                    e.center, e.interactive)
    return 0


def run_full(args) -> int:
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    from gui_rewalk.env.desktop_gui_gen_env import DesktopGUIGenEnv
    from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception
    from gui_rewalk.src.core.visual_traversal import visual_engine

    if getattr(args, "resume", None):
        resume_candidate = os.path.abspath(args.resume)
        if not os.path.isfile(resume_candidate):
            logger.error("RESUME: graph path does not exist: %s", resume_candidate)
            return 2

    agent = GUIGenAgent(model=args.model, model_version=args.model_version,
                        max_tokens=args.max_tokens, temperature=args.temperature,
                        enable_thinking=args.enable_thinking)
    is_android = args.vm_provider == "android"
    # Both environments expose screenshot observations only.
    if is_android:
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        from gui_rewalk.src.config.config import (
            ANDROID_DEFAULT_AVD, ANDROID_STATUS_BAR_CROP_PX,
            ANDROID_NAV_BAR_CROP_PX,
        )
        from gui_rewalk.src.core.graph import state_graph as _sg
        # Crop dynamic status/nav bars out of the visual hash.
        _sg.set_visual_crop(ANDROID_STATUS_BAR_CROP_PX, ANDROID_NAV_BAR_CROP_PX)
        env = AndroidGUIGenEnv(
            avd_name=args.avd_name or ANDROID_DEFAULT_AVD,
            console_port=args.android_console_port,
            grpc_port=args.android_grpc_port,
            action_space=agent.action_space,
            headless=True,
        )
    else:
        # The Android status/nav-bar band crop is platform geometry (a fixed system
        # strip at top/bottom). On desktop the top is the app MENU BAR (File/Edit/…,
        # real UI), so disable the band for desktop or it would amputate menus.
        from gui_rewalk.src.core.visual_traversal import visual_filter as _vf
        _vf.SYSTEM_UI_BAND_ENABLED = False
        env = DesktopGUIGenEnv(
            provider_name=args.vm_provider, path_to_vm=args.path_to_vm,
            action_space=agent.action_space,
            screen_size=(args.screen_width, args.screen_height),
            headless=args.headless, os_type="Ubuntu",
        )
    yolo, caption_mp = _build_perception(args)
    perception = VisualPerception(yolo, agent=agent, caption_mp=caption_mp,
                                  box_threshold=args.box_threshold,
                                  iou_threshold=args.iou_threshold,
                                  use_ocr=not args.no_ocr,
                                  ocr_engine=args.ocr_engine,
                                  ocr_languages=[s for s in args.ocr_lang.split(",") if s])
    perception.use_vlm_grounding = getattr(args, "vlm_grounding", False)
    perception.use_semantic_inventory = getattr(args, "semantic_inventory", False)

    # Standard graph layout: <result_dir>/<YYYYMMDD>/<app_name>/  (date / app /
    # graph files: graph.json, node_artifacts/, screenshots/). A same-day re-run
    # of the same app gets an _HHMMSS suffix so it never clobbers the earlier
    # graph. Override the base dir with --result_dir (default "artifacts/runs").
    # [2026-07-08 用户 断点续跑] --resume: write BACK into the prior graph's dir
    # (continue it) instead of minting a fresh date/app dir. The graph.json's own
    # directory IS the output_root (screenshots/ + node_artifacts/ live beside it).
    resume_graph_path = None
    if getattr(args, "resume", None):
        rp = os.path.abspath(args.resume)
        if os.path.isfile(rp):
            resume_graph_path = rp
            output_root = os.path.dirname(rp)
            logger.info("RESUME: continuing existing graph %s (output_root -> %s)",
                        rp, output_root)
        else:
            # Guarded at run_full entry. Keep this branch fail-closed in case the
            # file disappears between validation and environment construction.
            logger.error("RESUME: graph path disappeared before load: %s", rp)
            return 2
    if resume_graph_path is None:
        _date, _hms = time.strftime("%Y%m%d"), time.strftime("%H%M%S")
        _app = args.app_name or "app"
        output_root = os.path.join(args.result_dir, _date, _app)
        if os.path.isdir(output_root) and os.listdir(output_root):
            output_root = os.path.join(args.result_dir, _date, f"{_app}_{_hms}")
    os.makedirs(output_root, exist_ok=True)
    logger.info("graph output -> %s", output_root)

    from gui_rewalk.src.core.app_lifecycle import (
        restart_app_preserving_data,
        startup_reset_app,
    )
    # #39: a11y-free desktop app-appearance must be judged VISUALLY. The a11y tree
    # is empty in route B, so the a11y-based wait_for_app would always time out →
    # ~90s tax per launch AND slow apps (LibreOffice cold start) declared dead →
    # relaunch loop that kills the still-painting instance (calc/impress 0-node
    # abort, 2026-06-30). Reuse the same VLM app-focus judge the engine's focus
    # guard uses; it returns the moment the target app is on-screen. Android keeps
    # its own foreground-package check (appear_check=None).
    from gui_rewalk.src.core.visual_traversal.agents import AppFocusGuard
    appear_check = None if is_android else AppFocusGuard(agent, args.app_name).on_app

    agent.reset(logger)
    env.reset()
    if not is_android:
        time.sleep(60)
    # Preserve application data by default so existing prerequisite resources
    # can be bound instead of deleted. A caller may request the historical clean
    # reset explicitly with --clean_start for an isolated reproducibility run.
    if args.app_name:
        clean_reset = bool(getattr(args, "clean_start", False)) \
            and not resume_graph_path
        logger.info(
            "%s app '%s' ...",
            "Startup-resetting" if clean_reset
            else "Data-preserving restart of",
            args.app_name)
        launch_ready = (
            startup_reset_app(
                env, args.app_name, appear_check=appear_check)
            if clean_reset
            else restart_app_preserving_data(
                env, args.app_name, appear_check=appear_check)
        )
        if not launch_ready:
            logger.warning("App '%s' did not appear within timeout — continuing",
                           args.app_name)
    obs = env._get_obs()

    def relaunch_fn():
        # Recover by relaunching the TARGET app (not just env.reset, which for a
        # crashed/off-app state would land on home). Visual engine calls this when
        # the focus guard sees an off-app screen or backtracking fails.
        if args.app_name:
            if not restart_app_preserving_data(
                    env, args.app_name, appear_check=appear_check):
                # App did not appear (crashed for good / not installed / wrong
                # package). The focus guard will see we are still off-app and,
                # after MAX_RELAUNCH_ATTEMPTS, abort instead of recording junk.
                logger.warning("relaunch: app '%s' did not appear — likely "
                               "crashed or not installed on this device",
                               args.app_name)
        else:
            env.reset()
            if not is_android:
                time.sleep(60)
        return env._get_obs()

    try:
        graph = visual_engine.run(
            env=env, agent=agent, perception=perception, app_name=args.app_name,
            output_root=output_root, initial_obs=obs,
            max_states=args.max_states, max_actions=args.max_actions,
            relaunch_fn=relaunch_fn,
            stitch_node_image=getattr(args, "stitch_node_image", False),
            region_dedup=getattr(args, "region_dedup", False),
            resume_path=resume_graph_path,
            verify_navigation_effect=getattr(
                args, "verify_navigation_effect", True),
        )
        certificate = write_completion_certificate(graph, output_root)
        if (getattr(args, "require_complete", False)
                and certificate.get("status") != "certified"):
            failed = [
                check_id
                for check_id, check in certificate.get("checks", {}).items()
                if check.get("passed") is not True
            ]
            logger.error(
                "quality gate failed: traversal completion certificate is "
                "incomplete (stop=%r, failed_checks=%s)",
                getattr(graph, "stop_reason", ""), failed)
            return 3
        logger.info("done -> %s", output_root)
        return 0
    finally:
        # Release the docker container / VM so a queue run does not leak a live
        # QEMU per app; each traversal owns its environment lifecycle.
        try:
            env.close()
            logger.info("env closed (container/VM released)")
        except Exception as _e:
            logger.warning("env.close() failed: %s", _e)


def main() -> int:
    args = parse_args()
    setup_live_monitor(args)
    if args.perception_only:
        return run_perception_only(args)
    return run_full(args)


if __name__ == "__main__":
    sys.exit(main())
