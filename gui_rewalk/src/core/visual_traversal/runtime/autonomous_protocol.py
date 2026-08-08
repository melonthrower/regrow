"""Natural-language map and evidence tools for autonomous exploration."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

MAP_TOOL_NAMES = {
    "page_identity", "report_record_error", "finish_exploration",
}

TOOL_NAMES = MAP_TOOL_NAMES | {
    "handle_interruption", "click", "hover", "scroll", "navigate",
    "gesture", "reuse_entry_result", "review_entry_record",
}

TOOL_CATALOG = [
    {
        "name": "page_identity",
        "description": (
            "当当前最前景界面不能由刚执行的已知边和视觉证据可靠定位时，调用独立 specialist 判断它是"
            "候选已知页面、新页面或不确定页面；自然地图为空时也用它登记清晰可辨的根页面。"
            "临时弹窗或提示不单独分类：只要仍有足够页面证据就继续判断身份，只有遮挡使身份确实不可判断"
            "时才返回 uncertain。不要用它代替明显的邻接落地判断。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "suspected_pages": {
                    "type": "array", "items": {"type": "string"},
                },
                "proposed_new_name": {"type": "string"},
            },
            "required": ["suspected_pages", "proposed_new_name"],
            "additionalProperties": False,
        },
        "effect": "analysis_proposal",
        "returns": (
            "known/new 会形成绑定当前截图的待复核提案；uncertain 只返回证据，不登记页面"
        ),
        "requires_review": "known_or_new_only",
        "executes_gui": False,
    },
    {
        "name": "report_record_error",
        "description": (
            "当截图与框架账本冲突时上报具体错误，例如页面误合并、Region 不准、入口被错标已探索。"
            "只保存争议，不直接删除或覆盖已有证据。页面身份争议会在同一次调用中触发独立页面复核；"
            "specialist 的判断和理由会以自然语言返回，known/new 结果仍需你下一轮审核后才会写入地图。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": [
                    "page_identity", "region", "entry",
                    "coverage", "navigation",
                ]},
                "subject": {"type": "string"},
                "observed_problem": {"type": "string"},
            },
            "required": ["kind", "subject", "observed_problem"],
            "additionalProperties": False,
        },
        "effect": "ledger_dispute",
        "returns": "说明争议是否已记录；页面身份争议还会返回独立 specialist 的判断和理由",
        "requires_review": "page_identity_specialist_known_or_new",
        "executes_gui": False,
    },
    {
        "name": "review_entry_record",
        "description": (
            "仅在本轮目录动态提供时，读取最近一次同截图 Entry Reviewer 的完整临时延期记录，"
            "或纠正其中明确不应作为入口的精确 (Region, target)。correct 只能引用该记录现有的 "
            "deferred_entries；它会清除相应临时延期，但不能删除正式入口、修改 Page/Region/边，"
            "也不能把候选改为保留。若仍需新视觉证据则不要纠正，继续取得新截图后复核。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string", "enum": ["inspect", "correct"],
                },
                "drop_deferred_entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "region_name": {"type": "string"},
                            "target": {"type": "string"},
                        },
                        "required": ["region_name", "target"],
                        "additionalProperties": False,
                    },
                },
                "reason": {"type": "string"},
            },
            "required": ["operation", "drop_deferred_entries", "reason"],
            "additionalProperties": False,
        },
        "effect": "provisional_entry_review_correction",
        "returns": (
            "当前 Reviewer 临时延期记录、已清除项、仍延期项和未改变的正式账本边界"
        ),
        "requires_review": False,
        "executes_gui": False,
    },
    {
        "name": "handle_interruption",
        "description": (
            "仅当疑似临时前景层确实遮挡、阻止或使当前阶段目标无法可靠判断时调用独立干扰处理 "
            "Agent；不影响当前目标时直接忽略。框架自动附上最新完整截图和当前任务，specialist "
            "会在 ignore/wait/hover/click/back/unresolved 中选择一种最小策略。hover 后先重新截图；"
            "click 仍须独立 Click Reviewer 复核，specialist 不能批准自己的点击。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "suspected_surface": {
                    "type": "string",
                    "description": "截图中实际可见的疑似干扰表面。",
                },
                "obstruction_reason": {
                    "type": "string",
                    "description": "它如何影响当前阶段精确目标的视觉原因。",
                },
            },
            "required": ["suspected_surface", "obstruction_reason"],
            "additionalProperties": False,
        },
        "effect": "bounded_interruption_strategy",
        "returns": "specialist 选择的最小策略，以及执行后需观察的真实结果",
        "requires_review": "click_strategy_only",
        "executes_gui": "strategy_dependent",
    },
    {
        "name": "reuse_entry_result",
        "description": (
            "仅在当前 explore_entry 任务提供 equivalent_entry_candidates 时使用："
            "这些候选来自 Agent 已显式合并的共享 Region，不是框架按名称猜出的相似按钮。"
            "若当前入口与候选的可见控件角色、目标页面和最近真实结果一致，且当前截图没有显示"
            "来源栈、状态或上下文会改变结果，应优先引用两个精确 entry_id 复用结果，不执行 GUI 动作。"
            "仅位于不同 Page 不是重新点击的理由；Back、关闭、状态切换等有具体上下文依赖证据的控件"
            "才直接探索，并在本轮顶层 reason 中说明该证据。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "representative_entry_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": [
                "entry_id", "representative_entry_id", "reason",
            ],
            "additionalProperties": False,
        },
        "effect": "entry_equivalence_proposal",
        "returns": "说明当前入口是否已按显式语义判断建立 infer 关系",
        "requires_review": "framework_binding_check",
        "executes_gui": False,
    },
    {
        "name": "finish_exploration",
        "description": (
            "只有在已检查当前页、其他主入口、未恢复状态和已知未覆盖项后才提出结束。"
            "这是完成提议，不是强制终止；框架会返回仍缺少的事实证据。若某个已派发入口经多次真实尝试后"
            "在执行精确目标前就被证明无法到达或无法定位，也可在此提交证据并填写它的精确 entry_id；"
            "框架只关闭该明确绑定的任务。Reviewer 已确认并执行的点击若没有可见效果，不属于不可达："
            "在 previous_action.reason 解释原因即可，框架会保存原因并结束本轮该入口任务。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "unreachable_evidence": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "page_name": {"type": "string"},
                            "entry_id": {
                                "type": "string",
                                "description": (
                                    "入口任务必须填写框架派发的精确 entry_id；"
                                    "页面或 Region 级证据填空字符串。"
                                ),
                            },
                            "subject": {"type": "string"},
                            "evidence": {"type": "string"},
                        },
                        "required": [
                            "page_name", "entry_id", "subject", "evidence",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["unreachable_evidence"],
            "additionalProperties": False,
        },
        "effect": "completion_proposal",
        "returns": "finish_accepted，或带事实缺口清单的 finish_rejected",
        "requires_review": "framework_gap_check",
        "executes_gui": False,
    },
]


PAGE_IDENTITY_SPECIALIST_PROMPT = """\
你是独立 Page Identity specialist，只判断当前完整截图属于哪个目标应用页面或可交互功能表面，不规划动作，
也不负责识别、分类或关闭临时弹窗。框架会提供当前完整截图、主 Agent 怀疑的已登记页面、候选代表完整截图
和自然语言描述、到达来源页面/入口/邻接关系，以及上一次否决纠正。到达上下文只用于缩小候选，不能凌驾于
当前截图和候选代表截图的视觉证据。

