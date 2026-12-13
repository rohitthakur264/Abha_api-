# ProDoc ABDM Middleware — Complete API Documentation & Server Internals

> **Base URL:** `http://localhost:8000`  
> **Headers:** `Content-Type: application/json`  
> **Machine-Readable JSON Spec:** [PRODOC_TO_PYTHON_API_JSONS.json](PRODOC_TO_PYTHON_API_JSONS.json)

> **NOTE (PYTHON AUTO-MAPPING DESIGN): CRITICAL MIDDLEWARE DESIGN RULE (PRODOC -> PYTHON AUTO-MAPPING): ProDoc NEVER manages ABDM OAuth Bearer tokens, ABDM RSA-2048 public certificates, Fidelius Curve25519 keypairs, citizen X-tokens/R-tokens, 180-day X-Link-Tokens, or FHIR R4 Bundle schemas. ProDoc only sends internal hospital fields (patientId, mobile/Aadhaar/OTP, careContexts, or clinicalData); Python automatically resolves, encrypts, caches, refreshes, promotes TMP-* IDs, builds FHIR R4 Bundles, and delivers webhooks.**

This manual documents the 29 working ProDoc ABDM APIs (Setup, Milestone 1 APIs 1–7, ProDoc VB.NET OPD 5 endpoints, Milestone 2 APIs 8–10, Milestone 3 HIU APIs 11–16, and HIP Data Transfer 4-step encrypted FHIR R4 flow), **followed by complete Python server architecture, request/processing/auto-mapping internals, and every failure case.**

---

## 0. Setup & Infrastructure

### Setup 1: Inspect / Refresh Global ABDM Session Token
- **Method & URL:** `GET http://localhost:8000/api/abdm/session/token`
- **Why We Hit This API:** Verifies the middleware can authenticate with ABDM Gateway and obtains/inspects the active OAuth accessToken before making M1/M2/M3 calls.
- **NOTE — What Python Auto-Maps & How: Python auto-manages GLOBAL_ACCESS_TOKEN and GLOBAL_ACCESS_TOKEN_EXPIRY; ProDoc never passes ABDM OAuth client secrets or Bearer tokens.**

**1. ProDoc → Python Request Body (JSON)**
None (`GET` request)

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "ACTIVE",
  "session": {
    "is_valid": true,
    "expires_in_seconds": 1184,
    "token_prefix": "eyJhbGci..."
  },
  "message": "Global session accessToken is active and auto-refreshes on expiry"
}
```

**3. What Happens Inside Python Server**
- Calls abdm_client.get_access_token() checking cached GLOBAL_ACCESS_TOKEN and GLOBAL_ACCESS_TOKEN_EXPIRY.
- If missing, expired, or force_refresh=true, requests a new session token from ABDM Gateway and stores it in global memory.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://dev.abdm.gov.in/api/hiecm/gateway/v3/sessions`
- **ABDM Request Body (JSON):**
```json
{
  "clientId": "<ABDM_CLIENT_ID>",
  "clientSecret": "<ABDM_CLIENT_SECRET>",
  "grantType": "client_credentials"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "accessToken": "<JWT_ACCESS_TOKEN>",
  "expiresIn": 1200,
  "tokenType": "bearer"
}
```

**5. HTTP Status Codes**
- 200 OK — Active GLOBAL_ACCESS_TOKEN returned.
- 502 Bad Gateway — ABDM /sessions auth failed (invalid clientId/clientSecret or ABDM unreachable).

**6. Possible Failures & Error Causes**
- ABDM Gateway 401/502 if ABDM_CLIENT_ID / ABDM_CLIENT_SECRET in .env are invalid or ABDM sandbox sessions endpoint is unreachable.

---

### Setup 2: Register Webhook / Bridge Callback URL
- **Method & URL:** `POST http://localhost:8000/register-bridge`
- **Why We Hit This API:** Registers your public ngrok/domain base URL with ABDM Gateway so ABDM can push async callbacks (/on-generate-token, /consent/request/hip/notify, /discover, /init, /confirm, etc.) to your Python server.
- **NOTE — What Python Auto-Maps & How: If 'url' is omitted, Python auto-detects the live ngrok HTTPS tunnel URL from 127.0.0.1:4040 and patches ABDM Gateway automatically.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "url": "https://<your-ngrok-or-domain>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "status": "OK",
  "http_status": 200,
  "bridge_url": "https://<your-ngrok-or-domain>"
}
```

**3. What Happens Inside Python Server**
- Resolves custom URL (or auto-detects active ngrok tunnel on 127.0.0.1:4040).
- Calls abdm_client.register_bridge_url() with Bearer accessToken (auto-regenerates token on HTTP 401).

**4. ABDM API Hit by Python Server**
- **Method & URL:** `PATCH https://dev.abdm.gov.in/api/hiecm/gateway/v3/bridge/url`
- **ABDM Request Body (JSON):**
```json
{
  "url": "https://<your-ngrok-or-domain>"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "status": "200 / 202 Accepted (empty or acknowledgment JSON)"
}
```

**5. HTTP Status Codes**
- 200 OK — Bridge URL registered/updated with ABDM.
- 400 Bad Request — Invalid or non-public HTTPS bridge URL.
- 401 Unauthorized — Gateway Bearer token expired (auto-retried by Python).
- 502 Bad Gateway — Unable to reach ABDM Gateway or ngrok tunnel.

**6. Possible Failures & Error Causes**
- ABDM 400/401 if ngrok is not running or URL is not public HTTPS; invalid Bearer token triggers automatic 401 session regeneration + retry.

---

## 1. Milestone 1 (M1): New ABHA Enrolment & Verification (APIs 1 to 7)

### API 1: Register Patient / Request ABHA Enrolment OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/register`
- **Why We Hit This API:** Starts new ABHA number creation for a patient via Aadhaar OTP. ProDoc passes plain Aadhaar; Python handles ABDM RSA-2048 encryption.
- **NOTE — What Python Auto-Maps & How: If patientId is omitted/null, Python auto-assigns a temporary TMP-* ID; Aadhaar is auto-encrypted using ABDM's RSA-2048 public certificate and txnId is auto-saved under enrol:{txnId} & enrol:{patientId}.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "<PRODOC_PATIENT_ID_OR_OMIT_FOR_TMP>",
  "aadhaarNumber": "<12_DIGIT_AADHAAR>",
  "mobile": "<10_DIGIT_MOBILE>",
  "name": "<PATIENT_NAME>",
  "dob": "YYYY-MM-DD",
  "gender": "M",
  "consent": true
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "OTP_PENDING",
  "patientId": "TMP-XXXXXXXX",
  "isTempPatientId": true,
  "transactionId": "<ABDM_TXN_ID>",
  "message": "OTP sent to Aadhaar registered mobile number ending with ******XXXX"
}
```

**3. What Happens Inside Python Server**
- Resolves patientId or creates a provisional TMP-* ID if omitted/null/placeholder.
- Validates consent=true and 12-digit Aadhaar.
- Fetches ABDM RSA public cert and encrypts Aadhaar via crypto_abdm.encrypt_abdm().
- Sends OTP request to ABDM M1 using abdm_http_request() (auto-retries on 401).
- Saves enrolment session under m1_enrolments and abha_otp_sessions (enrol:{txnId}, enrol:{patientId}).

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/request/otp`
- **ABDM Request Body (JSON):**
```json
{
  "txnId": "",
  "scope": [
    "abha-enrol"
  ],
  "loginHint": "aadhaar",
  "loginId": "<RSA_ENCRYPTED_AADHAAR_B64>",
  "otpSystem": "aadhaar"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "txnId": "<ABDM_TXN_ID>",
  "message": "OTP sent to Aadhaar registered mobile number ending with ******XXXX"
}
```

**5. HTTP Status Codes**
- 200 OK — Aadhaar OTP sent (status: OTP_PENDING).
- 400 Bad Request — Missing consent=true or invalid 12-digit Aadhaar.
- 422 Unprocessable Entity — Malformed JSON body or missing required field (aadhaarNumber).
- 429 Too Many Requests — ABDM Aadhaar OTP rate limit hit.
- 502 Bad Gateway — ABDM did not return txnId or certificate fetch failed.

**6. Possible Failures & Error Causes**
- 400 Patient consent is mandatory: sent consent != true.
- 400 Valid 12-digit Aadhaar number is required: Aadhaar format invalid.
- 400/502 ABDM enrolment OTP failed: Aadhaar number invalid in sandbox or rate-limited.

---

### API 2: Verify ABHA Enrolment OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/verify-otp`
- **Why We Hit This API:** Completes ABHA creation using the Aadhaar OTP received on the citizen's phone and stores the patient's ABHA Number, ABHA Address, and X-token/R-token in DB.
- **NOTE — What Python Auto-Maps & How: If transactionId or mobile are omitted, Python auto-maps them from the saved API 1 enrolment session (m1_enrolments / abha_otp_sessions) and auto-stores X-token, R-token, ABHAProfile, and linked mapping in MySQL.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "<PATIENT_ID_OR_TMP_FROM_API_1>",
  "transactionId": "<transactionId_FROM_API_1>",
  "otp": "<6_DIGIT_OTP>",
  "mobile": "<10_DIGIT_MOBILE>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "ABHA_CREATED",
  "patientId": "TMP-XXXXXXXX",
  "isTempPatientId": true,
  "ABHANumber": "xx-xxxx-xxxx-1234",
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "name": "<PATIENT_NAME>",
  "gender": "M",
  "dob": "YYYY-MM-DD",
  "message": "ABHA created and linked successfully"
}
```

**3. What Happens Inside Python Server**
- Looks up saved enrolment session by patientId or txnId (auto-resolves txnId/mobile if omitted).
- RSA-encrypts OTP with ABDM public certificate.
- Calls ABDM enrol/byAadhaar and extracts ABHAProfile + tokens (X-token & refreshToken).
- Saves tokens in abha_tokens, profile in abha_profiles, and linked record in abha_patient_mapping.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/enrol/byAadhaar`
- **ABDM Request Body (JSON):**
```json
{
  "authData": {
    "authMethods": [
      "otp"
    ],
    "otp": {
      "txnId": "<ABDM_TXN_ID>",
      "otpValue": "<RSA_ENCRYPTED_OTP_B64>",
      "mobile": "<10_DIGIT_MOBILE>"
    }
  },
  "consent": {
    "code": "abha-enrollment",
    "version": "1.4"
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "txnId": "<ABDM_TXN_ID>",
  "message": "ABHA created successfully",
  "ABHAProfile": {
    "ABHANumber": "91-xxxx-xxxx-1234",
    "preferredAbhaAddress": "<ABHA_ADDRESS@sbx>",
    "phrAddress": [
      "<ABHA_ADDRESS@sbx>"
    ],
    "firstName": "<FIRST>",
    "lastName": "<LAST>",
    "gender": "M",
    "dob": "DD-MM-YYYY"
  },
  "tokens": {
    "token": "<X_TOKEN_JWT>",
    "refreshToken": "<R_TOKEN_JWT>",
    "expiresIn": 1800
  }
}
```

