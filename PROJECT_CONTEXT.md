# Bank Statement Analyzer - Complete Project Context

## 1. What this project is

Bank Statement Analyzer is a multi-tenant financial intelligence application that turns password-protected bank-statement PDFs into validated, searchable transactions, financial analytics, AI insights, and natural-language answers.

Its core value is **trustworthy financial data before AI convenience**. The application does not treat an OCR or LLM response as financial truth by default: it validates dates, debit/credit direction, balances, totals, page coverage, ownership, and persistence before presenting a successful result.

Primary users are individuals who want to understand their bank activity without manually entering transactions. The product supports statement upload, transaction review and correction, dashboards, analytics, conversational queries, and an in-app observability view.

## 2. Product capabilities

- Email/password authentication with JWT bearer tokens.
- Single and batch statement upload, including password-protected PDFs.
- Multi-bank extraction using a Mistral-first OCR workflow with vision fallbacks.
- Transaction normalization: dates, descriptions, debit, credit, balance, amount, and category.
- Deterministic validation of balances, statement totals, page coverage, and row integrity.
- Categorization using user corrections, rules, merchant intelligence, and LLM fallback.
- Dashboard, transaction table, filters, category editing, statement details, and analytics.
- Financial insight generation and anomaly-oriented summaries.
- Agentic RAG chat for structured financial questions and semantic merchant/description questions.
- Durable MongoDB chat memory for financial chat conversations.
- In-app observability for traces, stages, provider calls, tokens, estimated cost, fallbacks, and evaluation scores.

## 3. End-to-end user and data flow

```text
Sign up / log in
        |
        v
Upload a PDF and its password over an authenticated connection
        |
        v
Validate file type, PDF signature, size, page count, duplicate hash, and ownership
        |
        v
Decrypt PDF in memory; never persist the password
        |
        v
Classify document -> bank statement / credit-card bill / loan / EMI
        |
        v
Mistral OCR extracts tables and text
        |
        +--> Gemini Vision fallback --> Z.AI vision fallback --> conservative parser
        |
        v
Normalize rows into Date, Description, Debit, Credit, Balance
        |
        v
Validate page coverage, row evidence, statement totals, and running balances
        |
        +--> needs_review: stop before categorization, Mongo persistence, or vector indexing
        |
        v
Categorize valid transactions
        |
        v
Persist Upload + Transaction records in MongoDB; create a durable ProcessingJob
        |
        +--> Background worker: insights + embeddings/Pinecone + status checkpoints
        |
        v
Dashboard / analytics / corrections / chat / observability
```

The synchronous hot path returns extracted and categorized data for the UI. Enrichment is tracked separately, so insight or vector failures are visible as a stage failure instead of being reported as a false full success.

## 4. Technology stack and why it was chosen

| Area | Technology | Reason for the choice |
| --- | --- | --- |
| Frontend | React 18, Vite, React Router, Tailwind CSS, Axios, Recharts, Framer Motion | Fast SPA iteration, responsive finance UI, charts, and explicit API boundaries. |
| API | FastAPI + Pydantic | Async Python APIs, request validation, typed contracts, and natural fit with the AI pipeline. |
| Document processing | PyMuPDF, pypdf/pdfplumber, Mistral OCR | In-memory PDF handling plus hosted OCR that can understand statement tables and scanned documents. |
| Orchestration | LangGraph, LangChain | State-machine style extraction/insight workflows, tool-using insight agent, and provider-independent LLM calls. |
| Primary database | MongoDB with Motor and Beanie | Flexible statement/transaction records, user-scoped documents, async access, and operational trace storage. |
| Vector search | Pinecone | Semantic retrieval for merchant or vague-description questions in the RAG chat. |
| LLM providers | Mistral, Gemini, Groq, Z.AI | Provider specialization and fallback instead of dependence on one vendor. |
| Observability | Custom Mongo trace store + OpenTelemetry + optional Langfuse | In-app operational view plus exportable vendor-neutral traces and scores. |
| Test/E2E | pytest, browser E2E agent, Playwright/Chrome DevTools checks | Deterministic backend checks plus real user-flow verification. |

## 5. Statement extraction and validation

### Extraction strategy

