# ProDoc ABDM Inbox & Notification Layer — Complete Guide

This guide documents all endpoints, JSON schemas, error classifications, and UI capabilities of the ProDoc ABDM Notification Inbox (`/inbox` & `/api/abdm/notifications/inbox`), including the updated **Failed / Errors**, **Patient Decision (`DENIED` / `REVOKED` / `EXPIRED`)**, **Care Context & Link Token**, **M1/M2/M3 Generic ABDM API Activity**, and **Clear Inbox** support.

---

## 1. Where the Inbox Code Lives

| Purpose | File | Line / Route |
|---|---|---|
| Inbox JSON Aggregation API | `routes_demo.py` | `@router.get("/api/abdm/notifications/inbox")` (`def get_notifications_inbox`, lines `706–1347`) |
| Clear Inbox API | `routes_demo.py` | `@router.post("/api/abdm/inbox/clear")` (`def clear_inbox_notifications`, lines `1348–1371`) |
| Inbox Web UI (4-Tab Dashboard) | `routes_demo.py` | `@router.get("/inbox")` & `/api/abdm/inbox` (`def get_inbox_ui`, lines `1372–1969`) |
| Router Registration | `main.py` | `app.include_router(demo_router)` (enabled when `ENABLE_DEMO_ROUTES=1`) |

---

## 2. Endpoints Overview

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/inbox` (or `/api/abdm/inbox`) | Live 4-tab HTML Notification Inbox UI (auto-refreshes every 5 seconds) |
| `GET` | `/api/abdm/notifications/inbox` | JSON API polled by `/inbox` UI and ProDoc HMIS (`VB.NET` / React / Desktop) |
| `POST` | `/api/abdm/inbox/clear` | Clears transient inbox history (`consents`, `hi_requests`, webhook feed cache) and advances `minLogId` / `minCareContextId` cutoffs while preserving patient mappings & tokens |

---

## 3. What Changed & Key Classification Rules

### A. `summary` Counts
The `summary` object now exposes **7 fields**:
- `totalPending`: Requests actively awaiting action/callback (`CONSENT_REQUEST` requested, `HEALTH_DATA_TRANSFER` initiated/fetching, `CARE_CONTEXT_LINKING` pending)
- `totalFailed`: Items in `failedRequests` (requests or API calls with real failures)
- `totalPendingWarnings`: Pending items that are stalled or carrying an error/warning
- `totalErrors`: `totalFailed + totalPendingWarnings`
- `totalCompleted`: Completed items (`GRANTED`, patient `DENIED`/`REVOKED`/`EXPIRED`, `COMPLETED` HI transfers, `SUCCESS` care context links, and `ABDM_API_ACTIVITY` calls)
- `totalReceivedCallbacks`: Items in `incomingWebhookFeed`
- `timestamp`: Current UTC ISO-8601 timestamp

### B. `ABDM_ERROR` vs `TECHNICAL_ERROR` Separation
Failed items and error-bearing pending items include structured diagnostics:
- `hasError`: `true` / `false`
- `errorSource`:
  - `"ABDM_ERROR"` -> `errorLabel`: `"Error from ABDM Side"` (HTTP 4xx/5xx returned by ABDM Gateway, consent/HIP callback errors, expired/missing link tokens rejected by ABDM, M1/M2/M3 upstream gateway errors)
  - `"TECHNICAL_ERROR"` -> `errorLabel`: `"Technical Error (Middleware)"` (middleware/DB/FHIR build/webhook timeout or internal processing error)
- `errorCode`, `errorMessage`, `errorAt`, `actionHint`

### C. Patient Decisions (`DENIED` / `REVOKED` / `EXPIRED`)
When a patient denies, revokes, or lets a consent expire on their ABHA app (PHR):
- The consent moves into **`completedRequests`** (NOT `failedRequests`).
- `isPatientDecision` is set to `true`, `hasError` is `false`, `errorSource` is `null`, and `errorLabel` is `null`.
- This prevents normal patient refusals from raising false technical error alerts in ProDoc HMIS.

### D. Zero-Hardcoding Generic Coverage (`M1`, `M2`, `M3`, Scan & Share, Callbacks)
- `CARE_CONTEXT_LINKING`: Tracks care context linking rows (`PENDING`, `SUCCESS`, `FAILED`, `careContexts`, link token status).
- `ABDM_API_ACTIVITY`: Automatically surfaces all non-demo `POST` calls across M1 (ABHA OTP/profile/KYC), M2 (care context/link token/discover/init/confirm), M3 (consent/HIU/HIP data flow), Scan & Share, and async `/on-*` gateway callbacks logged in `abha_api_logs` (respecting `minLogId` after `POST /api/abdm/inbox/clear`).
- Optional `requestPayload` and `responsePayload` are included on API/callback entries and inspectable in the `/inbox` UI via **View Request / Response Payload** toggles.

---

## 4. `/inbox` Web UI Tabs & Controls

1. **⏳ Pending Requests (`#pendingTab`)** — Active consents, HI transfers, and pending care context links (with warning badges if stalled).
2. **❌ Failed / Errors (`#failedTab`)** — Dedicated tab showing `failedRequests` with red/amber badges distinguishing **`Error from ABDM Side`** (`ABDM_ERROR`) vs **`Technical Error (Middleware)`** (`TECHNICAL_ERROR`) plus `actionHint` and expandable payloads.
3. **📥 Live Webhook Data Feed (`#feedTab`)** — Raw incoming ABDM callbacks (`CONSENT_CALLBACK`, `CARE_CONTEXT_CALLBACK`, `DATA_FLOW_CALLBACK`, `WEBHOOK_EVENT`) with listener verification (`"I have received this message"`).
4. **✅ Completed / Granted (`#completedTab`)** — Granted consents, patient decisions (`DENIED` / `REVOKED` / `EXPIRED` badges), completed health-data transfers, successful care-context links, and `ABDM_API_ACTIVITY` calls (filterable via **`All ABDM API Calls & M1/M2/M3`** and **`Care Context & Link Token`**).
5. **🧹 Clear Inbox Button** — Calls `POST /api/abdm/inbox/clear` to reset visible inbox notifications without deleting `abha_patient_mapping` or saved tokens.

