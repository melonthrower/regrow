# 全仓死代码盘点与清理 — 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 三源证据盘点全仓死代码 → 产出附完整代码块的报审报告(供用户转给另一对话外审) → 报审通过后按模块分批删除,每批独立 commit + 离线验证。

**Architecture:** 先建可复用的离线验证套件并存基线(旧有失败不算清理的账),再跑静态证据(vulture/可达性/flag 扫描)+ 文档证据(design_decisions.md D1-D22 对照)+ 规范证据(存储规范),汇成四类盘点报告。用户批准前有硬门禁,批准后按参数化批次流程执行删除。

**Tech Stack:** Python 3(guiwalk conda env)、vulture、ast 静态分析、git log -L、Git Bash on Windows。

**Spec:** `docs/superpowers/specs/2026-07-07-dead-code-cleanup-design.md`

## Global Constraints

- 仓库根目录含空格: `C:\Users\Admin\Desktop\GUI agent\mywork`(Git Bash 写作 `/c/Users/Admin/Desktop/GUI agent/mywork`),所有命令必须加引号。
- 验证用 Python 固定为 `C:\Users\Admin\miniconda3\envs\guiwalk\python.exe`(Git Bash: `"/c/Users/Admin/miniconda3/envs/guiwalk/python.exe"`,下文简写 `$GPY`,每个 shell 会话先 `GPY="/c/Users/Admin/miniconda3/envs/guiwalk/python.exe"`)。
- **删除判定三条件缺一不可**: 零引用(grep 确认) + 数周以上无改动(git log 证据) + 文档确认废弃(design_decisions.md / design/modules/)。
- **恢复路径类代码默认留**(hard reset / resync / coord recovery / observation recovery),即使静态看似死。
- **不碰**: `gui_rewalk/src/core/visual_traversal/` 全目录(活跃开发); OSWorld / OmniParser / android_world_repo; design/ 文档; collections/ 与 data/ 已采数据。
- **有未提交 WIP 改动的文件本轮不删其中代码**(盘点可记录,处置一律"留到 WIP 提交后"): `gui_rewalk/run_parallel_collect.py`、`gui_rewalk/src/core/scenario/capability_synthesizer.py`、`gui_rewalk/src/core/scenario/scenario_executor.py`、`gui_rewalk/src/core/visual_traversal/visual_engine.py`、`visual_perception.py`、`visual_router.py`、`visual_state.py`、`ops/apps_to_explore.md`、`tools/transition_viewer.py`。
- **永不使用 `git add -A` / `git add .`**,只显式 `git add <文件>`;上述 WIP 文件与工作区已删除未提交的 `final_goal.md`、`run_full_graph_calculator_then_setting.bat/.ps1` 永不 stage。
- **Task 7 用户报审门通过前,禁止执行任何删除。**
- 每个删除批次一个 commit,commit message 格式 `chore(dead-code): remove <内容> (<inventory 条目号>)`。
- 删代码须同步更新 `design/modules/` 对应模块文档的修改历史(仓库纪律)。
- 每批删除后清 `__pycache__` 再跑验证(防 .pyc 假象)。

---

### Task 1: 建工作分支 + .gitignore 补齐

**Files:**
- Modify: `.gitignore`

**Interfaces:**
- Produces: 分支 `chore/dead-code-sweep`(后续所有 Task 在此分支执行); `.gitignore` 含 `_scratch/`,后续证据脚本放 `_scratch/` 不进 git。

- [ ] **Step 1: 确认当前状态并切分支**

```bash
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
git branch --show-current    # 期望: feat/visual-traversal
git switch -c chore/dead-code-sweep
```

Expected: `Switched to a new branch 'chore/dead-code-sweep'`。未提交的 WIP 改动会跟随工作区,这是预期行为,不碰它们即可。

- [ ] **Step 2: .gitignore 追加 _scratch/ 与证据目录**

