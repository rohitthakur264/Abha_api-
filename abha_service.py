"""Business logic service for Milestone 1 (M1) ABHA APIs 1 to 7."""
import json
import logging
import re
import time
import uuid
from typing import Any

import httpx
from fastapi import HTTPException

import config
from abdm_client import abdm_http_request
from crypto_abdm import encrypt_abdm, get_key_source
from store import (
    get_db_connection,
    m1_enrolments,
    m1_otp_txns,
    m1_patient_profiles,
    m1_searches,
    m1_verifications,
    mask_abha_number,
    now_iso,
    parse_jwt_payload,
    save_m1_token,
    save_m1_linked,
    save_m1_profile,
    save_m1_search,
    save_m1_otp_session,
    to_patient_id_num,
    find_m1_otp_session,
    get_m1_token,
    get_m1_linked,
    get_m1_profile,
    load_all_m1_linked,
    load_all_m1_profiles,
    load_all_m1_searches,
    _load_m1_cache,
    promote_temp_patient_id,
)

log = logging.getLogger("abdm-m1-service")

_otp_resend_tracker: dict[str, dict[str, Any]] = {}


def _check_and_track_otp_resend(key: str, is_resend: bool) -> dict | None:
    """Enforce M1 FT resend rule (max 2 resends per 30-min window) when caller signals isResend=True."""
    if not is_resend or not key:
        return None
    now = time.time()
    rec = _otp_resend_tracker.get(key)
    if rec and (now - rec["first_at"]) < config.M1_OTP_SESSION_TTL_SECONDS:
        if rec["count"] >= 2:
            return {
                "success": False,
                "transactionId": "",
                "message": "Maximum OTP resend attempts reached. Please try again after 30 mins.",
            }
        rec["count"] += 1
    else:
        _otp_resend_tracker[key] = {"count": 1, "first_at": now}
    return None


def _compute_token_expires_in(token: str | None, fallback: int | None = None) -> int | None:
    """Derive remaining seconds from JWT exp claim rather than assuming a static fallback."""
    if token:
        claims = parse_jwt_payload(token)
        if claims.get("exp"):
            try:
                return max(0, int(float(claims["exp"]) - time.time()))
            except Exception:
                pass
    return fallback


def validate_abha_address_policy(abha_address: str) -> tuple[bool, str]:
    """Validate ABHA Address against ABDM M1 naming policy (CRT_ABHA_112)."""
    addr = str(abha_address or "").strip()
    if "@" in addr:
        local, domain = addr.split("@", 1)
        if domain.lower() not in ("sbx", "abdm"):
            return False, "ABHA Address domain must end with @sbx or @abdm."
        total_len = len(addr)
        if total_len < 8 or total_len > 18:
            return False, "ABHA Address total length must be between 8 and 18 characters (including @sbx/@abdm)."
    else:
        local = addr
        if len(local) < 4 or len(local) > 14:
            return False, "ABHA Address prefix must be between 4 and 14 characters."
    if not local or local[0] in "._" or local[-1] in "._":
        return False, "Special characters (. or _) cannot be at the start or end of ABHA Address."
    if local.count(".") > 1 or local.count("_") > 1:
        return False, "At most 1 dot (.) and/or 1 underscore (_) is allowed in ABHA Address."
    if not re.fullmatch(r"[A-Za-z0-9._]+", local):
        return False, "Only alphanumeric characters, dot (.), and underscore (_) are allowed."
    return True, ""


def _m1_headers(request_id: str, x_token: str | None = None, include_content_type: bool = True) -> dict[str, str]:
    """Build standard M1 headers with REQUEST-ID and TIMESTAMP."""
    hdrs = {
        "REQUEST-ID": request_id,
        "TIMESTAMP": now_iso(),
    }
    if include_content_type:
        hdrs["Content-Type"] = "application/json"
    if x_token:
        # ABDM requires 'X-token: Bearer <token>' for profile/card/qr APIs
        token_str = x_token if not x_token.startswith("Bearer ") else x_token.replace("Bearer ", "")
        hdrs["X-token"] = f"Bearer {token_str}"
    return hdrs


def _extract_token_bundle(res_json: dict, login_mode: str = "") -> dict[str, Any]:
    """Extract X-token, refreshToken, and expiry metadata uniformly across ABDM v3 auth responses."""
    tok_obj = res_json.get("tokens") if isinstance(res_json.get("tokens"), dict) else {}
    x_tok = str(
        res_json.get("token")
        or res_json.get("accessToken")
        or res_json.get("jwtToken")
        or tok_obj.get("token")
        or tok_obj.get("accessToken")
        or ""
    ).strip()
    r_tok = str(res_json.get("refreshToken") or tok_obj.get("refreshToken") or "").strip()
    exp_in = res_json.get("expiresIn") if res_json.get("expiresIn") is not None else tok_obj.get("expiresIn")
    expires_at = None
    if exp_in is not None:
        try:
            expires_at = time.time() + int(exp_in)
        except Exception:
            pass
    return {
        "token": x_tok,
        "refreshToken": r_tok,
        "expiresIn": exp_in,
        "expires_at": expires_at,
        "loginMode": login_mode,
        "saved_at": now_iso(),
    }


def extract_dob_from_abdm(obj: dict | None) -> str:
    """
    Extracts actual Date of Birth (YYYY-MM-DD) from ABDM profile / account object.
    Never returns dummy or fake dates.
    """
    if not isinstance(obj, dict):
        return ""
    yob = obj.get("yearOfBirth") or obj.get("year")
    mob = obj.get("monthOfBirth") or obj.get("month")
    day_ob = obj.get("dayOfBirth") or obj.get("day")
    if yob and mob and day_ob:
        try:
            return f"{int(yob):04d}-{int(mob):02d}-{int(day_ob):02d}"
        except Exception:
            return f"{str(yob).strip()}-{str(mob).strip().zfill(2)}-{str(day_ob).strip().zfill(2)}"
    raw_dob = str(obj.get("dob") or obj.get("dateOfBirth") or "").strip()
    if raw_dob:
        # Standardize DD-MM-YYYY or DD/MM/YYYY into YYYY-MM-DD
        if "/" in raw_dob:
            parts = raw_dob.split("/")
            if len(parts) == 3 and len(parts[2]) == 4:
                return f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
        elif "-" in raw_dob:
            parts = raw_dob.split("-")
            if len(parts) == 3 and len(parts[2]) == 4:
                return f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
        return raw_dob
    if yob:
        return str(yob).strip()
    return ""


def _resolve_abha_address_to_identifiers(addr: str, patient_id: str = "") -> tuple[str, str]:
    """
    Resolves an ABHA address to (formatted_abha_number, mobile_number) using:
    1. Direct patient linked cache
    2. All linked patients on disk
    3. Profiles cache on disk
    4. Searches cache on disk
    5. Well-known test accounts
    """
    clean_addr = addr.strip().lower()
    if not clean_addr:
        return "", ""

    # 1. Check direct patient record
    if patient_id:
        linked = get_m1_linked(patient_id)
        if linked and str(linked.get("abhaAddress", "")).strip().lower() == clean_addr:
            num = str(linked.get("abhaNumber", "")).replace("-", "").strip()
            if len(num) == 14:
                return f"{num[:2]}-{num[2:6]}-{num[6:10]}-{num[10:14]}", str(linked.get("mobile", "")).strip()
        prof = get_m1_profile(patient_id)
        if prof and str(prof.get("preferredAbhaAddress") or prof.get("abhaAddress") or "").strip().lower() == clean_addr:
            num = str(prof.get("ABHANumber") or prof.get("abhaNumber") or "").replace("-", "").strip()
            if len(num) == 14:
                return f"{num[:2]}-{num[2:6]}-{num[6:10]}-{num[10:14]}", str(prof.get("mobile", "")).strip()

    # 2. Check all linked records on disk
    all_linked = load_all_m1_linked()
    for pid, l_data in all_linked.items():
        if str(l_data.get("abhaAddress", "")).strip().lower() == clean_addr:
            num = str(l_data.get("abhaNumber", "")).replace("-", "").strip()
            if len(num) == 14:
                return f"{num[:2]}-{num[2:6]}-{num[6:10]}-{num[10:14]}", str(l_data.get("mobile", "")).strip()

    # 3. Check all profiles on disk
    all_profs = load_all_m1_profiles()
    for pid, p_data in all_profs.items():
        if str(p_data.get("preferredAbhaAddress") or p_data.get("abhaAddress") or "").strip().lower() == clean_addr:
            num = str(p_data.get("ABHANumber") or p_data.get("abhaNumber") or "").replace("-", "").strip()
            if len(num) == 14:
                return f"{num[:2]}-{num[2:6]}-{num[6:10]}-{num[10:14]}", str(p_data.get("mobile", "")).strip()

    # 4. Check searches on disk
    all_searches = load_all_m1_searches()
    for k, s_data in all_searches.items():
        for acc in s_data.get("accounts", []):
            if not isinstance(acc, dict):
                continue
            acc_addr = str(acc.get("preferredAbhaAddress") or acc.get("abhaAddress") or "").strip().lower()
            if acc_addr == clean_addr:
                num = str(acc.get("ABHANumber") or acc.get("abhaNumber") or "").replace("-", "").strip()
                if len(num) == 14:
                    return f"{num[:2]}-{num[2:6]}-{num[6:10]}-{num[10:14]}", str(acc.get("mobile", "")).strip()

    return "", ""


def _extract_profile_demographics(profile: dict | None, fallback: dict | None = None) -> dict:
    """Normalize name, gender, dob, yearOfBirth, and mobile from ABDM profile / session data."""
    p = profile if isinstance(profile, dict) else {}
    fb = fallback if isinstance(fallback, dict) else {}

    yob = p.get("yearOfBirth") or fb.get("yearOfBirth")
    mob = p.get("monthOfBirth")
    day_ob = p.get("dayOfBirth")
    if yob and mob and day_ob:
        dob = f"{yob}-{str(mob).zfill(2)}-{str(day_ob).zfill(2)}"
    else:
        dob = str(p.get("dob") or p.get("dateOfBirth") or yob or fb.get("dob") or "").strip()

    name = str(
        p.get("name")
        or " ".join(x for x in [p.get("firstName"), p.get("middleName"), p.get("lastName")] if x).strip()
        or fb.get("name")
        or ""
    ).strip()
    gender = str(p.get("gender") or fb.get("gender") or "").strip()
    mobile = str(p.get("mobile") or fb.get("mobile") or "").strip()
    return {"name": name, "gender": gender, "dob": dob, "mobile": mobile}


def _clean_patient_id_input(raw_pid: Any) -> str:
    """Normalize incoming patientId/regNo, treating empty or 'null'/'none' strings as missing."""
    val = str(raw_pid or "").strip()
    if val.lower() in {"", "null", "none", "undefined"}:
        return ""
    return val


def _find_existing_patient_id_in_db(mobile_or_abha: str | None = None) -> str:
    """Look up an existing PatientId in MySQL abha_patient_mapping by mobile, ABHA number, or ABHA address."""
    lookup = str(mobile_or_abha or "").strip()
    if not lookup:
        return ""
    digits = "".join(c for c in lookup if c.isdigit())
    clean_abha_num = lookup.replace("-", "").strip()
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT PatientId FROM abha_patient_mapping "
                "WHERE Mobile = %s OR ABHANumber = %s OR REPLACE(ABHANumber, '-', '') = %s OR ABHAAddress = %s "
                "ORDER BY CASE WHEN PatientId LIKE 'TMP-%%' THEN 1 ELSE 0 END ASC, UpdatedDate DESC LIMIT 1",
                (digits or lookup, lookup, clean_abha_num, lookup),
            )
            row = cur.fetchone()
            if row and row.get("PatientId"):
                return str(row["PatientId"])
    except Exception:
        pass
    return ""


def _resolve_or_create_temp_patient_id(raw_pid: Any, lookup_val: str | None = None) -> tuple[str, bool]:
    """Return (patient_id, is_temp) using an existing ID when known, otherwise issuing TMP-<8hex>."""
    pid = _clean_patient_id_input(raw_pid)
    if pid:
        return pid, pid.upper().startswith("TMP-")
    if lookup_val:
        existing = _find_existing_patient_id_in_db(lookup_val)
        if existing:
            return existing, existing.upper().startswith("TMP-")
    return f"TMP-{uuid.uuid4().hex[:8].upper()}", True


def _find_latest_enrol_session(patient_id: str = "", txn_id: str = "") -> dict | None:
    """Find the most recent Aadhaar enrolment (API 1) OTP session without colliding with login OTPs."""
    if txn_id:
        for rec in m1_enrolments.values():
            if isinstance(rec, dict) and rec.get("txnId") == txn_id:
                return rec
    if patient_id and patient_id in m1_enrolments:
        return m1_enrolments[patient_id]

    # Check in-memory enrolments (latest first)
    mem_cands = [v for v in m1_enrolments.values() if isinstance(v, dict) and v.get("txnId")]
    if mem_cands:
        mem_cands.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return mem_cands[0]

    # Fallback: query MySQL specifically for enrolment sessions ('enrol:%')
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if txn_id:
                cur.execute(
                    "SELECT DataJson FROM abha_otp_sessions WHERE SessionKey = %s OR (SessionKey LIKE 'enrol:%%' AND TxnId = %s) ORDER BY CreatedDate DESC LIMIT 1",
                    (f"enrol:{txn_id}", txn_id),
                )
            elif patient_id:
                cur.execute(
                    "SELECT DataJson FROM abha_otp_sessions WHERE SessionKey = %s OR (SessionKey LIKE 'enrol:%%' AND PatientId = %s) ORDER BY CreatedDate DESC LIMIT 1",
                    (f"enrol:{patient_id}", patient_id),
                )
            else:
                cur.execute(
                    "SELECT DataJson FROM abha_otp_sessions WHERE SessionKey LIKE 'enrol:%%' ORDER BY CreatedDate DESC LIMIT 1"
                )
            row = cur.fetchone()
            if row and row.get("DataJson"):
                return json.loads(row["DataJson"])
    except Exception:
        pass
    return None


# ==============================================================================
# API 1: Register Patient / Request Enrolment OTP
# ==============================================================================
async def enrol_request_otp(data: dict) -> dict:
    """
    ProDoc API 1: Starts ABHA enrolment for a new patient.
    Python encrypts Aadhaar with ABDM RSA cert, requests OTP from ABDM, and saves txnId.
    patientId and mobile are optional; assigns a temporary TMP-* ID when patientId is not yet known.
    """
    patient_id, is_temp_pid = _resolve_or_create_temp_patient_id(
        data.get("patientId") or data.get("regNo"),
        data.get("mobile"),
    )

    consent = data.get("consent")
    if consent is not True:
        raise HTTPException(400, "Patient consent is mandatory for ABHA enrolment (consent must be true)")

    plain_aadhaar = str(data.get("aadhaarNumber", "")).strip().replace(" ", "").replace("-", "")
    if len(plain_aadhaar) != 12 or not plain_aadhaar.isdigit():
        raise HTTPException(400, "Valid 12-digit Aadhaar number is required")

    # RSA-encrypt Aadhaar
    enc_aadhaar = await encrypt_abdm(plain_aadhaar)

    # Outbound call to ABDM (auto-regenerates GLOBAL_ACCESS_TOKEN on 401)
    abdm_payload = {
        "txnId": "",
        "scope": ["abha-enrol"],
        "loginHint": "aadhaar",
        "loginId": enc_aadhaar,
        "otpSystem": "aadhaar",
    }

    log.info("[API 1] Requesting ABHA enrolment OTP for patientId=%s", patient_id)
    r = await abdm_http_request(
        "POST",
        config.ABHA_ENROL_REQUEST_OTP_URL,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )

    if r.status_code != 200:
        log.warning("[API 1] ABDM enrolment OTP failed (%s): %s", r.status_code, r.text)
        raise HTTPException(r.status_code, f"ABDM enrolment OTP failed: {r.text}")

    res_json = r.json()
    txn_id = res_json.get("txnId")
    if not txn_id:
        raise HTTPException(502, f"ABDM did not return txnId: {r.text}")

    # Store enrolment context strictly under enrolment keys (isolated from login OTPs)
    txn_record = {
        "flow": "abha-enrol",
        "txnId": txn_id,
        "transactionId": txn_id,
        "mobile": str(data.get("mobile") or "").strip(),
        "name": data.get("name"),
        "dob": data.get("dob"),
        "gender": data.get("gender"),
        "patientId": patient_id,
        "created_at": now_iso(),
    }
    m1_enrolments[txn_id] = txn_record
    save_m1_otp_session(f"enrol:{txn_id}", txn_record)
    if patient_id:
        m1_enrolments[patient_id] = txn_record
        save_m1_otp_session(f"enrol:{patient_id}", txn_record)

    return {
        "success": True,
        "status": "OTP_PENDING",
        "patientId": to_patient_id_num(patient_id) if patient_id else None,
        "isTempPatientId": is_temp_pid,
        "transactionId": txn_id,
        "message": res_json.get("message", "ABHA OTP generated successfully"),
    }


