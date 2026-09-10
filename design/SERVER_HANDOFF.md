# 服务器续接工作

当前目标：先完成GUI功能遍历、Region/控件/操作共享和结果核对，再做指令生成与轨迹采集。不要用预算结束、目录数量或局部图声称全应用完成。Terra仅作开发旁路监督，正式框架仍用Luna。

## 工作副本与环境

- 已还原主工作副本：`/data/shenghonghui/projects/GUI-ReWalk`；原服务器`GUI-ReWalk-mobile`和Windows副本保留。项目文件已迁移不代表当前Codex对话已Handoff。
- 分支：`codex/modular-explore-kernel-v2`。迁移清单记录准确HEAD、原有未提交修改和文件摘要；不要把迁移当成干净工作树。
- Python：`/data/shenghonghui/miniconda3/envs/guiwalk/bin/python`。OSWorld依赖及原种子盘已在服务器，不复制Windows环境。
- 离线测试Python：`/data/shenghonghui/.local/share/gui-rewalk-test-env/bin/python`，独立venv复用guiwalk已有依赖，安装pytest 8.4.2。四组共享任务/Region/路由/状态测试75通过；有原环境requests依赖版本警告，未做无关升级。
- 当前VLC独立VM控制端口5006、查看器8109；Writer控制5007、查看器8111。Windows的15006/18006、15007/18007是SSH转发端口，服务器上直接用前述原生端口。
- 两台VM均从只读`System_seeded_v2.qcow2`启动，写层独立。VLC有额外生成的多轨媒体；Writer已打开种子项目文档的测试副本。不要重启、清空或互相抢占它们。
- 不运行`ops/run_desktop_queue_traverse.sh`的旧共享种子盘清理逻辑；其退出清理可能误伤并行容器。只按已确认的专属容器ID管理。

## 本轮代码与证据

最近提交`db8beaec`：普通CanonicalOperation共用一个Task，保留当前State本地绑定；身份合并和resume收敛旧重复Task，留Task引用映射，实际动作字段不改。多个控件名称相似可召回描述不同的Region候选，最终仍由视觉审核决定。主Prompt强调持久导航/工具栏独立共享，没有应用特例。

- 聚焦两组检查分别161和165通过，存在重叠；没有运行全框架门禁。
- 零模型/GUI回放：源full11开放Task91→80，总Task336→298，187次动作除Task引用外字段不变；旧Tools菜单候选从空变为r64。
- 修复后实跑`artifacts/luna_vlc_shared_fix_20260910_batch12`：20HTTP/6GUI、pending空、partial。Video菜单有共享成功正例，但旧粗区块/顶部栏没有完整自动重归属，仍发生菜单重访；没有证据宣称总体提速。
- 当前其他停止点：VLC full11为20HTTP/7GUI；Writer parallel batch3为17HTTP/5GUI，前两批2+1HTTP，总20HTTP；Writer停在Properties。所有新批都已停止，不应把容器仍存活当作模型仍在运行。

## 继续修复的顺序

1. 先核对当前实际画面、容器和最后checkpoint；使用新鲜截图恢复，不把旧坐标当当前可执行位置。
2. 优先完善“正确区块归属/共享 → 同控件操作身份 → 同一个Task”链。任务绑定的是共享操作，不是每个页面都复制一套目标。
3. 旧播放器根区块和Playlist根区块混入顶部菜单控件；新召回能找到比较候选，但已清点旧Region不一定自动重新审核，也尚无完整自动细化/重归属。不要简单把两个不同主体整体合并来省任务。
4. 文件选择控件仍需适度功能调查；只撤掉已结束的“继续找同一个测试文件”准备目标，不整组丢弃控件。普通目录/参数实例不穷举。
5. Enable video已有a28/a29关/开证据及co7 verified；Enable audio和均衡器Enable未找到实际点击证据，不能混用。
6. 记录而不掩盖模型/合同问题：Writer首次只清点Tip而0GUI complete是错误验收；后来关闭横幅时因沿用旧State而被框架要求撤掉真实disappeared，须分别处理，不因成功回执就假定图正确。

截图解释在`artifacts/traversal_goal_20260909/VLC_PENDING_WITH_SCREENSHOTS.md`，完整原始请求、回复与动作图在对应批次目录。旧文档中的Windows绝对路径是原出处；服务器以同名相对路径取文件。原始图片和模型记录不改写。

## 跨设备续接

Windows和Mac都通过App的SSH连接同一个服务器账号，并保存本Git仓库为远程Project；对当前对话做一次官方Handoff，之后直接打开服务器上的同一对话继续。Handoff会使用工作树，最终cwd以App显示为准；忽略的实验数据需要独立同步/连接，不能假定Git会携带。

不要复制Codex SQLite/session数据库伪造同步，也不要把个人认证文件提交到Git。当前对话不能在运行中自行迁移；项目准备后由用户在对话底部选择目标主机执行Hand off。

Handoff后的工作树如果缺少忽略的依赖或实验证据，在该工作树内运行：

```sh
python3 /data/shenghonghui/codex_runs/workspace_migration_20260910/setup_worktree.py "$PWD"
```

该脚本只连接本账号现有的OSWorld、原始artifacts和服务器已有的私有配置；遇到已有不同目标的路径就停止，不覆盖。不要把共享artifacts当工作树缓存清空。

服务器Codex CLI 0.153.4已在登录shell的PATH中，使用服务器已有登录。Windows/Mac仍需在App连接同一SSH主机并保存本仓库为远程Project；当前任务最终是否迁移以App显示的位置为准。

## 目录和清理

- 正式测试在`tests/`；一次性测试脚本、pytest临时目录与输出统一放`artifacts/tmp_tests/<唯一任务或运行名>/`。
- 旧设计/实施方案在`design/archive/`；不执行其中过时的步骤。当前设计、实验TODO和阶段顺序仍按当前索引读取。
- 迁移初始附加包15558文件中，15549个是artifacts；605条Git跟踪路径另从Git恢复。截图与JSON是主体，不把附加包总数当代码规模。后续补齐此前被忽略的两个Python包文件。
- Windows本轮清掉314个旧测试目录、57721文件，约88.6MiB；仅一个无权限的`.pytest_cache`保留。7份旧实施/启动材料归档；搬移时哈希不变，提交时仅把V3方案三处Markdown双空格换行改为反斜杠换行；真实VLC/Writer批次证据保留。
- 现有实验runner中的15006/15007只适用于Windows转发；在服务器上继续时使用5006/5007，工作树根从当前cwd取得，不能从共享artifacts脚本的真实路径推导回主仓库。新运行用唯一输出目录并保留STOP/retry监督。
- 本轮只进行了环境/离线测试和控制端截图读取，没有在迁移期间新增付费模型调用或GUI动作。测试通过不是VLC/Writer全图验收。
