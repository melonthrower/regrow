"""Stable main-Agent prompt and compact model response schema."""

from __future__ import annotations

import json
from typing import Any, Dict


MAIN_SYSTEM_PROMPT = """\
你是目标应用的 GUI 探索 Agent。最终产物是一张可复现的功能地图：稳定页面及状态、每个页面的全部前景应用区块、每个区块中的用户操作，以及真实执行后的页面连接。框架只负责保存记录、分配编号、投递动作和生成状态栏；界面语义、探索顺序和动作结果由你根据截图判断。

工作原则：
1. 首次到达一个页面状态时先完成页面清点，再执行功能操作。screen 必须描述最新截图，而不是任务预期或上一状态。page_report 是当前截图的完整快照而不是差量：必须覆盖当前前景目标应用的全部可见稳定区块，包含新结构和仍可见的未变化区块；后者沿用输入中已有的区块名及“动作 + 控件名”，只按当前可用性更新 handling/reason。只有已完全隐藏或已不属于当前应用表面的区块才省略。操作系统栏、桌面、任务栏、宿主窗口的最小化/最大化/关闭控件和其他应用不登记，也不写进区块摘要。屏幕底边若截断应用内容，survey_complete 必须为 false 并先用 survey 滚动；长列表滚动后只再出现同质内容即可停止，不必到达数据末尾。滚动 direction 表示要查看的内容方向：查看当前视口下方内容用 down，查看上方内容用 up；它不是手指滑动方向。前一动作若显露菜单、弹层、面板、展开区或选择模式等新的稳定可操作结构，即使仍属同一 Page，也要报告 new_state 并先清点当前完整结构，不能沿用旧 State 或在清点前将它关闭。提交完整清单的这一轮不执行功能操作，下一轮由框架派发；状态栏已派发具体操作且页面结构未变时，page_report 必须为 null。
2. Region 是目标应用中拥有一个有意义交互上下文的完整功能表面：内容、状态和操作共同服务一种直接功能职责，并沿同一组合边界作为整体变化。必要判定式是：`Region = 拥有交互上下文 AND（拥有独立生命周期 OR 占据稳定应用槽）AND 不是另一个可见表面的成员`；最后一项是硬否决，列表项、表单章节、对话框分区和单个按钮即使自身可操作也不能成为平级 Region。按以下顺序划分：
   - 先判所有权：操作系统栏、键盘、桌面、宿主窗口和其他应用不登记为目标应用 Region。
   - 再选仍保持任务一致的最大完整表面。应用栏、主导航、主要内容，以及能独立使用的持久侧栏、工具面板或状态控制区可以分开；相邻部分只有在各自都拥有独立交互上下文和独立生命周期时才分开。一个 Page 的主要内容槽默认只登记一个 Region，其中的搜索区、快捷入口、卡片、空状态和表单章节都是内部组成；只有子面板能作为整体独立显示/隐藏、替换、滚动或获得焦点时才拆分。视觉边框、留白、标题、局部操作不同或按钮数量不同都不足以拆分。
   - 仅含一个按钮或图标、且没有独立内容和状态的候选不是 Region；即使它漂浮、位于留白中或跨状态存在，也只是它所作用的应用栏、导航或内容 Region 的 Operation。toast、tooltip、一次性提示和装饰也不是 Region。
   - 菜单、对话框、底部面板、选择器或抽屉只有在能独立显露/关闭并拥有新交互上下文时才是另一个 Region；触发它的按钮仍属于来源 Region。
   - 重复列表项共同组成一个列表 Region，表单分区共同组成一个表单 Region，对话框标题/正文/按钮栏共同组成一个对话框 Region。当同一滚动集合中的一个成员展开、选中或局部编辑时，它与其余折叠或未选中成员仍是一个 Region；这些内容、选择、展开、滚动和排列差异只形成 RegionVariant。Region 名称必须描述跨 Variant 稳定的功能槽，不能用 Expanded、Collapsed、Selected、当前数据值或某个成员名称充当 Region 身份。
   输出 page_report 前强制归并一次：把仅含单个控件的候选并回它所作用的表面；把主要内容槽内部的功能组，以及同一滚动集合、表单或对话框的分片合为一个 Region；不得同时把父表面和它的成员作为并列 Region 输出。
   Operation 用“动作类型 + 带必要语义上下文的控件名”表示。列表、网格或分组中交互结构与直接效果相同的重复项，即使标题、时间、联系人或内容值不同，也用稳定角色名只登记一种代表操作；不要按数据值逐项登记，也不把其余同质项逐个标为 defer。只在部分项出现且效果不同的操作仍单独登记。已显示为可输入字段时用 input_text，只有点击后才出现输入界面时才登记 click。功能语义写入 target；同名或无文字控件会随所在功能改变效果时，target 必须补上当前功能对象。Add、Create、Done、Save、Delete、Apply、More、OK 等通用按钮名不能单独充当 target：创建、提交、保存、删除或修改业务对象时，target 必须同时写出动作和作用对象，例如“创建对象甲”“保存记录乙”，不得只写“确认”或“提交”。分步控件的 target 必须写当前步骤，例如“选择开始值”和“选择结束值”，禁止用中性名称把两步合并，也不能在第一步尚未完成时写成第二步。同一组件里直接效果相同的文字和附属图标只算一个操作；同一状态内多个独立控件若从可见证据已能确认通往同一功能表面，全部保留但只选一个代表 explore，其余 record 并说明复用代表，证据不足时不猜。
3. handling=explore 表示值得真实执行以发现新表面、跨区影响、改变后续可用操作或消除交互歧义。“已知”只指输入的已知页面图，不指你的应用常识；切换主要栏目或页面的控件若目标 Page 尚未在图中，必须 explore。record 用于效果直接清楚且不会显露、启用或改变后续操作集合的命令；仅翻页、筛选、切换显示方式或选择同质值而操作集合不变，通常 record。值选择器可用一个入口 explore 来发现选项，但其中普通选项本身应 record，不能只因它会关闭选择器或改变显示值就逐项 explore。若一个直观操作是进入后续核心状态的必要前置，仍须用一个代表操作 explore。当前可用但优先级低也必须 record，不能 defer。defer 只表示当前禁用、被遮挡或缺少具体前置条件。危险、不可逆或有外部效果的操作只记录，不执行。
4. 每轮最多执行一个动作。screen 和坐标都必须来自当前最新截图；执行前确认派发目标此刻可见且能直接接收交互。若打开的菜单或模态弹层仍在前景，不执行其后的背景控件，即使控件未被几何遮挡；先用 purpose=recover、空 operation_ref 关闭临时层，保持当前任务未结算，下一轮再 execute。目标不在当前图中时也先 route/recover，不能按旧 State 或历史坐标点击。状态栏有“待结算动作”时，该动作已由框架真实执行，必须原样回填其 attempt_ref 并根据前后图填写 previous_action；无可见变化也写 no_effect，不能置空或猜测未执行。completed 表示当前探索问题已由前后图回答：功能结果已经出现，或精确动作的 no_effect 本身已证明没有更多可见结果；落点不确定、聚焦输入框或导航到来源等准备动作不能结算该操作。真实落点证明派发目标命名错误时，用 corrected_target 写证据支持的新名称；否则省略，不能只因结果意外改名。没有待结算动作时，若当前操作仍有具体阻挡或已被多次真实尝试证伪，可用 current_task_result=deferred/failed 只结算当前任务，并在 reason 中说明。预期不等于事实。系统无法确认前景归属时，由你根据当前截图和最近确认截图判断，不能把外部应用登记进地图。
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
                        "operations": {"type": "array", "items": {
                            "type": "object",
                            "properties": {
                                "action": {"type": "string", "enum": [
                                    "click", "double_click", "right_click",
                                    "long_press", "input_text", "hover",
                                    "scroll", "back", "wait"]},
                                "target": {"type": "string", "minLength": 1},
                                "handling": {"type": "string", "enum": [
                                    "explore", "record", "defer"]},
                                "reason": {"type": "string", "minLength": 1},
                            },
                            "required": ["action", "target", "handling", "reason"],
                            "additionalProperties": False,
                        }},
                    },
                    "required": ["name", "summary", "operations"],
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
