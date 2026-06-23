"""D27 单元测试（无需 VM / 模拟器 / VLM）。

只验证两块纯逻辑：
  1. C组 runtime 回填：把 resolved_value 同时填进 params 和 instruction 文本，
     并在残留 <runtime> 时触发护栏(runtime_unresolved + final_status 降级)。
  2. _parse_json_object：fence 容错的 JSON 抽取。

运行: PYTHONUTF8=1 python tools/test_d27_logic.py
"""
import sys, os
sys.path.insert(0, ".")
sys.path.insert(0, "OSWorld")
sys.path.insert(0, "gui_rewalk")


def _runtime_backfill(meta, out_steps):
    """复刻 collection_writer.write_episode 里的 D27 回填逻辑（隔离测试）。"""
    resolved = {}
    for s in out_steps:
        rv = s.get("resolved_value")
        slot = s.get("exploration_hint", "")
        if rv and slot:
            resolved[slot] = rv
    params = dict(meta.get("params", {}) or {})
    if resolved:
        meta["resolved_params"] = resolved
        for slot, val in resolved.items():
            if params.get(slot) in ("<runtime>", "", None):
                params[slot] = val
        meta["params"] = params
    instr_text = meta.get("instruction", "") or ""
    if "<runtime>" in instr_text:
        for slot in (meta.get("runtime_slots") or []):
            if "<runtime>" not in instr_text:
                break
            val = resolved.get(slot)
            if not val and params.get(slot) not in ("<runtime>", "", None):
                val = params.get(slot)
            if val:
                instr_text = instr_text.replace("<runtime>", str(val), 1)
        if "<runtime>" in instr_text and resolved:
            instr_text = instr_text.replace(
                "<runtime>", str(next(iter(resolved.values()))))
        meta["instruction"] = instr_text
    leftover = ("<runtime>" in (meta.get("instruction", "") or "")
                or any(v == "<runtime>"
                       for v in (meta.get("params", {}) or {}).values()))
    if leftover:
        meta["runtime_unresolved"] = True
        if meta.get("final_status") == "complete":
            meta["final_status"] = "impossible"
    return meta


def test_runtime_resolved():
    meta = {
        "instruction": "帮我把屏幕缩放设置成<runtime>",
        "params": {"屏幕缩放状态": "<runtime>"},
        "runtime_slots": ["屏幕缩放状态"],
        "final_status": "complete",
    }
    steps = [{"resolved_value": "200%", "exploration_hint": "屏幕缩放状态"}]
    out = _runtime_backfill(meta, steps)
    assert out["params"]["屏幕缩放状态"] == "200%", out["params"]
    assert out["instruction"] == "帮我把屏幕缩放设置成200%", out["instruction"]
    assert "<runtime>" not in out["instruction"]
    assert not out.get("runtime_unresolved")
    assert out["final_status"] == "complete"
    print("PASS test_runtime_resolved ->", out["instruction"])


def test_runtime_unresolved_guard():
    meta = {
        "instruction": "把壁纸换成<runtime>",
        "params": {"壁纸": "<runtime>"},
        "runtime_slots": ["壁纸"],
        "final_status": "complete",
    }
    out = _runtime_backfill(meta, [])  # 没采到 resolved_value
    assert out.get("runtime_unresolved") is True
    assert out["final_status"] == "impossible"  # 无 incomplete 状态(用户规则)
    assert "<runtime>" in out["instruction"]
    print("PASS test_runtime_unresolved_guard -> downgraded to impossible")


def test_multi_slot_order():
    meta = {
        "instruction": "把主题设为<runtime>，再把缩放设为<runtime>",
        "params": {"主题": "<runtime>", "缩放": "<runtime>"},
        "runtime_slots": ["主题", "缩放"],
        "final_status": "complete",
    }
    steps = [
        {"resolved_value": "Dark", "exploration_hint": "主题"},
        {"resolved_value": "150%", "exploration_hint": "缩放"},
    ]
    out = _runtime_backfill(meta, steps)
    assert out["instruction"] == "把主题设为Dark，再把缩放设为150%", out["instruction"]
    assert "<runtime>" not in out["instruction"]
    print("PASS test_multi_slot_order ->", out["instruction"])


def test_parse_a11y_malformed_coords():
    """D28: coordinate-primary models botch the coord pair; parser must recover."""
    from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor as SE
    f = SE._parse_a11y_response
    r = f('{"thought":"off","action":"CLICK","x": 711, 151}')   # y key dropped
    assert r["action"] == "CLICK" and r["x"] == 711 and r["y"] == 151, r
    r = f('{"thought":"on","action":"CLICK","x": 711, 342]}')   # stray bracket
    assert r["x"] == 711 and r["y"] == 342, r
    r = f('{"thought":"t","action":"TYPE","text":"6"}')          # clean still ok
    assert r["action"] == "TYPE" and r["text"] == "6", r
    r = f('{"thought":"s","action":"SCROLL","x":500,"y":600,"direction":"down","amount":3}')
    assert r["direction"] == "down" and r["amount"] == 3, r
    assert f("no json here") is None
    print("PASS test_parse_a11y_malformed_coords")


def test_parse_json_object():
    from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
    f = ScenarioExecutor._parse_json_object
    assert f('{"status": "complete", "reason": "toggle on"}')["status"] == "complete"
    assert f('```json\n{"status":"incomplete"}\n```')["status"] == "incomplete"
    assert f('here you go: {"status": "impossible"} done')["status"] == "impossible"
    assert f("not json at all") is None
    assert f("") is None
    print("PASS test_parse_json_object")


if __name__ == "__main__":
    test_runtime_resolved()
    test_runtime_unresolved_guard()
    test_multi_slot_order()
    test_parse_a11y_malformed_coords()
    test_parse_json_object()
    print("\nALL D27 LOGIC TESTS PASSED")
