# Local Development & Setup Guide — ContractIQ

This guide walks through setting up, configuring, seeding, and running **ContractIQ** on your local machine—either natively (Python + Node.js) or via Docker Compose.

---

## 1. Prerequisites

Ensure the following tools are installed depending on how you choose to run the project:

### Native Local Development
- **Python:** `3.11` or `3.12`
- **Node.js & npm:** `Node.js 18+` (recommended `20 LTS`) and `npm`
- **Git:** For cloning the repository

### Docker Compose Setup (Optional)
- **Docker Desktop** (or Docker Engine + Docker Compose v2)

### Optional External / Cloud Services
ContractIQ can run locally **without** external databases thanks to built-in fallbacks (embedded SQLite and in-memory Qdrant), or connect to full cloud/local infrastructure:
- **LLM API Key (Recommended for full AI audits & chat):** At least one of `GROQ_API_KEY` (primary), `OPENAI_API_KEY`, or `GEMINI_API_KEY`.
- **PostgreSQL / Neon:** Optional locally; falls back automatically to SQLite (`legal_analyzer.db`) if unreachable.
- **Qdrant:** Optional locally; falls back automatically to in-memory Qdrant if unreachable.
- **Cloudinary:** Optional; enables persistent raw PDF backup and cloud redirects.
- **Google OAuth Client ID:** Optional; required only if testing "Continue with Google" sign-in locally.

---

## 2. Clone the Repository

```bash
git clone <your-repository-url>
cd "legal contract analyzer"
```

---

## 3. Environment Configuration

Environment templates are provided at:
- Root (used by Docker Compose / Grafana Alloy): `.env.example`
- Backend (used by FastAPI & `run.py`): `backend/.env.example`
- Frontend (optional Vite overrides): `frontend/.env.example`

### Step 3.1 — Backend Environment (`backend/.env`)

```bash
cp backend/.env.example backend/.env
```

Open `backend/.env` and configure the values you need:

| Variable | Required? | Purpose | Local Default / Notes |
| :--- | :--- | :--- | :--- |
| `ENVIRONMENT` | No | Runtime mode (`development` \| `production`) | `development` |
| `CORS_ORIGINS` | No | Allowed frontend origins | `["http://localhost:5173","http://localhost:3000","http://127.0.0.1:5173"]` |
| `DATABASE_URL` | No | Async PostgreSQL connection string (`postgresql+asyncpg://...`) | Automatically falls back to embedded SQLite if unset or unreachable |
| `QDRANT_URL` / `QDRANT_API_KEY` | No | Qdrant Cloud or local Qdrant URL (`http://localhost:6333`) | Falls back to in-memory Qdrant if unreachable |
| `GROQ_API_KEY` | Recommended | Primary LLM provider (`qwen/qwen3.8-27b`) | Enables full audits and Legal Assistant |
| `OPENAI_API_KEY` | Optional | Secondary LLM & embedding fallback (`gpt-4o-mini`) | Leave empty or placeholder if unused |
| `GEMINI_API_KEY` | Optional | Tertiary LLM fallback (`gemini-1.5-flash`) | Used if Groq and OpenAI are unavailable |
| `GOOGLE_CLIENT_ID` | Optional | Google OAuth 2.0 Web Client ID | Needed only for Google Sign-In |
| `SECRET_KEY` | Recommended | JWT signing secret | Defaults to a dev key in `config.py`; set a strong string in shared/prod environments |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | Optional | Cloud PDF backup storage | Local `./uploads` directory is used if omitted |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST` | Optional | LLM trace observability | Disabled automatically when blank |
| `PROMETHEUS_METRICS_TOKEN` | Optional | Bearer token protecting `GET /metrics` | Returns `503` if unset |

> **Security Note:** Never commit `backend/.env` or `.env` to version control. Both are ignored in `.gitignore`.

### Step 3.2 — Frontend Environment (`frontend/.env`, Optional)

When running locally with Vite's dev proxy or the unified FastAPI server, no frontend `.env` is required. If running the frontend against a backend on a different host/port, copy the template:

```bash
cp frontend/.env.example frontend/.env
```

- Leave `VITE_API_URL=` empty when using Vite's built-in proxy (`/api` $\rightarrow$ `http://127.0.0.1:8000`) or when serving `frontend/dist` directly from FastAPI.
- Optionally set `VITE_GOOGLE_CLIENT_ID` if you prefer baking the Google Client ID at build time instead of relying on `/api/v1/auth/config`.

---

## 4. Running Locally (Native Setup — Recommended for Development)

### Step 4.1 — Start the Backend API

From the repository root:

```bash
cd backend
python3 -m venv venv
source venv/bin/activate        # Windows (PowerShell): .\venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -r requirements.txt
```

> **Optional Local Embeddings:** `sentence-transformers` is commented out in `backend/requirements.txt` to keep cloud container memory under 512MB. If your local machine has 4GB+ free RAM and you want local neural embeddings (`all-MiniLM-L6-v2`), you may optionally install `sentence-transformers>=3.3.0`. Otherwise, the backend automatically uses OpenAI embeddings (if configured) or deterministic n-gram hashing.

Return to the repository root and launch the backend server:

```bash
cd ..
python run.py
```

Alternatively, start Uvicorn directly from `backend/`:

