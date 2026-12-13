"""Production ProDoc Inbox and HIP Data Transfer console routes."""
import json
import logging

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

import abdm_constants as C
import config
from abdm_client import is_loopback_url
from store import (
    extract_error_details,
    get_dashboard_min_log_id,
    get_db_connection,
    get_inbox_min_care_context_id,
    now_iso,
    received,
    set_dashboard_min_log_id,
    set_inbox_min_care_context_id,
)

log = logging.getLogger("prodoc-inbox")

router = APIRouter()

# ==============================================================================
# ProDoc ABDM Live Notification Center & Pending Request Inbox (UI + API)
# ==============================================================================

def _inbox_error_label(err_source: str | None) -> str | None:
    if err_source == "ABDM_ERROR":
        return "Error from ABDM Side"
    if err_source == "TECHNICAL_ERROR":
        return "Technical Error (Middleware)"
    return None


def _lookup_log_error_for_id(cur, *ids: str) -> tuple[str | None, str | None, str | None]:
    """Fallback lookup in abha_api_logs for stuck items that predate inline error columns."""
    clean_ids = [str(i).strip() for i in ids if str(i or "").strip()]
    if not clean_ids:
        return None, None, None
    try:
        for lid in clean_ids[:2]:
            cur.execute("""
                SELECT Endpoint, HttpStatus, ResponseBody, LogType
                FROM abha_api_logs
                WHERE (RequestBody LIKE %s OR ResponseBody LIKE %s)
                  AND (HttpStatus >= 400 OR ResponseBody LIKE %s OR ResponseBody LIKE %s)
                ORDER BY Id DESC LIMIT 1
            """, (f"%{lid}%", f"%{lid}%", "%HTTP_4%", "%HTTP_5%"))
            row = cur.fetchone()
            if row:
                status_num = int(row.get("HttpStatus") or 0)
                res_txt = str(row.get("ResponseBody") or "")
                is_abdm = row.get("LogType") == "ABDM_OUTBOUND" or "HTTP_4" in res_txt or "HTTP_5" in res_txt or "gateway" in res_txt.lower()
                src = "ABDM_ERROR" if is_abdm else "TECHNICAL_ERROR"
                code = f"HTTP_{status_num}" if status_num >= 400 else "GATEWAY_ERROR"
                if '"gatewayStatus":"HTTP_' in res_txt:
                    import re as _re
                    m = _re.search(r'"gatewayStatus"\s*:\s*"(HTTP_\d+)"', res_txt)
                    if m:
                        code = m.group(1)
                parsed_code, parsed_msg = extract_error_details(res_txt, code)
                if parsed_code:
                    code = parsed_code
                return src, code, (parsed_msg or res_txt[:280] or f"{row.get('Endpoint')} returned {code}")
    except Exception:
        pass
    return None, None, None