1. The upload endpoint rejects non-PDF files, invalid PDF bytes, oversized documents, excessive page counts, duplicate uploads, and unauthenticated requests before a paid provider call.
2. A supplied password decrypts the PDF in memory only. It is never stored in MongoDB, logs, observability traces, or prompts.
3. The extractor identifies the document type and uses a specialized path where appropriate.
4. The primary extractor is the configurable Mistral OCR model (`mistral-ocr-4-1` by default). It extracts visible statement tables and preserves the first-page column layout for continuation pages.
5. If primary extraction is unavailable or invalid, the workflow tries Gemini Vision, then Z.AI vision. The final fallback is conservative deterministic PDF/text parsing; it does not invent rows.

### Why there is a validation layer

OCR can make plausible mistakes: omit a continuation-page row, read narration digits as money, swap columns, or lose a header. In finance, a plausible wrong answer is worse than a review-required result.

The validation layer therefore checks, where statement evidence exists:

- page coverage and transaction count;
- row shape and recognizable amount columns;
- debit/credit exclusivity;
- running-balance reconciliation;
- opening/closing balance and printed debit/credit totals;
- duplicate preservation, so two genuine identical payments are not silently removed.

If the evidence is inconsistent, the upload is marked `needs_review`. The pipeline does not continue to categorization, MongoDB transaction persistence, or Pinecone indexing. This is a fail-closed design decision.

### Financial precision

Core transaction values use Python `Decimal` and MongoDB `Decimal128`, with paise-quantized processing. This avoids binary floating-point drift in persisted monetary values and validation. API responses are converted to JSON numbers at the boundary. Some legacy insight-agent helper functions still aggregate with `float`; accounting-grade production hardening should convert those helpers to `Decimal` or integer minor units as well.

## 6. Privacy and security model

- Authentication is required for statements, transactions, analytics, chat, corrections, logs, and observability data.
- Every user-owned query is scoped by `user_id`; a user cannot request another user's statement, trace, or chat conversation.
- PDFs are decrypted in memory; PDF passwords are not stored.
- Transaction descriptions are masked before categorization, insights, and text LLM stages. Phone numbers, account numbers, UPI identifiers, emails, and HDFC-style UPI narrations are redacted.
- A vetted public merchant label may be extracted locally before masking. This keeps useful merchant context for categorization without sending a personal UPI identity to an LLM.
- OCR document masking is configurable. `OCR_MASK_PII_BEFORE_SEND=false` is the current default because visual redaction can harm statement-table accuracy; privacy-first deployments should enable masking where extraction quality permits it. Image-only documents fail closed unless unredacted OCR is explicitly approved.
- Observability stores safe metadata, counts, timings, model identifiers, and sanitized error types - not PDF passwords, API keys, raw prompts, or raw transaction descriptions.
- User account purge deletes MongoDB transactions, uploads, chat records, and associated vector namespaces.

## 7. Categorization design

Categorization is intentionally layered, ordered from the most deterministic and cheapest method to the least deterministic:

```text
User correction history
      -> deterministic financial rules
      -> merchant intelligence
      -> bounded batch LLM categorization
      -> safe fallback category (for example, Other)
```

User corrections are the long-term learning mechanism. When a user corrects a category, the system stores a user-scoped correction rule based on a normalized merchant identity and can apply it to later matching transactions. Corrections are loaded once per job rather than queried separately for every transaction, avoiding an N+1 database pattern.

LLM categorization receives masked descriptions plus safe merchant labels, direction, amount, and other non-sensitive context. Its output is structured and does not modify extracted monetary values. The target is useful assistive categorization, not unsupported certainty; users retain the ability to correct categories.

## 8. Insights and analytics

The financial analyst uses deterministic tools for category totals, income versus expense, monthly trends, savings rate, and simple anomaly detection. LangGraph's ReAct agent is used to coordinate those tools and produce a narrative, followed by a structured-output validation step.

If the insight LLM is unavailable, the application returns a deterministic fallback summary containing income, expenses, net cash flow, largest spending category, and an explicit notice that AI narrative generation was unavailable. This ensures that useful numerical results do not depend on one provider.

## 9. Data architecture

### MongoDB is the system of record

Key collections and their responsibilities:

| Collection/model | Purpose |
| --- | --- |
| `users` / `User` | Identity, password hash, account status, timestamps. |
| `uploads` / `Upload` | Statement metadata, hash, processing status, review state, enrichment state, and insights. |
| `transactions` / `Transaction` | Canonical ledger rows: date, description, debit, credit, amount, balance-related data, category, upload ID, and user ID. |
| `corrections` / `Correction` | User-specific merchant/category learning rules. |
| `processing_jobs` / `ProcessingJob` | Durable enrichment work, attempts, lease, checkpoints, retry state, and errors. |
| `chat_conversations` / `ChatConversation` | Durable, user-scoped financial-chat conversation metadata. |
| `chat_messages` / `ChatMessage` | Ordered user/assistant messages with atomic sequence numbers. |
| `observability_traces` / `ObservabilityTrace` | Safe execution events, provider calls, costs, token counts, and evaluation scores. |