**5. HTTP Status Codes**
- 200 OK — ABHA created and linked (status: ABHA_CREATED).
- 400 Bad Request — Missing otp, missing pending API 1 session, or ABDM rejected wrong/expired OTP.
- 422 Unprocessable Entity — Malformed JSON or missing otp.

**6. Possible Failures & Error Causes**
- 400 otp is required / No pending Aadhaar enrolment transaction found: API 1 not called first or invalid transactionId.
- 400/422 ABDM OTP verification failed: wrong OTP or OTP expired.

---

### API 3 (Stage A): Search Existing ABHA
- **Method & URL:** `POST http://localhost:8000/api/abdm/abha/search`
- **Why We Hit This API:** Finds all existing ABHA accounts registered against a patient's mobile number (returns masked ABHA numbers & indices for account selection).
- **NOTE — What Python Auto-Maps & How: If patientId is omitted/null (or if mobile belongs to a previously linked different patient), Python auto-creates a fresh TMP-* ID to prevent cross-patient collision and auto-saves searchTxnId + matches[].**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "action": "SEARCH",
  "patientId": "<PRODOC_PATIENT_ID_OR_OMIT_FOR_TMP>",
  "searchType": "MOBILE",
  "searchValue": "<10_DIGIT_MOBILE>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": "TMP-XXXXXXXX",
  "isTempPatientId": true,
  "searchTxnId": "<SEARCH_TXN_ID>",
  "matches": [
    {
      "index": 1,
      "ABHANumber": "xx-xxxx-xxxx-1234",
      "abhaAddress": "<IF_RETURNED_BY_ABDM>",
      "verificationRequired": true
    }
  ],
  "message": "ABHA search completed"
}
```

**3. What Happens Inside Python Server**
- Issues a fresh TMP-* ID when patientId is absent so shared-mobile searches do not overwrite an already-linked patient.
- RSA-encrypts mobile number and calls ABDM search endpoint.
- Stores searchTxnId and candidate accounts in m1_searches and MySQL abha_searches.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/abha/search`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "search-abha"
  ],
  "mobile": "<RSA_ENCRYPTED_MOBILE_B64>"
}
```
- **ABDM Response Body (JSON):**
```json
[
  {
    "txnId": "<SEARCH_TXN_ID>",
    "ABHA": [
      {
        "index": 1,
        "ABHANumber": "xx-xxxx-xxxx-1234",
        "name": null
      }
    ]
  }
]
```

**5. HTTP Status Codes**
- 200 OK — Search completed (returns matches[] or ABHA_NOT_FOUND).
- 401 Unauthorized — Gateway Bearer token expired (auto-retried).
- 422 Unprocessable Entity — Invalid JSON payload.

**6. Possible Failures & Error Causes**
- success:false ABHA_NOT_FOUND: No ABHA linked to that mobile or missing searchValue.

---

### API 3 (Stage B): Request Login OTP for Selected ABHA
- **Method & URL:** `POST http://localhost:8000/api/abdm/abha/search`
- **Why We Hit This API:** Sends an ABDM login OTP for the specific ABHA account the patient selects (by abhaAddress, abhaNumber, or selectedIndex).
- **NOTE — What Python Auto-Maps & How: If searchTxnId is omitted, Python auto-resolves the latest searchTxnId for patientId; it auto-matches the citizen's ABHA by abhaAddress (including masked <14digits>@sbx or DB mapping), abhaNumber, or selectedIndex, and automatically falls back to PHR ABHA-Address login if custom abhaAddress was hidden in Stage A.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "action": "REQUEST_OTP",
  "patientId": "<PATIENT_ID_OR_TMP_FROM_STAGE_A>",
  "searchTxnId": "<searchTxnId_FROM_STAGE_A>",
  "abhaAddress": "<SELECTED_ABHA_ADDRESS@sbx>",
  "selectedIndex": 1,
  "verificationMode": "mobile"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "OTP_SENT",
  "patientId": "TMP-XXXXXXXX",
  "isTempPatientId": true,
  "searchTxnId": "<SEARCH_TXN_ID>",
  "otpTxnId": "<OTP_TXN_ID>",
  "selectedAccount": {
    "index": 1,
    "ABHANumber": "xx-xxxx-xxxx-1234",
    "verificationRequired": true
  },
  "message": "OTP sent to registered mobile number"
}
```

**3. What Happens Inside Python Server**
- Matches requested account by abhaAddress (exact or <14digits>@sbx suffix or DB lookup), abhaNumber, or selectedIndex.
- If search flow uses index mode, RSA-encrypts ABDM index and calls profile/login/request/otp; if custom abhaAddress not exposed in Stage A, falls back to PHR login /phr/web/login/abha/request/otp.
- Saves otpTxnId, loginMode, and selection metadata in m1_otp_txns and abha_otp_sessions.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/request/otp`
- **Alternate URL:** `https://abhasbx.abdm.gov.in/abha/api/v3/phr/web/login/abha/request/otp`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "abha-login",
    "search-abha",
    "mobile-verify"
  ],
  "loginHint": "index",
  "loginId": "<RSA_ENCRYPTED_INDEX_B64>",
  "otpSystem": "abdm",
  "txnId": "<SEARCH_TXN_ID>"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "txnId": "<OTP_TXN_ID>",
  "message": "OTP sent to ABHA registered mobile number ending with ******XXXX"
}
```

**5. HTTP Status Codes**
- 200 OK — OTP sent for selected account (status: OTP_SENT).
- 400 Bad Request — Missing searchTxnId, ambiguous digits match, or invalid abhaNumber/selectedIndex.
- 429 Too Many Requests — ABDM login OTP cooldown active.

**6. Possible Failures & Error Causes**
- 400 searchTxnId is required: Stage A was not run first.
- 400 Multiple ABHA accounts match those digits: pass explicit selectedIndex (0, 1, ...).
- 400 Requested ABHA account not found: invalid abhaNumber/selectedIndex — response lists available matches.

---

### API 3 (Stage C): Verify Login OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/abha/search`
- **Why We Hit This API:** Verifies citizen ownership of the selected ABHA account via OTP, retrieves their X-token + refreshToken, fetches full ABHA profile, and returns a verificationId for API 4.
- **NOTE — What Python Auto-Maps & How: If otpTxnId is omitted, Python auto-maps the latest search-login otpTxnId for patientId; after OTP verify, Python auto-extracts X-token + refreshToken, auto-fetches /profile/account, and issues VERIF-* verificationId.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "action": "VERIFY_OTP",
  "patientId": "<PATIENT_ID_OR_TMP_FROM_STAGE_B>",
  "otpTxnId": "<otpTxnId_FROM_STAGE_B>",
  "otp": "<6_DIGIT_OTP>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "VERIFIED",
  "patientId": "TMP-XXXXXXXX",
  "isTempPatientId": true,
  "verificationId": "VERIF-XXXXXXXX",
  "ABHANumber": "91-xxxx-xxxx-1234",
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "name": "<PATIENT_NAME>",
  "gender": "M",
  "dob": "YYYY-MM-DD",
  "message": "ABHA ownership verified successfully. Call API 4 to link it."
}
```

**3. What Happens Inside Python Server**
- RSA-encrypts OTP and calls ABDM verify endpoint matching loginMode (index vs abha-address).
- Extracts X-token and refreshToken bundle via _extract_token_bundle() and fetches live profile from /profile/account (or /phr/web/login/profile/account).
- Stores token, profile, and VERIF-* verification record in memory & MySQL.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify`
- **Alternate URL:** `https://abhasbx.abdm.gov.in/abha/api/v3/phr/web/login/abha/verify`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "abha-login",
    "mobile-verify"
  ],
  "authData": {
    "authMethods": [
      "otp"
    ],
    "otp": {
      "txnId": "<OTP_TXN_ID>",
      "otpValue": "<RSA_ENCRYPTED_OTP_B64>"
    }
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "authResult": "success",
  "token": "<X_TOKEN_JWT>",
  "refreshToken": "<R_TOKEN_JWT>",
  "expiresIn": 1800,
  "ABHAProfile": {
    "ABHANumber": "91-xxxx-xxxx-1234",
    "preferredAbhaAddress": "<ABHA_ADDRESS@sbx>",
    "name": "<PATIENT_NAME>"
  }
}
```

**5. HTTP Status Codes**
- 200 OK — OTP verified (status: VERIFIED, or VERIFICATION_FAILED on bad OTP).
- 400 Bad Request — Missing otpTxnId or otp.

**6. Possible Failures & Error Causes**
- 400 otpTxnId and otp are required: Stage B not run first.
- VERIFICATION_FAILED: wrong/expired OTP rejected by ABDM.

---

### API 4: Link Existing Verified ABHA to ProDoc Patient
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/link-existing`
- **Aliases:** `http://localhost:8000/api/abdm/abha/link-existing`
- **Why We Hit This API:** Binds the verified ABHA Number/Address to ProDoc's permanent hospital patientId and promotes any provisional TMP-* session data (tokens, profiles, care contexts) to that real patientId.
- **NOTE — What Python Auto-Maps & How: Python auto-looks up verificationId -> verified profile/tokens and auto-promotes any provisional TMP-* patientId across all MySQL tables (abha_patient_mapping, abha_tokens, abha_profiles, abha_care_contexts, abha_health_records, abha_consent_requests) to ProDoc's real patientId.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "tempPatientId": "<OPTIONAL_TMP_ID_FROM_API_3>",
  "verificationId": "<verificationId_FROM_API_3_STAGE_C>",
  "abhaNumber": "91-xxxx-xxxx-1234",
  "abhaAddress": "<ABHA_ADDRESS@sbx>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "LINKED",
  "patientId": 13,
  "isTempPatientId": false,
  "ABHANumber": "91-xxxx-xxxx-1234",
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "replacedTempPatientId": "TMP-XXXXXXXX",
  "message": "Existing ABHA linked successfully"
}
```

**3. What Happens Inside Python Server**
- Validates verificationId (from API 3 Stage C) and extracts verified profile/tokens.
- If patientId is real and tempPatientId (or linked TMP-* for that ABHA) exists, calls promote_temp_patient_id() across all MySQL tables & caches.
- Persists verified mapping into abha_patient_mapping, abha_profiles, and abha_tokens.

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Local DB persistence using ABDM-verified session from API 3 Stage C)`

