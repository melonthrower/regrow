"""Perception layer: screenshot -> YOLO boxes -> SoM numbering -> VLM naming.

Pure-visual element discovery. No a11y tree is read anywhere here.

Reuses OmniParser building blocks from ``gui_rewalk.env.utils`` (import-only):
``predict_yolo`` -> pixel-space xyxy, ``remove_overlap_new`` -> drop overlaps,
``get_parsed_content_icon`` -> Florence-2 caption fallback. The naming step
sends one Set-of-Mark (numbered) screenshot to the VLM via
``agent.predict_mm`` and asks for a JSON array of {id, name, type, interactive}.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Second safety net after the VLM category: exact normalized labels for controls
# whose tap itself can terminate the session.  Exact matching is intentional:
# substring matching silently amputated harmless entries such as "Restart tour"
# and "Format SD card" before the Explorer could inspect their context.
DIRECT_DANGER_NAMES = frozenset({
    "shut down", "shutdown", "power off", "reboot", "restart", "log out",
    "logout", "sign out", "factory reset",
    "关机", "重启", "注销", "登出", "恢复出厂",
})

# [G2 表单抑制退休, 2026-07-03; 2026-07-07 用户 删除开关] 表单"整表算一个功能"的判定交给
# VLM(category=shallow)+explorer;旧的 form_field_indices 结构启发式(几何盲、把导航侧栏误当
# 表单抹掉)已彻底退休,form_idx 恒空。


@dataclass
class VisualElement:
    """A single detected, named, clickable region. Coordinates are pixels."""

    id: int                       # SoM index within its own state
    name: str                     # VLM-given semantic name (or caption fallback)
    bbox_xywh: List[int]          # [x, y, w, h] pixel space
    center: List[int]             # [cx, cy] pixel space — the click point
    el_type: str = "icon"         # button / icon / text / input / ...
    interactive: bool = True
    category: str = ""            # control | nav | input | static (VLM-assigned)
    back: bool = False            # [2026-07-07 用户] VLM-flagged "go back ONE level"
                                  # control (top-left ‹/Back/返回, or a dialog's own
                                  # close ×) — a backtrack STEP. NOT the window-close
                                  # × that quits the app (that is category=dangerous).
                                  # Consumed by _router_back; VLM labels, code doesn't
                                  # guess by position.
    selected: bool = False        # Current/active tab, navigation item, radio, etc.
                                  # It already represents the visible state and must
                                  # not be clicked as an unexplored function.
    score: float = 0.0            # YOLO confidence
    source: str = "yolo"          # yolo | caption | vlm | ocr
    uid: str = ""                 # cross-state visual identity (filled later)
    visited: bool = False
    scroll_steps: int = 0         # downward swipes from page top to reveal it
    priority: int = 0             # explore-order hint (0=nav .. 3=display); set
                                  # from category, NOT a keep/drop signal
    group: str = ""               # homogeneous-list group tag (VLM-assigned):
                                  # repeated same-kind items (multiple alarms /
                                  # contacts / songs) share one group label, so the
                                  # engine explores ONE representative not all N
    region: str = ""              # [REGION-SCROLL CHANGE 14] sub-region role this
                                  # element belongs to (nav_sidebar/content/toolbar/
                                  # tab_bar/form/...), set by _regional_scroll_dedup.
                                  # Carried into elem_dicts -> graph -> capability
                                  # synth's node->region->function grouping.
    region_id: str = ""           # [2026-07-08 用户 三层框架第2层] STABLE cross-node
                                  # region id (RegionRegistry rid, e.g. "r3"), set by
                                  # _regional_scroll_dedup alongside ``region``. Unlike
                                  # the role string (many regions share role
                                  # "nav_sidebar"), this is the identity the click
                                  # ledger keys on so a shared sidebar is deduped with
                                  # no seen_on>1 warm-up. Empty on mobile / no-dedup.
    abnormal_reason: str = ""     # terminal local outcome such as ``app_crash``;
                                  # persisted for resume/audit but never treated as
                                  # successful region/function coverage
    abnormal_detail: str = ""     # short human-readable evidence from focus guard

    def is_dangerous(self) -> bool:
        normalized = " ".join((self.name or "").strip().lower().split())
        return normalized in DIRECT_DANGER_NAMES

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _to_pil(screenshot_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(screenshot_bytes)).convert("RGB")


_TOKEN_RE = re.compile(r"[0-9a-z一-鿿]+")


def _shares_token(a: str, b: str) -> bool:
    """True iff the two labels share any meaningful token (case-insensitive).

    Used to detect VLM name-vs-OCR drift on dense screenshots: if a box's VLM
    name and its own OCR text overlap in NO token, the VLM name was mis-bound to
    this box. Latin words are matched as whole tokens; CJK by single character
    (no word boundaries). Empty/whitespace-only inputs never 'share'."""
    ta = set(_TOKEN_RE.findall((a or "").lower()))
    tb = set(_TOKEN_RE.findall((b or "").lower()))
    # also compare CJK at character granularity so '网络设置' vs '网络' overlaps
    ta |= {c for c in (a or "").lower() if "一" <= c <= "鿿"}
    tb |= {c for c in (b or "").lower() if "一" <= c <= "鿿"}
    return bool(ta and tb and (ta & tb))


def _xyxy_ratio_to_xywh_px(box: List[float], w: int, h: int) -> Tuple[List[int], List[int]]:
    """[x0,y0,x1,y1] in [0,1] -> ([x,y,w,h]px, [cx,cy]px)."""
    x0, y0, x1, y1 = box
    px = int(round(x0 * w))
    py = int(round(y0 * h))
    pw = max(1, int(round((x1 - x0) * w)))
    ph = max(1, int(round((y1 - y0) * h)))
    cx = px + pw // 2
    cy = py + ph // 2
    return [px, py, pw, ph], [cx, cy]


_VLM_NAMING_PROMPT = (
    "你看到的是一张 GUI 截图，图上每个可交互区域都画了红框并标了数字编号。\n"
    "请完成三件事：\n"
    "1) 给出当前**活动应用的最外层主窗口**的包围框 window=[x0,y0,x1,y1]，坐标用 0~1 的相对比例"
    "（不要包含桌面、Dock 任务栏、顶部系统状态栏）。\n"
    "2) 判断是否存在**模态对话框/弹窗**（遮住主窗口、需先处理的浮层）：若有，is_modal=true 并给出"
    "它的包围框 modal=[x0,y0,x1,y1]（0~1 比例）；若无，is_modal=false、modal=null。\n"
    "3) 为每个编号给出：语义名(name，中文或界面原文，简短)、类型(type: "
    "button/icon/text/input/menu/tab/link/checkbox/other)、是否可交互(interactive)、"
    "是否为当前已选中/激活项(selected；当前 tab/侧栏项=true)，以及探索类别(category)。\n"
    "**我们在遍历一个应用、找出它的全部功能页面。核心判断法则**：想象点下这个元素，"
    "会不会进入/弹出一个你现在看不到的新界面(新页面/面板/对话框/菜单/选项列表)？"
    "会→navigation(要探)；只是填值/改数→shallow；不可逆的提交/删除/开关→dangerous；"
    "纯只读文字→display。\n"
    "**type 规则**：导航到新页面的侧栏分类/设置项/列表行一律用 link 或 button；"
    "menu 只留给“显示当前取值、点击才展开选项”的值下拉(如电话类型 Home/Work、排序方式)；"
    "纯只读文字用 text、文本输入框用 input。**不要把设置项标成 menu**。\n"
    "category 四选一：\n"
    "  - navigation: 点了会进入/弹出新界面——侧栏分类、设置项、标签页、二级入口、"
    "“更多/管理”、分页、独立的下拉选择器(语言/排序，展开算记录一次功能)、"
    "打开对话框或帮助/关于/快捷键页的按钮。这些是**要探索的**。\n"
    "  - shallow: 点了不出现任何新界面，只是填个值/改个数——文本字符输入、数值调整、"
    "计算器数字与运算符(=+-×÷C)、复制/撤销/缩放/导出、已展开列表里只改当前取值的选项。"
    "**特别注意「数据录入表单」**：一屏排着多个输入框时(如新建联系人的 姓/名/电话/邮箱/生日，"
    "或登录的 账号/密码)，这**整个表单算一个功能**——里面的输入框、以及紧挨字段的值下拉"
    "(电话类型、日期选择)都是填表机制，一律 shallow，**不要**把每个字段当独立功能入口；"
    "只有会离开表单去别处的按钮(如右上角打开另一组设置的 ⋮)才算 navigation。"
    "这些**跳过不点但记录**。\n"
    "  - dangerous: 会终止/中断探索或不可恢复的操作——关机/重启/注销/挂起/退出应用，"
    "以及 安装/更新/卸载、删除/移除/重置/清除、保存/应用/添加 等提交系统配置的、"
    "网络/账户更改、权限/隐私/安全开关，以及窗口关闭/最小化/最大化。这些**绝不点击**。"
    "（注意：应用内可逆的取值选择如计算器数制/单位/主题/排序，不算 dangerous，归 shallow）\n"
    "  - display: 纯展示只读内容——文字标签/标题/说明/日期/版本号/状态指示，点击无效，跳过。\n"
    "只输出一个 JSON 对象，不要任何解释或 markdown 围栏，格式严格如下：\n"
    '{"window":[0.06,0.03,0.64,0.97],"is_modal":false,"modal":null,"elements":['
    '{"id":0,"name":"网络","type":"link","category":"navigation","interactive":true,"selected":true},'
    '{"id":1,"name":"数字7","type":"button","category":"shallow","interactive":true},'
    '{"id":2,"name":"删除","type":"button","category":"dangerous","interactive":true},'
    '{"id":3,"name":"版本说明","type":"text","category":"display","interactive":false}]}\n'
    "编号必须与图上一致；看不清的框 name 给空字符串、category 给 display、interactive 给 false。"
)


# Grounding prompt: ONE call directly locates + names + classifies every element.
# Unlike _VLM_NAMING_PROMPT (which only labels pre-drawn YOLO boxes), this asks
# the VLM to find the elements itself and return their bbox, so prominent rows
# YOLO never boxed (the Settings home "Network & internet") are recovered and no
# OCR garbage is produced. Coordinates are 0~1000 normalized (Qwen convention);
# the parser converts x/1000*W, y/1000*H. Same four-category taxonomy as naming.
# VLM grounding is RETRIED on an empty/failed result rather than dropping to
# YOLO+OCR: an empty grounding is almost always TRANSIENT (a timeout or unparseable
# JSON), and a re-ask returns the same high-quality elements — whereas YOLO+OCR
# misses prominent rows (Settings "Network & internet") AND injects OCR garbage the
# user does not trust. Bounded so a genuinely element-less frame still terminates.
_GROUNDING_MAX_ATTEMPTS = 1
_GROUNDING_REQUEST_TIMEOUT = float(
    os.environ.get("GUIWALK_GROUNDING_TIMEOUT", "150"))


_VLM_GROUNDING_PROMPT = (
    "你看到的是一张 GUI 截图(手机或桌面应用)。请**直接定位**图中所有【有意义的可交互"
    "元素】并给出位置框,用于 UI 遍历;不依赖编号,自己判断。只输出一个 JSON,含:\n"
    "1) window=[x0,y0,x1,y1]:活动应用最外层主窗口(不含桌面/Dock/顶部系统状态栏)。\n"
    "2) is_interruption(true/false):当前画面上有没有**挡在应用和用户之间、不属于应用本身"
    "功能、应当直接关掉/跳过才能开始正常使用**的浮层。**判据只看语义(它是不是应用的功能),"
    "不看大小/位置/是否居中**——首屏的欢迎页/引导向导/新功能介绍(哪怕全屏铺满、居中显示)、"
    "cookie 同意、登录/注册墙(非必须登录时)、更新提示/更新失败气泡(如 Chrome "
    "\"Can't update Chrome / Reinstall\"、\"Software Updates Available\")、评分/订阅/促销弹窗、"
    "通知/权限请求等,都算 is_interruption=true。这些引擎会**自动点掉再重看**,不会当成功能页。\n"
    "3) is_modal(true/false) + modal=[x0,y0,x1,y1]或null:**仅当** is_interruption=false 时才考虑——"
    "是否有一个**应用自身功能**的对话框浮在主界面上、需要先在其中操作(如\"未保存,是否保存?\"、"
    "新建/设置/属性/查找替换对话框、应用弹的登录框)。它是应用的一部分、值得进去探索,所以给出它的"
    "包围框 modal=[..]让遍历聚焦其中;若无则 is_modal=false、modal=null。\n"
    "   **二者互斥且 is_interruption 优先**:拿不准一个浮层是"
    "'该关掉的干扰'还是'该探索的功能对话框'时——若它是首启欢迎/更新/cookie/广告/评分这类"
    "**与应用核心功能无关、只是拦路**的,一律 is_interruption=true、is_modal=false。\n"
    "3c) is_system_dialog(true/false):当前弹窗是否是**系统级通用对话框**(文件选择/打开/"
    "保存/打印/系统权限授权等——操作系统提供、不属于本应用功能的浮层)。\n"
    "4) elements:输出**两类**元素,都给 name/type/bbox/interactive/category/group —— "
    "①每个**可交互元素**(按钮/开关/输入/链接/列表行/侧栏项…);②能**标识本页身份**的关键"
    "**内容文字**:页面标题、分区小标题、以及描述当前状态的说明句(如 \"Bluetooth Turned "
    "Off\"、\"No Thunderbolt support\"、\"No Printers Found\")—— 这类标 type=text、"
    "category=display、interactive=false,专门用来区分内容稀疏、几乎没有可点控件的页面;"
    "**②类只取标签/标题本身,后面跟的具体数值/百分比别带**(出 \"Refresh Rate\" 而非 "
    "\"Refresh Rate 59.96 Hz\"、出 \"Battery\" 而非 \"Battery 47%\"):\n"
    "   · name:界面里真实可读的文字(简短;看不清给简短描述,别编乱码)。\n"
    "   · type:button/icon/text/input/menu/tab/link/checkbox/other。导航到新页的侧栏项/"
    "设置项/列表行用 link 或 button;menu 只给点击才展开选项的值下拉(如电话类型、排序)。\n"
    "   · bbox=[x0,y0,x1,y1]:**0~1000 整数**(相对图像宽高,左上为原点)。\n"
    "   · category(想象点下它会怎样,四选一):\n"
    "       navigation=进入/弹出一个现在看不到的新页面/面板/对话框/菜单 → 要探索;\n"
    "       shallow=只是填值/改数/输入,或数据录入表单里的字段(不出新页) → 跳过但记录;\n"
    "       dangerous=关机/删除/安装/卸载/重置、保存或提交配置、权限隐私开关、关窗等"
    "**不可逆或会中断探索**的 → 绝不点;\n"
    "       display=纯只读文字/标题/状态 → 跳过。\n"
    "   · selected(true/false,默认 false):这个元素当前是否已选中/已激活(当前 tab 的高亮/"
    "下划线、当前侧栏项、已选 radio/checkbox)。只按截图可见状态判断;当前 tab 必须 true,"
    "其余同级 tab 必须 false。\n"
    "   · back(true/false,默认 false):这个元素是不是【回退上一层】的控件—— 左上角的"
    "返回箭头 ‹/←/Back/返回、或**对话框自身**的关闭 ×/Close/取消/完成(点了回到上一页/关掉这层浮层)。"
    "**要区分**:整窗右上角关闭**整个应用**的 ×(点了 app 就退出了)**不是** back、它是 dangerous;"
    "内容里名字带 back 的普通项(如 Backups 备份)、或【弹窗/帮助里解释快捷键的说明文字】"
    "(如\"Alt+← Go back to previous panel\"这种是 display 文字,不是控件)也**不是** back。"
    "判据是'点了会不会退回上一层',不是看名字/位置。\n"
    "   · group:**只给【同质功能入口】分组** —— 一批点开后进入**同一种功能页/详情页**、"
    "只是承载数据不同的内容项(小红书任一帖子/淘宝任一商品/歌单任一首歌/wifi 列表任一网络/"
    "任一联系人/任一邮件——点开都是**同一种页**,只是里面数据不同)→ 标**同一个组名**"
    "(如 post_item/song_item/wifi_item)。\n"
    "     **判据是功能同不同质,不是长得像**:哪怕排版骨架一模一样批量重复,只要每一项点开是"
    "**不同的功能页**,就**不是一个组、group 必须留空**、每一项都要单独探索。"
    "反例:设置侧栏 Network/Bluetooth/Sound/Displays/Power —— 排版全是图标+标签行长得一样,"
    "但各自是**完全不同的功能**、数量固定 → **绝不分组,group 一律留空**;工具栏/标签栏/"
    "固定导航菜单同理,不分组。\n"
    "尽量找全:小图标按钮、侧栏每一项、列表每一行、段落或行旁的 +/−/齿轮/开关、以及内容区的"
    "**标题/状态说明文字**都要框;②类只要**标识性/结构文字**,**别把会变的数据值**(IP、"
    "数字、时间、百分比、已选中的具体值)当标识文字输出(否则同一页会因数据变化而分裂);"
    "排除系统状态栏(时间/电量/信号)、纯装饰、壁纸、乱码。\n"
    "**还要排除【不属于当前应用窗口】的系统级浮层/通知**:操作系统弹出的通知横幅/toast"
    "(常在屏幕顶部或角落一闪而过,形如「应用名 + 已就绪/已完成/已安装/有更新」,例:"
    "「Ubuntu Software \"Software\" is ready」)、系统托盘气泡、桌面全局通知等——它们由系统/"
    "别的程序渲染、不是本应用的功能内容,一律不框、不当元素输出(几何上可能压在本应用窗口"
    "顶部,但语义上在 app 之外)。\n"
    "另外在顶层给一个 page 字段:用 2-6 字概括**这一页是什么**(页面主题/标题的语义名,"
    "给人看,如\"网络\"\"蓝牙\"\"声音\"\"搜索\"\"应用\");拿不准给最贴切的简短词,别留空。\n"
    "只输出 JSON,无解释无 markdown 围栏,格式:\n"
    '{"window":[60,30,640,970],"is_modal":false,"modal":null,"is_system_dialog":false,"is_interruption":false,"page":"网络",'
    '"elements":[{"name":"网络","type":"link","category":"navigation","interactive":true,'
    '"bbox":[0,376,1000,481],"selected":true,"back":false,"group":""},'
    '{"name":"闹钟 7:00","type":"link","category":"navigation","interactive":true,'
    '"bbox":[0,500,1000,600],"group":"alarm_item"},'
    '{"name":"闹钟 8:30","type":"link","category":"navigation","interactive":true,'
    '"bbox":[0,610,1000,710],"group":"alarm_item"}]}'
)


def _draw_som(image: Image.Image, boxes_xywh: List[List[int]]) -> np.ndarray:
    """Draw numbered red boxes (Set-of-Mark) on a copy. Returns ndarray (RGB)."""
    img = image.copy()
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 16)
    except Exception:
        font = ImageFont.load_default()
    for idx, (x, y, w, h) in enumerate(boxes_xywh):
        draw.rectangle([x, y, x + w, y + h], outline=(255, 0, 0), width=2)
        label = str(idx)
        ly = max(0, y - 16)
        # filled label chip for readability
        draw.rectangle([x, ly, x + 8 * len(label) + 4, ly + 15], fill=(255, 0, 0))
        draw.text((x + 2, ly), label, fill=(255, 255, 255), font=font)
    return np.asarray(img)


def _parse_vlm_json(raw: str):
    """Tolerant parse of the naming response.

    Returns (elements_list, meta) where meta = {window, is_modal, modal}.
    Accepts the object shape {"window":..,"is_modal":..,"modal":..,"elements":[..]}
    or a bare [...] array (back-compat / model drift).
    """
    empty_meta = {"window": None, "is_modal": False, "modal": None,
                  "is_system_dialog": False, "is_interruption": False, "page": None}
    if not raw:
        return None, empty_meta
    txt = raw.strip()
    txt = re.sub(r"^```(?:json)?", "", txt).strip()
    txt = re.sub(r"```$", "", txt).strip()

    def _split(obj):
        if isinstance(obj, dict):
            meta = {"window": obj.get("window"),
                    "is_modal": bool(obj.get("is_modal", False)),
                    "modal": obj.get("modal"),
                    "is_system_dialog": bool(obj.get("is_system_dialog", False)),
                    "is_interruption": bool(obj.get("is_interruption", False)),
                    "page": obj.get("page")}
            return obj.get("elements"), meta
        if isinstance(obj, list):
            return obj, dict(empty_meta)
        return None, dict(empty_meta)

    try:
        return _split(json.loads(txt))
    except Exception:
        pass
    m = re.search(r"\{.*\}", txt, re.DOTALL)
    if m:
        try:
            return _split(json.loads(m.group(0)))
        except Exception:
            pass
    m = re.search(r"\[.*\]", txt, re.DOTALL)
    if m:
        try:
            return _split(json.loads(m.group(0)))
        except Exception:
            return None, dict(empty_meta)
    return None, dict(empty_meta)


class VisualPerception:
    """Detects and names clickable regions from a screenshot, no a11y.

    Parameters
    ----------
    yolo_model : ultralytics YOLO model (from get_yolo_model)
    agent : GUIGenAgent — used for VLM unified naming via predict_mm
    caption_mp : optional Florence-2 {'model','processor'} for caption fallback
    box_threshold / iou_threshold : YOLO detection / overlap-removal knobs
    use_ocr : when True, run easyocr to recover text-only entries (e.g. left-nav
        menu items) that YOLO can't box. These get merged via the same
        ``remove_overlap_new`` OCR-priority logic the full OmniParser uses.
    ocr_engine : "easyocr" (official default) or "paddleocr". OmniParser itself
        ships NO OCR model — it imports easyocr/paddleocr exactly like this.
    ocr_languages : easyocr language list (default English + simplified Chinese)
    """

    def __init__(
        self,
        yolo_model,
        agent=None,
        caption_mp: Optional[Dict[str, Any]] = None,
        box_threshold: float = 0.05,
        iou_threshold: float = 0.7,
        batch_size: int = 128,
        use_ocr: bool = True,
        ocr_engine: str = "easyocr",
        ocr_languages: Optional[List[str]] = None,
        ocr_text_threshold: float = 0.5,
    ):
        self.yolo_model = yolo_model
        self.agent = agent
        self.caption_mp = caption_mp
        self.box_threshold = box_threshold
        self.iou_threshold = iou_threshold
        self.batch_size = batch_size
        self.use_ocr = use_ocr
        self.ocr_engine = ocr_engine
        self.ocr_languages = ocr_languages or ["en", "ch_sim"]
        self.ocr_text_threshold = ocr_text_threshold
        self.last_som_image: Optional[np.ndarray] = None
        # When True, detect_and_name sources elements from a SINGLE VLM grounding
        # call (name+type+category+bbox in one shot) instead of YOLO+OCR+SoM-naming.
        # Recovers prominent rows YOLO misses (Settings "Network & internet") and
        # emits no OCR garbage. Set by the engine/run for the pure-visual path;
        # YOLO+OCR stays as the automatic fallback when grounding returns nothing.
        self.use_vlm_grounding = False
        self.last_window_xywh: Optional[List[int]] = None  # active surface px
        # [A: real-window crop] desktop engine sets this to the wmctrl window rect
        # [x,y,w,h]px so grounding is cropped to the app window (GNOME Dock + top
        # bar dropped, not clicked). None on mobile/unset → fall back to the
        # VLM-reported window bbox (self.last_window_xywh) below.
        self.window_px_override: Optional[List[int]] = None
        self.last_is_modal: bool = False
        # [2026-07-07 用户] 整页 VLM 语义名(grounding 顺带出的 page 字段),供注册日志/
        # 监视窗口即时显示"这是什么页"(如"网络""蓝牙""搜索")。None = 本帧未命名。
        self.last_page_name: Optional[str] = None
        # [2026-07-07 用户] 过滤前的全量元素(含 display 标题),供 region-set 身份用。
        self.last_all_elements: List["VisualElement"] = []
        # [VLM label] the current overlay is a SYSTEM dialog (file chooser / print /
        # OS permission) — not an app function; engine skips exploring it. Set from
        # the grounding meta, replacing the old目录名 code heuristic.
        self.last_is_system_dialog: bool = False
        # [interruption dismiss] boot/first-run wizard, cookie/consent, update,
        # rating/permission/ad popup — an overlay to CLOSE, not explore; the engine
        # dismisses it to reveal the real page (task #42).
        self.last_is_interruption: bool = False
        self.last_node_local_functions: List[Dict[str, Any]] = []  # shallow recs
        self._ocr_reader = None  # lazy-initialised easyocr.Reader / PaddleOCR
        # Optional shared VLMRoleCache set by the engine. SoM naming uses a tight
        # pHash bucket; geometry-bearing grounding uses exact screenshot MD5 and
        # caches the raw response so every hit rebuilds fresh element objects.
        self.cache = None
        self.vlm_ledger = None
        self._cur_frame_bytes: Optional[bytes] = None  # frame being named now
        self.last_grounding_response: Optional[str] = None
        # [2026-07-07 用户 删除] state-reuse hook 已删(pHash 抄近路暗坑)——每帧真感知。

    def _get_ocr_reader(self):
        """Lazy OCR init, mirroring official OmniParser (which imports both
        easyocr and paddleocr). The repo's ``check_ocr_box`` references an
        uninitialised global ``paddle_ocr``/``reader`` (OCR was never actually
        wired here), so we own the reader instead of calling that helper.
        """
        if self._ocr_reader is None:
            import torch
            if self.ocr_engine == "paddleocr":
                from paddleocr import PaddleOCR
                # Match official OmniParser PaddleOCR config (lang fixed to 'en';
                # paddle's 'ch' model also reads latin, good enough for GUIs).
                self._ocr_reader = PaddleOCR(
                    lang="ch", use_angle_cls=False, show_log=False,
                    use_dilation=True, det_db_score_mode="slow")
            else:
                import easyocr
                self._ocr_reader = easyocr.Reader(
                    self.ocr_languages, gpu=torch.cuda.is_available())
        return self._ocr_reader

    def _ocr_elements(self, image: Image.Image) -> List[Dict[str, Any]]:
        """Return OCR text boxes as remove_overlap_new-style elements ([0,1] xyxy)."""
        from gui_rewalk.env.utils import int_box_area
        w, h = image.size
        img_np = np.asarray(image)
        try:
            reader = self._get_ocr_reader()
            if self.ocr_engine == "paddleocr":
                # paddle returns [[ [poly, (text, conf)], ... ]]
                result = reader.ocr(img_np, cls=False)[0] or []
                raw = [(item[0], item[1][0], item[1][1]) for item in result
                       if item[1][1] >= self.ocr_text_threshold]
            else:
                raw = reader.readtext(img_np, text_threshold=self.ocr_text_threshold)
        except Exception as e:
            logger.warning("OCR (%s) failed (%s); continuing YOLO-only",
                           self.ocr_engine, e)
            return []
        elems = []
        for poly, text, _conf in raw:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            bbox = [min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h]
            if int_box_area(bbox, w, h) <= 0:
                continue
            elems.append({"type": "text", "bbox": bbox, "interactivity": False,
                          "content": (text or "").strip(),
                          "source": "box_ocr_content_ocr"})
        return elems

    # ── detection ────────────────────────────────────────────────────────
    def detect(self, image: Image.Image) -> List[Dict[str, Any]]:
        """YOLO (+optional OCR) + overlap removal. Returns dicts: [0,1] xyxy bbox.

        With OCR enabled the result includes text-only entries (e.g. left-nav
        menu items) that YOLO alone misses — the dominant gap measured on the
        Settings page (YOLO 56 vs YOLO+OCR 78 boxes).
        """
        from gui_rewalk.env.utils import predict_yolo, remove_overlap_new
        import torch

        image = image.convert("RGB")
        w, h = image.size
        xyxy, conf, _ = predict_yolo(
            model=self.yolo_model, image=image, box_threshold=self.box_threshold,
            imgsz=(h, w), scale_img=False, iou_threshold=0.1, yolo_print=False,
        )
        yolo_ratio = (xyxy / torch.tensor([w, h, w, h], device=xyxy.device)).cpu().tolist() \
            if len(xyxy) else []
        conf_list = conf.cpu().tolist() if len(xyxy) else []
        elems = [
            {"type": "icon", "bbox": b, "interactivity": True, "content": None, "_score": s}
            for b, s in zip(yolo_ratio, conf_list)
        ]

        ocr_bbox = self._ocr_elements(image) if self.use_ocr else None
        if not elems and not ocr_bbox:
            return []

        filtered = remove_overlap_new(
            boxes=elems, iou_threshold=self.iou_threshold, ocr_bbox=ocr_bbox or None)
        score_by_box = {tuple(e["bbox"]): e.get("_score", 0.0) for e in elems}
        for e in filtered:
            if "_score" not in e:
                e["_score"] = score_by_box.get(tuple(e["bbox"]), 0.0)
        return filtered or []

    # ── naming ───────────────────────────────────────────────────────────
    def _name_with_vlm(self, som_image: np.ndarray, n: int):
        """Return (names_by_id, meta). meta = {window, is_modal, modal}.

        Priority-4: memoised by the SOURCE frame's pHash via the shared cache (if
        wired). YOLO boxes are recomputed deterministically from the same frame,
        so a cached id->name table stays valid for an identical re-perception.
        """
        empty_meta = {"window": None, "is_modal": False, "modal": None}
        if self.agent is None:
            return {}, empty_meta
        cache = getattr(self, "cache", None)
        frame = getattr(self, "_cur_frame_bytes", None)
        if cache is not None and frame:
            hit, cached = cache.lookup_naming(frame)
            if hit:
                return cached
        try:
            from .visual_cache import predict_mm_role
            resp, *_ = predict_mm_role(
                self.agent, "perception_naming", _VLM_NAMING_PROMPT,
                [som_image], getattr(self, "vlm_ledger", None))
        except Exception as e:
            logger.warning("VLM naming call failed: %s", e)
            return {}, empty_meta
        parsed, meta = _parse_vlm_json(resp)
        if not parsed:
            logger.warning("VLM naming returned unparseable JSON; caption fallback")
            return {}, meta
        out: Dict[int, Dict[str, Any]] = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            try:
                idx = int(item.get("id"))
            except (TypeError, ValueError):
                continue
            if 0 <= idx < n:
                out[idx] = item
        if cache is not None and frame:
            cache.put_naming(frame, (out, meta))
        return out, meta

    def _caption_fallback(self, filtered: List[Dict[str, Any]], image_np: np.ndarray) -> List[str]:
        if not self.caption_mp:
            return ["" for _ in filtered]
        try:
            from gui_rewalk.env.utils import get_parsed_content_icon
            import torch
            boxes_t = torch.tensor([e["bbox"] for e in filtered])
            caps = get_parsed_content_icon(
                boxes_t, starting_idx=0, image_source=image_np,
                caption_model_processor=self.caption_mp, prompt=None,
                batch_size=self.batch_size,
            )
            return [(c or "").strip() for c in caps]
        except Exception as e:
            logger.warning("Florence-2 caption fallback failed: %s", e)
            return ["" for _ in filtered]

    # ── VLM grounding (alternative element source) ───────────────────────
    def _ground_with_vlm(self, image, image_np, w, h, *,
                         force_refresh: bool = False) -> List["VisualElement"]:
        """One predict_mm returns ALL interactive elements with name/type/category
        + bbox (normalized [0,1000] -> px). No YOLO/OCR. Sets last_som_image (boxes
        drawn on the frame), last_window_xywh and last_is_modal. Returns the
        VisualElement list (empty list = grounding yielded nothing -> caller falls
        back to YOLO+OCR)."""
        from .visual_filter import window_ratio_to_px
        self.last_window_xywh = None
        self.last_is_modal = False
        self.last_is_system_dialog = False
        self.last_is_interruption = False
        self.last_grounding_response = None
        if self.agent is None:
            self.last_som_image = image_np
            return []
        frame = getattr(self, "_cur_frame_bytes", None)
        cache = getattr(self, "cache", None)
        cache_hit = False
        resp = None
        if cache is not None and frame and not force_refresh:
            cache_hit, resp = cache.lookup_grounding(frame)
        if not cache_hit:
            try:
                from .visual_cache import predict_mm_role
                resp, *_ = predict_mm_role(
                    self.agent, "grounding", _VLM_GROUNDING_PROMPT,
                    [image_np], getattr(self, "vlm_ledger", None),
                    max_attempts=1,
                    timeout_seconds=_GROUNDING_REQUEST_TIMEOUT)
            except Exception as e:
                logger.warning("VLM grounding call failed: %s", e)
                self.last_som_image = image_np
                return []
        self.last_grounding_response = resp
        parsed, meta = _parse_vlm_json(resp)

        # window / modal also come back in [0,1000] -> ratio for *_ratio_to_px
        def _ratio(b):
            if isinstance(b, (list, tuple)) and len(b) == 4:
                try:
                    return [max(0.0, min(1.0, float(v) / 1000.0)) for v in b]
                except (TypeError, ValueError):
                    return None
            return None
        if meta.get("is_modal") and _ratio(meta.get("modal")):
            self.last_window_xywh = window_ratio_to_px(_ratio(meta.get("modal")), (w, h))
            self.last_is_modal = True
        else:
            self.last_window_xywh = window_ratio_to_px(_ratio(meta.get("window")), (w, h))
            self.last_is_modal = False
        self.last_is_system_dialog = bool(meta.get("is_system_dialog"))
        # [2026-07-08] grounding 路径此前漏设 is_interruption(只 reset 不赋值)→
        # dismisser 门(engine:_dismiss_interruptions)永远看到 False、从不触发关闭浮层。
        # 补上后, VLM 判定的更新/cookie/欢迎页等打断浮层才会被真正点掉再重看。
        self.last_is_interruption = bool(meta.get("is_interruption"))
        self.last_page_name = (str(meta.get("page") or "").strip() or None)

        elements: List[VisualElement] = []
        for item in (parsed or []):
            if not isinstance(item, dict):
                continue
            bbox = item.get("bbox") or item.get("bbox_2d") or item.get("box")
            if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
                continue
            try:
                x0, y0, x1, y1 = (float(v) for v in bbox)
            except (TypeError, ValueError):
                continue
            if x1 < x0:
                x0, x1 = x1, x0
            if y1 < y0:
                y0, y1 = y1, y0
            px = max(0, min(w - 1, int(round(x0 / 1000.0 * w))))
            py = max(0, min(h - 1, int(round(y0 / 1000.0 * h))))
            pw = max(1, int(round((x1 - x0) / 1000.0 * w)))
            ph_ = max(1, int(round((y1 - y0) / 1000.0 * h)))
            name = str(item.get("name", "")).strip()
            elements.append(VisualElement(
                id=len(elements), name=name,
                bbox_xywh=[px, py, pw, ph_], center=[px + pw // 2, py + ph_ // 2],
                el_type=str(item.get("type", "icon")),
                interactive=bool(item.get("interactive", True)),
                category=str(item.get("category", "")).strip().lower(),
                score=1.0, source="vlm_ground",
                group=str(item.get("group", "")).strip().lower(),
                back=bool(item.get("back", False)),
                selected=bool(item.get("selected", False)),
            ))
        self.last_som_image = (_draw_som(image, [e.bbox_xywh for e in elements])
                               if elements else image_np)
        # Cache only a usable response.  Empty/unparseable results keep the retry
        # path alive; a reviewer-triggered force refresh overwrites an older bad
        # but parseable grounding with the newer response.
        if (elements and cache is not None and frame
                and not cache_hit and not force_refresh):
            cache.put_grounding(frame, resp)
        return elements

    def _yolo_detect_name(self, image, image_np, w, h) -> Optional[List["VisualElement"]]:
        """Original pipeline: YOLO(+OCR) detect -> SoM -> VLM naming -> elements.
        Returns None when detection finds nothing. Sets last_som_image/window."""
        from .visual_filter import window_ratio_to_px
        filtered = self.detect(image)
        if not filtered:
            self.last_som_image = image_np
            return None

        boxes_xywh, centers = [], []
        for e in filtered:
            xywh, center = _xyxy_ratio_to_xywh_px(e["bbox"], w, h)
            boxes_xywh.append(xywh)
            centers.append(center)

        som_image = _draw_som(image, boxes_xywh)
        self.last_som_image = som_image
        vlm_names, vlm_meta = self._name_with_vlm(som_image, len(filtered))
        # Active surface = modal bbox when a modal is present (aligns with the
        # a11y traversal's _pick_active_surface), else the main window.
        if vlm_meta.get("is_modal") and vlm_meta.get("modal"):
            crop_box = window_ratio_to_px(vlm_meta.get("modal"), (w, h))
            self.last_is_modal = True
        else:
            crop_box = window_ratio_to_px(vlm_meta.get("window"), (w, h))
            self.last_is_modal = False
        self.last_window_xywh = crop_box
        captions = None
        if len(vlm_names) < len(filtered):
            captions = self._caption_fallback(filtered, image_np)

        elements: List[VisualElement] = []
        for i, e in enumerate(filtered):
            meta = vlm_names.get(i)
            ocr_content = (e.get("content") or "").strip()
            is_text_box = e.get("type") == "text"
            category = ""
            if meta and (meta.get("name") or "").strip():
                name = str(meta["name"]).strip()
                el_type = str(meta.get("type", "icon"))
                interactive = bool(meta.get("interactive", True))
                category = str(meta.get("category", "")).strip().lower()
                source = "vlm"
                # (root cause #2) The VLM SoM-id->name table DRIFTS on dense
                # screenshots: it names a real row, but binds that name to the
                # WRONG box (a launcher app name on a Settings row). OCR text is
                # geometry-bound to THIS exact box and cannot drift across the map.
                # So when this box has its own OCR text AND the VLM name shares no
                # token with it, the VLM name is mis-bound — prefer the OCR label,
                # which actually sits at this box's location. Only overrides on a
                # genuine disagreement (no shared token); a matching name is kept.
                if ocr_content and not _shares_token(name, ocr_content):
                    logger.debug("name re-bind (drift): VLM '%s' != OCR '%s' at "
                                 "box %d -> using OCR", name, ocr_content, i)
                    name = ocr_content
                    source = "ocr_rebind"
            elif ocr_content:
                # OCR recovered the label (e.g. left-nav menu item). Treat as a
                # clickable nav entry — this is the whole point of adding OCR.
                name = ocr_content
                el_type = "text" if is_text_box else "icon"
                interactive = True
                category = "navigation"
                source = "ocr"
            else:
                name = (captions[i] if captions else "") or ""
                el_type = "icon"
                interactive = True
                source = "caption" if name else "yolo"
            elements.append(VisualElement(
                id=i, name=name, bbox_xywh=boxes_xywh[i], center=centers[i],
                el_type=el_type, interactive=interactive, category=category,
                score=round(float(e.get("_score", 0.0)), 4), source=source,
                selected=bool(meta.get("selected", False)) if meta else False,
            ))
        return elements

    # ── public API ───────────────────────────────────────────────────────
    def detect_and_name(self, screenshot_bytes: bytes,
                        apply_filter: bool = True,
                        system_band: str = "both",
                        force_refresh: bool = False) -> List[VisualElement]:
        """Full pipeline: returns named VisualElements with pixel coords.

        When ``apply_filter`` is True (engine default), the result is the
        screenshot-only analogue of app_filter.py: elements outside the active
        surface (window, or modal bbox when a modal is present) are dropped, and
        the four-category model (graph_prompts.py) is applied —
        ``navigation`` is kept (clickable), while ``dangerous`` / ``shallow`` /
        ``display`` are dropped from the click set. ``shallow`` elements are
        also recorded in ``self.last_node_local_functions`` (discover, don't
        execute). Set ``apply_filter=False`` to keep everything (annotation).
        """
        from .visual_filter import (
            center_in_window, in_system_ui_band, should_record_node_local,
            candidate_priority, is_enqueueable, effective_category,
            window_ratio_to_px, keyboard_key_indices, form_field_indices,
            NAVIGATION_CATEGORY)

        # Remember the source frame so _name_with_vlm can pHash-key its cache.
        self._cur_frame_bytes = screenshot_bytes
        # A failed perception must not leak semantic metadata from the previous
        # frame into identity, review, or graph output.
        self.last_page_name = None
        self.last_all_elements = []
        self.last_node_local_functions = []
        self.last_grounding_response = None

        # [2026-07-07 用户 删除] pHash state-reuse 已删(暗坑): 它在 grounding 前用
        # pHash 判帧、绕过 region-set,框架相似的子页被误判成已见帧→复用旧元素→content
        # 永不更新→全部假合并。每帧都真感知,region-set 身份才可靠。

        image = _to_pil(screenshot_bytes)
        w, h = image.size
        image_np = np.asarray(image)

        # Element production — two interchangeable sources, then the shared filter:
        #   (A) VLM grounding (use_vlm_grounding=True): ONE predict_mm returns every
        #       interactive element with name/type/category + bbox directly
        #       ([0,1000]-normalized -> px), no YOLO/OCR. Recovers prominent rows
        #       YOLO never boxed (the Settings home "Network & internet") and emits
        #       none of the OCR garbage ("uuunU"/"VIUIAUIUI") YOLO+OCR produced.
        #   (B) YOLO(+OCR) -> SoM -> VLM naming (the original pipeline; fallback).
        # Each helper sets last_som_image/last_window_xywh/last_is_modal and returns
        # a VisualElement list (or None = nothing detected); the tail is shared.
        elements: Optional[List[VisualElement]] = None
        if getattr(self, "use_vlm_grounding", False):
            # Grounding gets one longer request (large structured output) instead
            # of short nested retries. Failure is handled fail-closed by _register.
            for _attempt in range(1, _GROUNDING_MAX_ATTEMPTS + 1):
                try:
                    elements = self._ground_with_vlm(
                        image, image_np, w, h,
                        force_refresh=force_refresh) or None
                except Exception as e:
                    logger.warning("VLM grounding call errored (attempt %d/%d): %s",
                                   _attempt, _GROUNDING_MAX_ATTEMPTS, e)
                    elements = None
                if elements is not None:
                    break
                if _attempt < _GROUNDING_MAX_ATTEMPTS:
                    logger.info("VLM grounding empty/failed; retrying (%d/%d)",
                                _attempt, _GROUNDING_MAX_ATTEMPTS)
                else:
                    logger.info("VLM grounding still empty after %d attempts; "
                                "returning [] (no YOLO/OCR fallback in grounding "
                                "mode — distrusted)", _GROUNDING_MAX_ATTEMPTS)
        else:
            elements = self._yolo_detect_name(image, image_np, w, h)
        if elements is None:
            return []  # nothing detected (blank frame, or all grounding retries empty)

        # normalise category to the resolved four-category value on every elem
        for el in elements:
            el.category = effective_category(el.category, el.name)
        # [2026-07-07 用户] 存过滤前的【全量元素】(含 display 分区标题等非交互项)。页面
        # 身份(region-set)要看所有元素 —— display 标题(Wired/VPN/Network Proxy…)最稳定、
        # 最能锚定页面身份; 探索才只用 navigation 候选(下面过滤后的 kept)。
        self.last_all_elements = list(elements)

        if not apply_filter:
            return elements

        # (priority-1) Stop HARD-dropping display/shallow rows here — that was
        # the dominant silent, unrecoverable coverage loss (most real Settings
        # navigation rows get mis-tagged ``display``/``shallow`` by the one-shot
        # per-element category, so they never reached the explorer at all). Now
        # we keep every non-dangerous in-window element and hand it to the
        # ExplorerAgent (which looks at the screenshot); the cheap category only
        # sets an explore-ORDER priority. ``shallow`` rows are ALSO recorded as
        # node-local functions (discover, don't execute) as before. Only
        # ``dangerous`` (truly-irreversible-on-tap) and out-of-window stay out.
        # (D17 visual port) On-screen keyboard / keypad suppression. A search box
        # is discover-only: clicking it to register the search page is fine, but
        # the soft keyboard it pops must NEVER be explorable — otherwise the
        # engine clicks letter keys ('b','y','d'...), TYPES a query, and spawns a
        # phantom search-results subtree. Detect a real key CLUSTER (>= N keys)
        # and drop those keys from the enqueueable set (the same generic intent as
        # the a11y _filter_obvious_value_entry_controls). Keyboard-free pages are
        # untouched (empty set). Indices are over the full ``elements`` list.
        kbd_idx = keyboard_key_indices([el.name for el in elements])

        # (form-leaf port) Data-entry FORM suppression. A contact/event/settings
        # editor is ONE explorable function (the form exists = a capability); its
        # input fields + value-picker dropdowns (phone-type Home/Work/Mobile, date
        # Birthday, relationship Assistant) are data-entry mechanics, NOT separate
        # function pages, so they must NOT each be enqueued (else BFS over-explores
        # the form field-by-field — contacts: the Create-contact form ate 5 of 9
        # nodes via its pickers, so "Fix & manage -> Settings" was never reached).
        # USER DIRECTIVE: 只发现功能页面，不实现功能. Mirrors the a11y
        # _filter_obvious_value_entry_controls. Gate requires >=1 real text input,
        # so a nav drawer / options menu / dialog (no inputs) is untouched —
        # dff86e15 (genuine NEW-navigation overlays still split) is preserved. The
        # form's genuinely-navigational chrome (Save / X-close / Back / a "More
        # options" overflow) is an icon/button, never an input/picker -> survives.
        # [2026-07-07 用户 删除] FORM_FIELD_SUPPRESS 已退休(恒 False)——form_idx 恒空。
        form_idx: set = set()

        kept: List[VisualElement] = []
        node_local: List[Dict[str, Any]] = []
        n_win = n_danger = n_shallow = n_lowprio = n_kbd = n_form = n_sysui = 0
        # [SCROLL-MAP CHANGE 18/B1] which bands apply to THIS image: a middle
        # chunk of a tall stitched composite has real rows in both bands
        # ("none"); the first chunk only has the status bar ("top"), the last
        # only the nav bar ("bottom"). Default "both" = original behaviour.
        _band_top = system_band in ("both", "top")
        _band_bottom = system_band in ("both", "bottom")
        for idx, el in enumerate(elements):
            if in_system_ui_band(el.center, (w, h),
                                 top=_band_top, bottom=_band_bottom):
                # top status bar (clock/battery/signal/Wi-Fi/DND) or bottom nav
                # bar — system UI, never an app function. Drop it (do not enqueue,
                # do not record): clicking it yields a self-loop and its dynamic
                # clock text would pollute state identity.
                n_sysui += 1
                continue
            # Focus priority: when a MODAL dialog is open, crop to it (last_window_xywh
            # already = the modal bbox) so the BACKGROUND sidebar/content — which the
            # dialog covers and deactivates — is dropped, not treated as clickable.
            # Only WITHOUT a modal does the real-window override (Dock/top-bar crop)
            # apply. The A override must NOT outrank the modal, else a dialog's
            # background sidebar re-enters the click set and the router keeps aiming
            # at a covered sidebar item → loop (2026-07-03 Backups dialog).
            _win = (self.last_window_xywh if self.last_is_modal
                    else (self.window_px_override or self.last_window_xywh))
            if not center_in_window(el.center, _win, (w, h)):
                n_win += 1
                continue
            if idx in kbd_idx:
                # soft-keyboard / keypad key — never a function entry; do not
                # enqueue (so it is never clicked / typed). Not recorded as a
                # node-local function either (it carries no app capability).
                n_kbd += 1
                continue
            if idx in form_idx:
                # data-entry-form field / value-picker — the form is ONE leaf
                # function; do NOT enqueue this widget as a separate exploration
                # target. Record it as a node-local function so the form's fields
                # are still DISCOVERED (capability inventory), never EXECUTED.
                node_local.append({"name": el.name, "el_type": el.el_type,
                                   "center": el.center, "bbox_xywh": el.bbox_xywh,
                                   "category": "form-field"})
                n_form += 1
                continue
            if should_record_node_local(el.category, el.name):
                # shallow: record as a node-local function (discover, don't run)
                node_local.append({"name": el.name, "el_type": el.el_type,
                                   "center": el.center, "bbox_xywh": el.bbox_xywh,
                                   "category": "shallow"})
                n_shallow += 1
            if not is_enqueueable(el.category, el.name):
                n_danger += 1
                continue  # dangerous — never enqueue
            el.priority = candidate_priority(el.category, el.name)
            if el.category != NAVIGATION_CATEGORY:
                n_lowprio += 1
            kept.append(el)
        self.last_node_local_functions = node_local
        if n_win or n_danger or n_shallow or n_lowprio or n_kbd or n_form or n_sysui:
            logger.info("visual_filter: dropped %d system-UI + %d outside + %d "
                        "dangerous + %d keyboard-keys + %d form-fields; kept %d/%d "
                        "(%d low-priority display/shallow handed to explorer, %d "
                        "shallow also recorded node-local, %d form-fields recorded "
                        "node-local, modal=%s)",
                        n_sysui, n_win, n_danger, n_kbd, n_form, len(kept),
                        len(elements), n_lowprio, n_shallow, n_form, self.last_is_modal)
        # re-index so SoM ids stay contiguous for the kept set
        for new_id, el in enumerate(kept):
            el.id = new_id
        return kept