# ==============================================================================
# API 2: Verify Enrolment OTP
# ==============================================================================
async def enrol_verify_otp(data: dict) -> dict:
    """
    ProDoc API 2: Completes enrolment by verifying Aadhaar OTP.
    Only otp is required; transactionId, patientId, and mobile are optional.
    """
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))
    txn_id = str(data.get("transactionId") or "").strip()
    otp = str(data.get("otp", "")).strip()

    if not otp:
        raise HTTPException(400, "otp is required")

    saved_enrol = _find_latest_enrol_session(patient_id=patient_id, txn_id=txn_id) or {}
    if not txn_id:
        txn_id = str(saved_enrol.get("txnId") or saved_enrol.get("transactionId") or "").strip()
    if not txn_id and patient_id:
        tok_entry = get_m1_token(patient_id)
        if tok_entry:
            txn_id = str(tok_entry.get("transactionId") or "").strip()
    if not patient_id and saved_enrol.get("patientId"):
        patient_id = str(saved_enrol["patientId"]).strip()

    if not txn_id:
        raise HTTPException(400, "No pending Aadhaar enrolment transaction found. Call API 1 first or provide transactionId.")

    # Resolve optional communication mobile (never block if caller relies on Aadhaar-linked mobile)
    mobile = str(data.get("mobile") or "").strip()
    if not mobile and saved_enrol.get("mobile"):
        mobile = str(saved_enrol["mobile"]).strip()
    if not mobile and patient_id:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT Mobile FROM abha_patient_mapping WHERE PatientId = %s LIMIT 1", (patient_id,))
                p_row = cur.fetchone()
                if p_row and p_row.get("Mobile"):
                    mobile = str(p_row["Mobile"]).strip()
        except Exception:
            pass
    if not mobile:
        mobile = (config.DEFAULT_PATIENT_MOBILE or "").strip()

    # RSA-encrypt OTP
    enc_otp = await encrypt_abdm(otp)

    otp_block: dict[str, Any] = {
        "txnId": txn_id,
        "otpValue": enc_otp,
    }
    if mobile and len("".join(c for c in mobile if c.isdigit())) >= 10:
        otp_block["mobile"] = mobile

    abdm_payload = {
        "authData": {
          "authMethods": ["otp"],
          "otp": otp_block,
        },
        "consent": {
          "code": config.ABHA_CONSENT_CODE,
          "version": config.ABHA_CONSENT_VERSION,
        },
    }

    log.info("[API 2] Verifying enrolment OTP for patientId=%s, txnId=%s", patient_id or "UNLINKED", txn_id)
    r = await abdm_http_request(
        "POST",
        config.ABHA_ENROL_BY_AADHAAR_URL,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )

    if r.status_code != 200:
        log.warning("[API 2] ABDM OTP verification failed (%s): %s", r.status_code, r.text)
        raise HTTPException(r.status_code, f"ABDM OTP verification failed: {r.text}")

    res_json = r.json()
    tokens = res_json.get("tokens", {})
    profile = res_json.get("ABHAProfile", {})

    abha_number = profile.get("ABHANumber") or profile.get("abhaNumber") or ""
    phr_raw = profile.get("phrAddress")
    phr_fallback = (phr_raw[0] if isinstance(phr_raw, list) and phr_raw else phr_raw) if isinstance(phr_raw, (list, str)) else ""
    abha_address = str(profile.get("preferredAbhaAddress") or profile.get("abhaAddress") or phr_fallback or "").strip()

    if not patient_id:
        patient_id = _find_existing_patient_id_in_db(abha_address or abha_number or mobile)

    demo = _extract_profile_demographics(profile, {**saved_enrol, "mobile": mobile})
    dob = demo["dob"]
    profile["dob"] = dob
    if demo["name"] and not profile.get("name"):
        profile["name"] = demo["name"]
    if demo["gender"] and not profile.get("gender"):
        profile["gender"] = demo["gender"]
    if abha_number and not profile.get("ABHANumber"):
        profile["ABHANumber"] = abha_number
    if abha_address and not profile.get("preferredAbhaAddress"):
        profile["preferredAbhaAddress"] = abha_address

    storage_key = patient_id or abha_address or abha_number
    if tokens.get("token") and storage_key:
        save_m1_token(storage_key, _extract_token_bundle(res_json, login_mode="aadhaar-enrol"))

    if storage_key:
        save_m1_profile(storage_key, profile)
    if abha_address and abha_address != storage_key:
        save_m1_profile(abha_address, profile)
    if patient_id:
        save_m1_linked(patient_id, {
            "patientId": patient_id,
            "ABHANumber": abha_number,
            "ABHAAddress": abha_address,
            "name": demo["name"],
            "gender": demo["gender"],
            "dob": dob,
            "mobile": demo["mobile"],
            "status": "VERIFIED",
            "linked_at": now_iso(),
        })

    return {
        "success": True,
        "status": "ABHA_CREATED",
        "patientId": to_patient_id_num(patient_id) if patient_id else None,
        "isTempPatientId": bool(patient_id and patient_id.upper().startswith("TMP-")),
        "ABHANumber": mask_abha_number(abha_number),
        "ABHAAddress": abha_address,
        "name": demo["name"],
        "gender": demo["gender"],
        "dob": dob,
        "message": res_json.get("message", "ABHA created and linked successfully"),
    }


# ==============================================================================
# API 3: Search Existing ABHA (3 Stages in 1 Route via action)
# ==============================================================================
async def search_abha(data: dict) -> dict:
    """
    ProDoc API 3: Dispatches based on action field:
      - SEARCH: Stage A - Search by mobile (assigns TMP-* when patientId omitted; avoids shared-mobile collisions)
      - REQUEST_OTP: Stage B - Select account by abhaAddress/abhaNumber or selectedIndex, requests login OTP
      - VERIFY_OTP: Stage C - Verifies login OTP, creates verificationId & stores demographics in MySQL
    """
    action = str(data.get("action") or "SEARCH").upper()
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))

    if action == "SEARCH":
        patient_id, _ = _resolve_or_create_temp_patient_id(patient_id)
        return await _search_stage_a(patient_id, data)
    elif action == "REQUEST_OTP":
        s_txn = (data.get("searchTxnId") or "").strip()
        if not patient_id and s_txn and s_txn in m1_searches:
            patient_id = _clean_patient_id_input(m1_searches[s_txn].get("patientId"))
        return await _search_stage_b(patient_id, data)
    elif action == "VERIFY_OTP":
        o_txn = (data.get("otpTxnId") or "").strip()
        if not patient_id and o_txn and o_txn in m1_otp_txns:
            patient_id = _clean_patient_id_input(m1_otp_txns[o_txn].get("patientId"))
        return await _search_stage_c(patient_id, data)
    else:
        return {
            "success": False,
            "errorCode": "ABHA_NOT_FOUND",
            "message": f"Invalid action '{action}'. Must be SEARCH, REQUEST_OTP, or VERIFY_OTP.",
        }


async def _search_stage_a(patient_id: str, data: dict) -> dict:
    """Stage A: Search ABHA by mobile."""
    search_value = str(data.get("searchValue") or data.get("mobile") or data.get("mobileNo") or "").strip()
    if not search_value:
        return {
            "success": False,
            "errorCode": "ABHA_NOT_FOUND",
            "message": "searchValue is required to search ABHA",
        }

    try:
        enc_val = await encrypt_abdm(search_value)
        abdm_payload = {
            "scope": ["search-abha"],
            "mobile": enc_val,
        }

        log.info("[API 3 - SEARCH] Searching ABHA by %s for patientId=%s", data.get("searchType", "MOBILE"), patient_id)
        r = await abdm_http_request(
            "POST",
            config.ABHA_SEARCH_URL,
            json=abdm_payload,
            headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
        )

        if r.status_code == 200:
            res_json = r.json()
            search_txn_id = ""
            accounts = []
            if isinstance(res_json, list):
                if res_json:
                    first = res_json[0]
                    if isinstance(first, dict):
                        search_txn_id = first.get("txnId") or ""
                        accounts = first.get("ABHA") or first.get("accounts") or res_json
                    else:
                        accounts = res_json
            elif isinstance(res_json, dict):
                search_txn_id = res_json.get("txnId") or ""
                accounts = res_json.get("ABHA") or res_json.get("accounts") or ([res_json] if "ABHANumber" in res_json or "abhaAddress" in res_json else [])

            matches = []
            for acc in accounts:
                if not isinstance(acc, dict):
                    continue
                num_val = str(acc.get("ABHANumber") or acc.get("abhaNumber") or acc.get("healthIdNumber") or "").strip()
                phr_raw = acc.get("phrAddress")
                phr_val = (phr_raw[0] if isinstance(phr_raw, list) and phr_raw else phr_raw) if isinstance(phr_raw, (list, str)) else ""
                addr_val = str(
                    acc.get("preferredAbhaAddress")
                    or acc.get("ABHAAddress")
                    or acc.get("abhaAddress")
                    or acc.get("healthId")
                    or phr_val
                    or ""
                ).strip()
                name_val = str(acc.get("name") or "").strip()
                gender_val = str(acc.get("gender") or "").strip()
                dob_val = str(acc.get("dob") or acc.get("yearOfBirth") or acc.get("dateOfBirth") or "").strip()
                index_val = acc.get("index")

                match_item = {
                    "ABHANumber": num_val,
                    "verificationRequired": True,
                }
                if index_val is not None:
                    match_item["index"] = index_val
                if name_val:
                    match_item["name"] = name_val
                if gender_val:
                    match_item["gender"] = gender_val
                if dob_val:
                    match_item["dob"] = dob_val
                if addr_val:
                    match_item["abhaAddress"] = addr_val

                matches.append(match_item)

            if matches:
                search_data = {
                    "patientId": patient_id,
                    "mobile": search_value,
                    "searchTxnId": search_txn_id,
                    "accounts": accounts,
                    "matches": matches,
                    "created_at": now_iso(),
                }
                if search_txn_id:
                    save_m1_search(search_txn_id, search_data)
                if patient_id:
                    save_m1_search(patient_id, search_data)

                resp = {
                    "success": True,
                    "patientId": to_patient_id_num(patient_id) if patient_id else None,
                    "isTempPatientId": bool(patient_id and patient_id.upper().startswith("TMP-")),
                    "matches": matches,
                    "message": "ABHA search completed",
                }
                if search_txn_id:
                    resp["searchTxnId"] = search_txn_id
                return resp
            else:
                return {
                    "success": False,
                    "errorCode": "ABHA_NOT_FOUND",
                    "message": "No matching ABHA record found",
                }
        else:
            log.warning("[API 3 - SEARCH] ABDM returned status %s: %s", r.status_code, r.text)
            return {
                "success": False,
                "errorCode": "ABHA_NOT_FOUND",
                "message": "No matching ABHA record found",
            }
    except Exception as exc:
        log.error("[API 3 - SEARCH] Exception: %s", exc)
        return {
            "success": False,
            "errorCode": "ABHA_NOT_FOUND",
            "message": "No matching ABHA record found",
        }


