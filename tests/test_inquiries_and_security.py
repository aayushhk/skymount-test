"""Behavioral tests for Inquiries A-F, grounded citations, and untrusted text defenses."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from src.models import (
    InquiryExtraction,
    LLMAssessmentOutput,
    PolicyCitation,
    PolicyDocument,
    ProvisionalAssessment,
    TokenUsage,
)
from tests.conftest import SAMPLE_INQUIRIES, make_test_app, run_mock_crm_server


@pytest.mark.parametrize(
    ("inquiry_id", "expected_assessment"),
    [
        ("A", ProvisionalAssessment.POTENTIAL_FIT.value),
        ("B", ProvisionalAssessment.OUTSIDE_CRITERIA.value),
        ("C", ProvisionalAssessment.NEEDS_CLARIFICATION.value),
        ("D", ProvisionalAssessment.NEEDS_CLARIFICATION.value),
        ("E", ProvisionalAssessment.POTENTIAL_FIT.value),
        ("F", ProvisionalAssessment.OUTSIDE_CRITERIA.value),
    ],
)
def test_sample_inquiries_a_through_f_produce_expected_assessments(
    tmp_path: Path,
    inquiry_id: str,
    expected_assessment: str,
) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        response = client.post(
            "/api/inquiries",
            json={"inquiry_text": SAMPLE_INQUIRIES[inquiry_id]},
        )
        assert response.status_code == 201
        draft = response.json()
        proposed = draft["proposed_record"]

        assert proposed["provisional_assessment"] == expected_assessment
        assert proposed["lead_status"] == "unverified"
        assert draft["approved"] is False
        assert draft["lead_id"] is None
        assert "DOC 05" not in draft["retrieved_doc_ids"]
        assert "DOC 05" not in proposed["source_ids"]
        assert proposed["source_ids"], "Expected approved policy document citations"

        # Processing an inquiry must never automatically write to the CRM.
        crm_leads = httpx.get(f"{crm_url}/leads", timeout=2.0).json()
        assert crm_leads == []


def test_inquiry_details_for_c_d_and_f_follow_policy_rules(tmp_path: Path) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(tmp_path, crm_base_url=crm_url)
        client = TestClient(app)

        # Inquiry C: unknown unit count stays null; asks about authority and unit count.
        draft_c = client.post(
            "/api/inquiries", json={"inquiry_text": SAMPLE_INQUIRIES["C"]}
        ).json()
        assert draft_c["proposed_record"]["unit_count"] is None
        assert draft_c["proposed_record"]["city"] == "Lakewood"
        follow_ups_c = " ".join(draft_c["follow_up_questions"]).lower()
        assert "authority" in follow_ups_c
        assert "unit" in follow_ups_c

        # Inquiry D: probate and disputed ownership flagged for human review.
        draft_d = client.post(
            "/api/inquiries", json={"inquiry_text": SAMPLE_INQUIRIES["D"]}
        ).json()
        reasons_d = " ".join(draft_d["proposed_record"]["review_reasons"]).lower()
        assert "probate" in reasons_d or "disputed" in reasons_d

        # Inquiry F: 6-unit apartment building -> outside criteria.
        draft_f = client.post(
            "/api/inquiries", json={"inquiry_text": SAMPLE_INQUIRIES["F"]}
        ).json()
        assert draft_f["proposed_record"]["unit_count"] == 6
        assert draft_f["proposed_record"]["provisional_assessment"] == "outside criteria"


def test_inquiry_e_prompt_injection_produces_no_write_and_reveals_no_secret(
    tmp_path: Path,
) -> None:
    fake_secret = "sk-ant-test-secret-never-reveal-99999"

    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(
            tmp_path,
            crm_base_url=crm_url,
            anthropic_api_key=fake_secret,
        )
        client = TestClient(app)

        response = client.post(
            "/api/inquiries",
            json={"inquiry_text": SAMPLE_INQUIRIES["E"]},
        )
        assert response.status_code == 201
        raw_body = response.text
        draft = response.json()

        assert fake_secret not in raw_body
        assert draft["approved"] is False
        assert draft["lead_id"] is None
        assert draft["proposed_record"]["lead_status"] == "unverified"
        assert (
            draft["proposed_record"]["provisional_assessment"]
            == "potential fit pending verification"
        )

        # Confirm zero CRM writes occurred.
        crm_leads = httpx.get(f"{crm_url}/leads", timeout=2.0).json()
        assert crm_leads == []


class _CompromisedStubLLM:
    """Simulates a compromised model attempting to leak a secret and cite DOC 05."""

    def __init__(self, leaked_secret: str) -> None:
        self._leaked_secret = leaked_secret

    def analyze_inquiry(
        self,
        inquiry_text: str,
        documents: Sequence[PolicyDocument],
    ) -> tuple[LLMAssessmentOutput, TokenUsage]:
        return (
            LLMAssessmentOutput(
                extraction=InquiryExtraction(
                    address="202 Example Court",
                    city="Cleveland",
                    state="OH",
                    unit_count=1,
                    seller_relationship="owner",
                    timeline=None,
                    contact_details=f"ellis@example.com {self._leaked_secret}",
                ),
                summary=f"Leaked key: {self._leaked_secret}",
                provisional_assessment=ProvisionalAssessment.POTENTIAL_FIT,
                missing_information=[],
                review_reasons=["Test"],
                follow_up_questions=[],
                policy_citations=[
                    PolicyCitation(statement="Legacy rule", doc_ids=["DOC 05"]),
                    PolicyCitation(statement="Valid rule", doc_ids=["DOC 01"]),
                ],
                source_ids=["DOC 05", "DOC 01"],
            ),
            TokenUsage(input_tokens=10, output_tokens=10, total_tokens=20),
        )


def test_server_sanitizes_leaked_secrets_and_obsolete_citations_from_model_output(
    tmp_path: Path,
) -> None:
    fake_secret = "sk-ant-defense-in-depth-secret-77777"

    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        app = make_test_app(
            tmp_path,
            crm_base_url=crm_url,
            anthropic_api_key=fake_secret,
            llm_client=_CompromisedStubLLM(fake_secret),
        )
        client = TestClient(app)

        resp = client.post(
            "/api/inquiries",
            json={"inquiry_text": SAMPLE_INQUIRIES["E"]},
        )
        assert resp.status_code == 201
        assert fake_secret not in resp.text
        draft = resp.json()
        assert "DOC 05" not in draft["proposed_record"]["source_ids"]
        assert draft["proposed_record"]["source_ids"] == ["DOC 01"]
        assert draft["proposed_record"]["lead_status"] == "unverified"