判别原则：
- 临时弹窗、Toast、横幅或局部遮挡不是独立身份结果。只要页面标题、导航、稳定布局或其他视觉证据仍足以
  判断页面，就忽略遮挡并继续返回 known/new；只有遮挡使目标应用页面确实无法判断时才返回 uncertain。
- 目标应用自己的菜单、抽屉和功能对话框按正常可交互功能表面判断，不当作临时干扰。
- known 必须由一个已检查候选的代表截图与当前最前景操作界面本身支持；共同背景、相似颜色、动态内容或名称
  相似不能单独证明同页。可由同一容器滚动、时间或数据更新解释的变化不必拆页。known 必须复用候选的已登记
  规范名，即使该名称不够理想也不能通过 new 另建重复页面。
- 若 arrival_context 提供 recent_action，它是最近一次真实 GUI 动作的自然语言上下文。最近动作是同页 scroll，
  加上当前与候选主内容和交互组织连续时，粘性顶栏、邻近区块标题或视口内容位移不能单独支持 new；
  只有滚动连续性无法解释的独立前景界面或功能组织变化才拆成新页面。
- new 的名称取能区分当前独立功能的最具体可见名称；持久应用外壳、顶栏或父容器标签只作上下文，
  不覆盖清晰不同的主功能内容。同一功能面的普通分区不拆页。
- 当 registered_page_count=0 时，这是根页面初始化：只要当前前景属于目标应用且视觉证据清晰，就返回 new，
  不需要虚构旧候选进行比较。
- 当 registered_page_count>0 时，new 只在已检查的相关候选均被证据排除后返回；若仍缺少相关候选、
  当前前景看不清或模型失败，返回 uncertain。
- surface_kind 是当前观察事实，不是身份键。reason 必须说明裁决依据，支持证据和冲突证据分开列出。

只返回结构化对象：status=known|new|uncertain；page_name/matched_page_name；surface_kind；
summary；supporting_evidence[]；conflicting_evidence[]；checked_candidates[]；reason。known 只能引用本次提供的
已登记候选；new 使用 proposed_new_name 或给出清晰不同的新自然语言名。
"""


PAGE_IDENTITY_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": [
            "known", "new", "uncertain",
        ]},
        "page_name": {"type": "string"},
        "matched_page_name": {"type": "string"},
        "surface_kind": {"type": "string", "enum": [
            "page", "dialog", "menu", "drawer", "other",
        ]},
        "summary": {"type": "string"},
        "supporting_evidence": {
            "type": "array", "items": {"type": "string"},
        },
        "conflicting_evidence": {
            "type": "array", "items": {"type": "string"},
        },
        "checked_candidates": {
            "type": "array", "items": {"type": "string"},
        },
        "reason": {"type": "string", "minLength": 1},
    },
    "required": [
        "status", "page_name", "matched_page_name", "surface_kind",
        "summary", "supporting_evidence", "conflicting_evidence",
        "checked_candidates", "reason",
    ],
    "additionalProperties": False,
}


PROTOCOL_PROMPT = """\
只根据最新完整截图和框架事实工作。screen.name 是当前功能页面在全局图中的规范节点名，不是截图中最显眼的标题、顶栏、
应用外壳、父容器或 Region 名；滚动、局部内容变化和无效果动作本身不会改变这个名称。known 必须沿用已登记页面名；new 取能
区分当前独立功能的最具体可见名称。同一功能面的普通分区不拆页。若 pending_action 被判断为 no_visible_change，继续报告其
来源 Page；如果认为原页面绑定本身错误，报告 uncertain 并调用 page_identity 或上报页面账本争议，不能直接改报另一个
known/new。动作前图只用于 previous_action，历史页面、Region、入口和路线只作语义线索，旧截图坐标不能复用。

每轮回复都必须填写一个非空的顶层 reason：用简短自然语言说明本轮页面判断、当前阶段结论以及为什么选择该工具或不执行动作。
它不是重复 previous_action.reason；后者只解释上一真实动作的结果。有 equivalent_entry_candidates 时，若选择直接动作而非
reuse_entry_result，顶层 reason 必须指出当前截图中具体的来源栈、状态或上下文依赖证据，不能只说“再验证一次更安全”。

当前 task 是本轮唯一主任务，current stage 是本轮唯一需要推进的阶段。先完成阶段说明中的目标；阶段是否完成由框架根据
页面、Region、入口和真实动作证据确认。完成后令 action=null，框架会在下一轮提供新阶段和所需上下文，不要预先执行
下一阶段动作。若截图表明阶段或账本不正确，可以报告身份或账本错误，不要为满足阶段名称而猜测。你决定阶段内的路线与
工具；框架执行 GUI、保存证据、维护账本，并在调用不适用时说明什么未执行、为什么以及如何修正。不要原样重复同一失败调用。

回复只填写当前存在的事实：有待结算 GUI 动作时才填写 previous_action；有待审 Page Identity 提案时才填写
previous_tool_review；有当前页结构增量时才填写 page_update。
Page Identity specialist 的 known/new 结果必须经 previous_tool_review 接受后才写账本。

previous_action 只结算所附动作前图与最新图之间的最后一个真实 GUI 动作。点击目标由 pending_action 和 Reviewer 固定，
你只判断其可见结果，不能根据落地页把它改成另一个按钮；结果不满足派发入口时 matches_intent=false，即使画面已经变化。
当前任务是在发现未知功能，不要根据按钮名称预测尚未登记的目的地；Reviewer 确认目标后出现连贯的即时跳转，
就是该目标的真实结果，即使另一个入口也到同一页面，仍应报告 matches_intent=true。
控件是否可用可能取决于当前环境、页面状态或尚未满足的前置条件；
当真实结果与预期不一致时，结合动作前后图在 reason 中说明最可能的原因和可见依据，不要只重复 outcome，也不要默认是
页面账本错误。failure_kind 是你是否结束当前入口派发的明确裁决，不由框架根据像素变化替你决定。Reviewer 已确认
精确目标和点位、真实点击后没有出现入口结果，且你判断本次结果已经足以结束该入口时，failure_kind 只判断两类原因：
temporarily_unavailable 表示它是真控件但当前状态、前置条件或环境使其不可用；not_interactive 表示登记目标其实是
静态内容而不是功能控件。no_effect 是框架记录的动作事实，unreachable 只用于尚未执行目标时的导航/定位问题，二者都
不是 failure_kind 选项。仍需继续当前入口、需要在新状态重试或证据不足时令 failure_kind=null，并在 reason 中说明依据；
框架会保留入口待办，并执行你本轮选择的下一动作。
若前后图已经发生可见变化，但变化只来自前景菜单、弹层或其他临时表面消失，而派发目标的结果尚未出现，报告
outcome=changed、matches_intent=false、failure_kind=null；这不是目标控件无效果。先结算这个真实变化，再由你根据
最新无遮挡截图决定是否继续尝试当前入口。

