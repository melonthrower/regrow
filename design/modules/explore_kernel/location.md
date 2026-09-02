# 位置与页面状态

## 问题

每轮先回答两件事：当前画面是否仍属于目标应用；若属于，它是哪个稳定功能页面和哪个会改变后续操作的状态。
页面身份错误会污染后续全部区块、操作和图边，因此本模块先于页面清点运行。

## 输入和输出

- `scope.py` 读取 Android 前台任务归属或本次桌面运行绑定的窗口归属，只返回 `target / external / unknown`。
- `unknown` 会进入主 Agent 当前轮的状态栏，由主 Agent根据截图判断；不会因最近动作类型硬放行。
- `external` 由框架恢复目标应用，恢复过程不写页面和图边。Android 先返回一次以保留原界面，失败才重新唤起；
  有待结算动作时先让主 Agent观察外部画面并保存真实结果。
- `location.py` 接受主 Agent 的 `new_page / new_state / known / uncertain`。`new_page` 不带任何引用，
  `new_state` 只引用已有 Page，`known` 引用已有 Page 和 State；持久编号只由框架分配。
  若模型把已有 Page/State 的精确编号与 `new_page/new_state` 枚举误配，位置模块优先复用这组精确命中的引用，
  不为枚举格式问题重复调用模型；引用未命中时才按 `new_page/new_state` 新建。这里不按名称或截图做模糊猜测。
  若模型把已知 State 配给错误 Page，纠正会同时给出该 State 的真实 Page 编号和名称，不要求模型自行从长图中反查。
  `new_page` 的规范化名称若与任一已登记 Page 精确相同，位置模块不会凭名称自动合并，也不会再创建同名 Page；
  它会列出冲突的精确编号，要求主 Agent改用 `known`，或为确实不同的主要功能目的地给出可稳定区分的名称。
  这里只拦截精确同名，不做模糊语义匹配。

主要功能目的地是 Page 边界：顶层导航切换到另一主要功能时登记新 Page。同一功能内部打开添加或设置对话框、
弹层、选择器仍属于原 Page；State 只用于这类操作集或功能组织发生变化的情况。

真实动作落地且主 Agent 同轮提交 `page_report` 时，runtime 会在写账前调用一次纯文字 Page Resolver。输入只含
来源 Page/State、入口及可见结果、当前 Page/State 提案和紧凑 PageCard；候选按来源 Page、已验证图邻居、其余全局
Page 排序。PageCard 汇总该 Page 的名称、State 摘要、Region 摘要和 canonical Operation target，不附截图或完整历史。
Resolver 只回答 `same_page / different_page / uncertain`：共享 Sidebar、Toolbar 或应用外壳不能单独证明同页，
顶层导航选中项、主要功能对象和当前核心工作才决定 Page；菜单、Sheet、局部面板和选择状态通常仍留在来源 Page。
动作 target 只表示意图，尤其 Back/Return/Close 不能证明真实返回目的地；Resolver 必须先比较
`current_proposal` 的主要内容和候选 Page 的 Region/Operation，再使用导航外壳和动作文字作辅助。
`different_page` 匹配另一个已知 Page 时，若主 Agent 已用 `known/new_state` 报告同一个 `page_ref`，两者结论一致，
runtime 直接继续 State 绑定和动作结算；只有匹配结果与主 Agent 提案冲突时才给出精确
`known/new_page/new_state` 纠正并在下一轮复用原 before/after。
`different_page` 不能同时匹配来源 Page；若 Resolver 错误返回来源编号，runtime 清空该编号并保留“不同页面”
结论。目标若不匹配其他已知 Page，主 Agent 的 `new_page` 提案可继续绑定，不会被错误降为来源 Page 的 State。
`uncertain` 或非法引用同样 fail closed，不先写一条可能错误的图边。

同一页面的滚动位置、焦点、悬停、时间和普通数值变化不建立新状态；只有后续可执行操作集合或功能组织实质变化时，
才在已有 Page 下登记新 State。

