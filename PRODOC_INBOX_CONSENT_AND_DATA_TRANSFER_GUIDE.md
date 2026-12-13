# ProDoc ABDM Inbox, Consent Init & Data Transfer Technical Guide

> **Scope:** Complete developer & integration guide covering how **Consent Init (`POST /api/abdm/hiu/consent/init`)**, the **ABDM Notification Center (`/inbox`)**, **lifecycle status progression (`FlowStep` / `FlowStatus`)**, **Data Transfer APIs (HIP & HIU)**, and the **MySQL Database Tables** work together in the current ProDoc ABDM Python Middleware.
>
> **Security Note:** All examples use placeholders (`{{PATIENT_ID}}`, `{{ABHA_ADDRESS}}`, `{{CONSENT_REQ_UUID}}`, `{{TXN_UUID}}`). Add `X-API-Key: {{PRODOC_API_KEY}}` header on ProDoc endpoints only if `PRODOC_API_KEY` is configured in `.env`.

---

## 1. How the Inbox (`/inbox`) Works

The Inbox UI (`GET /inbox`, implemented in `routes_inbox.py` and mounted when `ENABLE_INBOX_ROUTES=1`) is an event-driven monitoring & action console that polls `GET /api/abdm/notifications/inbox` every `INBOX_REFRESH_INTERVAL_MS` (`5000ms` by default).

### 1.1 Five Tabs & Strict Role Separation (`routes_inbox.py:1315-1350`)
1. **`Pending (HIU)` (`pendingRequests` filtered to `direction != "HIP"`):** Shows outbound HIU consent requests waiting for citizen approval or mid-chain data arrival (`HIU_CONSENT_INIT` -> `HIU_HI_REQUESTED`), plus any pending `CARE_CONTEXT_LINKING` / orphan `HEALTH_DATA_TRANSFER` items. Never shows a `Process` button; shows **`↻ Resume HIU`** (`canResumeHiu`) only if the HIU chain failed/stalled before requesting health info.
2. **`HIP Data Transfers` (`hipTransferRequests`):** Shows **all** `Direction = 'HIP'` rows (`hip-<consentId>`). When ABDM sends `/api/v3/hip/health-information/request` with `dataPushUrl`, the card displays **`▶ Process`** (`action === "PROCESS"`). Once completed (`Transfer notified`), the `▶ Process` button disappears and the card turns green (and also appears under `Completed / Granted`).
3. **`Failed / Errors` (`failedRequests`):** Separates failures cleanly into **`ABDM_ERROR`** (ABDM Gateway rejections/callbacks) vs **`TECHNICAL_ERROR`** (network, proxy, encryption, missing DB state).
4. **`Live Webhook Data Feed` (`incomingWebhookFeed`):** Shows raw inbound ABDM callbacks & outbound gateway activity logged in `abha_api_logs` (after `minLogId`).
5. **`Completed / Granted` (`completedRequests`):** Holds completed `HIU` rows (`Health information received` -> displays **`👁️ VIEW`** button), terminal citizen consent decisions (`DENIED`, `REVOKED`, `EXPIRED`), completed `HIP` rows (`Transfer notified`), and linked care contexts.

### 1.2 UI Button -> API Mapping (`routes_inbox.py:1455-1750`)
| UI Action | API Called | Request Body |
|---|---|---|
| Auto-refresh / Manual Refresh | `GET /api/abdm/notifications/inbox` | None (`GET`) |
| Click **Clear Inbox** | `POST /api/abdm/inbox/clear` | `{}` |
| Click **`↻ Resume HIU`** (`canResumeHiu`) | `POST /api/abdm/hiu/flow/auto` | `{"consentRequestId": "...", "patientId": "...", "forceRetry": false}` |
| Click **`▶ Process`** (HIP row) | `POST /api/abdm/hip/flow/process` | `{"consentRequestId": "...", "consentId": "...", "patientId": "...", "transactionId": "..."}` |
| Click **`👁️ VIEW`** (HIU Completed) | `POST /api/abdm/hiu/flow/view` | `{"consentRequestId": "...", "patientId": "...", "transactionId": "..."}` |
| Open `/hip-transfer` Console | `GET /api/abdm/hip/requests` & `POST /api/abdm/hip/transfer/execute` | `{"patientId": "...", "consentId": "...", "transactionId": "..."}` |

> **Concurrency Guard in UI:** If `/hiu/flow/auto` or `/hip/flow/process` returns `"alreadyRunning": true`, `/inbox` shows **`In progress...`** (disabling double-clicks) instead of throwing an error alert (`routes_inbox.py:1564, 1593`).

