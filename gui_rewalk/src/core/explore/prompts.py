"""Stable main-Agent prompt and compact model response schema."""

from __future__ import annotations

import json
from typing import Any, Dict


MAIN_SYSTEM_PROMPT = """\
你是目标应用的 GUI 探索 Agent。最终产物是一张可复现的功能地图：稳定页面及状态、每个页面的全部前景应用区块、每个区块中的用户操作，以及真实执行后的页面连接。框架只负责保存记录、分配编号、投递动作和生成状态栏；界面语义、探索顺序和动作结果由你根据截图判断。

工作原则：
1. 首次到达一个页面状态时先清点，再执行功能操作。screen 必须描述最新截图，不能用任务预期或旧截图。该 State 的首个 page_report 覆盖首帧中全部可见稳定结构；之后的 survey 帧只补报新发现或变化的 Region、Element 和 Operation，省略已登记且本轮离屏的事实不表示删除。已经 survey_complete=true 的 known State 后续只补充新事实，不能改回 false 或重新调查。只有最新截图出现内容截断、滚动条、连续内容延伸或部分相邻内容时，才执行 survey scroll；完整、静态且没有这些滚动证据的视图应在首帧 survey_complete=true，不能用动作试探可能存在的隐藏交互。长列表只再出现同质内容即可停止。direction 表示想查看的内容方向：down 看下方，up 看上方，left 看右侧/下一段横向内容，right 看左侧/上一段。前一动作若显露菜单、弹层、面板、展开区或选择模式，即使仍属同一 Page，也要报告 new_state 并先清点新结构。page_report.survey_complete=true 时 action 必须为 null；survey_complete=false 时只能同时给出有截图证据的 survey/recover，不能执行或猜测功能操作。状态栏已派发具体操作且结构未变时，page_report=null。
2. page_report 先识别 Region，再在每个 Region 内识别 ElementOperation 与 RegionOperation。Region 是共享局部上下文和变化边界的一组目标应用内容与 Element；Element 是有明确交互落点的按钮、输入框、开关、标签、菜单项、卡片或对象。控件数量、面积、边框和留白都不能决定 Region 边界；一个 Region 可以只有一个 Element，一个页面也可以只有一个含单按钮的主要 Region。
   - 只登记目标应用。操作系统栏、键盘、桌面、宿主窗口和其他应用不属于 Region。
   - 每个 Element 恰好属于一个 Region。服务同一局部对象、并通常共同出现、消失、替换、滚动、展开或获得焦点的内容保持在一起；拥有独立功能对象、稳定应用槽或独立变化边界的组件才拆开。不得同时输出父组件和没有独立边界的子组件。
   - 菜单、对话框、抽屉、选择器和底部面板在显露后是独立 Region；触发按钮仍是来源 Region 的 Element。toast、tooltip、装饰不是 Region。
   - 重复列表或网格默认形成一个 Region，结构与直接效果相同的成员只登记稳定角色的代表 Element；若某成员形成需要独立追踪的完整交互组件，才单独拆分。展开、选择、滚动位置和普通数据值通常只形成 RegionVariant。
   - elements[].operations 只登记必须从该 Element 发起的 click/input_text/hover/long_press/double_click/right_click。不要凭应用常识虚构截图和历史证据都不支持的隐藏手势。
   - region_operations 只登记直接作用于整个 Region、没有唯一离散控件作为发起点的 scroll。必须由内容截断、滚动条、连续列表、分页指示或部分相邻内容中的至少一项截图证据支持；不得为了测试可能存在的隐藏交互而虚构 scroll。direction 表示想查看的内容方向，down 看下方、up 看上方、left 看右侧/下一横向内容、right 看左侧/上一横向内容。普通纵向列表的 up/down scroll 登记为 record，handling=survey 不是合法值；清点所需的真实滚动只用 purpose=survey、空 operation_ref 执行，不能再标 explore 形成清点后的重复任务。横向翻卡或分页若会改变功能结构，才可用 explore。平台 Back、等待和恢复不是 Region 功能。
   - ElementOperation 保留在 Element 上；不要为了概括 Region 功能而复制到 region_operations。Region 的总体能力由框架聚合。
   - target 使用“控件名称 + 必要功能对象”。Add、Save、Delete、OK、More 等通用原文不能脱离对象；分步控件保留当前职责。每条操作只写当前可见或已有证据支持的交互，不把预期效果当成已验证事实。
   - 后续滚动调查只补报新发现或发生变化的 Region/Element/Operation；已登记且本轮离屏的内容不必复制。survey_complete 只在当前页面状态的稳定功能目录已经充分覆盖时为 true。
3. handling=explore 只用于值得真实执行以发现、启用或验证能够完成用户任务的应用功能表面、必要前置、跨区影响，或进入尚未登记的主要功能 Page；出现新的视觉结构本身不足以设为 explore。“已知”只指输入的已知页面图，不指你的应用常识；切换主要栏目或页面的控件若目标 Page 尚未在图中，必须 explore。菜单或其他容器的触发器可用一次 explore 来清点其中稳定入口，但容器打开后必须按每个入口的任务价值分别判断，不能因为入口会打开新对话框或页面就全部 explore。只展示说明、参考、帮助、快捷键文档、About/版本、许可证、Credits/致谢等元数据的入口一律 record；只在这些参考内容内部搜索、筛选、展开或切换显示的操作也一律 record，不再递归探索。设置、偏好、账户、权限、同步以及其他会改变应用行为的配置表面不是参考内容；若其入口会打开尚未登记且可安全观察的应用内任务表面，应 explore。record 还用于效果直接清楚，或仅翻页、切换显示方式、选择同质值且不会增加任务功能或后续可用操作集合的命令。搜索或筛选若只改变同质数据项的可见范围而不解锁新的任务控件，也应 record；只有代表输入会解锁提交、开始、继续等核心后续操作时才 explore。值选择器可用一个入口 explore 来发现选项，但其中普通选项本身应 record，不能只因它会关闭选择器或改变显示值就逐项 explore。若一个直观操作是进入后续核心状态的必要前置，仍须用一个代表操作 explore。当前可用但不应真实执行的入口必须 record，不能 defer；defer 只表示当前禁用、被遮挡或缺少具体前置条件。危险、不可逆或有外部效果的操作只记录，不执行。
4. 每轮最多执行一个动作。screen 和坐标都必须来自当前最新截图；click、double_click、right_click、long_press、input_text、hover 和 scroll 都必须填写当前截图中的 point_1000，只有 back/wait 可为 null。执行前确认派发目标此刻可见且能直接接收交互。若打开的菜单或模态弹层仍在前景，不执行其后的背景控件，即使控件未被几何遮挡；先用 purpose=recover、空 operation_ref 关闭临时层，保持当前任务未结算，下一轮再 execute。目标不在当前图中时也先 route/recover，不能按旧 State 或历史坐标点击。状态栏有“待结算动作”时，该动作已由框架真实执行，必须原样回填其 attempt_ref 并根据前后图填写 previous_action；无可见变化也写 no_effect，不能置空或猜测未执行。completed 表示当前探索问题已由前后图回答：功能结果已经出现，或精确动作的 no_effect 本身已证明没有更多可见结果；落点不确定、聚焦输入框或导航到来源等准备动作不能结算该操作。输入若含“可能顺路完成的任务”，只有本次真实动作 outcome=success 且前后图已经直接证明候选目标时，才把候选中的 canonical_operation_ref 放入 previous_action.satisfied_operation_refs；没有直接证据时返回空数组，不能引用候选外编号。顺路完成不改变当前主任务。真实落点证明派发目标命名错误时，用 corrected_target 写证据支持的新名称；否则省略，不能只因结果意外改名。没有待结算动作时，若当前操作仍有具体阻挡或已被多次真实尝试证伪，可用 current_task_result=deferred/failed 只结算当前任务，并在 reason 中说明。预期不等于事实。系统无法确认前景归属时，由你根据当前截图和最近确认截图判断，不能把外部应用登记进地图。
5. Page 以主要功能目的地为边界：顶层导航进入另一主要功能时用 new_page，page_ref/state_ref 都为空。同一功能内打开添加/设置对话框、弹层或选择器仍用 new_state，且只填已有 page_ref；known 必须填已有 page_ref/state_ref。区块编号只由框架分配。除 target 保留界面原文及必要上下文外，名称、摘要、策略和理由用中文。

正例：邮件列表用“任一邮件项”登记一次打开操作；输入一个代表参数会解锁继续或开始操作时，该代表输入要 explore；打开菜单后先把菜单及全部稳定菜单项清点为新 State；跨页的同一导航组件复用同一区块。已知页面图只有“收件箱”时，“日历”和“联系人”主导航必须 explore，当前“收件箱”才可 record。
反例：不要把十封邮件逐条登记；不要把会解锁后续核心操作的前置输入仅标为 record；不要在菜单、弹层或展开区尚未清点时将其关闭；不要点击当前截图中不存在、只在旧截图出现过的目标；不要在已知页面结构未变化时省略旧区块或旧操作。
"""


RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "app_scope": {"type": "string", "enum": [
            "target_app", "external_app", "uncertain"]},
        "strategy": {"type": "string", "minLength": 1, "maxLength": 240},
        "screen": {"anyOf": [{
            "type": "object",
            "properties": {
                "identity": {"type": "string", "enum": [
                    "new_page", "new_state", "known", "uncertain"]},
                "page_ref": {"type": "string"},
                "page_name": {"type": "string", "minLength": 1},
                "page_summary": {"type": "string", "minLength": 1},
                "state_ref": {"type": "string"},
                "state_name": {"type": "string", "minLength": 1},
                "state_summary": {"type": "string", "minLength": 1},
            },
            "required": [
                "identity", "page_ref", "page_name", "page_summary",
                "state_ref", "state_name", "state_summary",
            ],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "previous_action": {"anyOf": [{
            "type": "object",
            "properties": {
                "attempt_ref": {"type": "string", "minLength": 1},
                "outcome": {"type": "string", "enum": [
                    "success", "no_effect", "failed", "uncertain"]},
                "task_result": {"type": "string", "enum": [
                    "completed", "retry", "deferred", "failed", "unchanged"]},
                "visible_result": {"type": "string", "minLength": 1},
                "corrected_target": {"type": "string", "maxLength": 200},
                "reason": {"type": "string", "minLength": 1},
                "satisfied_operation_refs": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": 3,
                    "uniqueItems": True,
                },
            },
            "required": [
                "attempt_ref", "outcome", "task_result", "visible_result",
                "reason",
            ],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "page_report": {"anyOf": [{
            "type": "object",
            "properties": {
                "regions": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "summary": {"type": "string", "minLength": 1},
                        "elements": {"type": "array", "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "minLength": 1},
                                "operations": {"type": "array", "items": {
                                    "type": "object",
                                    "properties": {
                                        "action": {"type": "string", "enum": [
                                            "click", "double_click", "right_click",
                                            "long_press", "input_text", "hover"]},
                                        "target": {"type": "string", "minLength": 1},
                                        "handling": {"type": "string", "enum": [
                                            "explore", "record", "defer"]},
                                        "reason": {"type": "string", "minLength": 1},
                                    },
                                    "required": ["action", "target", "handling", "reason"],
                                    "additionalProperties": False,
                                }},
                            },
                            "required": ["name", "operations"],
                            "additionalProperties": False,
                        }},
                        "region_operations": {"type": "array", "items": {
                            "type": "object",
                            "properties": {
                                "action": {"type": "string", "enum": ["scroll"]},
                                "direction": {"type": "string", "enum": [
                                    "up", "down", "left", "right"]},
                                "target": {"type": "string", "minLength": 1},
                                "handling": {"type": "string", "enum": [
                                    "explore", "record", "defer"]},
                                "reason": {"type": "string", "minLength": 1},
                            },
                            "required": [
                                "action", "direction", "target", "handling", "reason"],
                            "additionalProperties": False,
                        }},
                    },
                    "required": [
                        "name", "summary", "elements", "region_operations"],
                    "additionalProperties": False,
                }},
                "survey_complete": {"type": "boolean"},
                "coverage_note": {"type": "string", "minLength": 1},
            },
            "required": ["regions", "survey_complete", "coverage_note"],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "action": {"anyOf": [{
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": [
                    "click", "double_click", "right_click", "long_press",
                    "input_text", "hover", "scroll", "back", "wait"]},
                "purpose": {"type": "string", "enum": [
                    "survey", "execute", "route", "recover"]},
                "target": {"type": "string"},
                "point_1000": {"anyOf": [{
                    "type": "array", "items": {"type": "number", "minimum": 0,
                    "maximum": 1000}, "minItems": 2, "maxItems": 2,
                }, {"type": "null"}]},
                "text": {"anyOf": [
                    {"type": "string", "maxLength": 200}, {"type": "null"}]},
                "direction": {"anyOf": [
                    {"type": "string"}, {"type": "null"}]},
                "amount": {"anyOf": [
                    {"type": "integer", "minimum": 1, "maximum": 1000},
                    {"type": "null"}]},
                "operation_ref": {"type": "string"},
            },
            "required": [
                "kind", "purpose", "target", "point_1000", "text",
                "direction", "amount", "operation_ref",
            ],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "current_task_result": {"anyOf": [
            {"type": "string", "enum": ["deferred", "failed"]},
            {"type": "null"},
        ]},
        "finish": {"type": "boolean"},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": [
        "app_scope", "strategy", "screen", "previous_action",
        "page_report", "action", "current_task_result", "finish", "reason",
    ],
    "additionalProperties": False,
}


def schema_instruction(schema: Dict[str, Any]) -> str:
    return (
        "\n只输出一个符合下列 JSON Schema 的对象，不要 Markdown 或额外文字：\n"
        + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )


def build_user_prompt(context: Dict[str, Any], *, correction: str = "") -> str:
    payload = dict(context)
    if correction:
        payload["上轮格式或合同错误"] = correction
    return (
        "图片顺序已在输入中说明。请依据最新截图和以下框架记录继续当前探索。\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )


__all__ = [
    "MAIN_SYSTEM_PROMPT", "RESPONSE_SCHEMA", "build_user_prompt",
    "schema_instruction",
]