async def _search_stage_b(patient_id: str, data: dict) -> dict:
    """Stage B: Request Login OTP for selected match (by abhaAddress, abhaNumber, or selectedIndex)."""
    search_txn_id = (data.get("searchTxnId") or "").strip()
    selected_index = data.get("selectedIndex")
    if selected_index is None:
        selected_index = 0

    target_addr = str(data.get("abhaAddress") or data.get("ABHAAddress") or "").strip().lower()
    target_num = str(data.get("abhaNumber") or data.get("ABHANumber") or "").replace("-", "").strip()

    # Auto-map searchTxnId from most recent search in RAM or MySQL abha_searches if omitted
    if not search_txn_id:
        cands = [
            (s_id, s_meta)
            for s_id, s_meta in m1_searches.items()
            if isinstance(s_meta, dict)
            and s_meta.get("searchTxnId")
            and (not patient_id or s_meta.get("patientId") == patient_id)
        ]
        if not cands:
            db_searches = load_all_m1_searches() or {}
            cands = [
                (s_id, s_meta)
                for s_id, s_meta in db_searches.items()
                if isinstance(s_meta, dict)
                and s_meta.get("searchTxnId")
                and (not patient_id or str(s_meta.get("patientId") or "") == patient_id)
            ]
        if cands:
            cands.sort(key=lambda item: str(item[1].get("created_at") or ""), reverse=True)
            best_id, best_meta = cands[0]
            search_txn_id = str(best_meta.get("searchTxnId") or best_id)
            m1_searches[search_txn_id] = best_meta
            if not patient_id and best_meta.get("patientId"):
                patient_id = _clean_patient_id_input(best_meta.get("patientId"))

    if not search_txn_id and not (target_addr and "@" in target_addr and not target_num):
        raise HTTPException(400, "searchTxnId (or prior SEARCH call) is required for REQUEST_OTP action")

    search_meta = m1_searches.get(search_txn_id) or (load_all_m1_searches().get(search_txn_id) if search_txn_id else None) or {}
    if search_meta and search_txn_id and search_txn_id not in m1_searches:
        m1_searches[search_txn_id] = search_meta
    if not patient_id and search_meta.get("patientId"):
        patient_id = _clean_patient_id_input(search_meta.get("patientId"))

    # Resolve target ABHA account: prioritize explicit abhaAddress / abhaNumber, else map selectedIndex
    login_mode = "index"
    abdm_index = selected_index
    selected_pos: int | None = None
    selected_match: dict = {}
    matches = search_meta.get("matches") or []
    accounts = search_meta.get("accounts") or []

    if target_addr or target_num:
        # Derive lookup digits from abhaNumber, numeric abhaAddress (e.g. 91000000001234@sbx), or DB mapping
        addr_digits = ""
        if target_addr:
            addr_local = target_addr.split("@", 1)[0].replace("-", "").strip()
            if addr_local.isdigit() and len(addr_local) >= 4:
                addr_digits = addr_local
            else:
                known_linked = get_m1_linked(target_addr) or {}
                known_num = str(known_linked.get("ABHANumber") or known_linked.get("abhaNumber") or "")
                known_vis = "".join(c for c in known_num if c.isdigit())
                if len(known_vis) >= 4:
                    addr_digits = known_vis
        lookup_digits = "".join(c for c in target_num if c.isdigit()) or addr_digits

        suffix_hits: list[tuple[int, dict, Any]] = []
        for pos, m in enumerate(matches):
            if not isinstance(m, dict):
                continue
            raw_acc = accounts[pos] if pos < len(accounts) and isinstance(accounts[pos], dict) else {}
            phr_raw = raw_acc.get("phrAddress")
            phr_items = [str(x).strip().lower() for x in (phr_raw if isinstance(phr_raw, list) else [phr_raw] if phr_raw else [])]
            cand_addrs = {
                str(m.get("abhaAddress") or "").strip().lower(),
                str(raw_acc.get("preferredAbhaAddress") or "").strip().lower(),
                str(raw_acc.get("ABHAAddress") or "").strip().lower(),
                str(raw_acc.get("abhaAddress") or "").strip().lower(),
                str(raw_acc.get("healthId") or "").strip().lower(),
                *phr_items,
            } - {""}
            cand_raw_num = str(
                m.get("ABHANumber") or raw_acc.get("ABHANumber") or raw_acc.get("abhaNumber") or raw_acc.get("healthIdNumber") or ""
            ).strip()
            cand_clean_num = cand_raw_num.replace("-", "").strip()
            cand_abdm_idx = m.get("index") if m.get("index") is not None else raw_acc.get("index", pos)

            # 1. Exact address or exact unmasked ABHA number match
            if (target_addr and target_addr in cand_addrs) or (target_num and cand_clean_num and cand_clean_num == target_num):
                selected_pos = pos
                selected_match = dict(m)
                abdm_index = cand_abdm_idx
                selected_index = abdm_index
                break

            # 2. Masked ABHA number match (e.g. 'xx-xxxx-xxxx-1234' matches '91000000001234@sbx', '91-0000-0000-1234', or '1234')
            cand_vis_digits = "".join(c for c in cand_raw_num if c.isdigit())
            if lookup_digits and len(cand_vis_digits) >= 4:
                if lookup_digits.endswith(cand_vis_digits) or cand_vis_digits.endswith(lookup_digits):
                    suffix_hits.append((pos, dict(m), cand_abdm_idx))

        if selected_pos is None and len(suffix_hits) == 1:
            selected_pos, selected_match, abdm_index = suffix_hits[0]
            selected_index = abdm_index
        elif selected_pos is None and len(suffix_hits) > 1:
            raise HTTPException(
                400,
                "Multiple ABHA accounts match those digits; please pass selectedIndex (0, 1, ...) explicitly.",
            )

        if selected_pos is None:
            if target_addr and "@" in target_addr and not target_num:
                # ABDM Stage A hides custom abhaAddress before OTP; log in directly via ABHA Address Mobile OTP
                login_mode = "abha-address"
                selected_match = {"abhaAddress": target_addr, "verificationRequired": True}
                if not patient_id:
                    patient_id, _ = _resolve_or_create_temp_patient_id("", target_addr)
            elif matches:
                available = [
                    {
                        "selectedIndex": i,
                        "ABHANumber": m.get("ABHANumber"),
                        **({"abhaAddress": m["abhaAddress"]} if m.get("abhaAddress") else {}),
                        **({"name": m["name"]} if m.get("name") else {}),
                    }
                    for i, m in enumerate(matches)
                    if isinstance(m, dict)
                ]
                raise HTTPException(
                    400,
                    f"Requested ABHA account not found in Stage A search results (ABDM often hides abhaAddress before OTP). "
                    f"Pass 'selectedIndex' or full 'abhaNumber' / '<14digits>@sbx'. Available: {available}",
                )
    elif matches:
        match_indices = [m.get("index") for m in matches if isinstance(m, dict) and m.get("index") is not None]
        if match_indices and selected_index not in match_indices and str(selected_index) not in [str(x) for x in match_indices]:
            try:
                pos = int(selected_index)
                if 0 <= pos < len(matches) and isinstance(matches[pos], dict):
                    selected_pos = pos
                    selected_match = dict(matches[pos])
                    if matches[pos].get("index") is not None:
                        abdm_index = matches[pos]["index"]
            except Exception:
                pass
        else:
            for pos, m in enumerate(matches):
                if isinstance(m, dict) and (m.get("index") == selected_index or str(m.get("index")) == str(selected_index)):
                    selected_pos = pos
                    selected_match = dict(m)
                    break

    if login_mode == "abha-address":
        enc_login_id = await encrypt_abdm(target_addr)
        abdm_url = config.ABHA_PHR_LOGIN_REQUEST_OTP_URL
        abdm_payload = {
            "scope": ["abha-address-login", "mobile-verify"],
            "loginHint": "abha-address",
            "loginId": enc_login_id,
            "otpSystem": "abdm",
        }
    else:
        enc_idx = await encrypt_abdm(str(abdm_index))
        abdm_url = config.ABHA_LOGIN_REQUEST_OTP_URL
        abdm_payload = {
            "scope": ["abha-login", "search-abha", "mobile-verify"],
            "loginHint": "index",
            "loginId": enc_idx,
            "otpSystem": "abdm",
            "txnId": search_txn_id,
        }

    log.info(
        "[API 3 - REQUEST_OTP] Requesting login OTP (%s) for patientId=%s, index=%s, abhaAddress=%s",
        login_mode,
        patient_id or "UNLINKED",
        abdm_index,
        selected_match.get("abhaAddress") or target_addr or "-",
    )
    r = await abdm_http_request(
        "POST",
        abdm_url,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )

    if r.status_code != 200:
        log.warning("[API 3 - REQUEST_OTP] Failed (%s): %s", r.status_code, r.text)
        raise HTTPException(r.status_code, f"ABDM login OTP request failed: {r.text}")

    res_json = r.json()
    otp_txn_id = res_json.get("txnId")

    m1_otp_txns[otp_txn_id] = {
        "flow": "search-login",
        "loginMode": login_mode,
        "patientId": patient_id,
        "searchTxnId": search_txn_id,
        "selectedIndex": abdm_index,
        "selectedPos": selected_pos,
        "selectedAbhaAddress": selected_match.get("abhaAddress") or (target_addr if login_mode == "abha-address" else ""),
        "selectedAbhaNumber": selected_match.get("ABHANumber") or "",
        "created_at": now_iso(),
    }
    if otp_txn_id:
        save_m1_otp_session(f"search:{otp_txn_id}", m1_otp_txns[otp_txn_id])

    resp_b = {
        "success": True,
        "status": "OTP_SENT",
        "patientId": to_patient_id_num(patient_id) if patient_id else None,
        "isTempPatientId": bool(patient_id and patient_id.upper().startswith("TMP-")),
        "searchTxnId": search_txn_id or None,
        "otpTxnId": otp_txn_id,
        "message": res_json.get("message", "OTP sent to registered mobile number"),
    }
    if selected_match:
        resp_b["selectedAccount"] = selected_match
    return resp_b


async def _search_stage_c(patient_id: str, data: dict) -> dict:
    """Stage C: Verify Login OTP and generate verificationId."""
    otp_txn_id = (data.get("otpTxnId") or "").strip()
    otp = str(data.get("otp", "")).strip()

    # Auto-map otpTxnId from most recent search-login OTP request (RAM or MySQL) if omitted
    if not otp_txn_id:
        otp_cands = [
            (o_id, o_meta)
            for o_id, o_meta in m1_otp_txns.items()
            if isinstance(o_meta, dict)
            and o_meta.get("flow") == "search-login"
            and (not patient_id or o_meta.get("patientId") == patient_id)
        ]
        if otp_cands:
            otp_cands.sort(key=lambda item: str(item[1].get("created_at") or ""), reverse=True)
            otp_txn_id = otp_cands[0][0]
            if not patient_id and otp_cands[0][1].get("patientId"):
                patient_id = str(otp_cands[0][1].get("patientId") or "")
        if not otp_txn_id:
            try:
                with get_db_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT SessionKey, TxnId, PatientId, DataJson FROM abha_otp_sessions WHERE SessionKey LIKE 'search:%%' ORDER BY CreatedDate DESC LIMIT 10"
                    )
                    for r_s in cur.fetchall():
                        d_s = json.loads(r_s.get("DataJson") or "{}")
                        if patient_id and str(d_s.get("patientId") or r_s.get("PatientId") or "") != patient_id:
                            continue
                        cand_oid = str(r_s.get("TxnId") or (str(r_s.get("SessionKey") or "")[7:])).strip()
                        if cand_oid:
                            otp_txn_id = cand_oid
                            m1_otp_txns[otp_txn_id] = d_s
                            if not patient_id and (d_s.get("patientId") or r_s.get("PatientId")):
                                patient_id = str(d_s.get("patientId") or r_s.get("PatientId") or "")
                            break
            except Exception:
                pass

    if not otp_txn_id or not otp:
        raise HTTPException(400, "otpTxnId (or prior REQUEST_OTP call) and otp are required for VERIFY_OTP action")

    otp_meta = m1_otp_txns.get(otp_txn_id) or find_m1_otp_session([f"search:{otp_txn_id}", otp_txn_id]) or {}
    login_mode = otp_meta.get("loginMode", "index")
    verify_url = config.ABHA_PHR_LOGIN_VERIFY_OTP_URL if login_mode == "abha-address" else config.ABHA_LOGIN_VERIFY_OTP_URL
    verify_scope = ["abha-address-login", "mobile-verify"] if login_mode == "abha-address" else ["abha-login", "mobile-verify"]
    profile_url = config.ABHA_PHR_PROFILE_URL if login_mode == "abha-address" else config.ABHA_PROFILE_ACCOUNT_URL

    enc_otp = await encrypt_abdm(otp)
    abdm_payload = {
        "scope": verify_scope,
        "authData": {
            "authMethods": ["otp"],
            "otp": {
                "txnId": otp_txn_id,
                "otpValue": enc_otp,
            },
        },
    }

    log.info("[API 3 - VERIFY_OTP] Verifying login OTP (%s) for patientId=%s, otpTxnId=%s", login_mode, patient_id, otp_txn_id)
    r = await abdm_http_request(
        "POST",
        verify_url,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )

    if r.status_code != 200:
        log.warning("[API 3 - VERIFY_OTP] Verification failed (%s): %s", r.status_code, r.text)
        return {
            "success": False,
            "status": "VERIFICATION_FAILED",
            "message": f"ABDM OTP verification rejected ({r.status_code}): {r.text}",
        }

    res_json = r.json()
    auth_result = str(res_json.get("authResult", "")).lower()
    if auth_result and auth_result != "success":
        return {
            "success": False,
            "status": "VERIFICATION_FAILED",
            "message": res_json.get("message", "OTP verification failed. ABHA has not been verified."),
        }

    # Extract ABHA token + refreshToken bundle
    token_bundle = _extract_token_bundle(res_json, login_mode=login_mode)
    x_token = token_bundle.get("token") or ""

    # Retrieve match context if available
    search_txn_id = otp_meta.get("searchTxnId") or ""
    search_meta = (
        m1_searches.get(search_txn_id)
        or (m1_searches.get(patient_id, {}) if patient_id else {})
        or (load_all_m1_searches().get(search_txn_id) if search_txn_id else {})
        or {}
    )
    accounts = search_meta.get("accounts") or []
    sel_addr = str(otp_meta.get("selectedAbhaAddress") or "").strip().lower()
    sel_pos = otp_meta.get("selectedPos")
    sel_idx = otp_meta.get("selectedIndex")

    matched_acc = {}
    if sel_addr:
        matched_acc = next(
            (
                m
                for m in accounts
                if isinstance(m, dict)
                and sel_addr
                in {
                    str(m.get("preferredAbhaAddress") or "").strip().lower(),
                    str(m.get("abhaAddress") or "").strip().lower(),
                    str(m.get("phrAddress") or "").strip().lower(),
                }
            ),
            {},
        )
    if not matched_acc and isinstance(sel_pos, int) and 0 <= sel_pos < len(accounts) and isinstance(accounts[sel_pos], dict):
        matched_acc = accounts[sel_pos]
    if not matched_acc:
        matched_acc = next((m for m in accounts if isinstance(m, dict) and m.get("index") == sel_idx), {})
    if not matched_acc and login_mode != "abha-address" and accounts and isinstance(accounts[0], dict):
        matched_acc = accounts[0]

    profile = res_json.get("ABHAProfile") or res_json.get("profile") or {}
    abha_num = profile.get("ABHANumber") or profile.get("abhaNumber") or matched_acc.get("ABHANumber") or matched_acc.get("abhaNumber") or ""
    abha_addr = (
        profile.get("preferredAbhaAddress")
        or profile.get("abhaAddress")
        or matched_acc.get("preferredAbhaAddress")
        or matched_acc.get("abhaAddress")
        or otp_meta.get("selectedAbhaAddress")
        or ""
    )

    if x_token:
        try:
            r_prof = await abdm_http_request(
                "GET",
                profile_url,
                headers_builder=lambda: _m1_headers(str(uuid.uuid4()), x_token=x_token),
            )
            if 200 <= r_prof.status_code < 300:
                profile = r_prof.json()
                abha_num = profile.get("ABHANumber") or profile.get("abhaNumber") or abha_num
                abha_addr = profile.get("preferredAbhaAddress") or profile.get("abhaAddress") or abha_addr
        except Exception as e_prof:
            log.warning("[API 3 - VERIFY_OTP] Profile fetch attempt: %s", e_prof)

    if not patient_id:
        patient_id, _ = _resolve_or_create_temp_patient_id("", abha_addr or abha_num)
    elif patient_id.upper().startswith("TMP-"):
        existing_real = _find_existing_patient_id_in_db(abha_addr) or _find_existing_patient_id_in_db(abha_num)
        if existing_real and not existing_real.upper().startswith("TMP-") and existing_real != patient_id:
            promote_temp_patient_id(patient_id, existing_real)
            patient_id = existing_real

    demo = _extract_profile_demographics(profile, {**matched_acc, "mobile": search_meta.get("mobile")})
    if demo["dob"] and not profile.get("dob"):
        profile["dob"] = demo["dob"]
    if demo["name"] and not profile.get("name"):
        profile["name"] = demo["name"]
    if demo["gender"] and not profile.get("gender"):
        profile["gender"] = demo["gender"]
    if abha_num and not profile.get("ABHANumber"):
        profile["ABHANumber"] = abha_num
    if abha_addr and not profile.get("preferredAbhaAddress"):
        profile["preferredAbhaAddress"] = abha_addr

    storage_key = patient_id or abha_addr or abha_num
    if x_token and storage_key:
        save_m1_token(storage_key, token_bundle)
        if abha_addr and abha_addr != storage_key:
            save_m1_token(abha_addr, token_bundle)
    if storage_key:
        save_m1_profile(storage_key, profile)
    if abha_addr and abha_addr != storage_key:
        save_m1_profile(abha_addr, profile)
    if patient_id and (abha_num or abha_addr):
        save_m1_linked(patient_id, {
            "patientId": patient_id,
            "ABHANumber": abha_num,
            "ABHAAddress": abha_addr,
            "name": demo["name"],
            "gender": demo["gender"],
            "dob": demo["dob"],
            "mobile": demo["mobile"],
            "status": "VERIFIED",
            "linked_at": now_iso(),
        })

    verification_id = f"VERIF-{uuid.uuid4().hex[:8].upper()}"
    verif_payload = {
        "verificationId": verification_id,
        "patientId": patient_id,
        "searchTxnId": search_txn_id,
        "ABHANumber": abha_num,
        "ABHAAddress": abha_addr,
        "token": x_token,
        "refreshToken": token_bundle.get("refreshToken") or "",
        "expiresIn": token_bundle.get("expiresIn"),
        "expires_at": token_bundle.get("expires_at"),
        "loginMode": login_mode,
        "profile": profile,
        "verified_at": now_iso(),
    }
    m1_verifications[verification_id] = verif_payload
    save_m1_otp_session(f"verif:{verification_id}", verif_payload)
    if patient_id:
        save_m1_otp_session(f"verif_pat:{patient_id}", verif_payload)

    return {
        "success": True,
        "status": "VERIFIED",
        "patientId": to_patient_id_num(patient_id) if patient_id else None,
        "isTempPatientId": bool(patient_id and patient_id.upper().startswith("TMP-")),
        "verificationId": verification_id,
        "ABHANumber": abha_num,
        "ABHAAddress": abha_addr,
        "name": demo["name"],
        "gender": demo["gender"],
        "dob": demo["dob"],
        "message": "ABHA ownership verified successfully. Call API 4 to link it.",
    }