### Pinecone is a retrieval index, not financial truth

Pinecone contains embeddings and transaction metadata for semantic retrieval. It helps answer questions such as: "Which payments might be related to my birthday gift for Priya?" when exact categories or filters are insufficient.

MongoDB remains authoritative for ledger data, numerical totals, exact filters, categories, dashboards, and corrections. A vector hit is always treated as retrieval evidence; it must not replace the canonical MongoDB transaction or deterministic calculation.

This separation is deliberate: a normal database is superior for exact amount/date/category queries, while a vector index is useful only for fuzzy semantic matching. Pinecone should be removed if semantic retrieval is not a product requirement; it should never be retained merely because the project uses RAG.

## 10. Durable post-processing and scalability

After valid extraction, the app first persists the upload and transactions, then creates a MongoDB-backed `ProcessingJob`. A worker atomically claims a job with a lease, records per-stage checkpoints, retries bounded failures with backoff, and can safely run in a separate process.

```text
Web API -> MongoDB transaction persistence -> ProcessingJob queued
                                           -> Worker claim with lease
                                           -> Insights
                                           -> Vector indexing
                                           -> completed / warnings / failed
```

For local development, an embedded worker can run inside the web process. For production, it should be disabled on the web service and run as one or more dedicated worker services using the same MongoDB. This allows horizontal web scaling without losing enrichment work when one web instance restarts.

Scalability controls are configuration-driven:

- OCR and LLM timeouts;
- bounded OCR retries;
- LLM batch size and concurrent batches;
- model-provider timeout and fallback routing;
- job lease duration, retry count, retry backoff, and polling interval.

## 11. LLM and OCR routing

The application uses hosted APIs; no local model is required.

| Workload | Primary | Fallbacks | Rationale |
| --- | --- | --- | --- |
| PDF OCR and table extraction | Mistral OCR | Gemini Vision -> Z.AI vision -> deterministic parser | OCR/table quality first, then independent vision providers. |
| Structured extraction/categorization/insights | Gemini Flash | Groq GPT-OSS-20B -> Z.AI GLM-4.7-Flash | Structured-output capability with provider failover. |
| Chat/RAG plan and response | Groq GPT-OSS-20B | Gemini Flash -> Z.AI GLM-4.7-Flash | Low-latency text route with independent provider fallback. |
| Embeddings | Gemini `models/gemini-embedding-001` | No configured alternative in current code | Produces Pinecone query/document vectors. |

The provider router activates only providers with valid configured keys. It sets retries to zero at the provider wrapper layer so the workflow owns failure behavior and can record fallback events clearly.

## 12. Agentic RAG architecture

The financial chat pipeline is:

```text
User question
   -> query validation
   -> plan (deterministic fast path where possible; LLM structured plan otherwise)
   -> hybrid retrieval (MongoDB + Pinecone, source failures isolated)
   -> reranking (keyword, recency, category, amount, semantic signals)
   -> financial context builder (totals, trends, categories, anomalies)
   -> context validation
   -> grounded structured response
   -> online RAG evaluation + trace persistence
```

Important routing rules:

- Exact category, date, total, and list questions should use MongoDB and deterministic aggregation.
- Merchant or vague description questions may use semantic retrieval in addition to MongoDB.
- Vector search is not used for category totals because approximate recall is unacceptable for accounting answers.
- A response is blocked with a clear "no matching transactions" result if validated context has no rows.

### Chat memory

Financial chat memory is stored in MongoDB, not a Python dictionary. The `/chat` endpoint creates or resolves a user-owned `conversation_id`, loads the most recent 20 messages from MongoDB, passes that bounded context to RAG, then appends the new user and assistant messages with atomic ordering. Browser local storage is only a UI cache; the backend is the source of truth.

Redis is a future optimization, not the durable store: it can cache recent context or rate limits, while MongoDB retains long-term conversation history and auditability.

## 13. Observability and evaluation

### In-app observability

The authenticated `/observability` UI is a user-scoped flight recorder. It shows:

