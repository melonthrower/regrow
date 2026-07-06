"""Verify the signature identity decider on ALREADY-TRAVERSED nodes (2026-07-06
用户: 在上次遍历的节点上试, 能否区分各节点). Pure — no VM, no VLM.

Loads every node's elements.json, builds each node's discriminating signature
(button + content-text names, group-folded, shared sidebar chrome removed), then:
  - pairwise signature_verdict over all DISTINCT nodes -> should be 'different'
    (never 'same' = a false merge); 'ambiguous' = would fall to the VLM.
  - same page across two runs (Network home) -> should be 'same'.

Usage:  python tools/verify_signature_identity.py [run_dir]
"""
import glob
import json
import os
import sys

sys.path.insert(0, ".")

from gui_rewalk.src.core.visual_traversal.visual_state import (  # noqa: E402
    signature_verdict, normalize_button_names)

RUN = sys.argv[1] if len(sys.argv) > 1 else "result_foldcheck7/20260706/setting"


def node_signature(elements):
    """Replicate signature_names for elements.json dicts: group-fold + skeleton."""
    out, seen = [], set()
    for e in elements:
        g = (e.get("group") or "").strip().lower()
        if g:
            if g not in seen:
                seen.add(g); out.append("grp:" + g)
        else:
            n = (e.get("name") or "").strip()
            if n:
                out.append(n)
    return normalize_button_names(out)


def load_nodes(run):
    nodes = {}
    for p in glob.glob(os.path.join(run, "node_artifacts", "*", "elements.json")):
        nid = os.path.basename(os.path.dirname(p))[:8]
        nodes[nid] = json.load(open(p, encoding="utf-8"))
    return nodes


def common_set(sigs, min_frac=0.5, min_nodes=4):
    if len(sigs) < min_nodes:
        return set()
    from collections import Counter
    c = Counter()
    for s in sigs.values():
        for name in s:
            c[name] += 1
    thr = max(2, int(min_frac * len(sigs)))
    return {n for n, k in c.items() if k >= thr}


nodes = load_nodes(RUN)
if not nodes:
    print("no nodes under", RUN); sys.exit(1)
sigs = {nid: node_signature(els) for nid, els in nodes.items()}
common = common_set(sigs)
disc = {nid: (s - common) for nid, s in sigs.items()}

print(f"run: {RUN}  nodes: {len(nodes)}  shared-chrome terms removed: {len(common)}")
print("每节点判别签名(去 chrome 后):")
for nid, d in disc.items():
    print(f"  {nid}  ({len(d)}): {sorted(list(d))[:6]}")

print("\n=== 两两判定(不同节点应为 different, 绝不能 same)===")
ids = list(disc)
false_merge = 0
counts = {"same": 0, "different": 0, "ambiguous": 0}
for i in range(len(ids)):
    for j in range(i + 1, len(ids)):
        v = signature_verdict(disc[ids[i]], disc[ids[j]])
        counts[v] += 1
        mark = "  <== 假合并!" if v == "same" else ""
        if v == "same":
            false_merge += 1
        if v != "different":  # only print the interesting (non-obvious) pairs
            print(f"  {ids[i]} vs {ids[j]}: {v}{mark}")
tot = sum(counts.values())
print(f"\n汇总: different(秒判不同)={counts['different']}/{tot}  "
      f"ambiguous(需VLM)={counts['ambiguous']}/{tot}  "
      f"same(假合并)={counts['same']}/{tot}")
print(f"VLM 调用省掉: {counts['same']+counts['different']}/{tot} 对无需 VLM")

# cross-run same-page: Network home in another run -> should be 'same'
HOME = "8003070f"
other = "result_foldcheck10/20260706/setting"
op = glob.glob(os.path.join(other, "node_artifacts", HOME + "*", "elements.json"))
if HOME in nodes and op:
    s2 = node_signature(json.load(open(op[0], encoding="utf-8")))
    # remove this-run common from both (approx: use RUN's common)
    v = signature_verdict(disc[HOME], s2 - common)
    print(f"\n[跨轮同页] Network home ({RUN}) vs ({other}): {v} "
          f"{'✓ 正确合并' if v == 'same' else '(注意)'}")

print("=" * 55)
print("假合并 =", false_merge, "(必须为 0)")
sys.exit(1 if false_merge else 0)
