# RouteWise AI — Intelligent Public Transit Assistant for Sholinganallur

**RouteWise AI** is a production-grade, grounded transit information system and conversational assistant specialized in the **Sholinganallur transit corridor** (Old Mahabalipuram Road / IT Expressway, Chennai) and direct connections to **T. Nagar (CIT Nagar)**.

Built on **FastAPI**, **Supabase PostgreSQL with pgvector**, and **Google Gemini GenAI**, RouteWise AI combines deterministic relational queries over authoritative MTC GTFS timetable feeds with pgvector semantic search and grounded AI synthesis to eliminate hallucinations.

---

## Key Features

1. **Structured Transit Directory & Timetables**
   - **Bus Stop Search (`GET /api/v1/stops`):** Search 26 local transit stops with coordinate validation, support for quarantined unverified stops, and map-eligible filtering.
   - **Serving Routes (`GET /api/v1/stops/{stop_id}/routes`):** Discover all bus routes calling at a given stop with trajectory names and operating spans.
   - **Timetable Departures (`GET /api/v1/stops/{stop_id}/departures`):** Query static scheduled departures sorted by integer seconds past midnight, with full preservation of GTFS late-night service hours ($\ge 24:00:00$).
   - **Direct Corridor Journeys (`GET /api/v1/journey/direct`):** Deterministic lookup for direct services between Sholinganallur and T. Nagar (CIT Nagar) covering routes 19, 19A, M51, and 19BET with intermediate stop counts and travel durations.

2. **Semantic Knowledge Retrieval (RAG)**
   - **Vector Similarity Search (`POST /api/v1/rag/search`):** Vector search over 145 curated transit chunks across 86 documents using 768-dimensional `gemini-embedding-001` embeddings and pgvector cosine similarity.

3. **Grounded Conversational AI (`POST /api/v1/chat/ask`)**
   - Synthesizes answers using **Google Gemini** (`gemini-3.5-flash`), strictly grounded by relational GTFS database queries and retrieved RAG context.
   - Guardrailed against corridor hallucinations (e.g., forbidding direct-route claims for non-terminating lines such as 102CT/102PCT).
   - Clear disclaimers for static GTFS scope and lack of live GPS vehicle tracking.

4. **Production Architecture & Performance**
   - Asynchronous PostgreSQL connection pooling (`psycopg_pool.AsyncConnectionPool`) with autocommit to prevent pooler timeouts.
   - Decoupled migrations and ingestion pipelines.
   - Configurable CORS middleware, structured logging, and non-leaking exception handlers.

---

## Technology Stack

- **Runtime & Language:** Python 3.13+
- **API Framework:** FastAPI, Starlette, Uvicorn
- **Data Validation & Settings:** Pydantic v2, Pydantic-Settings
- **Database:** Supabase PostgreSQL with `pgvector` (`extensions` schema)
- **Database Driver & Pool:** Psycopg 3 (`psycopg[binary]==3.3.9`, `psycopg-pool==3.3.3` with `AsyncConnectionPool`). RouteWise strictly utilizes Psycopg 3 with standard PostgreSQL libpq connection strings (`postgresql://...`); `asyncpg` is NOT used.
- **GenAI & Embeddings:** Google GenAI SDK (`google-genai`), `gemini-3.5-flash`, `gemini-embedding-001`
- **Testing:** Python `unittest`, `httpx` (FastAPI `TestClient`)

---

## System Architecture

```mermaid
flowchart TD
    subgraph Client["Clients & Consumers"]
        Browser["Web / Mobile Browser"]
        Docs["Swagger UI (/docs)"]
    end

    subgraph FastAPI["FastAPI Application (RouteWise AI)"]
        Router["API v1 Master Router"]
        EndpointsTransit["Transit Endpoints (/stops, /departures, /journey)"]
        EndpointsRAG["RAG Search Endpoint (/rag/search)"]
        EndpointsChat["Chat Assistant Endpoint (/chat/ask)"]
        Pool["AsyncConnectionPool (Psycopg 3)"]
    end

    subgraph Storage["Supabase PostgreSQL & pgvector"]
        TablesGTFS[("GTFS Tables\nroutes, route_services,\nbus_stops, scheduled_departures,\ndirect_connections")]
        TablesRAG[("RAG Tables\ndocuments,\nrag_chunks (vector 768)")]
    end

    subgraph GoogleAI["Google Gemini API"]
        EmbeddingService["gemini-embedding-001 (768d)"]
        ChatService["gemini-3.5-flash (Grounded Q&A)"]
    end

    Browser --> Router
    Docs --> Router
    Router --> EndpointsTransit
    Router --> EndpointsRAG
    Router --> EndpointsChat

    EndpointsTransit --> Pool
    EndpointsRAG --> EmbeddingService
    EndpointsRAG --> Pool
    EndpointsChat --> EmbeddingService
    EndpointsChat --> Pool
    EndpointsChat --> ChatService

    Pool --> TablesGTFS
    Pool --> TablesRAG
```