---

## 2. End-to-End Call Sequence (Consent Init -> Inbox -> Data Transfer)

```mermaid
sequenceDiagram
    participant ProDoc as ProDoc / Postman / Inbox UI
    participant Py as FastAPI Middleware
    participant DB as MySQL (abdm)
    participant ABDM as ABDM Gateway
    participant App as Patient ABHA App

    ProDoc->>Py: 1. POST /api/abdm/hiu/consent/init
    Py->>DB: Save HIU row (REQUESTED / HIU_CONSENT_INIT)
    Py->>ABDM: POST /api/hiecm/consent/v3/request/init (202)
    App->>ABDM: Patient Approves Consent (GRANTED)

    par HIU Notification & Automatic Chain A1
        ABDM->>Py: 2a. POST /api/v3/hiu/consent/request/notify
        Py->>DB: update_consent_status(GRANTED, artefacts) -> HIU_CONSENT_GRANTED
        Py->>Py: Background Spawn A1: run_hiu_auto_flow()
        Py->>DB: claim_consent_flow_lock()
        Py->>Py: Step 1: post_consent_request_status -> HIU_CONSENT_STATUS
        Py->>Py: Step 2: post_consent_artefact -> HIU_CONSENT_ARTEFACT
        Py->>ABDM: Step 3: POST /api/hiecm/data-flow/v3/health-information/request
        Py->>DB: Save HIU Curve25519 keys + provisional transfer (HIU_HI_REQUESTED)
        ABDM->>Py: 3. POST /api/v3/hiu/health-information/on-request
        Py->>DB: rekey_health_information_transfer(reqId -> abdm_txnId)
    and HIP Notification (Separate HIP Row)
        ABDM->>Py: 2b. POST /api/v3/consent/request/hip/notify
        Py->>DB: upsert_hip_consent_row(hip-<consentId>) -> HIP_CONSENT_RECEIVED
        Py->>ABDM: POST /api/hiecm/consent/v3/request/hip/on-notify -> HIP_ON_NOTIFY
        ABDM->>Py: 4. POST /api/v3/hip/health-information/request (dataPushUrl + HIU keyMaterial)
        Py->>DB: Save transfer & HIU pubKey/nonce -> HIP_HI_REQUESTED
        Py->>ABDM: POST /api/hiecm/data-flow/v3/health-information/hip/on-request -> HIP_ON_REQUEST
    end

    ProDoc->>Py: 5. User clicks Process -> POST /api/abdm/hip/flow/process (A2)
    Py->>Py: Skip already-ACKed Steps 1 & 2 -> Build FHIR + Fidelius Encrypt
    Py->>Py: 6. Push to dataPushUrl -> POST /api/abdm/hiu/data/push
    Py->>DB: HIU decrypts, saves abha_health_records, marks HIU row COMPLETED
    Py->>ABDM: 7. POST /api/hiecm/data-flow/v3/health-information/notify -> HIP_NOTIFIED

    ProDoc->>Py: 8. User clicks VIEW -> POST /api/abdm/hiu/flow/view (A3)
    Py-->>ProDoc: Returns patientSummary + doctor-readable records + raw FHIR
```

---

## 3. How Status & Step Lifecycle Is Updated

All consent tracking lives in `abha_consent_requests`, updated monotonically through `store.update_consent_flow_state()` (`store.py:1268-1363`), `store.update_consent_status()` (`store.py:1866-1941`), `store.upsert_hip_consent_row()` (`store.py:1398-1514`), and `store.record_hiu_data_received_on_consent()` (`store.py:1517-1549`).

### 3.1 Monotonic Step Order (`abdm_constants.py:66-94`)
`update_consent_flow_state()` rejects backward step updates (`FLOW_STEP_ORDER[new] < FLOW_STEP_ORDER[current]`) unless `force=True`, `FAILED:*`, or `PATIENT_DECISION`. `_merge_completed_steps()` (`store.py:1091-1132`) preserves existing step timestamps in `CompletedStepsJson` so manual retries or late callbacks never overwrite original arrival times.

