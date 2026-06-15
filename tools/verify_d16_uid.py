#!/usr/bin/env python3
"""Verify D16 changes:
A) DESKTOP ZERO-IMPACT: for desktop archives (no resource-id), the new
   compute_global_uid must produce IDENTICAL uids to the legacy formula,
   because container_chain is always empty there.
B) MOBILE SCROLL CONVERGENCE: the 8-element and 21-element main-page roots
   must now hash their shared rows to the SAME uid (no more drift).
Read-only against archives.
"""
import sys
sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import hashlib
from pathlib import Path
from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app
from gui_rewalk.src.core.graph.exploration_memory import (
    compute_global_uid, _compute_coarse_zone, _compute_quadrant, _size_bucket,
)


def legacy_uid(app, role, name, text, x, y, w, h, wr):
    """Reconstruct the PRE-D16 formula (zone/quadrant only, no chain)."""
    cx, cy = x + w // 2, y + h // 2
    identity = name if name else text
    if identity:
        raw = f"{app}|{role}|{identity}|z{_compute_coarse_zone(cx, cy, wr)}"
    else:
        raw = f"{app}|{role}|{_compute_quadrant(cx, cy, wr)}|{_size_bucket(w)}x{_size_bucket(h)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def desktop_zero_impact(arch, app):
    import glob, os
    xmls = glob.glob(f"{arch}/gen_data/*/0/nodes/*/a11y.xml")
    changed = same = 0
    for xp in xmls[:15]:
        xml = Path(xp).read_text(encoding="utf-8", errors="replace")
        for e in filter_nodes_for_app(xml, app):
            new = compute_global_uid(app, e.role, e.name, e.text, e.screen_x,
                                     e.screen_y, e.width, e.height, None,
                                     getattr(e, "container_chain", ""))
            old = legacy_uid(app, e.role, e.name, e.text, e.screen_x,
                             e.screen_y, e.width, e.height, None)
            if new == old:
                same += 1
            else:
                changed += 1
    print(f"  {arch.split('/')[-1] if '/' in arch else arch}: same={same} changed={changed}  "
          f"chain_nonempty={'yes' if any(getattr(e,'container_chain','') for xp in xmls[:1] for e in filter_nodes_for_app(Path(xp).read_text(encoding='utf-8',errors='replace'), app)) else 'no'}")
    return changed


def mobile_convergence():
    base = Path("result_android_overnight_20260615/gen_data/Qwen/0/nodes")
    def uids(sid):
        xml = (base / sid / "a11y.xml").read_text(encoding="utf-8", errors="replace")
        out = {}
        for e in filter_nodes_for_app(xml, "android_settings"):
            nm = (e.name or e.text or "").strip()
            out[nm] = compute_global_uid("android_settings", e.role, e.name,
                e.text, e.screen_x, e.screen_y, e.width, e.height, None,
                getattr(e, "container_chain", ""))
        return out
    a = uids("4ea30233325a74c0")
    b = uids("a8a82dd728a11cc6")
    shared = [n for n in a if n in b and n]
    drift = sum(1 for n in shared if a[n] != b[n])
    print(f"  shared rows: {len(shared)}, drifted uids: {drift}")
    for n in shared:
        tag = "OK " if a[n] == b[n] else "DRIFT"
        print(f"    [{tag}] {n[:22]:22s} {a[n]} | {b[n]}")
    return drift


def main():
    print("=== A) DESKTOP ZERO-IMPACT (new uid must == legacy uid) ===")
    c1 = desktop_zero_impact("result_setting_qwen_0603_noopfix", "setting")
    c2 = desktop_zero_impact("result_vscode_0611_fix", "code")
    print(f"  desktop uids changed: {c1 + c2} (MUST be 0)")
    print("\n=== B) MOBILE SCROLL CONVERGENCE (drift must be 0) ===")
    d = mobile_convergence()
    print(f"\nRESULT: desktop_zero_impact={'PASS' if c1+c2==0 else 'FAIL'}, "
          f"mobile_convergence={'PASS' if d==0 else 'FAIL'}")


if __name__ == "__main__":
    main()
