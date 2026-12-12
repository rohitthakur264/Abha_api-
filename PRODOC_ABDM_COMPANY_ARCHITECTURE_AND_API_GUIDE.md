# ProDoc ABDM Integration Middleware — Engineering Architecture & API Guide

> **Document Owner:** ProDoc ABDM Integration Team  
> **Runtime:** Python FastAPI + Uvicorn (`0.0.0.0:8000`) + MySQL (`abdm`)  
> **ABDM Standards Covered:** Milestone 1 (ABHA V3 + Scan & Share), Milestone 2 (HIP Linking & User-Initiated Discovery), Milestone 3 (HIU Consent, HIP Data Transfer & Fidelius ECDH Encryption)  
> **Default Middleware Base URL:** `http://<MIDDLEWARE_HOST>:8000` *(or `http://127.0.0.1:8000` on localhost)*

---

## 1. End-to-End System Architecture

The Python middleware isolates ProDoc HMIS (VB.NET desktop/web client and Postman QA) from ABDM's cryptographic requirements, transient tokens, proxy routing, HL7 FHIR R4 bundle packaging, and asynchronous webhook callbacks.

ProDoc only sends **simple business inputs** (such as `patientId`, `otp`, `careContexts`, or `hiTypes`), while the Python middleware handles session authentication, RSA/Fidelius cryptography, database persistence, auto-mapping of internal transaction IDs, and ABDM Gateway communication.

```mermaid
flowchart LR
    ProDoc["ProDoc HMIS / Postman<br/>(HTTP JSON on :8000)"] --> Main["main.py<br/>(FastAPI, Lifespan, Audit Middleware,<br/>502 Transport Handler)"]
    Main --> Routes["routes_abdm.py<br/>(M1, M2, M3 & Webhook Routes)"]
    Main --> Demo["routes_demo.py<br/>(Live /inbox & /logs Monitoring)"]

    Routes --> Service["abha_service.py<br/>(M1 Business Logic & Token Refresh)"]
    Routes --> FHIR["fhir_builder.py<br/>(HL7 FHIR R4 Document Bundles)"]
    Routes --> Fidelius["crypto_fidelius.py<br/>(Curve25519 ECDH + AES-256-GCM)"]
    Service --> CryptoRSA["crypto_abdm.py<br/>(ABDM RSA Cert OAEP-SHA1)"]

    Service --> Client["abdm_client.py<br/>(GLOBAL_ACCESS_TOKEN, Auto-401 Retry,<br/>Smart Proxy Auto-Detect)"]
    Routes --> Client
    CryptoRSA --> Client

    Client -->|HTTPS via ABDM_PROXY_URL or Direct Wi-Fi| ABDM["ABDM Gateway & ABHA V3<br/>(dev.abdm.gov.in / abhasbx.abdm.gov.in)"]
    ABDM -->|Async Callbacks via Ngrok Tunnel| Webhook["webhook_reader.py<br/>(REQUEST-ID Event Wakeup + DB Map)"]
    Webhook --> Store["store.py<br/>(MySQL DB: abdm)"]

    Service --> Store
    Routes --> Store
    Demo --> Store
```

---

## 2. How Project Files Communicate (Module-by-Module Map)

| File | Role in System | Who Calls It / What It Calls |
|---|---|---|
| `main.py` | **FastAPI Application Entrypoint & Middleware.** Starts Uvicorn on `SERVER_HOST:SERVER_PORT` (`0.0.0.0:8000`), detects active Ngrok tunnel in startup `lifespan` (`_auto_patch_ngrok_bridge`), enforces admin login on DB Viewer/debug UIs and optional `X-API-Key` auth via `security_auth_middleware`, logs every inbound/outbound API call via `audit_logging_middleware` into MySQL `abha_api_logs`, catches `httpx.RequestError` globally to return actionable `HTTP 502` JSON, and mounts `routes_abdm.router` (+ `routes_demo.router` when `ENABLE_DEMO_ROUTES=1`). | Mounts `routes_abdm.py` & `routes_demo.py`; calls `abdm_client.py` & `store.py`. |
| `config.py` | **Environment & Endpoint Registry.** Loads `.env` (`override=True`), enforces required credentials (`ABDM_CLIENT_ID`, `ABDM_CLIENT_SECRET`, `HIP_ID`, `HIU_ID`, `CM_ID`), exposes all ABDM Gateway (`HIECM V3`) and ABHA V3 URLs, proxy settings (`ABDM_PROXY_URL`, `ABDM_PROXY_AUTO_DETECT`, `HTTPX_TRUST_ENV`), DB settings, and timeout tunings. | Imported by every module (`main.py`, `abdm_client.py`, `store.py`, `routes_abdm.py`, `abha_service.py`). |
| `settings.py` | **Operational Timeout Tuning.** Centralizes `CALLBACK_WAIT_SECONDS` (`2.0s` default) and `POLL_STEP_SECONDS` (`0.5s` default) so ProDoc never freezes when ABDM sandbox callbacks take 10+ seconds (returns fast `PENDING` instead). | Synchronized into `config.py`; used by `routes_abdm.py` & `webhook_reader.py`. |
| `abdm_client.py` | **Central Outbound HTTP & Auth Transport.** Maintains global `GLOBAL_ACCESS_TOKEN` (`get_access_token()`), automatically retries `HTTP 401` once with a refreshed Gateway token, detects whether `ABDM_PROXY_URL` is reachable (`_is_proxy_reachable`), bypasses proxy for local/private LAN IPs (`should_bypass_proxy`, e.g., MySQL `<MYSQL_HOST>`), injects `REQUEST-ID`, `TIMESTAMP`, `X-CM-ID`, `X-HIP-ID`/`X-HIU-ID`, and exposes `abdm_http_request()` and `send_to_abdm()`. | Called by `routes_abdm.py`, `abha_service.py`, `crypto_abdm.py`, `main.py`. |
| `store.py` | **Dedicated MySQL Persistence & Cache Consistency.** Initializes MySQL tables (`abha_patient_mapping`, `abha_care_contexts`, `abha_tokens`, `abha_profiles`, `abha_searches`, `abha_otp_sessions`, `abha_consent_requests`, `abha_health_information_transfers`, `abha_health_records`, `abha_api_logs`), promotes temporary `TMP-*` IDs to real hospital `patientId`s (`promote_temp_patient_id`), isolates `LINK_TOKEN` (180-day M2 token) from `M1_USER_TOKEN`, and queries MySQL directly so truncated/deleted DB rows immediately evict stale RAM state. | Called by `routes_abdm.py`, `abha_service.py`, `webhook_reader.py`, `routes_demo.py`, `main.py`. |
| `webhook_reader.py` | **Async Webhook Correlation & Auto-Mapper.** Processes ABDM Gateway push callbacks (`on-generate-token`, `on-carecontext`, `consent/hiu/on-notify`, `consent/on-fetch`, etc.), matches `response.requestId` / `REQUEST-ID` against waiting coroutines (`pending_events`), extracts `linkToken` (or `abhaAddress` from JWT payload), updates `abha_tokens`, `abha_care_contexts`, and `abha_consent_requests` in MySQL, and records feeds for `/inbox`. | Invoked by `routes_abdm.py` callback routes and `main.py` middleware. |
| `crypto_abdm.py` | **M1 RSA Encryption Engine.** Fetches ABDM's public RSA certificate (`ABHA_CERT_URL` / `ABDM_GATEWAY_CERTS_URL` / `ABDM_PUBLIC_CERT_PEM`), caches it, fails closed (`HTTP 502`) if unavailable (no fallback key), and encrypts Aadhaar numbers and OTPs using `OAEP-SHA1` (or configured padding). | Called by `abha_service.py`. |
| `crypto_fidelius.py` | **M3 Fidelius ECDH Encryption Engine.** Implements NHA's Curve25519 Short Weierstrass (plus X25519/SPKI compatibility), 32-byte nonces, HKDF-SHA256 key derivation, AES-256-GCM authenticated encryption/decryption, and MD5 checksum verification for HIPAA/ABDM-compliant medical record transfer. | Called by `routes_abdm.py` during HIU request & push decryption and HIP push encryption. |
| `fhir_builder.py` | **HL7 FHIR R4 Document Bundle Builder.** Converts DB clinical data (`OPConsultation`, `DiagnosticReport`, `Prescription`, `DischargeSummary`, etc.) into ABDM NRCeS-compliant FHIR R4 Bundles containing `Composition`, `Patient`, `Practitioner`, `Organization`, and `DocumentReference` resources with strict validation (no fabricated fallback hospital/doctor names). | Called by `routes_abdm.py` in HIP Flow 3 (`calling_data_push_url` / `hip_transfer_health_data`). |
| `abha_service.py` | **Milestone 1 Domain Service.** Orchestrates ABHA Aadhaar enrolment, communication mobile verification, custom ABHA address suggestions/creation, ABHA search + OTP login + linking, OPD login OTP + `get-abha-profile`, profile/card/QR download, and automatic `X-Token` refresh on `ABDM-1006`. | Called by `routes_abdm.py` M1 routes. |
| `routes_abdm.py` | **HTTP API Contract Layer.** Exposes ProDoc-facing endpoints, ABDM-facing webhook receivers, and M2/M3 orchestration routes; normalizes flexible ProDoc payloads, enforces validation, and resolves/auto-maps missing identifiers from DB before calling ABDM. | Mounted by `main.py`; calls `abha_service.py`, `abdm_client.py`, `store.py`, `fhir_builder.py`, `crypto_fidelius.py`, `webhook_reader.py`. |
| `routes_demo.py` | **Inbox & Audit Dashboard Endpoints.** Powers `/inbox`, `/api/abdm/notifications/inbox`, `/api/abdm/inbox/clear`, `/api/abdm/logs`, and `/dashboard` for live request/callback tracking and failure visibility. | Mounted by `main.py` (`ENABLE_DEMO_ROUTES=1`); reads from `store.py`. |

