# ProDoc ABDM Integration Middleware — Complete Technical Architecture & API Documentation

> **Primary-Source Authority Notice:** This technical reference is authored directly from the active Python FastAPI codebase, `abdm_mysql_schema.sql`, `.env.example`, NHA `StructureDefinition-*.json` profiles, NHA module reference specifications (`abdm_specs/`), and the four project Postman collections. Wherever older Markdown or DOCX guides in the repository conflict with the current code, **the live Python implementation is documented as authoritative** and all discrepancies are explicitly recorded in Section 17.
>
> **Security Notice:** Zero secrets, live passwords, private keys, OTPs, live JWTs, or real patient PII are included anywhere in this document. All credential references use placeholders such as `{{ABDM_CLIENT_ID}}`, `{{ABDM_CLIENT_SECRET}}`, `{{ACCESS_TOKEN}}`, `{{PATIENT_ID}}`, and `{{ABHA_ADDRESS}}`.

---

## 1. Document Scope & Target Audience

This document provides complete implementation-level engineering documentation for the **ProDoc ABDM Python Middleware** (`FastAPI` + `PyMySQL` + `httpx` + `cryptography`), written for:

- **Python Backend Maintainers** working on `main.py`, `routes_abdm.py`, `abdm_flows.py`, `abha_service.py`, `abdm_client.py`, `store.py`, and `webhook_reader.py`.
- **ProDoc HMIS (VB.NET / Desktop / Web) Integration Engineers** consuming REST endpoints on `http://localhost:8000` (or LAN host) without needing to implement ABDM cryptographic signing, RSA OAEP padding, Curve25519 Fidelius ECDH, JWT management, or asynchronous webhook correlation inside HMIS.
- **ABDM Functional Testing (FT) & Certification Engineers** mapping ProDoc workflows to NHA Milestone 1 (M1), Milestone 2 (M2), and Milestone 3 (M3) test matrices.
- **Technical Leads & Security Reviewers** auditing startup validation, database persistence, flow locking, error handling, and secret hygiene.

---

## 2. Executive Summary & Inspected Sources

The middleware sits between **ProDoc HMIS** and **NHA ABDM Sandbox / Production Gateway (`dev.abdm.gov.in` & `abhasbx.abdm.gov.in`)**. It converts ABDM's asynchronous, encrypted, multi-header callback protocol (`202 Accepted` + inbound webhook notifications + Curve25519 AES-256-GCM bundles) into synchronous or cleanly trackable REST endpoints backed by a dedicated **MySQL** database (`abdm`), plus an event-driven browser **Notification Center (`/inbox`)** and **HIP Transfer Console (`/hip-transfer`)**.

Primary source files inspected for this documentation:

- **Core Python Modules:** `main.py`, `config.py`, `abdm_client.py`, `abdm_constants.py`, `abdm_flows.py`, `abha_service.py`, `routes_abdm.py`, `routes_inbox.py`, `routes_demo.py`, `store.py`, `crypto_abdm.py`, `crypto_fidelius.py`, `fhir_builder.py`, `fhir_readable.py`, `webhook_reader.py`, `view_db.py`.
- **Postman Collections:** `Milestone_1_.json`, `Milestone_2_16_02_2026_6e734af067.postman_collection`, `Milestone_3_16_02_2026_796709b791.postman_collection`, `ProDoc_ABDM_APIs_Postman_Collection.json`.
- **Database, Config & Specs:** `.env.example`, `abdm_mysql_schema.sql`, `requirements.txt`, `run.ps1`, all 8 `StructureDefinition-*.json` files, `abdm_specs/abdm-m1/references/errors.md`, `abdm_specs/abdm-m2/references/debug.md`, `abdm_specs/abdm-m3/references/debug.md`.
- **Existing Docs Audited for Drift:** `README.md`, `PRODOC_ABDM_COMPLETE_API_DOCUMENTATION.md`, `PRODOC_ABDM_ENTERPRISE_INTEGRATION_SPECIFICATION.md`, `PRODOC_ABDM_COMPANY_ARCHITECTURE_AND_API_GUIDE.md`, `PRODOC_INBOX_SHARE_GUIDE.md`.

---

## 3. Project Overview and Architecture

### 3.1 What This Project Does
ProDoc ABDM Middleware is a standalone Python FastAPI bridge service that implements:
1. **ABHA Number & ABHA Address Lifecycle (M1):** Aadhaar OTP enrolment, communication mobile verification, ABHA address suggestions/creation, existing ABHA search & login OTP verification, OPD multi-step patient linking, profile/card/QR retrieval, and Scan & Share counter queue token issuance.
2. **HIP Record Linking & Discovery (M2):** 180-day `X-LINK-TOKEN` generation/caching, HIP-initiated care context linking with embedded clinical data, linking status tracking, user-initiated patient discovery/init/confirm, and SMS deep-linking notifications.
3. **HIU Consent & Health Data Exchange (M3):** Consent initiation, automated background HIU chain (`A1`), HIP encrypted FHIR R4 bundle packaging and Fidelius transfer (`A2`), HIU Fidelius decryption (`receive_data_push`), doctor-readable clinical rendering (`fhir_readable.py` + `A3`), and unified inbox monitoring (`/inbox` + `/hip-transfer`).

### 3.2 Why the Python Middleware Exists Between ProDoc HMIS and ABDM
Legacy or desktop HMIS platforms such as ProDoc (VB.NET) cannot easily maintain a public HTTPS webhook listener for asynchronous `202 Accepted -> on-*` ABDM callbacks, perform RSA-OAEP-SHA1 encryption against live JWKS/X.509 certificates, or implement BouncyCastle Short-Weierstrass Curve25519 ECDH + HKDF-SHA256 + AES-256-GCM encryption/decryption (Fidelius). Python abstracts all protocol complexity behind stable JSON APIs while keeping a dedicated `abdm` MySQL database completely separate from ProDoc's core hospital database.

### 3.3 Milestones (M1, M2, M3) and Roles (HIP vs. HIU)
- **M1 (ABHA Creation & Verification):** Patient identity creation, OTP login/verification, ABHA profile/card/QR download, and Scan & Share registration (`abhasbx.abdm.gov.in` + `/patient-share/v3/on-share`).
- **M2 (HIP — Health Information Provider):** The hospital **provides** patient care contexts to ABDM (HIP-initiated linking via `/link/carecontext`, user-initiated linking `/discover` -> `/init` -> `/confirm`, SMS deep link, and pushing encrypted FHIR records when requested).
- **M3 (HIU — Health Information User):** The hospital **consumes** medical records from external HIPs (or itself in sandbox tests where `ABDM_HIU_ID == ABDM_HIP_ID`) via patient consent (`/consent/init`), consent notification webhooks, health information requests (`/health-information/request`), Fidelius decryption on `/hiu/data/push`, and structured doctor viewing (`/patients/records`).

### 3.4 How Components Communicate
1. **ProDoc -> Python:** Synchronous HTTP JSON (`POST`/`GET`) to `http://localhost:8000/api/abdm/...` (or LAN IP), optionally authenticated via `X-API-Key` or `Authorization: Bearer` when `PRODOC_API_KEY` is configured.
2. **Python -> ABDM:** Authenticated outbound HTTPS calls via `abdm_client.py` (`abdm_http_request` / `send_to_abdm`), injecting `Authorization: Bearer <GLOBAL_ACCESS_TOKEN>`, `REQUEST-ID` (UUIDv4), `TIMESTAMP` (UTC ISO-8601 `.000Z`), `X-CM-ID`, and optionally `X-HIP-ID`, `X-HIU-ID`, `X-LINK-TOKEN`, or `X-token`, with automatic proxy auto-detection (`ABDM_PROXY_URL` + TCP probe).
3. **ABDM -> Python (Asynchronous Callbacks):** ABDM Gateway pushes asynchronous webhooks (`POST /api/v3/...`, `/api/hiecm/...`, `/v1.0/...`) to the registered HTTPS Ngrok/Bridge URL. `webhook_reader.py` parses each callback, matches `requestId` against `sent_requests` and MySQL, triggers `asyncio.Event` waiters (`pending_events`), updates MySQL tables, and launches background flows (`A1`).
4. **Python <-> MySQL:** `store.py` wraps PyMySQL (`DictCursor` + `CLIENT.FOUND_ROWS`) to persist mappings, tokens, OTP sessions, care contexts, consent lifecycles (with atomic DB locks), transfer states, decrypted FHIR bundles, and audit logs (`abha_api_logs`).
5. **FHIR Generation & Encryption:** `fhir_builder.py` constructs NRCeS FHIR R4 Document Bundles -> `crypto_fidelius.py` encrypts using Curve25519 + HKDF-SHA256 + AES-256-GCM -> HIP POSTs to `dataPushUrl` -> HIU `receive_data_push` decrypts -> `fhir_readable.py` builds human-readable summaries for `/inbox`.

### 3.5 System Architecture Diagram (Mermaid)

```mermaid
flowchart LR
    ProDoc["ProDoc HMIS / Postman"] -->|"1. HTTP JSON (+ optional X-API-Key)"| Main["main.py (FastAPI + Audit & Auth Middleware)"]
    Main --> RoutesABDM["routes_abdm.py (M1/M2/M3/Webhook Routes)"]
    Main --> RoutesInbox["routes_inbox.py (/inbox & /hip-transfer)"]
    Main --> RoutesDemo["routes_demo.py (Optional, ENABLE_DEMO_ROUTES=0)"]

    RoutesABDM --> ServiceM1["abha_service.py (M1 Auth/Profile/Search)"]
    RoutesABDM --> Flows["abdm_flows.py (A1 / A2 / A3 Orchestrators)"]
    RoutesABDM --> FHIR["fhir_builder.py & fhir_readable.py"]
    ServiceM1 --> RSA["crypto_abdm.py (RSA-OAEP-SHA1)"]
    RoutesABDM --> Fidelius["crypto_fidelius.py (Curve25519 + AES-256-GCM)"]
    Flows --> RoutesABDM

    ServiceM1 --> Client["abdm_client.py (GLOBAL_ACCESS_TOKEN + Proxy Auto-Detect)"]
    RoutesABDM --> Client
    Client -->|"2. Outbound HTTPS"| ABDM["ABDM Gateway / ABHA Services"]

    ABDM -->|"3. Async Webhook POST via Ngrok HTTPS"| Bridge["Public Bridge / Ngrok URL"]
    Bridge --> Webhooks["webhook_reader.py (process_callback)"]
    Webhooks -->|"Wakes waiters & triggers A1"| Flows
    Webhooks --> Store["store.py (PyMySQL + Write-Through Cache)"]
    RoutesABDM --> Store
    RoutesInbox --> Store
    Flows --> Store
    Store --> MySQL[("MySQL DB: abdm")]
```

### 3.6 Separate HIP & HIU Data-Transfer Architecture

```mermaid
flowchart TB
    subgraph HIU_Side["HIU Role (Hospital Requesting Records)"]
        H1["POST /api/abdm/hiu/consent/init"] --> H2["ABDM Consent Notify Webhook\n(/api/v3/hiu/consent/request/notify)"]
        H2 -->|"GRANTED -> Auto-Triggers A1"| H3["A1: abdm_flows.run_hiu_auto_flow\n(status -> artefact -> health-info/request)"]
        H3 -->|"Generates HIU Curve25519 Keypair + Nonce"| H4["POST /api/hiecm/data-flow/v3/health-information/request"]
        H4 --> H5["Inbound /api/v3/hiu/health-information/on-request\n(Rekeys provisional txnId -> ABDM txnId)"]
        H6["Inbound POST /api/abdm/hiu/data/push"] -->|"Decrypts w/ HIU priv key + stores JSON"| H7["A3: POST /api/abdm/hiu/flow/view\n(fhir_readable Doctor View)"]
    end

    subgraph HIP_Side["HIP Role (Hospital Providing Records)"]
        P1["Inbound POST /api/v3/consent/request/hip/notify\n(Creates Direction='HIP' row: hip-<consentId>)"] -->|"Sends /hip/on-notify ACK"| P2["Inbound POST /api/v3/hip/health-information/request\n(Saves HIU publicKey, nonce & dataPushUrl)"]
        P2 -->|"Sends /hip/on-request ACK"| P3["Inbox 'Process' / POST /api/abdm/hip/flow/process (A2)"]
        P3 -->|"Loads consented careContexts -> fhir_builder"| P4["Encrypts w/ HIU pub+nonce (crypto_fidelius)\nPOSTs to HIU dataPushUrl"]
        P4 --> P5["POST /api/hiecm/data-flow/v3/health-information/notify"]
    end

    ABDM_GW["ABDM Sandbox / Prod Gateway"]
    H4 --> ABDM_GW
    ABDM_GW --> P1
    ABDM_GW --> P2
    P4 -->|"Direct HTTPS (or in-process if same server)"| H6
    P5 --> ABDM_GW
```

### 3.7 Module Communication Matrix

| Module | Primary Responsibility | Calls Into | Called By |
|---|---|---|---|
| `main.py` | FastAPI initialization, security middleware (`PRODOC_API_KEY`), HTTP audit logging, lifespan background startup | `config`, `routes_*`, `abdm_client`, `abdm_flows`, `store` | Uvicorn ASGI worker |
| `config.py` | Strict `.env` parsing (`require()` fail-fast), URLs, timeouts, retry/sweep/UI tunables | `abdm_constants`, `python-dotenv` | Every module |
| `abdm_constants.py` | Byte-for-byte constants for statuses, `FlowStep` names, `FlowStatus` labels, step ordering, session prefixes, HI types | None | `config`, `routes_*`, `store`, `abdm_flows`, `webhook_reader`, `fhir_builder` |
| `abdm_client.py` | `GLOBAL_ACCESS_TOKEN` lifecycle, `401` invalidation/retry, proxy TCP probing & bypass rules, ngrok inspector detection, bridge registration | `config`, `store` | `main`, `routes_abdm`, `abha_service`, `crypto_abdm`, `webhook_reader` |
| `abha_service.py` | Milestone 1 enrolment, comm-mobile OTP, address suggestions, 3-stage search, patient linking, OPD aliases, X-token/R-token auto-refresh | `config`, `abdm_client`, `crypto_abdm`, `store` | `routes_abdm` |
| `routes_abdm.py` | Core M1/M2/M3/HIP/HIU/Scan&Share/Webhook FastAPI route handlers + DB Viewer HTML | `config`, `abdm_client`, `abha_service`, `abdm_flows`, `crypto_fidelius`, `fhir_builder`, `fhir_readable`, `store`, `webhook_reader` | `main.py`, `abdm_flows.py` |
| `abdm_flows.py` | `A1`, `A2`, `A3` orchestrators, retry/backoff engine, atomic DB lock wrappers, background task tracker, periodic HIU sweep | `config`, `abdm_constants`, `store`, `routes_abdm` | `main`, `routes_abdm`, `webhook_reader` |
| `webhook_reader.py` | Event-driven callback parser, `requestId` & `linkToken` matching, `update_consent_status`, `A1` trigger, optional `webhook.site` poller | `config`, `abdm_constants`, `abdm_client`, `store`, `abdm_flows` | `routes_abdm`, `routes_demo` |
| `store.py` | PyMySQL wrapper, `init_db()` + `_ensure_table_columns()`, CRUD helpers, atomic DB locking, `rekey_health_information_transfer` deadlock retry | `config`, `abdm_constants`, `pymysql` | All runtime modules |
| `crypto_abdm.py` | Fetches & parses ABHA PEM / Gateway JWKS public RSA keys and encrypts PII/OTPs (`OAEP-SHA1` default) | `config`, `abdm_client` | `abha_service`, `routes_abdm` |
| `crypto_fidelius.py` | Short-Weierstrass Curve25519 ECDH (65B uncompressed + X25519 fallback), HKDF-SHA256, AES-256-GCM, MD5 checksum | `cryptography` | `routes_abdm` |
| `fhir_builder.py` | Generates NRCeS HL7 FHIR R4 Document Bundles (`Composition` + `Patient` + `Practitioner` + `Organization` + `Encounter` + clinical sections) | `abdm_constants`, `config` | `routes_abdm` |
| `fhir_readable.py` | Converts raw FHIR Bundles into doctor-friendly sections, medication/lab tables, IST dates, and scrubs sensitive keys | None (stdlib) | `routes_abdm` |
| `routes_inbox.py` | Production Inbox feed (`GET /api/abdm/notifications/inbox`), `/inbox` UI, `/hip-transfer` UI | `config`, `abdm_constants`, `store` | `main.py` |
| `routes_demo.py` | Optional rehearsal/debug dashboard (`/dashboard`, `/callbacks`, `/simulate`, `/api/abdm/logs`) | `config`, `abdm_client`, `store`, `webhook_reader` | `main.py` (when `ENABLE_DEMO_ROUTES=1`) |

---

## 4. Complete Project Startup & Configuration

### 4.1 Startup Commands
- **Quick-start script (`run.ps1`):** Installs dependencies via `pip install -r requirements.txt` and starts Uvicorn:
  ```powershell
  uvicorn main:app --host 0.0.0.0 --port 8000 --reload
  ```
- **Direct Python invocation (`main.py:259-261`):**
  ```powershell
  python main.py
  ```
  Executes `uvicorn.run("main:app", host=config.SERVER_HOST, port=config.SERVER_PORT, reload=True)`.

### 4.2 Exact Startup Sequence (`config.py`, `store.py`, `main.py`)
1. **Configuration Loading (`config.py:8-17`):** Reads `.env` from the repository root with `load_dotenv(ENV_FILE, override=True)`. Any missing variable wrapped in `require(...)` (`ABDM_CLIENT_ID`, `ABDM_CLIENT_SECRET`, `ABDM_HIP_ID`, `ABDM_CM_ID`, `ABDM_BASE_URL`, `ABDM_SESSION_URL`, `ABDM_BRIDGE_URL_ENDPOINT`, `ABDM_GENERATE_TOKEN_URL`, `ABHA_BASE_URL`, `MYSQL_HOST`, `MYSQL_USER`, `MYSQL_DATABASE`, and `MYSQL_PASSWORD` unless `ALLOW_EMPTY_DB_PASSWORD=1`) immediately raises `RuntimeError("Missing required setting: <NAME>")` and aborts startup.
2. **Database Initialization (`store.py:init_db()`, called on `store` import at `store.py:2837`):**
   - Calls `_get_mysql_connection()` using `pymysql.connect(..., cursorclass=pymysql.cursors.DictCursor, client_flag=pymysql.constants.CLIENT.FOUND_ROWS)`.
   - Fails fast with `RuntimeError` if `MYSQL_DATABASE` does not exist (`CREATE DATABASE IF NOT EXISTS` is **not** run on normal startup; schema setup belongs to `abdm_mysql_schema.sql`).
   - Ensures all 10 tables and `tbl_ABHA_Api_Logs` view exist (`CREATE TABLE IF NOT EXISTS`).
   - Runs `_ensure_table_columns(conn)` to add missing lifecycle/error columns and upgrade `abha_consent_requests.FlowLockedAt` to `DATETIME` if migrating from an older schema.
   - Hydrates RAM write-through caches (`link_tokens`, `m1_patient_tokens`, `m1_searches`, `m1_linked_patients`, `m1_patient_profiles`) from MySQL (`store.py:2843-2855`).
3. **FastAPI Creation & Middleware Wiring (`main.py:55-256`):**
   - Registers global `httpx.RequestError` exception handler (`proxy_error_handler`) returning actionable `HTTP 502` diagnostics (`main.py:58-63`).
   - Registers two HTTP middlewares: `audit_logging_middleware` (`main.py:102-228`) and `security_auth_middleware` (`main.py:237-249`).
   - Always mounts `routes_abdm.router`. Conditionally mounts `routes_inbox.router` (`ENABLE_INBOX_ROUTES=1`, default on) and `routes_demo.router` (`ENABLE_DEMO_ROUTES=1`, default off).
4. **Application Lifespan (`main.py:34-52`):**
   - Logs `[SECURITY WARNING]` if `PRODOC_API_KEY` is blank.
   - Spawns `_auto_patch_ngrok_bridge()` in background (`spawn_background_task`): queries `http://127.0.0.1:4040/api/tunnels` and, if an HTTPS tunnel is active, calls `register_bridge_url(ngrok_url)` (`PATCH /api/hiecm/gateway/v3/bridge/url`) and updates runtime `PUBLIC_BASE_URL`, `DATA_PUSH_URL`, and `.env` `WEBHOOK_SITE_BASE`.
   - Spawns one-shot `resume_stale_hiu_flows()` recovery sweep (`min_age_sec=0, track_attempts=False`).
   - Starts background task `run_periodic_hiu_sweep()` (runs every `ABDM_HIU_SWEEP_INTERVAL_SECONDS`, default `120s`, cleanly cancelled on shutdown).
   - **Note:** `main.py` does **not** start `poll_loop()` (zero-polling event-driven mode).

### 4.3 Configuration Reference (`config.py` & `.env.example`)

| Variable | Required? | Default (`.env.example` / `config.py`) | Purpose |
|---|---|---|---|
| `ABDM_CLIENT_ID` | **Required** | `your-abdm-client-id` | NHA ABDM Facility / Bridge Client ID |
| `ABDM_CLIENT_SECRET` | **Required** | `your-abdm-client-secret` | NHA ABDM Client Secret for `/gateway/v3/sessions` |
| `ABDM_HIP_ID` | **Required** | `your-hip-facility-id` | Default `X-HIP-ID` and `Organization.identifier` in FHIR |
| `ABDM_HIU_ID` | Optional | Defaults to `ABDM_HIP_ID` | `X-HIU-ID` used in M3 consent/HIU requests |
| `ABDM_CM_ID` | **Required** | `sbx` | `X-CM-ID` consent manager header (`sbx` in sandbox) |
| `ABDM_BASE_URL` | **Required** | `https://dev.abdm.gov.in` | Base URL for ABDM HIE-CM Gateway APIs |
| `ABDM_SESSION_URL` | **Required** | `.../api/hiecm/gateway/v3/sessions` | Gateway session token endpoint |
| `ABDM_BRIDGE_URL_ENDPOINT` | **Required** | `.../api/hiecm/gateway/v3/bridge/url` | Bridge callback PATCH endpoint |
| `ABDM_GENERATE_TOKEN_URL` | **Required** | `.../api/hiecm/v3/token/generate-token` | M2 link token generation endpoint |
| `ABHA_BASE_URL` | **Required** | `https://abhasbx.abdm.gov.in` | Base URL for M1 ABHA v3 APIs |
| `ABHA_CERT_URL` | Optional | `${ABHA_BASE_URL}/abha/api/v3/profile/public/certificate` | Public RSA certificate URL for M1 encryption |
| `ABDM_PUBLIC_CERT_PEM` | Optional | `""` | Static PEM override (skips remote cert fetch when set) |
| `RSA_PADDING_ALGORITHM` | Optional | `OAEP-SHA1` | RSA padding (`OAEP-SHA1`, `OAEP-SHA256`, or `PKCS1`) |
| `ABHA_CONSENT_CODE` / `VERSION` | Optional | `abha-enrollment` / `1.4` | Consent payload sent during Aadhaar enrolment verify |
| `FACILITY_NAME` | Optional | `ABDM_HIP_ID` | Hospital name used in FHIR & Scan & Share QR |
| `ABDM_REQUESTER_ID` | Optional | `ABDM_HIP_ID` | Default HIU consent `requester.identifier.value` |
| `ABDM_DEFAULT_COUNTER_ID` | Optional | `REG-01` | Scan & Share default registration counter ID |
| `DEFAULT_HI_TYPE` | Optional | `OPConsultation` | Fallback HI Type when omitted |
| `SERVER_HOST` / `SERVER_PORT` | Optional | `0.0.0.0` / `8000` | FastAPI bind host and port |
| `PUBLIC_BASE_URL` | Optional | `http://localhost:8000` | Public server base (auto-upgraded to ngrok HTTPS at startup) |
| `ABDM_DATA_PUSH_URL` | Optional | `${PUBLIC_BASE_URL}/api/abdm/hiu/data/push` | Default HIU `dataPushUrl` for API 14 |
| `NGROK_INSPECTOR_URL` | Optional | `http://127.0.0.1:4040/api/tunnels` | Local ngrok API queried for active HTTPS tunnel |
| `MYSQL_HOST` / `MYSQL_PORT` | Host **Req.** | `127.0.0.1` / `3306` | Dedicated MySQL server host & port |
| `MYSQL_USER` / `MYSQL_DATABASE` | **Required** | `root` / `abdm` | MySQL login user and schema name |
| `MYSQL_PASSWORD` | **Required*** | `change-this-db-password` | *Optional only if `ALLOW_EMPTY_DB_PASSWORD=1` |
| `ABDM_PROXY_URL` | Optional | `""` | Outbound proxy (`http://USER:PASS@HOST:PORT`) |
| `ABDM_PROXY_AUTO_DETECT` | Optional | `1` | Probes `ABDM_PROXY_URL` TCP socket (`0.35s`) and falls back to direct internet on Wi-Fi |
| `ABDM_PROXY_CHECK_TTL_SECONDS` | Optional | `15.0` | Proxy reachability cache TTL |
| `HTTPX_TRUST_ENV` | Optional | `1` | Whether `httpx` reads OS proxy env vars when no `ABDM_PROXY_URL` is active |
| `HTTP_TIMEOUT` / `ABDM_SHORT_TIMEOUT` | Optional | `35` / `10.0` | HTTP client timeouts in seconds |
| `CALLBACK_WAIT_SECONDS` / `LINK_TOKEN_CALLBACK_WAIT_SECONDS` | Optional | `2.0` / `10.0` | Max wait for async ABDM callback before returning `PENDING` |
| `TOKEN_EXPIRY_FALLBACK` / `TOKEN_REFRESH_BUFFER_SECONDS` | Optional | `600` / `30` | Gateway session token expiry fallback and preemptive refresh buffer |
| `ABDM_HI_ON_REQUEST_WAIT_SECONDS` / `_POLL_STEP` | Optional | `8.0` / `0.5` | Wait window inside A1 for `/v3/hiu/health-information/on-request` transaction rekey |
| `ABDM_FLOW_STEP_MAX_RETRIES` / `_BACKOFF_SECONDS` | Optional | `2` / `1.0` | Transient error retries and linear backoff for A1/A2/A3 |
| `ABDM_FLOW_LOCK_TTL_SECONDS` | Optional | `300` | MySQL atomic lock TTL (`FlowLockedAt`) |
| `ABDM_HIU_SWEEP_*` (`INTERVAL`/`MIN_AGE`/`MAX_ATTEMPTS`) | Optional | `120` / `60` / `5` | Background stale HIU recovery cadence, min row age, and max attempts |
| `ABDM_REKEY_MAX_ATTEMPTS` / `_BACKOFF_SECONDS` | Optional | `3` / `0.05` | MySQL deadlock (`1213`/`1205`) retry settings for `rekey_health_information_transfer` |
| `ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK` | Optional | `1` | Allows A1 to continue (`SKIPPED_FALLBACK`) if status/artefact hits transient non-4xx error while callback artefact ID exists |
| `ENABLE_WEBHOOK_POLLING` | Optional | `0` | Enables `webhook.site` polling (requires `WEBHOOK_SITE_BASE`/`WEBHOOK_SITE_TOKEN` if `1`) |
| `ENABLE_INBOX_ROUTES` / `ENABLE_DEMO_ROUTES` | Optional | `1` / `0` | Mounts `routes_inbox.py` (`/inbox`, `/hip-transfer`) and `routes_demo.py` (`/dashboard`) |
| `ONLY_MATCHED_CALLBACKS` | Optional | `0` | Drops inbound callbacks lacking a matching `request_id` in `sent_requests` when `1` |
| `PRODOC_API_KEY` | Optional | `""` | Enforces `X-API-Key` or `Authorization: Bearer` on ProDoc routes when non-empty |
| `ADMIN_VIEWER_USERNAME` / `ADMIN_VIEWER_PASSWORD` | Optional | `prodoc_admin` / `""` | Stored in `config.py` (currently **not enforced** on HTTP routes; see Section 17) |

---
## 5. Complete API Documentation

> **Global Authentication & Security Rule (`main.py:237-249`):** Whenever `PRODOC_API_KEY` is non-empty in `.env`, all ProDoc endpoints (every local route except `/health`, `/favicon.ico`, `/docs`, `/openapi.json`, `/redoc`, `/callbacks`, `/api/abdm/hiu/data/push`, `/api-hiu/data/notification`, and ABDM inbound webhook prefixes `/api/v3/`, `/api/hiecm/`, `/v1.0/`, `/v0.5/`, `/api/abdm/webhook/`, `/webhook`) require either `X-API-Key: {{PRODOC_API_KEY}}` or `Authorization: Bearer {{PRODOC_API_KEY}}`.

---

### 5.1 Setup and Authentication APIs

#### API S1: System Health Check
1. **API Purpose:** Lightweight liveness probe confirming the FastAPI server is running without exposing credentials or internal config URLs.
2. **HTTP Method:** `GET`
3. **Python Endpoint:** `/health`
4. **External ABDM Endpoint:** None (local check only).
5. **Headers:** None required (public endpoint exempt from `PRODOC_API_KEY`).
6. **Request Body:** None (`GET` request).
7. **Successful Response:**
```json
{
  "ok": true
}
```
   - `ok` (`boolean`): Always `true` when the ASGI process can serve HTTP requests.
8. **Error Responses:** `500` only on catastrophic ASGI failure.
9. **Python Internal Working:** `routes_abdm.py:health()`. Exempt from `audit_logging_middleware` storage noise (`PRODOC_REQUEST` skips `/health` only in `_PUBLIC_AND_WEBHOOK_EXACT` for auth; middleware records standard log unless skipped).
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    No special automatic processing is performed by Python for this API.
11. **Database Operations:** None (note: MySQL connection failure would already prevent app startup in `store.init_db()`).
12. **Next Step:** Call `GET /api/abdm/session/token` or `POST /register-bridge`.
13. **Complete Flow:** `1. Client sends GET /health -> 2. FastAPI returns {"ok": true}`.

---

#### API S2: Inspect / Auto-Refresh Global ABDM Session Token
1. **API Purpose:** Inspects `GLOBAL_ACCESS_TOKEN` validity or forces regeneration of the ABDM Gateway Bearer access token used across all outbound M1/M2/M3 calls.
2. **HTTP Method:** `GET`
3. **Python Endpoint:** `/api/abdm/session/token` (optional query param `?force_refresh=true`)
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/gateway/v3/sessions` (`config.SESSION_URL`, called when token is missing, within `TOKEN_REFRESH_BUFFER_SECONDS`, or `force_refresh=true`).
5. **Headers:** Optional `X-API-Key` if configured. Outbound ABDM call injects `Content-Type: application/json`, `REQUEST-ID`, `TIMESTAMP`, `X-CM-ID`.
6. **Request Body:** None (`GET` request). Outbound payload built internally:
```json
{
  "clientId": "{{ABDM_CLIENT_ID}}",
  "clientSecret": "{{ABDM_CLIENT_SECRET}}",
  "grantType": "client_credentials"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "ACTIVE",
  "session": {
    "has_token": true,
    "is_valid": true,
    "expires_in_seconds": 1198,
    "token_preview": "{{ACCESS_TOKEN_PREVIEW}}..."
  },
  "message": "Global session accessToken is active and auto-refreshes on expiry"
}
```
   - `status`: `"ACTIVE"` or `"EXPIRED"`.
   - `session.expires_in_seconds`: Remaining validity seconds.
8. **Error Responses:**
   - `502 Bad Gateway`: ABDM `/sessions` rejected credentials (e.g. `401` / `900901`) or proxy/network failure (`abdm_client.get_access_token` wraps non-200 or `httpx.RequestError` into `HTTPException(502)`). Fix `.env` credentials or `ABDM_PROXY_URL` / Wi-Fi connectivity.
9. **Python Internal Working:** `routes_abdm.py:inspect_global_session()` -> `abdm_client.get_access_token(force_refresh)` -> `abdm_client.get_global_session_status()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Python checks `GLOBAL_ACCESS_TOKEN` and `GLOBAL_ACCESS_TOKEN_EXPIRY` (`now < expiry - 30s`).
    - If missing/expired, Python automatically calls `ABDM_SESSION_URL` with `ABDM_CLIENT_ID`/`ABDM_CLIENT_SECRET`, probes/selects `ABDM_PROXY_URL` vs direct Wi-Fi automatically (`build_httpx_client`), stores the new token in `GLOBAL_ACCESS_TOKEN` and `store.token_cache`, and returns status.
11. **Database Operations:** None (session token lives in RAM `GLOBAL_ACCESS_TOKEN` / `token_cache`; ProDoc call is audited in `abha_api_logs`).
12. **Next Step:** Call `POST /register-bridge`.
13. **Complete Flow:** `1. ProDoc calls GET /api/abdm/session/token -> 2. get_access_token() checks expiry -> 3. Refreshes from ABDM if needed -> 4. Returns session status & preview.`

---

#### API S3: Register Active Bridge / Ngrok Callback URL
1. **API Purpose:** Registers the hospital's public HTTPS webhook callback base URL with ABDM Gateway so async webhooks (`/api/v3/...`) reach this middleware instance.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/register-bridge`
4. **External ABDM Endpoint:** `PATCH {{ABDM_BASE_URL}}/api/hiecm/gateway/v3/bridge/url` (`config.BRIDGE_URL_ENDPOINT`)
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`. Outbound ABDM call adds `Authorization: Bearer {{ACCESS_TOKEN}}`, `REQUEST-ID`, `TIMESTAMP`, `X-CM-ID`.
6. **Request Body:**
```json
{
  "url": "https://your-tunnel.ngrok-free.dev"
}
```
   - `url` (`string`, Optional): Omit or pass `{}` to trigger automatic ngrok tunnel discovery via `http://127.0.0.1:4040/api/tunnels`.
7. **Successful Response:**
```json
{
  "request_id": "8947a695-e5a7-4250-bb09-42eba7111181",
  "http_status": 202,
  "immediate_response": "",
  "bridge_url": "https://your-tunnel.ngrok-free.dev"
}
```
8. **Error Responses:**
   - `400 Bad Request`: `"No bridge URL configured"` if `url` omitted, ngrok is not running, and `WEBHOOK_SITE_URL` is empty.
   - `502 Bad Gateway`: Network/proxy failure calling ABDM or session token failure.
   - `403 Forbidden` (inside `http_status`/`immediate_response`): Gateway rejected client bridge permission (`ABDM-1093`/`1094` or invalid `X-CM-ID`).
