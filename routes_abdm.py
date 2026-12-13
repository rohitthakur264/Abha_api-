"""Production ABDM routes: outbound calls, direct webhook receiver, and health check."""
import json
import re
import time
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

import abdm_constants as C
import abha_service
import config
from fhir_builder import build_abdm_fhir_bundle
from abdm_client import (
    GLOBAL_ACCESS_TOKEN,
    abdm_http_request,
    build_httpx_client,
    detect_active_ngrok_url,
    get_access_token,
    get_global_session_status,
    make_headers,
    register_bridge_url,
    send_to_abdm,
)
from store import (
    attach_consent_transaction_id,
    care_context_transactions,
    extract_error_details,
    find_m1_otp_session,
    get_care_contexts,
    get_consent_request,
    get_db_connection,
    get_health_information_transfer,
    get_health_records,
    get_m1_linked,
    get_m1_profile,
    get_token_expiry_info,
    is_link_token_valid,
    link_tokens,
    load_cache,
    load_all_m1_linked,
    log,
    m1_linked_patients,
    now_iso,
    promote_temp_patient_id,
    record_hiu_data_received_on_consent,
    rekey_health_information_transfer,
    save_care_context,
    save_consent_error,
    save_consent_request,
    save_health_information_transfer,
    save_health_record,
    save_m1_otp_session,
    save_token,
    save_transfer_error,
    sent_requests,
    to_patient_id_num,
    update_consent_flow_state,
    update_health_information_transfer_status,
    upsert_hip_consent_row,
)
from webhook_reader import (
    handle_webhook_callback,
    on_message_received,
    open_webhook,
    poll_webhook_site,
    process_callback,
    wait_for_callback,
)

router = APIRouter()


def _default_date_range() -> tuple[str, str]:
    """Return dynamic (from_iso, to_iso) consent window based on config lookback days."""
    now_utc = datetime.now(timezone.utc)
    dt_from = now_utc - timedelta(days=config.DEFAULT_CONSENT_LOOKBACK_DAYS)
    dt_to = now_utc - timedelta(minutes=1)
    return (
        dt_from.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        dt_to.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )


def _clean_real_id(val: Any) -> str:
    """Return stripped ID or empty string if null or unreplaced Postman/doc placeholder like <PASTE_...> / {{...}}."""
    s = str(val).strip() if val is not None else ""
    if not s or s.lower() in ("null", "none", "undefined"):
        return ""
    if (s.startswith("<") and s.endswith(">")) or "{{" in s or "}}" in s or "PASTE_" in s:
        return ""
    return s


def _resolve_data_push_url(
    explicit_url: str | None = None,
    request: Request | None = None,
    tx_data: dict | None = None,
) -> str:
    """Resolve HIU dataPushUrl from explicit param -> DB transfer -> live HTTPS bridge/config -> request base URL."""
    url = _clean_real_id(explicit_url)
    if url:
        return url
    if tx_data and (tx_data.get("dataPushUrl") or "").strip():
        return str(tx_data["dataPushUrl"]).strip()
    if config.DATA_PUSH_URL and config.DATA_PUSH_URL.startswith("https://") and "localhost" not in config.DATA_PUSH_URL:
        return config.DATA_PUSH_URL
    bridge_url = (config.WEBHOOK_SITE_URL or config.WEBHOOK_SITE_BASE or "").strip().rstrip("/")
    if bridge_url.startswith("https://") and "webhook.site" not in bridge_url.lower():
        return f"{bridge_url}/api/abdm/hiu/data/push"
    if config.DATA_PUSH_URL:
        return config.DATA_PUSH_URL
    if request is not None:
        return f"{str(request.base_url).rstrip('/')}/api/abdm/hiu/data/push"
    return "/api/abdm/hiu/data/push"


async def _resolve_public_data_push_url(
    explicit_url: str | None = None,
    request: Request | None = None,
) -> str:
    """Resolve dataPushUrl for API 14, auto-detecting active ngrok HTTPS tunnel when config is still localhost."""
    candidate = _resolve_data_push_url(explicit_url, request)
    if candidate.startswith("https://") and "localhost" not in candidate and "127.0.0.1" not in candidate:
        return candidate
    if not _clean_real_id(explicit_url):
        ngrok_url = await detect_active_ngrok_url()
        if ngrok_url and ngrok_url.startswith("https://"):
            config.PUBLIC_BASE_URL = ngrok_url
            config.DATA_PUSH_URL = f"{ngrok_url}/api/abdm/hiu/data/push"
            return config.DATA_PUSH_URL
    return candidate


def _is_local_push_url(push_url: str, request: Request | None = None) -> bool:
    """Check whether dataPushUrl targets this middleware's own HIU push endpoint."""
    if not push_url:
        return False
    if push_url.startswith("/"):
        return True
    if not (push_url.endswith("/api/abdm/hiu/data/push") or push_url.endswith("/api/v3/hiu/data/push")):
        return False
    local_bases = [
        config.PUBLIC_BASE_URL,
        config.WEBHOOK_SITE_URL,
        config.WEBHOOK_SITE_BASE,
        f"localhost:{config.SERVER_PORT}",
        f"127.0.0.1:{config.SERVER_PORT}",
    ]
    if request is not None:
        local_bases.append(str(request.base_url).rstrip("/"))
    return any(b and "webhook.site" not in b.lower() and b in push_url for b in local_bases)


_LAST_ACCESS_TOKEN_ERROR: str = ""


async def _safe_access_token() -> str | None:
    """Fetch active ABDM bearer token or return None if unavailable (never returns a fake token)."""
    global _LAST_ACCESS_TOKEN_ERROR
    try:
        tok = await get_access_token()
        _LAST_ACCESS_TOKEN_ERROR = ""
        return tok
    except Exception as exc:
        err_detail = str(getattr(exc, "detail", None) or exc)
        _LAST_ACCESS_TOKEN_ERROR = err_detail
        log.warning("[ABDM AUTH] Could not fetch access token: %s", err_detail)
        return GLOBAL_ACCESS_TOKEN or None


def _load_patient_records_from_db(
    patient_id: str,
    consent_artefact_id: str = "",
    patient_info: dict | None = None,
) -> list[dict]:
    """Load deduplicated HIP clinical source records filtered by granted consent careContexts, hiTypes, and dateRange."""
    records_by_ref: dict[str, dict] = {}

    # 1. Resolve consent scope (careContexts, hiTypes, dateRange, linked patientReferences)
    # Never bleed into another consent's HIP_CONSENT_PAT:{patient_id} session when consent_artefact_id is known!
    lookup_keys: list[str] = []
    if consent_artefact_id:
        lookup_keys.append(f"{C.PREFIX_HIP_CONSENT}{consent_artefact_id}")
    elif patient_id:
        lookup_keys.append(f"{C.PREFIX_HIP_CONSENT_PAT}{patient_id}")
    consent_sess = find_m1_otp_session(lookup_keys) if lookup_keys else None
    consent_sess = consent_sess if isinstance(consent_sess, dict) else {}

    consented_ccs = consent_sess.get("careContexts") or []
    allowed_refs: set[str] = {
        str(x.get("careContextReference")).strip()
        for x in consented_ccs
        if isinstance(x, dict) and x.get("careContextReference")
    }
    allowed_hi_types: set[str] = {
        str(h).strip()
        for h in (consent_sess.get("hiTypes") or [])
        if str(h).strip()
    }
    dr = consent_sess.get("dateRange") if isinstance(consent_sess.get("dateRange"), dict) else {}
    date_from = str(dr.get("from") or "")[:10]
    date_to = str(dr.get("to") or "")[:10]

    # Collect patient IDs that may hold this patient's consented careContexts (same ABHA or patientReference)
    candidate_pids: list[str] = []
    if patient_id:
        candidate_pids.append(str(patient_id).strip())
    for x in consented_ccs:
        if isinstance(x, dict) and x.get("patientReference"):
            pr = str(x["patientReference"]).strip()
            if pr and pr not in candidate_pids:
                candidate_pids.append(pr)

    abha_addr = str(
        (patient_info or {}).get("ABHAAddress")
        or (patient_info or {}).get("abhaAddress")
        or consent_sess.get("abhaAddress")
        or ""
    ).strip().lower()

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()

            # Supplement consent careContexts / hiTypes / dateRange / ABHAAddress from durable MySQL consent row
            if (not allowed_refs or not allowed_hi_types or not date_from or not date_to or not abha_addr) and (consent_artefact_id or patient_id):
                if consent_artefact_id:
                    cur.execute(
                        "SELECT CareContextsJson, HiTypes, DateFrom, DateTo, PatientAbhaAddress FROM abha_consent_requests WHERE ConsentArtefactIds LIKE %s OR ConsentRequestId = %s ORDER BY UpdatedDate DESC LIMIT 1",
                        (f"%{consent_artefact_id}%", consent_artefact_id),
                    )
                else:
                    cur.execute(
                        "SELECT CareContextsJson, HiTypes, DateFrom, DateTo, PatientAbhaAddress FROM abha_consent_requests WHERE PatientId = %s AND Status = 'GRANTED' ORDER BY UpdatedDate DESC LIMIT 1",
                        (patient_id,),
                    )
                crow = cur.fetchone()
                if crow:
                    if not allowed_refs and crow.get("CareContextsJson"):
                        try:
                            db_ccs = json.loads(crow["CareContextsJson"])
                            if isinstance(db_ccs, list):
                                consented_ccs = db_ccs
                                allowed_refs = {
                                    str(x.get("careContextReference")).strip()
                                    for x in db_ccs
                                    if isinstance(x, dict) and x.get("careContextReference")
                                }
                                for x in db_ccs:
                                    if isinstance(x, dict) and x.get("patientReference"):
                                        pr = str(x["patientReference"]).strip()
                                        if pr and pr not in candidate_pids:
                                            candidate_pids.append(pr)
                        except Exception:
                            pass
                    if not allowed_hi_types and crow.get("HiTypes"):
                        try:
                            allowed_hi_types = {str(h).strip() for h in json.loads(crow["HiTypes"]) if str(h).strip()}
                        except Exception:
                            pass
                    date_from = date_from or str(crow.get("DateFrom") or "")[:10]
                    date_to = date_to or str(crow.get("DateTo") or "")[:10]
                    if not abha_addr and crow.get("PatientAbhaAddress"):
                        abha_addr = str(crow["PatientAbhaAddress"]).strip().lower()

            # If consent specified careContexts, also include any PatientIds mapped to the same ABHAAddress
            if allowed_refs and abha_addr:
                cur.execute(
                    "SELECT PatientId FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s",
                    (abha_addr,),
                )
                for mrow in cur.fetchall():
                    mpid = str(mrow.get("PatientId") or "").strip()
                    if mpid and mpid not in candidate_pids:
                        candidate_pids.append(mpid)

            placeholders = ", ".join(["%s"] * len(candidate_pids)) if candidate_pids else "%s"
            pid_params = tuple(candidate_pids) if candidate_pids else (patient_id,)

            # Known registered care context references for clean REC- prefix stripping
            cur.execute(
                f"SELECT PatientId, ReferenceNumber, DisplayTitle, HiType, LinkedDate FROM abha_care_contexts WHERE PatientId IN ({placeholders}) ORDER BY Id DESC",
                pid_params,
            )
            cc_rows = cur.fetchall()
            known_cc_refs = {str(c.get("ReferenceNumber") or "").strip() for c in cc_rows if c.get("ReferenceNumber")}

            # Load HIP source records only (exclude transferred/HIU-received copies where ConsentArtefactId != '')
            cur.execute(f"""
                SELECT RecordId, PatientId, TransactionId, ConsentArtefactId, HiType, RecordDate, DisplayTitle, DataJson
                FROM abha_health_records
                WHERE PatientId IN ({placeholders})
                  AND (ConsentArtefactId IS NULL OR ConsentArtefactId = '')
                ORDER BY RecordDate DESC, CreatedDate DESC
            """, pid_params)
            for r in cur.fetchall():
                raw_json = r.get("DataJson") or "{}"
                parsed: Any = raw_json
                try:
                    parsed = json.loads(raw_json)
                except Exception:
                    pass
                if isinstance(parsed, str) and "BASE64_ENCRYPTED_OR_PLAIN_FHIR" in parsed:
                    continue
                if isinstance(parsed, dict) and str(parsed.get("content") or "") == "BASE64_ENCRYPTED_OR_PLAIN_FHIR":
                    continue

                rec_id = str(r.get("RecordId") or "").strip()
                care_ref = str(parsed.get("careContextReference") or "").strip() if isinstance(parsed, dict) else ""
                if not care_ref:
                    if rec_id.startswith("REC-") and rec_id[4:] in known_cc_refs:
                        care_ref = rec_id[4:]
                    elif rec_id.startswith("REC-") and len(rec_id) > 9:
                        care_ref = rec_id[4:]
                    else:
                        care_ref = rec_id

                # Without explicit consent careContexts, keep records belonging strictly to requested patient_id
                row_pid = str(r.get("PatientId") or "").strip()
                if not allowed_refs and row_pid != str(patient_id).strip():
                    continue
                if allowed_refs and care_ref not in allowed_refs:
                    continue

                rec_hi = str(r.get("HiType") or config.DEFAULT_HI_TYPE).strip()
                if allowed_hi_types and rec_hi not in allowed_hi_types:
                    continue

                rec_date = str(r.get("RecordDate") or now_iso()[:10])[:10]
                if date_from and rec_date < date_from:
                    continue
                if date_to and rec_date > date_to:
                    continue

                if care_ref in records_by_ref:
                    continue

                content = parsed.get("content") if isinstance(parsed, dict) and "content" in parsed else parsed
                c_str = json.dumps(content) if isinstance(content, (dict, list)) else str(content)
                records_by_ref[care_ref] = {
                    "title": r.get("DisplayTitle") or f"Health Record ({rec_hi})",
                    "hiType": rec_hi,
                    "date": rec_date,
                    "careContextReference": care_ref,
                    "content": c_str,
                }

            # Fill in any consented care contexts registered in abha_care_contexts that had no row in abha_health_records
            for c in cc_rows:
                ref_num = str(c.get("ReferenceNumber") or "").strip()
                if not ref_num or ref_num == "LINK-TOKEN" or ref_num in records_by_ref:
                    continue
                c_pid = str(c.get("PatientId") or "").strip() if "PatientId" in c else str(patient_id).strip()
                if not allowed_refs and c_pid != str(patient_id).strip():
                    continue
                if allowed_refs and ref_num not in allowed_refs:
                    continue
                c_hi = str(c.get("HiType") or config.DEFAULT_HI_TYPE).strip()
                if allowed_hi_types and c_hi not in allowed_hi_types:
                    continue
                c_date = str(c.get("LinkedDate") or now_iso())[:10]
                if date_from and c_date < date_from:
                    continue
                if date_to and c_date > date_to:
                    continue
                records_by_ref[ref_num] = {
                    "title": c.get("DisplayTitle") or ref_num,
                    "hiType": c_hi,
                    "date": c_date,
                    "careContextReference": ref_num,
                    "content": json.dumps({
                        "patientId": patient_id,
                        "careContextReference": ref_num,
                        "title": c.get("DisplayTitle") or ref_num,
                        "hiType": c_hi,
                        "status": "FINAL",
                    }),
                }
    except Exception as exc:
        log.warning("Could not load patient records from DB for %s: %s", patient_id, exc)
    return list(records_by_ref.values())


class LinkTokenRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    abhaAddress: str | None = None
    name: str | None = None
    yearOfBirth: int | str | None = None
    gender: str | None = None
    abhaNumber: str | int | None = None
    hipId: str | None = None


class CareContextItem(BaseModel):
    referenceNumber: str
    display: str
    hiType: str | None = None
    clinicalData: Any | None = None


class RegisterCareContextRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    patientId: int | str | None = None
    tempPatientId: str | None = None
    abhaAddress: str | None = None
    patientReferenceNumber: str | None = None
    name: str | None = None
    gender: str | None = None
    yearOfBirth: int | str | None = None
    careContexts: list[CareContextItem] | None = None
    hiType: str | None = None
    clinicalData: Any | None = None
    patient: list[dict] | None = None
    count: int | None = None
    # Senior Requirement 2: ProDoc can pass existing linkToken & its expiry from ProDoc DB
    linkToken: str | None = None
    linkTokenExpiresAt: float | None = None


# ==============================================================================
# Milestone 1 (M1) Request Models - ProDoc APIs 1 to 7
# ==============================================================================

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


class PatientAbhaCardRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    patientId: str | None = None
    regNo: str | None = None
    format: str | None = "PDF"


class PatientAbhaQrRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    patientId: str | None = None
    regNo: str | None = None


class GenerateScanShareQrRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    hipId: str | None = None
    counterId: str | None = None
    facilityName: str | None = None


class ProcessScanShareTokenRequest(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)
    hipId: str | None = None
    tokenNumber: str | int | None = None
    patientId: str | None = None
    counterId: str | None = None


class RegisterBridgeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str | None = None


@router.post("/register-bridge", tags=["ABDM"])
async def register_bridge(req: RegisterBridgeRequest = None):
    """Register callback URL with ABDM (accepts optional custom ngrok or domain URL)."""
    custom_url = req.url if req and req.url else None
    return await register_bridge_url(custom_url)


def _normalize_gender(val: Any) -> str:
    """Normalize gender text ('Male', 'Female', 'M', 'F', 'O') to ABDM single-letter code."""
    s = str(val or "").strip().upper()
    if s in ("M", "MALE"):
        return "M"
    if s in ("F", "FEMALE"):
        return "F"
    if s in ("O", "OTHER", "OTHERS", "T", "TRANSGENDER"):
        return "O"
    return s


def _extract_yob(val: Any) -> int | None:
    """Extract a 4-digit birth year from YYYY, YYYY-MM-DD, DD-MM-YYYY, or DD/MM/YYYY."""
    s = str(val or "").strip()
    if not s:
        return None
    if s.isdigit() and len(s) == 4:
        return int(s)
    m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    return int(m.group(1)) if m else None


def _resolve_patient_demographics_from_db(
    patient_id: str | int | None = None,
    abha_address: str | None = None,
    abha_number: str | int | None = None,
) -> dict:
    """Resolve abhaAddress, name, gender, yearOfBirth, and abhaNumber from MySQL mapping/profile tables."""
    pid = str(patient_id).strip() if patient_id is not None else ""
    addr = str(abha_address or "").strip()
    num = str(abha_number or "").strip()

    linked = (
        (get_m1_linked(pid) if pid else {})
        or (get_m1_linked(addr) if addr else {})
        or (get_m1_linked(num) if num else {})
        or {}
    )
    resolved_pid = pid or str(linked.get("patientId") or "")
    linked_addr = str(linked.get("ABHAAddress") or linked.get("abhaAddress") or "").strip()
    linked_num = str(linked.get("ABHANumber") or linked.get("abhaNumber") or "").strip()
    prof = (
        (get_m1_profile(resolved_pid) if resolved_pid else {})
        or (get_m1_profile(addr) if addr else {})
        or (get_m1_profile(num) if num else {})
        or (get_m1_profile(linked_addr) if linked_addr else {})
        or (get_m1_profile(linked_num) if linked_num else {})
        or {}
    )

    out_addr = addr or linked_addr or prof.get("preferredAbhaAddress") or prof.get("abhaAddress") or ""
    out_num = linked_num or prof.get("ABHANumber") or prof.get("abhaNumber") or ""
    out_name = (
        linked.get("name")
        or linked.get("patientName")
        or prof.get("name")
        or " ".join(x for x in [prof.get("firstName"), prof.get("middleName"), prof.get("lastName")] if x).strip()
        or ""
    )
    out_gender = _normalize_gender(linked.get("gender") or prof.get("gender") or "")

    yob = _extract_yob(prof.get("yearOfBirth"))
    if not yob:
        yob = (
            _extract_yob(linked.get("dob"))
            or _extract_yob(prof.get("dob"))
            or _extract_yob(prof.get("dateOfBirth"))
        )

    return {
        "patientId": resolved_pid,
        "regNo": linked.get("regNo") or resolved_pid,
        "abhaAddress": out_addr,
        "abhaNumber": out_num,
        "name": out_name,
        "gender": out_gender,
        "yearOfBirth": yob,
        "linkToken": linked.get("linkToken") or "",
    }


@router.post("/link-token", tags=["ABDM M2"])
async def generate_link_token(req: LinkTokenRequest, wait_for_webhook: bool = True):
    """
    Request a linking token for a patient.
    Supports passing only patientId (or abhaAddress) and auto-resolves demographics from MySQL.
    ABDM replies HTTP 202 now; the linkToken arrives asynchronously via callback.
    """
    target_hip = (req.hipId or config.HIP_ID).strip()
    if not target_hip:
        raise HTTPException(400, "ABDM_HIP_ID is not set")

    db_info = _resolve_patient_demographics_from_db(req.patientId, req.abhaAddress, req.abhaNumber)
    abha_address = (req.abhaAddress or db_info["abhaAddress"] or "").strip()
    name = (req.name or db_info["name"] or "").strip()
    gender = (req.gender or db_info["gender"] or "").strip()
    yob = req.yearOfBirth if req.yearOfBirth is not None else db_info["yearOfBirth"]

    missing = [k for k, v in [("abhaAddress", abha_address), ("name", name), ("gender", gender), ("yearOfBirth", yob)] if not v]
    if missing:
        raise HTTPException(
            400,
            f"Missing required field(s) for link-token generation: {', '.join(missing)}. "
            "Pass them in body or complete patient ABHA verification/linking (API 1-4) first so MySQL has them.",
        )

    payload: dict[str, Any] = {
        "abhaAddress": abha_address,
        "name": name,
        "yearOfBirth": int(yob),
        "gender": gender,
    }
    if req.abhaNumber or db_info["abhaNumber"]:
        payload["abhaNumber"] = req.abhaNumber or db_info["abhaNumber"]

    res = await send_to_abdm(
        "POST",
        config.GENERATE_TOKEN_URL,
        payload,
        f"generate-token {abha_address}",
        with_hip=True,
        hip_id=target_hip,
    )
    if res["http_status"] == 202:
        cb = await wait_for_callback(res["request_id"], timeout_sec=config.CALLBACK_WAIT_SECONDS) if wait_for_webhook else None
        res["callback_read"] = cb
        res["saved_link_token"] = link_tokens.get(abha_address.lower())
        cb_err = cb.get("payload", {}).get("error") if cb and isinstance(cb.get("payload"), dict) else None
        if cb_err:
            e_code, e_msg = extract_error_details(cb_err, "ABDM_CALLBACK_ERROR")
            res["status"] = "FAILED"
            res["message"] = f"Link token generation failed: {e_msg}"
            save_care_context(
                str(db_info["patientId"] or req.patientId or abha_address),
                "LINK-TOKEN",
                f"Link Token Request ({abha_address})",
                f"TXN-LT-{uuid.uuid4().hex[:8].upper()}",
                "FAILED",
                abdm_request_id=res.get("request_id") or "",
                abha_address=abha_address.lower(),
                error_source="ABDM_ERROR",
                error_code=e_code,
                error_message=e_msg,
            )
        elif cb and not cb_err:
            res["status"] = "SUCCESS"
            res["message"] = f"Link token received successfully for {abha_address}"
            save_care_context(
                str(db_info["patientId"] or req.patientId or abha_address),
                "LINK-TOKEN",
                f"Link Token Request ({abha_address})",
                f"TXN-LT-{uuid.uuid4().hex[:8].upper()}",
                "SUCCESS",
                abdm_request_id=res.get("request_id") or "",
                abha_address=abha_address.lower(),
            )
        else:
            res["status"] = "PENDING"
            res["message"] = f"Link token request submitted to ABDM (callback pending for {abha_address})"
            save_care_context(
                str(db_info["patientId"] or req.patientId or abha_address),
                "LINK-TOKEN",
                f"Link Token Request ({abha_address})",
                f"TXN-LT-{uuid.uuid4().hex[:8].upper()}",
                "PENDING",
                abdm_request_id=res.get("request_id") or "",
                abha_address=abha_address.lower(),
            )
    elif res.get("http_status", 0) >= 400:
        imm = res.get("immediate_response") or f"HTTP {res.get('http_status')}"
        e_code, e_msg = extract_error_details(imm, f"HTTP_{res.get('http_status')}")
        save_care_context(
            str(db_info["patientId"] or req.patientId or abha_address),
            "LINK-TOKEN",
            f"Link Token Request ({abha_address})",
            f"TXN-LT-{uuid.uuid4().hex[:8].upper()}",
            "FAILED",
            abdm_request_id=res.get("request_id") or "",
            abha_address=abha_address.lower(),
            error_source="ABDM_ERROR",
            error_code=e_code,
            error_message=e_msg,
        )
    res["resolvedDemographics"] = {
        "patientId": db_info["patientId"] or req.patientId,
        "abhaAddress": abha_address,
        "name": name,
        "gender": gender,
        "yearOfBirth": int(yob),
    }
    return res