| Order | `FlowStep` | `FlowStatus` (Inbox Badge Text) | `Direction` | Updated By |
|---|---|---|---|---|
| `10` | `HIU_CONSENT_INIT` | `Requested to Patient` | `HIU` | `initiate_consent_request` (`POST /consent/init`) |
| `20` | `HIU_CONSENT_GRANTED` | `Patient approved consent` | `HIU` | `webhook_reader.process_callback` -> `update_consent_status` |
| `30` | `HIU_CONSENT_STATUS` | `Consent status checked` | `HIU` | `abdm_flows.run_hiu_auto_flow` Step 1 |
| `40` | `HIU_CONSENT_ARTEFACT` | `Consent artefact loaded` | `HIU` | `abdm_flows.run_hiu_auto_flow` Step 2 |
| `50` | `HIU_HI_REQUESTED` | `Health info requested` | `HIU` | `request_health_information` & `run_hiu_auto_flow` Step 3 |
| `55` | `HIP_CONSENT_RECEIVED` | `Consent notified to HIP` | `HIP` | `upsert_hip_consent_row` (`hip/notify` webhook) |
| `60` | `HIP_ON_NOTIFY` | `HIP notified` | `HIP` | `hip_consent_on_notify` (webhook ACK or A2 Step 1) |
| `65` | `HIP_HI_REQUESTED` | `HI request received` | `HIP` | `hip_health_information_on_request` (webhook arrival) |
| `70` | `HIP_ON_REQUEST` | `HIP acknowledged request` | `HIP` | `hip_health_information_on_request` (webhook ACK or A2 Step 2) |
| `80` | `HIP_DATA_PUSHED` | `Data pushed` | `HIP` | `run_hip_process_flow` Step 3 (`calling_data_push_url`) |
| `90` | `HIP_NOTIFIED` | `Transfer notified` | `HIP` | `run_hip_process_flow` Step 4 (`hip_data_flow_notification`) |
| `100` | `COMPLETED` | `Health information received` | `HIU` | `receive_data_push` & `run_hiu_view_flow` (`record_hiu_data_received_on_consent`) |
| Override | `PATIENT_DECISION` | `Consent Denied by Patient` / `Consent Revoked` / `Consent Expired` | `HIU` | `update_consent_status` (`DENIED`/`REVOKED`/`EXPIRED`) |
| Override | `FAILED:<STEP>` | `FAILED (<STEP>)` | `HIU` / `HIP` | `save_consent_error` (with `ErrorSource`, `ErrorCode`, `ErrorMessage`) |

### 3.2 Atomic DB Locking & Deadlock-Safe Rekeying
- **Flow Lock (`claim_consent_flow_lock`, `store.py:1553-1628`):** Uses a single atomic MySQL `UPDATE` checking `FlowLockedAt < DATE_SUB(UTC_TIMESTAMP(), INTERVAL 300 SECOND)` with `CLIENT.FOUND_ROWS`, refreshed after every step (`refresh_consent_flow_lock`) and owner-checked on release (`WHERE ConsentRequestId=%s AND FlowLockedBy=%s`).
- **Transaction Rekeying (`rekey_health_information_transfer`, `store.py:2163-2364`):** Locks provisional (`req_id`) and target (`abdm_tid`) transfer rows (`SELECT ... FOR UPDATE`), merges existing HIP push URL/date fields without losing data if HIP arrived first, copies `HIU_KEY:*` in `abha_otp_sessions`, updates `abha_consent_requests.TransactionId` (`HIU`/`BOTH`) and `abha_health_records`, and retries up to `3` times on MySQL deadlocks (`1213`/`1205`).
- **Periodic Stale HIU Recovery (`abdm_flows.py:72-131`):** Runs every `120s` for `GRANTED` `HIU` rows stuck at `HIU_CONSENT_GRANTED`, `HIU_CONSENT_STATUS`, or `HIU_CONSENT_ARTEFACT` older than `60s` (up to `5` attempts before marking `FAILED:SWEEP_EXHAUSTED`).

---

## 4. All API Calls: Consent Init, Inbox, Webhooks & Data Transfer

### 4.1 Consent Init & HIU Consent Calls

#### API 1 - HIU Initiate Consent Request
- **URL:** `POST http://localhost:8000/api/abdm/hiu/consent/init`
- **External ABDM Call:** `POST {{ABDM_BASE_URL}}/api/hiecm/consent/v3/request/init`
- **Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "patientAbhaAddress": "{{ABHA_ADDRESS}}",
  "purpose": "CAREMGT",
  "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
  "fromDate": "2025-12-13T00:00:00.000Z",
  "toDate": "2026-12-13T23:59:59.000Z",
  "dataEraseAt": "2027-01-12T23:59:59.000Z",
  "accessMode": "VIEW"
}
```
*(If only `patientId` is sent, Python resolves `patientAbhaAddress` from `abha_patient_mapping`; future `toDate` is clamped to `now - 1m` UTC.)*
- **Response (`200 OK`):**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 11,
  "patientAbhaAddress": "{{ABHA_ADDRESS}}",
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "dateRange": {
    "from": "2025-12-13T00:00:00.000Z",
    "to": "2026-12-13T06:00:00.000Z"
  },
  "dataEraseAt": "2027-01-12T23:59:59.000Z",
  "purpose": {"text": "Care Management", "code": "CAREMGT", "refUri": "{{ABDM_BASE_URL}}"},
  "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
  "message": "Consent request submitted successfully for {{ABHA_ADDRESS}}"
}
```
- **Error Response (`400 Bad Request` / `success: false`):** Empty `hiTypes`, unresolvable `patientAbhaAddress`, `fromDate > toDate`, or gateway rejection (`errorSource: "ABDM_ERROR"`).