---

## Dataset Description & Source

RouteWise AI is powered by static public transit feeds and domain knowledge curated for the southern Chennai IT corridor:

- **Source Dataset:** Metropolitan Transport Corporation (MTC) Chennai General Transit Feed Specification (GTFS) static timetable dataset.
- **Geographic Focus:** The Sholinganallur transit junction (Old Mahabalipuram Road / IT Expressway / Rajiv Gandhi Salai) and its direct arterial connection to T. Nagar (CIT Nagar bus terminus).
- **Relational GTFS Entities:** 58 distinct bus routes, 278 operational service variants, 26 localized bus stops, 18,439 scheduled departures, and 170 precomputed direct connection trips.
- **RAG Knowledge Base:** 86 structured transit domain documents segmented into 145 discrete chunks, including corridor guides, route profiles, stop profiles, and operational commuter advisories.
- **Vector Space:** 768-dimensional embeddings generated with `gemini-embedding-001` and indexed using PostgreSQL `pgvector` (`extensions` schema) with cosine similarity (`vector_cosine_ops`).

---

## Database Contents

| Entity / Table | Description | Verified Count |
| :--- | :--- | :---: |
| `public.routes` | Distinct MTC public route numbers | 58 |
| `public.route_services` | Operational trajectory variants | 278 |
| `public.bus_stops` | Stops within Sholinganallur transit area | 26 |
| `public.scheduled_departures` | Scheduled timetable departures across stops | 18,439 |
| `public.direct_connections` | Verified direct trips to CIT Nagar (T. Nagar) | 170 |
| `public.documents` | Domain documents (corridor guides, route profiles) | 86 |
| `public.rag_chunks` | Chunks with 768-dim embeddings in `extensions.vector` | 145 |

---

## Installation & Setup

### Prerequisites
- Python 3.13 or higher
- Supabase PostgreSQL instance with pgvector extension installed in `extensions` schema
- Google Gemini API Key

### 1. Clone & Set Up Virtual Environment
```bash
git clone <repository-url>
cd Sholinganallur_RouteWise

python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Environment Variables Configuration
Create a `.env` file in the root directory. **Never commit secrets to source control.**

```env
# ==========================================
# Google Gemini API Configuration
# ==========================================
GEMINI_API_KEY=<your_gemini_api_key_here>
GEMINI_CHAT_MODEL=gemini-3.5-flash-lite
EMBEDDING_MODEL=gemini-embedding-001

# ==========================================
# Database Configuration (Psycopg 3 AsyncConnectionPool)
# ==========================================
# Supabase PostgreSQL connection string (Transaction pooler port 6543 or direct port 5432)
# Standard libpq connection format (psycopg3 driver; asyncpg is NOT used):
DATABASE_URL=postgresql://postgres:<password>@db.<project-ref>.supabase.co:5432/postgres

# Database Connection Pool Settings
DB_POOL_MIN_SIZE=2
DB_POOL_MAX_SIZE=10
DB_POOL_TIMEOUT=30.0
DB_POOL_MAX_IDLE=300.0

# ==========================================
# Supabase Auth Configuration
# ==========================================
SUPABASE_URL=https://<your-project-ref>.supabase.co
SUPABASE_PUBLISHABLE_KEY=<your_supabase_publishable_anon_key>
SUPABASE_JWT_SECRET=<your_supabase_jwt_secret>

# ==========================================
# Application & Server Settings
# ==========================================
ENVIRONMENT=development
DEBUG=True
HOST=127.0.0.1
PORT=8000
CORS_ORIGINS=http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://127.0.0.1:3000,http://localhost:8000,http://127.0.0.1:8000
FRONTEND_URL=http://localhost:5173
LOG_LEVEL=INFO

