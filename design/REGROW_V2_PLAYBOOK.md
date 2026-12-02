# ReGROW v2 运行手册（2-Wave 采集、增量遍历与可视化）

> 本手册记录 `src/regrow_v2/` 的标准用法、28 应用底座图谱位置与配套脚本，供后续会话与 Codex 直接查阅执行，避免重复摸索。

## 1. 基础环境约定

- **Python 环境**：`/data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python`
- **必带环境变量**：`PYTHONPATH=src`
- **Android ADB**：`/data/shenghonghui/android-sdk/platform-tools/adb`
- **Android 模拟器只读快照启动**（可多路并行，不互相锁盘）：
  ```bash
  /data/shenghonghui/android-sdk/emulator/emulator \
    -avd guitraverse_mobile_seed \
    -snapshot guitraverse_mobile_seed_v2 \
    -read-only -no-window -no-audio -no-snapshot-save -gpu swiftshader_indirect \
    -port 5554
  ```
- **OSWorld 桌面容器**：通过 `docker start <container>` 启动，`docker port <container> 5000/tcp` 获取控制器端口 `http://127.0.0.1:<port>`。在容器内启动 GUI 应用务必用 `subprocess.Popen(..., start_new_session=True, stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)` 防止 `/execute` 阻塞；LibreOffice 启动后用 `wmctrl -r '<标题>' -b add,maximized_vert,maximized_horz` 防止左上角缩条。

---

## 2. 现有 28 应用底座图谱与可视化

- **底座目录**：`artifacts/runs/20261202_v2_sol12/`（11 个 OSWorld 桌面 + 17 个 AndroidWorld 移动，共 1,905 区 / 11,617 控件 / 98.9% 入口可达）。后续大部分开发直接在此目录上做增量补充探索或下游生产，不推倒重跑。
- **启动交互式图谱浏览器**：
  ```bash
  /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python \
    artifacts/runs/20261202_v2_sol12/viewer.py --host 0.0.0.0 --port 45678
  ```
  浏览器打开 `http://127.0.0.1:45678`，可按应用查看分层跳转图、真实截图、直属控件 `usage`、任务状态、冻结功能目录与 Sol 审修日志。

---

## 3. 标准 2-Wave 轨迹采集与 SFT 导出流程（强制规范）

**硬性规定**：所有正式 SFT 轨迹采集**一律走 2-Wave + `--verify-outcome`**，禁止用 `--mode mixed` 对空白环境直接生成依赖前置数据的编辑/搜索/删除任务。

### Step 1：冻结图谱与功能目录（`consolidate`）
```bash
PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m regrow_v2 consolidate \
  artifacts/runs/20261202_v2_sol12/<app>/graph.json \
  --out artifacts/runs/20261202_v2_sol12/<app>/frozen_graph.json
```
*(大应用建议低并发 2 路并行，避免代理瞬时 TLS 压力。)*

### Step 2：Wave 1 — 生成“新建/配置类”任务（不依赖前置实体）
```bash
PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m regrow_v2 generate \
  artifacts/runs/20261202_v2_sol12/<app>/frozen_graph.json \
  --mode wave1 --count 10 \
  --out <out_dir>/wave1_tasks.json
```

### Step 3：Wave 1 — 实机采集 + 独立终态验收（`collect --verify-outcome`）
- **OSWorld 桌面**：
  ```bash
  PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m regrow_v2 collect \
    artifacts/runs/20261202_v2_sol12/<app>/frozen_graph.json \
    --tasks <out_dir>/wave1_tasks.json --task-id g0001 \
    --out-dir <out_dir>/wave1_trajs/g0001 \
    --controller http://127.0.0.1:<port> --container <container_name> \
    --verify-outcome
  ```
- **AndroidWorld 移动**：
  ```bash
  PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m regrow_v2 collect \
    artifacts/runs/20261202_v2_sol12/<app>/frozen_graph.json \
    --tasks <out_dir>/wave1_tasks.json --task-id g0001 \
    --out-dir <out_dir>/wave1_trajs/g0001 \
    --serial emulator-5554 --adb /data/shenghonghui/android-sdk/platform-tools/adb \
    --verify-outcome
  ```

### Step 4：Wave 2 — 基于 Wave 1 已创建的真实实体生成“搜索/编辑/删除”任务
将 Wave 1 跑通的 `trajectory.json` 通过 `--prev-trajectories` 喂给 `generate --mode wave2`：
```bash
PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m regrow_v2 generate \
  artifacts/runs/20261202_v2_sol12/<app>/frozen_graph.json \
  --mode wave2 --count 10 \
  --prev-trajectories <out_dir>/wave1_trajs/*/trajectory.json \
  --out <out_dir>/wave2_tasks.json
```
随后按与 Step 3 相同的 `collect --verify-outcome` 命令采集 Wave 2 轨迹至 `<out_dir>/wave2_trajs/<task_id>/`。

### Step 5：导出 Qwen3-VL SFT 数据（自动过滤未验收样本、剪除循环步）
```bash
PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m regrow_v2 export-qwen3vl \
  <out_dir>/wave1_trajs <out_dir>/wave2_trajs \
  --out <out_dir>/qwen3vl_sft.jsonl
```
*(默认严禁传 `--allow-unverified`，确保只有 `status == "done"` 且通过独立验收的轨迹进入训练集；桌面/Android 工具格式由导出器自动按轨迹平台区分。)*

---

## 4. 增量补充遍历与 Sol 监督脚本

- **单路增量遍历（无监督，50 calls）**：
  - 桌面：`PYTHONPATH=src python -m regrow_v2 run-desktop --work-dir <dir> --app "<App>" --scope "<scope>" --max-calls 50 --max-steps 100 --controller http://127.0.0.1:<port> --container <container>`
  - 移动：`PYTHONPATH=src python -m regrow_v2 run-android --work-dir <dir> --app "<App>" --scope "<scope>" --max-calls 50 --max-steps 100 --serial emulator-5554 --target-package <pkg> --adb /data/shenghonghui/android-sdk/platform-tools/adb`
- **每 50 步 `gpt-6.2-sol` 监督 + 每步 JSON 审阅包**：
  - `artifacts/runs/20261202_v2_sol12/sol_worker.py`：自动循环 50-call 窗口 → 调用 `build_window_steps.py` 生成 `window_XX_steps.json` → 调 `codex exec -m gpt-6.2-sol -s workspace-write -` 修图 → 零进展自动收口。
  - `artifacts/runs/20261202_v2_sol12/quota_guard.py`：只读监控 `~/.codex/sessions/` 最新 `rate_limits`，软暂停写 `PAUSE_QUOTA`（不杀进程、绝不消耗付费 credit）。
- **官方基准覆盖度 + 截图完整度只读体检**：
  - `artifacts/runs/20261202_v2_sol12/audit/run_audits.py`（对照本机 OSWorld 369 条与 AndroidWorld 123 条官方任务，8 路并行只读 `gpt-6.2-sol` 评估）。

---

## 5. 离线回归单测

改动 `src/regrow_v2/` 任何文件后必跑：
```bash
PYTHONPATH=src /data/shenghonghui/miniconda3/envs/guiwalk-android/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_regrow_v2_changes.py tests/test_regrow_v2_downstream.py
```