**5. HTTP Status Codes**
- 200 OK — Existing ABHA linked & TMP-* promoted (status: LINKED).
- 400 Bad Request — Invalid/missing verificationId or missing ABHA details.

**6. Possible Failures & Error Causes**
- 400 Unknown verificationId / missing ABHA details: API 3 Stage C not completed first.

---

### API 5: Get Patient ABHA Profile
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/profile`
- **Aliases:** `http://localhost:8000/api/abdm/patients/abha-profile`, `http://localhost:8000/api/abdm/abha/profile`, `GET/POST http://localhost:8000/api/abdm/patients/{patientId}/profile`
- **Why We Hit This API:** Fetches live ABHA demographics (ABHA Number, ABHA Address, name, gender, DOB) from ABDM (with automatic X-token refresh via R-token if ABDM-1006 occurs, and DB profile fallback).
- **NOTE — What Python Auto-Maps & How: Python auto-resolves the patient's X-token + loginMode (ABHA vs PHR), auto-refreshes expired X-token via R-token on ABDM-1006, and falls back to saved abha_profiles if offline.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": 13,
  "abhaProfile": {
    "ABHANumber": "91-xxxx-xxxx-1234",
    "ABHAAddress": "<ABHA_ADDRESS@sbx>",
    "name": "<PATIENT_NAME>",
    "gender": "M",
    "dob": "YYYY-MM-DD"
  },
  "message": "ABHA profile retrieved successfully"
}
```

**3. What Happens Inside Python Server**
- Resolves saved citizen X-token for patientId.
- Calls ABDM profile GET endpoint with X-token header; on HTTP 400/401 ABDM-1006, refreshes X-token using saved refreshToken (POST /profile/account/request/token or PHR equivalent) and retries.
- Updates abha_profiles and abha_patient_mapping; falls back to cached DB profile if offline/expired.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account`
- **Alternate URL:** `https://abhasbx.abdm.gov.in/abha/api/v3/phr/web/login/profile/account`
- **ABDM Request Body (JSON):**
  None (`GET` request)
- **ABDM Response Body (JSON):**
```json
{
  "ABHANumber": "91-xxxx-xxxx-1234",
  "preferredAbhaAddress": "<ABHA_ADDRESS@sbx>",
  "name": "<PATIENT_NAME>",
  "gender": "M",
  "yearOfBirth": "1998",
  "monthOfBirth": "05",
  "dayOfBirth": "14"
}
```

**5. HTTP Status Codes**
- 200 OK — Profile returned (or ABHA_PROFILE_NOT_FOUND if no token/cache).
- 400 Bad Request (inside abdmStatus) — ABDM-1006 X-token expired (auto-refreshed via R-token when present).
- 422 Unprocessable Entity — Missing/invalid JSON on POST.

**6. Possible Failures & Error Causes**
- ABHA_PROFILE_NOT_FOUND: patient not verified/linked yet or X-token + R-token both expired and no cached profile exists.

---

### API 6: Download Patient ABHA Card (PNG / PDF Base64)
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/card`
- **Aliases:** `http://localhost:8000/api/abdm/patients/abha-card`, `http://localhost:8000/api/abdm/abha/card`, `GET/POST http://localhost:8000/api/abdm/patients/{patientId}/card`
- **Why We Hit This API:** Downloads the official ABHA Card image/PDF (Base64) so ProDoc EMR can display or print it.
- **NOTE — What Python Auto-Maps & How: Python auto-tries ABDM card endpoints matching loginMode, accepts both HTTP 200 and HTTP 202 Accepted binary PNG/PDF bytes, auto-refreshes X-token on ABDM-1006 via R-token, and falls back to cached card Base64 if ABDM rejects refresh.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "format": "PDF"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": 13,
  "fileName": "ABHA_13.png",
  "contentType": "image/png",
  "fileBase64": "<BASE64_ENCODED_PNG_OR_PDF>",
  "message": "ABHA card retrieved successfully"
}
```

**3. What Happens Inside Python Server**
- Uses _m1_get_first_200() across ABHA_CARD_URL / ABHA_DOWNLOAD_CARD_URL / ABHA_PHR_CARD_URL (accepting HTTP 200 and 202 Accepted binary PNG/PDF).
- Auto-refreshes X-token via R-token on ABDM-1006.
- Caches retrieved Base64 card into abha_profiles for future offline/expired fallback.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/abha-card`
- **Alternate URL:** `https://abhasbx.abdm.gov.in/abha/api/v3/phr/web/login/profile/abha/phr-card`
- **ABDM Request Body (JSON):**
  None (`GET` request)
- **ABDM Response Body (JSON):**
  `<Binary PNG / PDF bytes (HTTP 200 or 202 Accepted) or JSON {card/data}>`

**5. HTTP Status Codes**
- 200 OK — Card Base64 returned (upstream ABDM may return 200 OK or 202 Accepted binary PNG/PDF).
- 400 Bad Request (inside abdmStatus) — ABDM-1006/1007 X-token expired and R-token refresh failed (returns cached card if available).

**6. Possible Failures & Error Causes**
- ABHA_CARD_NOT_FOUND (HTTP 400 ABDM-1006 / ABDM-1007): No active X-token, R-token refresh failed/missing (re-verify OTP), and no prior cached card exists.

---

### API 7: Get Patient ABHA QR Code
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/qr`
- **Aliases:** `http://localhost:8000/api/abdm/patients/abha-qr`, `http://localhost:8000/api/abdm/abha/qr`, `GET/POST http://localhost:8000/api/abdm/patients/{patientId}/qr`
- **Why We Hit This API:** Downloads the citizen's official ABHA QR code PNG (Base64) for hospital registration / card printing.
- **NOTE — What Python Auto-Maps & How: Python auto-resolves X-token & QR endpoint by loginMode, accepts HTTP 200 and 202 Accepted PNG bytes, auto-refreshes expired X-token via R-token on ABDM-1006, and caches QR PNG Base64 in abha_profiles.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": 13,
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "qrCodeBase64": "<BASE64_ENCODED_QR_PNG>",
  "message": "ABHA QR code generated successfully"
}
```

**3. What Happens Inside Python Server**
- Calls _m1_get_first_200() on ABHA_QR_CODE_URL / ABHA_PHR_QR_CODE_URL (accepts 200 and 202 binary PNG, auto-refreshes expired X-token on ABDM-1006).
- Caches QR Base64 in abha_profiles and returns it.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/qrCode`
- **Alternate URL:** `https://abhasbx.abdm.gov.in/abha/api/v3/phr/web/login/profile/abha/qr-code`
- **ABDM Request Body (JSON):**
  None (`GET` request)
- **ABDM Response Body (JSON):**
  `<Binary PNG bytes (HTTP 200 or 202 Accepted)>`

**5. HTTP Status Codes**
- 200 OK — QR PNG Base64 returned (upstream ABDM may return 200 OK or 202 Accepted binary PNG).
- 400 Bad Request (inside abdmStatus) — ABDM-1006/1007 X-token expired and R-token refresh failed (returns cached QR if available).

**6. Possible Failures & Error Causes**
- ABHA_QR_NOT_FOUND: No active X-token, R-token refresh failed/expired, and no cached QR exists.

---

## 1B. ProDoc VB.NET OPD Form (frmRegisterABHAPatient - 5 Endpoints)

### OPD 1: Send Mobile Login OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/register-patient/send-otp`
- **Why We Hit This API:** Used by ProDoc VB.NET frmRegisterABHAPatient to send an ABDM login OTP using the patient's 10-digit mobile number.
- **NOTE — What Python Auto-Maps & How: Accepts patientId/regNo from body, query string, or X-Patient-Id header; auto-creates TMP-* if omitted; RSA-encrypts mobile and saves txnId under patientId, txnId, and mobile in abha_otp_sessions.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "mobile": "<10_DIGIT_MOBILE>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "transactionId": "<ABDM_TXN_ID>",
  "txnId": "<ABDM_TXN_ID>",
  "patientId": 13,
  "regNo": 13,
  "ABHANumber": "",
  "abhaNumber": "",
  "message": "OTP sent successfully"
}
```

**3. What Happens Inside Python Server**
- Reads patientId/regNo (from body, query param, or X-Patient-Id header) and validates 10-digit mobile.
- RSA-encrypts mobile number via crypto_abdm.encrypt_abdm() and sets loginHint='mobile', otpSystem='abdm'.
- Calls ABDM profile/login/request/otp and stores txnId across lookup keys in abha_otp_sessions.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/request/otp`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "abha-login",
    "mobile-verify"
  ],
  "loginHint": "mobile",
  "loginId": "<RSA_ENCRYPTED_MOBILE_B64>",
  "otpSystem": "abdm"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "txnId": "<ABDM_TXN_ID>",
  "message": "OTP sent to mobile number ending with ******XXXX"
}
```

**5. HTTP Status Codes**
- 200 OK — OTP sent (or success=false with abdm_status=400 on invalid mobile).
- 422 Unprocessable Entity — Invalid JSON body.

**6. Possible Failures & Error Causes**
- success:false: Invalid mobile (not 10 digits) or ABDM OTP gateway error.

---

### OPD 2: Verify Mobile Login OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/register-patient/verify-otp`
- **Why We Hit This API:** Verifies the mobile OTP in VB.NET and returns matching ABHA accounts[] (for selection) plus user token/profile details.
- **NOTE — What Python Auto-Maps & How: Auto-resolves latest txnId by patientId/mobile from abha_otp_sessions when omitted; auto-caches T-token / X-token and profile details in MySQL.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_SEND_OTP>",
  "otp": "<6_DIGIT_OTP>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "message": "OTP Verified Successfully and Profile Details Retrieved",
  "transactionId": "<ABDM_TXN_ID>",
  "txnId": "<ABDM_TXN_ID>",
  "token": "<X_OR_T_TOKEN>",
  "patientId": 13,
  "regNo": 13,
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "name": "<FULL_NAME>",
  "gender": "M",
  "dob": "YYYY-MM-DD",
  "accounts": [
    {
      "ABHANumber": "91-xxxx-xxxx-xxxx",
      "name": "<FULL_NAME>",
      "preferredAbhaAddress": "<ABHA_ADDRESS@sbx>"
    }
  ]
}
```

**3. What Happens Inside Python Server**
- Resolves OTP transactionId from body or abha_otp_sessions and RSA-encrypts OTP.
- Calls ABDM profile/login/verify, extracts T-token/X-token and accounts[], fetches /profile/account when X-token is present, and saves session/profile to MySQL.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "abha-login",
    "mobile-verify"
  ],
  "authData": {
    "authMethods": [
      "otp"
    ],
    "otp": {
      "txnId": "<ABDM_TXN_ID>",
      "otpValue": "<RSA_ENCRYPTED_OTP_B64>"
    }
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "authResult": "success",
  "txnId": "<ABDM_TXN_ID>",
  "token": "<T_OR_X_TOKEN>",
  "accounts": [
    {
      "ABHANumber": "91-xxxx-xxxx-xxxx",
      "name": "<FULL_NAME>"
    }
  ]
}
```

