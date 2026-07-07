"""Entry point for the visual-driven (route B) traversal.

Mirrors ``run_random_walker.py`` env/agent construction but runs the a11y-free
``visual_traversal`` engine. Two modes:

  --perception-only --image <png>   Run YOLO+VLM perception on ONE screenshot,
                                     write som_labeled.png + elements.json so a
                                     human can eyeball detection/naming quality.
                                     No VM is started.

  (default)                          Full BFS visual traversal on the VM.

This file is NEW; it imports existing modules but modifies none.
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
    # android (route B on a phone — pure visual, never reads the a11y tree)
    p.add_argument("--android_console_port", type=int, default=5554)
    p.add_argument("--android_grpc_port", type=int, default=8554)
    p.add_argument("--avd_name", default="")
    # models
    p.add_argument("--model", default="Doubao")
    p.add_argument("--model_version", default="doubao-seed-1-8-251228")
    p.add_argument("--max_tokens", type=int, default=1500)
    p.add_argument("--temperature", type=float, default=0.5)
    p.add_argument("--use_ark", action="store_true")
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
    p.add_argument("--result_dir", default="graphs",
                   help="base dir for graph output; each run is saved under "
                        "<result_dir>/<YYYYMMDD>/<app_name>/ (date / app / files)")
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
                        "internet') and emits no OCR garbage. YOLO+OCR stays as the "
                        "automatic fallback when grounding yields nothing.")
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
        tag = os.path.basename(str(getattr(args, "result_dir", "") or "run").rstrip("/\\"))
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
        subprocess.Popen([sys.executable, mon, log_path], **kwargs)
        logger.info("live monitor window opened (tools/live_status.py)")
    except Exception as e:
        logger.warning("live monitor setup skipped (%s)", e)


def _build_perception(args):
    from gui_rewalk.env.utils import get_yolo_model
    from gui_rewalk.src.core.visual_traversal.visual_perception import VisualPerception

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
                        use_ark=args.use_ark, enable_thinking=args.enable_thinking)
    yolo, caption_mp = _build_perception(args)
    perception = VisualPerception(yolo, agent=agent, caption_mp=caption_mp,
                                  box_threshold=args.box_threshold,
                                  iou_threshold=args.iou_threshold,
                                  use_ocr=not args.no_ocr,
                                  ocr_engine=args.ocr_engine,
                                  ocr_languages=[s for s in args.ocr_lang.split(",") if s])
    perception.use_vlm_grounding = getattr(args, "vlm_grounding", False)

    with open(args.image, "rb") as f:
        shot = f.read()
    elements = perception.detect_and_name(shot)

    os.makedirs(args.result_dir, exist_ok=True)
    if perception.last_som_image is not None:
        Image.fromarray(perception.last_som_image).save(
            os.path.join(args.result_dir, "som_labeled.png"))
    out = [e.to_dict() for e in elements]
    with open(os.path.join(args.result_dir, "elements.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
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

    agent = GUIGenAgent(model=args.model, model_version=args.model_version,
                        max_tokens=args.max_tokens, temperature=args.temperature,
                        use_ark=args.use_ark, enable_thinking=args.enable_thinking)
    is_android = args.vm_provider == "android"
    # KEY: a11y tree is never requested in route B (require_a11y_tree=False).
    if is_android:
        from gui_rewalk.env.android_gui_gen_env import AndroidGUIGenEnv
        from gui_rewalk.src.config.config import (
            ANDROID_DEFAULT_AVD, ANDROID_STATUS_BAR_CROP_PX,
            ANDROID_NAV_BAR_CROP_PX, android_package_aliases,
        )
        from gui_rewalk.src.core.graph import state_graph as _sg
        # crop dynamic status/nav bars out of the visual hash (same as a11y traversal)
        _sg.set_visual_crop(ANDROID_STATUS_BAR_CROP_PX, ANDROID_NAV_BAR_CROP_PX)
        env = AndroidGUIGenEnv(
            avd_name=args.avd_name or ANDROID_DEFAULT_AVD,
            console_port=args.android_console_port,
            grpc_port=args.android_grpc_port,
            action_space=agent.action_space,
            headless=True,
            require_a11y_tree=False,
            package_aliases=android_package_aliases(),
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
            headless=args.headless, require_a11y_tree=False, os_type="Ubuntu",
        )
    yolo, caption_mp = _build_perception(args)
    perception = VisualPerception(yolo, agent=agent, caption_mp=caption_mp,
                                  box_threshold=args.box_threshold,
                                  iou_threshold=args.iou_threshold,
                                  use_ocr=not args.no_ocr,
                                  ocr_engine=args.ocr_engine,
                                  ocr_languages=[s for s in args.ocr_lang.split(",") if s])
    perception.use_vlm_grounding = getattr(args, "vlm_grounding", False)

    # Standard graph layout: <result_dir>/<YYYYMMDD>/<app_name>/  (date / app /
    # graph files: graph.json, node_artifacts/, screenshots/). A same-day re-run
    # of the same app gets an _HHMMSS suffix so it never clobbers the earlier
    # graph. Override the base dir with --result_dir (default "graphs").
    _date, _hms = time.strftime("%Y%m%d"), time.strftime("%H%M%S")
    _app = args.app_name or "app"
    output_root = os.path.join(args.result_dir, _date, _app)
    if os.path.isdir(output_root) and os.listdir(output_root):
        output_root = os.path.join(args.result_dir, _date, f"{_app}_{_hms}")
    os.makedirs(output_root, exist_ok=True)
    logger.info("graph output -> %s", output_root)

    from gui_rewalk.src.core.graph.traversal import startup_reset_app
    # #39: a11y-free desktop app-appearance must be judged VISUALLY. The a11y tree
    # is empty in route B, so the a11y-based wait_for_app would always time out →
    # ~90s tax per launch AND slow apps (LibreOffice cold start) declared dead →
    # relaunch loop that kills the still-painting instance (calc/impress 0-node
    # abort, 2026-06-30). Reuse the same VLM app-focus judge the engine's focus
    # guard uses; it returns the moment the target app is on-screen. Android keeps
    # its own foreground-package check (appear_check=None).
    from gui_rewalk.src.core.visual_traversal.visual_agents import AppFocusGuard
    appear_check = None if is_android else AppFocusGuard(agent, args.app_name).on_app

    agent.reset(logger)
    env.reset()
    if not is_android:
        time.sleep(60)
    # Launch the target app (kill → clear → relaunch) so traversal starts on it,
    # not on whatever was last open. Pure-visual: no a11y needed to launch/observe.
    if args.app_name:
        logger.info("Startup-resetting app '%s' ...", args.app_name)
        if not startup_reset_app(env, args.app_name, appear_check=appear_check):
            logger.warning("App '%s' did not appear within timeout — continuing",
                           args.app_name)
    obs = env._get_obs()

    def relaunch_fn():
        # Recover by relaunching the TARGET app (not just env.reset, which for a
        # crashed/off-app state would land on home). Visual engine calls this when
        # the focus guard sees an off-app screen or backtracking fails.
        if args.app_name:
            if not startup_reset_app(env, args.app_name, appear_check=appear_check):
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
        visual_engine.run(
            env=env, agent=agent, perception=perception, app_name=args.app_name,
            output_root=output_root, initial_obs=obs,
            max_states=args.max_states, max_actions=args.max_actions,
            relaunch_fn=relaunch_fn,
            stitch_node_image=getattr(args, "stitch_node_image", False),
            region_dedup=getattr(args, "region_dedup", False),
        )
        logger.info("done -> %s", output_root)
        return 0
    finally:
        # Release the docker container / VM so a queue run does not leak a live
        # QEMU per app (run_capability_collection does the same).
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