---

## 3. Built-in Automation (What Python Server Handles Transparently)

1. **Zero-Config Session Auth & Auto-Refresh:** `abdm_client.py` automatically requests `GLOBAL_ACCESS_TOKEN` on first ABDM call, refreshes before expiry, and automatically re-authenticates once if ABDM returns `HTTP 401`. ProDoc never manages ABDM Gateway bearer tokens.
2. **Smart Proxy Auto-Detection (`ABDM_PROXY_AUTO_DETECT=1`):** On office LAN, if `ABDM_PROXY_URL` (`<PROXY_HOST>:<PROXY_PORT>`) is reachable via TCP, outbound ABDM internet calls route through the authenticated proxy; on unrestricted Wi-Fi/hotspot, Python switches to direct internet automatically. Loopback and LAN hosts (`127.0.0.1`, `<MYSQL_HOST>`) always bypass the proxy.
3. **Database-Backed Auto-Mapping (`patientId`-First Design):** ProDoc does **not** need to track or pass intermediate ABDM correlation IDs (`transactionId`, `searchTxnId`, `otpTxnId`, `verificationId`, `txnId`, `X-Token`, `X-LINK-TOKEN`, `consentRequestId`, `consentArtefactId`, `dataPushUrl`, `keyMaterial`, `statusResponses`). Passing `patientId` lets Python automatically resolve the latest active record from MySQL (`abha_patient_mapping`, `abha_otp_sessions`, `abha_searches`, `abha_tokens`, `abha_consent_requests`, `abha_health_information_transfers`).
4. **Integrated `X-LINK-TOKEN` Generation:** Care Context registration automatically checks ProDoc-passed token -> DB cache -> if absent/expired/rejected by ABDM, Python resolves `abhaAddress`, `name`, `gender` (`M`/`F`/`O`), and `yearOfBirth` from MySQL, requests a fresh 180-day `X-LINK-TOKEN` from ABDM, waits for `on-generate-token`, persists it, and immediately submits `link/carecontext`.
5. **Fast Non-Blocking Callback Handling:** Waiting routes wait up to `CALLBACK_WAIT_SECONDS` (`2.0s` default) for ABDM webhooks. If ABDM responds asynchronously later, Python returns `"status": "PENDING"` cleanly to ProDoc and updates MySQL + `/inbox` as soon as the webhook hits Ngrok.
6. **Temporary ID Promotion (`TMP-*` -> Real ID):** If an ABHA is created or searched before a hospital `patientId` exists, Python issues a `TMP-xxxxxxxx` ID and seamlessly migrates all MySQL rows (`abha_patient_mapping`, `abha_profiles`, `abha_tokens`, `abha_care_contexts`, `abha_consent_requests`, `abha_health_records`) when the permanent ProDoc `patientId` is provided later.
7. **Security & Data-Protection Guardrails:**
   - **Admin & DB Viewer Auth:** `/api/abdm/db-viewer`, `/dashboard`, `/api/abdm/crypto/debug`, and `/api/abdm/register-patient/status` fail closed (`401 Unauthorized` + HTTP Basic Auth prompt) using `ADMIN_VIEWER_USERNAME` / `ADMIN_VIEWER_PASSWORD` in `.env`.
   - **ProDoc API Key Auth:** Setting `PRODOC_API_KEY` in `.env` enforces `X-API-Key` / `Authorization: Bearer` across all ProDoc API routes while keeping `/health` and inbound ABDM webhooks open.
   - **Mandatory Fidelius Encryption:** HIP health data transfer (`hip/data/push-send`) refuses plaintext transmission (`400 FIDELIUS_KEY_MISSING` or `500 FIDELIUS_ENCRYPT_ERROR`) if the HIU's Curve25519 key material is missing or encryption fails.
   - **OTP Ownership Verification & Gateway Error Propagation:** `link-existing` requires OTP verification (`ABHA_NOT_VERIFIED` if only searched or if the ABHA number/address mismatches the verified session), and `hiu/health-information/request` returns `success: false, status: "FAILED"` when ABDM Gateway rejects or fails.

