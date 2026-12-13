# ProDoc ABDM — Single-File Reference Bundle (VB.NET Integration)

Compiled from the live Python middleware for the VB.NET (`ProDoc`) developer:
1. **Quick Endpoint Map** (OTP Send, OTP Verify, Account Selection / Verify User, Get ABHA Profile, Link Patient)
2. **FastAPI Endpoints & Request Schemas** ([`routes_abdm.py`](routes_abdm.py) + key profile handlers from [`abha_service.py`](abha_service.py))
3. **Outbound HTTPX & Proxy Client** ([`abdm_client.py`](abdm_client.py))
4. **Python Configuration & Proxy/API Settings** ([`config.py`](config.py))

---

## Quick Map for VB.NET (`frmRegisterABHAPatient` / ProDoc M1)

> **Base URL (Middleware):** `http://127.0.0.1:8000` *(or your hosted Python server IP, e.g. `http://192.168.x.x:8000`)*.
> VB.NET calls the Python middleware directly over LAN/localhost (no proxy needed in VB.NET for localhost/LAN); Python handles ABDM Gateway auth, RSA encryption, and outbound proxy routing (`ABDM_PROXY_URL` + `ABDM_PROXY_AUTO_DETECT=1`).

| Flow Step | Method | Endpoint (Aliases Supported) | Primary Handler |
|---|---|---|---|
| **Send OTP (Existing Patient OPD)** | `POST` | `/api/abdm/register-patient/send-otp` (`/abhano-send-otp`, `/api/abdm/abha/send-otp`) | `prodoc_register_patient_send_otp` -> `abha_service.send_patient_abha_otp` |
| **Verify OTP (Existing Patient OPD)** | `POST` | `/api/abdm/register-patient/verify-otp` (`/abhano-verify-otp`, `/api/abdm/abha/verify-otp`) | `prodoc_register_patient_verify_otp` -> `abha_service.verify_patient_abha_otp` |
| **Verify Selected User** | `POST` | `/api/abdm/register-patient/verify-user` (`/api/abdm/abha/verify-user`, `/api/abdm/profile/login/verify/user`) | `prodoc_verify_user` -> `abha_service.verify_user_account` |
| **Get ABHA Profile (2-in-1 for VB.NET)** | `POST` / `GET` | `/api/abdm/register-patient/get-abha-profile` (`/select-account`, `/profile-details`, `/get-profile`, `/api/abdm/profile/account`, `/api/abdm/patients/abha-profile-details`) | `prodoc_get_profile_details` -> `abha_service.select_account_get_profile` |
| **Link ABHA to Patient** | `POST` | `/api/abdm/register-patient/link` (`/api/abdm/abha/link-patient`) | `prodoc_register_patient_link` -> `abha_service.register_patient_abha_link` |
| **API 1 — Enrol Request OTP** | `POST` | `/api/abdm/patients/register` | `register_patient` -> `abha_service.enrol_request_otp` |
| **API 2 — Enrol Verify OTP** | `POST` | `/api/abdm/patients/verify-otp` | `verify_enrolment_otp` -> `abha_service.enrol_verify_otp` |
| **API 3 — Multi-stage ABHA Search / OTP** | `POST` | `/api/abdm/abha/search` (`action`: `SEARCH` \| `REQUEST_OTP` \| `VERIFY_OTP`) | `search_existing_abha` -> `abha_service.search_abha` |
| **API 4 — Link Existing ABHA** | `POST` | `/api/abdm/patients/link-existing` (`/api/abdm/abha/link-existing`) | `link_existing_abha` -> `abha_service.link_existing_abha` |
| **API 5 — Get Linked Patient Profile** | `GET` / `POST` | `/api/abdm/patients/profile` (`/api/abdm/patients/{patientId}/profile`) | `get_patient_abha_profile_post` / `_by_path` -> `abha_service.get_patient_profile` |

### `.env` Proxy & Database Variables Used by Python
```env
ABDM_PROXY_URL=http://<PROXY_USER>:<PROXY_PASS>@<PROXY_HOST>:<PROXY_PORT>
ABDM_PROXY_AUTO_DETECT=1   # 1 = uses proxy when reachable, direct Wi-Fi when unreachable; 0 = strict proxy
HTTPX_TRUST_ENV=0          # 0 = ignore Windows OS proxy settings so stale OS proxy doesn't trigger 407
MYSQL_HOST=<MYSQL_HOST>      # Or 127.0.0.1 for local MySQL
MYSQL_PORT=3306
```

---

## 1. FastAPI Endpoints & Schemas (`routes_abdm.py` & `abha_service.py`)

### Request Schemas (`routes_abdm.py`, lines 262–391)