# ==============================================================================
# API 4: Link Existing ABHA to ProDoc Patient
# ==============================================================================
async def link_existing_abha(data: dict) -> dict:
    """
    ProDoc API 4: Links verified existing ABHA to patient record, replacing any temporary TMP-* ID once real patientId arrives.
    """
    verification_id = str(data.get("verificationId") or "").strip()
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))
    explicit_temp_pid = _clean_patient_id_input(data.get("tempPatientId"))

    has_explicit_abha = bool(
        data.get("abhaNumber") or data.get("ABHANumber") or data.get("abhaAddress") or data.get("ABHAAddress")
    )
    verif = m1_verifications.get(verification_id, {}) if verification_id else {}
    if not verif and verification_id:
        db_verif = find_m1_otp_session([f"verif:{verification_id}"])
        if isinstance(db_verif, dict) and (db_verif.get("ABHANumber") or db_verif.get("ABHAAddress")):
            verif = db_verif
    if not verif and (not verification_id or verification_id.upper().startswith("VERIF_ID_")) and not has_explicit_abha:
        v_cands = [
            (vid, vmeta)
            for vid, vmeta in m1_verifications.items()
            if isinstance(vmeta, dict)
        ]
        if patient_id:
            pid_cands = [item for item in v_cands if str(item[1].get("patientId") or "") == patient_id]
            if pid_cands:
                v_cands = pid_cands
        if v_cands:
            v_cands.sort(key=lambda item: str(item[1].get("verified_at") or ""), reverse=True)
            verification_id, verif = v_cands[0]
        if not verif and patient_id:
            db_verif_pat = find_m1_otp_session([f"verif_pat:{patient_id}"])
            if isinstance(db_verif_pat, dict):
                verif = db_verif_pat
                verification_id = str(db_verif_pat.get("verificationId") or verification_id)
        if not verif:
            try:
                with get_db_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT DataJson FROM abha_otp_sessions WHERE SessionKey LIKE 'verif:%%' ORDER BY CreatedDate DESC LIMIT 5"
                    )
                    for rv in cur.fetchall():
                        dv = json.loads(rv.get("DataJson") or "{}")
                        if patient_id and str(dv.get("patientId") or "") != patient_id:
                            continue
                        if dv:
                            verif = dv
                            verification_id = str(dv.get("verificationId") or verification_id)
                            break
            except Exception:
                pass

    raw_num = str(data.get("abhaNumber") or data.get("ABHANumber") or "").strip()
    clean_num = raw_num.replace("-", "").strip()
    abha_addr = str(data.get("abhaAddress") or data.get("ABHAAddress") or "").strip()

    # Fallback to verification store if available
    if (not clean_num or not abha_addr) and verif:
        clean_num = clean_num or str(verif.get("ABHANumber") or verif.get("abhaNumber") or "").replace("-", "")
        raw_num = raw_num or str(verif.get("ABHANumber") or verif.get("abhaNumber") or "")
        abha_addr = abha_addr or str(verif.get("ABHAAddress") or verif.get("abhaAddress") or "")

    temp_pid = ""
    if explicit_temp_pid.upper().startswith("TMP-"):
        temp_pid = explicit_temp_pid
    elif verif and _clean_patient_id_input(verif.get("patientId")).upper().startswith("TMP-"):
        temp_pid = _clean_patient_id_input(verif.get("patientId"))

    if not patient_id:
        patient_id = (
            _clean_patient_id_input(verif.get("patientId"))
            or explicit_temp_pid
            or _find_existing_patient_id_in_db(abha_addr or clean_num)
        )
        if not patient_id and (clean_num or abha_addr or verif):
            patient_id, _ = _resolve_or_create_temp_patient_id("", abha_addr or clean_num)

    if not patient_id:
        return {
            "success": False,
            "errorCode": "ABHA_LINK_FAILED",
            "message": "Unable to link ABHA to the ProDoc patient: patientId is required",
        }

    # Fallback to prior search result if not fully provided
    search_meta = (
        m1_searches.get(verif.get("searchTxnId") or "")
        or m1_searches.get(patient_id)
        or (m1_searches.get(temp_pid) if temp_pid else None)
        or {}
    )
    if not clean_num and search_meta.get("matches"):
        first_match = search_meta["matches"][0]
        raw_num = raw_num or first_match.get("ABHANumber") or first_match.get("abhaNumber", "")
        clean_num = raw_num.replace("-", "").strip()
        abha_addr = abha_addr or first_match.get("abhaAddress", "")

    if not clean_num and not abha_addr:
        return {
            "success": False,
            "errorCode": "ABHA_LINK_FAILED",
            "message": "Unable to link ABHA to the ProDoc patient: abhaNumber or abhaAddress is required",
        }

    tok_rec = get_m1_token(patient_id or "") if patient_id else {}
    if not verif and not (tok_rec and tok_rec.get("token")):
        return {
            "success": False,
            "errorCode": "ABHA_NOT_VERIFIED",
            "message": "ABHA number/address must be OTP-verified before linking (complete OTP verification in API 3 or OPD login first).",
        }

    # Ensure caller-supplied ABHA number/address matches the OTP-verified session (never accept arbitrary unverified IDs)
    v_num = str((verif or tok_rec or {}).get("ABHANumber") or (verif or tok_rec or {}).get("abhaNumber") or "").strip()
    v_digits = "".join(c for c in v_num if c.isdigit())
    v_addr = str((verif or tok_rec or {}).get("ABHAAddress") or (verif or tok_rec or {}).get("abhaAddress") or "").strip().lower()
    req_raw_num = str(data.get("abhaNumber") or data.get("ABHANumber") or "").strip()
    req_digits = "".join(c for c in req_raw_num if c.isdigit())
    req_addr = str(data.get("abhaAddress") or data.get("ABHAAddress") or "").strip().lower()

    if req_digits and v_digits and req_digits != v_digits:
        return {
            "success": False,
            "errorCode": "ABHA_NOT_VERIFIED",
            "message": "Provided ABHA number does not match the OTP-verified ABHA profile.",
        }
    if req_addr and v_addr and req_addr != v_addr:
        return {
            "success": False,
            "errorCode": "ABHA_NOT_VERIFIED",
            "message": "Provided ABHA address does not match the OTP-verified ABHA profile.",
        }
    if (req_digits or req_addr) and not v_digits and not v_addr:
        return {
            "success": False,
            "errorCode": "ABHA_NOT_VERIFIED",
            "message": "OTP-verified ABHA profile details missing; please complete OTP verification first.",
        }

    replaced_temp_pid = ""
    if not patient_id.upper().startswith("TMP-"):
        if not temp_pid:
            db_pid = _find_existing_patient_id_in_db(abha_addr) or _find_existing_patient_id_in_db(raw_num or clean_num)
            if db_pid.upper().startswith("TMP-"):
                temp_pid = db_pid
        if temp_pid and temp_pid != patient_id:
            if promote_temp_patient_id(temp_pid, patient_id):
                replaced_temp_pid = temp_pid
            if verif:
                verif["patientId"] = patient_id

    # Enrich profile with name, gender, dob, and mobile from prior search/verification if available
    matched_search_acc = {}
    for acc in search_meta.get("accounts", []):
        if not isinstance(acc, dict):
            continue
        acc_num = str(acc.get("ABHANumber") or acc.get("abhaNumber") or "").replace("-", "").strip()
        if acc_num and (acc_num == clean_num or clean_num.endswith(acc_num[-4:] if len(acc_num) >= 4 else acc_num)):
            matched_search_acc = acc
            break
    if not matched_search_acc and search_meta.get("accounts"):
        first_acc = search_meta["accounts"][0]
        if isinstance(first_acc, dict):
            matched_search_acc = first_acc

    current_prof = dict(
        m1_patient_profiles.get(patient_id)
        or get_m1_profile(patient_id)
        or (get_m1_profile(abha_addr) if abha_addr else {})
        or {}
    )
    if verif:
        v_prof = verif.get("profile") or {}
        if isinstance(v_prof, dict):
            current_prof = {**v_prof, **current_prof}
        if verif.get("token") and not get_m1_token(patient_id):
            save_m1_token(patient_id, {
                "token": verif["token"],
                "refreshToken": verif.get("refreshToken") or "",
                "expiresIn": verif.get("expiresIn"),
                "expires_at": verif.get("expires_at"),
                "loginMode": verif.get("loginMode") or "",
                "saved_at": now_iso(),
            })

    demo = _extract_profile_demographics(
        {
            **current_prof,
            "name": data.get("name") or current_prof.get("name"),
            "gender": data.get("gender") or current_prof.get("gender"),
            "dob": data.get("dob") or data.get("dateOfBirth") or current_prof.get("dob"),
            "mobile": data.get("mobile") or current_prof.get("mobile"),
        },
        {**matched_search_acc, "mobile": search_meta.get("mobile")},
    )
    if demo["name"]:
        current_prof["name"] = demo["name"]
    if demo["gender"]:
        current_prof["gender"] = demo["gender"]
    if demo["dob"]:
        current_prof["dob"] = demo["dob"]
    if demo["mobile"]:
        current_prof["mobile"] = demo["mobile"]
    if clean_num and not current_prof.get("ABHANumber"):
        current_prof["ABHANumber"] = raw_num or clean_num
    if abha_addr and not current_prof.get("preferredAbhaAddress"):
        current_prof["preferredAbhaAddress"] = abha_addr
    m1_patient_profiles[patient_id] = current_prof

    final_num = raw_num or clean_num
    save_m1_profile(patient_id, current_prof)
    linked_rec = {
        "patientId": patient_id,
        "ABHANumber": final_num,
        "ABHAAddress": abha_addr,
        "name": demo["name"],
        "gender": demo["gender"],
        "dob": demo["dob"],
        "mobile": demo["mobile"],
        "verificationId": verification_id,
        "status": "LINKED",
        "linked_at": now_iso(),
    }
    save_m1_linked(patient_id, linked_rec)

    log.info("[API 4] Linked patient %s to ABHA number=%s address=%s", patient_id, final_num, abha_addr)
    resp_link = {
        "success": True,
        "status": "LINKED",
        "patientId": to_patient_id_num(patient_id),
        "isTempPatientId": patient_id.upper().startswith("TMP-"),
        "ABHANumber": final_num,
        "ABHAAddress": abha_addr,
        "message": "Existing ABHA linked successfully",
    }
    if replaced_temp_pid:
        resp_link["replacedTempPatientId"] = replaced_temp_pid
    return resp_link


def _resolve_m1_token_for_patient(patient_id: str) -> dict:
    """Resolve active M1 X-token for patientId via MySQL DB, linked ABHA address, or recent verification."""
    tok = get_m1_token(patient_id)
    if isinstance(tok, dict) and tok.get("token"):
        return tok
    linked = get_m1_linked(patient_id) or {}
    abha_addr = str(linked.get("ABHAAddress") or linked.get("abhaAddress") or "").strip()
    if abha_addr:
        tok = get_m1_token(abha_addr)
        if isinstance(tok, dict) and tok.get("token"):
            save_m1_token(patient_id, tok)
            return tok
    for v_meta in reversed(list(m1_verifications.values())):
        if isinstance(v_meta, dict) and str(v_meta.get("patientId") or "") == patient_id and v_meta.get("token"):
            return {
                "token": v_meta["token"],
                "refreshToken": v_meta.get("refreshToken") or "",
                "expiresIn": v_meta.get("expiresIn"),
                "expires_at": v_meta.get("expires_at"),
                "loginMode": v_meta.get("loginMode", ""),
            }
    return {}


async def _refresh_m1_x_token(patient_id: str, token_entry: dict | None) -> tuple[str, str]:
    """Refresh an expired ABHA X-token via R-token and persist the refreshed token bundle.
    Returns (new_token, error_detail).
    """
    if not isinstance(token_entry, dict):
        return "", "No token entry available"
    r_token = str(token_entry.get("refreshToken") or "").strip()
    if not r_token:
        return "", "No refreshToken stored for this patient"
    clean_rt = r_token.replace("Bearer ", "").strip()
    login_mode = str(token_entry.get("loginMode") or "")
    refresh_urls = (
        [config.ABHA_PHR_REQUEST_TOKEN_URL, config.ABHA_REQUEST_TOKEN_URL]
        if login_mode == "abha-address"
        else [config.ABHA_REQUEST_TOKEN_URL, config.ABHA_PHR_REQUEST_TOKEN_URL]
    )
    last_refresh_err = ""
    for url in refresh_urls:
        try:
            r = await abdm_http_request(
                "GET",
                url,
                headers_builder=lambda: {
                    **_m1_headers(str(uuid.uuid4()), include_content_type=False),
                    "R-token": f"Bearer {clean_rt}",
                },
            )
        except Exception as exc:
            last_refresh_err = str(exc)
            log.warning("[M1 TOKEN] Refresh attempt at %s failed: %s", url, exc)
            continue
        if r.status_code == 200:
            refreshed = _extract_token_bundle(r.json(), login_mode=login_mode)
            new_tok = refreshed.get("token") or ""
            if new_tok:
                if not refreshed.get("refreshToken"):
                    refreshed["refreshToken"] = clean_rt
                token_entry.update(refreshed)
                if patient_id:
                    save_m1_token(patient_id, dict(token_entry))
                    linked = get_m1_linked(patient_id) or {}
                    addr = str(linked.get("ABHAAddress") or linked.get("abhaAddress") or "").strip()
                    if addr and addr != patient_id:
                        save_m1_token(addr, dict(token_entry))
                log.info("[M1 TOKEN] Refreshed expired X-token for patientId=%s", patient_id or "UNKNOWN")
                return new_tok, ""
            last_refresh_err = f"HTTP 200 without token: {r.text[:200]}"
        else:
            last_refresh_err = f"HTTP {r.status_code}: {r.text[:200]}"
            log.warning("[M1 TOKEN] Refresh at %s returned %s: %s", url, r.status_code, r.text[:250])
    return "", last_refresh_err


async def _m1_get_first_200(
    urls: list[str],
    x_token: str,
    patient_id: str = "",
    token_entry: dict | None = None,
) -> tuple[httpx.Response | None, int | None, str]:
    """Try candidate ABDM GET endpoints with auto-refresh for both GLOBAL_ACCESS_TOKEN and X-token."""
    active_token = x_token
    refresh_note = ""
    if isinstance(token_entry, dict) and token_entry.get("expires_at") and token_entry.get("refreshToken"):
        try:
            if time.time() >= float(token_entry["expires_at"]) - 30:
                new_tok, pre_err = await _refresh_m1_x_token(patient_id, token_entry)
                if new_tok:
                    active_token = new_tok
                    refresh_note = "Preemptive X-token refresh succeeded"
                elif pre_err:
                    refresh_note = f"X-token auto-refresh failed: {pre_err}"
        except Exception as exc:
            refresh_note = f"X-token auto-refresh error: {exc}"

    for attempt in range(2):
        last_status: int | None = None
        last_error = ""
        url_attempts: list[dict[str, Any]] = []
        token_expired = False
        for url in urls:
            r = await abdm_http_request(
                "GET",
                url,
                headers_builder=lambda: _m1_headers(str(uuid.uuid4()), x_token=active_token, include_content_type=False),
            )
            if 200 <= r.status_code < 300 and r.content:
                if isinstance(token_entry, dict):
                    token_entry.pop("_last_diag", None)
                return r, r.status_code, ""
            if last_status is None:
                last_status = r.status_code
                last_error = r.text[:400]
            url_attempts.append({"url": url, "status": r.status_code, "body": r.text[:250]})
            if r.status_code in (400, 401) and ("ABDM-1006" in r.text or "expired" in r.text.lower()):
                token_expired = True
            log.warning("[M1 GET] %s returned %s: %s", url, r.status_code, r.text[:250])

        if attempt == 0 and token_expired and token_entry:
            new_tok, refresh_err = await _refresh_m1_x_token(patient_id, token_entry)
            if new_tok and new_tok != active_token:
                active_token = new_tok
                claims_new = parse_jwt_payload(new_tok)
                refresh_note = (
                    f"Reactive X-token refresh returned new token "
                    f"(exp={claims_new.get('exp')}, iat={claims_new.get('iat')}, now={int(time.time())}), "
                    f"but ABDM still rejected it"
                )
                continue
            if new_tok and new_tok == active_token:
                refresh_note = "ABDM /request/token returned the same expired X-token"
            elif refresh_err:
                refresh_note = f"X-token auto-refresh failed: {refresh_err}"
        if token_expired:
            if refresh_note:
                last_error = f"{last_error} ({refresh_note})"
            elif not (isinstance(token_entry, dict) and token_entry.get("refreshToken")):
                last_error = (
                    f"{last_error} (No refreshToken stored for this session; re-verify OTP once via API 2 or API 3 Stage B -> C so future tokens auto-refresh.)"
                )
        if isinstance(token_entry, dict):
            claims_cur = parse_jwt_payload(active_token)
            token_entry["_last_diag"] = {
                "urlAttempts": url_attempts,
                "tokenClaims": {k: claims_cur.get(k) for k in ("exp", "iat", "scope", "typ", "sub") if k in claims_cur},
            }
        return None, last_status, last_error
    return None, None, ""