---

## 5. Exact `GET /api/abdm/notifications/inbox` Response Example

```json
{
  "summary": {
    "totalPending": 1,
    "totalFailed": 2,
    "totalPendingWarnings": 0,
    "totalErrors": 2,
    "totalCompleted": 3,
    "totalReceivedCallbacks": 2,
    "timestamp": "2026-12-08T10:15:30.123456+00:00"
  },
  "pendingRequests": [
    {
      "id": "b7f8c112-3a9d-4c21-8e01-912233445566",
      "abdmRequestId": "44d1e9a0-98bc-45ab-91f2-112233445566",
      "timestamp": "2026-12-08T10:14:10.000000+00:00",
      "category": "CONSENT_REQUEST",
      "title": "Consent Request Pending",
      "patientId": "101",
      "patientName": "Aarav Sharma",
      "abhaAddress": "aarav.sharma@sbx",
      "status": "REQUESTED",
      "isPending": true,
      "isFailed": false,
      "hasError": false,
      "errorSource": null,
      "errorLabel": null,
      "errorCode": null,
      "errorMessage": null,
      "errorAt": null,
      "summary": "Consent request sent to ABDM. Waiting for patient approval in ABHA app.",
      "actionHint": "Ask patient to open ABHA App -> Consents and approve this request."
    }
  ],
  "failedRequests": [
    {
      "id": "CC_LOG_412",
      "abdmRequestId": "9f81a2c4-1122-4455-8899-aabbccddeeff",
      "timestamp": "2026-12-08T10:12:45.000000+00:00",
      "category": "CARE_CONTEXT_LINKING",
      "title": "Care Context Linking Failed",
      "patientId": "102",
      "patientName": "Priya Nair",
      "abhaAddress": "91000000000002@sbx",
      "status": "FAILED",
      "isPending": false,
      "isFailed": true,
      "hasError": true,
      "errorSource": "ABDM_ERROR",
      "errorLabel": "Error from ABDM Side",
      "errorCode": "ABDM-1039",
      "errorMessage": "Link token invalid or expired",
      "errorAt": "2026-12-08T10:12:47.000000+00:00",
      "summary": "Care context registration failed at ABDM Gateway.",
      "actionHint": "Re-generate X-LINK-TOKEN for 91000000000002@sbx and retry /api/abdm/hip/care-context/register."
    },
    {
      "id": "HI_TRANS_88412",
      "abdmRequestId": "6c72e110-7711-4899-bcde-001122334455",
      "timestamp": "2026-12-08T10:10:05.000000+00:00",
      "category": "HEALTH_DATA_TRANSFER",
      "title": "Health Data Push Failed",
      "patientId": "103",
      "patientName": "Vikram Verma",
      "abhaAddress": "vikram.v@sbx",
      "status": "FAILED",
      "isPending": false,
      "isFailed": true,
      "hasError": true,
      "errorSource": "TECHNICAL_ERROR",
      "errorLabel": "Technical Error (Middleware)",
      "errorCode": "HTTP_500",
      "errorMessage": "FHIR Bundle encryption key missing or malformed in Data Flow request.",
      "errorAt": "2026-12-08T10:10:06.000000+00:00",
      "summary": "Middleware failed while preparing or encrypting Health Information payload.",
      "actionHint": "Check middleware logs and keyMaterial payload before retrying HI transfer."
    }
  ],
  "completedRequests": [
    {
      "id": "c9a12345-6789-4abc-9def-0123456789ab",
      "abdmRequestId": "11a22b33-44c5-46d7-8e9f-abcdef123456",
      "timestamp": "2026-12-08T10:05:00.000000+00:00",
      "category": "CONSENT_REQUEST",
      "title": "Consent Request Denied by Patient",
      "patientId": "104",
      "patientName": "Meera Iyer",
      "abhaAddress": "meera.iyer@sbx",
      "status": "DENIED",
      "isPending": false,
      "isFailed": false,
      "isPatientDecision": true,
      "hasError": false,
      "errorSource": null,
      "errorLabel": null,
      "errorCode": null,
      "errorMessage": null,
      "errorAt": null,
      "summary": "Patient rejected the consent request in ABHA App (DENIED).",
      "actionHint": "No technical error. Inform patient or create a new consent request if still needed."
    },
    {
      "id": "HI_TRANS_88409",
      "abdmRequestId": "22b33c44-55d6-47e8-9f0a-bcdef1234567",
      "timestamp": "2026-12-08T09:58:12.000000+00:00",
      "category": "HEALTH_DATA_TRANSFER",
      "title": "Health Data Transfer Completed",
      "patientId": "101",
      "patientName": "Aarav Sharma",
      "abhaAddress": "aarav.sharma@sbx",
      "status": "COMPLETED",
      "isPending": false,
      "isFailed": false,
      "hasError": false,
      "errorSource": null,
      "errorLabel": null,
      "recordCount": 3,
      "summary": "Successfully received & decrypted 3 FHIR medical records.",
      "actionHint": "Call GET /api/abdm/health-data/records/{transactionId} to store records in ProDoc EMR."
    },
    {
      "id": "LOG_1045",
      "abdmRequestId": "33c44d55-66e7-48f9-a01b-cdef12345678",
      "timestamp": "2026-12-08T09:55:00.000000+00:00",
      "category": "ABDM_API_ACTIVITY",
      "title": "ABDM API Call: POST /api/abdm/m1/profile",
      "patientId": "101",
      "patientName": "Aarav Sharma",
      "abhaAddress": "aarav.sharma@sbx",
      "status": "HTTP_200",
      "isPending": false,
      "isFailed": false,
      "hasError": false,
      "errorSource": null,
      "errorLabel": null,
      "summary": "POST /api/abdm/m1/profile completed with status HTTP 200.",
      "actionHint": "Inspect requestPayload / responsePayload if needed.",
      "requestPayload": {
        "abhaAddress": "aarav.sharma@sbx"
      },
      "responsePayload": {
        "abhaNumber": "91-1234-5678-9012",
        "name": "Aarav Sharma"
      }
    }
  ],
  "incomingWebhookFeed": [
    {
      "requestId": "9f81a2c4-1122-4455-8899-aabbccddeeff",
      "timestamp": "2026-12-08T10:12:47.000000+00:00",
      "method": "POST",
      "path": "/api/v3/hip/token/on-generate-token",
      "category": "CARE_CONTEXT_CALLBACK",
      "matchedRequest": "Linked to 91000000000002@sbx",
      "listenerConfirmation": "I have received this message",
      "abhaAddress": "91000000000002@sbx",
      "payload": {
        "abhaAddress": "91000000000002@sbx",
        "linkToken": "<JWT_TOKEN>"
      }
    },
    {
      "requestId": "22b33c44-55d6-47e8-9f0a-bcdef1234567",
      "timestamp": "2026-12-08T09:58:10.000000+00:00",
      "method": "POST",
      "path": "/api/v3/hiu/consent/request/on-notify",
      "category": "CONSENT_CALLBACK",
      "matchedRequest": "Matched Consent Request c9a12345-6789-4abc-9def-0123456789ab",
      "listenerConfirmation": "I have received this message",
      "abhaAddress": "meera.iyer@sbx",
      "payload": {
        "notification": {
          "status": "DENIED",
          "consentRequestId": "c9a12345-6789-4abc-9def-0123456789ab"
        }
      }
    }
  ]
}
```

---

## 6. `POST /api/abdm/inbox/clear` Response Example

```json
{
  "success": true,
  "cleared": true,
  "minLogId": 1045,
  "minCareContextId": 412
}
```

> **Note:** Clearing the inbox hides prior log and care-context notifications using `minLogId` / `minCareContextId` cutoffs and clears `consents`, `hi_requests`, and `webhook_cache`, while leaving `abha_patient_mapping` and `abha_tokens` intact.