---

## 4. Asynchronous Lifecycle Sequence

```mermaid
sequenceDiagram
    participant ProDoc as ProDoc / Postman
    participant Py as Python Middleware (:8000)
    participant DB as MySQL (abdm)
    participant ABDM as ABDM Gateway / ABHA V3

    ProDoc->>Py: POST /api/abdm/hip/care-context/register {patientId, careContexts}
    Py->>DB: Lookup patient demographics & valid X-LINK-TOKEN
    alt X-LINK-TOKEN missing or expired in DB
        Py->>ABDM: POST /api/hiecm/v3/token/generate-token (auto X-CM-ID, X-HIP-ID)
        ABDM-->>Py: 202 Accepted (REQUEST-ID)
        ABDM->>Py: Async Callback POST /api/v3/hip/token/on-generate-token
        Py->>DB: Save 180-day LINK_TOKEN in abha_tokens & abha_patient_mapping
    end
    Py->>ABDM: POST /api/hiecm/hip/v3/link/carecontext (with X-LINK-TOKEN)
    ABDM-->>Py: 202 Accepted (REQUEST-ID)
    ABDM->>Py: Async Callback POST /api/v3/hip/link/on-carecontext
    Py->>DB: Update abha_care_contexts Status = SUCCESS
    Py-->>ProDoc: 200 OK {success, status, linkedCareContexts, linkToken}
```

---

## 5. Complete API Integration Reference (ProDoc -> Python -> ABDM)

> **Excluded Internal/Admin Endpoints:** Per specification, internal infrastructure routes (`GET /health`, `GET /api/abdm/session/token`, `POST /register-bridge`) and the standalone `POST /link-token` route (which is automatically executed inside Care Context Registration) are omitted from this integration reference.

---

### Milestone 1: ABHA Enrolment, Verification, Search & Scan & Share

#### API 1 - Enrol Request Aadhaar OTP
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/register`
- **Body:**
```json
{
  "aadhaarNumber": "123456789012",
  "mobile": "9876543210",
  "consent": true
}
```
- **Res:**
```json
{
  "success": true,
  "status": "OTP_PENDING",
  "patientId": "TMP-A1B2C3D4",
  "isTempPatientId": true,
  "message": "OTP sent to Aadhaar registered mobile number"
}
```
- **Mess (Purpose & Auto-Mapping):** Used when a new walk-in or hospital patient does not have an ABHA number yet and wants to create one via Aadhaar OTP. Python automatically RSA-encrypts `aadhaarNumber` (`OAEP-SHA1`), generates a provisional `TMP-*` `patientId` if none was supplied, and stores `txnId` + enrolment context in MySQL `abha_otp_sessions` (`enrol:*`) so subsequent steps (`API 2`–`API 6`) auto-map without passing `transactionId`.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/request/otp`

---

#### API 2 - Verify Enrolment Aadhaar OTP & Create ABHA
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/verify-otp`
- **Body:**
```json
{
  "patientId": "TMP-A1B2C3D4",
  "otp": "123456"
}
```
- **Res:**
```json
{
  "success": true,
  "status": "ABHA_CREATED",
  "patientId": "TMP-A1B2C3D4",
  "ABHANumber": "91-1234-5678-9012",
  "ABHAAddress": "citizen2026@sbx"
}
```
- **Mess (Purpose & Auto-Mapping):** Verifies the 6-digit Aadhaar OTP to complete ABHA creation/enrolment. **Auto-mapped by Python server:** `transactionId` and `mobile` are automatically resolved by `patientId` from MySQL `abha_otp_sessions` (`enrol:*`), the OTP is RSA-encrypted by `crypto_abdm.py`, and the created ABHA Number, ABHA Address, demographics, and `X-Token` are persisted to MySQL.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/enrol/byAadhaar`

---

#### API 3 - Communication Mobile Check / Send OTP (`CRT_ABHA_108` / `109`)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/mobile/send-otp`
- **Body:**
```json
{
  "patientId": "TMP-A1B2C3D4",
  "mobile": "9999999999"
}
```
- **Res:**
```json
{
  "success": true,
  "verificationRequired": true,
  "sameAsAadhaarMobile": false,
  "mobile": "9999999999",
  "message": "OTP sent to ******9999"
}
```
- **Mess (Purpose & Auto-Mapping):** Used during ABHA creation when the patient wants to use a different communication mobile number than their Aadhaar-linked mobile (`CRT_ABHA_108`/`109`). If the number matches Aadhaar mobile, Python returns `verificationRequired: false` without calling ABDM; otherwise it RSA-encrypts `mobile` and sends OTP. **Auto-mapped by Python server:** active enrolment `transactionId` (`txnId`) is auto-resolved from `patientId` via MySQL `abha_otp_sessions`.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/request/otp`

---

#### API 4 - Verify Communication Mobile OTP (`CRT_ABHA_109`)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/mobile/verify-otp`
- **Body:**
```json
{
  "patientId": "TMP-A1B2C3D4",
  "otp": "123456",
  "mobile": "9999999999"
}
```
- **Res:**
```json
{
  "success": true,
  "status": "MOBILE_VERIFIED",
  "message": "Communication mobile number verified successfully."
}
```
- **Mess (Purpose & Auto-Mapping):** Confirms the OTP sent to the patient's alternate communication mobile number and updates MySQL `abha_patient_mapping.Mobile`. **Auto-mapped by Python server:** `transactionId` is auto-resolved from the active enrolment session in MySQL (`patientId`), and `otp` is RSA-encrypted before hitting ABDM.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/auth/byAbdm`

---

#### API 5 - Get ABHA Address Suggestions (`CRT_ABHA_112`)
- **URL:** `GET http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/abha-suggestions?patientId=TMP-A1B2C3D4`
- **Body:** `None (GET request — or POST {"patientId": "TMP-A1B2C3D4"})`
- **Res:**
```json
{
  "success": true,
  "abhaAddressList": [
    "citizen.2026@sbx",
    "citizen_9012@sbx",
    "citizen2026a@sbx"
  ],
  "message": "Suggested ABHA addresses retrieved successfully."
}
```
- **Mess (Purpose & Auto-Mapping):** Fetches ABDM-recommended available ABHA addresses (`@sbx`) after enrolment so the patient can pick a custom handle (`CRT_ABHA_112`). **Auto-mapped by Python server:** active enrolment `transactionId` is auto-resolved via `patientId` and sent in ABDM's required `TRANSACTION_ID` header.
- **Python -> ABDM Upstream API Hit:** `GET https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/enrol/suggestion`