# ==============================================================================
# Senior Requirement 1: Global Session Token Inspection Endpoint
# ==============================================================================

@router.get("/api/abdm/session/token", tags=["Senior Req 1: Global Session"])
async def inspect_global_session(force_refresh: bool = False):
    """
    Senior Requirement 1:
    Inspect or refresh the global session accessToken used across all calls.
    If expired, a fresh accessToken is automatically generated from ABDM.
    """
    await get_access_token(force_refresh=force_refresh)
    status_info = get_global_session_status()
    return {
        "success": True,
        "status": "ACTIVE" if status_info["is_valid"] else "EXPIRED",
        "session": status_info,
        "message": "Global session accessToken is active and auto-refreshes on expiry",
    }


# ==============================================================================
# Senior Requirement 3: Dedicated Webhook Listener & Receiver Functions
# ==============================================================================

@router.post("/api/abdm/webhook/open", tags=["Senior Req 3: Webhook Channel"])
async def open_webhook_channel():
    """
    Senior Requirement 3:
    Opens the webhook channel, attaches the callback function,
    and registers the callback URL with ABDM.
    """
    return await open_webhook()


@router.api_route("/api/abdm/webhook/callback", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/api/v3/hip/token/on-generate-token", methods=["POST"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/api/v3/hip/link/on-carecontext", methods=["POST"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/api/v3/hiu/consent/request/notify", methods=["POST"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/webhook", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
async def receive_webhook_message(request: Request, subpath: str = ""):
    """
    Senior Requirement 3 Direct Push Callback:
    Invoked directly when ABDM pushes a message to our webhook endpoint.
    Zero polling. The callback immediately executes: 'I have received this message'.
    """
    raw_text = (await request.body()).decode("utf-8", errors="replace")
    entry = handle_webhook_callback(
        source="incoming-abdm-callback",
        method=request.method,
        path=str(request.url.path),
        headers=dict(request.headers),
        raw_content=raw_text,
        uid=f"cb-{uuid.uuid4()}",
    )
    request.state.webhook_logged = True
    # Fire the exact callback acknowledgment: 'I have received this message'
    return on_message_received(entry or {})


# ==============================================================================
# ProDoc API 8: Care Context Registration (Senior Requirement 2: Expiry & DB)
# ==============================================================================

def _find_cached_link_token(norm_abha: str, patient_id: Any = None) -> str | None:
    """Find a valid cached linkToken across memory, MySQL abha_tokens, and abha_patient_mapping (case-insensitive)."""
    pid_str = str(patient_id).strip() if patient_id is not None else ""
    if not norm_abha and not pid_str:
        return None
    if norm_abha:
        for src in (load_cache(),):
            if not isinstance(src, dict):
                continue
            direct = src.get(norm_abha)
            if direct and is_link_token_valid(direct):
                return direct.get("linkToken") if isinstance(direct, dict) else str(direct)
            for k, v in src.items():
                if isinstance(k, str) and k.strip().lower() == norm_abha and is_link_token_valid(v):
                    return v.get("linkToken") if isinstance(v, dict) else str(v)
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if norm_abha:
                cur.execute(
                    "SELECT LinkToken FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s AND LinkToken IS NOT NULL AND LinkToken != '' ORDER BY UpdatedDate DESC LIMIT 5",
                    (norm_abha,),
                )
                for row in cur.fetchall():
                    cand = row.get("LinkToken")
                    if cand and is_link_token_valid(cand):
                        save_token(norm_abha, {"abhaAddress": norm_abha, "linkToken": cand})
                        return cand
            if pid_str:
                cur.execute(
                    "SELECT LinkToken, ABHAAddress FROM abha_patient_mapping WHERE (PatientId = %s OR RegNo = %s) AND LinkToken IS NOT NULL AND LinkToken != '' ORDER BY UpdatedDate DESC LIMIT 5",
                    (pid_str, pid_str),
                )
                for row in cur.fetchall():
                    cand = row.get("LinkToken")
                    if cand and is_link_token_valid(cand):
                        save_key = norm_abha or str(row.get("ABHAAddress") or pid_str).strip().lower()
                        save_token(save_key, {"abhaAddress": save_key, "linkToken": cand})
                        return cand
    except Exception:
        pass
    return None


def _invalidate_bad_link_token(bad_token: str | None, patient_id: Any, norm_abha: str) -> None:
    """Remove an invalid/rejected linkToken from memory caches and MySQL so a fresh one can be generated."""
    if norm_abha:
        cur_cached = link_tokens.get(norm_abha)
        tok_val = cur_cached.get("linkToken") if isinstance(cur_cached, dict) else cur_cached
        if not bad_token or tok_val == bad_token:
            link_tokens.pop(norm_abha, None)
    pid_str = str(patient_id).strip() if patient_id is not None else ""
    if pid_str and pid_str in m1_linked_patients:
        rec = m1_linked_patients[pid_str]
        if isinstance(rec, dict) and (not bad_token or rec.get("linkToken") == bad_token):
            rec.pop("linkToken", None)
            rec.pop("linkTokenExpiry", None)
    try:
        with get_db_connection() as conn:
            if bad_token:
                conn.execute(
                    "DELETE FROM abha_tokens WHERE TokenType = 'LINK_TOKEN' AND TokenValue = %s",
                    (bad_token,),
                )
                conn.execute(
                    "UPDATE abha_patient_mapping SET LinkToken = '', LinkTokenExpiry = '' WHERE LinkToken = %s",
                    (bad_token,),
                )
            elif norm_abha:
                conn.execute(
                    "DELETE FROM abha_tokens WHERE TokenType = 'LINK_TOKEN' AND LOWER(TokenKey) = %s",
                    (norm_abha,),
                )
                conn.execute(
                    "UPDATE abha_patient_mapping SET LinkToken = '', LinkTokenExpiry = '' WHERE LOWER(ABHAAddress) = %s",
                    (norm_abha,),
                )
            conn.commit()
    except Exception as exc:
        log.warning("Could not invalidate stale linkToken: %s", exc)


async def _auto_generate_link_token(req: "RegisterCareContextRequest", norm_abha: str) -> tuple[str | None, dict | None]:
    """Automatically call ABDM generate-token API and wait for the async X-Link-Token callback."""
    db_demo = _resolve_patient_demographics_from_db(req.patientId, req.abhaAddress)
    patient_name = req.name or db_demo["name"]
    patient_gender = _normalize_gender(req.gender or db_demo["gender"])
    patient_yob = _extract_yob(req.yearOfBirth) or db_demo["yearOfBirth"]
    if not patient_name or not patient_gender or not patient_yob:
        return None, {
            "errorSource": "TECHNICAL_ERROR",
            "errorCode": "MISSING_DEMOGRAPHICS",
            "errorMessage": (
                f"No link token (X-Link-Token) found or link token expired/invalid for '{req.abhaAddress}'. "
                "To auto-generate a new X-Link-Token, please provide name, gender, and yearOfBirth, or enrol/verify the patient first."
            ),
            "requestId": "",
        }
    gen_payload: dict[str, Any] = {
        "abhaAddress": req.abhaAddress,
        "name": patient_name,
        "gender": patient_gender,
        "yearOfBirth": int(patient_yob),
    }
    if db_demo.get("abhaNumber"):
        gen_payload["abhaNumber"] = db_demo["abhaNumber"]
    gen_res = await send_to_abdm(
        "POST",
        config.GENERATE_TOKEN_URL,
        gen_payload,
        f"generate-token {req.abhaAddress}",
        with_hip=True,
    )
    gen_rid = str(gen_res.get("request_id") or "")
    link_token = None
    if gen_res["http_status"] == 202:
        wait_sec = max(float(config.CALLBACK_WAIT_SECONDS or 2.0), config.LINK_TOKEN_CALLBACK_WAIT_SECONDS)
        cb = await wait_for_callback(
            gen_rid,
            timeout_sec=wait_sec,
            expected_abha=norm_abha,
            require_link_token=True,
        )
        if cb:
            cb_payload = cb.get("payload", {})
            if cb_payload.get("error"):
                e_code, e_msg = extract_error_details(cb_payload["error"], "ABDM_CALLBACK_ERROR")
                return None, {
                    "errorSource": "ABDM_ERROR",
                    "errorCode": e_code or "ABDM_CALLBACK_ERROR",
                    "errorMessage": f"ABDM error: {e_msg}",
                    "requestId": gen_rid,
                }
            link_token = cb_payload.get("linkToken") or (cb_payload.get("data") or {}).get("linkToken")
        if not link_token:
            link_token = _find_cached_link_token(norm_abha, req.patientId)
        if not link_token:
            return None, {
                "errorSource": "ABDM_ERROR",
                "errorCode": "LINK_TOKEN_TIMEOUT",
                "errorMessage": (
                    f"No X-Link-Token callback received from ABDM within {wait_sec:.0f}s for {req.abhaAddress} "
                    f"(requestId={gen_rid}). Verify ABDM Gateway bridge URL points to your ngrok ({config.WEBHOOK_SITE_BASE}) "
                    "and wasn't overwritten by another developer."
                ),
                "requestId": gen_rid,
            }
        return link_token, None

    if config.ENABLE_WEBHOOK_POLLING:
        await poll_webhook_site()
    link_token = _find_cached_link_token(norm_abha)
    if link_token:
        return link_token, None

    imm = gen_res.get("immediate_response") or f"HTTP {gen_res['http_status']}"
    e_code, e_msg = extract_error_details(imm, f"HTTP_{gen_res['http_status']}")
    err_src = "ABDM_ERROR" if gen_res.get("http_status", 0) >= 400 or "ABDM-" in str(imm) else "TECHNICAL_ERROR"
    if "ABDM-1092" in str(imm):
        return None, {
            "errorSource": "ABDM_ERROR",
            "errorCode": e_code or "ABDM-1092",
            "errorMessage": (
                f"ABDM generate-token rejected: {imm}. "
                f"An active linkToken already exists on ABDM for ({config.HIP_ID}, {req.abhaAddress}) — "
                "pass 'linkToken' in the request body from the database/client where it was originally generated, or sync the abha_tokens table."
            ),
            "requestId": gen_rid,
        }
    return None, {
        "errorSource": err_src,
        "errorCode": e_code or f"HTTP_{gen_res['http_status']}",
        "errorMessage": f"ABDM generate-token rejected: {e_msg or imm}",
        "requestId": gen_rid,
    }


def _record_care_context_failure(
    req: "RegisterCareContextRequest",
    txn_id: str,
    norm_abha: str,
    error_source: str,
    error_code: str,
    error_message: str,
    request_id: str = "",
) -> None:
    contexts = req.careContexts or []
    if not contexts:
        save_care_context(
            str(req.patientId),
            "LINK-TOKEN",
            f"Link Token Generation ({req.abhaAddress})",
            txn_id,
            "FAILED",
            hi_type=req.hiType or config.DEFAULT_HI_TYPE,
            abdm_request_id=request_id,
            abha_address=norm_abha,
            error_source=error_source,
            error_code=error_code,
            error_message=error_message,
        )
        return
    for cc in contexts:
        cc_hitype = cc.hiType or req.hiType or config.DEFAULT_HI_TYPE
        save_care_context(
            str(req.patientId),
            cc.referenceNumber,
            cc.display,
            txn_id,
            "FAILED",
            hi_type=cc_hitype,
            abdm_request_id=request_id,
            abha_address=norm_abha,
            error_source=error_source,
            error_code=error_code,
            error_message=error_message,
        )


@router.post("/api/abdm/hip/care-context/register", tags=["ProDoc API 8"])
@router.post("/link/carecontext", tags=["ProDoc API 8"])
@router.post("/care-context/register", tags=["ProDoc API 8"])
async def register_care_context(req: RegisterCareContextRequest):
    """
    ProDoc API 8: Register HIP Care Contexts.
    ProDoc sends ONLY this one request to Python:
      1. Senior Req 1: Python uses active GLOBAL_ACCESS_TOKEN (auto-refreshes if expired).
      2. Senior Req 2: ProDoc can pass linkToken from its DB. If expired or missing,
         Python automatically generates a fresh linkToken with 180-day expiry from ABDM,
         links the care context, and returns linkToken + expiry to ProDoc to save in DB.
      3. Senior Req 3: Webhook receives callback and confirms success.
      Supports BOTH Request Formats:
        - Nested format: {"abhaAddress": "...", "patient": [{"referenceNumber": "PRODOC-145", "display": "...", "careContexts": [...], "hiType": "..."}]}
        - Flat format: {"patientId": "13", "careContexts": [...]}
    """
    # 0. Format normalization: Support nested patient array format
    if req.patient and len(req.patient) > 0:
        p_obj = req.patient[0]
        if not req.patientReferenceNumber and p_obj.get("referenceNumber"):
            req.patientReferenceNumber = p_obj.get("referenceNumber")
        if not req.name and (p_obj.get("display") or p_obj.get("name")):
            req.name = p_obj.get("display") or p_obj.get("name")
        if not req.gender and p_obj.get("gender"):
            req.gender = p_obj.get("gender")
        if not req.yearOfBirth and (p_obj.get("yearOfBirth") or p_obj.get("yob")):
            req.yearOfBirth = p_obj.get("yearOfBirth") or p_obj.get("yob")
        if not req.hiType and p_obj.get("hiType"):
            req.hiType = p_obj.get("hiType")
        if not req.patientId:
            if p_obj.get("patientId"):
                req.patientId = str(p_obj.get("patientId"))
            elif req.patientReferenceNumber:
                ref_str = str(req.patientReferenceNumber)
                if ref_str.upper().startswith("PRODOC-"):
                    req.patientId = ref_str[7:]
                else:
                    req.patientId = ref_str
        if not req.careContexts and p_obj.get("careContexts"):
            parsed_ccs = []
            for cc in p_obj.get("careContexts", []):
                if isinstance(cc, dict):
                    parsed_ccs.append(CareContextItem(
                        referenceNumber=str(cc.get("referenceNumber", "")),
                        display=str(cc.get("display", "")),
                        hiType=cc.get("hiType") or req.hiType,
                        clinicalData=cc.get("clinicalData")
                    ))
                elif isinstance(cc, CareContextItem):
                    parsed_ccs.append(cc)
            req.careContexts = parsed_ccs

    # Ensure careContexts is present
    if not req.careContexts:
        raise HTTPException(400, "careContexts list cannot be empty. Please provide at least one care context to link.")

    # Auto-resolve patient info from DB if patientId or abhaAddress is given
    if req.patientId and str(req.patientId).strip().lower() in {"null", "none", "undefined", ""}:
        req.patientId = None
    if req.patientId and not str(req.patientId).strip().upper().startswith("TMP-"):
        real_pid = str(req.patientId).strip()
        temp_to_promote = None
        if req.tempPatientId and str(req.tempPatientId).strip().upper().startswith("TMP-"):
            temp_to_promote = str(req.tempPatientId).strip()
        elif req.abhaAddress:
            linked_by_addr = get_m1_linked(req.abhaAddress) or {}
            cand_pid = str(linked_by_addr.get("patientId") or "").strip()
            if cand_pid.upper().startswith("TMP-") and cand_pid != real_pid:
                temp_to_promote = cand_pid
        if temp_to_promote and temp_to_promote != real_pid:
            promote_temp_patient_id(temp_to_promote, real_pid)

    lookup_id = req.patientId or req.abhaAddress or (req.patientReferenceNumber.replace("PRODOC-", "") if req.patientReferenceNumber else None)
    p_info = get_m1_linked(str(lookup_id)) if lookup_id else {}
    if not p_info and req.abhaAddress:
        p_info = get_m1_linked(req.abhaAddress) or {}
    db_demo = _resolve_patient_demographics_from_db(req.patientId or p_info.get("patientId"), req.abhaAddress)

    if not req.patientId:
        req.patientId = p_info.get("patientId") or p_info.get("regNo") or db_demo["patientId"] or (req.patientReferenceNumber.replace("PRODOC-", "") if req.patientReferenceNumber else None)
    if not req.patientId:
        raise HTTPException(400, "patientId or a linked abhaAddress is required")

    if not req.abhaAddress:
        req.abhaAddress = p_info.get("abhaAddress") or p_info.get("ABHAAddress") or db_demo["abhaAddress"]
        if not req.abhaAddress:
            raise HTTPException(
                400,
                f"No link token (X-Link-Token) or linked ABHA address found for patient '{req.patientId}'. "
                "Please link or verify the patient's ABHA first (M1) or pass abhaAddress / linkToken."
            )

    if not req.name:
        req.name = db_demo["name"] or p_info.get("name") or p_info.get("patientName")
    if not req.gender:
        req.gender = db_demo["gender"] or p_info.get("gender")
    if not req.yearOfBirth:
        req.yearOfBirth = db_demo["yearOfBirth"]
    if not req.patientReferenceNumber:
        req.patientId = str(req.patientId)
        req.patientReferenceNumber = p_info.get("regNo") or f"PRODOC-{req.patientId}"
    if not req.linkToken and (p_info.get("linkToken") or db_demo["linkToken"]):
        req.linkToken = p_info.get("linkToken") or db_demo["linkToken"]

    if not req.patientReferenceNumber:
        req.patientReferenceNumber = f"PRODOC-{req.patientId}"

    norm_abha = req.abhaAddress.strip().lower()
    token_source = "NONE"

    # 1. Resolve Link Token (Check ProDoc provided token -> Check DB cache -> Auto-generate)
    link_token = req.linkToken
    if link_token:
        if is_link_token_valid(link_token):
            token_source = "PRODOC_PROVIDED"
        else:
            log.warning("ProDoc provided linkToken for %s is EXPIRED or not a valid M2 X-LINK-TOKEN! Resolving/regenerating...", req.abhaAddress)
            link_token = None

    if not link_token:
        # Check local DB / cache (case-insensitive) and verify expiry
        link_token = _find_cached_link_token(norm_abha, req.patientId)
        if link_token:
            token_source = "PRODOC_DB_OR_CACHE"
        else:
            # Poll webhook.site in case token was delivered earlier (only if polling enabled)
            if config.ENABLE_WEBHOOK_POLLING:
                await poll_webhook_site()
            link_token = _find_cached_link_token(norm_abha, req.patientId)
            if link_token:
                token_source = "PRODOC_DB_OR_CACHE"
            else:
                link_token, gen_err = await _auto_generate_link_token(req, norm_abha)
                if not link_token:
                    fail_txn = f"TXN-CC-{uuid.uuid4().hex[:8].upper()}"
                    _record_care_context_failure(
                        req,
                        fail_txn,
                        norm_abha,
                        gen_err["errorSource"],
                        gen_err["errorCode"],
                        gen_err["errorMessage"],
                        request_id=gen_err.get("requestId", ""),
                    )
                    raise HTTPException(400, gen_err["errorMessage"])
                token_source = "FRESHLY_GENERATED"

    # 2. Call ABDM link/carecontext
    contexts_data = [
        {"referenceNumber": cc.referenceNumber, "display": cc.display}
        for cc in req.careContexts
    ]
    primary_hitype = (
        req.hiType
        or (req.careContexts[0].hiType if req.careContexts and req.careContexts[0].hiType else None)
        or config.DEFAULT_HI_TYPE
    )
    link_payload = {
        "abhaAddress": req.abhaAddress,
        "patient": [
            {
                "referenceNumber": req.patientReferenceNumber,
                "display": req.name or req.patientReferenceNumber,
                "careContexts": contexts_data,
                "hiType": primary_hitype,
                "count": len(contexts_data),
            }
        ],
    }

    link_res = await send_to_abdm(
        "POST",
        config.CARE_CONTEXT_URL,
        link_payload,
        f"link/carecontext {req.abhaAddress}",
        with_hip=True,
        link_token=link_token,
    )

    auto_regen_err: dict | None = None
    first_imm = str(link_res.get("immediate_response") or "")
    if (
        token_source in ("PRODOC_PROVIDED", "PRODOC_DB_OR_CACHE")
        and link_res.get("http_status") in (400, 401, 403)
        and ("invalid x auth token" in first_imm.lower() or "token" in first_imm.lower())
    ):
        log.warning(
            "[CareContext] Existing linkToken (%s) rejected by ABDM (%s); invalidating and auto-calling generate-token for %s...",
            token_source, first_imm[:120], req.abhaAddress,
        )
        _invalidate_bad_link_token(link_token, req.patientId, norm_abha)
        fresh_tok, auto_regen_err = await _auto_generate_link_token(req, norm_abha)
        if fresh_tok:
            link_token = fresh_tok
            token_source = "AUTO_REGENERATED"
            link_res = await send_to_abdm(
                "POST",
                config.CARE_CONTEXT_URL,
                link_payload,
                f"link/carecontext {req.abhaAddress} (retry)",
                with_hip=True,
                link_token=link_token,
            )

    # 3. Wait for ABDM's linking callback on webhook
    cb = None
    if link_res["http_status"] == 202:
        cb = await wait_for_callback(
            link_res["request_id"],
            timeout_sec=config.CALLBACK_WAIT_SECONDS,
        )

    txn_id = f"TXN-CC-{uuid.uuid4().hex[:8].upper()}"
    has_error = bool(cb and cb.get("payload", {}).get("error"))
    imm_resp = link_res.get("immediate_response") or ""
    is_duplicate = "duplicate" in imm_resp.lower()
    err_src: str | None = None
    err_code: str | None = None
    err_msg: str | None = None
    if (cb and not has_error) or is_duplicate:
        status = "SUCCESS"
        msg = "Care context already registered / linked successfully with ABDM" if is_duplicate else "Care context linking completed successfully"
    elif link_res["http_status"] == 202 and not has_error:
        status = "PENDING"
        msg = "Care context linking request submitted to ABDM (callback pending)"
    else:
        status = "FAILED"
        if has_error:
            err_src = "ABDM_ERROR"
            err_code, err_msg = extract_error_details(cb.get("payload", {}).get("error"), "ABDM_CALLBACK_ERROR")
            msg = f"Care context linking failed: {err_msg or 'ABDM callback error'}"
        else:
            err_src = "ABDM_ERROR" if link_res.get("http_status", 0) >= 400 else "TECHNICAL_ERROR"
            err_code, err_msg = extract_error_details(imm_resp, f"HTTP_{link_res['http_status']}")
            if auto_regen_err and auto_regen_err.get("errorMessage"):
                err_msg = f"{err_msg} | Auto link-token retry: {auto_regen_err['errorMessage']}"
                err_code = auto_regen_err.get("errorCode") or err_code
            msg = f"Care context linking failed: HTTP {link_res['http_status']}"

    # Extract expiry info to return to ProDoc (Senior Requirement 2)
    exp_info = get_token_expiry_info(link_token)

    # Save live transaction state mapped to BOTH txn_id and request_id
    care_context_transactions[txn_id] = {
        "transactionId": txn_id,
        "requestId": link_res.get("request_id"),
        "patientId": req.patientId,
        "abhaAddress": req.abhaAddress,
        "status": status,
        "message": msg,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    if link_res.get("request_id"):
        care_context_transactions[link_res["request_id"]] = care_context_transactions[txn_id]

    # Save care context records to DB abha_care_contexts and abha_health_records
    for cc in req.careContexts:
        cc_hitype = cc.hiType or req.hiType or config.DEFAULT_HI_TYPE
        save_care_context(
            req.patientId,
            cc.referenceNumber,
            cc.display,
            txn_id,
            status,
            hi_type=cc_hitype,
            abdm_request_id=link_res.get("request_id"),
            abha_address=norm_abha,
            error_source=err_src,
            error_code=err_code,
            error_message=err_msg,
        )
        
        # Save clinical health record so it's ready for Milestone 3 FHIR sharing
        clinical_data = getattr(cc, "clinicalData", None) or getattr(req, "clinicalData", None) or {
            "title": cc.display,
            "patientId": req.patientId,
            "careContextReference": cc.referenceNumber,
            "hiType": cc_hitype,
            "status": "FINAL"
        }
        if isinstance(clinical_data, dict):
            clinical_data = {**clinical_data, "careContextReference": cc.referenceNumber}
        save_health_record(
            record_id=f"REC-{cc.referenceNumber}",
            patient_id=req.patientId,
            transaction_id=txn_id,
            consent_artefact_id="",
            hi_type=cc_hitype,
            record_date=now_iso()[:10],
            source_hip_id=config.HIP_ID,
            display=cc.display,
            status="AVAILABLE",
            data_json=clinical_data
        )

    # Auto-link patient in abha_patient_mapping if needed with real hospital patientId
    try:
        from store import save_m1_linked
        token_rejected = status == "FAILED" and "invalid x auth token" in imm_resp.lower()
        link_update = {
            "patientId": to_patient_id_num(req.patientId),
            "regNo": to_patient_id_num(req.patientId),
            "ABHANumber": p_info.get("ABHANumber", "") if p_info else "",
            "ABHAAddress": req.abhaAddress,
            "name": req.name or (p_info.get("name") if p_info else ""),
            "gender": req.gender or (p_info.get("gender") if p_info else ""),
            "dob": p_info.get("dob", "") if p_info else "",
            "mobile": p_info.get("mobile", "") if p_info else "",
            "status": "VERIFIED",
            "linked_at": now_iso()
        }
        if not token_rejected and link_token:
            link_update["linkToken"] = link_token
            link_update["linkTokenExpiry"] = exp_info.get("expires_at_iso", "")
        save_m1_linked(str(req.patientId), link_update)
    except Exception as e:
        log.warning("[CareContext] Auto-link patient mapping error: %s", e)

    result = {
        "success": status == "SUCCESS",
        "status": status,
        "patientId": to_patient_id_num(req.patientId),
        "transactionId": txn_id,
        "linkedCareContexts": [cc.referenceNumber for cc in req.careContexts],
        "message": msg,
        # Senior Requirement 2: Return linkToken + expiry so ProDoc can store in DB
        "linkToken": link_token,
        "linkTokenExpiresAt": exp_info["expires_at"],
        "linkTokenExpiresAtIso": exp_info["expires_at_iso"],
        "remainingDays": exp_info["remaining_days"],
        "tokenSource": token_source,
        "abdm_request_id": link_res.get("request_id"),
        "webhook_response": cb.get("payload") if cb else None,
    }
    if status == "FAILED" or link_res["http_status"] not in (200, 202):
        result["abdm_immediate_response"] = link_res.get("immediate_response")
    return result


class CareContextStatusRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    transactionId: str | None = None
    identifier: str | None = None
    patientId: int | str | None = None


@router.post("/api/abdm/hip/care-context/status", tags=["ProDoc API 9"])
@router.post("/api/abdm/hip/care-context/status/{identifier}", tags=["ProDoc API 9"])
@router.get("/api/abdm/hip/care-context/status", tags=["ProDoc API 9"])
@router.get("/api/abdm/hip/care-context/status/{identifier}", tags=["ProDoc API 9"])
async def get_care_context_status(
    identifier: str | None = None,
    req: CareContextStatusRequest | None = None,
    patientId: int | str | None = None,
    transactionId: str | None = None,
):
    """
    Query live linking status by transactionId (e.g. TXN-CC-...),
    abdm_request_id (UUID echoed by ABDM callback), OR patientId (auto-resolves latest from DB).
    """
    target_id = (
        (identifier or "").strip()
        or ((req.transactionId or req.identifier or "") if req else "").strip()
        or (transactionId or "").strip()
    )
    pid_raw = (req.patientId if req and req.patientId is not None else patientId)
    pid_str = str(pid_raw).strip() if pid_raw is not None and str(pid_raw).strip() else ""

    # Query MySQL abha_care_contexts FIRST as single source of truth (survives restarts & DB truncates)
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            rows = []
            if target_id:
                cur.execute(
                    """
                    SELECT PatientId, ReferenceNumber, DisplayTitle, TransactionId, Status, LinkedDate,
                           HiType, AbdmRequestId, AbhaAddress, UpdatedDate, ErrorSource, ErrorCode, ErrorMessage
                    FROM abha_care_contexts
                    WHERE TransactionId = %s OR AbdmRequestId = %s
                    ORDER BY Id DESC
                    """,
                    (target_id, target_id),
                )
                rows = cur.fetchall()
            elif pid_str:
                cur.execute(
                    """
                    SELECT PatientId, ReferenceNumber, DisplayTitle, TransactionId, Status, LinkedDate,
                           HiType, AbdmRequestId, AbhaAddress, UpdatedDate, ErrorSource, ErrorCode, ErrorMessage
                    FROM abha_care_contexts
                    WHERE PatientId = %s
                    ORDER BY Id DESC
                    """,
                    (pid_str,),
                )
                rows = cur.fetchall()
            if rows:
                latest = rows[0]
                latest_txn = str(latest.get("TransactionId") or "")
                txn_rows = [r for r in rows if str(r.get("TransactionId") or "") == latest_txn] if not target_id and latest_txn else rows
                st = str(latest.get("Status") or "PENDING").upper()
                resolved_pid = str(latest.get("PatientId") or pid_str)
                mapped = get_m1_linked(resolved_pid) if resolved_pid else {}
                abha_addr = str(latest.get("AbhaAddress") or (mapped.get("ABHAAddress") if mapped else "") or "")
                err_msg = latest.get("ErrorMessage")
                resp_obj = {
                    "success": st != "FAILED",
                    "status": st,
                    "patientId": to_patient_id_num(resolved_pid) if resolved_pid else None,
                    "abhaAddress": abha_addr,
                    "transactionId": latest_txn,
                    "abdm_request_id": latest.get("AbdmRequestId") or "",
                    "linkedCareContexts": [r.get("ReferenceNumber") for r in txn_rows if r.get("ReferenceNumber")],
                    "careContexts": [
                        {
                            "referenceNumber": r.get("ReferenceNumber"),
                            "display": r.get("DisplayTitle"),
                            "hiType": r.get("HiType") or config.DEFAULT_HI_TYPE,
                            "transactionId": r.get("TransactionId"),
                            "status": str(r.get("Status") or "").upper(),
                            "linkedDate": r.get("LinkedDate"),
                            **({"errorCode": r.get("ErrorCode"), "errorMessage": r.get("ErrorMessage")} if r.get("ErrorMessage") else {}),
                        }
                        for r in rows
                    ],
                    "message": (
                        f"Care context linking failed: {err_msg}"
                        if st == "FAILED" and err_msg
                        else f"Found {len(rows)} care context record(s) for patient {resolved_pid} (latest {latest_txn}: {st})"
                    ),
                    "updated_at": latest.get("UpdatedDate") or latest.get("LinkedDate") or "",
                }
                if err_msg:
                    resp_obj["errorSource"] = latest.get("ErrorSource")
                    resp_obj["errorCode"] = latest.get("ErrorCode")
                    resp_obj["errorMessage"] = err_msg
                return resp_obj
            if target_id:
                care_context_transactions.pop(target_id, None)
    except Exception as exc:
        log.warning("[API 9] DB lookup error in get_care_context_status: %s", exc)
        if target_id:
            record = care_context_transactions.get(target_id)
            if record:
                rec_copy = dict(record)
                if "patientId" in rec_copy:
                    rec_copy["patientId"] = to_patient_id_num(rec_copy["patientId"])
                return {"success": str(rec_copy.get("status", "")).upper() != "FAILED", **rec_copy}

    if not target_id and not pid_str:
        return {
            "success": False,
            "status": "NOT_FOUND",
            "message": "Provide transactionId, identifier, or patientId to check care context linking status.",
        }
    return {
        "success": False,
        "transactionId": target_id,
        "identifier": target_id or pid_str,
        "patientId": to_patient_id_num(pid_str) if pid_str else None,
        "status": "NOT_FOUND",
        "message": f"No care context linking records found for {'patientId=' + pid_str if pid_str and not target_id else target_id}.",
    }


# ==============================================================================
# ProDoc API 10: List Patient Care Contexts (M2)
# ==============================================================================

class ListCareContextsRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    regNo: str | None = None


@router.post("/api/abdm/patients/care-contexts", tags=["ProDoc API 10"])
@router.post("/api/abdm/patients/{patientId}/care-contexts", tags=["ProDoc API 10"])
@router.get("/api/abdm/patients/{patientId}/care-contexts", tags=["ProDoc API 10"])
async def list_patient_care_contexts(patientId: str | None = None, req: ListCareContextsRequest | None = None):
    """
    ProDoc API 10: List Patient Care Contexts (M2).
    Returns care contexts linked to the patient record.
    Supports POST with JSON body {'patientId': 145} or GET with path parameter.
    """
    effective_pid = (patientId or (req.patientId if req else None) or (req.regNo if req else None) or "")
    effective_pid = str(effective_pid).strip()
    if not effective_pid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId is required in path or request body"},
        )
    
    # 1. Catch any fresh callbacks from ABDM Gateway before querying DB
    try:
        from webhook_reader import poll_webhook_site
        await poll_webhook_site(force=True)
    except Exception as exc:
        log.warning("[API 10] Poll webhook: %s", exc)

    contexts = []

    # 2. Check persistent care contexts
    local_ccs = get_care_contexts(effective_pid)
    seen_refs = set()
    if local_ccs:
        for s_cc in local_ccs:
            ref = s_cc["referenceNumber"]
            if ref not in seen_refs:
                seen_refs.add(ref)
                contexts.append({
                    "referenceNumber": ref,
                    "display": s_cc["display"],
                    "hiType": s_cc.get("hiType") or config.DEFAULT_HI_TYPE,
                    "status": s_cc["status"],
                })

    # 3. Check live in-memory care context transactions for this patientId
    for txn_id, rec in care_context_transactions.items():
        if isinstance(rec, dict) and str(rec.get("patientId")) == effective_pid:
            status = rec.get("status", "LINKED")
            ccs = rec.get("linkedCareContexts") or []
            for cc in ccs:
                ref = cc if isinstance(cc, str) else cc.get("referenceNumber", "")
                if ref and ref not in seen_refs:
                    seen_refs.add(ref)
                    contexts.append({
                        "referenceNumber": ref,
                        "display": f"Consultation encounter ({ref})",
                        "hiType": config.DEFAULT_HI_TYPE,
                        "status": status,
                    })

    return {
        "success": True,
        "patientId": to_patient_id_num(effective_pid),
        "careContexts": contexts,
        "totalRecords": len(contexts),
        "message": "Care contexts retrieved successfully" if contexts else "No care contexts found for patient"
    }


# ==============================================================================
# M2 User-Initiated Linking & Discovery (Vasa Certification Mandatory Cases 601-607)
# ==============================================================================

async def hip_patient_care_context_discover_internal(body: dict, raw_headers: dict = None) -> dict:
    headers_dict = raw_headers or {}
    req_id = body.get("requestId") or headers_dict.get("request-id") or headers_dict.get("REQUEST-ID") or str(uuid.uuid4())
    txn_id = body.get("transactionId") or str(uuid.uuid4())
    patient_info = body.get("patient") or {}

    verified_ids = patient_info.get("verifiedIdentifiers") or []
    mobile = None
    for vid in verified_ids:
        if isinstance(vid, dict) and vid.get("type") == "MOBILE":
            mobile = vid.get("value", "").replace("+91-", "").replace("+91", "").strip()

    patient_abha = patient_info.get("id") or ""

    # Match patient from DB (case-insensitive, newest active mapping first; no fake patient fabrication)
    matched_patient = None
    matched_by = []
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if patient_abha:
                cur.execute(
                    "SELECT * FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s OR ABHANumber = %s OR PatientId = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (patient_abha.strip().lower(), patient_abha.strip(), patient_abha.strip()),
                )
                matched_patient = cur.fetchone()
                if matched_patient:
                    matched_by = ["MOBILE" if mobile else "ABHA_ADDRESS"]
            if not matched_patient and mobile:
                cur.execute("SELECT * FROM abha_patient_mapping WHERE Mobile = %s ORDER BY UpdatedDate DESC LIMIT 1", (mobile,))
                matched_patient = cur.fetchone()
                if matched_patient:
                    matched_by = ["MOBILE"]
            if not matched_patient and patient_info.get("name"):
                cur.execute(
                    "SELECT * FROM abha_patient_mapping WHERE LOWER(PatientName) = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (str(patient_info.get("name")).strip().lower(),),
                )
                matched_patient = cur.fetchone()
                if matched_patient:
                    matched_by = ["NAME"]
    except Exception as e:
        log.warning("[USER-INIT DISCOVER] DB lookup warning: %s", e)

    if not matched_patient:
        on_discover_payload = {
            "transactionId": txn_id,
            "error": {"code": "ABDM-1017", "message": "Patient not found in hospital records"},
            "response": {"requestId": req_id},
        }
        target_url = config.ABDM_USER_INIT_ON_DISCOVER_URL
        try:
            await abdm_http_request(
                "POST",
                target_url,
                json=on_discover_payload,
                headers_builder=lambda: make_headers(str(uuid.uuid4())),
                timeout=config.ABDM_SHORT_TIMEOUT,
            )
        except Exception as exc:
            log.warning("[USER-INIT DISCOVER] Not-found on-discover exception: %s", exc)
        return {
            "status": "NOT_FOUND",
            "transactionId": txn_id,
            "error": on_discover_payload["error"],
            "response": {"requestId": req_id},
        }

    p_ref = str(matched_patient["PatientId"])
    p_name = matched_patient.get("PatientName") or matched_patient.get("FullName") or patient_info.get("name") or p_ref

    # Fetch real non-failed care contexts from DB
    contexts = []
    discovered_hi_type = None
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            seen_refs = set()
            if p_ref:
                cur.execute(
                    "SELECT ReferenceNumber, DisplayTitle, HiType FROM abha_care_contexts WHERE PatientId = %s AND (Status IS NULL OR UPPER(Status) != 'FAILED')",
                    (p_ref,),
                )
                for r in cur.fetchall():
                    ref = r["ReferenceNumber"]
                    if not discovered_hi_type and r.get("HiType"):
                        discovered_hi_type = r["HiType"]
                    if ref not in seen_refs:
                        seen_refs.add(ref)
                        contexts.append({
                            "referenceNumber": ref,
                            "display": r["DisplayTitle"] or f"Care Context ({ref})"
                        })
    except Exception:
        pass

    on_discover_payload = {
        "transactionId": txn_id,
        "patient": [
            {
                "referenceNumber": p_ref,
                "display": p_name,
                "careContexts": contexts,
                "hiType": discovered_hi_type or config.DEFAULT_HI_TYPE,
                "count": len(contexts)
            }
        ],
        "matchedBy": matched_by or ["MR"],
        "response": {
            "requestId": req_id
        }
    }

    if txn_id:
        save_m1_otp_session(f"USER_INIT_TXN:{txn_id}", {
            "transactionId": txn_id,
            "patientId": p_ref,
            "referenceNumber": p_ref,
            "display": p_name,
            "abhaAddress": patient_abha,
            "hiType": discovered_hi_type or config.DEFAULT_HI_TYPE,
            "careContexts": contexts,
            "created_at": now_iso(),
        })

    # Send callback to ABDM Gateway
    target_url = config.ABDM_USER_INIT_ON_DISCOVER_URL
    gw_status = 200
    gw_err = None
    try:
        resp = await abdm_http_request(
            "POST",
            target_url,
            json=on_discover_payload,
            headers_builder=lambda: make_headers(str(uuid.uuid4())),
            timeout=config.ABDM_SHORT_TIMEOUT,
        )
        gw_status = resp.status_code
        if resp.status_code >= 400:
            gw_err = resp.text
            log.error("[USER-INIT DISCOVER] Gateway on-discover FAILED: HTTP %s | %s", resp.status_code, resp.text)
        else:
            log.info("[USER-INIT DISCOVER] Gateway on-discover response: HTTP %s", resp.status_code)
    except Exception as exc:
        gw_status = 500
        gw_err = str(exc)
        log.warning("[USER-INIT DISCOVER] Call to on-discover exception: %s", exc)

    if gw_status >= 400:
        return {
            "status": "FAILED",
            "gateway_status": gw_status,
            "error": gw_err,
            "message": f"ABDM Gateway on-discover failed (HTTP {gw_status}): {gw_err}",
            "response": {"requestId": req_id}
        }

    return {
        "status": "OK",
        "transactionId": txn_id,
        "patient": on_discover_payload["patient"],
        "response": {"requestId": req_id}
    }


@router.post("/api/v3/hip/patient/care-context/discover", tags=["M2 User-Initiated Linking"])
@router.post("/api/abdm/hip/patient/care-context/discover", tags=["M2 User-Initiated Linking"])
async def hip_patient_care_context_discover(request: Request):
    """
    Vasa M2 Mandatory: Discovery of Care Contexts (USER_INIT_LINK_603 / USER_INIT_LINK_606).
    Gateway pushes patient discovery request when user searches facility in PHR app.
    HIP matches patient by mobile / ABHA and sends response to /api/hiecm/user-initiated-linking/v3/patient/care-context/on-discover.
    """
    body = await request.json()
    return await hip_patient_care_context_discover_internal(body, dict(request.headers))


def _normalize_user_init_contexts(raw_ccs: list, display_by_ref: dict[str, str] | None = None) -> list[dict]:
    """Normalize careContexts list into ABDM {referenceNumber, display} dicts."""
    normalized: list[dict] = []
    seen: set[str] = set()
    ref_titles = display_by_ref or {}
    for cc in raw_ccs or []:
        if isinstance(cc, dict):
            ref = str(cc.get("referenceNumber") or "").strip()
            disp = str(cc.get("display") or ref_titles.get(ref) or "").strip()
        else:
            ref = str(cc or "").strip()
            disp = str(ref_titles.get(ref) or "").strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        normalized.append({
            "referenceNumber": ref,
            "display": disp or f"Consultation - {ref}",
        })
    return normalized


async def hip_link_care_context_init_internal(body: dict, raw_headers: dict = None) -> dict:
    headers_dict = raw_headers or {}
    req_id = (
        body.get("requestId")
        or headers_dict.get("request-id")
        or headers_dict.get("REQUEST-ID")
        or headers_dict.get("Request-Id")
        or str(uuid.uuid4())
    )
    body_txn_id = str(body.get("transactionId") or "").strip()
    txn_id = body_txn_id or str(uuid.uuid4())
    link_ref = str(uuid.uuid4())
    otp_exp = (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    p_raw = body.get("patient")
    if isinstance(p_raw, list):
        p_info = p_raw[0] if p_raw and isinstance(p_raw[0], dict) else {}
    elif isinstance(p_raw, dict):
        p_info = p_raw
    else:
        p_info = {}

    discover_session = find_m1_otp_session([f"USER_INIT_TXN:{body_txn_id}"]) if body_txn_id else None
    discover_session = discover_session if isinstance(discover_session, dict) else {}

    p_ref = str(
        p_info.get("referenceNumber")
        or body.get("patientId")
        or discover_session.get("referenceNumber")
        or discover_session.get("patientId")
        or ""
    ).strip()
    abha_addr = str(
        body.get("abhaAddress")
        or p_info.get("id")
        or discover_session.get("abhaAddress")
        or ""
    ).strip()
    p_name = str(p_info.get("display") or p_info.get("name") or discover_session.get("display") or "").strip()
    init_hi_type = p_info.get("hiType") or discover_session.get("hiType")
    raw_ccs = p_info.get("careContexts") or body.get("careContexts") or discover_session.get("careContexts") or []

    db_titles: dict[str, str] = {}
    if not p_ref and abha_addr:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT PatientId, PatientName FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s OR ABHANumber = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (abha_addr.lower(), abha_addr),
                )
                row = cur.fetchone()
                if row:
                    p_ref = str(row["PatientId"] or "").strip()
                    if not p_name and row.get("PatientName"):
                        p_name = str(row["PatientName"]).strip()
        except Exception:
            pass

    if p_ref:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                if not p_name:
                    cur.execute("SELECT PatientName FROM abha_patient_mapping WHERE PatientId = %s LIMIT 1", (p_ref,))
                    p_row = cur.fetchone()
                    if p_row and p_row.get("PatientName"):
                        p_name = str(p_row["PatientName"]).strip()
                cur.execute("SELECT ReferenceNumber, DisplayTitle, HiType FROM abha_care_contexts WHERE PatientId = %s AND (Status IS NULL OR UPPER(Status) != 'FAILED')", (p_ref,))
                db_ccs = cur.fetchall()
                for r in db_ccs:
                    if r.get("ReferenceNumber") and r.get("DisplayTitle"):
                        db_titles[str(r["ReferenceNumber"])] = str(r["DisplayTitle"])
                    if not init_hi_type and r.get("HiType"):
                        init_hi_type = r["HiType"]
        except Exception:
            pass

    c_contexts = _normalize_user_init_contexts(raw_ccs, db_titles)
    init_session = {
        "linkRefNumber": link_ref,
        "transactionId": txn_id,
        "patientId": p_ref,
        "referenceNumber": p_ref,
        "display": p_name,
        "abhaAddress": abha_addr,
        "hiType": init_hi_type or config.DEFAULT_HI_TYPE,
        "careContexts": c_contexts,
        "created_at": now_iso(),
    }
    save_m1_otp_session(f"USER_INIT_LINK:{link_ref}", init_session)
    if body_txn_id:
        save_m1_otp_session(f"USER_INIT_TXN:{body_txn_id}", init_session)

    on_init_payload = {
        "transactionId": txn_id,
        "link": {
            "referenceNumber": link_ref,
            "authenticationType": "DIRECT",
            "meta": {
                "communicationMedium": "MOBILE",
                "communicationHint": "OTP",
                "communicationExpiry": otp_exp
            }
        },
        "response": {
            "requestId": req_id
        }
    }

    target_url = config.ABDM_USER_INIT_ON_INIT_URL
    gw_status = 200
    gw_err = None
    try:
        resp = await abdm_http_request(
            "POST",
            target_url,
            json=on_init_payload,
            headers_builder=lambda: make_headers(str(uuid.uuid4())),
            timeout=config.ABDM_SHORT_TIMEOUT,
        )
        gw_status = resp.status_code
        if resp.status_code >= 400:
            gw_err = resp.text
            log.error("[USER-INIT ON-INIT] Gateway on-init FAILED: HTTP %s | %s", resp.status_code, resp.text)
        else:
            log.info("[USER-INIT ON-INIT] Gateway on-init response: HTTP %s", resp.status_code)
    except Exception as exc:
        gw_status = 500
        gw_err = str(exc)
        log.warning("[USER-INIT ON-INIT] Call to on-init exception: %s", exc)

    if gw_status >= 400:
        return {
            "status": "FAILED",
            "gateway_status": gw_status,
            "error": gw_err,
            "message": f"ABDM Gateway on-init failed (HTTP {gw_status}): {gw_err}",
            "response": {"requestId": req_id}
        }

    return {
        "status": "OK",
        "link": on_init_payload["link"],
        "response": {"requestId": req_id}
    }


@router.post("/api/v3/hip/link/care-context/init", tags=["M2 User-Initiated Linking"])
@router.post("/api/abdm/hip/link/care-context/init", tags=["M2 User-Initiated Linking"])
async def hip_link_care_context_init(request: Request):
    """
    Vasa M2 Mandatory: Link Care Context Init (USER_INIT_LINK_604 / 605).
    Gateway sends init request. HIP generates link reference and calls /on-init.
    """
    body = await request.json()
    return await hip_link_care_context_init_internal(body, dict(request.headers))


async def hip_link_care_context_confirm_internal(body: dict, raw_headers: dict = None) -> dict:
    headers_dict = raw_headers or {}
    req_id = (
        body.get("requestId")
        or headers_dict.get("request-id")
        or headers_dict.get("REQUEST-ID")
        or headers_dict.get("Request-Id")
        or str(uuid.uuid4())
    )
    body_txn_id = str(body.get("transactionId") or "").strip()
    confirmation = body.get("confirmation") if isinstance(body.get("confirmation"), dict) else {}
    link_ref = str(confirmation.get("linkRefNumber") or body.get("linkRefNumber") or "").strip()
    otp_token = str(confirmation.get("token") or body.get("token") or "").strip()

    lookup_keys: list[str] = []
    if link_ref:
        lookup_keys.append(f"USER_INIT_LINK:{link_ref}")
    if body_txn_id:
        lookup_keys.append(f"USER_INIT_TXN:{body_txn_id}")
    init_session = find_m1_otp_session(lookup_keys) if lookup_keys else None
    init_session = init_session if isinstance(init_session, dict) else {}

    p_raw = body.get("patient")
    if isinstance(p_raw, list):
        p_info = p_raw[0] if p_raw and isinstance(p_raw[0], dict) else {}
    elif isinstance(p_raw, dict):
        p_info = p_raw
    else:
        p_info = {}

    p_ref = str(
        p_info.get("referenceNumber")
        or body.get("patientId")
        or init_session.get("referenceNumber")
        or init_session.get("patientId")
        or ""
    ).strip()
    p_name = str(p_info.get("display") or p_info.get("name") or init_session.get("display") or "").strip()
    confirm_hi_type = p_info.get("hiType") or init_session.get("hiType")
    raw_ccs = p_info.get("careContexts") or init_session.get("careContexts") or []

    db_titles: dict[str, str] = {}
    if p_ref:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                if not p_name:
                    cur.execute("SELECT PatientName FROM abha_patient_mapping WHERE PatientId = %s LIMIT 1", (p_ref,))
                    p_row = cur.fetchone()
                    if p_row and p_row.get("PatientName"):
                        p_name = str(p_row["PatientName"]).strip()
                cur.execute("SELECT ReferenceNumber, DisplayTitle, HiType FROM abha_care_contexts WHERE PatientId = %s AND (Status IS NULL OR UPPER(Status) != 'FAILED')", (p_ref,))
                db_ccs = cur.fetchall()
                if db_ccs:
                    if not confirm_hi_type:
                        confirm_hi_type = db_ccs[0].get("HiType")
                    for r in db_ccs:
                        if r.get("ReferenceNumber") and r.get("DisplayTitle"):
                            db_titles[str(r["ReferenceNumber"])] = str(r["DisplayTitle"])
                    if not raw_ccs:
                        raw_ccs = [
                            {"referenceNumber": r["ReferenceNumber"], "display": r["DisplayTitle"]}
                            for r in db_ccs
                        ]
        except Exception:
            pass

    if not p_ref:
        return {
            "status": "FAILED",
            "gateway_status": 400,
            "error": "INVALID_LINK_REF_NUMBER",
            "message": f"Invalid or unknown linkRefNumber '{link_ref}'. Patient context not found from /init.",
            "response": {"requestId": req_id},
        }

    c_contexts = _normalize_user_init_contexts(raw_ccs, db_titles)
    if not c_contexts:
        return {
            "status": "FAILED",
            "gateway_status": 400,
            "error": "MISSING_CARE_CONTEXTS",
            "message": f"No care contexts found for patient '{p_ref}' during confirm.",
            "response": {"requestId": req_id},
        }

    on_confirm_payload = {
        "patient": [
            {
                "referenceNumber": p_ref,
                "display": p_name or p_ref,
                "careContexts": c_contexts,
                "hiType": confirm_hi_type or config.DEFAULT_HI_TYPE,
                "count": len(c_contexts)
            }
        ],
        "response": {
            "requestId": req_id
        }
    }

    # Update confirmed care context status to SUCCESS in DB
    try:
        confirmed_refs = [cc["referenceNumber"] for cc in c_contexts if cc.get("referenceNumber")]
        with get_db_connection() as conn:
            if confirmed_refs:
                placeholders = ",".join(["%s"] * len(confirmed_refs))
                conn.execute(
                    f"UPDATE abha_care_contexts SET Status = 'SUCCESS' WHERE PatientId = %s AND ReferenceNumber IN ({placeholders})",
                    tuple([p_ref] + confirmed_refs),
                )
            else:
                conn.execute("UPDATE abha_care_contexts SET Status = 'SUCCESS' WHERE PatientId = %s", (p_ref,))
            conn.commit()
            log.info("[USER-INIT ON-CONFIRM] Updated care context status to SUCCESS for %s (%s)", p_ref, otp_token and "OTP confirmed" or "confirmed")
    except Exception as e:
        log.warning("[USER-INIT ON-CONFIRM] DB update error: %s", e)

    target_url = config.ABDM_USER_INIT_ON_CONFIRM_URL
    gw_status = 200
    gw_err = None
    try:
        resp = await abdm_http_request(
            "POST",
            target_url,
            json=on_confirm_payload,
            headers_builder=lambda: make_headers(str(uuid.uuid4())),
            timeout=config.ABDM_SHORT_TIMEOUT,
        )
        gw_status = resp.status_code
        if resp.status_code >= 400:
            gw_err = resp.text
            log.error("[USER-INIT ON-CONFIRM] Gateway on-confirm FAILED: HTTP %s | %s", resp.status_code, resp.text)
        else:
            log.info("[USER-INIT ON-CONFIRM] Gateway on-confirm response: HTTP %s", resp.status_code)
    except Exception as exc:
        gw_status = 500
        gw_err = str(exc)
        log.warning("[USER-INIT ON-CONFIRM] Call to on-confirm exception: %s", exc)

    if gw_status >= 400:
        return {
            "status": "FAILED",
            "gateway_status": gw_status,
            "error": gw_err,
            "message": f"ABDM Gateway on-confirm failed (HTTP {gw_status}): {gw_err}",
            "response": {"requestId": req_id}
        }

    return {
        "status": "OK",
        "message": "Care context linking confirmed successfully",
        "response": {"requestId": req_id}
    }


@router.post("/api/v3/hip/link/care-context/confirm", tags=["M2 User-Initiated Linking"])
@router.post("/api/abdm/hip/link/care-context/confirm", tags=["M2 User-Initiated Linking"])
async def hip_link_care_context_confirm(request: Request):
    """
    Vasa M2 Mandatory: Link Care Context Confirm (USER_INIT_LINK_607).
    User enters OTP in PHR app. Gateway calls confirm. HIP confirms linking and calls /on-confirm.
    """
    body = await request.json()
    return await hip_link_care_context_confirm_internal(body, dict(request.headers))


class HipSmsNotifyRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    phoneNo: str | None = None
    hipId: str | None = None
    hipName: str | None = None


@router.post("/api/abdm/hip/sms/notify", tags=["M2 SMS Notify"])
@router.post("/api/hiecm/hip/v3/link/patient/links/sms/notify2", tags=["M2 SMS Notify"])
async def hip_send_sms_notify(req: HipSmsNotifyRequest):
    """
    Vasa M2 Mandatory: Sending Notification for deep link workflow (HIP_INIT_NOTIFY_HIECM).
    Sends SMS with deep link to patient's mobile number.
    """
    phone = (req.phoneNo or "").strip()
    if not phone and getattr(req, "patientId", None):
        p_info = get_m1_linked(str(req.patientId)) or get_m1_profile(str(req.patientId)) or {}
        phone = str(p_info.get("mobile") or "").strip()
    if not phone:
        phone = (config.DEFAULT_PATIENT_MOBILE or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail={"success": False, "message": "phoneNo is required"})
    hip_id = req.hipId or config.HIP_ID
    hip_name = req.hipName or config.FACILITY_NAME

    payload = {
        "notification": {
            "phoneNo": phone,
            "hip": {
                "id": hip_id,
                "name": hip_name
            }
        }
    }

    req_id = str(uuid.uuid4())
    target_url = config.ABDM_SMS_NOTIFY_URL
    gw_status = "SENT_LOCAL"
    try:
        resp = await abdm_http_request(
            "POST",
            target_url,
            json=payload,
            headers_builder=lambda: make_headers(req_id),
            timeout=config.ABDM_SHORT_TIMEOUT,
        )
        gw_status = f"HTTP_{resp.status_code}"
        log.info("[HIP SMS NOTIFY] Gateway response: HTTP %s", resp.status_code)
    except Exception as exc:
        log.warning("[HIP SMS NOTIFY] Call to SMS notify: %s", exc)

    return {
        "success": True,
        "phoneNo": phone,
        "hipId": hip_id,
        "gatewayStatus": gw_status,
        "requestId": req_id,
        "message": f"Deep link SMS notification triggered successfully for {phone}"
    }


# ==============================================================================
# Milestone 3 (M3) HIU Endpoints - ProDoc APIs 11 to 16
# ==============================================================================

class ConsentPurpose(BaseModel):
    text: str = "Care management"
    code: str = C.PURPOSE_CODE_CAREMGT
    model_config = ConfigDict(extra="allow")


class ConsentDateRange(BaseModel):
    from_: str = Field(alias="from", default_factory=lambda: _default_date_range()[0])
    to: str = Field(default_factory=lambda: _default_date_range()[1])
    model_config = ConfigDict(populate_by_name=True, extra="allow")


class ConsentRequester(BaseModel):
    name: str = Field(default_factory=lambda: config.FACILITY_NAME)
    identifier: str = Field(default_factory=lambda: config.REQUESTER_IDENTIFIER)
    model_config = ConfigDict(extra="allow")


class InitiateConsentRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    # Flat body parameters
    patientId: int | str | None = None
    patientAbhaAddress: str | None = None
    hipId: str | None = None
    purpose: Any = C.PURPOSE_CODE_CAREMGT
    hiTypes: Any = None
    dateRange: Any = None
    fromDate: str | None = None
    toDate: str | None = None
    dateFrom: str | None = None
    dateTo: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    dataEraseAt: str | None = None
    accessMode: str = "VIEW"
    requester: Any = None

    # Nested ABDM Gateway JSON structure support
    consent: dict | None = None


@router.post("/api/abdm/hiu/consent/init", tags=["ProDoc API 11"])
async def initiate_consent_request(req: InitiateConsentRequest):
    """
    ProDoc API 11: Initiate Consent Request (M3 HIU).
    Supports:
      1. Flat body with patientId, patientAbhaAddress, purpose ("CAREMGT"), hiTypes, fromDate, toDate
      2. Official NHA nested body with {"consent": {...}}
    Sends consent request to ABDM Gateway. Patient receives push notification on ABHA app to approve.
    Returns standard 36-char ABDM UUID consentRequestId with status: REQUESTED.
    """
    # 1. Check for nested 'consent' structure (Official NHA Gateway format)
    c_obj = req.consent if isinstance(req.consent, dict) else {}

    # Extract Patient ID & ABHA Address
    patient_abha = str(
        req.patientAbhaAddress
        or getattr(req, "abhaAddress", None)
        or (c_obj.get("patient", {}).get("id") if isinstance(c_obj.get("patient"), dict) else None)
        or ""
    ).strip()

    patient_id = str(
        req.patientId
        or (c_obj.get("patient", {}).get("patientId") if isinstance(c_obj.get("patient"), dict) else None)
        or ""
    ).strip()

    # Auto-resolve patientId from DB mapping if only patientAbhaAddress was passed
    if not patient_id and patient_abha:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT PatientId FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s OR ABHANumber = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (patient_abha.lower(), patient_abha),
                )
                r = cur.fetchone()
                if r:
                    patient_id = r["PatientId"]
        except Exception:
            pass
        if not patient_id and "@" in patient_abha:
            patient_id = patient_abha.split("@")[0]

    if not patient_id:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or patientAbhaAddress is required in request body"}
        )

    # Auto-resolve patient ABHA Address from DB if not passed
    if not patient_abha or patient_abha.lower() in ("null", "none") or "{{" in patient_abha:
        patient_abha = ""
        try:
            mapped = get_m1_linked(patient_id)
            if mapped:
                patient_abha = mapped.get("ABHAAddress") or mapped.get("abhaAddress") or ""
            if not patient_abha:
                prof = get_m1_profile(patient_id)
                if prof:
                    patient_abha = prof.get("ABHAAddress") or prof.get("preferredAbhaAddress") or ""
        except Exception as e:
            log.warning("Could not resolve ABHA Address for patient %s: %s", patient_id, e)

    if not patient_abha:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": f"No ABHA Address found for patient '{patient_id}'. Provide patientAbhaAddress or link the patient's ABHA first."}
        )

    # Extract Purpose (handles string "CAREMGT", dict, or Pydantic model)
    raw_purpose = c_obj.get("purpose") if "purpose" in c_obj else req.purpose
    if isinstance(raw_purpose, str):
        p_code = raw_purpose.strip().upper() or C.PURPOSE_CODE_CAREMGT
        p_dict = {
            "text": C.PURPOSE_TEXT_CAREMGT if p_code == C.PURPOSE_CODE_CAREMGT else p_code,
            "code": p_code,
            "refUri": config.ABDM_PURPOSE_REF_URI
        }
    elif isinstance(raw_purpose, dict):
        p_dict = {
            "text": raw_purpose.get("text") or C.PURPOSE_TEXT_CAREMGT,
            "code": raw_purpose.get("code") or C.PURPOSE_CODE_CAREMGT,
            "refUri": raw_purpose.get("refUri") or config.ABDM_PURPOSE_REF_URI
        }
    elif hasattr(raw_purpose, "model_dump"):
        p_dict = raw_purpose.model_dump()
    else:
        p_dict = {"text": C.PURPOSE_TEXT_CAREMGT, "code": C.PURPOSE_CODE_CAREMGT, "refUri": config.ABDM_PURPOSE_REF_URI}

    if not p_dict.get("refUri"):
        p_dict["refUri"] = config.ABDM_PURPOSE_REF_URI
    if p_dict.get("text") and p_dict["text"].lower() == C.PURPOSE_TEXT_CAREMGT.lower():
        p_dict["text"] = C.PURPOSE_TEXT_CAREMGT

    # Extract HI Types strictly from request (no hardcoded defaults)
    raw_hi = c_obj.get("hiTypes") if "hiTypes" in c_obj else req.hiTypes
    if isinstance(raw_hi, str):
        hi_types = [raw_hi]
    elif isinstance(raw_hi, list):
        hi_types = []
        for x in raw_hi:
            if isinstance(x, list):
                hi_types.extend([str(item) for item in x if item and str(item).lower() not in ("{{hitypes}}", "null", "none")])
            elif x and str(x).lower() not in ("{{hitypes}}", "null", "none"):
                hi_types.append(str(x))
    else:
        hi_types = []
    
    if not hi_types:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "hiTypes cannot be null or empty. Please provide valid HI types (e.g. ['OPConsultation', 'DiagnosticReport', 'Prescription'])."}
        )

    # Extract Permission & Date Ranges
    c_perm = c_obj.get("permission", {}) if isinstance(c_obj.get("permission"), dict) else {}
    c_dr = c_perm.get("dateRange", {}) if isinstance(c_perm.get("dateRange"), dict) else {}

    raw_from = (
        req.fromDate
        or req.dateFrom
        or req.from_
        or c_dr.get("from")
        or (req.dateRange.get("from") if isinstance(req.dateRange, dict) else None)
        or (getattr(req.dateRange, "from_", None) if hasattr(req.dateRange, "from_") else None)
    )

    raw_to = (
        req.toDate
        or req.dateTo
        or req.to
        or c_dr.get("to")
        or (req.dateRange.get("to") if isinstance(req.dateRange, dict) else None)
        or (getattr(req.dateRange, "to", None) if hasattr(req.dateRange, "to") else None)
    )

    access_mode = (
        c_perm.get("accessMode")
        or req.accessMode
        or "VIEW"
    )

    raw_erase = (
        req.dataEraseAt
        or c_perm.get("dataEraseAt")
    )

    # Automatic Date Normalization for ABDM Gateway Compliance
    # ABDM Rule: 'to' date MUST be in the past or present. Cannot request medical data from future!
    now_utc = datetime.now(timezone.utc)
    def parse_iso(s: str | None) -> datetime | None:
        if not s or not isinstance(s, str) or "{{" in s or (s.strip().startswith("<") and s.strip().endswith(">")):
            return None
        try:
            dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None

    dt_to = parse_iso(raw_to)
    dt_from = parse_iso(raw_from)
    if not dt_from:
        dt_from_eff = now_utc - timedelta(days=config.DEFAULT_CONSENT_LOOKBACK_DAYS)
    elif dt_from >= now_utc:
        dt_from_eff = now_utc - timedelta(days=30)
    else:
        dt_from_eff = dt_from

    dt_to_eff = (now_utc - timedelta(minutes=1)) if (not dt_to or dt_to >= now_utc) else dt_to
    if dt_from_eff > dt_to_eff:
        if raw_from and raw_to and dt_from and dt_to and dt_from > dt_to:
            raise HTTPException(
                status_code=400,
                detail={"success": False, "message": "fromDate cannot be greater than toDate."},
            )
        dt_from_eff = dt_to_eff - timedelta(days=1)

    valid_from = dt_from_eff.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    valid_to = dt_to_eff.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    dt_erase = parse_iso(raw_erase)
    if not dt_erase or dt_erase <= now_utc:
        valid_erase = (now_utc + timedelta(days=config.DEFAULT_CONSENT_ERASE_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    else:
        valid_erase = dt_erase.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # HIU ID from request or configured facility ID
    c_hiu = c_obj.get("hiu", {}) if isinstance(c_obj.get("hiu"), dict) else {}
    hiu_id = (
        req.hipId
        or c_hiu.get("id")
        or config.HIU_ID
        or config.HIP_ID
    )
    if not hiu_id or "{{" in str(hiu_id):
        hiu_id = config.HIU_ID or config.HIP_ID

    # Requester Information
    c_req = c_obj.get("requester", {}) if isinstance(c_obj.get("requester"), dict) else {}
    requester_name = config.FACILITY_NAME
    requester_id = config.REQUESTER_IDENTIFIER
    if req.requester:
        if isinstance(req.requester, dict):
            requester_name = req.requester.get("name") or requester_name
            r_ident = req.requester.get("identifier")
            if isinstance(r_ident, dict):
                requester_id = r_ident.get("value") or requester_id
            elif isinstance(r_ident, str):
                requester_id = r_ident
        elif hasattr(req.requester, "name"):
            requester_name = req.requester.name
    elif c_req:
        requester_name = c_req.get("name") or requester_name
        r_ident = c_req.get("identifier")
        if isinstance(r_ident, dict):
            requester_id = r_ident.get("value") or requester_id
        elif isinstance(r_ident, str):
            requester_id = r_ident

    consent_req_id = str(uuid.uuid4())
    abdm_req_id = consent_req_id
    ts = now_iso()

    # Save to DB abha_consent_requests
    save_consent_request(
        consent_request_id=consent_req_id,
        patient_id=patient_id,
        patient_abha_address=patient_abha,
        hip_id=hiu_id,
        purpose=p_dict,
        hi_types=hi_types,
        date_from=valid_from,
        date_to=valid_to,
        access_mode=access_mode,
        status=C.STATUS_REQUESTED,
        abdm_request_id=abdm_req_id,
        flow_status=C.LABEL_HIU_CONSENT_INIT,
        flow_step=C.STEP_HIU_CONSENT_INIT,
        direction="HIU",
    )

    # Dispatch to ABDM Gateway with Bearer token
    token = await _safe_access_token()
    target_url = config.ABDM_CONSENT_INIT_URL
    if token:
        headers = {
            "Authorization": f"Bearer {token}",
            "X-CM-ID": config.CM_ID,
            "REQUEST-ID": abdm_req_id,
            "TIMESTAMP": ts,
            "Content-Type": "application/json",
        }
        try:
            async with build_httpx_client(config.HTTP_TIMEOUT, url=target_url) as client:
                abdm_payload = {
                    "consent": {
                        "purpose": p_dict,
                        "patient": {"id": patient_abha},
                        "hiu": {"id": hiu_id},
                        "hip": None,
                        "careContexts": None,
                        "requester": {
                            "name": requester_name,
                            "identifier": {
                                "type": "REGNO",
                                "value": requester_id,
                                "system": config.ABDM_IDENTIFIER_SYSTEM
                            }
                        },
                        "hiTypes": hi_types,
                        "permission": {
                            "accessMode": access_mode,
                            "dateRange": {
                                "from": valid_from,
                                "to": valid_to
                            },
                            "dataEraseAt": valid_erase,
                            "frequency": {
                                "unit": "HOUR",
                                "value": 0,
                                "repeats": 0
                            }
                        }
                    }
                }
                resp = await client.post(target_url, headers=headers, json=abdm_payload)
                log.info("[API 11] ABDM Gateway consent init status: %s | body: %s", resp.status_code, resp.text)
                if resp.status_code not in (200, 202):
                    log.error("[API 11] ABDM Gateway rejected consent request: %s - %s", resp.status_code, resp.text)
                    e_code, e_msg = extract_error_details(resp.text, f"HTTP_{resp.status_code}")
                    save_consent_error(consent_req_id, "ABDM_ERROR", e_code, e_msg, status="FAILED")
                    return {
                        "success": False,
                        "status": "FAILED",
                        "errorSource": "ABDM_ERROR",
                        "patientId": to_patient_id_num(patient_id),
                        "patientAbhaAddress": patient_abha,
                        "consentRequestId": consent_req_id,
                        "abdmError": resp.text,
                        "message": f"ABDM Gateway rejected: {resp.text}"
                    }
                from store import sent_requests
                sent_requests[abdm_req_id] = {
                    "label": f"Consent Init ({patient_abha})",
                    "method": "POST",
                    "url": target_url,
                    "payload": abdm_payload,
                    "sent_at": ts,
                    "http_status": resp.status_code,
                }
        except Exception as exc:
            log.warning("[API 11] Consent init gateway call failed: %s", exc)
            save_consent_error(consent_req_id, "TECHNICAL_ERROR", "GATEWAY_UNREACHABLE", str(exc), status="FAILED")
            return {
                "success": False,
                "status": "FAILED",
                "errorSource": "TECHNICAL_ERROR",
                "patientId": to_patient_id_num(patient_id),
                "patientAbhaAddress": patient_abha,
                "consentRequestId": consent_req_id,
                "message": f"Failed to reach ABDM Gateway for consent init: {exc}",
            }
    else:
        err_suffix = f" Cause: {_LAST_ACCESS_TOKEN_ERROR}" if _LAST_ACCESS_TOKEN_ERROR else ""
        save_consent_error(
            consent_req_id,
            "TECHNICAL_ERROR",
            "NO_SESSION_TOKEN",
            f"ABDM Gateway accessToken unavailable{err_suffix}",
            status="FAILED",
        )
        return {
            "success": False,
            "status": "FAILED",
            "errorSource": "TECHNICAL_ERROR",
            "patientId": to_patient_id_num(patient_id),
            "patientAbhaAddress": patient_abha,
            "consentRequestId": consent_req_id,
            "message": f"ABDM Gateway accessToken unavailable; consent request was not submitted.{err_suffix}",
        }

    return {
        "success": True,
        "status": "REQUESTED",
        "patientId": to_patient_id_num(patient_id),
        "patientAbhaAddress": patient_abha,
        "consentRequestId": consent_req_id,
        "dateRange": {
            "from": valid_from,
            "to": valid_to
        },
        "dataEraseAt": valid_erase,
        "purpose": p_dict,
        "hiTypes": hi_types,
        "message": f"Consent request submitted successfully for {patient_abha}",
    }


class ConsentStatusRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentRequestId: str | None = None
    patientId: int | str | None = None
    identifier: str | None = None


@router.post("/api/abdm/hiu/consent/status", tags=["ProDoc API 12"])
async def post_consent_request_status(req: ConsentStatusRequest):
    """ProDoc API 12: Get Consent Request Status via POST JSON body (Strict POST only)."""
    pid = _clean_real_id(req.patientId)
    cid = _clean_real_id(req.consentRequestId) or _clean_real_id(req.identifier)
    if not pid and not cid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or consentRequestId is required in request body"}
        )

    # 1. Immediately poll webhook site to capture any fresh callbacks from ABDM Gateway (if polling enabled)
    if config.ENABLE_WEBHOOK_POLLING:
        try:
            await poll_webhook_site()
        except Exception as exc:
            log.warning("[API 12] Webhook poll on status check: %s", exc)

    from store import get_db_connection
    consent_data = None
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if cid:
                cur.execute("""
                    SELECT * FROM abha_consent_requests 
                    WHERE ConsentRequestId = %s OR AbdmRequestId = %s OR ConsentArtefactIds LIKE %s
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
                """, (cid, cid, f"%{cid}%"))
                row = cur.fetchone()
                if row:
                    consent_data = {
                        "consentRequestId": row["ConsentRequestId"],
                        "patientId": row["PatientId"],
                        "status": row["Status"],
                        "consentArtefactIds": json.loads(row["ConsentArtefactIds"]) if row["ConsentArtefactIds"] else []
                    }
            if not consent_data and pid:
                cur.execute("""
                    SELECT * FROM abha_consent_requests 
                    WHERE PatientId = %s
                    ORDER BY CASE WHEN Status = 'GRANTED' THEN 1 ELSE 2 END, UpdatedDate DESC, CreatedDate DESC LIMIT 1
                """, (pid,))
                row = cur.fetchone()
                if row:
                    consent_data = {
                        "consentRequestId": row["ConsentRequestId"],
                        "patientId": row["PatientId"],
                        "status": row["Status"],
                        "consentArtefactIds": json.loads(row["ConsentArtefactIds"]) if row["ConsentArtefactIds"] else []
                    }
    except Exception as e:
        log.warning("Consent lookup error: %s", e)

    if not consent_data:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No consent request found for: {cid or pid}"}
        )

    c_status = consent_data.get("status", "REQUESTED")
    artefact_ids = consent_data.get("consentArtefactIds") or []
    msg = "Consent status retrieved successfully" if c_status == "GRANTED" else "Consent request is pending patient approval on ABHA app"

    return {
        "success": True,
        "consentRequestId": consent_data.get("consentRequestId"),
        "patientId": to_patient_id_num(consent_data.get("patientId")),
        "status": c_status,
        "consentArtefactIds": artefact_ids,
        "message": msg,
    }


class ConsentArtefactRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentArtefactId: str | None = None
    patientId: int | str | None = None
    identifier: str | None = None


@router.post("/api/abdm/hiu/consent/artefact", tags=["ProDoc API 13"])
async def post_consent_artefact(req: ConsentArtefactRequest):
    """ProDoc API 13: Get Consent Artefact via POST JSON body (Strict POST only)."""
    pid = _clean_real_id(req.patientId)
    aid = _clean_real_id(req.consentArtefactId) or _clean_real_id(req.identifier)
    if not pid and not aid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or consentArtefactId is required in request body"}
        )

    if config.ENABLE_WEBHOOK_POLLING:
        try:
            await poll_webhook_site(force=True)
        except Exception:
            pass

    from store import get_db_connection
    row = None
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if aid:
                cur.execute("""
                    SELECT * FROM abha_consent_requests 
                    WHERE ConsentArtefactIds LIKE %s OR ConsentRequestId = %s OR AbdmRequestId = %s
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
                """, (f"%{aid}%", aid, aid))
                row = cur.fetchone()
            if not row and pid:
                cur.execute("""
                    SELECT * FROM abha_consent_requests 
                    WHERE PatientId = %s AND Status = 'GRANTED' AND ConsentArtefactIds IS NOT NULL AND ConsentArtefactIds != '[]'
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
                """, (pid,))
                row = cur.fetchone()
    except Exception as e:
        log.warning("Could not query consent artefact from DB: %s", e)

    if not row:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No granted consent artefact found for {aid or pid}. Patient must approve the consent request on the ABHA app first."}
        )

    resolved_aid = aid or ""
    if not resolved_aid and row["ConsentArtefactIds"]:
        try:
            arts = json.loads(row["ConsentArtefactIds"])
            if arts:
                resolved_aid = arts[0]
        except Exception:
            pass
    if not resolved_aid:
        resolved_aid = row["ConsentRequestId"]

    default_from, default_to = _default_date_range()
    art_detail = {
        "status": row["Status"],
        "hiTypes": json.loads(row["HiTypes"]) if row["HiTypes"] else [],
        "dateRange": {
            "from": row["DateFrom"] or default_from,
            "to": row["DateTo"] or default_to
        }
    }

    return {
        "success": True,
        "consentArtefactId": resolved_aid,
        "consentArtefact": art_detail,
        "message": "Consent artefact retrieved successfully",
    }