- executions and route/status/latency;
- workflow stages such as OCR, validation, categorization, insights, vector indexing, and RAG stages;
- provider/model calls, token availability, estimated cost, latency, errors, and fallback usage;
- deterministic Part 1 evaluation scores;
- RAG-specific summaries and trace detail;
- request and trace IDs for correlating an issue end to end.

The backend injects `X-Request-ID`, `X-Trace-ID`, and process-time headers. A trace document is asynchronously persisted to MongoDB so instrumentation does not add a synchronous database round trip to the user response path.

### OpenTelemetry and Langfuse

OpenTelemetry is the instrumentation standard: it creates spans for HTTP work, workflow stages, and model calls. Langfuse is an optional OTLP destination and score-ingestion target. MongoDB remains the in-app operational data source even when Langfuse is unavailable.

Langfuse credentials are server-only environment variables (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL`). The dashboard URL is optional and is only used as a UI link.

### Evaluation philosophy

Part 1 evaluation focuses on statement processing correctness:

- extraction consistency;
- totals and running-balance checks;
- debit/credit integrity;
- categorization invariants (categorization cannot alter money);
- required-stage completion;
- MongoDB tenant/count/amount checks;
- vector readback integrity;
- insight schema checks.

RAG evaluation records online pipeline integrity such as retrieval availability, source errors, reranking, response parsing, and grounding-related checks. Offline relevance/faithfulness evaluation still needs a curated, human-verified benchmark dataset of questions, expected transactions, and expected answers.

## 14. API surface

Important authenticated endpoints:

- `POST /process-statement/` and `POST /process-multiple-statements/`
- `GET /statements/`, `GET /statement/{upload_id}`, `GET /background-status/{upload_id}`
- `GET /api/transactions/filtered`, `PUT /api/transactions/{transaction_id}/category`, `POST /correct-transaction/`
- `GET /api/dashboard/stats`, `GET /api/analytics/by-category`, `GET /api/analytics/by-date`
- `POST /chat`
- `GET /observability/*` and `GET /observability/rag/*`
- `DELETE /statement/{upload_id}` and `DELETE /api/account/purge`

Authentication routes are mounted under `/auth`. Investment-assistant routes are separately mounted under `/investment` and are optional because they rely on Groww/MCP configuration.

## 15. Testing and quality signals

The backend test suite covers extraction validation, Decimal handling, provider routing, post-processing, user-isolated observability, RAG evaluation, safe merchant masking, and durable chat memory. The most recent local verification for this project recorded **56 passing backend tests**, successful Python compilation, clean frontend lint, and a successful Vite production build.

The repository also includes `backend/e2e_agent.py`, a LangChain-driven browser test agent. It checks public authentication, protected-route behavior, dashboard pages, upload validation, processing state, persistence, filters/corrections, chat, logout, and browser evidence. Full E2E tests must use a dedicated test account and redacted fixture PDFs only.

## 16. Deployment architecture

| Component | Platform | Responsibility |
| --- | --- | --- |
| Frontend | Vercel, Vite root `frontend/` | React SPA, production build output `dist`, `VITE_API_URL` points to backend. |
| Backend | Render | FastAPI, database access, OCR/LLM calls, optional dedicated job worker. |
| Data | Managed MongoDB + Pinecone | Canonical data, jobs, traces, and semantic retrieval. |
| Observability | In-app Mongo dashboard + optional Langfuse | Safe operational debugging and external trace export. |

Current operational note: source commit `4fa542f` contains durable Mongo chat memory, but a browser check found the Vercel production URL still serving an older frontend bundle that posts legacy `chat_history` instead of `conversation_id`. The Render backend returned `conversation_id`, indicating backend code was deployed. The Vercel project must be redeployed from `main` before the live UI can use server-owned chat memory.

## 17. Key trade-offs and why they are defensible

| Decision | Trade-off | Why it is appropriate |
| --- | --- | --- |
| Fail closed on inconsistent extraction | More `needs_review` outcomes and less apparent automation | Prevents incorrect financial data from being persisted or analyzed as truth. |
| MongoDB + Pinecone | Operational cost and duplicate indexing | Mongo is exact financial truth; Pinecone is limited to semantic retrieval where it provides distinct value. |
| Multiple hosted providers | More configuration and observability complexity | Reduces outage/quota risk and allows workload-specific models. |
| Deterministic-first categorization | Some ambiguous rows remain imperfect | Lowers latency/cost and makes repeatable decisions; users can correct residual errors. |
| Bounded chat context | Older chat turns are not always in the LLM prompt | Controls token cost/latency while preserving the full durable record in MongoDB. |
| Asynchronous enrichment | Some UI data can be ready before insights/vectors | Transactions are more important than optional enrichments; stage status makes the distinction explicit. |
| Content-free telemetry | Less forensic text in traces | Protects financial privacy while retaining enough metadata to debug route, provider, timing, fallback, and stage failures. |

## 18. Known limitations and next production priorities

1. Deploy the latest frontend bundle to Vercel so the live chat sends and retains `conversation_id`.
2. Run post-processing as a dedicated worker service in production; do not depend on an embedded web-process worker at high scale.
3. Add unique constraints/idempotency keys for request retries and transaction fingerprints.
4. Move remaining insight helper calculations from `float` to `Decimal` or integer minor units.
5. Add rate limiting, malware/content scanning, strict secret management, encryption-at-rest verification, retention/TTL policies, and audit events.
6. Add provider health state, circuit breakers, quota-aware routing, jittered retries, and alerts for fallback rate, queue age, p95 latency, and failed validation.
7. Build a curated offline RAG benchmark with manually verified answers to measure retrieval recall, answer faithfulness, and numerical correctness.
8. Add an administrator-only aggregate observability view with access control; keep end-user traces isolated.

## 19. Interview-ready project explanation

### 60-second version

"I built an AI-powered bank statement analyzer that converts password-protected PDFs into validated, categorized transactions and financial insights. The key design principle was that OCR and LLM output cannot be treated as financial truth. I use a Mistral-first extraction pipeline with independent vision fallbacks, then validate balances, totals, debit/credit direction, and page coverage before any transaction can be stored. MongoDB is the ledger source of truth; Pinecone is used only for semantic retrieval in the chat experience. I added provider fallbacks, durable background processing, Mongo-backed chat memory, and an in-app observability layer that records stage timing, model calls, tokens, cost, fallbacks, and evaluation results without retaining sensitive prompts."

### Strong architecture answers

**Why both MongoDB and Pinecone?**  MongoDB answers exact financial questions - dates, totals, categories, transactions, ownership, corrections, and dashboards. Pinecone is only for vague merchant/description questions where semantic similarity helps. MongoDB remains the authority, and vectors never determine money totals.

**How do you prevent OCR from corrupting financial data?**  I do not trust an OCR success flag. I verify page coverage, expected columns, debit/credit exclusivity, running balance, printed totals, and transaction counts. If evidence disagrees, the upload becomes `needs_review` and is blocked from categorization and storage.

**How do you scale it?**  The web API persists canonical transactions first and creates a MongoDB processing job. Dedicated workers atomically claim lease-based jobs, checkpoint stages, retry failures, and run independently from web replicas. Provider concurrency and batches are configuration-driven.

**How do you debug one user's production issue?**  Each request has request and trace IDs. The trace contains user-scoped, redacted events for the upload, OCR, validation, categorization, insight/vector stages, providers, fallbacks, token/cost data, and evaluation scores. I can follow that trace without exposing another user's data or raw financial prompt.

**How do you evaluate the system?**  Statement processing is measured by deterministic financial invariants and persistence/readback checks. RAG is measured online through retrieval/stage integrity and should be measured offline through a curated, human-verified question-answer benchmark.

## 20. Source-of-truth files

- `backend/app/main.py` - FastAPI routes, request tracing, upload flow, chat, and account purge.
- `backend/app/smart_extractor.py` - document classification, OCR, parsing, validation gates, and fallbacks.
- `backend/app/extraction_validation.py` - financial extraction validation.
- `backend/app/agent_categorization.py` - correction/rule/merchant/LLM categorization.
- `backend/app/agent_analyst.py` - insight tools and narrative generation.
- `backend/app/agentic_rag.py` - planning, hybrid retrieval, reranking, context, and response generation.
- `backend/app/chat_memory.py` - durable MongoDB conversation memory.
- `backend/app/post_processing.py` and `backend/app/worker.py` - durable enrichment jobs.
- `backend/app/observability.py`, `telemetry.py`, and `observability_router.py` - in-app traces, OpenTelemetry, and Langfuse export.
- `backend/app/models.py` - Beanie/MongoDB data models.
- `backend/e2e_agent.py` - application-specific browser E2E agent.
- `frontend/src/` - user interface, API client, chat session cache, dashboards, upload, analytics, and observability screens.

---

This document describes the source implementation as of commit `4fa542f` (`feat: persist financial chat memory in MongoDB`). It intentionally distinguishes implemented behavior from future production hardening so an agent or interviewer can reason about the system accurately.
