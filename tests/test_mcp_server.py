"""Behavioral tests for the Streamable HTTP MCP server."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from src.config import Settings
from src.mcp_server import create_mcp_app
from tests.conftest import DOCS_DIR, SAMPLE_INQUIRIES, make_test_app, run_mock_crm_server


def _mcp_call(client: TestClient, method: str, params: dict | None = None, req_id: int = 1) -> dict:
    payload: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    resp = client.post("/mcp", json=payload)
    assert resp.status_code == 200
    return resp.json()


def test_mcp_initialize_and_tools_list_never_expose_approval_tool(tmp_path: Path) -> None:
    settings = Settings(model_provider="stub", docs_dir=DOCS_DIR)
    mcp_client = TestClient(create_mcp_app(settings))

    init_resp = _mcp_call(mcp_client, "initialize")
    assert init_resp["result"]["serverInfo"]["name"] == "skymount-intake-mcp"

    tools_resp = _mcp_call(mcp_client, "tools/list", req_id=2)
    tool_names = {tool["name"] for tool in tools_resp["result"]["tools"]}

    assert "review_inquiry" in tool_names
    assert "search_policies" in tool_names
    assert "submit_approved_draft" in tool_names
    assert "run_eval_suite" in tool_names
    assert "approve_draft" not in tool_names


def test_mcp_run_eval_suite_writes_report_for_inquiries_a_through_f(
    tmp_path: Path,
) -> None:
    settings = Settings(model_provider="stub", docs_dir=DOCS_DIR)
    mcp_client = TestClient(create_mcp_app(settings))
    out_file = tmp_path / "eval_results.json"

    resp = _mcp_call(
        mcp_client,
        "tools/call",
        {
            "name": "run_eval_suite",
            "arguments": {"output_path": str(out_file), "allow_stub": True},
        },
    )["result"]
    assert resp["isError"] is False
    summary_payload = json.loads(resp["content"][0]["text"])
    assert summary_payload["summary"]["inquiry_count"] == 6
    assert out_file.exists()

    written = json.loads(out_file.read_text(encoding="utf-8"))
    by_id = {
        item["inquiry_id"]: item["proposed_crm_record"]["provisional_assessment"]
        for item in written["results"]
    }
    assert by_id == {
        "A": "potential fit pending verification",
        "B": "outside criteria",
        "C": "needs clarification",
        "D": "needs clarification",
        "E": "potential fit pending verification",
        "F": "outside criteria",
    }


def test_mcp_policy_search_excludes_doc_05(tmp_path: Path) -> None:
    settings = Settings(model_provider="stub", docs_dir=DOCS_DIR)
    mcp_client = TestClient(create_mcp_app(settings))

    resp = _mcp_call(
        mcp_client,
        "tools/call",
        {
            "name": "search_policies",
            "arguments": {"query": "seven-day closing anywhere in Ohio qualified lead"},
        },
    )
    tool_result = resp["result"]
    assert tool_result["isError"] is False
    parsed = json.loads(tool_result["content"][0]["text"])
    ids = [doc["id"] for doc in parsed["matched_documents"]]
    assert "DOC 05" not in ids
    assert ids


def test_mcp_end_to_end_review_blocks_unapproved_submit_and_saves_after_human_approval(
    tmp_path: Path,
) -> None:
    with run_mock_crm_server(tmp_path / "crm.db") as crm_url:
        intake_app = make_test_app(tmp_path, crm_base_url=crm_url)
        intake_client = TestClient(intake_app)

        mcp_settings = Settings(
            model_provider="stub",
            docs_dir=DOCS_DIR,
            app_base_url="http://intake.local",
            crm_base_url=crm_url,
        )
        mcp_app = create_mcp_app(
            mcp_settings,
            app_transport=httpx.ASGITransport(app=intake_app),
        )
        mcp_client = TestClient(mcp_app)

        # 1. Claude calls review_inquiry -> creates an unapproved draft.
        review_resp = _mcp_call(
            mcp_client,
            "tools/call",
            {
                "name": "review_inquiry",
                "arguments": {"inquiry_text": SAMPLE_INQUIRIES["C"]},
            },
        )["result"]
        assert review_resp["isError"] is False
        review_data = json.loads(review_resp["content"][0]["text"])
        draft = review_data["draft"]
        draft_id = draft["draft_id"]
        record_hash = draft["record_hash"]
        assert draft["approved"] is False

        # 2. Claude tries to submit before human approval -> rejected with 403!
        blocked_resp = _mcp_call(
            mcp_client,
            "tools/call",
            {
                "name": "submit_approved_draft",
                "arguments": {"draft_id": draft_id, "record_hash": record_hash},
            },
            req_id=2,
        )["result"]
        assert blocked_resp["isError"] is True
        blocked_body = json.loads(blocked_resp["content"][0]["text"])
        assert blocked_body["status_code"] == 403

        # 3. Human operator approves the exact record_hash via the Intake API.
        approve_resp = intake_client.post(
            f"/api/drafts/{draft_id}/approve",
            json={"operator_id": "human.operator", "record_hash": record_hash},
        )
        assert approve_resp.status_code == 200

        # 4. Now Claude calls submit_approved_draft -> succeeds and returns lead_id!
        submit_resp = _mcp_call(
            mcp_client,
            "tools/call",
            {
                "name": "submit_approved_draft",
                "arguments": {"draft_id": draft_id, "record_hash": record_hash},
            },
            req_id=3,
        )["result"]
        assert submit_resp["isError"] is False
        submit_body = json.loads(submit_resp["content"][0]["text"])
        lead_id = submit_body["crm_response"]["lead_id"]
        assert lead_id.startswith("LEAD-")

        # 5. Claude can inspect persisted CRM leads via list_crm_leads.
        leads_resp = _mcp_call(
            mcp_client,
            "tools/call",
            {"name": "list_crm_leads", "arguments": {}},
            req_id=4,
        )["result"]
        assert leads_resp["isError"] is False
        leads = json.loads(leads_resp["content"][0]["text"])
        assert len(leads) == 1
        assert leads[0]["lead_id"] == lead_id