#### API 2 - HIU Consent Status (Individual / A1 Step 1)
- **URL:** `POST http://localhost:8000/api/abdm/hiu/consent/status`
- **Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentRequestId": "{{OPTIONAL_CONSENT_REQ_UUID}}"
}
```
- **Response (`200 OK`):**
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

#### API 3 - HIU Consent Artefact (Individual / A1 Step 2)
- **URL:** `POST http://localhost:8000/api/abdm/hiu/consent/artefact`
- **Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentArtefactId": "{{OPTIONAL_ARTEFACT_UUID}}"
}
```
- **Response (`200 OK`):**
```json
{
  "success": true,
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "consentArtefact": {
    "status": "GRANTED",
    "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
    "dateRange": {"from": "2025-12-13T00:00:00.000Z", "to": "2026-12-13T06:00:00.000Z"}
  },
  "message": "Consent artefact retrieved successfully"
}
```

#### API 4 - HIU Request Health Information (Individual / A1 Step 3)
- **URL:** `POST http://localhost:8000/api/abdm/hiu/health-information/request`
- **External ABDM Call:** `POST {{ABDM_BASE_URL}}/api/hiecm/data-flow/v3/health-information/request`
- **Body:**
```json
{
  "patientId": "{{PATIENT_ID}}",
  "consentArtefactId": "{{OPTIONAL_ARTEFACT_UUID}}"
}
```
*(Auto-resolves `consentArtefactId`, `dateRange` from DB, and `dataPushUrl` from active ngrok HTTPS tunnel; generates HIU Curve25519 keypair + 32B nonce.)*
- **Response (`200 OK`):**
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

#### API 5 - HIU Manual Auto-Chain Trigger / Resume (`A1` Orchestrator)
- **URL:** `POST http://localhost:8000/api/abdm/hiu/flow/auto`
- **Body:**
```json
{
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "patientId": "{{PATIENT_ID}}",
  "forceRetry": false
}
```
- **Response (`200 OK`):**
```json
{
  "flow": "hiu_auto",
  "success": true,
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "consentArtefactId": "{{ARTEFACT_UUID}}",
  "patientId": "11",
  "transactionId": "{{TXN_UUID}}",
  "steps": [
    {"name": "HIU_CONSENT_STATUS", "label": "Consent status checked", "status": "COMPLETED", "durationMs": 12},
    {"name": "HIU_CONSENT_ARTEFACT", "label": "Consent artefact loaded", "status": "COMPLETED", "durationMs": 8},
    {"name": "HIU_HI_REQUESTED", "label": "Health info requested", "status": "COMPLETED", "durationMs": 640}
  ],
  "overallStatus": "COMPLETED",
  "message": "HIU consent flow completed cleanly."
}
```

---

### 4.2 Inbound ABDM Webhooks (Gateway -> Python)

#### API 6 - HIU Consent Notification Webhook (Triggers `A1` Automatically)
- **URL:** `POST http://localhost:8000/api/v3/hiu/consent/request/notify`
- **Body (from ABDM Gateway):**
```json
{
  "notification": {
    "consentRequestId": "{{CONSENT_REQ_UUID}}",
    "status": "GRANTED",
    "consentArtefacts": [{"id": "{{ARTEFACT_UUID}}"}]
  },
  "response": {"requestId": "{{REQ_UUID}}"}
}
```
- **Response (`200 OK`):**
```json
{
  "status": "ACK",
  "confirmation": "I have received this message",
  "request_id": "{{REQ_UUID}}",
  "matched_request": "Consent Init (...)",
  "has_link_token": false,
  "received_at": "2026-12-13T06:00:05.000Z"
}
```

#### API 7 - HIU Health Information On-Request Webhook (Rekeys `TransactionId`)
- **URL:** `POST http://localhost:8000/api/v3/hiu/health-information/on-request`
- **Body (from ABDM Gateway):**
```json
{
  "hiRequest": {"transactionId": "{{ABDM_TXN_UUID}}", "sessionStatus": "ACKNOWLEDGED"},
  "response": {"requestId": "{{REQ_UUID}}"}
}
```
- **Response (`200 OK`):**
```json
{
  "status": "ACK",
  "transactionId": "{{ABDM_TXN_UUID}}",
  "requestId": "{{REQ_UUID}}"
}
```