import crypto_fidelius

# In-memory store for active HIU Fidelius keypairs by transactionId & patientId
_hiu_fidelius_keys: dict[str, dict] = {}


def _save_hiu_fidelius_keys(txn_id: str, pid: str, key_entry: dict) -> None:
    """Persist HIU Fidelius keys in RAM and DB so --reload or restarts preserve decryption keys."""
    if not isinstance(key_entry, dict):
        return
    if txn_id:
        existing = _hiu_fidelius_keys.get(txn_id) or find_m1_otp_session([f"HIU_KEY:{txn_id}"])
        merged_entry = dict(key_entry)
        if isinstance(existing, dict) and existing.get("priv") and not merged_entry.get("priv"):
            merged_entry["priv"] = existing["priv"]
            if existing.get("pub") and not merged_entry.get("pub"):
                merged_entry["pub"] = existing["pub"]
            if existing.get("nonce") and not merged_entry.get("nonce"):
                merged_entry["nonce"] = existing["nonce"]
        _hiu_fidelius_keys[txn_id] = merged_entry
        save_m1_otp_session(f"HIU_KEY:{txn_id}", {**merged_entry, "txnId": txn_id, "patientId": pid, "created_at": now_iso()})
    if pid:
        existing_pat = _hiu_fidelius_keys.get(pid) or find_m1_otp_session([f"HIU_KEY_PAT:{pid}"])
        should_update_pat = bool(key_entry.get("priv")) or not (isinstance(existing_pat, dict) and existing_pat.get("priv"))
        if should_update_pat:
            _hiu_fidelius_keys[pid] = dict(key_entry)
            save_m1_otp_session(f"HIU_KEY_PAT:{pid}", {**key_entry, "txnId": txn_id, "patientId": pid, "created_at": now_iso()})


