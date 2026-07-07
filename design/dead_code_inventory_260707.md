# 死代码盘点报告 260707

> 本文件为**外审专用自包含文档**。外审方看不到本仓库,故所有被判候选的完整代码原文、证据、判据全部内联于此,无需仓库访问即可通读并复核。分支 `chore/dead-code-sweep`。生成者:小克(XiaoKe)。日期 2026-07-07。

---

## 0. 方法论(三源证据 + 判定门槛)

### 0.1 三源证据法
每个候选的"生死"结论由三条独立证据交叉得出,任一缺失即不建议删:

1. **静态可达性 / 引用计数**(vulture + 全仓 grep + 入口可达性)
   - `vulture --min-confidence 80`(=vulture_80)扫出高置信度死 import/变量;
   - **补充 vulture_60**:80 档只报 import/var,漏报了整段"零调用的函数/类/方法"(vulture 对函数默认给 60% 置信度)。为覆盖函数级死码,额外跑 `--min-confidence 60` 得 43 个 function/class/method 候选,逐条人工复核。这是本轮把 43 个函数候选纳入范围的原因。
   - **入口可达性盲区修复**:纯 vulture 是 AST 静态分析,看不到跨模块延迟 import 与函数内局部 import。为堵这个盲区,对每个候选额外做**全 live 源树 grep**(gui_rewalk/ tools/ ops/,排除 OSWorld/OmniParser 第三方目录与 `_*`/collections/data 快照副本),人工确认调用点。此步当场翻案两例误报(见 §0.4)。
2. **时间证据**(git log -L 函数级最后改动日期)——见 §0.3 门槛。
3. **文档对照**(`design/design_decisions.md` 的 D 编号、`design/modules/` 模块文档、`ops/storage_convention.md`)——确认"设计上是否已明确废弃",还是"实现完待接线/演进中"。

### 0.2 判定门槛(三条齐才建议删)
> **零引用 + ≥3周无改动 + 文档确认废弃(或名字/注释自证废弃),三条齐才建议删。**

- 恢复路径类函数(hard reset / resync / coord recovery / observation recovery)一律**默认留**,不因零引用而删——它们是采集失败时的兜底,静态看似冷但线上关键。本轮 43 个候选中**无一命中恢复路径**(相关函数均有活跃调用者、不在 vulture 名单),故"因恢复路径豁免"条目 = 0 条,此项为"不适用",记录在案。
- 设计文档与静态证据矛盾时(文档说"保留/演进中" vs 静态"零调用"),**一律站 KEEP**。

### 0.3 时间门槛:`< 2026-06-16`
凡函数级最后改动日期 **≥ 2026-06-16**(距报告日不足 3 周)的候选,一律剔除删除建议、改判"留(3周内改动)"——近期动过的代码更可能是在写/待接线,不是废弃。本轮据此剔除 3 例(`command_planner.py` 2026-06-17、`_get_app_window_bbox` 2026-07-06、`scenario_executor._online_explore` 2026-06-26)。

### 0.4 诚实的局限(必须交代给外审)
- **AST 静态分析看不到动态调用**:`getattr`/反射/`eval`/duck-typing/框架回调/上游 OSWorld parity 调用,vulture 与 grep 都无法覆盖。本报告对控制器 API 表面(osworld_reload.py 的 get_*/execute_action/end_recording)与上游 OmniParser 工具包(utils.py)一律保守留退路,正因这个盲区。真要下线这类模块,应作"整模块专项评估",而非逐函数删。
- **grep 翻案的两例误报**(vulture 判死但实有调用者,已强制改留):
  - `utils.py:34 get_caption_model_processor` —— `run_visual_traversal.py:138` 真实调用,vulture 漏在**函数内局部 import**。
  - `traversal.py:13438 _get_app_window_bbox` —— `visual_engine.py:2567/2575` 真实调用,vulture 漏在**跨模块延迟 import**。
- **WIP 文件不动**:`git status` 中已修改但未提交的文件(scenario_executor.py、transition_viewer.py、capability_synthesizer.py、run_parallel_collect.py、`visual_traversal/` 全部、visual_perception.py)内的候选**本轮只记录不删**,留到 WIP 提交后再评。
- **visual_traversal/ 目录零删除建议**:该目录是当前主攻的纯视觉遍历 WIP,本报告对其**不提任何删除**。

### 0.5 基线(回归护栏,来自 Task 2)
删除操作以离线验证套件 `tools/verify_cleanup.py` 的基线为准:
- **134 项检查** = 1 compileall + 90 module import + 37 offline test + 6 `--help` smoke。
- **25 项预存非 PASS**(环境事实,非回归):16 import FAIL(需运行中 VM/模拟器端点或截图 fixture)+ 9 test FAIL(需 fixture/模拟器/API key)。
- 基线建立时 `--compare` = **0 NEW failures, exit=0**。后续任何删除批次都以 `--compare` 只看"新增失败"来判定是否引入回归。

### 0.6 范围与统计一览
- vulture_60 函数/类/方法候选 **43 个**:真退休(建议删)**10** + 留 **33**。
- flag 档案 **14 行**:真退休 **0**(暂关待验证 5 + 留退路 9),建议删路径 **0**。
- vulture_80 的 24 条 import/var:分档处置(随死函数删 / 独立死 import 可删 / config·prompt 资产留 / WIP·测试内噪声留),详见 §5。
- 仓库杂物 **127 行盘点**:brief 列的 13 项根目录杂物**已被另一会话删除(已核销)**;`collections/`(550M)+ 若干 `.tgz` 快照 = 待用户决定。

---

## ① 铁证死代码(建议删,逐条报审)

> 共 **10 条**,全部满足:零引用 + 函数级最后改动 `< 2026-06-16` + 文档/注释/名字自证废弃。均**非恢复路径**、**非 WIP 文件**。删除前 Task 8 批次再做一次全仓 grep 复核动态引用。

