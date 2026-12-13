# ProDoc ABDM Production Middleware - Complete Chat & Technical State Master Backup

**Date of Backup:** 2026-11-26  
**Project Workspace:** `<PROJECT_ROOT>` & `<PROJECT_ROOT>`  
**Raw Conversation Transcript Log:** `raw_chat_transcript.jsonl` (8.19 MB complete JSONL log)  
**Database:** MySQL `abdm` running on `127.0.0.1:3306` (User: `root`, Password: `<MYSQL_PASSWORD>`)  
**Backend Framework:** FastAPI / Uvicorn running on Port 8000  

---

## 1. Executive Summary & Architecture

The ProDoc ABDM Middleware bridges ProDoc HMIS with the official National Health Authority (NHA) Ayushman Bharat Digital Mission (ABDM) Gateway.

### Core Architectural Decisions
1. **Event-Driven Push Architecture (Zero Polling):**
   - Polling (`ENABLE_WEBHOOK_POLLING=0`) has been **permanently eliminated**.
   - ABDM callbacks are received via FastAPI routes `/api/v3/{subpath}` and `/webhook/{subpath}`.
2. **Dedicated Pure MySQL Database:**
   - Database name: `abdm` (All tables prefixed with `tbl_ABHA_`).
   - Tables include: `tbl_ABHA_Patient_Mapping`, `tbl_ABHA_Care_Contexts`, `tbl_ABHA_Link_Tokens`, `tbl_ABHA_Consents`, `tbl_ABHA_Consent_Artifacts`, `tbl_ABHA_Health_Data`, `tbl_ABHA_Audit_Logs`, and `tbl_ABHA_OTP_Sessions`.
3. **Synchronous 1-Click Abstraction for ProDoc:**
   - Although ABDM Gateway uses asynchronous 202 Accepted + Webhook callbacks, the Python middleware abstracts this complexity:
   - ProDoc sends **one single request** to Python.
   - Python handles session tokens, RSA encryption, gateway calls, webhook listening, and database persistence.
   - Python returns the final result (`200 OK`) in that single HTTP response.

---

## 2. Complete 16 APIs Reference Table & Flow Breakdown

