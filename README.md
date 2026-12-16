# Financial Statement Analyzer

[![Live Demo](https://img.shields.io/badge/Live%20Demo-bank--statement--analyzer.two.vercel.app-brightgreen?style=for-the-badge)](https://bank-statement-analyzer-two.vercel.app/)
[![GitHub](https://img.shields.io/badge/GitHub-Repository-181717?style=for-the-badge&logo=github)](https://github.com/praneeth-7606/Complete_Bank_Statement_Code)

An AI-powered financial workspace that converts bank-statement PDFs into searchable, categorized transactions and actionable insights. It contains a React/Vite frontend and a FastAPI/MongoDB backend.

## Features

- Email/password authentication.
- Single and batch PDF uploads, including protected PDFs.
- File type, size, page-count, ownership, and duplicate-hash validation.
- Multi-bank statement extraction, transaction normalization, balance verification, and decimal-safe totals.
- Rule-based, merchant-based, correction-history, and AI transaction categorization.
- Dashboards for balances, income, expenses, categories, trends, and recent transactions.
- Filtering, category corrections, statement details, deletion, and live processing logs.
- Natural-language chat using MongoDB filters, Pinecone semantic search, reranking, aggregation, and RAG.
- Financial insights, anomaly detection, and optional Groww investment assistance.

## End-to-end workflow

```text
Sign up / log in
      ↓
Upload PDF with bearer token
      ↓
Validate file, limits, ownership, and duplicate hash
      ↓
Mistral OCR extracts text and tables
      ↓ (if OCR fails or output is invalid)
Gemini Vision extracts the statement as fallback
      ↓
Normalize dates, debits, credits, balances, and descriptions
      ↓
Rules + merchant patterns + correction history classify transactions
      ↓ (for unresolved batches)
Gemini Flash categorizes; Groq GPT-OSS-20B is the text-call fallback
      ↓
Calculate decimal-safe totals and verify balances
      ↓
Save upload, job, and transactions in MongoDB
      ↓
Generate embeddings and index transactions in Pinecone
      ↓
Serve dashboard, analytics, insights, and authenticated chat
```

## Hosted AI provider order

The project uses hosted APIs and does not require local LLMs:

1. **Mistral OCR** — primary PDF OCR and table extraction.
2. **Gemini Flash** — vision fallback, structuring, categorization, insights, RAG planning, and chat.
3. **Groq GPT-OSS-20B** — automatic Gemini fallback for text and tool-calling workloads through Groq's OpenAI-compatible API.

Only providers with configured keys are enabled. Structured responses are validated before persistence. If all AI providers fail, deterministic processing continues where possible and unresolved categories are marked accordingly.

## Architecture

### Frontend

React 18, Vite, React Router, Axios bearer-token client, Recharts, Tailwind CSS, reusable layouts, dashboard components, upload screens, analytics, transaction management, chat, and investment views.

### Backend

FastAPI REST API, MongoDB with Beanie/Motor, Mistral SDK, Google/LangChain integrations, LangGraph workflows, Pinecone vector search, user-scoped resources, processing-job metadata, and optional Groww API/MCP integrations.

## Repository structure

```text
backend/app/main.py                    FastAPI app and REST routes
backend/app/smart_extractor.py         PDF validation, OCR, parsing, processing
backend/app/llm_provider.py            Gemini-first/Groq-fallback router
backend/app/agent_categorization.py    Rules, merchants, history, and AI categories
backend/app/agent_analyst.py           Financial insights and anomalies
backend/app/agentic_rag.py             Query planning, retrieval, reranking, answers
backend/app/vector_store_pinecone.py  Embeddings and Pinecone integration
backend/app/models.py                  MongoDB/Beanie models
backend/app/config.py                  Environment and startup validation
backend/tests/                         Backend unit tests
frontend/src/pages/                    Product screens
frontend/src/components/               Reusable UI components
frontend/src/services/api.js           Frontend API client
backend/app/observability.py            Request traces, LLM metrics, cost, and provider callbacks
backend/app/observability_router.py     Authenticated observability API for the dashboard
frontend/src/pages/Observability.jsx    In-app flight recorder dashboard
```

## Prerequisites

- Python 3.11+.
- Node.js 18+ and npm.
- MongoDB, local or hosted.
- Mistral and Gemini API keys.
- Groq API key for Gemini text-call failover.
- Pinecone API key and index for semantic RAG.

## Environment configuration

Copy `backend/.env.example` to `backend/.env` and fill in the secrets:

```env
MONGO_URI=mongodb://localhost:27017/financial
SECRET_KEY=use-a-random-secret-at-least-32-characters-long
MISTRAL_API_KEY=your_mistral_key
GEMINI_API_KEY=your_gemini_key
GROQ_API_KEY=your_groq_key
GEMINI_MODEL=gemini-3.8-flash
GROQ_MODEL=openai/gpt-oss-20b
GROQ_BASE_URL=https://api.groq.com/openai/v1
ZAI_API_KEY=your_zai_key
ZAI_MODEL=glm-4.7-flash
ZAI_VISION_MODEL=glm-4.6v-flash
ZAI_BASE_URL=https://api.z.ai/api/paas/v4
MISTRAL_OCR_MODEL=mistral-ocr-4-1
PINECONE_API_KEY=your_pinecone_key
PINECONE_ENVIRONMENT=us-east-1
PINECONE_INDEX_NAME=financial-transactions
```

Encryption, Groww credentials, upload limits, and other optional settings are documented in `backend/.env.example`. Never commit `backend/.env`, expose keys in frontend code, or print secrets in logs.

## Run locally

From `backend/`:

```powershell
uv sync
uv run uvicorn app.main:app --reload --port 8080
```

Post-processing jobs are durable in MongoDB. Local development consumes them
inside the web process by default. For production, set
`RUN_EMBEDDED_WORKER=false` on the web service and run this command in a
separate worker service using the same environment:

```powershell
uv run python -m app.worker
```

The worker atomically claims jobs with expiring leases, retries failures with
backoff, and handles shutdown without accepting another job. Multiple worker
instances can therefore process different uploads safely. On Render, configure
the worker's shutdown delay to cover the longest expected enrichment job (up to
300 seconds is supported).

From `frontend/` in a second terminal:

```powershell
npm install
npm run dev
```

The frontend normally runs at `http://localhost:5173` and the API at `http://localhost:8080`. Set the frontend API URL in `frontend/.env` when the backend is hosted elsewhere.

## Main API routes

Authentication: `POST /signup`, `POST /login`, `POST /refresh` (JSON body `{"refresh_token": "..."}`), `GET /me`, `POST /logout` (revokes previously issued access and refresh tokens).

Statements: `POST /process-statement/`, `POST /process-multiple-statements/`, `GET /statements/`, `GET /statement/{upload_id}`, `GET /background-status/{upload_id}`, `DELETE /statement/{upload_id}`, `GET /stream-logs/{upload_id}`.

Transactions and analytics: `GET /api/transactions/filtered`, `PUT /api/transactions/{transaction_id}/category`, `POST /correct-transaction/`, `GET /api/dashboard/stats`, `GET /api/analytics/by-category`, `GET /api/analytics/by-date`.

AI: `POST /chat`. Optional investment routes are mounted under the investment router for chat, history clearing, and memory statistics.

LLM routing: structured extraction/categorization uses Gemini Flash → Groq GPT-OSS-20B → Z.AI GLM-4.7-Flash. Chat/RAG uses Groq GPT-OSS-20B → Gemini Flash → Z.AI GLM-4.7-Flash. OCR uses the configured Mistral OCR 3-compatible model → Gemini Vision → Z.AI GLM-4.6V-Flash → conservative deterministic PDF text parsing.

All statement, transaction, analytics, chat, and log operations must be scoped to the authenticated user.

## In-app observability

Open **Observability** from the authenticated navigation to inspect the last hour, day, or week of activity. Each request receives an `X-Request-ID` and `X-Trace-ID`; the dashboard shows request latency/status, workflow events, OCR/RAG stages, provider/model calls, token usage, fallback calls, failures, and estimated USD cost. Traces are stored in the user-scoped `observability_traces` MongoDB collection and never include prompts, PDF passwords, API keys, or raw transaction descriptions.

The telemetry layer is intentionally fail-open: a MongoDB or instrumentation error is logged and does not fail statement processing or chat. Provider usage is shown as `unavailable` when an SDK does not return token metadata, and cost is an estimate based on the configured model pricing table. For production, add retention/TTL cleanup, centralized log shipping, alert thresholds, and an admin-only aggregate view rather than exposing other users' traces.

## Verification

```powershell
# Backend (tests default to in-memory MongoDB + dummy provider keys; no secrets needed)
cd backend
uv run python -m compileall -q app tests
uv run pytest -q tests

# Frontend
cd ../frontend
npm run lint
npm run build
```

Booting the real API still requires `MONGO_URI`, `SECRET_KEY`, and at least one
LLM provider key (`GEMINI_API_KEY`, `GROQ_API_KEY`, or `ZAI_API_KEY`); importing
`app.main` initializes the chat/RAG pipeline at startup. Set `APP_ENV=production`
on hosted deployments so CORS only allows the Vercel frontend origins.

Full API verification requires MongoDB and valid provider credentials. Expand coverage with authenticated API tests, OCR fixtures, provider-failure simulations, duplicate uploads, authorization-isolation tests, and upload-to-chat end-to-end tests.

## Application-specific E2E agent

`backend/e2e_agent.py` is a LangChain browser agent for the complete user journey: public authentication, protected-route behavior, dashboard and analytics rendering, PDF validation/upload, processing status, transaction filtering and correction, chat, and logout. Every browser action records its result, latency, and optional screenshot under `backend/e2e-artifacts/<run-id>/`.

```powershell
cd backend
$env:E2E_FIXTURE_DIR = "e2e-fixtures"
uv run python e2e_agent.py --base-url http://localhost:3001

# Provider-independent public smoke check
uv run python e2e_agent.py --base-url http://localhost:3001 --smoke-only
```

For authenticated coverage, use a dedicated test account and a redacted PDF fixture only:

```powershell
uv run python e2e_agent.py --base-url http://localhost:3001 --email $env:E2E_TEST_EMAIL --password $env:E2E_TEST_PASSWORD --statement .\e2e-fixtures\sample.pdf
```

The runner requires the `agent-browser` CLI and the hosted provider keys already described above. It must not be pointed at production accounts or real unredacted statements. For observability, enable LangSmith tracing in the runner environment (`LANGCHAIN_TRACING_V2=true`, `LANGCHAIN_API_KEY`, and `LANGCHAIN_PROJECT`) and instrument the application LLM wrapper with request IDs, provider/model, latency, token usage, fallback count, and estimated cost. Never record prompts containing raw account numbers or credentials.

The repository also runs the provider-independent smoke suite through `.github/workflows/e2e-smoke.yml` on pushes to `main` and pull requests.

## Production checklist

See the detailed [architecture review](docs/ARCHITECTURE_REVIEW.md) for the current workflow, E2E coverage, production risks, observability contract, and release gates.

- Use managed MongoDB with TLS, backups, indexes, and least-privilege credentials.
- Replace in-process background tasks with a durable Redis/Celery, queue, or MongoDB job-claim worker before high-volume deployment.
- Add provider timeouts, exponential backoff with jitter, circuit breakers, quota telemetry, and correlation IDs.
- Batch categorization and embeddings; cache repeated merchant classifications and chat results.
- Pin stable model IDs and validate every structured response.
- Re-embed all Pinecone vectors when changing embedding models or dimensions.
- Add rate limiting, PDF malware/content scanning, secret management, encryption, retention policies, and audit logs.
- Monitor OCR failures, fallback rate, queue age, latency, database/vector errors, and token usage.

Passwords and PDF passwords must never be logged or sent to LLM providers. Mask sensitive transaction fields before AI calls. AI output is advisory; deterministic calculations remain the source of truth for financial totals.

### Provider data-processing policy
- OCR providers (Mistral, Gemini/Z.AI fallback) receive the decrypted PDF by
  default (`OCR_MASK_PII_BEFORE_SEND=false`) because visual redaction strips
  counterparty names from UPI lines and degrades extraction. Set
  `OCR_MASK_PII_BEFORE_SEND=true` to redact phone/account/UPI/email spans
  pre-OCR instead (layout-preserving white redaction, fails safe to original).
- Descriptions sent to categorization/insights/chat LLM stages are always
  masked; amounts/dates never leave the deterministic pipeline except as
  aggregates. Money stays `Decimal` (paise-quantized) from save through
  aggregation — never binary float.
- Background persistence is idempotent per upload; job records carry honest
  per-stage status (`completed` only when transactions persisted). In-process
  tasks still do not survive restarts: boot marks stranded jobs `interrupted`
  (never completed), and high-volume production must move to the Redis/Celery
  (or Mongo job-claim) worker noted above. Batching knobs
  (`LLM_BATCH_SIZE`, `LLM_MAX_CONCURRENT_BATCHES`) scale via env only.

## License

Add the intended project license before public production distribution.