---

### 候选 1-1: `_get_semantic_description`(traversal.py)
- **位置**: `gui_rewalk/src/core/graph/traversal.py:11204-11247`
- **证据**: 调用方=0(全 live 树 grep 仅命中定义处 11204 + 紧邻注释 11250 `Pixel-diff transition analysis (replaces _get_semantic_description)`,无 import、无调用);最后改动 **2026-06-04**(818fe160,< 06-16 ✓);vulture 置信度 60%(函数级)。
- **文档依据**: 紧邻源码注释**自证被取代**——第 11250 行明写"replaces _get_semantic_description"。曾是 Phase 5 reverse-inference 边语义描述入口(调 agent 做 before/after 截图语义推断),现已被"像素差 transition 分析"接管。
- **运行逻辑分析**: 触发条件=曾在边生成时算语义描述;现任何遍历路径都不再走它。删除影响=无运行影响(替代者注释已声明)。非恢复路径。删后可一并清理紧邻历史注释(可选)。
- **建议**: 删
- **代码原文**:
```python
def _get_semantic_description(
    agent,
    before_screenshot_path: str,
    after_screenshot_path: str,
    element_label: str,
    action: Any,
    app_name: str,
) -> tuple[str, int, int]:
    """Call the reverse-inference pipeline to get a semantic description.

    Returns (description, prompt_tokens, completion_tokens).
    Falls back to the element label if reverse inference fails.
    """
    if not before_screenshot_path or not after_screenshot_path:
        return element_label, 0, 0

    action_main = action[0] if isinstance(action, list) else action
    action_type = action_main.get("action_type", "CLICK") if isinstance(action_main, dict) else "CLICK"
    action_json_str = json.dumps(action_main) if isinstance(action_main, dict) else "{}"

    traj_step = {
        "action_type": action_type,
        "action_json": action_json_str,
        "screen_before": before_screenshot_path,
        "screen_after": after_screenshot_path,
    }

    try:
        results = _process_trajectory_raw(
            [traj_step], app_name, agent=agent,
            screenshot_dir=os.path.dirname(before_screenshot_path),
        )
        if results and len(results) > 0:
            r = results[0]
            pt = r.get("reverse_prompt_token", 0)
            ct = r.get("reverse_completion_token", 0)
            desc = r.get("high_level_instruction", "")
            if desc:
                return desc, pt, ct
            return element_label, pt, ct
    except Exception as e:
        logger.debug("Reverse inference failed: %s", e)

    return element_label, 0, 0
```

---