#### API 8 - HIP Consent Notify Webhook (Creates `hip-<consentId>` Row & ACKs)
- **URL:** `POST http://localhost:8000/api/v3/consent/request/hip/notify`
- **External ABDM Call:** `POST {{ABDM_BASE_URL}}/api/hiecm/consent/v3/request/hip/on-notify`
- **Body (from ABDM Gateway):**
```json
{
  "notification": {
    "consentId": "{{ARTEFACT_UUID}}",
    "consentRequestId": "{{CONSENT_REQ_UUID}}",
    "status": "GRANTED",
    "consentDetail": {
      "consentId": "{{ARTEFACT_UUID}}",
      "patient": {"id": "{{ABHA_ADDRESS}}"},
      "hip": {"id": "{{ABDM_HIP_ID}}"},
      "careContexts": [{"patientReference": "11", "careContextReference": "OPD-2026-001"}],
      "hiTypes": ["OPConsultation"],
      "permission": {"dateRange": {"from": "2025-12-13T00:00:00.000Z", "to": "2026-12-13T06:00:00.000Z"}}
    }
  },
  "response": {"requestId": "{{REQ_UUID}}"}
}
```
- **Response (`200 OK`):**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "consentId": "{{ARTEFACT_UUID}}",
  "consentRequestId": "hip-{{ARTEFACT_UUID}}",
  "requestId": "{{REQ_UUID}}",
  "patientId": "11",
  "gatewayStatus": "HTTP_202",
  "message": "Consent notification processed"
}
```

#### API 9 - HIP Health Information Request Webhook (Stores `dataPushUrl` & `keyMaterial` & ACKs)
- **URL:** `POST http://localhost:8000/api/v3/hip/health-information/request`
- **External ABDM Call:** `POST {{ABDM_BASE_URL}}/api/hiecm/data-flow/v3/health-information/hip/on-request`
- **Body (from ABDM Gateway):**
```json
{
  "transactionId": "{{TXN_UUID}}",
  "hiRequest": {
    "transactionId": "{{TXN_UUID}}",
    "consent": {"id": "{{ARTEFACT_UUID}}"},
    "dateRange": {"from": "2025-12-13T00:00:00.000Z", "to": "2026-12-13T06:00:00.000Z"},
    "dataPushUrl": "https://your-tunnel.ngrok-free.dev/api/abdm/hiu/data/push",
    "keyMaterial": {
      "cryptoAlg": "ECDH",
      "curve": "Curve25519",
      "dhPublicKey": {"expiry": "...", "parameters": "...", "keyValue": "{{HIU_PUB_B64}}"},
      "nonce": "{{HIU_NONCE_B64}}"
    }
  },
  "response": {"requestId": "{{REQ_UUID}}"}
}
```
- **Response (`200 OK`):**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "transactionId": "{{TXN_UUID}}",
  "requestId": "{{REQ_UUID}}",
  "gatewayStatus": "HTTP_202",
  "message": "Health information request processed"
}
```

---

### 4.3 Inbox APIs

#### API 10 - Get Live Inbox Feed JSON
- **URL:** `GET http://localhost:8000/api/abdm/notifications/inbox`
- **Body:** None (`GET` request)
- **Response (`200 OK`):**
```json
{
  "summary": {
    "totalPending": 0,
    "totalPendingAll": 0,
    "totalHipTransfers": 1,
    "totalHipPending": 1,
    "totalFailed": 0,
    "totalPendingWarnings": 0,
    "totalErrors": 0,
    "totalCompleted": 1,
    "totalCompletedAll": 2,
    "totalReceivedCallbacks": 4,
    "timestamp": "2026-12-13T06:05:00.000Z"
  },
  "pendingRequests": [],
  "hipTransferRequests": [
    {
      "id": "hip-{{ARTEFACT_UUID}}",
      "consentRequestId": "hip-{{ARTEFACT_UUID}}",
      "consentId": "{{ARTEFACT_UUID}}",
      "transactionId": "{{TXN_UUID}}",
      "direction": "HIP",
      "title": "HIP Data Transfer Request",
      "patientId": "11",
      "patientName": "Patient Name",
      "abhaAddress": "{{ABHA_ADDRESS}}",
      "status": "GRANTED",
      "flowStatus": "HIP acknowledged request",
      "flowStep": "HIP_ON_REQUEST",
      "completedSteps": [],
      "action": "PROCESS",
      "isPending": true,
      "isFailed": false,
      "isCompleted": false,
      "dataPushUrl": "https://your-tunnel.ngrok-free.dev/api/abdm/hiu/data/push",
      "actionHint": "HIP acknowledged request — click Process to push encrypted hospital records"
    }
  ],
  "failedRequests": [],
  "completedRequests": [],
  "incomingWebhookFeed": []
}
```