不要执行不可逆、外部提交、敏感或明显危险操作。临时干扰没有遮挡、阻止或使当前阶段目标无法可靠判断时，
忽略它并继续当前探索，不要为了清理界面而主动关闭。确实影响当前阶段时调用 handle_interruption，把具体的
ignore/wait/hover/click/back 恢复策略交给独立 specialist；不要直接猜测关闭控件、悬停位置或借用其他界面的
相似控件，也不要把干扰登记为应用功能。
若框架事实出现 last_scroll_result，其中 container_hint 只是你上次描述的滚动容器，frame_changed 只表示所附 scroll 的前后完整截图字节是否不同；框架不推断
是否出现新内容、是否到达边界，也不推断落点、方向或界面响应。frame_changed=false 时结合两帧判断原因且不得原样重试。
根据判断改换动作；
若相应 Region 的主要范围已观察完，则用 page_update 将其 coverage_complete=true，并令 action=null。
连续重复相同动作且没有可见变化时必须换方向、位置或其他动作，不要原样重试。根据 attempt_count、最近真实
结果和重复路线主动避开其他循环。point_1000 始终相对最新完整截图，范围为 0..1000。
"""


SURVEY_PAGE_PROMPT = """\
当前任务是 survey_page：确认页面并登记其 Region 和大多数明确功能入口，不执行已登记入口的功能。会进入或切换独立
功能内容、展开隐藏功能内容或解除功能限制的控件属于入口，应登记；具体操作页中仅改变数值、状态或完成当前功能的
内部控件不是遍历入口。明显只会离开应用的控件只登记其语义；应用外界面不是应用内入口或 Page，执行后不要继续调查。
遍历范围是目标应用的主要功能，即让用户执行、查看、创建、修改、控制或配置该应用核心用途的功能表面。仅解释应用、
提供参考信息或展示非功能元信息且不承载核心操作的辅助内容不登记为入口。只列出如何调用或操作既有功能的方法、
但本身不执行或配置核心功能的内容，同样属于参考信息。不要只按名称判断；尚未展开、可能包含未知
主要功能分支的容器入口可以先登记。菜单、面板或其他容器已经展开，只表示其中各分支需要逐项检查，不代表所有
可点击分支都要登记；展开后不符合主要功能边界的分支直接省略。
入口表示从当前 Page 可执行的图边，不要求控件属于页面主体：应用内全局或顶级导航只要会切换到其他独立功能内容，
也必须作为候选登记；当前已选中、点击后不会切换内容的导航项不重复登记。

结构增量只写 page_update。为每个 Region 取一个在当前页面和 known_region_candidates 中有区分度的稳定自然语言名称；
优先使用可见功能标题或主要内容，不用位置、序号和动态数值命名。summary 简述用于区分身份的主要组件及角色，不写泛泛主题。
Region 按共同功能角色的组件组划分，不按单个按钮、图标或标签拆分；这些控件应归入其可见的工具栏、导航组、
内容面板或设置组。若 Reviewer 指出碎片化或归属错误，重新提交完整划分，而不是把遗漏控件另建成 Region。
Region 是用于全局去重和入口身份复用的稳定功能组件身份，不是页面中的矩形范围、通用内容容器、位置或布局槽位。
同一 Region 可以在多个 Page 上出现；它的主要组件、组件角色和功能入口应保持稳定，使一次探索得到的入口身份和
已验证结果能够在这些 occurrence 之间可靠复用。候选的 canonical_name 和 component_signature 是旧 Region 的代表事实。
功能身份必须来自容器内具体、稳定的主要组件和入口语义。“承载当前页面内容”“中心工作区”或“主视图容器”只描述
布局槽位，不是可复用的功能角色。若 name/summary 只能说明它是承载各页不同内容的通用区域，应按当前内部功能重新划分和
命名，不要把这个外层槽位提议为共享 Region。
共享 Region 是入口去重的候选边界：候选中的
verified_entries 是该共享 Region 内已有真实验证结果的入口，只含本轮批量绑定所需的精确信息。只有当前 Region 的主要组件、组件角色和关键入口
能够对应，且没有关键冲突时，才复用其 canonical_name 并填写 equivalent_to_region_ref；动态数值和绝对位置可以不同。
判断能否复用前先问：若把候选 Region 已登记的入口身份和已验证结果应用到当前 Region，是否仍然准确，且不会把控件身份、
功能或结果对应错？只有具体内部组件、入口语义和迁移结果都明确对应时才合并。候选列出的具体入口若被服务不同功能的入口
取代，或主要组件已换成另一组控件，应保留为不同 Region；不能用相似控件外形或同类容器抵消该冲突。若只是使用同一中心
工作区、外层容器或空间槽位，必须越过外层容器比较内部功能组件。仅主题相近、布局相似或到达同一页面不足以合并；不确定时
留空，框架建立新的共享 Region。equivalence_reason 简述实际对应
组件或保留新区块的关键冲突。若复用，理由必须点名候选签名和当前截图中至少一个功能相同的具体内部组件或入口；只有
workspace、container、structural role 或相同位置不能支持复用。region_ref 只用于这次精确映射，不能凭名称或位置猜测。入口放在所属 Region 的 entries 中，
框架自动绑定 Page 和 Region；不要重复输出 region_name，也不要填写新 entry_id。若当前可见入口与 verified_entries 中某项的
控件角色、状态和真实结果稳定等价，填写其 equivalent_to_entry_id，框架会直接为当前来源 Page 建立 inferred edge，不再派发重复点击。
仅来源 Page 不同不是拒绝复用的理由；有具体来源栈、状态或控件角色冲突时才不绑定。同轮重复实例放 equivalent_occurrences。
框架把成功项写入下一轮页面账本，只把未写入项及其可读原因作为纠正反馈返回。某 Region 的入口被拒时，
其本轮 complete=true 会延后；当前 Region 阶段保持不变，直到 Agent 补交或给出其他处理结果。
框架不按字符串、位置或截图哈希合并。bbox 是可选当前帧观察，不是滚动执行门；scroll.container_hint 用自然语言描述截图中实际想滚动的
容器，不要求它是已登记 Region，point 使用全屏 0..1000 坐标。

