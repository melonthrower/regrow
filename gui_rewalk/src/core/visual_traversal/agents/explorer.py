"""VLM choice of one already-observed Region function entry."""

from __future__ import annotations

import io
import logging
from typing import Any, Dict

from PIL import Image

from .common import _img_arr, _parse_json
from ..action_space import is_android, normalize_native_action
from ..prompts.exploration import build_explorer_prompt

logger = logging.getLogger(__name__)


def _region_crop(screenshot_bytes: bytes, bbox_1000) -> bytes:
    """Crop the latest full frame using the latest Region locator result."""
    if not isinstance(bbox_1000, (list, tuple)) or len(bbox_1000) != 4:
        return b""
    try:
        with Image.open(io.BytesIO(screenshot_bytes)) as source:
            image = source.convert("RGB")
        x0, y0, x1, y1 = [int(value) for value in bbox_1000]
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
            return b""
        box = (
            int(x0 * image.width / 1000),
            int(y0 * image.height / 1000),
            int(x1 * image.width / 1000),
            int(y1 * image.height / 1000),
        )
        crop = image.crop(box)
        output = io.BytesIO()
        crop.save(output, format="PNG")
        return output.getvalue()
    except (OSError, TypeError, ValueError):
        return b""


class ExplorerAgent:
    """Select one entry id; durable status and geometry stay framework-owned."""

    def __init__(self, agent, ledger=None, coverage_reviewer=None):
        self.agent = agent
        self.ledger = ledger
        self.last_reason = ""
        self.last_raw_responses = []

    def choose(self, screenshot_bytes: bytes, context: Dict[str, Any], *,
               platform: str) -> Dict[str, Any]:
        self.last_reason = ""
        self.last_raw_responses = []
        entries = [
            item for item in context.get("function_entries") or []
            if isinstance(item, dict)
            and str(item.get("entry_id") or "")
            and str(item.get("target") or "")
        ]
        if self.agent is None or not screenshot_bytes or not entries:
            self.last_reason = "explorer unavailable"
            return {}
        crop_bytes = _region_crop(
            screenshot_bytes, context.get("region_bbox_1000"))
        if not crop_bytes:
            self.last_reason = "current Region crop unavailable"
            return {}
        try:
            from ..visual_cache import predict_mm_role
            response, *_ = predict_mm_role(
                self.agent,
                "explorer",
                build_explorer_prompt(context, platform=platform),
                [_img_arr(screenshot_bytes), _img_arr(crop_bytes)],
                self.ledger,
                max_attempts=1,
                use_response_cache=True,
            )
        except Exception as exc:
            logger.warning("explorer decision failed: %s", exc)
            self.last_reason = f"explorer failed: {exc}"[:200]
            return {}
        self.last_raw_responses.append(str(response or ""))
        parsed = _parse_json(response)
        selected = str(
            (parsed or {}).get("selected_entry_id") or "").strip()
        allowed = {
            str(item.get("entry_id") or "") for item in entries}
        if selected not in allowed:
            self.last_reason = (
                "explorer returned an unknown selected_entry_id")
            return {}
        action_name = "click" if is_android(platform) else "CLICK"
        action, action_error = normalize_native_action(
            {"action_type": action_name}, platform=platform)
        if action_error or action is None:
            self.last_reason = str(action_error or "invalid click action")
            return {}
        return {
            "selected_entry_id": selected,
            "next_action": {
                "action": action,
                "choice_id": selected,
                "reason": "Explorer selected the Region function entry",
            },
        }


__all__ = ["ExplorerAgent"]