9. **Python Internal Working:** `routes_abdm.py:register_bridge()` -> `abdm_client.register_bridge_url()` -> `detect_active_ngrok_url()` -> `send_to_abdm("PATCH", config.BRIDGE_URL_ENDPOINT, {"url": target_url})` -> `_persist_bridge_url_to_env()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Automatically acquires/reuses `GLOBAL_ACCESS_TOKEN`.
    - Automatically queries local ngrok inspector (`NGROK_INSPECTOR_URL`) when `url` is omitted.
    - Automatically updates runtime `config.WEBHOOK_SITE_BASE`, `config.WEBHOOK_SITE_URL`, `config.PUBLIC_BASE_URL`, `config.DATA_PUSH_URL` (converting `localhost` HTTP to live HTTPS `/api/abdm/hiu/data/push`), and writes `WEBHOOK_SITE_BASE=` to `.env`.
    - Automatically retries once on ABDM `401` by invalidating `GLOBAL_ACCESS_TOKEN`.
11. **Database Operations:** Writes `ABDM_OUTBOUND` entry in `abha_api_logs` via `send_to_abdm`.
12. **Next Step:** Proceed with M1/M2/M3 workflows.
13. **Complete Flow:** `1. POST /register-bridge -> 2. Detect ngrok HTTPS URL if omitted -> 3. PATCH ABDM bridge/url -> 4. Sync PUBLIC_BASE_URL, DATA_PUSH_URL & .env -> 5. Return 202 result.`

---

#### API S4: Open Webhook Channel
1. **API Purpose:** Registers the active bridge URL with ABDM and confirms `on_message_received` callback listener attachment.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/webhook/open`
4. **External ABDM Endpoint:** `PATCH {{ABDM_BASE_URL}}/api/hiecm/gateway/v3/bridge/url` (via `register_bridge_url()`).
5. **Headers:** Optional `X-API-Key`.
6. **Request Body:** None (`{}` or empty POST).
7. **Successful Response:**
```json
{
  "status": "OPEN",
  "webhook_url": "https://your-tunnel.ngrok-free.dev",
  "mode": "EVENT_DRIVEN_PUSH_CALLBACK",
  "callback_attached": "on_message_received",
  "abdm_registration": {
    "request_id": "...",
    "http_status": 202,
    "immediate_response": "",
    "bridge_url": "https://your-tunnel.ngrok-free.dev"
  }
}
```
8. **Error Responses:** `400` if no bridge URL configured; `502` on ABDM transport error.
9. **Python Internal Working:** `routes_abdm.py:open_webhook_endpoint()` -> `webhook_reader.open_webhook()` -> `abdm_client.register_bridge_url()` + `register_callback_listener(on_message_received)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically invokes `register_bridge_url()` (ngrok auto-detect, `GLOBAL_ACCESS_TOKEN`, runtime HTTPS `DATA_PUSH_URL` sync) and binds `on_message_received`.
11. **Database Operations:** Logs outbound PATCH in `abha_api_logs`.
12. **Next Step:** Send M2/M3 requests and receive push callbacks.
13. **Complete Flow:** `1. POST /api/abdm/webhook/open -> 2. Calls register_bridge_url() -> 3. Attaches listener -> 4. Returns channel OPEN confirmation.`

---

#### API S5: Debug Public Crypto Certificate Endpoints
1. **API Purpose:** Diagnostic route to inspect the active RSA certificate source and probe both ABHA and Gateway certificate endpoints live.
2. **HTTP Method:** `GET`
3. **Python Endpoint:** `/api/abdm/crypto/debug`
4. **External ABDM Endpoint:** `GET {{ABHA_BASE_URL}}/abha/api/v3/profile/public/certificate` and `GET {{ABDM_BASE_URL}}/api/hiecm/gateway/v3/certs`.
5. **Headers:** Optional `X-API-Key`.
6. **Request Body:** None (`GET`).
7. **Successful Response:**
```json
{
  "current_key_source": "ABHA_CERT_URL (...)",
  "endpoints": {
    "abha_cert_url": {"url": "...", "status": 200, "body_preview": "..."},
    "gateway_certs_url": {"url": "...", "status": 200, "body_preview": "..."}
  }
}
```
8. **Error Responses:** Errors from either remote cert endpoint are captured inline under `"error"` rather than throwing HTTP 500.
9. **Python Internal Working:** `routes_abdm.py:debug_crypto_endpoints()` -> `crypto_abdm.get_key_source()` + `abdm_http_request()` (for ABHA cert) + `build_httpx_client()` (for Gateway JWKS certs).
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically acquires/reuses `GLOBAL_ACCESS_TOKEN` for the ABHA cert probe and auto-detects proxy/direct connection.
11. **Database Operations:** Logs outbound cert request to `abha_api_logs`.
12. **Next Step:** Call M1 Aadhaar/OTP APIs (`crypto_abdm.encrypt_abdm`).
13. **Complete Flow:** `1. GET /api/abdm/crypto/debug -> 2. Probe ABHA cert + Gateway certs -> 3. Return diagnostic statuses.`

---

#### Postman-Only Registration/Discovery Calls (No Local Python Wrapper Routes)
Present in `Milestone_1_.json` (Scan & Share folder), `Milestone_2_*`, and `Milestone_3_*`:
- **Registration of Bridge Services (HIP/HIU):** `POST https://apihspsbx.abdm.gov.in/v4/int/v1/bridges/MutipleHRPAddUpdateServices` (or `https://facilitysbx.abdm.gov.in/v1/bridges/MutipleHRPAddUpdateServices` in M1 collection) — configures facility HRP endpoints on ABDM portal.
- **Find Bridge Service By Service ID:** `GET https://dev.abdm.gov.in/api/hiecm/gateway/v3/bridge-service/serviceId/{{service ID}}`.
- **Find Services By Bridge ID:** `GET https://dev.abdm.gov.in/api/hiecm/gateway/v3/bridge-services`.
- **OpenID Configuration:** `GET https://dev.abdm.gov.in/api/hiecm/gateway/v3/.well-known/openid-configuration`.
- **Gateway Certs Direct:** `GET https://dev.abdm.gov.in/api/hiecm/gateway/v3/certs`.

---

### 5.2 M1 – ABHA Creation and Verification APIs

#### API M1-1: Register Patient / Request Aadhaar Enrolment OTP (ProDoc API 1)
1. **API Purpose:** Initiates ABHA creation for a patient by requesting an Aadhaar OTP from ABDM.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/patients/register`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/enrollment/request/otp` (`config.ABHA_ENROL_REQUEST_OTP_URL`)
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`. Outbound adds `Authorization: Bearer {{ACCESS_TOKEN}}`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "name": "Patient Full Name",
  "dob": "1998-05-15",
  "gender": "M",
  "mobile": "9999999999",
  "aadhaarNumber": "{{AADHAAR_12_DIGITS}}",
  "consent": true
}
```
   - `aadhaarNumber` (`string`, **Required**): 12-digit Aadhaar (spaces/hyphens stripped automatically).
   - `consent` (`boolean`, **Required**): Must be `true`.
   - `patientId` (`int|string`, Optional): Local HMIS ID; if omitted, Python assigns `TMP-<8HEX>` (or matches existing DB row by `mobile`).
   - `name`, `dob`, `gender`, `mobile` (`string`, Optional): Saved in enrolment session context.
7. **Successful Response:**
```json
{
  "success": true,
  "status": "OTP_PENDING",
  "patientId": 11,
  "isTempPatientId": false,
  "transactionId": "e9c21d1a-4b11-4f8a-9c12-abcdef123456",
  "message": "OTP sent to Aadhaar registered mobile number"
}
```
8. **Error Responses:**
   - `400 Bad Request`: Consent not `true`, or Aadhaar not 12 digits (`abha_service.py:359-363`).
   - `400/401/422` (propagated from ABDM): Invalid encrypted loginId (`ABDM-1204` / invalid scope / `900901`).
   - `502 Bad Gateway`: ABDM cert unavailable (`crypto_abdm.get_abdm_public_key`) or missing `txnId` or transport error.
9. **Python Internal Working:** `routes_abdm.py:register_patient()` -> `abha_service.enrol_request_otp()` -> `_resolve_or_create_temp_patient_id()` -> `crypto_abdm.encrypt_abdm()` -> `abdm_http_request()` -> `store.save_m1_otp_session()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Automatically fetches/caches ABDM RSA public certificate and RSA-OAEP-SHA1 encrypts `aadhaarNumber`.
    - Automatically acquires/refreshes `GLOBAL_ACCESS_TOKEN` (and retries once on HTTP `401`).
    - Automatically resolves an existing `PatientId` by `mobile` or mints `TMP-<8hex>` when `patientId` is omitted.
    - Persists `enrol:<txnId>` and `enrol:<patientId>` in `abha_otp_sessions` + `m1_enrolments`.
11. **Database Operations:** Reads `abha_patient_mapping` (if resolving `patientId` by mobile); inserts/updates `abha_otp_sessions` (`enrol:*`); writes `abha_api_logs`.
12. **Next Step:** Call `POST /api/abdm/patients/verify-otp`.
13. **Complete Flow:** `1. ProDoc sends Aadhaar -> 2. Python resolves patientId -> 3. RSA-encrypts Aadhaar -> 4. Calls ABHA /enrollment/request/otp -> 5. Saves txnId & returns OTP_PENDING.`

---

#### API M1-2: Verify Enrolment OTP & Create ABHA (ProDoc API 2)
1. **API Purpose:** Verifies the Aadhaar OTP entered by the patient, creates the ABHA number/address at ABDM, and persists tokens & demographics.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/patients/verify-otp`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/enrollment/enrol/byAadhaar` (`config.ABHA_ENROL_BY_AADHAAR_URL`)
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`. Outbound uses `Bearer {{ACCESS_TOKEN}}`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_ID}}",
  "otp": "{{OTP_6_DIGITS}}",
  "mobile": "9999999999"
}
```
   - `otp` (`string`, **Required**): 6-digit OTP.
   - `transactionId` (`string`, Optional): Auto-resolved from `enrol:<patientId>` / `m1_enrolments` if omitted.
   - `patientId` (`int|string`, Optional), `mobile` (`string`, Optional).
7. **Successful Response:**
```json
{
  "success": true,
  "status": "ABHA_CREATED",
  "patientId": 11,
  "isTempPatientId": false,
  "ABHANumber": "XX-XXXX-XXXX-7132",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "name": "Patient Name",
  "gender": "M",
  "dob": "1998-05-15",
  "message": "ABHA created and linked successfully"
}
```
   *(Note: `ABHANumber` is masked via `mask_abha_number()` in this JSON response; full values are saved in MySQL.)*
8. **Error Responses:**
   - `400 Bad Request`: Missing `otp` or no pending Aadhaar enrolment session found (`abha_service.py:435,448`).
   - `422 Unprocessable Entity` (from ABDM): `ABDM-1204 UIDAI Error code : 400 : Invalid Aadhaar OTP value` or `ABDM-1124` (mobile already linked to 6 ABHA numbers).
9. **Python Internal Working:** `routes_abdm.py:verify_enrolment_otp()` -> `abha_service.enrol_verify_otp()` -> `_find_latest_enrol_session()` -> `encrypt_abdm(otp)` -> `abdm_http_request()` -> `save_m1_token()`, `save_m1_profile()`, `save_m1_linked()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Automatically resolves `transactionId` and `mobile` from `m1_enrolments` / `abha_otp_sessions` (`enrol:*`).
    - Automatically RSA-encrypts `otp` and attaches `consent` (`ABHA_CONSENT_CODE` / `ABHA_CONSENT_VERSION`).
    - Automatically extracts X-token + refresh token (`_extract_token_bundle`) and saves them in `abha_tokens`, full profile in `abha_profiles`, and verified patient mapping in `abha_patient_mapping`.
11. **Database Operations:** Reads `abha_otp_sessions`, `abha_patient_mapping`; writes `abha_tokens` (`M1_USER_TOKEN`), `abha_profiles`, `abha_patient_mapping`, `abha_api_logs`.
12. **Next Step:** Optional `POST /api/abdm/patients/mobile/send-otp` (if communication mobile differs), `POST /api/abdm/patients/abha-suggestions`, or proceed directly to M2 `POST /api/abdm/hip/care-context/register`.
13. **Complete Flow:** `1. Send OTP -> 2. Python resolves txnId & RSA-encrypts OTP -> 3. Calls /enrol/byAadhaar -> 4. Saves X-token, profile & mapping -> 5. Returns ABHA_CREATED.`

---

#### API M1-3: Communication Mobile OTP Send (`CRT_ABHA_108 / 109`)
1. **API Purpose:** Checks whether the patient's communication mobile matches their Aadhaar-linked mobile; if different (or forced), sends an ABDM SMS OTP to verify the communication mobile during enrolment.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/patients/mobile/send-otp`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/enrollment/request/otp` (only if mobile differs from Aadhaar mobile or `forceOtp: true`).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_ID}}",
  "mobile": "9876500000",
  "forceOtp": false,
  "isResend": false
}
```
   - `mobile` / `mobileNo` (`string`, **Required**): 10-digit communication mobile.
   - `patientId`, `transactionId`, `forceOtp`, `isResend` (Optional).
7. **Successful Response (when matching Aadhaar mobile):**
```json
{
  "success": true,
  "verificationRequired": false,
  "sameAsAadhaarMobile": true,
  "transactionId": "e9c21d1a-...",
  "message": "Communication mobile matches Aadhaar-linked mobile; no OTP re-verification required."
}
```
   *(When OTP is sent: `"verificationRequired": true, "sameAsAadhaarMobile": false, "transactionId": "...", "txnId": "...", "mobile": "9876500000", "message": "OTP sent to ******0000"`.)*
8. **Error Responses:** `400` if mobile is not 10 digits or `transactionId` is missing; `429` returned inside JSON if `_check_and_track_otp_resend()` triggers cooldown/max-resend limit.
9. **Python Internal Working:** `routes_abdm.py:send_communication_mobile_otp()` -> `abha_service.enrol_mobile_request_otp()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically resolves `transactionId` from `_find_latest_enrol_session`, compares `abha_profiles.mobile` against input `mobile` to skip redundant ABDM calls, RSA-encrypts `mobile` (`scope: ["abha-enrol", "mobile-verify"], otpSystem: "abdm"`), and enforces resend throttling (`_check_and_track_otp_resend`).
11. **Database Operations:** Reads `abha_otp_sessions`, `abha_profiles`; logs `abha_api_logs`.
12. **Next Step:** Call `POST /api/abdm/patients/mobile/verify-otp` if `verificationRequired` is `true`.
13. **Complete Flow:** `1. POST mobile -> 2. Compare vs Aadhaar mobile -> 3. Skip or RSA-encrypt & call ABHA /request/otp -> 4. Return verificationRequired flag.`

---

#### API M1-4: Communication Mobile OTP Verify (`CRT_ABHA_109`)
1. **API Purpose:** Verifies the SMS OTP sent to a non-Aadhaar communication mobile number during enrolment.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/patients/mobile/verify-otp`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/enrollment/auth/byAbdm` (`config.ABHA_ENROL_AUTH_BY_ABDM_URL`)
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_ID}}",
  "mobile": "9876500000",
  "otp": "{{OTP_6_DIGITS}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "MOBILE_VERIFIED",
  "transactionId": "e9c21d1a-...",
  "message": "Communication mobile number verified successfully."
}
```
8. **Error Responses:** `400` if `transactionId` missing or `otp` != 6 digits; ABDM HTTP error status propagated on invalid/expired OTP; `{"success": False, ...}` if `authResult == "failed"`.
9. **Python Internal Working:** `routes_abdm.py:verify_communication_mobile_otp()` -> `abha_service.enrol_mobile_verify_otp()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves `transactionId` via `_find_latest_enrol_session`, RSA-encrypts OTP, refreshes `GLOBAL_ACCESS_TOKEN` if needed, and updates `abha_patient_mapping.Mobile` on success.
11. **Database Operations:** Reads `abha_otp_sessions`, `abha_patient_mapping`; updates `abha_patient_mapping` (`save_m1_linked`).
12. **Next Step:** Fetch suggested ABHA addresses or link care contexts.
13. **Complete Flow:** `1. POST OTP -> 2. Encrypt & call /enrollment/auth/byAbdm -> 3. Update Mobile in abha_patient_mapping -> 4. Return MOBILE_VERIFIED.`

---

#### API M1-5: Get Suggested ABHA Addresses (`CRT_ABHA_112`)
1. **API Purpose:** Fetches available ABHA address suggestions generated by ABDM for an active enrolment transaction.
2. **HTTP Method:** `GET` or `POST`
3. **Python Endpoint:** `/api/abdm/patients/abha-suggestions`
4. **External ABDM Endpoint:** `GET {{ABHA_BASE_URL}}/abha/api/v3/enrollment/enrol/suggestion` (`config.ABHA_ENROL_SUGGESTION_URL`)
5. **Headers:** Optional `X-API-Key`. Outbound call adds `TRANSACTION_ID: <txnId>`.
6. **Request Body (POST) / Query Params (GET):**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_ID}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "transactionId": "e9c21d1a-...",
  "abhaAddressList": ["patient.name1998", "patientname98"],
  "message": "Suggested ABHA addresses retrieved successfully."
}
```
8. **Error Responses:** `400` if `transactionId` cannot be resolved; `401 ABDM-1017 Invalid Transaction Id` from ABDM if expired.
9. **Python Internal Working:** `routes_abdm.py:get_abha_address_suggestions()` -> `abha_service.enrol_abha_suggestions()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically resolves `transactionId` from `_find_latest_enrol_session` using `patientId` and injects `TRANSACTION_ID` header for ABDM.
11. **Database Operations:** Reads `abha_otp_sessions`.
12. **Next Step:** Call `POST /api/abdm/patients/abha-address`.
13. **Complete Flow:** `1. Request suggestions -> 2. Resolve txnId -> 3. GET /enrol/suggestion -> 4. Return abhaAddressList.`

---

#### API M1-6: Create Custom / Preferred ABHA Address (`CRT_ABHA_112`)
1. **API Purpose:** Validates ABHA address formatting rules locally (`validate_abha_address_policy`) and sets the patient's preferred ABHA address on ABDM.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/patients/abha-address`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/enrollment/enrol/abha-address` (`config.ABHA_ENROL_ABHA_ADDRESS_URL`)
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_ID}}",
  "abhaAddress": "{{ABHA_ADDRESS}}",
  "preferred": 1
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "transactionId": "e9c21d1a-...",
  "healthIdNumber": "91-XXXX-XXXX-XXXX",
  "preferredAbhaAddress": "{{ABHA_ADDRESS}}",
  "message": "ABHA address updated successfully."
}
```
   *(If address already exists on ABDM, returns HTTP 200 with `{"success": false, "alreadyExists": true, "abhaAddress": ..., "message": "ABHA address already exists."}`.)*
8. **Error Responses:** `400` on missing `transactionId`/`abhaAddress` or local policy violation; ABDM HTTP error otherwise.
9. **Python Internal Working:** `routes_abdm.py:create_custom_abha_address()` -> `abha_service.enrol_create_abha_address()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves `transactionId` by `patientId`, validates ABHA policy locally before calling ABDM, and updates `abha_patient_mapping.ABHAAddress`.
11. **Database Operations:** Reads `abha_otp_sessions`, `abha_patient_mapping`; updates `abha_patient_mapping`.
12. **Next Step:** Proceed to M2 Care Context Registration.
13. **Complete Flow:** `1. Validate ABHA syntax -> 2. POST /enrol/abha-address -> 3. Update preferredAbhaAddress in MySQL -> 4. Return confirmation.`

---

#### API M1-7: Search Existing ABHA & OTP Login (3 Stages in 1 Endpoint — ProDoc API 3)
1. **API Purpose:** Unified 3-stage workflow (`action`: `SEARCH` -> `REQUEST_OTP` -> `VERIFY_OTP`) to discover existing ABHA accounts by mobile, send a login OTP, verify ownership, and obtain an X-token + `verificationId`.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/abha/search`
4. **External ABDM Endpoints:**
   - `SEARCH`: `POST {{ABHA_BASE_URL}}/abha/api/v3/profile/account/abha/search`
   - `REQUEST_OTP`: `POST {{ABHA_BASE_URL}}/abha/api/v3/profile/login/request/otp` (or `/phr/web/login/abha/request/otp` for `abha-address` mode)
   - `VERIFY_OTP`: `POST {{ABHA_BASE_URL}}/abha/api/v3/profile/login/verify` (or `/phr/web/login/abha/verify`) + profile fetch `/profile/account` or `/phr/web/login/profile/abha-profile`
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body (3 Stages):**
   - **Stage A (`SEARCH`):**
```json
{
  "action": "SEARCH",
  "patientId": "{{PATIENT_ID}}",
  "searchType": "MOBILE",
  "searchValue": "9999999999"
}
```
   - **Stage B (`REQUEST_OTP`):**
```json
{
  "action": "REQUEST_OTP",
  "patientId": "{{PATIENT_ID}}",
  "searchTxnId": "{{OPTIONAL_SEARCH_TXN_ID}}",
  "selectedIndex": 0,
  "verificationMode": "mobile"
}
```
     *(Also supports `"verificationMode": "aadhaar"`, or searching/logging in directly via `"abhaAddress"` / `"abhaNumber"`.)*
   - **Stage C (`VERIFY_OTP`):**
```json
{
  "action": "VERIFY_OTP",
  "patientId": "{{PATIENT_ID}}",
  "otpTxnId": "{{OPTIONAL_OTP_TXN_ID}}",
  "otp": "{{OTP_6_DIGITS}}"
}
```
7. **Successful Responses:**
   - **Stage A:** `{"success": true, "patientId": 11, "isTempPatientId": false, "searchTxnId": "...", "matches": [{"index": 0, "ABHANumber": "...", "abhaAddress": "...", "name": "...", "gender": "M", "dob": "..."}], "message": "ABHA search completed"}`
   - **Stage B:** `{"success": true, "status": "OTP_SENT", "patientId": 11, "searchTxnId": "...", "otpTxnId": "...", "selectedAccount": {...}, "message": "OTP sent to registered mobile number"}`
   - **Stage C:** `{"success": true, "status": "VERIFIED", "patientId": 11, "verificationId": "VERIF-...", "ABHANumber": "...", "ABHAAddress": "...", "name": "...", "gender": "M", "dob": "...", "message": "ABHA ownership verified successfully. Call API 4 to link it."}`
8. **Error Responses:**
   - `400 Bad Request`: Missing `searchTxnId` (Stage B) or `otpTxnId`/`otp` (Stage C).
   - `success: false, errorCode: "ABHA_NOT_FOUND"` (Stage A) or `status: "VERIFICATION_FAILED"` (Stage C when ABDM rejects OTP).
9. **Python Internal Working:** `routes_abdm.py:search_existing_abha()` -> `abha_service.search_abha()` -> `_search_stage_a()` / `_search_stage_b()` / `_search_stage_c()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Assigns `TMP-*` if `patientId` omitted on `SEARCH`, and resolves `patientId` back from `m1_searches` / `m1_otp_txns` in Stages B and C.
    - Stage B automatically resolves `searchTxnId` from `m1_searches` / `abha_searches`, encrypts the selected ABHA `index` (or Aadhaar/ABHA number) with RSA, and saves `search:<otpTxnId>` in `abha_otp_sessions` + `m1_otp_txns`.
    - Stage C automatically resolves `otpTxnId` from RAM or `abha_otp_sessions` (`SessionKey LIKE 'search:%'`), RSA-encrypts OTP, fetches the live profile using the new X-token, stores X-token/profile/mapping, and issues `VERIF-<8HEX>`.
11. **Database Operations:** Reads/writes `abha_searches`, `abha_otp_sessions`, `abha_tokens`, `abha_profiles`, `abha_patient_mapping`, `abha_api_logs`.
12. **Next Step:** Call `POST /api/abdm/patients/link-existing` (`API M1-8`).
13. **Complete Flow:** `1. SEARCH by mobile -> 2. REQUEST_OTP on selectedIndex -> 3. VERIFY_OTP -> 4. Receive verificationId -> 5. Call link-existing.`

---

#### API M1-8: Link Verified Existing ABHA to ProDoc Patient (ProDoc API 4)
1. **API Purpose:** Validates the OTP-verified `verificationId` from API M1-7 Stage C and links the ABHA account permanently to the hospital's real `patientId` (promoting any `TMP-*` temporary ID).
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/patients/link-existing` (alias: `/api/abdm/abha/link-existing`)
4. **External ABDM Endpoint:** None (local verification & MySQL persistence).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "tempPatientId": "{{OPTIONAL_TMP_ID}}",
  "verificationId": "{{OPTIONAL_VERIFICATION_ID}}",
  "abhaNumber": "{{OPTIONAL_ABHA_NUMBER}}",
  "abhaAddress": "{{OPTIONAL_ABHA_ADDRESS}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "LINKED",
  "patientId": 11,
  "isTempPatientId": false,
  "ABHANumber": "91-XXXX-XXXX-7132",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "message": "Existing ABHA linked successfully"
}
```
   *(Includes `"replacedTempPatientId": "TMP-..."` when a temporary patient record was promoted.)*
8. **Error Responses:** Returns `success: false, errorCode: "ABHA_LINK_FAILED"` if neither `patientId` nor `ABHA` identifiers / verification session exist.
9. **Python Internal Working:** `routes_abdm.py:link_existing_abha()` -> `abha_service.link_existing_abha()` -> `store.promote_temp_patient_id()` + `save_m1_token()` + `save_m1_profile()` + `save_m1_linked()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Auto-resolves `verificationId` from `m1_verifications` or MySQL `abha_otp_sessions` (`verif:*` / `verif_pat:*`).
    - When `tempPatientId` (`TMP-*`) is detected alongside a real `patientId`, `promote_temp_patient_id()` atomically migrates rows across `abha_patient_mapping`, `abha_profiles`, `abha_tokens`, `abha_care_contexts`, `abha_consent_requests`, `abha_health_information_transfers`, `abha_health_records`, `abha_otp_sessions`, and `abha_api_logs`.
11. **Database Operations:** Reads `abha_otp_sessions`, `abha_searches`; updates/inserts across all 9 patient-scoped tables if promoting `TMP-*`, plus `abha_patient_mapping`, `abha_profiles`, `abha_tokens`.
12. **Next Step:** Call `POST /api/abdm/patients/profile` or M2 `POST /api/abdm/hip/care-context/register`.
13. **Complete Flow:** `1. POST patientId/verificationId -> 2. Validate OTP session -> 3. Promote TMP-* if present -> 4. Persist LINKED mapping.`

---

#### API M1-9: Get Patient ABHA Profile (ProDoc API 5)
1. **API Purpose:** Fetches the patient's ABHA profile live from ABDM using their stored X-token (auto-refreshing via R-token if expired), or falls back to saved MySQL profile data.
2. **HTTP Method:** `POST` or `GET`
3. **Python Endpoints:** `POST /api/abdm/patients/profile`, `POST /api/abdm/patients/abha-profile`, `POST /api/abdm/abha/profile`, `POST`/`GET /api/abdm/patients/{patientId}/profile`, `POST`/`GET /api/abdm/patients/{patientId}/abha-profile`
4. **External ABDM Endpoint:** `GET {{ABHA_BASE_URL}}/abha/api/v3/profile/account` (and/or `/abha/api/v3/phr/web/login/profile/abha-profile`).
5. **Headers:** Optional `X-API-Key`. Outbound call sends `Authorization: Bearer {{ACCESS_TOKEN}}`, `X-token: Bearer {{USER_X_TOKEN}}`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body (POST):** `{"patientId": "{{PATIENT_ID}}"}` (also accepts `regNo`).
7. **Successful Response:**
```json
{
  "success": true,
  "patientId": 11,
  "abhaProfile": {
    "ABHANumber": "{{ABHA_NUMBER}}",
    "ABHAAddress": "{{ABHA_ADDRESS}}",
    "name": "Patient Name",
    "gender": "M",
    "dob": "1998-05-15"
  },
  "message": "ABHA profile retrieved successfully"
}
```
8. **Error Responses:** `success: false, errorCode: "ABHA_PROFILE_NOT_FOUND"` if missing `patientId` or no token/DB record exists.
9. **Python Internal Working:** `routes_abdm.py:get_patient_abha_profile_*` -> `abha_service.get_patient_profile()` -> `_resolve_m1_token_for_patient()` -> `_m1_get_first_200()` -> fallback `get_m1_linked()` / `get_m1_profile()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically resolves the patient's `X-token` from `abha_tokens` (by `patientId` or linked `ABHAAddress`), preemptively refreshes expired `X-token`s via `R-token` (`/request/token`), refreshes `GLOBAL_ACCESS_TOKEN` on gateway 401, and caches results locally.
11. **Database Operations:** Reads/updates `abha_tokens`, `abha_patient_mapping`, `abha_profiles`.
12. **Next Step:** Download ABHA Card (`API M1-10`) or QR (`API M1-11`).
13. **Complete Flow:** `1. Send patientId -> 2. Resolve & refresh X-token -> 3. GET ABHA profile -> 4. Fallback to DB if offline -> 5. Return abhaProfile.`

---

#### API M1-10: Download ABHA Card (ProDoc API 6)
1. **API Purpose:** Downloads the patient's official ABHA Card as Base64-encoded PDF or PNG.
2. **HTTP Method:** `POST` or `GET`
3. **Python Endpoints:** `POST /api/abdm/patients/card`, `/patients/abha-card`, `/abha/card`; `POST`/`GET /api/abdm/patients/{patientId}/card`, `/patients/{patientId}/abha-card`
4. **External ABDM Endpoint:** `GET {{ABHA_BASE_URL}}/abha/api/v3/profile/account/abha-card` (and `/download-abha-card` / `/phr/web/login/profile/abha/phr-card`).
5. **Headers:** Optional `X-API-Key`. Outbound uses `Bearer {{ACCESS_TOKEN}}` + `X-token: Bearer {{USER_X_TOKEN}}`.
6. **Request Body (POST):** `{"patientId": "{{PATIENT_ID}}", "format": "PDF"}`.
7. **Successful Response:**
```json
{
  "success": true,
  "patientId": 11,
  "fileName": "ABHA_11.pdf",
  "contentType": "application/pdf",
  "fileBase64": "JVBERi0xLjQK...",
  "message": "ABHA card retrieved successfully"
}
```
8. **Error Responses:** Returns `{"success": false, "errorCode": "ABHA_CARD_NOT_FOUND", ...}` if no active X-token or ABDM rejects and no cached card exists.
9. **Python Internal Working:** `routes_abdm.py:get_patient_abha_card_*` -> `abha_service.get_patient_card()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves & auto-refreshes `X-token`, tries both ABHA card and PHR card URLs, Base64-encodes binary PDF/PNG responses, and caches `cachedCardBase64` inside `abha_profiles`.
11. **Database Operations:** Reads `abha_tokens`, `abha_patient_mapping`; updates `abha_profiles` cache.
12. **Next Step:** Display/print PDF in ProDoc UI or proceed to M2.
13. **Complete Flow:** `1. Send patientId -> 2. Resolve X-token -> 3. Fetch binary/JSON card -> 4. Cache & return Base64.`

---

#### API M1-11: Get Patient ABHA QR Code (ProDoc API 7)
1. **API Purpose:** Retrieves the patient's personal ABHA QR code image as Base64.
2. **HTTP Method:** `POST` or `GET`
3. **Python Endpoints:** `POST /api/abdm/patients/qr`, `/patients/abha-qr`, `/abha/qr`; `POST`/`GET /api/abdm/patients/{patientId}/qr`, `/patients/{patientId}/abha-qr`
4. **External ABDM Endpoint:** `GET {{ABHA_BASE_URL}}/abha/api/v3/profile/account/qrCode` (or `/phr/web/login/profile/abha/qr-code`).
5. **Headers:** Optional `X-API-Key`. Outbound sends `X-token`.
6. **Request Body (POST):** `{"patientId": "{{PATIENT_ID}}"}`.
7. **Successful Response:**
```json
{
  "success": true,
  "patientId": 11,
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "qrCodeBase64": "iVBORw0KGgoAAA...",
  "message": "ABHA QR code generated successfully"
}
```
8. **Error Responses:** `success: false, errorCode: "ABHA_QR_NOT_FOUND"` when X-token is missing/expired without cached QR.
9. **Python Internal Working:** `routes_abdm.py:get_patient_abha_qr_*` -> `abha_service.get_patient_qr()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Same automatic `X-token` resolution/refresh and `cachedQrBase64` caching in `abha_profiles` as API M1-10.
11. **Database Operations:** Reads `abha_tokens`; updates `abha_profiles`.
12. **Next Step:** Render QR image in ProDoc.
13. **Complete Flow:** `1. Send patientId -> 2. Resolve X-token -> 3. GET qrCode -> 4. Cache & return Base64.`

---

#### API M1-12: Scan & Share — Generate Facility Counter QR
1. **API Purpose:** Generates the OPD counter QR code JSON payload + PNG Base64 image for patients to scan via the ABHA PHR mobile app.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/scan-share/generate-qr`
4. **External ABDM Endpoint:** None (generated locally with `qrcode` Python library if installed).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "hipId": "{{OPTIONAL_HIP_ID}}",
  "counterId": "REG-01",
  "facilityName": "{{OPTIONAL_FACILITY_NAME}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "hipId": "{{ABDM_HIP_ID}}",
  "counterId": "REG-01",
  "facilityName": "{{FACILITY_NAME}}",
  "qrCodeString": "{\"hipId\": \"...\", \"counterId\": \"REG-01\", \"facilityName\": \"...\", \"intent\": \"ABDM_FACILITY_REGISTRATION\"}",
  "qrCodeBase64": "data:image/png;base64,...",
  "message": "Scan & Share Facility Counter QR code generated successfully"
}
```
8. **Error Responses:** Logs warning and returns `"qrCodeBase64": ""` if `qrcode` library is missing (still returns `qrCodeString`).
9. **Python Internal Working:** `routes_abdm.py:generate_scan_share_qr()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Defaults omitted `hipId`, `counterId`, and `facilityName` directly from `config.HIP_ID`, `config.DEFAULT_COUNTER_ID`, and `config.FACILITY_NAME`.
11. **Database Operations:** None (audited in `abha_api_logs`).
12. **Next Step:** Patient scans QR in ABHA app -> ABDM triggers API M1-13 (`/api/v3/hip/patient/share`).
13. **Complete Flow:** `1. POST generate-qr -> 2. Populate facility metadata -> 3. Render PNG Base64 -> 4. Return QR.`

---

#### API M1-13: Scan & Share — Patient Profile Share Webhook (`SHARE_PATIENT_PROFILE_701/702`)
1. **API Purpose:** Receives patient demographics shared by the ABHA mobile app, assigns or reuses a hospital `patientId` + queue `tokenNumber`, saves the patient, and sends `/on-share` acknowledgement back to ABDM.
2. **HTTP Method:** `POST`
3. **Python Endpoint (Inbound Webhook):** `/api/v3/hip/patient/share` (legacy alias: `/v1.0/patients/profile/share`)
4. **External ABDM Endpoint (Outbound Callback Sent by Python):** `POST {{ABDM_BASE_URL}}/api/hiecm/patient-share/v3/on-share` (`config.ABDM_PATIENT_ON_SHARE_URL`)
5. **Headers:** Inbound expects `request-id` and `x-hip-id`; outbound sends `Bearer {{ACCESS_TOKEN}}`, `X-HIP-ID`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body (from ABDM):**
```json
{
  "requestId": "{{ABDM_REQUEST_UUID}}",
  "metaData": {"context": "REG-01"},
  "profile": {
    "patient": {
      "abhaNumber": "91-XXXX-XXXX-XXXX",
      "abhaAddress": "{{ABHA_ADDRESS}}",
      "name": "Patient Name",
      "gender": "M",
      "dob": "1998-05-15",
      "mobile": "9999999999"
    }
  }
}
```
7. **Successful Response:**
```json
{
  "acknowledgement": {
    "status": "SUCCESS",
    "profile": {
      "context": "REG-01",
      "tokenNumber": "101",
      "expiry": 3600,
      "patientId": "11"
    }
  },
  "success": true,
  "tokenNumber": "101",
  "patientId": "11",
  "counterContext": "REG-01",
  "onShareStatus": "HTTP_202",
  "onShareError": null,
  "message": "Patient registered via Scan & Share. Issued Queue Token: 101"
}
```
8. **Error Responses:** If `/on-share` returns `>= 400` or fails network transport, captures `onShareStatus` (`HTTP_4xx` / `FAILED`) and `onShareError` while still returning the queue token response cleanly.
9. **Python Internal Working:** `routes_abdm.py:handle_patient_profile_share()` -> MySQL deduplication lookup -> `save_m1_linked()` -> `abdm_http_request("POST", config.ABDM_PATIENT_ON_SHARE_URL)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Reuses existing `PatientId` in `abha_patient_mapping` if `ABHAAddress`, `ABHANumber`, or `(PatientName + Mobile + Gender)` already exists (NHA `SHARE_PATIENT_PROFILE_702`). Otherwise issues `SS-<6HEX>`.
    - Computes sequential queue `tokenNumber` (`100 + (count + 1) % 900`).
    - Automatically transmits `/patient-share/v3/on-share` ACK back to ABDM with `GLOBAL_ACCESS_TOKEN`.