---

#### API 6 - Create Custom ABHA Address (`CRT_ABHA_112`)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/abha-address`
- **Body:**
```json
{
  "patientId": "TMP-A1B2C3D4",
  "abhaAddress": "chosenname26@sbx",
  "preferred": 1
}
```
- **Res:**
```json
{
  "success": true,
  "healthIdNumber": "91-1234-5678-9012",
  "preferredAbhaAddress": "chosenname26@sbx",
  "message": "ABHA address updated successfully."
}
```
- **Mess (Purpose & Auto-Mapping):** Validates naming policy locally and sets a custom/preferred ABHA address on ABDM, then updates MySQL `abha_patient_mapping.ABHAAddress`. **Auto-mapped by Python server:** `transactionId` (`txnId`) is automatically pulled from the patient's enrolment session in MySQL.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/enrol/abha-address`

---

#### API 7 - Search Existing ABHA by Mobile (Stage A: Discovery)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/abha/search`
- **Body:**
```json
{
  "action": "SEARCH",
  "mobile": "9876543210"
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": "TMP-1234ABCD",
  "accounts": [
    {
      "index": 1,
      "ABHANumber": "91-1234-5678-9012",
      "ABHAAddress": "user@sbx",
      "name": "Aarav Sharma"
    }
  ]
}
```
- **Mess (Purpose & Auto-Mapping):** Looks up existing ABHA accounts registered against a mobile number (`action: "SEARCH"`). **Auto-mapped by Python server:** Python assigns/tracks `patientId` (provisional `TMP-*` if not passed) and stores `searchTxnId` + candidate accounts list in MySQL `abha_searches` so Stage B does not require `searchTxnId`.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/abha/search`

---

#### API 8 - Search Existing ABHA (Stage B: Request Login OTP)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/abha/search`
- **Body:**
```json
{
  "action": "REQUEST_OTP",
  "patientId": "TMP-1234ABCD",
  "selectedIndex": 1
}
```
- **Res:**
```json
{
  "success": true,
  "status": "OTP_SENT",
  "patientId": "TMP-1234ABCD",
  "message": "OTP sent to registered mobile number"
}
```
- **Mess (Purpose & Auto-Mapping):** Requests an ABDM login OTP for the candidate ABHA account selected by the patient (`selectedIndex`, or `abhaAddress` / `abhaNumber`). **Auto-mapped by Python server:** `searchTxnId` and candidate ABHA metadata are automatically resolved from MySQL `abha_searches` via `patientId` (or most recent search), and the resulting `otpTxnId` is saved into MySQL `abha_otp_sessions` (`search:*`).
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/request/otp` *(or `/abha/api/v3/phr/web/login/abha/request/otp` when logging in via PHR ABHA address)*

---

#### API 9 - Search Existing ABHA (Stage C: Verify Login OTP)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/abha/search`
- **Body:**
```json
{
  "action": "VERIFY_OTP",
  "patientId": "TMP-1234ABCD",
  "otp": "123456"
}
```
- **Res:**
```json
{
  "success": true,
  "status": "VERIFIED",
  "patientId": "TMP-1234ABCD",
  "ABHANumber": "91-1234-5678-9012",
  "ABHAAddress": "user@sbx",
  "name": "Aarav Sharma",
  "gender": "M",
  "dob": "1995-05-05",
  "message": "ABHA ownership verified successfully. Call link-existing to link it."
}
```
- **Mess (Purpose & Auto-Mapping):** Verifies the login OTP, fetches the full ABHA profile, and marks ownership as verified before hospital linking. **Auto-mapped by Python server:** `otpTxnId`, `loginMode`, and RSA encryption of `otp` are automatically handled via MySQL `abha_otp_sessions`, and the verified `verificationId` + `X-Token` are persisted to DB (`verif:*` / `abha_tokens`) so `link-existing` needs no `verificationId`.
- **Python -> ABDM Upstream API Hit:**
  1. `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify` *(or `/abha/api/v3/phr/web/login/abha/verify`)*
  2. `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account` *(or `/abha/api/v3/phr/web/login/profile/abha-profile`)*

---

#### API 10 - Link Verified ABHA to Hospital Patient
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/link-existing`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "status": "LINKED",
  "patientId": 11,
  "isTempPatientId": false,
  "ABHANumber": "91-1234-5678-9012",
  "ABHAAddress": "user@sbx",
  "message": "Existing ABHA linked successfully"
}
```
- **Mess (Purpose & Auto-Mapping):** Permanently binds a verified ABHA account to ProDoc's real hospital `patientId` (and promotes any `TMP-*` records to `11`). **Auto-mapped by Python server:** `verificationId`, `ABHANumber`, `ABHAAddress`, demographics, and tokens are automatically resolved from verified MySQL state (`abha_otp_sessions` `verif:*` / `abha_profiles`) — and rejects unverified calls (`ABHA_NOT_VERIFIED`).
- **Python -> ABDM Upstream API Hit:** None *(Local MySQL persistence & `promote_temp_patient_id` after ABDM OTP verification in API 9)*

---