#### API 11 - Clear Inbox Notifications
- **URL:** `POST http://localhost:8000/api/abdm/inbox/clear`
- **Body:** `{}`
- **Response (`200 OK`):**
```json
{
  "success": true,
  "cleared": true,
  "minLogId": 120,
  "minCareContextId": 30
}
```

#### API 12 - Browser HTML Consoles
- **`GET http://localhost:8000/inbox`** (alias `/api/abdm/inbox`) -> 5-tab interactive Inbox UI.
- **`GET http://localhost:8000/hip-transfer`** (alias `/api/abdm/hip-transfer`) -> 1-Click HIP Data Transfer Console.
- **`GET http://localhost:8000/api/abdm/hip/requests`** -> JSON feed powering `/hip-transfer` (`{"success": true, "count": 1, "requests": [...]}`).

---

### 4.4 Data Transfer APIs (HIP `A2`, 4 Individual HIP Steps, HIU Push Receiver & `A3` View)

#### API 13 - HIP Process Flow (`A2` — Called by Inbox `Process` Button)
- **URL:** `POST http://localhost:8000/api/abdm/hip/flow/process`
  *(1-Click Console alias: `POST http://localhost:8000/api/abdm/hip/transfer/execute`)*
- **Body:**
```json
{
  "consentRequestId": "hip-{{ARTEFACT_UUID}}",
  "consentId": "{{ARTEFACT_UUID}}",
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{TXN_UUID}}"
}
```
- **Response (`200 OK`):**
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
  "steps": [
    {"name": "HIP_ON_NOTIFY", "label": "HIP notified", "status": "SKIPPED_COMPLETED", "durationMs": 0},
    {"name": "HIP_ON_REQUEST", "label": "HIP acknowledged request", "status": "SKIPPED_COMPLETED", "durationMs": 0},
    {"name": "HIP_DATA_PUSHED", "label": "Data pushed", "status": "COMPLETED", "durationMs": 220},
    {"name": "HIP_NOTIFIED", "label": "Transfer notified", "status": "COMPLETED", "durationMs": 410}
  ],
  "overallStatus": "COMPLETED",
  "message": "Transferred 1 consented encrypted FHIR record(s) and notified ABDM Gateway."
}
```
- **Individual 4 HIP Endpoints (orchestrated inside `A2`):**
  - **Step 1 (`POST /api/abdm/hip/consent/on-notify`):** Body `{"patientId": "{{PATIENT_ID}}", "consentId": "{{ARTEFACT_UUID}}"}` -> Response `{"success": true, "status": "ACKNOWLEDGED", "consentId": "...", "gatewayStatus": "HTTP_202"}` (`400` if real `consentId`/`requestId` missing).
  - **Step 2 (`POST /api/abdm/hip/health-information/on-request`):** Body `{"patientId": "{{PATIENT_ID}}", "transactionId": "{{TXN_UUID}}"}` -> Response `{"success": true, "status": "ACKNOWLEDGED", "transactionId": "...", "gatewayStatus": "HTTP_202"}` (`400` if real `transactionId`/`requestId` missing).
  - **Step 3 (`POST /api/abdm/hip/data/push-send` or `/api/abdm/hip/data-transfer/send`):** Body `{"patientId": "{{PATIENT_ID}}", "consentId": "{{ARTEFACT_UUID}}", "transactionId": "{{TXN_UUID}}"}` -> Builds FHIR Bundles, Fidelius-encrypts, pushes to `dataPushUrl`, returns `{"success": true, "status": "COMPLETED", "recordsPushed": 1, "deliveryStatus": "DELIVERED_IN_PROCESS"}` (`400` if `FIDELIUS_KEY_MISSING` or no consented records).
  - **Step 4 (`POST /api/abdm/hip/health-information/notify`):** Body `{"patientId": "{{PATIENT_ID}}", "consentId": "{{ARTEFACT_UUID}}", "transactionId": "{{TXN_UUID}}"}` -> Sends `/api/hiecm/data-flow/v3/health-information/notify`, returns `{"success": true, "status": "TRANSFERRED", "gatewayStatus": "HTTP_202"}`.

#### API 14 - HIU Receive Encrypted Data Push
- **URL:** `POST http://localhost:8000/api/abdm/hiu/data/push`
- **Body (from HIP):**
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
- **Response (`200 OK`):**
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
- **Errors:** `400` (missing `transactionId`), `404` (unknown `transactionId`), `422` (`FIDELIUS_DECRYPT_FAILED` or `NO_RECORDS_STORED`).