| API # | Flow Name | Method & Endpoint | Primary Purpose | Python Internal Processing |
| :---: | :--- | :--- | :--- | :--- |
| **1** | M1: Patient Registration | `POST /api/abdm/patients/register` | Generate Aadhaar Enrolment OTP | RSA-encrypts Aadhaar number with ABDM public key, calls ABDM V3 enrolment API, creates session in `tbl_ABHA_OTP_Sessions`. |
| **2** | M1: Verify Enrolment OTP | `POST /api/abdm/patients/verify-otp` | Verify Aadhaar Enrolment OTP | RSA-encrypts OTP, verifies with ABDM, retrieves new ABHA number & address, saves mapping to `tbl_ABHA_Patient_Mapping`. |
| **3** | M1: Search Existing ABHA | `POST /api/abdm/abha/search` | Search patient by mobile / ABHA | Searches ABDM registry, returns matching ABHA profiles for selection. |
| **4** | M1: Send Auth OTP | `POST /api/abdm/register-patient/send-otp` | Send Login OTP for existing ABHA | Auto-detects ABHA number vs mobile, initiates ABDM profile login session, saves `txnId` to MySQL. |
| **5** | M1: Verify Auth OTP | `POST /api/abdm/register-patient/verify-otp` | Verify Login OTP & Fetch Profile | Auto-matches latest `txnId`, verifies OTP, retrieves citizen profile, separates names, extracts DOB, returns complete profile. |
| **6** | M1: Dedicated ABHA No OTP | `POST /api/abdm/register-patient/abhano-send-otp` | Send OTP using ABHA Number | Dedicated endpoint for 14-digit ABHA Number authentication. |
| **7** | M1: Verify ABHA No OTP | `POST /api/abdm/register-patient/abhano-verify-otp` | Verify OTP using ABHA Number | Verifies ABHA number login OTP and returns complete citizen profile. |
| **8** | **M2: Care Context Linking** | `POST /api/abdm/hip/care-context/register` | **1-Click Care Context Linking** | **Main linking endpoint for ProDoc.** Validates `linkToken`, calls `/v3/link/carecontext`, captures webhook callback, saves care contexts to MySQL, returns `200 OK`. |
| **9** | M2: Linking Status | `POST /api/abdm/hip/care-context/status` | Optional Status Check | *(Optional Query Endpoint)* Allows admin/auditor to inspect linking status from DB at any later time. ProDoc does not need to call this in normal workflow. |
| **10** | M2: List Care Contexts | `POST /api/abdm/hip/care-context/list` | Fetch linked contexts for patient | Queries `tbl_ABHA_Care_Contexts` and returns list of linked care contexts. |
| **11** | M3: Create Consent Request | `POST /api/abdm/hiu/consent/request` | Request patient consent for records | Validates HIP ID and HI types, creates consent request payload, calls ABDM Gateway `/v3/consent-requests/init`. |
| **12** | M3: Consent Status Check | `POST /api/abdm/hiu/consent/status` | Query consent request status | Checks whether patient granted or denied consent via PHR app. |
| **13** | M3: Fetch Consent Artifact | `POST /api/abdm/hiu/consent/fetch-artifact` | Fetch signed consent artifact | Retrieves signed consent artifact from ABDM gateway once approved. |
| **14** | M3: Health Data Request | `POST /api/abdm/hiu/health-data/request` | Request encrypted health data | Generates ECDH Curve25519 keypair, calls ABDM `/v3/health-information/hiu/request`. |
| **15** | M3: Data Transfer Status | `POST /api/abdm/hiu/health-data/status` | Check data transfer progress | Verifies whether HIP has transferred the encrypted bundles. |
| **16** | M3: Decrypt Health Data | `POST /api/abdm/hiu/health-data/decrypt` | Decrypt FHIR medical records | Uses Fidelius / ECDH shared secret to decrypt AES-GCM FHIR bundles into plain JSON. |

### Additional Operational Endpoints:
- **Scan & Share QR Generation:** `POST /api/abdm/scan-share/generate-qr`  
  Generates facility counter QR code JSON string and Base64 PNG image.
- **Scan & Share Token Processing:** `POST /api/abdm/scan-share/process-token`  
  Processes queue tokens from patient scans and links patient to facility.
- **Existing Patient Direct Linking:** `POST /api/abdm/patients/link-existing`  
  Directly maps an existing ABHA number and address to ProDoc `patientId`.
- **Get Patient Profile:** `POST /api/abdm/patients/profile`  
  Retrieves mapped ABHA profile from MySQL by `patientId`.

---

## 3. M2 Care Context Linking Explained (API 8 vs API 9)

**Question:** Why do both API 8 and API 9 exist if ProDoc only needs 1 API?

**Answer:**
1. **For ProDoc's Workflow, ONLY API 8 is used:**
   - Endpoint: `POST http://localhost:8000/api/abdm/hip/care-context/register`
   - Request Body:
     ```json
     {
       "patientId": "145",
       "abhaAddress": "patient@sbx",
       "patientReferenceNumber": "PRODOC-145",
       "name": "Sample Patient",
       "yearOfBirth": 2008,
       "careContexts": [
         {
           "referenceNumber": "OPD-2026-00145",
           "display": "OPD Consultation - 2026-11-24"
         }
       ]
     }
     ```
   - In that single call, Python auto-refreshes ABDM Gateway access tokens, fetches/creates the patient `linkToken`, calls `/v3/link/carecontext`, captures the webhook acknowledgment, saves the care context to `tbl_ABHA_Care_Contexts`, and returns `Status: 200 OK` + `linkToken`.