在 `.gitignore` 末尾追加(若某行已存在则跳过该行):

```
# scratch & one-off debug artifacts (ops/storage_convention.md)
_scratch/
```

- [ ] **Step 3: 验证 ignore 生效**

```bash
mkdir -p _scratch/evidence
git check-ignore -v _scratch/evidence && echo IGNORED_OK
```

Expected: 输出 `.gitignore` 规则行 + `IGNORED_OK`。

- [ ] **Step 4: Commit**

```bash
git add .gitignore
git commit -m "chore: gitignore _scratch/ per storage convention"
```

---

### Task 2: 离线验证套件 + 基线

**Files:**
- Create: `tools/verify_cleanup.py`
- Create(运行产物,不进 git): `_scratch/verify_baseline.json`

**Interfaces:**
- Produces: `$GPY tools/verify_cleanup.py --save-baseline`(存基线)与 `--compare`(对比基线,发现**新增**失败则 exit 1)。后续每个删除批次都调 `--compare`。
- 检查项 key 格式: `compileall`、`import:<dotted.module>`、`test:<file>.py`、`help:run_*.py`。

- [ ] **Step 1: 写 tools/verify_cleanup.py**

```python
"""Offline verification harness for the dead-code cleanup (spec 2026-07-07).

Three check groups: compileall, per-module import, tools/test_* offline
tests, entry --help smokes. Results are compared against a saved baseline
so pre-existing failures are never blamed on the cleanup.

Usage:
    python tools/verify_cleanup.py --save-baseline   # once, before any deletion
    python tools/verify_cleanup.py --compare         # after each deletion batch
"""
import argparse
import compileall
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASELINE = ROOT / "_scratch" / "verify_baseline.json"
PY = sys.executable
PYTHONPATH = os.pathsep.join([str(ROOT), str(ROOT / "OSWorld")])


def _run(cmd, timeout):
    env = dict(os.environ, PYTHONPATH=PYTHONPATH)
    try:
        r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    if r.returncode == 0:
        return "PASS"
    tail = (r.stderr or r.stdout or "").strip().splitlines()
    return "FAIL: " + (tail[-1][:200] if tail else "rc=%d" % r.returncode)


def collect():
    results = {}
    ok = compileall.compile_dir(str(ROOT / "gui_rewalk"), quiet=2, force=True)
    ok = compileall.compile_dir(str(ROOT / "tools"), quiet=2, force=True) and ok
    results["compileall"] = "PASS" if ok else "FAIL"
    for p in sorted((ROOT / "gui_rewalk").rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        mod = ".".join(p.relative_to(ROOT).with_suffix("").parts)
        if mod.endswith(".__init__"):
            mod = mod[: -len(".__init__")]
        results["import:" + mod] = _run([PY, "-c", "import " + mod], 90)
    for p in sorted((ROOT / "tools").glob("test_*.py")):
        results["test:" + p.name] = _run([PY, str(p)], 300)
    for p in sorted((ROOT / "gui_rewalk").glob("run_*.py")):
        results["help:" + p.name] = _run([PY, str(p), "--help"], 120)
    return results


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--save-baseline", action="store_true")
    g.add_argument("--compare", action="store_true")
    args = ap.parse_args()
    results = collect()
    if args.save_baseline:
        BASELINE.parent.mkdir(exist_ok=True)
        BASELINE.write_text(json.dumps(results, indent=1, ensure_ascii=False),
                            encoding="utf-8")
        bad = sorted(k for k, v in results.items() if v != "PASS")
        print("baseline saved: %d checks, %d pre-existing non-PASS"
              % (len(results), len(bad)))
        for k in bad:
            print("  [pre-existing]", k, "->", results[k])
        return 0
    base = json.loads(BASELINE.read_text(encoding="utf-8"))
    new_fail = sorted(k for k, v in results.items()
                      if v != "PASS" and base.get(k) == "PASS")
    removed = sorted(k for k in base if k not in results)
    print("compare: %d checks, %d NEW failures, %d checks removed"
          % (len(results), len(new_fail), len(removed)))
    for k in new_fail:
        print("  [NEW FAIL]", k, "->", results[k])
    for k in removed:
        print("  [removed-check]", k)
    return 1 if new_fail else 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 2: 跑基线(预计 15-40 分钟,300+ 模块逐个子进程 import + 37 个单测)**

```bash
GPY="/c/Users/Admin/miniconda3/envs/guiwalk/python.exe"
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
"$GPY" tools/verify_cleanup.py --save-baseline | tee _scratch/baseline_run.log
```

Expected: 末行 `baseline saved: N checks, M pre-existing non-PASS`。M>0 正常(部分测试需模拟器/key 会 FAIL/TIMEOUT),原样记录即可——compare 只看**新增**失败。

- [ ] **Step 3: 自校验 compare 模式(未改任何代码时应零新增失败)**

```bash
"$GPY" tools/verify_cleanup.py --compare
echo "exit=$?"
```

Expected: `0 NEW failures` 且 `exit=0`。

- [ ] **Step 4: Commit**

```bash
git add tools/verify_cleanup.py
git commit -m "chore: offline verification harness with baseline compare for dead-code sweep"
```

---

### Task 3: 静态证据采集(vulture + 可达性 + flag 扫描)

**Files:**
- Create(不进 git): `_scratch/reachability.py`、`_scratch/collect_flags.py`
- Create(运行产物,不进 git): `_scratch/evidence/vulture_80.txt`、`_scratch/evidence/unreached.txt`、`_scratch/evidence/flags.md`

**Interfaces:**
- Produces: 三份证据文件,Task 6 汇总报告的原料。
- 注意: 可达性结果是**证据不是判决**——importlib 动态导入/字符串引用捕不到,每个候选仍须 grep 复核。

- [ ] **Step 1: 安装并运行 vulture**

```bash
GPY="/c/Users/Admin/miniconda3/envs/guiwalk/python.exe"
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
"$GPY" -m pip install vulture
"$GPY" -m vulture gui_rewalk tools --min-confidence 80 \
  --exclude "*visual_traversal*" > _scratch/evidence/vulture_80.txt