@router.get("/api/abdm/notifications/inbox", tags=["ProDoc Inbox"])
async def get_notifications_inbox():
    """
    Returns structured pending, failed/errored, completed requests and incoming webhook data
    for ProDoc HMIS (VB.NET) and /inbox UI, clearly separating ABDM_ERROR vs TECHNICAL_ERROR.
    """
    pending = []
    completed = []
    failed = []
    hip_transfers = []

    # Preload HIP consent sessions & Health Info Transfers so consent rows carry unified single-row lifecycle
    hip_consent_sessions: dict[str, dict] = {}
    tx_by_tid: dict[str, dict] = {}
    tx_by_art: dict[str, dict] = {}
    tracked_tx_ids: set[str] = set()
    tracked_art_ids: set[str] = set()
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT SessionKey, DataJson FROM abha_otp_sessions WHERE SessionKey LIKE %s", (f"{C.PREFIX_HIP_CONSENT}%",))
            for srow in cur.fetchall():
                try:
                    sdata = json.loads(srow.get("DataJson") or "{}")
                    if isinstance(sdata, dict):
                        s_cid = str(sdata.get("consentId") or srow["SessionKey"].split(":", 1)[-1]).strip()
                        if s_cid:
                            hip_consent_sessions[s_cid] = sdata
                except Exception:
                    pass
            cur.execute("""
                SELECT TransactionId, RequestId, PatientId, ConsentArtefactId, DataPushUrl,
                       Status, RecordCount, ReceivedAt, CreatedDate, UpdatedDate
                FROM abha_health_information_transfers
                ORDER BY COALESCE(UpdatedDate, ReceivedAt, CreatedDate) DESC LIMIT 250
            """)
            for trow in cur.fetchall():
                tid_val = str(trow.get("TransactionId") or "").strip()
                art_val = str(trow.get("ConsentArtefactId") or "").strip()
                if tid_val:
                    tx_by_tid[tid_val] = trow
                if art_val and art_val not in tx_by_art:
                    tx_by_art[art_val] = trow
    except Exception as exc:
        log.warning("[INBOX] Could not preload sessions/transfers: %s", exc)

    # 1. Fetch Consent Requests from MySQL (1 inbox row per ConsentRequestId)
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            sql_consents = """
                SELECT c.ConsentRequestId, c.PatientId, c.PatientAbhaAddress, c.HipId, c.Status,
                       c.ConsentArtefactIds, c.AbdmRequestId, c.CreatedDate, c.UpdatedDate,
                       c.FlowStatus, c.FlowStep, c.TransactionId, c.CompletedStepsJson, c.CareContextsJson,
                       c.HiTypes, c.DateFrom, c.DateTo, c.LastError,
                       c.StatusUpdatedAt, c.Direction,
                       c.ErrorSource, c.ErrorCode, c.ErrorMessage, c.ErrorAt,
                       p.PatientName
                FROM abha_consent_requests c
                LEFT JOIN abha_patient_mapping p ON c.PatientId = p.PatientId
                ORDER BY COALESCE(c.StatusUpdatedAt, c.UpdatedDate, c.CreatedDate) DESC LIMIT 200
            """
            try:
                cur.execute(sql_consents)
            except Exception:
                from store import _ensure_table_columns
                _ensure_table_columns(conn)
                cur.execute(sql_consents)
            for r in cur.fetchall():
                crid = str(r["ConsentRequestId"] or "").strip()
                st = str(r["Status"] or C.STATUS_REQUESTED).upper()
                arts = json.loads(r["ConsentArtefactIds"]) if r["ConsentArtefactIds"] else []
                try:
                    c_steps = json.loads(r["CompletedStepsJson"]) if r.get("CompletedStepsJson") else []
                    if not isinstance(c_steps, list):
                        c_steps = []
                except Exception:
                    c_steps = []

                direction = str(r.get("Direction") or "HIU").upper()
                fstep = str(r.get("FlowStep") or "").strip()
                fstatus = str(r.get("FlowStatus") or "").strip()
                txn_id = str(r.get("TransactionId") or "").strip()

                # Link associated transfer row (by TransactionId or ConsentArtefactId) so child row is merged cleanly
                linked_tx = tx_by_tid.get(txn_id) if txn_id else None
                if not linked_tx:
                    for aid in arts:
                        if str(aid) in tx_by_art:
                            linked_tx = tx_by_art[str(aid)]
                            if not txn_id:
                                txn_id = str(linked_tx.get("TransactionId") or "").strip()
                            break
                if not linked_tx and crid in tx_by_art:
                    linked_tx = tx_by_art[crid]
                    if not txn_id:
                        txn_id = str(linked_tx.get("TransactionId") or "").strip()

                if txn_id:
                    tracked_tx_ids.add(txn_id)
                for aid in arts:
                    if aid:
                        tracked_art_ids.add(str(aid))
                if crid:
                    tracked_art_ids.add(crid)

                linked_tx_status = str((linked_tx or {}).get("Status") or "").upper()
                linked_rec_count = int((linked_tx or {}).get("RecordCount") or 0)

                # Fill sensible defaults for legacy rows lacking FlowStep / FlowStatus
                if not fstep:
                    if st == C.STATUS_FAILED:
                        fstep = C.STATUS_FAILED
                    elif st in C.PATIENT_DECISION_STATUSES:
                        fstep = C.STEP_PATIENT_DECISION
                    elif linked_tx_status == C.STATUS_COMPLETED:
                        fstep = C.STEP_COMPLETED
                    elif st == C.STATUS_GRANTED and txn_id:
                        fstep = C.STEP_HIU_HI_REQUESTED
                    elif st == C.STATUS_GRANTED:
                        fstep = C.STEP_HIU_CONSENT_GRANTED
                    else:
                        fstep = C.STEP_HIU_CONSENT_INIT

                if not fstatus:
                    fstatus = C.FLOW_STEP_LABELS.get(fstep, st)

                if linked_tx_status == C.STATUS_COMPLETED and direction in ("HIU", "BOTH") and fstep not in (C.STEP_PATIENT_DECISION,) and not fstep.startswith(C.STATUS_FAILED):
                    fstep = C.STEP_COMPLETED
                    fstatus = C.LABEL_COMPLETED

                is_patient_decision = (st in C.PATIENT_DECISION_STATUSES) or (fstep == C.STEP_PATIENT_DECISION)
                is_failed = (st == C.STATUS_FAILED) or fstep.startswith(C.STATUS_FAILED)
                if direction == "HIP":
                    is_completed = (not is_failed) and (is_patient_decision or fstep in (C.STEP_HIP_NOTIFIED, C.STEP_COMPLETED))
                else:
                    is_completed = (not is_failed) and (
                        is_patient_decision
                        or fstep in (C.STEP_COMPLETED, C.STEP_HIP_NOTIFIED)
                    )
                is_pending = (not is_failed) and (not is_completed)

                err_src = r.get("ErrorSource")
                err_code = r.get("ErrorCode")
                err_msg = r.get("ErrorMessage") or r.get("LastError")
                err_at = r.get("ErrorAt")

                if is_patient_decision and err_src == "ABDM_ERROR" and err_code in C.PATIENT_DECISION_STATUSES:
                    err_src = None
                    err_code = None

                if is_pending and not err_msg:
                    fb_src, fb_code, fb_msg = _lookup_log_error_for_id(cur, crid, r.get("AbdmRequestId") or "")
                    if fb_msg:
                        err_src, err_code, err_msg = fb_src, fb_code, fb_msg

                if is_failed and not err_src:
                    err_src = "TECHNICAL_ERROR"
                if is_failed and not err_msg:
                    err_msg = fstatus if fstatus.startswith("FAILED") else "Consent request failed"

                # Strict Action determination (Q1):
                # - VIEW only when HIU health info has arrived (COMPLETED or transfer COMPLETED on HIU/BOTH)
                matched_hip_sess = None
                for aid in arts:
                    if str(aid) in hip_consent_sessions:
                        matched_hip_sess = hip_consent_sessions[str(aid)]
                        break
                if not matched_hip_sess and crid in hip_consent_sessions:
                    matched_hip_sess = hip_consent_sessions[crid]
                has_ready_push_url = bool(linked_tx and str(linked_tx.get("DataPushUrl") or "").strip())
                # Treat legacy Direction='BOTH' safely as 'HIU' (Change 3: never show HIP Process on HIU/BOTH)
                row_action = None
                if not is_patient_decision:
                    if direction == "HIP":
                        if has_ready_push_url and (is_failed or fstep not in (C.STEP_HIP_NOTIFIED, C.STEP_COMPLETED)):
                            row_action = "PROCESS"
                    elif fstep == C.STEP_COMPLETED or (linked_tx_status == C.STATUS_COMPLETED and direction in ("HIU", "BOTH")):
                        row_action = "VIEW"

                can_resume_hiu = (
                    not is_patient_decision
                    and direction in ("HIU", "BOTH")
                    and (
                        fstep.startswith(f"{C.STATUS_FAILED}:HIU_")
                        or fstep in (C.STEP_HIU_CONSENT_GRANTED, C.STEP_HIU_CONSENT_STATUS, C.STEP_HIU_CONSENT_ARTEFACT)
                    )
                )

                try:
                    raw_ccs = json.loads(r["CareContextsJson"]) if r.get("CareContextsJson") else []
                    cc_refs = [str(x.get("careContextReference") or "").strip() for x in raw_ccs if isinstance(x, dict) and x.get("careContextReference")]
                except Exception:
                    cc_refs = []
                if not cc_refs and isinstance((matched_hip_sess or {}).get("careContexts"), list):
                    cc_refs = [str(x.get("careContextReference") or "").strip() for x in matched_hip_sess["careContexts"] if isinstance(x, dict) and x.get("careContextReference")]
                try:
                    hi_types_list = json.loads(r["HiTypes"]) if r.get("HiTypes") else []
                except Exception:
                    hi_types_list = []

                if is_failed:
                    title = "HIP Data Transfer Failed" if direction == "HIP" else "Consent / Data Flow Failed"
                    hint = err_msg or "Flow failed"
                elif is_patient_decision:
                    title = f"Consent {st.title()} by Patient"
                    hint = f"Consent {st.lower()} by patient on ABHA app"
                    fstatus = title if not r.get("FlowStatus") else r["FlowStatus"]
                    err_src = None
                    err_code = None
                    err_msg = None
                elif direction == "HIP":
                    if fstep in (C.STEP_HIP_NOTIFIED, C.STEP_COMPLETED):
                        title = "HIP Data Transfer Completed"
                        hint = f"Encrypted records pushed & notified to ABDM Gateway ({linked_rec_count} record(s))" if linked_rec_count else "Transfer notified to ABDM Gateway"
                    elif has_ready_push_url:
                        title = "HIP Data Transfer Request"
                        hint = f"{fstatus} — click Process to push encrypted hospital records"
                    else:
                        title = "HIP Consent Notified (Awaiting HI Request)"
                        hint = "Waiting for ABDM health-information/request callback with dataPushUrl"
                elif fstep == C.STEP_COMPLETED:
                    title = "Patient Consent & Health Records"
                    hint = f"{C.LABEL_COMPLETED} ({linked_rec_count} record(s))" if linked_rec_count else f"{C.LABEL_COMPLETED} — click VIEW to open records"
                elif row_action == "PROCESS":
                    title = "Consent Ready for HIP Processing"
                    hint = f"{fstatus} — click Process to send encrypted records"
                elif fstep == C.STEP_HIP_NOTIFIED:
                    title = "HIP Transfer Completed"
                    hint = "Transfer notified to ABDM Gateway"
                elif st == C.STATUS_GRANTED:
                    title = "Patient Consent Granted"
                    hint = fstatus or "Consent Granted"
                else:
                    title = "Consent Awaiting Patient Approval"
                    hint = err_msg or "Awaiting citizen approval on ABHA Mobile App"

                item = {
                    "id": crid,
                    "consentRequestId": crid,
                    "consentId": (arts[0] if arts else None) or (crid if direction == "HIP" else ""),
                    "transactionId": txn_id,
                    "abdmRequestId": r.get("AbdmRequestId") or "",
                    "timestamp": r.get("StatusUpdatedAt") or r["UpdatedDate"] or r["CreatedDate"],
                    "category": "CONSENT_REQUEST",
                    "direction": "HIU" if direction == "BOTH" else direction,
                    "title": title,
                    "patientId": r["PatientId"],
                    "patientName": r.get("PatientName") or "Patient",
                    "abhaAddress": r["PatientAbhaAddress"],
                    "status": st,
                    "flowStatus": fstatus,
                    "flowStep": fstep,
                    "completedSteps": c_steps,
                    "lastError": r.get("LastError") or err_msg or "",
                    "action": row_action,
                    "canResumeHiu": can_resume_hiu,
                    "isPending": is_pending,
                    "isFailed": is_failed,
                    "isCompleted": is_completed,
                    "isPatientDecision": is_patient_decision,
                    "hasError": bool(err_msg or is_failed),
                    "errorSource": err_src,
                    "errorLabel": _inbox_error_label(err_src),
                    "errorCode": err_code,
                    "errorMessage": err_msg,
                    "errorAt": err_at,
                    "artefacts": arts,
                    "careContexts": cc_refs,
                    "hiTypes": hi_types_list if isinstance(hi_types_list, list) else [],
                    "dateRange": {"from": r.get("DateFrom") or "", "to": r.get("DateTo") or ""},
                    "dataPushUrl": str((linked_tx or {}).get("DataPushUrl") or ""),
                    "recordCount": linked_rec_count,
                    "summary": f"{fstatus} — {r['PatientAbhaAddress']} ({st})",
                    "actionHint": hint,
                }
                if direction == "HIP":
                    hip_transfers.append(item)
                if is_failed:
                    failed.append(item)
                elif is_pending:
                    pending.append(item)
                else:
                    completed.append(item)
    except Exception as exc:
        log.warning("[INBOX] Error querying consents: %s", exc)

    # 2. Fetch Orphaned Health Info Transfers (suppressed when already unified onto a parent ConsentRequestId row)
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT t.TransactionId, t.RequestId, t.PatientId, t.ConsentArtefactId, t.DataPushUrl,
                       t.Status, t.RecordCount, t.ReceivedAt, t.CreatedDate, t.UpdatedDate,
                       t.ErrorSource, t.ErrorCode, t.ErrorMessage, t.ErrorAt,
                       p.PatientName, p.ABHAAddress
                FROM abha_health_information_transfers t
                LEFT JOIN abha_patient_mapping p ON t.PatientId = p.PatientId
                ORDER BY COALESCE(t.UpdatedDate, t.ReceivedAt, t.CreatedDate) DESC LIMIT 200
            """)
            for r in cur.fetchall():
                t_tid = str(r["TransactionId"] or "").strip()
                t_art = str(r.get("ConsentArtefactId") or "").strip()
                if (t_tid and t_tid in tracked_tx_ids) or (t_art and t_art in tracked_art_ids):
                    continue
                st = str(r["Status"] or C.STATUS_REQUESTED).upper()
                is_pending = st in (C.STATUS_REQUESTED, C.STATUS_IN_PROGRESS)
                is_failed = st == C.STATUS_FAILED
                push_url = str(r.get("DataPushUrl") or "")
                err_src = r.get("ErrorSource")
                err_code = r.get("ErrorCode")
                err_msg = r.get("ErrorMessage")
                err_at = r.get("ErrorAt")

                if (is_pending or is_failed) and not err_msg:
                    fb_src, fb_code, fb_msg = _lookup_log_error_for_id(cur, r["TransactionId"], r.get("RequestId") or "")
                    if fb_msg:
                        err_src, err_code, err_msg = fb_src, fb_code, fb_msg
                    elif is_pending and is_loopback_url(push_url):
                        err_src = "TECHNICAL_ERROR"
                        err_code = "LOCAL_ONLY_PUSH_URL"
                        err_msg = f"dataPushUrl was local ({push_url}); request was not sent to ABDM Gateway"

                if is_failed and not err_src:
                    err_src = "TECHNICAL_ERROR"
                if is_failed and not err_msg:
                    err_msg = "Health information data transfer failed"

                if is_pending:
                    if err_msg:
                        hint = err_msg
                    elif "apissbx.abdm.gov.in" in push_url or "abdm.gov.in" in push_url:
                        hint = "Inbound request from ABDM PHR App awaiting HIP 3/4 (push-send) & HIP 4/4 (notify)"
                    else:
                        hint = "Encrypted FHIR transfer in progress (awaiting HIP push / callback)"
                elif is_failed:
                    hint = err_msg or "Transfer failed"
                else:
                    hint = f"Delivered {r.get('RecordCount', 0)} Records"

                item = {
                    "id": r["TransactionId"],
                    "transactionId": r["TransactionId"],
                    "abdmRequestId": r.get("RequestId") or "",
                    "timestamp": r.get("UpdatedDate") or r["ReceivedAt"] or r["CreatedDate"],
                    "category": "HEALTH_DATA_TRANSFER",
                    "title": "Health Records Transfer",
                    "patientId": r["PatientId"],
                    "patientName": r.get("PatientName") or f"Patient {r['PatientId']}",
                    "abhaAddress": r.get("ABHAAddress") or "",
                    "status": st,
                    "flowStatus": C.LABEL_COMPLETED if st == C.STATUS_COMPLETED else st,
                    "action": "VIEW" if st == C.STATUS_COMPLETED else None,
                    "isPending": is_pending,
                    "isFailed": is_failed,
                    "hasError": bool(err_msg or is_failed),
                    "errorSource": err_src,
                    "errorLabel": _inbox_error_label(err_src),
                    "errorCode": err_code,
                    "errorMessage": err_msg,
                    "errorAt": err_at,
                    "dataPushUrl": push_url,
                    "recordCount": r.get("RecordCount", 0),
                    "summary": f"Health record transfer session {r['TransactionId']} ({st})",
                    "actionHint": hint,
                }
                if is_failed:
                    failed.append(item)
                elif is_pending:
                    pending.append(item)
                else:
                    completed.append(item)
    except Exception as exc:
        log.warning("[INBOX] Error querying transfers: %s", exc)

    # 2b. Fetch Care Context Linking & Link Token Attempts from MySQL
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            min_cc_id = get_inbox_min_care_context_id()
            cur.execute("""
                SELECT cc.Id, cc.PatientId, cc.ReferenceNumber, cc.DisplayTitle, cc.TransactionId,
                       cc.Status, cc.LinkedDate, cc.HiType, cc.AbdmRequestId, cc.AbhaAddress,
                       cc.UpdatedDate, cc.ErrorSource, cc.ErrorCode, cc.ErrorMessage, cc.ErrorAt,
                       p.PatientName, p.ABHAAddress AS MapAbhaAddress
                FROM abha_care_contexts cc
                LEFT JOIN abha_patient_mapping p ON cc.PatientId = p.PatientId
                WHERE cc.Id > %s
                ORDER BY cc.Id DESC LIMIT 200
            """, (min_cc_id,))
            grouped_cc: dict[str, dict] = {}
            for r in cur.fetchall():
                key = str(r.get("TransactionId") or f"CC-{r['Id']}")
                grp = grouped_cc.get(key)
                if not grp:
                    grouped_cc[key] = {
                        "id": key,
                        "patientId": r["PatientId"],
                        "patientName": r.get("PatientName") or f"Patient {r['PatientId']}",
                        "abhaAddress": r.get("AbhaAddress") or r.get("MapAbhaAddress") or "",
                        "status": str(r.get("Status") or C.STATUS_PENDING).upper(),
                        "timestamp": r.get("UpdatedDate") or r.get("LinkedDate") or "",
                        "abdmRequestId": r.get("AbdmRequestId") or "",
                        "hiType": r.get("HiType") or C.HI_TYPE_OP_CONSULTATION,
                        "errorSource": r.get("ErrorSource"),
                        "errorCode": r.get("ErrorCode"),
                        "errorMessage": r.get("ErrorMessage"),
                        "errorAt": r.get("ErrorAt"),
                        "refs": [r["ReferenceNumber"]] if r.get("ReferenceNumber") else [],
                    }
                else:
                    if r.get("ReferenceNumber") and r["ReferenceNumber"] not in grp["refs"]:
                        grp["refs"].append(r["ReferenceNumber"])
                    if r.get("ErrorMessage") and not grp.get("errorMessage"):
                        grp["errorSource"] = r.get("ErrorSource")
                        grp["errorCode"] = r.get("ErrorCode")
                        grp["errorMessage"] = r.get("ErrorMessage")
                        grp["errorAt"] = r.get("ErrorAt")

            for grp in grouped_cc.values():
                st = grp["status"]
                is_pending = (st == "PENDING")
                is_failed = (st == "FAILED")
                err_src = grp.get("errorSource")
                err_code = grp.get("errorCode")
                err_msg = grp.get("errorMessage")
                err_at = grp.get("errorAt")

                if (is_pending or is_failed) and not err_msg:
                    fb_src, fb_code, fb_msg = _lookup_log_error_for_id(cur, grp["id"], grp.get("abdmRequestId") or "")
                    if fb_msg:
                        err_src, err_code, err_msg = fb_src, fb_code, fb_msg

                if is_failed and not err_src:
                    err_src = "ABDM_ERROR"
                if is_failed and not err_msg:
                    err_msg = "Care context linking / link-token request failed"

                refs_str = ", ".join(grp["refs"]) or "LINK-TOKEN"
                is_lt_only = refs_str == "LINK-TOKEN"
                if is_failed:
                    title = "Link Token Generation Failed" if is_lt_only else "Care Context Linking Failed"
                    hint = err_msg
                elif is_pending:
                    title = "Link Token Generation Pending" if is_lt_only else "Care Context Linking Pending"
                    hint = err_msg or (
                        "Submitted to ABDM Gateway (awaiting on-generate-token callback)"
                        if is_lt_only
                        else "Submitted to ABDM Gateway (awaiting on-carecontext callback)"
                    )
                else:
                    title = "Link Token Generated" if is_lt_only else "Care Context Linked"
                    hint = f"Link token active for {grp['abhaAddress'] or refs_str}" if is_lt_only else f"Linked {len(grp['refs'])} care context(s): {refs_str}"

                item = {
                    "id": grp["id"],
                    "abdmRequestId": grp.get("abdmRequestId") or "",
                    "timestamp": grp["timestamp"],
                    "category": "CARE_CONTEXT_LINKING",
                    "title": title,
                    "patientId": grp["patientId"],
                    "patientName": grp["patientName"],
                    "abhaAddress": grp["abhaAddress"],
                    "status": st,
                    "isPending": is_pending,
                    "isFailed": is_failed,
                    "hasError": bool(err_msg or is_failed),
                    "errorSource": err_src,
                    "errorLabel": _inbox_error_label(err_src),
                    "errorCode": err_code,
                    "errorMessage": err_msg,
                    "errorAt": err_at,
                    "careContexts": grp["refs"],
                    "hiType": grp["hiType"],
                    "summary": f"{'Link token request' if is_lt_only else 'Care context linking (' + refs_str + ')'} ({st})",
                    "actionHint": hint,
                }
                if is_failed:
                    failed.append(item)
                elif is_pending:
                    pending.append(item)
                else:
                    completed.append(item)
    except Exception as exc:
        log.warning("[INBOX] Error querying care contexts: %s", exc)

    # Track IDs already represented by stateful workflow tables to prevent duplicates
    existing_refs: set[str] = set()
    existing_failed_refs: set[str] = set()
    for grp_list in (pending, failed, completed):
        for it in grp_list:
            for k in (it.get("id"), it.get("abdmRequestId"), it.get("transactionId"), it.get("consentId")):
                if k:
                    existing_refs.add(str(k))
                    if it.get("isFailed"):
                        existing_failed_refs.add(str(k))
            for a in (it.get("artefacts") or []):
                if a:
                    existing_refs.add(str(a))
                    if it.get("isFailed"):
                        existing_failed_refs.add(str(a))
    existing_refs.update(tracked_tx_ids)
    existing_refs.update(tracked_art_ids)

    # 2c. Generic Zero-Hardcoding Auto-Aggregator from abha_api_logs (captures ALL M1/M2/M3/FA calls & errors)
    def _friendly_title(endpoint: str, log_type: str) -> str:
        clean = endpoint.split("?")[0].strip("/")
        if clean.startswith("https://") or clean.startswith("http://"):
            clean = "/" + "/".join(clean.split("/")[3:])
            clean = clean.strip("/")
        for pfx in ("api/abdm/", "api/v3/", "v1.0/", "v0.5/", "api/hiecm/"):
            if clean.startswith(pfx):
                clean = clean[len(pfx):]
                break
        parts = [p.replace("-", " ").replace("_", " ").title() for p in clean.split("/") if p]
        label = " / ".join(parts[-3:]) if parts else endpoint
        prefix = "ABDM Outbound" if log_type == "ABDM_OUTBOUND" else ("ABDM Callback" if log_type == "ABDM_CALLBACK" else "ABDM API")
        return f"{prefix}: {label}"

    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            min_log_id = get_dashboard_min_log_id()
            cur.execute("""
                SELECT l.Id, l.LogType, l.Endpoint, l.Method, l.PatientId, l.AbhaAddress,
                       l.RequestId, l.RequestBody, l.ResponseBody, l.HttpStatus, l.ExecutionTimeMs, l.Timestamp,
                       p.PatientName, p.ABHAAddress AS MapAbhaAddress
                FROM abha_api_logs l
                LEFT JOIN abha_patient_mapping p ON l.PatientId = p.PatientId
                WHERE l.Id > %s
                ORDER BY l.Id DESC LIMIT 250
            """, (min_log_id,))
            all_logs = cur.fetchall()

            # Detect transient outbound 401/ABDM-1006 retries AND already-acknowledged duplicate 400s on hip/on-notify or hip/on-request
            recovered_outbound_ids: set[int] = set()
            for idx_a, row_a in enumerate(all_logs):
                st_a = int(row_a.get("HttpStatus") or 200)
                if row_a.get("LogType") != "ABDM_OUTBOUND" or st_a < 400:
                    continue
                ep_a = str(row_a.get("Endpoint") or "")
                for row_b in all_logs[:idx_a]:
                    if row_b.get("LogType") == "ABDM_OUTBOUND" and row_b.get("Endpoint") == ep_a and int(row_b.get("HttpStatus") or 0) in (200, 202):
                        recovered_outbound_ids.add(row_a["Id"])
                        break
                if row_a["Id"] not in recovered_outbound_ids and st_a in (400, 409):
                    res_low_a = str(row_a.get("ResponseBody") or "").lower()
                    if "duplicate" in res_low_a and any(seg in ep_a for seg in ("/hip/on-notify", "/hip/on-request")):
                        for row_prev in all_logs[idx_a + 1:]:
                            if row_prev.get("LogType") == "ABDM_OUTBOUND" and row_prev.get("Endpoint") == ep_a and int(row_prev.get("HttpStatus") or 0) in (200, 202):
                                recovered_outbound_ids.add(row_a["Id"])
                                break

            # Identify inbound webhook calls already represented in Live Webhook Feed & stateful DB rows
            callback_endpoints_ts: set[tuple[str, str]] = set()
            for r_cb in all_logs:
                if r_cb.get("LogType") == "ABDM_CALLBACK":
                    callback_endpoints_ts.add((str(r_cb.get("Endpoint") or ""), str(r_cb.get("Timestamp") or "")[:17]))

            for row in all_logs:
                log_id = row["Id"]
                log_type = str(row.get("LogType") or "")
                ep = str(row.get("Endpoint") or "")
                method = str(row.get("Method") or "POST").upper()
                status_num = int(row.get("HttpStatus") or 200)
                rid = str(row.get("RequestId") or "")

                req_raw = row.get("RequestBody") or ""
                res_raw = row.get("ResponseBody") or ""
                req_json = None
                res_json = None
                try:
                    req_json = json.loads(req_raw) if isinstance(req_raw, str) and req_raw.strip().startswith(("{", "[")) else (req_raw if isinstance(req_raw, dict) else None)
                except Exception:
                    pass
                try:
                    res_json = json.loads(res_raw) if isinstance(res_raw, str) and res_raw.strip().startswith(("{", "[")) else (res_raw if isinstance(res_raw, dict) else None)
                except Exception:
                    pass

                res_status_str = str(res_json.get("status", "")).upper() if isinstance(res_json, dict) else ""
                has_json_err = isinstance(res_json, dict) and (
                    res_json.get("success") is False
                    or res_status_str in ("FAILED", "ERROR", "REJECTED")
                    or bool(res_json.get("error"))
                )
                is_err = (status_num >= 400) or has_json_err

                if log_type == "ABDM_CALLBACK":
                    cb_err = req_json.get("error") if isinstance(req_json, dict) else None
                    cb_resp_rid = str(((req_json.get("response") or {}).get("requestId") if isinstance(req_json, dict) else "") or rid)
                    if not cb_err or (cb_resp_rid and cb_resp_rid in existing_failed_refs) or (rid and rid in existing_failed_refs):
                        continue
                    err_code, err_msg = extract_error_details(cb_err, "ABDM_CALLBACK_ERROR")
                    abha_cb = str(row.get("AbhaAddress") or (req_json.get("abhaAddress") if isinstance(req_json, dict) else "") or "")
                    failed.append({
                        "id": f"CB-{log_id}",
                        "abdmRequestId": cb_resp_rid or rid,
                        "timestamp": row.get("Timestamp") or "",
                        "category": "ABDM_API_ACTIVITY",
                        "title": _friendly_title(ep, log_type),
                        "patientId": str(row.get("PatientId") or "-"),
                        "patientName": row.get("PatientName") or (abha_cb or "ABDM Callback"),
                        "abhaAddress": abha_cb,
                        "status": "FAILED",
                        "isPending": False,
                        "isFailed": True,
                        "hasError": True,
                        "errorSource": "ABDM_ERROR",
                        "errorLabel": _inbox_error_label("ABDM_ERROR"),
                        "errorCode": err_code or "ABDM_CALLBACK_ERROR",
                        "errorMessage": err_msg or "ABDM webhook reported error",
                        "errorAt": row.get("Timestamp") or "",
                        "summary": f"Async callback error on {ep}",
                        "actionHint": err_msg or "ABDM webhook error",
                        "requestPayload": req_json if req_json is not None else req_raw,
                    })
                    if cb_resp_rid:
                        existing_failed_refs.add(cb_resp_rid)
                    continue

                if log_type == "ABDM_OUTBOUND":
                    if log_id in recovered_outbound_ids:
                        continue
                    is_async_hip_cb = any(seg in ep for seg in ("/on-discover", "/on-init", "/on-confirm", "/on-notify", "/health-information/notify", "/data/notification"))
                    if not is_async_hip_cb and not is_err:
                        continue
                    if rid and rid in existing_refs and not (is_err and rid not in existing_failed_refs):
                        continue
                    if is_err and rid and rid in existing_failed_refs:
                        continue
                    if not is_async_hip_cb and is_err and any(
                        r2.get("LogType") == "PRODOC_REQUEST" and int(r2.get("HttpStatus") or 200) >= 400 and str(r2.get("Timestamp") or "")[:18] == str(row.get("Timestamp") or "")[:18]
                        for r2 in all_logs
                    ):
                        continue

                    err_code, err_msg = extract_error_details(res_json or res_raw, f"HTTP_{status_num}")
                    short_ep = "/" + "/".join(ep.split("/")[3:]) if ep.startswith("http") else ep
                    item = {
                        "id": f"OUT-{log_id}",
                        "abdmRequestId": rid,
                        "timestamp": row.get("Timestamp") or "",
                        "category": "ABDM_API_ACTIVITY",
                        "title": _friendly_title(ep, log_type),
                        "patientId": str(row.get("PatientId") or "-"),
                        "patientName": row.get("PatientName") or (row.get("AbhaAddress") or "ABDM Gateway"),
                        "abhaAddress": str(row.get("AbhaAddress") or row.get("MapAbhaAddress") or ""),
                        "status": "FAILED" if is_err else "SUCCESS",
                        "isPending": False,
                        "isFailed": is_err,
                        "hasError": is_err,
                        "errorSource": "ABDM_ERROR" if is_err else None,
                        "errorLabel": _inbox_error_label("ABDM_ERROR") if is_err else None,
                        "errorCode": err_code if is_err else None,
                        "errorMessage": err_msg if is_err else None,
                        "errorAt": (row.get("Timestamp") or "") if is_err else None,
                        "summary": f"{method} {short_ep} → HTTP {status_num}",
                        "actionHint": err_msg if is_err else f"Delivered async response to ABDM Gateway (HTTP {status_num})",
                        "requestPayload": req_json if req_json is not None else req_raw,
                        "responsePayload": res_json if res_json is not None else (str(res_raw)[:1000] if res_raw else ""),
                    }
                    if is_err:
                        failed.append(item)
                        if rid:
                            existing_failed_refs.add(rid)
                    else:
                        completed.append(item)
                    continue

                if log_type == "PRODOC_REQUEST":
                    # Skip healthy read-only GET queries generically; show all non-GET actions & all errors
                    if method == "GET" and not is_err:
                        continue
                    # Skip inbound webhooks that are already shown in Live Webhook Feed & stateful DB tables
                    if not is_err and (ep, str(row.get("Timestamp") or "")[:17]) in callback_endpoints_ts:
                        continue
                    # Skip consent/flow sub-step calls represented inline on the parent ConsentRequestId row
                    _flow_child_eps = (
                        "/api/abdm/hiu/consent/",
                        "/api/abdm/hiu/health-information/",
                        "/api/abdm/hiu/patients/records",
                        "/api/abdm/hiu/flow/",
                        "/api/abdm/hip/consent/on-notify",
                        "/api/abdm/hip/health-information/",
                        "/api/abdm/hip/data/push-send",
                        "/api/abdm/hip/flow/",
                        "/api/abdm/hip/transfer/execute",
                    )
                    if not is_err and any(seg in ep for seg in _flow_child_eps):
                        continue

                    txn_ref = str((res_json.get("transactionId") or res_json.get("consentRequestId") or "") if isinstance(res_json, dict) else "")
                    req_ref = str((res_json.get("abdm_request_id") or res_json.get("request_id") or (res_json.get("response") or {}).get("requestId") or "") if isinstance(res_json, dict) else "")
                    # Skip requests already represented by stateful workflow tables (consents / transfers / care contexts)
                    if not is_err and ((txn_ref and txn_ref in existing_refs) or (req_ref and req_ref in existing_refs)):
                        continue
                    if is_err and ((txn_ref and txn_ref in existing_failed_refs) or (req_ref and req_ref in existing_failed_refs)):
                        continue

                    pid = str(row.get("PatientId") or (res_json.get("patientId") if isinstance(res_json, dict) else "") or (req_json.get("patientId") if isinstance(req_json, dict) else "") or "-")
                    abha = str(row.get("AbhaAddress") or (res_json.get("ABHAAddress") or res_json.get("abhaAddress") if isinstance(res_json, dict) else "") or (req_json.get("abhaAddress") or req_json.get("ABHAAddress") if isinstance(req_json, dict) else "") or row.get("MapAbhaAddress") or "")
                    pname = row.get("PatientName") or (res_json.get("name") if isinstance(res_json, dict) else "") or (f"Patient {pid}" if pid != "-" else (abha or "Hospital API"))

                    if is_err:
                        err_code, err_msg = extract_error_details(res_json or res_raw, f"HTTP_{status_num}")
                        raw_low = str(res_raw or "").lower()
                        is_abdm_err = ("abdm-" in raw_low) or ("abdm_immediate_response" in raw_low) or ("gateway" in raw_low) or ("upstream" in raw_low)
                        err_src = "ABDM_ERROR" if is_abdm_err else "TECHNICAL_ERROR"
                        st_label = res_status_str if res_status_str in ("FAILED", "ERROR", "REJECTED") else f"HTTP_{status_num}"
                        failed.append({
                            "id": txn_ref or f"LOG-{log_id}",
                            "abdmRequestId": req_ref or rid,
                            "timestamp": row.get("Timestamp") or "",
                            "category": "ABDM_API_ACTIVITY",
                            "title": _friendly_title(ep, log_type),
                            "patientId": pid,
                            "patientName": pname,
                            "abhaAddress": abha,
                            "status": st_label,
                            "isPending": False,
                            "isFailed": True,
                            "hasError": True,
                            "errorSource": err_src,
                            "errorLabel": _inbox_error_label(err_src),
                            "errorCode": err_code or f"HTTP_{status_num}",
                            "errorMessage": err_msg or f"{method} {ep} failed (HTTP {status_num})",
                            "errorAt": row.get("Timestamp") or "",
                            "summary": f"{method} {ep} → HTTP {status_num}",
                            "actionHint": err_msg or f"Request failed with HTTP {status_num}",
                            "requestPayload": req_json if req_json is not None else req_raw,
                            "responsePayload": res_json if res_json is not None else (str(res_raw)[:1000] if res_raw else ""),
                        })
                    else:
                        is_pend_api = (
                            (status_num == 202)
                            or (res_status_str in ("PENDING", "REQUESTED", "IN_PROGRESS"))
                            or (isinstance(res_json, dict) and res_json.get("http_status") == 202 and not res_json.get("callback_read") and res_status_str not in ("SUCCESS", "COMPLETED", "FAILED", "ERROR", "REJECTED", "GRANTED"))
                        )
                        msg_hint = ""
                        if isinstance(res_json, dict):
                            msg_hint = str(res_json.get("message") or "")
                        if not msg_hint:
                            msg_hint = f"{method} {ep} completed (HTTP {status_num})"
                        item = {
                            "id": txn_ref or f"LOG-{log_id}",
                            "abdmRequestId": req_ref or rid,
                            "timestamp": row.get("Timestamp") or "",
                            "category": "ABDM_API_ACTIVITY",
                            "title": _friendly_title(ep, log_type),
                            "patientId": pid,
                            "patientName": pname,
                            "abhaAddress": abha,
                            "status": res_status_str or ("ACCEPTED" if status_num == 202 else "SUCCESS"),
                            "isPending": is_pend_api,
                            "isFailed": False,
                            "hasError": False,
                            "errorSource": None,
                            "errorLabel": None,
                            "errorCode": None,
                            "errorMessage": None,
                            "errorAt": None,
                            "summary": f"{method} {ep} → HTTP {status_num}" + (f" ({row.get('ExecutionTimeMs')} ms)" if row.get("ExecutionTimeMs") else ""),
                            "actionHint": msg_hint,
                            "requestPayload": req_json if req_json is not None else req_raw,
                            "responsePayload": res_json if res_json is not None else (str(res_raw)[:1000] if res_raw else ""),
                        }
                        if is_pend_api:
                            pending.append(item)
                        else:
                            completed.append(item)
    except Exception as exc:
        log.warning("[INBOX] Error aggregating abha_api_logs: %s", exc)

    # Sort each list chronologically newest-first across ALL workflows & API activity
    pending.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    failed.sort(key=lambda x: str(x.get("errorAt") or x.get("timestamp") or ""), reverse=True)
    completed.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    hip_transfers.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)

    # 3. Format incoming webhook events (merge memory/cache + MySQL ABDM_CALLBACK logs cleanly)
    from webhook_reader import received
    merged_callbacks = list(received)
    known_rid_path = {(c.get("request_id"), c.get("path")) for c in merged_callbacks if c.get("request_id")}
    known_exact = {(c.get("request_id"), c.get("path"), c.get("received_at")) for c in merged_callbacks}
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            min_log_id = get_dashboard_min_log_id()
            cur.execute("""
                SELECT Id, Endpoint, Method, RequestId, AbhaAddress, RequestBody, Timestamp
                FROM abha_api_logs
                WHERE LogType = 'ABDM_CALLBACK' AND Id > %s
                ORDER BY Id DESC LIMIT 100
            """, (min_log_id,))
            for row in cur.fetchall():
                rid = row.get("RequestId")
                ep = row.get("Endpoint") or ""
                ts_row = row.get("Timestamp") or ""
                if (rid, ep, ts_row) in known_exact or (rid and (rid, ep) in known_rid_path):
                    continue
                known_exact.add((rid, ep, ts_row))
                if rid:
                    known_rid_path.add((rid, ep))
                req_b = row.get("RequestBody") or ""
                try:
                    req_json = json.loads(req_b) if req_b else None
                except Exception:
                    req_json = req_b
                merged_callbacks.append({
                    "request_id": rid,
                    "received_at": ts_row,
                    "method": row.get("Method") or "POST",
                    "path": ep,
                    "matched_request": "ABDM Callback (DB)",
                    "listener_confirmation": "I have received this message",
                    "abhaAddress": row.get("AbhaAddress") or "",
                    "payload": req_json,
                })
    except Exception:
        pass

    merged_callbacks.sort(key=lambda c: str(c.get("received_at") or ""), reverse=True)
    incoming_feed = []
    for c in merged_callbacks[:200]:
        path = c.get("path", "")
        method = c.get("method", "POST")
        cat = "WEBHOOK_EVENT"
        if "consent" in path:
            cat = "CONSENT_CALLBACK"
        elif "care-context" in path or "carecontext" in path:
            cat = "CARE_CONTEXT_CALLBACK"
        elif "health-information" in path or "data" in path:
            cat = "DATA_FLOW_CALLBACK"

        incoming_feed.append({
            "requestId": c.get("request_id") or "-",
            "timestamp": c.get("received_at") or "",
            "method": method,
            "path": path,
            "category": cat,
            "matchedRequest": c.get("matched_request") or "Incoming ABDM Webhook",
            "listenerConfirmation": c.get("listener_confirmation") or "I have received this message",
            "abhaAddress": c.get("abhaAddress") or "",
            "payload": c.get("payload")
        })

    pending_with_err = sum(1 for p in pending if p.get("hasError"))
    pending_hiu_count = sum(1 for p in pending if p.get("direction") != "HIP")
    completed_hiu_count = sum(1 for c in completed if c.get("direction") != "HIP")
    hip_pending_count = sum(1 for h in hip_transfers if h.get("isPending"))
    return {
        "summary": {
            "totalPending": pending_hiu_count,
            "totalPendingAll": len(pending),
            "totalHipTransfers": len(hip_transfers),
            "totalHipPending": hip_pending_count,
            "totalFailed": len(failed),
            "totalPendingWarnings": pending_with_err,
            "totalErrors": len(failed),
            "totalCompleted": completed_hiu_count,
            "totalCompletedAll": len(completed),
            "totalReceivedCallbacks": len(incoming_feed),
            "timestamp": now_iso()
        },
        "pendingRequests": pending,
        "hipTransferRequests": hip_transfers,
        "failedRequests": failed,
        "completedRequests": completed,
        "incomingWebhookFeed": incoming_feed
    }


@router.post("/api/abdm/inbox/clear", tags=["ProDoc Inbox"])
async def clear_inbox_notifications():
    """Clear current inbox items (consents, HI transfers, webhook feed, care-context cutoff) while keeping patient mappings & tokens."""
    received.clear()
    seen_uuids_clear = __import__("store").seen_uuids
    seen_uuids_clear.clear()
    with get_db_connection() as conn:
        conn.execute("DELETE FROM abha_consent_requests")
        conn.execute("DELETE FROM abha_health_information_transfers")
        conn.execute("DELETE FROM abha_otp_sessions WHERE SessionKey LIKE %s", ("HIP_CONSENT%",))
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(MAX(Id), 0) AS max_id FROM abha_api_logs")
        row = cur.fetchone()
        max_log_id = int(row["max_id"] if isinstance(row, dict) else row[0]) if row else 0
        set_dashboard_min_log_id(max_log_id)
        cur.execute("SELECT COALESCE(MAX(Id), 0) AS max_id FROM abha_care_contexts")
        crow = cur.fetchone()
        max_cc_id = int(crow["max_id"] if isinstance(crow, dict) else crow[0]) if crow else 0
        set_inbox_min_care_context_id(max_cc_id)
        conn.commit()
    return {"success": True, "cleared": True, "minLogId": max_log_id, "minCareContextId": max_cc_id}


@router.get("/inbox", response_class=HTMLResponse, tags=["ProDoc Inbox"])
@router.get("/api/abdm/inbox", response_class=HTMLResponse, tags=["ProDoc Inbox"])
async def get_inbox_ui():
    """
    Renders the dedicated hospital screen for ProDoc HMIS.
    Can be embedded inside ProDoc WinForms using WebView2/WebBrowser or opened in browser.
    """
    import html as _html
    facility_label = _html.escape(f"{config.FACILITY_NAME} ({config.HIP_ID})")
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>ProDoc ABDM Notification Center</title>
<style>
  :root {
    --primary: #0F4C81;
    --primary-light: #EFF6FF;
    --success: #15803d;
    --warning: #b45309;
    --danger: #b91c1c;
    --dark: #0f172a;
    --border: #e2e8f0;
  }
  * { box-sizing: border-box; margin:0; padding:0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background: #f1f5f9; color: #1e293b; padding: 16px; }
  
  .header {
    background: #fff;
    padding: 16px 20px;
    border-radius: 10px;
    border: 1px solid var(--border);
    margin-bottom: 16px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 12px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.05);
  }
  .title-area h1 { font-size: 20px; color: var(--primary); font-weight: 700; display:flex; align-items:center; gap:8px; }
  .title-area p { font-size: 13px; color: #64748b; margin-top: 2px; }
  
  .badge-live {
    background: #dcfce7;
    color: #15803d;
    padding: 6px 12px;
    border-radius: 20px;
    font-size: 12px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    border: 1px solid #bbf7d0;
  }
  .dot { width: 8px; height: 8px; background: #16a34a; border-radius: 50%; animation: pulse 1.5s infinite; }
  @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.3; } 100% { opacity: 1; } }

  .stats-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }
  .stat-card {
    background: #fff;
    padding: 14px 18px;
    border-radius: 8px;
    border: 1px solid var(--border);
    box-shadow: 0 1px 2px rgba(0,0,0,0.03);
  }
  .stat-card.warn { border-left: 4px solid #f59e0b; }
  .stat-card.danger { border-left: 4px solid #ef4444; }
  .stat-card.green { border-left: 4px solid #10b981; }
  .stat-card.blue { border-left: 4px solid #3b82f6; }
  .stat-card.purple { border-left: 4px solid #8b5cf6; }
  .stat-num { font-size: 24px; font-weight: 800; color: var(--dark); }
  .stat-label { font-size: 12px; color: #64748b; font-weight: 500; text-transform: uppercase; letter-spacing: 0.5px; }

  .tabs-bar {
    display: flex;
    gap: 8px;
    margin-bottom: 14px;
    border-bottom: 2px solid #cbd5e1;
    padding-bottom: 2px;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
  }
  .tab-btn {
    padding: 8px 16px;
    background: none;
    border: none;
    font-size: 14px;
    font-weight: 600;
    color: #64748b;
    cursor: pointer;
    border-radius: 6px 6px 0 0;
  }
  .tab-btn.active {
    color: var(--primary);
    border-bottom: 3px solid var(--primary);
    background: #fff;
  }
  .tab-count {
    background: #e2e8f0;
    padding: 2px 7px;
    border-radius: 12px;
    font-size: 11px;
    margin-left: 4px;
  }
  .tab-btn.active .tab-count { background: var(--primary-light); color: var(--primary); }

  .filter-input {
    padding: 6px 12px;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    font-size: 12px;
    width: 220px;
  }

  .content-section { display: none; }
  .content-section.active { display: block; }

  .item-card {
    background: #fff;
    border-radius: 8px;
    border: 1px solid var(--border);
    padding: 14px 16px;
    margin-bottom: 10px;
    transition: all 0.2s;
    box-shadow: 0 1px 2px rgba(0,0,0,0.03);
  }
  .item-card:hover { border-color: #94a3b8; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.06); }
  .item-card.pending { border-left: 5px solid #f59e0b; }
  .item-card.failed { border-left: 5px solid #dc2626; background: #fffafa; }
  .item-card.completed { border-left: 5px solid #16a34a; }
  .item-card.feed { border-left: 5px solid #0284c7; }

  .item-header {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    margin-bottom: 6px;
    flex-wrap: wrap;
    gap: 6px;
  }
  .item-title { font-size: 15px; font-weight: 700; color: #1e293b; }
  .item-meta { font-size: 12px; color: #64748b; }
  .badge {
    padding: 3px 8px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: 700;
    display: inline-block;
  }
  .badge.pending { background: #fef3c7; color: #b45309; }
  .badge.failed { background: #fee2e2; color: #b91c1c; }
  .badge.err-abdm { background: #ffedd5; color: #c2410c; border: 1px solid #fdba74; }
  .badge.err-tech { background: #fae8ff; color: #86198f; border: 1px solid #f0abfc; }
  .badge.success { background: #dcfce7; color: #15803d; }
  .badge.blue { background: #e0f2fe; color: #0369a1; }
  .error-box {
    background: #fef2f2;
    border: 1px solid #fecaca;
    color: #991b1b;
    border-radius: 6px;
    padding: 8px 10px;
    margin-top: 6px;
    font-size: 12px;
  }
  
  .details-box {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 6px;
    padding: 8px 12px;
    margin-top: 8px;
    font-size: 12px;
  }
  pre.json-view {
    background: #0f172a;
    color: #e2e8f0;
    padding: 10px 12px;
    border-radius: 6px;
    font-size: 11px;
    font-family: Consolas, monospace;
    overflow-x: auto;
    max-height: 220px;
    margin-top: 8px;
  }
  .toggle-btn {
    background: none;
    border: none;
    color: #0284c7;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    margin-top: 6px;
    display: inline-block;
  }
  .toggle-btn:hover { text-decoration: underline; }

  .empty-state {
    text-align: center;
    padding: 40px 20px;
    background: #fff;
    border-radius: 8px;
    border: 1px dashed #cbd5e1;
    color: #64748b;
  }
  .action-btn {
    padding: 5px 12px;
    border: none;
    border-radius: 6px;
    font-size: 12px;
    font-weight: 700;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    transition: opacity 0.15s;
  }
  .action-btn:disabled { opacity: 0.6; cursor: not-allowed; }
  .action-btn.process { background: #0F4C81; color: #fff; }
  .action-btn.process:hover:not(:disabled) { background: #0b3a63; }
  .action-btn.view { background: #15803d; color: #fff; }
  .action-btn.view:hover:not(:disabled) { background: #166534; }
  .spinner {
    width: 12px; height: 12px;
    border: 2px solid rgba(255,255,255,0.4);
    border-top-color: #fff;
    border-radius: 50%;
    display: inline-block;
    animation: spin 0.7s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .timeline-list { margin-top: 6px; padding-left: 4px; border-left: 2px solid #cbd5e1; }
  .timeline-row { font-size: 11px; padding: 3px 0 3px 8px; color: #334155; }
  .timeline-row.step-ok { border-left: 2px solid #16a34a; margin-left: -2px; }
  .timeline-row.step-fail { border-left: 2px solid #dc2626; margin-left: -2px; color: #991b1b; }
  .timeline-row.step-skip { border-left: 2px solid #d97706; margin-left: -2px; color: #92400e; }
  .modal-backdrop {
    position: fixed; inset: 0; background: rgba(15, 23, 42, 0.55);
    display: none; align-items: center; justify-content: center; z-index: 9999; padding: 16px;
  }
  .modal-backdrop.open { display: flex; }
  .modal-card {
    background: #fff; width: 100%; max-width: 820px; max-height: 86vh;
    border-radius: 10px; box-shadow: 0 20px 45px rgba(0,0,0,0.25);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .modal-head {
    padding: 14px 18px; border-bottom: 1px solid #e2e8f0;
    display: flex; justify-content: space-between; align-items: center;
  }
  .modal-body { padding: 16px 18px; overflow-y: auto; font-size: 13px; }
  .rec-card {
    border: 1px solid #cbd5e1; border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; background: #fff;
  }
  .patient-banner {
    background: linear-gradient(135deg, #eff6ff 0%, #f8fafc 100%);
    border: 1px solid #bfdbfe; border-radius: 8px; padding: 12px 14px; margin-bottom: 14px;
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px;
  }
  .patient-banner-name { font-size: 16px; font-weight: 700; color: #0f172a; }
  .patient-banner-sub { font-size: 12px; color: #475569; margin-top: 2px; }
  .clin-meta-row {
    display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: #334155;
    margin-top: 6px; padding-bottom: 8px; border-bottom: 1px solid #e2e8f0;
  }
  .clin-sec { margin-top: 10px; }
  .clin-sec-title {
    font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px;
    color: #0F4C81; margin-bottom: 4px;
  }
  .clin-list { margin: 0 0 0 18px; padding: 0; font-size: 13px; color: #1e293b; }
  .clin-list li { margin-bottom: 2px; }
  .vital-chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .vital-chip {
    background: #f1f5f9; border: 1px solid #e2e8f0; border-radius: 6px;
    padding: 4px 9px; font-size: 12px; color: #0f172a;
  }
  .clin-table {
    width: 100%; border-collapse: collapse; margin-top: 4px; font-size: 12px;
  }
  .clin-table th {
    text-align: left; background: #f1f5f9; color: #334155; font-weight: 700;
    padding: 6px 8px; border: 1px solid #e2e8f0;
  }
  .clin-table td {
    padding: 6px 8px; border: 1px solid #e2e8f0; color: #1e293b;
  }
  .flag-abn {
    display: inline-block; padding: 1px 6px; border-radius: 4px;
    background: #fee2e2; color: #991b1b; font-weight: 700; font-size: 11px;
  }
  @media print {
    body > *:not(#viewRecordsModal) { display: none !important; }
    #viewRecordsModal { position: static; background: #fff; display: block !important; padding: 0; }
    .modal-card { max-width: 100%; max-height: none; box-shadow: none; border: none; }
    .no-print { display: none !important; }
  }
</style>
</head>
<body>

<div class="header">
  <div class="title-area">
    <h1>🏥 ProDoc HMIS ↔ ABDM Notification Center</h1>
    <p>Facility: <b>__FACILITY_LABEL__</b> | Middleware: <b>Python Event-Driven (Zero Polling)</b></p>
  </div>
  <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap">
    <span id="lastSyncedLabel" style="font-size:12px; color:#64748b">Syncing...</span>
    <div class="badge-live"><div class="dot"></div> WEBHOOK LIVE</div>
    <button onclick="refreshData(true)" style="padding:6px 14px; background:var(--primary); color:#fff; border:none; border-radius:6px; font-size:12px; font-weight:600; cursor:pointer">🔄 Refresh</button>
    <button onclick="clearInboxAll(this)" style="padding:6px 14px; background:#dc2626; color:#fff; border:none; border-radius:6px; font-size:12px; font-weight:600; cursor:pointer">🧹 Clear Inbox</button>
  </div>
</div>

<div class="stats-grid">
  <div class="stat-card warn" style="cursor:pointer" onclick="switchTabById('pendingTab')">
    <div class="stat-num" id="statPending">0</div>
    <div class="stat-label">⏳ Pending (HIU / Linking) <span id="statPendingWarn" style="color:#b45309;font-size:10px"></span></div>
  </div>
  <div class="stat-card purple" style="cursor:pointer" onclick="switchTabById('hipTab')">
    <div class="stat-num" id="statHip">0</div>
    <div class="stat-label">📤 HIP Data Transfers <span id="statHipWarn" style="color:#6d28d9;font-size:10px"></span></div>
  </div>
  <div class="stat-card danger" style="cursor:pointer" onclick="switchTabById('failedTab')">
    <div class="stat-num" id="statFailed">0</div>
    <div class="stat-label">❌ Errors / Failed</div>
  </div>
  <div class="stat-card green" style="cursor:pointer" onclick="switchTabById('completedTab')">
    <div class="stat-num" id="statCompleted">0</div>
    <div class="stat-label">✅ Completed / Records</div>
  </div>
  <div class="stat-card blue" style="cursor:pointer" onclick="switchTabById('feedTab')">
    <div class="stat-num" id="statFeed">0</div>
    <div class="stat-label">📥 Webhook Callbacks</div>
  </div>
</div>

<div class="tabs-bar">
  <div>
    <button id="btnPendingTab" class="tab-btn active" onclick="switchTab('pendingTab', this)">⏳ Pending (HIU) <span class="tab-count" id="countPendingTab">0</span></button>
    <button id="btnHipTab" class="tab-btn" onclick="switchTab('hipTab', this)">📤 HIP Data Transfers <span class="tab-count" id="countHipTab">0</span></button>
    <button id="btnFailedTab" class="tab-btn" onclick="switchTab('failedTab', this)">❌ Failed / Errors <span class="tab-count" id="countFailedTab">0</span></button>
    <button id="btnFeedTab" class="tab-btn" onclick="switchTab('feedTab', this)">📥 Live Webhook Data Feed <span class="tab-count" id="countFeedTab">0</span></button>
    <button id="btnCompletedTab" class="tab-btn" onclick="switchTab('completedTab', this)">✅ Completed / Granted <span class="tab-count" id="countCompletedTab">0</span></button>
  </div>
  <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap">
    <select id="categoryFilter" class="filter-input" style="width:170px" onchange="filterItems()">
      <option value="ALL">All Categories</option>
      <option value="ABDM_API_ACTIVITY">All ABDM API Calls &amp; M1/M2/M3</option>
      <option value="CARE_CONTEXT_LINKING">Care Context &amp; Link Token</option>
      <option value="CONSENT_REQUEST">Consent Requests</option>
      <option value="HEALTH_DATA_TRANSFER">Health Data Transfers</option>
    </select>
    <input type="text" id="searchInput" class="filter-input" placeholder="🔍 Search patient, ABHA, ref..." onkeyup="filterItems()"/>
  </div>
</div>

<!-- Tab 1: Pending -->
<div id="pendingTab" class="content-section active">
  <div id="pendingList"></div>
</div>

<!-- Tab 2: HIP Data Transfers -->
<div id="hipTab" class="content-section">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px">
    <div style="font-size:13px;color:#475569">Incoming ABDM HIP consent notifications &amp; data transfer requests (separate from HIU consent requests).</div>
    <a href="/hip-transfer" style="padding:6px 12px;background:#0F4C81;color:#fff;border-radius:6px;font-size:12px;font-weight:600;text-decoration:none">🖥️ Open HIP Console</a>
  </div>
  <div id="hipList"></div>
</div>

<!-- Tab 3: Failed / Errors -->
<div id="failedTab" class="content-section">
  <div id="failedList"></div>
</div>

<!-- Tab 2: Live Feed -->
<div id="feedTab" class="content-section">
  <div id="feedList"></div>
</div>

<!-- Tab 3: Completed -->
<div id="completedTab" class="content-section">
  <div id="completedList"></div>
</div>

<!-- Records Viewer Modal (Q5) -->
<div id="viewRecordsModal" class="modal-backdrop" onclick="if(event.target===this) closeRecordsModal()">
  <div class="modal-card">
    <div class="modal-head">
      <div>
        <h2 style="font-size:16px; color:#0F4C81">🩺 Clinical Health Records</h2>
        <div id="viewModalMeta" style="font-size:12px; color:#64748b; margin-top:2px"></div>
      </div>
      <div class="no-print" style="display:flex;gap:8px;align-items:center">
        <button onclick="window.print()" style="border:1px solid #cbd5e1;background:#fff;color:#0f172a;padding:5px 10px;border-radius:6px;cursor:pointer;font-weight:700">🖨️ Print</button>
        <button onclick="closeRecordsModal()" style="border:none;background:#e2e8f0;padding:5px 10px;border-radius:6px;cursor:pointer;font-weight:700">✕ Close</button>
      </div>
    </div>
    <div id="viewModalBody" class="modal-body"></div>
  </div>
</div>

<script>
let globalData = null;
let lastInboxSnap = "";
const openJsonIds = new Set();
const inFlightActions = new Set();
const alreadyRunningIds = new Set();

function esc(s){ return String(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function fmtIST(ts){
  if(!ts) return '-';
  try{
    const d=new Date(ts);
    if(isNaN(d.getTime())) return esc(ts);
    const ist=d.toLocaleString('en-IN',{timeZone:'Asia/Kolkata',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:true});
    return `<b>${ist} IST</b> <span style="color:#94a3b8">(${esc(ts)})</span>`;
  }catch(e){ return esc(ts); }
}

function switchTab(tabId, btn){
  document.querySelectorAll('.tab-btn').forEach(b=>b.classList.remove('active'));
  document.querySelectorAll('.content-section').forEach(s=>s.classList.remove('active'));
  if(btn) btn.classList.add('active');
  document.getElementById(tabId).classList.add('active');
}

function switchTabById(tabId){
  const map = {pendingTab:'btnPendingTab', hipTab:'btnHipTab', failedTab:'btnFailedTab', feedTab:'btnFeedTab', completedTab:'btnCompletedTab'};
  switchTab(tabId, document.getElementById(map[tabId]));
}

function toggleJson(id){
  const el = document.getElementById(id);
  if(!el) return;
  const show = (el.style.display==='none');
  el.style.display = show ? 'block' : 'none';
  if(show) openJsonIds.add(id); else openJsonIds.delete(id);
}

function fallbackCopy(text){
  const ta=document.createElement('textarea');
  ta.value=text;
  ta.style.position='fixed';
  ta.style.left='-9999px';
  document.body.appendChild(ta);
  ta.select();
  try{ document.execCommand('copy'); }catch(e){}
  document.body.removeChild(ta);
}

function copyFeedJson(btn, elId){
  const el = document.getElementById(elId);
  if(!el) return;
  const val = el.textContent || el.innerText;
  const orig = btn.innerHTML;
  btn.innerHTML = '✅ Copied!';
  const oldBg = btn.style.background;
  btn.style.background = '#15803d';
  const done = () => {
    setTimeout(() => {
      btn.innerHTML = orig;
      btn.style.background = oldBg;
    }, 2000);
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(val).then(done).catch(() => { fallbackCopy(val); done(); });
  } else {
    fallbackCopy(val);
    done();
  }
}

async function clearInboxAll(btn){
  if(!confirm('Clear current Inbox history & webhook feed? (Patient mappings and 180-day link tokens will stay saved)')) return;
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = 'Clearing...';
  try {
    await fetch('/api/abdm/inbox/clear', { method: 'POST' });
    lastInboxSnap = '';
    await refreshData(true);
  } catch(e) {
    alert('Failed to clear inbox: ' + e);
  } finally {
    btn.disabled = false;
    btn.innerHTML = orig;
  }
}

async function refreshData(force=false){
  const syncEl = document.getElementById('lastSyncedLabel');
  try {
    const res = await fetch('/api/abdm/notifications/inbox');
    const data = await res.json().catch(() => ({}));
    if(!res.ok){
      const errMsg = (data && (data.detail || data.message)) || ('HTTP ' + res.status);
      if(syncEl){
        syncEl.style.color = '#b91c1c';
        syncEl.textContent = 'Inbox sync error: ' + errMsg;
      }
      return;
    }
    if(syncEl){
      syncEl.style.color = '#64748b';
      const t = new Date().toLocaleTimeString('en-IN',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:true});
      syncEl.textContent = `Last synced: ${t} IST`;
    }
    // Ignore summary.timestamp so DOM only updates when actual inbox items change
    const cmp = Object.assign({}, data, {
      summary: Object.assign({}, data.summary || {}, { timestamp: "" })
    });
    const snap = JSON.stringify(cmp);
    if(!force && snap === lastInboxSnap) return;
    lastInboxSnap = snap;
    globalData = data;
    renderData();
  } catch(e) {
    console.error("Error refreshing inbox:", e);
    if(syncEl){
      syncEl.style.color = '#b91c1c';
      syncEl.textContent = 'Inbox connection error: ' + e;
    }
  }
}

function renderErrorBlock(item){
  if(!item.errorMessage && !item.errorSource) return '';
  const isAbdm = item.errorSource === 'ABDM_ERROR';
  const badgeCls = isAbdm ? 'err-abdm' : 'err-tech';
  const label = item.errorLabel || (isAbdm ? 'Error from ABDM Side' : 'Technical Error (Middleware)');
  return `<div class="error-box">
    <span class="badge ${badgeCls}">${esc(label)}</span>
    ${item.errorCode ? `<code style="margin-left:6px">${esc(item.errorCode)}</code>` : ''}
    <div style="margin-top:4px"><b>Reason:</b> ${esc(item.errorMessage)}</div>
  </div>`;
}

function renderPayloadBlock(item, domId){
  if(!item.requestPayload && !item.responsePayload) return '';
  const body = {
    ...(item.requestPayload ? { request: item.requestPayload } : {}),
    ...(item.responsePayload ? { response: item.responsePayload } : {}),
  };
  return `<div style="margin-top:4px">
    <button class="toggle-btn" onclick="toggleJson('${domId}')">👁️ View Request / Response Payload</button>
    <pre id="${domId}" class="json-view" style="display:${openJsonIds.has(domId)?'block':'none'}">${esc(JSON.stringify(body, null, 2))}</pre>
  </div>`;
}

function renderTimelineBlock(item, domId){
  const steps = item.completedSteps || [];
  if(!steps.length) return '';
  const rows = steps.map(s => {
    const st = String(s.status || '').toUpperCase();
    const cls = st === 'FAILED' ? 'step-fail' : (st.startsWith('SKIPPED') ? 'step-skip' : 'step-ok');
    const dur = (typeof s.durationMs === 'number') ? ` (${s.durationMs} ms)` : '';
    const err = s.error ? ` — <span style="color:#b91c1c">${esc(s.error)}</span>` : '';
    return `<div class="timeline-row ${cls}"><b>${esc(s.label || s.name)}</b> <code>${esc(st)}</code>${esc(dur)} | ${fmtIST(s.timestamp)}${err}</div>`;
  }).join('');
  return `<div style="margin-top:4px">
    <button class="toggle-btn" onclick="toggleJson('${domId}')">🕒 Step Timeline (${steps.length})</button>
    <div id="${domId}" class="timeline-list" style="display:${openJsonIds.has(domId)?'block':'none'}">${rows}</div>
  </div>`;
}

function renderActionBtn(item){
  const act = item.action;
  const busy = inFlightActions.has(item.id);
  const runningRemote = alreadyRunningIds.has(item.id);
  const btns = [];
  if(act === 'PROCESS'){
    btns.push(`<button class="action-btn process" ${(busy || runningRemote)?'disabled':''} onclick='runProcessAction(${JSON.stringify(item.consentRequestId||item.id)}, ${JSON.stringify(item.consentId||"")}, ${JSON.stringify(item.patientId||"")}, ${JSON.stringify(item.transactionId||"")}, ${JSON.stringify(item.id)})'>
      ${(busy || runningRemote) ? '<span class="spinner"></span> In progress...' : '▶ Process'}
    </button>`);
  }
  if(act === 'VIEW'){
    btns.push(`<button class="action-btn view" ${busy?'disabled':''} onclick='runViewAction(${JSON.stringify(item.consentRequestId||item.id)}, ${JSON.stringify(item.patientId||"")}, ${JSON.stringify(item.transactionId||"")}, ${JSON.stringify(item.id)})'>
      ${busy ? '<span class="spinner"></span> Loading...' : '👁️ VIEW'}
    </button>`);
  }
  if(!act && item.canResumeHiu){
    btns.push(`<button class="action-btn process" style="background:#0369a1" ${(busy || runningRemote)?'disabled':''} onclick='runResumeHiuAction(${JSON.stringify(item.consentRequestId||item.id)}, ${JSON.stringify(item.patientId||"")}, ${JSON.stringify(item.id)})'>
      ${(busy || runningRemote) ? '<span class="spinner"></span> In progress...' : '↻ Resume HIU'}
    </button>`);
  }
  return btns.join(' ');
}

async function runResumeHiuAction(consentRequestId, patientId, rowId){
  if(inFlightActions.has(rowId) || alreadyRunningIds.has(rowId)) return;
  inFlightActions.add(rowId);
  renderData();
  try {
    const res = await fetch('/api/abdm/hiu/flow/auto', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ consentRequestId, patientId, forceRetry: false })
    });
    const data = await res.json();
    if(data && data.alreadyRunning){
      alreadyRunningIds.add(rowId);
      setTimeout(() => { alreadyRunningIds.delete(rowId); refreshData(true); }, __INBOX_REFRESH_MS__);
      return;
    }
    alreadyRunningIds.delete(rowId);
    if(!res.ok || data.success === false){
      alert(data.message || (data.detail && data.detail.message) || 'HIU resume flow failed');
    }
  } catch(e) {
    alert('Failed to resume HIU flow: ' + e);
  } finally {
    inFlightActions.delete(rowId);
    lastInboxSnap = '';
    await refreshData(true);
  }
}

async function runProcessAction(consentRequestId, consentId, patientId, transactionId, rowId){
  if(inFlightActions.has(rowId) || alreadyRunningIds.has(rowId)) return;
  inFlightActions.add(rowId);
  renderData();
  try {
    const res = await fetch('/api/abdm/hip/flow/process', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ consentRequestId, consentId, patientId, transactionId })
    });
    const data = await res.json();
    if(data && data.alreadyRunning){
      alreadyRunningIds.add(rowId);
      setTimeout(() => { alreadyRunningIds.delete(rowId); refreshData(true); }, __INBOX_REFRESH_MS__);
      return;
    }
    alreadyRunningIds.delete(rowId);
    if(!res.ok || data.success === false){
      alert(data.message || (data.detail && data.detail.message) || 'HIP Process flow failed');
    }
  } catch(e) {
    alert('Failed to execute HIP Process flow: ' + e);
  } finally {
    inFlightActions.delete(rowId);
    lastInboxSnap = '';
    await refreshData(true);
  }
}

function cleanText(v){
  if(v === null || v === undefined) return '';
  const s = String(v).trim();
  if(!s || s.toLowerCase() === 'null' || s.toLowerCase() === 'undefined' || s.toLowerCase() === 'none') return '';
  return s;
}

function _stripSensitive(obj){
  if(!obj || typeof obj !== 'object') return obj;
  if(Array.isArray(obj)) return obj.map(_stripSensitive);
  const out = {};
  for(const [k,v] of Object.entries(obj)){
    const kl = k.toLowerCase().replace(/[^a-z]/g, '');
    if(['priv','privatekey','nonce','keymaterial','linktoken','clientsecret','password','authorization','accesstoken','token','jwt'].includes(kl)) continue;
    out[k] = _stripSensitive(v);
  }
  return out;
}

function closeRecordsModal(){
  document.getElementById('viewRecordsModal').classList.remove('open');
}

function renderListSection(title, items){
  if(!Array.isArray(items) || !items.length) return '';
  const lis = items.map(it => cleanText(it)).filter(Boolean).map(it => `<li>${esc(it)}</li>`).join('');
  if(!lis) return '';
  return `<div class="clin-sec"><div class="clin-sec-title">${esc(title)}</div><ul class="clin-list">${lis}</ul></div>`;
}

function renderReadableRecordCard(r, i){
  const rd = (r && r.readable && typeof r.readable === 'object') ? r.readable : {};
  const hiDisplay = cleanText(rd.hiTypeDisplay) || cleanText(r.hiType) || 'Health Record';
  const title = cleanText(rd.title) || cleanText(r.title) || hiDisplay;
  const dateStr = cleanText(rd.dateDisplay) || cleanText(r.recordDate) || cleanText(r.createdDate) || '-';
  const doctor = cleanText(rd.doctor);
  const facility = cleanText(rd.facility);
  const ccRef = cleanText(rd.careContextReference) || cleanText(r.careContextReference);
  const sec = (rd.sections && typeof rd.sections === 'object') ? rd.sections : {};

  let metaBits = `<span>📅 <b>${esc(dateStr)}</b></span>`;
  if(doctor) metaBits += `<span>👨‍⚕️ ${esc(doctor)}</span>`;
  if(facility) metaBits += `<span>🏥 ${esc(facility)}</span>`;
  if(ccRef) metaBits += `<span>Ref: <code>${esc(ccRef)}</code></span>`;

  let bodyHtml = '';
  bodyHtml += renderListSection('Chief Complaints', sec.chiefComplaints);
  if(Array.isArray(sec.vitals) && sec.vitals.length){
    const chips = sec.vitals.map(v => {
      const lbl = cleanText(v && v.label);
      const val = cleanText(v && v.value);
      return (lbl && val) ? `<span class="vital-chip"><b>${esc(lbl)}:</b> ${esc(val)}</span>` : '';
    }).filter(Boolean).join('');
    if(chips) bodyHtml += `<div class="clin-sec"><div class="clin-sec-title">Vitals</div><div class="vital-chips">${chips}</div></div>`;
  }
  bodyHtml += renderListSection('Diagnosis', sec.diagnosis);
  bodyHtml += renderListSection('Allergies', sec.allergies);
  bodyHtml += renderListSection('Procedures', sec.procedures);

  const meds = Array.isArray(rd.medications) ? rd.medications : [];
  if(meds.length){
    const mRows = meds.map(m => `<tr>
      <td><b>${esc(cleanText(m.drug) || '-')}</b></td>
      <td>${esc(cleanText(m.dose) || '-')}</td>
      <td>${esc(cleanText(m.frequency) || '-')}</td>
      <td>${esc(cleanText(m.duration) || '-')}</td>
    </tr>`).join('');
    bodyHtml += `<div class="clin-sec"><div class="clin-sec-title">Medications</div>
      <table class="clin-table"><thead><tr><th>Drug</th><th>Dose</th><th>Frequency</th><th>Duration</th></tr></thead><tbody>${mRows}</tbody></table></div>`;
  }

  const labs = Array.isArray(rd.labs) ? rd.labs : [];
  if(labs.length){
    const lRows = labs.map(l => {
      const flg = cleanText(l.abnormalFlag);
      const flgHtml = flg ? `<span class="flag-abn">${esc(flg)}</span>` : '-';
      return `<tr>
        <td><b>${esc(cleanText(l.test) || '-')}</b></td>
        <td>${esc(cleanText(l.result) || '-')}</td>
        <td>${esc(cleanText(l.unit) || '-')}</td>
        <td>${esc(cleanText(l.referenceRange) || '-')}</td>
        <td>${flgHtml}</td>
      </tr>`;
    }).join('');
    bodyHtml += `<div class="clin-sec"><div class="clin-sec-title">Lab Results</div>
      <table class="clin-table"><thead><tr><th>Test</th><th>Result</th><th>Unit</th><th>Reference Range</th><th>Flag</th></tr></thead><tbody>${lRows}</tbody></table></div>`;
  }

  bodyHtml += renderListSection('Advice & Follow-up', sec.adviceAndFollowUp);

  const others = Array.isArray(rd.otherResources) ? rd.otherResources : [];
  for(const ot of others){
    const flds = Array.isArray(ot && ot.fields) ? ot.fields : [];
    const pairs = flds.map(f => {
      const lbl = cleanText(f && f.label);
      const val = cleanText(f && f.value);
      return (lbl && val) ? `<li><b>${esc(lbl)}:</b> ${esc(val)}</li>` : '';
    }).filter(Boolean).join('');
    if(pairs){
      bodyHtml += `<div class="clin-sec"><div class="clin-sec-title">${esc(cleanText(ot.heading) || cleanText(ot.resourceType) || 'Clinical Details')}</div><ul class="clin-list">${pairs}</ul></div>`;
    }
  }

  if(!bodyHtml){
    bodyHtml = `<div style="font-size:12px;color:#64748b;margin-top:8px">Structured clinical record available in raw view.</div>`;
  }

  const safeRaw = _stripSensitive(r.fhirBundle || r.data || r);
  const domId = 'modal_fhir_' + i;
  return `<div class="rec-card">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
      <b style="font-size:14px;color:#0f172a">${esc(title)}</b>
      <span class="badge success">${esc(hiDisplay)}</span>
    </div>
    <div class="clin-meta-row">${metaBits}</div>
    ${bodyHtml}
    <div class="no-print" style="margin-top:10px">
      <button class="toggle-btn" onclick="toggleJson('${domId}')">👁️ Show raw data</button>
      <pre id="${domId}" class="json-view" style="display:none">${esc(JSON.stringify(safeRaw, null, 2))}</pre>
    </div>
  </div>`;
}

async function runViewAction(consentRequestId, patientId, transactionId, rowId){
  if(inFlightActions.has(rowId)) return;
  inFlightActions.add(rowId);
  renderData();
  try {
    const res = await fetch('/api/abdm/hiu/flow/view', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ consentRequestId, patientId, transactionId })
    });
    const data = await res.json();
    if(!res.ok || data.success === false){
      alert(data.message || (data.detail && data.detail.message) || 'Failed to fetch health records');
      return;
    }
    const metaEl = document.getElementById('viewModalMeta');
    const bodyEl = document.getElementById('viewModalBody');
    const recs = data.records || [];
    const pSum = (data.patientSummary && typeof data.patientSummary === 'object') ? data.patientSummary : {};
    const pName = cleanText(pSum.name);
    const pAgeGender = cleanText(pSum.ageGender);
    const pAbha = cleanText(pSum.abhaAddress);
    metaEl.textContent = `Transaction: ${cleanText(data.transactionId) || '-'} | Status: ${cleanText(data.status) || '-'} | Records: ${data.totalRecords || recs.length || 0}`;

    let headerBanner = '';
    if(pName || pAgeGender || pAbha){
      const subParts = [pAgeGender, pAbha ? `ABHA: ${pAbha}` : ''].filter(Boolean);
      headerBanner = `<div class="patient-banner">
        <div>
          <div class="patient-banner-name">${esc(pName || ('Patient #' + (cleanText(data.patientId) || '-')))}</div>
          ${subParts.length ? `<div class="patient-banner-sub">${esc(subParts.join('  |  '))}</div>` : ''}
        </div>
        <div style="font-size:12px;color:#1e3a8a;font-weight:600">Patient ID: ${esc(cleanText(data.patientId) || '-')}</div>
      </div>`;
    }

    if(!recs.length){
      bodyEl.innerHTML = headerBanner + `<div class="empty-state">${esc(cleanText(data.message) || 'No decrypted records available yet.')}</div>`;
    } else {
      bodyEl.innerHTML = headerBanner + recs.map((r, i) => renderReadableRecordCard(r, i)).join('');
    }
    document.getElementById('viewRecordsModal').classList.add('open');
  } catch(e) {
    alert('Failed to load records: ' + e);
  } finally {
    inFlightActions.delete(rowId);
    renderData();
  }
}

function renderData(){
  if(!globalData) return;
  const winX = window.scrollX || window.pageXOffset || 0;
  const winY = window.scrollY || window.pageYOffset || 0;
  const d = globalData;
  const sum = d.summary || {};

  const pArr = (d.pendingRequests || []).filter(p => p.direction !== 'HIP');
  const hArr = d.hipTransferRequests || [];
  const fArr = d.failedRequests || [];
  const cArr = (d.completedRequests || []).filter(c => c.direction !== 'HIP');
  const wArr = d.incomingWebhookFeed || [];
  for(const cItem of [...fArr, ...cArr, ...hArr.filter(h => !h.isPending && !h.isFailed)]){
    if(cItem && cItem.id) alreadyRunningIds.delete(cItem.id);
  }

  // Exact 1-to-1 synchronized counts between top stat cards and tab badges
  document.getElementById('statPending').textContent = pArr.length;
  document.getElementById('statHip').textContent = hArr.length;
  document.getElementById('statFailed').textContent = fArr.length;
  document.getElementById('statCompleted').textContent = cArr.length;
  document.getElementById('statFeed').textContent = wArr.length;
  const warnCnt = sum.totalPendingWarnings || 0;
  document.getElementById('statPendingWarn').textContent = warnCnt ? `(${warnCnt} with warning)` : '';
  const hipPendCnt = sum.totalHipPending || 0;
  document.getElementById('statHipWarn').textContent = hipPendCnt ? `(${hipPendCnt} pending)` : '';

  document.getElementById('countPendingTab').textContent = pArr.length;
  document.getElementById('countHipTab').textContent = hArr.length;
  document.getElementById('countFailedTab').textContent = fArr.length;
  document.getElementById('countFeedTab').textContent = wArr.length;
  document.getElementById('countCompletedTab').textContent = cArr.length;

  // 1. Render Pending
  const pList = document.getElementById('pendingList');
  if(pArr.length === 0){
    pList.innerHTML = `<div class="empty-state"><h3>🎉 Zero Pending Action Items!</h3><p style="margin-top:4px">All incoming patient consent requests and care context transfers are fully processed.</p></div>`;
  } else {
    pList.innerHTML = pArr.map((p, idx)=>`
      <div class="item-card pending search-target" data-cat="${esc(p.category)}">
        <div class="item-header">
          <div>
            <div class="item-title">⚠️ ${esc(p.title)}</div>
            <div class="item-meta">Patient: <b>${esc(p.patientName)}</b> (ID: <code>${esc(p.patientId)}</code>) | ABHA: <b>${esc(p.abhaAddress)}</b></div>
          </div>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap">
            ${renderActionBtn(p)}
            ${p.errorLabel ? `<span class="badge ${p.errorSource==='ABDM_ERROR'?'err-abdm':'err-tech'}">${esc(p.errorLabel)}</span>` : ''}
            <span class="badge pending">${esc(p.flowStatus || p.status)}</span>
          </div>
        </div>
        <div class="details-box">
          <b>Summary:</b> ${esc(p.summary)}<br>
          <span style="color:#b45309"><b>Action Required:</b> ${esc(p.actionHint)}</span>
          ${renderErrorBlock(p)}
          ${renderTimelineBlock(p, 'tl_pend_'+idx)}
          ${renderPayloadBlock(p, 'json_pend_'+idx)}
          <div style="font-size:11px; color:#64748b; margin-top:4px">Request ID: <code>${esc(p.id)}</code> | Timestamp: ${fmtIST(p.timestamp)}</div>
        </div>
      </div>
    `).join('');
  }

  // 1b. Render Dedicated HIP Data Transfers Tab
  const hipList = document.getElementById('hipList');
  if(hArr.length === 0){
    hipList.innerHTML = `<div class="empty-state"><h3>📤 No HIP Data Transfer Requests Yet</h3><p style="margin-top:4px">When a patient or external HIU requests records from your HIP, it will appear here separately with a Process button.</p></div>`;
  } else {
    hipList.innerHTML = hArr.map((h, idx)=>{
      const cardCls = h.isFailed ? 'failed' : (h.isPending ? 'pending' : 'completed');
      const badgeCls = h.isFailed ? 'failed' : (h.isPending ? 'pending' : 'success');
      const icon = h.isFailed ? '❌' : (h.isPending ? '📤' : '✅');
      const ccChips = (h.careContexts||[]).map(ref=>`<code style="margin-right:4px">${esc(ref)}</code>`).join('') || '<span style="color:#64748b">All consented records</span>';
      return `<div class="item-card ${cardCls} search-target" data-cat="${esc(h.category)}">
        <div class="item-header">
          <div>
            <div class="item-title">${icon} ${esc(h.title)}</div>
            <div class="item-meta">Patient: <b>${esc(h.patientName)}</b> (ID: <code>${esc(h.patientId)}</code>) | ABHA: <b>${esc(h.abhaAddress)}</b></div>
          </div>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap">
            ${renderActionBtn(h)}
            <span class="badge ${badgeCls}">${esc(h.flowStatus || h.status)}</span>
          </div>
        </div>
        <div class="details-box">
          <b>Summary:</b> ${esc(h.summary)}<br>
          <b>Care Contexts:</b> ${ccChips}<br>
          ${h.hiTypes&&h.hiTypes.length ? `<b>HI Types:</b> ${esc(h.hiTypes.join(', '))}<br>` : ''}
          ${h.dataPushUrl ? `<b>Push Target:</b> <code>${esc(h.dataPushUrl)}</code><br>` : ''}
          <span style="color:${h.isFailed?'#b91c1c':(h.isPending?'#b45309':'#15803d')}"><b>Status:</b> ${esc(h.actionHint)}</span>
          ${h.isPending ? `<div style="margin-top:8px">${renderActionBtn(h)}</div>` : ''}
          ${renderErrorBlock(h)}
          ${renderTimelineBlock(h, 'tl_hip_'+idx)}
          ${renderPayloadBlock(h, 'json_hip_'+idx)}
          <div style="font-size:11px; color:#64748b; margin-top:4px">Consent ID: <code>${esc(h.consentId || h.id)}</code> | Txn: <code>${esc(h.transactionId || '-')}</code> | Updated: ${fmtIST(h.timestamp)}</div>
        </div>
      </div>`;
    }).join('');
  }

  // 1c. Render Failed / Errors
  const errList = document.getElementById('failedList');
  if((d.failedRequests||[]).length === 0){
    errList.innerHTML = `<div class="empty-state"><h3>✅ Zero Failed / Errored Requests!</h3><p style="margin-top:4px">Any ABDM rejections or middleware technical errors will appear here.</p></div>`;
  } else {
    errList.innerHTML = fArr.map((f, idx)=>`
      <div class="item-card failed search-target" data-cat="${esc(f.category)}">
        <div class="item-header">
          <div>
            <div class="item-title">❌ ${esc(f.title)}</div>
            <div class="item-meta">Patient: <b>${esc(f.patientName)}</b> (ID: <code>${esc(f.patientId)}</code>) | ABHA: <b>${esc(f.abhaAddress)}</b></div>
          </div>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap">
            ${renderActionBtn(f)}
            ${f.errorLabel ? `<span class="badge ${f.errorSource==='ABDM_ERROR'?'err-abdm':'err-tech'}">${esc(f.errorLabel)}</span>` : ''}
            <span class="badge failed">${esc(f.flowStatus || f.status)}</span>
          </div>
        </div>
        <div class="details-box">
          <b>Summary:</b> ${esc(f.summary)}
          ${renderErrorBlock(f)}
          ${renderTimelineBlock(f, 'tl_fail_'+idx)}
          ${renderPayloadBlock(f, 'json_fail_'+idx)}
          <div style="font-size:11px; color:#64748b; margin-top:4px">ID: <code>${esc(f.id)}</code> | Updated: ${fmtIST(f.errorAt || f.timestamp)}</div>
        </div>
      </div>
    `).join('');
  }

  // 2. Render Webhook Feed
  const fList = document.getElementById('feedList');
  if((d.incomingWebhookFeed||[]).length === 0){
    fList.innerHTML = `<div class="empty-state"><h3>⏳ Waiting for Webhook Calls...</h3><p style="margin-top:4px">Incoming ABDM Gateway callbacks will appear here in real time.</p></div>`;
  } else {
    fList.innerHTML = wArr.map((f, idx)=>`
      <div class="item-card feed search-target" data-cat="${esc(f.category)}">
        <div class="item-header">
          <div>
            <div class="item-title">📥 ${esc(f.method)} <code>${esc(f.path)}</code></div>
            <div class="item-meta">Received: ${fmtIST(f.timestamp)} | Request ID: <code>${esc(f.requestId)}</code></div>
          </div>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap">
            <button class="toggle-btn" style="background:#0891b2;color:#fff;padding:3px 10px;border-radius:4px;font-size:11px" onclick="copyFeedJson(this, 'json_feed_${idx}')">📋 Copy Webhook Response</button>
            <span class="badge success">🔔 ${esc(f.listenerConfirmation)}</span>
            <span class="badge blue">${esc(f.matchedRequest)}</span>
          </div>
        </div>
        ${f.abhaAddress ? `<div style="font-size:12px; margin-top:2px"><b>ABHA Address:</b> ${esc(f.abhaAddress)}</div>` : ''}
        <div style="margin-top:6px; display:flex; gap:8px; align-items:center">
          <button class="toggle-btn" onclick="toggleJson('json_feed_${idx}')">👁️ View Raw Webhook JSON</button>
          <button class="toggle-btn" style="color:#0891b2;font-size:11px" onclick="copyFeedJson(this, 'json_feed_${idx}')">📋 Copy JSON</button>
        </div>
        <pre id="json_feed_${idx}" class="json-view" style="display:${openJsonIds.has('json_feed_'+idx)?'block':'none'}">${esc(JSON.stringify(f.payload, null, 2))}</pre>
      </div>
    `).join('');
  }

  // 3. Render Completed
  const cList = document.getElementById('completedList');
  if(cArr.length === 0){
    cList.innerHTML = `<div class="empty-state"><h3>No completed history yet</h3></div>`;
  } else {
    cList.innerHTML = cArr.map((c, idx)=>{
      const isDecision = Boolean(c.isPatientDecision || ['DENIED','REVOKED','EXPIRED'].includes((c.status||'').toUpperCase()));
      const badgeCls = isDecision ? 'pending' : 'success';
      const icon = isDecision ? 'ℹ️' : '✅';
      const hintColor = isDecision ? '#b45309' : '#15803d';
      return `<div class="item-card completed search-target" data-cat="${esc(c.category)}">
        <div class="item-header">
          <div>
            <div class="item-title">${icon} ${esc(c.title)}</div>
            <div class="item-meta">Patient: <b>${esc(c.patientName)}</b> (ID: <code>${esc(c.patientId)}</code>) | ABHA: <b>${esc(c.abhaAddress)}</b></div>
          </div>
          <div style="display:flex; gap:6px; align-items:center; flex-wrap:wrap">
            ${renderActionBtn(c)}
            <span class="badge ${badgeCls}">${esc(c.flowStatus || c.status)}</span>
          </div>
        </div>
        <div class="details-box">
          <b>Details:</b> ${esc(c.summary)}<br>
          <span style="color:${hintColor}"><b>Status:</b> ${esc(c.actionHint)}</span>
          ${c.action === 'VIEW' ? `<div style="margin-top:8px"><button class="action-btn view" ${inFlightActions.has(c.id)?'disabled':''} onclick='runViewAction(${JSON.stringify(c.consentRequestId||c.id)}, ${JSON.stringify(c.patientId||"")}, ${JSON.stringify(c.transactionId||"")}, ${JSON.stringify(c.id)})'>${inFlightActions.has(c.id) ? '<span class="spinner"></span> Loading...' : `👁️ View Health Records (${esc(c.recordCount || 0)})`}</button></div>` : ''}
          ${c.artefacts&&c.artefacts.length ? `<br><b>Artefact ID(s):</b> <code>${esc(c.artefacts.join(', '))}</code>` : ''}
          ${renderTimelineBlock(c, 'tl_comp_'+idx)}
          ${renderPayloadBlock(c, 'json_comp_'+idx)}
          <div style="font-size:11px; color:#64748b; margin-top:4px">ID: <code>${esc(c.id)}</code> | Updated: ${fmtIST(c.timestamp)}</div>
        </div>
      </div>`;
    }).join('');
  }
  filterItems();
  window.scrollTo(winX, winY);
  requestAnimationFrame(()=>window.scrollTo(winX, winY));
}

function filterItems(){
  const query = (document.getElementById('searchInput').value||'').toLowerCase().trim();
  const cat = (document.getElementById('categoryFilter')||{}).value || 'ALL';
  const sections = [
    ['pendingList', 'countPendingTab', 'statPending'],
    ['hipList', 'countHipTab', 'statHip'],
    ['failedList', 'countFailedTab', 'statFailed'],
    ['feedList', 'countFeedTab', 'statFeed'],
    ['completedList', 'countCompletedTab', 'statCompleted'],
  ];
  sections.forEach(([listId, tabCntId, statId]) => {
    const container = document.getElementById(listId);
    if(!container) return;
    const cards = container.querySelectorAll('.search-target');
    if(!cards.length) return;
    let vis = 0;
    cards.forEach(el => {
      const txt = el.innerText.toLowerCase();
      const elCat = el.getAttribute('data-cat') || '';
      const catOk = (cat === 'ALL') || (elCat === cat) || (listId === 'feedList');
      const txtOk = !query || txt.includes(query);
      const show = catOk && txtOk;
      el.style.display = show ? 'block' : 'none';
      if(show) vis++;
    });
    const tabEl = document.getElementById(tabCntId);
    const statEl = document.getElementById(statId);
    if(tabEl) tabEl.textContent = vis;
    if(statEl) statEl.textContent = vis;
  });
}

refreshData();
setInterval(refreshData, __INBOX_REFRESH_MS__);
</script>
</body>
</html>""".replace("__FACILITY_LABEL__", facility_label).replace("__INBOX_REFRESH_MS__", str(config.INBOX_REFRESH_INTERVAL_MS))
    return html


