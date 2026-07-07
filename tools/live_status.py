"""遍历/采集 实时状态窗口。tail 引擎日志 -> 翻译成自然语言 feed(中文)。
只读、不碰引擎、零风险。遍历和之后的采集共用同一套日志,都适用。

用法:
    python tools/live_status.py                 # 自动跟最新的 _scratch/*.log
    python tools/live_status.py <日志路径>       # 指定日志
在【另一个终端窗口】跑它,一边看遍历、一边看它在做什么。
"""
import glob
import os
import re
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _names(lst, total, n=3):
    """'['Network','Bluetooth','Sound']', 8 -> 'Network/Bluetooth/Sound 等8个'。"""
    items = re.findall(r"'([^']*)'|\"([^\"]*)\"", lst or "")
    flat = [a or b for a, b in items if (a or b).strip()]
    if not flat:
        return "(空)"
    head = "/".join(flat[:n])
    return f"{head} 等{total}个" if int(total) > len(flat[:n]) else head


def _reg(name, names, total):
    """区块名(VLM,可能为空) + 成员按钮名。'「隐私」:A/B/C 等N个' 或 ':A/B/C'。"""
    lbl = f"「{name.strip()}」" if (name or "").strip() else ""
    return f"{lbl}:{_names(names, total)}"


# 日志行 -> (标签, 自然语言) 规则。按顺序匹配,第一个命中即用。
RULES = [
    (r"Startup reset: launching '(\w+)'", "[启动]", lambda m: f"启动应用 {m.group(1)} ..."),
    (r"Startup reset: '(\w+)' is ready", "[就绪]", lambda m: f"{m.group(1)} 就绪"),
    (r"Startup reset: killing", "[重启]", lambda m: "hard-reset:关闭应用准备重启(回根恢复)"),
    (r"\[M1\] graph router ACTIVE", "[路由]", lambda m: "图路由器已激活(唯一回退机制)"),
    (r"\[进度\] 节点 (\d+)\((\d+)待探\) · 区块 (\d+) · 导航按钮 (\d+)/(\d+)已探\((\d+)%\)", "[进度]",
     lambda m: f"进度 ▶ 节点 {m.group(1)}个(待探 {m.group(2)}) ｜ 区块 {m.group(3)}个 ｜ 导航按钮 {m.group(4)}/{m.group(5)} 已探 {m.group(6)}%"),
    (r"\[region-id\] arrival .*侧栏\[([^\]]*)\]\((\d+)\)=(\[[^\]]*\]) \| 内容\[([^\]]*)\]\((\d+)\)=(\[[^\]]*\])", "[所在]",
     lambda m: f"当前所在 … 侧栏{_reg(m.group(1), m.group(3), m.group(2))} ｜ 内容{_reg(m.group(4), m.group(6), m.group(5))}"),
    (r"\[region-id\] arrival .*侧栏\((\d+)\)=(\[[^\]]*\]) \| 内容\((\d+)\)=(\[[^\]]*\])", "[识别]",
     lambda m: f"当前页 … 侧栏:{_names(m.group(2), m.group(1))} ｜ 内容:{_names(m.group(4), m.group(3))}"),
    (r"\[region-id\] arrival rset=(\S+) .*left=(\d+) right=(\d+)", "[识别]",
     lambda m: f"正在识别当前页 … 侧栏{m.group(2)}项/内容{m.group(3)}项,区块集={m.group(1)}"),
    (r"registered NEW visual state (\w{8})\w* 页面「([^」]*)」\((\d+) clickable", "[新页]",
     lambda m: f"注册【新页面】「{m.group(2)}」{m.group(1)}（{m.group(3)}个可点元素）"),
    (r"registered NEW visual state (\w{8})\w* \((\d+) clickable", "[新页]",
     lambda m: f"注册【新页面】{m.group(1)}（{m.group(2)}个可点元素）"),
    (r"\[region-id\] register: .*SAME as (\w{8})\w* -> MERGE", "[重访]",
     lambda m: f"识别为【已知页面】{m.group(1)}(重访,不新建)"),
    (r"\[region-id\] register: .*matched NO node -> NEW (\w{8})", "[新页]",
     lambda m: f"没见过的新页面 → 建 {m.group(1)}"),
    (r"\[merge-shot\] \S+ matched=(\w{8}) rset=(\[[^\]]*\])", "[取证]",
     lambda m: f"合并进 {m.group(1)}({m.group(2).count(':')}个区块匹配上)"),
    (r"LEDGER-AUTHORITATIVE: exploring '([^']+)'", "[账本]",
     lambda m: f"账本还有没点的候选 → 继续点「{m.group(1)}」"),
    (r"explorer: click '([^']+)' \(([^)]*)\)", "[点击]",
     lambda m: f"决定点击 →「{m.group(1)}」　（因为:{m.group(2)}）"),
    (r"explorer: click '([^']+)'", "[点击]",
     lambda m: f"决定点击 →「{m.group(1)}」"),
    (r"explorer: page done", "[页完]", lambda m: "当前页:该点的都点了"),
    (r"\[目标\] 下一步: 前往 (\w{8})\w* 点「([^」]*)」\(账本还剩 (\d+)", "[目标]",
     lambda m: f"下一步:去 {m.group(1)} 点「{m.group(2)}」(账本还剩 {m.group(3)} 个候选)"),
    (r"router: plan (\w{8})\w* -> (\w{8})\w* = (\d+) hop\(s\) \[路径: ([^\]]*)\]", "[路由]",
     lambda m: f"规划路径 {m.group(3)} 跳:{m.group(4)}  → 到 {m.group(2)}"),
    (r"router: plan (\w{8})\w* -> (\w{8})\w* = (\d+) hop", "[路由]",
     lambda m: f"回溯/导航:{m.group(1)} → {m.group(2)}（{m.group(3)}跳）"),
    (r"router: hop '([^']+)' expected (\w{8})\w* got (\w+)", "[偏]",
     lambda m: f"点「{m.group(1)}」本应到 {m.group(2)},实际到 {str(m.group(3))[:8]} → 重新规划"),
    (r"router: back-ascent .* reached target (\w{8})", "[返回]",
     lambda m: f"点返回键往上退 → 到达目标 {m.group(1)}"),
    (r"router: back-ascent (\w{8})\w* -> (\w{8})", "[返回]",
     lambda m: f"点返回键退一层:{m.group(1)} → {m.group(2)}"),
    (r"no progress \+ back didn't help.* abort", "[放弃]", lambda m: "退不动 → 放弃这条路,准备 hard-reset"),
    (r"\[身份质检\] 疑似过度分裂: 新页 (\w{8})\w* 与 (\w{8})\w* 视觉极近\(pHash=(\d+)\)", "[分裂?]",
     lambda m: f"⚠ 疑似过度分裂:新页 {m.group(1)} 与 {m.group(2)} 视觉几乎相同(pHash={m.group(3)}) 却判成不同页!"),
    (r"\[身份质检\] 疑似过度合并: 本帧并入 (\w{8})\w* 但视觉差异大\(pHash=(\d+)\)", "[合并?]",
     lambda m: f"⚠ 疑似过度合并:并入 {m.group(1)} 但两帧视觉差异大(pHash={m.group(2)})"),
    (r"backtrack to (\w{8})\w* reported success but landed on (\w{8})", "[串页!]",
     lambda m: f"串页!以为到了 {m.group(1)},实际在 {m.group(2)}"),
    (r"\[reconcile\] 串页自纠: 以为在 (\w{8})\w* 实际在 (\w{8})", "[串页自纠]",
     lambda m: f"以为在 {m.group(1)},其实在 {m.group(2)} → 已重定位,候选留原页账本待可信路径"),
    (r"\[reconcile\] QUARANTINE 串页边 (\w{8})\w*->(\w{8})\w* \(反复 (\d+)", "[隔离]",
     lambda m: f"串页边 {m.group(1)}→{m.group(2)} 反复{m.group(3)}次 → 隔离,router 规划绕开"),
    (r"click_effect.*no_effect", "[死点]", lambda m: "点击【无效】(死点,页面没反应)"),
    (r"QUARANTINE edge", "[隔离]", lambda m: "隔离一条可疑的边(串页导致)"),
    (r"review\[(\w{8})\]: wrong=(\[[^\]]*\])", "[质检]",
     lambda m: f"标注质检:{m.group(1)} 有画错的框 {m.group(2)}"),
    (r"visual traversal done: (\d+) states, (\d+) actions", "[完成]",
     lambda m: f"遍历结束:{m.group(1)} 个页面 / {m.group(2)} 个动作"),
    (r"BFS frontier empty", "[完成]", lambda m: "前沿队列空 → 遍历完成"),
]
COMPILED = [(re.compile(p), tag, f) for p, tag, f in RULES]


def translate(line):
    for rx, tag, fn in COMPILED:
        m = rx.search(line)
        if m:
            try:
                return tag, fn(m)
            except Exception:
                return tag, line.strip()[:100]
    return None


def pick_log():
    logs = sorted(glob.glob("_scratch/*.log"), key=os.path.getmtime, reverse=True)
    return logs[0] if logs else None


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else pick_log()
    if not path or not os.path.exists(path):
        print("找不到日志。用法: python tools/live_status.py <日志路径>")
        return
    print(f"═══ 实时状态监视器 ═══  跟随: {path}")
    print("(Ctrl+C 退出)\n")
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        f.seek(0, os.SEEK_END)          # 从末尾开始跟随
        node = 0
        while True:
            line = f.readline()
            if not line:
                time.sleep(0.4)
                continue
            r = translate(line)
            if r:
                tag, msg = r
                if tag == "[新页]" and "注册【新页面】" in msg:
                    node += 1
                    msg = f"{msg}  ← 第 {node} 个页面"
                ts = line[11:19] if len(line) > 19 and line[13:14] == ":" else time.strftime("%H:%M:%S")
                print(f"[{ts}] {tag}  {msg}", flush=True)


if __name__ == "__main__":
    main()