wc -l _scratch/evidence/vulture_80.txt
```

Expected: pip 安装成功;vulture 输出若干行 `path:line: unused function/variable/...`(exit code 非 0 属正常,有发现就非 0)。

- [ ] **Step 2: 写 _scratch/reachability.py(入口可达性分析)**

```python
"""Import-reachability from entry points. Unreached modules are dead-code
EVIDENCE (not verdict): dynamic imports are invisible to AST analysis."""
import ast
import pathlib
import subprocess
from collections import deque

ROOT = pathlib.Path(__file__).resolve().parents[1]

mod_index = {}
for p in (ROOT / "gui_rewalk").rglob("*.py"):
    if "__pycache__" in p.parts:
        continue
    parts = list(p.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    mod_index[".".join(parts)] = p                 # gui_rewalk.src....
    if parts and parts[0] == "gui_rewalk":
        mod_index[".".join(parts[1:])] = p         # src....(服务器风格)


def imports_of(path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return set()
    pkg = list(path.relative_to(ROOT).with_suffix("").parts)[:-1]
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                found.add(a.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg[: len(pkg) - node.level + 1]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod:
                found.add(mod)
                for a in node.names:
                    found.add(mod + "." + a.name)
    return found


def resolve(name):
    while name:
        if name in mod_index:
            return mod_index[name]
        name = name.rpartition(".")[0]
    return None


entries = sorted((ROOT / "gui_rewalk").glob("run_*.py")) \
        + sorted((ROOT / "tools").glob("*.py"))
seen, queue = set(), deque(entries)
while queue:
    f = queue.popleft()
    if f in seen:
        continue
    seen.add(f)
    for name in imports_of(f):
        t = resolve(name)
        if t and t not in seen:
            queue.append(t)

printed = set()
print("last-commit  module-file (unreached from any entry)")
for dotted in sorted(mod_index):
    p = mod_index[dotted]
    if p in seen or p in printed or not dotted.startswith("gui_rewalk."):
        continue
    printed.add(p)
    date = subprocess.run(
        ["git", "log", "-1", "--format=%cs", "--", str(p)],
        cwd=ROOT, capture_output=True, text=True).stdout.strip() or "????-??-??"
    print(f"{date}  {p.relative_to(ROOT)}")
```

- [ ] **Step 3: 运行可达性分析**

```bash
"$GPY" _scratch/reachability.py > _scratch/evidence/unreached.txt
cat _scratch/evidence/unreached.txt
```

Expected: 每行 `日期 + 相对路径` 的未达模块列表(可能为空)。人工抽查 2-3 行确认不是误报(比如被 run 脚本经 `importlib` 动态加载的模块)。

- [ ] **Step 4: 写并运行 _scratch/collect_flags.py(flag 档案骨架)**

```python
"""Scan module-level boolean flags + GUIWALK_* env switches -> markdown table."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
flag_pat = re.compile(r"^([A-Z][A-Z0-9_]{3,})\s*(?::\s*\w+)?\s*=\s*(True|False)\b")
env_pat = re.compile(r"GUIWALK_[A-Z_]+")

rows, seen = [], set()
for p in sorted((ROOT / "gui_rewalk").rglob("*.py")):
    if "__pycache__" in p.parts:
        continue
    rel = str(p.relative_to(ROOT)).replace("\\", "/")
    for i, line in enumerate(
            p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        m = flag_pat.match(line)
        if m and (rel, m.group(1)) not in seen:
            seen.add((rel, m.group(1)))
            rows.append((rel, i, m.group(1), m.group(2)))
        for e in env_pat.findall(line):
            if (rel, e) not in seen:
                seen.add((rel, e))
                rows.append((rel, i, e, "env"))

print("| 文件 | 行 | flag | 当前值 | 由来(D编号/模块文档) | 定性 | 建议 |")
print("|---|---|---|---|---|---|---|")
for rel, i, name, val in rows:
    print(f"| {rel} | {i} | {name} | {val} |  |  |  |")
```

```bash
"$GPY" _scratch/collect_flags.py > _scratch/evidence/flags.md
head -20 _scratch/evidence/flags.md
```

Expected: markdown 表,至少含已知条目 `SEARCH_PROBE_ENABLED | False`。后三列留空,Task 4 填。

---

### Task 4: 文档证据(flag 定性 + 候选最后改动时间)

**Files:**
- Modify(不进 git): `_scratch/evidence/flags.md`(填"由来/定性/建议"三列)
- Create(不进 git): `_scratch/evidence/candidates_dates.txt`

**Interfaces:**
- Consumes: Task 3 的三份证据文件。
- Produces: 填完定性的 flag 档案;每个删除候选的最后改动日期。定性只能取三值: `真退休` / `暂关待验证` / `留退路`,只有 `真退休` 可进删除建议。

- [ ] **Step 1: 通读设计文档,给每个 flag 填档**

依次阅读 `design/design_decisions.md`(D1-D22 全部)与 `design/modules/` 下相关模块文档,对 `_scratch/evidence/flags.md` 每一行填:由来(哪个 D 编号或模块文档哪节)、定性(`真退休`/`暂关待验证`/`留退路`)、建议(`删路径`/`留`)。**文档里查不到出处的 flag 一律定性 `留退路`、建议 `留`**(spec 风险对策 4)。

已知锚点(必须在表中核对到):
- `SEARCH_PROBE_ENABLED=False`(traversal.py:107)— D17,搜索框 discover-only,确认它是"暂关"还是"真退休"以文档原文为准;
- `FORM_FIELD_SUPPRESS_ENABLED=False` — G2 表单误伤退休(在 visual_perception.py,**属 WIP 文件,本轮只记录不动**)。

- [ ] **Step 2: 给每个删除候选取最后改动时间**

对 vulture/可达性产出的每个候选(函数级用 `-L :函数名:文件`,文件级用 `--`):

```bash
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
# 函数级示例:
git log -1 --format="%cs %h %s" -L :_probe_list_group:gui_rewalk/src/core/graph/traversal.py 2>/dev/null | head -1
# 文件级示例:
git log -1 --format="%cs %h %s" -- gui_rewalk/src/core/graph/traversal.py
# 结果逐条追加到 _scratch/evidence/candidates_dates.txt,格式: <日期> <路径>[:<函数>]
```

Expected: 每个候选一行日期记录。**日期在 3 周内(≥2026-06-16)的候选直接从删除建议中剔除**(用户指示:只清很久没用的)。

- [ ] **Step 3: 抽查验证定性质量**

随机抽 3 个"建议删"的候选,人工 grep 全仓确认零引用:

```bash
grep -rn "<候选名>" --include="*.py" --include="*.sh" --include="*.ps1" . | grep -v __pycache__
```

Expected: 每个候选的命中仅剩定义处与注释/文档,无真实调用。若发现真实调用,该候选改"留"并回查为什么静态分析漏了。

---

### Task 5: 仓库杂物盘点

**Files:**
- Create(不进 git): `_scratch/evidence/clutter.md`

**Interfaces:**
- Consumes: `ops/storage_convention.md`(判定标准)。
- Produces: 杂物清单,每项处置取值: `删` / `归位到 _scratch/` / `归位到 data/<date>/<app>/` / `留(用户决定)`。

- [ ] **Step 1: 列出根目录全部非 git 管理项与散落脚本**

```bash
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
git status --porcelain | grep "^??" > _scratch/evidence/untracked_raw.txt
ls -d *.js *.tgz _* run_*.ps1 run_*.sh run_*.bat 2>/dev/null
```

Expected: 覆盖已知杂物: `_js_check.js`、`_live_js.js`、`_page_script.js`、`_page_script2.js`、`_vis_v0/`、`_vis_par/`、`_vis_review/`、`_vis_final/`、`_mobile50/`、`_mobile_d31test/`、`_mobile_sample20/`、`_d18_viewer_data/`、`_mysecret/`、`_setting_graph.tgz`、`d16_result.tgz`、`d17_snapshot.tgz` 等。

- [ ] **Step 2: 按存储规范逐项分类写入 clutter.md**

写 `_scratch/evidence/clutter.md`,表头:

```
| 路径 | 类型 | 最后修改 | 判定依据(存储规范条款) | 处置建议 |
```

分类规则(来自 ops/storage_convention.md):一次性调试脚本(`_js_check.js` 等)→ `归位到 _scratch/`;数据快照 tgz → `留(用户决定)`(可能还要回看);采集产物目录(`_vis_*`、`_mobile*`)→ `归位到 data/ 版式` 或 `留(用户决定)`;`_mysecret/` → **必查内容**,若含密钥类敏感物单独标注绝不入 git 并提醒用户。每项附 `ls -la` 或 `stat` 的最后修改时间。

Expected: 全部根目录杂物有分类,无遗漏(对照 Step 1 输出逐一核销)。

---

### Task 6: 汇总盘点报告(附完整代码块,可直接外审)

**Files:**
- Create: `design/dead_code_inventory_260707.md`

**Interfaces:**
- Consumes: `_scratch/evidence/` 下全部证据文件。
- Produces: 四类盘点报告,进 git。**这是给另一个对话外审的独立文档,必须自包含**——外审方看不到仓库,所有代码必须原文贴在报告里。

- [ ] **Step 1: 按以下固定格式汇总报告**

报告结构:

````markdown
# 死代码盘点报告 260707

生成方法: vulture(min-confidence 80) + 入口可达性分析 + git log 时间证据
+ design_decisions.md/design/modules/ 文档对照 + ops/storage_convention.md。
判定门槛: 零引用 + ≥3周无改动 + 文档确认废弃,三条齐才建议删。
恢复路径类(hard reset/resync/coord recovery/observation recovery)一律默认留。

## ① 铁证死代码(建议删,逐条报审)

### 候选 1-1: <函数/代码块名>
- 位置: <path>:<start>-<end>
- 证据: 调用方=0(grep 全仓 N 处命中,均为定义/注释);最后改动 <日期>(git log -L);vulture 置信度 <N>%
- 文档依据: <design_decisions.md D..> / <模块文档章节> 原话摘要
- 建议: 删
- 代码原文:
```python
<完整代码块,一字不改>
```

## ② 退休 flag 及整条路径(逐个报审)

### 候选 2-1: <FLAG 名>
- flag 位置与当前值 / 由来 D 编号 / 定性(真退休|暂关待验证|留退路)
- 该 flag 守护的全部代码块位置清单 + 每块完整代码原文(格式同上)
- 建议: 删路径 / 留

## ③ 默认留(仅备案,不删)
逐条: 位置 + 一句话理由(恢复路径 / 文档查不到出处 / 3周内改过 / WIP 文件)。

## ④ 仓库杂物
贴入 clutter.md 全表。

## 附: flag 档案全表
贴入 flags.md 全表。
````

代码块长度规则: ≤400 行贴全文;>400 行的整文件候选贴"全部函数签名清单 + 首尾各 30 行",并注明总行数与"需要全文可再取"。

- [ ] **Step 2: 报告自检**

核对: ①每个"建议删"候选三条证据齐全且日期 <2026-06-16;②类别③里 WIP 文件(scenario_executor.py 等 9 个)的候选全部标注"留到 WIP 提交后";③visual_traversal/ 无任何删除建议;④杂物表与 Task 5 Step 1 输出逐项对得上。

- [ ] **Step 3: Commit**

```bash
git add design/dead_code_inventory_260707.md
git commit -m "docs: dead-code inventory report 260707 (for external review)"
```

---

### Task 7: 用户报审门(硬门禁)

**Files:** 无新文件;可能修订 `design/dead_code_inventory_260707.md`。

**Interfaces:**
- Produces: 每个候选的最终判决(`批删` / `否决留下`),写回报告的"判决"列;批删候选按模块分组为批次清单,供 Task 8 消费。

- [ ] **Step 1: 交付报告并停止**

把 `design/dead_code_inventory_260707.md` 全文输出给用户(用户会转给另一个对话外审)。**在用户给出判决前,不执行任何删除操作。**

- [ ] **Step 2: 回收判决并写回报告**

用户返回判决后,在报告每个候选下追加 `- 判决: 批删/否决(理由)`,把批删候选按模块分组成批次表(批次号/模块/候选编号列表)追加到报告末尾。

- [ ] **Step 3: Commit 判决版报告**

```bash
git add design/dead_code_inventory_260707.md
git commit -m "docs: inventory verdicts recorded after external review"
```

---

### Task 8: 分批删除(参数化流程,每个批准批次重复执行)

**Files:**(每批不同,以判决批次表为准)
- Modify: 该批次涉及的源码文件
- Modify: `design/modules/<对应模块>.md`(修改历史)

**Interfaces:**
- Consumes: Task 7 的批次表;`tools/verify_cleanup.py --compare`。
- Produces: 每批一个 commit;全部批次完成后源码中无该批候选的残留引用。

对**每一个批准批次**依次执行(严格一批完成再下一批):

- [ ] **Step 1: 按报告的"位置+代码原文"精确删除该批候选**

用编辑工具按报告标注的行段删除;若删的是 flag 整条路径,连同 flag 常量定义、`if FLAG:` 分支和只被该路径引用的辅助函数一起删,保留分支外的公共逻辑。

- [ ] **Step 2: 残留引用检查**

```bash
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
grep -rn "<本批每个被删符号名>" --include="*.py" . | grep -v __pycache__ | grep -v dead_code_inventory
```

Expected: 零命中(报告文档里的记录除外)。有命中则处理完再继续。

- [ ] **Step 3: 清字节码缓存并跑验证**

```bash
find gui_rewalk tools -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null
GPY="/c/Users/Admin/miniconda3/envs/guiwalk/python.exe"
"$GPY" tools/verify_cleanup.py --compare
echo "exit=$?"
```

Expected: `0 NEW failures`、`exit=0`。有新增失败→立即修复或 `git checkout -- <文件>` 回退本批,查明后重来。`[removed-check]` 行(被删脚本对应的检查项消失)属预期,逐条确认对应的是本批删除物。

- [ ] **Step 4: 更新模块文档**

在 `design/modules/<模块>.md` 修改历史追加一行: 日期 + "移除 <内容>(dead_code_inventory_260707 候选 <编号>,外审批删)"。

- [ ] **Step 5: Commit(只 stage 本批文件,逐一列名)**

```bash
git status --porcelain   # 人工核对: 只有本批文件 + 模块文档变动; WIP 9 文件绝不在 stage 列表
git add <本批源码文件逐个列出> design/modules/<模块>.md
git commit -m "chore(dead-code): remove <内容摘要> (inventory <候选编号列表>)"
```

杂物批次(类别④)同样走本流程,Step 2/3 改为: 归位用 `git mv`(git 管理项)或 `mv`(未跟踪项),移动后跑一次 `--compare` 确认没有脚本以硬路径引用被移走的文件(`grep -rn "<原文件名>" --include="*.py" --include="*.sh" --include="*.ps1" .`)。

---

### Task 9: 收尾复扫与总结

**Files:**
- Modify: `design/dead_code_inventory_260707.md`(追加执行结果节)

**Interfaces:**
- Consumes: 全部批次完成后的工作区。
- Produces: 清理后无新孤儿的证明 + 执行总结,分支可交付。

- [ ] **Step 1: vulture 复扫对比**

```bash
GPY="/c/Users/Admin/miniconda3/envs/guiwalk/python.exe"
cd "/c/Users/Admin/Desktop/GUI agent/mywork"
"$GPY" -m vulture gui_rewalk tools --min-confidence 80 \
  --exclude "*visual_traversal*" > _scratch/evidence/vulture_80_after.txt
diff _scratch/evidence/vulture_80.txt _scratch/evidence/vulture_80_after.txt | head -50
```

Expected: after 版行数 ≤ before 版;**无新增行**(删除不应制造新孤儿)。有新增行→该符号因本轮删除失去唯一调用方,回到 Task 7 流程补报审(小批量可直接问用户)。

- [ ] **Step 2: 最终全量验证**

```bash
"$GPY" tools/verify_cleanup.py --compare
echo "exit=$?"
```

Expected: `0 NEW failures`、`exit=0`。

- [ ] **Step 3: 追加执行总结并 commit**

在报告末尾追加"执行结果"节: 删除总行数(`git diff --stat feat/visual-traversal..HEAD` 摘要)、各批次 commit hash、否决留下的候选数、vulture 前后对比结论。

```bash
git add design/dead_code_inventory_260707.md
git commit -m "docs: dead-code sweep execution summary"
```

- [ ] **Step 4: 交付提醒**

向用户汇报: 分支 `chore/dead-code-sweep` 完成,合回 `feat/visual-traversal` 由用户决定;js1 / deploy-asr 两台部署机 pull 后注意各自本地脚本(server_env.sh、软链)不受影响;真实遍历级验证留到下次正常跑任务时顺带确认(spec 约定)。