# ==========================================
# Crowd Advisor & Multi-LLM Configuration
# ==========================================
CALENDARIFIC_API_KEY=<your_calendarific_api_key_here>
PRIMARY_LLM_PROVIDER=gemini
FALLBACK_LLM_PROVIDERS=groq,nvidia
GROQ_API_KEY=<your_groq_api_key_here>
NVIDIA_API_KEY=<your_nvidia_api_key_here>
CROWD_CACHE_TTL_SECONDS=86400

# ==========================================
# RouteWise MCP Access Token Configuration
# ==========================================
# Dedicated secret Bearer token protecting the /mcp streamable HTTP transport endpoint
ROUTEWISE_MCP_ACCESS_TOKEN=<your_mcp_access_token_min_32_chars>

# ==========================================
# GitHub App Plugin Configuration
# ==========================================
GITHUB_APP_ID=<your_github_app_id_here>
GITHUB_APP_SLUG=<your_github_app_slug_here>
GITHUB_CLIENT_ID=<your_github_client_id_here>
GITHUB_CLIENT_SECRET=<your_github_client_secret_here>
GITHUB_CALLBACK_URL=http://localhost:8000/api/v1/plugins/github/callback
GITHUB_WEBHOOK_SECRET=<your_github_webhook_secret_here>
# 32-byte url-safe base64 Fernet key for encrypting stored access tokens at rest
GITHUB_TOKEN_ENCRYPTION_KEY=<your_fernet_token_encryption_key_here>
# Dedicated secret (>=16 characters) for cryptographically signing anti-CSRF OAuth state tokens
GITHUB_OAUTH_STATE_SECRET=<your_oauth_state_secret_here>
```

#### Environment Variables Reference Specification

| Variable Name | Purpose | Required / Optional | When Required | Scope |
| :--- | :--- | :--- | :--- | :--- |
| `ENVIRONMENT` | Defines runtime execution mode (`development`, `staging`, `production`). In `production`, triggers strict fail-closed validation for all secrets. | Optional (defaults to `development`) | Recommended in all environments; mandatory for production deployments. | **Backend-Only** |
| `DATABASE_URL` | PostgreSQL connection string for Psycopg 3 connection pool (`postgresql://...`). | **Required** | Mandatory in all environments for DB operations and health probes. | **Backend-Only** |
| `GITHUB_TOKEN_ENCRYPTION_KEY` | 32 url-safe base64-encoded bytes used by `Fernet` for AES-128-CBC encryption of GitHub user tokens at rest. | **Required** in production | Mandatory in `production`. In `development`, falls back to PBKDF2HMAC derivation if unset. | **Backend-Only** |
| `GITHUB_OAUTH_STATE_SECRET` | Secret key ($\ge 16$ characters) used for HMAC-SHA256 signing of OAuth state tokens with atomic nonces. | **Required** in production | Mandatory in `production`. In `development`, falls back to development state signing key. | **Backend-Only** |
| `GITHUB_CLIENT_ID` | OAuth 2.0 client ID from GitHub App settings. | Optional in dev / **Required** for GitHub OAuth | Mandatory when GitHub integration is enabled in production. Mock client IDs are rejected in production. | **Backend-Only** |
| `GITHUB_CLIENT_SECRET` | OAuth 2.0 client secret from GitHub App settings. | Optional in dev / **Required** for GitHub OAuth | Mandatory when GitHub integration is enabled in production. Mock secrets are rejected in production. | **Backend-Only** |
| `GITHUB_CALLBACK_URL` | Registered redirect URI for GitHub OAuth code exchange. | Optional (defaults to `http://localhost:8000/api/v1/plugins/github/callback`) | Must match the Authorization callback URL in your registered GitHub App settings. | **Backend-Only** |
| `GITHUB_APP_ID` | Numerical application ID assigned by GitHub. | Optional | Required if publishing or verifying GitHub App installations and webhook events. | **Backend-Only** |
| `GITHUB_APP_SLUG` | URL slug identifier for your GitHub App. | Optional | Used for generating installation links and identifying the app. | **Backend-Only** |
| `GITHUB_WEBHOOK_SECRET` | Secret used to verify GitHub webhook HMAC signatures. | Optional | Required only if consuming inbound webhook events. | **Backend-Only** |
| `ROUTEWISE_MCP_ACCESS_TOKEN` | Bearer token protecting external HTTP access to the streamable `/mcp` endpoint. | **Required** in production ($\ge 32$ chars) | Mandatory in `production` to prevent unauthorized MCP command execution. In `development`, a fallback dev token is permitted. | **Backend-Only** |
| `SUPABASE_URL` | Base URL for your Supabase project (e.g. `https://xyz.supabase.co`). | **Required** | Mandatory for Supabase client initialization, token verification, and storage. | **Frontend-Safe** |
| `SUPABASE_PUBLISHABLE_KEY` | Supabase publishable (anon) API key. | **Required** | Mandatory for client-side API requests and public Supabase gateway calls. | **Frontend-Safe** |
| `SUPABASE_JWT_SECRET` | Supabase JWT secret used to verify RS256/HS256 user authentication tokens. | Optional | Used for local signature verification of Supabase user JWTs when validating claims. | **Backend-Only** |
| `GEMINI_API_KEY` | API key from Google AI Studio for Gemini chat and vector embeddings. | **Required** (unless using alternative providers exclusively) | Mandatory for `gemini-embedding-001` RAG embeddings and default Gemini chat synthesis. | **Backend-Only** |
| `GEMINI_CHAT_MODEL` | Gemini LLM model identifier (default: `gemini-3.5-flash-lite`). | Optional | Used to specify the Gemini generative model. | **Backend-Only** |
| `EMBEDDING_MODEL` | Embedding model identifier (`gemini-embedding-001`, 768 dimensions). | Optional | Used for transit chunk vector embeddings. | **Backend-Only** |
| `PRIMARY_LLM_PROVIDER` | Primary LLM provider for Crowd Advisor (`gemini`, `groq`, or `nvidia`). | Optional (defaults to `gemini`) | Selects initial provider in the multi-LLM orchestration pipeline. | **Backend-Only** |
| `FALLBACK_LLM_PROVIDERS` | Comma-separated list of fallback LLM providers (e.g. `groq,nvidia`). | Optional (defaults to `groq,nvidia`) | Defines failover order if the primary LLM is rate-limited or unavailable. | **Backend-Only** |
| `GROQ_API_KEY` | API key for Groq Cloud. | Optional | Required if `groq` is active as primary or fallback provider. | **Backend-Only** |
| `NVIDIA_API_KEY` | API key for NVIDIA NIM API. | Optional | Required if `nvidia` is active as primary or fallback provider. | **Backend-Only** |
| `CALENDARIFIC_API_KEY` | API key for Calendarific API v2 holiday intelligence. | Optional | Required for live Tamil Nadu public holiday retrieval in Crowd Advisor. | **Backend-Only** |
| `CROWD_CACHE_TTL_SECONDS` | In-memory cache TTL for Calendarific responses in seconds (default: `86400`). | Optional | Controls holiday caching duration to optimize external API quota. | **Backend-Only** |
| `DB_POOL_MIN_SIZE` | Minimum connections maintained by Psycopg 3 pool (default: `2`). | Optional | Performance tuning for database pooling. | **Backend-Only** |
| `DB_POOL_MAX_SIZE` | Maximum connections allowed in Psycopg 3 pool (default: `10`). | Optional | Performance tuning for database pooling. | **Backend-Only** |
| `DB_POOL_TIMEOUT` | Connection acquisition timeout in seconds (default: `30.0`). | Optional | Timeout threshold before raising pool acquisition error. | **Backend-Only** |
| `DB_POOL_MAX_IDLE` | Maximum idle connection duration in seconds (default: `300.0`). | Optional | Closes idle connections exceeding this duration. | **Backend-Only** |
| `FRONTEND_URL` | Base URL of the client application (e.g. `http://localhost:5173`). | Optional (defaults to `http://localhost:5173`) | Used for OAuth redirects and CORS policy configuration. | **Backend-Only** |
| `CORS_ORIGINS` | Comma-separated list of allowed CORS origins for browser clients. | Optional | Controls browser cross-origin resource sharing access. | **Backend-Only** |