def _resolve_hiu_fidelius_keys(txn_id: str, pid: str) -> dict | None:
    """Resolve HIU Fidelius key material/keypair cleanly by transactionId first, then patient fallback."""
    if txn_id:
        cached_txn = _hiu_fidelius_keys.get(txn_id)
        if isinstance(cached_txn, dict) and cached_txn.get("priv"):
            return cached_txn
        db_txn = find_m1_otp_session([f"HIU_KEY:{txn_id}"])
        if isinstance(db_txn, dict) and (db_txn.get("priv") or db_txn.get("pub")):
            if isinstance(cached_txn, dict) and not db_txn.get("priv") and cached_txn.get("priv"):
                db_txn = {**db_txn, "priv": cached_txn["priv"]}
            _hiu_fidelius_keys[txn_id] = db_txn
            return db_txn
        if isinstance(cached_txn, dict) and cached_txn.get("pub"):
            return cached_txn
    if pid:
        cached_pat = _hiu_fidelius_keys.get(pid)
        if isinstance(cached_pat, dict) and (cached_pat.get("priv") or cached_pat.get("pub")):
            return cached_pat
        db_pat = find_m1_otp_session([f"HIU_KEY_PAT:{pid}"])
        if isinstance(db_pat, dict) and (db_pat.get("pub") or db_pat.get("priv")):
            _hiu_fidelius_keys[pid] = db_pat
            return db_pat
    return None


class RequestHealthInformationBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")
    patientId: int | str | None = None
    consentArtefactId: str | None = None
    hiTypes: list[str] | None = None
    dateRange: Any = None
    fromDate: str | None = None
    toDate: str | None = None
    dateFrom: str | None = None
    dateTo: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    dataPushUrl: str | None = None


@router.post("/api/abdm/hiu/health-information/request", tags=["ProDoc API 14"])
async def request_health_information(req: RequestHealthInformationBody, request: Request = None):
    """
    ProDoc API 14: Request Health Information (M3 HIU).
    Auto-resolves granted consent artefact for the patient from DB if not passed or empty!
    Generates HIU Fidelius Curve25519 keypair and 32-byte nonce for end-to-end encryption.
    Returns standard 36-char ABDM UUID transactionId, requestId, dataPushUrl, and keyMaterial.
    """
    pid = _clean_real_id(req.patientId)
    if not pid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId is required in request body"}
        )

    # Standard 36-char ABDM UUIDs
    txn_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())

    # Auto-resolve consent artefact and metadata from DB for this patient
    art_id = _clean_real_id(req.consentArtefactId)
    consent_row = None
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            if art_id:
                cur.execute("""
                    SELECT ConsentRequestId, ConsentArtefactIds, DateFrom, DateTo, HiTypes FROM abha_consent_requests
                    WHERE (ConsentArtefactIds LIKE %s OR ConsentRequestId = %s) AND PatientId = %s
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
                """, (f"%{art_id}%", art_id, pid))
                consent_row = cur.fetchone()
            if not consent_row:
                cur.execute("""
                    SELECT ConsentRequestId, ConsentArtefactIds, DateFrom, DateTo, HiTypes FROM abha_consent_requests
                    WHERE PatientId = %s AND Status = 'GRANTED' AND ConsentArtefactIds IS NOT NULL AND ConsentArtefactIds != '[]'
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
                """, (pid,))
                consent_row = cur.fetchone()
                if not art_id and consent_row and consent_row.get("ConsentArtefactIds"):
                    arts = json.loads(consent_row["ConsentArtefactIds"])
                    if arts:
                        art_id = arts[0]
    except Exception as e:
        log.warning("Could not auto-resolve consent artefact: %s", e)

    if not art_id:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": f"No approved consent artefact found for patient {pid}. Please complete consent approval on ABHA app first."}
        )

    default_from, default_to = _default_date_range()
    d_from = (
        req.fromDate
        or req.dateFrom
        or req.from_
        or (req.dateRange.get("from") if isinstance(req.dateRange, dict) else None)
        or (getattr(req.dateRange, "from_", None) if hasattr(req.dateRange, "from_") else None)
        or (consent_row.get("DateFrom") if consent_row else None)
        or default_from
    )
    d_to = (
        req.toDate
        or req.dateTo
        or req.to
        or (req.dateRange.get("to") if isinstance(req.dateRange, dict) else None)
        or (getattr(req.dateRange, "to", None) if hasattr(req.dateRange, "to") else None)
        or (consent_row.get("DateTo") if consent_row else None)
        or default_to
    )

    # Generate HIU Fidelius ECDH Curve25519 Keypair & Nonce
    hiu_priv, hiu_pub, hiu_nonce = crypto_fidelius.generate_keypair()
    key_material = crypto_fidelius.create_key_material(hiu_pub, hiu_nonce)

    # Store keypair in RAM & DB so reload/restart does not lose keys before Step 7 push
    _save_hiu_fidelius_keys(txn_id, pid, {
        "priv": hiu_priv,
        "pub": hiu_pub,
        "nonce": hiu_nonce,
        "patientId": pid,
    })

    data_push_url = await _resolve_public_data_push_url(req.dataPushUrl, request)

    # Save to DB
    save_health_information_transfer(
        transaction_id=txn_id,
        request_id=req_id,
        patient_id=pid,
        consent_artefact_id=art_id,
        date_from=d_from,
        date_to=d_to,
        status="REQUESTED",
        record_count=0,
        received_at=now_iso(),
        data_push_url=data_push_url,
    )

    # Notify ABDM Gateway HIU data-flow endpoint when dataPushUrl is HTTPS
    gw_hi_status = "LOCAL_ONLY"
    gw_hi_error = None
    gw_failed = False
    if data_push_url.startswith("https://"):
        gw_payload = {
            "hiRequest": {
                "consent": {"id": art_id},
                "dateRange": {"from": d_from, "to": d_to},
                "dataPushUrl": data_push_url,
                "keyMaterial": key_material,
            }
        }
        sent_requests[req_id] = {
            "label": "hiu-hi-request",
            "method": "POST",
            "url": config.ABDM_HIU_HI_REQUEST_URL,
            "payload": gw_payload,
            "sent_at": now_iso(),
        }
        try:
            def _hiu_hdrs():
                h = make_headers(req_id)
                h["X-HIU-ID"] = config.HIU_ID
                return h
            resp = await abdm_http_request(
                "POST",
                config.ABDM_HIU_HI_REQUEST_URL,
                json=gw_payload,
                headers_builder=_hiu_hdrs,
                timeout=config.ABDM_SHORT_TIMEOUT,
            )
            gw_hi_status = f"HTTP_{resp.status_code}"
            log.info("[API 14] ABDM /health-information/request -> HTTP %s", resp.status_code)
            if resp.status_code in (200, 202):
                # Wait briefly for async /api/v3/hiu/health-information/on-request callback carrying ABDM's real transactionId
                cb = await wait_for_callback(req_id, timeout_sec=config.CALLBACK_WAIT_SECONDS)
                cb_payload = (cb or {}).get("payload") if isinstance(cb, dict) else None
                if isinstance(cb_payload, dict):
                    abdm_tid = str(((cb_payload.get("hiRequest") or {}).get("transactionId")) or "").strip()
                    if abdm_tid:
                        rekey_health_information_transfer(req_id, abdm_tid)
                        txn_id = abdm_tid
                    if cb_payload.get("error"):
                        gw_hi_error = cb_payload.get("error")
                        gw_failed = True
                        e_code, e_msg = extract_error_details(gw_hi_error, "ABDM_CALLBACK_ERROR")
                        save_transfer_error(txn_id, "ABDM_ERROR", e_code, e_msg, status="FAILED")
            elif resp.status_code >= 400:
                gw_hi_error = resp.text[:400]
                gw_failed = True
                e_code, e_msg = extract_error_details(gw_hi_error, gw_hi_status)
                save_transfer_error(txn_id, "ABDM_ERROR", e_code, e_msg, status="FAILED")
                log.warning("[API 14] ABDM Gateway rejected HI request (%s): %s", resp.status_code, gw_hi_error)
        except Exception as exc:
            gw_hi_error = str(exc)
            gw_failed = True
            save_transfer_error(txn_id, "TECHNICAL_ERROR", "GATEWAY_UNREACHABLE", gw_hi_error, status="FAILED")
            log.warning("[API 14] ABDM HIU request failed: %s", exc)
    else:
        save_transfer_error(
            txn_id,
            "TECHNICAL_ERROR",
            "LOCAL_ONLY_PUSH_URL",
            f"dataPushUrl is not HTTPS ({data_push_url}); request stayed local and was not sent to ABDM Gateway",
            status="REQUESTED",
        )

    parent_crid = (consent_row or {}).get("ConsentRequestId") or art_id
    if parent_crid and not gw_failed:
        update_consent_flow_state(
            str(parent_crid),
            C.STEP_HIU_HI_REQUESTED,
            C.LABEL_HIU_HI_REQUESTED,
            status=C.STATUS_GRANTED,
            transaction_id=txn_id,
        )

    out_resp = {
        "success": not gw_failed,
        "status": C.STATUS_FAILED if gw_failed else C.STATUS_REQUESTED,
        "patientId": to_patient_id_num(pid),
        "consentArtefactId": art_id,
        "transactionId": txn_id,
        "requestId": req_id,
        "dataPushUrl": data_push_url,
        "gatewayStatus": gw_hi_status,
        "keyMaterial": key_material,
        "message": (
            f"Health information request failed at ABDM Gateway ({gw_hi_status}): {gw_hi_error}"
            if gw_failed
            else "Health information request submitted successfully with Fidelius key material"
        ),
    }
    if gw_hi_error:
        out_resp["gatewayError"] = gw_hi_error
    return out_resp


@router.post("/api/v3/hiu/health-information/on-request", tags=["M3 Data Transfer"])
async def hiu_health_information_on_request(request: Request):
    """
    ABDM M3 Callback: Receives ABDM's real transactionId after HIU sends
    POST /api/hiecm/data-flow/v3/health-information/request, and rekeys the
    pending transfer + Fidelius keypair from local placeholder UUID to ABDM's transactionId.
    """
    raw_bytes = await request.body()
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    entry = process_callback(
        source="direct-endpoint",
        method="POST",
        path=request.url.path,
        headers=dict(request.headers),
        raw_content=raw_text,
        uid=f"cb-{uuid.uuid4()}",
    )
    request.state.webhook_logged = True
    payload = (entry or {}).get("payload") if isinstance(entry, dict) else {}
    if not isinstance(payload, dict):
        try:
            payload = json.loads(raw_text or "{}")
        except Exception:
            payload = {}
    abdm_tid = str(((payload.get("hiRequest") or {}).get("transactionId")) or "").strip()
    resp_rid = str(((payload.get("response") or {}).get("requestId")) or request.headers.get("request-id") or "").strip()
    if abdm_tid and resp_rid:
        rekey_health_information_transfer(
            resp_rid,
            abdm_tid,
            status="FAILED" if payload.get("error") else None,
        )
    return {
        "status": "ACK",
        "transactionId": abdm_tid or None,
        "requestId": resp_rid or None,
    }


class HealthTransferStatusQuery(BaseModel):
    model_config = ConfigDict(extra="allow")
    transactionId: str | None = None
    patientId: int | str | None = None
    identifier: str | None = None


@router.post("/api/abdm/hiu/health-information/status", tags=["ProDoc API 15"])
async def post_health_information_status(req: HealthTransferStatusQuery):
    """ProDoc API 15: Get Health Information Transfer Status via POST JSON body (Strict POST only)."""
    pid = _clean_real_id(req.patientId)
    tid = _clean_real_id(req.transactionId) or _clean_real_id(req.identifier)
    if not pid and not tid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or transactionId is required in request body"}
        )

    lookup_tid = tid or pid
    tx_data = get_health_information_transfer(lookup_tid)
    if not tx_data:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No health transfer record found for {lookup_tid}"}
        )

    resolved_tid = tx_data.get("transactionId") or tid
    resolved_pid = tx_data.get("patientId") or pid
    status = tx_data.get("status", "REQUESTED")
    rec_cnt = tx_data.get("recordCount", 0)
    rx_at = tx_data.get("receivedAt") or now_iso()

    return {
        "success": True,
        "transactionId": resolved_tid,
        "patientId": to_patient_id_num(resolved_pid),
        "status": status,
        "receivedAt": rx_at,
        "recordCount": rec_cnt,
        "message": "Health information transfer status retrieved successfully",
    }


class ListHealthRecordsQuery(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    transactionId: str | None = None
    dateFrom: str | None = None
    dateTo: str | None = None
    hiType: str | None = None


@router.post("/api/abdm/hiu/patients/records", tags=["ProDoc API 16"])
async def post_received_health_records(req: ListHealthRecordsQuery):
    """
    ProDoc API 16: List Received Health Records via POST JSON body (Strict POST only).
    Strictly verifies that health information data transfer has completed (status: COMPLETED)
    before returning records. If transfer is still REQUESTED / IN_PROGRESS, returns empty records.
    """
    pid = _clean_real_id(req.patientId)
    tid = _clean_real_id(req.transactionId)
    if not pid and not tid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or transactionId is required in request body"}
        )

    # 1. Look up health transfer status
    tx_data = None
    if tid:
        tx_data = get_health_information_transfer(tid)
    if not tx_data and pid:
        tx_data = get_health_information_transfer(pid)

    if not tx_data:
        return {
            "success": True,
            "patientId": to_patient_id_num(pid),
            "status": "NOT_REQUESTED",
            "records": [],
            "totalRecords": 0,
            "message": "No health information transfer request found for patient. Please initiate transfer request first.",
        }

    tx_status = tx_data.get("status", "REQUESTED")
    resolved_tid = tx_data.get("transactionId") or tid
    resolved_pid = pid or _clean_real_id(tx_data.get("patientId"))

    # Transfer must be COMPLETED before records can be viewed
    if tx_status != "COMPLETED":
        return {
            "success": True,
            "patientId": to_patient_id_num(resolved_pid),
            "transactionId": resolved_tid,
            "status": tx_status,
            "records": [],
            "totalRecords": 0,
            "message": f"Health information transfer is in progress (status: {tx_status}). Records will become available once HIP transfers and delivers the data.",
        }

    # Transfer is COMPLETED -> fetch decrypted records
    records = get_health_records(resolved_pid, date_from=req.dateFrom, date_to=req.dateTo, hi_type=req.hiType, transaction_id=resolved_tid)
    if not records:
        records = get_health_records(resolved_pid, date_from=req.dateFrom, date_to=req.dateTo, hi_type=req.hiType)

    from fhir_readable import build_patient_summary, format_fhir_record_readable, sanitize_sensitive_data

    enriched_records = []
    for raw_rec in (records or []):
        if isinstance(raw_rec, dict):
            rec_copy = sanitize_sensitive_data(dict(raw_rec))
            rec_copy["readable"] = format_fhir_record_readable(rec_copy)
            enriched_records.append(rec_copy)
        else:
            enriched_records.append(raw_rec)
    patient_summary = build_patient_summary(enriched_records)

    return {
        "success": True,
        "patientId": to_patient_id_num(resolved_pid),
        "transactionId": resolved_tid,
        "status": "COMPLETED",
        "patientSummary": patient_summary,
        "records": enriched_records,
        "totalRecords": len(enriched_records),
        "message": "Health records retrieved successfully" if enriched_records else "Data transfer completed but no records were found matching criteria.",
    }


# ==============================================================================
# M3 Data Transfer: Data Push URL Receiver & HIP Data Transfer Sender
# Matches NHA Milestone 2 & 3 Collection: Data Transfer (HIP)
# ==============================================================================

class DataPushPayload(BaseModel):
    model_config = ConfigDict(extra="allow")
    pageNumber: int = 0
    pageCount: int = 1
    transactionId: str = ""
    patientId: int | str | None = None
    entries: list[dict] = []
    keyMaterial: dict | None = None


@router.post("/api/abdm/hiu/data/push", tags=["M3 Data Transfer"])
@router.post("/api-hiu/data/notification", tags=["M3 Data Transfer"])
@router.post("/api/v3/hiu/data/push", tags=["M3 Data Transfer"])
async def receive_data_push(body: DataPushPayload):
    """
    HIU Data Push URL Endpoint: Receives encrypted or FHIR health data bundles pushed by HIP.
    Decodes/decrypts the records using Fidelius Curve25519 ECDH + AES-GCM and stores them in MySQL.
    Also supports direct FHIR JSON for Postman manual testing.
    Requires a valid transactionId (no PatientId or random UUID fallback).
    """
    pid = str(body.patientId).strip() if body.patientId is not None else ""
    txn_id = (body.transactionId or "").strip()
    if not txn_id:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "transactionId is required in data push payload"},
        )

    # Strictly match by transactionId only (no PatientId or random uuid4 fallback — Item 7)
    tx_data = get_health_information_transfer(txn_id, allow_patient_fallback=False)
    if not tx_data:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"Health information transfer '{txn_id}' not found"},
        )
    if not pid:
        pid = str(tx_data.get("patientId") or "").strip()

    if not pid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": f"patientId is required or missing from transfer '{txn_id}'"},
        )

    log.info("[DATA PUSH] Received data push for transactionId: %s (patient: %s, entries: %d)", txn_id, pid, len(body.entries))

    # Fidelius Key Resolution
    sender_pub = None
    sender_nonce = None
    if body.keyMaterial:
        sender_pub = body.keyMaterial.get("dhPublicKey", {}).get("keyValue")
        sender_nonce = body.keyMaterial.get("nonce")

    hiu_keys = _resolve_hiu_fidelius_keys(txn_id, pid)

    records_saved = 0
    for idx, entry in enumerate(body.entries):
        rec_id = f"REC-{uuid.uuid4().hex[:5].upper()}"
        care_ctx = entry.get("careContextReference") or rec_id
        raw_content = entry.get("content")

        decrypted_content = raw_content
        if sender_pub and sender_nonce and hiu_keys and hiu_keys.get("priv") and isinstance(raw_content, str):
            # Check if payload is direct plain JSON (dev/testing mode)
            is_plain_json = False
            try:
                json.loads(raw_content)
                is_plain_json = True
            except Exception:
                is_plain_json = False

            if not is_plain_json:
                try:
                    decrypted_content = crypto_fidelius.decrypt_health_data(
                        encrypted_b64=raw_content,
                        receiver_priv_b64=hiu_keys["priv"],
                        receiver_nonce_b64=hiu_keys["nonce"],
                        sender_pub_b64=sender_pub,
                        sender_nonce_b64=sender_nonce
                    )
                    log.info("[FIDELIUS] Decrypted entry %d successfully", idx + 1)
                except Exception as e:
                    log.error("[FIDELIUS] Decryption integrity failure on entry %d: %s", idx + 1, e)
                    save_transfer_error(txn_id, "TECHNICAL_ERROR", "FIDELIUS_DECRYPT_FAILED", str(e), status="FAILED")
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "status": "FAILED",
                            "transactionId": txn_id,
                            "message": f"Data integrity check failed: Decryption/tag verification failed ({str(e)}). Transfer marked FAILED."
                        }
                    )

        parsed_content = decrypted_content
        if isinstance(decrypted_content, str) and decrypted_content.strip().startswith("{"):
            try:
                parsed_content = json.loads(decrypted_content)
            except Exception:
                parsed_content = decrypted_content

        entry_hi_type = entry.get("hiType") or config.DEFAULT_HI_TYPE
        data_payload: dict[str, Any] = {"careContextReference": care_ctx, "content": parsed_content}
        if isinstance(parsed_content, dict) and parsed_content.get("resourceType") == "Bundle":
            data_payload["fhirBundle"] = parsed_content

        save_health_record(
            record_id=rec_id,
            patient_id=pid,
            transaction_id=txn_id,
            consent_artefact_id=(tx_data.get("consentArtefactId") if tx_data else "") or f"HIU_PUSH:{txn_id}",
            hi_type=entry_hi_type,
            record_date=now_iso()[:10],
            source_hip_id=entry.get("sourceHipId") or config.HIP_ID,
            display=entry.get("display") or f"Health Record ({care_ctx})",
            status="AVAILABLE",
            data_json=data_payload,
        )
        records_saved += 1

    # A-05: Page Count Integrity & Q2: Do not mark COMPLETED if partial pages or 0 decrypted/stored records
    current_page = getattr(body, "pageNumber", 0) or 0
    total_pages = getattr(body, "pageCount", 1) or 1
    transfer_status = "COMPLETED" if (current_page + 1 >= total_pages) else "IN_PROGRESS"

    consent_artefact_id = (tx_data.get("consentArtefactId") if tx_data else "") or ""
    if transfer_status == "COMPLETED" and records_saved <= 0:
        err_msg = "Data integrity error: final transfer page contained 0 decrypted/stored health records."
        save_transfer_error(txn_id, "TECHNICAL_ERROR", "NO_RECORDS_STORED", err_msg, status="FAILED")
        if consent_artefact_id:
            save_consent_error(
                consent_artefact_id,
                "TECHNICAL_ERROR",
                "NO_RECORDS_STORED",
                err_msg,
                status=C.STATUS_FAILED,
                flow_step=f"{C.STATUS_FAILED}:DATA_ERROR",
                flow_status="FAILED (DATA_ERROR)",
            )
        raise HTTPException(
            status_code=422,
            detail={
                "success": False,
                "status": "FAILED",
                "transactionId": txn_id,
                "patientId": pid,
                "recordsReceived": 0,
                "message": err_msg,
            },
        )

    update_health_information_transfer_status(
        txn_id,
        transfer_status,
        record_count=records_saved,
        received_at=now_iso(),
    )
    if transfer_status == "COMPLETED" and records_saved > 0:
        record_hiu_data_received_on_consent(
            transaction_id=txn_id,
            patient_id=pid,
            consent_artefact_id=consent_artefact_id,
            record_count=records_saved,
        )

    return {
        "status": "OK",
        "transactionId": txn_id,
        "patientId": pid,
        "transferStatus": transfer_status,
        "recordsReceived": records_saved,
        "message": f"Health records received and processed (transfer status: {transfer_status})"
    }


class HipDataTransferRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    consentId: str | None = None
    transactionId: str | None = None
    dataPushUrl: str | None = None
    sourceHipId: str | None = None
    records: list[dict] | None = None


@router.post("/api/abdm/hip/data-transfer/send", tags=["M3 Data Transfer"])
async def hip_transfer_health_data(req: HipDataTransferRequest, request: Request = None):
    """
    HIP Data Transfer Executor:
    Packages patient health records from request or DB, encrypts via Fidelius Curve25519 ECDH + AES-GCM,
    pushes to HIU dataPushUrl, and updates transfer status to COMPLETED.
    """
    pid = _clean_real_id(req.patientId)
    req_txn = _clean_real_id(req.transactionId)
    req_cid = _clean_real_id(req.consentId)

    tx_data = None
    if req_txn:
        tx_data = get_health_information_transfer(req_txn, allow_patient_fallback=False)
    elif req_cid:
        tx_data = get_health_information_transfer(req_cid, allow_patient_fallback=False)
    elif pid:
        hip_c_pat = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT_PAT}{pid}"])
        if isinstance(hip_c_pat, dict) and hip_c_pat.get("consentId"):
            tx_data = get_health_information_transfer(str(hip_c_pat["consentId"]), allow_patient_fallback=False)
        if not tx_data:
            tx_data = get_health_information_transfer(pid, allow_patient_fallback=True)
    if req_txn and not tx_data:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"Transaction '{req_txn}' not found in ABDM health information transfers."},
        )
    if req_cid and tx_data and tx_data.get("consentArtefactId") and str(tx_data["consentArtefactId"]).strip() != req_cid:
        raise HTTPException(
            status_code=400,
            detail={
                "success": False,
                "message": f"Transaction '{tx_data.get('transactionId')}' belongs to consent '{tx_data.get('consentArtefactId')}', not '{req_cid}'.",
            },
        )
    if not pid and tx_data:
        pid = str(tx_data.get("patientId") or "").strip()
    if not pid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or valid transactionId is required in request body"}
        )

    patient_info = get_m1_linked(pid) or get_m1_profile(pid) or {}
    if not patient_info and not tx_data:
        raise HTTPException(
            status_code=404,
            detail={
                "success": False,
                "message": f"Patient '{pid}' not found in ABHA patient mapping or transfer records. Link or register the patient first.",
            },
        )

    txn_id = req_txn or (tx_data.get("transactionId") if tx_data else "") or str(uuid.uuid4())
    art_id = req_cid or (tx_data.get("consentArtefactId", "") if tx_data else "")
    hip_id = req.sourceHipId or config.HIP_ID
    push_url = _resolve_data_push_url(req.dataPushUrl, request, tx_data)

    # Generate HIP Fidelius Keypair & Nonce
    hip_priv, hip_pub, hip_nonce = crypto_fidelius.generate_keypair()
    hip_key_material = crypto_fidelius.create_key_material(hip_pub, hip_nonce)

    # Determine records to transfer: request records -> DB registered health records / care contexts
    if req.records and len(req.records) > 0:
        records_to_create = []
        for idx, rec in enumerate(req.records):
            c = rec.get("content", {})
            c_str = json.dumps(c) if isinstance(c, (dict, list)) else str(c)
            rec_hi_type = rec.get("hiType") or config.DEFAULT_HI_TYPE
            records_to_create.append({
                "title": rec.get("title") or f"Health Record ({rec_hi_type})",
                "hiType": rec_hi_type,
                "date": rec.get("date") or now_iso()[:10],
                "careContextReference": rec.get("careContextReference") or f"CC-{pid}-{idx + 1}",
                "content": c_str
            })
    else:
        records_to_create = _load_patient_records_from_db(
            pid,
            consent_artefact_id=art_id,
            patient_info=patient_info,
        )

    if not records_to_create:
        raise HTTPException(
            status_code=400,
            detail={
                "success": False,
                "message": f"No records provided and no registered health records or care contexts found for patient '{pid}'.",
            },
        )

    hiu_keys = _resolve_hiu_fidelius_keys(txn_id, pid)
    hiu_pub = hiu_keys.get("pub") if hiu_keys else None
    hiu_nonce = hiu_keys.get("nonce") if hiu_keys else None
    if not hiu_pub or not hiu_nonce:
        save_transfer_error(
            txn_id,
            "TECHNICAL_ERROR",
            "FIDELIUS_KEY_MISSING",
            "Missing HIU Fidelius public key or nonce; refusing to send unencrypted health data.",
            status="FAILED",
        )
        raise HTTPException(
            status_code=400,
            detail={
                "success": False,
                "status": "FAILED",
                "errorCode": "FIDELIUS_KEY_MISSING",
                "message": "Missing HIU Fidelius keyMaterial (public key / nonce); refusing to transmit unencrypted health records.",
            },
        )

    created = []
    pushed_entries = []
    for idx, r in enumerate(records_to_create):
        rec_id = f"REC-{uuid.uuid4().hex[:5].upper()}"
        care_ctx = r.get("careContextReference") or rec_id
        fhir_bundle = build_abdm_fhir_bundle(
            patient_id=pid,
            care_context_ref=care_ctx,
            hi_type=r["hiType"],
            title=r["title"],
            record_date=r["date"],
            clinical_content=r["content"],
            patient_info=patient_info,
            hip_id=hip_id,
            facility_name=config.FACILITY_NAME,
        )
        fhir_json_str = json.dumps(fhir_bundle)

        # Mandatory Fidelius encryption (never transmit plaintext FHIR bundles)
        try:
            encrypted_content, checksum = crypto_fidelius.encrypt_health_data(
                plain_text_or_json=fhir_json_str,
                sender_priv_b64=hip_priv,
                sender_nonce_b64=hip_nonce,
                receiver_pub_b64=hiu_pub,
                receiver_nonce_b64=hiu_nonce
            )
            is_encrypted = True
            log.info("[FIDELIUS] Encrypted FHIR Bundle (%s, %d entries) for %s", r["hiType"], len(fhir_bundle.get("entry", [])), care_ctx)
        except Exception as exc:
            log.error("[FIDELIUS] Encryption failed for %s: %s", care_ctx, exc)
            save_transfer_error(txn_id, "TECHNICAL_ERROR", "FIDELIUS_ENCRYPT_ERROR", str(exc), status="FAILED")
            raise HTTPException(
                status_code=500,
                detail={
                    "success": False,
                    "status": "FAILED",
                    "errorCode": "FIDELIUS_ENCRYPT_ERROR",
                    "message": f"Fidelius encryption failed; refusing to transmit unencrypted health records: {exc}",
                },
            )

        save_health_record(
            record_id=rec_id,
            patient_id=pid,
            transaction_id=txn_id,
            consent_artefact_id=art_id or f"TRANSFER:{txn_id}",
            hi_type=r["hiType"],
            record_date=r["date"],
            source_hip_id=hip_id,
            display=r["title"],
            status="AVAILABLE",
            data_json={
                "title": r["title"],
                "patientId": pid,
                "careContextReference": care_ctx,
                "status": "FINAL",
                "fhirBundle": fhir_bundle,
            },
        )
        created.append({
            "recordId": rec_id,
            "title": r["title"],
            "hiType": r["hiType"],
            "careContextReference": care_ctx,
            "fideliusEncrypted": is_encrypted,
            "checksum": checksum,
            "fhirBundle": fhir_bundle,
        })
        pushed_entries.append({
            "content": encrypted_content,
            "media": "application/fhir+json",
            "checksum": checksum,
            "careContextReference": care_ctx,
            "hiType": r["hiType"],
            "display": r["title"],
        })

    # Actually HTTP POST to dataPushUrl (handles external webhook/HIU URL or local HIU push endpoint)
    push_payload = {
        "pageNumber": 0,
        "pageCount": 1,
        "transactionId": txn_id,
        "patientId": pid,
        "entries": pushed_entries,
        "keyMaterial": hip_key_material,
    }
    push_delivery = "DELIVERED"
    delivery_error = None
    transfer_ok = True
    if _is_local_push_url(push_url, request):
        try:
            await receive_data_push(DataPushPayload(**push_payload))
            push_delivery = "DELIVERED_IN_PROCESS"
            log.info("[HIP DATA PUSH] Pushed payload directly to local HIU push receiver")
        except Exception as exc:
            log.warning("[HIP DATA PUSH] Local in-process delivery error: %s", exc)
            push_delivery = "DELIVERY_ERROR"
            delivery_error = str(exc)
            transfer_ok = False
    elif push_url and ("http" in push_url):
        try:
            async with build_httpx_client(15.0, url=push_url) as client:
                resp = await client.post(push_url, json=push_payload)
                push_delivery = f"HTTP_{resp.status_code}"
                log.info("[HIP DATA PUSH] Pushed payload to %s (HTTP %s)", push_url, resp.status_code)
                if resp.status_code >= 400:
                    delivery_error = resp.text[:400]
                    transfer_ok = False
                    log.warning("[HIP DATA PUSH] Remote HIU rejected push (%s): %s", resp.status_code, delivery_error)
        except Exception as exc:
            log.warning("[HIP DATA PUSH] Push request to %s failed: %s", push_url, exc)
            push_delivery = "DELIVERY_ERROR"
            delivery_error = str(exc)
            transfer_ok = False

    final_status = "COMPLETED" if transfer_ok else "FAILED"
    update_health_information_transfer_status(txn_id, final_status, record_count=len(created) if transfer_ok else 0, received_at=now_iso())
    if not transfer_ok:
        err_src = "ABDM_ERROR" if push_delivery.startswith("HTTP_") else "TECHNICAL_ERROR"
        e_code, e_msg = extract_error_details(delivery_error or push_delivery, push_delivery)
        save_transfer_error(txn_id, err_src, e_code, e_msg or "Health data push failed", status="FAILED")

    resp_out = {
        "success": transfer_ok,
        "patientId": to_patient_id_num(pid),
        "transactionId": txn_id,
        "status": final_status,
        "dataPushUrl": push_url,
        "deliveryStatus": push_delivery,
        "recordsPushed": len(created),
        "records": created,
        "keyMaterial": hip_key_material,
        "message": (
            f"HIP successfully transferred {len(created)} medical records encrypted via Fidelius to {push_url}"
            if transfer_ok
            else f"HIP data push to {push_url} failed ({push_delivery}): {delivery_error or 'Remote HIU error'}"
        ),
    }
    if delivery_error:
        resp_out["deliveryError"] = delivery_error
    return resp_out


# ==============================================================================
# OFFICIAL ABDM HIP DATA TRANSFER APIs (NHA M2 / M3 HIP Flow)
# Exact Postman Titles matching ABDM Gateway Specification:
# 1. Consent HIP on notify (/api/abdm/hip/consent/on-notify)
# 2. HIP Health Information Response (/api/abdm/hip/health-information/on-request)
# 3. Calling Data push URL (/api/abdm/hip/data/push-send)
# 4. HIP Data Flow Notification Request (/api/abdm/hip/health-information/notify)
# ==============================================================================

class HipConsentOnNotifyRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentId: str | None = None
    patientId: int | str | None = None
    requestId: str | None = None
    acknowledgement: dict | None = None
    notification: dict | None = None
    response: dict | None = None


@router.post("/api/abdm/hip/consent/on-notify", tags=["HIP Data Transfer"])
@router.post("/api/hiecm/consent/v3/request/hip/on-notify", tags=["HIP Data Transfer"])
@router.post("/api/v3/consent/request/hip/notify", tags=["HIP Data Transfer"])
async def hip_consent_on_notify(req: HipConsentOnNotifyRequest, request: Request = None):
    """
    HIP Flow API 1: Consent HIP notify receiver & on-notify ack
    (POST /api/v3/consent/request/hip/notify -> POST /api/hiecm/consent/v3/request/hip/on-notify).
    Handles BOTH ABDM Gateway's inbound {notification: {...}} webhook and manual ProDoc {consentId, patientId} calls.
    """
    notif = req.notification if isinstance(req.notification, dict) else {}
    cd = notif.get("consentDetail") if isinstance(notif.get("consentDetail"), dict) else {}
    ack = req.acknowledgement if isinstance(req.acknowledgement, dict) else {}
    resp_obj = req.response if isinstance(req.response, dict) else {}
    hdr_req_id = request.headers.get("request-id") if request is not None else None
    is_inbound_webhook = bool(request is not None and request.url.path.rstrip("/").endswith("/hip/notify"))

    cid = _clean_real_id(
        req.consentId
        or notif.get("consentId")
        or cd.get("consentId")
        or ack.get("consentId")
    )
    rid = _clean_real_id(req.requestId or resp_obj.get("requestId") or hdr_req_id)
    pid = _clean_real_id(req.patientId)
    abha_addr = str((cd.get("patient") or {}).get("id") or "").strip()

    if not pid and cid:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT PatientId FROM abha_consent_requests WHERE ConsentArtefactIds LIKE %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (f"%{cid}%",),
                )
                crow = cur.fetchone()
                if crow and crow.get("PatientId"):
                    pid = str(crow["PatientId"]).strip()
        except Exception:
            pass
    if not pid and abha_addr:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT PatientId FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (abha_addr.lower(),),
                )
                prow = cur.fetchone()
                if prow and prow.get("PatientId"):
                    pid = str(prow["PatientId"]).strip()
        except Exception:
            pass
    if not pid and isinstance(cd.get("careContexts"), list):
        for cc_ref in cd["careContexts"]:
            p_cand = str(cc_ref.get("patientReference") or "").strip()
            c_cand = str(cc_ref.get("careContextReference") or "").strip()
            if p_cand and p_cand.isdigit() and c_cand:
                try:
                    with get_db_connection() as conn:
                        cur = conn.cursor()
                        cur.execute(
                            "SELECT PatientId FROM abha_care_contexts WHERE PatientId = %s AND ReferenceNumber = %s LIMIT 1",
                            (p_cand, c_cand),
                        )
                        if cur.fetchone():
                            pid = p_cand
                            break
                except Exception:
                    pass
    if not pid and isinstance(cd.get("careContexts"), list) and cd["careContexts"]:
        first_ref = str(cd["careContexts"][0].get("patientReference") or "").strip()
        if first_ref:
            pid = first_ref

    if not cid and pid:
        saved_hip = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT_PAT}{pid}"])
        if isinstance(saved_hip, dict) and saved_hip.get("consentId"):
            cid = saved_hip["consentId"]
            if not rid and saved_hip.get("requestId"):
                rid = saved_hip["requestId"]

    if not cid and pid:
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT ConsentRequestId, ConsentArtefactIds, AbdmRequestId FROM abha_consent_requests WHERE PatientId = %s ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1",
                    (pid,),
                )
                row = cur.fetchone()
                if row:
                    arts = []
                    if row.get("ConsentArtefactIds"):
                        try:
                            arts = json.loads(row["ConsentArtefactIds"])
                        except Exception:
                            arts = []
                    cid = (arts[0] if arts else None) or row["ConsentRequestId"]
                    if not rid:
                        rid = row["AbdmRequestId"]
        except Exception as e:
            log.warning("Could not resolve consentId for on-notify: %s", e)

    if cid and not rid:
        saved_by_cid = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT}{cid}"])
        if isinstance(saved_by_cid, dict) and saved_by_cid.get("requestId"):
            rid = saved_by_cid["requestId"]

    if not cid:
        if is_inbound_webhook:
            log.warning("[WEBHOOK WARNING] /api/v3/consent/request/hip/notify missing consentId; storing ACK response without failing.")
            return {"success": False, "status": "RECEIVED_MISSING_ID", "message": "Inbound webhook logged (missing consentId)"}
        raise HTTPException(status_code=400, detail={"success": False, "message": "Real consentId is required for hip/on-notify (no random UUID generation)"})

    if not rid and not is_inbound_webhook:
        raise HTTPException(status_code=400, detail={"success": False, "message": f"Real ABDM requestId not found for consentId '{cid}'"})

    abdm_req_id = str(uuid.uuid4())
    ts = now_iso()

    existing_hip = (
        find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT}{cid}"] if cid else [f"{C.PREFIX_HIP_CONSENT_PAT}{pid}"])
        if (cid or pid)
        else None
    )
    existing_hip = existing_hip if isinstance(existing_hip, dict) else {}
    cd_perm = cd.get("permission") if isinstance(cd.get("permission"), dict) else {}
    cd_dr = cd_perm.get("dateRange") if isinstance(cd_perm.get("dateRange"), dict) else existing_hip.get("dateRange")

    hip_id_val = str(((cd.get("hip") or {}).get("id")) or existing_hip.get("hipId") or config.HIP_ID).strip()
    hip_session = {
        "consentId": cid,
        "requestId": rid or existing_hip.get("requestId") or "",
        "patientId": pid or existing_hip.get("patientId") or "",
        "abhaAddress": abha_addr or existing_hip.get("abhaAddress") or "",
        "hipId": hip_id_val,
        "careContexts": cd.get("careContexts") or existing_hip.get("careContexts") or [],
        "hiTypes": cd.get("hiTypes") or existing_hip.get("hiTypes") or [],
        "dateRange": cd_dr or {},
        "created_at": ts,
    }
    save_m1_otp_session(f"{C.PREFIX_HIP_CONSENT}{cid}", hip_session)
    if pid and (cd.get("careContexts") or not find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT_PAT}{pid}"])):
        save_m1_otp_session(f"{C.PREFIX_HIP_CONSENT_PAT}{pid}", hip_session)

    # Upsert dedicated Direction='HIP' tracking row (`hip-<consentId>`)
    notif_crid = _clean_real_id(notif.get("consentRequestId"))
    canon_crid = upsert_hip_consent_row(
        consent_id=cid,
        consent_request_id=notif_crid or None,
        patient_id=pid or hip_session.get("patientId") or "",
        patient_abha_address=abha_addr or hip_session.get("abhaAddress") or "",
        hip_id=hip_id_val,
        hi_types=hip_session.get("hiTypes") or [],
        date_from=str((cd_dr or {}).get("from") or ""),
        date_to=str((cd_dr or {}).get("to") or ""),
        care_contexts=hip_session.get("careContexts") or [],
    )

    gw_status = "ACK_SKIPPED_NO_REQUEST_ID" if not rid else "ACKNOWLEDGED_LOCAL"
    gw_error = None
    if rid:
        payload = {
            "acknowledgement": {
                "status": "OK",
                "consentId": cid
            },
            "response": {
                "requestId": rid
            }
        }
        target_url = config.ABDM_HIP_CONSENT_ON_NOTIFY_URL
        t0 = time.time()
        try:
            resp = await abdm_http_request(
                "POST",
                target_url,
                json=payload,
                headers_builder=lambda: make_headers(abdm_req_id),
                timeout=config.ABDM_SHORT_TIMEOUT,
            )
            dur_ms = int((time.time() - t0) * 1000)
            gw_status = f"HTTP_{resp.status_code}"
            if resp.status_code >= 400:
                gw_error = resp.text[:400]
                log.warning("[HIP ON-NOTIFY] Gateway response HTTP %s: %s", resp.status_code, resp.text)
            else:
                log.info("[HIP ON-NOTIFY] Sent to ABDM Gateway: HTTP %s", resp.status_code)
                if is_inbound_webhook and canon_crid:
                    update_consent_flow_state(
                        canon_crid,
                        C.STEP_HIP_ON_NOTIFY,
                        C.LABEL_HIP_ON_NOTIFY,
                        status=C.STATUS_GRANTED,
                        step_record={
                            "name": C.STEP_HIP_ON_NOTIFY,
                            "label": C.LABEL_HIP_ON_NOTIFY,
                            "status": C.STATUS_COMPLETED,
                            "timestamp": now_iso(),
                            "durationMs": dur_ms,
                        },
                        direction_filter=("HIP",),
                        clear_error=True,
                        allow_from_failed=True,
                    )
        except Exception as exc:
            gw_error = str(exc)
            log.warning("[HIP ON-NOTIFY] Gateway call non-blocking: %s", exc)
    elif is_inbound_webhook:
        log.warning("[WEBHOOK WARNING] /api/v3/consent/request/hip/notify missing requestId header; leaving HIP_ON_NOTIFY pending for Process retry.")

    out_ack = {
        "success": True,
        "status": "ACKNOWLEDGED" if not gw_error else "ACK_PENDING",
        "consentId": cid,
        "consentRequestId": canon_crid,
        "requestId": rid or "",
        "patientId": pid or None,
        "gatewayStatus": gw_status,
        "message": "Consent notification processed" if is_inbound_webhook else "Consent notification acknowledged successfully to ABDM Gateway",
    }
    if gw_error:
        out_ack["gatewayError"] = gw_error
    return out_ack


class HipHealthInfoOnRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentId: str | None = None
    transactionId: str | None = None
    patientId: int | str | None = None
    requestId: str | None = None
    hiRequest: dict | None = None
    response: dict | None = None