```bash
cd backend
PYTHONPATH=. uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Verify the backend is running:
- **Health Check:** `http://127.0.0.1:8000/health`
- **Swagger UI:** `http://127.0.0.1:8000/docs`

### Step 4.2 — Seed the Indian Legal Corpus (Recommended)

In a separate terminal (with the backend virtual environment activated), seed the PostgreSQL/SQLite tables and Qdrant vector store with Indian Bare Acts and landmark Supreme Court judgments:

```bash
python run.py --seed
```

To also ingest the Constitution PDF (if placed in the configured docs path):

```bash
python run.py --ingest
```

> **Tip:** You can also enable automatic startup seeding by launching the backend with `AUTO_SEED=true python run.py`.

### Step 4.3 — Start the Frontend UI

Open a new terminal in `frontend/`:

```bash
cd frontend
npm install
npm run dev
```

Access the application at **`http://localhost:5173`**.

*(Note: Verify in `frontend/vite.config.ts` that `/api` proxies to `http://localhost:8000` / `http://127.0.0.1:8000`, which works out of the box with `python run.py`.)*

---

## 5. Running Locally with Docker Compose

If you prefer containerized local services (PostgreSQL + Backend + Celery Worker + Nginx-served Frontend):

1. Ensure `backend/.env` exists (see Step 3.1). If using the local `postgres` container from `docker-compose.yml`, set:
   ```env
   DATABASE_URL=postgresql+asyncpg://legal_admin:legal_secret_pass@postgres:5432/legal_analyzer_db
   ```
2. Build and start the stack from the repository root:
   ```bash
   docker compose up --build
   ```
3. Access the services:
   - **Frontend UI:** `http://localhost:5173`
   - **Backend API & Docs:** `http://localhost:8000/docs`

### Optional: Local Observability Profile (Grafana Alloy)
To also start the Grafana Alloy metrics/log collector defined in `docker-compose.yml`:
1. Copy `.env.example` to `.env` at the repository root and populate `GRAFANA_CLOUD_*` and `PROMETHEUS_METRICS_TOKEN`.
2. Start with the observability profile:
   ```bash
   docker compose --profile observability up --build
   ```

---

## 6. Enabling Google OAuth Locally (Optional)

If you want to test **Continue with Google** locally:

1. Open [Google Cloud Console](https://console.cloud.google.com/) $\rightarrow$ **APIs & Services** $\rightarrow$ **Credentials**.
2. Create (or edit) an **OAuth 2.0 Client ID** of type **Web application**.
3. Under **Authorized JavaScript origins**, add your local URLs:
   - `http://localhost:5173`
   - `http://127.0.0.1:5173`
   - `http://localhost:8000` (if serving built frontend from FastAPI)
4. Copy the Client ID into `backend/.env`:
   ```env
   GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
   ```
5. Restart the backend server. The frontend automatically fetches the Client ID from `GET /api/v1/auth/config`—no frontend rebuild needed.

---

## 7. Building & Running Production Bundle Locally

To simulate the exact single-container production setup (FastAPI serving compiled `frontend/dist`):

```bash
# 1. Build frontend assets
cd frontend
npm install
npm run build
cd ..

# 2. Serve backend + built SPA together
cd backend
source venv/bin/activate
PYTHONPATH=. uvicorn app.main:app --host 0.0.0.0 --port 10000
```

Open **`http://localhost:10000`**.

---

## 8. Running Evaluations & Load Tests

### RAGAS Benchmark Evaluation
Evaluate RAG faithfulness, relevance, and context precision/recall (requires `ragas` installed locally and valid LLM keys in `backend/.env`):

```bash
PYTHONPATH=backend python3 backend/evals/run_ragas_eval.py
```

### Load / Smoke Scripts (`tests/`)
If [k6](https://k6.io/) is installed locally and the backend is running on port `8000`:

```bash
k6 run tests/health.js
k6 run tests/upload-test.js
TEST_EMAIL="you@firm.com" TEST_PASSWORD="yourpassword" k6 run tests/logintest.js
```

---

## 9. Troubleshooting

| Issue | Likely Cause & Resolution |
| :--- | :--- |
| **`Primary database connection failed... Falling back to embedded SQLite`** | Your `DATABASE_URL` points to an unreachable Postgres server (or local Postgres isn't running). For quick local testing, SQLite fallback works automatically; otherwise start Postgres or update `DATABASE_URL` in `backend/.env`. |
| **`Could not connect to Qdrant... Switching to in-memory Qdrant`** | Local Qdrant isn't running or `QDRANT_URL`/`QDRANT_API_KEY` is unreachable. In-memory Qdrant works for local testing; remember to run `python run.py --seed` or `AUTO_SEED=true` if restarting in-memory mode. |
| **Google Sign-In says `missing GOOGLE_CLIENT_ID`** | Add `GOOGLE_CLIENT_ID` to `backend/.env` and ensure `http://localhost:5173` is listed under **Authorized JavaScript origins** in Google Cloud Console. |
| **Frontend requests return `404` or `Network Error` in dev** | Ensure the backend is running on port `8000` before starting `npm run dev` on port `5173`. |
| **Upload succeeds locally, but PDF preview shows `404` after wiping `./uploads`** | Configure Cloudinary credentials in `backend/.env` for cloud persistence, or re-upload the PDF if running purely on local temporary disk. |