**5. HTTP Status Codes**
- 200 OK — OTP verified & accounts[] returned (or success=false with abdm_status=400 on bad OTP).
- 422 Unprocessable Entity — Invalid JSON body.

**6. Possible Failures & Error Causes**
- success:false / abdm_status 400: OTP mismatch, expired txnId, or missing prior send-otp session.

---

### OPD 3: Get Selected ABHA Account Full Profile (2-in-1)
- **Method & URL:** `POST http://localhost:8000/api/abdm/register-patient/get-abha-profile`
- **Why We Hit This API:** Called when the VB.NET user selects one ABHA account from accounts[]; verifies the account (T-token -> X-token) and fetches full ABHA profile in a single response.
- **NOTE — What Python Auto-Maps & How: Auto-resolves cached T-token & txnId by patientId/ABHANumber, chains POST /profile/login/verify/user -> GET /profile/account automatically, and saves full profile + X-token.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "txnId": "<txnId_FROM_VERIFY_OTP>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "message": "Patient profile details retrieved successfully",
  "patientId": 13,
  "regNo": 13,
  "firstName": "<FIRST>",
  "middleName": "<MIDDLE>",
  "lastName": "<LAST>",
  "name": "<FULL_NAME>",
  "dob": "YYYY-MM-DD",
  "gender": "M",
  "mobile": "<MOBILE>",
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "address": "<ADDRESS>",
  "pincode": "<PINCODE>",
  "stateName": "<STATE>",
  "districtName": "<DISTRICT>",
  "status": "ACTIVE"
}
```

**3. What Happens Inside Python Server**
- Internally runs Step 1 (POST /profile/login/verify/user with T-token + ABHANumber -> receives citizen X-token + refreshToken).
- Internally runs Step 2 (GET /profile/account with X-token -> retrieves full KYC profile, photo, address, and saves to abha_tokens & abha_profiles).

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST -> GET (2-step) https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify/user  ->  GET .../profile/account`
- **ABDM Request Body (JSON):**
```json
{
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "txnId": "<txnId_FROM_VERIFY_OTP>"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "preferredAbhaAddress": "<ABHA_ADDRESS@sbx>",
  "firstName": "<FIRST>",
  "lastName": "<LAST>",
  "gender": "M",
  "yearOfBirth": "1998"
}
```

**5. HTTP Status Codes**
- 200 OK — Full profile retrieved (or success=false if OTP txn expired).
- 422 Unprocessable Entity — Invalid JSON body.

**6. Possible Failures & Error Causes**
- success:false: ABDM OTP transaction session expired or already used (re-run OPD 1 -> OPD 2).

---

### OPD 4: Send ABHA Number Login OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/register-patient/abhano-send-otp`
- **Why We Hit This API:** Used by ProDoc VB.NET when the patient provides their 14-digit ABHA Number instead of searching by mobile.
- **NOTE — What Python Auto-Maps & How: Auto-formats 14-digit ABHA Number (with or without hyphens), auto-resolves ABHA Address -> ABHA Number from DB if needed, and maps txnId under patientId + ABHA Number.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "abhaNumber": "<14_DIGIT_ABHA_OR_XX-XXXX-XXXX-XXXX>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "transactionId": "<ABDM_TXN_ID>",
  "txnId": "<ABDM_TXN_ID>",
  "patientId": 13,
  "regNo": 13,
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "abhaNumber": "91-xxxx-xxxx-xxxx",
  "message": "OTP sent successfully"
}
```

**3. What Happens Inside Python Server**
- Formats 14-digit ABHA number to XX-XXXX-XXXX-XXXX, RSA-encrypts it, and sets loginHint='abha-number', otpSystem='abdm'.
- Calls ABDM profile/login/request/otp and saves OTP session under patientId, txnId, and abhaNumber.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/request/otp`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "abha-login",
    "mobile-verify"
  ],
  "loginHint": "abha-number",
  "loginId": "<RSA_ENCRYPTED_ABHA_NUMBER_B64>",
  "otpSystem": "abdm"
}
```
- **ABDM Response Body (JSON):**
```json
{
  "txnId": "<ABDM_TXN_ID>",
  "message": "OTP sent to ABHA registered mobile number"
}
```

**5. HTTP Status Codes**
- 200 OK — OTP sent (or success=false if ABHA Number is not 14 digits).
- 422 Unprocessable Entity — Invalid JSON body.

**6. Possible Failures & Error Causes**
- success:false: Invalid ABHA Number (must be 14 digits) or ABDM error.

---

### OPD 5: Verify ABHA Number Login OTP
- **Method & URL:** `POST http://localhost:8000/api/abdm/register-patient/abhano-verify-otp`
- **Why We Hit This API:** Verifies the ABHA-number OTP in VB.NET, stores the citizen X-token + refreshToken, and immediately returns full ABHA Number, ABHA Address, and profile details.
- **NOTE — What Python Auto-Maps & How: Auto-resolves txnId for patientId/ABHANumber, RSA-encrypts OTP, fetches live /profile/account, and persists X-token, R-token, and linked mapping in MySQL.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_ABHANO_SEND_OTP>",
  "otp": "<6_DIGIT_OTP>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "message": "OTP Verified Successfully and Profile Details Retrieved",
  "transactionId": "<ABDM_TXN_ID>",
  "txnId": "<ABDM_TXN_ID>",
  "token": "<X_TOKEN_JWT>",
  "patientId": 13,
  "regNo": 13,
  "ABHANumber": "91-xxxx-xxxx-xxxx",
  "ABHAAddress": "<ABHA_ADDRESS@sbx>",
  "name": "<FULL_NAME>",
  "firstName": "<FIRST>",
  "lastName": "<LAST>",
  "gender": "M",
  "dob": "YYYY-MM-DD",
  "mobile": "<MOBILE>"
}
```

**3. What Happens Inside Python Server**
- RSA-encrypts OTP and calls ABDM profile/login/verify.
- Fetches full /profile/account with returned X-token and persists tokens + profile + patient mapping in MySQL.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify`
- **ABDM Request Body (JSON):**
```json
{
  "scope": [
    "abha-login",
    "mobile-verify"
  ],
  "authData": {
    "authMethods": [
      "otp"
    ],
    "otp": {
      "txnId": "<ABDM_TXN_ID>",
      "otpValue": "<RSA_ENCRYPTED_OTP_B64>"
    }
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "authResult": "success",
  "txnId": "<ABDM_TXN_ID>",
  "token": "<X_TOKEN_JWT>",
  "refreshToken": "<R_TOKEN_JWT>",
  "ABHAProfile": {
    "ABHANumber": "91-xxxx-xxxx-xxxx",
    "preferredAbhaAddress": "<ABHA_ADDRESS@sbx>"
  }
}
```

**5. HTTP Status Codes**
- 200 OK — OTP verified & full profile saved (or success=false with abdm_status=400).
- 422 Unprocessable Entity — Invalid JSON body.

**6. Possible Failures & Error Causes**
- success:false / abdm_status 400: Wrong/expired OTP or expired transaction.

---

## 2. Milestone 2 (M2): Care Context Linking & Status (APIs 8 to 10)

### API 8: Register / Link HIP Care Contexts
- **Method & URL:** `POST http://localhost:8000/api/abdm/hip/care-context/register`
- **Aliases:** `http://localhost:8000/care-context/register`, `http://localhost:8000/link/carecontext`
- **Why We Hit This API:** Registers hospital visits/prescriptions/lab reports (care contexts) onto the patient's ABHA health locker so patients and doctors can pull them in M3.
- **NOTE — What Python Auto-Maps & How: Auto-promotes TMP-* -> real patientId (if tempPatientId or ABHA mapping exists), auto-resolves abhaAddress/demographics/regNo from MySQL, auto-looks up valid 180-day linkToken case-insensitively by abhaAddress (across link_tokens, abha_tokens, abha_patient_mapping), and auto-generates a fresh linkToken via ABDM if missing/expired.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "tempPatientId": "<OPTIONAL_TMP_ID_TO_PROMOTE>",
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

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "SUCCESS",
  "patientId": 13,
  "transactionId": "TXN-CC-XXXXXXXX",
  "linkedCareContexts": [
    "OPD-2026-001"
  ],
  "message": "Care context linking completed successfully",
  "linkToken": "<JWT_LINK_TOKEN>",
  "linkTokenExpiresAt": 1811660000.0,
  "linkTokenExpiresAtIso": "2027-06-01T00:00:00.000Z",
  "remainingDays": 180,
  "tokenSource": "PRODOC_DB_OR_CACHE",
  "abdm_request_id": "<UUID>"
}
```

**3. What Happens Inside Python Server**
- Promotes TMP-* patientId to real patientId if tempPatientId or matching ABHA mapping exists.
- Checks valid linkToken (ProDoc body -> case-insensitive DB/cache -> auto-calls ABDM /generate-token if missing/expired).
- Posts careContexts to ABDM /hip/v3/link/carecontext with X-HIP-ID and X-LINK-TOKEN headers.
- Waits for on-carecontext webhook callback and saves records in abha_care_contexts & abha_health_records (ready for M3 FHIR sharing).

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://dev.abdm.gov.in/api/hiecm/hip/v3/link/carecontext`
- **ABDM Request Body (JSON):**
```json
{
  "abhaAddress": "<ABHA_ADDRESS@sbx>",
  "patient": [
    {
      "referenceNumber": "PRODOC-13",
      "display": "<PATIENT_NAME>",
      "careContexts": [
        {
          "referenceNumber": "OPD-2026-001",
          "display": "OPD Consultation - Dr. Sharma"
        }
      ],
      "hiType": "OPConsultation",
      "count": 1
    }
  ]
}
```
- **ABDM Response Body (JSON):**
```json
{
  "http_status": "202 Accepted (async callback /api/v3/hip/link/on-carecontext delivers {status, response: {requestId}})"
}
```