#### API 11 - OPD Login Send OTP (Aadhaar Number / ABHA Number)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/register-patient/send-otp`
- **Body (Login by Aadhaar Number — `VRFY_ABHA_401`–`405`):**
```json
{
  "patientId": 11,
  "aadhaarNumber": "123456789012"
}
```
*(Or Login by ABHA Number via Aadhaar OTP — `VRFY_ABHA_101`:)*
```json
{
  "patientId": 11,
  "abhaNumber": "91-1234-5678-9012",
  "authMethod": "aadhaar"
}
```
- **Res:**
```json
{
  "success": true,
  "loginHint": "aadhaar",
  "otpSystem": "aadhaar",
  "scope": [
    "abha-login",
    "aadhaar-verify"
  ],
  "message": "OTP sent to Aadhaar linked mobile ending with ******4321"
}
```
- **Mess (Purpose & Auto-Mapping):** Used on the ProDoc OPD registration screen (`frmRegisterABHAPatient`) to authenticate a patient using Aadhaar number (`VRFY_ABHA_401`–`405`), ABHA number (`VRFY_ABHA_101`), ABHA address (`VRFY_ABHA_102`), or mobile number. **Auto-mapped by Python server:** Python RSA-encrypts the identifier, automatically attaches `"aadhaar-verify"` vs `"mobile-verify"` scope, tracks OTP resend caps (max 2 resends per 30 min), and stores `txnId` in MySQL `abha_otp_sessions` keyed by `patientId`.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/request/otp` *(or `/abha/api/v3/phr/web/login/abha/request/otp` for ABHA address hint)*

---

#### API 12 - OPD Verify Login OTP
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/register-patient/verify-otp`
- **Body:**
```json
{
  "patientId": 11,
  "otp": "123456"
}
```
- **Res:**
```json
{
  "success": true,
  "ABHANumber": "91-1234-5678-9012",
  "ABHAAddress": "user@sbx",
  "name": "Aarav Sharma",
  "gender": "M",
  "dob": "1995-05-05"
}
```
- **Mess (Purpose & Auto-Mapping):** Verifies the OPD login OTP entered by the patient. **Auto-mapped by Python server:** `transactionId` (`txnId`), `scope` (`aadhaar-verify` vs `mobile-verify`), and `verifyUrl` are auto-resolved from `abha_otp_sessions` using `patientId`; Python RSA-encrypts `otp` and saves the returned ABDM user token + `accounts` list in `abha_tokens` for `API 13`.
- **Python -> ABDM Upstream API Hit:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify` *(and `GET /abha/api/v3/profile/account` when retrieving full profile)*

---

#### API 13 - OPD 2-in-1 Verify User & Fetch Full Profile (VB.NET Screen)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/register-patient/get-abha-profile`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "ABHANumber": "91-1234-5678-9012",
  "ABHAAddress": "user@sbx",
  "firstName": "Aarav",
  "middleName": "",
  "lastName": "Sharma",
  "gender": "M",
  "dob": "1995-05-05"
}
```
- **Mess (Purpose & Auto-Mapping):** Single-call helper for VB.NET when finalizing account selection and autofilling patient registration fields (`firstName`, `middleName`, `lastName`, `dob`, `gender`, `ABHANumber`, `ABHAAddress`). **Auto-mapped by Python server:** `ABHANumber`, `txnId`, temporary `T-token`, and profile `X-Token` are automatically resolved from MySQL `abha_tokens` & `abha_otp_sessions` via `patientId` (pass `ABHANumber` only if a mobile number holds multiple ABHA accounts and user selects a specific one).
- **Python -> ABDM Upstream API Hit:**
  1. `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify/user`
  2. `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account` *(or `/abha/api/v3/phr/web/login/profile/abha-profile`)*

---

#### API 14 - Get Linked Patient ABHA Profile
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/profile`
- **Body:**
```json
{
  "patientId": "11"
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "abhaProfile": {
    "ABHANumber": "91123456789012",
    "ABHAAddress": "user@sbx",
    "name": "Aarav Sharma",
    "gender": "M",
    "dob": "1995-05-05"
  },
  "message": "ABHA profile retrieved successfully"
}
```
- **Mess (Purpose & Auto-Mapping):** Retrieves live/cached ABHA demographic details for a linked hospital patient. **Auto-mapped by Python server:** `X-Token` and `refreshToken` are resolved from MySQL `abha_tokens`; if ABDM returns `ABDM-1006` (expired user `X-Token`), Python automatically calls ABDM's token-refresh endpoint and retries seamlessly.
- **Python -> ABDM Upstream API Hit:**
  - Primary: `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account` *(or `/abha/api/v3/phr/web/login/profile/abha-profile`)*
  - Auto-refresh if expired: `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/request/token` *(or `/phr/web/login/profile/abha/request/token`)*

---

#### API 15 - Download ABHA Card (PDF / PNG)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/card`
- **Body:**
```json
{
  "patientId": "11",
  "format": "PDF"
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "contentType": "image/png",
  "fileBase64": "iVBORw0KGgoAAAANSUhEUg..."
}
```
- **Mess (Purpose & Auto-Mapping):** Downloads the citizen's official ABHA Card as Base64 for viewing/printing inside ProDoc. **Auto-mapped by Python server:** patient `X-Token` (and auto-refresh via `refreshToken` if expired) + fallback cached card retrieval in MySQL.
- **Python -> ABDM Upstream API Hit:** `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/abha-card` *(with fallbacks to `/download-abha-card` and `/phr/web/login/profile/abha/phr-card`)*

---

#### API 16 - Download ABHA QR Code
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/qr`
- **Body:**
```json
{
  "patientId": "11"
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "ABHAAddress": "user@sbx",
  "qrCodeBase64": "iVBORw0KGgoAAAANSUhEUg..."
}
```
- **Mess (Purpose & Auto-Mapping):** Fetches the patient's official ABHA QR code (Base64 PNG) for display or printing on OPD slips. **Auto-mapped by Python server:** resolves patient `X-Token` (with automatic `ABDM-1006` refresh) from MySQL `abha_tokens`.
- **Python -> ABDM Upstream API Hit:** `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/qrCode` *(or `/abha/api/v3/phr/web/login/profile/abha/qr-code`)*

---

#### API 17 - Scan & Share: Generate Facility Counter QR
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/scan-share/generate-qr`
- **Body:**
```json
{
  "counterId": "REG-01"
}
```
- **Res:**
```json
{
  "success": true,
  "hipId": "<HIP_ID>",
  "counterId": "REG-01",
  "facilityName": "Your Healthcare Facility",
  "qrCodeBase64": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg..."
}
```
- **Mess (Purpose & Auto-Mapping):** Generates a printable hospital registration-desk QR code (`SHARE_PATIENT_PROFILE_701`) that patients scan using their ABHA PHR app at the OPD counter. **Auto-mapped by Python server:** `hipId` and `facilityName` are automatically injected from `.env` (`config.HIP_ID`, `config.FACILITY_NAME`).
- **Python -> ABDM Upstream API Hit:** None *(Local QR image generation in Python)*

---

#### API 18 - Scan & Share: Receive Shared Profile & Send `on-share`
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/v3/hip/patient/share`
- **Body:** *(Sent automatically by ABDM Gateway when patient scans Counter QR, or simulated in Postman with header `REQUEST-ID: <uuid>`)*
```json
{
  "metaData": {
    "context": "REG-01"
  },
  "profile": {
    "patient": {
      "abhaNumber": "91-7800-1111-2222",
      "abhaAddress": "testscan@sbx",
      "name": "Test Patient",
      "gender": "M",
      "dob": "1995-05-05",
      "mobile": "9811112222"
    }
  }
}
```
- **Res:**
```json
{
  "acknowledgement": {
    "status": "SUCCESS",
    "profile": {
      "context": "REG-01",
      "tokenNumber": "101",
      "expiry": 3600,
      "patientId": "SS-A1B2C3"
    }
  },
  "success": true,
  "tokenNumber": "101",
  "patientId": "SS-A1B2C3",
  "counterContext": "REG-01",
  "onShareStatus": "HTTP_202",
  "onShareError": null
}
```
- **Mess (Purpose & Auto-Mapping):** Mandatory M1 Scan & Share webhook (`SHARE_PATIENT_PROFILE_701`/`702`). When a patient scans the counter QR, ABDM pushes their demographics here; Python deduplicates returning patients (reusing existing `PatientId` by `ABHAAddress`, `ABHANumber`, or `(name, mobile, gender)`), assigns a counter queue `tokenNumber`, saves to MySQL, and sends mandatory async `on-share` back to ABDM.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/patient-share/v3/on-share`