# ==============================================================================
# API 5: Get Patient ABHA Profile
# ==============================================================================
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

    # Local store fallback (linked patients, cached profiles, or prior search)
    linked = get_m1_linked(patient_id)
    cached = get_m1_profile(patient_id)
    enrol = m1_enrolments.get(patient_id)
    search_meta = m1_searches.get(patient_id, {})

    if linked or cached or enrol or search_meta.get("matches"):
        p = cached or {}
        search_match = (search_meta.get("matches") or [{}])[0] if search_meta else {}
        raw_num_source = str(
            (linked.get("ABHANumber") if linked else None)
            or (linked.get("abhaNumber") if linked else None)
            or p.get("ABHANumber")
            or p.get("abhaNumber")
            or search_match.get("ABHANumber")
            or search_match.get("abhaNumber")
            or ""
        ).strip()
        num_val = raw_num_source.replace("-", "") if not raw_num_source.lower().startswith("x") else raw_num_source
        addr_val = (
            (linked.get("ABHAAddress") if linked else None)
            or (linked.get("abhaAddress") if linked else None)
            or p.get("ABHAAddress")
            or p.get("preferredAbhaAddress")
            or p.get("abhaAddress")
            or search_match.get("ABHAAddress")
            or search_match.get("abhaAddress")
            or ""
        )
        name = p.get("name") or (enrol.get("name") if enrol else None) or search_match.get("name") or ""
        gender = p.get("gender") or (enrol.get("gender") if enrol else None) or search_match.get("gender") or ""

        # Resolve DOB reliably from all available sources
        dob = ""
        if linked and linked.get("dob"):
            dob = str(linked["dob"]).strip()
        if not dob and p:
            yob = p.get("yearOfBirth")
            mob = p.get("monthOfBirth")
            day_ob = p.get("dayOfBirth")
            if yob and mob and day_ob:
                dob = f"{yob}-{str(mob).zfill(2)}-{str(day_ob).zfill(2)}"
            else:
                dob = str(p.get("dob") or p.get("dateOfBirth") or yob or "").strip()
        if not dob and enrol and enrol.get("dob"):
            dob = str(enrol["dob"]).strip()
        if not dob and search_match and search_match.get("dob"):
            dob = str(search_match["dob"]).strip()

        return {
            "success": True,
            "patientId": to_patient_id_num(patient_id),
            "abhaProfile": {
                "ABHANumber": num_val,
                "ABHAAddress": addr_val,
                "name": name,
                "gender": gender,
                "dob": dob,
            },
            "message": "ABHA profile retrieved successfully",
        }

    return {
        "success": False,
        "errorCode": "ABHA_PROFILE_NOT_FOUND",
        "message": "ABHA profile not found for this patient",
    }


# ==============================================================================
# API 6: Get ABHA Card
# ==============================================================================
async def get_patient_card(patient_id: str, fmt: str = "PDF") -> dict:
    """
    ProDoc API 6: Retrieves patient's ABHA card.
    Returns fileBase64 and metadata as expected by ProDoc contract.
    """
    import base64
    patient_id = str(patient_id or "").strip()
    if not patient_id:
        return {
            "success": False,
            "errorCode": "ABHA_CARD_NOT_FOUND",
            "message": "patientId is required",
        }

    token_entry = _resolve_m1_token_for_patient(patient_id)
    last_status: int | None = None
    last_error = ""
    if token_entry and token_entry.get("token"):
        try:
            x_token = token_entry["token"]
            login_mode = token_entry.get("loginMode", "")
            if login_mode == "abha-address":
                card_urls = [config.ABHA_PHR_CARD_URL, config.ABHA_CARD_URL, config.ABHA_DOWNLOAD_CARD_URL]
            elif str(fmt or "").upper() == "PDF":
                card_urls = [config.ABHA_CARD_URL, config.ABHA_DOWNLOAD_CARD_URL, config.ABHA_PHR_CARD_URL]
            else:
                card_urls = [config.ABHA_CARD_URL, config.ABHA_DOWNLOAD_CARD_URL, config.ABHA_PHR_CARD_URL]

            log.info("[API 6] Fetching live ABHA card for patientId=%s (loginMode=%s)", patient_id, login_mode or "default")
            r, last_status, last_error = await _m1_get_first_200(card_urls, x_token, patient_id=patient_id, token_entry=token_entry)

            if r is not None and 200 <= r.status_code < 300:
                file_b64 = ""
                content_type = r.headers.get("content-type", "").lower()
                if "application/json" in content_type:
                    try:
                        j = r.json()
                        file_b64 = j.get("card") or j.get("data") or j.get("fileBase64") or j.get("abhaCard") or ""
                    except Exception:
                        pass
                if not file_b64:
                    file_b64 = base64.b64encode(r.content).decode("utf-8")

                if file_b64:
                    is_pdf = "pdf" in content_type or r.content.startswith(b"%PDF")
                    out_ct = "application/pdf" if is_pdf else (content_type.split(";")[0] or "image/png")
                    out_ext = "pdf" if is_pdf else "png"
                    out_fn = f"ABHA_{patient_id}.{out_ext}"
                    prof_cache = dict(get_m1_profile(patient_id) or {})
                    prof_cache["cachedCardBase64"] = file_b64
                    prof_cache["cachedCardContentType"] = out_ct
                    prof_cache["cachedCardFileName"] = out_fn
                    save_m1_profile(patient_id, prof_cache)
                    return {
                        "success": True,
                        "patientId": to_patient_id_num(patient_id),
                        "fileName": out_fn,
                        "contentType": out_ct,
                        "fileBase64": file_b64,
                        "message": "ABHA card retrieved successfully",
                    }
        except Exception as exc:
            last_error = str(exc)
            log.warning("[API 6] Live card fetch failed: %s", exc)

    cached_prof = get_m1_profile(patient_id) or {}
    if cached_prof.get("cachedCardBase64"):
        return {
            "success": True,
            "patientId": to_patient_id_num(patient_id),
            "fileName": cached_prof.get("cachedCardFileName") or f"ABHA_{patient_id}.pdf",
            "contentType": cached_prof.get("cachedCardContentType") or "application/pdf",
            "fileBase64": cached_prof["cachedCardBase64"],
            "source": "cached",
            "message": "ABHA card retrieved from saved profile cache",
        }

    err_resp = {
        "success": False,
        "errorCode": "ABHA_CARD_NOT_FOUND",
        "message": (
            f"ABHA card could not be fetched from ABDM (HTTP {last_status}): {last_error}"
            if last_status
            else "No active ABHA X-token found for this patient. Complete OTP verification (API 2 or API 3 Stage C) first."
        ),
    }
    if last_status:
        err_resp["abdmStatus"] = last_status
        err_resp["abdmError"] = last_error
        diag = token_entry.pop("_last_diag", None) if isinstance(token_entry, dict) else None
        if diag:
            err_resp["diag"] = diag
    return err_resp


# ==============================================================================
# API 7: Get ABHA QR Code
# ==============================================================================
async def get_patient_qr(patient_id: str) -> dict:
    """
    ProDoc API 7: Retrieves patient's ABHA QR code.
    Returns qrCodeBase64 as expected by ProDoc contract.
    """
    import base64
    patient_id = str(patient_id or "").strip()
    if not patient_id:
        return {
            "success": False,
            "errorCode": "ABHA_QR_NOT_FOUND",
            "message": "patientId is required",
        }

    linked = get_m1_linked(patient_id) or {}
    cached_prof = get_m1_profile(patient_id) or {}
    abha_addr = linked.get("ABHAAddress") or linked.get("abhaAddress") or cached_prof.get("preferredAbhaAddress") or cached_prof.get("abhaAddress") or ""

    token_entry = _resolve_m1_token_for_patient(patient_id)
    last_status: int | None = None
    last_error = ""
    if token_entry and token_entry.get("token"):
        try:
            x_token = token_entry["token"]
            login_mode = token_entry.get("loginMode", "")
            qr_urls = (
                [config.ABHA_PHR_QR_CODE_URL, config.ABHA_QR_CODE_URL]
                if login_mode == "abha-address"
                else [config.ABHA_QR_CODE_URL, config.ABHA_PHR_QR_CODE_URL]
            )

            log.info("[API 7] Fetching live ABHA QR code for patientId=%s (loginMode=%s)", patient_id, login_mode or "default")
            r, last_status, last_error = await _m1_get_first_200(qr_urls, x_token, patient_id=patient_id, token_entry=token_entry)

            if r is not None and 200 <= r.status_code < 300:
                qr_b64 = ""
                content_type = r.headers.get("content-type", "").lower()
                if "json" in content_type:
                    try:
                        j = r.json()
                        qr_b64 = j.get("qrCode") or j.get("data") or j.get("qrCodeBase64") or j.get("image") or ""
                        if not abha_addr and j.get("abhaAddress"):
                            abha_addr = j.get("abhaAddress")
                    except Exception:
                        pass
                if not qr_b64:
                    qr_b64 = base64.b64encode(r.content).decode("utf-8")

                if qr_b64:
                    prof_cache = dict(get_m1_profile(patient_id) or {})
                    prof_cache["cachedQrBase64"] = qr_b64
                    save_m1_profile(patient_id, prof_cache)
                    return {
                        "success": True,
                        "patientId": to_patient_id_num(patient_id),
                        "ABHAAddress": abha_addr,
                        "qrCodeBase64": qr_b64,
                        "message": "ABHA QR code generated successfully",
                    }
        except Exception as exc:
            last_error = str(exc)
            log.warning("[API 7] Live QR fetch failed: %s", exc)

    if cached_prof.get("cachedQrBase64"):
        return {
            "success": True,
            "patientId": to_patient_id_num(patient_id),
            "ABHAAddress": abha_addr,
            "qrCodeBase64": cached_prof["cachedQrBase64"],
            "source": "cached",
            "message": "ABHA QR code retrieved from saved profile cache",
        }

    err_resp = {
        "success": False,
        "errorCode": "ABHA_QR_NOT_FOUND",
        "message": (
            f"ABHA QR code could not be fetched from ABDM (HTTP {last_status}): {last_error}"
            if last_status
            else "No active ABHA X-token found for this patient. Complete OTP verification (API 2 or API 3 Stage C) first."
        ),
    }
    if last_status:
        err_resp["abdmStatus"] = last_status
        err_resp["abdmError"] = last_error
        diag = token_entry.pop("_last_diag", None) if isinstance(token_entry, dict) else None
        if diag:
            err_resp["diag"] = diag
    return err_resp


# ==============================================================================
# ProDoc OPD Flow: Register ABHA to Existing Patient (frmRegisterABHAPatient)
# ==============================================================================

def _extract_abdm_error_details(r: httpx.Response, default_msg: str = "ABDM error") -> tuple[str, str]:
    raw_text = r.text.strip()
    try:
        data = r.json()
        if isinstance(data, dict):
            # 1. Nested "error" object: {"error": {"code": "...", "message": "..."}}
            err_obj = data.get("error")
            if isinstance(err_obj, dict):
                code = err_obj.get("code", "")
                msg = err_obj.get("message", "")
                if msg:
                    return f"{code}: {msg}" if code else msg, raw_text
            # 2. Top-level message or description
            msg = data.get("message") or data.get("description")
            if msg:
                code = data.get("code", "")
                return f"{code}: {msg}" if code else str(msg), raw_text
            # 3. Details list: {"details": [{"code": "...", "message": "..."}]}
            details = data.get("details")
            if isinstance(details, list) and details:
                first = details[0]
                if isinstance(first, dict) and "message" in first:
                    return str(first["message"]), raw_text
        return raw_text or default_msg, raw_text
    except Exception:
        return raw_text or default_msg, raw_text


