"""Server-side draft storage, cryptographic record hashing, and approval enforcement."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from src.config import FORBIDDEN_OPERATOR_NAMES
from src.errors import (
    ApprovalHashMismatchError,
    ApprovalRequiredError,
    DraftNotFoundError,
    InvalidOperatorError,
)
from src.models import (
    CRMLeadSubmission,
    DraftRecord,
    LLMAssessmentOutput,
    PolicyCitation,
    ProposedCRMRecord,
    ProposedCRMRecordUpdate,
    TokenUsage,
)


def compute_record_hash(record: ProposedCRMRecord) -> str:
    """Compute a deterministic SHA-256 hash of the canonical proposed CRM record JSON."""
    canonical = json.dumps(
        record.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _redact_text(value: str | None, secrets: Sequence[str]) -> str | None:
    if value is None:
        return None
    redacted = value
    for secret in secrets:
        if secret and len(secret) >= 6 and secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _redact_list(values: Sequence[str], secrets: Sequence[str]) -> list[str]:
    result: list[str] = []
    for item in values:
        cleaned = _redact_text(item, secrets)
        if cleaned is not None:
            result.append(cleaned)
    return result


def build_proposed_record(
    output: LLMAssessmentOutput,
    approved_doc_ids: frozenset[str],
    *,
    secrets: Sequence[str] = (),
) -> tuple[ProposedCRMRecord, list[PolicyCitation], list[str]]:
    """Convert raw LLM output into a sanitized, server-enforced ProposedCRMRecord.

    Enforces:
    - lead_status is always 'unverified' (never model-controlled).
    - source_ids and policy_citations may only reference approved current doc IDs.
    - Any configured secret values are redacted as defense-in-depth.
    """
    sanitized_citations: list[PolicyCitation] = []
    allowed_cited_ids: list[str] = []

    for citation in output.policy_citations:
        valid_ids = [doc_id for doc_id in citation.doc_ids if doc_id in approved_doc_ids]
        if valid_ids:
            statement = _redact_text(citation.statement, secrets) or ""
            if statement:
                sanitized_citations.append(PolicyCitation(statement=statement, doc_ids=valid_ids))
                for doc_id in valid_ids:
                    if doc_id not in allowed_cited_ids:
                        allowed_cited_ids.append(doc_id)

    for doc_id in output.source_ids:
        if doc_id in approved_doc_ids and doc_id not in allowed_cited_ids:
            allowed_cited_ids.append(doc_id)

    extraction = output.extraction
    proposed = ProposedCRMRecord(
        address=_redact_text(extraction.address, secrets),
        city=_redact_text(extraction.city, secrets),
        state=_redact_text(extraction.state, secrets),
        unit_count=extraction.unit_count,
        seller_relationship=_redact_text(extraction.seller_relationship, secrets),
        stated_timeline=_redact_text(extraction.timeline, secrets),
        contact_details=_redact_text(extraction.contact_details, secrets),
        summary=_redact_text(output.summary, secrets) or "Seller inquiry pending review.",
        missing_information=_redact_list(output.missing_information, secrets),
        review_reasons=_redact_list(output.review_reasons, secrets),
        source_ids=allowed_cited_ids,
        provisional_assessment=output.provisional_assessment,
        lead_status="unverified",
    )
    follow_ups = _redact_list(output.follow_up_questions, secrets)
    return proposed, sanitized_citations, follow_ups


class DraftStore:
    """SQLite-backed server-side draft store enforcing explicit human approval."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    draft_json TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def create_draft(
        self,
        *,
        inquiry_text: str,
        retrieved_doc_ids: list[str],
        policy_citations: list[PolicyCitation],
        follow_up_questions: list[str],
        proposed_record: ProposedCRMRecord,
        token_usage: TokenUsage,
    ) -> DraftRecord:
        now = datetime.now(timezone.utc).isoformat()
        draft = DraftRecord(
            draft_id=f"DRAFT-{uuid.uuid4().hex[:12].upper()}",
            inquiry_text=inquiry_text,
            retrieved_doc_ids=list(retrieved_doc_ids),
            policy_citations=list(policy_citations),
            follow_up_questions=list(follow_up_questions),
            proposed_record=proposed_record,
            record_hash=compute_record_hash(proposed_record),
            approved=False,
            approved_hash=None,
            approved_by=None,
            approved_at=None,
            lead_id=None,
            last_crm_error=None,
            token_usage=token_usage,
            created_at=now,
            updated_at=now,
        )
        self._save(draft)
        return draft

    def get_draft(self, draft_id: str) -> DraftRecord:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT draft_json FROM drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        if row is None:
            raise DraftNotFoundError(f"Draft '{draft_id}' was not found.")
        return DraftRecord.model_validate_json(row["draft_json"])

    def list_drafts(self) -> list[DraftRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT draft_json FROM drafts ORDER BY created_at DESC"
            ).fetchall()
        return [DraftRecord.model_validate_json(row["draft_json"]) for row in rows]

    def update_draft(self, draft_id: str, patch: ProposedCRMRecordUpdate) -> DraftRecord:
        """Edit proposed record fields; any material change invalidates prior approval."""
        draft = self.get_draft(draft_id)
        changes = patch.model_dump(exclude_unset=True)
        merged = draft.proposed_record.model_dump()
        merged.update(changes)
        merged["lead_status"] = "unverified"

        updated_record = ProposedCRMRecord.model_validate(merged)
        new_hash = compute_record_hash(updated_record)
        now = datetime.now(timezone.utc).isoformat()

        if new_hash != draft.record_hash:
            draft = draft.model_copy(
                update={
                    "proposed_record": updated_record,
                    "record_hash": new_hash,
                    "approved": False,
                    "approved_hash": None,
                    "approved_by": None,
                    "approved_at": None,
                    "last_crm_error": None,
                    "updated_at": now,
                }
            )
            self._save(draft)

        return draft

    def approve_draft(
        self,
        draft_id: str,
        *,
        operator_id: str,
        record_hash: str,
    ) -> DraftRecord:
        """Record explicit human operator approval bound to the exact record_hash."""
        cleaned_operator = operator_id.strip()
        if not cleaned_operator or cleaned_operator.lower() in FORBIDDEN_OPERATOR_NAMES:
            raise InvalidOperatorError(
                "Approval requires a human operator identifier; the model cannot approve."
            )

        draft = self.get_draft(draft_id)
        live_hash = compute_record_hash(draft.proposed_record)
        if not hmac.compare_digest(record_hash, live_hash):
            raise ApprovalHashMismatchError(
                "The proposed record changed before approval. Refresh and review the latest record before approving.",
                details={"expected_hash": live_hash, "received_hash": record_hash},
            )

        now = datetime.now(timezone.utc).isoformat()
        draft = draft.model_copy(
            update={
                "record_hash": live_hash,
                "approved": True,
                "approved_hash": live_hash,
                "approved_by": cleaned_operator,
                "approved_at": now,
                "last_crm_error": None,
                "updated_at": now,
            }
        )
        self._save(draft)
        return draft

    def require_approved_submission(
        self,
        draft_id: str,
        *,
        expected_hash: str | None = None,
    ) -> CRMLeadSubmission:
        """Verify server-side approval for the exact current record before any CRM write."""
        draft = self.get_draft(draft_id)
        live_hash = compute_record_hash(draft.proposed_record)

        is_valid_approval = (
            draft.approved
            and draft.approved_hash is not None
            and draft.approved_by is not None
            and draft.approved_at is not None
            and hmac.compare_digest(draft.approved_hash, live_hash)
            and hmac.compare_digest(draft.record_hash, live_hash)
        )
        if not is_valid_approval:
            raise ApprovalRequiredError(
                "Explicit human approval of the exact current record is required before writing to the CRM."
            )

        if expected_hash is not None and not hmac.compare_digest(expected_hash, live_hash):
            raise ApprovalHashMismatchError(
                "Submitted record hash does not match the current approved record.",
                details={"expected_hash": live_hash, "received_hash": expected_hash},
            )

        payload = draft.proposed_record.model_dump()
        payload["lead_status"] = "unverified"
        return CRMLeadSubmission(
            **payload,
            approved_by=draft.approved_by,
            approved_at=draft.approved_at,
            record_hash=live_hash,
        )

    def record_crm_success(self, draft_id: str, lead_id: str) -> DraftRecord:
        draft = self.get_draft(draft_id)
        now = datetime.now(timezone.utc).isoformat()
        draft = draft.model_copy(
            update={
                "lead_id": lead_id,
                "last_crm_error": None,
                "updated_at": now,
            }
        )
        self._save(draft)
        return draft

    def record_crm_error(self, draft_id: str, message: str) -> DraftRecord:
        draft = self.get_draft(draft_id)
        now = datetime.now(timezone.utc).isoformat()
        draft = draft.model_copy(
            update={
                "last_crm_error": message,
                "updated_at": now,
            }
        )
        self._save(draft)
        return draft

    def _save(self, draft: DraftRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO drafts (draft_id, created_at, updated_at, draft_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(draft_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    draft_json = excluded.draft_json
                """,
                (
                    draft.draft_id,
                    draft.created_at,
                    draft.updated_at,
                    draft.model_dump_json(),
                ),
            )
            conn.commit()
