"""Generate desktop tasks from the frozen function catalog (cold-start & stateful waves)."""
import json
from pathlib import Path

from .consolidate import _IDS, _JsonModel, _is_type_placeholder_list, _valid_ids, _write_json
from .prompts import _STRING, _array, _object

_CATEGORIES = ["single", "additive", "observe_act", "lifecycle"]
_MODES = ("mixed", "osworld", "wave1", "wave2")
_TASK = _object(
    instruction=_STRING,
    category={"type": "string", "enum": _CATEGORIES},
    difficulty={"type": "string", "enum": ["single", "multi"]},
    functions=_IDS,
    target_regions=_IDS,
    expected_params={"type": "object"},
)
_COMMON_RULES = (
    "只使用给定的已知功能、选项与前置条件，不得编造未知能力。"
    "指令与 expected_params 中的枚举值必须逐字使用对应 parameters 列表中的原值；"
    "名称、城市、计时器标题、搜索词等自由输入值一律使用 ASCII 英文（如 Morning Run、Tokyo、Standup、Tea Timer）。"
    "expected_params 沿用功能的参数名，functions 按业务顺序列出功能 ID，target_regions 填实际目标区块 ID。"
    "严禁为凑步数在同一指令内做无业务目的的自我抵消操作（例如刚创建临时条目就立即删除、刚启动计时就立即重置清空）。"
)
_PROMPTS = {
    "mixed": (
        "从给定 functions 生成真实且可在界面核验的用户指令。有足够功能时混合单功能任务（category=single）"
        "与服务共同业务目标的多功能组合（category=additive 正向协同构建，或 category=observe_act 跨区先读后做）。"
        + _COMMON_RULES
    ),
    "osworld": (
        "根据冻结图中的 functions、parameters 和 preconditions 生成 OSWorld 风格的端到端真实用户指令。"
        "每项组合 2 至 4 个服务同一业务场景的操作（导航点击不计入操作数，difficulty 填 multi），"
        "覆盖正向协同构建（additive）或跨区读取信息后再执行/条件分支（observe_act；若提供了环境存量也可含 lifecycle）。"
        + _COMMON_RULES
    ),
    "wave1": (
        "当前为第 1 波（冷启动波次）任务生成：桌面初始无预存业务条目（如有首屏截图请结合当前画面状态）。"
        "根据 preconditions 只选择能从干净的冷启动状态执行的功能。任务开始前必须已有业务对象或运行状态的功能留到第 2 波。"
        "在同一指令内即可完成的输入文字、选中文本或切换模式等局部准备，允许在执行时完成。"
        "生成三类真实可核验指令，创建能满足后续功能前置条件的持久业务数据："
        "1) additive（正向协同构建）：围绕同一业务场景组合多个留下持久可见结果的正向操作；"
        "2) observe_act（跨区先读后做）：先读取界面固有信息（如本地时间或快捷键说明），"
        "再将读取结果作为另一区块正向操作的参数；基于存量对象是否存在的条件分支留给第 2 波。"
        "3) 少量核心 single 正向创建任务，用于在各功能区建立有明确名称/参数的代表性数据。"
        + _COMMON_RULES
    ),
    "wave2": (
        "当前为第 2 波（状态演进波次）任务生成：请结合 env_summary（前序波次已在环境中真实落地的对象与状态）"
        "及当前环境截图（如有），对照各功能的自然语言 preconditions，选择现有对象或状态已满足具体前置条件的功能。"
        "生成基于真实存量对象的 lifecycle 任务（如对已存在的指定闹钟、城市或配置进行编辑、启用/停用、删除、替换）"
        "以及跨区 observe_act / additive 复合任务。必须针对环境已真实存在或本指令内合理新增的对象，绝不凭空假设未出现的旧条目。"
        "若同一指令需要跨区完成业务准备，在 functions 中按执行顺序列出建立条件的功能和目标功能的 ID，"
        "在 target_regions 中按同一顺序列出对应区块 ID。选中文本等局部准备由轨迹采集阶段完成。"
        + _COMMON_RULES
    ),
}


def extract_env_summary(paths: list[Path]) -> list[dict]:
    found: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file() and p.name == "trajectory.json":
            found.append(p)
        elif p.is_dir():
            found.extend(sorted(p.rglob("trajectory.json")))
    ledger = []
    for traj_path in dict.fromkeys(found):
        data = json.loads(traj_path.read_text(encoding="utf-8"))
        if data.get("status") == "done":
            task = data.get("task", {})
            last_think = next((s.get("think") for s in reversed(data.get("steps", [])) if s.get("think")), "")
            ledger.append({
                "task_id": task.get("id", ""),
                "instruction": task.get("instruction", ""),
                "outcome": last_think or data.get("reason", ""),
            })
    return ledger