首次画面之外，新 Page 必须来自上一轮已真实投递动作后的截图。新 State 通常也遵循这一规则；但同一 Page
若因加载完成、异步结果到达等原因自然出现新的可见功能结构，主 Agent 可直接提交该新 State 的完整清单，
不受框架是否已经切换到下一个任务影响。
这条例外必须伴随本轮真实创建的新 State；`known` 精确命中当前 State 时，即使同时重报 `page_report`，
也只是当前清单更新，不构成旧 State 被替代。
操作任务期间无动作地提前报告预期 State，或无动作地报告另一个 Page，框架仍拒绝写账；精确命中已有编号的枚举误写不受影响。

已完成 State 还受一条结构污染保护：若主 Agent 把动作后的截图绑定到该旧 State，但新 `page_report` 与旧 occurrence 的
名称、摘要和 Operation target 无法达到保守的一对一材料匹配，或既有 Region 中出现空 ref 新 Element、
新的 owner action/direction，runtime 不会把新组合加性写入旧 State，也不会仅凭 Region
差异直接要求 `new_state`。它保留同一个待结算动作，并只让主 Agent做一次 State Identity 重判；该轮额外提供候选旧 State
已经保存的完整 Region、Element 和 Operation 记录。若主 Agent仍确认精确 `known`，runtime 丢弃重复 `page_report`、复用
旧 State 的持久清单并继续结算；若改报 `new_state`，才登记新结构。该检查只保护写入边界，不决定 Page 或 Region 身份，
也不会因同一截图的不同分块措辞无限重试。

## 当前限制

Page Resolver 是动作落地时的文字关系复核，不是全局截图检索。没有待结算动作的自然加载新 State 仍由主 Agent报告；
PageCard 的语义归纳也可能出错，因此 `uncertain` 保留待处理动作并要求重判，后续仍允许依据更多图边合并重复 Page。

## Resume 定位

`--modular-explore --resume <exploration_ledger.json>` 使用当前实机最新完整截图重新绑定位置，不相信 checkpoint 中的
`current_page_id/current_state_id`。先在全部 State screenshot 中检查唯一 byte-identical 命中；未命中时，Page candidate
shortlist 只看当前图和全部紧凑 Page 卡，输出最多两个候选；现有 Page-only Identity specialist 再看当前图和这两个 Page
代表截图。Page known 后，State shortlist 同样只看当前图和该 Page 的紧凑 State 卡，输出最多两个候选；
`KnownPageStateLocator` 最后只比较这两个 State 的完整截图。shortlist 不是 identity 结论，也不存在全量截图 fallback。

Page Identity 的 `uncertain`、State locator 的 unresolved、shortlist 漏掉正确候选、候选截图缺失、重复 exact frame、非法引用
或模型异常都使 resume 以 `resume_location_unresolved` fail closed；位置确认前不修改旧 ledger。Page Identity 明确返回
`new` 时不调用 State 阶段，旧 ledger 继续加载但当前位置留空，下一轮只允许普通流程登记真实新 Page。该截图必须是当前运行环境的真实 observation，
脱离实机的保存图片只能用于只读定位探针，不能据此执行后续 GUI 动作。

上述定位只在 `ScopeGuard.check()==target` 后运行。若初始前景为 external/unknown，runtime 先调用一次现有
`ScopeGuard.recover()` 并使用恢复后的 fresh observation；再次检查仍非 target 时返回 `resume_scope_unresolved`，不读取
ledger 候选图、不调用 Page/State shortlist，也不写 checkpoint。

当前 resume 不是 Region-first：它先定位 Page，再定位该 Page 中的 State；定位完成后任务执行才使用 Region关系。
2026-09-01 Clock 原图续跑通过该流程准确落到 p1/s1 并继续原 `r/rv/co/o`，证明现有恢复可用，但不能证明
“在未见 Page 中仅凭已知 Region重建当前位置”。后者需要先从当前截图识别 Region/Variant，再绑定到可执行
State occurrence，Page只作候选范围；尚未实现。
