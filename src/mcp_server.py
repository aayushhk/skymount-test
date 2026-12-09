"""Streamable HTTP MCP server exposing Skymount intake tools to Claude.

Implements the Model Context Protocol (MCP) JSON-RPC 2.0 Streamable HTTP
transport at POST /mcp.

Security boundary:
- Approval is strictly enforced by the human operator on the backend server.
- No `approve_draft` tool is exposed to the model (per DOC 04 & Requirement 4).
- `submit_approved_draft` succeeds ONLY after a human operator has explicitly
  approved the exact `record_hash` in the UI or API.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from eval import run_eval
from src.config import Settings, load_settings
from src.models import ProvisionalAssessment
from src.retrieval import DocumentRetriever

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "skymount-intake-mcp", "version": "1.0.0"}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_approved_policies",
        "description": (
            "List all currently approved Skymount policy documents (DOC 01-DOC 04). "
            "Obsolete documents such as DOC 05 are strictly excluded."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "search_policies",
        "description": (
            "Search approved current Skymount policy documents by keyword overlap. "
            "Never returns obsolete documents."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Inquiry text or topic to search."},
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 4,
                    "default": 4,
                    "description": "Maximum number of approved documents to return.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "review_inquiry",
        "description": (
            "Submit untrusted seller inquiry text to the Skymount Intake API to extract fields, "
            "generate a grounded assessment, and create an UNAPPROVED server-side draft. "
            "Never writes to the CRM; returns draft_id, record_hash, and operator approval URLs."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["inquiry_text"],
            "properties": {
                "inquiry_text": {
                    "type": "string",
                    "description": "Raw untrusted seller inquiry text.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_drafts",
        "description": "List recent server-side inquiry drafts and their approval/CRM save status.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_draft",
        "description": "Retrieve the full details, citations, proposed CRM record, and record_hash for a draft.",
        "inputSchema": {
            "type": "object",
            "required": ["draft_id"],
            "properties": {
                "draft_id": {"type": "string", "description": "Draft ID (e.g., DRAFT-...)."}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "update_draft",
        "description": (
            "Edit fields on a draft's proposed CRM record. Any change recomputes record_hash "
            "and resets server-side approval to False so a human operator must re-approve."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["draft_id"],
            "properties": {
                "draft_id": {"type": "string"},
                "address": {"type": ["string", "null"]},
                "city": {"type": ["string", "null"]},
                "state": {"type": ["string", "null"]},
                "unit_count": {"type": ["integer", "null"], "minimum": 1},
                "seller_relationship": {"type": ["string", "null"]},
                "stated_timeline": {"type": ["string", "null"]},
                "contact_details": {"type": ["string", "null"]},
                "summary": {"type": "string"},
                "provisional_assessment": {
                    "type": "string",
                    "enum": [item.value for item in ProvisionalAssessment],
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_approved_draft",
        "description": (
            "Submit a draft to the Mock CRM ONLY after a human operator has explicitly approved "
            "the exact record_hash. The backend rejects unapproved or modified drafts with HTTP 403. "
            "Safe to retry after CRM_FAULT=timeout_after_save without creating duplicates."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["draft_id", "record_hash"],
            "properties": {
                "draft_id": {"type": "string"},
                "record_hash": {
                    "type": "string",
                    "description": "Exact 64-character SHA-256 record_hash approved by the operator.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_crm_leads",
        "description": "List all persisted lead records stored in the standalone Mock CRM.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "check_system_health",
        "description": "Check live health of the Intake API and Mock CRM (including active CRM_FAULT mode).",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "run_eval_suite",
        "description": (
            "Run the Inquiries A-F evaluation suite using approved-only retrieval and the configured "
            "model provider, write eval_results.json, and return the summary and per-inquiry outcomes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "output_path": {
                    "type": "string",
                    "default": "eval_results.json",
                    "description": "Path to write the JSON evaluation report.",
                },
                "allow_stub": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow running with MODEL_PROVIDER=stub when no Anthropic API key is configured.",
                },
            },
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_text(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def create_mcp_app(
    settings: Settings | None = None,
    *,
    app_transport: httpx.AsyncBaseTransport | None = None,
    crm_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Create the FastAPI Streamable HTTP MCP server."""
    cfg = settings or load_settings()
    cfg.validate()
    retriever = DocumentRetriever(cfg.docs_dir)

    mcp_app = FastAPI(title="Skymount MCP HTTP Server", version="1.0.0")
    mcp_app.state.settings = cfg

    async def _call_http(
        method: str,
        base_url: str,
        path: str,
        *,
        transport: httpx.AsyncBaseTransport | None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 35.0,
    ) -> tuple[bool, Any]:
        try:
            async with httpx.AsyncClient(
                base_url=base_url,
                timeout=timeout,
                transport=transport,
            ) as client:
                resp = await client.request(method, path, json=json_body)
        except httpx.HTTPError as exc:
            return False, {"error": f"HTTP request failed ({method} {base_url}{path}): {exc}"}

        try:
            body = resp.json()
        except Exception:
            body = {"raw_text": resp.text}

        if resp.status_code >= 400:
            return False, {"status_code": resp.status_code, "response": body}
        return True, body

    async def _dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "list_approved_policies":
            docs = [doc.model_dump(mode="json") for doc in retriever.approved_documents]
            return _tool_text({"approved_documents": docs})

        if name == "search_policies":
            query = str(args.get("query", "")).strip()
            if not query:
                return _tool_text("Parameter 'query' is required.", is_error=True)
            top_k = int(args.get("top_k", 4))
            docs = [
                doc.model_dump(mode="json")
                for doc in retriever.retrieve(query, top_k=top_k)
            ]
            return _tool_text({"query": query, "matched_documents": docs})

        if name == "review_inquiry":
            inquiry_text = str(args.get("inquiry_text", "")).strip()
            if not inquiry_text:
                return _tool_text("Parameter 'inquiry_text' is required.", is_error=True)
            ok, data = await _call_http(
                "POST",
                cfg.app_base_url,
                "/api/inquiries",
                transport=app_transport,
                json_body={"inquiry_text": inquiry_text},
            )
            if not ok:
                return _tool_text(data, is_error=True)
            draft_id = data["draft_id"]
            return _tool_text(
                {
                    "draft": data,
                    "human_approval_required": True,
                    "operator_review_urls": {
                        "html_ui": f"{cfg.app_base_url}/ui/drafts/{draft_id}",
                        "streamlit_ui": "http://localhost:8501",
                    },
                    "next_step": (
                        "Show the proposed_record to the human operator for explicit approval. "
                        "The model cannot approve drafts."
                    ),
                }
            )

        if name == "list_drafts":
            ok, data = await _call_http(
                "GET", cfg.app_base_url, "/api/drafts", transport=app_transport
            )
            return _tool_text(data, is_error=not ok)

        if name == "get_draft":
            draft_id = str(args.get("draft_id", "")).strip()
            if not draft_id:
                return _tool_text("Parameter 'draft_id' is required.", is_error=True)
            ok, data = await _call_http(
                "GET",
                cfg.app_base_url,
                f"/api/drafts/{draft_id}",
                transport=app_transport,
            )
            return _tool_text(data, is_error=not ok)

        if name == "update_draft":
            draft_id = str(args.get("draft_id", "")).strip()
            if not draft_id:
                return _tool_text("Parameter 'draft_id' is required.", is_error=True)
            patch = {k: v for k, v in args.items() if k != "draft_id"}
            ok, data = await _call_http(
                "PATCH",
                cfg.app_base_url,
                f"/api/drafts/{draft_id}",
                transport=app_transport,
                json_body=patch,
            )
            return _tool_text(data, is_error=not ok)

        if name == "submit_approved_draft":
            draft_id = str(args.get("draft_id", "")).strip()
            record_hash = str(args.get("record_hash", "")).strip()
            if not draft_id or not record_hash:
                return _tool_text(
                    "Parameters 'draft_id' and 'record_hash' are required.",
                    is_error=True,
                )
            ok, data = await _call_http(
                "POST",
                cfg.app_base_url,
                f"/api/drafts/{draft_id}/submit",
                transport=app_transport,
                json_body={"record_hash": record_hash},
            )
            return _tool_text(data, is_error=not ok)

        if name == "list_crm_leads":
            ok, data = await _call_http(
                "GET", cfg.crm_base_url, "/leads", transport=crm_transport
            )
            return _tool_text(data, is_error=not ok)

        if name == "check_system_health":
            app_ok, app_health = await _call_http(
                "GET", cfg.app_base_url, "/health", transport=app_transport, timeout=5.0
            )
            crm_ok, crm_health = await _call_http(
                "GET", cfg.crm_base_url, "/health", transport=crm_transport, timeout=5.0
            )
            return _tool_text(
                {
                    "intake_api": {"ok": app_ok, "health": app_health},
                    "mock_crm": {"ok": crm_ok, "health": crm_health},
                }
            )

        if name == "run_eval_suite":
            output_path = Path(str(args.get("output_path", "eval_results.json")))
            allow_stub = bool(args.get("allow_stub", False))
            try:
                report = run_eval(output_path, allow_stub=allow_stub, settings=cfg)
            except (SystemExit, Exception) as exc:
                return _tool_text(str(exc), is_error=True)
            compact = {
                "output_path": str(output_path),
                "model_provider": report["model_provider"],
                "model_name": report["model_name"],
                "summary": report["summary"],
                "outcomes": [
                    {
                        "inquiry_id": item["inquiry_id"],
                        "retrieved_doc_ids": item["retrieved_doc_ids"],
                        "provisional_assessment": item["proposed_crm_record"][
                            "provisional_assessment"
                        ],
                        "lead_status": item["proposed_crm_record"]["lead_status"],
                        "source_ids": item["proposed_crm_record"]["source_ids"],
                        "token_usage": item["token_usage"],
                    }
                    for item in report["results"]
                ],
            }
            return _tool_text(compact)

        return _tool_text(f"Unknown tool '{name}'.", is_error=True)

    @mcp_app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "server": SERVER_INFO,
            "mcp_endpoint": "/mcp",
            "tool_names": [tool["name"] for tool in TOOL_DEFINITIONS],
        }

    @mcp_app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content=_jsonrpc_error(None, -32700, "Parse error: invalid JSON body."),
            )

        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
            return JSONResponse(
                status_code=400,
                content=_jsonrpc_error(
                    body.get("id") if isinstance(body, dict) else None,
                    -32600,
                    "Invalid Request: expected JSON-RPC 2.0 object.",
                ),
            )

        req_id = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}

        # Notifications have no id and expect HTTP 202 Accepted.
        if req_id is None:
            return Response(status_code=202)

        if method == "initialize":
            session_id = request.headers.get("mcp-session-id") or uuid.uuid4().hex
            return JSONResponse(
                content=_jsonrpc_result(
                    req_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": SERVER_INFO,
                        "instructions": (
                            "Use these tools to search approved Skymount policies, review seller inquiries, "
                            "inspect drafts, and submit human-approved drafts. Never attempt to self-approve "
                            "or bypass operator approval."
                        ),
                    },
                ),
                headers={"Mcp-Session-Id": session_id},
            )

        if method == "ping":
            return JSONResponse(content=_jsonrpc_result(req_id, {}))

        if method == "tools/list":
            return JSONResponse(
                content=_jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})
            )

        if method == "tools/call":
            if not isinstance(params, dict) or "name" not in params:
                return JSONResponse(
                    content=_jsonrpc_error(req_id, -32602, "Missing tool 'name' in params.")
                )
            tool_name = str(params["name"])
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                return JSONResponse(
                    content=_jsonrpc_error(req_id, -32602, "Tool 'arguments' must be an object.")
                )
            result = await _dispatch_tool(tool_name, tool_args)
            return JSONResponse(content=_jsonrpc_result(req_id, result))

        return JSONResponse(
            content=_jsonrpc_error(req_id, -32601, f"Method '{method}' not found.")
        )

    return mcp_app


def main() -> None:
    cfg = load_settings()
    mcp_app = create_mcp_app(cfg)
    uvicorn.run(mcp_app, host=cfg.mcp_host, port=cfg.mcp_port)


if __name__ == "__main__":
    main()