def _function_index(graph):
    functions = graph["functions"]
    items = functions.items() if isinstance(functions, dict) else ((fn["id"], fn) for fn in functions)
    catalog = {}
    for fid, fn in items:
        entry = {**fn, "id": fid}
        entry.pop("kind", None)
        entry.pop("prerequisite_functions", None)
        entry.setdefault("preconditions", [])
        catalog[fid] = entry
    return catalog


def _check_params(params, functions, *, strict_names=False):
    definitions = [fn.get("parameters", {}) for fn in functions]
    for key, value in params.items():
        domains = [fields[key] for fields in definitions if key in fields]
        if strict_names and not domains:
            raise ValueError(f"{key}: unknown parameter for referenced functions")
        candidates = domains or [domain for fields in definitions for domain in fields.values()]
        enum_domains = [domain for domain in candidates
                        if isinstance(domain, list) and not _is_type_placeholder_list(domain)]
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, dict) and any(isinstance(domain, dict) for domain in candidates):
                continue
            if any(item in domain for domain in enum_domains):
                continue
            if not isinstance(item, (list, dict)) and any(
                isinstance(domain, dict) and (item in domain or item in domain.values()) for domain in candidates
            ):
                continue
            if domains and len(enum_domains) == len(domains):
                raise ValueError(f"{key}: unsupported enum value {item!r}")
            if isinstance(item, (list, dict)):
                raise ValueError(f"{key}: expected a flat parameter value")
            if isinstance(item, str) and not item.isascii():
                raise ValueError(f"{key}: free text must be ASCII")


def generate_tasks(frozen_graph_path: Path, output_path: Path, call_model, *,
                   count: int = 6, mode: str = "mixed",
                   env_screenshots: list[str | Path] = (),
                   env_summary: list[dict] | dict | str | None = None) -> dict:
    if mode not in _MODES:
        raise ValueError(f"Unknown generation mode: {mode}")
    if count < 0:
        raise ValueError("count must be non-negative")
    graph = json.loads(Path(frozen_graph_path).read_text(encoding="utf-8"))
    catalog = _function_index(graph)
    regions = {rid: r["name"] for rid, r in graph["regions"].items()}
    context = {"count": count, "mode": mode, "app": graph.get("app", ""),
               "regions": regions, "functions": list(catalog.values())}
    if env_summary:
        context["env_summary"] = env_summary
    tasks = []
    if count:
        if not catalog:
            raise ValueError("Cannot ground a task in an empty function catalog")
        schema = _object(tasks={**_array(_TASK), "minItems": count, "maxItems": count})

        def validate(reply):
            if len(reply["tasks"]) != count:
                raise ValueError(f"Expected {count} tasks")
            for item in reply["tasks"]:
                if not isinstance(item.get("instruction"), str) or not item["instruction"].strip():
                    raise ValueError("Expected a non-empty instruction")
                if item.get("category", "single") not in _CATEGORIES:
                    raise ValueError(f"Invalid task category: {item.get('category')!r}")
                if not isinstance(item.get("expected_params"), dict):
                    raise ValueError("expected_params must be an object")
                if not all(isinstance(item.get(k), list) for k in ("functions", "target_regions")):
                    raise ValueError("functions and target_regions must be arrays")
                operations = item["functions"]
                refs = _valid_ids(operations, catalog)
                if not refs:
                    raise ValueError(f"No known functions for task: {item['instruction']}")
                if mode == "osworld" and (not 2 <= len(operations) <= 4 or any(fid not in refs for fid in operations)):
                    raise ValueError("Expected 2 to 4 operations referencing known functions")
                _check_params(item["expected_params"], [catalog[fid] for fid in refs], strict_names=mode == "osworld")
            return reply["tasks"]

        shots = [str(p) for p in env_screenshots]
        items = _JsonModel(call_model).ask("generate", _PROMPTS[mode], context, schema,
                                           screenshots=shots, validate=validate)
        for item in items:
            refs = item["functions"] if mode == "osworld" else _valid_ids(item["functions"], catalog)
            category = item.get("category") or ("single" if len(refs) == 1 else "additive")
            tasks.append({
                "id": f"g{len(tasks) + 1:04d}",
                "instruction": item["instruction"],
                "category": category,
                "difficulty": "single" if len(refs) == 1 and category == "single" else "multi",
                "functions": refs,
                "target_regions": _valid_ids(item["target_regions"], regions),
                "expected_params": item["expected_params"],
            })
    result = {"app": context["app"], "mode": mode, "tasks": tasks}
    _write_json(output_path, result)
    return result