**5. HTTP Status Codes**
- 200 OK — Care contexts registered (status: SUCCESS / PENDING / FAILED); upstream ABDM returns 202 Accepted.
- 400 Bad Request — Empty careContexts, missing patientId/abhaAddress, missing demographics for linkToken generation, or ABDM-1092 Duplicate Link token request.
- 404 Not Found — Typo or extra trailing characters in URL path.
- 422 Unprocessable Entity — Invalid JSON schema for careContexts[].

**6. Possible Failures & Error Causes**
- 400 careContexts list cannot be empty: no care contexts supplied.
- 400 No link token or linked ABHA address found: patient not linked in M1 and abhaAddress/demographics omitted.
- 400 ABDM-1092 Duplicate Link token request: ABDM already issued an active 180-day linkToken for (HIP_ID, abhaAddress) earlier — pass 'linkToken' in request body or sync abha_tokens table.
- status=PENDING / FAILED: ABDM Gateway callback timed out or rejected care context payload.

---

### API 9: Get Care Context Linking Status
- **Method & URL:** `POST http://localhost:8000/api/abdm/hip/care-context/status`
- **Aliases:** `GET/POST http://localhost:8000/api/abdm/hip/care-context/status/{identifier}`
- **Why We Hit This API:** Checks live linking status (SUCCESS / PENDING / FAILED) for a care-context registration transactionId or ABDM requestId.
- **NOTE — What Python Auto-Maps & How: Auto-maps either internal TXN-CC-* transactionId or ABDM abdm_request_id UUID to the live linking state updated by webhook callbacks.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "transactionId": "TXN-CC-XXXXXXXX"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "transactionId": "TXN-CC-XXXXXXXX",
  "requestId": "<UUID>",
  "patientId": 13,
  "abhaAddress": "<ABHA_ADDRESS@sbx>",
  "status": "SUCCESS",
  "message": "Care context linking completed successfully"
}
```

**3. What Happens Inside Python Server**
- Looks up transactionId / abdm_request_id in care_context_transactions state.

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Reads live webhook-updated transaction status)`

**5. HTTP Status Codes**
- 200 OK — Linking status returned (SUCCESS / PENDING / FAILED).

**6. Possible Failures & Error Causes**
- Returns status=PENDING if ABDM callback /on-carecontext has not arrived yet.

---

### API 10: List Patient Care Contexts
- **Method & URL:** `POST http://localhost:8000/api/abdm/patients/care-contexts`
- **Aliases:** `GET/POST http://localhost:8000/api/abdm/patients/{patientId}/care-contexts`
- **Why We Hit This API:** Lists all care contexts linked to a patient from MySQL so ProDoc can show visit linking history.
- **NOTE — What Python Auto-Maps & How: Auto-merges persisted MySQL abha_care_contexts rows with in-memory care_context_transactions for the requested patientId.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": 13,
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

**3. What Happens Inside Python Server**
- Queries abha_care_contexts WHERE PatientId = ? merged with in-memory care_context_transactions.

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Local MySQL query)`

**5. HTTP Status Codes**
- 200 OK — List of linked care contexts returned.
- 400 Bad Request — patientId missing in both URL and JSON body.

**6. Possible Failures & Error Causes**
- 400 patientId is required: patientId missing in both URL and body.

---

## 3. Milestone 3 (M3): HIU Consent & Health Information Transfer (APIs 11 to 16 + HIP 1-4)

### API 11: Initiate Consent Request (HIU)
- **Method & URL:** `POST http://localhost:8000/api/abdm/hiu/consent/init`
- **Why We Hit This API:** Requests patient consent on their ABHA app so ProDoc (acting as HIU) can fetch their medical records.
- **NOTE — What Python Auto-Maps & How: Auto-resolves patientAbhaAddress from DB if only patientId passed (and patientId if only patientAbhaAddress passed), clamps future toDate into valid past UTC, computes dataEraseAt, and sets HIU/requester IDs from .env.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "7",
  "purpose": "CAREMGT",
  "hiTypes": [
    "OPConsultation",
    "Prescription",
    "DiagnosticReport"
  ],
  "fromDate": "2025-12-04T00:00:00.000Z",
  "toDate": "2026-12-04T09:00:00.000Z",
  "dataEraseAt": "2027-01-04T00:00:00.000Z"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 13,
  "patientAbhaAddress": "<ABHA_ADDRESS@sbx>",
  "consentRequestId": "<CONSENT_REQUEST_UUID>",
  "dateRange": {
    "from": "2025-12-03T00:00:00.000Z",
    "to": "2026-12-03T00:00:00.000Z"
  },
  "purpose": {
    "text": "Care Management",
    "code": "CAREMGT",
    "refUri": "https://dev.abdm.gov.in"
  },
  "hiTypes": [
    "OPConsultation",
    "Prescription",
    "DiagnosticReport"
  ],
  "message": "Consent request submitted successfully"
}
```

**3. What Happens Inside Python Server**
- Resolves patientAbhaAddress, valid past dateRange, dataEraseAt, and HIU/requester identifiers from DB & config.
- Saves REQUESTED row in abha_consent_requests.
- Sends ABDM consent init payload to Gateway; patient receives notification in ABHA app.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://dev.abdm.gov.in/api/hiecm/consent/v3/request/init`
- **ABDM Request Body (JSON):**
```json
{
  "consent": {
    "purpose": {
      "text": "Care Management",
      "code": "CAREMGT",
      "refUri": "https://dev.abdm.gov.in"
    },
    "patient": {
      "id": "<ABHA_ADDRESS@sbx>"
    },
    "hiu": {
      "id": "<HIU_ID>"
    },
    "hip": null,
    "careContexts": null,
    "requester": {
      "name": "<FACILITY_NAME>",
      "identifier": {
        "type": "REGNO",
        "value": "<REQUESTER_ID>",
        "system": "https://abdm.gov.in"
      }
    },
    "hiTypes": [
      "OPConsultation",
      "Prescription",
      "DiagnosticReport"
    ],
    "permission": {
      "accessMode": "VIEW",
      "dateRange": {
        "from": "<ISO_UTC>",
        "to": "<ISO_UTC>"
      },
      "dataEraseAt": "<ISO_UTC>",
      "frequency": {
        "unit": "HOUR",
        "value": 0,
        "repeats": 0
      }
    }
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "http_status": "202 Accepted (callbacks /consent/request/on-init and /consent/request/notify deliver consentRequestId & consentArtefacts)"
}
```

**5. HTTP Status Codes**
- 200 OK — Consent request submitted (status: REQUESTED; upstream ABDM returns 202 Accepted).
- 400 Bad Request — Missing patientId/patientAbhaAddress or empty hiTypes.

**6. Possible Failures & Error Causes**
- 400 patientId or patientAbhaAddress is required: patient cannot be resolved.
- status=FAILED: ABDM Gateway rejected consent request (e.g. invalid patientAbhaAddress or bridge/HIU setup).

---

### API 12: Get Consent Request Status
- **Method & URL:** `POST http://localhost:8000/api/abdm/hiu/consent/status`
- **Why We Hit This API:** Polls whether the patient has approved (GRANTED) or denied the consent request in their ABHA app, and returns the granted consentArtefactIds.
- **NOTE — What Python Auto-Maps & How: Auto-resolves latest consent request by consentRequestId, AbdmRequestId, artefactId, or patientId (prioritizing GRANTED rows) updated by ABDM's /consent/request/notify webhook.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "consentRequestId": "<consentRequestId_FROM_API_11>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "consentRequestId": "<CONSENT_REQUEST_UUID>",
  "patientId": 13,
  "status": "GRANTED",
  "consentArtefactIds": [
    "<ARTEFACT_UUID>"
  ],
  "message": "Consent status retrieved successfully"
}
```

**3. What Happens Inside Python Server**
- Queries abha_consent_requests (updated by ABDM /consent/request/notify webhook) and returns status + artefact IDs.

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Reads abha_consent_requests updated by ABDM /api/v3/hiu/consent/request/notify webhook)`

**5. HTTP Status Codes**
- 200 OK — Consent status returned (REQUESTED / GRANTED / DENIED).
- 400 Bad Request — Both patientId and consentRequestId omitted.
- 404 Not Found — No consent request found in DB for that patientId or consentRequestId.
- 405 Method Not Allowed — Called with GET instead of POST.

**6. Possible Failures & Error Causes**
- 404 No consent request found: API 11 was not run for this patientId/consentRequestId.
- status=REQUESTED: Patient has not approved consent in the ABHA app yet.

---

### API 13: Get Consent Artefact Details
- **Method & URL:** `POST http://localhost:8000/api/abdm/hiu/consent/artefact`
- **Why We Hit This API:** Retrieves the granted consent artefact's exact permitted hiTypes and dateRange before initiating data transfer.
- **NOTE — What Python Auto-Maps & How: Auto-resolves the granted ConsentArtefactId, permitted hiTypes, and dateRange from abha_consent_requests by consentArtefactId or patientId.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "consentArtefactId": "<consentArtefactId_FROM_API_12>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "consentArtefactId": "<ARTEFACT_UUID>",
  "consentArtefact": {
    "status": "GRANTED",
    "hiTypes": [
      "OPConsultation",
      "Prescription",
      "DiagnosticReport"
    ],
    "dateRange": {
      "from": "<ISO_UTC>",
      "to": "<ISO_UTC>"
    }
  },
  "message": "Consent artefact retrieved successfully"
}
```

**3. What Happens Inside Python Server**
- Looks up GRANTED artefact in abha_consent_requests and returns permitted hiTypes and dateRange.

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Reads granted artefact from abha_consent_requests)`