```python
class RegisterPatientRequest(BaseModel):
    patientId: int | str | None = None
    name: str | None = None
    dob: str | None = None
    gender: str | None = None
    mobile: str | None = None
    aadhaarNumber: str
    consent: bool = True


class VerifyEnrolmentOtpRequest(BaseModel):
    patientId: int | str | None = None
    transactionId: str | None = None
    otp: str
    mobile: str | None = None


class AbhaSearchRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    action: str = "SEARCH"  # "SEARCH", "REQUEST_OTP", "VERIFY_OTP"
    patientId: int | str | None = None
    searchType: str | None = "MOBILE"
    searchValue: str | None = None
    mobile: str | None = None
    searchTxnId: str | None = None
    selectedIndex: int | None = None
    abhaAddress: str | None = None
    ABHAAddress: str | None = None
    abhaNumber: str | None = None
    ABHANumber: str | None = None
    verificationMode: str | None = "mobile"
    otpTxnId: str | None = None
    otp: str | None = None


class LinkExistingAbhaRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    patientId: int | str | None = None
    tempPatientId: str | None = None
    abhaNumber: str | None = None
    ABHANumber: str | None = None
    abhaAddress: str | None = None
    ABHAAddress: str | None = None
    verificationId: str | None = None
    dob: str | None = None
    name: str | None = None
    gender: str | None = None


class ProDocSendOtpRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    mobile: str | None = None
    mobileNo: str | None = None
    abhaAddress: str | None = None
    ABHAAddress: str | None = None
    abhaNumber: str | None = None
    ABHANumber: str | None = None
    searchValue: str | None = None
    patientId: int | str | None = None
    regNo: int | str | None = None


class ProDocVerifyOtpRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    mobile: str | None = None
    mobileNo: str | None = None
    abhaAddress: str | None = None
    ABHAAddress: str | None = None
    abhaNumber: str | None = None
    ABHANumber: str | None = None
    transactionId: str | None = None
    txnId: str | None = None
    otp: str | None = None
    patientId: int | str | None = None
    regNo: int | str | None = None


class ProDocRegisterAbhaRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    regNo: int | str | None = None
    abhaNumber: str | None = None
    ABHANumber: str | None = None
    abhaAddress: str | None = None
    ABHAAddress: str | None = None
    firstName: str | None = None
    middleName: str | None = None
    lastName: str | None = None
    name: str | None = None


class ProDocVerifyUserRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    ABHANumber: str | None = None
    abhaNumber: str | None = None
    txnId: str | None = None
    transactionId: str | None = None
    patientId: int | str | None = None
    regNo: int | str | None = None
    token: str | None = None
    t_token: str | None = None


class ProDocProfileDetailsRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    regNo: int | str | None = None
    token: str | None = None
    x_token: str | None = None
    enteredData: dict | None = None


class PatientAbhaProfileRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    patientId: str | None = None
    regNo: str | None = None
```

### OTP & ABHA Profile FastAPI Endpoints (`routes_abdm.py`, lines 3730–3960)

```python
@router.post("/api/abdm/patients/register", tags=["ProDoc API 1"])
async def register_patient(req: RegisterPatientRequest):
    """
    ProDoc API 1: Register Patient / Generate ABHA Enrolment OTP.
    Python RSA-encrypts Aadhaar, calls ABDM, and returns status: OTP_PENDING.
    """
    return await abha_service.enrol_request_otp(req.model_dump())


@router.post("/api/abdm/patients/verify-otp", tags=["ProDoc API 2"])
async def verify_enrolment_otp(req: VerifyEnrolmentOtpRequest):
    """
    ProDoc API 2: Verify ABHA Enrolment OTP.
    Python RSA-encrypts OTP, verifies with ABDM, saves tokens securely, and returns masked ABHA details.
    """
    return await abha_service.enrol_verify_otp(req.model_dump())


@router.post("/api/abdm/abha/search", tags=["ProDoc API 3"])
async def search_existing_abha(req: AbhaSearchRequest):
    """
    ProDoc API 3: Search Existing ABHA (3 stages in 1 route by action):
      - action='SEARCH': Searches ABHA by mobile, returns candidate list.
      - action='REQUEST_OTP': Selects candidate index, requests login OTP.
      - action='VERIFY_OTP': Verifies OTP, returns verificationId.
    """
    return await abha_service.search_abha(req.model_dump())


@router.post("/api/abdm/patients/link-existing", tags=["ProDoc API 4"])
@router.post("/api/abdm/abha/link-existing", tags=["ProDoc API 4"])
async def link_existing_abha(req: LinkExistingAbhaRequest):
    """
    ProDoc API 4: Link Existing ABHA to ProDoc Patient.
    Validates verificationId from API 3 VERIFY_OTP stage and persists mapping (local operation).
    """
    return await abha_service.link_existing_abha(req.model_dump())


@router.post("/api/abdm/patients/profile", tags=["ProDoc API 5"])
@router.post("/api/abdm/patients/abha-profile", tags=["ProDoc API 5"])
@router.post("/api/abdm/abha/profile", tags=["ProDoc API 5"])
async def get_patient_abha_profile_post(req: PatientAbhaProfileRequest):
    """ProDoc API 5: Get Patient ABHA Profile (POST with JSON body)."""
    pid = req.patientId or req.regNo or ""
    return await abha_service.get_patient_profile(pid)


@router.post("/api/abdm/patients/{patientId}/profile", tags=["ProDoc API 5"])
@router.get("/api/abdm/patients/{patientId}/profile", tags=["ProDoc API 5"])
@router.post("/api/abdm/patients/{patientId}/abha-profile", tags=["ProDoc API 5"])
@router.get("/api/abdm/patients/{patientId}/abha-profile", tags=["ProDoc API 5"])
async def get_patient_abha_profile_by_path(patientId: str):
    """ProDoc API 5: Get Patient ABHA Profile with patientId in URL path."""
    return await abha_service.get_patient_profile(patientId)


# ==============================================================================
# ProDoc OPD: Register ABHA to Existing Patient (frmRegisterABHAPatient)
# ==============================================================================

@router.post("/api/abdm/register-patient/abhano-send-otp", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/register-patient/send-otp", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/abha/send-otp", tags=["ProDoc OPD ABHA"])
async def prodoc_register_patient_send_otp(
    req: ProDocSendOtpRequest,
    patientId: str | None = None,
    regNo: str | None = None,
    x_patient_id: str | None = Header(None, alias="X-Patient-Id"),
):
    """
    Called by ProDoc frmRegisterABHAPatient (btnSendOTP).
    Sends login OTP via ABDM to verify and map ABHA to an existing patient.
    Supports both ABHA Number (abhano-send-otp) and Mobile Number (send-otp).
    Accepts patientId from request body, query params (?patientId=), or header (X-Patient-Id).
    """
    data = req.model_dump()
    if not data.get("patientId"):
        if patientId:
            data["patientId"] = patientId
        elif regNo:
            data["patientId"] = regNo
        elif x_patient_id:
            data["patientId"] = x_patient_id
    return await abha_service.send_patient_abha_otp(data)


@router.post("/api/abdm/register-patient/abhano-verify-otp", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/register-patient/verify-otp", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/abha/verify-otp", tags=["ProDoc OPD ABHA"])
async def prodoc_register_patient_verify_otp(
    req: ProDocVerifyOtpRequest,
    patientId: str | None = None,
    regNo: str | None = None,
    x_patient_id: str | None = Header(None, alias="X-Patient-Id"),
):
    """
    Called by ProDoc frmRegisterABHAPatient (btnVerifyOTP).
    Verifies OTP with ABDM and returns ABHA Number, ABHA Address, Name, Gender, DOB.
    Supports both abhano-verify-otp and verify-otp.
    Accepts patientId from request body, query params (?patientId=), or header (X-Patient-Id).
    """
    data = req.model_dump()
    if not data.get("patientId"):
        if patientId:
            data["patientId"] = patientId
        elif regNo:
            data["patientId"] = regNo
        elif x_patient_id:
            data["patientId"] = x_patient_id
    return await abha_service.verify_patient_abha_otp(data)


@router.post("/api/abdm/register-patient/verify-user", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/abha/verify-user", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/profile/login/verify/user", tags=["ProDoc OPD ABHA"])
async def prodoc_verify_user(req: ProDocVerifyUserRequest):
    """
    Called after Verify OTP when user selects an ABHA account.
    Calls ABDM: POST /abha/api/v3/profile/login/verify/user
    Returns token required for profile details.
    """
    return await abha_service.verify_user_account(req.model_dump())


@router.post("/api/abdm/register-patient/get-abha-profile", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/register-patient/select-account", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/register-patient/profile-details", tags=["ProDoc OPD ABHA"])
@router.get("/api/abdm/register-patient/profile-details", tags=["ProDoc OPD ABHA"])
@router.get("/api/abdm/profile/account", tags=["ProDoc OPD ABHA"])
@router.get("/api/abdm/register-patient/get-profile", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/profile/account", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/register-patient/get-profile", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/patients/abha-profile-details", tags=["ProDoc OPD ABHA"])
async def prodoc_get_profile_details(
    request: Request,
    patientId: str | None = None,
    x_token: str | None = Header(None, alias="X-token"),
    x_token_lower: str | None = Header(None, alias="x-token"),
    authorization: str | None = Header(None),
):
    """
    Called by VB.NET btnSelectABHAAccount_Click -> GetABHAProfile():
    Performs BOTH ABDM calls internally:
      1. Verify User API (POST /profile/login/verify/user) -> receives X-Token
      2. Get Profile Details API (GET /profile/account) -> receives full profile
    Returns First Name, Middle Name, Last Name, DOB, Gender, ABHANumber, ABHAAddress in ONE response to VB.NET.
    """
    body_data = {}
    if request.method == "POST":
        try:
            body_data = await request.json()
            if not isinstance(body_data, dict):
                body_data = {}
        except Exception:
            body_data = {}

    eff_token = (
        body_data.get("token")
        or body_data.get("X-token")
        or body_data.get("x_token")
        or x_token
        or x_token_lower
        or (authorization if authorization and "Bearer" in authorization else None)
        or ""
    )

    data = dict(body_data)
    if eff_token:
        data["token"] = eff_token
    if patientId:
        data.setdefault("patientId", patientId)

    return await abha_service.select_account_get_profile(data)


@router.post("/api/abdm/register-patient/link", tags=["ProDoc OPD ABHA"])
@router.post("/api/abdm/abha/link-patient", tags=["ProDoc OPD ABHA"])
async def prodoc_register_patient_link(req: ProDocRegisterAbhaRequest):
    """
    Called by ProDoc frmRegisterABHAPatient (btnRegisterABHA).
    Confirms and records linking between patient Reg. No. and ABHA details.
    """
    return await abha_service.register_patient_abha_link(req.model_dump())
```