---

### Milestone 2: HIP Care Context Linking, Discovery & SMS Notify

#### API 19 - Register Care Context (Auto `X-LINK-TOKEN` + Linking)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/care-context/register`
- **Body:**
```json
{
  "patientId": "11",
  "careContexts": [
    {
      "referenceNumber": "OPD-2026-001",
      "display": "OPD Consultation - Dr. Sharma",
      "hiType": "OPConsultation",
      "clinicalData": {
        "doctor": "Dr. Sharma",
        "diagnosis": "Viral Fever",
        "medications": [
          "Paracetamol 500mg"
        ],
        "notes": "Rest and hydration"
      }
    }
  ]
}
```
- **Res:**
```json
{
  "success": true,
  "status": "PENDING",
  "patientId": 11,
  "linkedCareContexts": [
    "OPD-2026-001"
  ],
  "tokenSource": "FRESHLY_GENERATED",
  "message": "Care context linking request submitted to ABDM (callback pending)"
}
```
- **Mess (Purpose & Auto-Mapping):** Registers a clinical visit, lab report, or prescription as an ABDM Care Context for the patient and stores structured `clinicalData` in `abha_health_records` for future M3 FHIR sharing. **Auto-mapped & auto-generated by Python server:** ProDoc does **not** pass `abhaAddress`, `name`, `gender`, `yearOfBirth`, `patientReferenceNumber`, or `linkToken`. Python pulls patient demographics and cached `X-LINK-TOKEN` from MySQL (`abha_patient_mapping` / `abha_profiles` / `abha_tokens`); if `linkToken` is missing, expired, or rejected by ABDM, Python automatically calls ABDM `generate-token`, awaits the async `on-generate-token` callback, saves the new 180-day `linkToken`, and completes `link/carecontext`.
- **Python -> ABDM Upstream API Hit:**
  1. *(Auto-called only when valid `X-LINK-TOKEN` is absent/expired)* `POST https://dev.abdm.gov.in/api/hiecm/v3/token/generate-token` *(Callback: `POST /api/v3/hip/token/on-generate-token`)*
  2. `POST https://dev.abdm.gov.in/api/hiecm/hip/v3/link/carecontext` *(Callback: `POST /api/v3/hip/link/on-carecontext`)*

---

#### API 20 - Check Care Context Linking Status
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/care-context/status`
- **Body:**
```json
{
  "patientId": "11"
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "status": "SUCCESS",
  "careContexts": [
    {
      "referenceNumber": "OPD-2026-001",
      "display": "OPD Consultation - Dr. Sharma",
      "status": "SUCCESS"
    }
  ]
}
```
- **Mess (Purpose & Auto-Mapping):** Used by ProDoc to poll/verify final linking status (`PENDING` -> `SUCCESS` / `FAILED`) after `API 19` returned `PENDING` within the 2s wait window. **Auto-mapped by Python server:** `transactionId` / `abdm_request_id` is auto-resolved from MySQL `abha_care_contexts` using `patientId`.
- **Python -> ABDM Upstream API Hit:** None *(Reads live callback-updated status from MySQL `abha_care_contexts`)*

---

#### API 21 - List Linked Care Contexts
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/patients/care-contexts`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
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
  ]
}
```
- **Mess (Purpose & Auto-Mapping):** Lists all care contexts registered in ProDoc/ABDM for a patient (`abha_care_contexts`). **Auto-mapped by Python server:** Queries MySQL directly by `patientId`.
- **Python -> ABDM Upstream API Hit:** None *(Local MySQL query against `abha_care_contexts`)*

---

#### API 22 - User-Initiated Linking: Discover Care Contexts *(ABDM -> Python Webhook)*
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/v3/hip/patient/care-context/discover`
- **Body:** *(Sent by ABDM Gateway with header `REQUEST-ID: <uuid>` when patient searches our hospital in ABHA app)*
```json
{
  "transactionId": "txn-disc-001",
  "patient": {
    "id": "user@sbx",
    "verifiedIdentifiers": [
      {
        "type": "MOBILE",
        "value": "+91-9876543210"
      }
    ]
  }
}
```
- **Res:**
```json
{
  "status": "DISCOVERED",
  "transactionId": "txn-disc-001"
}
```
- **Mess (Purpose & Auto-Mapping):** Handles patient-initiated record discovery from the ABHA PHR app. Python searches MySQL (`abha_patient_mapping` + `abha_care_contexts`) by `abhaAddress`, `MOBILE`, or `ABHANumber` and responds back to ABDM with matched care contexts (or an ABDM `not found` error if unmatched).
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/user-initiated-linking/v3/patient/care-context/on-discover`

---

#### API 23 - User-Initiated Linking: Init *(ABDM -> Python Webhook)*
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/v3/hip/link/care-context/init`
- **Body:** *(Sent by ABDM Gateway with header `REQUEST-ID: <uuid>`)*
```json
{
  "transactionId": "txn-disc-001",
  "patient": {
    "id": "user@sbx",
    "referenceNumber": "11",
    "careContexts": [
      {
        "referenceNumber": "OPD-2026-001"
      }
    ]
  }
}
```
- **Res:**
```json
{
  "status": "OTP_SENT",
  "linkRefNumber": "LREF-11223344"
}
```
- **Mess (Purpose & Auto-Mapping):** Part 2 of patient-initiated linking from ABHA app. Python generates an OTP challenge + `linkRefNumber`, stores the link session in DB/RAM (`HIP_UIL_*`), and acknowledges ABDM via `on-init`.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/user-initiated-linking/v3/link/care-context/on-init`

---

#### API 24 - User-Initiated Linking: Confirm *(ABDM -> Python Webhook)*
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/v3/hip/link/care-context/confirm`
- **Body:** *(Sent by ABDM Gateway with header `REQUEST-ID: <uuid>`)*
```json
{
  "confirmation": {
    "linkRefNumber": "LREF-11223344",
    "token": "123456"
  }
}
```
- **Res:**
```json
{
  "status": "LINKED"
}
```
- **Mess (Purpose & Auto-Mapping):** Finalizes user-initiated care context linking once the patient submits the OTP in their ABHA app. Python validates `linkRefNumber` + OTP, marks those contexts linked in MySQL, and sends `on-confirm` to ABDM.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/user-initiated-linking/v3/link/care-context/on-confirm`

---

#### API 25 - HIP SMS Deep-Link Notify
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/sms/notify`
- **Body:**
```json
{
  "phoneNo": "+91-9876543210"
}
```
- **Res:**
```json
{
  "success": true,
  "http_status": 202
}
```
- **Mess (Purpose & Auto-Mapping):** Triggers ABDM to send a deep-link SMS to a patient's phone so they can view/link hospital care contexts in their PHR app. **Auto-mapped by Python server:** `hipId` (`config.HIP_ID`) and `receiver` metadata are automatically populated from `.env`.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/hip/v3/link/patient/links/sms/notify2`