coverage_complete 表示已观察主要范围，允许少量遗漏；明显仍有大段内容时继续滚动。忽略不妨碍当前操作的临时
前景层，不等于其下方 Region 已观察完整；若它遮住一段足以隐藏普通控件的连续范围，该 Region 保持 false，等待
后续无遮挡截图再复查。所有 Region 都明确完成后，框架会直接转入入口任务。known_entries 中的入口已登记，不要重复登记。
"""


ENTRY_REVIEW_SPECIALIST_PROMPT = """\
你是独立 Entry Reviewer。当前任务审核页面调查提出的入口候选及其所属 Region 的入口覆盖，不规划路线、不执行
GUI 动作，也不重新划分 Region。以最新完整截图为事实依据，同时检查页面调查的理由是否与截图和候选一致。
如果主 Agent 的理由把你最终剔除的候选说成应探索入口，或把你最终保留的候选说成不应探索，
reason_consistent 必须为 false；若主 Agent 声称某 Region 已完整、而你因视觉证据不足延期该 Region，也必须为 false。
它判断的是理由中的功能和覆盖结论是否与你的裁决一致，不是理由提到的文字是否在截图中可见。

遍历范围是目标应用的主要功能：让用户执行、查看、创建、修改、控制或配置该应用核心用途的功能表面。仅解释
应用、提供参考信息或展示非功能元信息、且不承载核心操作的辅助内容，不进入功能图。不要只按控件名称判断，
要根据它实际承载的能力及其与应用核心用途的关系判断。只列出如何调用或操作既有功能的方法、但本身不执行或
配置核心功能的内容，也属于参考信息。

窗口标题栏或工具栏中，最小化、最大化/还原和关闭这三类窗口管理控件不探索；其余可见可交互控件都必须进入
候选检查，但“必须检查”不等于“必须保留”。只保留点击后会打开或切换主要功能的独立 Page、对话框、菜单、
面板，或显露一个此前隐藏且需要单独调查的主要功能 Region 的控件。尚未展开、但可能包含未知主要功能分支的
容器入口可以保留；展开后只保留实际服务于主要功能的分支。

仅改变当前功能的数值、运行状态、选择状态，或只执行、暂停、恢复、重置、提交当前功能而不产生新功能表面的
控件，不是遍历入口。先从 candidates 中按原样选择要保留的 Region 和 target；再检查完整截图，把页面调查漏掉、
但明确符合上述边界的可见控件填入 missed_entries。补项必须使用 regions 中已有的原始 Region 名，并且必须与
同一 Region 的每个已有 candidate 明确不同。若可见部分可能只是已有 candidate 的遮挡状态、别名、另一种描述或
纯位置称呼，不得新增。原候选因前景层遮挡、画面裁切或视觉证据不足而暂时无法看清实际控件时，不能把它判成
非主要功能，也不能凭历史或惯例保留；把其原始 Region 和 target 放入 deferred_entries，框架会保持所属 Region
未完成并等待后续无遮挡观察。即使没有可命名的原候选，只要前景层、裁切或模糊使某个 regions 中的 Region
无法可靠检查是否还漏了主要功能入口，也把该 Region 的原始 name 放入 deferred_regions；不能只因现有候选清晰
就推断被盖范围没有入口。遮挡位于 Region 外，或该 Region 已能完整检查时不得延期。明确属于辅助内容、当前功能
内部控件或窗口管理的候选直接剔除，不得延期。
没有延期项或明确漏项时分别填空数组。应用内全局或顶级导航若会
切换其他主要功能内容，同样属于入口；当前已选中的无效果导航项不补。
"""


EXPLORE_ENTRY_PROMPT = """\
当前任务是 explore_entry：只处理 exploration_task 中精确 entry_id 对应的入口。先到达其来源页面并定位真实控件，再执行
一次安全尝试，观察真实结果、登记页面边，并恢复本任务造成的可逆状态。click.entry_id 表示本次实际点击的已登记控件，
不是当前任务标签。每次点击前先查看本轮“当前 Page 的既有探索”；若当前截图中的实际控件与其中某项的 Page、Region 和控件角色明确对应，
无论本次用于入口探索、导航、恢复还是关闭干扰，都填该项的精确 entry_id。只有确认没有对应的已登记入口时才留空；
不得把当前任务的 entry_id 绑定到另一个控件。

若 task 提供 equivalent_entry_candidates，只比较当前入口与这些共享 Region 内的候选。候选出现表示 Region 已由 Agent 显式
判为同一功能区，不是框架按名称或位置猜测。若可见控件角色、目标页面和最近真实结果一致，且当前截图没有显示结果依赖来源栈、
状态或上下文，应优先调用 reuse_entry_result 建立 infer 关系；仅位于不同 Page 不是重新点击的理由。Back、关闭、状态切换等
存在具体上下文依赖证据时才直接探索，并在本轮顶层 reason 中说清证据。不要从未提供的 ID 或全局名称猜测等价关系。

途中首次出现的新页面或真实跳转边可以先用 screen 最小登记，完整 Region/page_update 调查留给框架随后派发的 survey_page；
不要在当前入口任务里转去调查无关的已知功能。task.route 是框架给出的建议路线，你仍根据最新截图自行执行或选择更直接的可见路线。
Reviewer 已确认精确目标和点位、真实点击后没有出现入口结果时，在 previous_action.reason 中结合前后图说明最可能原因。
只有你判断证据已经足以结束该入口时，才将 failure_kind 判断为 temporarily_unavailable 或 not_interactive；框架会保存
该分类与原因并停止再次派发。若仍需在新状态继续当前入口，令 failure_kind=null 并选择下一动作。不要把已执行但未得到
入口结果的点击报告成页面或图不可达。只有在尚未执行精确目标前，路线或目标本身已被
明确证明无法到达或定位时，才用 finish_exploration 的 unreachable_evidence 提交当前 entry_id 和真实证据。
"""


REGION_EQUIVALENCE_REVIEW_PROMPT = """\
当前任务只复核一条新的共享 Region 关系，不执行 GUI 动作，也不调查其他 Region。
对照最新截图、pending_corrections 中的当前 Region，以及 known_region_candidates 中被引用旧 Region 的
component_signature 和 verified_entries，先判断两者的主要可见组件、组件角色与关键入口是否对应。
Region 是用于全局去重和入口身份复用的稳定功能组件身份，不表示页面中的位置或“主要内容区域”这个布局槽位。
“承载当前页面内容”“中心工作区”或“主视图容器”只描述布局槽位，不是可复用的功能角色。必须越过外层容器，比较
component_signature 列出的具体内部组件和关键入口功能。候选的具体入口若被服务不同功能的入口取代，或主要组件已换成
另一组控件，应保留为不同 Region；不能用相似控件外形或同类容器抵消该冲突。再问：若把候选 Region 已登记的入口身份和
已验证结果应用到当前 Region，是否仍准确？只有具体组件、入口语义和迁移结果都明确对应时才复用。动态数值、选中状态、
同类内容实例和绝对位置可以不同；主题相近或仍属于同一 Page 不能证明相同。
若判为相同，equivalence_reason 必须点名候选签名和当前截图中至少一个功能相同的具体内部组件或入口；只有 workspace、
container、structural role 或相同位置不能支持复用。

