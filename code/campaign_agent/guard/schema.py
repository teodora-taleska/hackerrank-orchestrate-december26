"""Output contract (dataset/output_json.md) as pydantic models.

Extra keys are allowed (the worked samples add e.g. spend_usd and qualifying_outcomes), but every
documented key must have the documented type.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

STATUSES = ("confirmed", "pending", "unavailable", "partial_window", "projected")
Status = Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow")


class ScopeRef(_Model):
    scope_id: str


class Allocation(_Model):
    ad_variant_id: str
    scope: ScopeRef
    allocation_usd: float = Field(ge=0)


class PrimaryMetric(_Model):
    name: str
    value: Optional[float]
    unit: str
    status: Status


class SecondaryMetric(_Model):
    name: str
    value: Optional[float]
    unit: str
    status: Status
    operator: str
    limit: float
    meets_limit: Optional[bool]


class DecisionMetric(_Model):
    ad_variant_id: str
    scope: ScopeRef
    primary: PrimaryMetric
    secondary: SecondaryMetric


class CreativeRecommendation(_Model):
    ad_variant_id: Optional[str]
    element: str
    proposed_change: str
    reference: Optional[str] = None
    reason: Optional[str] = None
    source_id: Optional[str] = None


class Comparison(_Model):
    status: Literal["analyzed", "proposed"]
    comparison_id: Optional[str]
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: Optional[str] = None
    decision_rule: Optional[str] = None
    estimated_cost_usd: Optional[float] = None
    available_for_test_usd: Optional[float] = None
    fits_budget: Optional[bool] = None
    fits_deadline: Optional[bool] = None


class EvidenceRef(_Model):
    source_id: str
    detail: str


class OutputRow(_Model):
    case_id: str
    allocations: list[Allocation]
    unallocated_budget_usd: float
    decision_metrics: list[DecisionMetric]
    creative_recommendations: list[CreativeRecommendation]
    comparisons: list[Comparison]
    evidence_refs: list[EvidenceRef]
    rationale: str

    @field_validator("rationale")
    @classmethod
    def _rationale_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("rationale is empty")
        return v

    @classmethod
    def from_csv_cells(cls, cells: dict) -> "OutputRow":
        """Build from a parsed CSV row whose *_json cells are already decoded lists."""
        return cls(
            case_id=cells["case_id"],
            allocations=cells["allocations_json"],
            unallocated_budget_usd=float(cells["unallocated_budget_usd"]),
            decision_metrics=cells["decision_metrics_json"],
            creative_recommendations=cells["creative_recommendations_json"],
            comparisons=cells["comparisons_json"],
            evidence_refs=cells["evidence_refs_json"],
            rationale=cells["rationale"],
        )