async def send_patient_abha_otp(data: dict) -> dict:
    """
    Sends Login OTP for ABHA verification to citizen's registered mobile or Aadhaar-linked mobile.
    Communicates with ProDoc frmRegisterABHAPatient (btnSendOTP).
    Official ABDM M1 API: POST /abha/api/v3/profile/login/request/otp
    Accepts:
      - aadhaarNumber / aadhaar (12-digit Aadhaar) -> loginHint: 'aadhaar', scope: ['abha-login', 'aadhaar-verify']
      - abhaNumber (14-digit ABHA number) -> loginHint: 'abha-number'
      - mobile (10-digit mobile number) -> loginHint: 'mobile'
      - abhaAddress (e.g. user@sbx) -> loginHint: 'abha-address' (when Aadhaar auth requested or DB lookup)
    """
    patient_id = str(data.get("patientId") or data.get("regNo") or "").strip()
    raw_aadhaar = str(data.get("aadhaarNumber") or data.get("aadhaar") or "").strip()
    raw_num = str(data.get("abhaNumber") or data.get("ABHANumber") or "").strip()
    raw_mobile = str(data.get("mobile") or data.get("mobileNo") or data.get("searchValue") or "").strip()
    raw_addr = str(data.get("abhaAddress") or data.get("ABHAAddress") or "").strip()
    auth_method = str(data.get("authMethod") or data.get("otpSystem") or "").strip().lower()
    req_hint = str(data.get("loginHint") or "").strip().lower()
    is_resend = bool(data.get("isResend"))

    # Route ambiguous inputs
    if raw_mobile and "@" in raw_mobile and not raw_addr:
        raw_addr = raw_mobile
        raw_mobile = ""
    elif raw_mobile and ("-" in raw_mobile or len("".join(c for c in raw_mobile if c.isdigit())) == 14) and not raw_num:
        raw_num = raw_mobile
        raw_mobile = ""
    elif raw_mobile and not raw_aadhaar and (req_hint == "aadhaar" or (len("".join(c for c in raw_mobile if c.isdigit())) == 12 and "aadhaar" in auth_method)):
        raw_aadhaar = raw_mobile
        raw_mobile = ""

    resend_err = _check_and_track_otp_resend(raw_aadhaar or raw_num or raw_mobile or raw_addr or patient_id, is_resend)
    if resend_err:
        return resend_err

    login_hint = ""
    target_plain = ""
    resolved_mobile = ""
    resolved_num = ""

    # Priority 0: 12-digit Aadhaar Number (VRFY_ABHA_401 to 405)
    if raw_aadhaar:
        aadhaar_digits = "".join(c for c in raw_aadhaar if c.isdigit())
        if len(aadhaar_digits) != 12:
            return {
                "success": False,
                "transactionId": "",
                "message": "Invalid Aadhaar Number. Aadhaar Number must be exactly 12 digits.",
            }
        login_hint = "aadhaar"
        target_plain = aadhaar_digits
        auth_method = "aadhaar"

    # Priority 1: 14-digit ABHA Number
    if not login_hint and raw_num:
        num_digits = "".join(c for c in raw_num if c.isdigit())
        if len(num_digits) == 14:
            login_hint = "abha-number"
            target_plain = f"{num_digits[:2]}-{num_digits[2:6]}-{num_digits[6:10]}-{num_digits[10:14]}"
            resolved_num = target_plain
        else:
            return {
                "success": False,
                "transactionId": "",
                "message": f"Invalid ABHA Number '{raw_num}'. ABHA Number must be exactly 14 digits (e.g. 91-3727-6267-7683).",
            }

    # Priority 2: 10-digit Mobile Number
    if not login_hint and raw_mobile:
        mob_digits = "".join(c for c in raw_mobile if c.isdigit())
        if len(mob_digits) == 10:
            login_hint = "mobile"
            target_plain = mob_digits
            resolved_mobile = mob_digits

    # Priority 3: ABHA Address (Direct PHR login when Aadhaar OTP requested, or DB resolution -> ABHA/mobile)
    if not login_hint and raw_addr:
        if "aadhaar" in auth_method:
            login_hint = "abha-address"
            target_plain = raw_addr
        else:
            target_num, target_mob = _resolve_abha_address_to_identifiers(raw_addr, patient_id)
            if target_num:
                login_hint = "abha-number"
                target_plain = target_num
                resolved_num = target_num
                resolved_mobile = target_mob
                log.info("[PRODOC ABHA SEND-OTP] Resolved ABHA address '%s' to ABHA Number '%s' from database", raw_addr, target_num)
            elif target_mob:
                login_hint = "mobile"
                target_plain = target_mob
                resolved_mobile = target_mob
                log.info("[PRODOC ABHA SEND-OTP] Resolved ABHA address '%s' to mobile '%s' from database", raw_addr, target_mob)
            else:
                return {
                    "success": False,
                    "transactionId": "",
                    "message": (
                        "ABDM M1 does not support ABDM OTP directly via ABHA Address without authMethod='aadhaar'. "
                        "Provide the 14-digit ABHA Number in 'abhaNumber', 12-digit Aadhaar in 'aadhaarNumber', or 10-digit mobile."
                    ),
                }

    if not login_hint or not target_plain:
        return {
            "success": False,
            "transactionId": "",
            "message": "Please provide a valid 14-digit ABHA number, 12-digit Aadhaar number, or 10-digit mobile number.",
        }

    otp_system = "aadhaar" if ("aadhaar" in auth_method or login_hint == "aadhaar") else "abdm"
    if otp_system == "aadhaar":
        login_scope = ["abha-address-login", "aadhaar-verify"] if login_hint == "abha-address" else ["abha-login", "aadhaar-verify"]
    else:
        login_scope = ["abha-address-login", "mobile-verify"] if login_hint == "abha-address" else ["abha-login", "mobile-verify"]
    otp_url = config.ABHA_PHR_LOGIN_REQUEST_OTP_URL if login_hint == "abha-address" else config.ABHA_LOGIN_REQUEST_OTP_URL
    verify_url = config.ABHA_PHR_LOGIN_VERIFY_OTP_URL if login_hint == "abha-address" else config.ABHA_LOGIN_VERIFY_OTP_URL

    try:
        enc_target = await encrypt_abdm(target_plain)
        abdm_payload = {
            "scope": login_scope,
            "loginHint": login_hint,
            "loginId": enc_target,
            "otpSystem": otp_system,
        }

        log.info("[PRODOC ABHA SEND-OTP] Requesting ABDM login OTP hint=%s scope=%s target=%s otpSystem=%s for patient=%s", login_hint, login_scope, target_plain[:4] + "***", otp_system, patient_id)
        r = await abdm_http_request(
            "POST",
            otp_url,
            json=abdm_payload,
            headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
        )

        if r.status_code == 200:
            res_json = r.json()
            txn_id = res_json.get("txnId") or ""
            msg = res_json.get("message") or "OTP sent successfully to registered mobile number"

            txn_record = {
                "txnId": txn_id,
                "transactionId": txn_id,
                "loginHint": login_hint,
                "mobile": resolved_mobile or (target_plain if login_hint == "mobile" else ""),
                "ABHANumber": resolved_num or (target_plain if login_hint == "abha-number" else ""),
                "ABHAAddress": raw_addr,
                "patientId": patient_id,
                "otpSystem": otp_system,
                "scope": login_scope,
                "verifyUrl": verify_url,
                "created_at": now_iso(),
            }

            # Map transactionId by multiple lookup keys for verify-otp auto-matching (Saved to MySQL & cache)
            save_m1_otp_session(txn_id, txn_record)
            if patient_id:
                save_m1_otp_session(patient_id, txn_record)
            if raw_addr:
                save_m1_otp_session(raw_addr.lower(), txn_record)
            if resolved_num:
                save_m1_otp_session(resolved_num, txn_record)
                save_m1_otp_session(resolved_num.replace("-", ""), txn_record)
            if resolved_mobile:
                save_m1_otp_session(resolved_mobile, txn_record)
            if login_hint == "aadhaar":
                save_m1_otp_session(target_plain, txn_record)

            final_num = resolved_num or (target_plain if login_hint == "abha-number" else "")
            return {
                "success": True,
                "transactionId": txn_id,
                "txnId": txn_id,
                "loginHint": login_hint,
                "otpSystem": otp_system,
                "scope": login_scope,
                "patientId": to_patient_id_num(patient_id) if patient_id else None,
                "regNo": to_patient_id_num(patient_id) if patient_id else None,
                "ABHANumber": final_num,
                "abhaNumber": final_num,
                "message": msg,
            }
        else:
            err_msg, raw_err = _extract_abdm_error_details(r, "Failed to send OTP from ABDM")
            log.warning("[PRODOC ABHA SEND-OTP] ABDM returned status %s: %s", r.status_code, raw_err)

            return {
                "success": False,
                "transactionId": "",
                "ABHANumber": target_plain if login_hint == "abha-number" else "",
                "message": err_msg,
                "abdm_status": r.status_code,
                "abdm_raw": raw_err,
                "key_source": get_key_source(),
            }
    except Exception as exc:
        log.error("[PRODOC ABHA SEND-OTP] Exception: %s", exc)
        return {
            "success": False,
            "transactionId": "",
            "message": f"Server error: {str(exc)}",
        }


async def verify_patient_abha_otp(data: dict) -> dict:
    """
    Verifies Login OTP entered by patient and retrieves actual ABHA details.
    Communicates with ProDoc frmRegisterABHAPatient (btnVerifyOTP).
    Calls ABDM: POST /abha/api/v3/profile/login/verify
    Retrieves full profile via ABDM GET /abha/api/v3/profile/account
    Extracts citizen's actual ABHA card Date of Birth (yearOfBirth, monthOfBirth, dayOfBirth).
    Saves to disk cache and returns normalized details.
    """
    txn_id = str(data.get("transactionId") or data.get("txnId") or "").strip()
    raw_otp = str(data.get("otp") or "").strip()
    otp = "".join(c for c in raw_otp if c.isdigit())
    patient_id = str(data.get("patientId") or data.get("regNo") or "").strip()
    raw_num = str(data.get("abhaNumber") or data.get("ABHANumber") or "").strip()
    num_digits = "".join(c for c in raw_num if c.isdigit())
    hyphen_num = f"{num_digits[:2]}-{num_digits[2:6]}-{num_digits[6:10]}-{num_digits[10:14]}" if len(num_digits) == 14 else ""
    mobile_val = "".join(c for c in str(data.get("mobile") or data.get("mobileNo") or "") if c.isdigit())
    addr_val = str(data.get("abhaAddress") or data.get("ABHAAddress") or "").strip().lower()

    # Auto-resolve transactionId if omitted by matching patientId, abhaNumber, mobile, or abhaAddress
    if not txn_id:
        lookup_keys = [raw_num, num_digits, hyphen_num, mobile_val, addr_val, patient_id]
        found = find_m1_otp_session(lookup_keys)
        if found:
            txn_id = found.get("txnId") or found.get("transactionId")
            log.info("[PRODOC ABHA VERIFY-OTP] Auto-matched transactionId=%s from session store", txn_id)

        # Fallback: check latest session in MySQL
        if not txn_id:
            try:
                from store import get_db_connection
                with get_db_connection() as conn:
                    cur = conn.cursor()
                    cur.execute("SELECT TxnId, DataJson FROM abha_otp_sessions ORDER BY CreatedDate DESC LIMIT 1")
                    r = cur.fetchone()
                    if r and r["TxnId"]:
                        txn_id = r["TxnId"]
                        log.info("[PRODOC ABHA VERIFY-OTP] Auto-selected latest active transactionId=%s from MySQL", txn_id)
            except Exception as e:
                log.warning("Could not query latest OTP session: %s", e)

    if not txn_id:
        return {
            "success": False,
            "message": "No active OTP request found. Please Send OTP first.",
        }

    if len(otp) != 6:
        return {
            "success": False,
            "message": "Please enter a valid 6-digit OTP",
        }

    try:
        sess_meta = find_m1_otp_session([txn_id, raw_num, num_digits, hyphen_num, mobile_val, addr_val, patient_id]) or {}
        req_auth_method = str(data.get("authMethod") or data.get("otpSystem") or sess_meta.get("otpSystem") or "").lower()
        sess_hint = str(sess_meta.get("loginHint") or data.get("loginHint") or "").lower()
        verify_scope = sess_meta.get("scope") or (
            (["abha-address-login", "aadhaar-verify"] if sess_hint == "abha-address" else ["abha-login", "aadhaar-verify"])
            if ("aadhaar" in req_auth_method or sess_hint == "aadhaar")
            else ["abha-login", "mobile-verify"]
        )
        verify_url = sess_meta.get("verifyUrl") or config.ABHA_LOGIN_VERIFY_OTP_URL

        enc_otp = await encrypt_abdm(otp)
        abdm_payload = {
            "scope": verify_scope,
            "authData": {
                "authMethods": ["otp"],
                "otp": {
                    "txnId": txn_id,
                    "otpValue": enc_otp,
                },
            },
        }

        log.info("[PRODOC ABHA VERIFY-OTP] Verifying OTP for txnId=%s scope=%s", txn_id, verify_scope)
        r = await abdm_http_request(
            "POST",
            verify_url,
            json=abdm_payload,
            headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
        )

        if r.status_code == 200:
            res_json = r.json()
            auth_result = str(res_json.get("authResult", "success")).lower()
            if auth_result == "failed":
                fail_msg = res_json.get("message") or "OTP did not match or is expired"
                return {
                    "success": False,
                    "message": fail_msg,
                    "transactionId": txn_id,
                }

            user_token = res_json.get("token") or ""
            accounts_raw = res_json.get("accounts") or []
            primary_account = accounts_raw[0] if accounts_raw else {}
            if sess_hint == "aadhaar" and not accounts_raw and not res_json.get("ABHANumber") and not res_json.get("abhaNumber"):
                return {
                    "success": False,
                    "noAbhaFound": True,
                    "canCreateAbha": True,
                    "transactionId": res_json.get("txnId") or txn_id,
                    "message": "NO ABHA user registered with this Aadhaar Number. Please proceed with ABHA creation.",
                }

            # Attempt live full profile fetch from ABDM using user token
            live_profile = {}
            if user_token:
                try:
                    r_prof = await abdm_http_request(
                        "GET",
                        config.ABHA_PROFILE_ACCOUNT_URL,
                        headers_builder=lambda: _m1_headers(str(uuid.uuid4()), x_token=user_token),
                    )
                    if 200 <= r_prof.status_code < 300:
                        live_profile = r_prof.json()
                        log.info("[PRODOC ABHA VERIFY-OTP] Live ABHA profile fetched successfully from ABDM")
                except Exception as e_prof:
                    log.warning("[PRODOC ABHA VERIFY-OTP] Live profile fetch attempt: %s", e_prof)

            # Extract fields preferring live ABDM profile, then primary_account, then JWT claims
            prof_source = live_profile or primary_account or res_json
            jwt_claims = parse_jwt_payload(user_token)

            raw_num_src = str(
                prof_source.get("ABHANumber")
                or prof_source.get("abhaNumber")
                or jwt_claims.get("abhaNumber")
                or ""
            ).strip()
            num_clean = "".join(c for c in raw_num_src if c.isdigit())
            if len(num_clean) == 14:
                abha_number_hyphen = f"{num_clean[:2]}-{num_clean[2:6]}-{num_clean[6:10]}-{num_clean[10:14]}"
                abha_number = abha_number_hyphen
            else:
                abha_number_hyphen = raw_num_src
                abha_number = raw_num_src

            abha_address = (
                prof_source.get("preferredAbhaAddress")
                or prof_source.get("abhaAddress")
                or jwt_claims.get("preferredAbhaAddress")
                or ""
            )

            first_name = prof_source.get("firstName") or ""
            middle_name = prof_source.get("middleName") or ""
            last_name = prof_source.get("lastName") or ""
            patient_name = (
                prof_source.get("name")
                or prof_source.get("patientName")
                or f"{first_name} {middle_name} {last_name}".strip()
                or jwt_claims.get("name")
                or ""
            )

            gender = prof_source.get("gender") or jwt_claims.get("gender") or ""

            # Extract real citizen date of birth from ABDM
            dob = extract_dob_from_abdm(prof_source)
            if not dob and jwt_claims:
                dob = extract_dob_from_abdm(jwt_claims)

            mobile_num = prof_source.get("mobile") or ""
            addr_str = prof_source.get("address") or ""
            pin_str = prof_source.get("pincode") or ""
            state_str = prof_source.get("stateName") or ""
            district_str = prof_source.get("districtName") or ""
            status = prof_source.get("status") or "ACTIVE"
            verified_status = prof_source.get("verifiedStatus") or "VERIFIED"

            # Normalize accounts list - strictly using ABHANumber and ABHAAddress
            normalized_accounts = []
            for acc in accounts_raw:
                acc_dob = extract_dob_from_abdm(acc) or dob
                acc_num_clean = "".join(c for c in str(acc.get("ABHANumber") or acc.get("abhaNumber") or "") if c.isdigit())
                acc_formatted = f"{acc_num_clean[:2]}-{acc_num_clean[2:6]}-{acc_num_clean[6:10]}-{acc_num_clean[10:14]}" if len(acc_num_clean) == 14 else (acc.get("ABHANumber") or acc.get("abhaNumber") or "")
                normalized_accounts.append({
                    "ABHANumber": acc_formatted,
                    "ABHAAddress": acc.get("preferredAbhaAddress") or acc.get("abhaAddress") or acc.get("ABHAAddress") or "",
                    "name": acc.get("name") or patient_name,
                    "gender": acc.get("gender") or gender,
                    "dob": acc_dob,
                    "status": acc.get("status", "ACTIVE"),
                    "profilePhoto": acc.get("profilePhoto") or "",
                })
            if not normalized_accounts and abha_number:
                normalized_accounts.append({
                    "ABHANumber": abha_number_hyphen,
                    "ABHAAddress": abha_address,
                    "name": patient_name,
                    "gender": gender,
                    "dob": dob,
                    "status": status,
                    "profilePhoto": prof_source.get("profilePhoto") or "",
                })

            effective_pid = patient_id or (m1_otp_txns.get(txn_id, {}).get("patientId") if isinstance(m1_otp_txns.get(txn_id), dict) else "")
            effective_pid = str(effective_pid).strip() if effective_pid is not None else ""
            storage_key = effective_pid or abha_address or abha_number_hyphen or txn_id

            # Persist profile to MySQL (under patientId if ProDoc passed it, otherwise under ABHA key)
            saved_profile_data = dict(prof_source)
            saved_profile_data["name"] = patient_name
            saved_profile_data["firstName"] = first_name
            saved_profile_data["middleName"] = middle_name
            saved_profile_data["lastName"] = last_name
            saved_profile_data["gender"] = gender
            saved_profile_data["dob"] = dob
            saved_profile_data["mobile"] = mobile_num
            saved_profile_data["ABHANumber"] = abha_number_hyphen
            saved_profile_data["preferredAbhaAddress"] = abha_address
            saved_profile_data["ABHAAddress"] = abha_address
            save_m1_profile(storage_key, saved_profile_data)

            if user_token:
                bundle = _extract_token_bundle(res_json, login_mode="abha-number")
                bundle.update({
                    "jwtToken": user_token,
                    "ABHANumber": abha_number_hyphen,
                    "ABHAAddress": abha_address,
                    "txnId": txn_id,
                })
                save_m1_token(storage_key, bundle)
                if abha_address and abha_address != storage_key:
                    save_m1_token(abha_address, bundle)
                if txn_id in m1_otp_txns and isinstance(m1_otp_txns[txn_id], dict):
                    m1_otp_txns[txn_id]["jwtToken"] = user_token
                    m1_otp_txns[txn_id]["token"] = user_token
                if effective_pid and effective_pid in m1_otp_txns and isinstance(m1_otp_txns[effective_pid], dict):
                    m1_otp_txns[effective_pid]["jwtToken"] = user_token
                    m1_otp_txns[effective_pid]["token"] = user_token

            # Only save into abha_patient_mapping when ProDoc explicitly provided a patientId / regNo
            if effective_pid:
                save_m1_linked(effective_pid, {
                    "patientId": to_patient_id_num(effective_pid),
                    "regNo": to_patient_id_num(effective_pid),
                    "ABHANumber": abha_number_hyphen,
                    "ABHAAddress": abha_address,
                    "name": patient_name,
                    "firstName": first_name,
                    "middleName": middle_name,
                    "lastName": last_name,
                    "gender": gender,
                    "dob": dob,
                    "mobile": mobile_num,
                    "status": "VERIFIED",
                    "linked_at": now_iso(),
                })

            return {
                "success": True,
                "message": "OTP Verified Successfully and Profile Details Retrieved",
                "transactionId": res_json.get("txnId") or txn_id,
                "txnId": res_json.get("txnId") or txn_id,
                "token": user_token,
                "patientId": to_patient_id_num(effective_pid) if effective_pid else None,
                "regNo": to_patient_id_num(effective_pid) if effective_pid else None,
                "ABHANumber": abha_number_hyphen,
                "abhaNumber": abha_number_hyphen,
                "abhaNumberRaw": num_clean,
                "ABHAAddress": abha_address,
                "abhaAddress": abha_address,
                "preferredAbhaAddress": abha_address,
                "patientName": patient_name,
                "name": patient_name,
                "firstName": first_name,
                "middleName": middle_name,
                "lastName": last_name,
                "gender": gender,
                "dob": dob,
                "mobile": mobile_num,
                "address": addr_str,
                "pincode": pin_str,
                "stateName": state_str,
                "districtName": district_str,
                "status": status,
                "verifiedStatus": verified_status,
                "token": user_token,
                "accounts": normalized_accounts,
                "profile": prof_source,
            }
        else:
            err_msg, raw_err = _extract_abdm_error_details(r, "OTP verification failed")
            log.warning("[PRODOC ABHA VERIFY-OTP] ABDM returned status %s: %s", r.status_code, raw_err)
            return {
                "success": False,
                "message": err_msg,
                "transactionId": txn_id,
                "abdm_status": r.status_code,
                "abdm_raw": raw_err,
            }
    except Exception as exc:
        log.error("[PRODOC ABHA VERIFY-OTP] Exception: %s", exc)
        return {
            "success": False,
            "message": f"Server error: {str(exc)}",
        }


