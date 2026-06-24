"""IMPOSSIBLE 反思器: 把 final_status=impossible 的 episode 分类, 并对"指令欠定义"
(B 类)产出一条修好的可行指令, 供补采。

为什么: 采集里的 impossible 是个大杂烩——有的是真不可行(应用没这功能/conditional
正确判无需操作, =好样本), 有的其实是**指令漏了必填项**(如 WPA2 没给密码→Save 灰掉,
agent 做对了其余却存不了), 还有的只是 agent 没做好 / pipeline bug。逐一分类后:

  A_infeasible    真不可行            -> 留库, 高质量 impossible 样本
  B_underspecified 指令欠定义(可修)    -> 原条留作样本 + 产出 repaired_instruction 补采
  C_agent_failure  任务可行但agent搞砸  -> 不是真 impossible, 重试/丢弃
  D_pipeline_bug   工具缺陷(滚动/串号)  -> 报开发, 不入库

判别式 VLM(Qwen)看 指令 + 起始/末态截图 + 轨迹摘要 + agent 的不可行理由。B 类必须能
点名"缺了哪个必填项"且有硬证据(禁用提交键/必填项空), 否则不许臆造(防止把真不可行硬修)。

用法:
  export PYTHONPATH='.;OSWorld'; export DASHSCOPE_API_KEY=...
  python tools/impossible_reflect.py <collections根 或 含 episodes/ 的目录> \
      [--model Qwen|Doubao] [--include_all] [-o reflect_report.json]
产物: reflect_report.json(逐条分类) + repaired_instructions.json(B 类可行指令, 可直接喂
run_capability_collection 补采)。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from PIL import Image


def _load(p: Path) -> Any:
    with p.open("r", encoding="utf-8") as f:
        return json.load(f)


def find_episodes(root: Path) -> List[Path]:
    if (root / "trajectory.json").exists():
        return [root]
    return sorted(p.parent for p in root.rglob("trajectory.json"))


def _img_np(p: Optional[Path]) -> Optional[np.ndarray]:
    if not p or not p.exists():
        return None
    return np.array(Image.open(p).convert("RGB"))


def _summary(steps: List[Dict[str, Any]]) -> str:
    out = []
    for i, s in enumerate(steps):
        th = (s.get("thinking") or "").replace("\n", " ")[:70]
        out.append(f"{i:2d} {s.get('action','')}: {th}")
    return "\n".join(out)


REFLECT_PROMPT = """\
You are inspecting a GUI agent episode that ended IMPOSSIBLE (the agent could not
complete the task within its step budget).

Task instruction: {instruction}
App: {app}
The agent's own final reason: {reason}
What the agent did, step by step:
{summary}

Two screenshots are provided: the START screen and the FINAL screen where it stopped.

Classify WHY it ended impossible into exactly ONE class. Respond JSON (no fences):
{{
  "impossible_class": "A_infeasible" | "B_underspecified" | "C_agent_failure" | "D_pipeline_bug",
  "blocked_reason": "one sentence: what specifically blocked completion",
  "missing_params": [],
  "repaired_instruction": "",
  "keep_as_sample": true,
  "evidence": "what in the screenshots / steps supports this"
}}

Class definitions:
- A_infeasible: the app genuinely cannot do this, OR a conditional task correctly
  resolved to 'no action needed'. The agent correctly reached an infeasible state. KEEP.
- B_underspecified: the task is doable in principle but the INSTRUCTION omitted a
  REQUIRED input, so a submit/save control stayed disabled or a required field stayed
  empty (e.g. a Wi-Fi password is required for WPA/WPA2 security but the instruction
  gave none). Fill `missing_params` and write `repaired_instruction`: the SAME task
  reworded so it CAN succeed, with the missing input given a concrete valid value
  (e.g. add "密码设为 'Test1234'"). KEEP original as sample AND it will be re-collected.
- C_agent_failure: the task IS feasible and fully specified, but the agent botched it
  (clicked wrong things, gave up early, never reached the goal screen). NOT a real impossible.
- D_pipeline_bug: failure caused by a tooling defect (frozen/blank screen, broken
  scrolling, a wrong/unrelated app appearing), not the task itself.

Rules — be conservative:
- Only choose B if you can NAME a concrete missing required input AND see evidence
  (a disabled submit button / an empty required field). Do NOT invent a missing param
  for genuinely infeasible (A) tasks.