**5. HTTP Status Codes**
- 200 OK — Granted artefact hiTypes and dateRange returned.
- 400 Bad Request — Both patientId and consentArtefactId omitted.
- 404 Not Found — No GRANTED consent artefact found (approve consent in ABHA app first).

**6. Possible Failures & Error Causes**
- 404 No granted consent artefact found: Patient must approve consent in ABHA app first (API 12 must show GRANTED).

---

### API 14: Request Health Information (HIU)
- **Method & URL:** `POST http://localhost:8000/api/abdm/hiu/health-information/request`
- **Why We Hit This API:** Starts a health-information data transfer request using an approved consent artefact and generates ephemeral Curve25519 Fidelius ECDH keys for end-to-end encryption.
- **NOTE — What Python Auto-Maps & How: Auto-resolves the patient's latest GRANTED consentArtefactId + dateRange from MySQL, auto-generates HIU Curve25519 keypair + nonce, persists decryption private key in RAM + abha_otp_sessions (HIU_KEY:{txnId}), auto-sets dataPushUrl, and forwards hiRequest to ABDM if dataPushUrl is HTTPS.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "7"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "REQUESTED",
  "patientId": 13,
  "consentArtefactId": "<ARTEFACT_UUID>",
  "transactionId": "<TRANSFER_TXN_UUID>",
  "requestId": "<REQUEST_UUID>",
  "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push",
  "gatewayStatus": "LOCAL_ONLY",
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {
      "expiry": "<ISO_UTC>",
      "parameters": "Curve25519/32byte random key",
      "keyValue": "<BASE64_PUBLIC_KEY>"
    },
    "nonce": "<BASE64_32_BYTE_NONCE>"
  },
  "message": "Health information request submitted successfully with Fidelius key material"
}
```

**3. What Happens Inside Python Server**
- Auto-resolves latest GRANTED consent artefact from abha_consent_requests.
- Generates Curve25519 keypair + 32-byte nonce via crypto_fidelius.generate_keypair() and saves private key in RAM & abha_otp_sessions (HIU_KEY:{txnId}).
- Saves REQUESTED transfer in abha_health_information_transfers (with DataPushUrl migration protection).
- If dataPushUrl starts with https:// (ngrok/public), also forwards hiRequest to ABDM /data-flow/v3/health-information/request.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST (when dataPushUrl is https://) https://dev.abdm.gov.in/api/hiecm/data-flow/v3/health-information/request`
- **ABDM Request Body (JSON):**
```json
{
  "hiRequest": {
    "consent": {
      "id": "<ARTEFACT_UUID>"
    },
    "dateRange": {
      "from": "<ISO_UTC>",
      "to": "<ISO_UTC>"
    },
    "dataPushUrl": "https://<ngrok>/api/abdm/hiu/data/push",
    "keyMaterial": {
      "cryptoAlg": "ECDH",
      "curve": "Curve25519",
      "dhPublicKey": {
        "expiry": "<ISO_UTC>",
        "parameters": "Curve25519/32byte random key",
        "keyValue": "<PUB_KEY>"
      },
      "nonce": "<NONCE>"
    }
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "http_status": "202 Accepted"
}
```

**5. HTTP Status Codes**
- 200 OK — HIU Fidelius keypair & transactionId created (status: REQUESTED).
- 400 Bad Request — Missing patientId or no approved (GRANTED) consent artefact exists for this patient.

**6. Possible Failures & Error Causes**
- 400 patientId is required: missing patientId.
- 400 No approved consent artefact found for patient: Complete API 11 -> ABHA app approve -> API 12 (GRANTED) first.

---

### HIP 1/4: Consent HIP on notify
- **Method & URL:** `POST http://localhost:8000/api/abdm/hip/consent/on-notify`
- **Aliases:** `http://localhost:8000/api/hiecm/consent/v3/request/hip/on-notify`, `http://localhost:8000/api/v3/consent/request/hip/notify`
- **Why We Hit This API:** Receives ABDM's granted consent notification to HIP and sends /hip/on-notify acknowledgment back to ABDM Gateway.
- **NOTE — What Python Auto-Maps & How: Handles BOTH ABDM Gateway's inbound {notification:{consentId, consentDetail}} + REQUEST-ID header AND manual {patientId} calls; auto-resolves patientId from abhaAddress, stores HIP_CONSENT:{cid}, auto-picks ConsentArtefactIds[0] (not ConsentRequestId), and marks consent GRANTED.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "consentId": "<consentArtefactId_OPTIONAL_AUTO_RESOLVED>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "consentId": "<CONSENT_ARTEFACT_UUID>",
  "requestId": "<ABDM_REQUEST_ID>",
  "patientId": "13",
  "gatewayStatus": "HTTP_202",
  "message": "Consent notification acknowledged successfully to ABDM Gateway"
}
```

**3. What Happens Inside Python Server**
- Handles both ABDM webhook {notification:{consentId, consentDetail}} + REQUEST-ID header and manual ProDoc {patientId}.
- Saves HIP consent context (HIP_CONSENT:{cid}) and updates abha_consent_requests Status='GRANTED'.
- POSTs acknowledgement to ABDM /consent/v3/request/hip/on-notify via abdm_http_request().

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://dev.abdm.gov.in/api/hiecm/consent/v3/request/hip/on-notify`
- **ABDM Request Body (JSON):**
```json
{
  "acknowledgement": {
    "status": "OK",
    "consentId": "<CONSENT_ARTEFACT_UUID>"
  },
  "response": {
    "requestId": "<ABDM_REQUEST_ID>"
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "http_status": "202 Accepted"
}
```

**5. HTTP Status Codes**
- 200 OK — Consent notification acknowledged (upstream ABDM returns 202 Accepted, or gatewayStatus=HTTP_400 on mismatched IDs).
- 400 Bad Request — Both consentId and patientId missing.

**6. Possible Failures & Error Causes**
- 400 consentId or patientId is required: neither patientId nor notification.consentId present.
- gatewayStatus HTTP_400: sent random/mismatched consentId or requestId that ABDM Gateway did not issue (ensure ABDM /hip/notify webhook reached server or pass real artefact consentId).

---

### HIP 2/4: HIP Health Information Response (on-request)
- **Method & URL:** `POST http://localhost:8000/api/abdm/hip/health-information/on-request`
- **Aliases:** `http://localhost:8000/api/hiecm/data-flow/v3/health-information/hip/on-request`, `http://localhost:8000/api/v3/hip/health-information/request`
- **Why We Hit This API:** Receives HIU data request routed by ABDM Gateway, captures external keyMaterial/dataPushUrl, and acknowledges sessionStatus='ACKNOWLEDGED' back to ABDM.
- **NOTE — What Python Auto-Maps & How: Captures inbound ABDM REQUEST-ID header + external hiRequest.keyMaterial + hiRequest.dataPushUrl, or auto-resolves transactionId & requestId from abha_health_information_transfers (API 14) when called with {patientId}.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_API_14>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "ACKNOWLEDGED",
  "transactionId": "<TRANSFER_TXN_UUID>",
  "requestId": "<REQUEST_UUID>",
  "gatewayStatus": "HTTP_202",
  "message": "Health information request acknowledged successfully to ABDM Gateway"
}
```

**3. What Happens Inside Python Server**
- Resolves transactionId & requestId from hiRequest / headers / abha_health_information_transfers.
- Persists external HIU keyMaterial & dataPushUrl if inbound from ABDM Gateway.
- POSTs sessionStatus=ACKNOWLEDGED to ABDM /data-flow/v3/health-information/hip/on-request.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://dev.abdm.gov.in/api/hiecm/data-flow/v3/health-information/hip/on-request`
- **ABDM Request Body (JSON):**
```json
{
  "hiRequest": {
    "transactionId": "<TRANSFER_TXN_UUID>",
    "sessionStatus": "ACKNOWLEDGED"
  },
  "response": {
    "requestId": "<REQUEST_UUID>"
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "http_status": "202 Accepted"
}
```

**5. HTTP Status Codes**
- 200 OK — Health info request acknowledged (upstream ABDM returns 202 Accepted, or gatewayStatus=HTTP_400 on unregistered local txnId).
- 400 Bad Request — Both transactionId and patientId missing.

**6. Possible Failures & Error Causes**
- 400 transactionId or patientId is required: both omitted.
- gatewayStatus HTTP_400: API 14 transactionId was local-only (not registered via HTTPS /health-information/request) or mismatched ABDM requestId.

---