2. **Why API 9 Exists:**
   - API 9 (`POST /api/abdm/hip/care-context/status`) is an **auxiliary diagnostic endpoint**.
   - It is meant for administrators or offline diagnostic tools to look up the historical linking state of a past `transactionId` directly from the database without re-sending a link request.
   - **ProDoc never needs to call API 9 during patient linking.**

---

## 4. Key Troubleshooting & Issues Resolved

| Issue / Error Encountered | Root Cause | Permanent Solution Implemented |
| :--- | :--- | :--- |
| `[POLL-LOOP] Background poller started (every 5s)` | Old demo code had `ENABLE_WEBHOOK_POLLING=1` in `.env` and `lifespan` in `main.py`. | Removed `poll_loop()` completely from `main.py`; set `ENABLE_WEBHOOK_POLLING=0` in `.env` and `config.py`. Direct webhook listener is active. |
| `422 Unprocessable Entity: missing "name"` on `/api/abdm/patients/register` | `name: str` was mandatory in `RegisterPatientRequest`. | Updated schema to `name: str \| None = None`. Name is optional; actual name is resolved from Aadhaar upon verification. |
| `OTP expired, please try again` on `/verify-otp` | An expired/stale `transactionId` was manually passed in the JSON body. | Python backend auto-resolves the latest `txnId` from MySQL/memory. User does not need to send `transactionId` in verify requests. |
| `No active OTP request found. Please Send OTP first.` | Server restarted and OTP sessions were previously stored in RAM memory only. | Created persistent MySQL table `tbl_ABHA_OTP_Sessions` and updated `find_m1_otp_session()` to sort by `CreatedDate DESC`. |
| `404 Not Found` on `/patients/link-existing`, `/patients/profile`, `/scan-share/process-token` | The server was running out of `<PROJECT_ROOT>` which had an outdated copy of `routes_abdm.py`. | Synced all updated source files across both `<PROJECT_ROOT>` and `<PROJECT_ROOT>`. |
| `Invalid protocol: post http:` in Postman | The user accidentally typed `POST http://localhost:8000/...` in Postman's URL input box while method dropdown was already set to `POST`. | Stripped the leading `POST ` from the URL box. |

---

## 5. MySQL Database Structure (`abdm`)

All tables are created in MySQL database `abdm`:

1. `tbl_ABHA_Patient_Mapping`: Maps ProDoc `patientId` to `ABHANumber`, `ABHAAddress`, `Mobile`, `FullName`, `Gender`, `DOB`, `Pincode`, and KYC verification status.
2. `tbl_ABHA_Care_Contexts`: Stores registered care contexts (`PatientReferenceNumber`, `CareContextReferenceNumber`, `Display`, `LinkedDate`).
3. `tbl_ABHA_Link_Tokens`: Stores long-lived patient link tokens with expiration timestamp and remaining validity days.
4. `tbl_ABHA_Consents`: Tracks consent requests initiated under Milestone 3 (`ConsentRequestId`, `PatientABHAAddress`, `Status`, `ExpiryDate`).
5. `tbl_ABHA_Consent_Artifacts`: Stores signed consent artifacts granted by the patient.
6. `tbl_ABHA_Health_Data`: Stores encrypted and decrypted FHIR health records.
7. `tbl_ABHA_Audit_Logs`: Full audit trail of all inbound and outbound requests.
8. `tbl_ABHA_OTP_Sessions`: Stores OTP transaction IDs, identifiers, and timestamps to ensure persistence across server restarts.

---

## 6. How to Start and Verify the Service

1. Open PowerShell in `<PROJECT_ROOT>` (or `<PROJECT_ROOT>`).
2. Run:
   ```powershell
   ./run.ps1
   ```
   *(Or directly: `uvicorn main:app --host 0.0.0.0 --port 8000 --reload`)*
3. Verify Swagger documentation:
   Open browser at: `http://localhost:8000/docs`
4. Open Postman:
   Import `ProDoc_ABDM_APIs_Postman_Collection.json`. All 16 APIs and Scan & Share workflows are pre-configured.
