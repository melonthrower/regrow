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
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Names matching these (case-insensitive) are never clicked by the engine.
# Mirrors the existing "dangerous" classification intent: only shutdown/reboot/
# logout/format/delete-class destructive controls are skipped.
DANGER_WORDS = (
    "shut down", "shutdown", "power off", "reboot", "restart", "log out",
    "logout", "sign out", "format", "factory reset", "erase disk",
    "关机", "重启", "注销", "登出", "格式化", "恢复出厂", "清空磁盘",
)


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

    def is_dangerous(self) -> bool:
        low = (self.name or "").strip().lower()
        return any(w in low for w in DANGER_WORDS)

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
    "button/icon/text/input/menu/tab/link/checkbox/other)、是否可交互(interactive)，"
    "以及探索类别(category)，类别只能取以下四种之一：\n"
    "  - dangerous: 会终止/中断探索或不可恢复的操作——关机/重启/注销/挂起/退出应用，"
    "以及 安装/更新/卸载、删除/移除/重置/清除、保存/应用/添加 等提交系统配置的、"
    "网络/账户更改、权限/隐私/安全开关。这些**绝不点击**。"
    "（注意：应用内可逆的取值选择如计算器数制/单位/主题/排序，不算 dangerous，归 shallow）\n"
    "  - shallow: 点击后**不会出现任何新的 UI 界面/功能**，结果从标签即可预测——"
    "数值调整、计算器数字与运算符(=+-×÷C)、文本字符输入、复制/撤销/缩放/导出，"
    "以及已展开下拉/列表里只改变当前取值的选项。除非它会打开菜单/面板/对话框/模式切换/"
    "历史记录/设置页/帮助/关于/快捷键/文档等新界面，否则归 shallow。这些**跳过不点但记录**。\n"
    "  - navigation: 点击**可能出现当前不可见的新 UI 控件/菜单/页面/功能区**——"
    "菜单、侧栏分类、标签页、设置项、分页控件，以及结果无法仅凭标签预测的元素。"
    "闭合的下拉/选择器若点击会展开选项列表，也算 navigation（探一次以记录选项）。"
    "帮助/关于/快捷键/文档若打开对话框或页面，算 navigation。这些是**要探索的**。\n"
    "  - display: 纯展示只读内容——文字标签/标题/说明/日期/版本号/状态指示，点击无效，跳过。\n"
    "（窗口控制按钮如关闭/最小化/最大化请把 category 标为 dangerous）\n"
    "只输出一个 JSON 对象，不要任何解释或 markdown 围栏，格式严格如下：\n"
    '{"window":[0.06,0.03,0.64,0.97],"is_modal":false,"modal":null,"elements":['
    '{"id":0,"name":"网络","type":"menu","category":"navigation","interactive":true},'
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
_VLM_GROUNDING_PROMPT = (
    "你看到的是一张 GUI 截图（手机或桌面应用）。请你**直接定位**图中所有【有意义的可"
    "交互元素】并给出它们的位置框，用于 UI 遍历——不依赖任何编号，自己判断。\n"
    "请完成三件事：\n"
    "1) 给出当前**活动应用最外层主窗口**的包围框 window=[x0,y0,x1,y1]"
    "（不要包含桌面、Dock 任务栏、顶部系统状态栏）。\n"
    "2) 是否存在**模态对话框/弹窗**：有则 is_modal=true 且 modal=[x0,y0,x1,y1]；"
    "无则 is_modal=false、modal=null。\n"
    "3) 列出每个可交互元素：name(语义名，用界面里的真实文字，简短)、"
    "type(button/icon/text/input/menu/tab/link/checkbox/other)、interactive、"
    "category(四选一)、bbox=[x0,y0,x1,y1]。\n"
    "**type 规则**：导航到新页面的列表行/侧边栏分类/设置项一律用 link 或 button；"
    "menu/dropdown 只指显示当前取值、点击才展开选项的下拉选择器(如电话类型 Home/Work、"
    "排序方式)；纯只读文字用 text；文本输入框用 input。不要把设置项当成 menu。\n"
    "**所有坐标（bbox/window/modal）一律用 0~1000 的整数**：相对图像宽高归一化，"
    "左上角为原点，x 向右、y 向下（例：占满整行的条目 x 从 0 到 1000）。\n"
    "category 只能取以下之一：\n"
    "  - dangerous: 关机/重启/注销/挂起/退出应用、安装/更新/卸载、删除/移除/重置/清除、"
    "保存/应用/添加等提交系统配置、网络/账户更改、权限/隐私/安全开关、"
    "窗口关闭/最小化/最大化。**绝不点击**。\n"
    "  - shallow: 点击后不出现任何新界面，结果可从标签预测——数值调整、计算器数字与"
    "运算符、字符输入、复制/撤销/缩放/导出，已展开列表里只改当前取值的选项。**跳过但记录**。\n"
    "  - navigation: 点击可能出现当前不可见的新界面/菜单/页面/功能区——菜单、侧栏分类、"
    "标签页、设置项、分页控件、闭合的下拉(展开以记录选项)、打开对话框或页面的帮助/关于。"
    "**这些是要探索的**。\n"
    "  - display: 纯展示只读内容——标签/标题/说明/日期/版本号/状态指示，点击无效。\n"
    "要求：①尽量找全所有真实可点条目(含小图标按钮、侧边栏每一项、列表每一行)，"
    "**显眼的主入口绝不能漏**；②**排除**系统状态栏(时间/电量/信号/Wi-Fi 图标)、纯装饰、"
    "壁纸、无意义乱码；③name 必须是界面里真实可读的文字，看不清就给简短描述，**不要编造乱码**；"
    "④若页面有一组**重复的同质项**(多个闹钟/联系人/歌曲/文件/邮件——同类、结构一样,只是内容/"
    "时间/名字不同),给它们**同一个 group 标签**(如 alarm_item、contact_item、song_item);"
    "**独立的不同功能项(如设置里 Network/Bluetooth/Sound 这种不同类别)group 留空字符串**。\n"
    "只输出一个 JSON 对象,无任何解释或 markdown 围栏,每个元素含 name/type/category/interactive/"
    "bbox/group,格式严格如下：\n"
    '{"window":[60,30,640,970],"is_modal":false,"modal":null,"elements":['
    '{"name":"网络与互联网","type":"link","category":"navigation","interactive":true,'
    '"bbox":[0,376,1000,481],"group":""},'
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
    empty_meta = {"window": None, "is_modal": False, "modal": None}
    if not raw:
        return None, empty_meta
    txt = raw.strip()
    txt = re.sub(r"^```(?:json)?", "", txt).strip()
    txt = re.sub(r"```$", "", txt).strip()

    def _split(obj):
        if isinstance(obj, dict):
            meta = {"window": obj.get("window"),
                    "is_modal": bool(obj.get("is_modal", False)),
                    "modal": obj.get("modal")}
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
        self.last_is_modal: bool = False
        self.last_node_local_functions: List[Dict[str, Any]] = []  # shallow recs
        self._ocr_reader = None  # lazy-initialised easyocr.Reader / PaddleOCR
        # Optional shared VLMRoleCache (priority-4): set by the engine. When
        # present, the naming VLM call is memoised by the source frame's pHash so
        # re-perceiving an identical frame (backtrack re-observe) is free.
        self.cache = None
        self._cur_frame_bytes: Optional[bytes] = None  # frame being named now
        # Optional state-reuse hook (SPEED): set by the engine to
        # ``registry.identify``-backed lookup. Given the current frame bytes it
        # returns the already-registered state's named element list when the frame
        # CONFIDENTLY (tight pHash + SSIM) matches a known state, else None. When it
        # returns a list, ``detect_and_name`` reuses those elements verbatim and
        # runs NO YOLO and NO VLM naming — the backtrack re-observe / re-register of
        # a page we already named is then free instead of a full re-perception.
        self.reuse_named_elements_fn: Optional[Callable[[bytes], Optional[List["VisualElement"]]]] = None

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
        cache_key = None
        if cache is not None and frame:
            from .visual_cache import frame_phash
            ph = frame_phash(frame)
            if ph is not None:
                cache_key = ph
                hit = cache.naming.get(cache_key, None)
                if hit is not None:
                    return hit
        try:
            resp, *_ = self.agent.predict_mm(_VLM_NAMING_PROMPT, [som_image])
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
        if cache_key is not None:
            cache.naming.put(cache_key, (out, meta))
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
    def _ground_with_vlm(self, image, image_np, w, h) -> List["VisualElement"]:
        """One predict_mm returns ALL interactive elements with name/type/category
        + bbox (normalized [0,1000] -> px). No YOLO/OCR. Sets last_som_image (boxes
        drawn on the frame), last_window_xywh and last_is_modal. Returns the
        VisualElement list (empty list = grounding yielded nothing -> caller falls
        back to YOLO+OCR)."""
        from .visual_filter import window_ratio_to_px
        self.last_window_xywh = None
        self.last_is_modal = False
        if self.agent is None:
            self.last_som_image = image_np
            return []
        try:
            resp, *_ = self.agent.predict_mm(_VLM_GROUNDING_PROMPT, [image_np])
        except Exception as e:
            logger.warning("VLM grounding call failed: %s", e)
            self.last_som_image = image_np
            return []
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
            ))
        self.last_som_image = (_draw_som(image, [e.bbox_xywh for e in elements])
                               if elements else image_np)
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
            ))
        return elements

    # ── public API ───────────────────────────────────────────────────────
    def detect_and_name(self, screenshot_bytes: bytes,
                        apply_filter: bool = True) -> List[VisualElement]:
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

        # SPEED state-reuse: if this exact frame CONFIDENTLY matches a state we
        # already perceived+named (tight pHash + SSIM, via the engine-wired hook),
        # reuse that state's element list verbatim — run NO YOLO and NO VLM naming.
        # This is the backtrack re-observe / re-register repeat offender: returning
        # to a parent page we have already named should not pay a full re-perception
        # (~one naming VLM call + YOLO). Only the filtered/enqueueable set is reused
        # (apply_filter — the engine default); annotation mode (apply_filter=False,
        # which needs the FULL raw element set + a fresh SoM image) always
        # re-perceives. Copies are returned so the caller can freely mutate
        # .visited/.center without corrupting the registry's stored elements.
        if apply_filter and self.reuse_named_elements_fn is not None:
            try:
                reused = self.reuse_named_elements_fn(screenshot_bytes)
            except Exception as e:
                logger.debug("state-reuse hook failed (%s); re-perceiving", e)
                reused = None
            if reused:
                import copy as _copy
                logger.info("perception: frame matches a known state — reusing %d "
                            "named elements (no YOLO/VLM re-perception)", len(reused))
                # The reused set is already the post-filter enqueueable set; node-
                # local functions are carried on the state record, so clear the
                # transient here (this frame did not re-derive them) to avoid
                # leaking the previous frame's list.
                self.last_node_local_functions = []
                return [_copy.deepcopy(e) for e in reused]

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
            elements = self._ground_with_vlm(image, image_np, w, h) or None
            if elements is None:
                logger.info("VLM grounding produced 0 elements; falling back to "
                            "YOLO+OCR perception")
        if elements is None:
            elements = self._yolo_detect_name(image, image_np, w, h)
        if elements is None:
            return []  # nothing detected by either source

        # normalise category to the resolved four-category value on every elem
        for el in elements:
            el.category = effective_category(el.category, el.name)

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
        form_idx = form_field_indices(
            [el.el_type for el in elements], [el.name for el in elements])

        kept: List[VisualElement] = []
        node_local: List[Dict[str, Any]] = []
        n_win = n_danger = n_shallow = n_lowprio = n_kbd = n_form = n_sysui = 0
        for idx, el in enumerate(elements):
            if in_system_ui_band(el.center, (w, h)):
                # top status bar (clock/battery/signal/Wi-Fi/DND) or bottom nav
                # bar — system UI, never an app function. Drop it (do not enqueue,
                # do not record): clicking it yields a self-loop and its dynamic
                # clock text would pollute state identity.
                n_sysui += 1
                continue
            if not center_in_window(el.center, self.last_window_xywh, (w, h)):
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
