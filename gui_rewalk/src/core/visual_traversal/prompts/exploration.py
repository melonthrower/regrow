"""Prompt for choosing one already-observed Region function entry."""

from __future__ import annotations

import json


def build_explorer_prompt(context, *, platform: str = "") -> str:
    """Choose one entry id; framework order is already authoritative."""
    entries = [{
        "entry_id": str(item.get("entry_id") or ""),
        "target": str(item.get("target") or ""),
    } for item in context.get("function_entries") or []]
    region = {
        "region_id": str(context.get("region_id") or ""),
        "name": str(context.get("region_name") or ""),
        "description": str(context.get("region_description") or ""),
    }
    return f"""
你是一名 GUI 界面探索助手。

图 1 是当前完整截图，图 2 是目标 Region。

目标 Region：
{json.dumps(region, ensure_ascii=False)}

下面给出了目标 Region 中当前待探索的功能入口。入口已经按照截图中的视觉顺序排列。

{json.dumps(entries, ensure_ascii=False)}

如果某个入口明显用于解除当前限制，并会使更多功能可用，选择该入口。

否则选择列表中的第一个入口，不再判断功能重要性。

只能返回输入中已有的 entry_id。

只输出 JSON，不要输出解释：

{{
  "selected_entry_id": "e0"
}}
""".strip()


__all__ = ["build_explorer_prompt"]
