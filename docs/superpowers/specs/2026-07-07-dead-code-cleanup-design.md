# 全仓死代码盘点与清理 — 设计文档

日期: 2026-07-07
状态: 已与用户确认
分支: 从 feat/visual-traversal 切 chore/dead-code-sweep

## 背景与目标

代码库积累了大量过时代码: traversal.py 已达 14,359 行(其中主循环
execute_graph_exploration 单函数约 2,710 行), 多个被 flag 关闭的退休路径,
根目录散落调试脚本与一次性产物。本轮做**全局死代码盘点与清理, 不拆文件**
(拆分巨型文件是清完之后的独立后续项目)。

**判定核心(用户指示)**: 只清"很久没用、确定被废弃"的死代码。新近加入的
代码即使暂时无引用也不是目标; 近期活跃开发的 visual_traversal 模块整体
不在清理对象之列。

成功标准:
1. 盘点清单上每一项都有处置结论(删/留/归位)且执行完毕;
2. 离线验证全绿(import 检查 + tools/test_* 单测 + 入口脚本冒烟);
3. 根目录符合 ops/storage_convention.md(调试脚本进 _scratch/, 数据产物
   进 data/<date>/<app>/ 版式)。

## 范围

**盘点对象**:
- gui_rewalk/ 全部 Python 源码(重点 src/core/graph/、src/core/scenario/、
  run_*.py 入口群)
- tools/ 与 gui_rewalk/tools/ 脚本
- 根目录运行脚本(.ps1 / .sh / .bat)
- 根目录杂物: _js_check.js、_live_js.js、_page_script*.js、_vis_* 系列目录、
  _mobile* 系列目录、_d18_viewer_data/、*.tgz 快照包等

**不动**:
- OSWorld / OmniParser / android_world_repo(外部依赖)
- design/(文档是资产)
- collections/ 与 data/ 里的已采数据(只归位不删; tgz 快照列清单由用户决定去留)
- **未提交的工作区改动**(visual_engine / visual_perception / visual_router /
  scenario_executor / capability_synthesizer / run_parallel_collect /
  visual_state 等 7 个文件): 原样保留, 清理批次 commit 永不 stage 它们
- 近期活跃开发的 visual_traversal/ 模块代码本身

## 方法: 三源证据交叉定性

每个嫌疑对象过三关:

1. **静态证据** — vulture 扫无引用函数(维护白名单压误报); 从各 run_*.py
   入口做模块可达性分析, 找无人 import 的孤儿模块; grep 确认调用方数量。
2. **文档证据** — 对照 design/design_decisions.md(D1-D22)与
   design/modules/*.md, 给每个 flag 建档: 名字 / 当前值 / 由来 /
   定性("真退休" vs "等真机验证的暂关" vs "留退路")。防止把刻意留的
   退路当成忘删的代码。
3. **规范证据** — 按 ops/storage_convention.md 判杂物归属
   (_scratch/ / data/ 版式 / 删除)。

**"很久没用"的时间证据**: 辅以 git log 最后触碰时间——长期(数周以上)
无人改动且无引用的才列为删除候选; 近期新增的不列。

## 产出与报审流程

盘点结果写 `design/dead_code_inventory_260707.md`, 分四类:

| 类别 | 定性 | 处置 |
|------|------|------|
| ① 铁证死代码 | 零引用 + 文档确认退休 + 长期未触碰 | 建议删, 报审 |
| ② 退休 flag 及整条路径 | flag=False 且文档确认退休 | 逐个列理由报审 |
| ③ 恢复路径/低频分支/拿不准 | 静态看似死但语义是容错 | 默认留, 报审单里说明 |
| ④ 仓库杂物 | 违反存储规范的散落物 | 归位或删除清单, 报审 |

用户逐类拍板后才动手删除。

## 执行与验证

- 按模块分批删, **一批一个 commit**(便于单独 revert), commit 只 stage
  清理相关文件。
- 每批之间跑验证套餐:
  1. 全量模块 import 检查(compileall + 逐模块 import);
  2. tools/test_* 离线单测(test_d18_aggregation.py、
     test_d19_offscreen_recover.py 等, 不占模拟器);
  3. 各入口脚本 --help 级冒烟。
- 删代码同步更新 design/modules/ 对应模块文档(仓库纪律)。
- 全部完成后 vulture 复扫一遍, 确认未制造新孤儿引用。
- 真实遍历级验证不单独安排, 留到下次正常跑任务时顺带确认。

## 风险与对策

1. **恢复路径误删**: hard reset / resync / coord recovery / observation
   recovery 类代码即使无引用也默认留(类别③), 单独标注。
2. **.pyc 假象**: 每批删除后清理 __pycache__, 防旧字节码掩盖断链。
3. **部署机分叉**: js1 与 deploy-asr 各有本地状态, 本轮只动本仓;
   推送后各部署机 pull 时需注意软链与本地脚本(server_env.sh 等)不受影响。
4. **flag 语义误判**: 全部以 design_decisions.md 为准; 文档没记载的 flag
   一律按"拿不准"归类③。

## 后续(本轮不做)

- 拆分 traversal.py(主循环 2,710 行函数按 滚动聚合/坐标恢复/回溯/BFS主循环
  分模块)——清完死代码后另立项目, 走独立的 brainstorm → plan 流程。
- visual_engine.py 同理。