### 3. Database Schema Setup & Ingestion (Initial Setup Only)
Database schema management and data ingestion are intentionally decoupled from server startup (no automated migrations run at boot):

1. **Apply Schema Migration:**
   Execute `database/migrations/001_initial_schema.sql` against your Supabase PostgreSQL database to create public tables, RLS policies, spatial indices, and register the `pgvector` extension in the `extensions` schema.

2. **Ingest GTFS Transit Data:**
   Populate routes, service variants, localized bus stops, scheduled departures, and direct connection trips:
   ```bash
   python scripts/ingest_gtfs.py
   ```

3. **Ingest RAG Knowledge Base & Embeddings:**
   Populate domain documents and pre-computed 768-dimensional vector chunks:
   ```bash
   python scripts/ingest_rag.py
   ```

*(Note: Data ingestion is idempotent and pre-completed for the production evaluation environment. Do not re-ingest data during standard demonstrations.)*

---

## Running the Application

### Recommended Application Launcher (Windows & Cross-Platform)
On Windows, Psycopg 3's asynchronous connection pool requires an asyncio `SelectorEventLoop`. To ensure the loop policy is configured before Uvicorn initializes its server event loop, start the application using the dedicated launcher:

```bash
python run.py
```

Optional arguments:
```bash
python run.py --host 127.0.0.1 --port 8000 --reload
```