---

### Milestone 3: HIU Consent Management & End-to-End Health Data Transfer

#### API 26 - HIU: Initiate Consent Request
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/consent/init`
- **Body:**
```json
{
  "patientId": 11,
  "patientAbhaAddress": "user@sbx",
  "hiTypes": [
    "OPConsultation",
    "DiagnosticReport",
    "Prescription"
  ],
  "fromDate": "2026-01-01T00:00:00.000Z",
  "toDate": "2026-12-09T23:59:59.000Z",
  "dataEraseAt": "2027-01-10T23:59:59.000Z"
}
```
- **Res:**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "patientAbhaAddress": "user@sbx",
  "dateRange": {
    "from": "2026-01-01T00:00:00.000Z",
    "to": "2026-12-09T23:59:59.000Z"
  },
  "dataEraseAt": "2027-01-10T23:59:59.000Z",
  "purpose": {
    "text": "Care Management",
    "code": "CAREMGT",
    "refUri": "https://dev.abdm.gov.in"
  },
  "hiTypes": [
    "OPConsultation",
    "DiagnosticReport",
    "Prescription"
  ],
  "message": "Consent request submitted successfully for user@sbx"
}
```
- **Mess (Purpose & Auto-Mapping):** Initiates a consent request from our hospital (acting as HIU) to fetch a patient's historical medical records from external HIPs within `fromDate`..`toDate` until `dataEraseAt`. **Auto-mapped by Python server:** `patientAbhaAddress` (if omitted) is auto-resolved from `abha_patient_mapping` by `patientId`, `hiu.id`, `requester.name`, `requester.identifier`, and `purpose` (`CAREMGT`) are injected from `.env`, future `toDate` is clamped safely for ABDM rules, and `consentRequestId` is generated and saved to MySQL `abha_consent_requests`.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/consent/v3/request/init` *(Async approval callback arrives on `/api/v3/consent/request/hiu/notify`)*

---

#### API 27 - HIU: Check Consent Status
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/consent/status`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "status": "GRANTED",
  "consentArtefactIds": [
    "artefact-9988-7766"
  ],
  "message": "Consent status retrieved successfully"
}
```
- **Mess (Purpose & Auto-Mapping):** Checks whether the patient approved (`GRANTED`), denied (`DENIED`), or has not yet acted (`REQUESTED`) on the consent request in their ABHA app. **Auto-mapped by Python server:** `consentRequestId` is automatically resolved from the latest row in MySQL `abha_consent_requests` for `patientId` (prioritizing `GRANTED` requests).
- **Python -> ABDM Upstream API Hit:** None *(Reads webhook-updated status from MySQL `abha_consent_requests`)*

---

#### API 28 - HIU: Fetch Consent Artefact Details
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/consent/artefact`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "consentArtefactId": "artefact-9988-7766",
  "consentArtefact": {
    "status": "GRANTED",
    "hiTypes": [
      "OPConsultation",
      "DiagnosticReport",
      "Prescription"
    ],
    "dateRange": {
      "from": "2026-01-01T00:00:00.000Z",
      "to": "2026-12-09T23:59:59.000Z"
    }
  },
  "message": "Consent artefact retrieved successfully"
}
```
- **Mess (Purpose & Auto-Mapping):** Retrieves the approved consent artefact scope (`hiTypes`, `dateRange`) once `API 27` reports `GRANTED`. **Auto-mapped by Python server:** `consentArtefactId` is auto-resolved from the patient's latest `GRANTED` consent row in MySQL `abha_consent_requests`.
- **Python -> ABDM Upstream API Hit:** None *(Reads stored artefact details from MySQL `abha_consent_requests`, updated via ABDM `consent/on-fetch` callback)*

---

#### API 29 - HIU: Request Health Information (Fidelius Keygen)
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/health-information/request`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "dataPushUrl": "https://<PUBLIC_TUNNEL_HOST>/api/abdm/hiu/data/push",
  "gatewayStatus": "HTTP_202",
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519"
  },
  "message": "Health information request submitted successfully with Fidelius key material"
}
```
- **Mess (Purpose & Auto-Mapping):** Triggers health data transfer from the source HIP by sending our HIU's ephemeral Curve25519 public key and `dataPushUrl` to ABDM Gateway. **Auto-mapped & auto-generated by Python server:** `consentArtefactId`, consent `dateRange`, active HTTPS `dataPushUrl` (auto-detected from live Ngrok), and Fidelius Curve25519 keypair + 32-byte nonce (`_save_hiu_fidelius_keys`) are all handled automatically from `patientId`. When ABDM's `on-request` callback returns ABDM's official `transactionId`, Python automatically rekeys the transfer and Fidelius keys in MySQL (`rekey_health_information_transfer`).
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/data-flow/v3/health-information/request` *(Callback: `POST /api/v3/hiu/health-information/on-request`)*

---

#### API 30 - HIP Flow 1: Consent HIP `on-notify`
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/consent/on-notify`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "patientId": "11",
  "gatewayStatus": "HTTP_202",
  "message": "Consent notification acknowledged successfully to ABDM Gateway"
}
```
- **Mess (Purpose & Auto-Mapping):** When our hospital acts as a **HIP** (source provider) sharing records, ABDM notifies us of granted consent (`/api/v3/consent/request/hip/notify`) and expects an `on-notify` acknowledgement. **Auto-mapped by Python server:** `consentId` and `requestId` are automatically resolved from MySQL (`abha_consent_requests` / `HIP_CONSENT_PAT:{patientId}`) using `patientId` alone.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/consent/v3/request/hip/on-notify`

---

#### API 31 - HIP Flow 2: Health Information `on-request`
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/health-information/on-request`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "gatewayStatus": "HTTP_202",
  "message": "Health information request acknowledged successfully to ABDM Gateway"
}
```
- **Mess (Purpose & Auto-Mapping):** Acknowledges ABDM's health data pull request as a HIP (`sessionStatus: ACKNOWLEDGED`). **Auto-mapped by Python server:** `transactionId`, `requestId`, remote HIU `dataPushUrl`, and remote HIU Fidelius `keyMaterial` are automatically saved/resolved in MySQL via `patientId`.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/data-flow/v3/health-information/hip/on-request`

---

