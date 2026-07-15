"""Offline startup contract for direct VLM grounding.

The direct grounding path must not load OmniParser because it neither consumes
YOLO detections nor falls back to them.  The legacy path keeps the old loader.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest

from gui_rewalk import run_visual_traversal


def _args(*, vlm_grounding: bool) -> SimpleNamespace:
    return SimpleNamespace(
        vlm_grounding=vlm_grounding,
        ocr_model_path="unused-omniparser.pt",
        caption_weights="",
    )


def test_vlm_grounding_skips_omniparser_but_legacy_loads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    sentinel = object()
    fake_utils = types.ModuleType("gui_rewalk.env.utils")

    def get_yolo_model(path: str):
        calls.append(path)
        return sentinel

    fake_utils.get_yolo_model = get_yolo_model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gui_rewalk.env.utils", fake_utils)

    yolo, caption = run_visual_traversal._build_perception(
        _args(vlm_grounding=True)
    )
    assert yolo is None
    assert caption is None
    assert calls == []

    yolo, caption = run_visual_traversal._build_perception(
        _args(vlm_grounding=False)
    )
    assert yolo is sentinel
    assert caption is None
    assert calls == ["unused-omniparser.pt"]


def test_vlm_grounding_help_describes_fail_closed_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["run_visual_traversal.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        run_visual_traversal.parse_args()
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "does not load or fall back to OmniParser" in help_text
    assert "empty grounding fails closed" in help_text
    assert "Legacy mode still uses YOLO+OCR" in help_text
