# Region工作范围与派生视图

2026-09-17。实现：`core/explore/region_work.py`，接入TaskScheduler、runtime上下文和既有进度gaps。唯一主入口仍为`run_visual_traversal.py --modular-explore`。

- `region_coverage`按Region直属canonical操作聚合合法本地绑定。区分verified、observed_only、pending、pending_condition、restricted、blocked_unclassified、failed、unknown_identity、out_of_scope。延期自然语言不自动归因为权限或条件。
- 默认范围是已发现直属操作；内部`declare_region`可预先声明canonical集合、条件/限制及退出操作，活动轮不得缩小声明。不是新CLI或模型回复字段。覆盖完成需要范围内全部verified、相关variant已有survey、无待结算/未知声明引用；队列为空不等于完成。此判断不证明尚未发现的控件已经穷尽。
- 子Region来源为已有containment与真实成功边的revealed关系，单列保留；父完成不递归等子完成。选择、上下文计数与已关闭轮次的进度缺口共用覆盖函数。
- 轮内选当前适用绑定或原路由可达的直属Task，保留现有动作检查。有限返回只用于有已进入证据或明确声明的工作范围；已有no_effect/uncertain返回不无条件重试。无安全可达目标记blocked，未改变签名不立即重开；不批量重排失败任务。
- `environment_view`展示工作路径、当前前景、目标、本地owner、直属操作与折叠兄弟；operation尺度显示已观察条件，region尺度折叠历史条件。来源标签是观察，未知选项名称/依赖关系不猜。pending不声称来源就是当前落点。
- 轮次与声明为调度器瞬态；恢复清空活动轮和封闭签名，实验从保存配置重新声明。关闭事件保留声明及覆盖审计，不新增ledger顶层schema/迁移。精确恢复任意实验声明不属于本补丁承诺。

离线：286项聚焦回归通过；Allow/Criteria、父子分离、范围不缩水、返回后同区继续、另区调度、条件限制、Alarm适用来源均有原生用例。真实VLC账本的最终主请求亦保存。

实机限制：`artifacts/region_work_20260917_01/live`在Media声明3项中沿用已验证1项，尚未增加；一次Back后主Agent和State审核误认仍有Chapter子菜单而停止。没有完成一个Region再转区的实机证据。该停止后补齐的deferred任务卡只做了离线验证，实际运行代码另存frozen_source。
