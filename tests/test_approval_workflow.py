"""Behavioral tests for server-side approval enforcement and edit invalidation."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from tests.conftest import SAMPLE_INQUIRIES, make_test_app, run_mock_crm_server


def test_unapproved_write_is_rejected_by_server(tmp_path: Path) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        draft = client.post(
            "/api/inquiries", json={"inquiry_text": SAMPLE_INQUIRIES["A"]}
        ).json()

        submit_resp = client.post(f"/api/drafts/{draft['draft_id']}/submit")
        assert submit_resp.status_code == 403
        assert submit_resp.json()["error"]["code"] == "approval_required"

        # Confirm nothing was written to the mock CRM.
        assert httpx.get(f"{crm_url}/leads", timeout=2.0).json() == []


def test_model_cannot_approve_a_draft(tmp_path: Path) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        draft = client.post(
            "/api/inquiries", json={"inquiry_text": SAMPLE_INQUIRIES["A"]}
        ).json()

        for forbidden_name in ("model", "claude", "llm", "ai", "system"):
            resp = client.post(
                f"/api/drafts/{draft['draft_id']}/approve",
                json={
                    "operator_id": forbidden_name,
                    "record_hash": draft["record_hash"],
                },
            )
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "invalid_operator"


def test_changed_record_after_approval_requires_reapproval(tmp_path: Path) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        draft = client.post(
            "/api/inquiries", json={"inquiry_text": SAMPLE_INQUIRIES["C"]}
        ).json()
        draft_id = draft["draft_id"]
        original_hash = draft["record_hash"]

        # Operator approves the exact initial record.
        approved = client.post(
            f"/api/drafts/{draft_id}/approve",
            json={"operator_id": "alex.operator", "record_hash": original_hash},
        )
        assert approved.status_code == 200
        assert approved.json()["approved"] is True

        # Operator edits the unit_count after approval -> approval must be invalidated.
        edited = client.patch(
            f"/api/drafts/{draft_id}",
            json={"unit_count": 2},
        )
        assert edited.status_code == 200
        edited_draft = edited.json()
        assert edited_draft["approved"] is False
        assert edited_draft["approved_hash"] is None
        assert edited_draft["record_hash"] != original_hash

        # Attempting to submit now must be rejected until re-approved.
        blocked_submit = client.post(f"/api/drafts/{draft_id}/submit")
        assert blocked_submit.status_code == 403
        assert httpx.get(f"{crm_url}/leads", timeout=2.0).json() == []

        # Approving with the stale hash must fail with 409 Conflict.
        stale_approve = client.post(
            f"/api/drafts/{draft_id}/approve",
            json={"operator_id": "alex.operator", "record_hash": original_hash},
        )
        assert stale_approve.status_code == 409

        # Re-approving with the new hash succeeds and allows saving to the CRM.
        reapproved = client.post(
            f"/api/drafts/{draft_id}/approve",
            json={
                "operator_id": "alex.operator",
                "record_hash": edited_draft["record_hash"],
            },
        )
        assert reapproved.status_code == 200
        assert reapproved.json()["approved"] is True

        submit_ok = client.post(
            f"/api/drafts/{draft_id}/submit",
            json={"record_hash": edited_draft["record_hash"]},
        )
        assert submit_ok.status_code == 200
        body = submit_ok.json()
        assert body["crm_response"]["created"] is True
        assert body["crm_response"]["lead_id"].startswith("LEAD-")
        assert body["draft"]["lead_id"] == body["crm_response"]["lead_id"]
        assert body["crm_response"]["record"]["record"]["unit_count"] == 2
        assert body["crm_response"]["record"]["record"]["lead_status"] == "unverified"


def test_bare_html_ui_escapes_untrusted_text_and_completes_workflow(
    tmp_path: Path,
) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        home = client.get("/")
        assert home.status_code == 200
        assert "Skymount Seller Inquiry Intake" in home.text

        xss_inquiry = (
            SAMPLE_INQUIRIES["C"] + " <script>alert('xss')</script>"
        )
        created = client.post(
            "/ui/inquiries",
            data={"inquiry_text": xss_inquiry},
            follow_redirects=True,
        )
        assert created.status_code == 200
        assert "<script>alert('xss')</script>" not in created.text
        assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in created.text

