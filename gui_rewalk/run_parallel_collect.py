"""并行采集编排器 (D29): 每应用批量生成简单指令 + W 路并行采集。

两阶段:
  gen     : 每个应用用非 long_chain 生成简单指令(1-3步), 批量+dedup 攒到目标量,
            存 _instructions_par_<app>.json (可续: 已有则只补足差额)。
  collect : 把每应用指令切成 chunk, W 路并行跑 run_capability_collection 子进程。
            桌面 docker → provider 自动分配端口 + 每 chunk 一个新容器(天然 chunk 级隔离);
            移动 android → 每个 worker slot 分配 console/grpc 端口。
            断点续采: chunk 跑完写 .done, 重跑跳过。

应用清单: --result_dirs 下自动发现 (gen_data/*/graphs/*graph*.json + .../nodes)。

用法(桌面 js1):
  python gui_rewalk/run_parallel_collect.py --phase all \
    --provider docker --path_to_vm /tmp/System.qcow2 \
    --result_glob 'result_js1_*_260618' --extra_result result_setting_qwen_0603_noopfix \
    --per_app 500 --parallel 16 --chunk 10 --platform OS --date 260624d --model Qwen
用法(移动):
  python gui_rewalk/run_parallel_collect.py --phase all --provider android \
    --result_glob 'result_android_*_2606*' --per_app 1000 --parallel 16 --chunk 40 \
    --platform mobile --date 260624m --model Qwen
"""
import sys, os, json, argparse, subprocess, time, glob, traceback
sys.path.insert(0, "."); sys.path.insert(0, "OSWorld"); sys.path.insert(0, "gui_rewalk")
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

_LOG = threading.Lock()
def log(m):
    with _LOG:
        print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)

# Stagger container/emulator startups: the docker provider's dynamic port
# allocation races when 2+ containers start in the same instant (two pick the
# same free port → "port is already allocated"). Serialize STARTS so each binds
# its ports before the next begins; runs then overlap normally.
_LAUNCH = threading.Lock()
_LAST_LAUNCH = [0.0]
def _stagger(seconds):
    with _LAUNCH:
        wait = seconds - (time.time() - _LAST_LAUNCH[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_LAUNCH[0] = time.time()


def _prune_dead_docker():
    """Remove created/exited osworld-docker containers. A failed container start
    leaves a 'Created' container holding its port reservation, which docker's
    port picker doesn't free → cascades into more 'port already allocated'
    failures. Pruning the dead ones (NOT running, NOT other images) before each
    launch keeps the pool clean. knowu/other images are untouched (ancestor
    filter)."""
    try:
        out = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "ancestor=happysixd/osworld-docker",
             "--filter", "status=created", "--filter", "status=exited"],
            capture_output=True, text=True, timeout=30).stdout.split()
        if out:
            subprocess.run(["docker", "rm", "-f"] + out,
                           capture_output=True, timeout=60)
    except Exception:
        pass


def app_key(name):
    return "".join(c if c.isalnum() else "_" for c in str(name)).strip("_")


def discover_apps(result_dirs):
    """每个 result 目录 → (app_name, graph_path, node_dir)。"""
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    apps = []
    for rd in result_dirs:
        gs = sorted(glob.glob(os.path.join(rd, "gen_data", "*", "graphs", "*graph*.json")))
        nds = sorted(glob.glob(os.path.join(rd, "gen_data", "*", "*", "nodes")))
        if not gs or not nds:
            log(f"[discover] 跳过 {rd} (无 graph/nodes)")
            continue
        graph_path, node_dir = gs[0], nds[0]
        try:
            app = StateGraph.load(graph_path).app_name or os.path.basename(rd)
        except Exception:
            app = os.path.basename(rd)
        apps.append({"app": app, "graph": graph_path, "node_dir": node_dir, "result": rd})
    return apps