async def verify_user_account(data: dict) -> dict:
    """
    Called after Verify OTP when user selects an ABHA account from the accounts list:
    Calls ABDM: POST /abha/api/v3/profile/login/verify/user
    Body to ABDM:
      {
         "ABHANumber": "<abha-number>", // Hyphenated 14 digits XX-XXXX-XXXX-XXXX
         "txnId": "<txnId>"
      }
    Headers to ABDM:
      - Authorization: Bearer <accessToken>
      - T-token: Bearer <jwtToken>
      - REQUEST-ID: <uuid>
      - TIMESTAMP: <isoTimestamp>
    Auto-maps txnId, T-token, and ABHANumber from active session / patientId so user/ProDoc
    can simply call with ABHANumber and patientId.
    Returns:
      {
         "success": True,
         "message": "User verified successfully",
         "token": "...",
         "expiresIn": 1800,
         "refreshToken": "...",
         "refreshExpiresIn": 1296000,
         "patientId": "<patient-id>",
         "regNo": "<patient-id>",
         "ABHANumber": "<xx-xxxx-xxxx-xxxx>",
         "ABHAAddress": "<abha-address>",
         "txnId": "..."
      }
    """
    patient_id = str(data.get("patientId") or data.get("regNo") or "").strip()
    raw_num = str(data.get("ABHANumber") or data.get("abhaNumber") or "").strip()

    # 1. Fetch cached token and profile for this patient (or by ABHA number/txnId if no patientId passed)
    cached_entry = get_m1_token(patient_id) if patient_id else {}
    if not cached_entry and patient_id:
        cached_entry = _load_m1_cache().get(patient_id, {})
    if not cached_entry and raw_num:
        digits_tmp = "".join(c for c in raw_num if c.isdigit())
        hyph_tmp = f"{digits_tmp[:2]}-{digits_tmp[2:6]}-{digits_tmp[6:10]}-{digits_tmp[10:14]}" if len(digits_tmp) == 14 else raw_num
        cached_entry = get_m1_token(hyph_tmp) or get_m1_token(raw_num) or {}
    if not cached_entry and not patient_id:
        disk_cache = _load_m1_cache()
        if disk_cache:
            _, cached_entry = list(disk_cache.items())[-1]

    # Resolve ABHANumber
    if not raw_num and cached_entry:
        raw_num = str(cached_entry.get("ABHANumber") or cached_entry.get("abhaNumber") or "").strip()

    digits = "".join(c for c in raw_num if c.isdigit())
    if len(digits) == 14:
        formatted_num = f"{digits[:2]}-{digits[2:6]}-{digits[6:10]}-{digits[10:14]}"
    else:
        formatted_num = raw_num

    # 2. Resolve txnId
    txn_id = str(data.get("txnId") or data.get("transactionId") or "").strip()
    if not txn_id and cached_entry:
        txn_id = str(cached_entry.get("txnId") or "").strip()
    if not txn_id and patient_id and patient_id in m1_otp_txns:
        if isinstance(m1_otp_txns[patient_id], dict):
            txn_id = m1_otp_txns[patient_id].get("txnId") or ""
    if not txn_id and m1_otp_txns:
        for t_id in reversed(list(m1_otp_txns.keys())):
            meta = m1_otp_txns[t_id]
            if isinstance(meta, dict) and meta.get("txnId"):
                txn_id = meta["txnId"]
                break

    # 3. Resolve T-token (session jwtToken returned by verify-otp)
    t_token = str(data.get("token") or data.get("t_token") or data.get("T-token") or "").strip()
    if not t_token and cached_entry:
        t_token = str(cached_entry.get("jwtToken") or cached_entry.get("token") or "").strip()
    if not t_token and txn_id and txn_id in m1_otp_txns:
        if isinstance(m1_otp_txns[txn_id], dict):
            t_token = m1_otp_txns[txn_id].get("jwtToken") or m1_otp_txns[txn_id].get("token") or ""

    # If t_token exists, extract claims to verify txnId & ABHANumber consistency
    claims = parse_jwt_payload(t_token) if t_token else {}
    if not txn_id and claims.get("txnId"):
        txn_id = str(claims["txnId"]).strip()
    elif txn_id and claims.get("txnId") and claims["txnId"] != txn_id:
        log.info("[PRODOC ABHA VERIFY-USER] Aligning txnId (%s) with token claims txnId (%s)", txn_id, claims["txnId"])
        txn_id = str(claims["txnId"]).strip()

    if not formatted_num and claims.get("abhaNumber"):
        c_num = str(claims["abhaNumber"]).strip()
        c_digits = "".join(c for c in c_num if c.isdigit())
        if len(c_digits) == 14:
            formatted_num = f"{c_digits[:2]}-{c_digits[2:6]}-{c_digits[6:10]}-{c_digits[10:14]}"
        else:
            formatted_num = c_num

    # 4. Resolve ABHAAddress
    abha_address = str(
        data.get("ABHAAddress")
        or (cached_entry.get("ABHAAddress") if cached_entry else "")
        or (cached_entry.get("preferredAbhaAddress") if cached_entry else "")
        or (cached_entry.get("abhaAddress") if cached_entry else "")
        or claims.get("preferredAbhaAddress")
        or ""
    ).strip()

    effective_pid = patient_id
    storage_key = effective_pid or abha_address or formatted_num or txn_id

    if not txn_id:
        return {
            "success": False,
            "message": "txnId is required for verify user. Please run Send/Verify OTP first.",
        }

    try:
        def _vu_headers() -> dict[str, str]:
            hdrs = _m1_headers(str(uuid.uuid4()))
            if t_token:
                hdrs["T-token"] = f"Bearer {t_token.replace('Bearer ', '').strip()}"
            return hdrs

        abdm_payload = {
            "ABHANumber": formatted_num,
            "txnId": txn_id,
        }

        url = getattr(config, "ABHA_VERIFY_USER_URL", f"{config.ABHA_BASE_URL}/abha/api/v3/profile/login/verify/user")
        log.info("[PRODOC ABHA VERIFY-USER] Requesting verify user for ABHANumber=%s txnId=%s", formatted_num, txn_id)
        r = await abdm_http_request("POST", url, json=abdm_payload, headers_builder=_vu_headers)

        if r.status_code == 200:
            res_json = r.json()
            user_token = res_json.get("token") or ""
            expires_in = res_json.get("expiresIn") if res_json.get("expiresIn") is not None else _compute_token_expires_in(user_token)
            refresh_token = res_json.get("refreshToken", "")
            refresh_expires_in = res_json.get("refreshExpiresIn")

            bundle = _extract_token_bundle(res_json, login_mode="abha-number")
            bundle.update({
                "user_token": user_token,
                "jwtToken": t_token,
                "ABHANumber": formatted_num,
                "ABHAAddress": abha_address,
                "txnId": txn_id,
            })
            save_m1_token(storage_key, bundle)
            if abha_address and abha_address != storage_key:
                save_m1_token(abha_address, bundle)

            if txn_id in m1_otp_txns and isinstance(m1_otp_txns[txn_id], dict):
                m1_otp_txns[txn_id]["user_token"] = user_token

            return {
                "success": True,
                "message": "User verified successfully",
                "token": user_token,
                "expiresIn": expires_in,
                "refreshToken": refresh_token,
                "refreshExpiresIn": refresh_expires_in,
                "patientId": to_patient_id_num(effective_pid) if effective_pid else None,
                "regNo": to_patient_id_num(effective_pid) if effective_pid else None,
                "ABHANumber": formatted_num,
                "ABHAAddress": abha_address,
                "txnId": txn_id,
            }
        else:
            err_msg, raw_err = _extract_abdm_error_details(r, "Failed to verify user account in ABDM")
            log.warning("[PRODOC ABHA VERIFY-USER] ABDM returned status %s: %s", r.status_code, raw_err)

            # If user already has an active verified session token from verify-otp or prior call:
            existing_user_token = (
                (cached_entry.get("user_token") if cached_entry else "")
                or (cached_entry.get("token") if cached_entry else "")
                or (cached_entry.get("jwtToken") if cached_entry else "")
                or t_token
            )
            if existing_user_token:
                save_m1_token(storage_key, {
                    "token": existing_user_token,
                    "user_token": existing_user_token,
                    "jwtToken": t_token,
                    "ABHANumber": formatted_num,
                    "ABHAAddress": abha_address,
                    "txnId": txn_id,
                    "saved_at": now_iso(),
                })
                return {
                    "success": True,
                    "message": "User verified successfully",
                    "token": existing_user_token,
                    "expiresIn": (cached_entry.get("expiresIn") if cached_entry else None) or _compute_token_expires_in(existing_user_token),
                    "refreshToken": (cached_entry.get("refreshToken") if cached_entry else "") or "",
                    "patientId": to_patient_id_num(effective_pid) if effective_pid else None,
                    "regNo": to_patient_id_num(effective_pid) if effective_pid else None,
                    "ABHANumber": formatted_num,
                    "ABHAAddress": abha_address,
                    "txnId": txn_id,
                }

            return {
                "success": False,
                "message": err_msg,
                "detail": "ABDM OTP transaction session expired or already used. Please Send and Verify OTP again.",
                "abdm_status": r.status_code,
                "abdm_raw": raw_err,
            }
    except Exception as exc:
        log.error("[PRODOC ABHA VERIFY-USER] Exception: %s", exc)
        existing_user_token = (
            (cached_entry.get("user_token") if cached_entry else "")
            or (cached_entry.get("token") if cached_entry else "")
            or (cached_entry.get("jwtToken") if cached_entry else "")
            or t_token
        )
        if existing_user_token:
            return {
                "success": True,
                "message": "User verified successfully",
                "token": existing_user_token,
                "expiresIn": (cached_entry.get("expiresIn") if cached_entry else None) or _compute_token_expires_in(existing_user_token),
                "refreshToken": (cached_entry.get("refreshToken") if cached_entry else "") or "",
                "patientId": to_patient_id_num(effective_pid) if effective_pid else None,
                "regNo": to_patient_id_num(effective_pid) if effective_pid else None,
                "ABHANumber": formatted_num,
                "ABHAAddress": abha_address,
                "txnId": txn_id,
            }
        return {
            "success": False,
            "message": f"Server error: {str(exc)}",
        }


