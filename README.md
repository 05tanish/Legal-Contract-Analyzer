# ContractIQ — Legal Contract Intelligence & Indian Legal Research Platform

[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-18-61DAFB.svg?logo=react&logoColor=black)](https://react.dev)
[![TypeScript](https://img.shields.io/badge/TypeScript-5.6-3178C6.svg?logo=typescript&logoColor=white)](https://www.typescriptlang.org)
[![LangGraph](https://img.shields.io/badge/LangGraph-Agentic_Workflow-6D28D9.svg)](https://langchain-ai.github.io/langgraph/)
[![Qdrant](https://img.shields.io/badge/Qdrant-Vector_Search-DC2626.svg?logo=qdrant&logoColor=white)](https://qdrant.tech)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-SQLAlchemy_Async-336791.svg?logo=postgresql&logoColor=white)](https://www.postgresql.org)
[![Docker](https://img.shields.io/badge/Docker-Multi--Stage_Build-2496ED.svg?logo=docker&logoColor=white)](https://www.docker.com)

**ContractIQ** is a full-stack legal contract analysis and Indian statutory research platform built for commercial contract review, playbook compliance auditing, automated redlining, and interactive legal Q&A. It combines layout-aware PDF ingestion, hierarchical parent-child retrieval, hybrid semantic and lexical search, deterministic citation verification, and a multi-provider LLM orchestration layer inside a responsive split-screen workspace.

For step-by-step instructions on running the platform on your machine, see **[LOCAL_SETUP.md](LOCAL_SETUP.md)**.

---

## Table of Contents

1. [Core Capabilities](#core-capabilities)
2. [System Architecture](#system-architecture)
3. [Document Ingestion & Retrieval Pipeline](#document-ingestion--retrieval-pipeline)
4. [LangGraph Multi-Agent Audit Engine](#langgraph-multi-agent-audit-engine)
5. [Tri-Mode Legal Assistant & Indian Legal Corpus](#tri-mode-legal-assistant--indian-legal-corpus)
6. [Playbook Compliance & Risk Scoring](#playbook-compliance--risk-scoring)
7. [Security, Access Control & Guest Lifecycle](#security-access-control--guest-lifecycle)
8. [Frontend Workspace Experience](#frontend-workspace-experience)
9. [Technology Stack](#technology-stack)
10. [API Surface Overview](#api-surface-overview)
11. [Resilience, Observability & Evaluation](#resilience-observability--evaluation)
12. [Deployment Architecture](#deployment-architecture)

---

## Core Capabilities

ContractIQ supports three distinct legal intelligence workflows from a single unified platform:

| Workflow | Description | Access Tier |
| :--- | :--- | :--- |
| **Instant Clause Detection** | Scans uploaded PDFs using lightweight NLP and legal pattern matching to identify high-interest provisions (liability caps, uncapped liability, indemnities, non-competes, termination rights, governing law, arbitration). | Guest & Authenticated |
| **Full Multi-Agent Playbook Audit** | Runs a stateful LangGraph pipeline across playbook rules, extracts structured deviations with verbatim quotes, verifies citations against source pages, computes a weighted risk score, and generates balanced redline wording. | Authenticated |
| **Tri-Mode Legal Assistant** | Answers natural-language legal questions scoped strictly to the active agreement (`CONTRACT_ONLY`), the Indian statutory and judicial corpus (`LEGAL_ONLY`), or a combined comparison (`HYBRID`). | Authenticated |

### Key Highlights
- **Split-Screen Document & Analysis Workspace:** Inspect the original PDF side-by-side with audit findings, detected clauses, executive summaries, and document metadata, with click-to-scroll page navigation for every citation.
- **Zero-Hallucination Citation Verification:** Every extracted deviation is checked against the raw document text and page chunks before final scoring to ensure grounded, auditable references.
- **Indian Statutory & Judicial Grounding:** Evaluates commercial provisions against key Indian enactments and landmark Supreme Court jurisprudence—such as testing post-employment non-compete covenants under Section 27 of the Indian Contract Act, 1872 or penalty stipulations under Section 74.
- **Zero-Data-Loss Guest-to-Account Migration:** Guests can upload and preview contracts immediately (subject to automatic 24-hour TTL cleanup), and any documents uploaded in that session are automatically claimed and converted to permanent storage upon sign-in or registration.
- **Multi-Provider LLM Routing:** Routes structured extraction and conversational reasoning across Groq, OpenAI, and Google Gemini with automatic fallback handling.

---

## System Architecture

```text
+-----------------------------------------------------------------------------------+
|                               FRONTEND (React + Vite)                             |
|  - Home & Repository History Views        - Split-Screen PDF Viewer (RFC 3778)    |
|  - Light / Dark Theme Support             - Findings, Redline Diff & Chat Drawer  |
|  - Google OAuth 2.0 (GIS) & JWT Auth      - Guest Session Tracking                |
+-----------------------------------------+-----------------------------------------+
                                          | HTTPS / REST (/api/v1)
                                          v
+-----------------------------------------------------------------------------------+
|                            FASTAPI APPLICATION SERVER                             |
|  - Auth & IDOR Access Control             - Contract Ingestion & PDF Streaming    |
|  - Playbook Management                    - Request Telemetry & Health Probes     |
+--------------------+--------------------+--------------------+--------------------+
                     |                    |                    |
        +------------+------+   +---------+---------+   +------+-------------+
        | Ingestion & RAG   |   | LangGraph Audit   |   | Storage & Data     |
        | - PyMuPDF4LLM /   |   |   Workflow        |   | - PostgreSQL /     |
        |   PyMuPDF Parser  |   | - Triage          |   |   Neon (SQLite     |
        | - Parent-Child    |   | - Retriever       |   |   fallback)        |
        |   Chunker         |   | - Extractor       |   | - Qdrant Cloud     |
        | - Embeddings      |   |   (Instructor)    |   |   (In-memory       |
        | - Hybrid Search   |   | - Verifier        |   |   fallback)        |
        |   (Dense + BM25)  |   | - Redline & Score |   | - Cloudinary Raw   |
        +-------------------+   +-------------------+   |   PDF Backup       |
                                                        +--------------------+
```

---

## Document Ingestion & Retrieval Pipeline

Legal agreements depend heavily on defined terms, cross-references, and clause hierarchy. Standard fixed-size splitting frequently separates an operative clause from the exceptions or definitions that govern it. ContractIQ addresses this with a multi-stage ingestion and retrieval pipeline:

### 1. Layout-Aware Parsing
- Uploaded PDFs are processed using **PyMuPDF4LLM** to extract structured Markdown that preserves section headings, clause numbering, and page boundaries.
- If layout markdown extraction encounters malformed formatting or empty output on scanned/non-standard PDFs, the parser automatically falls back to raw **PyMuPDF (`fitz`)** page extraction and computes a SHA-256 content hash for integrity tracking.

### 2. Hierarchical Parent-Child Chunking
Each parsed page is segmented into two linked granularities:
- **Parent Chunks:** Section-level blocks (up to ~400 words) preserving broader contractual context, headings, and provisos. Stored in the relational database and referenced by `parent_id`.
- **Child Chunks:** Fine-grained overlapping retrieval units (up to ~120 words with ~25-word overlap) enriched with a contextual prefix containing page number and detected section title before indexing.

### 3. Adaptive Embedding Generation
To support both local development and constrained cloud environments (such as 512MB RAM containers), the embedding service selects the best available strategy:
- **Local Development:** Uses Sentence Transformers (`all-MiniLM-L6-v2`, 384 dimensions) when available, falling back to OpenAI embeddings (`text-embedding-3-large`) or deterministic hashing.
- **Cloud / Production:** Uses OpenAI embeddings if active credits are configured, or falls back seamlessly to a deterministic character n-gram hash projection (384 dimensions) that runs in sub-millisecond time without loading heavy PyTorch weights into memory.

### 4. Dual-Stage Hybrid Search & Re-Ranking
Every retrieval query executes two parallel searches over the target contract:
1. **Dense Vector Search (Qdrant):** Cosine similarity search filtered strictly by `contract_id` to guarantee tenant and document isolation.
2. **Sparse Lexical Search (BM25 Okapi):** Exact keyword and alphanumeric matching for section references, monetary caps, and statutory phrases.
3. **Reciprocal Rank Fusion (RRF):** Combines dense and sparse rankings ($k = 60$).
4. **Legal Re-Ranking:** Boosts fused candidates based on query term density and injects each winning child chunk's enclosing **Parent Chunk** so downstream LLM agents reason over full contractual context.

---

## LangGraph Multi-Agent Audit Engine

Contract audits are orchestrated through a compiled **LangGraph** state machine (`ContractAuditState`) composed of five sequential nodes:

```text
[START] ──▶ [Triage] ──▶ [Retriever] ──▶ [Extractor] ──▶ [Verifier] ──▶ [Redline & Scoring] ──▶ [END]
```

| Stage | Responsibility | Key Mechanism |
| :--- | :--- | :--- |
| **1. Triage** | Classifies the agreement into commercial categories (`NDA`, `MSA`, `SAAS`, `EMPLOYMENT`, or `COMMERCIAL_AGREEMENT`) from initial document structure. | Fast heuristic classification |
| **2. Retriever** | Translates each active playbook rule and its unacceptable triggers into targeted hybrid search queries, re-ranks candidates, and attaches parent section context. | Hybrid Search + RRF + Legal Reranker |
| **3. Extractor** | Evaluates retrieved clauses against corporate playbook rules and produces typed `ExtractedFinding` objects (severity, verbatim quote, page number, section reference, deviation rationale, proposed redline, confidence score). | **Instructor** + **Pydantic** schema validation with deterministic fallback |
| **4. Verifier** | Prevents hallucinated evidence by verifying extracted quotes against the raw contract text and page-level chunks, normalizing defaults and setting `is_verified`. | Deterministic character-level substring verification |
| **5. Redline & Scoring** | Calculates a weighted risk score (`0–100`), assigns overall risk classification (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`), and synthesizes an executive summary of priority action items. | Severity weight aggregation (`CRITICAL=35`, `HIGH=20`, `MEDIUM=10`, `LOW=5`) |

---

## Tri-Mode Legal Assistant & Indian Legal Corpus

The conversational Legal Assistant (`POST /api/v1/chat`) routes every authenticated query into one of three specialized modes based on explicit scope selection or automatic intent classification:

- **`CONTRACT_ONLY`:** Answers questions strictly from the selected agreement using hybrid retrieval and parent-context expansion, returning clickable page citations.
- **`LEGAL_ONLY`:** Searches the indexed Indian Legal Corpus combining dense Qdrant semantic retrieval with exact PostgreSQL lookup on statutory section numbers and case titles.
- **`HYBRID`:** Retrieves evidence from both the active contract and relevant Indian statutes/judgments simultaneously to evaluate enforceability and highlight statutory conflicts.

### Built-In Guardrails & Corpus Coverage
- **Scope Guardrails:** Rejects off-topic, malicious, or non-legal prompts and presents an informational guidance disclaimer.
- **Seeded Legal Knowledge Base:** Covers key commercial provisions across the **Indian Contract Act, 1872**, **The Constitution of India**, **Arbitration and Conciliation Act, 1996**, **Specific Relief Act, 1963**, **Information Technology Act, 2000**, and landmark Supreme Court decisions, with source links to official portals.
- **Automatic Corpus Initialization:** On startup (when enabled) or via administrative endpoints, ContractIQ ensures statutory records and vector indices are synchronized.

---

## Playbook Compliance & Risk Scoring

Compliance benchmarks are decoupled from application code via structured playbooks:
- **File-Based Default Playbooks:** Loaded from YAML definitions (such as the included Standard NDA Playbook), specifying target categories, standard requirements, acceptable parameters, and unacceptable risk triggers.
- **Custom Database Playbooks:** Organizations can define and persist custom rule sets through the Playbooks API, enabling tailored review criteria across agreement types.

---

## Security, Access Control & Guest Lifecycle

ContractIQ enforces strict multi-tenant and session isolation across every contract endpoint:

- **Authentication:**
  - Email/password registration and login using PBKDF2-HMAC-SHA256 salted password hashing.
  - **Google OAuth 2.0 Sign-In** via Google Identity Services, verified server-side against Google's OAuth endpoints (`userinfo` / `tokeninfo` / ID token verification) with audience validation.
  - Signed HMAC-SHA256 JWT bearer tokens (also supported via query parameter for embedded browser `<iframe>` PDF rendering).
- **IDOR Protection (`validate_contract_access`):** Every contract fetch, PDF stream, clause detection, re-index, chat query, audit run, and deletion verifies ownership against either the authenticated `user_id` or a matching `X-Guest-Session-ID`.
- **Guest Session Retention & Cleanup:**
  - Unauthenticated users can upload contracts and run instant clause detection with a 24-hour retention window (`GUEST_CONTRACT_RETENTION_HOURS`).
  - A background cleanup worker periodically purges expired guest contracts across PostgreSQL, Qdrant vector collections, Cloudinary raw assets, and local disk.
  - Signing in or registering automatically converts all active guest-session contracts into permanent user-owned documents.

---

## Frontend Workspace Experience

Built with **React 18**, **TypeScript**, **Vite**, and **Tailwind CSS**, the web interface adapts seamlessly across desktop and mobile viewports:

- **Three Primary Views:**
  - **Home:** Feature overview, drag-and-drop entry point, and authenticated quick-access table.
  - **Contract History:** Searchable and filterable repository displaying page counts, file sizes, retention status, and cloud backup links.
  - **Split-Screen Review Workspace:** Switch between **Side-by-Side**, **Document Only**, and **Analysis Only** layouts.
- **Interactive PDF Viewer:** Uses RFC 3778 open parameters (`page`, `view=FitH`, `navpanes`) with zoom controls, page navigation, thumbnail toggle, citation focus banner, download, and pop-out actions.
- **Structured Review Tabs:**
  - *Overview:* Risk scorecard, severity counts, review metrics, priority issues preview, or quick-launch panel.
  - *Detected Clauses:* Searchable and severity-filtered NLP clause breakdown.
  - *Risks & Redlines:* Accordion findings cards with verbatim evidence boxes, deviation rationale, Indian law citations, and side-by-side copyable redline diffs.
  - *Executive Summary:* High-level negotiation briefing with exportable report download.
  - *Document Details:* Document identifiers, workflow mode, cloud storage status, re-indexing, and deletion controls.
- **Full Light & Dark Mode:** Persistent theme toggle stored in `localStorage` with a pre-paint initialization script to prevent theme flashing on reload.

---

## Technology Stack

| Layer | Technologies |
| :--- | :--- |
| **Backend Framework** | FastAPI, Uvicorn, Pydantic v2, pydantic-settings, httpx, aiofiles |
| **Frontend Application** | React 18, TypeScript, Vite, Tailwind CSS, Lucide Icons, Google Identity Services |
| **Agent Orchestration** | LangGraph, LangChain Core, Instructor |
| **LLM Providers** | Groq (primary reasoning), OpenAI (fallback), Google Gemini (fallback) |
| **Retrieval & NLP** | Qdrant (`qdrant-client`), `rank-bm25`, Sentence Transformers (optional local), NumPy, PyMuPDF (`fitz`), PyMuPDF4LLM |
| **Persistence & Storage** | PostgreSQL (`asyncpg`), SQLite (`aiosqlite` fallback), SQLAlchemy 2.0 Async, Alembic, Cloudinary |
| **Observability & Evaluation** | Langfuse, Prometheus (`prometheus-client`), Grafana Alloy / Loki, RAGAS |
| **Containerization** | Multi-stage Docker (`node:20-alpine` + `python:3.11-slim`), Docker Compose |

---

## API Surface Overview

All API routes are versioned under `/api/v1` (with interactive OpenAPI docs served at `/docs`):

| Domain | Endpoints | Purpose |
| :--- | :--- | :--- |
| **System** | `GET/HEAD /health`, `GET/HEAD /api/v1/health`, `GET /metrics`, `POST /api/v1/system/cleanup` | Health probes, token-protected Prometheus metrics, manual guest cleanup |
| **Authentication** | `POST /api/v1/auth/register`, `POST /api/v1/auth/login`, `GET /api/v1/auth/config`, `POST /api/v1/auth/google`, `POST /api/v1/auth/claim`, `GET /api/v1/auth/me` | Account lifecycle, Google OAuth verification, guest contract claiming |
| **Contracts** | `POST /api/v1/contracts/upload`, `GET /api/v1/contracts`, `GET /api/v1/contracts/{id}`, `GET /api/v1/contracts/{id}/pdf`, `POST /api/v1/contracts/{id}/detect-clauses`, `POST /api/v1/contracts/{id}/reindex`, `DELETE /api/v1/contracts/{id}` | Ingestion, Cloudinary backup, inline PDF streaming/redirect, clause detection, re-indexing, cascade deletion |
| **Auditing** | `POST /api/v1/audit/{id}`, `GET /api/v1/audit/{id}/latest`, `GET /api/v1/audit/{id}/stream` | Multi-agent LangGraph audit execution, latest report retrieval, SSE progress updates |
| **Playbooks** | `GET /api/v1/playbooks`, `POST /api/v1/playbooks` | List YAML/DB compliance playbooks and create custom rule sets |
| **Legal Research & Chat** | `POST /api/v1/chat`, `POST /api/v1/legal/search`, `GET /api/v1/legal/statutes`, `GET /api/v1/legal/statutes/{id}/sections`, `GET /api/v1/legal/judgments`, `POST /api/v1/legal/seed`, `POST /api/v1/legal/ingest-pdf` | Tri-mode conversational legal assistant, hybrid corpus search, Bare Acts & judgments browsing, seeding |

---

## Resilience, Observability & Evaluation

- **Zero-Downtime Storage Fallbacks:**
  - If the primary PostgreSQL database is unreachable or times out during startup, the engine automatically switches to embedded SQLite (`aiosqlite`) so the service stays available.
  - If external Qdrant Cloud is unreachable or unconfigured in cloud environments, vector operations gracefully fall back to an in-memory Qdrant instance.
  - PDF uploads back up to **Cloudinary** before vector indexing and serve instant `302` cloud redirects if ephemeral container storage is reset.
- **Structured Logging & Metrics:**
  - Emits structured JSON logs with per-request correlation IDs (`X-Request-ID`), route templates, latency, and status codes while excluding sensitive tokens and payloads.
  - Exposes Prometheus counters and histograms (`http_requests_total`, `http_request_duration_seconds`) on `/metrics` protected by `PROMETHEUS_METRICS_TOKEN`, with ready-to-use Grafana Alloy shipping configuration.
  - Integrates optional **Langfuse** tracing for LLM call observability.
- **Evaluation Harness:**
  - Includes a RAGAS evaluation script (`backend/evals/run_ragas_eval.py`) to measure faithfulness, answer relevance, context precision, and context recall against benchmark legal QA scenarios.

---

## Deployment Architecture

ContractIQ ships with a production multi-stage `Dockerfile`:
1. **Frontend Stage (`node:20-alpine`):** Installs frontend dependencies and compiles the TypeScript/Vite production bundle into static assets.
2. **Backend Stage (`python:3.11-slim`):** Installs Python runtime dependencies, copies the backend service and compiled frontend `dist`, and launches Uvicorn bound to `$PORT` (defaulting to `10000`) serving both the `/api/v1/*` backend and the SPA with no-cache headers on `index.html` and `HEAD` health-check support.

For full local development, Docker Compose, seeding, and troubleshooting steps, proceed to **[LOCAL_SETUP.md](LOCAL_SETUP.md)**.