### Combined VB.NET Profile Flow (`abha_service.py`, lines 1412–1531 & 2647–2674)

```python
async def get_patient_profile(patient_id: str) -> dict:
    """
    ProDoc API 5: Retrieves patient's ABHA profile.
    Uses stored ABHA X-token to query ABDM, with local fallback for linked patients.
    """
    patient_id = str(patient_id or "").strip()
    if not patient_id:
        return {
            "success": False,
            "errorCode": "ABHA_PROFILE_NOT_FOUND",
            "message": "patientId is required",
        }

    token_entry = _resolve_m1_token_for_patient(patient_id)
    if token_entry and token_entry.get("token"):
        try:
            x_token = token_entry["token"]
            login_mode = token_entry.get("loginMode", "")
            prof_urls = (
                [config.ABHA_PHR_PROFILE_URL, config.ABHA_PROFILE_ACCOUNT_URL]
                if login_mode == "abha-address"
                else [config.ABHA_PROFILE_ACCOUNT_URL, config.ABHA_PHR_PROFILE_URL]
            )
            log.info("[API 5] Fetching live ABHA profile for patientId=%s", patient_id)
            r, _, _ = await _m1_get_first_200(prof_urls, x_token, patient_id=patient_id, token_entry=token_entry)

            if r is not None and 200 <= r.status_code < 300:
                profile = r.json()
                m1_patient_profiles[patient_id] = profile

                raw_num = str(profile.get("ABHANumber") or profile.get("abhaNumber") or "").replace("-", "")
                raw_addr = profile.get("preferredAbhaAddress") or profile.get("abhaAddress") or ""
                dob = (
                    f"{profile.get('yearOfBirth')}-{str(profile.get('monthOfBirth', '')).zfill(2)}-{str(profile.get('dayOfBirth', '')).zfill(2)}"
                    if profile.get("yearOfBirth") and profile.get("monthOfBirth") and profile.get("dayOfBirth")
                    else str(profile.get("dob") or profile.get("dateOfBirth") or profile.get("yearOfBirth") or "").strip()
                )

                return {
                    "success": True,
                    "patientId": to_patient_id_num(patient_id),
                    "abhaProfile": {
                        "ABHANumber": raw_num,
                        "ABHAAddress": raw_addr,
                        "name": profile.get("name") or "",
                        "gender": profile.get("gender") or "",
                        "dob": dob,
                    },
                    "message": "ABHA profile retrieved successfully",
                }
        except Exception as exc:
            log.warning("[API 5] Live profile fetch failed, falling back to local: %s", exc)
    # ... falls back to MySQL linked patient record in abha_patient_mapping ...


async def select_account_get_profile(data: dict) -> dict:
    """
    Combined 2-in-1 endpoint called by VB.NET GetABHAProfile():
    1. Internally calls ABDM Verify User API (POST /abha/api/v3/profile/login/verify/user)
       with ABHANumber & txnId to receive authentication token (X-Token).
    2. Internally calls ABDM Get Profile Details API (GET /abha/api/v3/profile/account)
       passing X-token in header to retrieve First Name, Middle Name, Last Name, DOB, Gender, etc.
    3. Returns full profile details to VB.NET in ONE response.
    """
    # Step 1: Verify User with ABDM
    verify_res = await verify_user_account(data)
    user_token = verify_res.get("token") or ""

    # Step 2: Get Profile Details using the token
    prof_data = dict(data)
    if user_token:
        prof_data["token"] = user_token
    if verify_res.get("patientId"):
        prof_data["patientId"] = verify_res["patientId"]
    if verify_res.get("ABHANumber"):
        prof_data["ABHANumber"] = verify_res["ABHANumber"]
    if verify_res.get("ABHAAddress"):
        prof_data["ABHAAddress"] = verify_res["ABHAAddress"]

    res = await get_patient_profile_details(prof_data)
    if not res.get("token") and user_token:
        res["token"] = user_token
    return res
```