#### API 15 - HIU View Flow (`A3` — Called by Inbox `VIEW` Button)
- **URL:** `POST http://localhost:8000/api/abdm/hiu/flow/view`
  *(Individual underlying endpoints: `POST /api/abdm/hiu/health-information/status` & `POST /api/abdm/hiu/patients/records`)*
- **Body:**
```json
{
  "consentRequestId": "{{CONSENT_REQ_UUID}}",
  "patientId": "{{PATIENT_ID}}",
  "transactionId": "{{TXN_UUID}}"
}
```
- **Response (`200 OK`):**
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
  "records": [
    {
      "recordId": "REC-12345",
      "hiType": "OPConsultation",
      "readable": {
        "title": "OP Consultation Record",
        "dateDisplay": "13-Dec-2026",
        "doctor": "Dr. Sharma",
        "facility": "{{FACILITY_NAME}}",
        "sections": {"chiefComplaints": ["Viral Fever"], "adviceAndFollowUp": ["Rest and hydration"]},
        "medications": [{"drug": "Paracetamol 500mg", "dose": "-", "frequency": "-", "duration": "-"}],
        "labs": []
      },
      "data": {"careContextReference": "OPD-2026-001", "fhirBundle": {}}
    }
  ],
  "steps": [
    {"name": "HIU_HI_STATUS", "label": "Health info transfer status", "status": "COMPLETED", "durationMs": 5},
    {"name": "HIU_PATIENTS_RECORDS", "label": "Received health records fetched", "status": "COMPLETED", "durationMs": 14}
  ],
  "overallStatus": "COMPLETED",
  "message": "Health records retrieved successfully"
}
```

---

## 5. Database Models & Table Definitions Used by Inbox

These exact DDL definitions come from `store.py:init_db()` (`store.py:274-384`), `_ensure_table_columns()` (`store.py:213-262`), and `abdm_mysql_schema.sql`.

### 5.1 `abha_consent_requests` (Core Inbox State Machine & Lock Table)
```sql
CREATE TABLE IF NOT EXISTS `abha_consent_requests` (
    `ConsentRequestId` VARCHAR(64) NOT NULL,
    `PatientId` VARCHAR(64) NOT NULL,
    `PatientAbhaAddress` VARCHAR(128),
    `HipId` VARCHAR(64),
    `PurposeCode` VARCHAR(64),
    `PurposeText` VARCHAR(255),
    `HiTypes` TEXT,
    `DateFrom` VARCHAR(64),
    `DateTo` VARCHAR(64),
    `ExpiryDate` VARCHAR(64),
    `AccessMode` VARCHAR(32) DEFAULT 'VIEW',
    `Status` VARCHAR(32) DEFAULT 'REQUESTED',
    `ConsentArtefactIds` TEXT,
    `AbdmRequestId` VARCHAR(64),
    `FlowStatus` VARCHAR(64) DEFAULT 'Requested to Patient',
    `FlowStep` VARCHAR(64) DEFAULT 'HIU_CONSENT_INIT',
    `TransactionId` VARCHAR(64),
    `CompletedStepsJson` MEDIUMTEXT,
    `CareContextsJson` MEDIUMTEXT,
    `LastError` TEXT,
    `StatusUpdatedAt` VARCHAR(64),
    `Direction` VARCHAR(16) DEFAULT 'HIU',
    `FlowLockedBy` VARCHAR(64),
    `FlowLockedAt` DATETIME DEFAULT NULL,
    `SweepAttempts` INT DEFAULT 0,
    `CreatedDate` VARCHAR(64),
    `UpdatedDate` VARCHAR(64),
    `ErrorSource` VARCHAR(32),
    `ErrorCode` VARCHAR(64),
    `ErrorMessage` TEXT,
    `ErrorAt` VARCHAR(64),
    PRIMARY KEY (`ConsentRequestId`),
    KEY `ix_consent_patient` (`PatientId`),
    KEY `ix_consent_status` (`Status`),
    KEY `ix_consent_txn` (`TransactionId`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```
- **Role in Inbox:** Stores one row per HIU consent request (`Direction='HIU'`) and one separate row per HIP consent notification (`ConsentRequestId='hip-<consentId>'`, `Direction='HIP'`). Holds timeline (`CompletedStepsJson`), error badge fields, and atomic flow lock columns (`FlowLockedBy`, `FlowLockedAt`, `SweepAttempts`).

### 5.2 `abha_health_information_transfers` (Transfer Sessions & `DataPushUrl`)
```sql
CREATE TABLE IF NOT EXISTS `abha_health_information_transfers` (
    `TransactionId` VARCHAR(64) NOT NULL,
    `RequestId` VARCHAR(64),
    `PatientId` VARCHAR(64),
    `ConsentArtefactId` VARCHAR(64),
    `DateFrom` VARCHAR(64),
    `DateTo` VARCHAR(64),
    `DataPushUrl` VARCHAR(255),
    `Status` VARCHAR(32) DEFAULT 'REQUESTED',
    `RecordCount` INT DEFAULT 0,
    `ReceivedAt` VARCHAR(64),
    `CreatedDate` VARCHAR(64),
    `UpdatedDate` VARCHAR(64),
    `ErrorSource` VARCHAR(32),
    `ErrorCode` VARCHAR(64),
    `ErrorMessage` TEXT,
    `ErrorAt` VARCHAR(64),
    PRIMARY KEY (`TransactionId`),
    KEY `ix_hi_txn_patient` (`PatientId`),
    KEY `ix_hi_txn_status` (`Status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```
- **Role in Inbox:** Joined onto consent rows by `TransactionId` or `ConsentArtefactId` to expose `DataPushUrl` (enabling the **`Process`** button on `HIP` rows) and `RecordCount` / `COMPLETED` status (enabling **`VIEW`** on `HIU` rows). Unlinked transfers render under `HEALTH_DATA_TRANSFER`.

### 5.3 `abha_health_records` (HIP Source Clinical Data & HIU Decrypted Bundles)
```sql
CREATE TABLE IF NOT EXISTS `abha_health_records` (
    `RecordId` VARCHAR(64) NOT NULL,
    `PatientId` VARCHAR(64) NOT NULL,
    `TransactionId` VARCHAR(64),
    `ConsentArtefactId` VARCHAR(64),
    `HiType` VARCHAR(64),
    `RecordDate` VARCHAR(32),
    `SourceHipId` VARCHAR(64),
    `DisplayTitle` VARCHAR(255),
    `Status` VARCHAR(32) DEFAULT 'AVAILABLE',
    `DataJson` LONGTEXT,
    `CreatedDate` VARCHAR(64),
    PRIMARY KEY (`RecordId`),
    KEY `ix_records_patient` (`PatientId`),
    KEY `ix_records_hitype` (`HiType`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```
- **Role:** Rows with empty `ConsentArtefactId` hold HIP hospital source `clinicalData` (`REC-<careContextRef>`); rows with `ConsentArtefactId='HIU_PUSH:<tid>'` hold decrypted FHIR Bundles read by `/patients/records` and `/hiu/flow/view`.

### 5.4 Supporting Tables Joined / Queried by Inbox & Flows
- **`abha_care_contexts`** (`Id` PK, `PatientId`, `ReferenceNumber`, `DisplayTitle`, `TransactionId`, `Status`, `LinkedDate`, `HiType`, `AbdmRequestId`, `AbhaAddress`, `UpdatedDate`, `ErrorSource`, `ErrorCode`, `ErrorMessage`, `ErrorAt`): Shown in Inbox above `min_care_context_id` as `CARE_CONTEXT_LINKING`.
- **`abha_patient_mapping`** (`PatientId` PK, `PatientName`, `ABHAAddress`, `ABHANumber`, `LinkToken`, `Status`, ...): Left-joined to populate `patientName` on all Inbox cards.
- **`abha_otp_sessions`** (`SessionKey` PK, `TxnId`, `PatientId`, `DataJson`, ...): Preloaded for `HIP_CONSENT:%` and `HIU_KEY:%` / `HIP_HI_REQ:%` correlation.
- **`abha_tokens`** (`TokenKey` PK, `TokenType`, `TokenValue`, `DataJson`, ...): Holds `SYSTEM_STATE` row `__DASHBOARD_STATE__` (`min_log_id`, `min_care_context_id`) updated by `/api/abdm/inbox/clear`.
- **`abha_api_logs`** (`Id` PK, `LogType`, `Endpoint`, `Method`, `RequestId`, `PatientId`, `AbhaAddress`, `RequestBody`, `ResponseBody`, `HttpStatus`, `ExecutionTimeMs`, `Timestamp`): Feeds `incomingWebhookFeed` (`Live Webhook Data Feed` tab) and fallback error extraction (`_lookup_log_error_for_id`).
