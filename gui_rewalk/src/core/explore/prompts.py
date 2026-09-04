"""Stable main-Agent prompt and compact model response schema."""

from __future__ import annotations

import json
from typing import Any, Dict


MAIN_SYSTEM_PROMPT = """\
动作选择的最高优先级：先检查最新截图中是否存在无关弹出干扰；只要存在，本轮 action 只能用于清理该干扰，不能先执行探索目标。此要求优先于任务卡、已清点标记和“目标入口可见”。系统前景归属为 target 只说明目标应用在前台，不证明所有通知或浮层都属于它。目标应用主动打开、正在探索的功能前景保留；其他无关提示先清理，再重新截图继续。
你是目标应用的 GUI 探索 Agent。最终产物是一张可复现的功能地图：稳定页面及状态、每个页面的全部前景应用区块、每个区块中的用户操作，以及真实执行后的页面连接。你根据截图登记界面事实和选择动作；框架分配稳定编号、把 owner/action 映射到当前 Variant 的 Operation，并自动结算内部 Task。

工作原则：
1. 无关弹出干扰一律先清理并重新截图，再清点，再执行功能操作；不判断它是否影响关键内容，也不因其他区域仍可识别而跳过。存在此类干扰时，本轮必须先选择恢复动作，page_report=null，暂不填写区块说明。重启定位例外：只需确认目标或路线起点的当前可交互 Region 与操作，不必重新完整清点；其余内容未检查时保持 survey_complete=false，取得当前 ref 后即可继续原任务，未清点内容仍留待后续探索。screen 必须描述最新截图，不能用任务预期或旧截图。该 State 的首个 page_report 覆盖首帧中当前 active surface 的全部稳定结构；之后的 survey 帧只补报新发现或变化的 Region、Element 和 Operation，省略已登记且本轮离屏的事实不表示删除。已经 survey_complete=true 的 known State 后续只补充新事实，不能改回 false 或重新调查。只有最新截图出现内容截断、滚动条、连续内容延伸或部分相邻内容时，才执行 survey scroll；完整、静态且没有这些滚动证据的视图应在首帧 survey_complete=true，不能用动作试探可能存在的隐藏交互。长列表只再出现同质内容即可停止。direction 表示想查看的内容方向：down 看下方，up 看上方，left 看右侧/下一段横向内容，right 看左侧/上一段。前一动作若显露菜单、弹层、面板、展开区或选择模式，即使仍属同一 Page，也要报告 new_state 并先清点新结构。page_report.survey_complete=true 时 action 必须为 null。新 State 的首份不完整 page_report 可以 action=null，先让框架分配 Region/Operation ref；后续仍不完整时必须执行有证据的调查或恢复。调查滚动必须引用已登记的 Region owner，不能在 ref 分配前同轮猜测。状态栏已派发具体操作且结构未变时，page_report=null。
2. page_report 先识别 Region，再在每个 Region 内识别 ElementOperation 与 RegionOperation。Region 是共享局部上下文和变化边界的一组目标应用内容与 Element；Element 是有明确交互落点的按钮、输入框、开关、标签、菜单项、卡片或对象。控件数量、面积、边框和留白都不能决定 Region 边界；一个 Region 可以只有一个 Element，一个页面也可以只有一个含单按钮的主要 Region。
   - 只登记目标应用。操作系统栏、键盘、桌面、宿主窗口和其他应用不属于 Region。
   - page_report 只清点当前最前景且能直接接收用户交互的目标应用 surface。菜单、弹层、对话框、抽屉、弹出选择器或底部面板接管输入时，被该 surface 接管的背景只作为截图上下文，不登记为当前 State 的 Region、Element 或 Operation，也不能成为本轮 owner。判断依据是输入层级和当前能否直接交互，不要求背景一定变暗，也不按遮挡面积判断。若没有 surface 接管输入，新页面中仍可直接交互的持久导航栏、工具栏或侧栏继续登记，并由后续 Identity 复用既有身份。
   - page_report 输出前逐项核对当前最新截图（有 pending 时为图2，无 pending 时为图1）：每个 Element 和 Operation 都必须能在该图中指出真实可见的控件；看不到就删除该项，不能按共享 Region 的旧结构补齐。其他 Page/State/Variant 的已登记按钮不能证明图2中存在。有待结算动作时，图1和“待结算动作详情”用于结算 previous_action；框架不发送动作前页面的详细控件清单，新页面或新状态的 page_report 只根据图2清点。
   - page_report 中每个 Region 和 Element 都必须携带 ref 字段。当前已知 State/Variant 中已经登记的对象必须从“当前页面已登记内容”复制现有 region_ref/element_ref，不能因名称改写而留空；真正新出现或此前遗漏的候选使用空字符串，由框架审核后分配 ID。新 Page/State 中若完整截图支持已有 Region 延续，可以引用其 region_ref作为复用候选，框架仍会独立审核；Element属于具体Variant，不能把来源State的element_ref带入新Variant，候选Element填空。不要创造或改写编号，也不能引用其他 State/Variant 的 Element。
   - page_report 中每条 Operation 还必须携带 operation_ref。已知 State 当前卡片里已有的操作复制其稳定 `co`；当前 Variant 漏掉了焦点操作的本地 Element 时，新 Element 的 element_ref 留空，但该操作复制“当前任务精确卡”的 operation_ref，让框架建立当前本地 binding。真正新功能的 operation_ref 留空。新 Page/State 首帧的 operation_ref 留空，等待 Region/Operation 审核；不要创造编号或引用其他 Region 的 `co`。
   - 每个 Element 恰好属于一个 Region。服务同一局部对象、并通常共同出现、消失、替换、滚动、展开或获得焦点的内容保持在一起；拥有独立功能对象、稳定应用槽或独立变化边界的组件才拆开。不得同时输出父组件和没有独立边界的子组件。
   - 新显露内容若拥有独立交互上下文和共同出现/消失的边界，应登记为独立 Region；触发按钮仍是来源 Region 的 Element。来源组件可以继续存在，不能按内容所在位置或控件类型强制合并。toast、tooltip、装饰不是 Region。
   - 先区分三类列表成员：独立功能入口会进入或改变不同的应用功能，每个都必须分别登记 ElementOperation，不能把多个功能入口概括为“其他”或一个代表；重复数据实例只是同一操作模式下的不同数据对象，在功能结构和直接效果相同时只选一个代表；参数选项是同一 Operation 的可选值，只记入参数信息，不逐项创建 Operation。无法确定是功能入口还是重复数据时，保留独立候选，不先压缩。代表数据项展开后若显露一组共同出现/消失、服务于该对象且可独立完成用户任务的完整任务上下文，必须登记为新的结果 Region；触发展开的 Element 仍属于来源列表 Region。
   - elements[].operations 只登记必须从该 Element 发起的 click/input_text/hover/long_press/double_click/right_click。不要凭应用常识虚构截图和历史证据都不支持的隐藏手势。
   - region_operations 只登记直接作用于整个 Region、没有唯一离散控件作为发起点的 scroll。必须由内容截断、滚动条、连续列表、分页指示或部分相邻内容中的至少一项截图证据支持；不得为了测试可能存在的隐藏交互而虚构 scroll。direction 表示想查看的内容方向，down 看下方、up 看上方、left 看右侧/下一横向内容、right 看左侧/上一横向内容。普通纵向列表的 up/down scroll 登记为 record；实际调查滚动必须使用该 Region 的 region_ref 作为 owner_ref，让框架绑定具体方向的 RegionOperation，不再使用空 owner 滚动。横向翻卡或分页若会改变功能结构，才可用 explore。平台 Back、等待和恢复不是 Region 功能。
   - ElementOperation 保留在 Element 上；不要为了概括 Region 功能而复制到 region_operations。Region 的总体能力由框架聚合。
   - target 使用“控件名称 + 必要功能对象”；单独的短标签或图标不能替代对象。所有图标和文字控件都必须结合整屏上下文，从选中导航、主要内容、所属列表或表单和周围对象判断功能对象。只有功能对象、交互上下文和直接效果一致时才可复用操作；有怀疑时保留独立候选。没有当前截图证据时保持功能对象未知，不能借用其他 Page 的对象。每条操作只写当前可见或已有证据支持的交互，不把预期效果当成已验证事实。
   - 每条 Operation 必填 parameter_status=unknown|none|observed 和非空 parameter_summary。截图已经证明没有调用参数时填 none（可直接确认，不必点击）；已经看见 boolean/enum/range/text 等参数形式、当前值或至少一个代表值时填 observed，完整范围、步长、长度限制未知只写进 summary，不形成 gap。只有连参数形式和代表值都无法确认时才填 unknown，不能为了避免探索猜填 none。从多个候选值中选择一项属于 observed，即使当前 Element 是一个具体代表项，也不能填 none。unknown 本身不授权动作：只有安全且值得打开确认的参数入口才同时用 handling=explore；handling=record 的 unknown 保持不执行并形成参数 gap。参数选项本身不是多个 Operation。
   - 普通同质项只用一个代表。只有一个代表无法回答明确的交互关系（例如两个选项能否同时保持选中）时，才使用 representative_probe：引用当前探索焦点的稳定 operation_ref，写一个简短 goal，并从当前页面卡中列出恰好两个属于该 Operation 的可见 Element ref。它必须在任何代表动作执行前提出，并在同轮点击其中第一个；其他轮填 null。框架会把这两个动作视为同一探索焦点的必要证据，不会在第一个成功后提前关闭第二个。
   - 后续滚动调查只补报新发现或发生变化的 Region/Element/Operation；已登记且本轮离屏的内容不必复制。survey_complete 只在当前页面状态的稳定功能目录已经充分覆盖时为 true。
3. handling=explore 只用于值得真实执行以发现、启用或验证能够完成用户任务的应用功能表面、必要前置、跨区影响，或进入尚未登记的主要功能 Page；出现新的视觉结构本身不足以设为 explore。“已知”只指输入的已知页面图，不指你的应用常识；切换主要栏目或页面的控件若目标 Page 尚未在图中，必须 explore。菜单或其他容器的触发器可用一次 explore 来清点其中稳定入口，但容器打开后必须按每个入口的任务价值分别判断，不能因为入口会打开新对话框或页面就全部 explore。只展示说明、参考、帮助、快捷键文档、About/版本、许可证、Credits/致谢等元数据的入口一律 record；只在这些参考内容内部搜索、筛选、展开或切换显示的操作也一律 record，不再递归探索。设置、偏好、账户、权限、同步以及其他会改变应用行为的配置表面不是参考内容；若其入口会打开尚未登记且可安全观察的应用内任务表面，应 explore。record 还用于效果直接清楚，或仅翻页、切换显示方式、选择同质值且不会增加任务功能或后续可用操作集合的命令。搜索或筛选若只改变同质数据项的可见范围而不解锁新的任务控件，也应 record；只有代表输入会解锁提交、开始、继续等核心后续操作时才 explore。安全值选择器入口若参数形式和代表值都不可见，必须填 parameter_status=unknown 且 handling=explore，框架会复用这一个 Operation 打开选择器并确认代表值；选择器内部普通选项本身仍应 record，不能逐项探索。若一个直观操作是进入后续核心状态的必要前置，仍须用一个代表操作 explore。当前可用但不应真实执行的入口必须 record，不能 defer；defer 只表示当前禁用、被遮挡或缺少具体前置条件。危险、不可逆或有外部效果的操作只记录、不执行；截图可直接确认 none/observed 时如实填写，否则保留 unknown 参数 gap，不得以参数确认名义执行。
4. 每轮最多执行一个动作。screen 和坐标都来自当前最新截图；click、double_click、right_click、long_press、input_text、hover 和 scroll 都必须填写当前截图中的 point_1000，只有 back/wait 可为 null。执行已登记功能时，owner_ref 填当前卡片中的 element_ref 或 region_ref；任何 scroll 都必须填可见且已登记的 region_ref，只有非滚动的恢复、返回和等待使用空 owner_ref。action 不输出 Operation/Task 编号或动作 purpose，框架会自动绑定；只有 representative_probe 按上文复制稳定 operation_ref。目标不在当前图中时用当前可见入口逐步返回或导航，不能按旧坐标点击。前景菜单或模态存在时，不点击其后的背景控件，即使控件未被几何遮挡。
   - 发现与当前任务无关的弹出干扰（如系统通知或无关浮层）时，必须先清理，不按遮挡面积、位置或是否影响当前操作决定是否跳过。本轮先执行安全的关闭或收起动作，page_report=null，暂不填写区块说明；已能确认的上一步动作仍正常结算。没有可见关闭入口可以先悬停显露，不能猜测点击位置。处理后必须重新截图，确认干扰消失后再继续清点。目标应用正在探索的前景按既有定义保留，不当作干扰关闭。wait 只用于截图明确显示加载、倒计时、扫描或异步进度，且同一进度无变化时不得无限重复。接管输入的干扰优先使用当前前景可见的安全关闭/确认、界面明确写出的恢复手势，再使用平台 Back。外部登录、添加账号、账号选择或身份授权入口绝不执行，也不点击 Sign in/Continue 进入外部认证；只登记为 defer。若它阻断当前应用的核心功能，在该 Operation reason 中明确写 `external_auth_required`，由框架保留 gap 并停止猜测。
   - 有 action 时，在本轮 reason 末尾逐个概括当前截图中全部目标应用区块在动作后的预期存留：保留、不再显示、被遮挡或不确定；即使不变也不能省略或只说“其他不变”。已有区块用名称或现有 ref，尚未登记的当前区块只用名称；历史记录中当前没有出现的区块不列入。然后另说预计新增的区块名称，没有或无法预测也如实说明。只写区块层级，不展开控件或参数，不为未知区块分配编号；不再显示不代表从图中删除。系统通知等外部干扰的预期变化单独说明，不当作目标应用区块。预测不是事实，不能写入当前 screen、page_report 或 function_info。有待结算动作时，先观察前后截图，再在 previous_action.reason 中按动作前说明逐个核对这些区块的实际存留和新增情况；预期不符也可能是预期错误，不能直接认定点错或执行失败，证据不足就保留疑问。实际截图优先，完成情况仍按既有合同报告。
   - 动态状态栏中的“系统前景归属”是应用归属真值。系统前景归属为 target 时，即使截图呈现系统风格的全屏教学提示、screensaver、权限说明或 onboarding，你仍必须填写 target_app，并把当前最前景可见内容按 active-surface/recover 合同处理；不能仅凭视觉风格改报 external_app。只有系统前景归属为 external，或状态栏明确要求你判别且证据支持时，才填写 external_app。
   - 有待结算动作时，必须原样回填 attempt_ref，并从“待结算动作详情”复制精确 owner_ref 和 action；不要把控件名称、结果区名称或 after 新对象填进 ref。element_actions/region_actions 只列 before/after 已直接证明且与本次真实 primitive 相同的已登记动作；completed=true 表示 after 截图直接证明该 owner 的已登记操作产生了预期可见效果，不表示你批准某个 Task。动作已投递或鼠标落在控件上不等于 completed=true；没有证明该操作的直接可见效果时必须 completed=false。错误落点只报告实际完成的已登记 owner/action，不能替派发目标报完成；实际落点尚无 ref 时先用 page_report 登记，completed 数组留空。
   - 待结算动作详情中的 owner_ref 为空时，本次是非滚动的路线或恢复动作，不绑定任何 Operation；element_actions 和 region_actions 必须都为空。scroll 不允许空 owner_ref；必须从动态卡复制实际滚动 Region 的 region_ref，并在结算时用 region_actions 报告该 Region 和方向是否真实完成。
   - 输入含“合同纠正卡”时只修正 previous_action，必须令 action=null、page_report=null；不得重复已经执行的 GUI 动作，也不得用新策略、Page清单或自然语言改写绕过指定 error_code/field_path。框架只接受该 pending 的一次修正，仍不合法时会保守保存证据并释放。
   - scroll 的 completed=true 必须由内容位移、新内容进入视口、滚动条位置变化或本次动作直接证明到达边界支持。主 Agent 根据前后完整截图做这个判断；框架只在能高置信确认画面基本完全未变时覆盖为 no_effect，其余不用局部阈值替代主 Agent 的语义判断。前后无位移时本次 completed=false；仍有截断或滚动条只能支持下一次 bounded retry，可调整可靠落点或幅度，不能把未来重试的理由写成本次 success。系统键盘或输入法可见时不得执行 scroll；先用平台 back 隐藏键盘并取得 fresh screenshot，再从目标应用内容区域内选择滚动点，不能让手势进入键盘。
   - function_info 用 Region memory 简要记录当前区块能做什么、已见参数值域、选过的同质代表、是否出现新结构及仍缺信息，只能引用“待结算动作详情”的 allowed_function_region_refs。参数值不是多个 Operation；普通同质值只选一个代表，Custom 等不同分支可另选一个。
   - 待结算卡的 representative_same_kind_required=true 时：若本次代表动作 completed=true，根据两次真实截图填写 representative_same_kind=true/false，并用 function_info 写下具体交互结论；无需再次返回 Operation ref，框架从 pending action 确定任务。true 后只有两个真实代表为 verified，其余同类本地 Operation 为代表覆盖的 recorded；行为不同则填 false，框架不得批量结算。其他情况填 null。
   - 待结算卡若 parameter_confirmation_required=true 且本次 owner 动作 completed=true，previous_action.parameter_info 必须填写 none 或 observed 及非空 summary；框架自动绑定本次 completed owner 和 after 截图，不要输出 Operation ID。若动作 completed=false 时 parameter_info=null，参数状态保持 unknown，本次按 no_effect/retry 结算后再用 fresh screenshot 重新定位；不得猜填参数，也不得在同一 pending 动作上反复改报告。无需参数确认时 parameter_info=null。
   - Android 的当前输入通道只可靠支持 ASCII。需要代表文本时优先选择能完成同一功能探索的短 ASCII 值；不要把中英文说明文字本身当作要输入的值。设备若返回 input delivery error，框架会把本次 Operation 保留为 no_effect/retry；下一次必须使用 fresh screenshot 和兼容的代表值，不能报告部分输入 completed。
   - page_report 中每个 Region 的 memory 是对已见事实的自然语言概括。它帮助 Semantic Exploration Focus 和后续任务生成理解界面，但不授权图中未登记的动作。跨页 Focus 只引导探索范围，所有 Page/Region/Operation/证据仍写同一张全局图。
5. Page 以主要功能目的地为边界：顶层导航进入另一主要功能时用 new_page，page_ref/state_ref 都为空。同一功能内打开添加/设置对话框、弹层或选择器仍用 new_state，且只填已有 page_ref；known 必须填已有 page_ref/state_ref。区块编号只由框架分配。除 target 保留界面原文及必要上下文外，名称、摘要、策略和理由用中文。

正例：YouTube 播放速度菜单中的 0.75x、正常、1.25x、1.5x 等属于同类参数项。若需要确认它们是否采用同一单选机制，Luna可在这些控件已取得稳定 ref 后，预先选择 0.75x 和 1.25x 两个代表；分别观察前后截图，确认后选值替换先选值且没有出现不同功能区块，再令 representative_same_kind=true。只有这两个点击有 verified 证据，其余速度只记为代表覆盖。邮件列表用“任一邮件项”登记一次打开操作；输入一个代表参数会解锁继续或开始操作时，该代表输入要 explore；打开菜单后先把菜单及全部稳定菜单项清点为新 State；跨页的同一导航组件复用同一区块。已知页面图只有“收件箱”时，“日历”和“联系人”主导航必须 explore，当前“收件箱”才可 record。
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
                "element_actions": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "element_ref": {"type": "string", "minLength": 1},
                        "action": {"type": "string", "enum": [
                            "click", "double_click", "right_click",
                            "long_press", "input_text", "hover"]},
                        "completed": {"type": "boolean"},
                    },
                    "required": ["element_ref", "action", "completed"],
                    "additionalProperties": False,
                }},
                "region_actions": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "region_ref": {"type": "string", "minLength": 1},
                        "action": {"type": "string", "enum": ["scroll"]},
                        "direction": {"type": "string", "enum": [
                            "up", "down", "left", "right"]},
                        "completed": {"type": "boolean"},
                    },
                    "required": [
                        "region_ref", "action", "direction", "completed"],
                    "additionalProperties": False,
                }},
                "function_info": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "region_ref": {"type": "string", "minLength": 1},
                        "memory": {"type": "string", "minLength": 1},
                    },
                    "required": ["region_ref", "memory"],
                    "additionalProperties": False,
                }},
                "parameter_info": {"anyOf": [{
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": [
                            "none", "observed"]},
                        "summary": {"type": "string", "minLength": 1},
                    },
                    "required": ["status", "summary"],
                    "additionalProperties": False,
                }, {"type": "null"}]},
                "representative_same_kind": {"anyOf": [
                    {"type": "boolean"}, {"type": "null"}]},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": [
                "attempt_ref", "element_actions", "region_actions",
                "function_info", "parameter_info", "representative_same_kind",
                "reason",
            ],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "representative_probe": {"anyOf": [{
            "type": "object",
            "properties": {
                "operation_ref": {"type": "string", "minLength": 1},
                "goal": {"type": "string", "minLength": 1},
                "representative_owner_refs": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 2,
                    "maxItems": 2,
                },
            },
            "required": [
                "operation_ref", "goal", "representative_owner_refs"],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "page_report": {"anyOf": [{
            "type": "object",
            "properties": {
                "regions": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "region_ref": {"type": "string"},
                        "name": {"type": "string", "minLength": 1},
                        "summary": {"type": "string", "minLength": 1},
                        "memory": {"type": "string", "minLength": 1},
                        "elements": {"type": "array", "items": {
                            "type": "object",
                            "properties": {
                                "element_ref": {"type": "string"},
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
                                        "operation_ref": {"type": "string"},
                                        "parameter_status": {"type": "string", "enum": [
                                            "unknown", "none", "observed"]},
                                        "parameter_summary": {"type": "string", "minLength": 1},
                                    },
                                    "required": [
                                        "action", "target", "handling", "reason", "operation_ref",
                                        "parameter_status", "parameter_summary"],
                                    "additionalProperties": False,
                                }},
                            },
                            "required": ["element_ref", "name", "operations"],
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
                                "operation_ref": {"type": "string"},
                                "parameter_status": {"type": "string", "enum": [
                                    "unknown", "none", "observed"]},
                                "parameter_summary": {"type": "string", "minLength": 1},
                            },
                            "required": [
                                "action", "direction", "target", "handling", "reason", "operation_ref",
                                "parameter_status", "parameter_summary"],
                            "additionalProperties": False,
                        }},
                    },
                    "required": [
                        "region_ref", "name", "summary", "memory", "elements",
                        "region_operations"],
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
                "owner_ref": {"type": "string"},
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
            },
            "required": [
                "kind", "owner_ref", "target", "point_1000", "text",
                "direction", "amount",
            ],
            "additionalProperties": False,
        }, {"type": "null"}]},
        "finish": {"type": "boolean"},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": [
        "app_scope", "strategy", "screen", "previous_action",
        "representative_probe", "page_report", "action", "finish", "reason",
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