---

## 2. Outbound HTTPX & Proxy Client (`abdm_client.py`)

```python
"""Outbound ABDM client: session auth, headers, bridge URL update, and link token calls."""
import ipaddress
import logging
import socket
import time
import uuid
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException

import config
from store import hit_breakpoint, now_iso, sent_requests, token_cache

log = logging.getLogger("abdm-client")


# ==============================================================================
# GLOBAL SESSION ACCESS TOKEN STATE (Senior Requirement 1)
# Stored in global variables so any Postman/ProDoc call reuses the active token.
# If expired, a fresh accessToken is automatically generated from ABDM Gateway.
# ==============================================================================
GLOBAL_ACCESS_TOKEN: str | None = None
GLOBAL_ACCESS_TOKEN_EXPIRY: float = 0.0  # Unix timestamp when token expires


def get_global_session_status() -> dict:
    """Inspect current GLOBAL_ACCESS_TOKEN status and remaining validity."""
    now = time.time()
    is_valid = bool(GLOBAL_ACCESS_TOKEN and now < GLOBAL_ACCESS_TOKEN_EXPIRY)
    remaining = max(0, int(GLOBAL_ACCESS_TOKEN_EXPIRY - now)) if is_valid else 0
    return {
        "has_token": bool(GLOBAL_ACCESS_TOKEN),
        "is_valid": is_valid,
        "expires_in_seconds": remaining,
        "token_preview": (GLOBAL_ACCESS_TOKEN[:25] + "...") if GLOBAL_ACCESS_TOKEN else None,
    }


_proxy_reachability_cache: dict[str, tuple[bool, float]] = {}
_PROXY_CHECK_TTL_SECONDS = 15.0


def invalidate_proxy_cache() -> None:
    """Clear cached proxy reachability status so network changes take effect immediately."""
    _proxy_reachability_cache.clear()


def is_loopback_url(url: str | None) -> bool:
    """Return True for localhost / 127.0.0.1 / ::1 URLs."""
    if not url:
        return False
    host = (urlparse(str(url)).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def should_bypass_proxy(url: str | None) -> bool:
    """Return True for loopback or private LAN URLs (e.g. 127.0.0.1, localhost, 192.168.x.x)."""
    if not url:
        return False
    if is_loopback_url(url):
        return True
    host = (urlparse(str(url)).hostname or "").strip().lower()
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        return host.endswith(".local")


def _is_proxy_reachable(proxy_url: str, timeout: float = 0.35) -> bool:
    """Check TCP connectivity to configured proxy host:port (cached for 15s)."""
    now = time.time()
    cached = _proxy_reachability_cache.get(proxy_url)
    if cached is not None and (now - cached[1]) < _PROXY_CHECK_TTL_SECONDS:
        return cached[0]

    parsed = urlparse(proxy_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 8080)
    if not host:
        return False

    reachable = False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            reachable = True
    except OSError:
        reachable = False

    prev = cached[0] if cached is not None else None
    _proxy_reachability_cache[proxy_url] = (reachable, now)
    if prev != reachable:
        log.info(
            "[ABDM-PROXY] Proxy %s:%s %s (%s)",
            host,
            port,
            "CONNECTED -> routing ABDM APIs via proxy" if reachable else "not reachable -> using direct connection",
            "auto-detect" if config.ABDM_PROXY_AUTO_DETECT else "strict",
        )
    return reachable


def resolve_effective_proxy() -> str | None:
    """Return ABDM_PROXY_URL when configured and (in auto-detect mode) currently reachable."""
    if not config.ABDM_PROXY_URL:
        return None
    if not config.ABDM_PROXY_AUTO_DETECT:
        return config.ABDM_PROXY_URL
    return config.ABDM_PROXY_URL if _is_proxy_reachable(config.ABDM_PROXY_URL) else None


def format_proxy_error_detail(exc: Exception, url: str = "") -> str:
    """Build a clear diagnostic message when outbound ABDM calls fail due to proxy or network errors."""
    msg = str(exc) or exc.__class__.__name__
    target = f" ({url})" if url else ""
    if isinstance(exc, httpx.ProxyError) or "407" in msg:
        return (
            f"Proxy authentication required{target} ({msg}). "
            "Set ABDM_PROXY_URL=http://USERNAME:PASSWORD@PROXY_HOST:PORT in .env if behind an authenticating proxy, "
            "or set HTTPX_TRUST_ENV=0 in .env (and clear HTTP_PROXY/HTTPS_PROXY) if direct internet access should be used."
        )
    if isinstance(exc, httpx.ConnectError) or "all connection attempts failed" in msg.lower():
        if not config.HTTPX_TRUST_ENV and not config.ABDM_PROXY_URL:
            return (
                f"Cannot reach ABDM Gateway directly{target}: {msg}. "
                "Your network appears to block direct internet with HTTPX_TRUST_ENV=0; either switch to unrestricted Wi-Fi/hotspot "
                "or set ABDM_PROXY_URL=http://USERNAME:PASSWORD@PROXY_HOST:PORT (and HTTPX_TRUST_ENV=1) in .env."
            )
        return (
            f"Network connection failed calling ABDM Gateway{target}: {msg}. "
            "Check internet/VPN connectivity or ABDM_PROXY_URL / HTTPX_TRUST_ENV in .env."
        )
    if isinstance(exc, httpx.TimeoutException):
        return f"Request to ABDM Gateway timed out{target}: {msg}."
    return f"Outbound HTTP request error{target} ({msg}). Check network or ABDM_PROXY_URL / HTTPX_TRUST_ENV in .env."


def build_httpx_client(
    timeout: float | None = None,
    *,
    url: str | None = None,
    bypass_proxy: bool = False,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient honoring ABDM_PROXY_URL (auto-detected) while bypassing local/LAN URLs."""
    local_bypass = bypass_proxy or should_bypass_proxy(url)
    effective_proxy = None if local_bypass else resolve_effective_proxy()
    kwargs: dict[str, Any] = {
        "timeout": timeout if timeout is not None else config.HTTP_TIMEOUT,
        "trust_env": False if (local_bypass or effective_proxy) else config.HTTPX_TRUST_ENV,
    }
    if effective_proxy:
        kwargs["proxy"] = effective_proxy
    return httpx.AsyncClient(**kwargs)


def make_headers(
    request_id: str,
    with_hip: bool = False,
    hip_id: str | None = None,
    link_token: str | None = None,
) -> dict:
    """Build mandatory ABDM v3 request headers."""
    headers = {
        "Content-Type": "application/json",
        "REQUEST-ID": request_id,
        "TIMESTAMP": now_iso(),
        "X-CM-ID": config.CM_ID,
    }
    if with_hip:
        headers["X-HIP-ID"] = hip_id or config.HIP_ID
    if link_token:
        headers["X-LINK-TOKEN"] = link_token
    return headers


async def get_access_token(force_refresh: bool = False) -> str:
    """
    Fetch ABDM gateway accessToken or reuse cached token from GLOBAL_ACCESS_TOKEN.
    Senior Requirement 1:
      - Uses GLOBAL_ACCESS_TOKEN if active.
      - If expired or not set, generates new token from ABDM Gateway and updates global variable.
    """
    global GLOBAL_ACCESS_TOKEN, GLOBAL_ACCESS_TOKEN_EXPIRY
    now = time.time()

    # 1. Check if global variable has a valid active token
    if (
        not force_refresh
        and GLOBAL_ACCESS_TOKEN
        and now < (GLOBAL_ACCESS_TOKEN_EXPIRY - config.TOKEN_REFRESH_BUFFER_SECONDS)
    ):
        return GLOBAL_ACCESS_TOKEN

    # 2. Token is missing or expired -> Generate fresh session token from ABDM
    body = {
        "clientId": config.CLIENT_ID,
        "clientSecret": config.CLIENT_SECRET,
        "grantType": "client_credentials",
    }
    try:
        async with build_httpx_client(config.HTTP_TIMEOUT, url=config.SESSION_URL) as client:
            r = await client.post(config.SESSION_URL, json=body, headers=make_headers(str(uuid.uuid4())))
    except httpx.RequestError as exc:
        invalidate_proxy_cache()
        detail = format_proxy_error_detail(exc, config.SESSION_URL)
        log.error("[ABDM-CLIENT] Transport error during session generation: %s", detail)
        raise HTTPException(502, detail) from exc
    if r.status_code != 200:
        raise HTTPException(502, f"ABDM session generation failed ({r.status_code}): {r.text}")

    data = r.json()
    expires_in = int(data.get("expiresIn", config.TOKEN_EXPIRY_FALLBACK))

    # Update Global Variables
    GLOBAL_ACCESS_TOKEN = data["accessToken"]
    GLOBAL_ACCESS_TOKEN_EXPIRY = now + expires_in

    # Also keep store.py token_cache in sync for backward compatibility
    token_cache["value"] = GLOBAL_ACCESS_TOKEN
    token_cache["exp"] = GLOBAL_ACCESS_TOKEN_EXPIRY

    hit_breakpoint("1", "Got ABDM Session accessToken and stored in GLOBAL_ACCESS_TOKEN", expiresIn=expires_in)
    return GLOBAL_ACCESS_TOKEN


def invalidate_global_access_token() -> None:
    """Clear GLOBAL_ACCESS_TOKEN so the next ABDM call regenerates a fresh session token."""
    global GLOBAL_ACCESS_TOKEN, GLOBAL_ACCESS_TOKEN_EXPIRY
    GLOBAL_ACCESS_TOKEN = None
    GLOBAL_ACCESS_TOKEN_EXPIRY = 0.0
    token_cache["value"] = None
    token_cache["exp"] = 0.0


def is_gateway_token_expired(status_code: int, body_text: str = "") -> bool:
    """Return True when ABDM rejected the gateway GLOBAL_ACCESS_TOKEN (HTTP 401)."""
    if status_code != 401:
        return False
    low = (body_text or "").lower()
    # Distinguish citizen X-token / R-token rejections from gateway Bearer accessToken expiry
    if any(k in low for k in ("abdm-1006", "abdm-1007", "x-token", "r-token", "refresh token")):
        return False
    return True


async def abdm_http_request(
    method: str,
    url: str,
    *,
    json: Any = None,
    headers_builder: Callable[[], dict[str, str]] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> httpx.Response:
    """
    Execute an ABDM HTTP call with GLOBAL_ACCESS_TOKEN.
    If ABDM returns HTTP 401 due to an expired/invalidated GLOBAL_ACCESS_TOKEN,
    regenerates GLOBAL_ACCESS_TOKEN cleanly and retries once.
    """
    effective_timeout = timeout or config.HTTP_TIMEOUT
    token = await get_access_token()

    def _build_headers(bearer_tok: str) -> dict[str, str]:
        base = dict(headers_builder()) if headers_builder else dict(headers or {})
        base["Authorization"] = f"Bearer {bearer_tok}"
        return base

    try:
        async with build_httpx_client(effective_timeout, url=url) as client:
            r = await client.request(method, url, json=json, headers=_build_headers(token))
            if is_gateway_token_expired(r.status_code, r.text):
                log.warning("[ABDM-CLIENT] GLOBAL_ACCESS_TOKEN rejected (401); regenerating token and retrying %s %s", method, url)
                invalidate_global_access_token()
                token = await get_access_token(force_refresh=True)
                r = await client.request(method, url, json=json, headers=_build_headers(token))
    except httpx.RequestError as exc:
        invalidate_proxy_cache()
        detail = format_proxy_error_detail(exc, url)
        log.error("[ABDM-CLIENT] Transport error on %s %s: %s", method, url, detail)
        raise HTTPException(502, detail) from exc
    try:
        from store import save_api_log
        target_abha = json.get("abhaAddress") if isinstance(json, dict) else ""
        hdrs_used = _build_headers(token)
        req_id = hdrs_used.get("REQUEST-ID", "")
        save_api_log(
            log_type="ABDM_OUTBOUND",
            endpoint=url,
            method=method,
            request_id=str(req_id),
            abha_address=str(target_abha or ""),
            request_body=json,
            response_body=r.text,
            http_status=r.status_code,
        )
    except Exception as e_log:
        log.warning("[AUDIT-LOG] Failed to save ABDM M1 outbound log: %s", e_log)
    return r


async def send_to_abdm(
    method: str,
    url: str,
    payload: dict,
    label: str,
    with_hip: bool = False,
    hip_id: str | None = None,
    link_token: str | None = None,
) -> dict:
    """Send an authenticated request to ABDM and record its REQUEST-ID for callback matching."""
    token = await get_access_token()
    rid = str(uuid.uuid4())

    def _make_req_headers(req_uuid: str, bearer_tok: str) -> dict[str, str]:
        hdrs = make_headers(req_uuid, with_hip=with_hip, hip_id=hip_id, link_token=link_token)
        hdrs["Authorization"] = f"Bearer {bearer_tok}"
        return hdrs

    sent_requests[rid] = {
        "label": label,
        "method": method,
        "url": url,
        "payload": payload,
        "sent_at": now_iso(),
        "http_status": None,
    }

    # === BREAKPOINT 2: Send request to ABDM with unique REQUEST-ID ===
    hit_breakpoint("2", "Sending request to ABDM", method=method, label=label, request_id=rid)
    try:
        async with build_httpx_client(config.HTTP_TIMEOUT, url=url) as client:
            r = await client.request(method, url, json=payload, headers=_make_req_headers(rid, token))
            if is_gateway_token_expired(r.status_code, r.text):
                log.warning("[ABDM-CLIENT] Gateway 401 on %s; regenerating GLOBAL_ACCESS_TOKEN and retrying", label)
                invalidate_global_access_token()
                token = await get_access_token(force_refresh=True)
                r = await client.request(method, url, json=payload, headers=_make_req_headers(rid, token))
    except httpx.RequestError as exc:
        invalidate_proxy_cache()
        detail = format_proxy_error_detail(exc, url)
        log.error("[ABDM-CLIENT] Transport error on %s (%s): %s", label, url, detail)
        raise HTTPException(502, detail) from exc

    sent_requests[rid]["http_status"] = r.status_code
    sent_requests[rid]["immediate_response"] = r.text[:config.LOG_PREVIEW_LENGTH]

    # === Audit Logging: Save outbound ABDM request & immediate response to MySQL ===
    try:
        from store import save_api_log
        target_abha = payload.get("abhaAddress") if isinstance(payload, dict) else ""
        save_api_log(
            log_type="ABDM_OUTBOUND",
            endpoint=url,
            method=method,
            request_id=rid,
            abha_address=str(target_abha or ""),
            request_body=payload,
            response_body=r.text,
            http_status=r.status_code,
        )
    except Exception as e_log:
        log.warning("[AUDIT-LOG] Failed to save ABDM outbound log: %s", e_log)

    # === BREAKPOINT 3: Immediate HTTP 202 ACK (linkToken arrives later on webhook) ===
    hit_breakpoint("3", "Received immediate ABDM HTTP reply", status=r.status_code, request_id=rid)
    return {"request_id": rid, "http_status": r.status_code, "immediate_response": r.text}


async def detect_active_ngrok_url() -> str | None:
    """Query local ngrok inspector API for the active HTTPS public URL."""
    try:
        async with build_httpx_client(2.0, url=config.NGROK_INSPECTOR_URL, bypass_proxy=True) as client:
            r = await client.get(config.NGROK_INSPECTOR_URL)
        if r.status_code == 200:
            tunnels = r.json().get("tunnels", [])
            for t in tunnels:
                pub = t.get("public_url", "")
                if pub.startswith("https://"):
                    return pub.rstrip("/")
            if tunnels and tunnels[0].get("public_url"):
                return tunnels[0]["public_url"].rstrip("/")
    except Exception:
        pass
    return None
```