### Alternative Direct Uvicorn Launch (Linux / macOS)
On non-Windows platforms, you can also launch directly via Uvicorn CLI:
```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

### Interactive API Documentation (Swagger & ReDoc)
- **Swagger UI:** [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
- **ReDoc:** [http://127.0.0.1:8000/redoc](http://127.0.0.1:8000/redoc)
- **OpenAPI Schema:** [http://127.0.0.1:8000/openapi.json](http://127.0.0.1:8000/openapi.json)

---

## API Endpoints Overview

| Method | Path | Summary | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | Root Info | Landing endpoint with system status |
| `GET` | `/health/live` | Liveness Probe | Kubernetes/container liveness probe returning HTTP 200 `{"status": "alive"}` |
| `GET` | `/health/ready` | Readiness Probe | Readiness probe testing PostgreSQL connection pool via `SELECT 1;` (HTTP 200 or 503) |
| `GET` | `/health` | Application Health | General health status for backward compatibility and load balancers |
| `GET` | `/api/database/health` | Database Health | Supabase connection & pgvector extension check |
| `GET` | `/api/v1/` | API v1 Directory | Active modules and capabilities listing |
| `GET` | `/api/v1/stops` | Search Bus Stops | Query bus stops with coordinate filter |
| `GET` | `/api/v1/stops/{stop_id}/routes` | Serving Routes | List all bus lines calling at a specific stop |
| `GET` | `/api/v1/stops/{stop_id}/departures` | Scheduled Departures | Timetable departures with post-midnight GTFS time support |
| `GET` | `/api/v1/journey/direct` | Direct Connections | Sholinganallur to T. Nagar direct bus options |
| `POST` | `/api/v1/rag/search` | Semantic Retrieval | Cosine similarity vector search over `rag_chunks` |
| `POST` | `/api/v1/chat/ask` | Grounded Q&A | AI conversational assistant with zero hallucination guarantee |
| `POST` | `/mcp/` | Model Context Protocol | Streamable MCP HTTP endpoint (protected by `ROUTEWISE_MCP_ACCESS_TOKEN`) |
| `GET` | `/api/v1/plugins/github/connect` | GitHub Connect | Initiates GitHub App OAuth authorization flow |
| `GET` | `/api/v1/plugins/github/callback` | GitHub Callback | Exchanges authorization code with atomic nonce verification |
| `GET` | `/api/v1/plugins/github/status` | GitHub Status | Checks whether authenticated user has active GitHub integration |
| `POST` | `/api/v1/plugins/github/disconnect` | GitHub Disconnect | Revokes GitHub access token and purges local integration data |
| `GET` | `/api/v1/crowd/holidays` | Crowd Holidays | Public holidays for Tamil Nadu with in-memory caching |
| `GET` | `/api/v1/crowd/events` | Crowd Events | Combined holidays and curated Chennai transit corridor events |
| `POST` | `/api/v1/crowd/analyze` | Crowd Risk Analysis | Deterministic crowd risk calculation with multi-LLM advisory |

---

## Live Demonstration Sequence

Follow this verified sequence during live academic evaluation or client demonstration:

1. **Start the Application:**
   ```bash
   python run.py
   ```
   Confirm console output shows `[DB Pool] PostgreSQL connection pool opened successfully`.

2. **Verify System & Database Health:**
   - Open [http://127.0.0.1:8000/health](http://127.0.0.1:8000/health) -> Verifies API server status is `"healthy"`.
   - Open [http://127.0.0.1:8000/api/database/health](http://127.0.0.1:8000/api/database/health) -> Verifies Supabase connection and `pgvector` version `0.8.2` in `extensions`.

3. **Discover Sholinganallur Bus Stops:**
   - Execute: `GET /api/v1/stops?query=sholinganallur&limit=5`
   - Observe: 26 total stops indexed in Sholinganallur; test `map_eligible_only=true` to demonstrate coordinate policy filtering.

4. **Inspect Routes Serving a Specific Stop:**
   - Execute: `GET /api/v1/stops/380/routes`
   - Observe: 26 active route variants calling at stop 380 (`SHOLINGANALLUR`), including routes 19, 102, 570, and 99.

5. **Query Scheduled Timetable Departures:**
   - Execute: `GET /api/v1/stops/380/departures?after_time=08:00:00&limit=5`
   - Observe: Chronologically ordered static scheduled bus departures starting at or after `08:00:00`.
   - Execute: `GET /api/v1/stops/380/departures?after_time=24:00:00&limit=5`
   - Observe: GTFS canonical late-night service hours ($\ge 24:00:00$) properly preserved (e.g., `24:02:00`).

6. **Demonstrate Direct Sholinganallur -> T. Nagar Journeys:**
   - Execute: `GET /api/v1/journey/direct?limit=10`
   - Observe: Deterministic direct connections returning exclusively verified lines (`19`, `19A`, `M51`, and `19BET`) with intermediate stop sequences and travel durations.

7. **Execute Grounded Conversational AI Assistant:**
   - Execute: `POST /api/v1/chat/ask` with JSON body:
     ```json
     {
       "question": "Which bus connects Sholinganallur to T. Nagar directly?",
       "top_k": 3
     }
     ```
   - Observe: Grounded answer synthesizing verified direct lines (`19, 19A, M51, 19BET`), referencing structured database context keys and citing specific RAG knowledge chunks.

8. **Review Disclosed Limitations & Guardrails:**
   - Inspect the `limitations` array in the chat response: verifies transparent disclosure of static GTFS timetable bounds and absence of real-time GPS tracking.

---

## Running Automated Tests

Run the complete test suite:

```bash
python -m unittest discover -s tests -p "test_*.py"
```

### Core Security & Production Readiness Suites
Run the 5 primary security regression suites verified in Phase 4 & Phase 5:
```bash
python -m unittest tests/test_production_security_remediation.py \
                   tests/test_github_plugin.py \
                   tests/test_chat_github_integration.py \
                   tests/test_mcp_server.py \
                   tests/test_auth.py
