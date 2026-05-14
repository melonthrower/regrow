"""
Frontier Predictor: use LLM common-sense to predict undiscovered features
beyond the explored graph boundaries.

Given open frontier items (input fields never typed, scroll areas never
scrolled, deep-feature buttons never clicked), the LLM predicts what
pages/features likely exist behind them and how to reach them.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .feature_inventory import AppFeatures, FeatureInventory, FrontierItem

logger = logging.getLogger("desktopenv.scenario.frontier_predictor")

# ── Prompt templates ────────────────────────────────────────────────────

SYS_FRONTIER_PREDICTOR = """\
You are an application functionality analyst. Below is the explored page map
and open frontier items for the application "{app_name}".

## Explored pages summary
{explored_summary}

## Open frontier items
{frontier_items}

For each frontier item, predict what features likely exist behind it
(up to {max_depth} layers deep). Consider:
1. What page or feature would appear after interacting with this element?
2. What specific action is needed to reach it (e.g. type "bluetooth" in the
   search box and press Enter)?
3. What deeper features might exist one more level in?
4. Your confidence: high / medium / low.

Output a JSON array (no markdown fences):
[
  {{
    "frontier_id": "<state_id>/<element_name>",
    "predicted_features": [
      {{
        "feature": "short description of predicted page/feature",
        "how_to_reach": "concrete action sequence",
        "confidence": "high",
        "deeper_features": [
          {{
            "feature": "deeper feature description",
            "how_to_reach": "action to reach from parent",
            "confidence": "medium"
          }}
        ]
      }}
    ]
  }}
]
"""


# ── Data structures ─────────────────────────────────────────────────────

@dataclass
class PredictedFeature:
    """A single predicted feature behind a frontier."""
    feature: str
    how_to_reach: str
    confidence: str  # "high" | "medium" | "low"
    deeper_features: List["PredictedFeature"] = field(default_factory=list)


@dataclass
class FrontierPrediction:
    """Predictions for one frontier item."""
    frontier_id: str
    frontier_item: FrontierItem
    predicted_features: List[PredictedFeature] = field(default_factory=list)


# ── Main class ──────────────────────────────────────────────────────────

CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}


class FrontierPredictor:
    """Predicts features beyond open frontiers using LLM."""

    def __init__(self, agent, max_depth: int = 2, batch_size: int = 10):
        """
        Args:
            agent: GUIGenAgent instance (must have predict_mm / parse_json).
            max_depth: Maximum prediction depth (layers).
            batch_size: Max frontier items per LLM call.
        """
        self.agent = agent
        self.max_depth = max_depth
        self.batch_size = batch_size
        self._predictions: Dict[str, FrontierPrediction] = {}

    def predict_all(
        self, inventory: FeatureInventory,
    ) -> List[FrontierPrediction]:
        """Run frontier prediction for all apps in the inventory."""
        all_preds: List[FrontierPrediction] = []
        for app_name, app_features in inventory.apps.items():
            preds = self._predict_app(app_name, app_features, inventory)
            all_preds.extend(preds)
        # Sort by confidence (high first)
        all_preds.sort(key=lambda p: min(
            (CONFIDENCE_ORDER.get(f.confidence, 2)
             for f in p.predicted_features),
            default=2,
        ))
        return all_preds

    def _predict_app(
        self,
        app_name: str,
        app_features: AppFeatures,
        inventory: FeatureInventory,
    ) -> List[FrontierPrediction]:
        """Predict features for one app's frontier items."""
        frontier_items = app_features.all_frontier_items
        if not frontier_items:
            logger.info("App %s: no frontier items, skipping prediction.",
                        app_name)
            return []

        explored_summary = inventory.get_prompt_summary(max_tokens=3000)
        predictions: List[FrontierPrediction] = []

        # Process in batches
        for i in range(0, len(frontier_items), self.batch_size):
            batch = frontier_items[i:i + self.batch_size]
            batch_preds = self._predict_batch(
                app_name, explored_summary, batch)
            predictions.extend(batch_preds)

        logger.info("App %s: %d frontier items -> %d predictions",
                     app_name, len(frontier_items), len(predictions))
        return predictions

    def _predict_batch(
        self,
        app_name: str,
        explored_summary: str,
        batch: List[FrontierItem],
    ) -> List[FrontierPrediction]:
        """Call LLM once for a batch of frontier items."""
        # Format frontier items for prompt
        fi_lines = []
        for fi in batch:
            fi_lines.append(
                f"- [{fi.frontier_type}] Page: {fi.page_name}, "
                f"Element: {fi.element_name} ({fi.element_tag}), "
                f"State: {fi.state_id[:8]}"
            )
            if fi.context:
                fi_lines.append(f"  Context: {fi.context}")

        prompt = SYS_FRONTIER_PREDICTOR.format(
            app_name=app_name,
            explored_summary=explored_summary,
            frontier_items="\n".join(fi_lines),
            max_depth=self.max_depth,
        )

        # Call LLM (text-only, no images)
        response, *_ = self.agent.predict_mm(prompt, [])
        if not response or response.startswith("Error"):
            logger.warning("LLM call failed for batch: %s", response)
            return []

        # Parse JSON array from response
        parsed = self._parse_json_array(response)
        if not parsed:
            logger.warning("Failed to parse predictions from LLM response.")
            return []

        # Convert to FrontierPrediction objects
        predictions: List[FrontierPrediction] = []
        fi_map = {f"{fi.state_id}/{fi.element_name}": fi for fi in batch}

        for item in parsed:
            fid = item.get("frontier_id", "")
            fi = fi_map.get(fid)
            if fi is None:
                # Try partial match
                fi = self._fuzzy_match_frontier(fid, fi_map)
            if fi is None:
                continue

            pred = FrontierPrediction(
                frontier_id=fid,
                frontier_item=fi,
                predicted_features=[
                    self._parse_feature(f)
                    for f in item.get("predicted_features", [])
                ],
            )
            if pred.predicted_features:
                predictions.append(pred)
                self._predictions[fid] = pred

        return predictions

    @staticmethod
    def _fuzzy_match_frontier(
        fid: str, fi_map: Dict[str, FrontierItem],
    ) -> Optional[FrontierItem]:
        """Try to match a frontier_id that LLM may have altered."""
        fid_lower = fid.lower()
        for key, fi in fi_map.items():
            if key[:16].lower() in fid_lower or fi.element_name.lower() in fid_lower:
                return fi
        return None

    def _parse_feature(self, data: Dict) -> PredictedFeature:
        """Recursively parse a predicted feature dict."""
        deeper = []
        for d in data.get("deeper_features", []):
            deeper.append(self._parse_feature(d))
        return PredictedFeature(
            feature=data.get("feature", ""),
            how_to_reach=data.get("how_to_reach", ""),
            confidence=data.get("confidence", "low"),
            deeper_features=deeper,
        )

    @staticmethod
    def _parse_json_array(response: str) -> Optional[List[Dict]]:
        """Extract a JSON array from LLM output."""
        # Try direct parse
        try:
            result = json.loads(response.strip())
            if isinstance(result, list):
                return result
        except json.JSONDecodeError:
            pass

        # Try extracting from markdown code block
        match = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", response, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1))
            except json.JSONDecodeError:
                pass

        # Try finding bare array
        match = re.search(r"\[[\s\S]*\]", response)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass

        return None

    # ── Querying ────────────────────────────────────────────────────────

    @property
    def predictions(self) -> Dict[str, FrontierPrediction]:
        return self._predictions

    def get_exploration_plan(self) -> List[Dict[str, Any]]:
        """Convert predictions to an ordered exploration plan.

        Returns a list of exploration steps sorted by confidence,
        with high-confidence frontiers first, then deeper features.
        """
        plan: List[Dict[str, Any]] = []

        for fid, pred in self._predictions.items():
            fi = pred.frontier_item
            for feat in pred.predicted_features:
                plan.append({
                    "frontier_id": fid,
                    "state_id": fi.state_id,
                    "page_name": fi.page_name,
                    "element_name": fi.element_name,
                    "frontier_type": fi.frontier_type,
                    "predicted_feature": feat.feature,
                    "how_to_reach": feat.how_to_reach,
                    "confidence": feat.confidence,
                    "depth": 1,
                })
                # Add deeper features at depth 2
                for deeper in feat.deeper_features:
                    plan.append({
                        "frontier_id": fid,
                        "state_id": fi.state_id,
                        "page_name": fi.page_name,
                        "element_name": fi.element_name,
                        "frontier_type": fi.frontier_type,
                        "predicted_feature": deeper.feature,
                        "how_to_reach": f"{feat.how_to_reach} -> {deeper.how_to_reach}",
                        "confidence": deeper.confidence,
                        "depth": 2,
                    })

        # Sort: depth 1 before 2, then by confidence
        plan.sort(key=lambda x: (
            x["depth"],
            CONFIDENCE_ORDER.get(x["confidence"], 2),
        ))
        return plan

    def get_prompt_summary(self) -> str:
        """Format predictions as text for downstream LLM consumers."""
        lines = []
        for fid, pred in self._predictions.items():
            fi = pred.frontier_item
            lines.append(f"Frontier: [{fi.frontier_type}] {fi.page_name} / "
                         f"{fi.element_name}")
            for feat in pred.predicted_features:
                lines.append(f"  -> {feat.feature} ({feat.confidence})")
                lines.append(f"     How: {feat.how_to_reach}")
                for deeper in feat.deeper_features:
                    lines.append(f"       -> {deeper.feature} ({deeper.confidence})")
                    lines.append(f"          How: {deeper.how_to_reach}")
        return "\n".join(lines)
