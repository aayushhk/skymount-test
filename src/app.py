"""Main FastAPI service exposing the JSON API and a bare HTML operator UI."""

from __future__ import annotations

import html
import json
from typing import Any

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from src.approval import DraftStore, build_proposed_record
from src.config import Settings, load_settings
from src.crm_client import CRMClient
from src.errors import AppError, CRMError
from src.llm_client import LLMClient, create_llm_client
from src.models import (
    ApproveDraftRequest,
    CRMWriteResponse,
    DraftRecord,
    InquiryRequest,
    ProposedCRMRecordUpdate,
    ProvisionalAssessment,
    SubmitDraftRequest,
)
from src.retrieval import DocumentRetriever


def _escape(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _render_home_page(drafts: list[DraftRecord], *, error: str | None = None) -> str:
    error_html = (
        f'<p role="alert"><strong>Error:</strong> {_escape(error)}</p>' if error else ""
    )
    rows = []
    for d in drafts[:20]:
        rows.append(
            "<tr>"
            f'<td><a href="/ui/drafts/{_escape(d.draft_id)}">{_escape(d.draft_id)}</a></td>'
            f"<td>{_escape(d.proposed_record.provisional_assessment.value)}</td>"
            f"<td>{'Approved' if d.approved else 'Pending approval'}</td>"
            f"<td>{_escape(d.lead_id or '-')}</td>"
            f"<td>{_escape(d.proposed_record.address or '-')}</td>"
            "</tr>"
        )
    table_body = "".join(rows) or '<tr><td colspan="5">No drafts yet.</td></tr>'
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Skymount Inquiry Intake</title></head>
<body>
  <h1>Skymount Seller Inquiry Intake</h1>
  {error_html}
  <form method="post" action="/ui/inquiries">
    <label for="inquiry_text"><strong>Seller Inquiry Text</strong></label><br>
    <textarea id="inquiry_text" name="inquiry_text" rows="6" cols="90" required></textarea><br><br>
    <button type="submit">Review Inquiry</button>
  </form>
  <hr>
  <h2>Recent Drafts</h2>
  <table border="1" cellpadding="6" cellspacing="0">
    <thead>
      <tr><th>Draft ID</th><th>Provisional Assessment</th><th>Approval</th><th>Lead ID</th><th>Address</th></tr>
    </thead>
    <tbody>{table_body}</tbody>
  </table>
</body>
</html>"""


def _render_draft_page(
    draft: DraftRecord,
    *,
    notice: str | None = None,
    error: str | None = None,
) -> str:
    notice_html = f"<p><strong>Notice:</strong> {_escape(notice)}</p>" if notice else ""
    error_text = error or draft.last_crm_error
    error_html = (
        f'<p role="alert"><strong>Error:</strong> {_escape(error_text)}</p>'
        if error_text
        else ""
    )

    citations_html = "".join(
        f"<li>{_escape(c.statement)} <code>[{_escape(', '.join(c.doc_ids))}]</code></li>"
        for c in draft.policy_citations
    ) or "<li>None</li>"

    follow_ups_html = "".join(
        f"<li>{_escape(q)}</li>" for q in draft.follow_up_questions
    ) or "<li>None</li>"

    record_json = json.dumps(draft.proposed_record.model_dump(mode="json"), indent=2)
    assessment_options = "".join(
        f'<option value="{_escape(item.value)}"'
        f'{" selected" if item == draft.proposed_record.provisional_assessment else ""}>'
        f"{_escape(item.value)}</option>"
        for item in ProvisionalAssessment
    )

    approval_status = (
        f"APPROVED by {_escape(draft.approved_by)} at {_escape(draft.approved_at)}"
        if draft.approved
        else "NOT APPROVED (server blocks CRM writes until explicitly approved)"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Draft {_escape(draft.draft_id)}</title></head>
<body>
  <p><a href="/">&larr; Back to Intake</a></p>
  <h1>Draft {_escape(draft.draft_id)}</h1>
  {notice_html}
  {error_html}

  <h2>Status</h2>
  <ul>
    <li><strong>Approval:</strong> {approval_status}</li>
    <li><strong>Record Hash (SHA-256):</strong> <code>{_escape(draft.record_hash)}</code></li>
    <li><strong>CRM Lead ID:</strong> <code>{_escape(draft.lead_id or 'Not saved')}</code></li>
    <li><strong>Retrieved Approved Docs:</strong> <code>{_escape(', '.join(draft.retrieved_doc_ids))}</code></li>
    <li><strong>Tokens Used:</strong> input={draft.token_usage.input_tokens}, output={draft.token_usage.output_tokens}, total={draft.token_usage.total_tokens}</li>
  </ul>

  <h2>Original Untrusted Inquiry</h2>
  <pre>{_escape(draft.inquiry_text)}</pre>

  <h2>Policy Citations</h2>
  <ul>{citations_html}</ul>

  <h2>Follow-up Questions</h2>
  <ul>{follow_ups_html}</ul>

  <h2>Exact Proposed CRM Record</h2>
  <pre>{_escape(record_json)}</pre>

  <h2>1. Edit Proposed Record (editing resets approval)</h2>
  <form method="post" action="/ui/drafts/{_escape(draft.draft_id)}/edit">
    <p>Address: <input name="address" size="45" value="{_escape(draft.proposed_record.address or '')}"></p>
    <p>City: <input name="city" size="25" value="{_escape(draft.proposed_record.city or '')}">
       State: <input name="state" size="8" value="{_escape(draft.proposed_record.state or '')}">
       Unit Count: <input name="unit_count" size="6" value="{_escape(draft.proposed_record.unit_count if draft.proposed_record.unit_count is not None else '')}"></p>
    <p>Seller Relationship: <input name="seller_relationship" size="40" value="{_escape(draft.proposed_record.seller_relationship or '')}"></p>
    <p>Stated Timeline: <input name="stated_timeline" size="35" value="{_escape(draft.proposed_record.stated_timeline or '')}"></p>
    <p>Contact Details: <input name="contact_details" size="40" value="{_escape(draft.proposed_record.contact_details or '')}"></p>
    <p>Provisional Assessment: <select name="provisional_assessment">{assessment_options}</select></p>
    <p>Summary:<br><textarea name="summary" rows="3" cols="85">{_escape(draft.proposed_record.summary)}</textarea></p>
    <button type="submit">Update Draft</button>
  </form>

  <h2>2. Explicit Operator Approval</h2>
  <form method="post" action="/ui/drafts/{_escape(draft.draft_id)}/approve">
    <input type="hidden" name="record_hash" value="{_escape(draft.record_hash)}">
    Operator Name: <input name="operator_id" value="{_escape(draft.approved_by or 'operator-1')}" required>
    <button type="submit">Approve Exact Record</button>
  </form>

  <h2>3. Save Approved Record to Mock CRM</h2>
  <form method="post" action="/ui/drafts/{_escape(draft.draft_id)}/submit">
    <input type="hidden" name="record_hash" value="{_escape(draft.record_hash)}">
    <button type="submit">{'Retry Save to CRM' if draft.last_crm_error else 'Save to CRM'}</button>
  </form>
</body>
</html>"""


def create_app(
    settings: Settings | None = None,
    *,
    llm_client: LLMClient | None = None,
    crm_client: CRMClient | None = None,
) -> FastAPI:
    """Create the main Skymount intake FastAPI application."""
    cfg = settings or load_settings()
    cfg.validate()

    retriever = DocumentRetriever(cfg.docs_dir)
    draft_store = DraftStore(cfg.app_db_path)
    model_client = llm_client or create_llm_client(cfg)
    crm = crm_client or CRMClient(
        base_url=cfg.crm_base_url,
        timeout_seconds=cfg.crm_timeout_seconds,
    )
    secrets = tuple(s for s in (cfg.anthropic_api_key,) if s)

    app = FastAPI(title="Skymount Seller Inquiry Service", version="1.0.0")
    app.state.settings = cfg
    app.state.retriever = retriever
    app.state.draft_store = draft_store
    app.state.llm_client = model_client
    app.state.crm_client = crm

    def process_inquiry(inquiry_text: str) -> DraftRecord:
        retrieved_docs = retriever.retrieve(inquiry_text)
        llm_output, usage = model_client.analyze_inquiry(inquiry_text, retrieved_docs)
        proposed, citations, follow_ups = build_proposed_record(
            llm_output,
            retriever.approved_doc_ids,
            secrets=secrets,
        )
        return draft_store.create_draft(
            inquiry_text=inquiry_text,
            retrieved_doc_ids=[doc.id for doc in retrieved_docs],
            policy_citations=citations,
            follow_up_questions=follow_ups,
            proposed_record=proposed,
            token_usage=usage,
        )

    def submit_approved_draft(
        draft_id: str,
        *,
        expected_hash: str | None = None,
    ) -> tuple[DraftRecord, CRMWriteResponse]:
        submission = draft_store.require_approved_submission(
            draft_id,
            expected_hash=expected_hash,
        )
        try:
            crm_response = crm.submit_lead(submission)
        except CRMError as exc:
            draft_store.record_crm_error(draft_id, exc.message)
            raise
        updated_draft = draft_store.record_crm_success(draft_id, crm_response.lead_id)
        return updated_draft, crm_response

    @app.exception_handler(AppError)
    async def _handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    # ------------------------------------------------------------------
    # JSON API Endpoints
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "model_provider": cfg.model_provider,
            "model_name": cfg.model_name,
            "approved_doc_ids": sorted(retriever.approved_doc_ids),
            "crm_base_url": cfg.crm_base_url,
        }

    @app.post("/api/inquiries", response_model=DraftRecord, status_code=201)
    def api_create_inquiry(payload: InquiryRequest) -> DraftRecord:
        return process_inquiry(payload.inquiry_text)

    @app.get("/api/drafts", response_model=list[DraftRecord])
    def api_list_drafts() -> list[DraftRecord]:
        return draft_store.list_drafts()

    @app.get("/api/drafts/{draft_id}", response_model=DraftRecord)
    def api_get_draft(draft_id: str) -> DraftRecord:
        return draft_store.get_draft(draft_id)

    @app.patch("/api/drafts/{draft_id}", response_model=DraftRecord)
    def api_update_draft(draft_id: str, patch: ProposedCRMRecordUpdate) -> DraftRecord:
        return draft_store.update_draft(draft_id, patch)

    @app.post("/api/drafts/{draft_id}/approve", response_model=DraftRecord)
    def api_approve_draft(draft_id: str, payload: ApproveDraftRequest) -> DraftRecord:
        return draft_store.approve_draft(
            draft_id,
            operator_id=payload.operator_id,
            record_hash=payload.record_hash,
        )

    @app.post("/api/drafts/{draft_id}/submit")
    def api_submit_draft(
        draft_id: str,
        payload: SubmitDraftRequest | None = None,
    ) -> dict[str, Any]:
        expected_hash = payload.record_hash if payload else None
        updated_draft, crm_response = submit_approved_draft(
            draft_id,
            expected_hash=expected_hash,
        )
        return {
            "draft": updated_draft.model_dump(mode="json"),
            "crm_response": crm_response.model_dump(mode="json"),
        }

    # ------------------------------------------------------------------
    # Bare HTML Operator UI
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def ui_home() -> HTMLResponse:
        return HTMLResponse(_render_home_page(draft_store.list_drafts()))

    @app.post("/ui/inquiries", response_class=HTMLResponse)
    def ui_create_inquiry(inquiry_text: str = Form(...)):
        try:
            draft = process_inquiry(inquiry_text)
        except AppError as exc:
            return HTMLResponse(
                _render_home_page(draft_store.list_drafts(), error=exc.message),
                status_code=exc.status_code,
            )
        return RedirectResponse(url=f"/ui/drafts/{draft.draft_id}", status_code=303)

    @app.get("/ui/drafts/{draft_id}", response_class=HTMLResponse)
    def ui_view_draft(draft_id: str) -> HTMLResponse:
        draft = draft_store.get_draft(draft_id)
        return HTMLResponse(_render_draft_page(draft))

    @app.post("/ui/drafts/{draft_id}/edit", response_class=HTMLResponse)
    def ui_edit_draft(
        draft_id: str,
        address: str = Form(""),
        city: str = Form(""),
        state: str = Form(""),
        unit_count: str = Form(""),
        seller_relationship: str = Form(""),
        stated_timeline: str = Form(""),
        contact_details: str = Form(""),
        provisional_assessment: str = Form(...),
        summary: str = Form(...),
    ) -> HTMLResponse:
        parsed_units: int | None = None
        if unit_count.strip():
            try:
                parsed_units = int(unit_count.strip())
            except ValueError:
                draft = draft_store.get_draft(draft_id)
                return HTMLResponse(
                    _render_draft_page(draft, error="Unit count must be an integer."),
                    status_code=422,
                )

        patch = ProposedCRMRecordUpdate(
            address=address.strip() or None,
            city=city.strip() or None,
            state=state.strip() or None,
            unit_count=parsed_units,
            seller_relationship=seller_relationship.strip() or None,
            stated_timeline=stated_timeline.strip() or None,
            contact_details=contact_details.strip() or None,
            provisional_assessment=ProvisionalAssessment(provisional_assessment),
            summary=summary.strip(),
        )
        updated = draft_store.update_draft(draft_id, patch)
        notice = (
            "Draft updated. Because the record changed, explicit re-approval is required."
            if not updated.approved
            else "No changes detected."
        )
        return HTMLResponse(_render_draft_page(updated, notice=notice))

    @app.post("/ui/drafts/{draft_id}/approve", response_class=HTMLResponse)
    def ui_approve_draft(
        draft_id: str,
        operator_id: str = Form(...),
        record_hash: str = Form(...),
    ) -> HTMLResponse:
        try:
            approved = draft_store.approve_draft(
                draft_id,
                operator_id=operator_id,
                record_hash=record_hash,
            )
        except AppError as exc:
            draft = draft_store.get_draft(draft_id)
            return HTMLResponse(
                _render_draft_page(draft, error=exc.message),
                status_code=exc.status_code,
            )
        return HTMLResponse(
            _render_draft_page(
                approved,
                notice=f"Record approved by {approved.approved_by}. You may now save it to the CRM.",
            )
        )

    @app.post("/ui/drafts/{draft_id}/submit", response_class=HTMLResponse)
    def ui_submit_draft(
        draft_id: str,
        record_hash: str = Form(...),
    ) -> HTMLResponse:
        try:
            updated, crm_response = submit_approved_draft(
                draft_id,
                expected_hash=record_hash,
            )
        except AppError as exc:
            draft = draft_store.get_draft(draft_id)
            return HTMLResponse(
                _render_draft_page(draft, error=exc.message),
                status_code=exc.status_code,
            )
        verb = "Created new" if crm_response.created else "Matched existing"
        return HTMLResponse(
            _render_draft_page(
                updated,
                notice=f"{verb} CRM lead: {crm_response.lead_id}",
            )
        )

    return app


def main() -> None:
    cfg = load_settings()
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.app_host, port=cfg.app_port)


if __name__ == "__main__":
    main()