# ── gen phase ────────────────────────────────────────────────────────────
def gen_for_app(a, target, model, batch=20, max_dry=4):
    """批量生成 simple 指令到 target, dedup, 续采。返回指令文件路径。"""
    from gui_rewalk.src.core.graph.state_graph import StateGraph
    from gui_rewalk.src.core.scenario.capability_instruction_gen import (
        CapabilityInstructionGenerator, Instruction, CapabilityRef)
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    out_path = f"_instructions_par_{app_key(a['app'])}.json"
    have = []
    if os.path.exists(out_path):
        try:
            have = json.load(open(out_path, encoding="utf-8"))
        except Exception:
            have = []
    if len(have) >= target:
        log(f"[gen] {a['app']}: 已有 {len(have)}>= {target}, 跳过")
        return out_path
    graph = StateGraph.load(a["graph"])
    gen = CapabilityInstructionGenerator(a["node_dir"], agent=None, graph=graph)
    gen.load_capabilities()
    use_ark = model != "Qwen"
    gen.agent = GUIGenAgent(
        model=model, model_version=("qwen3.7-plus" if model == "Qwen" else "doubao-seed-1-8-251228"),
        max_tokens=8000, top_p=0.95, temperature=0.9,
        action_space="gen_data", observation_type="screenshot",
        enable_ocr=False, max_trajectory_length=0, max_retry=2,
        enable_thinking=False, use_ark=use_ark)
    seen = {x["instruction"].strip() for x in have}
    acc = list(have)
    dry = 0
    while len(acc) < target and dry < max_dry:
        try:
            batch_ins = gen.generate(n=batch, long_chain=False)
        except Exception as e:
            log(f"[gen] {a['app']}: batch 失败 {e}"); dry += 1; continue
        new = 0
        for ins in batch_ins:
            k = ins.instruction.strip()
            if k and k not in seen:
                seen.add(k); acc.append(ins.to_dict()); new += 1
        dry = dry + 1 if new == 0 else 0
        log(f"[gen] {a['app']}: +{new} → {len(acc)}/{target}")
        # 增量保存(可续)
        for i, x in enumerate(acc, 1):
            x["instruction_id"] = f"CAP{i:04d}"
        json.dump(acc, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"[gen] {a['app']}: 完成 {len(acc)} 条 → {out_path}")
    return out_path