```

### Crowd Advisor & Multi-LLM Suites
```bash
# Crowd Advisor, deterministic risk engine, and endpoints:
python -m unittest tests/test_crowd_advisor.py

# Router and dispatch execution tests:
python -m unittest tests/test_crowd_router.py

# Multi-LLM failover chain, SSE streaming, and grounding:
python -m unittest tests/test_multi_llm_validation.py
```

### Core Transit & RAG Suites
```bash
# Foundation and life-cycle tests:
python -m unittest tests/test_api_foundation.py

# Structured transit API tests:
python -m unittest tests/test_api_transit.py

# Semantic RAG retrieval tests:
python -m unittest tests/test_api_rag.py

# Grounded Gemini chat assistant tests:
python -m unittest tests/test_api_chat.py

# Direct journey regression tests:
python -m unittest tests/test_journey_direct.py
```

### Test Isolation & Opt-In Live Testing
All automated unit and regression tests run in complete network isolation with external services (GitHub API, Calendarific API, Google GenAI, NVIDIA, Groq) mocked. Automated tests do not require internet access or active 3rd-party API credentials.

To run optional, opt-in live integration tests against live external endpoints:
```bash
# Opt-in live test against Calendarific API v2:
$env:RUN_LIVE_CALENDARIFIC_TESTS="1"; python -m unittest tests/test_crowd_advisor.py

# Live integration smoke verification against active Supabase DB:
python scripts/verify_all_apis_step_5_5.py
```

---

## Scope & Operational Limitations

1. **Static Planned Schedules:** Timetable departures and journey travel times represent static General Transit Feed Specification (GTFS) planned schedules. RouteWise AI does **not** provide live GPS vehicle tracking or live arrival delays.
2. **Quarantined Bus Stop Coordinates:** Two bus stops (`SHOLINGANALLUR P.U.OFFICE`, ID `168` and `SHOLINGANALLUR`, ID `380`) have unverified placeholder coordinates in the source feed. Under the project's Quarantined Coordinates Policy, these coordinates are stored as `NULL` and excluded from map rendering (`map_eligible: false`), while remaining fully indexed for timetable and search queries.
3. **Corridor Journey Scope:** Direct connection lookups focus on the verified high-demand corridor between the Sholinganallur IT hub and T. Nagar (CIT Nagar terminal), serviced by Lines 19, 19A, M51, and 19BET.

