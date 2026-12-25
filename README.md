# ContractIQ

**Enterprise Legal Contract Intelligence & Indian Legal Research Platform**

[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-18-61DAFB.svg?logo=react&logoColor=black)](https://react.dev)
[![TypeScript](https://img.shields.io/badge/TypeScript-5.6-3178C6.svg?logo=typescript&logoColor=white)](https://www.typescriptlang.org)
[![LangGraph](https://img.shields.io/badge/LangGraph-Agentic_Audit-6D28D9.svg)](https://langchain-ai.github.io/langgraph/)
[![Qdrant](https://img.shields.io/badge/Qdrant-Vector_Search-DC2626.svg?logo=qdrant&logoColor=white)](https://qdrant.tech)
[![Docker](https://img.shields.io/badge/Docker-Multi--Stage-2496ED.svg?logo=docker&logoColor=white)](https://www.docker.com)

**ContractIQ** helps legal, procurement, and commercial teams review agreements faster and with verifiable accuracy. Upload a contract PDF to detect high-risk provisions, audit terms against corporate playbooks and Indian statutory law, inspect grounded citations directly alongside the source document, and generate balanced redline wording.

> **Setting up locally?** Follow the step-by-step instructions in **[LOCAL_SETUP.md](LOCAL_SETUP.md)**.

---

## Core Capabilities

- **Playbook Compliance & Risk Auditing**  
  Evaluates agreements against structured compliance playbooks, calculates a weighted risk score (`0–100`), flags critical and high-risk deviations, and proposes side-by-side redline replacements.

- **Instant Clause Detection (Guest-Friendly)**  
  Scans uploaded PDFs immediately upon upload to surface key commercial clauses (liability caps, uncapped liability, indemnities, non-competes, termination windows, governing law, arbitration) without requiring an account.

- **Indian Statutory & Judicial Grounding**  
  Cross-references contract terms against an indexed Indian Legal Corpus—including the **Indian Contract Act, 1872**, **The Constitution of India**, **Arbitration and Conciliation Act, 1996**, **Specific Relief Act, 1963**, **IT Act, 2000**, and landmark **Supreme Court precedents**.

- **Tri-Mode Legal Assistant**  
  Interactive Q&A that automatically or explicitly scopes answers to the uploaded contract (`CONTRACT_ONLY`), Indian statutes and case law (`LEGAL_ONLY`), or a combined compliance check (`HYBRID`).

- **Split-Screen Review Workspace**  
  Displays the original PDF beside structured findings, detected clauses, executive summaries, and redline diffs—with click-to-jump page citations and full Light/Dark theme support.

---

## Architecture Overview

```text
  React + TypeScript Workspace (Split PDF Viewer, Audit Scorecard, Redlines, Chat)
                                        │
                                  HTTPS / REST
                                        ▼
                            FastAPI Application Server
        ┌───────────────────────────────┼───────────────────────────────┐
        ▼                               ▼                               ▼
  Ingestion & Hybrid RAG        LangGraph Audit Pipeline         Persistence & Auth
  • PyMuPDF4LLM / PyMuPDF       • Triage & Retrieval            • PostgreSQL (SQLite fallback)
  • Parent-Child Chunking       • Structured Extraction         • Qdrant (In-memory fallback)
  • Dense + BM25 + RRF          • Citation Verification         • Cloudinary Raw PDF Backup
  • Multi-Provider LLM Router   • Risk Scoring & Redlines       • Google OAuth 2.0 & JWT
```

---

## Key Engineering Decisions

- **Hierarchical Parent-Child Retrieval:** Fine-grained child chunks drive high-precision search, while enclosing parent sections are supplied to reasoning models so caveats, definitions, and exceptions are never severed from operative clauses.
- **Dual-Stage Hybrid Search:** Combines dense vector similarity (Qdrant) with sparse lexical matching (BM25) via Reciprocal Rank Fusion (RRF) and legal term re-ranking—ensuring exact section references and statutory citations are retrieved reliably alongside semantic matches.
- **Zero-Hallucination Citation Guardrail:** A deterministic verification step checks extracted quotes against the parsed document text and page chunks before findings are finalized.
- **Resilient Multi-Provider & Storage Fallbacks:** Routes LLM inference across Groq, OpenAI, and Google Gemini with structured schema validation, while gracefully falling back to embedded SQLite and in-memory Qdrant when external databases are unavailable.
- **Zero-Data-Loss Guest Lifecycle:** Unauthenticated uploads are isolated by guest session with automated 24-hour TTL cleanup, and automatically transfer to permanent ownership as soon as the user signs in or registers.

---

## Tech Stack

| Area | Stack |
| :--- | :--- |
| **Backend** | FastAPI, Uvicorn, Pydantic v2, SQLAlchemy 2.0 (Async), `httpx` |
| **Frontend** | React 18, TypeScript, Vite, Tailwind CSS, Lucide Icons, Google Identity Services |
| **AI & Retrieval** | LangGraph, Instructor, Groq / OpenAI / Gemini, Qdrant, `rank-bm25`, PyMuPDF / PyMuPDF4LLM |
| **Data & Storage** | PostgreSQL (`asyncpg`), SQLite (`aiosqlite`), Cloudinary |
| **Observability & Eval** | Langfuse, Prometheus `/metrics`, Grafana Alloy / Loki, RAGAS |
| **Deployment** | Multi-stage Docker (`node:20-alpine` + `python:3.11-slim`), Docker Compose |

---

## Quick Start

```bash
# 1. Configure backend environment
cp backend/.env.example backend/.env

# 2. Start backend API (from repo root)
python run.py

# 3. Start frontend dev server (in another terminal)
cd frontend && npm install && npm run dev
```

Or run the entire stack with Docker Compose:

```bash
docker compose up --build
```

For environment variables, corpus seeding (`--seed`), Google OAuth configuration, and troubleshooting, see **[LOCAL_SETUP.md](LOCAL_SETUP.md)**.

---

## Production & Security Notes

- **Authentication & Isolation:** Supports email/password (PBKDF2-HMAC-SHA256) and verified Google OAuth 2.0 sign-in backed by HMAC-SHA256 JWT tokens, with per-user and per-guest-session IDOR protection across all contract endpoints.
- **Single-Container Deployment:** The root [`Dockerfile`](Dockerfile) compiles the React frontend into static assets and serves both the SPA and `/api/v1` API from Uvicorn with `HEAD` health probes and non-blocking startup.
- **Observability:** Emits structured JSON logs with request correlation IDs (`X-Request-ID`) and optional token-protected Prometheus metrics (`/metrics`) alongside Langfuse LLM tracing.