@router.post("/api/abdm/hip/health-information/on-request", tags=["HIP Data Transfer"])
@router.post("/api/hiecm/data-flow/v3/health-information/hip/on-request", tags=["HIP Data Transfer"])
@router.post("/api/v3/hip/health-information/request", tags=["HIP Data Transfer"])
async def hip_health_information_on_request(req: HipHealthInfoOnRequest, request: Request = None):
    """
    HIP Flow API 2: HIP Health Information Response (POST /api/hiecm/data-flow/v3/health-information/hip/on-request).
    Acknowledges receipt of data transfer request from ABDM Gateway with sessionStatus: ACKNOWLEDGED.
    Auto-resolves transactionId and requestId from DB/cache if not provided.
    """
    hi_req = req.hiRequest if isinstance(req.hiRequest, dict) else {}
    resp_obj = req.response if isinstance(req.response, dict) else {}
    hdr_req_id = request.headers.get("request-id") if request is not None else None
    is_inbound_webhook = bool(request is not None and request.url.path.rstrip("/").endswith("/hip/health-information/request"))

    tid = _clean_real_id(req.transactionId or hi_req.get("transactionId"))
    rid = _clean_real_id(req.requestId or resp_obj.get("requestId") or hdr_req_id)
    pid = _clean_real_id(req.patientId)
    consent_ref = _clean_real_id(req.consentId or (hi_req.get("consent") or {}).get("id"))

    if not pid and consent_ref:
        hip_cons = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT}{consent_ref}"])
        if isinstance(hip_cons, dict) and hip_cons.get("patientId"):
            pid = str(hip_cons["patientId"]).strip()

    if not tid or not rid:
        tx_found = None
        if tid:
            tx_found = get_health_information_transfer(tid, allow_patient_fallback=False)
        elif consent_ref:
            tx_found = get_health_information_transfer(consent_ref, allow_patient_fallback=False)
        elif pid:
            tx_found = get_health_information_transfer(pid, allow_patient_fallback=True)
        if tx_found:
            tid = tid or tx_found.get("transactionId")
            rid = rid or tx_found.get("requestId")
            consent_ref = consent_ref or _clean_real_id(tx_found.get("consentArtefactId"))

    if not tid and pid and not consent_ref:
        saved_hi = find_m1_otp_session([f"HIP_HI_REQ_PAT:{pid}"])
        if isinstance(saved_hi, dict):
            tid = saved_hi.get("transactionId") or tid
            rid = rid or saved_hi.get("requestId")

    if tid and not rid:
        saved_hi_tid = find_m1_otp_session([f"HIP_HI_REQ:{tid}"])
        if isinstance(saved_hi_tid, dict) and saved_hi_tid.get("requestId"):
            rid = saved_hi_tid["requestId"]

    if not tid:
        if is_inbound_webhook:
            log.warning("[WEBHOOK WARNING] /api/v3/hip/health-information/request missing transactionId; returning ACK without random ID.")
            return {"success": False, "status": "RECEIVED_MISSING_ID", "message": "Inbound HI request logged (missing transactionId)"}
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "Real transactionId from ABDM /hip/health-information/request is required (no random UUID generation)"},
        )

    if not rid and not is_inbound_webhook:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": f"Real ABDM requestId not found for transactionId '{tid}'"},
        )

    abdm_req_id = str(uuid.uuid4())
    ts = now_iso()

    # Persist external HIU keyMaterial and dataPushUrl when sent in hiRequest
    ext_push_url = str(hi_req.get("dataPushUrl") or "").strip()
    ext_km = hi_req.get("keyMaterial") if isinstance(hi_req.get("keyMaterial"), dict) else None
    if ext_km:
        ext_pub = (ext_km.get("dhPublicKey") or {}).get("keyValue")
        ext_nonce = ext_km.get("nonce")
        if ext_pub and ext_nonce:
            _save_hiu_fidelius_keys(tid, pid, {"pub": ext_pub, "nonce": ext_nonce, "patientId": pid})
    if ext_push_url and not get_health_information_transfer(tid, allow_patient_fallback=False):
        dr = hi_req.get("dateRange") if isinstance(hi_req.get("dateRange"), dict) else {}
        save_health_information_transfer(
            transaction_id=tid,
            request_id=rid or "",
            patient_id=pid,
            consent_artefact_id=consent_ref,
            date_from=str(dr.get("from") or ""),
            date_to=str(dr.get("to") or ""),
            status="REQUESTED",
            data_push_url=ext_push_url,
        )
    if consent_ref and tid and hi_req:
        if not get_consent_request(consent_ref, direction_filter=("HIP",)):
            upsert_hip_consent_row(
                consent_id=consent_ref,
                patient_id=pid,
            )
        attach_consent_transaction_id(consent_ref, tid, direction_filter=("HIP",))
        if is_inbound_webhook:
            update_consent_flow_state(
                consent_ref,
                C.STEP_HIP_HI_REQUESTED,
                C.LABEL_HIP_HI_REQUESTED,
                status=C.STATUS_GRANTED,
                transaction_id=tid,
                step_record={
                    "name": C.STEP_HIP_HI_REQUESTED,
                    "label": C.LABEL_HIP_HI_REQUESTED,
                    "status": C.STATUS_COMPLETED,
                    "timestamp": ts,
                    "durationMs": 0,
                },
                direction_filter=("HIP",),
                clear_error=True,
                allow_from_failed=True,
            )

    hi_session = {"transactionId": tid, "requestId": rid or "", "patientId": pid, "created_at": ts}
    save_m1_otp_session(f"HIP_HI_REQ:{tid}", hi_session)
    if pid:
        save_m1_otp_session(f"HIP_HI_REQ_PAT:{pid}", hi_session)

    gw_status = "ACK_SKIPPED_NO_REQUEST_ID" if not rid else "ACKNOWLEDGED_LOCAL"
    gw_error = None
    if rid:
        payload = {
            "hiRequest": {
                "transactionId": tid,
                "sessionStatus": "ACKNOWLEDGED"
            },
            "response": {
                "requestId": rid
            }
        }
        target_url = config.ABDM_HIP_HI_ON_REQUEST_URL
        t0 = time.time()
        try:
            resp = await abdm_http_request(
                "POST",
                target_url,
                json=payload,
                headers_builder=lambda: make_headers(abdm_req_id),
                timeout=config.ABDM_SHORT_TIMEOUT,
            )
            dur_ms = int((time.time() - t0) * 1000)
            gw_status = f"HTTP_{resp.status_code}"
            if resp.status_code >= 400:
                gw_error = resp.text[:400]
                e_code, e_msg = extract_error_details(gw_error, gw_status)
                save_transfer_error(tid, "ABDM_ERROR", e_code, e_msg, status=None)
                log.warning("[HIP ON-REQUEST] Gateway response HTTP %s: %s", resp.status_code, resp.text)
            else:
                log.info("[HIP ON-REQUEST] Sent to ABDM Gateway: HTTP %s", resp.status_code)
                if is_inbound_webhook and (consent_ref or tid):
                    update_consent_flow_state(
                        consent_ref or tid,
                        C.STEP_HIP_ON_REQUEST,
                        C.LABEL_HIP_ON_REQUEST,
                        status=C.STATUS_GRANTED,
                        transaction_id=tid,
                        step_record={
                            "name": C.STEP_HIP_ON_REQUEST,
                            "label": C.LABEL_HIP_ON_REQUEST,
                            "status": C.STATUS_COMPLETED,
                            "timestamp": now_iso(),
                            "durationMs": dur_ms,
                        },
                        direction_filter=("HIP",),
                        clear_error=True,
                        allow_from_failed=True,
                    )
        except Exception as exc:
            gw_error = str(exc)
            save_transfer_error(tid, "TECHNICAL_ERROR", "GATEWAY_UNREACHABLE", str(exc), status=None)
            log.warning("[HIP ON-REQUEST] Gateway call non-blocking: %s", exc)
    elif is_inbound_webhook:
        log.warning("[WEBHOOK WARNING] /api/v3/hip/health-information/request missing requestId; leaving HIP_ON_REQUEST pending for Process retry.")

    out_req = {
        "success": True,
        "status": "ACKNOWLEDGED" if not gw_error else "ACK_PENDING",
        "transactionId": tid,
        "requestId": rid or "",
        "gatewayStatus": gw_status,
        "message": "Health information request processed" if is_inbound_webhook else "Health information request acknowledged successfully to ABDM Gateway",
    }
    if gw_error:
        out_req["gatewayError"] = gw_error
    return out_req


class CallingDataPushUrlRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    consentId: str | None = None
    transactionId: str | None = None
    dataPushUrl: str | None = None
    records: list[dict] | None = None
    entries: list[dict] | None = None
    keyMaterial: dict | None = None


@router.post("/api/abdm/hip/data/push-send", tags=["HIP Data Transfer"])
async def calling_data_push_url(req: CallingDataPushUrlRequest, request: Request = None):
    """
    HIP Flow API 3: Calling Data push URL.
    Encrypted health data transfer from HIP directly to the HIU dataPushUrl.
    Packages FHIR bundles, performs Fidelius Curve25519 ECDH + AES-GCM encryption,
    and HTTP POSTs the payload to dataPushUrl.
    """
    pid = _clean_real_id(req.patientId)
    cid = _clean_real_id(req.consentId)
    tid = _clean_real_id(req.transactionId)

    # Use unified executor (letting it fall back to tx_data.dataPushUrl when req.dataPushUrl is omitted)
    hip_req = HipDataTransferRequest(
        patientId=pid or None,
        consentId=cid or None,
        transactionId=tid or None,
        dataPushUrl=_clean_real_id(req.dataPushUrl) or None,
        records=req.records
    )
    result = await hip_transfer_health_data(hip_req, request=request)
    result["endpointCalled"] = "Calling Data push URL"
    return result


class HipDataFlowNotificationRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentId: str | None = None
    transactionId: str | None = None
    patientId: int | str | None = None
    notification: dict | None = None


@router.post("/api/abdm/hip/health-information/notify", tags=["HIP Data Transfer"])
@router.post("/api/hiecm/data-flow/v3/health-information/notify", tags=["HIP Data Transfer"])
async def hip_data_flow_notification(req: HipDataFlowNotificationRequest):
    """
    HIP Flow API 4: HIP Data Flow Notification Request (POST /api/hiecm/data-flow/v3/health-information/notify).
    Notifies ABDM Gateway that data transfer has been completed with status: TRANSFERRED / DELIVERED.
    """
    pid = _clean_real_id(req.patientId)
    cid = _clean_real_id(req.consentId or (req.notification.get("consentId") if isinstance(req.notification, dict) else None))
    tid = _clean_real_id(req.transactionId or (req.notification.get("transactionId") if isinstance(req.notification, dict) else None))

    if not tid and not cid and not pid:
        raise HTTPException(status_code=400, detail={"success": False, "message": "transactionId, consentId, or patientId is required"})

    if not tid or not cid:
        tx_found = None
        if tid:
            tx_found = get_health_information_transfer(tid, allow_patient_fallback=False)
        elif cid:
            tx_found = get_health_information_transfer(cid, allow_patient_fallback=False)
        elif pid:
            tx_found = get_health_information_transfer(pid, allow_patient_fallback=True)
        if tx_found:
            tid = tid or tx_found.get("transactionId")
            cid = cid or tx_found.get("consentArtefactId")
    if not cid and pid:
        saved_hip = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT_PAT}{pid}"])
        if isinstance(saved_hip, dict) and saved_hip.get("consentId"):
            cid = saved_hip["consentId"]

    if not cid or not tid:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "Real consentId and transactionId are required for hip/health-information/notify (no random UUID generation)"},
        )
    hip_id = config.HIP_ID
    abdm_req_id = str(uuid.uuid4())
    ts = now_iso()

    # Update DB & cache status to COMPLETED for this specific transaction only
    update_health_information_transfer_status(tid, C.STATUS_COMPLETED)

    # Resolve statusResponses dynamically from request or transferred records/care contexts
    notif_in = req.notification if isinstance(req.notification, dict) else {}
    status_responses = (
        (notif_in.get("statusNotification") or {}).get("statusResponses")
        if isinstance(notif_in.get("statusNotification"), dict)
        else None
    ) or notif_in.get("statusResponses")
    if not status_responses:
        status_responses = []
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute("SELECT RecordId, DataJson FROM abha_health_records WHERE TransactionId = %s", (tid,))
                for rec_row in cur.fetchall():
                    cc_ref = rec_row["RecordId"]
                    try:
                        dj = json.loads(rec_row.get("DataJson") or "{}")
                        if isinstance(dj, dict) and dj.get("careContextReference"):
                            cc_ref = dj["careContextReference"]
                    except Exception:
                        pass
                    status_responses.append({
                        "careContextReference": cc_ref,
                        "hiStatus": "DELIVERED",
                        "description": "Data delivered successfully",
                    })
                if not status_responses and cid:
                    c_sess = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT}{cid}"])
                    c_ccs = c_sess.get("careContexts") if isinstance(c_sess, dict) else None
                    if isinstance(c_ccs, list):
                        for cc_item in c_ccs:
                            if isinstance(cc_item, dict) and cc_item.get("careContextReference"):
                                status_responses.append({
                                    "careContextReference": str(cc_item["careContextReference"]).strip(),
                                    "hiStatus": "DELIVERED",
                                    "description": "Data delivered successfully",
                                })
                if not status_responses and pid:
                    cur.execute("SELECT ReferenceNumber FROM abha_care_contexts WHERE PatientId = %s", (pid,))
                    for cc_row in cur.fetchall():
                        status_responses.append({
                            "careContextReference": cc_row["ReferenceNumber"],
                            "hiStatus": "DELIVERED",
                            "description": "Data delivered successfully",
                        })
        except Exception:
            pass

    payload = {
        "notification": {
            "consentId": cid,
            "transactionId": tid,
            "doneAt": ts,
            "notifier": {
                "type": "HIP",
                "id": hip_id
            },
            "statusNotification": {
                "sessionStatus": "TRANSFERRED",
                "hipId": hip_id,
                "statusResponses": status_responses,
            },
        }
    }

    target_url = config.ABDM_HIP_HI_NOTIFY_URL
    gw_status = "NOTIFIED_LOCAL"
    gw_error = None
    try:
        resp = await abdm_http_request(
            "POST",
            target_url,
            json=payload,
            headers_builder=lambda: make_headers(abdm_req_id),
            timeout=config.ABDM_SHORT_TIMEOUT,
        )
        gw_status = f"HTTP_{resp.status_code}"
        if resp.status_code >= 400:
            gw_error = resp.text[:400]
            e_code, e_msg = extract_error_details(gw_error, gw_status)
            save_transfer_error(tid, "ABDM_ERROR", e_code, e_msg, status="FAILED")
            log.warning("[HIP NOTIFY] Gateway response HTTP %s: %s", resp.status_code, resp.text)
        else:
            log.info("[HIP NOTIFY] Sent to ABDM Gateway: HTTP %s", resp.status_code)
    except Exception as exc:
        gw_error = str(exc)
        save_transfer_error(tid, "TECHNICAL_ERROR", "GATEWAY_UNREACHABLE", gw_error, status="FAILED")
        log.warning("[HIP NOTIFY] Gateway call error: %s", exc)

    if gw_error:
        return {
            "success": False,
            "status": "FAILED",
            "transactionId": tid,
            "consentId": cid,
            "gatewayStatus": gw_status,
            "gatewayError": gw_error,
            "message": f"HIP data flow notification failed ({gw_status}): {gw_error}",
        }

    return {
        "success": True,
        "status": "TRANSFERRED",
        "transactionId": tid,
        "consentId": cid,
        "gatewayStatus": gw_status,
        "message": "HIP data flow notification sent successfully to ABDM Gateway"
    }


class HipTransferExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patientId: int | str | None = None
    consentId: str | None = None
    transactionId: str | None = None


@router.get("/api/abdm/hip/requests", tags=["HIP Data Transfer"])
async def list_hip_transfer_requests(patientId: str | None = None):
    """
    Single-screen HIP Data Transfer feed for ProDoc HMIS:
    Lists active HIP consents & data transfer requests with patient info, consented careContexts, hiTypes, and status.
    """
    pid_filter = _clean_real_id(patientId)
    items_by_key: dict[str, dict] = {}
    patient_names: dict[str, dict] = {}

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT PatientId, PatientName, ABHAAddress, ABHANumber FROM abha_patient_mapping")
            for p in cur.fetchall():
                p_id = str(p.get("PatientId") or "").strip()
                if p_id:
                    patient_names[p_id] = {
                        "name": p.get("PatientName") or "",
                        "abhaAddress": p.get("ABHAAddress") or "",
                        "abhaNumber": p.get("ABHANumber") or "",
                    }

            # 1. Load consent sessions stored when ABDM called /api/v3/consent/request/hip/notify
            consents_by_cid: dict[str, dict] = {}
            cur.execute("SELECT SessionKey, DataJson, CreatedDate FROM abha_otp_sessions WHERE SessionKey LIKE %s ORDER BY CreatedDate DESC LIMIT 100", ("HIP_CONSENT:%",))
            for row in cur.fetchall():
                try:
                    data = json.loads(row.get("DataJson") or "{}")
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                cid = str(data.get("consentId") or "").strip()
                if cid:
                    consents_by_cid[cid] = data

            # 2. Load health information transfers (created on /api/v3/hip/health-information/request or push)
            if pid_filter:
                cur.execute("""
                    SELECT TransactionId, RequestId, PatientId, ConsentArtefactId, DateFrom, DateTo,
                           DataPushUrl, Status, RecordCount, ReceivedAt, ErrorMessage, CreatedDate, UpdatedDate
                    FROM abha_health_information_transfers
                    WHERE PatientId = %s
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 50
                """, (pid_filter,))
            else:
                cur.execute("""
                    SELECT TransactionId, RequestId, PatientId, ConsentArtefactId, DateFrom, DateTo,
                           DataPushUrl, Status, RecordCount, ReceivedAt, ErrorMessage, CreatedDate, UpdatedDate
                    FROM abha_health_information_transfers
                    ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 50
                """)
            for tr in cur.fetchall():
                tid = str(tr.get("TransactionId") or "").strip()
                p_id = str(tr.get("PatientId") or "").strip()
                cid = str(tr.get("ConsentArtefactId") or "").strip()
                csess = consents_by_cid.get(cid, {})
                if not p_id and csess.get("patientId"):
                    p_id = str(csess["patientId"]).strip()
                pmeta = patient_names.get(p_id, {})
                ccs = csess.get("careContexts") or []
                cc_refs = [c.get("careContextReference") for c in ccs if isinstance(c, dict) and c.get("careContextReference")]
                key = tid or cid or p_id
                items_by_key[key] = {
                    "key": key,
                    "patientId": to_patient_id_num(p_id) if p_id else "",
                    "patientName": pmeta.get("name") or (f"Patient {p_id}" if p_id else "-"),
                    "abhaAddress": csess.get("abhaAddress") or pmeta.get("abhaAddress") or "",
                    "consentId": cid,
                    "transactionId": tid,
                    "hiTypes": csess.get("hiTypes") or [],
                    "careContexts": cc_refs,
                    "dateRange": {"from": tr.get("DateFrom") or "", "to": tr.get("DateTo") or ""},
                    "dataPushUrl": tr.get("DataPushUrl") or "",
                    "status": tr.get("Status") or "REQUESTED",
                    "recordCount": tr.get("RecordCount") or 0,
                    "errorMessage": tr.get("ErrorMessage") or "",
                    "updatedAt": tr.get("UpdatedDate") or tr.get("CreatedDate") or "",
                }

            # 3. Also include granted HIP consents whose HI data-request hasn't arrived yet
            for cid, csess in consents_by_cid.items():
                p_id = str(csess.get("patientId") or "").strip()
                if pid_filter and p_id != pid_filter:
                    continue
                if any(it.get("consentId") == cid for it in items_by_key.values()):
                    continue
                pmeta = patient_names.get(p_id, {})
                ccs = csess.get("careContexts") or []
                cc_refs = [c.get("careContextReference") for c in ccs if isinstance(c, dict) and c.get("careContextReference")]
                dr = csess.get("dateRange") if isinstance(csess.get("dateRange"), dict) else {}
                items_by_key[cid] = {
                    "key": cid,
                    "patientId": to_patient_id_num(p_id) if p_id else "",
                    "patientName": pmeta.get("name") or (f"Patient {p_id}" if p_id else "-"),
                    "abhaAddress": csess.get("abhaAddress") or pmeta.get("abhaAddress") or "",
                    "consentId": cid,
                    "transactionId": "",
                    "hiTypes": csess.get("hiTypes") or [],
                    "careContexts": cc_refs,
                    "dateRange": {"from": dr.get("from") or "", "to": dr.get("to") or ""},
                    "dataPushUrl": "",
                    "status": "CONSENT_GRANTED",
                    "recordCount": len(cc_refs),
                    "errorMessage": "",
                    "updatedAt": csess.get("created_at") or "",
                }
    except Exception as exc:
        log.warning("Could not list HIP transfer requests: %s", exc)

    items = sorted(items_by_key.values(), key=lambda x: str(x.get("updatedAt") or ""), reverse=True)
    return {"success": True, "count": len(items), "requests": items}


class HiuAutoFlowRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentRequestId: str | None = None
    patientId: int | str | None = None
    consentArtefactId: str | None = None
    forceRetry: bool = False


class HipProcessFlowRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentRequestId: str | None = None
    consentId: str | None = None
    patientId: int | str | None = None
    transactionId: str | None = None
    forceRetry: bool = False


class HiuViewFlowRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    consentRequestId: str | None = None
    patientId: int | str | None = None
    transactionId: str | None = None


@router.post("/api/abdm/hiu/flow/auto", tags=["ABDM Orchestrator Flows"])
async def hiu_flow_auto_endpoint(req: HiuAutoFlowRequest):
    """A1 Orchestrator: consent/status -> consent/artefact -> health-information/request."""
    from abdm_flows import run_hiu_auto_flow
    return await run_hiu_auto_flow(
        consent_request_id=_clean_real_id(req.consentRequestId) or None,
        patient_id=_clean_real_id(req.patientId) or None,
        consent_artefact_id=_clean_real_id(req.consentArtefactId) or None,
        force_retry=bool(req.forceRetry),
    )


@router.post("/api/abdm/hip/flow/process", tags=["ABDM Orchestrator Flows"])
async def hip_flow_process_endpoint(req: HipProcessFlowRequest, request: Request):
    """A2 Orchestrator (Inbox Process button): hip/on-notify -> hip/on-request -> push-send -> hip/notify."""
    from abdm_flows import run_hip_process_flow
    return await run_hip_process_flow(
        consent_request_id=_clean_real_id(req.consentRequestId) or None,
        consent_id=_clean_real_id(req.consentId) or None,
        patient_id=_clean_real_id(req.patientId) or None,
        transaction_id=_clean_real_id(req.transactionId) or None,
        request=request,
        force_retry=bool(req.forceRetry),
        strict_gateway_ack=True,
    )


@router.post("/api/abdm/hiu/flow/view", tags=["ABDM Orchestrator Flows"])
async def hiu_flow_view_endpoint(req: HiuViewFlowRequest):
    """A3 Orchestrator (Inbox VIEW button): health-information/status -> patients/records."""
    from abdm_flows import run_hiu_view_flow
    return await run_hiu_view_flow(
        consent_request_id=_clean_real_id(req.consentRequestId) or None,
        patient_id=_clean_real_id(req.patientId) or None,
        transaction_id=_clean_real_id(req.transactionId) or None,
    )


@router.post("/api/abdm/hip/transfer/execute", tags=["HIP Data Transfer"])
async def execute_hip_transfer_one_click(req: HipTransferExecuteRequest, request: Request):
    """
    Single-screen 1-click HIP Data Transfer workflow:
    Delegates to abdm_flows.run_hip_process_flow() (on-notify -> on-request -> push-send -> notify)
    while preserving the exact /hip-transfer console response shape.
    """
    from abdm_flows import run_hip_process_flow

    pid = _clean_real_id(req.patientId)
    cid = _clean_real_id(req.consentId)
    tid = _clean_real_id(req.transactionId)
    if not pid and not tid and not cid:
        raise HTTPException(status_code=400, detail={"success": False, "message": "patientId, consentId, or transactionId is required"})

    flow_res = await run_hip_process_flow(
        consent_id=cid or None,
        patient_id=pid or None,
        transaction_id=tid or None,
        request=request,
        force_retry=True,
        strict_gateway_ack=False,
    )
    raw_steps = flow_res.get("rawSteps") or {}
    res_notify_1 = raw_steps.get("onNotify") or {}
    res_on_req = raw_steps.get("onRequest") or {}
    res_push = raw_steps.get("pushSend") or {}
    res_notify_done = raw_steps.get("notify") or {}

    resolved_pid = flow_res.get("patientId") or pid
    resolved_cid = flow_res.get("consentId") or cid
    resolved_tid = flow_res.get("transactionId") or tid

    if flow_res.get("failedStep") == C.STEP_HIP_DATA_PUSHED or (res_push and not res_push.get("success", True)):
        return {
            "success": False,
            "status": res_push.get("status") or "FAILED",
            "patientId": to_patient_id_num(resolved_pid) if resolved_pid else None,
            "consentId": resolved_cid,
            "transactionId": resolved_tid,
            "recordsPushed": res_push.get("recordsPushed", 0),
            "deliveryStatus": res_push.get("deliveryStatus"),
            "steps": {
                "onNotify": res_notify_1,
                "onRequest": res_on_req,
                "pushSend": res_push,
            },
            "consentRequestId": flow_res.get("consentRequestId"),
            "overallStatus": "FAILED",
            "message": res_push.get("message") or flow_res.get("message") or "Encrypted health data push failed.",
        }

    all_ok = bool(flow_res.get("success")) and bool(res_notify_done.get("success", True))
    return {
        "success": all_ok,
        "status": res_notify_done.get("status") or ("TRANSFERRED" if all_ok else "FAILED"),
        "patientId": to_patient_id_num(resolved_pid) if resolved_pid else None,
        "consentId": resolved_cid,
        "transactionId": resolved_tid,
        "recordsPushed": flow_res.get("recordsPushed", res_push.get("recordsPushed", 0)),
        "deliveryStatus": flow_res.get("deliveryStatus", res_push.get("deliveryStatus")),
        "gatewayStatus": flow_res.get("gatewayStatus") or res_notify_done.get("gatewayStatus"),
        "steps": {
            "onNotify": res_notify_1,
            "onRequest": res_on_req,
            "pushSend": res_push,
            "notify": res_notify_done,
        },
        "consentRequestId": flow_res.get("consentRequestId"),
        "flowStatus": flow_res.get("flowStatus"),
        "overallStatus": flow_res.get("overallStatus"),
        "message": flow_res.get("message") or (
            f"Transferred {res_push.get('recordsPushed', 0)} consented encrypted FHIR record(s) and notified ABDM Gateway."
            if all_ok
            else res_notify_done.get("message") or "Transfer pushed, but ABDM Gateway notification failed."
        ),
    }


# ==============================================================================
# Milestone 1 (M1) Endpoints - ProDoc APIs 1 to 7
# ==============================================================================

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