11. **Database Operations:** Reads/inserts `abha_patient_mapping` (`Status = 'REGISTERED_BY_SCAN_SHARE'`).
12. **Next Step:** Counter clerk looks up patient via `POST /api/abdm/scan-share/process-token`.
13. **Complete Flow:** `1. ABDM posts profile/share -> 2. Python deduplicates or creates PatientId -> 3. Saves mapping & computes token -> 4. POSTs /v3/on-share to ABDM -> 5. Returns tokenNumber.`

---

#### API M1-14: Scan & Share — Process Counter Token
1. **API Purpose:** Counter clerk looks up a patient who shared their profile via Scan & Share using `tokenNumber` or `patientId`, marking their registration `REGISTERED`.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/scan-share/process-token`
4. **External ABDM Endpoint:** None.
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "tokenNumber": "101",
  "patientId": "{{OPTIONAL_PATIENT_ID}}",
  "hipId": "{{OPTIONAL_HIP_ID}}",
  "counterId": "REG-01"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "REGISTERED",
  "tokenNumber": "101",
  "patientId": "11",
  "hipId": "{{ABDM_HIP_ID}}",
  "counterId": "REG-01",
  "patient": {"patientId": "11", "name": "...", "gender": "M", "dob": "...", "mobile": "...", "ABHANumber": "...", "ABHAAddress": "...", "status": "VERIFIED"},
  "message": "Token 101 processed successfully. Patient 11 registered via Scan & Share."
}
```
8. **Error Responses:** `400 Bad Request` if neither `patientId` nor a matching `tokenNumber` is found.
9. **Python Internal Working:** `routes_abdm.py:process_scan_share_token()` -> `get_m1_linked()` / `load_all_m1_linked()` -> `save_m1_linked(..., status="REGISTERED")`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically resolves `patientId` and patient demographics by scanning linked records for `tokenNumber` when `patientId` is omitted.
11. **Database Operations:** Reads and updates `abha_patient_mapping`.
12. **Next Step:** Register care contexts for the newly registered OPD patient (`M2`).
13. **Complete Flow:** `1. Clerk enters tokenNumber -> 2. Python finds patient in abha_patient_mapping -> 3. Updates status to REGISTERED -> 4. Returns patient details.`

---

#### Additional Flows in `Milestone_1_.json` Not Exposed as Local Python Routes
The raw NHA `Milestone_1_.json` collection (143 requests) includes upstream NHA calls beyond this middleware's M1 scope. The middleware **intentionally omits** local wrapper endpoints for:
- Driving Licence enrolment (`/enrollment/enrol/byDocument`), Biometric/Fingerprint/Face/Iris enrolment or login (`authData.bio`/`face`/`iris`), and Password-based ABHA login (`/profile/login/search`).
- Child ABHA management (`/enrollment/profile/children`, `PATCH /profile/account` child flows) and Benefit APIs (`/profile/benefit/*`).
- Email verification links, profile photo change (`PATCH /profile/account`), mobile/email update (`request/otp` + `verify` under `/profile/account`), Re-KYC, Set Password, Deactivate/Delete/Reactivate ABHA, Forgot ABHA / Enrolment Retrieval, and Logout (`/profile/account/request/logout`).

---

### 5.3 ProDoc OPD Integration APIs (`frmRegisterABHAPatient`)

#### API OPD-1: OPD Send Login OTP
1. **API Purpose:** Sends an ABDM login OTP using Mobile, ABHA Number, ABHA Address, or Aadhaar Number for ProDoc's existing-patient OPD screen.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/register-patient/send-otp`, `/api/abdm/register-patient/abhano-send-otp`, `/api/abdm/abha/send-otp`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/profile/login/request/otp` (or `/abha/api/v3/phr/web/login/abha/request/otp` for ABHA address).
5. **Headers:** Optional `X-API-Key`, optional `X-Patient-Id`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "mobile": "9999999999"
}
```
   *(Alternatives: pass `abhaNumber`, `ABHANumber`, `abhaAddress`, `aadhaarNumber`, or `searchValue`; `patientId` also accepted via `?patientId=`, `regNo`, or `X-Patient-Id` header.)*
7. **Successful Response:**
```json
{
  "success": true,
  "transactionId": "f1e2d3c4-...",
  "txnId": "f1e2d3c4-...",
  "loginHint": "mobile",
  "otpSystem": "abdm",
  "scope": ["abha-login", "mobile-verify"],
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "91-XXXX-XXXX-7132",
  "abhaNumber": "91-XXXX-XXXX-7132",
  "message": "OTP sent successfully"
}
```
8. **Error Responses:** Returns JSON `{"success": false, "transactionId": "", "message": ..., "abdm_status": ...}` on ABDM rejection.
9. **Python Internal Working:** `routes_abdm.py:prodoc_register_patient_send_otp()` -> `abha_service.send_patient_abha_otp()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically classifies input identifier type (`abha-number`, `abha-address`, `aadhaar`, `mobile`), selects the matching ABDM scope (`["abha-login", "aadhaar-verify"]` vs `"mobile-verify"` vs `"abha-address-login"`), RSA-encrypts identifier, acquires `GLOBAL_ACCESS_TOKEN`, and saves transaction context in `abha_otp_sessions` + `m1_otp_txns`.
11. **Database Operations:** Inserts/updates `abha_otp_sessions`; writes `abha_api_logs`.
12. **Next Step:** Call `POST /api/abdm/register-patient/verify-otp`.
13. **Complete Flow:** `1. ProDoc sends mobile/ABHA/Aadhaar -> 2. Python detects mode & RSA-encrypts -> 3. Calls ABDM /login/request/otp -> 4. Saves txnId in MySQL & returns.`

---

#### API OPD-2: OPD Verify Login OTP
1. **API Purpose:** Verifies the OPD login OTP, handles single vs multi-account ABHA responses, and fetches full profile details when immediately authorized.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/register-patient/verify-otp`, `/api/abdm/register-patient/abhano-verify-otp`, `/api/abdm/abha/verify-otp`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/profile/login/verify` (or `/phr/web/login/abha/verify`), plus optional `GET /profile/account` / `/phr/web/login/profile/abha-profile`.
5. **Headers:** Optional `X-API-Key`, optional `X-Patient-Id`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_ID}}",
  "otp": "{{OTP_6_DIGITS}}",
  "mobile": "9999999999"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "message": "OTP Verified Successfully and Profile Details Retrieved",
  "transactionId": "f1e2d3c4-...",
  "txnId": "f1e2d3c4-...",
  "token": "{{USER_X_TOKEN}}",
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "91-XXXX-XXXX-7132",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "name": "Patient Name",
  "gender": "M",
  "dob": "1998-05-15",
  "accounts": [...]
}
```
8. **Error Responses:** Returns `{"success": false, "message": ..., "abdm_status": ...}` on wrong/expired OTP.
9. **Python Internal Working:** `routes_abdm.py:prodoc_register_patient_verify_otp()` -> `abha_service.verify_patient_abha_otp()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves `transactionId` from `m1_otp_txns` or MySQL `abha_otp_sessions` using `patientId`/`mobile`/`abhaNumber`, auto-detects `loginHint`/`scope`, RSA-encrypts OTP, fetches profile if `X-token` is returned, and stores tokens + profile + mapping in MySQL.
11. **Database Operations:** Reads `abha_otp_sessions`; writes `abha_tokens`, `abha_profiles`, `abha_patient_mapping`.
12. **Next Step:** If multiple accounts returned in `accounts[]`, call `POST /api/abdm/register-patient/verify-user` or `/profile-details`; otherwise call `/link`.
13. **Complete Flow:** `1. Send OTP -> 2. Resolve txnId & RSA-encrypt OTP -> 3. Verify on ABDM -> 4. Persist X-token & profile -> 5. Return accounts/profile.`

---

#### API OPD-3: OPD Verify User (Multi-Account Selection)
1. **API Purpose:** Selects one ABHA Number from the multi-account list returned after mobile/Aadhaar login OTP verification and exchanges the temporary `T-token` for an account-scoped `X-token`.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/register-patient/verify-user`, `/api/abdm/abha/verify-user`, `/api/abdm/profile/login/verify/user`
4. **External ABDM Endpoint:** `POST {{ABHA_BASE_URL}}/abha/api/v3/profile/login/verify/user` (`config.ABHA_VERIFY_USER_URL`)
5. **Headers:** Optional `X-API-Key`. Outbound sends `T-token: Bearer {{T_TOKEN}}`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "ABHANumber": "91-XXXX-XXXX-7132",
  "txnId": "{{OPTIONAL_TXN_ID}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "message": "User verified successfully",
  "token": "{{USER_X_TOKEN}}",
  "expiresIn": 1800,
  "refreshToken": "{{REFRESH_TOKEN}}",
  "patientId": 11,
  "ABHANumber": "91-XXXX-XXXX-7132",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "txnId": "f1e2d3c4-..."
}
```
8. **Error Responses:** Returns `{"success": false, "message": ..., "detail": "ABDM OTP transaction session expired..."}` if both ABDM rejects and no cached X-token exists.
9. **Python Internal Working:** `routes_abdm.py:prodoc_verify_user()` -> `abha_service.verify_user_account()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves `txnId` and `T-token` from stored OTP session, computes real JWT expiry (`_compute_token_expires_in`), and falls back to saved `X-token` if ABDM rejects due to an already-used single-account session.
11. **Database Operations:** Reads `abha_otp_sessions`; writes `abha_tokens`, `abha_patient_mapping`.
12. **Next Step:** Call `POST /api/abdm/register-patient/profile-details`.
13. **Complete Flow:** `1. Send ABHANumber + patientId -> 2. Auto-attach T-token -> 3. Call /login/verify/user -> 4. Save & return X-token.`

---

#### API OPD-4: OPD Fetch Profile Details (Combined Verify-User + Profile)
1. **API Purpose:** Fetches complete ABHA demographics (`firstName`, `middleName`, `lastName`, `dob`, `gender`, `profilePhoto`, `address`) for OPD UI autofill and optionally compares them against ProDoc `enteredData`.
2. **HTTP Method:** `POST` or `GET`
3. **Python Endpoints:** `/api/abdm/register-patient/profile-details`, `/get-abha-profile`, `/select-account`, `/get-profile`, `/api/abdm/profile/account`, `/api/abdm/patients/abha-profile-details`
4. **External ABDM Endpoint:** Optionally `POST .../profile/login/verify/user` followed by `GET .../profile/account` (or `/phr/web/login/profile/abha-profile`).
5. **Headers:** Optional `X-API-Key`, optional `X-token` / `Authorization: Bearer`.
6. **Request Body (POST):**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "enteredData": {
    "name": "Entered Patient Name"
  }
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "message": "Patient profile details retrieved successfully",
  "patientId": 11,
  "firstName": "First",
  "middleName": "",
  "lastName": "Last",
  "name": "First Last",
  "dob": "1998-05-15",
  "gender": "M",
  "mobile": "9999999999",
  "ABHANumber": "91-XXXX-XXXX-7132",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "comparison": {
    "entered": {"name": "Entered Patient Name"},
    "abdm": {"name": "First Last"}
  }
}
```
8. **Error Responses:** Returns `success: false` if neither active `X-token` nor cached profile exists.
9. **Python Internal Working:** `routes_abdm.py:prodoc_get_profile_details()` -> `abha_service.select_account_get_profile()` -> `abha_service.get_patient_profile_details()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically resolves/refreshes `X-token` if header omitted, transparently chains `verify_user_account` if only `T-token` exists, splits full names into first/middle/last, and returns side-by-side `comparison` when `enteredData` is sent.
11. **Database Operations:** Reads/writes `abha_tokens`, `abha_profiles`, `abha_patient_mapping`.
12. **Next Step:** Call `POST /api/abdm/register-patient/link`.
13. **Complete Flow:** `1. Send patientId -> 2. Resolve X-token -> 3. GET /profile/account -> 4. Save & return structured profile.`

---

#### API OPD-5: OPD Link ABHA to Patient Record
1. **API Purpose:** Confirms and commits the ABHA link for the ProDoc OPD patient registration number (`patientId`/`regNo`), promoting any `TMP-*` record.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/register-patient/link`, `/api/abdm/abha/link-patient`
4. **External ABDM Endpoint:** None (local persistence).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "regNo": "{{PATIENT_ID}}",
  "abhaNumber": "{{OPTIONAL_ABHA_NUMBER}}",
  "abhaAddress": "{{OPTIONAL_ABHA_ADDRESS}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "LINKED",
  "message": "ABHA details successfully registered for patient 11",
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "91-XXXX-XXXX-7132",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "name": "First Last"
}
```
8. **Error Responses:** Returns `success: false` if `patientId`/`regNo` is missing or no ABHA details were verified/passed.
9. **Python Internal Working:** `routes_abdm.py:prodoc_register_patient_link()` -> `abha_service.register_patient_abha_link()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-fills missing `ABHANumber`/`ABHAAddress`/name from `abha_profiles` / `abha_patient_mapping` and promotes any `TMP-*` IDs into `patientId`.
11. **Database Operations:** Writes `abha_patient_mapping`, `abha_profiles` (plus promotion across patient tables if `TMP-*` existed).
12. **Next Step:** Proceed to M2 Care Context Registration (`API M2-2`).
13. **Complete Flow:** `1. POST link -> 2. Merge DB profile/demographics -> 3. Persist LINKED row -> 4. Return patient mapping.`

---

#### API OPD-6: OPD ABHA Transaction Status Snapshot
1. **API Purpose:** Returns active OTP sessions, active verifications, and all linked patients for quick OPD troubleshooting.
2. **HTTP Method:** `GET`
3. **Python Endpoints:** `/api/abdm/register-patient/status`, `/api/abdm/abha/status`
4. **External ABDM Endpoint:** None.
5. **Headers:** Optional `X-API-Key`.
6. **Request Body:** None (`GET`).
7. **Successful Response:** `{"otp_transactions": {...}, "active_verifications": {...}, "linked_patients": {...}}`.
8. **Error Responses:** Standard `401` if `PRODOC_API_KEY` fails.
9. **Python Internal Working:** `routes_abdm.py:prodoc_register_patient_status()` -> `store.load_all_m1_linked()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    No special automatic processing is performed by Python for this API.
11. **Database Operations:** Reads `abha_patient_mapping`.
12. **Next Step:** Continue OPD workflow based on status.
13. **Complete Flow:** `1. GET status -> 2. Read RAM OTP/verifications + MySQL linked patients -> 3. Return snapshot.`

---
### 5.4 M2 – HIP Care Context Linking APIs

#### API M2-1: Generate Link Token (`X-LINK-TOKEN`)
1. **API Purpose:** Requests a 180-day ABDM `X-LINK-TOKEN` for a patient's ABHA address so the HIP can link care contexts on their behalf.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/link-token` (query param `?wait_for_webhook=true`, default `true`)
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/v3/token/generate-token` (`config.GENERATE_TOKEN_URL`)
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`. Outbound adds `Bearer {{ACCESS_TOKEN}}`, `X-HIP-ID`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "abhaAddress": "{{OPTIONAL_ABHA_ADDRESS}}",
  "name": "{{OPTIONAL_NAME}}",
  "yearOfBirth": 1998,
  "gender": "M",
  "abhaNumber": "{{OPTIONAL_ABHA_NUMBER}}",
  "hipId": "{{OPTIONAL_HIP_ID}}"
}
```
7. **Successful Response:**
```json
{
  "request_id": "11223344-5566-7788-99aa-bbccddeeff00",
  "http_status": 202,
  "status": "SUCCESS",
  "callback_read": {...},
  "saved_link_token": {
    "abhaAddress": "{{ABHA_ADDRESS}}",
    "linkToken": "{{LINK_TOKEN_JWT}}"
  },
  "resolvedDemographics": {
    "patientId": "11",
    "abhaAddress": "{{ABHA_ADDRESS}}",
    "name": "Patient Name",
    "gender": "M",
    "yearOfBirth": 1998
  },
  "message": "Link token received successfully for {{ABHA_ADDRESS}}"
}
```
   *(If the async callback does not arrive within `CALLBACK_WAIT_SECONDS`, returns `"status": "PENDING"` and stores a `PENDING` `LINK-TOKEN` row in `abha_care_contexts`.)*
8. **Error Responses:**
   - `400 Bad Request`: Missing `ABDM_HIP_ID` or missing any of `abhaAddress`, `name`, `gender`, `yearOfBirth` (`routes_abdm.py:678-684`).
   - `ABDM-1092 Duplicate Link token request` (returned inside `callback_read` / immediate response if ABDM already issued an active token for `(HIP_ID, abhaAddress)` elsewhere).
   - `502 Bad Gateway`: Gateway unreachable or proxy auth error.
9. **Python Internal Working:** `routes_abdm.py:generate_link_token()` -> `_resolve_patient_demographics_from_db()` -> `send_to_abdm()` -> `wait_for_callback()` -> `save_care_context()` + `webhook_reader.process_callback()` (`save_token`).
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Automatically resolves `abhaAddress`, `name`, `gender` (`_normalize_gender`), `yearOfBirth` (`_extract_yob`), and `abhaNumber` from MySQL `abha_patient_mapping` + `abha_profiles` when only `patientId` is provided.
    - Automatically manages `GLOBAL_ACCESS_TOKEN` (including 401 retry).
    - Waits for ABDM's async `/api/v3/hip/token/on-generate-token` callback and persists the returned JWT in `abha_tokens` (`TokenType='LINK_TOKEN'`) and `abha_patient_mapping.LinkToken`.
11. **Database Operations:** Reads `abha_patient_mapping`, `abha_profiles`; writes `abha_care_contexts` (`ReferenceNumber='LINK-TOKEN'`), `abha_tokens`, `abha_patient_mapping`, `abha_api_logs`.
12. **Next Step:** Call `POST /api/abdm/hip/care-context/register`.
13. **Complete Flow:** `1. POST patientId -> 2. Resolve demographics from MySQL -> 3. POST /v3/token/generate-token -> 4. Wait for on-generate-token callback -> 5. Save JWT & return.`

---

#### API M2-2: Register Care Contexts (1-Click Complete Linking — ProDoc API 8)
1. **API Purpose:** Registers one or multiple hospital encounters (`careContexts`) for a patient with ABDM, saves `clinicalData` locally for future FHIR exchange, and auto-generates `X-LINK-TOKEN` if missing or expired.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/hip/care-context/register`, `/link/carecontext`, `/care-context/register`
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/hip/v3/link/carecontext` (`config.CARE_CONTEXT_URL`; may also call `ABDM_GENERATE_TOKEN_URL` first if no valid token is found).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`. Outbound sends `Authorization: Bearer {{ACCESS_TOKEN}}`, `X-HIP-ID`, `X-CM-ID`, `X-LINK-TOKEN`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "tempPatientId": "{{OPTIONAL_TMP_ID}}",
  "abhaAddress": "{{OPTIONAL_ABHA_ADDRESS}}",
  "patientReferenceNumber": "{{OPTIONAL_PRODOC_REF}}",
  "name": "{{OPTIONAL_NAME}}",
  "gender": "M",
  "yearOfBirth": 1998,
  "hiType": "OPConsultation",
  "linkToken": "{{OPTIONAL_EXISTING_LINK_TOKEN}}",
  "careContexts": [
    {
      "referenceNumber": "OPD-2026-001",
      "display": "OPD Consultation - Dr. Sharma",
      "hiType": "OPConsultation",
      "clinicalData": {
        "doctor": "Dr. Sharma",
        "diagnosis": "Viral Fever",
        "medications": ["Paracetamol 500mg"],
        "notes": "Rest and hydration"
      }
    }
  ]
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "SUCCESS",
  "patientId": 11,
  "transactionId": "TXN-CC-A1B2C3D4",
  "linkedCareContexts": ["OPD-2026-001"],
  "message": "Care context linking completed successfully",
  "linkToken": "{{LINK_TOKEN_JWT}}",
  "linkTokenExpiresAt": 1812494560.0,
  "linkTokenExpiresAtIso": "2027-06-08T10:42:40Z",
  "remainingDays": 180,
  "tokenSource": "PRODOC_DB_OR_CACHE",
  "abdm_request_id": "99887766-...",
  "webhook_response": {...}
}
```
8. **Error Responses:**
   - `400 Bad Request`: Empty `careContexts`, missing `patientId`/`abhaAddress`, missing demographics to auto-generate token, or `ABDM-1092 Duplicate Link token request` when auto-generating without cached token.
   - `status: "FAILED"` (JSON response or `400`): Gateway rejected linking (`ABDM-1038` ABHA/linkToken mismatch, `ABDM-1056` already linked / invalid ref, `ABDM-1065` Invalid X Auth token). Note: on `invalid x auth token`, Python clears the bad token and retries **once** with a newly generated token!
9. **Python Internal Working:** `routes_abdm.py:register_care_context()` -> `promote_temp_patient_id()` -> `_resolve_patient_demographics_from_db()` -> `_find_cached_link_token()` / `_auto_generate_link_token()` -> `send_to_abdm()` -> `wait_for_callback()` -> `save_care_context()` + `save_health_record()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Promotes `tempPatientId` (`TMP-*`) to real `patientId` automatically.
    - Auto-resolves `abhaAddress`, `name`, `gender`, `yearOfBirth`, and `patientReferenceNumber` (`PRODOC-<patientId>`) from MySQL.
    - Validates `linkToken` JWT expiry (`is_link_token_valid`) across body -> `abha_tokens` -> `abha_patient_mapping`; if absent/expired, automatically calls ABDM `/v3/token/generate-token` and waits up to `LINK_TOKEN_CALLBACK_WAIT_SECONDS` (`10s`).
    - If ABDM rejects an existing token with `"invalid x auth token"`, automatically invalidates it in DB (`_invalidate_bad_link_token`), generates a fresh token, and retries `link/carecontext`.
    - Automatically saves both `abha_care_contexts` and `abha_health_records` (for later M3 FHIR generation).
11. **Database Operations:** Reads `abha_patient_mapping`, `abha_profiles`, `abha_tokens`; writes `abha_care_contexts`, `abha_health_records`, `abha_patient_mapping`, `abha_tokens`, `abha_api_logs`.
12. **Next Step:** Optional `POST /api/abdm/hip/care-context/status` or proceed to M3 Consent Init (`API M3-1`).
13. **Complete Flow:** `1. POST careContexts -> 2. Resolve demographics & linkToken (auto-generate if needed) -> 3. POST /v3/link/carecontext -> 4. Retry with fresh token if invalid -> 5. Wait for on-carecontext -> 6. Persist careContexts & clinicalData.`

---

#### API M2-3: Check Care Context Linking Status (ProDoc API 9)
1. **API Purpose:** Retrieves live care-context linking status (`SUCCESS`, `PENDING`, `FAILED`, `NOT_FOUND`) by `transactionId`, `abdm_request_id`, or `patientId`.
2. **HTTP Method:** `POST` or `GET`
3. **Python Endpoints:** `POST`/`GET /api/abdm/hip/care-context/status` and `/api/abdm/hip/care-context/status/{identifier}`
4. **External ABDM Endpoint:** None (queries MySQL `abha_care_contexts`, updated asynchronously by `/api/v3/hip/link/on-carecontext`).
5. **Headers:** Optional `X-API-Key`.
6. **Request Body (POST):** `{"patientId": "{{PATIENT_ID}}", "transactionId": "{{OPTIONAL_TXN_ID}}"}`.
7. **Successful Response:**
```json
{
  "success": true,
  "status": "SUCCESS",
  "patientId": 11,
  "abhaAddress": "{{ABHA_ADDRESS}}",
  "transactionId": "TXN-CC-A1B2C3D4",
  "abdm_request_id": "99887766-...",
  "linkedCareContexts": ["OPD-2026-001"],
  "careContexts": [{"referenceNumber": "OPD-2026-001", "display": "...", "hiType": "OPConsultation", "transactionId": "TXN-CC-A1B2C3D4", "status": "SUCCESS", "linkedDate": "..."}],
  "message": "Found 1 care context record(s) for patient 11 (latest TXN-CC-A1B2C3D4: SUCCESS)"
}
```
8. **Error Responses:** Returns `"status": "NOT_FOUND", "success": false` if no rows match.
9. **Python Internal Working:** `routes_abdm.py:get_care_context_status()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically resolves the latest `TransactionId` and all matching care contexts from MySQL when only `patientId` is supplied, and enriches `abhaAddress` from `abha_patient_mapping`.
11. **Database Operations:** Reads `abha_care_contexts`, `abha_patient_mapping`.
12. **Next Step:** Call `POST /api/abdm/patients/care-contexts` or initiate M3 consent.
13. **Complete Flow:** `1. Query by patientId/transactionId -> 2. Select from abha_care_contexts -> 3. Return structured statuses.`

---

#### API M2-4: List Patient Care Contexts (ProDoc API 10)
1. **API Purpose:** Returns a deduplicated list of all care contexts registered for a patient.
2. **HTTP Method:** `POST` or `GET`
3. **Python Endpoints:** `POST /api/abdm/patients/care-contexts`, `POST`/`GET /api/abdm/patients/{patientId}/care-contexts`
4. **External ABDM Endpoint:** None (optional `poll_webhook_site(force=True)` runs before query; in production `ENABLE_WEBHOOK_POLLING=0`, this is local DB only).
5. **Headers:** Optional `X-API-Key`.
6. **Request Body (POST):** `{"patientId": "{{PATIENT_ID}}"}` (also accepts `regNo`).
7. **Successful Response:**
```json
{
  "success": true,
  "patientId": 11,
  "careContexts": [
    {"referenceNumber": "OPD-2026-001", "display": "OPD Consultation - Dr. Sharma", "hiType": "OPConsultation", "status": "SUCCESS"}
  ],
  "totalRecords": 1,
  "message": "Care contexts retrieved successfully"
}
```
8. **Error Responses:** `400 Bad Request` if `patientId`/`regNo` is missing.
9. **Python Internal Working:** `routes_abdm.py:list_patient_care_contexts()` -> `store.get_care_contexts()` + RAM `care_context_transactions`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Deduplicates care contexts across MySQL `abha_care_contexts` and active in-memory `care_context_transactions`.
11. **Database Operations:** Reads `abha_care_contexts`.
12. **Next Step:** Proceed to M3 or User-Initiated Linking tests.
13. **Complete Flow:** `1. Send patientId -> 2. Read persistent + live care contexts -> 3. Return deduplicated list.`

---

#### API M2-5: Deep-Link SMS Notification (`HIP_INIT_NOTIFY_HIECM`)
1. **API Purpose:** Sends an ABDM deep-link SMS to a patient's phone so they can open the ABHA app directly and link records from this facility.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/hip/sms/notify`, `/api/hiecm/hip/v3/link/patient/links/sms/notify2`
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/hip/v3/link/patient/links/sms/notify2` (`config.ABDM_SMS_NOTIFY_URL`)
5. **Headers:** Optional `X-API-Key`; outbound adds `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "phoneNo": "9999999999",
  "hipId": "{{OPTIONAL_HIP_ID}}",
  "hipName": "{{OPTIONAL_FACILITY_NAME}}"
}
```
   *(Also supports `"patientId"` in extra fields to resolve phone from DB.)*
7. **Successful Response:**
```json
{
  "success": true,
  "phoneNo": "9999999999",
  "hipId": "{{ABDM_HIP_ID}}",
  "gatewayStatus": "HTTP_202",
  "requestId": "77665544-...",
  "message": "Deep link SMS notification triggered successfully for 9999999999"
}
```
8. **Error Responses:** `400 Bad Request` if `phoneNo` cannot be resolved from body, DB, or `DEFAULT_PATIENT_MOBILE`. Note: outbound errors are logged as warnings and still return `gatewayStatus`.
9. **Python Internal Working:** `routes_abdm.py:hip_send_sms_notify()` -> `abdm_http_request()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves `phoneNo` via `abha_patient_mapping`/`abha_profiles` when `patientId` is supplied, defaults `hipId`/`hipName` from `config.py`, and acquires/refreshes `GLOBAL_ACCESS_TOKEN`.
11. **Database Operations:** Reads `abha_patient_mapping`/`abha_profiles`; logs `abha_api_logs`.
12. **Next Step:** Patient clicks deep link -> ABDM starts User-Initiated Linking (`/discover`).
13. **Complete Flow:** `1. POST phoneNo/patientId -> 2. Resolve mobile & HIP metadata -> 3. POST /sms/notify2 -> 4. Return gatewayStatus.`

---

#### Postman-Only M2 Endpoint (`Milestone_2_*.postman_collection`)
- **Link Care Context Notify (`POST /api/hiecm/hip/v3/link/context/notify`):** Present in `Milestone_2` folder (`HIP Initiated Linking`), notifying ABDM when **new medical data** is added to an already-linked care context (`notification{patient, careContext, hiTypes, date, hip}` + `X-LINK-TOKEN`). **Not implemented as a standalone ProDoc route in `routes_abdm.py`.**

---

### 5.5 M2 – User-Initiated Linking APIs (Gateway -> HIP -> Gateway)

#### API UIL-1: Discover Patient Care Contexts (`USER_INIT_LINK_603 / 606`)
1. **API Purpose:** Inbound ABDM webhook (also testable manually in Postman) when a citizen searches for the hospital in their ABHA app; matches the patient by ABHA address, ABHA number, mobile, or name, and replies via `/on-discover`.
2. **HTTP Method:** `POST`
3. **Python Endpoints (Inbound / Manual):** `/api/v3/hip/patient/care-context/discover`, `/api/abdm/hip/patient/care-context/discover`
4. **External ABDM Endpoint (Outbound Callback):** `POST {{ABDM_BASE_URL}}/api/hiecm/user-initiated-linking/v3/patient/care-context/on-discover` (`config.ABDM_USER_INIT_ON_DISCOVER_URL`)
5. **Headers:** Inbound `request-id` (optional). Outbound adds `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "requestId": "{{UUID}}",
  "transactionId": "{{DISCOVER_TXN_UUID}}",
  "patient": {
    "id": "{{ABHA_ADDRESS}}",
    "verifiedIdentifiers": [{"type": "MOBILE", "value": "+91-9999999999"}],
    "name": "Patient Name",
    "gender": "M",
    "yearOfBirth": 1998
  }
}
```
7. **Successful Response:**
```json
{
  "status": "OK",
  "transactionId": "{{DISCOVER_TXN_UUID}}",
  "patient": [{"referenceNumber": "11", "display": "Patient Name", "careContexts": [...], "hiType": "OPConsultation", "count": 1}],
  "response": {"requestId": "{{UUID}}"}
}
```
   *(If no patient matches in MySQL, Python sends ABDM error `ABDM-1017 Patient not found in hospital records` to `/on-discover` and returns `"status": "NOT_FOUND"`.)*
