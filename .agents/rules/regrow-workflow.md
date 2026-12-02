---
trigger: always_on
---

# ReGROW 协作与工程约定

1. **三方分工**：主 Agent 负责与用户讨论设计、归因、看图抽查与把关验收；具体代码改动整理成**严格文件白名单 + 离线回归单测 spec**，交给 Astra/Codex 实现。
2. **只读审图**：遍历图质量体检交给 Codex 以 `--sandbox read-only` 执行（严禁写文件），按 P0/P1/P2 分级且每条必附 `region_id` / `task_id` / `call_id` 证据，再由主 Agent 抽看关键截图做二审；具体模型型号（astra 或 sol）由主 Agent 按需选定。
3. **先看图再看代码**：诊断任何图/边/调度或状态问题时，必须先打开真实前后截图，用大白话描述“屏幕上实际发生了什么”，再对照代码问“现有代码里的概念能不能自然描述这件事”，禁止只看代码和 JSON 就给修补方案。
4. **遇“猜测逻辑”先质疑前提**：只要方案里出现让框架去猜或用启发式兜底（如猜关闭了哪个区块、算差集、设硬编码步数上限），将其视为红灯信号，强制先回答两个问题：① 这个概念在真实 GUI 里到底存不存在唯一答案；② 它对下游（任务生成 + 轨迹采集）是不是必需的，不记或删掉会怎样。避免为失真的抽象打补丁。
5. **诊断与实现拆开派活**：让 Codex/Astra 排查问题时，先只读看截图、查 `tests/test_regrow_v2_changes.py` 中的既有单测来历与下游（`consolidate.py`/`generate.py`/`collect.py`）真实消费者，指出“现有抽象哪里和真实 GUI 对不上、下游真正需要什么、改动会不会复活老 bug”，不急着给写权限改代码；等抽象对齐后，再整理白名单 spec 交由实现。
6. **不堆砌 Prompt 规则**：遇到遍历问题优先定位结构性机制或上下文缺口，不把针对具体控件或个案的局部规则不断叠加进 Prompt。
7. **先实验再改代码**：涉及 Prompt 语义、上下文增删或调度判断的框架改动，必须先用真实保存帧跑**最小变量对照实验（ablation）**（含正例与反例），分清真正起作用的关键变量并优先做减法，验证有效后再整理白名单 spec 交由实现。
8. **保持目录整洁**：一次性临时脚本、spec、日志、旧备份和过时运行产物用完即清，不在仓库或 `artifacts/tmp_tests/` 中堆积测试垃圾。
9. **2-Wave 采集与运行手册**：所有 `regrow_v2` 正式 SFT 轨迹采集**一律走 2-Wave**（`generate --mode wave1` → `collect --verify-outcome` → `generate --mode wave2 --prev-trajectories ...` → `collect --verify-outcome` → `export-qwen3vl`，严禁 `--allow-unverified`）；底座图谱（`artifacts/runs/20261202_v2_sol12/`）、可视化服务、Sol 监督脚本与完整命令详见 `design/REGROW_V2_PLAYBOOK.md`。