### 候选 1-2: `_is_node_local_or_non_navigation_uid`(traversal.py)
- **位置**: `gui_rewalk/src/core/graph/traversal.py:5966-5997`
- **证据**: 调用方=0(live 树 grep 仅定义处);最后改动 **2026-06-04**(818fe160,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: ledger/边推断过滤逻辑遗留;ledger 权威前沿逻辑已改由 `visual_engine` 的 `GUIWALK_LEDGER_FRONTIER` 承接(见 §2 flag 档案)。与候选 1-3 是同批 ledger 边处理遗留。
- **运行逻辑分析**: 触发条件=纯判定函数,判断某 uid/element_id 是否属 node-local 或非导航类(shallow/display/dangerous);现无任何调用点激活。删除影响=无(纯函数无副作用)。非恢复路径。
- **建议**: 删
- **代码原文**:
```python
def _is_node_local_or_non_navigation_uid(
    node_data: Dict[str, Any],
    uid: str,
    element_id: str = "",
) -> bool:
    if not uid and not element_id:
        return False
    for elem in node_data.get("elements", []) or []:
        if not isinstance(elem, dict):
            continue
        same = (
            uid and str(elem.get("global_uid", "") or "") == uid
        ) or (
            element_id and str(elem.get("id", "") or "") == str(element_id)
        )
        if same and str(elem.get("vlm_category", "") or "").lower() in {
            "shallow", "display", "dangerous",
        }:
            return True

    for fn in (
        node_data.get("node_local_functions")
        or node_data.get("shallow_node_local_functions")
        or []
    ):
        if not isinstance(fn, dict):
            continue
        if uid and str(fn.get("global_uid", "") or "") == uid:
            return True
        if element_id and str(fn.get("element_id", "") or "") == str(element_id):
            return True
    return False
```

---

### 候选 1-3: `_remove_inferred_edges_for_uids`(traversal.py)
- **位置**: `gui_rewalk/src/core/graph/traversal.py:6000-6029`
- **证据**: 调用方=0(live 树 grep 仅定义处);最后改动 **2026-06-04**(818fe160,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: 配合旧 ledger 前沿修剪;调用点已移除(同 1-2,ledger 前沿改由 `GUIWALK_LEDGER_FRONTIER` 承接)。
- **运行逻辑分析**: 触发条件=从图上删除指定 uid 集合的 inferred 边(`action.type=="inferred"`);既无人调用则不产生任何边删除。删除影响=无运行影响。非恢复路径。
- **建议**: 删
- **代码原文**:
```python
def _remove_inferred_edges_for_uids(
    graph: StateGraph,
    state_id: str,
    skip_uids: set,
) -> int:
    if state_id not in graph.graph or not skip_uids:
        return 0
    node_data = graph.graph.nodes.get(state_id, {})
    skip_ids = {
        str(elem.get("id", "") or "")
        for elem in node_data.get("elements", []) or []
        if str(elem.get("global_uid", "") or "") in skip_uids
    }
    skip_prefixes = {
        str(uid)[:8] for uid in skip_uids if uid
    }
    to_remove: List[tuple[str, str]] = []
    for _src, dst, data in list(graph.graph.out_edges(state_id, data=True)):
        action = data.get("action", {})
        if not isinstance(action, dict) or action.get("type") != "inferred":
            continue
        element_id = str(data.get("element_id", "") or "")
        semantic = str(data.get("semantic_description", "") or "")
        if element_id in skip_ids or any(prefix and prefix in semantic for prefix in skip_prefixes):
            to_remove.append((state_id, dst))

    for src, dst in to_remove:
        if graph.graph.has_edge(src, dst):
            graph.graph.remove_edge(src, dst)
    return len(to_remove)
```

---

### 候选 1-4: `filter_elements_yolo_with_window_rect`(app_filter.py)
- **位置**: `gui_rewalk/src/core/graph/app_filter.py:1024-1060`
- **证据**: 调用方=0(live 树命中:定义处 1024 + `traversal.py:47` 的 **import**;该 import 本身即 vulture_80 未用 import 之一——import 后无任何使用);最后改动 **2026-06-04**(818fe160,< 06-16 ✓);vulture 置信度 60%(函数)/import 90%。
- **文档依据**: MEMORY `vlm-grounding-element-source` 记录项目**已决定改纯 VLM grounding、弃 YOLO+OCR**。此 YOLO 检测框 + 窗口 rect 过滤路径不再激活。
- **运行逻辑分析**: 触发条件=YOLO 二级路径过滤元素;项目转向纯 VLM 后不走。删除影响=无运行影响,但须**连同 `traversal.py:43/47` 那条未用 import 一起删**(见 §5 L1),否则留下悬空 import。非恢复路径。
- **建议**: 删(+ 附带删 traversal.py 未用 import)
- **代码原文**:
```python
def filter_elements_yolo_with_window_rect(
    yolo_boxes: List[List[int]],
    logits: Optional[List[float]],
    window_rect: Tuple[int, int, int, int],
    margin: int = 20,
) -> Tuple[List[List[int]], Optional[List[float]]]:
    """Keep only YOLO boxes whose centre falls inside *window_rect* ± *margin*.

    Parameters
    ----------
    yolo_boxes : list of ``[x_min, y_min, x_max, y_max]``
    logits : optional parallel list of confidence scores
    window_rect : ``(x, y, width, height)``
    margin : pixel margin to catch floating menus / shadows

    Returns
    -------
    (filtered_boxes, filtered_logits)
    """
    wx, wy, ww, wh = window_rect
    x_lo = wx - margin
    y_lo = wy - margin
    x_hi = wx + ww + margin
    y_hi = wy + wh + margin

    kept_boxes: List[List[int]] = []
    kept_logits: Optional[List[float]] = [] if logits is not None else None

    for i, box in enumerate(yolo_boxes):
        cx = (box[0] + box[2]) / 2
        cy = (box[1] + box[3]) / 2
        if x_lo <= cx <= x_hi and y_lo <= cy <= y_hi:
            kept_boxes.append(box)
            if kept_logits is not None and logits is not None:
                kept_logits.append(logits[i])

    return kept_boxes, kept_logits
```
> 连带删除项(vulture_80,随本函数一起):`gui_rewalk/src/core/graph/traversal.py:43,47` 的 `from .app_filter import (... filter_elements_yolo_with_window_rect ...)` 这一名(保留同 import 块内在用的 `UIElement`/`check_app_focused`/`extract_all_visible_elements`/`filter_nodes_for_app`/`get_window_rect_from_a11y` 等,仅摘掉 `filter_elements_yolo_with_window_rect` 这一行)。

---

### 候选 1-5: `find_state_with_unvisited`(state_graph.py)
- **位置**: `gui_rewalk/src/core/graph/state_graph.py:852-859`
- **证据**: 调用方=0(live 树命中:定义处 852 + `traversal.py:3166` 的**注释** `Unlike graph.find_state_with_unvisited() this also consults...`,无真实调用);最后改动 **2026-06-04**(818fe160,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: traversal 自带**更强的内联版本**(叠加更多判据),源码注释明写取代关系。
- **运行逻辑分析**: 触发条件=遍历任一可达且有未访问元素的状态;已被 traversal 内联版本替换。删除影响=无(是 StateGraph public 方法,删 public API 需留意反射调用,但全仓 grep 0 命中 getattr/动态调用)。非恢复路径。删前 Task 8 再确认无反射调用。
- **建议**: 删
- **代码原文**:
```python
    def find_state_with_unvisited(self) -> Optional[str]:
        """Find any reachable state that still has unvisited elements."""
        for node_id, data in self.graph.nodes(data=True):
            if data.get("unreachable"):
                continue
            if self.get_unvisited_elements(node_id):
                return node_id
        return None
```

---

### 候选 1-6: `open_app`(random_walker/walker.py)
- **位置**: `gui_rewalk/src/core/random_walker/walker.py:439-477`
- **证据**: 调用方=0(live 树命中:定义处 439 + `walker.py:339` 的**注释掉的**调用 `# obs = open_app(...)` + `env/prompts.py` 里无关的 `open_app` action_type 字符串);最后改动 **2026-06-04**(5474c94e,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: commit 5474c94e "Restore random_walker pipeline as graph exploration entry" ——random_walker 被重建为图探索入口后,旧 openapp 流程(`ocr.detect_gui` + `call_gpt`,函数体内 `call_gpt` 亦已注释)成遗留。
- **运行逻辑分析**: 触发条件=旧 openapp 决策流程;唯一调用已注释。删除影响=无运行影响(虽在活跃入口模块内,函数本身是死遗留)。非恢复路径。walker 是活跃入口,Task 8 删前再确认无动态引用。
- **建议**: 删(删前批次确认)
- **代码原文**:
```python
def open_app(app_name, env, agent, ocr, img, screenshot_dir, i):

    ui_elements, logits = ocr.detect_gui(img)
    # 将 ui_elements 转换为指定格式
    image_detect_array = ocr.draw_bbox(img, ui_elements, logits)

    user_prompt = f"bbox id num: {len(ui_elements)}, return the id from 0 to {len(ui_elements) - 1}"
    sys_prompt = SYS_TASK_OPENAPP
    prompt = sys_prompt + user_prompt
    # if failed_task:
    #     user_prompt += f" Note that these tasks {failed_task} are too hard for the agent, propose a simplier one."
    
    screen_before = save_image(img, screenshot_dir, f"openapp_{i}", "before")
    
    try:
        # llm_output = call_gpt(sys_prompt, user_prompt, img)
        response = agent.predict_mm(prompt, [image_detect_array])
        input_string = response[0]
        prompt_token = response[1]
        completion_token = response[2]
        retry_counter = response[3]
        response_json = parse_json(input_string)
        
        thoughts = response_json.get("thoughts", None)
        action = response_json.get("action", None)
        content = response_json.get("content", None)
        
        action_json_dict = parse_action_from_ocr_detect(content, action, ui_elements)
        obs = env.step(action_json_dict, pause=2)
        
        screen_after = save_image(obs, screenshot_dir, f"openapp_{i}", "after")
        
        return obs
        
    except Exception as e:
        print(f"Error: {e}. Retrying...")
        time.sleep(10)

    time.sleep(3.0)
```

---

### 候选 1-7: `_key_for_elem`(tools/compare_vlm_first.py)
- **位置**: `tools/compare_vlm_first.py:62-64`
- **证据**: 调用方=0(live 树仅定义处);最后改动 **2026-06-11**(bfd98172,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: 无(dev 对比脚本内部私有 helper)。
- **运行逻辑分析**: 触发条件=该对比脚本内 elem→key 私有 helper;脚本主流程改用 `_match_by_coord`(坐标邻近匹配),此 name+xy key 未被调。删除影响=无(脚本内死码)。非恢复路径。
- **建议**: 删(dev 工具内死码,风险低)
- **代码原文**:
```python
def _key_for_elem(name: str, x: float, y: float) -> str:
    """Stable identity for diffing element sets across the two pathways."""
    return f"{(name or '').strip().lower()}|{int(x)}|{int(y)}"
```

---

### 候选 1-8: `_short_action`(tools/design_capabilities.py)
- **位置**: `tools/design_capabilities.py:82-88`
- **证据**: 调用方=0(live 树仅定义处);最后改动 **2026-06-11**(bfd98172,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: 无(脚本内部 helper)。
- **运行逻辑分析**: 触发条件=缩写 action 文本的私有 helper;脚本未用。删除影响=无。非恢复路径。
- **建议**: 删
- **代码原文**:
```python
def _short_action(action: Any) -> str:
    if isinstance(action, dict):
        t = action.get("type") or "click"
        return str(t)
    if isinstance(action, list):
        return "+".join(str((a or {}).get("type", "?")) for a in action)
    return "click"
```

---

### 候选 1-9: `backup_file`(tools/read_pq.py)
- **位置**: `tools/read_pq.py:21-43`
- **证据**: 调用方=0(live 树仅定义处;脚本内注释 `# 备份文件（如果需要）` 明示未启用);最后改动 **2025-10-27**(81f0e63d,最久远,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: 无(parquet 读取脚本内备份 helper)。
- **运行逻辑分析**: 触发条件=备份原始文件;脚本主流程未用(注释"如果需要")。删除影响=无。非恢复路径。
- **建议**: 删
- **代码原文**:
```python
def backup_file(file_path):
    """
    备份原始文件

    参数:
    file_path: 要备份的文件路径

    返回:
    备份文件路径
    """
    if not os.path.exists(file_path):
        print(f"错误: 文件 {file_path} 不存在")
        return None

    # 创建备份文件名（添加时间戳）
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{file_path}.{timestamp}."

    # 复制文件
    shutil.copy2(file_path, backup_path)
    print(f"已创建备份: {backup_path}")

    return backup_path
```

---

### 候选 1-10: `draw_label`(tools/render_node_category_demo.py)
- **位置**: `tools/render_node_category_demo.py:196-201`
- **证据**: 调用方=0(live 树仅定义处;同文件另有在用的 `draw_box`/`draw_legend`,唯 `draw_label` 无调用);最后改动 **2026-06-11**(bfd98172,< 06-16 ✓);vulture 置信度 60%。
- **文档依据**: 无(demo 渲染脚本内画标签 helper)。
- **运行逻辑分析**: 触发条件=在图上画圆角标签底 helper;demo 主流程画框走 `draw_box`(内联自绘 badge),`draw_label` 未被调。删除影响=无。非恢复路径。
- **建议**: 删
- **代码原文**:
```python
def draw_label(draw: ImageDraw.ImageDraw, xy: Tuple[int, int], text: str, color: Tuple[int, int, int], fnt: ImageFont.ImageFont) -> None:
    x, y = xy
    tw, th = _text_size(draw, text, fnt)
    pad = 4
    draw.rounded_rectangle([x, y, x + tw + pad * 2, y + th + pad * 2], radius=4, fill=(255, 255, 255, 235), outline=color, width=2)
    draw.text((x + pad, y + pad - 1), text, fill=(15, 24, 38), font=fnt)
```

---

## ② 退休 flag 及整条路径

> **结论:本轮 0 个 flag 达到"真退休"门槛,故建议删路径 = 0 条。** 14 行 flag 全部判"留"(5 暂关待验证 + 9 留退路)。
>
> "真退休"门槛需要:文档明证已弃用 **且** 无逆转意图。逐条核对后无一满足:
> - **暂关待验证(5)**:有 design 文档出处但默认关/observer-only/待默认开——`SCROLL_MAP`、`GRAPH_ROUTER`(×2)、`REGION_IDENTITY`、`LEDGER_FRONTIER`。功能演进中,删了会丢可逆能力。
> - **留退路(9)**:`ANDROID_A11Y` / `LLM_CONNECT_TIMEOUT` / `LLM_TIMEOUT` / `EVALUATE_TRAJECTORY` / `SEARCH_PROBE_ENABLED` / `REVIEW_DEBUG`(×2) / `SYSTEM_UI_BAND_ENABLED` / `FORM_FIELD_SUPPRESS_ENABLED`。其中无正式 design 文档出处者一律按"spec 风险对策 4"留;`SEARCH_PROBE_ENABLED` 虽 D17 关闭但 D17 明言"最小可逆"→留退路。
> - **11/14 行位于 WIP 文件**(`visual_traversal/` 全部 + `visual_perception.py`),处置=留到 WIP 提交后。
>
> 因 0 flag 建议删,本节不贴"守护代码块"原文(无删除动作);外审若要 second-guess 某 flag 的定性,请直接看下方 **§7 flag 档案全表**——那正是外审要挑战的对象。若外审判某 flag 应"真退休删路径",可在 §8 判决表外单独提出,由 owner 复核该 flag 守护的代码块。

---

## ③ 默认留(仅备案,不删)——33 个函数候选

> 43 个 vulture_60 函数候选中,除 ① 的 10 个,其余 **33 个**判"留"。理由归五类:①有真实调用者(vulture 误报);②API 表面/上游 parity(动态调用盲区);③文档明列"演进中/待接线"(设计意图 vs 静态矛盾时站 KEEP);④3周内改动(≥2026-06-16);⑤WIP 文件内。

| # | 候选 | 位置 | 最后改动 | 留的理由(一句话) |
|---|---|---|---|---|
| 3-1 | `_get_app_window_bbox` | traversal.py:13438 | 2026-07-06 | **有真实调用者**(visual_engine.py:2567/2575 跨模块延迟 import)+ 3周内改动,双重留 |
| 3-2 | `find_paths` | state_graph.py:814 | 2026-06-04 | 图路径 API 表面(nx.all_simple_paths),与 shortest_path/annotate_path 成套供 rollout,无明确弃用→留退路 |
| 3-3 | `annotate_path` | state_graph.py:830 | 2026-06-04 | docstring 明言"供 live rollout 看哪些跳真执行",为下游 rollout 设计的 API 表面(D13)→留退路 |
| 3-4 | `discover_scrollable_elements` | scroll_discovery.py:45 | 2026-06-04 | D10/D11 明列 scroll_discovery 为待演进 SCROLL_DISCOVERY 基座;文档 vs 静态矛盾站 KEEP;同行 import 含在用的 `_has_scrollbar` |
| 3-5 | `is_android_app` | mobile_ops.py:50 | 2026-06-11 | 活跃移动端模块内通用判定 helper,易被后续接回→留退路(小函数低收益) |
| 3-6 | `is_visited` | exploration_memory.py:372 | 2026-06-04 | D16 结构身份核心模块(高频改动区)的 public 查询 API,保守留避免连带 |
| 3-7 | `get_file` | osworld_reload.py:183 | 2026-01-28 | OSWorld 控制器标准 API 表面,取证/落盘流程可能动态调→留退路 |
| 3-8 | `execute_action` | osworld_reload.py:241 | 2026-01-28 | 控制器动作分派 API(桌面代码路径动态调),删破坏上游 parity→留退路 |
| 3-9 | `end_recording` | osworld_reload.py:624 | 2026-01-28 | 与 start_recording 成对的录制 API 表面,删破坏对称性/parity→留退路 |
| 3-10 | `end_recording` | android_controller.py:534 | 2026-06-11 | 同上(android 端注明 no-op),成对 API 表面→留退路 |
| 3-11 | `get_vm_window_size` | osworld_reload.py:678 | 2026-01-28 | 控制器只读 getter API,评测/取证/上游常动态调→留退路 |
| 3-12 | `get_vm_wallpaper` | osworld_reload.py:700 | 2026-01-28 | 同上(getter API 表面)→留退路 |
| 3-13 | `get_vm_desktop_path` | osworld_reload.py:722 | 2026-01-28 | 同上(getter API 表面)→留退路 |
| 3-14 | `get_vm_directory_tree` | osworld_reload.py:744 | 2026-01-28 | 同上(getter API 表面)→留退路 |
| 3-15 | `evaluate` | desktop_gui_gen_env.py:436 | 2026-01-28 | 由 `EVALUATE_TRAJECTORY`(=False)门控的评估特性入口,与该 flag 一致处置→留退路 |
| 3-16 | `get_caption_model_processor` | utils.py:34 | 2026-01-28 | **有真实调用者**(run_visual_traversal.py:138,vulture 漏在函数内局部 import)→整个 OmniParser 工具包从入口可达 |
| 3-17 | `remove_overlap` | utils.py:165 | 2026-01-28 | OmniParser 工具包(经 3-16 从入口可达),桌面装配未拆→整包评估超本轮范围,留退路 |
| 3-18 | `load_image` | utils.py:302 | 2026-01-28 | 同 OmniParser 工具包→留退路 |
| 3-19 | `check_point_in_box` | utils.py:442 | 2026-01-28 | 同 OmniParser 工具包→留退路 |
| 3-20 | `get_som_labeled_img` | utils.py:508 | 2026-01-28 | OmniParser SoM 标注核心,tools/run_omniparser_poc.py 引用→留退路 |
| 3-21 | `get_xywh_yolo` | utils.py:600 | 2026-01-28 | 同 OmniParser 工具包→留退路 |
| 3-22 | `check_ocr_box` | utils.py:605 | 2026-01-28 | OmniParser OCR 框检测,compare_yolo_vs_omniparser.py:14 import→留退路 |
| 3-23 | `paddle_ocr_box` | utils.py:646 | 2026-01-28 | 同 OmniParser 工具包→留退路 |
| 3-24 | `get_frontier_prompt` | feature_inventory.py:487 | 2026-06-04 | Phase 2 场景生成能力清单表面(旧 frontier prompt),scenario 模块群可复用→留退路 |
| 3-25 | `get_enrichment` | graph_enricher.py:187 | 2026-06-04 | scenario Phase 2 图节点富化表面,未接主链但属模块表面→留退路 |
| 3-26 | `match_current_state` | graph_supplement.py:62 | 2026-06-04 | 与 D19 `match_live_state` 同域的**状态匹配/恢复相邻**逻辑,避免误删恢复相邻实现→留退路 |
| 3-27 | `evaluate_trajectory_batch` | reward_evaluator.py:234 | 2026-06-04 | 由 `EVALUATE_TRAJECTORY`(=False)门控;项目有轨迹 QC 需求可能重启/参照→与 flag 一致留退路 |
| 3-28 | `_online_explore` | scenario_executor.py:3109 | 2026-06-26 | **WIP 文件**(D26/D27/D28 密集改动)+ 执行探索与恢复相邻 + 3周内改动→留到 WIP 提交后 |
| 3-29 | `_dict_to_step` | scenario_executor.py:3355 | 2026-06-04 | **WIP 文件**内 dict→Step 转换 helper→留到 WIP 提交后 |
| 3-30 | `_button_boxes` | transition_viewer.py:337 | 2026-06-04 | **WIP 文件**(git status 已改)内查看器绘制 helper→留到 WIP 提交后 |
| 3-31 | `CommandPlanner`(class) | command_planner.py:81 | 2026-06-17 | D23 命令规划器(文档完整记录),孤儿=**实现完待接线≠废弃** + 3周内改动→留 |
| 3-32 | `plan`(method) | command_planner.py:242 | 2026-06-17 | 同 3-31(CommandPlanner.plan 方法)→留 |
| 3-33 | `page_context` | export_sft_dataset.py:85 | 未跟踪(无历史) | git 未跟踪新文件,无历史=视同在写/3周内→留 |

> 覆盖核对:① 10 条 + ③ 33 条 = 43,与 vulture_60 函数候选总数一致。**visual_traversal/ 目录内无任何候选被判删**;WIP 文件(scenario_executor.py×2、transition_viewer.py×1)候选全部标注"留到 WIP 提交后"。

---

## ④ 仓库杂物(127 行盘点摘要 + 待决项)

> 来源:`ops/storage_convention.md`(判定标准)+ `git status --porcelain` 的 85 条 `??` + 根目录 `run_*`/`_*`/`*.tgz` 模式扫描。完整 127 行盘点见证据文件;此处贴关键节 + 待用户决策项。

### ④.A brief 列的"已知杂物"13 项 —— 全部已核销(另一会话已删)
brief 里点名的这批一次性调试探针,在本轮盘点执行时**逐一 `[ -e ]` 检查已全部不在盘上**(它们本是未跟踪文件,删除不留 git 痕迹)。结合同仓另一会话正在做 `.gitignore` "清理补漏 (2026-07-07)"的未提交改动,判断是**同一会话已手动清理**,早于本任务。本报告未对它们做任何删除操作。

| 路径 | 核对结果 | 路径 | 核对结果 |
|---|---|---|---|
| `_js_check.js` | 已核销(不存在) | `_vis_final/` | 已核销 |
| `_live_js.js` | 已核销 | `_mobile50/` | 已核销 |
| `_page_script.js` | 已核销 | `_mobile_d31test/` | 已核销 |
| `_page_script2.js` | 已核销 | `_mobile_sample20/` | 已核销 |
| `_vis_v0/` | 已核销 | `_d18_viewer_data/` | 已核销 |
| `_vis_par/` | 已核销 | `_setting_graph.tgz` | 已核销 |
| `_vis_review/` | 已核销 | | |

### ④.B 仍在盘上、需用户决策的杂物(已被新增 `.gitignore` 规则覆盖,不再入 git,但物理仍在)

| 待决编号 | 路径 | 类型/体量 | 最后修改 | 判定 | 处置建议 |
|---|---|---|---|---|---|
| ④-1 | `collections/` | 目录 **550M** | 2026-06-30 | 采集产物,应归位到 `data/<date>/<app>/trajectories/`(§1 数据版式);物理位置未迁移 | **归位或清理**——550M,建议先确认哪些批次已迁移、哪些是孤儿再动 |
| ④-2 | `_mysecret/` | 目录 5.5M(episode 存档) | 2026-06-24 | **非凭据目录**:是 android_settings 的 CAP0005 采集 episode(测试指令里 Wi-Fi 名叫 "MySecretNet",故目录名唬人);grep 全 json 无 key/token/password/Bearer/PEM 命中 | **留(用户决定)**——命名易误解,建议核实后归位到 `data/.../trajectories/` 或清掉(episode 少,价值存疑) |
| ④-3 | `d16_result.tgz` | 文件 17.6M | 2026-06-15 | 数据快照 tgz(可能回看) | 留(用户决定) |
| ④-4 | `d17_snapshot.tgz` | 文件 14.0M | 2026-06-15 | 同上 | 留(用户决定) |
| ④-5 | `desktop_impossible_samples.tgz` | 文件 18.9M | 2026-06-24 | 数据快照 tgz;有同名解压目录并存 | 留(用户决定) |
| ④-6 | `desktop_probe_set.tgz` | 文件 22.9M | 2026-06-24 | 数据快照 tgz | 留(用户决定) |

**`_mysecret/` 安全结论(单独强调)**:未发现凭据/密钥/token。grep 模式 `sk-[A-Za-z0-9]{10,}|api[_-]?key|Bearer|token[:=]|password[:=]|-----BEGIN` 对目录内全部 json 零命中;目录名来源已由指令原文完整解释。不属"绝不入 git"的密钥场景,但因命名易误读为密钥目录,仍建议用户看一眼确认后再决定去留。

### ④.C 非杂物、仅核对(不删)
- **§D 的 85 条 `??`**:design/(设计文档)、ops/(运维脚本+日志)、tools/(正式工具)、research/(调研笔记)、根目录历史 `run_*.sh/ps1/bat`、几份项目级 md(CLAUDE-FABLE-5.md/PROJECT_GOAL.md 等)。均**位置合规、仅未 git add**,不是"一次性调试探针",不在本次死代码删除线内→留用户判断是否提交/归档。
- **§E 已被 git 跟踪的根目录 `run_*`**:按 app 分类的跑图/场景启动脚本(calculator/firefox/vscode/taobao/setting/android/docker/rewalk/scenario 等),已提交,非未跟踪杂物→不属删除候选。
- `.gitignore` 的未提交改动是**另一会话**并发编辑,本任务不碰。
- `data/`(6.7M)本身就是版式目标目录,非杂物。

---

## 附带发现:latent bug(超出清理范围,交 owner)

> 本轮读码顺带发现一处**运行期潜藏 bug**(由 Task 4 复核提出),与死代码清理无关,不在本报告删除范围,但会导致特定路径 `TypeError`,先surface 给 owner:

- **位置**: `gui_rewalk/run_visual_traversal.py:138` 调用 `get_caption_model_processor(model_path=args.caption_weights)`。
- **签名**: `gui_rewalk/env/utils.py:34` 定义 `def get_caption_model_processor(model_name, model_name_or_path="Salesforce/blip2-opt-2.7b", device=None)`。
- **缺陷**: 调用用了关键字参数 `model_path=`,而签名**没有 `model_path` 形参**,且必填的位置参数 `model_name` 未传 → 运行到该分支会抛 `TypeError`(unexpected keyword `model_path` + missing `model_name`)。
- **触发条件**: 仅当 `--caption_weights` 指向存在目录时进入(`run_visual_traversal.py:135` 的 `if args.caption_weights and os.path.isdir(...)`)。
- **现状缓解**: 调用被 `try/except Exception` 包着(:136-140),异常被吞并 log `caption model load failed ... proceeding VLM-only`,**不会崩主流程,但 caption 模型这条路永远加载不成**——即"看似有 caption 能力,实际静默失效"。
- **建议**: owner 决定——要么修调用为 `get_caption_model_processor("blip2", model_name_or_path=args.caption_weights)`,要么给 utils 签名加 `model_path` 兼容形参。**本报告不动它**(非死代码,且属 visual_traversal 相关入口的活跃路径)。

---

## ⑤ vulture_80(24 条 import/var)分档处置

> 80 档全是未用 import / 未用局部变量。分四档:

- **随死函数删(建议删,1 条)**:`traversal.py:43/47 filter_elements_yolo_with_window_rect`(import)——随 ① 候选 1-4 一起删。
- **独立死 import(可删,低风险)**:`utils.py:19 AzureOpenAI`(90%)、`exploration_logger.py:20 Layout` / `:23 ProgressBar`(rich 未用)、`probe_capability_records.py:23 OrderedDict`、`compare_yolo_vs_omniparser.py:12 check_ocr_box`。这些是纯死 import;`utils.py:19` 建议随 F 段(OmniParser 整包)一并评估。另 `config/prompt.py:103 REVERSE_INFERENCE_TEMPLATE_NO_USE`(vulture_60 侧,名字自带 `NO_USE`)属可删死常量。
- **config/prompt 资产(留退路)**:`traversal.py:76 / prompt.py:15 / graph_prompts.py:19 ELEMENT_ACTION_PROMPT`(三处联动 prompt 常量)、`prompt.py:28 EXC_INIT_DEFAULT_PROMPT`、`config.py` 一批未用常量(SCREEN_GPT_DIR/INSTRUCTION_PATH/ACTION_TYPES/ACTION_WEIGHTS/RANDOM_*/EVALUATE_TRAJECTORY/…)、`prompts.py` 备用 prompt 库(SEEACT/AGUVIS/UITARS/JEDI 系列等)。config/prompt 常量常被脚本/env 动态读,无正式弃用记录→留退路。
- **未用局部变量/属性 + 测试内噪声(留)**:`desktop_gui_gen_env.py:43 job_instance_id`(100%)/`:56 vm_provider_params`、`gui_gen_agent.py:268 completion_model`(100%)、`walker.py:239 step_data_before`/`:311 exc_init_action`、`subtask_chain_builder.py:72 max_nav_depth`、`compare_vlm_first.py:93/138 node_meta`,以及 `tools/test_*.py`(test_backtrack_relocate/test_list_content_merge/test_scroll_locate/test_stitch_node_integration/test_system_ui_band 等)里的未用 var/import。局部变量删除属函数内重构、收益极低易误伤 in-progress 逻辑,非本轮"很久没用的独立死码"目标;测试内是断言中间态/fixture 引用→留。`scenario_executor.py:92 SYS_EXPLORATION_GUIDE` 属 WIP 文件→留。

---

## ⑥ 恢复路径 KEEP 清单(合规声明)

本轮 43 个函数候选中**无一命中恢复路径**(hard reset / resync / coord recovery / observation recovery 相关函数——`_recover_coords_via_scroll` / `_resync_current_state` / hard-reset 等——均有活跃调用者、不在 vulture 名单)。故"因恢复路径豁免删除"= **0 条**。与恢复相邻但按其它理由留者:`graph_supplement.match_current_state`(状态匹配相邻,3-26)、`scenario_executor._online_explore`(WIP,3-28)。

---

## ⑦ flag 档案全表(14 行,供外审 second-guess 定性)

| 文件 | 行 | flag | 当前值 | 由来(D编号/模块文档) | 定性 | 建议 |
|---|---|---|---|---|---|---|
| gui_rewalk/env/android_controller.py | 91 | GUIWALK_ANDROID_A11Y | env | 无 design_decisions/modules 出处(仅代码注释;关联 D15 android a11y);运行期 a11y 采集方式切换(uiautomator 默认 / forest gRPC 回退) | 留退路 | 留 |
| gui_rewalk/env/gui_gen_agent.py | 51 | GUIWALK_LLM_CONNECT_TIMEOUT | env | 无 design 文档出处(代码注释详述;MEMORY local-visual-run-config 提超时);活跃 VLM 连接超时护栏,默认 10s | 留退路 | 留 |
| gui_rewalk/env/gui_gen_agent.py | 52 | GUIWALK_LLM_TIMEOUT | env | 无 design 文档出处(代码注释详述);活跃 VLM 读写超时护栏,默认 75s | 留退路 | 留 |
| gui_rewalk/src/config/config.py | 56 | EVALUATE_TRAJECTORY | False | 无 design_decisions/modules 出处;禁用的轨迹评估特性开关(gate desktop_gui_gen_env.evaluate + reward_evaluator.evaluate_trajectory_batch) | 留退路 | 留 |
| gui_rewalk/src/core/graph/traversal.py | 107 | SEARCH_PROBE_ENABLED | False | D17(发现阶段关闭搜索框文字探索);D17 明言"最小可逆"开关,故意保留搜索探针路径作可逆退路 | 留退路 | 留 |
| gui_rewalk/src/core/visual_traversal/visual_agents.py | 704 | GUIWALK_REVIEW_DEBUG | env | design/modules/debug_agent_divergence_recorder.md + MEMORY D33;诊断插桩,生产默认 no-op | 留退路 | 留 (WIP visual_traversal/) |
| gui_rewalk/src/core/visual_traversal/visual_engine.py | 112 | GUIWALK_SCROLL_MAP | env(默认0) | design/modules/scroll_scheme.md §Track A + design/overnight_260707_report.md;VLM 滚动伺服,默认关,真机 fc13 观察中 | 暂关待验证 | 留 (WIP) |
| gui_rewalk/src/core/visual_traversal/visual_engine.py | 376 | GUIWALK_REVIEW_DEBUG | env | 同上 debug_agent_divergence_recorder.md;诊断插桩,生产 no-op | 留退路 | 留 (WIP) |
| gui_rewalk/src/core/visual_traversal/visual_engine.py | 443 | GUIWALK_GRAPH_ROUTER | env(默认关) | design/modules/scroll_scheme.md §M1 三部图路由器 + MEMORY m1-graph-router;默认关,独立于 SCROLL_MAP | 暂关待验证 | 留 (WIP) |
| gui_rewalk/src/core/visual_traversal/visual_engine.py | 3042 | GUIWALK_REGION_IDENTITY | env | D33 region-集合身份 + design/overnight_260707_report.md;observer-only,active 需 segment-before-register(未落地) | 暂关待验证 | 留 (WIP) |
| gui_rewalk/src/core/visual_traversal/visual_engine.py | 3389 | GUIWALK_LEDGER_FRONTIER | env | design/overnight_260707_report.md + MEMORY(ledger 权威前沿);早停修复,已验过,拟默认开 | 暂关待验证 | 留 (WIP) |
| gui_rewalk/src/core/visual_traversal/visual_filter.py | 284 | SYSTEM_UI_BAND_ENABLED | True | design/modules/visual_traversal.md:395;活跃默认 True,桌面分支置 False(状态栏条带裁剪),非死码 | 留退路 | 留 (WIP) |
| gui_rewalk/src/core/visual_traversal/visual_perception.py | 39 | FORM_FIELD_SUPPRESS_ENABLED | False | 无 design_decisions/modules 正式出处(仅 MEMORY g2-formfield 记"退休控件逻辑");按规则无正式文档出处→留退路 | 留退路 | 留 (WIP,本轮只记录不动) |
| gui_rewalk/src/core/visual_traversal/visual_router.py | 18 | GUIWALK_GRAPH_ROUTER | env(默认关) | design/modules/scroll_scheme.md §M1 三部图路由器;同 visual_engine.py:443 | 暂关待验证 | 留 (WIP) |

**统计**:留退路 ×9、暂关待验证 ×5、真退休 ×0;建议全部 = 留(0 删路径)。

---

## ⑧ 判决表(外审填 "判决" 列)

> 每行一个 ① 候选或 ④ 待决项。"判决"列留空,由外审填(如:批准删 / 驳回 / 需更多证据 / 归位 / 保留)。

| 候选编号 | 内容 | 建议 | 判决(外审填) |
|---|---|---|---|
| 1-1 | `_get_semantic_description` traversal.py:11204-11247 | 删 | |
| 1-2 | `_is_node_local_or_non_navigation_uid` traversal.py:5966-5997 | 删 | |
| 1-3 | `_remove_inferred_edges_for_uids` traversal.py:6000-6029 | 删 | |
| 1-4 | `filter_elements_yolo_with_window_rect` app_filter.py:1024-1060(+traversal.py:47 import) | 删 | |
| 1-5 | `find_state_with_unvisited` state_graph.py:852-859 | 删 | |
| 1-6 | `open_app` walker.py:439-477 | 删 | |
| 1-7 | `_key_for_elem` tools/compare_vlm_first.py:62-64 | 删 | |
| 1-8 | `_short_action` tools/design_capabilities.py:82-88 | 删 | |
| 1-9 | `backup_file` tools/read_pq.py:21-43 | 删 | |
| 1-10 | `draw_label` tools/render_node_category_demo.py:196-201 | 删 | |
| ④-1 | `collections/`(550M 采集产物) | 归位到 data/ 或清孤儿 | |
| ④-2 | `_mysecret/`(5.5M episode,非凭据) | 归位或清 | |
| ④-3 | `d16_result.tgz`(17.6M 快照) | 留(用户决定) | |
| ④-4 | `d17_snapshot.tgz`(14.0M 快照) | 留(用户决定) | |
| ④-5 | `desktop_impossible_samples.tgz`(18.9M 快照) | 留(用户决定) | |
| ④-6 | `desktop_probe_set.tgz`(22.9M 快照) | 留(用户决定) | |

---

*报告结束。生成:小克(XiaoKe),2026-07-07,分支 chore/dead-code-sweep。*
