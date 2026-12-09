# Architecture & Engineering Note

## 1. Architecture & Module Boundaries

The system runs as two separate local HTTP processes so the mock CRM can be restarted independently with different `CRM_FAULT` modes without affecting the intake app:

- **Main Intake Service (`src/app.py`, port 8000):** Exposes a JSON REST API (`/api/*`) and a bare, HTML-escaped operator form (`/`). Orchestrates four isolated modules:
  - **`src/retrieval.py`:** Loads `docs/DOC_01.json`–`DOC_05.json`, filters strictly to `status == "Approved current"` *before* scoring, and retrieves relevant policy documents. `DOC 05` never enters the prompt.
  - **`src/llm_client.py`:** Defines an `LLMClient` protocol with two implementations: `AnthropicLLMClient` (direct `httpx` call to the Anthropic Messages API using forced `tool_use` structured output) and `StubLLMClient` (offline rule-based parser for tests). Inquiry text is wrapped in `<untrusted_inquiry>` XML boundaries; the model has no CRM write tools and no access to environment variables or secrets.
  - **`src/approval.py`:** Persists server-side drafts in SQLite (`data/app_drafts.db`), sanitizes citations against approved doc IDs, forces `lead_status = "unverified"`, redacts any configured secrets as defense-in-depth, and binds operator approval to a SHA-256 hash of the canonical JSON of the exact `ProposedCRMRecord`.
  - **`src/crm_client.py`:** Sends only server-verified `CRMLeadSubmission` payloads to the mock CRM with explicit timeouts and structured `CRMError` classification (`retryable`, `ambiguous_save`).
- **Standalone Mock CRM (`src/mock_crm.py`, port 8001):** Validates incoming approved leads, persists them in SQLite (`data/mock_crm.db`), enforces deterministic deduplication, and injects `CRM_FAULT` (`none`, `error`, `timeout_before_save`, `timeout_after_save`).
- **Optional Operator UI & MCP Server:** A thin Streamlit UI (`streamlit_app.py`, port 8501) and a Streamable HTTP MCP server (`src/mcp_server.py`, port 8002, `/mcp`) sit strictly on top of `/api/*` and `/leads`. Neither accesses SQLite or API keys directly, and the MCP server intentionally omits any `approve_draft` tool so an AI client can never self-approve a write.
- **Central Configuration & Errors (`src/config.py`, `src/errors.py`):** All environment variables and constants live in one frozen `Settings` dataclass; all domain failures inherit from `AppError`.

## 2. Retrieval Method & Limits

`DocumentRetriever` tokenizes the inquiry, removes stopwords, applies a small domain synonym map (e.g., `duplex` → `units`, `mother`/`died` → `relative`/`heir`/`probate`), scores approved documents by token overlap, and always keeps `DOC 04` available because it defines required CRM fields and allowed assessment labels.

**Limits:** Keyword overlap is deterministic, fast, and inspectable for a small policy corpus, but it does not handle broad paraphrasing, multi-hop policy synthesis, or hundreds of documents. For a larger corpus, I would upgrade to hybrid BM25 + dense embeddings with metadata filtering (`status == "Approved current"` enforced at the index/query layer).

## 3. Approval Enforcement & Duplicate Prevention

- **Server-side approval:** `POST /api/inquiries` only creates an unapproved draft (`approved = False`). `POST /api/drafts/{id}/submit` calls `DraftStore.require_approved_submission()`, which recomputes the live SHA-256 hash of `proposed_record` and verifies `approved == True`, `approved_hash == live_hash`, and a non-model `operator_id`. Any `PATCH` edit that changes a field recomputes `record_hash` and resets `approved = False`, forcing explicit re-approval before saving.
- **Duplicate prevention & address normalization:** The mock CRM trims, lowercases, strips punctuation, collapses whitespace, expands common US street suffixes (`St` → `street`, `Ave` → `avenue`, etc.) and `Ohio` → `oh`, and computes `dedup_key = SHA-256(address|city|state)`. SQLite enforces `UNIQUE(dedup_key)` with `INSERT OR IGNORE`, returning the stable `LEAD-<hash12>` ID on retries (`timeout_after_save`) or duplicate submissions.
- **When the same seller later adds new details:** Under the current `INSERT OR IGNORE` design, a later submission for the same normalized address returns the existing `lead_id` without creating a duplicate row or silently overwriting the originally approved record. Before production, I would add an append-only `lead_updates` / `lead_events` audit table linked by `lead_id` (plus explicit operator-approved merge/diff review) so new facts (e.g., newly confirmed unit count or probate status) enrich the lead with full version history rather than being dropped or silently overwritten.

## 4. Test Results & Token/Cost Estimate

- **Automated tests (`pytest`):** All 25 behavioral tests pass offline with zero network and no API key, covering Inquiries A–F, `DOC 05` exclusion, Inquiry E injection & secret protection, unapproved write rejection, edit-invalidates-approval, HTML XSS escaping, address-normalized deduplication, SQLite restart persistence, all 4 `CRM_FAULT` modes, and the Streamable HTTP MCP server boundary (including `run_eval_suite` and absence of `approve_draft`).
- **Evaluation (`eval_results.json`) & Token/Cost Estimate:** Because no `ANTHROPIC_API_KEY` was available locally, the committed `eval_results.json` was evaluated live by Antigravity's Gemini LLM against the approved policy documents retrieved via the `skymount-intake` MCP server (`3,586` estimated input + `2,478` estimated output = `6,064` total tokens across Inquiries A–F, `char/4` estimate) and validated through `LLMAssessmentOutput` and `build_proposed_record`. On Anthropic Claude Sonnet (`MODEL_PROVIDER=anthropic`), each inquiry sends ~1,100–1,350 input tokens and ~250–400 output tokens (~1,500–1,750 total), or roughly **\$0.008–\$0.010 per inquiry** (~1 cent). Running `python eval.py` with `ANTHROPIC_API_KEY` set in `.env` regenerates `eval_results.json` directly from Claude.

## 5. AI Tool Use & Verification

An AI coding assistant was used to scaffold the FastAPI modules, Pydantic schemas, HTML templates, and test cases. Every generated module was reviewed line-by-line against the brief's requirements (`DOC 01`–`DOC 05`, Inquiries A–F, `CRM_FAULT` semantics, and approval hash invariants) and verified by running the full `pytest` suite against live local HTTP mock CRM instances.

## 6. What Was Skipped / Production Readiness Gaps

- **Authentication & RBAC:** Operator identity is currently a form/API field (`operator_id`). Production needs SSO/OIDC authentication so `approved_by` comes from a verified session token.
- **Returning-seller update workflow:** As noted above, production needs an append-only event/revision table and operator-reviewed merge flow for follow-up messages from existing leads.
- **Address standardization:** A dedicated geocoder/USPS standardizer (e.g., unit/apt designators, directional prefixes `N.`/`North`) would replace the lightweight regex suffix map.
- **Observability & concurrency:** Production would swap SQLite for PostgreSQL, add structured JSON logging, rate limiting, and explicit idempotency keys on HTTP headers (`Idempotency-Key`).
