"""Pydantic domain models for inquiry processing, approval, and the mock CRM."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProvisionalAssessment(StrEnum):
    """Allowed provisional assessments defined in DOC 04."""

    POTENTIAL_FIT = "potential fit pending verification"
    OUTSIDE_CRITERIA = "outside criteria"
    NEEDS_CLARIFICATION = "needs clarification"


class PolicyDocument(BaseModel):
    """A single company policy document loaded from disk."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)
    effective_date: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


class InquiryExtraction(BaseModel):
    """Structured facts extracted from an untrusted seller inquiry."""

    model_config = ConfigDict(extra="forbid")

    address: str | None = None
    city: str | None = None
    state: str | None = None
    unit_count: int | None = Field(default=None, ge=1)
    seller_relationship: str | None = None
    timeline: str | None = None
    contact_details: str | None = None

    @field_validator(
        "address",
        "city",
        "state",
        "seller_relationship",
        "timeline",
        "contact_details",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


class PolicyCitation(BaseModel):
    """Links a specific policy statement to the approved document IDs supporting it."""

    model_config = ConfigDict(extra="forbid")

    statement: str = Field(..., min_length=1)
    doc_ids: list[str] = Field(default_factory=list)


class LLMAssessmentOutput(BaseModel):
    """Structured output returned by the language model."""

    model_config = ConfigDict(extra="forbid")

    extraction: InquiryExtraction
    summary: str = Field(..., min_length=1)
    provisional_assessment: ProvisionalAssessment
    missing_information: list[str] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)
    follow_up_questions: list[str] = Field(default_factory=list)
    policy_citations: list[PolicyCitation] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)


class TokenUsage(BaseModel):
    """Token counts reported by the model provider."""

    model_config = ConfigDict(extra="forbid")

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class ProposedCRMRecord(BaseModel):
    """Exact CRM record shown to the operator and hashed for approval enforcement."""

    model_config = ConfigDict(extra="forbid")

    address: str | None = None
    city: str | None = None
    state: str | None = None
    unit_count: int | None = Field(default=None, ge=1)
    seller_relationship: str | None = None
    stated_timeline: str | None = None
    contact_details: str | None = None
    summary: str = Field(..., min_length=1)
    missing_information: list[str] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    provisional_assessment: ProvisionalAssessment
    lead_status: Literal["unverified"] = "unverified"

    @field_validator(
        "address",
        "city",
        "state",
        "seller_relationship",
        "stated_timeline",
        "contact_details",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value


class ProposedCRMRecordUpdate(BaseModel):
    """Partial update an operator can apply to a draft before approval."""

    model_config = ConfigDict(extra="forbid")

    address: str | None = None
    city: str | None = None
    state: str | None = None
    unit_count: int | None = Field(default=None, ge=1)
    seller_relationship: str | None = None
    stated_timeline: str | None = None
    contact_details: str | None = None
    summary: str | None = None
    missing_information: list[str] | None = None
    review_reasons: list[str] | None = None
    provisional_assessment: ProvisionalAssessment | None = None


class CRMLeadSubmission(ProposedCRMRecord):
    """Approved lead payload sent from the main app to the mock CRM."""

    approved_by: str = Field(..., min_length=1)
    approved_at: str = Field(..., min_length=1)
    record_hash: str = Field(..., min_length=64, max_length=64)


class CRMLeadRecord(BaseModel):
    """Persisted lead record stored by the mock CRM."""

    model_config = ConfigDict(extra="forbid")

    lead_id: str
    dedup_key: str
    created_at: str
    record: CRMLeadSubmission


class CRMWriteResponse(BaseModel):
    """Response returned by the mock CRM after creating or matching a lead."""

    model_config = ConfigDict(extra="forbid")

    lead_id: str
    created: bool
    record: CRMLeadRecord


class InquiryRequest(BaseModel):
    """API request body to process a raw seller inquiry."""

    model_config = ConfigDict(extra="forbid")

    inquiry_text: str = Field(..., min_length=1)


class ApproveDraftRequest(BaseModel):
    """API request body for explicit operator approval of an exact draft hash."""

    model_config = ConfigDict(extra="forbid")

    operator_id: str = Field(..., min_length=1)
    record_hash: str = Field(..., min_length=64, max_length=64)


class SubmitDraftRequest(BaseModel):
    """Optional hash guard when submitting an approved draft to the CRM."""

    model_config = ConfigDict(extra="forbid")

    record_hash: str | None = Field(default=None, min_length=64, max_length=64)


class DraftRecord(BaseModel):
    """Server-side draft state returned to the operator."""

    model_config = ConfigDict(extra="forbid")

    draft_id: str
    inquiry_text: str
    retrieved_doc_ids: list[str]
    policy_citations: list[PolicyCitation]
    follow_up_questions: list[str]
    proposed_record: ProposedCRMRecord
    record_hash: str
    approved: bool = False
    approved_hash: str | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    lead_id: str | None = None
    last_crm_error: str | None = None
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str
    updated_at: str
