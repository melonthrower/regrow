"""Public prompt catalog for visual traversal."""

from .grounding import (
    ANNOTATION_REVIEW_PROMPT,
    ANNOTATION_REVIEW_WITH_REGIONS_PROMPT,
    BLOCK_SEGMENTATION_PROMPT,
    VLM_GROUNDING_PROMPT,
    VLM_NAMING_PROMPT,
)
from .navigation import (
    APP_FOCUS_PROMPT,
    INTERRUPTION_DISMISS_PROMPT,
    STATEFUL_RISK_PROMPT,
)
from .identity_candidates import (
    build_region_correspondence_prompt,
    build_page_name_disambiguation_prompt,
    build_pair_page_identity_prompt,
    build_region_partition_mapping_prompt,
)
from .block_inventory import build_active_region_filter_prompt
from .exploration import build_explorer_prompt
from .interface_scope import (
    CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH,
    REGION_PRESENTATION_DEFINITION_ZH,
)

__all__ = [
    "ANNOTATION_REVIEW_PROMPT",
    "ANNOTATION_REVIEW_WITH_REGIONS_PROMPT",
    "APP_FOCUS_PROMPT",
    "BLOCK_SEGMENTATION_PROMPT",
    "INTERRUPTION_DISMISS_PROMPT",
    "STATEFUL_RISK_PROMPT",
    "VLM_GROUNDING_PROMPT",
    "VLM_NAMING_PROMPT",
    "CURRENT_OPERABLE_INTERFACE_DEFINITION_ZH",
    "REGION_PRESENTATION_DEFINITION_ZH",
    "build_region_correspondence_prompt",
    "build_page_name_disambiguation_prompt",
    "build_pair_page_identity_prompt",
    "build_region_partition_mapping_prompt",
    "build_active_region_filter_prompt",
    "build_explorer_prompt",
]
