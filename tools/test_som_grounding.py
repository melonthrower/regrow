"""SoM 对照实验: 同一张 Multitasking 页, 给 VLM
  (a) 原图 + 文字元素表(现状)  vs  (b) 带编号框的标注图(SoM)
看它选哪个元素/怎么操作"设置工作区数量为6"。

用法: PYTHONUTF8=1 PYTHONPATH=.:OSWorld python tools/test_som_grounding.py
"""
import os, sys, json
sys.path.insert(0, "."); sys.path.insert(0, "OSWorld"); sys.path.insert(0, "gui_rewalk")
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from gui_rewalk.src.core.graph.app_filter import filter_nodes_for_app
from gui_rewalk.src.core.scenario.scenario_executor import ScenarioExecutor
from gui_rewalk.env.gui_gen_agent import GUIGenAgent

NODE = "result_setting_qwen_0603_noopfix/gen_data/Qwen/0/nodes/06b0eb0e5f70a8a8"
OUT = "collections/_som_demo"
os.makedirs(OUT, exist_ok=True)

# 1. load the frame + a11y, build the SAME element list the executor uses
a11y = open(os.path.join(NODE, "a11y.xml"), encoding="utf-8").read()
elements = filter_nodes_for_app(a11y, "setting")
img = Image.open(os.path.join(NODE, "screenshot.png")).convert("RGB")
sw, sh = img.size
elem_list_txt = ScenarioExecutor._build_element_list(elements, None, screen_size=(sw, sh))
print(f"[info] frame {sw}x{sh}, {len(elements)} interactive elements")

# 2. draw numbered Set-of-Marks boxes
som = img.copy()
d = ImageDraw.Draw(som)
try:
    font = ImageFont.truetype("arial.ttf", 16)
except Exception:
    font = ImageFont.load_default()
COL = (220, 30, 30)
for i, e in enumerate(elements):
    x, y, w, h = e.screen_x, e.screen_y, e.width, e.height
    d.rectangle([x, y, x + w, y + h], outline=COL, width=2)
    tag = str(i)
    tw = d.textlength(tag, font=font) if hasattr(d, "textlength") else 10 * len(tag)
    d.rectangle([x, y - 18, x + tw + 6, y], fill=COL)
    d.text((x + 3, y - 18), tag, fill=(255, 255, 255), font=font)
som_path = os.path.join(OUT, "multitasking_som.png")
som.save(som_path)
img.save(os.path.join(OUT, "multitasking_raw.png"))
print(f"[info] wrote {som_path}")

# 3. ask Qwen the SAME task both ways
agent = GUIGenAgent(model="Qwen", model_version="qwen3.7-plus",
                    max_tokens=1200, top_p=0.9, temperature=0.0,
                    action_space="gen_data", observation_type="screenshot",
                    enable_ocr=False, max_trajectory_length=0, max_retry=2,
                    enable_thinking=False, use_ark=False)

TASK = "目标: 把 'Number of Workspaces'(工作区数量) 设置为 6。"

prompt_raw = (
    "你是GUI操作智能体。下面是一张截图和可交互元素的文字列表(每行: [编号] role \"name\" @(x,y))。\n"
    f"{TASK}\n选一个动作, 只回JSON: {{\"thought\":\"...\",\"action\":\"CLICK|TYPE\",\"element_id\":N,\"text\":\"(TYPE时填)\"}}\n"
    f"元素列表:\n{elem_list_txt}\n")

prompt_som = (
    "你是GUI操作智能体。截图上每个可交互元素都画了**红框+左上角编号**。\n"
    f"{TASK}\n看编号框选一个动作, 只回JSON: {{\"thought\":\"...\",\"action\":\"CLICK|TYPE\",\"element_id\":N,\"text\":\"(TYPE时填)\"}}\n"
    f"(编号对应: \n{elem_list_txt})\n")

raw_arr = np.array(img)
som_arr = np.array(som)
r_raw, *_ = agent.predict_mm(prompt_raw, [raw_arr])
print("\n===== (a) 原图 + 文字表, VLM 回复 =====\n", r_raw.strip()[:600])
r_som, *_ = agent.predict_mm(prompt_som, [som_arr])
print("\n===== (b) SoM 编号框, VLM 回复 =====\n", r_som.strip()[:600])

# show which element each picked
def pick(resp):
    try:
        t = resp[resp.index("{"):resp.rindex("}") + 1]
        o = json.loads(t)
        eid = o.get("element_id")
        if isinstance(eid, int) and 0 <= eid < len(elements):
            e = elements[eid]
            return f"eid={eid} role={e.role} name={e.name!r} @({e.screen_x+e.width//2},{e.screen_y+e.height//2}) action={o.get('action')} text={o.get('text','')}"
        return f"eid={eid} action={o.get('action')} text={o.get('text','')}"
    except Exception as ex:
        return f"(parse fail: {ex})"
print("\n[a 选中]", pick(r_raw))
print("[b 选中]", pick(r_som))