- repaired_instruction is non-empty ONLY for class B.
"""


def _parse_json(txt: str) -> Optional[Dict[str, Any]]:
    if not txt:
        return None
    s = txt.strip()
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(s[i:j + 1])
        except Exception:
            return None
    return None


def reflect_episode(ep: Path, agent) -> Dict[str, Any]:
    tj = _load(ep / "trajectory.json")
    meta = tj.get("meta", {}) if isinstance(tj, dict) else {}
    if (ep / "meta.json").exists():
        try:
            meta = {**meta, **_load(ep / "meta.json")}
        except Exception:
            pass
    steps = tj.get("steps", []) if isinstance(tj, dict) else tj
    ss = ep / "screenshots"
    first = _img_np(ss / (steps[0].get("frame") if steps else "step00.png"))
    final = _img_np(ss / "final.png")
    if final is None and steps:
        final = _img_np(ss / steps[-1].get("frame", ""))
    reason = ""
    for s in reversed(steps):
        if s.get("action") == "IMPOSSIBLE":
            reason = s.get("thinking", ""); break

    prompt = REFLECT_PROMPT.format(
        instruction=meta.get("instruction", ""),
        app=meta.get("app", ""),
        reason=reason[:200] or meta.get("final_status", ""),
        summary=_summary(steps)[:2500],
    )
    imgs = [im for im in (first, final) if im is not None]
    try:
        resp, *_ = agent.predict_mm(prompt, imgs)
        v = _parse_json(resp) or {}
    except Exception as e:
        return {"instruction_id": meta.get("instruction_id", ep.name),
                "error": str(e)[:150], "_meta": meta}
    return {
        "instruction_id": meta.get("instruction_id", ep.name),
        "instruction": meta.get("instruction", ""),
        "impossible_class": v.get("impossible_class", "?"),
        "blocked_reason": v.get("blocked_reason", ""),
        "missing_params": v.get("missing_params", []),
        "repaired_instruction": v.get("repaired_instruction", ""),
        "keep_as_sample": v.get("keep_as_sample"),
        "evidence": v.get("evidence", ""),
        "_meta": meta,
    }


def build_repaired_entry(rep: Dict[str, Any]) -> Dict[str, Any]:
    """把 B 类的 repaired_instruction 包成 instruction-file 格式条目(复用原 meta 接地)。"""
    m = rep["_meta"]
    keep = ("app", "task_structure", "target_node", "graph_path", "covers_pages",
            "capability_refs", "runtime_slots", "params")
    entry = {k: m[k] for k in keep if k in m}
    # run_capability_collection's Instruction loader requires a `type` field
    # (= the task structure); meta stores it as `task_structure`.
    entry["type"] = m.get("type") or m.get("task_structure") or "sequential"
    entry["runtime_slots"] = m.get("runtime_slots", [])
    entry["params"] = m.get("params", {})
    entry["capability_refs"] = m.get("capability_refs", [])
    entry["instruction_id"] = str(m.get("instruction_id", "CAP")) + "_rep"
    entry["instruction"] = rep["repaired_instruction"]
    entry["repaired_from"] = m.get("instruction_id", "")
    return entry


def main():
    ap = argparse.ArgumentParser(description="IMPOSSIBLE 反思 + 指令修复")
    ap.add_argument("path")
    ap.add_argument("--model", default="Qwen", choices=["Qwen", "Doubao"])
    ap.add_argument("--include_all", action="store_true",
                    help="不止 impossible, 所有 episode 都反思")
    ap.add_argument("-o", "--out", default=None)
    args = ap.parse_args()

    root = Path(args.path)
    eps = find_episodes(root)
    if not eps:
        print(f"[err] {root} 下无 episode"); sys.exit(1)

    sys.path.insert(0, str(Path.cwd()))
    from gui_rewalk.env.gui_gen_agent import GUIGenAgent
    ver = "qwen3.7-plus" if args.model == "Qwen" else "doubao-seed-1-8-251228"
    agent = GUIGenAgent(model=args.model, model_version=ver, max_tokens=700,
                        temperature=0.0, observation_type="screenshot",
                        max_retry=2, use_ark=(args.model != "Qwen"))

    reports, repaired = [], []
    for ep in eps:
        try:
            meta = _load(ep / "meta.json") if (ep / "meta.json").exists() else {}
        except Exception:
            meta = {}
        if not args.include_all and meta.get("final_status") != "impossible":
            continue
        r = reflect_episode(ep, agent)
        cls = r.get("impossible_class", "?")
        print(f"  [{cls:>16}] {r['instruction_id']}: {r.get('blocked_reason','')[:70]}")
        if cls == "B_underspecified" and r.get("repaired_instruction"):
            repaired.append(build_repaired_entry(r))
            print(f"        repaired -> {r['repaired_instruction'][:70]}")
        r.pop("_meta", None)
        reports.append(r)

    base = root if root.is_dir() else root.parent
    out = Path(args.out) if args.out else base / "reflect_report.json"
    out.write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    rep_path = base / "repaired_instructions.json"
    rep_path.write_text(json.dumps(repaired, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    dist = Counter(r.get("impossible_class") for r in reports)
    print(f"\n[reflect] {len(reports)} impossible 条; 分类: " +
          ", ".join(f"{k}={v}" for k, v in dist.most_common()))
    print(f"[reflect] B类可行指令 {len(repaired)} 条 -> {rep_path}")
    print(f"[reflect] 报告 -> {out}")


if __name__ == "__main__":
    main()