#### API 32 - HIP Flow 3: Encrypt & Push FHIR R4 Bundle to `dataPushUrl`
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/data/push-send`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "status": "COMPLETED",
  "deliveryStatus": "DELIVERED_IN_PROCESS",
  "recordsPushed": 1
}
```
- **Mess (Purpose & Auto-Mapping):** Packages the patient's clinical records from MySQL (`abha_health_records` / `abha_care_contexts`) into valid HL7 FHIR R4 Document Bundles (`fhir_builder.py`), encrypts them with AES-256-GCM + ECDH using the HIU's public key (`crypto_fidelius.py`), and HTTP POSTs the encrypted bundle to the HIU's `dataPushUrl`. **Auto-mapped by Python server:** `transactionId`, clinical records, remote `dataPushUrl`, and Fidelius `keyMaterial` are resolved strictly by `patientId` from MySQL.
- **Python -> ABDM / External HIU API Hit:** `POST <HIU_dataPushUrl>` *(direct encrypted payload push to requesting HIU)*

---

#### API 33 - HIP Flow 4: Notify ABDM Gateway Data Transfer Done
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hip/health-information/notify`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "status": "TRANSFERRED",
  "gatewayStatus": "HTTP_202",
  "message": "HIP data flow notification sent successfully to ABDM Gateway"
}
```
- **Mess (Purpose & Auto-Mapping):** Final HIP step notifying ABDM Gateway (`sessionStatus: TRANSFERRED`, `hiStatus: DELIVERED`) after encrypted records are pushed in `API 32`. **Auto-mapped by Python server:** `transactionId`, `consentId`, and `statusResponses` (list of delivered `careContextReference` entries) are automatically built from MySQL (`abha_health_information_transfers`, `abha_health_records`, `abha_care_contexts`) by `patientId`.
- **Python -> ABDM Upstream API Hit:** `POST https://dev.abdm.gov.in/api/hiecm/data-flow/v3/health-information/notify`

---

#### API 34 - HIU Data Push Receiver *(Remote HIP -> Python Webhook)*
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/data/push`
- **Body:** *(Sent automatically by remote HIP to our `dataPushUrl`)*
```json
{
  "pageNumber": 0,
  "pageCount": 1,
  "transactionId": "<TRANSFER_TXN_UUID>",
  "entries": [
    {
      "content": "BASE64_ENCRYPTED_OR_PLAIN_FHIR",
      "media": "application/fhir+json",
      "careContextReference": "OPD-2026-001"
    }
  ],
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {
      "expiry": "2026-12-11T12:00:00Z",
      "parameters": "Curve25519/32byte random key",
      "keyValue": "BASE64_HIP_PUBLIC_KEY"
    },
    "nonce": "BASE64_HIP_NONCE"
  }
}
```
- **Res:**
```json
{
  "status": "OK",
  "patientId": "11",
  "transferStatus": "COMPLETED",
  "recordsReceived": 1
}
```
- **Mess (Purpose & Strict Transaction Matching):** Receives encrypted FHIR bundles pushed by an external HIP strictly for the matching `transactionId` (no `patientId` fallback), automatically looks up our stored HIU Fidelius private key + nonce from MySQL (`_resolve_hiu_fidelius_keys`), decrypts every entry, saves decrypted records in MySQL `abha_health_records`, and marks the transfer and linked HIU consent row `COMPLETED` (requires > 0 saved records).
- **Python -> ABDM Upstream API Hit:** None *(Inbound receiver at HIU `dataPushUrl`; updates local MySQL tables)*

---

#### API 35 - HIU: Check Health Transfer Status
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/health-information/status`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "status": "COMPLETED",
  "recordCount": 1,
  "message": "Health information transfer status retrieved successfully"
}
```
- **Mess (Purpose & Auto-Mapping):** Used by ProDoc to check if the requested external medical records have finished arriving (`REQUESTED` -> `COMPLETED` / `FAILED`) before rendering them. **Auto-mapped by Python server:** Only `patientId` is sent; Python automatically resolves the latest `transactionId` from MySQL `abha_health_information_transfers` (`WHERE PatientId = ? ORDER BY CreatedDate DESC LIMIT 1`).
- **Python -> ABDM Upstream API Hit:** None *(Reads live status from MySQL `abha_health_information_transfers`)*

---

#### API 36 - HIU: List Decrypted Health Records
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/hiu/patients/records`
- **Body:**
```json
{
  "patientId": 11
}
```
- **Res:**
```json
{
  "success": true,
  "patientId": 11,
  "status": "COMPLETED",
  "totalRecords": 1,
  "records": [
    {
      "recordId": "REC-OPD-2026-001",
      "hiType": "OPConsultation",
      "careContextReference": "OPD-2026-001"
    }
  ],
  "message": "Health records retrieved successfully"
}
```
- **Mess (Purpose & Auto-Mapping):** Returns decrypted FHIR/clinical records for display inside ProDoc's patient history view (enforces `status == COMPLETED` before releasing records). **Auto-mapped by Python server:** `transactionId` is automatically resolved from the patient's latest transfer in MySQL `abha_health_information_transfers` using `patientId`.
- **Python -> ABDM Upstream API Hit:** None *(Queries decrypted records stored in MySQL `abha_health_records`)*

---

### Operational Monitoring & Inbox

#### API 37 - Get Live ABDM Inbox JSON
- **URL:** `GET http://<MIDDLEWARE_HOST>:8000/api/abdm/notifications/inbox`
- **Body:** `None (GET request)`
- **Res:**
```json
{
  "summary": {
    "totalPending": 0,
    "totalFailed": 0,
    "totalPendingWarnings": 0,
    "totalErrors": 0,
    "totalCompleted": 5,
    "totalReceivedCallbacks": 2,
    "timestamp": "2026-12-10T07:50:00+00:00"
  },
  "pendingRequests": [],
  "failedRequests": [],
  "completedRequests": [],
  "incomingWebhookFeed": []
}
```
- **Mess (Purpose & Auto-Mapping):** Powers the ProDoc/QA live monitoring screen (`/inbox`) showing every pending callback, ABDM error vs technical/proxy error, completed linking/transfer event, and raw webhook feed from MySQL.
- **Python -> ABDM Upstream API Hit:** None *(Aggregates MySQL `abha_care_contexts`, `abha_consent_requests`, `abha_health_information_transfers`, `abha_api_logs`, and webhook feed)*

---

#### API 38 - Clear Live ABDM Inbox
- **URL:** `POST http://<MIDDLEWARE_HOST>:8000/api/abdm/inbox/clear`
- **Body:**
```json
{}
```
- **Res:**
```json
{
  "success": true,
  "cleared": true,
  "minLogId": 120,
  "minCareContextId": 45
}
```
- **Mess (Purpose & Auto-Mapping):** Sets a non-destructive high-water mark in MySQL (`abha_tokens` `SYSTEM_STATE`) so the `/inbox` UI clears older test entries while preserving complete historical audit records in MySQL tables.
- **Python -> ABDM Upstream API Hit:** None *(Updates `min_log_id` and `min_care_context_id` in MySQL)*
