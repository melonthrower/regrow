# 移动端轨迹采集调试台 (mobile collection debug)

交互式单步调试器，用于在**你看不到服务器实机画面**的情况下，远程实时查看 js 服务器
上 Android 模拟器的画面、图匹配位置、图导航建议、VLM 建议动作，并**手动点击网页上的
a11y 元素 → 服务器模拟器同步点击**。

脚本: `_debug_server.py`（项目根，平台参数化，desktop / android 共用）。

---

## 1. 它解决什么问题

- 你的开发机看不到 js 服务器上 headless 模拟器的屏幕。
- 实机采集时 agent 经常迷路/脱轨，需要一帧一帧看「现在在哪个图节点、图建议点哪、
  VLM 想点哪、实机有哪些元素」再决定下一步。
- 调试台把这些信息全汇总到一个网页，**你点按钮才执行一个动作**，然后自动刷新。

一句话：把 headless 模拟器变成一个你能看、能逐步操控的网页。

---

## 2. 架构 / 数据流

```
你的浏览器 (本地 127.0.0.1:5006)
      │  SSH 端口转发 (-L 5006:127.0.0.1:5005)
      ▼
js 服务器 Flask (_debug_server.py, 0.0.0.0:5005, 跑在 tmux 会话 dbg)
      │  AndroidGUIGenEnv (adb + gRPC)
      ▼
模拟器 emulator-5554 (Small_Phone, -grpc 8554)
```

每次 `/state`：抓实机帧 → `filter_nodes_for_app(a11y, app, full_window=True)` 取元素
→ `StateGraph.match_live_state` 定位图节点 → 算最短路径导航建议 → 构建 prompt 调 VLM
→ 全部打包成 JSON（含 base64 截图）返回网页。

⚠️ `full_window=True` 是采集视角关键：遍历视角只看当前活跃弹层（弹窗只 6 个元素），
采集视角必须看整窗（侧栏导航项），VLM/你才能点旁边的目标。详见 app_filter.md。

---

## 3. 启动步骤（服务器侧）

### 3.1 必须的环境变量
模拟器和 SDK 路径、动态库、模型 key 缺一不可（headless emulator 尤其挑 LD_LIBRARY_PATH）：

```bash
export ANDROID_SDK_ROOT=/data/shenghonghui/android-sdk
export LD_LIBRARY_PATH=/data/shenghonghui/miniconda3/envs/guiwalk-android/lib
export DASHSCOPE_API_KEY=<你的 key>      # 不填 VLM 那块会报错，但画面/元素仍能看
export PYTHONPATH=.:OSWorld
```

### 3.2 确认我们的模拟器在跑
```bash
adb devices            # 应看到 emulator-5554  device
adb -s emulator-5554 shell getprop sys.boot_completed   # =1 表示开机完成
```

> ⚠️ **5556 / 5558 / 5560 是 root 的 docker(knowu_bench) 模拟器，勿动。**
> 只有 **emulator-5554 (Small_Phone)** 是我们的。

### 3.3 用 tmux 起服务（关键：别用 nohup/setsid）
普通 `nohup`/`setsid` 会丢 SSH 会话里 export 的环境变量 → adb 连不上模拟器 →
误以为模拟器没起 → 尝试重启 emulator → SDK 路径崩。**tmux 会保留会话环境**：

```bash
tmux new -s dbg -d
tmux send-keys -t dbg "cd /data/shenghonghui/GUI-ReWalk-mobile" Enter
tmux send-keys -t dbg "export ANDROID_SDK_ROOT=/data/shenghonghui/android-sdk" Enter
tmux send-keys -t dbg "export LD_LIBRARY_PATH=/data/shenghonghui/miniconda3/envs/guiwalk-android/lib" Enter
tmux send-keys -t dbg "export DASHSCOPE_API_KEY=<key>" Enter
tmux send-keys -t dbg "export PYTHONPATH=.:OSWorld" Enter
tmux send-keys -t dbg "python _debug_server.py --platform android \
  --avd_name Small_Phone --console_port 5554 --grpc_port 8554 \
  --host 0.0.0.0 --port 5005 \
  > _debug_android.log 2>&1" Enter
```

日志看到 `READY [android] -> http://0.0.0.0:5005` 即就绪（图加载+连模拟器约 60s）。

查日志：`tail -f _debug_android.log`，正常每次刷新打一行
`[analyze] matched=... conf=... n_elem=... has_Sound=... vlm_eid=...`。

---

## 4. 连接步骤（本地侧）

开 SSH 端口转发（本地 5006 → 服务器 5005）：

```bash
ssh -p 31400 -L 5006:127.0.0.1:5005 shenghonghui@js1.blockelite.cn
```

浏览器打开 **http://127.0.0.1:5006/**。

---

## 5. 网页用法

| 区块 | 内容 |
|------|------|
| ① 当前实机画面 | 模拟器实时截图 |
| ② 图匹配节点 | match_live_state 命中的图节点截图 + 置信度(exact/jaccard/visual/none) |
| ③ 任务 | overall / subgoal / 目标节点，可改后「更新任务」 |
| ④ 图导航建议 | 最短路径 + 下一跳该点哪个元素名 |
| ⑤ VLM 建议动作 | 子代理看截图+元素列表给的 JSON 动作 |
| ⑥ 执行 | 「执行图建议」「执行VLM动作」「仅刷新」「Reset」+ 手动点 id |
| ⑦ 实机元素列表 | 每行一个 a11y 元素，**「点这个」按钮 → 模拟器同步点击** |
| ⑧ 完整 Prompt | 发给 VLM 的全部内容（确认它能看到什么） |

**点网页元素 → 模拟器同步点击**：区块⑦每行的「点这个」调 `/act {type:element, element_id}`，
服务器 `env.step(CLICK, x, y)` 用该元素**实时坐标**点击模拟器，然后重新抓帧刷新。

---

## 6. 常见故障

| 现象 | 根因 | 处理 |
|------|------|------|
| 看不到画面 / `/state` 不返回 | 服务器 `app_filter.py` 旧版无 `full_window` 参数 → `TypeError` 崩在抓帧 | 给服务器 app_filter.py 打补丁（filter 签名 +full_window、两处 explore 调用 +skip_popup、_pick_active_surface 签名 +skip_popup、短路 `if skip_popup: return frame`）。**勿整文件覆盖**（服务器有移动端 D16 改动） |
| adb 连不上 / 想重启模拟器报 SDK 路径 | nohup/setsid 丢了环境变量 | 改用 tmux，在会话内 export 后再起服务 |
| 模拟器崩 `libX11-xcb.so.1 give up` | 缺动态库 | `export LD_LIBRARY_PATH=.../guiwalk-android/lib` |
| env 连 gRPC 超时 | 模拟器没开 gRPC | 启动加 `-grpc 8554`（光 -port 不开 gRPC） |
| ⑤ VLM 报错但①②⑦正常 | 没 export DASHSCOPE_API_KEY | 画面/元素不依赖 VLM，可先调试导航；要 VLM 再补 key |
| matched=未匹配 | 当前页是输入框/弹层，图里本就没有 | 正常，导航交 VLM 自由决策 |

---

## 7. 关联

- 平台参数化脚本: `_debug_server.py`（`--platform desktop|android`）
- 元素过滤（full_window 采集视角）: `design/modules/app_filter.md`
- 图匹配 match_live_state（D19 分层匹配）: `design/modules/state_graph.md`
- 图引导导航/执行: `design/modules/scenario_executor.md`
- 移动端 env: `design/modules/android_support.md`
- 服务器部署细节: 见 MEMORY.md「服务器部署 js1.blockelite.cn」