8. **Error Responses:** Returns `"status": "FAILED"` if Gateway `/on-discover` returns `>= 400`.
9. **Python Internal Working:** `routes_abdm.py:hip_patient_care_context_discover()` -> `hip_patient_care_context_discover_internal()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically searches MySQL `abha_patient_mapping` (case-insensitive ABHAAddress -> ABHANumber -> PatientId -> Mobile -> PatientName), excludes `FAILED` care contexts, saves `USER_INIT_TXN:<transactionId>` into `abha_otp_sessions` for `/init`, and POSTs `/on-discover` to ABDM with `GLOBAL_ACCESS_TOKEN`.
11. **Database Operations:** Reads `abha_patient_mapping`, `abha_care_contexts`; writes `abha_otp_sessions`, `abha_api_logs`.
12. **Next Step:** ABDM calls `API UIL-2` (`/care-context/init`).
13. **Complete Flow:** `1. Receive discover -> 2. Match patient & careContexts in MySQL -> 3. Save USER_INIT_TXN session -> 4. POST /on-discover -> 5. Return OK.`

---

#### API UIL-2: User-Initiated Link Init (`USER_INIT_LINK_604 / 605`)
1. **API Purpose:** Inbound ABDM webhook when a citizen selects care contexts to link; issues a `link.referenceNumber` (`linkRefNumber`) and OTP metadata via `/on-init`.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/v3/hip/link/care-context/init`, `/api/abdm/hip/link/care-context/init`
4. **External ABDM Endpoint (Outbound Callback):** `POST {{ABDM_BASE_URL}}/api/hiecm/user-initiated-linking/v3/link/care-context/on-init` (`config.ABDM_USER_INIT_ON_INIT_URL`)
5. **Headers:** Inbound `request-id` (optional); outbound adds `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "requestId": "{{UUID}}",
  "transactionId": "{{SAME_DISCOVER_TXN_UUID}}",
  "patient": {
    "referenceNumber": "{{PATIENT_ID}}",
    "careContexts": [{"referenceNumber": "OPD-2026-001", "display": "OPD Consultation"}]
  }
}
```
7. **Successful Response:**
```json
{
  "status": "OK",
  "link": {
    "referenceNumber": "{{LINK_REF_UUID}}",
    "authenticationType": "DIRECT",
    "meta": {"communicationMedium": "MOBILE", "communicationHint": "OTP", "communicationExpiry": "2026-12-12T11:00:00.000Z"}
  },
  "response": {"requestId": "{{UUID}}"}
}
```
8. **Error Responses:** Returns `"status": "FAILED"` if ABDM `/on-init` rejects (`>= 400`).
9. **Python Internal Working:** `routes_abdm.py:hip_link_care_context_init()` -> `hip_link_care_context_init_internal()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Resolves missing patient/careContext titles from `USER_INIT_TXN:<txnId>` or `abha_care_contexts`, generates `linkRefNumber`, saves both `USER_INIT_LINK:<linkRef>` and `USER_INIT_TXN:<txnId>` into `abha_otp_sessions` (crucial because ABDM's subsequent `/confirm` call omits `patient[]`!), and calls `/on-init`.
11. **Database Operations:** Reads `abha_otp_sessions`, `abha_care_contexts`; writes `abha_otp_sessions`, `abha_api_logs`.
12. **Next Step:** ABDM calls `API UIL-3` (`/care-context/confirm`).
13. **Complete Flow:** `1. Receive /init -> 2. Merge discover session & DB titles -> 3. Save USER_INIT_LINK session -> 4. POST /on-init -> 5. Return linkRefNumber.`

---

#### API UIL-3: User-Initiated Link Confirm (`USER_INIT_LINK_607`)
1. **API Purpose:** Inbound ABDM webhook carrying the patient's OTP confirmation; updates `abha_care_contexts.Status = 'SUCCESS'` and notifies ABDM via `/on-confirm`.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/v3/hip/link/care-context/confirm`, `/api/abdm/hip/link/care-context/confirm`
4. **External ABDM Endpoint (Outbound Callback):** `POST {{ABDM_BASE_URL}}/api/hiecm/user-initiated-linking/v3/link/care-context/on-confirm` (`config.ABDM_USER_INIT_ON_CONFIRM_URL`)
5. **Headers:** Inbound `request-id`; outbound adds `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "requestId": "{{UUID}}",
  "transactionId": "{{OPTIONAL_TXN_UUID}}",
  "confirmation": {
    "linkRefNumber": "{{LINK_REF_UUID}}",
    "token": "123456"
  }
}
```
7. **Successful Response:**
```json
{
  "status": "OK",
  "message": "Care context linking confirmed successfully",
  "response": {"requestId": "{{UUID}}"}
}
```
8. **Error Responses:** Returns `"status": "FAILED"` if `/on-confirm` returns `>= 400`.
9. **Python Internal Working:** `routes_abdm.py:hip_link_care_context_confirm()` -> `hip_link_care_context_confirm_internal()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Restores `patient.referenceNumber` (`p_ref`) and `careContexts` from `USER_INIT_LINK:<linkRef>` / `USER_INIT_TXN:<txnId>` in `abha_otp_sessions` (preventing `ABDM-9999` empty referenceNumber failures), updates `abha_care_contexts` to `SUCCESS`, and sends `/on-confirm` with `GLOBAL_ACCESS_TOKEN`.
11. **Database Operations:** Reads `abha_otp_sessions`; updates `abha_care_contexts`; logs `abha_api_logs`.
12. **Next Step:** Care contexts are now linked for consent discovery.
13. **Complete Flow:** `1. Receive /confirm -> 2. Restore patient & careContexts from USER_INIT_LINK -> 3. Mark SUCCESS in DB -> 4. POST /on-confirm -> 5. Return OK.`

---

### 5.6 M3 – HIU Consent Management APIs

#### API M3-1: HIU Initiate Consent Request (ProDoc API 11)
1. **API Purpose:** Submits a patient consent request from the hospital (HIU) to ABDM Gateway so the citizen can review and approve/deny sharing records in their ABHA app.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/consent/init`
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/consent/v3/request/init` (`config.ABDM_CONSENT_INIT_URL`)
5. **Headers:** Optional `X-API-Key`; outbound adds `Authorization: Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body (Flat ProDoc format — also accepts NHA nested `{"consent": {...}}`):**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "patientAbhaAddress": "{{OPTIONAL_ABHA_ADDRESS}}",
  "purpose": "CAREMGT",
  "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
  "fromDate": "2025-12-12T00:00:00.000Z",
  "toDate": "2026-12-12T23:59:59.000Z",
  "dataEraseAt": "2027-01-12T23:59:59.000Z",
  "accessMode": "VIEW"
}
```
   - `hiTypes` (`list[string]`, **Required**): Cannot be empty/null (`400 Bad Request`).
   - `patientId` or `patientAbhaAddress` (**Required**): Missing one auto-resolves the other from MySQL.
   - `purpose`, `fromDate`/`toDate`/`dateRange`, `dataEraseAt`, `accessMode`, `requester`, `hipId` (Optional — normalized/defaulted).
7. **Successful Response:**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "patientAbhaAddress": "{{ABHA_ADDRESS}}",
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "dateRange": {"from": "2025-12-12T00:00:00.000Z", "to": "2026-12-12T23:59:59.000Z"},
  "dataEraseAt": "2027-01-12T23:59:59.000Z",
  "purpose": {"text": "Care Management", "code": "CAREMGT", "refUri": "https://dev.abdm.gov.in"},
  "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
  "message": "Consent request submitted successfully for {{ABHA_ADDRESS}}"
}
```
8. **Error Responses:**
   - `400 Bad Request`: Missing `patientId`/`patientAbhaAddress`, no ABHA address found in DB, empty `hiTypes`, or `fromDate > toDate`.
   - Returns `{"success": false, "status": "FAILED", "errorSource": "ABDM_ERROR" | "TECHNICAL_ERROR", ...}` (and saves error in `abha_consent_requests`) if Gateway rejects or `accessToken` is unavailable.
9. **Python Internal Working:** `routes_abdm.py:initiate_consent_request()` -> `save_consent_request(direction="HIU", flow_step="HIU_CONSENT_INIT", flow_status="Requested to Patient")` -> `_safe_access_token()` -> `build_httpx_client().post(config.ABDM_CONSENT_INIT_URL)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Auto-resolves `patientAbhaAddress` from `abha_patient_mapping` / `abha_profiles`, or resolves `patientId` from `ABHAAddress`/`ABHANumber`.
    - Normalizes `fromDate`, `toDate` (clamping future `toDate` to `now - 1m` per ABDM rule), and `dataEraseAt` (ensuring future date `+30d` if missing/past) in `.000Z` UTC ISO format.
    - Persists `Direction='HIU'` lifecycle row (`Requested to Patient`) and acquires `GLOBAL_ACCESS_TOKEN`.
    - **Note on downstream automation:** Once the patient approves on the ABHA app and ABDM posts `/api/v3/hiu/consent/request/notify`, `webhook_reader.py` automatically launches **Chain A1 (`run_hiu_auto_flow`)** in the background (calling API M3-2 -> API M3-3 -> API M3-4).
11. **Database Operations:** Reads `abha_patient_mapping`, `abha_profiles`; inserts/updates `abha_consent_requests`, `abha_api_logs`.
12. **Next Step:** Patient approves consent on ABHA app -> A1 runs automatically (or call `POST /api/abdm/hiu/consent/status`).
13. **Complete Flow:** `1. POST init -> 2. Resolve ABHA & normalize dates -> 3. Insert REQUESTED row in MySQL -> 4. POST ABDM /consent/v3/request/init -> 5. Return consentRequestId.`

---

#### API M3-2: HIU Get Consent Request Status (ProDoc API 12)
1. **API Purpose:** Queries MySQL for the current consent approval status (`REQUESTED`, `GRANTED`, `DENIED`, `REVOKED`, `EXPIRED`, `FAILED`) and any `consentArtefactIds`.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/consent/status`
4. **External ABDM Endpoint:** None (reads DB updated by `/api/v3/hiu/consent/request/notify`; optionally polls webhook.site only when `ENABLE_WEBHOOK_POLLING=1`).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:** `{"patientId": "{{PATIENT_ID}}", "consentRequestId": "{{OPTIONAL_UUID}}"}`.
7. **Successful Response:**
```json
{
  "success": true,
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "patientId": 11,
  "status": "GRANTED",
  "consentArtefactIds": ["{{ARTEFACT_UUID}}"],
  "message": "Consent status retrieved successfully"
}
```
8. **Error Responses:** `400` if both `patientId` and `consentRequestId`/`identifier` are empty; `404` if no matching row exists.
9. **Python Internal Working:** `routes_abdm.py:post_consent_request_status()` (queries `abha_consent_requests`, prioritizing `Status = 'GRANTED'`).
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Resolves the latest consent row (`GRANTED` prioritized) automatically when only `patientId` is sent. Also invoked automatically as Step 1 of Chain A1.
11. **Database Operations:** Reads `abha_consent_requests`.
12. **Next Step:** Call `POST /api/abdm/hiu/consent/artefact` (handled automatically in A1).
13. **Complete Flow:** `1. POST patientId/consentRequestId -> 2. Query abha_consent_requests -> 3. Return status & artefact IDs.`

---

#### API M3-3: HIU Get Consent Artefact (ProDoc API 13)
1. **API Purpose:** Retrieves the approved `hiTypes` and `dateRange` metadata associated with a `GRANTED` consent artefact.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/consent/artefact`
4. **External ABDM Endpoint:** None (reads DB populated by consent init & notify callbacks; polls webhook.site only if `ENABLE_WEBHOOK_POLLING=1`).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:** `{"patientId": "{{PATIENT_ID}}", "consentArtefactId": "{{OPTIONAL_ARTEFACT_UUID}}"}`.
7. **Successful Response:**
```json
{
  "success": true,
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "consentArtefact": {
    "status": "GRANTED",
    "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
    "dateRange": {"from": "2025-12-12T00:00:00.000Z", "to": "2026-12-12T23:59:59.000Z"}
  },
  "message": "Consent artefact retrieved successfully"
}
```
8. **Error Responses:** `400` if both `patientId` and `consentArtefactId` missing; `404` if no `GRANTED` artefact exists yet.
9. **Python Internal Working:** `routes_abdm.py:post_consent_artefact()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves the latest `GRANTED` artefact ID and date range for `patientId` from MySQL. Invoked automatically as Step 2 of Chain A1.
11. **Database Operations:** Reads `abha_consent_requests`.
12. **Next Step:** Call `POST /api/abdm/hiu/health-information/request` (handled automatically in A1).
13. **Complete Flow:** `1. POST patientId/consentArtefactId -> 2. Query GRANTED consent -> 3. Return artefact metadata.`

---

#### Postman-Only HIU Endpoint (`Milestone_3_*.postman_collection`)
- **Consent HIU on notify (`POST /api/hiecm/consent/v3/request/hiu/on-notify`):** Present in `Milestone_3` (`HIU APIs` folder) for explicit HIU acknowledgement of consent notification (`acknowledgement[{status, consentId}]`). Python currently handles consent approval passively via `/api/v3/hiu/consent/request/notify` and launches A1 without calling `/hiu/on-notify`. *(Additionally, `/api/hiecm/consent/v3/request/status` and `/api/hiecm/consent/v3/fetch` in `Milestone_3` are not called outbound by API M3-2 / M3-3, which read the local DB updated by webhook notify instead.)*

---

### 5.7 M3 – HIU Health Information Request & Receive APIs

#### API M3-4: HIU Request Health Information (ProDoc API 14)
1. **API Purpose:** Requests encrypted medical records from ABDM Gateway for a granted consent artefact, generating a fresh HIU Curve25519 keypair + nonce and specifying the HTTPS `dataPushUrl`.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/health-information/request`
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/data-flow/v3/health-information/request` (`config.ABDM_HIU_HI_REQUEST_URL`, when `dataPushUrl` starts with `https://`)
5. **Headers:** Optional `X-API-Key`. Outbound sends `Authorization: Bearer {{ACCESS_TOKEN}}`, `X-HIU-ID`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentArtefactId": "{{OPTIONAL_ARTEFACT_UUID}}",
  "dateRange": {"from": "2025-12-12T00:00:00.000Z", "to": "2026-12-12T23:59:59.000Z"},
  "dataPushUrl": "{{OPTIONAL_HTTPS_DATA_PUSH_URL}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "transactionId": "{{ABDM_OR_PROVISIONAL_TXN_UUID}}",
  "requestId": "{{REQ_UUID}}",
  "dataPushUrl": "https://your-tunnel.ngrok-free.dev/api/abdm/hiu/data/push",
  "gatewayStatus": "HTTP_202",
  "keyMaterial": {"cryptoAlg": "ECDH", "curve": "Curve25519", "dhPublicKey": {"expiry": "...", "parameters": "Curve25519/32byte random key", "keyValue": "{{HIU_PUB_B64}}"}, "nonce": "{{HIU_NONCE_B64}}"}
}
```
8. **Error Responses:**
   - `400 Bad Request`: Missing `patientId` or no approved consent artefact found for patient.
   - `status: "FAILED"`, `success: false` if ABDM returns `>= 400`, network fails, or callback reports an `error` (`save_transfer_error`).
9. **Python Internal Working:** `routes_abdm.py:request_health_information()` -> `crypto_fidelius.generate_keypair()` + `create_key_material()` -> `_save_hiu_fidelius_keys()` -> `_resolve_public_data_push_url()` -> `save_health_information_transfer()` -> `abdm_http_request()` -> `wait_for_callback()` -> `rekey_health_information_transfer()` -> `update_consent_flow_state(STEP_HIU_HI_REQUESTED)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Auto-resolves `consentArtefactId` and `DateFrom`/`DateTo` from `abha_consent_requests`.
    - Generates Curve25519 ECDH keypair + 32-byte nonce and saves private key in RAM + MySQL `abha_otp_sessions` (`HIU_KEY:*`).
    - Auto-detects ngrok HTTPS tunnel for `dataPushUrl` if `config.DATA_PUSH_URL` is localhost (`_resolve_public_data_push_url`).
    - Saves a provisional transfer row keyed by `req_id` and automatically rekeys it (`rekey_health_information_transfer`) when `/api/v3/hiu/health-information/on-request` arrives with ABDM's `transactionId`.
11. **Database Operations:** Reads `abha_consent_requests`; writes `abha_otp_sessions`, `abha_health_information_transfers`, `abha_consent_requests`, `abha_api_logs`.
12. **Next Step:** Wait for HIP data push to `POST /api/abdm/hiu/data/push`.
13. **Complete Flow:** `1. POST patientId -> 2. Resolve GRANTED artefact & dates -> 3. Generate & store Fidelius keypair -> 4. POST ABDM HI request -> 5. Rekey txnId on callback.`

---

#### API M3-5: HIU Data Push Receiver (Inbound / Direct Push — ProDoc API 14.2)
1. **API Purpose:** Receives encrypted FHIR bundles pushed by an HIP (either external ABDM HIP or this server acting as HIP), decrypts each entry using the HIU Curve25519 private key + nonce, validates integrity, stores records in MySQL, and marks the transfer & HIU consent completed.
2. **HTTP Method:** `POST`
3. **Python Endpoints (Public Push Receivers):** `/api/abdm/hiu/data/push`, `/api-hiu/data/notification`, `/api/v3/hiu/data/push`
4. **External ABDM Endpoint:** None (inbound receiver endpoint called by HIP / ABDM).
5. **Headers:** Exempt from `PRODOC_API_KEY`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "pageNumber": 0,
  "pageCount": 1,
  "transactionId": "{{REAL_TRANSACTION_UUID}}",
  "entries": [
    {
      "content": "{{ENCRYPTED_BASE64_OR_FHIR_JSON}}",
      "media": "application/fhir+json",
      "checksum": "{{MD5_HEX}}",
      "careContextReference": "OPD-2026-001",
      "hiType": "OPConsultation"
    }
  ],
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {"expiry": "...", "parameters": "...", "keyValue": "{{HIP_PUB_B64}}"},
    "nonce": "{{HIP_NONCE_B64}}"
  }
}
```
   - `transactionId` (`string`, **Required**): Strict — must match an existing row in `abha_health_information_transfers` (`allow_patient_fallback=False`).
   - `entries` (`list[dict]`, **Required** on final page so `records_saved > 0`).
7. **Successful Response:**
```json
{
  "status": "OK",
  "transactionId": "{{REAL_TRANSACTION_UUID}}",
  "patientId": "11",
  "transferStatus": "COMPLETED",
  "recordsReceived": 1,
  "message": "Health records received and processed (transfer status: COMPLETED)"
}
```
8. **Error Responses:**
   - `400 Bad Request`: Missing `transactionId` or missing `patientId` on transfer row (`routes_abdm.py:3215,3231`).
   - `404 Not Found`: Unknown `transactionId` (`routes_abdm.py:3223`).
   - `422 Unprocessable Entity`: `FIDELIUS_DECRYPT_FAILED` (AES-GCM `InvalidTag` / corrupt keyMaterial) or final page (`pageNumber + 1 >= pageCount`) stored `0` records (`NO_RECORDS_STORED`, `routes_abdm.py:3276,3330`). Marks transfer + consent `FAILED`.
9. **Python Internal Working:** `routes_abdm.py:receive_data_push()` -> `get_health_information_transfer(..., allow_patient_fallback=False)` -> `_resolve_hiu_fidelius_keys()` -> `crypto_fidelius.decrypt_health_data()` -> `save_health_record()` -> `update_health_information_transfer_status()` -> `record_hiu_data_received_on_consent()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Auto-resolves `patientId` from the matched transfer row when omitted in payload.
    - Auto-resolves the HIU Curve25519 private key + nonce from `HIU_KEY:<txnId>` / `HIU_KEY_PAT:<pid>`, attempts AES-256-GCM decryption (unless entry content is direct plain JSON for local Postman testing), and parses FHIR Bundles.
    - Enforces multi-page completion integrity (`COMPLETED` only when `current_page + 1 >= total_pages` **and** `records_saved > 0`) and immediately advances the `HIU` consent row to `COMPLETED` (`Health information received`).
11. **Database Operations:** Reads `abha_health_information_transfers`, `abha_otp_sessions`; inserts into `abha_health_records`; updates `abha_health_information_transfers` and `abha_consent_requests`.
12. **Next Step:** Call `POST /api/abdm/hiu/patients/records` or click **VIEW** in `/inbox`.
13. **Complete Flow:** `1. HIP POSTs encrypted entries -> 2. Validate real transactionId -> 3. Resolve HIU private key -> 4. Fidelius decrypt -> 5. Save records & mark HIU consent COMPLETED.`

---

#### API M3-6: HIU Health Information Transfer Status (ProDoc API 15)
1. **API Purpose:** Returns the status (`REQUESTED`, `IN_PROGRESS`, `COMPLETED`, `FAILED`) and `recordCount` of a health information transfer.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/health-information/status`
4. **External ABDM Endpoint:** None.
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:** `{"patientId": "{{PATIENT_ID}}", "transactionId": "{{OPTIONAL_TXN_UUID}}"}`.
7. **Successful Response:**
```json
{
  "success": true,
  "transactionId": "{{TXN_UUID}}",
  "patientId": 11,
  "status": "COMPLETED",
  "receivedAt": "2026-12-12T10:15:00.123Z",
  "recordCount": 1,
  "message": "Health information transfer status retrieved successfully"
}
```
8. **Error Responses:** `400` if both `patientId` and `transactionId` missing; `404` if no transfer exists.
9. **Python Internal Working:** `routes_abdm.py:post_health_information_status()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Resolves latest transfer row by `patientId` when `transactionId` is omitted.
11. **Database Operations:** Reads `abha_health_information_transfers`.
12. **Next Step:** Call `POST /api/abdm/hiu/patients/records` when `status == "COMPLETED"`.
13. **Complete Flow:** `1. POST patientId/transactionId -> 2. Read transfer status -> 3. Return count & status.`

---

#### API M3-7: HIU List Received & Readable Health Records (ProDoc API 16)
1. **API Purpose:** Returns decrypted FHIR health records together with a normalized doctor-readable summary (`patientSummary` + per-record `readable` structure) once a transfer reaches `COMPLETED`.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/patients/records`
4. **External ABDM Endpoint:** None.
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_UUID}}",
  "dateFrom": "2026-01-01",
  "dateTo": "2026-12-31",
  "hiType": "OPConsultation"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "patientId": 11,
  "transactionId": "{{TXN_UUID}}",
  "status": "COMPLETED",
  "patientSummary": {"name": "Patient Name", "ageGender": "28y / Male", "abhaAddress": "{{ABHA_ADDRESS}}"},
  "records": [
    {
      "recordId": "REC-...",
      "patientId": "11",
      "hiType": "OPConsultation",
      "readable": {"title": "OP Consultation Record", "dateDisplay": "12-Dec-2026", "doctor": "...", "facility": "...", "sections": {...}, "medications": [...], "labs": [...], "otherResources": [...]},
      "data": {"careContextReference": "...", "fhirBundle": {...}}
    }
  ],
  "totalRecords": 1,
  "message": "Health records retrieved successfully"
}
```
   *(If transfer status is not `COMPLETED`, returns `"records": [], "totalRecords": 0`.)*
8. **Error Responses:** `400 Bad Request` if neither `patientId` nor `transactionId` provided.
9. **Python Internal Working:** `routes_abdm.py:post_received_health_records()` -> `get_health_information_transfer()` -> `get_health_records()` -> `fhir_readable.sanitize_sensitive_data()` + `format_fhir_record_readable()` + `build_patient_summary()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Automatically verifies `status == "COMPLETED"`, strips any sensitive keys (`sanitize_sensitive_data`), formats clinical FHIR bundles into IST dates, chief complaints, vitals, diagnosis, medications table, and labs table via `fhir_readable.py`, while preserving raw FHIR for compatibility.
11. **Database Operations:** Reads `abha_health_information_transfers`, `abha_health_records`.
12. **Next Step:** Render in ProDoc UI / Inbox VIEW modal.
13. **Complete Flow:** `1. POST patientId/transactionId -> 2. Verify COMPLETED -> 3. Load records -> 4. Scrub keys & format readable -> 5. Return summary + records.`

---

### 5.8–5.11 HIP Data Transfer APIs (4-Step Flow & Feed)

#### API HIP-1: Consent HIP Notify Receiver & On-Notify ACK
1. **API Purpose:** Dual-purpose endpoint that (a) receives ABDM's inbound HIP consent notification (`/api/v3/consent/request/hip/notify`), creates the separate `Direction='HIP'` inbox row (`hip-<consentId>`), and sends an automatic ACK to ABDM; and (b) allows manual/orchestrated `/api/abdm/hip/consent/on-notify` execution.
2. **HTTP Method:** `POST`
3. **Python Endpoints:**
   - Inbound webhook: `/api/v3/consent/request/hip/notify`
   - ProDoc / manual / ABDM-mirror routes: `/api/abdm/hip/consent/on-notify`, `/api/hiecm/consent/v3/request/hip/on-notify`
4. **External ABDM Endpoint (Outbound):** `POST {{ABDM_BASE_URL}}/api/hiecm/consent/v3/request/hip/on-notify` (`config.ABDM_HIP_CONSENT_ON_NOTIFY_URL`)
5. **Headers:** Optional `X-API-Key` on ProDoc path (`/api/v3/...` is public). Inbound reads `request-id`. Outbound sends `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body (ProDoc manual/flow):** `{"patientId": "{{PATIENT_ID}}", "consentId": "{{REAL_CONSENT_ID}}", "requestId": "{{OPTIONAL_REAL_REQ_ID}}"}`. *(ABDM inbound sends `notification{consentId, consentRequestId, consentDetail{patient, hip, careContexts, hiTypes, permission}}`.)*
7. **Successful Response:**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "consentId": "{{REAL_CONSENT_ID}}",
  "consentRequestId": "hip-{{REAL_CONSENT_ID}}",
  "requestId": "{{ABDM_REQUEST_UUID}}",
  "patientId": "11",
  "gatewayStatus": "HTTP_202",
  "message": "Consent notification acknowledged successfully to ABDM Gateway"
}
```
8. **Error Responses:** `400 Bad Request` on manual `/on-notify` calls when real `consentId` or `requestId` is missing from both body and MySQL (`routes_abdm.py:3764-3767`). On inbound `/api/v3/consent/request/hip/notify`, missing IDs log a warning and return `200` ACK cleanly so ABDM does not retry erroneously.
9. **Python Internal Working:** `routes_abdm.py:hip_consent_on_notify()` -> `save_m1_otp_session("HIP_CONSENT:...")` -> `upsert_hip_consent_row()` -> `abdm_http_request()` -> `update_consent_flow_state(STEP_HIP_ON_NOTIFY)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Resolves `patientId` across `abha_consent_requests`, `abha_patient_mapping`, and `abha_care_contexts`; caches `HIP_CONSENT:<consentId>` in MySQL; upserts dedicated `Direction='HIP'` row (`hip-<consentId>`); sends `/hip/on-notify` immediately when ABDM hits `/api/v3/...`; and refuses fake UUID generation on manual calls.
11. **Database Operations:** Reads `abha_consent_requests`, `abha_patient_mapping`, `abha_care_contexts`; writes `abha_otp_sessions`, `abha_consent_requests`, `abha_api_logs`.
12. **Next Step:** Wait for ABDM inbound `API HIP-2` (`/api/v3/hip/health-information/request`).
13. **Complete Flow:** `1. Receive hip/notify -> 2. Save HIP_CONSENT & hip-<id> row -> 3. POST /hip/on-notify ACK -> 4. Advance HIP timeline.`

---

#### API HIP-2: Health Information Request Receiver & On-Request ACK
1. **API Purpose:** Dual-purpose handler that (a) receives ABDM's inbound HIP HI request (`/api/v3/hip/health-information/request`), saves the HIU's `dataPushUrl` and Curve25519 `keyMaterial` in MySQL, and sends `/hip/on-request` ACK; and (b) supports manual `/api/abdm/hip/health-information/on-request`.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/v3/hip/health-information/request` (inbound webhook), `/api/abdm/hip/health-information/on-request`, `/api/hiecm/data-flow/v3/health-information/hip/on-request`
4. **External ABDM Endpoint (Outbound):** `POST {{ABDM_BASE_URL}}/api/hiecm/data-flow/v3/health-information/hip/on-request` (`config.ABDM_HIP_HI_ON_REQUEST_URL`)
5. **Headers:** Outbound uses `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body (Manual):** `{"patientId": "{{PATIENT_ID}}", "transactionId": "{{OPTIONAL_REAL_TXN_UUID}}", "consentId": "{{OPTIONAL_CONSENT_ID}}"}`. *(Inbound ABDM sends `transactionId`, `hiRequest{consent{id}, dateRange, dataPushUrl, keyMaterial}`.)*
7. **Successful Response:**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "transactionId": "{{REAL_TXN_UUID}}",
  "requestId": "{{ABDM_REQUEST_UUID}}",
  "gatewayStatus": "HTTP_202",
  "message": "Health information request acknowledged successfully to ABDM Gateway"
}
```
8. **Error Responses:** `400 Bad Request` on manual calls if real `transactionId` or `requestId` is absent (`routes_abdm.py:3940-3949`). Duplicate gateway ACKs return `gatewayStatus: "HTTP_400"` (`ABDM-1113`), which `abdm_flows.py` handles gracefully as `SKIPPED_ALREADY_ACKNOWLEDGED`.
9. **Python Internal Working:** `routes_abdm.py:hip_health_information_on_request()` -> `_save_hiu_fidelius_keys()` -> `save_health_information_transfer()` -> `attach_consent_transaction_id()` -> `abdm_http_request()` -> `update_consent_flow_state(STEP_HIP_ON_REQUEST)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Saves the external HIU's `dhPublicKey` & `nonce` into `HIU_KEY:<tid>` (without overwriting any existing local HIU private key when same-server), persists `dataPushUrl` & `dateRange`, links `TransactionId` to the `Direction='HIP'` consent row, sends immediate `ACKNOWLEDGED` to ABDM at webhook arrival, and enforces real IDs on manual calls.
11. **Database Operations:** Reads/writes `abha_health_information_transfers`, `abha_otp_sessions`, `abha_consent_requests`, `abha_api_logs`.
12. **Next Step:** Execute `API HIP-3` (`/api/abdm/hip/data/push-send`) or click **Process** (`API AUTO-2`).
13. **Complete Flow:** `1. Receive HI request -> 2. Save HIU pubKey/nonce & dataPushUrl -> 3. Attach txnId to hip-<id> -> 4. POST /hip/on-request ACK.`

---

#### API HIP-3: HIP Encrypted Data Push (`push-send` / `data-transfer/send`)
1. **API Purpose:** Packages the patient's consented care contexts from MySQL (or explicit `records` payload) into NRCeS FHIR R4 Bundles, encrypts every bundle using Fidelius (`crypto_fidelius`), and pushes them via HTTP POST to `dataPushUrl`.
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/hip/data/push-send`, `/api/abdm/hip/data-transfer/send`
4. **External Target:** The HIU's `dataPushUrl` (either remote HTTPS HIU URL, ABDM `patient-hiu` URL, or local in-process `receive_data_push()` if `_is_local_push_url()` returns `True`).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentId": "{{OPTIONAL_CONSENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_UUID}}",
  "dataPushUrl": "{{OPTIONAL_URL_OVERRIDE}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "patientId": 11,
  "transactionId": "{{TXN_UUID}}",
  "status": "COMPLETED",
  "dataPushUrl": "https://.../api/abdm/hiu/data/push",
  "deliveryStatus": "DELIVERED_IN_PROCESS",
  "recordsPushed": 1,
  "records": [{"recordId": "REC-...", "title": "...", "hiType": "OPConsultation", "careContextReference": "OPD-2026-001", "fideliusEncrypted": true, "checksum": "...", "fhirBundle": {...}}],
  "keyMaterial": {...},
  "endpointCalled": "Calling Data push URL",
  "message": "HIP successfully transferred 1 medical records encrypted via Fidelius to ..."
}
```
8. **Error Responses:**
   - `404`: Explicit `transactionId` not found, or patient not found.
   - `400`: `transactionId` belongs to a different `consentId`; no records/care contexts found (`_load_patient_records_from_db`); or `FIDELIUS_KEY_MISSING` (strict fail-closed refusal to transmit unencrypted records!).
   - `500`: `FIDELIUS_ENCRYPT_ERROR` if encryption throws.
9. **Python Internal Working:** `routes_abdm.py:calling_data_push_url()` -> `hip_transfer_health_data()` -> `_load_patient_records_from_db()` -> `_resolve_hiu_fidelius_keys()` -> `build_abdm_fhir_bundle()` -> `crypto_fidelius.encrypt_health_data()` -> `receive_data_push()` or `build_httpx_client().post(push_url)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Strictly filters records by the consent's `careContexts`, `hiTypes`, and `dateRange` (excluding any HIU-received rows where `ConsentArtefactId != ''` so external records are never echoed back as hospital records, preventing `ABDM-7727`).
    - Auto-generates an ephemeral HIP Curve25519 keypair + nonce, loads HIU public key + nonce, computes MD5 checksum, builds FHIR R4 Bundles from saved `clinicalData` / care contexts, and delivers in-process when pushing to the local middleware's own `dataPushUrl` (or HTTPS POST externally).
11. **Database Operations:** Reads `abha_health_information_transfers`, `abha_otp_sessions`, `abha_consent_requests`, `abha_care_contexts`, `abha_health_records`, `abha_patient_mapping`; inserts HIP transfer copy in `abha_health_records`; updates `abha_health_information_transfers`.
12. **Next Step:** Call `API HIP-4` (`/api/abdm/hip/health-information/notify`).
13. **Complete Flow:** `1. Resolve transfer, consent scope & HIU pubKey -> 2. Load consented records -> 3. Build FHIR R4 Bundles -> 4. Fidelius encrypt -> 5. Push to dataPushUrl.`

---

#### API HIP-4: HIP Data Flow Completion Notification
1. **API Purpose:** Notifies ABDM Gateway that the HIP has delivered all consented records for `transactionId`/`consentId` (`TRANSFERRED` / `DELIVERED`).
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/hip/health-information/notify`, `/api/hiecm/data-flow/v3/health-information/notify`
4. **External ABDM Endpoint:** `POST {{ABDM_BASE_URL}}/api/hiecm/data-flow/v3/health-information/notify` (`config.ABDM_HIP_HI_NOTIFY_URL`)
5. **Headers:** Optional `X-API-Key`. Outbound sends `Bearer {{ACCESS_TOKEN}}`, `X-CM-ID`, `REQUEST-ID`, `TIMESTAMP`.
6. **Request Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentId": "{{OPTIONAL_CONSENT_ID}}",
  "transactionId": "{{OPTIONAL_TXN_UUID}}"
}
```
7. **Successful Response:**
```json
{
  "success": true,
  "status": "TRANSFERRED",
  "transactionId": "{{TXN_UUID}}",
  "consentId": "{{CONSENT_ID}}",
  "gatewayStatus": "HTTP_202",
  "message": "HIP data flow notification sent successfully to ABDM Gateway"
}
```
8. **Error Responses:** `400` if `consentId` or `transactionId` cannot be resolved; returns `{"success": false, "status": "FAILED", "gatewayError": ...}` on gateway `>= 400` or unreachable.
9. **Python Internal Working:** `routes_abdm.py:hip_data_flow_notification()` -> `update_health_information_transfer_status(..., "COMPLETED")` -> builds `statusResponses` from transferred `abha_health_records` / `abha_care_contexts` -> `abdm_http_request()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Auto-resolves `transactionId` & `consentId` from DB/session, auto-constructs `statusResponses` (`careContextReference`, `hiStatus: "DELIVERED"`, `description: "Transferred"`) dynamically from pushed records, and updates transfer status cleanly.
11. **Database Operations:** Reads `abha_health_information_transfers`, `abha_otp_sessions`, `abha_health_records`, `abha_care_contexts`; updates `abha_health_information_transfers`; logs `abha_api_logs`.
12. **Next Step:** On HIU side, data is now available via `API M3-7` (`/patients/records`).
13. **Complete Flow:** `1. Resolve IDs & delivered careContexts -> 2. Mark transfer COMPLETED -> 3. POST /v3/health-information/notify -> 4. Return TRANSFERRED.`

---