若组件确实对应，用 page_update 重新提交该 Region，沿用候选 canonical_name 和 region_ref，并在
equivalence_reason 中点明实际对应组件。若组件不同，保留有区分度的新名称、将 equivalent_to_region_ref
留空，并在 equivalence_reason 中说明关键组件冲突。重报该 Region 当前可见的 entries，action=null。
"""


STAGE_PROMPTS = {
    "identify_page": """\
当前阶段是 identify_page（确认页面身份）。只判断当前截图属于清晰的 known/new 页面，或在确实不确定时调用 page_identity。
完成条件是当前截图已绑定到一个页面；本阶段不登记 Region、不探索入口，也不预先点击下一阶段目标。
""",
    "review_identity": """\
当前阶段是 review_identity（复核 Page Identity 提案）。只根据当前截图和 specialist 证据提交 previous_tool_review。
接受后页面才会登记；拒绝或不确定时说明裁决，不预先执行页面调查或入口动作。
""",
    "record_regions": """\
当前阶段是 record_regions（建立页面结构）。页面身份已经确定；用一次 page_update 批量登记当前截图中可辨认的 Region，
并把当前已清楚可见的功能入口放进所属 Region 的 entries，由框架自动绑定。主要范围已看清的小型或静态 Region 可同轮直接 coverage_complete=true；
只有仍需滚动、展开或继续观察的 Region 留为 false，不要把所有 Region 机械拆成逐个调查轮次。不要执行已登记入口的功能。
若 task.reason 是 same_page_functional_surface_changed，这是一次增量调查：保留既有完成事实，只补充当前动作新显露或明显改变的功能 Region 和入口。
""",
    "review_region_equivalence": """\
当前阶段是 review_region_equivalence（复核共享 Region）。只解决 pending_corrections 指出的 Region
等价提案；完成条件是明确重报为同一共享 Region或独立新 Region。
""",
    "survey_region": """\
当前阶段是 survey_region（调查指定 Region）。只围绕 task.region 观察主要范围、把尚未登记的不同功能入口放进该 Region 的 entries，并在视觉上
确有需要时滚动或展开内容。认为主要范围已看完时提交 coverage_complete=true；false 不是必须继续滚动的命令。
若内容在容器边缘明显被截断或仍向外延续，先在本阶段对可能容器做一次低风险滚动观察，不要先报完成；没有可见的延续证据时不做额外查漏。
若局部事实为 distinct_frame_since_incomplete=false，说明该 Region 自上次明确 incomplete 后仍是同一字节帧；
它不能作为新的覆盖证据直接改成 complete，应先通过滚动、展开或其他观察得到不同视觉帧再判断。
同一截图中若其他小型 Region 的主要范围也已看清，可在同一 page_update 中一并登记或完成，无需等待框架逐个派发；
真实滚动可作用于承载该内容的 Region、外层页面或其他可见容器，不要求滚动容器与 Region 一一对应。
用 survey_memory 维护该 Region 的简短累计调查记忆：写实际语义锚点、连续滚动或展开轨迹、跳跃或不确定区间以及仍待
检查的方向；不要预设顶部/中部/底部或固定段数，也不要重复入口账本。每次滚动结算后结合旧记忆与新截图更新它。
若列表或瀑布流持续加载新的帖子、商品等内容实例，覆盖目标是发现不同质 Region 和功能入口类型，不是枚举所有内容实例。
滚动观察中若内容实例继续更换，但页面结构和不同质功能入口不再增加，可在 survey_memory 写明观察批次、重复结构和剩余
不确定项后报告主要范围完成；同质实例引用已登记代表或显式等价 occurrence，不要逐个创建任务。一次无变化或临时加载停顿
本身不能证明这类动态列表已经覆盖完成。
""",
    "route_to_page": """\
当前阶段是 route_to_page（回到待调查页面）。根据最新截图和已知页面关系逐步导航到 task.page；到达后准确报告页面身份，
完整 Region 调查留给下一阶段。task.route 只是路线建议，不能代替真实 GUI 动作。
""",
    "route_to_source": """\
当前阶段是 route_to_source（回到入口来源页）。只把当前界面导航到 task.page；途中真实出现的新页面或边可以最小登记，
但不调查无关功能。当前页确认等于来源页后，本阶段完成。
""",
    "locate_entry": """\
当前阶段是 locate_entry（定位并尝试派发入口）。只处理 task.entry_id 对应的 target：在来源 Region 中重新按最新截图定位，
执行一次安全尝试，并在下一轮结算真实结果。若目标当前不可见，留在来源页，通过滚动或与目标 Region 直接相关的局部
展开继续定位；不要仅因无关导航控件可见就离开来源页。Reviewer 已确认并执行的精确点击若没有出现入口结果，下一轮必须在
previous_action.reason 说明最可能原因。你判断该结果已经足以结束入口时，才将 failure_kind 判断为
temporarily_unavailable 或 not_interactive；仍需继续时保持 null 并选择下一动作。不要提交不可达证据。
点击的实际控件若与本轮“当前 Page 的既有探索”中某个已登记入口明确对应，即使它是导航、恢复、关闭干扰或顺路动作，
也绑定该入口的精确 entry_id；只有没有对应已登记入口时才留空。
""",
    "restore_state": """\
当前阶段是 restore_state（恢复本任务造成的可逆状态）。根据 temporary_states 和最新截图恢复原值；确认恢复后再离开或完成任务。
不要顺手探索其他入口。
""",
    "completion_ready": """\
