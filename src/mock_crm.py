"""Standalone Mock CRM HTTP service with SQLite persistence and CRM_FAULT modes."""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from src.config import Settings, load_settings
from src.errors import AppError
from src.models import CRMLeadRecord, CRMLeadSubmission, CRMWriteResponse

STREET_SUFFIX_MAP: dict[str, str] = {
    "st": "street",
    "str": "street",
    "ave": "avenue",
    "av": "avenue",
    "rd": "road",
    "ln": "lane",
    "ct": "court",
    "blvd": "boulevard",
    "dr": "drive",
    "pl": "place",
    "cir": "circle",
    "ter": "terrace",
    "pkwy": "parkway",
}

STATE_NAME_MAP: dict[str, str] = {
    "ohio": "oh",
}

_PUNCTUATION_RE = re.compile(r"[.,#\-/]+")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_text(value: str | None) -> str:
    """Lowercase, trim, strip punctuation, and collapse internal whitespace."""
    if not value:
        return ""
    cleaned = _PUNCTUATION_RE.sub(" ", value.strip().lower())
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def normalize_street_address(address: str | None) -> str:
    """Normalize a street address by standardizing case, spacing, punctuation, and suffixes."""
    base = normalize_text(address)
    if not base:
        return ""
    tokens = [STREET_SUFFIX_MAP.get(token, token) for token in base.split(" ")]
    return " ".join(tokens)


def normalize_state(state: str | None) -> str:
    """Normalize state names/abbreviations to lowercase two-letter codes when known."""
    cleaned = normalize_text(state)
    return STATE_NAME_MAP.get(cleaned, cleaned)


def compute_dedup_key(submission: CRMLeadSubmission) -> str:
    """Compute a deterministic SHA-256 deduplication key for a lead submission.

    Address normalization rule:
    Trim, lowercase, remove punctuation, collapse internal whitespace, and expand
    common street suffixes (e.g., St -> street, Ave -> avenue); then hash
    (normalized_address, normalized_city, normalized_state) as the unique key.
    """
    norm_address = normalize_street_address(submission.address)
    norm_city = normalize_text(submission.city)
    norm_state = normalize_state(submission.state)

    if norm_address:
        canonical = f"addr|{norm_address}|{norm_city}|{norm_state}"
    else:
        norm_contact = normalize_text(submission.contact_details)
        norm_rel = normalize_text(submission.seller_relationship)
        canonical = f"contact|{norm_contact}|{norm_city}|{norm_state}|{norm_rel}"

    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CRMStore:
    """SQLite-backed storage for persisted CRM leads."""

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
                CREATE TABLE IF NOT EXISTS leads (
                    lead_id TEXT PRIMARY KEY,
                    dedup_key TEXT UNIQUE NOT NULL,
                    created_at TEXT NOT NULL,
                    record_json TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def save_or_get(self, submission: CRMLeadSubmission) -> tuple[CRMLeadRecord, bool]:
        """Persist a lead idempotently by deduplication key.

        Returns (record, created) where created is False if a matching lead already existed.
        """
        dedup_key = compute_dedup_key(submission)
        lead_id = f"LEAD-{dedup_key[:12].upper()}"
        now_iso = datetime.now(timezone.utc).isoformat()
        record_json = submission.model_dump_json()

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO leads (lead_id, dedup_key, created_at, record_json)
                VALUES (?, ?, ?, ?)
                """,
                (lead_id, dedup_key, now_iso, record_json),
            )
            created = cursor.rowcount == 1
            conn.commit()

            row = conn.execute(
                "SELECT lead_id, dedup_key, created_at, record_json FROM leads WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()

        if row is None:
            raise RuntimeError("Failed to retrieve persisted lead after insert.")

        return self._row_to_record(row), created

    def list_leads(self) -> list[CRMLeadRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT lead_id, dedup_key, created_at, record_json FROM leads ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def get_lead(self, lead_id: str) -> CRMLeadRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT lead_id, dedup_key, created_at, record_json FROM leads WHERE lead_id = ?",
                (lead_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def count_leads(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS total FROM leads").fetchone()
        return int(row["total"]) if row else 0

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> CRMLeadRecord:
        submission = CRMLeadSubmission.model_validate_json(row["record_json"])
        return CRMLeadRecord(
            lead_id=row["lead_id"],
            dedup_key=row["dedup_key"],
            created_at=row["created_at"],
            record=submission,
        )


def create_crm_app(settings: Settings | None = None) -> FastAPI:
    """Create a FastAPI instance for the standalone mock CRM service."""
    cfg = settings or load_settings()
    cfg.validate()
    store = CRMStore(cfg.crm_db_path)

    crm_app = FastAPI(title="Skymount Mock CRM", version="1.0.0")
    crm_app.state.settings = cfg
    crm_app.state.store = store

    @crm_app.exception_handler(AppError)
    async def _handle_app_error(_request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @crm_app.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "fault_mode": cfg.crm_fault,
            "lead_count": store.count_leads(),
            "db_path": str(cfg.crm_db_path),
        }

    @crm_app.post("/leads", response_model=CRMWriteResponse)
    async def create_lead(submission: CRMLeadSubmission) -> CRMWriteResponse:
        fault = cfg.crm_fault

        if fault == "error":
            raise HTTPException(
                status_code=500,
                detail="Mock CRM rejected the request (CRM_FAULT=error).",
            )

        if fault == "timeout_before_save":
            await asyncio.sleep(cfg.crm_fault_delay_seconds)
            raise HTTPException(
                status_code=504,
                detail="Mock CRM timed out before saving (CRM_FAULT=timeout_before_save).",
            )

        saved_record, created = store.save_or_get(submission)

        if fault == "timeout_after_save":
            await asyncio.sleep(cfg.crm_fault_delay_seconds)
            raise HTTPException(
                status_code=504,
                detail="Mock CRM saved the record but the response timed out (CRM_FAULT=timeout_after_save).",
            )

        return CRMWriteResponse(
            lead_id=saved_record.lead_id,
            created=created,
            record=saved_record,
        )

    @crm_app.get("/leads", response_model=list[CRMLeadRecord])
    async def list_leads() -> list[CRMLeadRecord]:
        return store.list_leads()

    @crm_app.get("/leads/{lead_id}", response_model=CRMLeadRecord)
    async def get_lead(lead_id: str) -> CRMLeadRecord:
        record = store.get_lead(lead_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Lead '{lead_id}' not found.")
        return record

    return crm_app


def main() -> None:
    cfg = load_settings()
    crm_app = create_crm_app(cfg)
    uvicorn.run(crm_app, host=cfg.crm_host, port=cfg.crm_port)


if __name__ == "__main__":
    main()