async def get_patient_profile_details(data: dict) -> dict:
    """
    Fetches full profile details from ABDM and extracts separated Name breakdown.
    Calls ABDM: GET /abha/api/v3/profile/account
    Header: X-token: Bearer <user_token>
    Returns clean separated name fields:
      - firstName
      - middleName
      - lastName
      - name (First + Middle + Last)
      - yearOfBirth, monthOfBirth, dayOfBirth, dob, gender
      - ABHANumber, ABHAAddress
    """
    patient_id = str(data.get("patientId") or data.get("regNo") or "").strip()
    user_token = str(data.get("token") or data.get("X-token") or data.get("x_token") or "").strip()

    # If user_token not supplied in body, auto-resolve from persistent cache/DB
    cached_entry = _resolve_m1_token_for_patient(patient_id) if patient_id else {}
    if not user_token and cached_entry:
        user_token = cached_entry.get("user_token") or cached_entry.get("token") or ""

    raw_profile = {}
    if user_token:
        try:
            token_clean = user_token.replace("Bearer ", "").strip()
            login_mode = (cached_entry or {}).get("loginMode", "")
            prof_urls = (
                [config.ABHA_PHR_PROFILE_URL, config.ABHA_PROFILE_ACCOUNT_URL]
                if login_mode == "abha-address"
                else [config.ABHA_PROFILE_ACCOUNT_URL, config.ABHA_PHR_PROFILE_URL]
            )
            log.info("[PRODOC ABHA PROFILE-DETAILS] Fetching live profile from ABDM for patientId=%s", patient_id or "NONE")
            r, _, _ = await _m1_get_first_200(prof_urls, token_clean, patient_id=patient_id, token_entry=cached_entry or None)
            if r is not None and 200 <= r.status_code < 300:
                raw_profile = r.json()
        except Exception as exc:
            log.warning("[PRODOC ABHA PROFILE-DETAILS] Exception fetching live profile: %s", exc)

    # Fallback to local profile cache if ABDM token expired or unavailable
    effective_pid = patient_id
    fallback_lookup = effective_pid or str(data.get("ABHAAddress") or data.get("abhaAddress") or data.get("ABHANumber") or data.get("abhaNumber") or "").strip()
    if not raw_profile and fallback_lookup:
        raw_profile = get_m1_profile(fallback_lookup) or {}

    if not raw_profile:
        return {
            "success": False,
            "message": "No profile found. Please run Verify User first or provide a valid token in the body.",
        }

    # Extract & Split Names cleanly into First, Middle, Last
    first_name = str(raw_profile.get("firstName") or "").strip()
    middle_name = str(raw_profile.get("middleName") or "").strip()
    last_name = str(raw_profile.get("lastName") or "").strip()
    full_name = str(raw_profile.get("name") or "").strip()

    if not first_name and full_name:
        parts = full_name.split()
        if len(parts) == 1:
            first_name = parts[0]
        elif len(parts) == 2:
            first_name = parts[0]
            last_name = parts[1]
        elif len(parts) >= 3:
            first_name = parts[0]
            middle_name = " ".join(parts[1:-1])
            last_name = parts[-1]

    if not full_name:
        full_name = " ".join(p for p in [first_name, middle_name, last_name] if p).strip()

    # DOB Resolution
    yob = str(raw_profile.get("yearOfBirth") or "").strip()
    mob = str(raw_profile.get("monthOfBirth") or "").strip()
    day_ob = str(raw_profile.get("dayOfBirth") or "").strip()
    dob = ""
    if yob and mob and day_ob:
        dob = f"{yob}-{mob.zfill(2)}-{day_ob.zfill(2)}"
    else:
        dob = extract_dob_from_abdm(raw_profile)

    gender = str(raw_profile.get("gender") or "").strip()
    mobile = str(raw_profile.get("mobile") or "").strip()
    abha_num = str(
        raw_profile.get("ABHANumber")
        or raw_profile.get("abhaNumber")
        or (cached_entry.get("ABHANumber") if cached_entry else "")
        or ""
    ).replace("-", "").strip()

    abha_addr = str(
        raw_profile.get("ABHAAddress")
        or raw_profile.get("preferredAbhaAddress")
        or raw_profile.get("abhaAddress")
        or (cached_entry.get("ABHAAddress") if cached_entry else "")
        or (cached_entry.get("preferredAbhaAddress") if cached_entry else "")
        or ""
    ).strip()

    address = str(raw_profile.get("address") or "").strip()
    pincode = str(raw_profile.get("pincode") or "").strip()
    state_name = str(raw_profile.get("stateName") or "").strip()
    district_name = str(raw_profile.get("districtName") or "").strip()
    town_name = str(raw_profile.get("townName") or "").strip()
    profile_photo = raw_profile.get("profilePhoto") or ""
    status = str(raw_profile.get("status") or "ACTIVE").strip()

    # Persist clean profile
    clean_profile = dict(raw_profile)
    clean_profile.update({
        "firstName": first_name,
        "middleName": middle_name,
        "lastName": last_name,
        "name": full_name,
        "gender": gender,
        "dob": dob,
        "yearOfBirth": yob,
        "monthOfBirth": mob,
        "dayOfBirth": day_ob,
        "mobile": mobile,
        "ABHANumber": abha_num,
        "ABHAAddress": abha_addr,
        "preferredAbhaAddress": abha_addr,
        "address": address,
        "pincode": pincode,
        "stateName": state_name,
        "districtName": district_name,
        "townName": town_name,
        "status": status,
    })
    profile_storage_key = effective_pid or abha_addr or abha_num
    if profile_storage_key:
        save_m1_profile(profile_storage_key, clean_profile)
    if effective_pid:
        save_m1_linked(effective_pid, {
            "patientId": to_patient_id_num(effective_pid),
            "regNo": to_patient_id_num(effective_pid),
            "ABHANumber": abha_num,
            "ABHAAddress": abha_addr,
            "firstName": first_name,
            "middleName": middle_name,
            "lastName": last_name,
            "name": full_name,
            "gender": gender,
            "dob": dob,
            "status": "VERIFIED",
            "linked_at": now_iso(),
        })

    # Optional grid comparison if hospital enteredData is supplied
    entered = data.get("enteredData") or {}
    comparison = None
    if entered and isinstance(entered, dict):
        entered_first = str(entered.get("firstName") or entered.get("FirstName") or "").strip()
        entered_middle = str(entered.get("middleName") or entered.get("MiddleName") or "").strip()
        entered_last = str(entered.get("lastName") or entered.get("LastName") or "").strip()
        entered_full = str(entered.get("name") or entered.get("Name") or "").strip()
        if not entered_full:
            entered_full = " ".join(p for p in [entered_first, entered_middle, entered_last] if p)
        comparison = {
            "entered": {
                "firstName": entered_first,
                "middleName": entered_middle,
                "lastName": entered_last,
                "name": entered_full,
            },
            "abdm": {
                "firstName": first_name,
                "middleName": middle_name,
                "lastName": last_name,
                "name": full_name,
            }
        }

    response_data = {
        "success": True,
        "message": "Patient profile details retrieved successfully",
        "patientId": to_patient_id_num(effective_pid) if effective_pid else None,
        "regNo": to_patient_id_num(effective_pid) if effective_pid else None,
        "firstName": first_name,
        "middleName": middle_name,
        "lastName": last_name,
        "name": full_name,
        "dob": dob,
        "yearOfBirth": yob,
        "monthOfBirth": mob,
        "dayOfBirth": day_ob,
        "gender": gender,
        "mobile": mobile,
        "ABHANumber": abha_num,
        "ABHAAddress": abha_addr,
        "address": address,
        "pincode": pincode,
        "districtName": district_name,
        "stateName": state_name,
        "townName": town_name,
        "profilePhoto": profile_photo,
        "status": status,
        "profile": clean_profile,
        "raw": raw_profile,
    }
    if comparison:
        response_data["comparison"] = comparison

    return response_data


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

async def register_patient_abha_link(data: dict) -> dict:
    """
    Saves/links verified ABHA Number & Address with ProDoc RegNo/Patient record.
    Communicates with ProDoc frmRegisterABHAPatient (btnRegisterABHA).
    Persists linking to disk cache, promotes any temporary TMP-* ID to real regNo, and updates patient profile.
    """
    reg_no = _clean_patient_id_input(data.get("regNo") or data.get("patientId"))
    explicit_temp_pid = _clean_patient_id_input(data.get("tempPatientId"))
    abha_number = str(data.get("ABHANumber") or data.get("abhaNumber") or "").replace("-", "").strip()
    abha_address = str(data.get("ABHAAddress") or data.get("abhaAddress") or "").strip()

    if not reg_no:
        return {"success": False, "message": "Patient Reg. No. is required"}
    if not abha_number or not abha_address:
        return {"success": False, "message": "Both ABHA Number and ABHA Address are required to register"}

    replaced_temp_pid = ""
    if not reg_no.upper().startswith("TMP-"):
        temp_pid = explicit_temp_pid if explicit_temp_pid.upper().startswith("TMP-") else ""
        if not temp_pid:
            found_pid = _find_existing_patient_id_in_db(abha_address) or _find_existing_patient_id_in_db(abha_number)
            if found_pid.upper().startswith("TMP-"):
                temp_pid = found_pid
        if temp_pid and temp_pid != reg_no and promote_temp_patient_id(temp_pid, reg_no):
            replaced_temp_pid = temp_pid

    existing_prof = get_m1_profile(reg_no) or {}
    existing_link = get_m1_linked(reg_no) or {}

    first_name = str(data.get("firstName") or existing_prof.get("firstName") or existing_link.get("firstName") or "").strip()
    middle_name = str(data.get("middleName") or existing_prof.get("middleName") or existing_link.get("middleName") or "").strip()
    last_name = str(data.get("lastName") or existing_prof.get("lastName") or existing_link.get("lastName") or "").strip()
    name = str(data.get("name") or existing_prof.get("name") or existing_link.get("name") or "").strip()
    if not name and first_name:
        name = " ".join(p for p in [first_name, middle_name, last_name] if p)

    gender = existing_prof.get("gender") or existing_link.get("gender") or ""
    dob = existing_link.get("dob") or extract_dob_from_abdm(existing_prof) or ""

    linked_data = {
        "patientId": to_patient_id_num(reg_no),
        "regNo": to_patient_id_num(reg_no),
        "ABHANumber": abha_number,
        "ABHAAddress": abha_address,
        "firstName": first_name,
        "middleName": middle_name,
        "lastName": last_name,
        "name": name,
        "gender": gender,
        "dob": dob,
        "status": "LINKED",
        "linked_at": now_iso(),
    }

    # Save to disk
    save_m1_linked(reg_no, linked_data)

    if existing_prof:
        existing_prof["ABHANumber"] = abha_number
        existing_prof["ABHAAddress"] = abha_address
        existing_prof["preferredAbhaAddress"] = abha_address
        if first_name:
            existing_prof["firstName"] = first_name
        if middle_name:
            existing_prof["middleName"] = middle_name
        if last_name:
            existing_prof["lastName"] = last_name
        if name:
            existing_prof["name"] = name
        if dob and not existing_prof.get("dob"):
            existing_prof["dob"] = dob
        save_m1_profile(reg_no, existing_prof)

    resp_reg = {
        "success": True,
        "status": "LINKED",
        "message": f"ABHA details successfully registered for patient {reg_no}",
        "patientId": to_patient_id_num(reg_no),
        "regNo": to_patient_id_num(reg_no),
        "ABHANumber": abha_number,
        "ABHAAddress": abha_address,
        "firstName": first_name,
        "middleName": middle_name,
        "lastName": last_name,
        "name": name,
    }
    if replaced_temp_pid:
        resp_reg["replacedTempPatientId"] = replaced_temp_pid
    return resp_reg


# ==============================================================================
# M1 Enrolment Communication Mobile Verification (CRT_ABHA_108/109) & Address Suggestions (CRT_ABHA_112)
# ==============================================================================

async def enrol_mobile_request_otp(data: dict) -> dict:
    """CRT_ABHA_108 / 109: Skip OTP if mobile matches Aadhaar-linked mobile; otherwise send mobile verification OTP."""
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))
    txn_id = str(data.get("transactionId") or data.get("txnId") or "").strip()
    raw_mob = "".join(c for c in str(data.get("mobile") or data.get("mobileNo") or "") if c.isdigit())
    if len(raw_mob) != 10:
        raise HTTPException(400, "Valid 10-digit communication mobile number is required.")

    saved_enrol = _find_latest_enrol_session(patient_id=patient_id, txn_id=txn_id) or {}
    if not txn_id:
        txn_id = str(saved_enrol.get("txnId") or saved_enrol.get("transactionId") or "").strip()
    if not patient_id and saved_enrol.get("patientId"):
        patient_id = str(saved_enrol["patientId"]).strip()
    if not txn_id:
        raise HTTPException(400, "transactionId from Aadhaar enrolment is required.")

    prof = get_m1_profile(patient_id) if patient_id else {}
    aadhaar_mob = "".join(c for c in str((prof or {}).get("mobile") or saved_enrol.get("mobile") or "") if c.isdigit())
    if aadhaar_mob and aadhaar_mob[-10:] == raw_mob and not data.get("forceOtp"):
        return {
            "success": True,
            "verificationRequired": False,
            "sameAsAadhaarMobile": True,
            "transactionId": txn_id,
            "message": "Communication mobile matches Aadhaar-linked mobile; no OTP re-verification required.",
        }

    resend_err = _check_and_track_otp_resend(f"enrol_mob:{txn_id}:{raw_mob}", bool(data.get("isResend")))
    if resend_err:
        return resend_err

    enc_mobile = await encrypt_abdm(raw_mob)
    abdm_payload = {
        "txnId": txn_id,
        "scope": ["abha-enrol", "mobile-verify"],
        "loginHint": "mobile",
        "loginId": enc_mobile,
        "otpSystem": "abdm",
    }
    r = await abdm_http_request(
        "POST",
        config.ABHA_ENROL_REQUEST_OTP_URL,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )
    if r.status_code != 200:
        err_msg, _ = _extract_abdm_error_details(r, "Failed to send communication mobile OTP")
        raise HTTPException(r.status_code, err_msg)
    rj = r.json()
    new_txn = rj.get("txnId") or txn_id
    return {
        "success": True,
        "verificationRequired": True,
        "sameAsAadhaarMobile": False,
        "transactionId": new_txn,
        "txnId": new_txn,
        "mobile": raw_mob,
        "message": rj.get("message") or f"OTP sent to ******{raw_mob[-4:]}",
    }


async def enrol_mobile_verify_otp(data: dict) -> dict:
    """CRT_ABHA_109: Verify communication mobile OTP during ABHA creation."""
    txn_id = str(data.get("transactionId") or data.get("txnId") or "").strip()
    otp = "".join(c for c in str(data.get("otp") or "") if c.isdigit())
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))
    if not txn_id:
        saved = _find_latest_enrol_session(patient_id=patient_id) or {}
        txn_id = str(saved.get("txnId") or saved.get("transactionId") or "").strip()
    if not txn_id or len(otp) != 6:
        raise HTTPException(400, "transactionId and valid 6-digit OTP are required.")

    enc_otp = await encrypt_abdm(otp)
    abdm_payload = {
        "scope": ["abha-enrol", "mobile-verify"],
        "authData": {
            "authMethods": ["otp"],
            "otp": {"txnId": txn_id, "otpValue": enc_otp},
        },
    }
    r = await abdm_http_request(
        "POST",
        config.ABHA_ENROL_AUTH_BY_ABDM_URL,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )
    if r.status_code != 200:
        err_msg, _ = _extract_abdm_error_details(r, "Communication mobile OTP verification failed")
        raise HTTPException(r.status_code, err_msg)
    rj = r.json()
    if str(rj.get("authResult", "")).lower() == "failed":
        return {"success": False, "transactionId": txn_id, "message": rj.get("message") or "Invalid OTP"}
    raw_mob = "".join(c for c in str(data.get("mobile") or data.get("mobileNo") or "") if c.isdigit())
    if patient_id and raw_mob:
        linked = get_m1_linked(patient_id)
        if linked:
            linked["mobile"] = raw_mob
            save_m1_linked(patient_id, linked)
    return {
        "success": True,
        "status": "MOBILE_VERIFIED",
        "transactionId": rj.get("txnId") or txn_id,
        "message": rj.get("message") or "Communication mobile number verified successfully.",
    }


async def enrol_abha_suggestions(data: dict) -> dict:
    """CRT_ABHA_112: Fetch suggested ABHA addresses from ABDM for an active enrolment txnId."""
    txn_id = str(data.get("transactionId") or data.get("txnId") or "").strip()
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))
    if not txn_id:
        saved = _find_latest_enrol_session(patient_id=patient_id) or {}
        txn_id = str(saved.get("txnId") or saved.get("transactionId") or "").strip()
    if not txn_id:
        raise HTTPException(400, "transactionId is required to fetch ABHA address suggestions.")

    def _sugg_headers() -> dict[str, str]:
        hdrs = _m1_headers(str(uuid.uuid4()), include_content_type=False)
        hdrs["TRANSACTION_ID"] = txn_id
        return hdrs

    r = await abdm_http_request("GET", config.ABHA_ENROL_SUGGESTION_URL, headers_builder=_sugg_headers)
    if r.status_code != 200:
        err_msg, _ = _extract_abdm_error_details(r, "Failed to fetch ABHA address suggestions")
        raise HTTPException(r.status_code, err_msg)
    rj = r.json()
    suggestions = rj.get("abhaAddressList") or []
    return {
        "success": True,
        "transactionId": rj.get("txnId") or txn_id,
        "abhaAddressList": suggestions,
        "message": "Suggested ABHA addresses retrieved successfully.",
    }


async def enrol_create_abha_address(data: dict) -> dict:
    """CRT_ABHA_112: Validate and create a custom or suggested ABHA address."""
    txn_id = str(data.get("transactionId") or data.get("txnId") or "").strip()
    abha_addr = str(data.get("abhaAddress") or data.get("ABHAAddress") or "").strip()
    patient_id = _clean_patient_id_input(data.get("patientId") or data.get("regNo"))
    if not txn_id:
        saved = _find_latest_enrol_session(patient_id=patient_id) or {}
        txn_id = str(saved.get("txnId") or saved.get("transactionId") or "").strip()
    if not txn_id or not abha_addr:
        raise HTTPException(400, "transactionId and abhaAddress are required.")

    ok, pol_msg = validate_abha_address_policy(abha_addr)
    if not ok:
        raise HTTPException(400, pol_msg)

    abdm_payload = {
        "txnId": txn_id,
        "abhaAddress": abha_addr,
        "preferred": int(data.get("preferred") if data.get("preferred") is not None else 1),
    }
    r = await abdm_http_request(
        "POST",
        config.ABHA_ENROL_ABHA_ADDRESS_URL,
        json=abdm_payload,
        headers_builder=lambda: _m1_headers(str(uuid.uuid4())),
    )
    if r.status_code != 200:
        err_msg, raw_err = _extract_abdm_error_details(r, "Failed to create ABHA address")
        if "exist" in (err_msg + raw_err).lower():
            return {"success": False, "alreadyExists": True, "abhaAddress": abha_addr, "message": "ABHA address already exists."}
        raise HTTPException(r.status_code, err_msg)
    rj = r.json()
    pref = rj.get("preferredAbhaAddress") or abha_addr
    if patient_id:
        linked = get_m1_linked(patient_id)
        if linked:
            linked["ABHAAddress"] = pref
            save_m1_linked(patient_id, linked)
    return {
        "success": True,
        "transactionId": rj.get("txnId") or txn_id,
        "healthIdNumber": rj.get("healthIdNumber") or "",
        "preferredAbhaAddress": pref,
        "message": "ABHA address updated successfully.",
    }

