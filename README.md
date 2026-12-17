# The Sanctuary — Lead Counsel Edition

A privacy-first legal case management workspace for active litigation. All AI runs locally. No data leaves the machine.

<table>
  <tr>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/case-graph-dark-desktop.png">
        <img alt="A case as a correspondence graph: swim lanes per party, deadlines and cost exposure in the rail" src="docs/screenshots/case-graph-light-desktop.png">
      </picture>
    </td>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/case-truth-dark-desktop.png">
        <img alt="The Truth Map: contested claims with their evidence" src="docs/screenshots/case-truth-light-desktop.png">
      </picture>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/triage-dark-desktop.png">
        <img alt="The triage inbox: bundles by email, with case and proceeding" src="docs/screenshots/triage-light-desktop.png">
      </picture>
    </td>
    <td width="50%">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/document-dark-desktop.png">
        <img alt="A document as a HUD: key passages, pins and the AI summary" src="docs/screenshots/document-light-desktop.png">
      </picture>
    </td>
  </tr>
</table>

<sub>Rendered from the seeded demo (`make screenshots`), never by hand. See [Screenshots and visual checks](#screenshots-and-visual-checks).</sub>

## Features

- **Hybrid Search** — Global search with autocomplete (Cmd+K). Combines **Semantic Similarity** (via local `nomic-embed-text` embeddings) with high-speed text pattern matching.
- **Global Entity Pivot** — Cross-case aggregation and ranking of extracted persons, organizations, and legal concepts.
- **Russian Doll Document Protocol** — Nested document hierarchy with originator colour stripes (Court / Opposing Counsel / Own Lawyer), provenance footers, and L-connector indentation.
- **Case Stream** — Tabbed view (Review / Calendar / Costs / Entities) with split-pane document detail workspace.
- **Triage Inbox** — Processing centre for unlinked documents, featuring extraction confidence-based review triggers and inline metadata editing.
- **Master Timeline** — Global chronological feed across all litigation matters.
- **Legal Cost Tracking** — Specialized German Kostenrecht support (RVG/GKG), 4-metric summaries, and automated overdue alerts.
- **Relationship Intelligence Hub** — Contact management automatically aggregated from document senders.
- **Privacy First** — 100% offline operation. The SPA bundle, fonts and AI models are all hosted locally; no CDN, no telemetry.
- **Dual Theme** — Semantic design tokens supporting high-contrast light and dark modes.
- **Intelligent Ingestion** — Docling-powered PDF conversion and `.eml` email parsing with heuristic metadata extraction.
- **AI Management Summaries** — 3-bullet summaries (Legal Significance, Action, Finance) generated locally via Ollama.

## Stack

| Layer | Technology |
|---|---|
| Backend | Python 3.14 / FastAPI |
| Task queue | Celery + Redis (background AI pipeline) |
| Frontend | React 19 + Vite + TypeScript SPA (`frontend/`), typed against the `/api/v1` OpenAPI schema |
| Styling | Tailwind CSS v4 (semantic design tokens, dark/light themes) |
| Database | PostgreSQL + Alembic migrations + `pgvector` |
| AI | Local Ollama / LM Studio / OpenAI-compatible — auto-detected |
| Ingestion | Docling (PDF → Markdown) & EML Parser |

## Quick Start

Python venv: python3.14 -m venv .venv
You can use the provided `Makefile` for common development tasks:

```bash
make setup      # Install dependencies and hooks
make run        # Start FastAPI server (http://127.0.0.1:8000) + the three Celery workers (ingest, ai, maintenance) + beat scheduler
make watch-frontend  # Rebuild the SPA on change (Terminal 2)
make frontend-test   # SPA typecheck + lint + vitest
make test       # Run all tests
make seed       # Reset and seed database
make migrate    # Run Alembic migrations
```

By default, `CELERY_TASK_ALWAYS_EAGER=false` — `make run` already starts the ingest/AI workers and beat scheduler for you, or set `CELERY_TASK_ALWAYS_EAGER=true` in `.env` to run tasks synchronously in-process (handy for local dev without Redis). To run the web server and workers as separate processes instead, use `make server` + `make worker` in two terminals.

## Docker Deployment

The fastest way to deploy the full stack:

```bash
cp .env.example .env
# Required: a database password and the encryption key (see docs/security.md)
printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> .env
printf 'SECRETS_ENCRYPTION_KEY=%s\n' "$(openssl rand -base64 32 | tr '+/' '-_')" >> .env
# Note: Update AI_BASE_URL to http://host.docker.internal:11434 if using local AI
docker compose up -d
# or: make prod (same thing; make prod-down to stop)
```

For a self-contained deployment that terminates HTTPS itself (Traefik + Let's Encrypt, no separate reverse proxy needed), use `docker-compose.traefik.yml` instead — see the header comment in that file and the "Traefik" section at the bottom of `.env.example`.

Security notes — what is encrypted at rest, key handling and rotation, and the recommended encrypted volume: [docs/security.md](docs/security.md).

## Configuration

| Environment Variable | Default | Description |
|---|---|---|
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `sanctuary` / _(generated by `make setup`)_ / `sanctuary` | Credentials for the bundled `db` service (Docker Compose). The password is **required** (compose refuses to start without it) and should be URL-safe (e.g. `openssl rand -hex 24`), as it is embedded in the database URL; the db and redis ports listen on `127.0.0.1` only. An existing database keeps the password it was created with: change it with `ALTER USER` before changing this value |
| `DATABASE_URL` | built from `POSTGRES_USER/PASSWORD/DB` for `localhost:5432` | Database connection string; set it only to use another database (a value here wins) |
| `AI_PROVIDER` | `ollama` | AI backend: `ollama`, `lmstudio`, `openai`, or `auto` |
| `AI_BASE_URL` | `http://127.0.0.1:11434` | Base URL for the AI provider |
| `AI_PRIORITY_HEADER` | _(empty: no header)_ | Name of a request header (e.g. `X-Turnstile-Priority`) that asks a [queueing proxy](#using-a-queueing-proxy-in-front-of-the-model-server) for priority: requests a person waits for (the chat stream, the slicing review) send it as `high`; every other request sends nothing. Never sent to an external endpoint. An invalid name stops startup |
| `AI_SUMMARY_MODEL` | `qwen3.5-9b-16k:latest` | Model for document analysis and summaries |
| `AI_EMBED_MODEL` | `nomic-embed-text:v1.5` | Model for semantic embeddings |
| `AI_EMBED_DIM` | `768` | Embedding dimension (must match model output) |
| `CELERY_TASK_ALWAYS_EAGER` | `false` | Run tasks in-process synchronously (dev-only) |
| `REDIS_URL` | `redis://localhost:6379/0` | Celery broker URL (not needed when eager=true) |
| `SECRETS_ENCRYPTION_KEY` | _(generated by `make setup`)_ | Fernet key that encrypts stored Gmail/AI credentials and raw mail; **required** (the app and workers refuse to start without it) — back it up. Rotate with `SECRETS_ENCRYPTION_KEY_PREVIOUS` |
| `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` / `GMAIL_REDIRECT_URI` | _(unset)_ | Fallback for the Google OAuth client; normally set in Settings → Gmail (UI values win) — see [docs/gmail-setup.md](docs/gmail-setup.md) |

Alembic migrations run automatically on server startup. AI features require [Ollama](https://ollama.com/) or a compatible provider. See `.env.example` for all options.

## Using a queueing proxy in front of the model server

A model server that holds one large model at a time (LM Studio) swaps models the moment another app asks for one, and the request that was running fails with `400 {"error":"Model unloaded."}`. A queueing proxy such as [llm-turnstile](https://github.com/s3ntin3l8/llm-turnstile) takes the requests of all apps, loads the right model between them and answers a temporary problem with `503` and `Retry-After`. It is optional; without it nothing changes.

- **What changes:** the endpoint's base URL (the proxy's, with or without `/v1`) and its API key, in Settings → AI. Sanctuary only calls the paths such a proxy serves (`/v1/models`, `/v1/chat/completions`, `/v1/embeddings`); the Ollama probe's `404` on `/api/tags` is expected.
- **Waiting counts as reading:** a request may wait in the proxy's queue before the first byte arrives, so that time counts towards `AI_READ_TIMEOUT` (default 600 s) and, for OCR, towards `CHANDRA_DOCUMENT_DEADLINE_SECONDS`. Raise them if the queue is long.
- **Retries:** an OCR page whose model was unloaded under it (`400` with LM Studio's "Model unloaded" / "Failed to load model" text) is read again, like a `5xx`; a `503` with a numeric `Retry-After` is waited out for at least that long (at most 60 s). A proxy `503` with code `backend_unavailable` (the model server is off) is handled like a connection error.
- **The GPU gate** (`model_gate`) may stay on; behind the proxy it is only redundant.
- **Priority:** set `AI_PRIORITY_HEADER=X-Turnstile-Priority` so that the chat answer and the slicing review a person waits for go ahead of background reading. Everything else uses the proxy's configured default for the app.

## Connecting an agent (MCP)

Sanctuary exposes a [Model Context Protocol](https://modelcontextprotocol.io) endpoint at `/mcp`, so an external AI agent (Claude Code, Claude Desktop, …) can read your cases directly instead of you pasting files into a chat.

1. Open **Settings → Agent access** and create a token. Choose **all cases** (including ones created later) or specific cases, and **read-only** or **read & write**. The secret is shown once.
2. Add the server, e.g. for Claude Code:

   ```bash
   claude mcp add --transport http sanctuary https://<your-host>/mcp \
     --header "Authorization: Bearer sct_…"
   ```

   Clients that cannot send a static header can use the `mcp-remote` bridge: `npx mcp-remote https://<your-host>/mcp --header "Authorization: Bearer sct_…"`.
3. Ask the agent to work with your cases: it can list cases, read overviews, documents (with AI summaries and key passages), the Truth Map, timeline, deadlines and costs, search by keyword or meaning, check how every document of a case is filed and processed in one paged list (`list_document_status`: proceeding, role, processing state, open review reasons; no text), check a case for filing, processing and cost problems in one call (`check_case`: failed or unfinished processing, held PDFs, suspicious filing or dates, OCR problems, duplicate, missing or misfiled costs; hints to verify, not errors), and fetch a document's original file (size-limited by `MCP_MAX_DOWNLOAD_MB`, audited).

With a **read & write** token the agent can also annotate (reactions, pins), add claims and evidence to the Truth Map, create and update deadlines, and link documents. It can also upload a file (`upload_document`; capped by `MCP_MAX_UPLOAD_MB`, default 25) and, with an all-cases token, file items from your triage inbox into a case (`assign_to_case`). For documents that have a case but no court level it can pick the proceeding, for one document or a whole bundle, without ever changing the case or replacing a proceeding you chose by hand (`file_under_proceeding`). It can re-run processing for a document, one stage of it or a whole bundle (`retry_processing`; refused while a stage runs or while a PDF waits for your split decision), and suggest where a multi-page PDF should be split (`suggest_split`): the split review opens with those cuts and you confirm or change them. Everything an agent writes is attributed to you but tagged with the token that wrote it ("via agent · name" badge in the document view, Truth Map and deadlines) and recorded in the audit log.

Admins can review every user's tokens, revoke any of them, read what an agent changed, and switch MCP off for the whole instance under **Settings → Admin → Agent access**.

**Claude Desktop, claude.ai and other connector UIs** that cannot send a header sign in instead: add `https://<your-host>/mcp` as a custom connector, approve the request on Sanctuary's consent page (you pick all or specific cases and read-only or read & write), and the connector is connected. Access tokens last an hour and are refreshed automatically; the grant appears in **Settings → Agent access** (marked "via <client>") and can be revoked there at any time. Static tokens remain the way to connect CLIs.

Besides tools, the server offers **resources** (`sanctuary://case/{id}`, `…/truthmap`, `…/timeline`, `sanctuary://document/{id}`, and `sanctuary://document/{id}/original` for the stored file; markdown you can attach to the conversation, listing shows only cases the token may read) and **prompts** you can invoke from the client: `case_brief` (the three-bullet management summary), `review_document`, `deadline_check` and `draft_reply`. Prompts only tell the model what to read; they never contain case data themselves.

A token acts as you and can never see more than you can. Every call is rate limited per token and tokens can be revoked at any time.

**Network exposure:** `/mcp` is meant to sit behind your TLS reverse proxy like the rest of the app. It authenticates with a bearer token only (never cookies), so DNS-rebinding and cross-site request attacks gain nothing without the token itself; the SDK's Host-header allow-list is therefore disabled. To pin the endpoint to your public hostname anyway, set `MCP_ALLOWED_HOSTS=sanctuary.example.org` (comma-separated; other Hosts get 421). Keep tokens secret, prefer expiry, and revoke what you no longer use.

**Privacy:** the AI in Sanctuary itself runs locally, but an external agent does not. Case content that a tool returns is sent to whatever model that agent uses — if that is a cloud model, it leaves your machine. Prefer read-only tokens limited to the cases the agent needs.

## Screenshots and visual checks

One pinned Docker image ([visual-kit](https://github.com/s3ntin3l8/visual-kit)) renders everything visual against `make demo` (a throwaway, seeded instance with a fixed clock, so relative dates read the same on any day). The scenes are in [`visual/scenes.json`](visual/scenes.json); the image is pinned in [`visual/Dockerfile`](visual/Dockerfile).

```bash
make screenshots                       # the README set -> docs/screenshots (FORCE=1 the first time over hand-made files)
make screenshots-landing OUT=dir       # the landing-page set (dark, 1600x1000 @2x and 390x844 @3x, plus a loop)
make visual-check ROUTES=/triage       # before/after of the routes a change touches -> visual/.out/check/report/index.html
make screenshots-audit AUDIT=2026-11-frontend-ui-ux   # every route in every form factor, local evidence for an audit
```

`make visual-check` renders the merge base (a temporary worktree) and your working tree, diffs them, and reports axe violations, console errors, horizontal overflow and unnamed controls next to the pixel diff. The same check runs on pull requests that touch the UI (advisory; it comments the summary and uploads the report), narrowed to the scenes in the `visual-expect` marker plus a smoke set; without a marker it renders every scene. No check images are committed: the merge base decides every verdict, and the comment shows the changed shots with a link to the full report. A weekly workflow (`visual-refresh.yml`) re-renders the README screenshots and opens a pull request only when an image changed (a writer's `/refresh-screenshots` comment on a PR starts it on demand). Needs Docker.

## Seed Data

Populate the database with ~100 realistic documents, parent-child links, costs, and extracted entities:

```bash
make seed
```

## Design System

Tokens live in `frontend/src/styles/index.css` as CSS custom properties under `[data-theme='dark']` and `[data-theme='light']`, exposed to Tailwind through `@theme`. Dark is the default; the choice is persisted in `localStorage` (`site-theme`) and applied before first paint. The visual reference is `docs/design/`.

| Token | Role |
|---|---|
| `--bg`, `--rail`, `--panel`, `--card` | Surfaces, from the page background up to cards |
| `--ink`, `--muted` | Text, primary and secondary |
| `--accent`, `--tealink` | Actions and links |
| `--line` | Hairline borders |

## Database Schema

The database uses PostgreSQL with the following primary tables.

### Document Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `title` | String | Document filename/title |
| `content` | Text | Docling-converted content (Markdown) |
| `case_id` | String (FK) | Linked case (`_TRIAGE` for inbox) |
| `ingest_batch_id` | Integer (FK) | Parent `IngestBatch` |
| `parent_id` | Integer (FK) | Parent document (cover letter → enclosure nesting) |
| `proceeding_id` | Integer (FK) | Proceeding this document belongs to |
| `file_path` | String | Raw file storage path |
| `content_hash` | String | SHA-256 for dedup (not unique — same file can appear across cases) |
| `internal_id` | String | Human-readable doc ID (e.g., `ADV-024-A-0042`) |
| `originator_type` | Enum | `court / opposing / own / third_party / unknown` |
| `attributed_originator` | String | True author when routed via court (e.g., "Opposing counsel") |
| `court_relay` | Boolean | True if document is a pass-through cover letter |
| `role` | Enum | `cover_letter / enclosure / standalone` |
| `document_type` | Enum | `ruling / motion / statement / annex / relay / correspondence / report / invoice / other` |
| `significance_tier` | Enum | `critical / significant / informational / administrative` |
| `thread_open` | Boolean | True when waiting for a response from the other side |
| `sender` | String | Extracted sender email/name |
| `received_date` | DateTime | When document was received |
| `issued_date` | DateTime | Document date (from content) |
| `ingest_date` | DateTime | Import timestamp |
| `needs_review` | Boolean | Triage flag |
| `review_reasons` | JSON | List of review trigger codes |
| `pipeline_state` | Enum | `pending / running / completed / failed / partial` |
| `pipeline_stages` | JSON | Per-stage status dict (`extract`, `metadata`, `enrich`, …) |
| `ai_summary` | JSON | `{legal_significance, required_action, financial_impact}` |
| `ai_summary_status` | String | `pending / generated / failed / approved` |
| `ai_summary_created_at` | DateTime | Summary generation time |
| `ai_summary_approved_at` | DateTime | Human approval timestamp |
| `key_passages` | JSON | AI-highlighted passages `[{text, rationale, span, kind}]` |
| `cost_delta` | JSON | Financial impact `{amount, direction, description}` |
| `cost_candidates` | JSON | Regex-extracted cost candidates (pre-AI) |
| `extraction_confidence` | JSON | `{sender: high, date: medium, …}` |
| `meta` | JSON | Page counts, headings, chunking info |

### Case Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | String | Internal lead ID (e.g., `ADV-024-A`) — shown everywhere |
| `title` | String | Case title |
| `status` | Enum | `intake / discovery / pre_trial / trial / post_trial / closed` |
| `jurisdiction` | Enum | `de / uk / us / other` |
| `ingest_date` | DateTime | Creation timestamp |
| `closed_at` | DateTime | Closure timestamp |
| `is_draft` | Boolean | Draft case not yet active |
| `ai_brief` | JSON | Living AI brief `{status_line, key_risks, open_threads, recent_development}` |
| `ai_brief_updated_at` | DateTime | When brief was last regenerated |
| `parties` | JSON | Known actors and their roles |
| `total_cost_exposure` | Integer | Total cost in cents (sum of `LegalCost` rows) |

Per-court Aktenzeichen live on `Proceeding.az_court` — one case has one proceeding per court level.

### Proceeding Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `case_id` | String (FK) | Owning case |
| `court_name` | String | e.g., "Amtsgericht Hamburg" |
| `court_level` | Enum | `ag / lg / olg / bgh / other` |
| `az_court` | String | Court docket number e.g. `003 F 426/25` |
| `subject_matter` | String | e.g., "§ 1671 BGB, Sorgerecht" |
| `status` | Enum | `active / closed` |
| `started_at` / `ended_at` | DateTime | Proceeding timeline |

### IngestBatch Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `source_type` | Enum | `email / scan / manual` |
| `received_at` | DateTime | Email date or file mtime |
| `sender_email` | String | Email `From:` header |
| `subject` | String | Email subject or scan filename |
| `message_id` | String | RFC5322 Message-Id for dedup |
| `raw_source_path` | String | Path to archived original |
| `case_id` | String (FK) | Confirmed case assignment |
| `proceeding_id` | Integer (FK) | Confirmed proceeding |
| `status` | Enum | `pending / processing / completed / failed / awaiting_slicing` |
| `source_hash` | String | Source-level dedup hash |

### DocumentRelationship Fields

| Field | Type | Description |
|-------|------|-------------|
| `from_document_id` | Integer (FK) | Source document |
| `to_document_id` | Integer (FK) | Target document |
| `relationship_type` | Enum | `replies_to / references / attaches_as_proof / supersedes / cited_by` |
| `confidence` | Enum | `ai_detected / user_confirmed / user_created` |
| `notes` | Text | Optional annotation |

### ActionItem Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `case_id` | String (FK) | Owning case |
| `proceeding_id` | Integer (FK) | Owning proceeding |
| `source_document_id` | Integer (FK) | Document that contained this deadline |
| `title` | String | e.g., "Stellungnahme zu Klageerwiderung" |
| `action_type` | Enum | `deadline / court_date / response_required / filing_required` |
| `due_date` | DateTime | Deadline date |
| `status` | Enum | `open / completed / dismissed` |
| `location` | String | Court room (for court_date type) |

### Claim / ClaimEvidence Fields

| Table | Key Fields |
|-------|-----------|
| `Claim` | `id`, `case_id`, `proceeding_id`, `source_document_id`, `claim_type` (`factual/legal/procedural`), `status` (`asserted/contested/refuted/established`), `title`, `description` |
| `ClaimEvidence` | `id`, `claim_id`, `document_id`, `role` (`supports/contests/refutes/cites_as_proof`), `excerpt`, `confidence` |

### UserReaction Fields

| Field | Type | Description |
|-------|------|-------------|
| `document_id` | Integer (FK) | Reacted-to document |
| `reaction_type` | Enum | `lies / true / needs_proof / precedent` |
| `note` | Text | Optional free-text annotation |

### Entity Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `case_id` | String (FK) | Link to case |
| `type` | Enum | `person / organization / date / financial / legal_category / court / law_firm / citation` |
| `name` | String | Entity name |
| `source_document_id` | Integer (FK) | Source document |
| `extra_data` | JSON | Confidence, positions, context |

### LegalCost Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `case_id` | String (FK) | Link to case |
| `proceeding_id` | Integer (FK) | Link to proceeding |
| `category` | Enum | `gerichtskosten / anwaltskosten / anwaltskosten_gegner / sachverstaendiger / vorschuss / vollstreckung / auslagen / sonstiges` |
| `status` | Enum | `offen / bezahlt / erstattet / teilweise / strittig` |
| `title` | String | e.g., "Verfahrensgebühr 1. Instanz" |
| `rvg_position` | String | Statutory position (e.g., "Nr. 3100 VV RVG") |
| `amount_net` | Float | Net amount in EUR |
| `vat_rate` | Float | VAT rate (0.19 for lawyer, 0.0 for court) |
| `amount_gross` | Float | Gross amount (net + VAT) |
| `amount_paid` | Float | Amount paid |
| `amount_reimbursed` | Float | Amount reimbursed under §91 ZPO |
| `streitwert` | Float | Value in dispute |
| `gebuehren_faktor` | Float | RVG factor (e.g., 1.3) |
| `is_reimbursable` | Boolean | Reimbursable under §91 ZPO |
| `issued_at` | DateTime | Invoice date |
| `due_at` | DateTime | Payment due date |

### Conversation / Message Fields

| Table | Key Fields |
|-------|-----------|
| `Conversation` | `id`, `scope_type` (`case/document/global`), `scope_id`, `title`, `created_at` |
| `ConversationMessage` | `id`, `conversation_id`, `role` (`user/assistant`), `content`, `citations` (JSON), `created_at` |

### User Settings

| Field | Description |
|-------|-------------|
| `user_id` | User identifier (default: `single_user`) |
| `settings_json` | Theme, active proceeding per case, dashboard default view, AI model overrides |

### Enums

| Enum | Values |
|------|--------|
| `CaseStatus` | `intake, discovery, pre_trial, trial, post_trial, closed` |
| `OriginatorType` | `court, opposing, own, third_party, unknown` |
| `DocumentRole` | `cover_letter, enclosure, standalone` |
| `DocumentType` | `ruling, motion, statement, annex, relay, correspondence, report, invoice, other` |
| `SignificanceTier` | `critical, significant, informational, administrative` |
| `PipelineState` | `pending, running, completed, failed, partial` |
| `PipelineStage` | `extract, metadata, proceeding_analysis, batch_analysis, enrich, relationships, claims, entities, embeddings` |
| `IngestBatchSourceType` | `email, scan, manual` |
| `IngestBatchStatus` | `pending, processing, completed, failed, awaiting_slicing` |
| `RelationshipType` | `replies_to, references, attaches_as_proof, supersedes, cited_by` |
| `ActionItemType` | `deadline, court_date, response_required, filing_required` |
| `EntityType` | `person, organization, date, financial, legal_category, court, law_firm, citation` |
| `CostCategory` | `gerichtskosten, anwaltskosten, anwaltskosten_gegner, sachverstaendiger, vorschuss, vollstreckung, auslagen, sonstiges` |
| `CostStatus` | `offen, bezahlt, erstattet, teilweise, strittig` |
| `ClaimStatus` | `asserted, contested, refuted, established` |
| `UserReactionType` | `lies, true, needs_proof, precedent` |

### Vector Search

Embeddings live as `pgvector` columns directly on `document_chunks.embedding` and
`claims.embedding` — no separate vector table:

```python
embedding: Mapped[list[float] | None] = mapped_column(Vector(), nullable=True)
```

The ORM type is unsized; the dimension lives in the database column, set at migration time
from `AI_EMBED_DIM` (default 768) and changed by Settings → AI → Rebuild Index. KNN queries use pgvector's `<->` (L2 distance) operator, HNSW-indexed.

### User Settings Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | Integer | Primary key |
| `user_id` | String | User identifier (default: "single_user") |
| `settings_json` | JSON | Theme, sidebar state, dashboard config, last-visited timestamps |
| `updated_at` | DateTime | Last update timestamp |

## License

Copyright (C) 2025-2026 Björn Hansen

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. See [LICENSE](LICENSE).