*(Other modules that call `build_httpx_client(...)`: `crypto_abdm.py`, `routes_abdm.py`, `webhook_reader.py`, `routes_demo.py`.)*

---

## 3. Python Configuration (`config.py`)

```python
"""Application configuration loaded strictly from environment variables / .env."""
import os
from pathlib import Path
from dotenv import load_dotenv

ENV_FILE = Path(__file__).parent / ".env"
load_dotenv(ENV_FILE, override=True)


def require(name: str) -> str:
    """Return a required env variable or fail fast on startup."""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required setting: {name}")
    return value


# Feature toggles (disable demo routes & polling in production)
ENABLE_WEBHOOK_POLLING = os.getenv("ENABLE_WEBHOOK_POLLING", "0") == "1"
ENABLE_DEMO_ROUTES = os.getenv("ENABLE_DEMO_ROUTES", "1") == "1"
# Must be 0 when Postman (not Python) sends the ABDM requests (e.g. CEO demo)
ONLY_MATCHED_CALLBACKS = os.getenv("ONLY_MATCHED_CALLBACKS", "0") == "1"
DEBUG_BREAKPOINTS = os.getenv("DEBUG_BREAKPOINTS", "0") == "1"

# Required ABDM credentials & facility identity
CLIENT_ID = require("ABDM_CLIENT_ID")
CLIENT_SECRET = require("ABDM_CLIENT_SECRET")
HIP_ID = require("ABDM_HIP_ID")
HIU_ID = os.getenv("ABDM_HIU_ID", HIP_ID)
CM_ID = require("ABDM_CM_ID")
ABDM_CM_ID = CM_ID

FACILITY_NAME = os.getenv("FACILITY_NAME", HIP_ID)
REQUESTER_IDENTIFIER = os.getenv("ABDM_REQUESTER_ID", HIP_ID)
DEFAULT_COUNTER_ID = os.getenv("ABDM_DEFAULT_COUNTER_ID", "REG-01")
DEFAULT_HI_TYPE = os.getenv("DEFAULT_HI_TYPE", "OPConsultation")
DEFAULT_PATIENT_MOBILE = os.getenv("DEFAULT_PATIENT_MOBILE", "")
DEMO_ABHA_ADDRESS = os.getenv("DEMO_ABHA_ADDRESS", "")

# Server & local public URL settings
SERVER_HOST = os.getenv("SERVER_HOST", "0.0.0.0")
SERVER_PORT = int(os.getenv("SERVER_PORT", "8000"))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", f"http://localhost:{SERVER_PORT}").rstrip("/")
DATA_PUSH_URL = os.getenv("ABDM_DATA_PUSH_URL", f"{PUBLIC_BASE_URL}/api/abdm/hiu/data/push")
NGROK_INSPECTOR_URL = os.getenv("NGROK_INSPECTOR_URL", "http://127.0.0.1:4040/api/tunnels")

# ABDM Gateway base & endpoint URLs
ABDM_BASE_URL = os.getenv("ABDM_BASE_URL", "https://dev.abdm.gov.in").rstrip("/")
ABDM_IDENTIFIER_SYSTEM = os.getenv("ABDM_IDENTIFIER_SYSTEM", "https://abdm.gov.in")
ABDM_PURPOSE_REF_URI = os.getenv("ABDM_PURPOSE_REF_URI", ABDM_BASE_URL)

SESSION_URL = require("ABDM_SESSION_URL")
BRIDGE_URL_ENDPOINT = require("ABDM_BRIDGE_URL_ENDPOINT")
GENERATE_TOKEN_URL = require("ABDM_GENERATE_TOKEN_URL")
CARE_CONTEXT_URL = os.getenv("ABDM_CARE_CONTEXT_URL", f"{ABDM_BASE_URL}/api/hiecm/hip/v3/link/carecontext")
ABDM_GATEWAY_CERTS_URL = os.getenv("ABDM_GATEWAY_CERTS_URL", f"{ABDM_BASE_URL}/api/hiecm/gateway/v3/certs")
ABDM_CONSENT_INIT_URL = os.getenv("ABDM_CONSENT_INIT_URL", f"{ABDM_BASE_URL}/api/hiecm/consent/v3/request/init")
ABDM_USER_INIT_ON_DISCOVER_URL = os.getenv(
    "ABDM_USER_INIT_ON_DISCOVER_URL",
    f"{ABDM_BASE_URL}/api/hiecm/user-initiated-linking/v3/patient/care-context/on-discover",
)
ABDM_USER_INIT_ON_INIT_URL = os.getenv(
    "ABDM_USER_INIT_ON_INIT_URL",
    f"{ABDM_BASE_URL}/api/hiecm/user-initiated-linking/v3/link/care-context/on-init",
)
ABDM_USER_INIT_ON_CONFIRM_URL = os.getenv(
    "ABDM_USER_INIT_ON_CONFIRM_URL",
    f"{ABDM_BASE_URL}/api/hiecm/user-initiated-linking/v3/link/care-context/on-confirm",
)
ABDM_SMS_NOTIFY_URL = os.getenv(
    "ABDM_SMS_NOTIFY_URL",
    f"{ABDM_BASE_URL}/api/hiecm/hip/v3/link/patient/links/sms/notify2",
)
ABDM_HIP_CONSENT_ON_NOTIFY_URL = os.getenv(
    "ABDM_HIP_CONSENT_ON_NOTIFY_URL",
    f"{ABDM_BASE_URL}/api/hiecm/consent/v3/request/hip/on-notify",
)
ABDM_HIP_HI_ON_REQUEST_URL = os.getenv(
    "ABDM_HIP_HI_ON_REQUEST_URL",
    f"{ABDM_BASE_URL}/api/hiecm/data-flow/v3/health-information/hip/on-request",
)
ABDM_HIP_HI_NOTIFY_URL = os.getenv(
    "ABDM_HIP_HI_NOTIFY_URL",
    f"{ABDM_BASE_URL}/api/hiecm/data-flow/v3/health-information/notify",
)
ABDM_HIU_HI_REQUEST_URL = os.getenv(
    "ABDM_HIU_HI_REQUEST_URL",
    f"{ABDM_BASE_URL}/api/hiecm/data-flow/v3/health-information/request",
)

# Milestone 1 (M1 - ABHA) endpoints & settings
ABHA_BASE_URL = os.getenv("ABHA_BASE_URL", "https://abhasbx.abdm.gov.in").rstrip("/")
ABHA_CERT_URL = os.getenv("ABHA_CERT_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/public/certificate")
ABDM_PUBLIC_CERT_PEM = os.getenv("ABDM_PUBLIC_CERT_PEM", "")
RSA_PADDING_ALGORITHM = os.getenv("RSA_PADDING_ALGORITHM", "OAEP-SHA1")
ABHA_CONSENT_CODE = os.getenv("ABHA_CONSENT_CODE", "abha-enrollment")
ABHA_CONSENT_VERSION = os.getenv("ABHA_CONSENT_VERSION", "1.4")

ABHA_ENROL_REQUEST_OTP_URL = os.getenv("ABHA_ENROL_REQUEST_OTP_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/request/otp")
ABHA_ENROL_BY_AADHAAR_URL = os.getenv("ABHA_ENROL_BY_AADHAAR_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/enrol/byAadhaar")
ABHA_SEARCH_URL = os.getenv("ABHA_SEARCH_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/account/abha/search")
ABHA_LOGIN_REQUEST_OTP_URL = os.getenv("ABHA_LOGIN_REQUEST_OTP_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/login/request/otp")
ABHA_LOGIN_VERIFY_OTP_URL = os.getenv("ABHA_LOGIN_VERIFY_OTP_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/login/verify")
ABHA_VERIFY_USER_URL = os.getenv("ABHA_VERIFY_USER_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/login/verify/user")
ABHA_PROFILE_ACCOUNT_URL = os.getenv("ABHA_PROFILE_ACCOUNT_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/account")
ABHA_REQUEST_TOKEN_URL = os.getenv("ABHA_REQUEST_TOKEN_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/account/request/token")
ABHA_CARD_URL = os.getenv("ABHA_CARD_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/account/abha-card")
ABHA_DOWNLOAD_CARD_URL = os.getenv("ABHA_DOWNLOAD_CARD_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/account/download-abha-card")
ABHA_QR_CODE_URL = os.getenv("ABHA_QR_CODE_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/account/qrCode")
ABHA_PHR_LOGIN_REQUEST_OTP_URL = os.getenv("ABHA_PHR_LOGIN_REQUEST_OTP_URL", f"{ABHA_BASE_URL}/abha/api/v3/phr/web/login/abha/request/otp")
ABHA_PHR_LOGIN_VERIFY_OTP_URL = os.getenv("ABHA_PHR_LOGIN_VERIFY_OTP_URL", f"{ABHA_BASE_URL}/abha/api/v3/phr/web/login/abha/verify")
ABHA_PHR_PROFILE_URL = os.getenv("ABHA_PHR_PROFILE_URL", f"{ABHA_BASE_URL}/abha/api/v3/phr/web/login/profile/abha-profile")
ABHA_PHR_REQUEST_TOKEN_URL = os.getenv("ABHA_PHR_REQUEST_TOKEN_URL", f"{ABHA_BASE_URL}/abha/api/v3/phr/web/login/profile/abha/request/token")
ABHA_PHR_CARD_URL = os.getenv("ABHA_PHR_CARD_URL", f"{ABHA_BASE_URL}/abha/api/v3/phr/web/login/profile/abha/phr-card")
ABHA_PHR_QR_CODE_URL = os.getenv("ABHA_PHR_QR_CODE_URL", f"{ABHA_BASE_URL}/abha/api/v3/phr/web/login/profile/abha/qr-code")

# Webhook.site settings (required only when demo polling is enabled)
WEBHOOK_SITE_BASE = require("WEBHOOK_SITE_BASE") if ENABLE_WEBHOOK_POLLING else os.getenv("WEBHOOK_SITE_BASE", "")
WEBHOOK_SITE_TOKEN = require("WEBHOOK_SITE_TOKEN") if ENABLE_WEBHOOK_POLLING else os.getenv("WEBHOOK_SITE_TOKEN", "")
WEBHOOK_SITE_URL = f"{WEBHOOK_SITE_BASE}/{WEBHOOK_SITE_TOKEN}" if WEBHOOK_SITE_BASE and WEBHOOK_SITE_TOKEN else (WEBHOOK_SITE_BASE or "")
WEBHOOK_SITE_API = f"{WEBHOOK_SITE_BASE}/token/{WEBHOOK_SITE_TOKEN}/requests" if WEBHOOK_SITE_BASE and WEBHOOK_SITE_TOKEN else ""

# Operational tuning (configurable via env, no magic numbers in code)
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "35"))
POLL_TIMEOUT = float(os.getenv("POLL_TIMEOUT", "20"))
ABDM_PROXY_URL = os.getenv("ABDM_PROXY_URL", "").strip()
ABDM_PROXY_AUTO_DETECT = os.getenv("ABDM_PROXY_AUTO_DETECT", "1").strip().lower() not in ("0", "false", "no")
HTTPX_TRUST_ENV = os.getenv("HTTPX_TRUST_ENV", "1").strip().lower() not in ("0", "false", "no")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "5"))
POLL_STEP_SECONDS = float(os.getenv("POLL_STEP_SECONDS", "0.5"))
# Reduced from 35s to 2.0s: if ABDM callback takes longer (up to 10 min),
# returns 'PENDING' immediately after 2 sec so ProDoc UI never hangs.
CALLBACK_WAIT_SECONDS = float(os.getenv("CALLBACK_WAIT_SECONDS", "2.0"))
SIMULATE_WAIT_SECONDS = float(os.getenv("SIMULATE_WAIT_SECONDS", "2.0"))
WEBHOOK_PER_PAGE = int(os.getenv("WEBHOOK_PER_PAGE", "50"))
RATE_LIMIT_BACKOFF_SECONDS = int(os.getenv("RATE_LIMIT_BACKOFF_SECONDS", "3"))
TOKEN_EXPIRY_FALLBACK = int(os.getenv("TOKEN_EXPIRY_FALLBACK", "600"))
TOKEN_REFRESH_BUFFER_SECONDS = int(os.getenv("TOKEN_REFRESH_BUFFER_SECONDS", "30"))
LOG_PREVIEW_LENGTH = int(os.getenv("LOG_PREVIEW_LENGTH", "400"))
TOKEN_PREVIEW_LENGTH = int(os.getenv("TOKEN_PREVIEW_LENGTH", "24"))
DEFAULT_CONSENT_LOOKBACK_DAYS = int(os.getenv("DEFAULT_CONSENT_LOOKBACK_DAYS", "365"))
DEFAULT_CONSENT_ERASE_DAYS = int(os.getenv("DEFAULT_CONSENT_ERASE_DAYS", "30"))

# Database Settings (Python Middleware Dedicated MySQL Database)
MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
MYSQL_USER = os.getenv("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "abdm")
```