@router.post("/api/abdm/patients/mobile/send-otp", tags=["ProDoc API 2"])
async def send_communication_mobile_otp(request: Request):
    """CRT_ABHA_108 / 109: Check Aadhaar mobile match or send OTP to verify communication mobile."""
    body = await request.json()
    return await abha_service.enrol_mobile_request_otp(body if isinstance(body, dict) else {})


@router.post("/api/abdm/patients/mobile/verify-otp", tags=["ProDoc API 2"])
async def verify_communication_mobile_otp(request: Request):
    """CRT_ABHA_109: Verify communication mobile OTP via ABDM."""
    body = await request.json()
    return await abha_service.enrol_mobile_verify_otp(body if isinstance(body, dict) else {})


@router.get("/api/abdm/patients/abha-suggestions", tags=["ProDoc API 2"])
@router.post("/api/abdm/patients/abha-suggestions", tags=["ProDoc API 2"])
async def get_abha_address_suggestions(request: Request, transactionId: str | None = None, patientId: str | None = None):
    """CRT_ABHA_112: Fetch suggested ABHA addresses from ABDM."""
    body = {}
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
    if not isinstance(body, dict):
        body = {}
    if transactionId and not body.get("transactionId"):
        body["transactionId"] = transactionId
    if patientId and not body.get("patientId"):
        body["patientId"] = patientId
    return await abha_service.enrol_abha_suggestions(body)


@router.post("/api/abdm/patients/abha-address", tags=["ProDoc API 2"])
async def create_custom_abha_address(request: Request):
    """CRT_ABHA_112: Validate naming policy and create ABHA address."""
    body = await request.json()
    return await abha_service.enrol_create_abha_address(body if isinstance(body, dict) else {})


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


@router.post("/api/abdm/patients/card", tags=["ProDoc API 6"])
@router.post("/api/abdm/patients/abha-card", tags=["ProDoc API 6"])
@router.post("/api/abdm/abha/card", tags=["ProDoc API 6"])
async def get_patient_abha_card_post(req: PatientAbhaCardRequest):
    """ProDoc API 6: Get ABHA Card (POST with JSON body)."""
    pid = req.patientId or req.regNo or ""
    return await abha_service.get_patient_card(pid, fmt=req.format or "PDF")


@router.post("/api/abdm/patients/{patientId}/card", tags=["ProDoc API 6"])
@router.get("/api/abdm/patients/{patientId}/card", tags=["ProDoc API 6"])
@router.post("/api/abdm/patients/{patientId}/abha-card", tags=["ProDoc API 6"])
@router.get("/api/abdm/patients/{patientId}/abha-card", tags=["ProDoc API 6"])
async def get_patient_abha_card_by_path(patientId: str, format: str = "PDF"):
    """ProDoc API 6: Get ABHA Card with patientId in URL path."""
    return await abha_service.get_patient_card(patientId, fmt=format)


@router.post("/api/abdm/patients/qr", tags=["ProDoc API 7"])
@router.post("/api/abdm/patients/abha-qr", tags=["ProDoc API 7"])
@router.post("/api/abdm/abha/qr", tags=["ProDoc API 7"])
async def get_patient_abha_qr_post(req: PatientAbhaQrRequest):
    """ProDoc API 7: Get ABHA QR Code (POST with JSON body)."""
    pid = req.patientId or req.regNo or ""
    return await abha_service.get_patient_qr(pid)


@router.post("/api/abdm/patients/{patientId}/qr", tags=["ProDoc API 7"])
@router.get("/api/abdm/patients/{patientId}/qr", tags=["ProDoc API 7"])
@router.post("/api/abdm/patients/{patientId}/abha-qr", tags=["ProDoc API 7"])
@router.get("/api/abdm/patients/{patientId}/abha-qr", tags=["ProDoc API 7"])
async def get_patient_abha_qr_by_path(patientId: str):
    """ProDoc API 7: Get ABHA QR Code with patientId in URL path."""
    return await abha_service.get_patient_qr(patientId)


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


@router.get("/api/abdm/register-patient/status", tags=["ProDoc OPD ABHA"])
@router.get("/api/abdm/abha/status", tags=["ProDoc OPD ABHA"])
async def prodoc_register_patient_status():
    """
    Check all active ABHA Registration transactions (transactionId, mobile, status, and linked patients).
    """
    from store import m1_otp_txns, m1_verifications
    return {
        "otp_transactions": m1_otp_txns,
        "active_verifications": m1_verifications,
        "linked_patients": load_all_m1_linked(),
    }


@router.post("/api/abdm/scan-share/generate-qr", tags=["ProDoc M1 Scan & Share"])
async def generate_scan_share_qr(req: GenerateScanShareQrRequest):
    """
    ProDoc M1 Scan & Share: Generate Facility Counter QR code.
    Generates QR Code containing facility and counter metadata for ABHA PHR app scanning.
    """
    target_hip = req.hipId or config.HIP_ID
    counter = req.counterId or config.DEFAULT_COUNTER_ID
    facility = req.facilityName or config.FACILITY_NAME

    qr_payload = {
        "hipId": target_hip,
        "counterId": counter,
        "facilityName": facility,
        "intent": "ABDM_FACILITY_REGISTRATION",
    }
    payload_str = json.dumps(qr_payload)

    qr_base64 = ""
    try:
        import qrcode
        import io
        import base64
        qr = qrcode.QRCode(version=1, box_size=10, border=4)
        qr.add_data(payload_str)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf)
        qr_base64 = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception as e:
        log.warning("Could not render QR code image: %s", e)

    return {
        "success": True,
        "hipId": target_hip,
        "counterId": counter,
        "facilityName": facility,
        "qrCodeString": payload_str,
        "qrCodeBase64": qr_base64,
        "message": "Scan & Share Facility Counter QR code generated successfully",
    }


@router.post("/api/abdm/scan-share/process-token", tags=["ProDoc M1 Scan & Share"])
async def process_scan_share_token(req: ProcessScanShareTokenRequest):
    """
    ProDoc M1 Scan & Share: Process Counter Token (SHARE_PATIENT_PROFILE_701/702).
    Counter clerk enters tokenNumber to look up the shared patient profile and register patient in HMIS.
    """
    token_str = str(req.tokenNumber or "").strip()
    pid = str(req.patientId or "").strip()
    target_hip = req.hipId or config.HIP_ID
    counter = req.counterId or config.DEFAULT_COUNTER_ID

    from store import get_m1_linked, get_m1_profile, save_m1_linked

    # Look up patient details from DB / cache by patientId or tokenNumber
    patient_info = (get_m1_linked(pid) or get_m1_profile(pid)) if pid else {}
    if not patient_info and token_str:
        for k, v in load_all_m1_linked().items():
            if isinstance(v, dict) and str(v.get("tokenNumber", "")).strip() == token_str:
                patient_info = v
                if not pid:
                    pid = str(v.get("patientId") or k)
                break

    if not pid and not patient_info:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "patientId or a valid Scan & Share tokenNumber is required"},
        )

    abha_num = patient_info.get("ABHANumber") or patient_info.get("abhaNumber") or ""
    abha_addr = patient_info.get("ABHAAddress") or patient_info.get("abhaAddress") or ""
    name = patient_info.get("name") or patient_info.get("patientName") or ""
    gender = patient_info.get("gender") or ""
    dob = patient_info.get("dob") or ""
    mobile = patient_info.get("mobile") or ""

    # Persist registration to DB
    try:
        save_m1_linked(pid, {
            "patientId": pid,
            "regNo": pid,
            "ABHANumber": abha_num,
            "ABHAAddress": abha_addr,
            "name": name,
            "gender": gender,
            "dob": dob,
            "mobile": mobile,
            "tokenNumber": token_str,
            "hipId": target_hip,
            "status": "REGISTERED",
            "linked_at": now_iso(),
        })
    except Exception as e:
        log.warning("Could not update linked patient: %s", e)

    return {
        "success": True,
        "status": "REGISTERED",
        "tokenNumber": token_str,
        "patientId": pid,
        "hipId": target_hip,
        "counterId": counter,
        "patient": {
            "patientId": pid,
            "name": name,
            "gender": gender,
            "dob": dob,
            "mobile": mobile,
            "ABHANumber": abha_num,
            "ABHAAddress": abha_addr,
            "status": "VERIFIED",
        },
        "message": f"Token {token_str} processed successfully. Patient {pid} registered via Scan & Share.",
    }


@router.post("/v1.0/patients/profile/share", tags=["ProDoc M1 Scan & Share"])
@router.post("/api/v3/hip/patient/share", tags=["ProDoc M1 Scan & Share"])
async def handle_patient_profile_share(request: Request):
    """
    ProDoc M1 Scan & Share: Patient profile shared at counter (NHA case SHARE_PATIENT_PROFILE_701/702).
    Receives shared patient profile from ABHA app, saves/updates patient in DB, issues queue token,
    and sends async POST /api/hiecm/patient-share/v3/on-share acknowledgement back to ABDM Gateway.
    """
    body = await request.json()
    profile = body.get("profile", {}).get("patient", {}) or body.get("patient", {}) or body
    abha_num = profile.get("abhaNumber") or profile.get("ABHANumber") or ""
    abha_addr = profile.get("abhaAddress") or profile.get("ABHAAddress") or ""
    name = profile.get("name") or ""
    gender = profile.get("gender") or ""
    dob = profile.get("dob") or ""
    mobile = profile.get("mobile") or ""
    incoming_req_id = str(request.headers.get("request-id") or body.get("requestId") or "").strip()
    hip_hdr = str(request.headers.get("x-hip-id") or config.HIP_ID or "").strip()
    meta_obj = body.get("metaData") if isinstance(body.get("metaData"), dict) else {}
    counter_ctx = str(meta_obj.get("context") or body.get("context") or config.DEFAULT_COUNTER_ID or "REG-01").strip()

    # Reuse existing PatientId if ABHA Number/Address or (Name+Mobile+Gender) matches DB (SHARE_PATIENT_PROFILE_702)
    pid = ""
    token_num = ""
    prev_abha_num = ""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            clauses = []
            params = []
            if abha_addr.strip():
                clauses.append("LOWER(ABHAAddress) = %s")
                params.append(abha_addr.strip().lower())
            if abha_num.strip():
                clauses.append("ABHANumber = %s")
                params.append(abha_num.strip())
            if clauses:
                cur.execute(
                    f"SELECT PatientId, ABHANumber FROM abha_patient_mapping WHERE {' OR '.join(clauses)} ORDER BY UpdatedDate DESC LIMIT 1",
                    tuple(params),
                )
                prow = cur.fetchone()
                if prow and prow.get("PatientId"):
                    pid = str(prow["PatientId"]).strip()
                    prev_abha_num = str(prow.get("ABHANumber") or "").strip()
            if not pid and name and mobile:
                cur.execute(
                    "SELECT PatientId, ABHANumber FROM abha_patient_mapping WHERE LOWER(PatientName) = %s AND Mobile = %s AND UPPER(Gender) = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (str(name).strip().lower(), str(mobile).strip(), str(gender).strip().upper()),
                )
                prow2 = cur.fetchone()
                if prow2 and prow2.get("PatientId"):
                    pid = str(prow2["PatientId"]).strip()
                    prev_abha_num = str(prow2.get("ABHANumber") or "").strip()
            cur.execute("SELECT COUNT(*) AS cnt FROM abha_patient_mapping WHERE Status = 'REGISTERED_BY_SCAN_SHARE'")
            crow = cur.fetchone()
            seq = (int(crow["cnt"] if isinstance(crow, dict) else crow[0]) if crow else 0) + 1
            token_num = str(100 + (seq % 900))
    except Exception:
        pass
    if not token_num:
        token_num = str(int(uuid.uuid4().hex[:3], 16) % 900 + 100)
    if not pid:
        pid = f"SS-{uuid.uuid4().hex[:6].upper()}"

    # Save to local MySQL
    try:
        from store import save_m1_linked
        save_m1_linked(pid, {
            "patientId": pid,
            "regNo": pid,
            "ABHANumber": abha_num or prev_abha_num,
            "ABHAAddress": abha_addr,
            "name": name,
            "gender": gender,
            "dob": dob,
            "mobile": mobile,
            "tokenNumber": token_num,
            "counterContext": counter_ctx,
            "status": "REGISTERED_BY_SCAN_SHARE",
            "linked_at": now_iso(),
        })
    except Exception as e:
        log.warning("Could not save scan-share patient: %s", e)

    on_share_status = "SKIPPED_NO_REQUEST_ID"
    on_share_error = ""
    if incoming_req_id:
        on_share_payload = {
            "acknowledgement": {
                "status": "SUCCESS",
                "abhaAddress": abha_addr,
                "profile": {
                    "context": counter_ctx,
                    "tokenNumber": token_num,
                    "expiry": 3600,
                },
            },
            "response": {
                "requestId": incoming_req_id,
            },
        }
        try:
            on_resp = await abdm_http_request(
                "POST",
                config.ABDM_PATIENT_ON_SHARE_URL,
                json=on_share_payload,
                headers_builder=lambda: make_headers(str(uuid.uuid4()), with_hip=True, hip_id=hip_hdr),
                timeout=min(config.HTTP_TIMEOUT, config.ABDM_SHORT_TIMEOUT),
            )
            on_share_status = f"HTTP_{on_resp.status_code}"
            if on_resp.status_code >= 400:
                on_share_error = on_resp.text[:300]
                log.warning("[SCAN-SHARE] ABDM on-share returned HTTP %s: %s", on_resp.status_code, on_share_error)
            else:
                log.info("[SCAN-SHARE] Sent ABDM on-share ACK (HTTP %s) for requestId=%s token=%s", on_resp.status_code, incoming_req_id, token_num)
        except Exception as e_os:
            on_share_status = "FAILED"
            on_share_error = str(e_os)
            log.warning("[SCAN-SHARE] Could not deliver ABDM on-share callback: %s", e_os)

    return {
        "acknowledgement": {
            "status": "SUCCESS",
            "profile": {
                "context": counter_ctx,
                "tokenNumber": token_num,
                "expiry": 3600,
                "patientId": pid,
            }
        },
        "success": True,
        "tokenNumber": token_num,
        "patientId": pid,
        "counterContext": counter_ctx,
        "onShareStatus": on_share_status,
        "onShareError": on_share_error or None,
        "message": f"Patient registered via Scan & Share. Issued Queue Token: {token_num}",
    }


@router.get("/api/abdm/crypto/debug", tags=["Debug"])
async def debug_crypto_endpoints():
    import uuid
    from datetime import datetime, timezone
    import crypto_abdm

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    results = {
        "current_key_source": crypto_abdm.get_key_source(),
        "endpoints": {}
    }

    # Probe 1: ABHA Cert URL
    try:
        r1 = await abdm_http_request(
            "GET",
            config.ABHA_CERT_URL,
            headers_builder=lambda: {"REQUEST-ID": str(uuid.uuid4()), "TIMESTAMP": now_iso},
            timeout=config.ABDM_SHORT_TIMEOUT,
        )
        results["endpoints"]["abha_cert_url"] = {
            "url": config.ABHA_CERT_URL,
            "status": r1.status_code,
            "body_preview": r1.text[:500]
        }
    except Exception as exc:
        results["endpoints"]["abha_cert_url"] = {"url": config.ABHA_CERT_URL, "error": str(exc)}

    # Probe 2: Gateway certs URL
    gateway_url = config.ABDM_GATEWAY_CERTS_URL
    try:
        headers = {
            "REQUEST-ID": str(uuid.uuid4()),
            "TIMESTAMP": now_iso,
            "X-CM-ID": config.CM_ID,
        }
        async with build_httpx_client(config.ABDM_SHORT_TIMEOUT, url=gateway_url) as client:
            r2 = await client.get(gateway_url, headers=headers)
        results["endpoints"]["gateway_certs_url"] = {
            "url": gateway_url,
            "status": r2.status_code,
            "body_preview": r2.text[:500]
        }
    except Exception as exc:
        results["endpoints"]["gateway_certs_url"] = {"url": gateway_url, "error": str(exc)}

    return results


@router.get("/health", tags=["System"])
async def health():
    """Minimal health check (never leaks credentials or internal URLs)."""
    return {"ok": True}


@router.get("/api/abdm/db-viewer", response_class=HTMLResponse, tags=["Database Viewer"])
async def view_database_dashboard():
    """Interactive visual dashboard in the browser to view MySQL ABDM tables."""
    conn = get_db_connection()
    try:
        cur = conn.cursor()

        # 1. Patients
        cur.execute("""
            SELECT PatientId, RegNo, ABHANumber, ABHAAddress, PatientName, Mobile, 
                   LinkToken, LinkTokenExpiry, Status, UpdatedDate
            FROM abha_patient_mapping ORDER BY PatientId ASC
        """)
        patients = cur.fetchall()

        # 2. Care Contexts
        cur.execute("""
            SELECT Id, PatientId, ReferenceNumber, DisplayTitle, TransactionId, Status, LinkedDate
            FROM abha_care_contexts ORDER BY Id DESC
        """)
        care_contexts = cur.fetchall()

        # 3. Tokens
        cur.execute("""
            SELECT TokenType, TokenKey, ExpiresAtIso, TokenValue, UpdatedDate
            FROM abha_tokens ORDER BY TokenType, TokenKey ASC
        """)
        tokens = cur.fetchall()
    finally:
        conn.close()

    pat_rows = ""
    for p in patients:
        has_tok = bool(p["LinkToken"])
        tok_badge = '<span class="badge bg-success">Active 180-Day</span>' if has_tok else '<span class="badge bg-secondary">None</span>'
        pat_rows += f"""
        <tr>
            <td><strong>{p['PatientId']}</strong></td>
            <td>{p['RegNo'] or '-'}</td>
            <td><code>{p['ABHANumber']}</code></td>
            <td><span class="badge bg-primary">{p['ABHAAddress']}</span></td>
            <td>{p['PatientName'] or '-'}</td>
            <td>{p['Mobile'] or '-'}</td>
            <td>{tok_badge}</td>
            <td><small>{p['LinkTokenExpiry'] or '-'}</small></td>
            <td><span class="badge bg-info text-dark">{p['Status']}</span></td>
        </tr>
        """

    cc_rows = ""
    for c in care_contexts:
        cc_rows += f"""
        <tr>
            <td>{c['Id']}</td>
            <td><strong>{c['PatientId']}</strong></td>
            <td><code>{c['ReferenceNumber']}</code></td>
            <td>{c['DisplayTitle']}</td>
            <td><small>{c['TransactionId'] or '-'}</small></td>
            <td><span class="badge bg-success">{c['Status']}</span></td>
            <td><small>{c['LinkedDate'] or '-'}</small></td>
        </tr>
        """
    if not cc_rows:
        cc_rows = '<tr><td colspan="7" class="text-center text-muted">No care contexts registered yet</td></tr>'

    tok_rows = ""
    for t in tokens:
        prev = (t['TokenValue'][:35] + "...") if t['TokenValue'] else "-"
        tok_rows += f"""
        <tr>
            <td><span class="badge bg-dark">{t['TokenType']}</span></td>
            <td><code>{t['TokenKey']}</code></td>
            <td><small>{t['ExpiresAtIso'] or 'N/A'}</small></td>
            <td><code class="text-truncate d-inline-block" style="max-width:320px;">{prev}</code></td>
            <td><small>{t['UpdatedDate'] or '-'}</small></td>
        </tr>
        """

    db_label = f"MySQL ({config.MYSQL_DATABASE})"
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{config.FACILITY_NAME} - ABDM Database Viewer</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body {{ background-color: #f8fafc; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
        .card {{ border-radius: 10px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05); }}
        .table thead {{ background-color: #0f4c81; color: white; }}
        .nav-tabs .nav-link.active {{ font-weight: bold; border-top: 3px solid #0f4c81; color: #0f4c81; }}
    </style>
</head>
<body class="p-4">
    <div class="container-fluid">
        <div class="d-flex justify-content-between align-items-center mb-4 pb-2 border-bottom">
            <div>
                <h3 class="mb-0 text-primary" style="color: #0f4c81 !important;">🏥 {config.FACILITY_NAME} & ABDM Database Viewer</h3>
                <small class="text-muted">Active Database: <code>{db_label}</code></small>
            </div>
            <div>
                <a href="/api/abdm/db-viewer" class="btn btn-outline-primary btn-sm me-2">🔄 Refresh Data</a>
                <a href="/docs" target="_blank" class="btn btn-secondary btn-sm">📖 Swagger Docs</a>
            </div>
        </div>

        <!-- Metrics cards -->
        <div class="row g-3 mb-4">
            <div class="col-md-4">
                <div class="card p-3 bg-white border-start border-4 border-primary">
                    <small class="text-muted">Total Linked Patients</small>
                    <h2 class="mb-0 text-primary">{len(patients)}</h2>
                </div>
            </div>
            <div class="col-md-4">
                <div class="card p-3 bg-white border-start border-4 border-success">
                    <small class="text-muted">Total Care Context Encounters</small>
                    <h2 class="mb-0 text-success">{len(care_contexts)}</h2>
                </div>
            </div>
            <div class="col-md-4">
                <div class="card p-3 bg-white border-start border-4 border-warning">
                    <small class="text-muted">Total Cached Tokens</small>
                    <h2 class="mb-0 text-warning">{len(tokens)}</h2>
                </div>
            </div>
        </div>

        <!-- Tabs -->
        <ul class="nav nav-tabs mb-3" id="dbTabs" role="tablist">
            <li class="nav-item">
                <button class="nav-link active" id="pat-tab" data-bs-toggle="tab" data-bs-target="#patients" type="button">
                    👤 abha_patient_mapping ({len(patients)})
                </button>
            </li>
            <li class="nav-item">
                <button class="nav-link" id="cc-tab" data-bs-toggle="tab" data-bs-target="#careContexts" type="button">
                    📋 abha_care_contexts ({len(care_contexts)})
                </button>
            </li>
            <li class="nav-item">
                <button class="nav-link" id="tok-tab" data-bs-toggle="tab" data-bs-target="#tokens" type="button">
                    🔑 abha_tokens ({len(tokens)})
                </button>
            </li>
        </ul>

        <div class="tab-content" id="dbTabsContent">
            <!-- Tab 1 -->
            <div class="tab-pane fade show active" id="patients">
                <div class="card bg-white p-3">
                    <h5 class="mb-3 text-secondary">Linked Hospital Patients</h5>
                    <div class="table-responsive">
                        <table class="table table-hover align-middle">
                            <thead>
                                <tr>
                                    <th>PatientId</th><th>RegNo</th><th>ABHANumber</th><th>ABHAAddress</th>
                                    <th>Patient Name</th><th>Mobile</th><th>LinkToken</th><th>Token Expiry</th><th>Status</th>
                                </tr>
                            </thead>
                            <tbody>{pat_rows}</tbody>
                        </table>
                    </div>
                </div>
            </div>

            <!-- Tab 2 -->
            <div class="tab-pane fade" id="careContexts">
                <div class="card bg-white p-3">
                    <h5 class="mb-3 text-secondary">Linked Care Context Encounters (OPD Visits)</h5>
                    <div class="table-responsive">
                        <table class="table table-hover align-middle">
                            <thead>
                                <tr>
                                    <th>Id</th><th>PatientId</th><th>ReferenceNumber</th><th>DisplayTitle</th>
                                    <th>TransactionId</th><th>Status</th><th>Linked Date</th>
                                </tr>
                            </thead>
                            <tbody>{cc_rows}</tbody>
                        </table>
                    </div>
                </div>
            </div>

            <!-- Tab 3 -->
            <div class="tab-pane fade" id="tokens">
                <div class="card bg-white p-3">
                    <h5 class="mb-3 text-secondary">Token Storage (180-Day Link Tokens & User Tokens)</h5>
                    <div class="table-responsive">
                        <table class="table table-hover align-middle">
                            <thead>
                                <tr>
                                    <th>Type</th><th>Key (ABHA / PatientId)</th><th>Expires At (ISO)</th><th>Token Preview</th><th>Updated</th>
                                </tr>
                            </thead>
                            <tbody>{tok_rows}</tbody>
                        </table>
                    </div>
                </div>
            </div>
        </div>
    </div>
    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""
    return html


@router.api_route("/api/v3/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/api/hiecm/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/v0.5/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/v1.0/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
@router.api_route("/webhook/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH"], tags=["Senior Req 3: Push Callback"])
async def receive_catchall_webhook_message(request: Request, subpath: str = ""):
    """
    Catch-all ABDM / Ngrok Webhook Listener (placed after all specific endpoints):
    Captures any callback sent by ABDM Gateway (/api/v3/*, /api/hiecm/*, /v0.5/*, /v1.0/*, /webhook/*)
    so nothing is lost as a 404 and everything appears live on /dashboard.
    """
    return await receive_webhook_message(request, subpath=subpath)