### HIP 3/4: Calling Data Push URL (FHIR Bundle + Fidelius Encrypt & Send)
- **Method & URL:** `POST http://localhost:8000/api/abdm/hip/data/push-send`
- **Aliases:** `http://localhost:8000/api/abdm/hip/data-transfer/send`
- **Why We Hit This API:** Builds an NRCeS ABDM FHIR R4 Document Bundle for each clinical record, encrypts it with Fidelius Curve25519 + AES-GCM, and pushes it directly to the HIU's dataPushUrl.
- **NOTE — What Python Auto-Maps & How: If 'records' or 'dataPushUrl' are omitted, auto-loads records from abha_health_records/abha_care_contexts + patient demographics from DB, auto-builds an NRCeS ABDM FHIR R4 Document Bundle (Composition + Patient + Practitioner + Encounter + Condition/MedicationRequest/Observation/DiagnosticReport), auto-loads HIU Curve25519 keys from RAM/DB, encrypts via AES-GCM, pushes to dataPushUrl (in-process if local), decrypts, and marks transfer COMPLETED.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_API_14>",
  "records": [
    {
      "careContextReference": "OPD-2026-001",
      "hiType": "OPConsultation",
      "title": "OPD Consultation - Dr. Sharma",
      "date": "2026-12-03",
      "content": {
        "doctor": "Dr. Sharma",
        "diagnosis": "Viral Fever",
        "medications": [
          "Paracetamol 500mg BD"
        ],
        "vitals": {
          "Temperature": "101 F"
        },
        "notes": "Rest and hydration"
      }
    }
  ]
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": 13,
  "transactionId": "<TRANSFER_TXN_UUID>",
  "status": "COMPLETED",
  "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push",
  "deliveryStatus": "DELIVERED_IN_PROCESS",
  "recordsPushed": 1,
  "records": [
    {
      "recordId": "REC-XXXXX",
      "title": "OPD Consultation - Dr. Sharma",
      "hiType": "OPConsultation",
      "careContextReference": "OPD-2026-001",
      "fideliusEncrypted": true,
      "checksum": "<SHA256>",
      "fhirBundle": {
        "resourceType": "Bundle",
        "type": "document",
        "entry": [
          "..."
        ]
      }
    }
  ],
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {
      "keyValue": "<HIP_PUBLIC_KEY>"
    },
    "nonce": "<HIP_NONCE>"
  },
  "endpointCalled": "Calling Data push URL",
  "message": "HIP successfully transferred 1 medical records encrypted via Fidelius"
}
```

**3. What Happens Inside Python Server**
- Loads records from request body or DB (abha_health_records / abha_care_contexts) + patient demographics.
- Builds NRCeS FHIR R4 Document Bundle via fhir_builder.build_abdm_fhir_bundle() (Composition, Patient, Practitioner, Organization, Encounter, Condition/MedicationRequest/Observation/DiagnosticReport).
- Generates HIP Curve25519 keys, fetches HIU public key + nonce, encrypts bundle via crypto_fidelius.encrypt_health_data().
- POSTs encrypted bundle + keyMaterial to dataPushUrl (in-process receive_data_push if local, or HTTP POST if external); receive_data_push decrypts and marks transfer COMPLETED.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST (Direct HIP -> HIU dataPushUrl, not through ABDM Gateway) <dataPushUrl (e.g. http://localhost:8000/api/abdm/hiu/data/push or external HIU URL)>`
- **ABDM Request Body (JSON):**
```json
{
  "pageNumber": 0,
  "pageCount": 1,
  "transactionId": "<TRANSFER_TXN_UUID>",
  "patientId": "13",
  "entries": [
    {
      "content": "<AES_GCM_ENCRYPTED_FHIR_BUNDLE_B64>",
      "media": "application/fhir+json",
      "checksum": "<SHA256_HEX>",
      "careContextReference": "OPD-2026-001",
      "hiType": "OPConsultation",
      "display": "OPD Consultation - Dr. Sharma"
    }
  ],
  "keyMaterial": {
    "cryptoAlg": "ECDH",
    "curve": "Curve25519",
    "dhPublicKey": {
      "expiry": "<ISO_UTC>",
      "parameters": "Curve25519/32byte random key",
      "keyValue": "<HIP_PUB_KEY>"
    },
    "nonce": "<HIP_NONCE>"
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "status": "OK",
  "transactionId": "<TRANSFER_TXN_UUID>",
  "transferStatus": "COMPLETED",
  "recordsReceived": 1
}
```

**5. HTTP Status Codes**
- 200 OK — FHIR R4 Bundle built, encrypted, pushed, decrypted, and transfer marked COMPLETED.
- 400 Bad Request — Missing patientId/transactionId or no records/care contexts found for patient.
- 422 Unprocessable Entity — Fidelius AES-GCM decryption/integrity tag check failed on receiver.

**6. Possible Failures & Error Causes**
- 400 patientId or valid transactionId is required.
- 400 No records provided and no registered health records or care contexts found: pass records[] or run API 8 first.
- 422 Data integrity check failed: Fidelius AES-GCM tag/key mismatch (e.g. wrong/corrupted transactionId or mismatched HIU keypair).

---

### HIP 4/4: HIP Data Flow Notification Request
- **Method & URL:** `POST http://localhost:8000/api/abdm/hip/health-information/notify`
- **Aliases:** `http://localhost:8000/api/hiecm/data-flow/v3/health-information/notify`
- **Why We Hit This API:** Informs ABDM Gateway that the HIP has finished delivering the health records for each careContextReference.
- **NOTE — What Python Auto-Maps & How: Auto-resolves transactionId, consentArtefactId, and delivered careContextReferences from DB/session, wraps statusResponses inside statusNotification with hipId, and marks transfer COMPLETED.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_API_14>",
  "consentId": "<consentArtefactId_FROM_API_12>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "status": "TRANSFERRED",
  "transactionId": "<TRANSFER_TXN_UUID>",
  "consentId": "<CONSENT_ARTEFACT_UUID>",
  "gatewayStatus": "HTTP_202",
  "message": "HIP data flow notification sent successfully to ABDM Gateway"
}
```

**3. What Happens Inside Python Server**
- Resolves transactionId, consentId, and delivered careContextReferences from DB.
- Updates transfer status to COMPLETED and posts statusNotification (sessionStatus='TRANSFERRED', hipId, statusResponses) to ABDM Gateway.

**4. ABDM API Hit by Python Server**
- **Method & URL:** `POST https://dev.abdm.gov.in/api/hiecm/data-flow/v3/health-information/notify`
- **ABDM Request Body (JSON):**
```json
{
  "notification": {
    "consentId": "<CONSENT_ARTEFACT_UUID>",
    "transactionId": "<TRANSFER_TXN_UUID>",
    "doneAt": "<ISO_UTC>",
    "notifier": {
      "type": "HIP",
      "id": "<HIP_ID>"
    },
    "statusNotification": {
      "sessionStatus": "TRANSFERRED",
      "hipId": "<HIP_ID>",
      "statusResponses": [
        {
          "careContextReference": "OPD-2026-001",
          "hiStatus": "OK",
          "description": "Data delivered successfully"
        }
      ]
    }
  }
}
```
- **ABDM Response Body (JSON):**
```json
{
  "http_status": "202 Accepted"
}
```

**5. HTTP Status Codes**
- 200 OK — Notification sent (upstream ABDM returns 202 Accepted, or gatewayStatus=HTTP_400 on local-only txnId).
- 400 Bad Request — Missing transactionId, consentId, and patientId.

**6. Possible Failures & Error Causes**
- 400 transactionId, consentId, or patientId is required.
- gatewayStatus HTTP_400: ABDM Gateway only accepts /notify for transactionIds originated on ABDM Gateway (via HTTPS /health-information/request).

---

### API 15: Get Health Information Transfer Status
- **Method & URL:** `POST http://localhost:8000/api/abdm/hiu/health-information/status`
- **Why We Hit This API:** Checks whether the encrypted data push from HIP has completed (REQUESTED -> IN_PROGRESS -> COMPLETED) before listing records.
- **NOTE — What Python Auto-Maps & How: Auto-maps transfer lookup by transactionId, requestId, or latest row for patientId across MySQL (auto-migrating missing DataPushUrl column if needed) and in-memory health_info_transfers cache.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_API_14>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "transactionId": "<TRANSFER_TXN_UUID>",
  "patientId": 13,
  "status": "COMPLETED",
  "receivedAt": "<ISO_UTC>",
  "recordCount": 1,
  "message": "Health information transfer status retrieved successfully"
}
```

**3. What Happens Inside Python Server**
- Queries get_health_information_transfer() (MySQL abha_health_information_transfers + in-memory health_info_transfers cache).

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Local transfer tracking updated by /api/abdm/hiu/data/push)`

**5. HTTP Status Codes**
- 200 OK — Transfer status returned (REQUESTED / IN_PROGRESS / COMPLETED / FAILED).
- 400 Bad Request — Both patientId and transactionId omitted.
- 404 Not Found — No transfer record found in DB (run API 14 first, or check valid patientId/transactionId).
- 405 Method Not Allowed — Called with GET instead of POST.

**6. Possible Failures & Error Causes**
- 404 No health transfer record found: API 14 was never called for that patientId, or a literal placeholder like '<transactionId_FROM_STEP_4>' was sent instead of the real UUID.
- status=REQUESTED instead of COMPLETED: Step HIP 3/4 (push-send / data-transfer/send) has not been executed yet.

---

### API 16: List Received Health Records
- **Method & URL:** `POST http://localhost:8000/api/abdm/hiu/patients/records`
- **Why We Hit This API:** Returns the decrypted clinical health records and FHIR R4 Bundles once transfer status is COMPLETED.
- **NOTE — What Python Auto-Maps & How: Auto-resolves latest transactionId by patientId if omitted, verifies transfer Status == COMPLETED, queries DataJson from abha_health_records, and parses structured data + fhirBundle for Postman/ProDoc.**

**1. ProDoc → Python Request Body (JSON)**
```json
{
  "patientId": "13",
  "transactionId": "<transactionId_FROM_API_14>"
}
```

**2. Python → ProDoc Response Body (JSON)**
```json
{
  "success": true,
  "patientId": 13,
  "transactionId": "<TRANSFER_TXN_UUID>",
  "status": "COMPLETED",
  "records": [
    {
      "recordId": "REC-XXXXX",
      "hiType": "OPConsultation",
      "date": "2026-12-03",
      "sourceHipId": "<HIP_ID>",
      "display": "OPD Consultation - Dr. Sharma",
      "status": "AVAILABLE",
      "data": {
        "careContextReference": "OPD-2026-001",
        "fhirBundle": {
          "resourceType": "Bundle"
        }
      },
      "fhirBundle": {
        "resourceType": "Bundle",
        "type": "document",
        "entry": [
          "<Composition, Patient, Practitioner, Organization, Encounter, Condition/MedicationRequest/...>"
        ]
      }
    }
  ],
  "totalRecords": 1,
  "message": "Health records retrieved successfully"
}
```

**3. What Happens Inside Python Server**
- Verifies transfer Status == COMPLETED in abha_health_information_transfers.
- Queries abha_health_records including DataJson and parses data + fhirBundle.

**4. ABDM API Hit by Python Server**
- **Target:** `NONE (Reads decrypted FHIR Bundles from MySQL abha_health_records)`

**5. HTTP Status Codes**
- 200 OK — Returns NOT_REQUESTED / REQUESTED (empty records) or COMPLETED with decrypted fhirBundle records.
- 400 Bad Request — Both patientId and transactionId omitted.
- 405 Method Not Allowed — Called with GET instead of POST.

**6. Possible Failures & Error Causes**
- status=NOT_REQUESTED: API 14 not executed for this patientId.
- status=REQUESTED / IN_PROGRESS with records=[]: Data transfer not completed yet (run HIP 3/4 push-send first).

---

## 4. How the Python Server Works Internally (Architecture, Auto-Mapping & Failures)

