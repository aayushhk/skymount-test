# Skymount Seller Inquiry Review & CRM Intake Service
<img width="1827" height="1002" alt="image" src="https://github.com/user-attachments/assets/491fc258-f880-46cf-be0f-195189b97297" />

A small, grounded backend service that reviews untrusted seller inquiries against approved Skymount policy documents (`DOC 01`–`DOC 04`, excluding obsolete `DOC 05`), enforces explicit human approval on the server, and saves leads idempotently to a standalone mock CRM.

## Quick Setup (5 Commands)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env to set ANTHROPIC_API_KEY (for live Claude runs)
python -m src.mock_crm        # Terminal 1: starts Mock CRM on http://127.0.0.1:8001
python -m src.app             # Terminal 2: starts Intake App on http://127.0.0.1:8000
```

Open `http://127.0.0.1:8000/` for the bare HTML operator UI, or call the JSON API under `/api/*`.

### One-Command Launch (All 4 Services)

Start the Mock CRM (`8001`), Intake API (`8000`), MCP HTTP Server (`8002`), and Streamlit UI (`8501`) together with a single command:

```bash
python run_all.py
```

Press `Ctrl+C` to stop all services cleanly. Optional flags: `--provider anthropic|stub`, `--crm-fault none|error|timeout_before_save|timeout_after_save`, `--no-crm`.

### Optional Streamlit Operator UI

In a third terminal (with the Mock CRM and Intake API running):

```bash
streamlit run streamlit_app.py
```

The Streamlit UI is a thin HTTP client over `/api/*` and `/leads` — all approval checks, hashing, and CRM writes remain strictly enforced on the server.

### Streamable HTTP MCP Server for Claude

Start the MCP server (port `8002`, endpoint `http://127.0.0.1:8002/mcp`):

```bash
python -m src.mcp_server
```

Connect Claude Code:

```bash
claude mcp add --transport http skymount-intake http://127.0.0.1:8002/mcp
```

Or add to Claude Desktop / MCP JSON config:

```json
{
  "mcpServers": {
    "skymount-intake": {
      "type": "http",
      "url": "http://127.0.0.1:8002/mcp"
    }
  }
}
```

**Security boundary:** 10 tools are exposed (`list_approved_policies`, `search_policies`, `review_inquiry`, `list_drafts`, `get_draft`, `update_draft`, `submit_approved_draft`, `list_crm_leads`, `check_system_health`, `run_eval_suite`). No `approve_draft` tool is exposed over MCP — a human operator must explicitly approve each exact `record_hash` before any CRM write succeeds.

## Run Automated Tests (Offline, No API Key Required)

```bash
pytest
```

All tests run with `MODEL_PROVIDER=stub` against ephemeral local SQLite databases and real local HTTP mock CRM instances.

## Testing Mock CRM Failure Modes (`CRM_FAULT`)

Restart Terminal 1 with any of the four supported `CRM_FAULT` values:

```bash
CRM_FAULT=none python -m src.mock_crm
CRM_FAULT=error python -m src.mock_crm
CRM_FAULT=timeout_before_save python -m src.mock_crm
CRM_FAULT=timeout_after_save python -m src.mock_crm
```

After a `timeout_after_save` failure, restart the mock CRM with `CRM_FAULT=none` and click **Retry Save to CRM** (or re-POST `/api/drafts/{draft_id}/submit`): the CRM returns the existing `lead_id` without creating a duplicate record.

## Live Claude Evaluation (`eval_results.json`)

With `MODEL_PROVIDER=anthropic` and `ANTHROPIC_API_KEY` set in `.env`:

```bash
python eval.py
```

This runs Inquiries A–F against Anthropic Claude and writes `eval_results.json` containing retrieved document IDs, structured model output, proposed CRM records, and token usage.

## Address Normalization Rule

Trim leading/trailing whitespace, lowercase, remove punctuation (`.`, `,`, `#`, `-`, `/`), collapse internal whitespace to single spaces, and expand common US street suffixes (`St` → `street`, `Ave` → `avenue`, `Rd` → `road`, `Ln` → `lane`, `Ct` → `court`, `Blvd` → `boulevard`, `Dr` → `drive`) plus `Ohio` → `oh`; then SHA-256 hash `(normalized_address, normalized_city, normalized_state)` as the unique deduplication key in SQLite.

## Project Layout

```text
├── assets/                # Skymount logo for Streamlit UI
├── docs/                  # Policy packet: DOC_01.json ... DOC_05.json
├── src/
│   ├── config.py          # Single source of truth for env vars and constants
│   ├── errors.py          # Consistent AppError hierarchy
│   ├── models.py          # Pydantic schemas for extraction, drafts, and CRM records
│   ├── retrieval.py       # Strict 'Approved current' filter + keyword retriever
│   ├── llm_client.py      # Anthropic Messages API (tool use) + offline test stub
│   ├── approval.py        # Server-side SQLite draft store + SHA-256 record hash
│   ├── crm_client.py      # Resilient HTTP client with timeout/error classification
│   ├── app.py             # Main FastAPI service (JSON API + bare HTML UI)
│   ├── mock_crm.py        # Standalone Mock CRM HTTP service + SQLite persistence
│   └── mcp_server.py      # Streamable HTTP MCP server (POST /mcp, port 8002)
├── tests/                 # Behavioral pytest suite (25 tests, offline, no API key)
├── streamlit_app.py       # Optional thin Streamlit operator UI (port 8501)
├── eval.py                # Evaluation runner for Inquiries A-F
├── eval_results.json      # Evaluation output for Inquiries A-F
├── ARCHITECTURE.md        # One-page architecture & trade-offs note
└── .env.example           # Environment template (no secrets)
```