@router.get("/hip-transfer", response_class=HTMLResponse, tags=["HIP Data Transfer"])
@router.get("/api/abdm/hip-transfer", response_class=HTMLResponse, tags=["HIP Data Transfer"])
async def get_hip_transfer_screen():
    """
    Single-screen HIP Data Transfer UI for ProDoc HMIS (WinForms WebView2 or Browser).
    Lists incoming ABDM HIP consents/data requests and provides 1-click encrypted transfer.
    """
    import html as _html
    facility_label = _html.escape(f"{config.FACILITY_NAME} ({config.HIP_ID})")
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>ProDoc ABDM - HIP Data Transfer</title>
<style>
  :root { --primary:#0F4C81; --bg:#f1f5f9; --card:#fff; --border:#e2e8f0; --ok:#15803d; --warn:#b45309; --err:#b91c1c; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif; background:var(--bg); color:#1e293b; padding:16px; }
  .header { background:var(--card); padding:16px 20px; border-radius:10px; border:1px solid var(--border); margin-bottom:16px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }
  .header h1 { font-size:20px; color:var(--primary); }
  .header p { font-size:13px; color:#64748b; margin-top:2px; }
  .toolbar { background:var(--card); padding:12px 16px; border-radius:10px; border:1px solid var(--border); margin-bottom:14px; display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
  input { padding:8px 12px; border:1px solid var(--border); border-radius:6px; font-size:13px; }
  .btn { padding:8px 14px; border:none; border-radius:6px; font-size:13px; font-weight:600; cursor:pointer; }
  .btn-primary { background:var(--primary); color:#fff; }
  .btn-primary:hover { background:#0c3b64; }
  .btn-secondary { background:#e2e8f0; color:#1e293b; }
  .banner { padding:12px 16px; border-radius:8px; margin-bottom:14px; display:none; font-size:13px; font-weight:600; }
  .banner.ok { display:block; background:#dcfce7; color:var(--ok); border:1px solid #86efac; }
  .banner.err { display:block; background:#fee2e2; color:var(--err); border:1px solid #fca5a5; }
  .table-wrap { background:var(--card); border:1px solid var(--border); border-radius:10px; overflow:auto; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:12px 14px; border-bottom:1px solid var(--border); vertical-align:top; }
  th { background:#f8fafc; color:#475569; font-weight:600; font-size:12px; text-transform:uppercase; }
  .badge { display:inline-block; padding:3px 9px; border-radius:999px; font-size:11px; font-weight:700; }
  .st-COMPLETED, .st-TRANSFERRED { background:#dcfce7; color:var(--ok); }
  .st-FAILED { background:#fee2e2; color:var(--err); }
  .st-REQUESTED, .st-CONSENT_GRANTED { background:#fef3c7; color:var(--warn); }
  .chip { display:inline-block; background:#eff6ff; color:#1d4ed8; padding:2px 7px; border-radius:5px; font-size:11px; margin:2px 3px 2px 0; }
  code { background:#f1f5f9; padding:2px 5px; border-radius:4px; font-size:11px; }
</style>
</head>
<body>
<div class="header">
  <div>
    <h1>HIP Data Transfer Console</h1>
    <p>__FACILITY_LABEL__ &mdash; Outbound Consented Health Record Sharing (1-Click Flow)</p>
  </div>
  <div style="display:flex; gap:8px;">
    <a href="/inbox" class="btn btn-secondary" style="text-decoration:none;">Open Live Inbox</a>
    <button class="btn btn-secondary" onclick="loadRequests()">Refresh</button>
  </div>
</div>

<div class="toolbar">
  <input id="filterPid" placeholder="Filter by Patient ID or ABHA..." oninput="renderRows()" style="min-width:220px;"/>
  <span style="flex:1"></span>
  <input id="quickPid" placeholder="Patient ID (e.g. 14)" style="width:150px;"/>
  <button class="btn btn-primary" onclick="executeTransfer(document.getElementById('quickPid').value, '', '')">1-Click Send by Patient ID</button>
</div>

<div id="statusBanner" class="banner"></div>

<div class="table-wrap">
  <table>
    <thead>
      <tr>
        <th>Patient</th>
        <th>Consented Care Contexts</th>
        <th>HI Types &amp; Date Range</th>
        <th>IDs (Consent / Txn)</th>
        <th>Status</th>
        <th>Action</th>
      </tr>
    </thead>
    <tbody id="reqBody">
      <tr><td colspan="6" style="text-align:center;color:#64748b;padding:24px;">Loading HIP transfer requests...</td></tr>
    </tbody>
  </table>
</div>

<script>
let allRows = [];
function esc(s){ return String(s||'').replace(/[&<>"']/g, m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
function showBanner(msg, ok){
  const b = document.getElementById('statusBanner');
  b.className = 'banner ' + (ok ? 'ok' : 'err');
  b.textContent = msg;
}
async function loadRequests(){
  try{
    const r = await fetch('/api/abdm/hip/requests');
    const d = await r.json();
    allRows = d.requests || [];
    renderRows();
  }catch(e){
    showBanner('Failed to load requests: ' + e, false);
  }
}
function renderRows(){
  const q = (document.getElementById('filterPid').value || '').toLowerCase().trim();
  const rows = allRows.filter(x => !q || String(x.patientId).toLowerCase().includes(q) || String(x.abhaAddress).toLowerCase().includes(q) || String(x.patientName).toLowerCase().includes(q));
  const tbody = document.getElementById('reqBody');
  if(!rows.length){
    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;color:#64748b;padding:24px;">No incoming HIP consent or health-info transfer requests yet.</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map(r => {
    const ccs = (r.careContexts || []).map(c => `<span class="chip">${esc(c)}</span>`).join('') || '<span style="color:#94a3b8;">All registered</span>';
    const his = (r.hiTypes || []).map(h => `<span class="chip" style="background:#f3e8ff;color:#6b21a8;">${esc(h)}</span>`).join('');
    const dr = (r.dateRange && (r.dateRange.from || r.dateRange.to)) ? `<div style="font-size:11px;color:#64748b;margin-top:4px;">${esc((r.dateRange.from||'').slice(0,10))} to ${esc((r.dateRange.to||'').slice(0,10))}</div>` : '';
    const err = r.errorMessage ? `<div style="font-size:11px;color:#b91c1c;margin-top:4px;">${esc(r.errorMessage)}</div>` : '';
    return `<tr>
      <td><strong>#${esc(r.patientId)} - ${esc(r.patientName)}</strong><div style="font-size:12px;color:#64748b;">${esc(r.abhaAddress)}</div></td>
      <td>${ccs}</td>
      <td>${his}${dr}</td>
      <td><div>Consent: <code>${esc(r.consentId || '-')}</code></div><div style="margin-top:4px;">Txn: <code>${esc(r.transactionId || '-')}</code></div></td>
      <td><span class="badge st-${esc(r.status)}">${esc(r.status)}</span><div style="font-size:11px;color:#64748b;margin-top:4px;">Records: ${esc(r.recordCount)}</div>${err}</td>
      <td><button class="btn btn-primary" onclick="executeTransfer('${esc(r.patientId)}','${esc(r.consentId)}','${esc(r.transactionId)}')">Send Consented Records</button></td>
    </tr>`;
  }).join('');
}
async function executeTransfer(pid, cid, tid){
  if(!pid && !cid && !tid){ showBanner('Enter a Patient ID first.', false); return; }
  showBanner('Executing encrypted HIP data transfer (on-notify -> on-request -> push-send -> notify)...', true);
  try{
    const r = await fetch('/api/abdm/hip/transfer/execute', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({patientId: pid || null, consentId: cid || null, transactionId: tid || null})
    });
    const d = await r.json();
    if(r.ok && d.success){
      showBanner(`SUCCESS: ${d.message} (Txn: ${d.transactionId})`, true);
    }else{
      showBanner(`FAILED: ${(d.detail && d.detail.message) || d.message || JSON.stringify(d)}`, false);
    }
    loadRequests();
  }catch(e){
    showBanner('Transfer error: ' + e, false);
  }
}
loadRequests();
setInterval(loadRequests, __HIP_REFRESH_MS__);
</script>
</body>
</html>""".replace("__FACILITY_LABEL__", facility_label).replace("__HIP_REFRESH_MS__", str(config.HIP_REFRESH_INTERVAL_MS))
    return html