#### API HIP-5: List HIP Data Transfer Requests (`/hip-transfer` Feed)
1. **API Purpose:** Returns a combined feed of active/completed HIP consent notifications and data transfer requests for the ProDoc `/hip-transfer` screen.
2. **HTTP Method:** `GET`
3. **Python Endpoint:** `/api/abdm/hip/requests` (optional `?patientId=...`)
4. **External ABDM Endpoint:** None.
5. **Headers:** Optional `X-API-Key`.
6. **Request Body:** None (`GET`).
7. **Successful Response:** `{"success": true, "count": 1, "requests": [{"key": "...", "patientId": 11, "patientName": "...", "consentId": "...", "transactionId": "...", "hiTypes": [...], "careContexts": [...], "dataPushUrl": "...", "status": "...", "recordCount": 1}]}`.
8. **Error Responses:** Standard `401` if `PRODOC_API_KEY` invalid.
9. **Python Internal Working:** `routes_abdm.py:list_hip_transfer_requests()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Merges `HIP_CONSENT:*` sessions with `abha_health_information_transfers` and `abha_patient_mapping` demographics sorted newest-first.
11. **Database Operations:** Reads `abha_patient_mapping`, `abha_otp_sessions`, `abha_health_information_transfers`.
12. **Next Step:** Trigger `POST /api/abdm/hip/transfer/execute` or `/api/abdm/hip/flow/process`.
13. **Complete Flow:** `1. GET /api/abdm/hip/requests -> 2. Merge DB sessions & transfers -> 3. Return sorted list.`

---

### 5.12 Internal Automation APIs (Orchestrator Flows A1 / A2 / A3)

#### API AUTO-1: HIU Auto-Chain Orchestrator (`A1`: `consent/status` -> `consent/artefact` -> `health-information/request`)
1. **API Purpose:** Executes or resumes the 3-step post-approval HIU pipeline manually from Postman or automatically from the consent webhook / periodic sweep.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/flow/auto`
4. **External ABDM Endpoint:** Calls `ABDM_HIU_HI_REQUEST_URL` in Step 3 (`POST /api/hiecm/data-flow/v3/health-information/request`).
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:** `{"patientId": "{{PATIENT_ID}}", "consentRequestId": "{{OPTIONAL_UUID}}", "forceRetry": false}`.
7. **Successful Response:** `{"flow": "hiu_auto", "success": true, "consentRequestId": "...", "consentArtefactId": "...", "patientId": "11", "transactionId": "...", "steps": [...], "overallStatus": "COMPLETED", "message": "HIU consent flow completed cleanly."}`.
8. **Error Responses:** `400` if all identifiers missing or consent was `DENIED`/`REVOKED`/`EXPIRED`; `404` if no `HIU` consent row found; returns `"alreadyRunning": true, "overallStatus": "IN_PROGRESS"` if another worker holds the MySQL lock; returns `"overallStatus": "FAILED", "failedStep": ...` on step error.
9. **Python Internal Working:** `routes_abdm.py:hiu_flow_auto_endpoint()` -> `abdm_flows.run_hiu_auto_flow()` -> `claim_consent_flow_lock()` -> sequential internal calls to `post_consent_request_status`, `post_consent_artefact`, `request_health_information`, `_wait_for_rekeyed_txn_id()` -> `release_consent_flow_lock()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Enforces both in-process `asyncio.Lock` and atomic MySQL `FlowLockedBy`/`FlowLockedAt` locking, skips already-completed steps unless `forceRetry=true`, retries transient/5xx errors up to `ABDM_FLOW_STEP_MAX_RETRIES`, supports `SKIPPED_FALLBACK` (`ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK`) if callback artefact ID exists, and waits up to `ABDM_HI_ON_REQUEST_WAIT_SECONDS` for transaction rekeying.
11. **Database Operations:** Reads/locks/updates `abha_consent_requests`, `abha_health_information_transfers`, `abha_otp_sessions`.
12. **Next Step:** Wait for HIP data push (`API M3-5`) then call `API AUTO-3`.
13. **Complete Flow:** `1. Claim DB lock -> 2. Status check -> 3. Artefact load -> 4. HI request & wait rekey -> 5. Update timeline & release lock.`

---

#### API AUTO-2: HIP Process Flow (`A2`: `on-notify` -> `on-request` -> `push-send` -> `notify`) & 1-Click Console Executor
1. **API Purpose:** Executes the entire 4-step HIP data transfer pipeline in one call (invoked by the **Process** button in `/inbox`, or via `/hip-transfer` console's `/transfer/execute` alias).
2. **HTTP Method:** `POST`
3. **Python Endpoints:** `/api/abdm/hip/flow/process` (`strict_gateway_ack=True`) and `/api/abdm/hip/transfer/execute` (`force_retry=True`, `strict_gateway_ack=False`, console-compatible response shape)
4. **External ABDM Endpoints:** Calls `/hip/on-notify`, `/hip/on-request`, `dataPushUrl`, and `/health-information/notify`.
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:** `{"patientId": "{{PATIENT_ID}}", "consentRequestId": "{{OPTIONAL_hip-consentId}}", "consentId": "{{OPTIONAL}}", "transactionId": "{{OPTIONAL}}", "forceRetry": false}`.
7. **Successful Response (`/flow/process`):** `{"flow": "hip_process", "success": true, "consentRequestId": "hip-...", "consentId": "...", "patientId": "11", "transactionId": "...", "recordsPushed": 1, "deliveryStatus": "DELIVERED_IN_PROCESS", "gatewayStatus": "HTTP_202", "flowStatus": "Transfer notified", "steps": [...], "overallStatus": "COMPLETED", ...}`.
8. **Error Responses:** `400` if HI Request has not arrived yet (`missing transfer record / dataPushUrl`); `404` if no `Direction='HIP'` consent row matches; `"alreadyRunning": true` if locked; `"overallStatus": "FAILED"` if push or gateway ACK fails.
9. **Python Internal Working:** `routes_abdm.py:hip_flow_process_endpoint()` / `execute_hip_transfer_one_click()` -> `abdm_flows.run_hip_process_flow()` -> `claim_consent_flow_lock()` -> internal calls to `hip_consent_on_notify`, `hip_health_information_on_request`, `calling_data_push_url`, `hip_data_flow_notification`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Enforces MySQL lock on `hip-<consentId>`, verifies HI request arrival gate before proceeding, treats duplicate gateway ACKs (`ABDM-1113` / `"duplicate"`) cleanly as `SKIPPED_ALREADY_ACKNOWLEDGED`, retries transient 5xx/network failures, and updates the HIP timeline monotonically without altering any HIU row.
11. **Database Operations:** Reads/locks/updates `abha_consent_requests`, `abha_health_information_transfers`, `abha_health_records`, `abha_otp_sessions`.
12. **Next Step:** On HIU side, call `API AUTO-3` (`/api/abdm/hiu/flow/view`).
13. **Complete Flow:** `1. Claim HIP DB lock -> 2. Confirm HI request arrived -> 3. ACK on-notify & on-request (skip if done) -> 4. Fidelius push -> 5. Notify ABDM -> 6. Release lock.`

---

#### API AUTO-3: HIU View Flow (`A3`: `health-information/status` -> `patients/records`)
1. **API Purpose:** One-call orchestrator invoked by the **VIEW** button in `/inbox` to confirm transfer completion and return decrypted + doctor-readable records.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/abdm/hiu/flow/view`
4. **External ABDM Endpoint:** None.
5. **Headers:** Optional `X-API-Key`; `Content-Type: application/json`.
6. **Request Body:** `{"patientId": "{{PATIENT_ID}}", "consentRequestId": "{{OPTIONAL_UUID}}", "transactionId": "{{OPTIONAL_UUID}}"}`.
7. **Successful Response:** `{"flow": "hiu_view", "success": true, "consentRequestId": "...", "patientId": 11, "transactionId": "...", "status": "COMPLETED", "patientSummary": {...}, "totalRecords": 1, "records": [...], "steps": [...], "overallStatus": "COMPLETED"}`.
8. **Error Responses:** `400` if no ID passed; `404` if explicit `consentRequestId` is not an `HIU`/`BOTH` consent; `"overallStatus": "FAILED"` if status/records step errors.
9. **Python Internal Working:** `routes_abdm.py:hiu_flow_view_endpoint()` -> `abdm_flows.run_hiu_view_flow()` -> `post_health_information_status` -> `post_received_health_records` -> `record_hiu_data_received_on_consent()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Resolves `patientId` & `transactionId` from the `HIU` consent row, runs status + records steps with transient retries, and ensures the HIU consent row is marked `COMPLETED` when `records` are present.
11. **Database Operations:** Reads `abha_consent_requests`, `abha_health_information_transfers`, `abha_health_records`; updates `abha_consent_requests`.
12. **Next Step:** Display readable clinical view in UI.
13. **Complete Flow:** `1. POST ID -> 2. Check transfer status -> 3. Fetch readable records -> 4. Sync HIU COMPLETED state -> 5. Return records.`

---

### 5.13 Webhook and Callback APIs (Inbound from ABDM Gateway)

> **Security & Reliability Behavior:** All `/api/v3/*`, `/api/hiecm/*`, `/v0.5/*`, `/v1.0/*`, and `/webhook*` paths are exempt from `PRODOC_API_KEY` so ABDM Gateway can deliver callbacks unobstructed.

#### API WH-1: HIU Health Information On-Request Callback
1. **API Purpose:** Receives ABDM Gateway's async response to API M3-4 (`/health-information/request`), delivering ABDM's canonical `transactionId` and rekeying the HIU provisional transfer row.
2. **HTTP Method:** `POST`
3. **Python Endpoint:** `/api/v3/hiu/health-information/on-request` (Inbound)
4. **External ABDM Endpoint:** Inbound callback from ABDM.
5. **Headers:** `request-id` (optional).
6. **Request Body (from ABDM):** `{"hiRequest": {"transactionId": "{{ABDM_TXN_UUID}}", "sessionStatus": "ACKNOWLEDGED"}, "response": {"requestId": "{{REQ_UUID}}"}}` (or `"error": {...}`).
7. **Successful Response:** `{"status": "ACK", "transactionId": "{{ABDM_TXN_UUID}}", "requestId": "{{REQ_UUID}}"}`.
8. **Error Responses:** Never returns HTTP 400 to ABDM; records `"error"` on the transfer row while returning `ACK`.
9. **Python Internal Working:** `routes_abdm.py:hiu_health_information_on_request()` -> `webhook_reader.process_callback()` -> `store.rekey_health_information_transfer(resp_rid, abdm_tid)`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:** Collision-safely rekeys the provisional transfer (`TransactionId == requestId`) and its `HIU_KEY:*` / parent `HIU` consent row to ABDM's canonical `transactionId` inside a deadlock-retried MySQL transaction (even if HIP push already created the `new_tid` row first!).
11. **Database Operations:** Reads/updates/merges `abha_health_information_transfers`, `abha_otp_sessions`, `abha_consent_requests`, `abha_health_records`, `abha_api_logs`.
12. **Next Step:** HIP pushes data to `dataPushUrl` (`API M3-5`).
13. **Complete Flow:** `1. ABDM posts on-request -> 2. process_callback logs & wakes waiters -> 3. rekey_health_information_transfer merges & commits new_tid -> 4. Return ACK.`

---

#### API WH-2: Core Push Webhook Receivers & Catch-All Listeners
1. **API Purpose:** Capture all remaining asynchronous ABDM callbacks (`on-generate-token`, `on-carecontext`, `hiu/consent/request/notify`, plus catch-all `/api/v3/{subpath}`, `/api/hiecm/{subpath}`, `/v0.5/{subpath}`, `/v1.0/{subpath}`, `/webhook/{subpath}` and `/api/abdm/webhook/callback`), correlate `requestId`, update MySQL, and trigger background workflows.
2. **HTTP Methods:** `POST` (explicit routes) / `GET, POST, PUT, PATCH` (catch-alls & `/webhook` / `/api/abdm/webhook/callback`)
3. **Python Endpoints:**
   - Explicit: `/api/v3/hip/token/on-generate-token`, `/api/v3/hip/link/on-carecontext`, `/api/v3/hiu/consent/request/notify`, `/api/abdm/webhook/callback`, `/webhook`
   - Catch-alls (`routes_abdm.py:5338-5342`): `/api/v3/{subpath:path}`, `/api/hiecm/{subpath:path}`, `/v0.5/{subpath:path}`, `/v1.0/{subpath:path}`, `/webhook/{subpath:path}`
4. **External ABDM Endpoint:** Inbound endpoints called by ABDM Gateway.
5. **Headers:** Reads `request-id` / `REQUEST-ID`.
6. **Request Body:** Dynamic JSON pushed by ABDM (e.g., `{linkToken, response{requestId}}`, `{acknowledgement, response{requestId}}`, `{notification{consentRequestId, status, consentArtefacts}, response{requestId}}`).
7. **Successful Response:** `{"status": "ACK", "confirmation": "I have received this message", "request_id": "...", "matched_request": "...", "has_link_token": false, "received_at": "..."}`.
8. **Error Responses:** Returns `ACK` safely even if payload has `"error"` (error details are extracted and persisted to `abha_consent_requests` / `abha_care_contexts` / `abha_health_information_transfers` rather than rejecting ABDM with 4xx).
9. **Python Internal Working:** `routes_abdm.py:receive_webhook_message()` / `receive_catchall_webhook_message()` -> `webhook_reader.handle_webhook_callback()` -> `process_callback()` -> `on_message_received()`.
10. **SPECIAL NOTE – AUTOMATIC PYTHON PROCESSING:**
    - Deduplicates callbacks by `uid`, correlates `requestId` against `sent_requests` & `abha_api_logs`, wakes blocked `asyncio.Event` (`pending_events`), saves JWT `linkToken`, updates `abha_care_contexts`, creates `Direction='HIP'` rows if `consentDetail` arrives, updates `HIU` consent status monotonically, and **automatically launches `run_hiu_auto_flow` (`A1`)** in background when a `HIU` consent turns `GRANTED`.
11. **Database Operations:** Reads `abha_api_logs`, `abha_patient_mapping`; updates/inserts `abha_tokens`, `abha_patient_mapping`, `abha_care_contexts`, `abha_consent_requests`, `abha_health_information_transfers`, `abha_otp_sessions`, `abha_api_logs`.
12. **Next Step:** Handled automatically (or visible in `/inbox`).
13. **Complete Flow:** `1. ABDM posts callback -> 2. process_callback parses & saves state -> 3. Wakes pending waiter / spawns A1 -> 4. Fires on_message_received ACK.`

---

### 5.14 Inbox, Dashboard, DB Viewer & Debug APIs

#### API UI-1: Unified Inbox Feed & Clear (`routes_inbox.py`, `ENABLE_INBOX_ROUTES=1`)
- **`GET /api/abdm/notifications/inbox`** (`get_notifications_inbox`): Aggregates `pendingRequests`, `hipTransferRequests`, `failedRequests`, `completedRequests`, and `incomingWebhookFeed`, cleanly separating `ABDM_ERROR` vs `TECHNICAL_ERROR` and enforcing `PROCESS` only on `HIP` rows with ready `dataPushUrl` and `VIEW` only on completed `HIU` rows. **Automatic processing:** Merges `abha_consent_requests`, `abha_health_information_transfers`, `HIP_CONSENT:*` sessions, and `abha_care_contexts` with `minCareContextId`/`minLogId` cutoffs.
- **`POST /api/abdm/inbox/clear`** (`clear_inbox_notifications`): Clears `abha_consent_requests`, `abha_health_information_transfers`, `HIP_CONSENT%` sessions, RAM `received`/`seen_uuids`, and advances `minLogId`/`minCareContextId` cutoffs in `abha_tokens` (`__DASHBOARD_STATE__`) while keeping patient mappings, M1 tokens, and care contexts intact.
- **`GET /inbox` (`/api/abdm/inbox`)** (`get_inbox_ui`): 5-tab interactive HTML Notification Center (`Pending (HIU)`, `HIP Data Transfers`, `Failed / Errors`, `Live Webhook Data Feed`, `Completed / Granted`) with auto-refresh (`INBOX_REFRESH_INTERVAL_MS`, default `5000ms`), Process/VIEW/Resume-HIU buttons, and doctor-readable modal + Print + escaped raw JSON toggle.
- **`GET /hip-transfer` (`/api/abdm/hip-transfer`)** (`get_hip_transfer_screen`): Single-screen HTML HIP Data Transfer Console polling `/api/abdm/hip/requests` (`HIP_REFRESH_INTERVAL_MS`, default `4000ms`) and invoking `/api/abdm/hip/transfer/execute`.

#### API UI-2: Database Viewer (`routes_abdm.py`)
- **`GET /api/abdm/db-viewer`** (`view_database_dashboard`): Standalone HTML table browser reading `abha_patient_mapping`, `abha_care_contexts`, and `abha_tokens` directly from MySQL. **No special automatic processing** (no `ADMIN_VIEWER_*` auth check is currently wired in code).

#### API UI-3: Demo & Debug Routes (`routes_demo.py`, Disabled by Default: `ENABLE_DEMO_ROUTES=0`)
All 10 endpoints below are mounted **only** when `ENABLE_DEMO_ROUTES=1`:
- **`GET /api/abdm/logs`** (`list_api_audit_logs`): Queries `abha_api_logs` filtered by `limit`, `log_type`, `patient_id`.
- **`GET /callbacks`** (`list_callbacks`): Live JSON combining RAM `sent_requests`/`received` + MySQL `abha_consent_requests` + `abha_api_logs` (filtered above `min_log_id`).
- **`GET /m1-status`** (`m1_status`): Returns `otp_transactions`, `active_verifications`, `linked_patients`, `verified_patients`.
- **`GET /link-token/{abha_address}`** (`get_saved_link_token`): Looks up cached 180-day link token by ABHA address (`404` if missing).
- **`POST /poll-now`** (`poll_now`): Calls `poll_webhook_site(force=True)` for `webhook.site`.
- **`POST /reseed-callbacks`** (`reseed_callbacks`): Clears `seen_uuids` and replays `webhook.site` messages via `poll_webhook_site(clear_seen=True, force=True)`.
- **`POST /simulate`** (`simulate`): Demo helper posting a synthetic `on-generate-token` callback to `WEBHOOK_SITE_URL` and waiting `SIMULATE_WAIT_SECONDS`.
- **`POST /reset-demo`** (`reset_demo`): Calls `clear_demo_store()` (`DELETE FROM abha_consent_requests`, clears RAM demo state, advances `minLogId`/`minCareContextId`).
- **`GET /bridge-url`** (`get_bridge_url`): Returns configured `bridge_url`, `webhook_token`, `bridge_endpoint`.
- **`GET /dashboard`** (`dashboard`): Legacy real-time debug HTML dashboard refreshing every `DASHBOARD_REFRESH_INTERVAL_MS` (`1500ms`).

---
## 6. Special Section: Automatic API Mapping and Automation

### A. Global Access Token Automation (`abdm_client.py`)
1. **First Generation (`abdm_client.py:180-227`):** `get_access_token(force_refresh=False)` inspects module-level globals `GLOBAL_ACCESS_TOKEN` and `GLOBAL_ACCESS_TOKEN_EXPIRY`. When empty, it builds `{"clientId": config.CLIENT_ID, "clientSecret": config.CLIENT_SECRET, "grantType": "client_credentials"}` and POSTs to `config.SESSION_URL` (`POST {{ABDM_BASE_URL}}/api/hiecm/gateway/v3/sessions`) using `build_httpx_client(...)`.
2. **Storage, Reuse & Preemptive Refresh (`190-196, 219-225`):** Stores `data["accessToken"]` in `GLOBAL_ACCESS_TOKEN`, sets `GLOBAL_ACCESS_TOKEN_EXPIRY = now + expires_in` (default fallback `TOKEN_EXPIRY_FALLBACK = 600s` if `expiresIn` omitted), and syncs `store.token_cache`. Subsequent requests reuse `GLOBAL_ACCESS_TOKEN` without calling ABDM as long as `time.time() < (GLOBAL_ACCESS_TOKEN_EXPIRY - config.TOKEN_REFRESH_BUFFER_SECONDS)` (default `30s` safety buffer).
3. **HTTP 401 Detection, Invalidation & Single Retry (`239-247, 275-279, 337-341`):**
   - Both `abdm_http_request()` and `send_to_abdm()` wrap outbound gateway/ABHA calls.
   - If ABDM responds with HTTP `401`, `is_gateway_token_expired(status_code, body_text)` checks whether the error actually belongs to a **citizen** token (`abdm-1006`, `abdm-1007`, `x-token`, `r-token`, `refresh token`). If **not** a citizen X/R-token rejection, it invokes `invalidate_global_access_token()`, calls `await get_access_token(force_refresh=True)`, and **retries the exact HTTP request once** with the fresh Bearer token.
   - **Important Exception Check:** `initiate_consent_request` (`routes_abdm.py:2480-2523`) acquires its token via `_safe_access_token()` and uses `build_httpx_client().post(...)` directly rather than `abdm_http_request()`, so a mid-flight 401 on `/consent/init` will **not** auto-retry inside that single call (though `get_access_token()` already checks the 30s expiry buffer beforehand).

### B. Automatic Patient Mapping (`abha_service.py`, `routes_abdm.py`, `store.py`)
1. **When `patientId` Is Provided:**
   - Used as primary lookup key in `abha_patient_mapping` (`get_m1_linked(patientId)`), `abha_profiles` (`get_m1_profile(patientId)`), and `abha_tokens` (`get_m1_token(patientId)`).
   - If the client also passes `tempPatientId` (`TMP-*`) or an existing `TMP-*` mapping matches the same `ABHAAddress` (`routes_abdm.py:1120-1126`), `store.promote_temp_patient_id(temp_pid, real_pid)` merges/re-points all rows across `abha_patient_mapping`, `abha_profiles`, `abha_tokens`, `abha_care_contexts`, `abha_consent_requests`, `abha_health_information_transfers`, `abha_health_records`, `abha_otp_sessions`, and `abha_api_logs`.
2. **When `patientId` Is Missing:**
   - In M1 enrolment/search (`abha_service._resolve_or_create_temp_patient_id`), `_find_existing_patient_id_in_db()` checks `abha_patient_mapping` by `Mobile`, `ABHANumber` (with or without hyphens), or `ABHAAddress`, sorting real IDs ahead of `TMP-*`. If still unknown, Python generates an isolated `TMP-<8HEX>` ID so concurrent patients sharing a hospital reception mobile never overwrite one another.
   - In M2/M3 (`/link-token`, `/care-context/register`, `/consent/init`), Python resolves `patientId` from `abhaAddress` / `abhaNumber` / `patientReferenceNumber` (`PRODOC-<id>`), and resolves `abhaAddress` + `name` + `gender` + `yearOfBirth` back from MySQL (`_resolve_patient_demographics_from_db()`).
3. **Preventing Incorrect Cross-Patient Matching:**
   - Strictly rejects placeholder strings (`"null"`, `"none"`, `"undefined"`, `"<...>"`, `"{{...}}"`, `"PASTE_*"`) via `_clean_real_id()` / `_clean_patient_id_input()`.
   - In M3 `receive_data_push` (`routes_abdm.py:3221`), `allow_patient_fallback=False` strictly forbids falling back to "latest transfer by patientId" — a valid `transactionId` is mandatory.
   - In `abdm_flows.py`, HIU flows look up only `Direction IN ('HIU', 'BOTH')` rows and HIP flows look up only `Direction = 'HIP'` rows.
   - **Illustrative Body Examples:**
     - *With `patientId`:* `{"patientId": 11}` (API 11/12/13/14/15/16 & `/link-token` auto-fill `abhaAddress`, demographics, artefacts, or transactions from DB).
     - *Without `patientId`:* `{"patientAbhaAddress": "{{ABHA_ADDRESS}}", "hiTypes": ["OPConsultation"]}` (API 11 resolves `patientId` from `abha_patient_mapping`), or `{"aadhaarNumber": "{{12_DIGITS}}", "consent": true}` (API 1 generates `TMP-*` until promoted).

### C. Automatic Transaction ID Mapping
| Identifier | Storage Locations | Auto-Resolution Behavior | When Resolution Fails |
|---|---|---|---|
| Enrolment `txnId` | RAM `m1_enrolments` + MySQL `abha_otp_sessions` (`enrol:<txnId>`, `enrol:<pid>`) | Resolved automatically in `verify-otp`, `mobile/send-otp`, `mobile/verify-otp`, `abha-suggestions`, `abha-address` via `_find_latest_enrol_session()` | HTTP `400` (`No pending Aadhaar enrolment transaction found`) |
| `searchTxnId` | RAM `m1_searches` + MySQL `abha_searches` | Auto-resolved in `/abha/search` Stage B (`REQUEST_OTP`) by `patientId` or `searchTxnId` (when `selectedIndex` mode used) | HTTP `400` (`searchTxnId ... is required`) — *unless* direct `abhaAddress`/`abhaNumber` login is used |
| `otpTxnId` | RAM `m1_otp_txns` + MySQL `abha_otp_sessions` (`search:<otpTxnId>`) | Auto-resolved in `/abha/search` Stage C (`VERIFY_OTP`) and OPD `/register-patient/verify-otp` by `patientId`/`mobile`/`abhaNumber` | HTTP `400` (Search Stage C) or `success: false` (OPD Verify) |
| `verificationId` | RAM `m1_verifications` + MySQL `abha_otp_sessions` (`verif:<id>`, `verif_pat:<pid>`) | Auto-resolved in `/patients/link-existing` by `patientId` | Returns `{"success": false, "errorCode": "ABHA_LINK_FAILED"}` if no ABHA details found |
| Care Context `transactionId` (`TXN-CC-*`) | MySQL `abha_care_contexts` + RAM `care_context_transactions` | Auto-resolved in `/care-context/status` when only `patientId` is given | Returns `status: "NOT_FOUND"` |
| HI Transfer `transactionId` (UUID) | MySQL `abha_health_information_transfers` + `abha_consent_requests.TransactionId` | Provisional `req_id` auto-rekeyed to ABDM UUID by `rekey_health_information_transfer()`; auto-resolved in APIs 15/16 & HIP Steps 2–4 by `consentId`/`patientId` | **Never fabricated** on `receive_data_push` (`404`) or `hip/on-request` (`400`) or `hip/notify` (`400`) |

### D. Automatic `X-LINK-TOKEN` Generation (`routes_abdm.py:837-1012, 1166-1259`)
1. **Patient Lookup:** `_resolve_patient_demographics_from_db()` pulls `abhaAddress`, `name`, `gender`, `yearOfBirth`, and any stored `LinkToken`.
2. **Token Validation:** `store.is_link_token_valid()` decodes the JWT (`parse_jwt_payload`), verifies `is_m2_link_token()` (requires M2 `hipId`/`abhaAddress`/`transactionId` claims — rejects M1 user tokens mistakenly passed), and checks `exp > now + 300s`.
3. **Cache Lookup:** Checks body `linkToken` -> RAM `link_tokens` -> MySQL `abha_patient_mapping.LinkToken` + `abha_tokens` (`TokenType='LINK_TOKEN'`).
4. **Auto-Generation & Callback Wait:** If absent or expired, `_auto_generate_link_token()` calls `send_to_abdm("POST", config.GENERATE_TOKEN_URL, ...)` and waits via `wait_for_callback(gen_rid, timeout_sec=config.LINK_TOKEN_CALLBACK_WAIT_SECONDS, expected_abha=norm_abha, require_link_token=True)`.
5. **Token Storage & Retry:** `webhook_reader.py` stores the callback JWT in both `abha_tokens` and `abha_patient_mapping`. Python then calls `POST /v3/link/carecontext` with `X-LINK-TOKEN`. If ABDM rejects a cached token (`invalid x auth token`), Python calls `_invalidate_bad_link_token()`, generates a fresh token, and retries **once**.
6. **Note on `ABDM-1092`:** If another system generated an active 180-day token for the same `(HIP_ID, abhaAddress)` and ABDM returns `ABDM-1092 Duplicate Link token request`, Python returns a clear `400` instructing the client to pass `linkToken` or sync `abha_tokens`.

### E. Automatic API Chaining (`abdm_flows.py`)
- **A1 (`run_hiu_auto_flow`):** Triggered **automatically in background** by `webhook_reader.py:446-464` when `/api/v3/hiu/consent/request/notify` delivers `GRANTED` for an `HIU`/`BOTH` row whose `FlowStep` is still `HIU_CONSENT_INIT` or `HIU_CONSENT_GRANTED`. Also resumed automatically by `resume_stale_hiu_flows` / `run_periodic_hiu_sweep` (`main.py:43-44`) or manually via `POST /api/abdm/hiu/flow/auto`.
  - Runs sequentially: `post_consent_request_status()` -> `post_consent_artefact()` -> `request_health_information()` + `_wait_for_rekeyed_txn_id()`.
  - Supports `ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK=1`: if Step 1 or Step 2 hits a transient non-4xx error while `ConsentArtefactIds` already came from the notify callback, marks `SKIPPED_FALLBACK` and proceeds to Step 3.
- **A2 (`run_hip_process_flow`):** Triggered **explicitly by user action** (Inbox **Process** button -> `POST /api/abdm/hip/flow/process`, or `/hip-transfer` -> `POST /api/abdm/hip/transfer/execute`).
  - Pre-gate: verifies `abha_health_information_transfers` has a ready `DataPushUrl` from `/api/v3/hip/health-information/request`.
  - Runs sequentially: `hip_consent_on_notify` -> `hip_health_information_on_request` -> `calling_data_push_url` -> `hip_data_flow_notification`. Already-ACKed steps (`COMPLETED` in `CompletedStepsJson` or `ABDM-1113` duplicate ACK) are recorded cleanly as `SKIPPED_COMPLETED` / `SKIPPED_ALREADY_ACKNOWLEDGED`.
- **A3 (`run_hiu_view_flow`):** Triggered **explicitly** by Inbox **VIEW** button -> `POST /api/abdm/hiu/flow/view`. Runs `post_health_information_status()` -> `post_received_health_records()` -> `record_hiu_data_received_on_consent()`.

```mermaid
sequenceDiagram
    participant Citizen as ABHA App
    participant ABDM as ABDM Gateway
    participant WH as webhook_reader.py
    participant Flow as abdm_flows.py
    participant DB as MySQL (abdm)
    participant User as ProDoc / Inbox UI

    User->>ABDM: POST /api/abdm/hiu/consent/init
    Citizen->>ABDM: Approves Consent (GRANTED)
    ABDM->>WH: POST /api/v3/hiu/consent/request/notify
    WH->>DB: update_consent_status(GRANTED, artefacts)
    WH->>Flow: spawn_background_task(run_hiu_auto_flow) [A1]
    Flow->>DB: claim_consent_flow_lock()
    Flow->>Flow: Step 1: post_consent_request_status
    Flow->>Flow: Step 2: post_consent_artefact
    Flow->>ABDM: Step 3: POST /health-information/request
    ABDM->>WH: POST /api/v3/hiu/health-information/on-request
    WH->>DB: rekey_health_information_transfer(reqId -> txnId)
    Flow->>DB: release_consent_flow_lock()

    ABDM->>User: POST /api/v3/consent/request/hip/notify (HIP ACK + hip-<cid>)
    ABDM->>User: POST /api/v3/hip/health-information/request (HIP ACK + dataPushUrl)
    User->>Flow: Click "Process" -> POST /api/abdm/hip/flow/process [A2]
    Flow->>User: Fidelius Push -> POST /api/abdm/hiu/data/push
    User->>DB: Decrypts & marks HIU row COMPLETED
    User->>Flow: Click "VIEW" -> POST /api/abdm/hiu/flow/view [A3]
```

### F. Automatic Date Normalization (`routes_abdm.py:77-85, 2383-2422`)
- **UTC `.000Z` Formatting:** `store.now_iso()` (`datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"`) and `routes_abdm._default_date_range()` guarantee millisecond-precision UTC timestamps ending in `Z`, which ABDM Gateway strictly validates (`ABDM-1016` / `ABDM-2402` on bad timestamps).
- **Consent Date Rules (`routes_abdm.py:2386-2422`):**
  - Placeholder strings (`{{...}}`, `<...>`) or unparseable ISO inputs return `None` in `parse_iso()`.
  - Naive datetimes without timezone offset are assumed `UTC`.
  - If `fromDate` is missing -> defaults to `now - DEFAULT_CONSENT_LOOKBACK_DAYS` (`365d`); if `fromDate >= now` -> clamped to `now - 30d`.
  - ABDM prohibits future `dateRange.to`: if `toDate` is missing or `>= now`, Python clamps it to `now - 1 minute`.
  - If both dates were explicitly supplied with `fromDate > toDate`, raises HTTP `400`.
  - `dataEraseAt` missing or in the past defaults to `now + DEFAULT_CONSENT_ERASE_DAYS` (`30d`).

### G. Automatic Webhook Processing (`webhook_reader.py`)
1. **Entry Points:** Direct HTTP POSTs from ABDM via Ngrok hit explicit routes (`/api/v3/hip/token/on-generate-token`, `/api/v3/hip/link/on-carecontext`, `/api/v3/hiu/consent/request/notify`, `/api/v3/hiu/health-information/on-request`, `/api/v3/consent/request/hip/notify`, `/api/v3/hip/health-information/request`) or catch-all routes (`/api/v3/{subpath}`, `/api/hiecm/{subpath}`, `/v0.5/{subpath}`, `/v1.0/{subpath}`, `/webhook/{subpath}`).
2. **Correlation & Deduplication:** `process_callback()` deduplicates by `uid` (`seen_uuids`), extracts `requestId` (`response.requestId` -> `resp.requestId` -> `request-id` header), wakes any `pending_events[request_id]` `asyncio.Event`, and logs `ABDM_CALLBACK` in `abha_api_logs`.
3. **Direct Push vs Polling:** Production starts in zero-polling event-driven mode (`ENABLE_WEBHOOK_POLLING=0`). When enabled (`ENABLE_WEBHOOK_POLLING=1` for local NAT dev), `poll_webhook_site()` queries `WEBHOOK_SITE_API` with `_poll_lock` and backs off `40s` on HTTP `429`.

---

## 7. M1 – Complete ABHA Workflow

### 7.1 Token Types: Gateway Access Token vs. User X-Token
| Aspect | Gateway Access Token (`GLOBAL_ACCESS_TOKEN`) | User `X-token` (`abha_tokens`, `M1_USER_TOKEN`) |
|---|---|---|
| **Issued By** | `POST /api/hiecm/gateway/v3/sessions` | M1 OTP/account verification (`enrol/byAadhaar`, `profile/login/verify`, `verify/user`, `phr/web/login/abha/verify`) |
| **HTTP Header** | `Authorization: Bearer <token>` | `X-token: Bearer <token>` (alongside Gateway `Authorization: Bearer`) |
| **Scope** | Facility/Client session authorization for **all** M1/M2/M3 gateway calls | Citizen-level authorization for reading/downloading **one specific patient's** ABHA profile, card, QR, and profile updates |
| **Storage & Refresh** | RAM (`abdm_client.py`); auto-refreshed on `expiry - 30s` or `401` | MySQL `abha_tokens` (`M1_USER_TOKEN`); auto-refreshed via `R-token` (`GET .../request/token`) when `expires_at - 30s` or `401`/`ABDM-1006` |

### 7.2 Lifecycle Flows Implemented
1. **New ABHA Creation:** `POST /api/abdm/patients/register` (RSA-encrypted Aadhaar OTP) -> `POST /api/abdm/patients/verify-otp` (creates ABHA, stores X-token/profile/mapping) -> optional `POST /api/abdm/patients/mobile/send-otp` & `/mobile/verify-otp` (`CRT_ABHA_108/109`) -> optional `GET`/`POST /api/abdm/patients/abha-suggestions` & `POST /api/abdm/patients/abha-address` (`CRT_ABHA_112`).
2. **Existing ABHA Search & Link:** `POST /api/abdm/abha/search` (`SEARCH` -> `REQUEST_OTP` -> `VERIFY_OTP` -> `verificationId`) -> `POST /api/abdm/patients/link-existing` (validates `verificationId`, promotes `TMP-*`, persists mapping).
3. **OPD Existing-Patient Linking:** `POST /api/abdm/register-patient/send-otp` -> `/verify-otp` -> optional `/verify-user` -> `/profile-details` -> `/link`.
4. **Profile, Card & QR:** `POST`/`GET /api/abdm/patients/profile`, `/card`, `/qr` (all use auto-refreshed `X-token` with cached DB fallback).
5. **Scan & Share:** `POST /api/abdm/scan-share/generate-qr` (counter QR) -> citizen scans in ABHA app -> ABDM calls `POST /api/v3/hip/patient/share` (reuses/registers patient, assigns queue token, sends `/patient-share/v3/on-share` ACK) -> counter clerk runs `POST /api/abdm/scan-share/process-token`.

---

## 8. M2 – Complete HIP Workflow

1. **HIP Setup & Bridge URL:** Facility HRP is registered on ABDM Gateway; `POST /register-bridge` (or startup `_auto_patch_ngrok_bridge`) sets the active HTTPS bridge URL.
2. **Link Token Generation:** `POST /link-token` (or automatic call inside `/care-context/register`) obtains and caches the 180-day `X-LINK-TOKEN` JWT via `/v3/token/generate-token` + `/v3/hip/token/on-generate-token`.
3. **Single & Multiple Care Context Linking:** `POST /api/abdm/hip/care-context/register` accepts 1 or N items in `careContexts[]`. Each item creates a row in `abha_care_contexts` (`PatientId`, `ReferenceNumber` e.g. `OPD-2026-001`, `DisplayTitle`, `HiType`) and stores `clinicalData` inside `abha_health_records` (`RecordId = REC-<referenceNumber>`) while posting `{referenceNumber, display}` entries to `POST /api/hiecm/hip/v3/link/carecontext`.
4. **Status & Listing:** `POST /api/abdm/hip/care-context/status` (updated by `/api/v3/hip/link/on-carecontext`) and `POST /api/abdm/patients/care-contexts`. *(Note: `POST /api/hiecm/hip/v3/link/context/notify` from `Milestone_2` Postman collection is not wrapped locally.)*
5. **User-Initiated Linking & SMS Notify:** Inbound webhooks `/api/v3/hip/patient/care-context/discover`, `/api/v3/hip/link/care-context/init`, `/api/v3/hip/link/care-context/confirm` reply asynchronously to `/on-discover`, `/on-init`, `/on-confirm`; `POST /api/abdm/hip/sms/notify` triggers deep-link SMS via `/sms/notify2`.

### Supported HI Types (`abdm_constants.py:111-129` & `fhir_builder.py:10-59`)
| HI Type Constant | FHIR Profile (`https://nrces.in/ndhm/fhir/r4/StructureDefinition/...`) | SNOMED Composition Code & Display |
|---|---|---|
| `OPConsultation` | `OPConsultRecord` | `371530004` (`Clinical consultation report`) |
| `Prescription` | `PrescriptionRecord` | `440545006` (`Prescription record`) |
| `DiagnosticReport` | `DiagnosticReportRecord` | `721981007` (`Diagnostic studies report`) |
| `DischargeSummary` | `DischargeSummaryRecord` | `373942005` (`Discharge summary`) |
| `ImmunizationRecord` | `ImmunizationRecord` | `41000179103` (`Immunization record`) |
| `HealthDocumentRecord` | `HealthDocumentRecord` | `419891008` (`Record artifact`) |
| `WellnessRecord` | `WellnessRecord` | `371525003` (`Clinical procedure report`) |
| `InvoiceRecord` | `InvoiceRecord` | `371530004` (`Clinical consultation report` fallback in `fhir_builder.py:55`) |

---

## 9. M3 – Complete HIU Workflow

1. **Consent Initiation:** ProDoc calls `POST /api/abdm/hiu/consent/init`. Python normalizes dates, creates a `Direction='HIU'` row (`Status='REQUESTED'`, `FlowStep='HIU_CONSENT_INIT'`, `FlowStatus='Requested to Patient'`), and calls `POST /api/hiecm/consent/v3/request/init`.
2. **Citizen Approval / Rejection:** Patient acts in the ABHA mobile app. ABDM pushes `POST /api/v3/hiu/consent/request/notify`:
   - If `GRANTED`: `webhook_reader.py` stores `ConsentArtefactIds`, advances `FlowStep='HIU_CONSENT_GRANTED'`, and spawns **Chain A1 (`run_hiu_auto_flow`)** in the background.
   - If `DENIED` / `REVOKED` / `EXPIRED`: `update_consent_status()` sets `FlowStep='PATIENT_DECISION'` (terminal decision, not marked `ABDM_ERROR`, A1 skipped).
3. **HIU Auto-Chain (`A1`):** Executes `consent/status` (`Consent status checked`) -> `consent/artefact` (`Consent artefact loaded`) -> `health-information/request` (`Health info requested`). Step 3 generates an HIU Curve25519 keypair + 32B nonce (`HIU_KEY:<tid>`), saves a provisional transfer row, posts `POST /api/hiecm/data-flow/v3/health-information/request`, and waits for `/api/v3/hiu/health-information/on-request` to rekey `TransactionId`.
4. **HIP Side (Separate `HIP` Row):** When ABDM notifies the HIP via `/api/v3/consent/request/hip/notify` and `/api/v3/hip/health-information/request`, Python creates/updates a separate `Direction='HIP'` row (`hip-<consentId>`), saves the HIU's `keyMaterial` + `dataPushUrl`, and sends immediate gateway ACKs. Clicking **Process** in `/inbox` (`A2`) packages FHIR R4 bundles from consented care contexts, encrypts with Fidelius, pushes to `dataPushUrl`, and notifies `/api/hiecm/data-flow/v3/health-information/notify`.
5. **HIU Receive, Decrypt & Display:** `POST /api/abdm/hiu/data/push` validates `transactionId`, decrypts each entry using `HIU_KEY:<tid>` private key, persists decrypted JSON in `abha_health_records`, sets `abha_health_information_transfers.Status='COMPLETED'`, and marks the HIU consent row `COMPLETED` (`Health information received`). Clicking **VIEW** (`A3`: `POST /api/abdm/hiu/flow/view`) runs `/health-information/status` + `/patients/records`, returning `patientSummary` and `readable` doctor sections.

---
## 10. HIP and HIU Data Encryption (Fidelius — `crypto_fidelius.py`)

Health records exchanged in M3 never travel unencrypted over the wire. Both `hip_transfer_health_data()` and `receive_data_push()` in `routes_abdm.py` enforce `crypto_fidelius.py`, which implements the official NHA ABDM **Fidelius** specification (BouncyCastle `curve25519` Short-Weierstrass + HKDF-SHA256 + AES-256-GCM).

### 10.1 Cryptographic Primitives (`crypto_fidelius.py`)
1. **Keypair & Nonce Generation (`generate_keypair()`, `157-191`):**
   - Samples a 32-byte private scalar `d = secrets.randbelow(_N - 1) + 1` on BouncyCastle's Short-Weierstrass Curve25519 domain parameters (`_P`, `_A`, `_B`, `_GX`, `_GY`, `_N`, `32-37`).
   - Computes public point `Q = d * G` in Jacobian projective coordinates (`_ec_add_proj`, `_ec_double_proj`) and encodes it as a **65-byte uncompressed EC point** (`0x04 || X_32B || Y_32B`), Base64-encoded (`public_key_b64`).
   - Generates a **32-byte random cryptographic nonce** (`os.urandom(32)`), Base64-encoded (`nonce_b64`).
   - **Compatibility Fallback (`_compute_shared_secret()`, `130-154`):** Extracts `(x, y)` from either raw 65-byte points or X.509 SPKI DER wrappers (`_extract_uncompressed_point()`), and falls back to RFC 7748 Montgomery `X25519` (`32B` raw or `44B` SPKI DER) if needed.
2. **Diffie-Hellman Key Exchange (`_scalar_mult_x()`, `96-111`):**
   - Validates that the peer's point `(qx, qy)` satisfies the curve equation (`_is_on_curve()`), computes `k * Q`, and returns the 32-byte big-endian affine X-coordinate (`shared_secret`).
3. **Key Derivation & IV (`_derive_fidelius_key_and_iv()`, `210-231`):**
   - Computes `xor_nonce = sender_nonce ^ receiver_nonce` (32 bytes).
   - **First 20 bytes (`xor_nonce[:20]`):** Salt for `HKDF-SHA256` with `length=32` and **empty `info=b""`** -> produces the 256-bit **AES-256 key**.
   - **Last 12 bytes (`xor_nonce[20:32]`):** 96-bit **AES-GCM IV**.
4. **AES-256-GCM Encryption & Authentication Tag (`encrypt_health_data()`, `246-275`):**
   - Serializes the FHIR Bundle to UTF-8 JSON bytes and computes `hashlib.md5(payload_bytes).hexdigest()` (`checksum`).
   - Encrypts using `AESGCM(aes_key).encrypt(iv, payload_bytes, None)` which appends the **16-byte GCM authentication tag** directly to the ciphertext (no prepended IV).
5. **Decryption & Integrity Check (`decrypt_health_data()`, `278-315`):**
   - Derives the identical `shared_secret`, `aes_key`, and `iv`, then decrypts with `AESGCM(aes_key).decrypt(iv, raw_data, None)`.
   - Includes a secondary legacy fallback (`_derive_legacy_aes_key()` with 32B XOR salt and `info=b"Fidelius Key Derivation"` + prepended 12B IV).
   - On `InvalidTag`, raises `ValueError("Data integrity verification failed...")`, causing `receive_data_push` to fail closed with HTTP `422`.

### 10.2 `keyMaterial` JSON Contract (`create_key_material()`, `194-207`)
```json
{
  "cryptoAlg": "ECDH",
  "curve": "Curve25519",
  "dhPublicKey": {
    "expiry": "2026-12-14T10:29:10.000Z",
    "parameters": "Curve25519/32byte random key",
    "keyValue": "{{BASE64_65_BYTE_UNCOMPRESSED_PUBKEY}}"
  },
  "nonce": "{{BASE64_32_BYTE_NONCE}}"
}
```

### 10.3 End-to-End HIP -> HIU Encryption Sequence
1. **HIU Initiates Request (`request_health_information`):** Generates `(hiu_priv, hiu_pub, hiu_nonce)`, persists `{priv, pub, nonce}` in RAM + MySQL `abha_otp_sessions` (`HIU_KEY:<tid>`), and sends `hiu_pub + hiu_nonce` in `hiRequest.keyMaterial`.
2. **HIP Receives Request (`/api/v3/hip/health-information/request`):** Saves `hiu_pub` and `hiu_nonce` into `HIU_KEY:<tid>`.
3. **HIP Encrypts & Pushes (`hip_transfer_health_data`):** Refuses to send if `hiu_pub`/`hiu_nonce` is missing (`FIDELIUS_KEY_MISSING`, HTTP `400`). Generates `(hip_priv, hip_pub, hip_nonce)`, computes `ECDH(hip_priv, hiu_pub)`, derives AES-256 key & IV from `hip_nonce ^ hiu_nonce`, encrypts each FHIR Bundle, records MD5 `checksum`, and POSTs `entries[]` + `hip_pub`/`hip_nonce` to `dataPushUrl`.
4. **HIU Receives & Decrypts (`receive_data_push`):** Loads `hiu_priv` & `hiu_nonce` by strict `transactionId`, reads `hip_pub` & `hip_nonce` from `body.keyMaterial`, computes identical `ECDH(hiu_priv, hip_pub)`, derives the exact AES-256 key & IV, verifies GCM tag, and stores plaintext FHIR JSON in `abha_health_records`.

---

## 11. FHIR Health Record Generation & Readable Parsing

### 11.1 What FHIR R4 Document Bundles Are
HL7 **FHIR R4** (Fast Healthcare Interoperability Resources Release 4) is ABDM's mandatory clinical data interchange standard, profiled by **NRCeS (National Resource Centre for EHR Standards)** under `https://nrces.in/ndhm/fhir/r4/StructureDefinition/*`. Every clinical record exchanged over M3 is a self-contained `"Bundle"` with `"type": "document"`, where `entry[0]` **must** be a `"Composition"` linking all participant (`Patient`, `Practitioner`, `Organization`, `Encounter`) and clinical (`Condition`, `MedicationRequest`, `Observation`, `DiagnosticReport`, `DocumentReference`) resources via `urn:uuid:*` references.

### 11.2 Generation Pipeline (`fhir_builder.py`)
`build_abdm_fhir_bundle()` (`fhir_builder.py:99-364`):
1. **Pass-through guard:** If `clinical_content` is already a FHIR `Bundle` (or wraps `"fhirBundle"`), returns it unchanged.
2. **Core Participants (`130-185`):**
   - `Patient`: Patient ID (`https://prodoc.in/patient-id`), optional ABHA Number (`https://healthid.ndhm.gov.in`), optional ABHA Address (`https://phr.abdm.gov.in`), normalized FHIR `gender` (`male`/`female`/`other`/`unknown`), `birthDate`, and phone `telecom`.
   - `Practitioner`: Uses `doctor`/`practitioner` + `doctorId`/`practitionerId` (or falls back to `"Medical Officer (<org_name>)"` with `eff_hip_id`).
   - `Organization`: Uses `hip_id` (raises `ValueError` if `ABDM_HIP_ID` is missing!) and `FACILITY_NAME`.
   - `Encounter`: Status `finished`, class `AMB` (`ambulatory`), `period.start`.
3. **Clinical Sections (`190-316`):**
   - `diagnosis` / `chiefComplaint` / `complaints` -> `Condition` resource under SNOMED `422843007` (`Chief complaints`).
   - `medications` / `prescription` / `medicines` -> `MedicationRequest` under SNOMED `721912009` (`Medications`).
   - `observations` / `vitals` / `labResults` / `results` -> `Observation` resources; for `hiType == "DiagnosticReport"`, groups them under a `DiagnosticReport` resource (`721981007`); otherwise attaches `Physical examination` (`425044008`) sections.
   - `notes` / `summary` / `text` (or empty-section fallback) -> `DocumentReference` (`371530004` `Clinical Document`) guaranteeing `Composition.section` always has `min >= 1`.
4. **Composition & DocumentBundle (`319-364`):** Sets confidentiality `V` (`very restricted`), SNOMED coding & NRCeS profile URL from `_HI_TYPE_META` for the record's `hiType`, and places `Composition` at `entry[0]`.

### 11.3 All 8 NRCeS `StructureDefinition-*.json` Profiles in Workspace
All 8 local profiles define `Composition` derivatives (`min: 1` on `Composition.section`, with each individual named slice optional `min: 0`):
1. `StructureDefinition-OPConsultRecord.json` (`OPConsultRecord` -> `OPConsultation`; 12 slices: `ChiefComplaints`, `PhysicalExamination`, `Allergies`, `MedicalHistory`, `FamilyHistory`, `InvestigationAdvice`, `Medications`, `FollowUp`, `Procedure`, `Referral`, `OtherObservations`, `DocumentReference`)
2. `StructureDefinition-PrescriptionRecord.json` (`PrescriptionRecord` -> `Prescription`)
3. `StructureDefinition-DiagnosticReportRecord.json` (`DiagnosticReportRecord` -> `DiagnosticReport`)
4. `StructureDefinition-DischargeSummaryRecord.json` (`DischargeSummaryRecord` -> `DischargeSummary`; 10 slices: `ChiefComplaints`, `PhysicalExamination`, `Allergies`, `MedicalHistory`, `FamilyHistory`, `Investigations`, `Medications`, `Procedures`, `CarePlan`, `DocumentReference`)
5. `StructureDefinition-ImmunizationRecord.json` (`ImmunizationRecord` -> `ImmunizationRecord`)
6. `StructureDefinition-HealthDocumentRecord.json` (`HealthDocumentRecord` -> `HealthDocumentRecord`)
7. `StructureDefinition-WellnessRecord.json` (`WellnessRecord` -> `WellnessRecord`; 8 slices: `VitalSigns`, `BodyMeasurement`, `PhysicalActivity`, `GeneralAssessment`, `WomenHealth`, `Lifestyle`, `OtherObservations`, `DocumentReference`)
8. `StructureDefinition-InvoiceRecord.json` (`InvoiceRecord` -> `InvoiceRecord`)

### 11.4 Fictional FHIR Bundle Example (Illustrative)
```json
{
  "resourceType": "Bundle",
  "type": "document",
  "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/DocumentBundle"]},
  "entry": [
    {
      "fullUrl": "urn:uuid:{{COMP_UUID}}",
      "resource": {
        "resourceType": "Composition",
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/OPConsultRecord"]},
        "status": "final",
        "title": "OP Consultation Record",
        "subject": {"reference": "urn:uuid:{{PAT_UUID}}", "display": "Fictional Patient"},
        "section": [{"title": "Chief complaints", "entry": [{"reference": "urn:uuid:{{COND_UUID}}"}]}]
      }
    },
    {"fullUrl": "urn:uuid:{{PAT_UUID}}", "resource": {"resourceType": "Patient", "name": [{"text": "Fictional Patient"}], "gender": "male"}}
  ]
}
```

### 11.5 Receiving HIU Doctor-Readable Formatting (`fhir_readable.py`)
When `POST /api/abdm/hiu/patients/records` or `POST /api/abdm/hiu/flow/view` runs:
1. **`sanitize_sensitive_data()` (`73-85`):** Recursively deletes keys matching `private_key`, `priv_key`, `key_material`, `nonce`, `link_token`, `client_secret`, `password`, `authorization`, `access_token`, `jwt`, `signature`.
2. **`format_fhir_record_readable()` (`656-919`):** Resolves `urn:uuid:` / resource references (`_extract_reference_map()`), formats timestamps in **IST (`UTC+05:30`) `dd-MMM-yyyy`**, extracts patient age/gender, doctor, facility, and separates resources into:
   - `sections`: `chiefComplaints`, `vitals`, `diagnosis`, `allergies`, `procedures`, `adviceAndFollowUp`
   - `medications`: `[{drug, dose, frequency, duration}]`
   - `labs`: `[{test, result, unit, referenceRange, abnormalFlag}]` (with `ABNORMAL_CODE_MAP` e.g. `H -> High`, `L -> Low`)
   - Decoded `DocumentReference` text/JSON attachments and flattened `otherResources` (never rendering raw JSON blobs as primary doctor output).
3. **`build_patient_summary()` (`922-938`):** Aggregates top-level `patientSummary` (`name`, `ageGender`, `abhaAddress`) for the VIEW modal header.

---

## 12. Database Documentation (`abdm_mysql_schema.sql` & `store.py`)

### 12.1 RAM State vs. Persistent MySQL Storage
- **RAM-only (lost on server restart):** `sent_requests` (outbound `request_id` tracker), `received` (rolling 200-item feed), `seen_uuids` (webhook UID dedup set), `pending_events` (`asyncio.Event` callback waiters), `token_cache` / `GLOBAL_ACCESS_TOKEN` (auto-reacquired from ABDM), `care_context_transactions`, `m1_enrolments` (duplicated in MySQL `abha_otp_sessions`), `m1_verifications` (duplicated in `abha_otp_sessions`).
- **Write-through MySQL-backed caches:** `link_tokens`, `m1_patient_tokens`, `m1_searches`, `m1_otp_txns`, `m1_linked_patients`, `m1_patient_profiles`, `health_info_transfers` — hydrated from MySQL at startup (`store.py:2843-2855`) and kept synchronized on writes/rekeys.

### 12.2 Verified Table Reference (All 9 Schema Tables + `abha_api_logs`)

| Table | Purpose & Persistence | Primary Key & Key Columns | Written / Updated By | Read By |
|---|---|---|---|---|
| `abha_patient_mapping` | Persistent patient <-> ABHA linkage & 180-day `LinkToken` | **PK:** `PatientId`; `RegNo`, `ABHANumber`, `ABHAAddress`, `PatientName`, `DOB`, `Gender`, `Mobile`, `LinkToken`, `LinkTokenExpiry`, `Status` | APIs M1-2, M1-4, M1-6, M1-7c, M1-8, M1-13, M1-14, OPD-2/3/4/5, API M2-1/2 (`save_m1_linked`, `save_token`, `promote_temp_patient_id`) | APIs M1-1, M1-9/10/11, M2-1/2/3, UIL-1, M3-1, HIP-1/3/5, webhook `consentDetail` |
| `abha_care_contexts` | Persistent HIP care contexts & `LINK-TOKEN` audit tracking *(Runtime adds `AbhaAddress`, `UpdatedDate`, `ErrorSource`, `ErrorCode`, `ErrorMessage`, `ErrorAt`)* | **PK:** `Id` (AUTO_INCREMENT); `PatientId`, `ReferenceNumber`, `DisplayTitle`, `TransactionId`, `Status`, `LinkedDate`, `HiType`, `AbdmRequestId` | APIs M2-1, M2-2, UIL-3, webhook `on-generate-token` / `on-carecontext` (`save_care_context`, `update_care_context_status_by_request`) | APIs M2-3, M2-4, UIL-1/2, HIP-1/3/4, Inbox (`routes_inbox.py`) |
| `abha_tokens` | Persistent tokens (`LINK_TOKEN`, `M1_USER_TOKEN`, and `SYSTEM_STATE` `__DASHBOARD_STATE__`) | **PK:** `TokenKey`; `TokenType`, `TokenValue`, `ExpiresAt`, `ExpiresAtIso`, `DataJson`, `UpdatedDate` | APIs M1-2, M1-7c, M1-8, OPD-2/3/4, M2-1, M2-2, `/inbox/clear`, `/reset-demo` | APIs M1-9/10/11, OPD-4, M2-2, `_load_dashboard_state`, `/api/abdm/db-viewer` |
| `abha_profiles` | Persistent cached full ABHA profile JSON & cached PDF/QR Base64 | **PK:** `PatientId`; `ProfileDataJson`, `UpdatedDate` | APIs M1-2, M1-7c, M1-8, M1-9/10/11, OPD-2/4/5 (`save_m1_profile`) | APIs M1-3, M1-9/10/11, M2-1/2, M3-1, HIP-3 |
| `abha_searches` | Persistent M1 mobile search candidate payloads | **PK:** `SearchKey`; `SearchDataJson`, `UpdatedDate` | API M1-7 Stage A (`save_m1_search`) | APIs M1-7 Stages B/C, M1-8 |
| `abha_otp_sessions` | Multi-purpose durable session JSON store (`enrol:*`, `search:*`, `verif:*`, `USER_INIT_*`, `HIP_CONSENT:*`, `HIP_HI_REQ:*`, `HIU_KEY:*`) | **PK:** `SessionKey`; `TxnId`, `PatientId`, `ABHANumber`, `Mobile`, `DataJson`, `CreatedDate` | APIs M1-1, M1-7b/c, OPD-1/2/3, UIL-1/2, M3-4, HIP-1/2, `rekey_health_information_transfer`, `/inbox/clear` | APIs M1-2..6, M1-8, OPD-2..4, UIL-2/3, M3-5, HIP-1..5 |
| `abha_consent_requests` | Persistent HIU & `hip-<id>` HIP consent lifecycle, timeline, errors & atomic DB lock *(Runtime adds `CareContextsJson` & migrates `FlowLockedAt` to `DATETIME`)* | **PK:** `ConsentRequestId`; `PatientId`, `PatientAbhaAddress`, `HipId`, `Status`, `ConsentArtefactIds`, `AbdmRequestId`, `FlowStatus`, `FlowStep`, `TransactionId`, `CompletedStepsJson`, `Direction`, `FlowLockedBy`, `FlowLockedAt`, `SweepAttempts`, `ErrorSource/Code/Message` | APIs M3-1, M3-4, M3-5, HIP-1/2, AUTO-1/2/3, `webhook_reader.py`, `record_hiu_sweep_attempt`, `/inbox/clear`, `/reset-demo` | APIs M3-2, M3-3, M3-4, AUTO-1/2/3, HIP-1/3, `list_stale_hiu_consent_requests`, `/inbox` |
| `abha_health_information_transfers` | Persistent M3 HIU & HIP transfer tracking & `DataPushUrl` *(Runtime adds `ErrorSource`, `ErrorCode`, `ErrorMessage`, `ErrorAt`)* | **PK:** `TransactionId`; `RequestId`, `PatientId`, `ConsentArtefactId`, `DateFrom`, `DateTo`, `DataPushUrl`, `Status`, `RecordCount`, `ReceivedAt` | APIs M3-4, M3-5, HIP-2/3/4, WH-1 (`rekey_health_information_transfer`), `/inbox/clear` | APIs M3-5/6/7, HIP-2/3/4/5, AUTO-2/3, `/inbox` |
| `abha_health_records` | Persistent HIP source `clinicalData` (`REC-<ref>`) and HIU decrypted FHIR Bundles | **PK:** `RecordId`; `PatientId`, `TransactionId`, `ConsentArtefactId`, `HiType`, `RecordDate`, `SourceHipId`, `DisplayTitle`, `Status`, `DataJson` | APIs M2-2 (`ConsentArtefactId=''`), M3-5 (`HIU_PUSH:*`), HIP-3 (`TRANSFER:*`), `promote_temp_patient_id`, `rekey_health_information_transfer` | APIs M3-7, HIP-3 (`_load_patient_records_from_db`), HIP-4 |
| `abha_api_logs` *(created by `store.init_db()`, not in `.sql` file)* | Persistent audit log for `PRODOC_REQUEST`, `ABDM_OUTBOUND`, `ABDM_CALLBACK` + MySQL view `tbl_ABHA_Api_Logs` | **PK:** `Id` (AUTO_INCREMENT); `LogType`, `Endpoint`, `Method`, `RequestId`, `PatientId`, `AbhaAddress`, `RequestBody`, `ResponseBody`, `HttpStatus`, `ExecutionTimeMs`, `Timestamp` | `main.py` audit middleware, `abdm_client.py`, `webhook_reader.py`, `promote_temp_patient_id` | `/api/abdm/logs`, `/callbacks`, `routes_inbox.py`, `webhook_reader.py` |

### 12.3 Entity Relationship Diagram (Mermaid)

```mermaid
erDiagram
    abha_patient_mapping ||--o{ abha_care_contexts : "PatientId"
    abha_patient_mapping ||--o| abha_profiles : "PatientId"
    abha_patient_mapping ||--o{ abha_tokens : "PatientId / ABHAAddress"
    abha_patient_mapping ||--o{ abha_consent_requests : "PatientId"
    abha_patient_mapping ||--o{ abha_health_information_transfers : "PatientId"
    abha_patient_mapping ||--o{ abha_health_records : "PatientId"
    abha_patient_mapping ||--o{ abha_otp_sessions : "PatientId"
    abha_consent_requests ||--o{ abha_health_information_transfers : "TransactionId / ConsentArtefactId"
    abha_health_information_transfers ||--o{ abha_health_records : "TransactionId"

    abha_patient_mapping {
        varchar PatientId PK
        varchar ABHANumber
        varchar ABHAAddress
        text LinkToken
        varchar Status
    }
    abha_consent_requests {
        varchar ConsentRequestId PK
        varchar PatientId
        varchar Direction
        varchar Status
        varchar FlowStep
        varchar TransactionId
        varchar FlowLockedBy
        datetime FlowLockedAt
        int SweepAttempts
    }
    abha_health_information_transfers {
        varchar TransactionId PK
        varchar RequestId
        varchar PatientId
        varchar ConsentArtefactId
        varchar DataPushUrl
        varchar Status
        int RecordCount
    }
    abha_health_records {
        varchar RecordId PK
        varchar PatientId
        varchar TransactionId
        varchar ConsentArtefactId
        varchar HiType
        longtext DataJson
    }
```

---
## 13. Complete Error and Troubleshooting Guide

### 13.1 HTTP Status Codes Across Python, Postman, and ABDM Gateway

| HTTP Code | Standard Meaning & Source Component | Why It Occurs & Which APIs Produce It | Troubleshooting, Fix & Retry Safety |
|---|---|---|---|
| **400 Bad Request** | Invalid client input, missing prerequisites, or ABDM business rejection (**Postman / ProDoc / Python / ABDM**) | Missing `patientId`, invalid 12-digit Aadhaar, missing `consent=true`, empty `hiTypes` or `careContexts`, `fromDate > toDate`, placeholder IDs (`{{...}}`/`<...>`), manual `hip/on-notify` or `hip/on-request` without real IDs in DB, `FIDELIUS_KEY_MISSING`, or ABDM business codes (`ABDM-1006`, `ABDM-1017`, `ABDM-1038`, `ABDM-1092`, `ABDM-1113`, `ABDM-7727`). | Inspect response `detail` / `message`. Complete prerequisite step (M1 verification before M2; HI request arrival before HIP push) or fix malformed field. **Retry safe?** **No** until payload/state is corrected (`abdm_flows` never retries 4xx). |
| **401 Unauthorized** | Authentication failure (**Python Security Middleware / ABDM APIM / ABHA User Token**) | **Python:** Missing/wrong `X-API-Key` when `PRODOC_API_KEY` is set (`main.py:244`). **ABDM:** Expired `GLOBAL_ACCESS_TOKEN`, wrong `ABDM_CLIENT_ID`/`SECRET` (`900901`), missing credentials (`900902`), or expired/invalid citizen `X-token` (`ABDM-1006` / `ABDM-1094 X-token expired`). | For `PRODOC_API_KEY`, pass valid `X-API-Key` or `Authorization: Bearer`. For gateway 401, `abdm_client` auto-invalidates and retries **once**; if still failing, verify `.env` client credentials. For citizen `X-token`, Python auto-refreshes via `R-token`; if R-token expired, re-verify patient OTP. **Retry safe?** Only after fixing auth/token. |
| **402 Payment Required** | Standard HTTP `402 Payment Required` (not an authentication error). **Project/ABDM usage: Not established from the inspected source** | Neither Python source files, Postman collections, nor `abdm_specs` reference modules document any HTTP `402` response scenario. | Check reverse proxy/CDN or external non-ABDM endpoint if encountered. Do not treat as HTTP `401`. **Retry safe?** Not established. |
| **403 Forbidden** | Authorization / bridge permission denied (**ABDM Gateway**) | Calling M2/M3 gateway routes (`/bridge/url`, `/generate-token`, `/consent/init`, `/hip/on-notify`, `/sms/notify2`) from an unauthorized Client ID, unregistered facility service, or mismatched `X-HIP-ID` / `X-HIU-ID` / `X-CM-ID` (visible in `Milestone_2` & `Milestone_3` Postman examples). | Verify `ABDM_HIP_ID`, `ABDM_HIU_ID`, `ABDM_CM_ID` (`sbx`) in `.env` and confirm HRP registration in ABDM Sandbox Facility Manager. **Retry safe?** No until portal/facility config is fixed. |
| **404 Not Found** | Resource/record not found (**Python / MySQL / ABDM**) | Calling `/consent/status`, `/consent/artefact`, `/health-information/status`, `/hiu/data/push` (strict `transactionId` lookup), `/hip/flow/process`, or `/hiu/flow/*` with nonexistent ID; or ABDM M1 `ABDM-1114` (`User not found` / `No ABHA user registered with this Aadhaar number`). | Check exact `patientId`/`transactionId`/`consentRequestId` in MySQL or verify patient mobile/Aadhaar registration. **Retry safe?** No until record exists. |
| **409 Conflict** | Resource state conflict (**HTTP standard**) | While `routes_abdm.py` does not explicitly raise `HTTPException(409)`, concurrency/duplicate situations typically surface as ABDM `400` codes (`ABDM-1090`, `ABDM-1092`, `ABDM-1113`), `alreadyExists: true` on `/abha-address`, or `"alreadyRunning": true` (`IN_PROGRESS`) in `abdm_flows.py`. | Wait for running lock (`FlowLockedAt`) to clear or handle `SKIPPED_ALREADY_ACKNOWLEDGED`. **Retry safe?** Yes after lock release if idempotent. |
| **422 Unprocessable Entity** | Cryptographic / UIDAI / validation failure (**Python `receive_data_push` / ABHA Service**) | **Python:** `FIDELIUS_DECRYPT_FAILED` (GCM `InvalidTag` / wrong private key) or `NO_RECORDS_STORED` (0 records decrypted on final page of `/hiu/data/push`). **ABHA:** `ABDM-1204` (invalid Aadhaar OTP / biometric mismatch), `ABDM-1124` (mobile linked to 6 ABHAs), `ABDM-1207` (demo auth mismatch). | Verify OTP value, match `transactionId` to stored `HIU_KEY:<tid>` private key, and ensure HIP encrypted with matching HIU `dhPublicKey` & `nonce`. **Retry safe?** No with identical invalid payload. |
| **429 Too Many Requests** | Rate limiting (**ABDM / UIDAI / `webhook.site` / OTP Resend Guard**) | ABDM `ABDM-1022` (`Too many requests`) / `ABDM-2429`, `webhook.site` HTTP 429 during polling, or `abha_service._check_and_track_otp_resend()` cooldown/max-resend guard. | Wait (`webhook_reader.py` automatically backs off `40s` on webhook.site 429; OTP resend enforces cooldown). **Retry safe?** Yes **after backoff**. |
| **500 Internal Server Error** | Unhandled Python exception or Fidelius encryption error (**Python / ABDM**) | Uncaught exception caught by `audit_logging_middleware` (`main.py:147`), missing `HIP_ID` in `fhir_builder`, `FIDELIUS_ENCRYPT_ERROR`, or ABDM `900900 Unclassified Authentication Failure` (`errors.md`). | Check console stack trace and MySQL `abha_api_logs` (`ResponseBody`). Verify MySQL schema/columns and `ABDM_HIP_ID`. **Retry safe?** Only transient ABDM `500`s (`abdm_flows` retries 5xx up to `ABDM_FLOW_STEP_MAX_RETRIES`). |
| **502 Bad Gateway** | Upstream unreachable, proxy error, or missing ABDM cert/session (**Python `abdm_client.py` / `main.py` / `crypto_abdm.py`**) | `httpx.ProxyError` (HTTP `407 Proxy Authentication Required`), `httpx.ConnectError` (`All connection attempts failed`), `httpx.TimeoutException` (`proxy_error_handler` at `main.py:59`), ABDM `/sessions` non-200 (`get_access_token`), missing `txnId` in M1 response, or unreachable cert endpoints (`crypto_abdm.py:192`). | Check internet/Wi-Fi vs corporate proxy (`ABDM_PROXY_URL=http://USER:PASS@HOST:PORT`, `ABDM_PROXY_AUTO_DETECT=1`, `HTTPX_TRUST_ENV`), verify ngrok & ABDM credentials. **Retry safe?** Yes once network/proxy is healthy. |
| **503 Service Unavailable** | Upstream ABDM/UIDAI/SMS service down (**ABDM Gateway**) | ABDM sandbox service outage (`ABDM-1019`/`1024 Dependent service unavailable`, `ABDM-1028 HIP is unavailable`, `ABDM-1033 HIU is unavailable`, `ABDM-1034 Notification service unavailable`, `ABDM-1401`). | Wait briefly and retry (`abdm_flows` treats >=500 as transient and retries). **Retry safe?** Yes with backoff. |
| **504 Gateway Timeout** | Upstream gateway timeout (**ABDM / Proxy**) | Slow ABDM/UIDAI response or `ABDM-1048 Timeout` / `ABDM-1007 Connection failed due to timeout`. | Check `HTTP_TIMEOUT` (`35s`), `ABDM_SHORT_TIMEOUT` (`10s`), `CALLBACK_WAIT_SECONDS` (`2s`). **Retry safe?** Yes (`abdm_flows` retries timeouts; HIU sweep recovers stalled `GRANTED` rows). |

### 13.2 Key Error Code Comparisons & Documented ABDM Codes

| Code | Source / HTTP | Verified Meaning & Cause in Inspected Project | Difference vs. Peers / Fix |
|---|---|---|---|
| **HTTP `401`** | Standard HTTP / FastAPI / APIM | Client authentication failed or missing/expired token (`PRODOC_API_KEY` mismatch or gateway/X-token rejection). | Transport-level HTTP status; can wrap `900901`, `900902`, `ABDM-1006`, or `ABDM-1094`. |
| **HTTP `403`** | Standard HTTP / ABDM Gateway | Token is valid, **but** caller lacks permission for that facility/route/bridge (`X-HIP-ID`/`X-HIU-ID`/`X-CM-ID` unauthorized). | Authentication succeeded (unlike 401), authorization failed. |
| **`900901`** | ABDM WSO2 APIM (`HTTP 401`) | `Invalid Credentials` / `Invalid JWT token` (`abdm_specs/abdm-m1/references/errors.md`, `Milestone_1_.json`). | Gateway rejected `Authorization: Bearer` JWT or `clientId`/`clientSecret`. Clear/refresh `GLOBAL_ACCESS_TOKEN` or fix `.env` secrets. |
| **`900902`** | ABDM WSO2 APIM (`HTTP 401`) | `Missing Credentials` (`errors.md`). | `Authorization` header omitted or empty. Ensure `abdm_http_request` / `send_to_abdm` is used. |
| **`900900`** | ABDM WSO2 APIM (`HTTP 500`) | `Unclassified Authentication Failure` (`errors.md`). | Upstream auth failure inside APIM on `/enrollment/auth/byAbdm`; retry after verifying gateway session. |
| **`ABDM-900908`** | — | **Not established from the inspected source.** Not present in codebase, Postman collections, or `abdm_specs` error tables. | Verify exact code & message in live ABDM response log (`abha_api_logs`). |
| **`ABDM-9999`** | ABDM HIE-CM (`debug.md`) | Catch-all gateway exception (`Unknown exception`, `HIP is unable to generate a token / process at this time`, `User not found`, `Invalid reference number` seen earlier during missing `patient[]` on `/user-initiated-linking/on-confirm`). | Read accompanying `message`! Historically resolved on `/on-confirm` by restoring `patient.referenceNumber` from `USER_INIT_LINK:{linkRef}` (`routes_abdm.py:1975-2040`). |
| **`ABDM-1101`** | — | **Not established from the inspected source.** Not listed in `abdm_specs` `errors.md` / `debug.md`, Python files, or Postman collections (`ABDM-1102` through `ABDM-1113` *are* listed in `debug.md:819-830`). | Read the raw JSON `message` alongside `code` in `abha_api_logs`. |
| **`ABDM-8877`** | — | **Not established from the inspected source.** Not present in codebase, specs, or Postman collections. | Check `abha_api_logs.ResponseBody` for exact gateway message. |
| **`ABDM-1092`** | ABDM M2 (`debug.md:815`, `routes_abdm.py:995`) | `Duplicate Link token request` — ABDM already issued an active 180-day `linkToken` for `(HIP_ID, abhaAddress)`. | Pass saved `linkToken` in request body or sync `abha_tokens` / `abha_patient_mapping` DB rows (`routes_abdm.py:1001-1002`). |
| **`ABDM-1113`** | ABDM M2/M3 (`debug.md:830`, `abdm_flows.py:297`) | `Duplicate health information provider data flow response` — `/hip/on-request` ACK already sent for that request. | Webhook handler already sent the ACK on inbound webhook arrival; `abdm_flows` detects `ABDM-1113` via `_is_duplicate_ack_error()` and marks `SKIPPED_ALREADY_ACKNOWLEDGED`. |
| **`ABDM-1103`–`1108`**, **`1087`**, **`1090`**, **`1093`–`1095`** | ABDM M2 (`debug.md:812-825`) | Other verified duplicate-request codes (`Duplicate Discovery/Init/Confirm/On-discovery/On-init/On-confirm`, `Duplicate patient share`, `Duplicate HIP link`, `Duplicate Bridge`). | Generate a fresh UUID `REQUEST-ID` / new `transactionId` when initiating new flows; do not re-ACK completed callbacks manually. |
| **`ABDM-7727`** | ABDM Sandbox (`verify_flow_lifecycle.py:1019`) | `Invalid data transfer request with Mismatch of careContextReference(s) with consent.` | Caused if HIP pushes care contexts outside the granted `consentDetail.careContexts` or pushes HIU-received records back. Fixed by `_load_patient_records_from_db()` strict `careContexts` filter + `ConsentArtefactId = ''` guard (`routes_abdm.py:289,318`). |
| **`ABDM-1017`**, **`1065`**, **`1204`** | ABDM M1/M2 (`errors.md`, `debug.md`) | `ABDM-1017` (Expired/Invalid `txnId` or Patient not found), `ABDM-1065` (`Invalid X Auth token` / expired linkToken — auto-retried once in `register_care_context`), `ABDM-1204` (`UIDAI Error code` e.g. `400 Invalid Aadhaar OTP`). | Re-run Stage 1 OTP if `txnId` expired; Python auto-regenerates rejected `linkToken` once. |

---

## 14. Security and Data Handling

### 14.1 Controls Actually Implemented in the Codebase
1. **Strict Environment Loading & Fail-Fast Secrets (`config.py`):** Loads `.env` locally via `python-dotenv` and enforces `require()` on credentials (`ABDM_CLIENT_ID`, `ABDM_CLIENT_SECRET`, `MYSQL_PASSWORD`, etc.), refusing to start with empty defaults. `.gitignore` excludes `.env`, `*.db`, `*.zip`, and JSON token caches.
2. **RSA Asymmetric Field Encryption (`crypto_abdm.py`):** Aadhaar numbers, mobile numbers, search indexes, and OTPs are encrypted with ABDM's 4096-bit RSA public key (`OAEP-SHA1` default) before leaving the server. Fails closed (`HTTP 502`) if no public key can be obtained (no synthetic fallback key).
3. **End-to-End Fidelius Encryption (`crypto_fidelius.py` & `routes_abdm.py`):** Ephemeral Curve25519 ECDH + HKDF-SHA256 + AES-256-GCM encryption on every medical record push; HIP refuses plaintext transmission (`FIDELIUS_KEY_MISSING`, HTTP `400`); HIU rejects GCM tag mismatch (`HTTP 422`).
4. **Sensitive Data Stripping & XSS Escaping (`fhir_readable.py`, `routes_inbox.py`):** `sanitize_sensitive_data()` strips keys matching `private_key`, `priv_key`, `key_material`, `nonce`, `link_token`, `client_secret`, `password`, `authorization`, `access_token`, `jwt`, `signature` before returning records to callers. `/inbox` escapes all rendered record strings via `esc()`. `mask_abha_number()` masks ABHA numbers in M1 creation responses.
5. **Optional API Key Guard (`main.py:237-249`):** When `PRODOC_API_KEY` is non-empty, `security_auth_middleware` enforces constant-time (`secrets.compare_digest`) validation of `X-API-Key` or `Authorization: Bearer` on ProDoc endpoints while keeping ABDM inbound webhook prefixes and `/api/abdm/hiu/data/push` accessible to ABDM Gateway.
6. **Minimal `/health` Response & Production Route Isolation:** `GET /health` returns only `{"ok": true}`; `ENABLE_DEMO_ROUTES` defaults to `0` so debug/rehearsal endpoints (`/dashboard`, `/callbacks`, `/api/abdm/logs`) remain disabled unless explicitly enabled.

### 14.2 Persistence, Logging & Exclusion Boundaries
- **Persisted in MySQL:** Linked patient IDs/demographics/ABHA identifiers, care contexts, 180-day `LinkToken`, M1 `X-token` & `refreshToken`, OTP/user-init/HIP/HIU Fidelius key sessions (`abha_otp_sessions`), consent lifecycles, transfer states, decrypted FHIR JSON (`abha_health_records`), and request/response audit logs (`abha_api_logs`).
- **Must Never Be Logged or Committed:** `.env` secrets (`ABDM_CLIENT_SECRET`, `MYSQL_PASSWORD`, `PRODOC_API_KEY`), raw Fidelius private keys/nonces (`HIU_KEY:*`), unmasked Aadhaar numbers, or decrypted PHI in console output. Note: `audit_logging_middleware` and `abdm_client` **do** store request/response JSON payloads in `abha_api_logs` (skipping UI polling endpoints); in production, protect MySQL access and apply appropriate retention/encryption-at-rest policies on the database server.

### 14.3 Implemented Gaps / Recommended Security Hardening Improvements
1. **Enable `PRODOC_API_KEY` in Production:** Currently optional (blank by default in `.env.example`, logging `[SECURITY WARNING]` at startup).
2. **Protect `/api/abdm/db-viewer` & Admin Routes:** `config.py` defines `ADMIN_VIEWER_USERNAME` / `ADMIN_VIEWER_PASSWORD`, but `view_database_dashboard()` (`routes_abdm.py:5129`) does **not** enforce HTTP Basic Auth (only `PRODOC_API_KEY` applies if set). Adding explicit Basic Auth on `/api/abdm/db-viewer` is recommended.
3. **Restrict CORS / Trusted Proxies & Webhook Verification:** Ensure ngrok/reverse proxy terminates TLS cleanly and keep `ENABLE_DEMO_ROUTES=0` and `ENABLE_WEBHOOK_POLLING=0` in production.
4. **Rotate Any Historically Committed Credentials:** Any secrets previously zipped or committed in older Git history should be rotated in NHA Sandbox/Production portals and purged from Git history (`git filter-repo` performed manually by operators).

### 14.4 Sandbox vs. Production Configuration Differences
| Setting | ABDM Sandbox | ABDM Production *(Illustrative/Env-Configurable)* |
|---|---|---|
| `ABDM_BASE_URL` | `https://dev.abdm.gov.in` | Production HIE-CM Gateway URL provided by NHA |
| `ABHA_BASE_URL` | `https://abhasbx.abdm.gov.in` | Production ABHA Service URL provided by NHA |
| `ABDM_CM_ID` | `sbx` | `abdm` (or NHA-assigned production CM ID) |
| `PUBLIC_BASE_URL` / Bridge | Ephemeral `ngrok-free.dev` HTTPS tunnel | Dedicated static HTTPS domain with valid CA TLS cert |
| `ABDM_HIU_ID` vs `ABDM_HIP_ID` | Often equal (`HIU == HIP`) for loopback testing | Distinct registered HIU and HIP facility IDs |
| Feature Toggles | `ENABLE_DEMO_ROUTES` sometimes `1` during QA | `ENABLE_INBOX_ROUTES=1`, `ENABLE_DEMO_ROUTES=0`, `ENABLE_WEBHOOK_POLLING=0`, `PRODOC_API_KEY=<strong-key>` |

---

## 15. Complete End-to-End Execution Scenarios

### Scenario 1: New Patient Creates an ABHA and Links It to ProDoc
1. **Call:** `POST /api/abdm/patients/register` (`API M1-1`) with `aadhaarNumber`, `consent: true`, optional `patientId` -> `abha_service.enrol_request_otp()` resolves/mints `patientId` (`TMP-*` if omitted), RSA-encrypts Aadhaar (`crypto_abdm.encrypt_abdm`), acquires `GLOBAL_ACCESS_TOKEN`, calls ABHA `/enrollment/request/otp`, saves `enrol:*` in `abha_otp_sessions`.
2. **Call:** `POST /api/abdm/patients/verify-otp` (`API M1-2`) with `otp` & `patientId` -> `enrol_verify_otp()` auto-resolves `txnId`, RSA-encrypts OTP, calls `/enrol/byAadhaar`, persists `M1_USER_TOKEN` in `abha_tokens`, full profile in `abha_profiles`, and verified patient row in `abha_patient_mapping`.
3. **Optional Comm Mobile / Address:** Call `/patients/mobile/send-otp` -> `/verify-otp` (`APIs M1-3/4`) if communication mobile differs; call `/patients/abha-suggestions` -> `/patients/abha-address` (`APIs M1-5/6`) to set preferred ABHA address.

### Scenario 2: Existing Patient Searches, Verifies ABHA, and Links to ProDoc
1. **Stage A:** `POST /api/abdm/abha/search` (`action="SEARCH"`, `searchValue=<mobile>`) -> `_search_stage_a()` RSA-encrypts mobile, calls ABHA `/profile/account/abha/search`, saves `abha_searches` (`searchTxnId`), returns candidate `matches[]`.
2. **Stage B:** `POST /api/abdm/abha/search` (`action="REQUEST_OTP"`, `patientId`, `selectedIndex=0`) -> `_search_stage_b()` RSA-encrypts index, calls `/login/request/otp`, saves `search:<otpTxnId>` in `abha_otp_sessions`.
3. **Stage C:** `POST /api/abdm/abha/search` (`action="VERIFY_OTP"`, `patientId`, `otp`) -> `_search_stage_c()` auto-resolves `otpTxnId`, calls `/login/verify`, fetches profile via `X-token`, saves `verif:<id>` & `M1_USER_TOKEN`, returns `verificationId`.
4. **Finalize Link:** `POST /api/abdm/patients/link-existing` (`API M1-8`) with `patientId` (and `tempPatientId` if previously `TMP-*`) -> validates verification session, calls `promote_temp_patient_id()` if needed, persists `LINKED` mapping in `abha_patient_mapping`.

### Scenario 3: ProDoc Registers a Care Context Automatically
1. **Call:** `POST /api/abdm/hip/care-context/register` (`API M2-2`) with `patientId` and `careContexts[{referenceNumber, display, hiType, clinicalData}]`.
2. **Auto-Link-Token:** `register_care_context()` resolves `abhaAddress`, `name`, `gender`, `yearOfBirth` from MySQL, checks `abha_tokens`/`abha_patient_mapping` for valid 180-day `X-LINK-TOKEN`, and if missing/expired automatically calls `/v3/token/generate-token` + waits for `/api/v3/hip/token/on-generate-token` callback (`webhook_reader.process_callback` -> `save_token`).
3. **Link & Persist:** Calls `/v3/link/carecontext` with `X-LINK-TOKEN` (retrying once on invalid token), waits for `/api/v3/hip/link/on-carecontext`, updates `abha_care_contexts` (`SUCCESS`), and saves clinical JSON into `abha_health_records` (`ConsentArtefactId = ''`).

### Scenario 4: Patient Links Care Contexts via User-Initiated Linking
1. **Discover:** Citizen searches facility in ABHA app -> ABDM calls `POST /api/v3/hip/patient/care-context/discover` (`API UIL-1`) -> Python matches patient in `abha_patient_mapping`, loads non-failed rows from `abha_care_contexts`, caches `USER_INIT_TXN:<txnId>` in `abha_otp_sessions`, and calls ABDM `/on-discover`.
2. **Init:** Citizen selects care contexts -> ABDM calls `POST /api/v3/hip/link/care-context/init` (`API UIL-2`) -> Python restores titles, saves `USER_INIT_LINK:<linkRef>`, calls ABDM `/on-init` with `linkRefNumber`.
3. **Confirm:** Citizen submits OTP -> ABDM calls `POST /api/v3/hip/link/care-context/confirm` (`API UIL-3`) -> Python restores patient & careContexts from `USER_INIT_LINK:<linkRef>`, marks `abha_care_contexts.Status = 'SUCCESS'`, and calls ABDM `/on-confirm`.

### Scenario 5: HIU Requests Patient Health Records Through Consent
1. **Init:** ProDoc calls `POST /api/abdm/hiu/consent/init` (`API M3-1`) -> normalizes dates, creates `Direction='HIU'` row in `abha_consent_requests` (`Requested to Patient`), sends `POST /consent/v3/request/init`.
2. **Approval Callback -> Auto-Chain `A1`:** Citizen approves on ABHA app -> ABDM pushes `POST /api/v3/hiu/consent/request/notify` -> `webhook_reader.py` updates `Status='GRANTED'`, `ConsentArtefactIds`, `FlowStep='HIU_CONSENT_GRANTED'`, and spawns `run_hiu_auto_flow()` in background.
3. **A1 Execution:** Acquires MySQL lock (`claim_consent_flow_lock`), executes `post_consent_request_status()` -> `post_consent_artefact()` -> `request_health_information()` (creates HIU Curve25519 keypair `HIU_KEY:<tid>` + provisional transfer row + POSTs `/health-information/request`), waits for `/api/v3/hiu/health-information/on-request` to rekey `TransactionId`, and releases lock.

### Scenario 6: HIP Receives Consent and Sends Encrypted FHIR Records
1. **Inbound Webhooks:** ABDM pushes `POST /api/v3/consent/request/hip/notify` (`API HIP-1` -> creates `Direction='HIP'` row `hip-<consentId>`, sends `/hip/on-notify` ACK) and `POST /api/v3/hip/health-information/request` (`API HIP-2` -> saves HIU `pub` + `nonce` in `HIU_KEY:<tid>`, saves `dataPushUrl` in `abha_health_information_transfers`, attaches `TransactionId` to `hip-<consentId>`, sends `/hip/on-request` ACK).
2. **User Clicks `Process` (`A2`):** `POST /api/abdm/hip/flow/process` (`API AUTO-2`) -> acquires MySQL lock on `hip-<consentId>`, confirms `DataPushUrl` exists, skips already-ACKed steps 1 & 2, calls `hip_transfer_health_data()` (`_load_patient_records_from_db()` filters strictly to consented `careContexts` -> `build_abdm_fhir_bundle()` -> `crypto_fidelius.encrypt_health_data()` -> POST to `dataPushUrl`), then sends `POST /v3/health-information/notify` (`Transfer notified`).

### Scenario 7: HIU Receives, Decrypts, and Displays the Records
1. **Data Push Arrival:** HIP POSTs encrypted payload to `POST /api/abdm/hiu/data/push` (`API M3-5`).
2. **Decrypt & Store:** `receive_data_push()` strictly validates `transactionId`, resolves HIU Curve25519 private key (`HIU_KEY:<tid>`), decrypts every bundle (`crypto_fidelius.decrypt_health_data`), inserts decrypted JSON into `abha_health_records` (`HIU_PUSH:<tid>`), marks transfer `COMPLETED`, and advances the `HIU` consent row to `COMPLETED` (`Health information received`).
3. **Doctor View (`A3`):** User clicks **VIEW** in `/inbox` -> `POST /api/abdm/hiu/flow/view` (`API AUTO-3`) runs `post_health_information_status()` + `post_received_health_records()`, formatting clinical sections via `fhir_readable.py` with sensitive keys stripped and XSS-safe modal rendering.

---

## 16. API Comparison and Flow Summary

### 16.1 Master Endpoint Summary Table

| API / Route | Method | Role | Direction | External ABDM Endpoint Hit | Auto Processing | DB Tables Involved |
|---|---|---|---|---|---|---|
| `/health` | `GET` | System | Inbound (Local) | None | None | None |
| `/api/abdm/session/token` | `GET` | Auth | Outbound | `POST /api/hiecm/gateway/v3/sessions` | Token check/refresh, proxy auto-detect | `abha_api_logs` |
| `/register-bridge` | `POST` | Auth/Setup | Outbound | `PATCH /api/hiecm/gateway/v3/bridge/url` | Ngrok auto-detect, `.env` + `DATA_PUSH_URL` sync | `abha_api_logs` |
| `/api/abdm/webhook/open` | `POST` | Setup | Outbound | `PATCH /api/hiecm/gateway/v3/bridge/url` | Same as `/register-bridge` + listener bind | `abha_api_logs` |
| `/api/abdm/crypto/debug` | `GET` | Debug | Outbound | `GET /profile/public/certificate`, `GET /gateway/v3/certs` | Session token + proxy auto-detect | `abha_api_logs` |
| `/api/abdm/patients/register` | `POST` | M1 | Outbound | `POST /abha/api/v3/enrollment/request/otp` | Temp `TMP-*` ID, RSA encrypt, token auto-mgmt | `abha_patient_mapping`, `abha_otp_sessions`, `abha_api_logs` |
| `/api/abdm/patients/verify-otp` | `POST` | M1 | Outbound | `POST /abha/api/v3/enrollment/enrol/byAadhaar` | `txnId` resolve, RSA encrypt, token/profile save | `abha_otp_sessions`, `abha_tokens`, `abha_profiles`, `abha_patient_mapping` |
| `/api/abdm/patients/mobile/send-otp` | `POST` | M1 | Outbound | `POST /abha/api/v3/enrollment/request/otp` | Mobile compare skip, `txnId` resolve, RSA encrypt | `abha_otp_sessions`, `abha_profiles` |
| `/api/abdm/patients/mobile/verify-otp` | `POST` | M1 | Outbound | `POST /abha/api/v3/enrollment/auth/byAbdm` | `txnId` resolve, RSA encrypt, mobile update | `abha_otp_sessions`, `abha_patient_mapping` |
| `/api/abdm/patients/abha-suggestions` | `GET`/`POST` | M1 | Outbound | `GET /abha/api/v3/enrollment/enrol/suggestion` | `txnId` resolve + `TRANSACTION_ID` header | `abha_otp_sessions` |
| `/api/abdm/patients/abha-address` | `POST` | M1 | Outbound | `POST /abha/api/v3/enrollment/enrol/abha-address` | Policy check, `txnId` resolve, mapping update | `abha_otp_sessions`, `abha_patient_mapping` |
| `/api/abdm/abha/search` | `POST` | M1 | Outbound | `POST /abha/search`, `/login/request/otp`, `/login/verify`, `GET /profile` | 3-stage state, RSA encrypt, `txnId` resolve | `abha_searches`, `abha_otp_sessions`, `abha_tokens`, `abha_profiles`, `abha_patient_mapping` |
| `/api/abdm/patients/link-existing` | `POST` | M1 | Local | None | `verificationId` auto-resolve, `TMP-*` promotion | All 9 patient tables + `abha_patient_mapping` |
| `/api/abdm/patients/profile`, `/card`, `/qr` | `POST`/`GET` | M1 | Outbound | `GET /profile/account`, `/abha-card`, `/qrCode` (+ PHR URLs) | X-token lookup, R-token auto-refresh, DB cache | `abha_tokens`, `abha_profiles`, `abha_patient_mapping` |
| `/api/abdm/register-patient/*` | `POST`/`GET` | M1 (OPD) | Outbound | `POST /login/request/otp`, `/login/verify`, `/verify/user`, `GET /account` | Mode/scope auto-detect, `txnId` + token auto-resolve | `abha_otp_sessions`, `abha_tokens`, `abha_profiles`, `abha_patient_mapping` |
| `/api/abdm/scan-share/generate-qr` & `/process-token` | `POST` | M1 (S&S) | Local | None | Facility config defaults; token->patient lookup | `abha_patient_mapping` |
| `/api/v3/hip/patient/share` (`/v1.0/...`) | `POST` | M1 (S&S) | Inbound -> Outbound | `POST /api/hiecm/patient-share/v3/on-share` | Patient dedup/creation, queue token, `/on-share` ACK | `abha_patient_mapping`, `abha_api_logs` |
| `/link-token` | `POST` | M2 (HIP) | Outbound | `POST /api/hiecm/v3/token/generate-token` | Demographics from DB, callback wait, JWT save | `abha_patient_mapping`, `abha_profiles`, `abha_tokens`, `abha_care_contexts` |
| `/api/abdm/hip/care-context/register` | `POST` | M2 (HIP) | Outbound | `POST /api/hiecm/hip/v3/link/carecontext` (+ auto `/generate-token`) | Auto-linkToken gen/retry, clinical JSON storage | `abha_patient_mapping`, `abha_tokens`, `abha_care_contexts`, `abha_health_records` |
| `/api/abdm/hip/care-context/status` & `/patients/care-contexts` | `POST`/`GET` | M2 (HIP) | Local | None | Auto-resolves latest txn/contexts by `patientId` | `abha_care_contexts`, `abha_patient_mapping` |
| `/api/abdm/hip/sms/notify` | `POST` | M2 (HIP) | Outbound | `POST /api/hiecm/hip/v3/link/patient/links/sms/notify2` | Phone & HIP defaults from DB/config | `abha_patient_mapping`, `abha_profiles` |
| `/api/v3/hip/patient/care-context/discover`, `/link/care-context/init`, `/confirm` | `POST` | M2 (HIP) | Inbound -> Outbound | `POST /user-initiated-linking/v3/.../on-discover`, `/on-init`, `/on-confirm` | Patient & context lookup, `USER_INIT_*` correlation | `abha_patient_mapping`, `abha_care_contexts`, `abha_otp_sessions` |
| `/api/abdm/hiu/consent/init` | `POST` | M3 (HIU) | Outbound | `POST /api/hiecm/consent/v3/request/init` | ABHA resolve, date normalization, `HIU` row create | `abha_patient_mapping`, `abha_consent_requests` |
| `/api/abdm/hiu/consent/status` & `/artefact` | `POST` | M3 (HIU) | Local | None | Auto-resolve latest/`GRANTED` row by `patientId` | `abha_consent_requests` |
| `/api/abdm/hiu/health-information/request` | `POST` | M3 (HIU) | Outbound | `POST /api/hiecm/data-flow/v3/health-information/request` | Artefact/dates/ngrok pushURL resolve, Curve25519 keys, rekey wait | `abha_consent_requests`, `abha_otp_sessions`, `abha_health_information_transfers` |
| `/api/abdm/hiu/data/push` | `POST` | M3 (HIU) | Inbound | None | Strict `txnId` check, Fidelius decrypt, HIU `COMPLETED` | `abha_health_information_transfers`, `abha_otp_sessions`, `abha_health_records`, `abha_consent_requests` |
| `/api/abdm/hiu/health-information/status` & `/patients/records` | `POST` | M3 (HIU) | Local | None | Auto-resolve txn, scrub secrets, `fhir_readable` format | `abha_health_information_transfers`, `abha_health_records` |
| `/api/v3/consent/request/hip/notify` & `/api/abdm/hip/consent/on-notify` | `POST` | HIP | Inbound / Outbound | `POST /api/hiecm/consent/v3/request/hip/on-notify` | Upsert `hip-<id>`, cache `HIP_CONSENT`, real-ID strictness | `abha_consent_requests`, `abha_otp_sessions`, `abha_patient_mapping` |
| `/api/v3/hip/health-information/request` & `/api/abdm/hip/health-information/on-request` | `POST` | HIP | Inbound / Outbound | `POST /api/hiecm/data-flow/v3/health-information/hip/on-request` | Save HIU `pub`/nonce & `dataPushUrl`, attach `txnId`, ACK | `abha_health_information_transfers`, `abha_otp_sessions`, `abha_consent_requests` |
| `/api/abdm/hip/data/push-send` (`/data-transfer/send`) | `POST` | HIP | Outbound / In-process | `POST {{dataPushUrl}}` | Consented FHIR build + Fidelius encrypt + push | `abha_health_records`, `abha_health_information_transfers`, `abha_otp_sessions` |
| `/api/abdm/hip/health-information/notify` | `POST` | HIP | Outbound | `POST /api/hiecm/data-flow/v3/health-information/notify` | Dynamic `statusResponses`, transfer `COMPLETED` | `abha_health_information_transfers`, `abha_health_records` |
| `/api/abdm/hiu/flow/auto`, `/hip/flow/process` (`/transfer/execute`), `/hiu/flow/view` | `POST` | Orchestrator | Mixed | Internal step orchestrators | Atomic DB lock, retries, fallback, rekey wait | `abha_consent_requests`, `abha_health_information_transfers`, `abha_health_records` |
| `/api/v3/hiu/health-information/on-request` & `/api/v3/*` webhooks | `POST` | Webhook | Inbound | None (also triggers A1 in background) | UID dedup, `requestId` wake, `rekey`, A1 spawn | `abha_*` lifecycle & log tables |
| `/api/abdm/notifications/inbox`, `/inbox`, `/inbox/clear`, `/hip-transfer`, `/hip/requests`, `/db-viewer` | `GET`/`POST` | UI / Feed | Local | None | Feed aggregation, error tagging, `minLogId` cutoff | `abha_consent_requests`, `abha_health_information_transfers`, `abha_care_contexts`, `abha_api_logs`, `abha_tokens` |

### 16.2 Manual Calling vs. Automatic Execution Summary
- **Explicitly Triggered by ProDoc / Postman:** Setup (`/register-bridge`), M1 user actions (`register` -> `verify-otp`, `search` -> `link-existing`, OPD routes, `process-token`), M2 (`care-context/register`, `sms/notify`), M3 initiation (`hiu/consent/init`), HIP execution (`Process` button -> `/hip/flow/process`), and Doctor viewing (`VIEW` button -> `/hiu/flow/view`).
- **Automatically Executed Inside Python / by ABDM Webhooks:** `GLOBAL_ACCESS_TOKEN` acquisition & 401 retry, M1 `X-token` R-token refresh, RSA certificate loading, `X-LINK-TOKEN` generation & retry on invalid token, User-Initiated Linking replies (`/on-discover`, `/on-init`, `/on-confirm`), Scan & Share `/on-share`, HIU **A1 chain** (`consent/status` -> `consent/artefact` -> `health-information/request`) upon `GRANTED` webhook + periodic sweep recovery, HIP webhook acknowledgements (`/hip/on-notify` & `/hip/on-request`), `rekey_health_information_transfer` on HIU on-request callback, and Fidelius decryption + readable formatting on `/hiu/data/push` & `/patients/records`.

---

## 17. Outdated Documentation Discrepancies & Final Validation

### 17.1 Verified Conflicts Between Older Docs and Current Codebase
1. **Legacy Table Names (`PRODOC_ABDM_ENTERPRISE_INTEGRATION_SPECIFICATION.md`):** Documents `tbl_ABHA_Patient_Mapping`, `tbl_ABHA_Care_Contexts`, `tbl_ABHA_Audit_Log`, etc. The live MySQL schema uses **`abha_*`** (`abha_patient_mapping`, `abha_care_contexts`, `abha_api_logs`, etc.). Only a compatibility view `tbl_ABHA_Api_Logs` exists in `store.py:378`.
2. **`routes_inbox.py` Split & `ENABLE_DEMO_ROUTES` (`README.md`, `PRODOC_INBOX_SHARE_GUIDE.md`, `PRODOC_ABDM_COMPANY_ARCHITECTURE_AND_API_GUIDE.md`):** Older docs place `/inbox` inside `routes_demo.py` requiring `ENABLE_DEMO_ROUTES=1` and describe a 4-tab UI. Actually `/inbox`, `/api/abdm/notifications/inbox`, `/api/abdm/inbox/clear`, and `/hip-transfer` live in **`routes_inbox.py`** under **`ENABLE_INBOX_ROUTES=1`**, `ENABLE_DEMO_ROUTES` defaults to **`0`**, and `/inbox` now has **5 tabs** (dedicated `HIP Data Transfers` tab + `hipTransferRequests`).
3. **Non-Existent `settings.py` (`PRODOC_ABDM_COMPANY_ARCHITECTURE_AND_API_GUIDE.md`):** Lists `settings.py` as a core module; all settings reside in `config.py`.
4. **Admin Basic Auth on `/api/abdm/db-viewer` (`PRODOC_ABDM_COMPANY_ARCHITECTURE_AND_API_GUIDE.md`):** Claims HTTP Basic Auth (`401`) protects `/api/abdm/db-viewer`, `/dashboard`, `/api/abdm/crypto/debug`, and `/register-patient/status` via `ADMIN_VIEWER_*`; in current `main.py` and `routes_abdm.py`, `ADMIN_VIEWER_*` is **not enforced** (only optional `PRODOC_API_KEY` via `X-API-Key` / `Bearer` applies).
5. **Auth Header & Config Flag (`PRODOC_ABDM_ENTERPRISE_INTEGRATION_SPECIFICATION.md`):** Cites `REQUIRE_API_KEY` and `X-PRODOC-API-KEY` plus `poll_loop()`, `pydantic-settings`, and `PKCS1Padding`; actual code checks `config.PRODOC_API_KEY` with `X-API-Key` / `Authorization: Bearer`, runs zero-polling lifespan tasks (`_auto_patch_ngrok_bridge`, `resume_stale_hiu_flows`, `run_periodic_hiu_sweep`), uses `python-dotenv`, and defaults to `OAEP-SHA1`.
6. **Strict `transactionId` & Real ID Enforcement (`PRODOC_ABDM_COMPLETE_API_DOCUMENTATION.md`):** Older docs describe patientId fallback on `/hiu/data/push` and unqualified auto-generation on `/hip/on-notify` / `/hip/on-request`. Current `routes_abdm.py` strictly forbids patientId fallback on `/hiu/data/push` and rejects missing real IDs with HTTP `400` on manual `/hip/on-notify` & `/hip/on-request`.
7. **Newly Added Orchestrator & HIP Console Routes:** `/api/abdm/hiu/flow/auto`, `/api/abdm/hip/flow/process`, `/api/abdm/hiu/flow/view`, `/api/abdm/hip/transfer/execute`, `/api/abdm/hip/requests`, `/hip-transfer`, and `/api/abdm/patients/mobile/*` + `/abha-suggestions` + `/abha-address` were missing from older guides.

### 17.2 Final Documentation Coverage & Validation Table

| Source Inspected | APIs / Artifacts Covered | Automation Covered | Database Coverage | Missing / Uncertain ("Not established from the inspected source") |
|---|---|---|---|---|
| `main.py`, `config.py`, `.env.example`, `run.ps1`, `requirements.txt` | Startup, security & audit middleware, 55+ config variables | Lifespan ngrok patch, startup & periodic HIU sweeps | Startup fail-fast MySQL check | None (`ADMIN_VIEWER_*` unused gap explicitly noted) |
| `abdm_client.py`, `crypto_abdm.py`, `crypto_fidelius.py` | Session auth, bridge patch, proxy probe, RSA OAEP, Fidelius Curve25519 | `GLOBAL_ACCESS_TOKEN` reuse & 401 retry, proxy auto-detect | `abha_api_logs` outbound audit | Live production NHA URLs (sandbox URLs inspected; prod configured via `.env`) |
| `routes_abdm.py`, `abha_service.py`, `abdm_constants.py` | Every M1, OPD, Scan&Share, M2, UIL, M3, HIP, Webhook, Flow & DB Viewer route | Patient/txnId/linkToken/date/X-token auto-mapping, 401/token retries | All 10 tables verified across reads/writes | Postman-only NHA endpoints not exposed in Python explicitly listed |
| `abdm_flows.py`, `webhook_reader.py` | `A1`, `A2`, `A3` flows, sweep, `on_message_received`, webhook listeners | Atomic DB lock, `SKIPPED_FALLBACK`, deadlock retry, rekeying, UID dedup | `abha_consent_requests` locking/sweep, `abha_health_information_transfers` rekey | Live runtime sandbox timing outside local mock tests |
| `routes_inbox.py`, `routes_demo.py`, `view_db.py` | `/inbox`, `/hip-transfer`, `/notifications/inbox`, `/inbox/clear`, 10 demo endpoints | 5-tab grouping, error taxonomy, cutoff filtering | `abha_tokens.__DASHBOARD_STATE__`, all inbox/audit tables | None |
| `store.py`, `abdm_mysql_schema.sql` | All 9 schema tables + `abha_api_logs` + view `tbl_ABHA_Api_Logs` | `_ensure_table_columns` runtime DDL, `promote_temp_patient_id` | Full ER diagram, RAM vs MySQL matrix | `tbl_ABHA_Api_Logs` view usage outside `store.py:378` (created only) |
| `fhir_builder.py`, `fhir_readable.py`, 8 `StructureDefinition-*.json` | All 8 HI Types, Bundle builder, doctor-readable parser & sanitizer | Auto-participant/section generation, IST date format, key scrubbing | `abha_health_records` storage & retrieval | Non-text/non-JSON binary attachment rendering inside `DocumentReference` |
| 4 Postman Collections & `abdm_specs` Error Docs | 143 M1 + 19 M2 + 13 M3 + 44 ProDoc items; `errors.md` & `debug.md` | Matched ProDoc vs upstream NHA endpoints | Correlated collection examples to Python handlers | `HTTP 402`, `ABDM-900908`, `ABDM-1101`, `ABDM-8877` — **not established from the inspected source** |


---

## 18. Postman Quick-Reference Playbook (All APIs: URL, Body & Response)

> Quick copy-paste checklist for testing every endpoint in Postman in chronological order. Add header `X-API-Key: {{PRODOC_API_KEY}}` only if `PRODOC_API_KEY` is configured in `.env`. All examples use safe placeholders (`{{PATIENT_ID}}`, `{{ABHA_ADDRESS}}`, etc.).

### Phase 0: System, Bridge & Auth Setup

#### API 1 - System Health Check
**URL:** `GET http://localhost:8000/health`
**Body:** None (`GET` request)
**Response:**
```json
{
  "ok": true
}
```

#### API 2 - Inspect / Refresh Global ABDM Session Token
**URL:** `GET http://localhost:8000/api/abdm/session/token`
**Body:** None (`GET` request)
**Response:**
```json
{
  "success": true,
  "status": "ACTIVE",
  "session": {
    "has_token": true,
    "is_valid": true,
    "expires_in_seconds": 1198,
    "token_preview": "{{ACCESS_TOKEN_PREVIEW}}..."
  },
  "message": "Global session accessToken is active and auto-refreshes on expiry"
}
```

#### API 3 - Register Active Bridge / Ngrok Webhook URL
**URL:** `POST http://localhost:8000/register-bridge`
**Body:**
```json
{}
```
**Response:**
```json
{
  "request_id": "{{REQ_UUID}}",
  "http_status": 202,
  "immediate_response": "",
  "bridge_url": "https://your-tunnel.ngrok-free.dev"
}
```

#### API 4 - Open Webhook Channel
**URL:** `POST http://localhost:8000/api/abdm/webhook/open`
**Body:** None
**Response:**
```json
{
  "status": "OPEN",
  "webhook_url": "https://your-tunnel.ngrok-free.dev",
  "mode": "EVENT_DRIVEN_PUSH_CALLBACK",
  "callback_attached": "on_message_received",
  "abdm_registration": {
    "request_id": "{{REQ_UUID}}",
    "http_status": 202,
    "immediate_response": "",
    "bridge_url": "https://your-tunnel.ngrok-free.dev"
  }
}
```

#### API 5 - Debug Public Certificate Endpoints
**URL:** `GET http://localhost:8000/api/abdm/crypto/debug`
**Body:** None (`GET` request)
**Response:**
```json
{
  "current_key_source": "ABHA_CERT_URL ({{ABHA_BASE_URL}}/abha/api/v3/profile/public/certificate)",
  "endpoints": {
    "abha_cert_url": {
      "url": "{{ABHA_BASE_URL}}/abha/api/v3/profile/public/certificate",
      "status": 200,
      "body_preview": "..."
    },
    "gateway_certs_url": {
      "url": "{{ABDM_BASE_URL}}/api/hiecm/gateway/v3/certs",
      "status": 200,
      "body_preview": "..."
    }
  }
}
```

---

### Phase 1: Milestone 1 (M1) — Enrolment, Search, Link, Profile, Card, QR & Scan & Share

#### API 6 - Start ABHA Enrolment (Send Aadhaar OTP)
**URL:** `POST http://localhost:8000/api/abdm/patients/register`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "name": "Patient Name",
  "dob": "1998-05-15",
  "gender": "M",
  "mobile": "9999999999",
  "aadhaarNumber": "{{AADHAAR_12_DIGITS}}",
  "consent": true
}
```
**Response:**
```json
{
  "success": true,
  "status": "OTP_PENDING",
  "patientId": 11,
  "isTempPatientId": false,
  "transactionId": "{{ENROL_TXN_UUID}}",
  "message": "ABHA OTP generated successfully"
}
```

#### API 7 - Verify ABHA Enrolment OTP & Create ABHA
**URL:** `POST http://localhost:8000/api/abdm/patients/verify-otp`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "otp": "{{OTP_6_DIGITS}}",
  "mobile": "9999999999"
}
```
**Response:**
```json
{
  "success": true,
  "status": "ABHA_CREATED",
  "patientId": 11,
  "isTempPatientId": false,
  "ABHANumber": "{{MASKED_ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "name": "Patient Name",
  "gender": "M",
  "dob": "1998-05-15",
  "message": "ABHA created and linked successfully"
}
```

#### API 8 - Communication Mobile OTP Send (`CRT_ABHA_108/109`)
**URL:** `POST http://localhost:8000/api/abdm/patients/mobile/send-otp`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "mobile": "9876500000"
}
```
**Response:**
```json
{
  "success": true,
  "verificationRequired": true,
  "sameAsAadhaarMobile": false,
  "transactionId": "{{ENROL_TXN_UUID}}",
  "txnId": "{{ENROL_TXN_UUID}}",
  "mobile": "9876500000",
  "message": "OTP sent to ******0000"
}
```

#### API 9 - Communication Mobile OTP Verify (`CRT_ABHA_109`)
**URL:** `POST http://localhost:8000/api/abdm/patients/mobile/verify-otp`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "mobile": "9876500000",
  "otp": "{{OTP_6_DIGITS}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "MOBILE_VERIFIED",
  "transactionId": "{{ENROL_TXN_UUID}}",
  "message": "Communication mobile number verified successfully."
}
```

#### API 10 - Get Suggested ABHA Addresses (`CRT_ABHA_112`)
**URL:** `POST http://localhost:8000/api/abdm/patients/abha-suggestions`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "transactionId": "{{ENROL_TXN_UUID}}",
  "abhaAddressList": [
    "patient.name1998",
    "patientname98"
  ],
  "message": "Suggested ABHA addresses retrieved successfully."
}
```

#### API 11 - Create Custom / Preferred ABHA Address (`CRT_ABHA_112`)
**URL:** `POST http://localhost:8000/api/abdm/patients/abha-address`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "abhaAddress": "{{ABHA_ADDRESS}}",
  "preferred": 1
}
```
**Response:**
```json
{
  "success": true,
  "transactionId": "{{ENROL_TXN_UUID}}",
  "healthIdNumber": "{{ABHA_NUMBER}}",
  "preferredAbhaAddress": "{{ABHA_ADDRESS}}",
  "message": "ABHA address updated successfully."
}
```

#### API 12 - Search Existing ABHA (Stage A: `SEARCH`)
**URL:** `POST http://localhost:8000/api/abdm/abha/search`
**Body:**
```json
{
  "action": "SEARCH",
  "patientId": "{{PATIENT_ID}}",
  "searchType": "MOBILE",
  "searchValue": "9999999999"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "isTempPatientId": false,
  "searchTxnId": "{{SEARCH_TXN_UUID}}",
  "matches": [
    {
      "index": 0,
      "ABHANumber": "{{ABHA_NUMBER}}",
      "abhaAddress": "{{ABHA_ADDRESS}}",
      "name": "Patient Name",
      "gender": "M",
      "dob": "1998-05-15",
      "verificationRequired": true
    }
  ],
  "message": "ABHA search completed"
}
```

#### API 13 - Search Existing ABHA (Stage B: `REQUEST_OTP`)
**URL:** `POST http://localhost:8000/api/abdm/abha/search`
**Body:**
```json
{
  "action": "REQUEST_OTP",
  "patientId": "{{PATIENT_ID}}",
  "selectedIndex": 0,
  "verificationMode": "mobile"
}
```
**Response:**
```json
{
  "success": true,
  "status": "OTP_SENT",
  "patientId": 11,
  "isTempPatientId": false,
  "searchTxnId": "{{SEARCH_TXN_UUID}}",
  "otpTxnId": "{{OTP_TXN_UUID}}",
  "selectedAccount": {
    "index": 0,
    "abhaAddress": "{{ABHA_ADDRESS}}"
  },
  "message": "OTP sent to registered mobile number"
}
```

#### API 14 - Search Existing ABHA (Stage C: `VERIFY_OTP`)
**URL:** `POST http://localhost:8000/api/abdm/abha/search`
**Body:**
```json
{
  "action": "VERIFY_OTP",
  "patientId": "{{PATIENT_ID}}",
  "otp": "{{OTP_6_DIGITS}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "VERIFIED",
  "patientId": 11,
  "isTempPatientId": false,
  "verificationId": "VERIF-{{HEX8}}",
  "ABHANumber": "{{ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "name": "Patient Name",
  "gender": "M",
  "dob": "1998-05-15",
  "message": "ABHA ownership verified successfully. Call API 4 to link it."
}
```

#### API 15 - Link Existing Verified ABHA to Patient
**URL:** `POST http://localhost:8000/api/abdm/patients/link-existing`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "LINKED",
  "patientId": 11,
  "isTempPatientId": false,
  "ABHANumber": "{{ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "message": "Existing ABHA linked successfully"
}
```

#### API 16 - Get Patient ABHA Profile
**URL:** `POST http://localhost:8000/api/abdm/patients/profile`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "abhaProfile": {
    "ABHANumber": "{{ABHA_NUMBER}}",
    "ABHAAddress": "{{ABHA_ADDRESS}}",
    "name": "Patient Name",
    "gender": "M",
    "dob": "1998-05-15"
  },
  "message": "ABHA profile retrieved successfully"
}
```

#### API 17 - Download ABHA Card (PDF / PNG Base64)
**URL:** `POST http://localhost:8000/api/abdm/patients/card`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "format": "PDF"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "fileName": "ABHA_11.pdf",
  "contentType": "application/pdf",
  "fileBase64": "{{BASE64_FILE}}",
  "message": "ABHA card retrieved successfully"
}
```

#### API 18 - Get Patient ABHA QR Code
**URL:** `POST http://localhost:8000/api/abdm/patients/qr`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "qrCodeBase64": "{{BASE64_QR_IMAGE}}",
  "message": "ABHA QR code generated successfully"
}
```

#### API 19 - Scan & Share: Generate Counter QR
**URL:** `POST http://localhost:8000/api/abdm/scan-share/generate-qr`
**Body:**
```json
{}
```
**Response:**
```json
{
  "success": true,
  "hipId": "{{ABDM_HIP_ID}}",
  "counterId": "REG-01",
  "facilityName": "{{FACILITY_NAME}}",
  "qrCodeString": "{\"hipId\": \"{{ABDM_HIP_ID}}\", \"counterId\": \"REG-01\", \"facilityName\": \"{{FACILITY_NAME}}\", \"intent\": \"ABDM_FACILITY_REGISTRATION\"}",
  "qrCodeBase64": "data:image/png;base64,{{BASE64_PNG}}",
  "message": "Scan & Share Facility Counter QR code generated successfully"
}
```

#### API 20 - Scan & Share: Inbound Share Callback (`/on-share` Sender)
**URL:** `POST http://localhost:8000/api/v3/hip/patient/share`
**Body:**
```json
{
  "requestId": "{{REQ_UUID}}",
  "metaData": {
    "context": "REG-01"
  },
  "profile": {
    "patient": {
      "abhaNumber": "{{ABHA_NUMBER}}",
      "abhaAddress": "{{ABHA_ADDRESS}}",
      "name": "Patient Name",
      "gender": "M",
      "dob": "1998-05-15",
      "mobile": "9999999999"
    }
  }
}
```
**Response:**
```json
{
  "acknowledgement": {
    "status": "SUCCESS",
    "profile": {
      "context": "REG-01",
      "tokenNumber": "101",
      "expiry": 3600,
      "patientId": "11"
    }
  },
  "success": true,
  "tokenNumber": "101",
  "patientId": "11",
  "counterContext": "REG-01",
  "onShareStatus": "HTTP_202",
  "onShareError": null,
  "message": "Patient registered via Scan & Share. Issued Queue Token: 101"
}
```

#### API 21 - Scan & Share: Process Counter Token
**URL:** `POST http://localhost:8000/api/abdm/scan-share/process-token`
**Body:**
```json
{
  "tokenNumber": "101"
}
```
**Response:**
```json
{
  "success": true,
  "status": "REGISTERED",
  "tokenNumber": "101",
  "patientId": "11",
  "hipId": "{{ABDM_HIP_ID}}",
  "counterId": "REG-01",
  "patient": {
    "patientId": "11",
    "name": "Patient Name",
    "gender": "M",
    "dob": "1998-05-15",
    "mobile": "9999999999",
    "ABHANumber": "{{ABHA_NUMBER}}",
    "ABHAAddress": "{{ABHA_ADDRESS}}",
    "status": "VERIFIED"
  },
  "message": "Token 101 processed successfully. Patient 11 registered via Scan & Share."
}
```

---

### Phase 1B: ProDoc OPD ABHA Integration (`frmRegisterABHAPatient`)

#### API 22 - OPD Send Login OTP
**URL:** `POST http://localhost:8000/api/abdm/register-patient/send-otp`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "mobile": "9999999999"
}
```
**Response:**
```json
{
  "success": true,
  "transactionId": "{{OTP_TXN_UUID}}",
  "txnId": "{{OTP_TXN_UUID}}",
  "loginHint": "mobile",
  "otpSystem": "abdm",
  "scope": ["abha-login", "mobile-verify"],
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "{{ABHA_NUMBER}}",
  "abhaNumber": "{{ABHA_NUMBER}}",
  "message": "OTP sent successfully"
}
```

#### API 23 - OPD Verify Login OTP
**URL:** `POST http://localhost:8000/api/abdm/register-patient/verify-otp`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "otp": "{{OTP_6_DIGITS}}"
}
```
**Response:**
```json
{
  "success": true,
  "message": "OTP Verified Successfully and Profile Details Retrieved",
  "transactionId": "{{OTP_TXN_UUID}}",
  "txnId": "{{OTP_TXN_UUID}}",
  "token": "{{USER_X_TOKEN}}",
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "{{ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "name": "Patient Name",
  "gender": "M",
  "dob": "1998-05-15",
  "accounts": []
}
```

#### API 24 - OPD Verify User (Multi-Account Selection)
**URL:** `POST http://localhost:8000/api/abdm/register-patient/verify-user`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "ABHANumber": "{{ABHA_NUMBER}}"
}
```
**Response:**
```json
{
  "success": true,
  "message": "User verified successfully",
  "token": "{{USER_X_TOKEN}}",
  "expiresIn": 1800,
  "refreshToken": "{{REFRESH_TOKEN}}",
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "{{ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "txnId": "{{OTP_TXN_UUID}}"
}
```

#### API 25 - OPD Get Full Profile Details (with Name Comparison)
**URL:** `POST http://localhost:8000/api/abdm/register-patient/profile-details`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "enteredData": {
    "name": "Patient Name"
  }
}
```
**Response:**
```json
{
  "success": true,
  "message": "Patient profile details retrieved successfully",
  "patientId": 11,
  "regNo": 11,
  "firstName": "Patient",
  "middleName": "",
  "lastName": "Name",
  "name": "Patient Name",
  "dob": "1998-05-15",
  "gender": "M",
  "mobile": "9999999999",
  "ABHANumber": "{{ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "comparison": {
    "entered": {"name": "Patient Name"},
    "abdm": {"name": "Patient Name"}
  }
}
```

#### API 26 - OPD Finalize ABHA Link to Patient
**URL:** `POST http://localhost:8000/api/abdm/register-patient/link`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "LINKED",
  "message": "ABHA details successfully registered for patient 11",
  "patientId": 11,
  "regNo": 11,
  "ABHANumber": "{{ABHA_NUMBER}}",
  "ABHAAddress": "{{ABHA_ADDRESS}}",
  "firstName": "Patient",
  "lastName": "Name",
  "name": "Patient Name"
}
```

#### API 27 - OPD ABHA Registration Status Snapshot
**URL:** `GET http://localhost:8000/api/abdm/register-patient/status`
**Body:** None (`GET` request)
**Response:**
```json
{
  "otp_transactions": {},
  "active_verifications": {},
  "linked_patients": {}
}
```

---

### Phase 2: Milestone 2 (M2) — Link Token, Care Contexts, User-Init Linking & SMS

#### API 28 - Generate 180-Day Link Token (`X-LINK-TOKEN`)
**URL:** `POST http://localhost:8000/link-token`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "request_id": "{{REQ_UUID}}",
  "http_status": 202,
  "status": "SUCCESS",
  "saved_link_token": {
    "abhaAddress": "{{ABHA_ADDRESS}}",
    "linkToken": "{{LINK_TOKEN_JWT}}"
  },
  "resolvedDemographics": {
    "patientId": "11",
    "abhaAddress": "{{ABHA_ADDRESS}}",
    "name": "Patient Name",
    "gender": "M",
    "yearOfBirth": 1998
  },
  "message": "Link token received successfully for {{ABHA_ADDRESS}}"
}
```

#### API 29 - Register Care Contexts (with Auto Link Token & Clinical Data)
**URL:** `POST http://localhost:8000/api/abdm/hip/care-context/register`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "careContexts": [
    {
      "referenceNumber": "OPD-2026-001",
      "display": "OPD Consultation - Dr. Sharma",
      "hiType": "OPConsultation",
      "clinicalData": {
        "doctor": "Dr. Sharma",
        "diagnosis": "Viral Fever",
        "medications": ["Paracetamol 500mg"],
        "notes": "Rest and hydration"
      }
    }
  ]
}
```
**Response:**
```json
{
  "success": true,
  "status": "SUCCESS",
  "patientId": 11,
  "transactionId": "TXN-CC-{{HEX8}}",
  "linkedCareContexts": ["OPD-2026-001"],
  "message": "Care context linking completed successfully",
  "linkToken": "{{LINK_TOKEN_JWT}}",
  "linkTokenExpiresAt": 1812494560.0,
  "linkTokenExpiresAtIso": "2027-06-08T10:42:40Z",
  "remainingDays": 180,
  "tokenSource": "PRODOC_DB_OR_CACHE",
  "abdm_request_id": "{{REQ_UUID}}"
}
```

#### API 30 - Check Care Context Linking Status
**URL:** `POST http://localhost:8000/api/abdm/hip/care-context/status`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "SUCCESS",
  "patientId": 11,
  "abhaAddress": "{{ABHA_ADDRESS}}",
  "transactionId": "TXN-CC-{{HEX8}}",
  "abdm_request_id": "{{REQ_UUID}}",
  "linkedCareContexts": ["OPD-2026-001"],
  "careContexts": [
    {
      "referenceNumber": "OPD-2026-001",
      "display": "OPD Consultation - Dr. Sharma",
      "hiType": "OPConsultation",
      "transactionId": "TXN-CC-{{HEX8}}",
      "status": "SUCCESS"
    }
  ],
  "message": "Found 1 care context record(s) for patient 11"
}
```

#### API 31 - List Patient Care Contexts
**URL:** `POST http://localhost:8000/api/abdm/patients/care-contexts`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "careContexts": [
    {
      "referenceNumber": "OPD-2026-001",
      "display": "OPD Consultation - Dr. Sharma",
      "hiType": "OPConsultation",
      "status": "SUCCESS"
    }
  ],
  "totalRecords": 1,
  "message": "Care contexts retrieved successfully"
}
```

#### API 32 - Send Deep-Link SMS Notification
**URL:** `POST http://localhost:8000/api/abdm/hip/sms/notify`
**Body:**
```json
{
  "phoneNo": "9999999999",
  "hipId": "{{ABDM_HIP_ID}}",
  "hipName": "{{FACILITY_NAME}}"
}
```
**Response:**
```json
{
  "success": true,
  "phoneNo": "9999999999",
  "hipId": "{{ABDM_HIP_ID}}",
  "gatewayStatus": "HTTP_202",
  "requestId": "{{REQ_UUID}}",
  "message": "Deep link SMS notification triggered successfully for 9999999999"
}
```

#### API 33 - User-Initiated Linking: Discover (`on-discover`)
**URL:** `POST http://localhost:8000/api/abdm/hip/patient/care-context/discover`
**Body:**
```json
{
  "requestId": "{{REQ_UUID}}",
  "transactionId": "{{DISCOVER_TXN_UUID}}",
  "patient": {
    "id": "{{ABHA_ADDRESS}}",
    "verifiedIdentifiers": [{"type": "MOBILE", "value": "9999999999"}],
    "name": "Patient Name",
    "gender": "M",
    "yearOfBirth": 1998
  }
}
```
**Response:**
```json
{
  "status": "OK",
  "transactionId": "{{DISCOVER_TXN_UUID}}",
  "patient": [
    {
      "referenceNumber": "11",
      "display": "Patient Name",
      "careContexts": [{"referenceNumber": "OPD-2026-001", "display": "OPD Consultation - Dr. Sharma"}],
      "hiType": "OPConsultation",
      "count": 1
    }
  ],
  "response": {"requestId": "{{REQ_UUID}}"}
}
```

#### API 34 - User-Initiated Linking: Init (`on-init`)
**URL:** `POST http://localhost:8000/api/abdm/hip/link/care-context/init`
**Body:**
```json
{
  "requestId": "{{REQ_UUID}}",
  "transactionId": "{{DISCOVER_TXN_UUID}}",
  "patient": {
    "referenceNumber": "{{PATIENT_ID}}",
    "careContexts": [{"referenceNumber": "OPD-2026-001"}]
  }
}
```
**Response:**
```json
{
  "status": "OK",
  "link": {
    "referenceNumber": "{{LINK_REF_UUID}}",
    "authenticationType": "DIRECT",
    "meta": {
      "communicationMedium": "MOBILE",
      "communicationHint": "OTP",
      "communicationExpiry": "2026-12-12T15:00:00.000Z"
    }
  },
  "response": {"requestId": "{{REQ_UUID}}"}
}
```

#### API 35 - User-Initiated Linking: Confirm (`on-confirm`)
**URL:** `POST http://localhost:8000/api/abdm/hip/link/care-context/confirm`
**Body:**
```json
{
  "requestId": "{{REQ_UUID}}",
  "transactionId": "{{DISCOVER_TXN_UUID}}",
  "confirmation": {
    "linkRefNumber": "{{LINK_REF_UUID}}",
    "token": "{{OTP_6_DIGITS}}"
  }
}
```
**Response:**
```json
{
  "status": "OK",
  "message": "Care context linking confirmed successfully",
  "response": {"requestId": "{{REQ_UUID}}"}
}
```

---

### Phase 3: Milestone 3 (M3) — HIU Consent, Auto-Chain, Push Receiver & Records

#### API 36 - HIU Initiate Consent Request
**URL:** `POST http://localhost:8000/api/abdm/hiu/consent/init`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "patientAbhaAddress": "{{ABHA_ADDRESS}}",
  "purpose": "CAREMGT",
  "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
  "fromDate": "2025-12-12T00:00:00.000Z",
  "toDate": "2026-12-12T23:59:59.000Z",
  "dataEraseAt": "2027-01-12T23:59:59.000Z"
}
```
**Response:**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "patientAbhaAddress": "{{ABHA_ADDRESS}}",
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "dateRange": {
    "from": "2025-12-12T00:00:00.000Z",
    "to": "2026-12-12T23:59:59.000Z"
  },
  "dataEraseAt": "2027-01-12T23:59:59.000Z",
  "purpose": {"text": "Care Management", "code": "CAREMGT", "refUri": "{{ABDM_BASE_URL}}"},
  "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
  "message": "Consent request submitted successfully for {{ABHA_ADDRESS}}"
}
```

#### API 37 - HIU Get Consent Status
**URL:** `POST http://localhost:8000/api/abdm/hiu/consent/status`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "patientId": 11,
  "status": "GRANTED",
  "consentArtefactIds": ["{{ARTEFACT_UUID}}"],
  "message": "Consent status retrieved successfully"
}
```

#### API 38 - HIU Get Consent Artefact
**URL:** `POST http://localhost:8000/api/abdm/hiu/consent/artefact`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "consentArtefact": {
    "status": "GRANTED",
    "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
    "dateRange": {
      "from": "2025-12-12T00:00:00.000Z",
      "to": "2026-12-12T23:59:59.000Z"
    }
  },
  "message": "Consent artefact retrieved successfully"
}
```

#### API 39 - HIU Request Health Information
**URL:** `POST http://localhost:8000/api/abdm/hiu/health-information/request`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "transactionId": "{{TXN_UUID}}",
  "requestId": "{{REQ_UUID}}",
  "dataPushUrl": "https://your-tunnel.ngrok-free.dev/api/abdm/hiu/data/push",
  "gatewayStatus": "HTTP_202",
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {"expiry": "...", "parameters": "Curve25519/32byte random key", "keyValue": "{{HIU_PUB_B64}}"},
    "nonce": "{{HIU_NONCE_B64}}"
  }
}
```

#### API 40 - HIU Manual Auto-Chain Trigger (`A1` Orchestrator)
**URL:** `POST http://localhost:8000/api/abdm/hiu/flow/auto`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "forceRetry": false
}
```
**Response:**
```json
{
  "flow": "hiu_auto",
  "success": true,
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "patientId": "11",
  "transactionId": "{{TXN_UUID}}",
  "steps": [],
  "overallStatus": "COMPLETED",
  "message": "HIU consent flow completed cleanly."
}
```

#### API 41 - HIU Receive Encrypted Data Push
**URL:** `POST http://localhost:8000/api/abdm/hiu/data/push`
**Body:**
```json
{
  "pageNumber": 0,
  "pageCount": 1,
  "transactionId": "{{TXN_UUID}}",
  "entries": [
    {
      "content": "{{ENCRYPTED_BASE64_OR_FHIR_JSON}}",
      "media": "application/fhir+json",
      "checksum": "{{MD5_HEX}}",
      "careContextReference": "OPD-2026-001",
      "hiType": "OPConsultation"
    }
  ],
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {"expiry": "...", "parameters": "Curve25519/32byte random key", "keyValue": "{{HIP_PUB_B64}}"},
    "nonce": "{{HIP_NONCE_B64}}"
  }
}
```
**Response:**
```json
{
  "status": "OK",
  "transactionId": "{{TXN_UUID}}",
  "patientId": "11",
  "transferStatus": "COMPLETED",
  "recordsReceived": 1,
  "message": "Health records received and processed (transfer status: COMPLETED)"
}
```

#### API 42 - HIU Check Health Information Transfer Status
**URL:** `POST http://localhost:8000/api/abdm/hiu/health-information/status`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "transactionId": "{{TXN_UUID}}",
  "patientId": 11,
  "status": "COMPLETED",
  "receivedAt": "2026-12-12T10:15:00.123Z",
  "recordCount": 1,
  "message": "Health information transfer status retrieved successfully"
}
```

#### API 43 - HIU List Received & Doctor-Readable Health Records
**URL:** `POST http://localhost:8000/api/abdm/hiu/patients/records`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "transactionId": "{{TXN_UUID}}",
  "status": "COMPLETED",
  "patientSummary": {"name": "Patient Name", "ageGender": "28y / Male", "abhaAddress": "{{ABHA_ADDRESS}}"},
  "records": [
    {
      "recordId": "REC-12345",
      "patientId": "11",
      "hiType": "OPConsultation",
      "readable": {"title": "OP Consultation Record", "dateDisplay": "12-Dec-2026", "doctor": "Dr. Sharma", "facility": "{{FACILITY_NAME}}", "sections": {}, "medications": [], "labs": [], "otherResources": []},
      "data": {"careContextReference": "OPD-2026-001", "fhirBundle": {}}
    }
  ],
  "totalRecords": 1,
  "message": "Health records retrieved successfully"
}
```

#### API 44 - HIU Orchestrated `VIEW` Flow (`A3`)
**URL:** `POST http://localhost:8000/api/abdm/hiu/flow/view`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "flow": "hiu_view",
  "success": true,
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "patientId": 11,
  "transactionId": "{{TXN_UUID}}",
  "status": "COMPLETED",
  "patientSummary": {"name": "Patient Name", "ageGender": "28y / Male", "abhaAddress": "{{ABHA_ADDRESS}}"},
  "totalRecords": 1,
  "records": [],
  "steps": [],
  "overallStatus": "COMPLETED",
  "message": "Health records retrieved successfully"
}
```

---

### Phase 4: HIP Data Transfer (Orchestrator `A2` & 4 Individual Steps)

#### API 45 - HIP Full Process Flow (`A2` Orchestrator — Recommended)
**URL:** `POST http://localhost:8000/api/abdm/hip/flow/process`
*(1-Click Console Alias: `POST http://localhost:8000/api/abdm/hip/transfer/execute`)*
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}"
}
```
**Response:**
```json
{
  "flow": "hip_process",
  "success": true,
  "consentRequestId": "hip-{{ARTEFACT_UUID}}",
  "consentId": "{{ARTEFACT_UUID}}",
  "patientId": "11",
  "transactionId": "{{TXN_UUID}}",
  "recordsPushed": 1,
  "deliveryStatus": "DELIVERED_IN_PROCESS",
  "gatewayStatus": "HTTP_202",
  "flowStatus": "Transfer notified",
  "steps": [],
  "overallStatus": "COMPLETED",
  "message": "Transferred 1 consented encrypted FHIR record(s) and notified ABDM Gateway."
}
```

#### API 46 - HIP Step 1: Consent HIP On-Notify
**URL:** `POST http://localhost:8000/api/abdm/hip/consent/on-notify`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentId": "{{ARTEFACT_UUID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "consentId": "{{ARTEFACT_UUID}}",
  "consentRequestId": "hip-{{ARTEFACT_UUID}}",
  "requestId": "{{REQ_UUID}}",
  "patientId": "11",
  "gatewayStatus": "HTTP_202",
  "message": "Consent notification acknowledged successfully to ABDM Gateway"
}
```

#### API 47 - HIP Step 2: Health Information On-Request
**URL:** `POST http://localhost:8000/api/abdm/hip/health-information/on-request`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{TXN_UUID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "transactionId": "{{TXN_UUID}}",
  "requestId": "{{REQ_UUID}}",
  "gatewayStatus": "HTTP_202",
  "message": "Health information request acknowledged successfully to ABDM Gateway"
}
```

#### API 48 - HIP Step 3: Push Encrypted FHIR Data (`push-send` / `data-transfer/send`)
**URL:** `POST http://localhost:8000/api/abdm/hip/data/push-send`
*(Direct alias: `POST http://localhost:8000/api/abdm/hip/data-transfer/send`)*
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentId": "{{ARTEFACT_UUID}}",
  "transactionId": "{{TXN_UUID}}"
}
```
**Response:**
```json
{
  "success": true,
  "patientId": 11,
  "transactionId": "{{TXN_UUID}}",
  "status": "COMPLETED",
  "dataPushUrl": "https://your-tunnel.ngrok-free.dev/api/abdm/hiu/data/push",
  "deliveryStatus": "DELIVERED_IN_PROCESS",
  "recordsPushed": 1,
  "records": [],
  "keyMaterial": {},
  "endpointCalled": "Calling Data push URL",
  "message": "HIP successfully transferred 1 medical records encrypted via Fidelius"
}
```

#### API 49 - HIP Step 4: Notify ABDM Gateway of Transfer Completion
**URL:** `POST http://localhost:8000/api/abdm/hip/health-information/notify`
**Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentId": "{{ARTEFACT_UUID}}",
  "transactionId": "{{TXN_UUID}}"
}
```
**Response:**
```json
{
  "success": true,
  "status": "TRANSFERRED",
  "transactionId": "{{TXN_UUID}}",
  "consentId": "{{ARTEFACT_UUID}}",
  "gatewayStatus": "HTTP_202",
  "message": "HIP data flow notification sent successfully to ABDM Gateway"
}
```

#### API 50 - List Pending / Completed HIP Transfer Requests
**URL:** `GET http://localhost:8000/api/abdm/hip/requests`
**Body:** None (`GET` request)
**Response:**
```json
{
  "success": true,
  "count": 1,
  "requests": [
    {
      "key": "{{TXN_UUID}}",
      "patientId": 11,
      "consentId": "{{ARTEFACT_UUID}}",
      "transactionId": "{{TXN_UUID}}",
      "hiTypes": ["OPConsultation"],
      "careContexts": ["OPD-2026-001"],
      "status": "COMPLETED",
      "recordCount": 1
    }
  ]
}
```

---

### Phase 5: Webhooks, Inbox, DB Viewer & Demo Endpoints

#### API 51 - Inbound HIU Health Information On-Request Callback (ABDM -> Python)
**URL:** `POST http://localhost:8000/api/v3/hiu/health-information/on-request`
**Body:**
```json
{
  "hiRequest": {"transactionId": "{{ABDM_TXN_UUID}}", "sessionStatus": "ACKNOWLEDGED"},
  "response": {"requestId": "{{REQ_UUID}}"}
}
```
**Response:**
```json
{
  "status": "ACK",
  "transactionId": "{{ABDM_TXN_UUID}}",
  "requestId": "{{REQ_UUID}}"
}
```

#### API 52 - Inbound Webhook Listeners & Catch-Alls (ABDM -> Python)
**URL:** `POST http://localhost:8000/api/abdm/webhook/callback`
*(Also serves `/api/v3/hip/token/on-generate-token`, `/api/v3/hip/link/on-carecontext`, `/api/v3/hiu/consent/request/notify`, `/webhook`, and `/api/v3/{subpath}`, `/api/hiecm/{subpath}`, `/v0.5/{subpath}`, `/v1.0/{subpath}`, `/webhook/{subpath}`)*
**Body:**
```json
{
  "status": "OK",
  "response": {"requestId": "{{REQ_UUID}}"}
}
```
**Response:**
```json
{
  "status": "ACK",
  "confirmation": "I have received this message",
  "request_id": "{{REQ_UUID}}",
  "matched_request": null,
  "has_link_token": false,
  "received_at": "2026-12-12T10:30:00.000Z"
}
```

#### API 53 - Get Inbox Feed JSON (`routes_inbox.py`)
**URL:** `GET http://localhost:8000/api/abdm/notifications/inbox`
**Body:** None (`GET` request)
**Response:**
```json
{
  "summary": {
    "totalPending": 0,
    "totalPendingAll": 0,
    "totalHipTransfers": 1,
    "totalHipPending": 0,
    "totalFailed": 0,
    "totalPendingWarnings": 0,
    "totalErrors": 0,
    "totalCompleted": 1,
    "totalCompletedAll": 2,
    "totalReceivedCallbacks": 3,
    "timestamp": "2026-12-12T10:30:00.000Z"
  },
  "pendingRequests": [],
  "hipTransferRequests": [],
  "failedRequests": [],
  "completedRequests": [],
  "incomingWebhookFeed": []
}
```

#### API 54 - Clear Inbox Notifications
**URL:** `POST http://localhost:8000/api/abdm/inbox/clear`
**Body:**
```json
{}
```
**Response:**
```json
{
  "success": true,
  "cleared": true,
  "minLogId": 100,
  "minCareContextId": 25
}
```

#### API 55 - UI Consoles & DB Viewer (Browser `GET` Endpoints)
- **Live Notification Inbox UI:** `GET http://localhost:8000/inbox` (alias `/api/abdm/inbox`) -> Returns HTML (`200 OK`)
- **HIP Data Transfer Console UI:** `GET http://localhost:8000/hip-transfer` (alias `/api/abdm/hip-transfer`) -> Returns HTML (`200 OK`)
- **MySQL Database Viewer UI:** `GET http://localhost:8000/api/abdm/db-viewer` -> Returns HTML (`200 OK`)

#### API 56 - Demo & Debug Endpoints (`routes_demo.py`, active only when `ENABLE_DEMO_ROUTES=1`)
- **`GET http://localhost:8000/api/abdm/logs`** -> Body: None -> Response: `{"success": true, "total": 10, "logs": []}`
- **`GET http://localhost:8000/callbacks`** -> Body: None -> Response: `{"bridge_url": "...", "sent": {}, "received": [], "link_tokens": {}, "consents": [], "audit_logs": []}`
- **`GET http://localhost:8000/m1-status`** -> Body: None -> Response: `{"otp_transactions": {}, "active_verifications": {}, "linked_patients": {}, "verified_patients": []}`
- **`GET http://localhost:8000/link-token/{{ABHA_ADDRESS}}`** -> Body: None -> Response: `{"abhaAddress": "{{ABHA_ADDRESS}}", "linkToken": "{{LINK_TOKEN_JWT}}", "request_id": "...", "received_at": "..."}`
- **`POST http://localhost:8000/poll-now`** -> Body: `{}` -> Response: `{"new_callbacks": 0, "total_received": 0}`
- **`POST http://localhost:8000/reseed-callbacks`** -> Body: `{}` -> Response: `{"status": "OK", "new_callbacks": 0, "total_received": 0}`
- **`POST http://localhost:8000/simulate`** -> Body: `{}` -> Response: `{"simulated_request_id": "{{REQ_UUID}}", "callback_read": true, "saved_link_token": {}}`
- **`POST http://localhost:8000/reset-demo`** -> Body: `{}` -> Response: `{"reset": true}`
- **`GET http://localhost:8000/bridge-url`** -> Body: None -> Response: `{"bridge_url": "...", "webhook_token": "{{WEBHOOK_SITE_TOKEN}}", "bridge_endpoint": "..."}`
- **`GET http://localhost:8000/dashboard`** -> Body: None -> Response: HTML (`200 OK`)
