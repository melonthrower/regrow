"""Generate desktop tasks from the frozen function catalog (cold-start & stateful waves)."""
import json
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from jsonschema import Draft7Validator

from .seed_env import normalize_typography, validate_guest_rel_path, validate_local_site_urls
from .consolidate import _IDS, _JsonModel, _is_type_placeholder_list, _valid_ids, _write_json, validate_frozen_graph
from .prompts import _STRING, _array, _object

_STRUCTURES = ["single", "sequential", "conjunctive", "conditional", "hierarchical", "query"]
_MODES = ("mixed", "osworld", "wave1", "wave2")
_LANGS = ("en", "zh", "mixed")
_LANG_RULES = {
    "en": "指令统一使用自然英文编写（界面专有名词与参数枚举保持原值）。",
    "zh": "指令统一使用自然中文编写（自由输入的实体名、搜索词及英文参数枚举保持原值）。",
    "mixed": "批次内自然混合英文指令与中文指令，单条指令内部语言保持统一（自由输入的实体名与参数枚举保持原值）。",
}
_PLAN_SCENARIO = _object(
    structure={"type": "string", "enum": _STRUCTURES},
    theme=_STRING, handoff=_STRING, candidate_functions=_IDS,
)
_PLAN_SCHEMA = _object(scenarios=_array(_PLAN_SCENARIO), selected_functions=_IDS)
_CROSS_RULES = (
    "每条任务必须使用至少两个不同应用的功能，通过以下任一方式实现一个业务目标："
    "信息传递（从 A 读取具体事实并用于 B，指令说明取值来源和用途，不泄露事实的具体值）；"
    "文件交接（在 A 创建、编辑、保存或导出产物，再在 B 打开、整理、验证或引用该产物）；"
    "跨应用条件判断（查看 A 的状态或内容，据此在 B 执行有实质差异的 then 或 else 操作）；"
    "跨应用汇总查询（结合或比较 A 和 B 的信息以回答问题）。"
    "涉及移动应用或应用内条目（如笔记、任务、日程、邮件、闹钟、消息）时，明确写出每个相关应用在 app_names 中的真实英文显示名称，并用名称或其他可见属性指明条目。"
    "涉及桌面文件时，必须给出文件名、扩展名以及所在目录路径（如 Documents/HarborClinic/Q3_audit_notes.md，勿省略子目录）。"
    "整批覆盖不同任务结构、耦合方式和业务对象，避免反复套用同一功能组合。禁止没有数据依赖的伪顺序任务和拼接无关操作。"
    "成题时将 expected_params 按带应用前缀的 function_id 分组，参数键使用对应功能的 parameters 中的键。"
    "跨应用读后写任务可在 expected_params 中记录从 env_summary 推导的目标值供验收，指令中不得泄露该值。"
)
_CONTRACT = _object(
    source_regions={**_IDS, "uniqueItems": True},
    executed_functions=_IDS,
    expected_observations=_array(_object(function_id=_STRING, name=_STRING, expected_value=_STRING)),
    file_checks=_array(_object(path=_STRING, expect={"type": "string", "enum": ["created", "modified", "unchanged"]},
                               must_contain=_IDS, must_not_contain=_IDS)),
)
_TASK = _object(
    instruction=_STRING,
    structure={"type": "string", "enum": _STRUCTURES},
    coupling_reason={**_STRING, "minLength": 1},
    expected_branch={"type": "string", "enum": ["", "then", "else"]},
    expected_answer=_STRING,
    difficulty={"type": "string", "enum": ["single", "multi"]},
    functions=_IDS,
    target_regions=_IDS,
    expected_params={"type": "object"},
    verification_contract=_CONTRACT,
)
_STRUCTURE_RULES = (
    "优先围绕应用的核心业务对象（如任务、日程、闹钟、文件、文档、条目等）出题，避免堆砌外围偏好设置开关；单功能或单分支聚焦 2 至 3 个核心业务参数，避免在同一条指令中叠加过多琐碎属性与子任务，保证任务可在十余步内稳健完成。"
    "structure 按业务关系选择。single 引用 1 个功能（鼓励单核心功能组合多个具体参数）。组合结构包括："
    "sequential（因果递进链，前一步的产物或观察结果是后一步的输入或条件），"
    "conjunctive（同目标或同对象的多个操作均须完成，共同满足业务目标），"
    "conditional（根据界面可观察条件执行有实质差异的 if/else 分支），"
    "hierarchical（多层嵌套条件决策或分层回退，例如外层判断是否存在、内层再依状态分流或二级回退，绝非文档标题/表格层级或单纯创建父子条目）。"
    "query 是信息查询、筛选或统计问答，使用已知的查看、搜索或筛选功能；只询问持久可复核的对象、关系或状态，不要询问随时间实时跳动的数值（如倒计时剩余秒数、当前时间或秒表读数）。"
    "禁止拼接业务无关的操作。禁止自我抵消或自建自改，例如刚新建 X 就立刻改名 X。"
    "避免生成在离线沙盒环境中无法闭环的任务（如通过系统分享面板分享给外部应用、向外部邮箱实际发送邮件、连接无真实信号的 Wi-Fi、或需要系统管理员密码/策略解锁的设置）。"
    "禁止伪条件和幂等分支（包括开着不动/关着打开、未完成就完成/已完成就不动等任一分支“保持不变/什么也不做”的伪条件），也禁止对称取反和真值表绕口令（如是 A 就改 B、是 B 就改 A，或把两个开关列四种组合）。"
    "条件分支必须模拟真实用户的不确定性，判断依据必须是仅凭指令原文无法确定、必须查看当前界面才能得知的客观事实（不得用未说明的用户偏好，也不得在指令里先写死属性再自行判断），"
    "只采用自然场景：查对象是否存在（存在则操作、不存在则新建），或观察客观状态 A 后决定关联项 B 的配置或后续处理（不无故将 A 自身来回取反）。"
    "then 与 else 两支都必须执行不同的实质业务操作或得到不同目标结果，表达简洁自然，分支条件和目标终态都必须可在界面上核验。"
)
_COMMON_RULES = (
    "只使用给定的已知功能、选项与 preconditions，根据已提供的 env_summary 和截图判断当前环境。"
    "仅使用 env_summary（含 base_fixtures）实际列出的应用数据。\n"
    "例如 device_state、calendar_events、文件 mtime 和 .zip 成员、git_repos 或离线 local_sites（http://127.0.0.1:<port>）；按业务需要利用这些事实设计时间或状态分支和跨应用任务。\n"
    "指令风格要求：站在真实用户视角，用一两句简洁自然的口语说明想达成的业务结果与关键约束，不要写成“先点…再切到…然后…”的操作手册，也不要提及按钮/菜单/下拉框等界面控件词；每条指令都必须对应屏幕可客观核验的终态，避免主观开放式要求。"
    + _STRUCTURE_RULES +
    "coupling_reason 用一句话说明原子操作为何需要组合或如何分支，single 可写简短的业务目标说明。"
    'conditional 和 hierarchical 在 expected_branch 按当前环境填 "then" 或 "else"（嵌套时标注外层分支），'
    '其余结构填 ""。expected_branch 仅供生成校验和任务元数据使用，指令只用自然口语说明条件与分支目标（如 "Update Review roadmap to high priority if it already exists; otherwise create it."）。'
    'query 在 expected_answer 中填写基于 env_summary 的预期答案，其余结构填 ""。预期答案仅供验收和任务元数据使用，不写入指令。'
    "difficulty 在 single 或只引用 1 个功能的 query 时填 single，其余填 multi。"
    "每条指令都会交给只看指令和屏幕的 GUI 执行器完成并验收：所有需要输入的值必须简短具体（标题、标签、文件名、替换词、备注等限于简短词组或单句，不超过 60 个字符；对已有文档通过局部查找替换、批注、格式或导出完成修改，严禁要求整段或全文改写长文本），且所有必需事实与选项必须能从指令原文或界面/前序状态中确定；"
    "若目标文件夹、文件或条目在 env_summary 中尚不存在需新建，指令须明确写出新建及具体名称，严禁写成从已有目录或条目中选择；不得在 expected_params 中填写任务未要求的额外内容。"
    "expected_params 必须以“具体字段名: 目标值”记录指令要求的关键输入值与选项（如具体标题、名称、日期、优先级）；不要填入指令未要求的交互方式或控件模式（如输入方式、表盘/键盘），也不要照抄功能 parameters 中的“可填写字段”“已观察示例”等元描述列表。"
    "指令与 expected_params 中的有限枚举值必须逐字使用对应 parameters 列表中的原值，且注意参数之间的业务相容性（如不重复时勿同时指定重复星期或结束方式）。"
    "名称、城市、计时器标题、搜索词等自由输入值一律使用 ASCII 英文（如 Morning Run、Tokyo、Standup、Tea Timer）。"
    "verification_contract 是私有验收依据。公开指令与 functions、target_regions 覆盖所有候选分支，勿泄露实际分支、计算结果或答案。"
    "executed_functions 仅列实际分支必需的状态变更或产出操作；纯查询填 []。可选的查找、导航、开书签等路径不要求提交，用 source_regions 和 expected_observations 核验所读事实。"
    "expected_observations 列出每项必需事实的 function_id（只读来源可填对应公开功能，或留空）、name 和 expected_value。数字、日期、时间、标识符、枚举及指令明确引用的字符串须精确。未指定原句的标题、主题、说明、批注、答案仅列必需事实，不虚构固定措辞或 Re: 前缀。"
    "用 answer 表示查询答案。根据功能的参数区域、执行结果区域和提交证据设计可见终态。涉及磁盘文件终态时在 file_checks 写明"
    "相对于访客存储根的安全路径及预期 created/modified/unchanged；没有磁盘目标时留空。"
    "若 file_checks 要求 created/modified 且编辑功能未自带落盘，将该应用的保存或导出功能列入公开 functions 和实际分支 executed_functions。"
    "纯保存功能已由 file_checks 覆盖落盘校验时，勿再为该保存功能重复添加无画面变化的 expected_observations。"
    "must_contain 仅填写指令要求目标文件逐字包含的文本（默认填 []；凡存在等价写法如阿拉伯数字与英文数词、12/24 小时制或自由措辞的内容，以及仅用于定位来源的文件名或事件名，一律填 [] 并由验收结合提取文本综合核对）。"
    "functions 按业务顺序列出功能 ID，target_regions 填实际目标区块 ID。"
    '多个原子操作存在同名参数时，expected_params 可按 function_id 分组，例如 {"f0008": {"状态": "开启"}, "f0009": {"状态": "关闭"}}。'
)
_PROMPTS = {
    "mixed": (
        "从给定 functions 生成真实且可在界面核验的用户指令。有足够功能时混合单功能任务和服务共同业务目标的组合任务。"
        + _COMMON_RULES
    ),
    "osworld": (
        "根据冻结图中的 functions、parameters 和 preconditions 生成端到端复合任务。"
        "组合服务于同一业务场景的操作，导航点击不计入操作数。"
        + _COMMON_RULES
    ),
    "wave1": (
        "当前为第 1 波（环境播种波次）：若提供 env_summary，利用容器中已准备的状态和文件直接完成跨应用交接，或结合 preconditions == [] 的功能创建新主题的实体。"
        "若未提供 env_summary，按干净的初始环境生成任务。如有首屏截图，结合当前画面判断可用状态。"
        "优先选择能创建持久业务实体（如新建日程、任务、闹钟、文档、分类等）或关键基础配置且满足 preconditions == [] 的功能，不要对空列表单独执行只读搜索、排序或筛选。"
        "为同类对象取不同名称、保留不同状态或属性，使后续第 2 波编辑、查询、条件分支任务拥有丰富可区分的真实存量。"
        "首步的 preconditions 必须为空或由初始环境满足。后续操作所需条件可由初始环境满足，也可由本指令前序操作建立。"
        "输入文字、选中文本或切换模式等局部准备可在执行任务时完成。"
        "可混合深度核心业务 single（单功能多参数精配）与自然目标导向的 sequential、conjunctive。"
        "避免生成在冷启动空环境中查找不存在条目、必走 else 的分支。"
        + _COMMON_RULES
    ),
    "wave2": (
        "当前为第 2 波（状态演进波次）任务生成：请结合 env_summary（环境中已准备或由前序波次建立的对象与状态）"
        "及当前环境截图（如有），对照各功能的自然语言 preconditions，选择现有对象或状态已满足具体前置条件的功能。"
        "若 env_summary 包含 base_fixtures 和 session_entities，优先用 session_entities 中的新建实体设计跨应用传递、条件分支和查询，避免反复只使用旧的基础数据。"
        "不要重复设置已经处于目标值的选项，不要把任务退化成单开关反转，不同任务之间尽量覆盖不同的功能区与对象。"
        "根据可用功能与真实存量，合理混合深度编辑、整理或多步工作流（single / sequential / conjunctive）、"
        "自然条件分支（conditional / hierarchical）以及可通过查看、搜索或筛选回答的 query。"
        "只在 env_summary 足以推导答案时生成 query，并将预期答案填入 expected_answer。"
        "then 使用真实存在且命中条件的对象或属性，else 在对象不存在或属性不匹配时执行备选操作或新建，"
        '根据实际环境在 expected_branch 如实填 "then" 或 "else"。'
        "跨区建立业务前置条件时，在 functions 和 target_regions 中按执行顺序列出相应的功能和区块。"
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
        if data.get("status") == "done" and (data.get("verification") or {}).get("verified") is not False:
            task = data.get("task", {})
            reason = (data.get("reason") or "").strip()
            last_think = next((s.get("think") for s in reversed(data.get("steps", [])) if s.get("think")), "")
            entry = {
                "task_id": task.get("id", ""),
                "instruction": task.get("instruction", ""),
                "outcome": reason or last_think,
                "functions": task.get("functions", []),
                "expected_params": task.get("expected_params", {}),
            }
            answer = data.get("answer")
            if isinstance(answer, str) and answer.strip():
                entry["answer"] = answer.strip()
            ledger.append(entry)
    return ledger


def _function_index(graph):
    functions = graph.get("functions", {})
    items = functions.items() if isinstance(functions, dict) else ((fn["id"], fn) for fn in functions)
    catalog = {}
    for fid, fn in items:
        entry = {**fn, "id": fid}
        entry.pop("kind", None)
        entry.pop("prerequisite_functions", None)
        entry.setdefault("preconditions", [])
        catalog[fid] = entry
    return catalog


def describe_function_outcome(graph: dict, fid: str) -> dict:
    functions = graph["functions"]
    fn = functions[fid] if isinstance(functions, dict) else _function_index(graph)[fid]
    controls, regions = graph.get("controls", {}), graph.get("regions", {})
    param_controls = fn.get("param_controls", {})
    param_regions = {name: controls[cid]["region_id"] for name, cid in param_controls.items()
                     if cid in controls and controls[cid].get("region_id") in regions}
    control_ids = [cid for cid in fn.get("controls", []) if cid in controls]
    execution = [cid for cid in control_ids if cid not in param_controls.values()] or control_ids
    destinations, details = [], {}
    evidence = [fn["summary"]] if fn.get("summary") else []
    for cid in execution:
        control = controls[cid]
        region = regions.get(control.get("region_id"), {})
        edges = [edge for edge in region.get("transitions", [])
                 if edge.get("from_control") == cid and edge.get("to_region") in regions
                 and edge.get("verified", True) is not False]
        destinations.extend(edge["to_region"] for edge in edges)
        details[cid] = {**{key: control.get(key) for key in ("name", "usage", "region_id")}, "transitions": edges}
        if control.get("usage"):
            evidence.append(control["usage"])
    if not destinations and fn.get("entry_region") in regions:
        destinations.append(fn["entry_region"])
    ids = {*destinations, *param_regions.values(), *fn.get("involved_regions", [])}
    descriptions = {rid: {k: regions[rid][k] for k in ("name", "role", "landmarks") if k in regions[rid]}
                    for rid in sorted(ids) if rid in regions}
    return {**fn, "id": fid, "function_id": fid, "preconditions": fn.get("preconditions", []),
            "param_regions": param_regions, "exec_controls": execution,
            "outcome_regions": list(dict.fromkeys(destinations)), "commit_evidence": evidence,
            "region_descriptions": descriptions, "execution_details": details}


def _validate_contract(contract, task, graph, public, functions):
    error = next(Draft7Validator(_CONTRACT).iter_errors(contract), None)
    if error:
        raise ValueError(f"verification_contract{error.json_path[1:]}: {error.message}")
    executed = contract["executed_functions"]
    if public and not (executed or contract["expected_observations"] or task.get("expected_answer")):
        raise ValueError("Expected an executed function, observation or answer for graph-grounded tasks")
    if any(("functions" in task and fid not in public) or (graph is not None and fid not in functions)
           for fid in executed):
        raise ValueError("executed_functions must reference known public functions")
    if graph is not None and any(rid not in graph.get("regions", {}) for rid in contract["source_regions"]):
        raise ValueError("Unknown source_regions in verification_contract")
    owners = set(public) | set(executed)
    observation_owners = {""} | (owners.intersection(functions) if graph is not None else owners)
    seen = set()
    for item in contract["expected_observations"]:
        name = item["name"].strip()
        key = (item["function_id"], name, item["expected_value"].strip())
        if key in seen or item["function_id"] not in observation_owners or not name or not item["expected_value"].strip():
            raise ValueError("Expected unique, nonblank observations with known public function IDs")
        if name == "answer" and task.get("expected_answer") and item["expected_value"] != task["expected_answer"]:
            raise ValueError("answer observation contradicts expected_answer")
        seen.add(key)
    if task.get("expected_params") and not seen and not task.get("expected_answer"):
        raise ValueError("Expected observations for concrete task values")
    for check in contract["file_checks"]:
        validate_guest_rel_path(check["path"])


def _legacy_contract(task, public, functions):
    observations = []

    def observe(fid, name, value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        observations.append({"function_id": fid, "name": name, "expected_value": text})

    for name, value in task.get("expected_params", {}).items():
        if name in public and isinstance(value, dict):
            for param, target in value.items():
                observe(name, param, target)
        else:
            owners = [fid for fid in public if name in functions.get(fid, {}).get("parameters", {})]
            observe((owners or public or [""])[-1], name, value)
    if task.get("expected_answer"):
        observe((public or [""])[-1], "answer", task["expected_answer"])
    return {"source_regions": [], "executed_functions": [] if task.get("structure") == "query" else public,
            "expected_observations": observations, "file_checks": []}


def normalize_verification_contract(task: dict, graph: dict | None = None) -> dict:
    public = list(dict.fromkeys(task.get("functions", [])))
    functions = _function_index(graph or {})
    if "verification_contract" in task:
        raw = task["verification_contract"]
        if not isinstance(raw, dict):
            raise ValueError("verification_contract must be an object")
        contract = {"file_checks": [], **raw}
        contract.pop("active_branch", None)
    else:
        contract = _legacy_contract(task, public, functions)
    _validate_contract(contract, task, graph, public, functions)
    return contract


def _local_site_groups(summary):
    if isinstance(summary, list):
        for value in summary:
            yield from _local_site_groups(value)
    elif isinstance(summary, dict):
        if summary.get("type") == "local_site":
            yield [summary]
        for key, value in summary.items():
            if key == "local_sites" and isinstance(value, list) and all(
                isinstance(site, dict) and "pages" in site and ("port" in site or "url" in site) for site in value
            ):
                yield value
            else:
                yield from _local_site_groups(value)


def _matches_dict_domain(item, domain):
    if isinstance(item, (list, dict)) or not isinstance(domain, dict):
        return False
    if item in domain or item in domain.values():
        return True
    return any(
        item in value and not _is_type_placeholder_list(value)
        if isinstance(value, list) else _matches_dict_domain(item, value)
        for value in domain.values()
    )


def _clean_value(value, domains=()):
    if isinstance(value, dict):
        return {key: _clean_value(child, domains) for key, child in value.items()}
    if isinstance(value, list):
        return [_clean_value(child, domains) for child in value]
    if not isinstance(value, str):
        return value
    if any((isinstance(domain, list) and value in domain and not _is_type_placeholder_list(domain))
           or _matches_dict_domain(value, domain) for domain in domains):
        return value
    return normalize_typography(value)


def _normalize_task_text(item, params, functions):
    normalized = {**item, "expected_params": params}
    for key in ("instruction", "coupling_reason", "expected_answer"):
        if key in item:
            normalized[key] = _clean_value(item[key])
    raw = item.get("verification_contract")
    if not isinstance(raw, dict):
        return normalized
    by_id = {fn["id"]: fn.get("parameters", {}) for fn in functions}
    all_domains = [d for fields in by_id.values() for d in fields.values()]
    contract = dict(raw)
    if "file_checks" in raw:
        contract["file_checks"] = _clean_value(raw["file_checks"])
    if isinstance(raw.get("expected_observations"), list):
        contract["expected_observations"] = [
            {**obs, "expected_value": _clean_value(
                obs["expected_value"],
                [by_id[obs["function_id"]][obs["name"]]]
                if obs.get("function_id") in by_id and obs.get("name") in by_id[obs["function_id"]]
                else (all_domains if not obs.get("function_id") else ()),
            )} if isinstance(obs, dict) and isinstance(obs.get("expected_value"), str) else obs
            for obs in raw["expected_observations"]
        ]
    normalized["verification_contract"] = contract
    return normalized


def _check_params(params, functions, *, strict_names=False):
    by_id = {fn["id"]: fn for fn in functions if "id" in fn}
    if params and all(
        fid in by_id and (isinstance(value, dict) or
                          isinstance(value, list) and value and all(isinstance(entry, dict) for entry in value))
        for fid, value in params.items()
    ):
        checked = {}
        for fid, value in params.items():
            definitions = [by_id[fid].get("parameters", {})]
            if isinstance(value, list):
                checked[fid] = [_check_param_values(entry, definitions, strict_names=strict_names)
                                for entry in value]
            else:
                checked[fid] = _check_param_values(value, definitions, strict_names=strict_names)
        return checked
    return _check_param_values(params, [fn.get("parameters", {}) for fn in functions],
                               strict_names=strict_names)


def _check_param_values(params, definitions, *, strict_names):
    checked = {}
    for key, value in params.items():
        domains = [fields[key] for fields in definitions if key in fields]
        candidates = domains
        if not domains:
            if not strict_names:
                candidates = [domain for fields in definitions for domain in fields.values()]
            elif not (any(not fields for fields in definitions) or any(
                isinstance(domain, list) and key in domain
                for fields in definitions for domain in fields.values()
            )):
                raise ValueError(f"{key}: unknown parameter for referenced functions")
        enum_domains = [domain for domain in candidates
                        if isinstance(domain, list) and domain
                        and not any(isinstance(entry, (dict, list)) for entry in domain)
                        and not (len(domain) == 1 and type(domain[0]) in (int, float))
                        and not _is_type_placeholder_list(domain)]
        value = _clean_value(value, candidates)
        checked[key] = value
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, dict) and any(isinstance(domain, dict) for domain in candidates):
                continue
            if any(item in domain for domain in enum_domains):
                continue
            if isinstance(item, str) and item.lower() in ("true", "false") and any(
                all(isinstance(entry, bool) for entry in domain) for domain in enum_domains
            ):
                continue
            if any(_matches_dict_domain(item, domain) for domain in candidates):
                continue
            if domains and len(enum_domains) == len(domains):
                raise ValueError(f"{key}: unsupported enum value {item!r}")
            if isinstance(item, (list, dict)):
                raise ValueError(f"{key}: expected a flat parameter value")
            if isinstance(item, str) and not item.isascii():
                raise ValueError(f"{key}: free text must be ASCII")
    return checked


def parse_structures_spec(raw: Sequence[str] | dict[str, int] | None, *, count: int | None = None):
    if raw is None:
        return None
    if isinstance(raw, dict):
        quota = dict(raw)
        if any(type(n) is not int or n < 1 for n in quota.values()):
            raise ValueError("Structure quotas must be positive integers")
        names = list(quota)
    else:
        names = []
        quota = {}
        for part in ([raw] if isinstance(raw, str) else raw):
            for token in part.split(","):
                name, separator, value = token.strip().partition(":")
                name = name.strip()
                names.append(name)
                if separator:
                    if not re.fullmatch(r"[0-9]+", value.strip()) or int(value) < 1:
                        raise ValueError("Structure quotas must be positive integers")
                    if name in quota:
                        raise ValueError(f"Duplicate quota for {name}")
                    quota[name] = int(value)
        if quota and len(names) != len(quota):
            raise ValueError("Cannot mix quotas and bare structure names")
    if (not names and not isinstance(raw, dict)) or any(name not in _STRUCTURES for name in names):
        raise ValueError(f"Expected structure names from {_STRUCTURES}")
    if (isinstance(raw, dict) or quota) and count is not None and sum(quota.values()) != count:
        raise ValueError("Structure quota total must equal count")
    return quota if isinstance(raw, dict) or quota else list(dict.fromkeys(names))


def _generation_catalog(paths, *_):
    # collect._load_collection_graph still passes the former mode and count.
    catalog, regions, owners, app_names = {}, {}, {}, {}
    apps = []
    cross_app = len(paths) > 1
    for path in paths:
        graph = json.loads(Path(path).read_text(encoding="utf-8"))
        validate_frozen_graph(graph, str(path))
        app = graph.get("app", "")
        if cross_app:
            base = Path(path).parent.name
            if not base or base in apps:
                base = app or base or "app"
            app = base
            suffix = 2
            while app in apps:
                app = f"{base}-{suffix}"
                suffix += 1
        apps.append(app)
        app_names[app] = graph.get("app") or app
        prefix = f"{app}/" if cross_app else ""
        regions.update({prefix + rid: region["name"] for rid, region in graph["regions"].items()})
        for fid, fn in _function_index(graph).items():
            key = prefix + fid
            outcome = describe_function_outcome(graph, fid)
            entry = fn.get("entry_region")
            catalog[key] = {
                "id": key, "name": fn.get("name", ""), "summary": fn.get("summary", ""),
                "preconditions": fn["preconditions"], "parameters": fn.get("parameters", {}),
                "entry_region": prefix + entry if entry else "",
                "param_regions": {name: prefix + rid for name, rid in outcome["param_regions"].items()},
                "exec_controls": [prefix + cid for cid in outcome["exec_controls"]],
                "outcome_regions": [prefix + rid for rid in outcome["outcome_regions"]],
                "commit_evidence": outcome["commit_evidence"],
                "involved_regions": [prefix + rid for rid in fn.get("involved_regions", [])],
            }
            owners[key] = app
    return apps, catalog, regions, owners, app_names


def _plan(model, context, catalog, owners, shots, rules, *, limit):
    groups = {}
    for fid, fn in catalog.items():
        group = groups.setdefault((owners[fid], fn["entry_region"]), [])
        group.append({k: fn[k] for k in ("id", "name", "summary", "preconditions")})
    function_groups = [{"app": app, "entry_region": rid, "functions": functions}
                       for (app, rid), functions in groups.items()]

    def validate(reply):
        if not isinstance(reply.get("selected_functions"), list):
            raise ValueError("selected_functions must be an array")
        selected = _valid_ids(reply["selected_functions"], catalog)
        if not selected:
            raise ValueError("selected_functions must include known functions")
        for scenario in reply["scenarios"]:
            if (scenario.get("structure") not in _STRUCTURES
                    or not all(isinstance(scenario.get(k), str) for k in ("theme", "handoff"))
                    or not isinstance(scenario.get("candidate_functions"), list)):
                raise ValueError("Invalid planned scenario")
        candidates = [fid for scenario in reply["scenarios"] for fid in scenario["candidate_functions"]]
        shortlist = _valid_ids([*selected, *candidates], catalog)[:limit]
        if "apps" in context and any(len({owners[fid] for fid in ids}) < 2 for ids in (selected, shortlist)):
            raise ValueError("Select functions from at least two apps within the candidate limit")
        scenarios = [{**s, "candidate_functions": _valid_ids(s["candidate_functions"], shortlist)}
                     for s in reply["scenarios"]]
        return shortlist, scenarios

    prompt = (
        "为 count 条任务规划可在当前环境执行的业务场景，对照 env_summary、截图和功能 preconditions 选择功能。"
        "wave1 可使用 env_summary 中已准备的状态和文件，也可用无前置条件的功能建立新存量。"
        "wave2 利用已有存量，跨应用传递、条件分支和查询优先使用 session_entities 中的新建实体（如有）。"
        "端到端复合任务组合服务于同一业务场景的操作，mixed 可混合单功能和组合任务。"
        "根据结构、配额和操作数要求提出骨架，说明主题及操作之间的交接，列出候选功能 ID。"
        "涉及创建或修改磁盘文件时，一并选入该应用对应的保存或导出功能；"
        f"将必需功能优先列入 selected_functions，最多 {limit} 个；下一阶段会展开其参数并生成指令。"
    )
    return model.ask("generate_plan", prompt + _STRUCTURE_RULES + rules, {**context, "function_groups": function_groups},
                     _PLAN_SCHEMA, screenshots=shots, validate=validate)


def generate_tasks(frozen_graph_path: Path | Sequence[Path], output_path: Path | None, call_model, *,
                   count: int = 6, mode: str = "mixed", lang: str = "en",
                   env_screenshots: list[str | Path] = (),
                   env_summary: list[dict] | dict | str | None = None,
                   structures: Sequence[str] | dict[str, int] | None = None,
                   min_ops: int | None = None, max_ops: int | None = None) -> dict:
    if mode not in _MODES:
        raise ValueError(f"Unknown generation mode: {mode}")
    if lang not in _LANGS:
        raise ValueError(f"Unknown language mode: {lang}")
    if count < 0:
        raise ValueError("count must be non-negative")
    structures = parse_structures_spec(structures, count=count)
    for bound in (min_ops, max_ops):
        if bound is not None and (type(bound) is not int or bound < 1):
            raise ValueError("min_ops and max_ops must be positive integers")
    if min_ops and max_ops and min_ops > max_ops:
        raise ValueError("min_ops must not exceed max_ops")
    if min_ops and min_ops > 1 and isinstance(structures, dict) and "single" in structures:
        raise ValueError("single quota conflicts with min_ops > 1")
    paths = [frozen_graph_path] if isinstance(frozen_graph_path, (Path, str)) else list(frozen_graph_path)
    if not paths:
        raise ValueError("Expected at least one frozen graph")
    apps, catalog, regions, owners, app_names = _generation_catalog(paths)
    cross_app = len(apps) > 1
    identity = {"app": "+".join(apps)}
    if cross_app:
        identity["apps"] = apps
    context = {"count": count, "mode": "端到端复合任务" if mode == "osworld" else mode, "lang": lang, **identity}
    if env_summary is not None:
        context["env_summary"] = env_summary
    if structures is not None:
        context["structure_quota" if isinstance(structures, dict) else "allowed_structures"] = structures
    explicit_range = min_ops is not None or max_ops is not None
    rules = _LANG_RULES[lang]
    if cross_app:
        context["app_names"] = app_names
        rules += _CROSS_RULES
    if explicit_range:
        context["ops_range"] = {"min": min_ops, "max": max_ops}
        rules += "按 ops_range 选择子操作数量，空边界表示不限。single 固定为一个操作。"
        if (min_ops or 1) > 1 and "single" not in (structures or ()):
            rules += "本批不生成 single。"
    elif mode == "osworld":
        rules += "每项组合 2 至 4 个操作，按业务关系选择 sequential、conjunctive、conditional 或 hierarchical。"
    else:
        rules += "single 使用 1 个功能，query 使用 1 至 3 个，hierarchical 使用 2 至 5 个，其余使用 2 至 4 个。"
    tasks = []
    if count:
        if not catalog:
            raise ValueError("Cannot ground a task in an empty function catalog")
        site_groups = list(_local_site_groups(env_summary))
        sites = [site for group in site_groups for site in group]
        # Keep the transport's stage field and expose the generation step to API callers.
        model = _JsonModel(lambda request: call_model({**request, "step": request["stage"]}))
        shots = [str(p) for p in env_screenshots]
        limit = max(15, count * 5)
        if cross_app or len(catalog) > limit:
            selected, scenarios = _plan(model, context, catalog, owners, shots, rules, limit=limit)
            catalog = {fid: catalog[fid] for fid in selected}
            context["planned_scenarios"] = scenarios
            scope_rule = (
                "按 planned_scenarios 与给定结构约束成题，只使用展开的 functions 和 regions；"
                "若某个规划骨架违反结构定义或条件分支要求，可在已展开的 functions 内修正场景。"
            )
        else:
            scope_rule = "只使用给定的 functions 和 regions。"
        referenced = {rid for fn in catalog.values() for rid in (
            fn["entry_region"], *fn["involved_regions"], *fn["param_regions"].values(), *fn["outcome_regions"]
        )}
        regions = {rid: name for rid, name in regions.items() if rid in referenced}
        context.update(functions=list(catalog.values()), regions=regions)
        schema = _object(tasks={**_array(_TASK), "minItems": count, "maxItems": count})

        def validate(reply):
            normalized = []
            if len(reply["tasks"]) != count:
                raise ValueError(f"Expected {count} tasks")
            for item in reply["tasks"]:
                if not isinstance(item.get("instruction"), str) or not item["instruction"].strip():
                    raise ValueError("Expected a non-empty instruction")
                structure = item.get("structure")
                if not isinstance(structure, str) or structure not in (structures or _STRUCTURES):
                    raise ValueError(f"Invalid task structure: {structure!r}")
                reason = item.get("coupling_reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("Expected a non-empty coupling_reason")
                branch = item.get("expected_branch")
                if structure in ("conditional", "hierarchical"):
                    if branch not in ("then", "else"):
                        raise ValueError(f"{structure} requires expected_branch to be 'then' or 'else'")
                elif branch != "":
                    raise ValueError(f"{structure} requires an empty expected_branch")
                answer = item.get("expected_answer", "")
                if structure == "query":
                    if not isinstance(answer, str) or not answer.strip():
                        raise ValueError("query requires a non-empty expected_answer")
                elif answer != "":
                    raise ValueError(f"{structure} requires an empty expected_answer")
                if not isinstance(item.get("expected_params"), dict):
                    raise ValueError("expected_params must be an object")
                if not all(isinstance(item.get(k), list) for k in ("functions", "target_regions")):
                    raise ValueError("functions and target_regions must be arrays")
                operations = item["functions"]
                refs = _valid_ids(operations, catalog)
                if any(fid not in refs for fid in operations):
                    raise ValueError("All operations must reference selected functions")
                if any(not isinstance(rid, str) or rid not in regions for rid in item["target_regions"]):
                    raise ValueError("target_regions must reference active regions")
                operation_count = len(refs) if structure == "query" else len(operations)
                if not explicit_range and mode == "osworld" and not 2 <= len(operations) <= 4:
                    raise ValueError("Expected 2 to 4 operations referencing known functions")
                if structure == "single":
                    if (min_ops or 1) > 1 and "single" not in (structures or ()):
                        raise ValueError("single conflicts with min_ops")
                    low, high = 1, 1
                elif explicit_range:
                    low, high = min_ops or 1, max_ops
                elif structure == "query":
                    low, high = 1, 3
                else:
                    low, high = 2, 5 if structure == "hierarchical" else 4
                if operation_count < low or (high is not None and operation_count > high):
                    raise ValueError(f"{structure} requires {low} to {high or 'unlimited'} known functions")
                params = item["expected_params"]
                if cross_app:
                    if len({owners[fid] for fid in refs}) < 2:
                        raise ValueError("Each task must use functions from at least two apps")
                    if any(fid not in refs or not isinstance(values, dict) for fid, values in params.items()):
                        raise ValueError("Group expected_params by referenced namespaced function ID")
                functions = [catalog[fid] for fid in refs]
                params = _check_params(params, functions, strict_names=cross_app or mode == "osworld")
                item = _normalize_task_text(item, params, functions)
                contract = normalize_verification_contract(item, {"functions": catalog, "regions": regions})
                if site_groups:
                    validate_local_site_urls([item["instruction"], params, item.get("expected_answer"), contract], sites)
                normalized.append({**item, "verification_contract": contract})
            if isinstance(structures, dict) and Counter(item["structure"] for item in reply["tasks"]) != structures:
                raise ValueError("Generated structures must match structure_quota")
            return normalized

        prompt = _PROMPTS[mode] + scope_rule + rules
        items = model.ask("generate", prompt, context, schema, screenshots=shots, validate=validate)
        for item in items:
            structure = item["structure"]
            task_fns = _valid_ids(item["functions"], catalog) if structure == "query" else list(item["functions"])
            task = {
                "id": f"g{len(tasks) + 1:04d}",
                "instruction": item["instruction"],
                "structure": structure,
                "coupling_reason": item["coupling_reason"],
                "difficulty": "single" if structure in ("single", "query") and len(task_fns) == 1 else "multi",
                "functions": task_fns,
                "target_regions": _valid_ids(item["target_regions"], regions),
                "expected_params": item["expected_params"],
                "verification_contract": item["verification_contract"],
            }
            if item["expected_branch"]:
                task["expected_branch"] = item["expected_branch"]
            if item.get("expected_answer"):
                task["expected_answer"] = item["expected_answer"]
            tasks.append(task)
    result = {**identity, "mode": mode, "tasks": tasks}
    if output_path is not None:
        _write_json(output_path, result)
    return result


def review_tasks(tasks_data: dict, call_model, *, env_summary: list[dict] | dict | str | None = None) -> dict:
    tasks = tasks_data["tasks"]
    task_ids = {task["id"] for task in tasks}
    if len(task_ids) != len(tasks):
        raise ValueError("Candidate task IDs must be unique")
    context = {"tasks": tasks}
    if env_summary is not None:
        context["env_summary"] = env_summary
    schema = _object(reviews=_array(_object(
        id=_STRING,
        causal_needed={"type": "boolean"},
        env_feasible={"type": "boolean"},
        objectively_verifiable={"type": "boolean"},
        keep={"type": "boolean"},
        reason=_STRING,
    )))
    prompt = (
        "You are a strict pre-collection quality gate for GUI tasks. Each kept task costs 10+ live VLM steps, "
        "so verify carefully against `env_summary` and reject any task that fails ANY of the three general gates:\n"
        "1. `causal_needed`: Every involved app and step must materially affect the outcome. Set false if "
        "skipping an earlier app still lets the user complete the later action with the exact same result from "
        "the instruction alone, if the instruction leaks a fact meant to be read from another app, or if the "
        "requested change leaves the current environment state unchanged (no-op).\n"
        "2. `env_feasible`: Execution runs inside an isolated offline VM/emulator with no internet, no outbound "
        "email server, and no cellular/telephony network (local files, local mailboxes, and pre-seeded inbox "
        "messages can be read/edited, but sending email/SMS to external recipients, placing phone calls, or "
        "calling live web services cannot succeed). Every referenced object, record, attribute, and action must "
        "exist in `env_summary` in the form expected by the task. Set false if the task assumes a file on disk "
        "is already an in-app record before import, relies on properties absent from the actual asset, or requires "
        "unreachable external delivery/services. Seeded local_sites (http://127.0.0.1:<port>), device_state, "
        "git_repos and calendar_events explicitly "
        "listed in env_summary are present and usable inside the offline VM/emulator.\n"
        "3. `objectively_verifiable`: The final state or query answer must be objectively checkable on screen "
        "and mathematically/factually consistent with `env_summary`, with no subjective aesthetic judgment.\n"
        "Set `keep = true` ONLY when all three gates are true. Do not reject a genuinely valid task over minor "
        "wording preferences. Return every task ID once with all three booleans, `keep`, and a brief `reason`."
    )

    def validate(reply):
        by_id = {}
        for review in reply["reviews"]:
            rid = review.get("id")
            if not isinstance(rid, str) or rid not in task_ids:
                raise ValueError(f"Unknown review ID: {rid!r}")
            if rid in by_id:
                raise ValueError(f"Duplicate review ID: {rid}")
            reason = review.get("reason")
            gates = ("causal_needed", "env_feasible", "objectively_verifiable")
            if any(type(review.get(g)) is not bool for g in (*gates, "keep")) or not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"Expected boolean gate decisions and a brief reason for {rid}")
            keep = all(review[g] for g in gates) and review["keep"]
            by_id[rid] = {**review, "keep": keep}
        if missing := task_ids - by_id.keys():
            raise ValueError(f"Missing review IDs: {sorted(missing)}")
        return by_id

    reviews = _JsonModel(call_model).ask("review_tasks", prompt, context, schema, validate=validate) if tasks else {}
    kept, rejected = [], []
    for task in tasks:
        review = reviews[task["id"]]
        if review["keep"]:
            kept.append(task)
        else:
            rejected.append({**task, "review_reason": review["reason"]})
    return {**tasks_data, "tasks": kept, "rejected": rejected,
            "review_stats": {"total": len(tasks), "kept": len(kept), "rejected": len(rejected)}}