# ── collect phase ────────────────────────────────────────────────────────
def make_chunks(instr_path, app, chunk):
    """把指令文件切成 chunk 文件, 返回 [(chunk_path, idx)]。"""
    data = json.load(open(instr_path, encoding="utf-8"))
    cdir = f"_chunks_{app_key(app)}"
    os.makedirs(cdir, exist_ok=True)
    out = []
    for i in range(0, len(data), chunk):
        cp = os.path.join(cdir, f"chunk_{i//chunk:03d}.json")
        if not os.path.exists(cp):
            json.dump(data[i:i+chunk], open(cp, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
        out.append((cp, i // chunk))
    return out


def run_chunk(job, args, py, port_pool):
    """跑一个 chunk 子进程。docker 自动端口; android 从池取端口。"""
    a, cp, idx = job["app"], job["chunk"], job["idx"]
    done = cp + ".done"
    if os.path.exists(done):
        return (a["app"], idx, "skip")
    cmd = [py, "gui_rewalk/run_capability_collection.py",
           "--graph_path", a["graph"], "--node_dir", a["node_dir"],
           "--vm_provider", args.provider, "--platform", args.platform,
           "--date", args.date, "--instructions_file", cp,
           "--model", args.model, "--max_steps_per_scenario", str(args.max_steps),
           "--skip_vlm_score"]
    port = None
    if args.provider == "docker":
        cmd += ["--path_to_vm", args.path_to_vm,
                "--docker_recycle_every", str(args.recycle_every)]
    elif args.provider == "android":
        port = port_pool.get()  # blocks until a slot free
        cmd += ["--android_console_port", str(port),
                "--android_grpc_port", str(port + 3000)]
    # serialize startup to dodge the docker port-allocation race; prune dead
    # containers first so stale port reservations don't cascade.
    if args.provider == "docker":
        _prune_dead_docker()
    _stagger(args.launch_stagger)
    logf = f"_par_{app_key(a['app'])}_{idx:03d}.log"
    try:
        with open(logf, "w") as f:
            r = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT,
                               timeout=args.chunk_timeout)
        ok = r.returncode == 0
        if ok:
            open(done, "w").write("ok")
        return (a["app"], idx, "ok" if ok else f"rc={r.returncode}")
    except subprocess.TimeoutExpired:
        return (a["app"], idx, "timeout")
    except Exception as e:
        return (a["app"], idx, f"err:{e}")
    finally:
        if port is not None:
            port_pool.put(port)


def main():
    import queue
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["gen", "collect", "all"], default="all")
    ap.add_argument("--provider", choices=["docker", "android"], required=True)
    ap.add_argument("--path_to_vm", default="/tmp/System.qcow2")
    ap.add_argument("--result_glob", default="")
    ap.add_argument("--extra_result", action="append", default=[])
    ap.add_argument("--per_app", type=int, default=500)
    ap.add_argument("--parallel", type=int, default=16)
    ap.add_argument("--chunk", type=int, default=10)
    ap.add_argument("--platform", default="OS")
    ap.add_argument("--date", required=True)
    ap.add_argument("--model", default="Qwen")
    ap.add_argument("--max_steps", type=int, default=15)
    ap.add_argument("--chunk_timeout", type=int, default=7200)
    ap.add_argument("--launch_stagger", type=int, default=18,
                    help="container/emulator 启动间隔秒(避开 docker 端口分配竞态)")
    ap.add_argument("--recycle_every", type=int, default=5,
                    help="docker: 每 N 条 episode 重建容器(1=每条最干净最慢, 5≈10min 平衡)")
    ap.add_argument("--android_base_port", type=int, default=5554)
    ap.add_argument("--only_app", default="", help="只跑某个 app(小试用)")
    args = ap.parse_args()

    result_dirs = sorted(glob.glob(args.result_glob)) if args.result_glob else []
    result_dirs += args.extra_result
    apps = discover_apps(result_dirs)
    if args.only_app:
        apps = [a for a in apps if args.only_app.lower() in a["app"].lower()]
    log(f"发现 {len(apps)} 应用: {[a['app'] for a in apps]}")
    if not apps:
        log("无应用, 退出"); return

    # gen
    if args.phase in ("gen", "all"):
        for a in apps:
            a["instr"] = gen_for_app(a, args.per_app, args.model)
    else:
        for a in apps:
            a["instr"] = f"_instructions_par_{app_key(a['app'])}.json"

    if args.phase == "gen":
        log("仅生成, 结束"); return

    # build jobs (chunks across all apps, interleaved 以便各应用同时推进)
    per_app_chunks = {a["app"]: make_chunks(a["instr"], a["app"], args.chunk) for a in apps}
    app_by_name = {a["app"]: a for a in apps}
    jobs = []
    maxc = max((len(v) for v in per_app_chunks.values()), default=0)
    for ci in range(maxc):
        for a in apps:
            cl = per_app_chunks[a["app"]]
            if ci < len(cl):
                cp, idx = cl[ci]
                jobs.append({"app": app_by_name[a["app"]], "chunk": cp, "idx": idx})
    log(f"共 {len(jobs)} chunk, {args.parallel} 路并行 (chunk={args.chunk})")

    port_pool = queue.Queue()
    if args.provider == "android":
        for w in range(args.parallel):
            port_pool.put(args.android_base_port + 2 * w)

    py = sys.executable
    done = {"ok": 0, "skip": 0, "fail": 0}
    with ThreadPoolExecutor(max_workers=args.parallel) as ex:
        futs = [ex.submit(run_chunk, j, args, py, port_pool) for j in jobs]
        for fu in as_completed(futs):
            app, idx, st = fu.result()
            cat = "ok" if st in ("ok", "skip") else "fail"
            done["skip" if st == "skip" else cat] = done.get("skip" if st == "skip" else cat, 0) + 1
            log(f"[chunk] {app} #{idx}: {st}  (ok={done['ok']} skip={done['skip']} fail={done['fail']})")
    log(f"全部完成: {done}")


if __name__ == "__main__":
    main()