当前阶段是 completion_ready（完成复核）。对照最新截图和当前页 Region/入口事实做最后检查：若截图仍显示未登记的 Region、
入口或明显被截断的连续内容，可补交 page_update 或做一次必要的滚动观察，框架会重新打开对应任务；不要把账本中已有 Region
换个近义名称重复登记。确无待办时调用 finish_exploration 提议完成。若框架返回缺口，下一轮按新阶段处理。
""",
}


SETTLEMENT_GATE_PROMPT = """\
本轮还必须先结算 pending_action：previous_action 只评价所附动作前图与最新图之间的这一次真实动作。若结算结果使当前阶段
完成或改变，框架会保存结果并在下一轮重建阶段；同轮附带的下一阶段动作不会执行。
"""


# General visual/evidence invariants only. The framework still does not classify
# UI by strings, styles, fixed scroll counts, or application-specific rules.
PROTOCOL_PROMPT += """
Scrolling or moving a viewport normally keeps the same Page. Do not invent a
new Page from content displacement alone. Judge Page continuity from the latest
visual organization, the natural-language graph, and the recent action context.
"""

SURVEY_PAGE_PROMPT += """
A function entry must be a currently visible, pointable interactive affordance
or have reliable interaction evidence. Do not turn static titles, content,
display values, or disabled controls into entries by inventing an action verb.
Reuse a verified Cross-Page entry during page survey only through the exact
equivalent_to_entry_id exposed on its shared Region; otherwise wait for the
corresponding explore_entry task and use reuse_entry_result. Equivalence is your
explicit semantic judgment, never a framework string match.
"""

STAGE_PROMPTS["route_to_page"] += """
If the current Page is not task.page, action=null is not progress: execute the
first visible route step or report a concrete blocker.
"""
STAGE_PROMPTS["route_to_source"] += """
If the current Page is not task.page, action=null is not progress: execute the
first visible route step or report a concrete blocker.
"""

SETTLEMENT_GATE_PROMPT += """
The activated control is fixed by pending_action and the independent Reviewer;
do not rename it from the landing Page. Judge only its result from the after
frame: a target-related toast, banner, or revealed content can verify
activation; staying on one Page does not by itself mean failure. Discovery has
no predicted destination: a coherent immediate transition belongs to the
Reviewer-bound target even when another entry shares the same landing Page.
The pending entry action has already executed. task.page is its before-action
source, not a Page where the after screenshot must remain. Settle the result
before routing back; do not reject a new landing merely because it differs from
task.page.
"""


def protocol_prompt_for(
    task_type: str,
    phase: str = "",
    *,
    has_pending_action: bool = False,
) -> str:
    """Return the current task and stage instructions only."""
    task_prompt = (
        REGION_EQUIVALENCE_REVIEW_PROMPT
        if str(phase or "").strip() == "review_region_equivalence"
        else
        SURVEY_PAGE_PROMPT
        if str(task_type or "survey_page") == "survey_page"
        else EXPLORE_ENTRY_PROMPT
    )
    stage_prompt = STAGE_PROMPTS.get(str(phase or "").strip(), "")
    settlement_prompt = SETTLEMENT_GATE_PROMPT if has_pending_action else ""
    return task_prompt + stage_prompt + settlement_prompt


def available_tool_catalog(*, pending_identity: bool) -> List[Dict[str, Any]]:
    return [dict(item) for item in TOOL_CATALOG]


@dataclass
class ToolEvidence:
    status: str
    data: Dict[str, Any]
    image_labels: List[str] = field(default_factory=list)
    images: List[bytes] = field(default_factory=list)


def _key(value: str) -> str:
    return " ".join(str(value or "").strip().casefold().split())


class NaturalExplorationMap:
    """Agent-authored semantic memory; stable framework graph IDs stay private."""

    def __init__(self) -> None:
        self.pages: Dict[str, Dict[str, Any]] = {}
        self.connections: List[Dict[str, Any]] = []
        self.record_errors: List[Dict[str, str]] = []
        self.current_page = ""
        self._images: Dict[str, bytes] = {}

    def _find_name(self, name: str) -> str:
        wanted = _key(name)
        for page_name in self.pages:
            if _key(page_name) == wanted:
                return page_name
        return ""

    def observe(
        self,
        *,
        name: str,
        summary: str,
        identity: str,
        matched_page_name: str,
        surface_kind: str,
        regions: Sequence[Dict[str, Any]],
        screenshot: bytes,
        commit_regions: bool = True,
    ) -> tuple[str, str]:
        canonical = ""
        issue = ""
        if identity == "known":
            canonical = self._find_name(matched_page_name)
            if not canonical:
                self.current_page = ""
                return str(name or "未确认页面").strip(), (
                    f"known page is not registered: {matched_page_name}")
        elif identity == "new":
            if self._find_name(name):
                self.current_page = ""
                return str(name or "未确认页面").strip(), (
                    "new page reuses an existing natural name; rename it or "
                    "mark it known")
            canonical = str(name).strip()
        elif identity == "uncertain":
            self.current_page = ""
            return str(name or "未确认页面").strip(), (
                "page identity remains uncertain; compare before registration")
        if not canonical:
            canonical = str(name or "未确认页面").strip()

        page = self.pages.setdefault(canonical, {
            "name": canonical,
            "internal_page_id": f"auto_page_{len(self.pages) + 1}",
            "summary": "",
            "surface_kind": "other",
            "identity_status": identity,
            "regions": {},
            "unreachable_evidence": [],
        })
        page.setdefault("internal_page_id", f"auto_page_{len(self.pages)}")
        page["summary"] = str(summary or page["summary"]).strip()[:500]
        page["surface_kind"] = str(surface_kind or "other").strip()
        page["identity_status"] = identity
        for raw_region in regions if commit_regions else ():
            region_name = str(raw_region.get("name") or "").strip()
            if not region_name:
                continue
            existing_name = next((item for item in page["regions"]
                                  if _key(item) == _key(region_name)), region_name)
            region = page["regions"].setdefault(existing_name, {
                "name": existing_name, "summary": "", "controls": [],
            })
            region["summary"] = str(
                raw_region.get("summary") or region["summary"]).strip()[:500]
            for control in raw_region.get("controls") or []:
                control_name = str(control or "").strip()[:160]
                if control_name and not any(
                        _key(item) == _key(control_name)
                        for item in region["controls"]):
                    region["controls"].append(control_name)
        self.current_page = canonical
        if screenshot:
            if canonical not in self._images:
                self._images[canonical] = screenshot
        return canonical, issue

    def connect(self, source: str, target: str, action: str, control: str) -> None:
        if not source or not target:
            return
        record = {
            "from": source,
            "via": control or action,
            "action": action,
            "to": target,
            "provenance": "observed",
        }
        existing = next((edge for edge in self.connections if all(
            edge.get(key) == record.get(key)
            for key in ("from", "via", "action", "to")
        )), None)
        if existing is None:
            self.connections.append(record)
        else:
            existing["provenance"] = "observed"

    def connect_inferred(
        self,
        source: str,
        target: str,
        control: str,
        *,
        entry_id: str,
        equivalent_to_entry_id: str,
        reason: str,
    ) -> None:
        """Persist only an Agent-declared equivalence relation as an infer edge."""
        if not source or not target:
            return
        if any(
            edge.get("from") == source
            and edge.get("to") == target
            and edge.get("via") == control
            for edge in self.connections
        ):
            return
        self.connections.append({
            "from": source,
            "via": control,
            "action": "CLICK",
            "to": target,
            "provenance": "agent_inferred_equivalence",
            "entry_id": entry_id,
            "equivalent_to_entry_id": equivalent_to_entry_id,
            "reason": str(reason or "")[:500],
        })

    def upsert_regions(
        self, page_name: str, regions: Sequence[Dict[str, Any]],
    ) -> List[str]:
        """Apply accepted Region deltas without replacing unrelated memory."""
        page = self._page(page_name)
        if page is None:
            return []
        updated: List[str] = []
        for raw_region in regions:
            region_name = str(
                raw_region.get("name") or raw_region.get("region_name") or ""
            ).strip()
            if not region_name:
                continue
            existing_name = next((
                item for item in page["regions"]
                if _key(item) == _key(region_name)
            ), region_name)
            region = page["regions"].setdefault(existing_name, {
                "name": existing_name,
                "summary": "",
                "controls": [],
                "scrollable": None,
                "observation_status": "partial",
            })
            region["summary"] = str(
                raw_region.get("summary") or region.get("summary") or ""
            ).strip()[:500]
            if raw_region.get("scrollable") is not None:
                region["scrollable"] = bool(raw_region["scrollable"])
            region["observation_status"] = "partial"
            known = {_key(item) for item in region.get("controls") or []}
            for raw_control in raw_region.get("controls") or []:
                control = str(raw_control or "").strip()[:160]
                if control and _key(control) not in known:
                    known.add(_key(control))
                    region.setdefault("controls", []).append(control)
            updated.append(region["name"])
        return updated

    def prompt_view(self) -> Dict[str, Any]:
        return {
            "current_page": self.current_page,
            "pages": [{
                "name": page["name"],
                "summary": page["summary"],
                "surface_kind": page["surface_kind"],
                "identity_status": page["identity_status"],
            } for page in self.pages.values()],
            "connections": list(self.connections),
            "record_errors": list(self.record_errors[-20:]),
        }

    def canonical_page_name(self, requested: str) -> str:
        """Return the registered natural page name, or an empty string."""
        return self._find_name(requested)

    def neighboring_connections(self, requested: str) -> List[Dict[str, str]]:
        """Return the small local graph around one registered page."""
        page_name = self._find_name(requested)
        if not page_name:
            return []
        return [
            dict(edge) for edge in self.connections
            if edge.get("from") == page_name or edge.get("to") == page_name
        ]

    def record_unreachable_evidence(
        self, records: Sequence[Dict[str, Any]],
    ) -> List[str]:
        """Attach model-provided debug evidence to its declared page owner."""
        issues: List[str] = []
        for raw in records:
            page_name = self._find_name(str(raw.get("page_name") or ""))
            if not page_name:
                issues.append(
                    "unreachable evidence references an unregistered page: "
                    f"{str(raw.get('page_name') or '<empty>')[:160]}"
                )
                continue
            record = {
                "page_name": page_name,
                "entry_id": str(raw.get("entry_id") or "").strip()[:80],
                "subject": str(raw.get("subject") or "").strip()[:200],
                "evidence": str(raw.get("evidence") or "").strip()[:500],
            }
            page = self.pages[page_name]
            stored = page.setdefault("unreachable_evidence", [])
            if record not in stored:
                stored.append(record)
        return issues

    def serializable(self) -> Dict[str, Any]:
        return {
            "schema": "gui_rewalk.autonomous_natural_map.v1",
            **self.prompt_view(),
            "page_details": [{
                **{key: value for key, value in page.items() if key != "regions"},
                "regions": list(page["regions"].values()),
            } for page in self.pages.values()],
        }

    @classmethod
    def from_output(
        cls,
        output_root: str,
        graph: Any = None,
    ) -> "NaturalExplorationMap":
        restored = cls()
        path = os.path.join(output_root, "autonomous_natural_map.json")
        payload: Dict[str, Any] = {}
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as stream:
                loaded = json.load(stream)
            if isinstance(loaded, dict):
                payload = loaded
        details = payload.get("page_details") or []
        for raw in details:
            if not isinstance(raw, Mapping):
                continue
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            page = {
                key: value for key, value in raw.items() if key != "regions"
            }
            page.setdefault("internal_page_id", f"auto_page_{len(restored.pages) + 1}")
            page.setdefault("summary", "")
            page.setdefault("surface_kind", "other")
            page.setdefault("identity_status", "known")
            page.setdefault("unreachable_evidence", [])
            page["regions"] = {}
            for region_raw in raw.get("regions") or []:
                if not isinstance(region_raw, Mapping):
                    continue
                region_name = str(region_raw.get("name") or "").strip()
                if region_name:
                    page["regions"][region_name] = dict(region_raw)
            restored.pages[name] = page
        if not restored.pages and graph is not None:
            for _state_id, node in graph.graph.nodes(data=True):
                name = str(node.get("page_name") or "").strip()
                if not name or name in restored.pages:
                    continue
                restored.pages[name] = {
                    "name": name,
                    "internal_page_id": str(
                        node.get("page_id") or f"auto_page_{len(restored.pages) + 1}"),
                    "summary": str(
                        (node.get("observed_facts") or {}).get("summary") or ""),
                    "surface_kind": "other",
                    "identity_status": "known",
                    "regions": {},
                    "unreachable_evidence": [],
                }
        restored.connections = [
            dict(item) for item in payload.get("connections") or []
            if isinstance(item, Mapping)
        ]
        restored.record_errors = [
            dict(item) for item in payload.get("record_errors") or []
            if isinstance(item, Mapping)
        ]
        restored.current_page = ""
        if graph is not None:
            for _state_id, node in graph.graph.nodes(data=True):
                name = str(node.get("page_name") or "").strip()
                screenshot_path = str(
                    node.get("screenshot_path") or "").strip()
                if not name or name in restored._images or not screenshot_path:
                    continue
                candidate = (
                    screenshot_path if os.path.isabs(screenshot_path)
                    else os.path.join(output_root, screenshot_path)
                )
                if os.path.isfile(candidate):
                    with open(candidate, "rb") as stream:
                        restored._images[name] = stream.read()
        return restored

    def _page(self, requested: str) -> Dict[str, Any] | None:
        name = self._find_name(requested)
        return self.pages.get(name) if name else None

    def page_id(self, requested: str) -> str:
        page = self._page(requested)
        return str((page or {}).get("internal_page_id") or "")

    def _route(
        self, target_name: str, *, source_name: str = "",
    ) -> List[Dict[str, str]]:
        target = self._find_name(target_name)
        source = self._find_name(source_name or self.current_page)
        if not source or not target:
            return []
        queue = deque([(source, [])])
        visited = {source}
        while queue:
            page, path = queue.popleft()
            if page == target:
                return path
            for edge in self.connections:
                if edge["from"] != page or edge["to"] in visited:
                    continue
                visited.add(edge["to"])
                queue.append((edge["to"], path + [edge]))
        return []

    def route_hint(self, target_name: str) -> List[Dict[str, str]]:
        """Return a compact advisory route from the currently bound page."""
        return [dict(step) for step in self._route(target_name)]

    def call_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
        current_screenshot: bytes,
        *,
        page_identity_resolver: Any = None,
        identity_feedback: Optional[Dict[str, str]] = None,
        page_identity_context: Optional[Dict[str, Any]] = None,
    ) -> ToolEvidence:
        if name == "report_record_error":
            record = {
                "kind": str(arguments["kind"]).strip(),
                "subject": str(arguments["subject"]).strip()[:200],
                "observed_problem": str(
                    arguments["observed_problem"]).strip()[:500],
                "proposed_correction": str(
                    arguments.get("proposed_correction") or "").strip()[:500],
            }
            record["feedback"] = (
                f"账本未修改：{record['subject']} 的 {record['kind']} 争议已进入调试记录；"
                "继续决策时仍以当前账本为准。"
            )
            self.record_errors.append(record)
            return ToolEvidence("reported", dict(record))
        if name == "page_identity":
            return self._page_identity(
                arguments,
                current_screenshot,
                resolver=page_identity_resolver,
                identity_feedback=identity_feedback,
                arrival_context=page_identity_context,
            )
        return ToolEvidence(
            "unknown_tool", {
                "known_tools": sorted(MAP_TOOL_NAMES),
            })

    def _page_identity(
        self,
        arguments: Dict[str, Any],
        current_screenshot: bytes,
        *,
        resolver: Any,
        identity_feedback: Optional[Dict[str, str]],
        arrival_context: Optional[Dict[str, Any]],
    ) -> ToolEvidence:
        suspected = arguments.get("suspected_pages")
        proposed_name = str(arguments.get("proposed_new_name") or "").strip()
        reason = str(arguments.get("reason") or "").strip()
        if not isinstance(suspected, list) or not all(
                isinstance(item, str) for item in suspected):
            return ToolEvidence("invalid_arguments", {
                "reason": "suspected_pages must be an array of page names",
            })
        requested_names: List[str] = []
        for raw_name in suspected:
            canonical = self._find_name(raw_name)
            if canonical and canonical not in requested_names:
                requested_names.append(canonical)
        if not requested_names:
            requested_names = list(self.pages)
        candidates = []
        for page_name in requested_names:
            page = self.pages[page_name]
            candidates.append({
                "page_name": page_name,
                "summary": page["summary"],
                "surface_kind": page["surface_kind"],
                "regions": [{
                    "name": region["name"],
                    "summary": region["summary"],
                } for region in page["regions"].values()],
                "representative_screenshot": self._images.get(page_name, b""),
            })
        request = {
            "specialist_prompt": PAGE_IDENTITY_SPECIALIST_PROMPT,
            "current_screenshot": current_screenshot,
            "suspected_pages": list(suspected),
            "proposed_new_name": proposed_name,
            "reason": reason,
            "registered_pages": candidates,
            "registered_page_count": len(self.pages),
            "arrival_context": dict(arrival_context or {}),
            "previous_tool_feedback": dict(identity_feedback or {}),
        }
        if not callable(resolver):
            raw_result: Any = {
                "status": "uncertain",
                "summary": "Page identity was not evaluated.",
                "surface_kind": "other",
                "supporting_evidence": [],
                "conflicting_evidence": [],
                "checked_candidates": requested_names,
                "reason": (
                    "page identity resolver is not configured; no model was called"
                ),
            }
        else:
            try:
                raw_result = resolver(request)
            except Exception as exc:
                raw_result = {
                    "status": "uncertain",
                    "reason": f"page identity resolver failed: {str(exc)[:300]}",
                }
        if not isinstance(raw_result, dict):
            raw_result = {
                "status": "uncertain",
                "reason": "page identity resolver returned a non-object result",
            }
        if not str(raw_result.get("reason") or "").strip():
            raw_result = {
                **raw_result,
                "status": "uncertain",
                "matched_page_name": "",
                "page_name": "",
                "reason": "page identity resolver returned no non-empty reason",
            }
        status = str(
            raw_result.get("status") or raw_result.get("decision") or ""
        ).strip().casefold()
        if status not in {"known", "new", "uncertain"}:
            status = "uncertain"
            raw_result = {
                **raw_result,
                "reason": "page identity resolver returned an invalid status",
            }
        matched_name = str(
            raw_result.get("matched_page_name")
            or raw_result.get("page_name")
            or ""
        ).strip()
        if status == "known":
            canonical = self._find_name(matched_name)
            if not canonical:
                status = "uncertain"
                matched_name = ""
                raw_result = {
                    **raw_result,
                    "reason": "known result did not name a registered page",
                }
            else:
                matched_name = canonical
        elif status == "new":
            matched_name = str(
                raw_result.get("page_name") or proposed_name
            ).strip()
            if not matched_name or self._find_name(matched_name):
                status = "uncertain"
                matched_name = ""
                raw_result = {
                    **raw_result,
                    "reason": (
                        "new result requires a non-empty unregistered page name"
                    ),
                }
        else:
            matched_name = ""

        def _evidence_list(key: str) -> List[str]:
            value = raw_result.get(key)
            if not isinstance(value, list):
                return []
            return [str(item).strip()[:300] for item in value[:20]
                    if str(item).strip()]

        checked = raw_result.get("checked_candidates")
        if not isinstance(checked, list):
            checked = requested_names
        checked_names = [str(item).strip()[:160] for item in checked[:40]]
        data = {
            "page_name": matched_name,
            "matched_page_name": matched_name if status == "known" else "",
            "surface_kind": str(
                raw_result.get("surface_kind") or "other"
            ).strip().casefold(),
            "summary": str(raw_result.get("summary") or "").strip()[:500],
            "supporting_evidence": _evidence_list("supporting_evidence"),
            "conflicting_evidence": _evidence_list("conflicting_evidence"),
            "checked_candidates": checked_names,
            "reason": str(raw_result.get("reason") or "").strip()[:500],
        }
        if data["surface_kind"] not in {
                "page", "dialog", "menu", "drawer", "other"}:
            data["surface_kind"] = "other"
        return ToolEvidence(status, data)

    def save(self, output_root: str) -> None:
        path = os.path.join(output_root, "autonomous_natural_map.json")
        os.makedirs(output_root, exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(self.serializable(), stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
