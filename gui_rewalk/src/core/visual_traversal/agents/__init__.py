"""Canonical public exports for visual-traversal agent roles."""

from .diagnostics import ReviewDebugSink, classify_edge_consistency, classify_scroll_waste
from .effects import StatefulRiskGuard
from .focus import AppFocusGuard
from .identity import BlockIdentityJudge, PageIdentityJudge
from .interruption import InterruptionDismisser
from .memory import ExplorationMemory
from .review import AnnotationReviewer

__all__ = [
    "AnnotationReviewer",
    "AppFocusGuard",
    "ExplorationMemory",
    "InterruptionDismisser",
    "PageIdentityJudge",
    "BlockIdentityJudge",
    "ReviewDebugSink",
    "StatefulRiskGuard",
    "classify_edge_consistency",
    "classify_scroll_waste",
]
