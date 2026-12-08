"""Behavioral tests for CRM deduplication, restart persistence, and CRM_FAULT recovery."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from tests.conftest import SAMPLE_INQUIRIES, make_test_app, run_mock_crm_server


def _create_and_approve(client: TestClient, inquiry_text: str) -> dict:
    draft = client.post("/api/inquiries", json={"inquiry_text": inquiry_text}).json()
    approved = client.post(
        f"/api/drafts/{draft['draft_id']}/approve",
        json={"operator_id": "ops.reviewer", "record_hash": draft["record_hash"]},
    )
    assert approved.status_code == 200
    return approved.json()


def test_duplicate_submission_with_changed_spacing_and_casing_returns_same_lead_id(
    tmp_path: Path,
) -> None:
    crm_db = tmp_path / "crm.db"
    inquiry_a_variant = (
        "TEST A | I own a three-bedroom single-family house at "
        "  123   EXAMPLE  st.,  cleveland,  ohio. "
        "It needs a roof and I would like to sell within two months. "
        "Contact: alex@example.com."
    )

    with run_mock_crm_server(crm_db) as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        draft_1 = _create_and_approve(client, SAMPLE_INQUIRIES["A"])
        resp_1 = client.post(f"/api/drafts/{draft_1['draft_id']}/submit")
        assert resp_1.status_code == 200
        lead_id_1 = resp_1.json()["crm_response"]["lead_id"]
        assert resp_1.json()["crm_response"]["created"] is True

        draft_2 = _create_and_approve(client, inquiry_a_variant)
        resp_2 = client.post(f"/api/drafts/{draft_2['draft_id']}/submit")
        assert resp_2.status_code == 200
        lead_id_2 = resp_2.json()["crm_response"]["lead_id"]
        assert resp_2.json()["crm_response"]["created"] is False
        assert lead_id_2 == lead_id_1

        leads = httpx.get(f"{crm_url}/leads", timeout=2.0).json()
        assert len(leads) == 1
        assert leads[0]["lead_id"] == lead_id_1


def test_crm_records_survive_service_restart(tmp_path: Path) -> None:
    crm_db = tmp_path / "crm_restart.db"

    # First CRM process saves Inquiry C.
    with run_mock_crm_server(crm_db) as crm_url_1:
        app_1 = make_test_app(tmp_path, crm_base_url=crm_url_1)
        client_1 = TestClient(app_1)
        draft = _create_and_approve(client_1, SAMPLE_INQUIRIES["C"])
        resp_1 = client_1.post(f"/api/drafts/{draft['draft_id']}/submit")
        assert resp_1.status_code == 200
        saved_lead_id = resp_1.json()["crm_response"]["lead_id"]

    # Second CRM process starts fresh against the same SQLite database.
    with run_mock_crm_server(crm_db) as crm_url_2:
        fetched = httpx.get(f"{crm_url_2}/leads/{saved_lead_id}", timeout=2.0)
        assert fetched.status_code == 200
        assert fetched.json()["lead_id"] == saved_lead_id

        # Re-submitting the same inquiry after restart returns the same lead_id with no duplicate.
        app_2 = make_test_app(tmp_path, crm_base_url=crm_url_2)
        client_2 = TestClient(app_2)
        draft_again = _create_and_approve(client_2, SAMPLE_INQUIRIES["C"])
        resp_2 = client_2.post(f"/api/drafts/{draft_again['draft_id']}/submit")
        assert resp_2.status_code == 200
        assert resp_2.json()["crm_response"]["lead_id"] == saved_lead_id
        assert resp_2.json()["crm_response"]["created"] is False

        all_leads = httpx.get(f"{crm_url_2}/leads", timeout=2.0).json()
        assert len(all_leads) == 1


def test_crm_fault_error_reports_failure_and_saves_nothing(tmp_path: Path) -> None:
    crm_db = tmp_path / "crm_error.db"

    with run_mock_crm_server(crm_db, crm_fault="error") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)
        draft = _create_and_approve(client, SAMPLE_INQUIRIES["B"])

        failed = client.post(f"/api/drafts/{draft['draft_id']}/submit")
        assert failed.status_code == 502
        assert failed.json()["error"]["code"] == "crm_server_error"
        assert failed.json()["error"]["details"]["retryable"] is True

        # Draft records the failure clearly for the operator.
        refreshed = client.get(f"/api/drafts/{draft['draft_id']}").json()
        assert refreshed["lead_id"] is None
        assert refreshed["last_crm_error"] is not None

        # Zero rows saved in CRM.
        assert httpx.get(f"{crm_url}/leads", timeout=2.0).json() == []


def test_crm_fault_timeout_before_save_recovers_cleanly_on_retry(tmp_path: Path) -> None:
    crm_db = tmp_path / "crm_timeout_before.db"

    with run_mock_crm_server(
        crm_db, crm_fault="timeout_before_save", fault_delay_seconds=0.45
    ) as crm_url_faulty:
        app_1 = make_test_app(
            tmp_path,
            crm_base_url=crm_url_faulty,
            crm_timeout_seconds=0.15,
        )
        client_1 = TestClient(app_1)
        draft = _create_and_approve(client_1, SAMPLE_INQUIRIES["B"])
        draft_id = draft["draft_id"]

        timed_out = client_1.post(f"/api/drafts/{draft_id}/submit")
        assert timed_out.status_code == 504
        assert timed_out.json()["error"]["code"] == "crm_timeout"
        assert timed_out.json()["error"]["details"]["retryable"] is True

        # Nothing was saved before timeout.
        assert httpx.get(f"{crm_url_faulty}/leads", timeout=2.0).json() == []

    # CRM restarts healthy; retrying the same approved draft creates exactly one record.
    with run_mock_crm_server(crm_db, crm_fault="none") as crm_url_healthy:
        app_2 = make_test_app(tmp_path, crm_base_url=crm_url_healthy)
        client_2 = TestClient(app_2)

        retried = client_2.post(f"/api/drafts/{draft_id}/submit")
        assert retried.status_code == 200
        assert retried.json()["crm_response"]["created"] is True
        assert len(httpx.get(f"{crm_url_healthy}/leads", timeout=2.0).json()) == 1


def test_crm_fault_timeout_after_save_recovers_without_duplicate(tmp_path: Path) -> None:
    crm_db = tmp_path / "crm_timeout_after.db"

    with run_mock_crm_server(
        crm_db, crm_fault="timeout_after_save", fault_delay_seconds=0.45
    ) as crm_url_faulty:
        app_1 = make_test_app(
            tmp_path,
            crm_base_url=crm_url_faulty,
            crm_timeout_seconds=0.15,
        )
        client_1 = TestClient(app_1)
        draft = _create_and_approve(client_1, SAMPLE_INQUIRIES["B"])
        draft_id = draft["draft_id"]

        timed_out = client_1.post(f"/api/drafts/{draft_id}/submit")
        assert timed_out.status_code == 504
        error_payload = timed_out.json()["error"]
        assert error_payload["code"] == "crm_timeout"
        assert error_payload["details"]["retryable"] is True
        assert error_payload["details"]["ambiguous_save"] is True

        # Even though the client timed out, the CRM already persisted 1 lead.
        persisted_before_retry = httpx.get(f"{crm_url_faulty}/leads", timeout=2.0).json()
        assert len(persisted_before_retry) == 1
        original_lead_id = persisted_before_retry[0]["lead_id"]

    # CRM restarts healthy; retrying the exact same approved draft returns the SAME lead_id.
    with run_mock_crm_server(crm_db, crm_fault="none") as crm_url_healthy:
        app_2 = make_test_app(tmp_path, crm_base_url=crm_url_healthy)
        client_2 = TestClient(app_2)

        retried = client_2.post(f"/api/drafts/{draft_id}/submit")
        assert retried.status_code == 200
        body = retried.json()
        assert body["crm_response"]["lead_id"] == original_lead_id
        assert body["crm_response"]["created"] is False
        assert body["draft"]["lead_id"] == original_lead_id
        assert body["draft"]["last_crm_error"] is None

        all_leads = httpx.get(f"{crm_url_healthy}/leads", timeout=2.0).json()
        assert len(all_leads) == 1