### 4.1 How Python Receives Incoming Requests
- FastAPI ASGI Server (main.py) listens on 0.0.0.0:8000 (reachable by ProDoc/Postman on localhost/LAN and ABDM Gateway callbacks via ngrok).
- audit_logging_middleware intercepts every incoming request (except dashboard/polling paths), extracts patientId and abhaAddress, measures execution latency, and writes full request + response JSON to MySQL table abha_api_logs.
- FastAPI / Pydantic models (routes_abdm.py) validate JSON bodies with extra='allow' or field aliases (e.g., patientId/regNo, ABHAAddress/abhaAddress, flat vs nested NHA patient arrays).

### 4.2 How Python Processes Requests
- 1. Global Session & Auto-Retry (abdm_client.py): get_access_token() caches GLOBAL_ACCESS_TOKEN; abdm_http_request() and send_to_abdm() detect Gateway HTTP 401 expiry, regenerate the token, and replay the request transparently.
- 2. Citizen Token & Refresh (abha_service.py): M1 citizen calls attach citizen X-token. When ABDM returns ABDM-1006 (X-token expired), _refresh_m1_x_token() uses the stored R-token (refreshToken) to mint a new X-token, persists it, and retries (falling back to cached card/QR/profile if refresh is rejected).
- 3. Cryptography (crypto_abdm.py & crypto_fidelius.py): M1 Aadhaar/OTP/index values are encrypted with ABDM's RSA-2048 public cert (OAEP-SHA1); M3 health transfers generate Curve25519 ECDH keypairs + 32-byte nonces and encrypt/decrypt FHIR Bundles with HKDF-SHA256 + AES-GCM + SHA-256 checksum.
- 4. FHIR R4 Bundle & Persistence (fhir_builder.py & store.py): build_abdm_fhir_bundle() converts clinical JSON into NRCeS Document Bundles (Composition + Patient + Practitioner + Organization + Encounter + clinical resources). store.py initializes MySQL tables on startup and runs _ensure_table_columns() to auto-add evolved columns (e.g. DataPushUrl).
- 5. Async Webhooks (webhook_reader.py): Inbound ABDM callbacks (/api/v3/hip/token/on-generate-token, /on-carecontext, /hiu/consent/request/notify, /discover, /init, /confirm, /consent/request/hip/notify) match echoed REQUEST-ID / abhaAddress and immediately unblock waiting API calls or update DB status.

### 4.3 Complete Python Auto-Mapping Matrix
| Auto-Mapped Field | How Python Resolves & Maps It Automatically |
| --- | --- |
| **patientId (TMP-* Promotion)** | API 1 / API 3 Stage A issue provisional TMP-* IDs when patientId is omitted/null. Calling API 4, OPD Link, or API 8 with real patientId + tempPatientId (or matching ABHA) invokes promote_temp_patient_id(), migrating all MySQL tables & caches atomically. |
| **OTP & Search Sessions (txnId / searchTxnId / otpTxnId / verificationId)** | Saved in m1_searches, m1_enrolments, m1_otp_txns, and MySQL abha_otp_sessions keyed by txnId, patientId, mobile, and ABHANumber. Later stages auto-pick the latest session by patientId if IDs are omitted. |
| **180-Day linkToken (X-Link-Token)** | _find_cached_link_token() checks request body -> link_tokens RAM -> MySQL abha_tokens -> abha_patient_mapping.LinkToken case-insensitively by abhaAddress. Even if ProDoc patientId changes, passing abhaAddress reuses the saved 180-day token; if missing/expired, Python auto-calls ABDM /generate-token. |
| **Citizen X-token & R-token** | Saved per patientId AND abhaAddress in abha_tokens after API 2 / API 3 Stage C / OPD verify; auto-refreshed via R-token when ABDM returns ABDM-1006. |
| **Consent & Data Transfer (consentArtefactId / transactionId / dataPushUrl / keyMaterial)** | API 14 auto-resolves the latest GRANTED ConsentArtefactId & dateRange for patientId and persists HIU Fidelius keys in RAM + HIU_KEY:{txnId} so --reload restarts never lose decryption keys before Step HIP 3/4. |
| **User-Initiated Linking (linkRefNumber)** | /hip/patient/care-context/discover saves USER_INIT_TXN:{txnId}; /init saves patient + selected careContexts under USER_INIT_LINK:{linkRef}; /confirm extracts confirmation.linkRefNumber and confirms only those exact selected careContexts. |

### 4.4 HTTP Status Codes Reference (200, 202, 400, 401, 404, 405, 422, 429, 500, 502)
| HTTP Code | Meaning | When It Occurs & How It Is Handled |
| --- | --- | --- |
| **200 OK** | Request processed successfully (Standard HTTP Success) | ProDoc -> Python call succeeded and JSON response is returned (check 'success': true/false and 'status'). Note: M1 APIs 5/6/7 also return HTTP 200 with success=false + abdmStatus when citizen X-token fails after R-token retry. |
| **202 Accepted** | Accepted for asynchronous processing / Binary M1 response | ABDM Gateway accepted an async V3 request (/generate-token, /link/carecontext, /consent/request/init, /hip/on-notify, /on-request, /notify) and will push the outcome to webhook. Also returned by ABDM M1 /qrCode & /abha-card with binary PNG/PDF bytes. |
| **400 Bad Request** | Bad Request (Invalid or missing input / ABDM business rejection) | Missing required JSON fields (patientId, otp, aadhaarNumber, careContexts, hiTypes), wrong OTP/Aadhaar, no granted consent artefact for API 14, or ABDM errors like ABDM-1006 (X-token expired), ABDM-1092 (Duplicate link token), ABDM-9999 (Invalid reference number). |
| **401 Unauthorized** | Unauthorized (Expired or invalid ABDM Gateway Bearer token) | GLOBAL_ACCESS_TOKEN expired (20-min TTL) or invalid ABDM client credentials. Python automatically invalidates the token, generates a fresh accessToken, and retries once. |
| **404 Not Found** | Not Found (Missing route or DB record) | Typo/extra newline in URL path (e.g. /register%0Ajson), or no record exists yet in DB (API 12 consent not found, API 13 granted artefact not found, API 15 no transfer found for patientId/transactionId). |
| **405 Method Not Allowed** | Wrong HTTP Method (e.g. GET instead of POST) | Calling a POST-only endpoint with GET (e.g. opening http://localhost:8000/api/abdm/hiu/data/push or POST-only ProDoc routes in a web browser). |
| **422 Unprocessable Entity** | Validation Error or Fidelius Decryption Integrity Failure | FastAPI/Pydantic rejects malformed JSON, missing request body, or wrong field type; or /api/abdm/hiu/data/push fails Fidelius Curve25519 + AES-GCM tag verification. |
| **429 Too Many Requests** | Rate Limit Exceeded on ABDM Sandbox | Too many OTP / search / token requests sent to ABDM within a short window; wait briefly before retrying. |
| **500 Internal Server Error** | Unexpected Middleware Server Error | Unhandled runtime exception in Python or unexpected environment/crypto failure (check uvicorn terminal logs). |
| **502 Bad Gateway** | Upstream ABDM Gateway Error or Unreachable | ABDM /sessions authentication failed, ABDM public certificate fetch failed, or ABDM returned an unexpected non-JSON response without expected fields (like missing txnId). |

### 4.5 Every Failure Scenario Explained (Errors, Root Causes & Resolutions)
| Error / Status | Root Cause | How Python Handles / How to Resolve |
| --- | --- | --- |
| **HTTP 401 Invalid Credentials / Gateway Token Expired** | ABDM Gateway accessToken expired (20-min TTL). | abdm_http_request() and send_to_abdm() automatically invalidate GLOBAL_ACCESS_TOKEN, fetch a fresh token, and retry once. |
| **HTTP 400 ABDM-1006 / ABDM-1007 (X-token expired)** | Citizen X-token expired (~15-30 min TTL on ABDM). | _refresh_m1_x_token() automatically calls /profile/account/request/token (or PHR token refresh) with R-token and retries. If R-token is missing/expired too, returns cached profile/card/QR if previously saved, else asks to re-verify OTP. |
| **HTTP 202 Accepted on M1 Card/QR GET** | ABDM M1 /qrCode and /abha-card return binary PNG bytes with status 202 Accepted instead of 200 OK. | _m1_get_first_200() accepts all 2xx statuses (200 <= status_code < 300) and encodes binary bytes to Base64. |
| **HTTP 400 ABDM-1092 Duplicate Link token request** | ABDM already issued an active 180-day linkToken for (HIP_ID, abhaAddress) earlier (e.g. on another DB/PC), so ABDM refuses generating another. | Pass the saved 'linkToken' in API 8 body, sync abha_tokens/abha_patient_mapping rows from DB, or test with a fresh abhaAddress. |
| **HTTP 400 ABDM-9999 Invalid reference number on /confirm** | Gateway /confirm sends only confirmation{token, linkRefNumber} without patient[]; earlier code sent empty referenceNumber=''. | Fixed: /init now saves patient + careContexts keyed by USER_INIT_LINK:{linkRef}, and /confirm restores them cleanly. |
| **HTTP 404 No health transfer record found / Unknown column 'DataPushUrl'** | API 14 not run yet, literal '<transactionId_FROM_STEP_4>' placeholder sent, or legacy MySQL table lacked DataPushUrl column. | store._ensure_table_columns() auto-adds DataPushUrl via ALTER TABLE on startup/error + in-memory cache fallback; always pass real patientId and UUID from API 14. |
| **HTTP 400 No approved consent artefact found (API 14)** | Patient has not approved Consent Request (API 11) in ABHA app yet. | Approve consent in ABHA app and verify API 12 returns status='GRANTED' before calling API 14. |
| **HTTP 422 Data integrity check failed (Fidelius)** | Encrypted payload tampered, corrupted transactionId, or mismatched HIU Curve25519 private key/nonce. | Ensure API 14 was run cleanly for that transactionId (keys persist in HIU_KEY:{txnId}) before running HIP 3/4 push-send. |
| **HTTP 400 on /api/v3/consent/request/hip/notify or gatewayStatus HTTP_400 on HIP callbacks** | Earlier code ignored notification.consentId & REQUEST-ID headers or sent local-only transactionIds to ABDM Gateway. | Fixed: /hip/notify now parses notification.consentId + REQUEST-ID headers, /hip/health-information/notify nests statusResponses under statusNotification, and API 14 forwards hiRequest to ABDM when dataPushUrl is HTTPS (ngrok). |