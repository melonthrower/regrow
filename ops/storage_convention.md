# 存储与容器规范 (2026-06-30 立)

今天的事故复盘: 采集进程被杀后 docker 容器未回收 → 孤儿容器(挂 /tmp/System.qcow2)
堆积 → 共享机磁盘 I/O 争抢 → 后续 QEMU 开机超 5 分钟就绪超时 → 并行采集大面积失败。
根因是 ①容器没人按归属回收 ②文件散乱无约定。本规范立两条线。

## 1. 数据目录版式 (date / app / {graph,instructions,trajectories})

统一根: `data/<date>/<app>/` , 三个子目录(ASCII 名, 对应 图/指令/轨迹):

```
data/
  260630/
    setting/
      graph/          # 图遍历产物 (= 旧 result_*/gen_data/.../{graphs,0/nodes}); 节点截图/a11y/page_capabilities
      instructions/   # 该 app 该批次的指令 json (= 旧 _instructions_*.json)
      trajectories/   # 采集到的轨迹 episodes (= 旧 collections/OS/<date>/<app>/episodes)
    calculator/
      graph/ instructions/ trajectories/
  260701/
    ...
```

- `<date>` = 采集批次日期 (YYMMDD)。`<app>` = 应用名 (setting/calculator/...)。
- 一次"图→指令→轨迹"完整链路的产物都在同一个 `data/<date>/<app>/` 下, 一一对应, 不再散落根目录。
- 并行采集: 各 worker 仍写各自临时根, 跑完 **合并** 到 `trajectories/` (按 episode 目录名 CAPxxx_hash 去重)。

## 2. 临时文件

- 所有一次性产物(日志/html dump/js 检查/repro 输出/调试页)一律放 `_scratch/` , 不进 git (`.gitignore` 收录), 定期清。
- 命名: 调试/中间脚本前缀 `_` ; 正式工具进 `tools/`。

## 3. 容器开关纪律 (防孤儿)

- **归属判别(已验证)**: 容器挂载的 VM 盘 = 归属。我们的桌面 docker 挂 `/tmp/System.qcow2`
  或 `/tmp/System_seeded.qcow2`(均 owner=shenghonghui); 别人的是 knowu_bench / verl2 等
  **不同镜像**(`docker ps` 看 IMAGE 非 happysixd/osworld-docker)。
- **只清自己的**: 用 `cleanup_mine.sh` (按上面的挂载盘过滤), **绝不** 碰别的镜像/别人的盘。
- **每次 run 收尾必清**: 并行启动器结束/被中断都应回收自己起的容器 (teardown)。
- **开关记录**: 每次起/停批量容器, 记到 `design/container_ops_log.md` (时间/机器/数量/qcow2/用途)。

## 4. 迁移计划

- 本轮 500 短指令(260630 setting)采完后, 按版式归位:
  graph←result_setting_qwen_0603_noopfix, instructions←_instructions_short500.json,
  trajectories←collections/OS/260630short_js1 + collections_par_*/ 合并。
- 历史散乱数据(result_*, 旧 _instructions_*, collections/) 暂保留, 逐步迁或归档, 不强迁。
