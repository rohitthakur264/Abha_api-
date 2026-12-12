"""
ABDM Multi-Step Flow Orchestrator (A1 HIU Auto-Chain, A2 HIP Process, A3 HIU View).

Shares core internal handler logic directly with routes_abdm.py (no self-HTTP calls),
enforces per-consent async locking, transient-only retries (network / 5xx, never 4xx),
monotonic status updates via store.py, and never logs cryptographic keys or decrypted PHI.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any, Awaitable, Callable

import httpx
from fastapi import HTTPException

import abdm_constants as C
import config
from store import (
    claim_consent_flow_lock,
    extract_error_details,
    find_m1_otp_session,
    get_consent_request,
    get_health_information_transfer,
    list_stale_hiu_consent_requests,
    now_iso,
    record_hiu_data_received_on_consent,
    record_hiu_sweep_attempt,
    refresh_consent_flow_lock,
    release_consent_flow_lock,
    save_consent_error,
    update_consent_flow_state,
)

log = logging.getLogger("abdm")

# Per-consent in-process async locks + strong references for background tasks (prevents GC)
_consent_locks: dict[str, asyncio.Lock] = {}
_background_tasks: set[asyncio.Task] = set()


def spawn_background_task(coro: Awaitable[Any], label: str = "") -> asyncio.Task | None:
    """
    Create and retain a strong reference to a background asyncio.Task until completion.
    Prevents Python GC from dropping in-flight A1 chains mid-execution and logs unhandled errors.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        if asyncio.iscoroutine(coro):
            coro.close()
        return None
    task = loop.create_task(coro)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        try:
            exc = t.exception()
            if exc:
                log.warning("[BG-TASK%s] Background task failed: %s", f" {label}" if label else "", exc)
        except asyncio.CancelledError:
            pass

    task.add_done_callback(_on_done)
    return task


async def resume_stale_hiu_flows(
    *,
    min_age_sec: int = 0,
    max_attempts: int | None = None,
    track_attempts: bool = False,
) -> dict[str, Any]:
    """
    Sweep: recover any HIU/BOTH consent requests interrupted mid-chain without active worker lock.
    Periodic calls pass min_age_sec + track_attempts=True to avoid touching fresh callbacks and to
    cap endless retries by marking exhausted rows FAILED (SWEEP_MAX_ATTEMPTS_EXCEEDED).
    """
    stale_ids = list_stale_hiu_consent_requests(
        stale_after_sec=config.ABDM_FLOW_LOCK_TTL_SECONDS,
        min_age_sec=min_age_sec,
    )
    eff_max = max(1, int(max_attempts if max_attempts is not None else config.ABDM_HIU_SWEEP_MAX_ATTEMPTS))
    resumed: list[str] = []
    exhausted: list[str] = []
    for crid in stale_ids:
        if track_attempts:
            verdict = record_hiu_sweep_attempt(crid, eff_max)
            if verdict == "EXHAUSTED":
                exhausted.append(crid)
                continue
        spawn_background_task(run_hiu_auto_flow(crid), label=f"resume:{crid}")
        resumed.append(crid)
    if resumed:
        log.info("[HIU-SWEEP] Queued recovery for %d stale HIU consent flow(s): %s", len(resumed), resumed)
    if exhausted:
        log.warning("[HIU-SWEEP] Marked %d stale HIU consent flow(s) FAILED after max attempts (%d): %s", len(exhausted), eff_max, exhausted)
    return {"checked": len(stale_ids), "resumed": resumed, "exhausted": exhausted}


async def run_periodic_hiu_sweep(
    interval_sec: int | None = None,
    min_age_sec: int | None = None,
    max_attempts: int | None = None,
) -> None:
    """
    Run periodic recovery sweeps every interval_sec (default config.ABDM_HIU_SWEEP_INTERVAL_SECONDS).
    Enforces minimum row age (default config.ABDM_HIU_SWEEP_MIN_AGE_SECONDS) and max sweep attempts
    (default config.ABDM_HIU_SWEEP_MAX_ATTEMPTS); DB claim lock prevents concurrent multi-worker execution.
    """
    step_sec = max(10, int(interval_sec or config.ABDM_HIU_SWEEP_INTERVAL_SECONDS))
    eff_min_age = config.ABDM_HIU_SWEEP_MIN_AGE_SECONDS if min_age_sec is None else max(0, int(min_age_sec))
    eff_max_attempts = max(1, int(max_attempts if max_attempts is not None else config.ABDM_HIU_SWEEP_MAX_ATTEMPTS))
    try:
        while True:
            try:
                await resume_stale_hiu_flows(
                    min_age_sec=eff_min_age,
                    max_attempts=eff_max_attempts,
                    track_attempts=True,
                )
            except Exception as exc:
                log.warning("[HIU-SWEEP] Periodic sweep tick error: %s", exc)
            await asyncio.sleep(step_sec)
    except asyncio.CancelledError:
        log.info("[HIU-SWEEP] Periodic HIU recovery sweep stopped.")
        raise


def _get_lock(key: str) -> asyncio.Lock:
    lk = str(key or "default").strip() or "default"
    lock = _consent_locks.get(lk)
    if lock is None:
        lock = asyncio.Lock()
        _consent_locks[lk] = lock
    return lock


def _clean(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("none", "null", "undefined", ""):
        return ""
    return s


def _classify_exception(exc: Exception) -> tuple[bool, str, str, str]:
    """Return (is_transient, error_source, error_code, error_message)."""
    if isinstance(exc, HTTPException):
        code = f"HTTP_{exc.status_code}"
        detail = exc.detail
        if isinstance(detail, dict):
            msg = str(detail.get("message") or detail.get("detail") or detail)
        else:
            msg = str(detail)
        is_transient = exc.status_code >= 500
        err_src = "ABDM_ERROR" if exc.status_code >= 500 else "TECHNICAL_ERROR"
        return is_transient, err_src, code, msg[:500]
    if isinstance(exc, (httpx.RequestError, ConnectionError, TimeoutError, OSError)):
        return True, "TECHNICAL_ERROR", "NETWORK_ERROR", str(exc)[:500]
    return False, "TECHNICAL_ERROR", "STEP_EXCEPTION", str(exc)[:500]


def _classify_result_failure(
    res: dict[str, Any],
    *,
    treat_gateway_error_as_failure: bool = True,
) -> tuple[bool, bool, str, str, str] | None:
    """
    Inspect a handler result dict for step failure.
    Returns None if succeeded, or (is_transient, is_4xx, error_source, error_code, error_msg).
    """
    if not isinstance(res, dict):
        return (False, False, "TECHNICAL_ERROR", "INVALID_RESPONSE", "Empty handler response")

    gw_status = str(res.get("gatewayStatus") or "").strip().upper()
    gw_err = res.get("gatewayError") or res.get("abdmError")
    explicit_fail = res.get("success") is False or str(res.get("status") or "").upper() == "FAILED"

    if not explicit_fail and not (treat_gateway_error_as_failure and gw_err):
        return None

    if gw_status.startswith("HTTP_"):
        try:
            code_num = int(gw_status.split("_", 1)[1])
        except Exception:
            code_num = 500
        e_code, e_msg = extract_error_details(gw_err or res.get("message") or gw_status, gw_status)
        if 400 <= code_num < 500:
            return (False, True, "ABDM_ERROR", e_code, e_msg)
        return (True, False, "ABDM_ERROR", e_code, e_msg)

    err_src = str(res.get("errorSource") or ("ABDM_ERROR" if gw_err else "TECHNICAL_ERROR"))
    e_code, e_msg = extract_error_details(gw_err or res.get("message") or "Step failed", gw_status or "STEP_FAILED")
    is_transient = (
        "UNREACHABLE" in e_msg.upper()
        or "TIMEOUT" in e_msg.upper()
        or "CONNECT" in e_msg.upper()
        or gw_status in ("GATEWAY_UNREACHABLE", "NETWORK_ERROR", "ACKNOWLEDGED_LOCAL", "NOTIFIED_LOCAL")
    )
    return (is_transient, False, err_src, e_code, e_msg)


async def _run_step_with_retry(
    step_name: str,
    label: str,
    coro_factory: Callable[[], Awaitable[dict[str, Any]]],
    *,
    treat_gateway_error_as_failure: bool = True,
) -> tuple[bool, dict[str, Any] | None, dict[str, Any], tuple[bool, bool, str, str, str] | None]:
    """
    Execute one flow step with up to config.ABDM_FLOW_STEP_MAX_RETRIES retries ONLY on transient
    (network / 5xx) errors. Never retries 4xx errors.
    """
    started = time.monotonic()
    max_attempts = max(1, 1 + int(config.ABDM_FLOW_STEP_MAX_RETRIES))
    last_err: tuple[bool, bool, str, str, str] | None = None
    last_res: dict[str, Any] | None = None

    for attempt in range(max_attempts):
        try:
            res = await coro_factory()
            last_res = res if isinstance(res, dict) else {"result": res}
            fail = _classify_result_failure(
                last_res,
                treat_gateway_error_as_failure=treat_gateway_error_as_failure,
            )
            if fail is None:
                dur_ms = int((time.monotonic() - started) * 1000)
                return True, last_res, {
                    "name": step_name,
                    "label": label,
                    "status": "COMPLETED",
                    "timestamp": now_iso(),
                    "durationMs": dur_ms,
                }, None
            is_transient, is_4xx, err_src, err_code, err_msg = fail
            last_err = fail
            if not is_transient or is_4xx or attempt + 1 >= max_attempts:
                break
        except Exception as exc:
            is_transient, err_src, err_code, err_msg = _classify_exception(exc)
            last_err = (is_transient, (not is_transient and err_code.startswith("HTTP_4")), err_src, err_code, err_msg)
            if not is_transient or attempt + 1 >= max_attempts:
                break

        delay = float(config.ABDM_FLOW_RETRY_BACKOFF_SECONDS) * (attempt + 1)
        log.warning(
            "[FLOW %s] Transient error on attempt %d/%d (%s); retrying in %.1fs",
            step_name, attempt + 1, max_attempts, last_err[4] if last_err else "", delay,
        )
        await asyncio.sleep(delay)

    dur_ms = int((time.monotonic() - started) * 1000)
    err_msg_final = last_err[4] if last_err else "Step failed"
    return False, last_res, {
        "name": step_name,
        "label": label,
        "status": "FAILED",
        "timestamp": now_iso(),
        "durationMs": dur_ms,
        "error": err_msg_final,
    }, last_err


async def _wait_for_rekeyed_txn_id(req_id: str, initial_txn_id: str) -> str:
    """
    Poll briefly (configured via ABDM_HI_ON_REQUEST_WAIT_SECONDS) for /v3/hiu/health-information/on-request
    to replace the provisional UUID with ABDM Gateway's real transactionId.
    """
    tid = _clean(initial_txn_id)
    rid = _clean(req_id)
    if not rid or (tid and tid != rid):
        return tid
    deadline = time.monotonic() + max(0.0, float(config.ABDM_HI_ON_REQUEST_WAIT_SECONDS))
    step_sec = max(0.1, float(config.ABDM_HI_ON_REQUEST_POLL_STEP))
    while time.monotonic() < deadline:
        tx = get_health_information_transfer(rid)
        if tx:
            cand = _clean(tx.get("transactionId"))
            if cand and cand != rid:
                return cand
            if str(tx.get("status") or "").upper() == "FAILED":
                return cand or tid
        await asyncio.sleep(step_sec)
    tx_final = get_health_information_transfer(rid)
    if tx_final and _clean(tx_final.get("transactionId")):
        return _clean(tx_final["transactionId"])
    return tid


def _is_duplicate_ack_error(res: dict[str, Any] | None, err_tuple: tuple[bool, bool, str, str, str] | None) -> bool:
    """Return True when ABDM rejects hip/on-notify or hip/on-request only because it was already acknowledged."""
    is_4xx = bool(err_tuple[1]) if err_tuple else False
    err_msg = str(err_tuple[4] or "") if err_tuple else ""
    gw_err = str((res or {}).get("gatewayError") or "")
    combined = f"{err_msg} {gw_err}".lower()
    return is_4xx and "duplicate" in combined


def _completed_step_map(crow: dict | None) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not isinstance(crow, dict):
        return out
    for s in (crow.get("completedSteps") or []):
        if isinstance(s, dict) and s.get("name") and s.get("status") in (
            C.STATUS_COMPLETED,
            C.STATUS_SKIPPED_FALLBACK,
            "SKIPPED_ALREADY_ACKNOWLEDGED",
        ):
            out[str(s["name"])] = s
    return out


# ==============================================================================
# A1: HIU Auto-Chain (consent/status -> consent/artefact -> health-information/request)
# ==============================================================================

async def run_hiu_auto_flow(
    consent_request_id: str | None = None,
    patient_id: str | None = None,
    consent_artefact_id: str | None = None,
    *,
    force_retry: bool = False,
) -> dict[str, Any]:
    """
    Multi-worker safe entrypoint for A1 HIU auto-chain.
    Acquires both in-process asyncio.Lock and atomic DB-level FlowLockedBy claim.
    """
    lookup = _clean(consent_request_id) or _clean(consent_artefact_id) or _clean(patient_id)
    if not lookup:
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "consentRequestId or patientId is required"},
        )

    crow_init = get_consent_request(lookup, direction_filter=("HIU", "BOTH"))
    if not crow_init:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No HIU consent request found for '{lookup}'"},
        )
    lock_key = crow_init["consentRequestId"]

    async with _get_lock(lock_key):
        crow = get_consent_request(lock_key, direction_filter=("HIU", "BOTH")) or crow_init
        if not crow:
            raise HTTPException(
                status_code=404,
                detail={"success": False, "message": f"No HIU consent request found for '{lookup}'"},
            )
        canon_crid = crow["consentRequestId"]
        owner_token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        if not claim_consent_flow_lock(canon_crid, owner_token, stale_after_sec=config.ABDM_FLOW_LOCK_TTL_SECONDS):
            return {
                "flow": "hiu_auto",
                "success": True,
                "alreadyRunning": True,
                "consentRequestId": canon_crid,
                "patientId": _clean(patient_id) or _clean(crow.get("patientId")),
                "steps": [],
                "overallStatus": "IN_PROGRESS",
                "message": "HIU auto-flow is currently being processed by another worker.",
            }
        try:
            return await _run_hiu_auto_flow_inner(
                canon_crid,
                patient_id=patient_id,
                consent_artefact_id=consent_artefact_id,
                force_retry=force_retry,
                owner_token=owner_token,
            )
        finally:
            release_consent_flow_lock(canon_crid, owner_token)


async def _run_hiu_auto_flow_inner(
    consent_request_id: str | None = None,
    patient_id: str | None = None,
    consent_artefact_id: str | None = None,
    *,
    force_retry: bool = False,
    owner_token: str = "",
) -> dict[str, Any]:
    """
    Orchestrate HIU post-approval flow (lock held by caller):
      1. post_consent_request_status
      2. post_consent_artefact
      3. request_health_information (+ configurable wait for on-request TransactionId rekey)
    """
    import routes_abdm as ra

    lookup = _clean(consent_request_id) or _clean(consent_artefact_id) or _clean(patient_id)
    crow_init = get_consent_request(lookup, direction_filter=("HIU", "BOTH"))
    if not crow_init:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No HIU consent request found for '{lookup}'"},
        )
    lock_key = crow_init["consentRequestId"]

    crow = get_consent_request(lock_key, direction_filter=("HIU", "BOTH")) or crow_init
    if not crow:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No HIU consent request found for '{lookup}'"},
        )

    canon_crid = crow["consentRequestId"]
    pid = _clean(patient_id) or _clean(crow.get("patientId"))
    raw_status = str(crow.get("status") or "").upper()
    cur_flow_step = str(crow.get("flowStep") or "").strip()

    if raw_status in C.PATIENT_DECISION_STATUSES or cur_flow_step == C.STEP_PATIENT_DECISION:
        return {
            "flow": "hiu_auto",
            "success": True,
            "consentRequestId": canon_crid,
            "patientId": pid,
            "steps": [],
            "overallStatus": raw_status,
            "message": f"Consent {raw_status}; HIU auto-chain not executed.",
        }

    artefacts = crow.get("consentArtefactIds") or []
    art_id = _clean(consent_artefact_id) or (_clean(artefacts[0]) if artefacts else "")
    completed_map = {} if force_retry else _completed_step_map(crow)
    steps_out: list[dict[str, Any]] = []

    # Step 1: /api/abdm/hiu/consent/status
    if C.STEP_HIU_CONSENT_STATUS in completed_map:
        steps_out.append({
            "name": C.STEP_HIU_CONSENT_STATUS,
            "label": C.LABEL_HIU_CONSENT_STATUS,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
    else:
        ok1, res1, entry1, err1 = await _run_step_with_retry(
            C.STEP_HIU_CONSENT_STATUS,
            C.LABEL_HIU_CONSENT_STATUS,
            lambda: ra.post_consent_request_status(
                ra.ConsentStatusRequest(consentRequestId=canon_crid, patientId=pid or None)
            ),
        )
        if ok1 and isinstance(res1, dict):
            res_arts = res1.get("consentArtefactIds") or []
            if res_arts and not art_id:
                art_id = _clean(res_arts[0])
            steps_out.append(entry1)
            update_consent_flow_state(
                canon_crid,
                C.STEP_HIU_CONSENT_STATUS,
                C.LABEL_HIU_CONSENT_STATUS,
                status=res1.get("status") or C.STATUS_GRANTED,
                step_record=entry1,
                clear_error=True,
                allow_from_failed=True,
            )
            refresh_consent_flow_lock(canon_crid, owner_token)
        else:
            is_transient, is_4xx, err_src, err_code, err_msg = err1 or (False, False, "TECHNICAL_ERROR", "STATUS_FAILED", "Failed")
            can_fallback = (
                config.ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK
                and is_transient
                and not is_4xx
                and bool(art_id)
            )
            if can_fallback:
                fb_entry = {
                    "name": C.STEP_HIU_CONSENT_STATUS,
                    "label": C.LABEL_HIU_CONSENT_STATUS,
                    "status": C.STATUS_SKIPPED_FALLBACK,
                    "timestamp": now_iso(),
                    "durationMs": entry1.get("durationMs", 0),
                    "error": err_msg,
                }
                steps_out.append(fb_entry)
                update_consent_flow_state(
                    canon_crid,
                    C.STEP_HIU_CONSENT_STATUS,
                    C.LABEL_HIU_CONSENT_STATUS,
                    step_record=fb_entry,
                )
            else:
                steps_out.append(entry1)
                save_consent_error(
                    canon_crid,
                    err_src,
                    err_code,
                    err_msg,
                    status=C.STATUS_FAILED,
                    flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIU_CONSENT_STATUS}",
                    flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIU_CONSENT_STATUS})",
                    step_record=entry1,
                )
                return {
                    "flow": "hiu_auto",
                    "success": False,
                    "consentRequestId": canon_crid,
                    "patientId": pid,
                    "steps": steps_out,
                    "failedStep": C.STEP_HIU_CONSENT_STATUS,
                    "overallStatus": C.STATUS_FAILED,
                    "message": f"Step {C.STEP_HIU_CONSENT_STATUS} failed: {err_msg}",
                }

    # Step 2: /api/abdm/hiu/consent/artefact
    if C.STEP_HIU_CONSENT_ARTEFACT in completed_map:
        steps_out.append({
            "name": C.STEP_HIU_CONSENT_ARTEFACT,
            "label": C.LABEL_HIU_CONSENT_ARTEFACT,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
    else:
        ok2, res2, entry2, err2 = await _run_step_with_retry(
            C.STEP_HIU_CONSENT_ARTEFACT,
            C.LABEL_HIU_CONSENT_ARTEFACT,
            lambda: ra.post_consent_artefact(
                ra.ConsentArtefactRequest(consentArtefactId=art_id or canon_crid, patientId=pid or None)
            ),
        )
        if ok2 and isinstance(res2, dict):
            if res2.get("consentArtefactId"):
                art_id = _clean(res2["consentArtefactId"])
            steps_out.append(entry2)
            update_consent_flow_state(
                canon_crid,
                C.STEP_HIU_CONSENT_ARTEFACT,
                C.LABEL_HIU_CONSENT_ARTEFACT,
                status=C.STATUS_GRANTED,
                step_record=entry2,
                clear_error=True,
                allow_from_failed=True,
            )
            refresh_consent_flow_lock(canon_crid, owner_token)
        else:
            is_transient, is_4xx, err_src, err_code, err_msg = err2 or (False, False, "TECHNICAL_ERROR", "ARTEFACT_FAILED", "Failed")
            can_fallback = (
                config.ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK
                and is_transient
                and not is_4xx
                and bool(art_id)
            )
            if can_fallback:
                fb_entry = {
                    "name": C.STEP_HIU_CONSENT_ARTEFACT,
                    "label": C.LABEL_HIU_CONSENT_ARTEFACT,
                    "status": C.STATUS_SKIPPED_FALLBACK,
                    "timestamp": now_iso(),
                    "durationMs": entry2.get("durationMs", 0),
                    "error": err_msg,
                }
                steps_out.append(fb_entry)
                update_consent_flow_state(
                    canon_crid,
                    C.STEP_HIU_CONSENT_ARTEFACT,
                    C.LABEL_HIU_CONSENT_ARTEFACT,
                    step_record=fb_entry,
                )
            else:
                steps_out.append(entry2)
                save_consent_error(
                    canon_crid,
                    err_src,
                    err_code,
                    err_msg,
                    status=C.STATUS_FAILED,
                    flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIU_CONSENT_ARTEFACT}",
                    flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIU_CONSENT_ARTEFACT})",
                    step_record=entry2,
                )
                return {
                    "flow": "hiu_auto",
                    "success": False,
                    "consentRequestId": canon_crid,
                    "patientId": pid,
                    "steps": steps_out,
                    "failedStep": C.STEP_HIU_CONSENT_ARTEFACT,
                    "overallStatus": C.STATUS_FAILED,
                    "message": f"Step {C.STEP_HIU_CONSENT_ARTEFACT} failed: {err_msg}",
                }

    # Step 3: /api/abdm/hiu/health-information/request
    resolved_txn_id = _clean((crow or {}).get("transactionId"))
    if C.STEP_HIU_HI_REQUESTED in completed_map:
        steps_out.append({
            "name": C.STEP_HIU_HI_REQUESTED,
            "label": C.LABEL_HIU_HI_REQUESTED,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
    else:
        ok3, res3, entry3, err3 = await _run_step_with_retry(
            C.STEP_HIU_HI_REQUESTED,
            C.LABEL_HIU_HI_REQUESTED,
            lambda: ra.request_health_information(
                ra.RequestHealthInformationBody(
                    patientId=pid,
                    consentArtefactId=art_id or None,
                ),
                request=None,
            ),
        )
        if not ok3 or not isinstance(res3, dict):
            _, _, err_src, err_code, err_msg = err3 or (False, False, "TECHNICAL_ERROR", "HI_REQUEST_FAILED", "Failed")
            steps_out.append(entry3)
            save_consent_error(
                canon_crid,
                err_src,
                err_code,
                err_msg,
                status=C.STATUS_FAILED,
                flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIU_HI_REQUESTED}",
                flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIU_HI_REQUESTED})",
                step_record=entry3,
            )
            return {
                "flow": "hiu_auto",
                "success": False,
                "consentRequestId": canon_crid,
                "patientId": pid,
                "steps": steps_out,
                "failedStep": C.STEP_HIU_HI_REQUESTED,
                "overallStatus": C.STATUS_FAILED,
                "message": f"Step {C.STEP_HIU_HI_REQUESTED} failed: {err_msg}",
            }

        raw_tid = _clean(res3.get("transactionId"))
        raw_rid = _clean(res3.get("requestId"))
        gw_status = str(res3.get("gatewayStatus") or "")
        if gw_status == "HTTP_202" and raw_tid == raw_rid:
            resolved_txn_id = await _wait_for_rekeyed_txn_id(raw_rid, raw_tid)
        else:
            resolved_txn_id = raw_tid
        steps_out.append(entry3)
        update_consent_flow_state(
            canon_crid,
            C.STEP_HIU_HI_REQUESTED,
            C.LABEL_HIU_HI_REQUESTED,
            status=C.STATUS_GRANTED,
            transaction_id=resolved_txn_id or None,
            step_record=entry3,
            clear_error=True,
            allow_from_failed=True,
        )
        refresh_consent_flow_lock(canon_crid, owner_token)

    return {
        "flow": "hiu_auto",
        "success": True,
        "consentRequestId": canon_crid,
        "consentArtefactId": art_id,
        "patientId": pid,
        "transactionId": resolved_txn_id,
        "steps": steps_out,
        "overallStatus": C.STATUS_COMPLETED,
        "message": "HIU consent flow completed cleanly.",
    }


# ==============================================================================
# A2: HIP Process Chain (on-notify -> on-request -> push-send -> notify)
# ==============================================================================

async def run_hip_process_flow(
    consent_request_id: str | None = None,
    consent_id: str | None = None,
    patient_id: str | None = None,
    transaction_id: str | None = None,
    *,
    request: Any = None,
    force_retry: bool = False,
    strict_gateway_ack: bool = True,
) -> dict[str, Any]:
    """
    Multi-worker safe entrypoint for A2 HIP Process flow.
    Acquires both in-process asyncio.Lock and atomic DB-level FlowLockedBy claim.
    """
    crid_in = _clean(consent_request_id)
    cid_in = _clean(consent_id)
    pid_in = _clean(patient_id)
    tid_in = _clean(transaction_id)
    if not any((crid_in, cid_in, pid_in, tid_in)):
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "consentRequestId, consentId, patientId, or transactionId is required"},
        )

    crow_init = None
    for lk in (crid_in, cid_in, tid_in, pid_in):
        if lk:
            crow_init = get_consent_request(lk, direction_filter=("HIP",))
            if crow_init:
                break
    if not crow_init:
        raise HTTPException(
            status_code=404,
            detail={
                "success": False,
                "message": "No HIP consent row found for this request. Wait for ABDM HIP consent notify first.",
            },
        )

    lock_key = crow_init["consentRequestId"]
    async with _get_lock(lock_key):
        crow = get_consent_request(lock_key, direction_filter=("HIP",)) or crow_init
        canon_crid = crow["consentRequestId"]
        owner_token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        claimed = claim_consent_flow_lock(
            canon_crid,
            owner_token,
            stale_after_sec=config.ABDM_FLOW_LOCK_TTL_SECONDS,
        )
        if not claimed:
            return {
                "flow": "hip_process",
                "success": True,
                "alreadyRunning": True,
                "consentRequestId": canon_crid,
                "consentId": cid_in,
                "patientId": pid_in or _clean(crow.get("patientId")),
                "transactionId": tid_in or _clean(crow.get("transactionId")),
                "steps": [],
                "rawSteps": {},
                "overallStatus": "IN_PROGRESS",
                "message": "HIP flow is currently being processed by another worker.",
            }
        try:
            return await _run_hip_process_flow_inner(
                consent_request_id=canon_crid,
                consent_id=consent_id,
                patient_id=patient_id,
                transaction_id=transaction_id,
                request=request,
                force_retry=force_retry,
                strict_gateway_ack=strict_gateway_ack,
                owner_token=owner_token,
            )
        finally:
            release_consent_flow_lock(canon_crid, owner_token)


async def _run_hip_process_flow_inner(
    consent_request_id: str | None = None,
    consent_id: str | None = None,
    patient_id: str | None = None,
    transaction_id: str | None = None,
    *,
    request: Any = None,
    force_retry: bool = False,
    strict_gateway_ack: bool = True,
    owner_token: str = "",
) -> dict[str, Any]:
    """
    Orchestrate the 4 sequential HIP Data Transfer APIs (lock held by caller):
      1. hip_consent_on_notify
      2. hip_health_information_on_request
      3. calling_data_push_url
      4. hip_data_flow_notification
    Returns structured step report + raw_step_results for backwards compatibility with /hip-transfer.
    """
    import routes_abdm as ra

    crid_in = _clean(consent_request_id)
    cid_in = _clean(consent_id)
    pid_in = _clean(patient_id)
    tid_in = _clean(transaction_id)

    crow_init = None
    for lk in (crid_in, cid_in, tid_in, pid_in):
        if lk:
            crow_init = get_consent_request(lk, direction_filter=("HIP",))
            if crow_init:
                break
    if not crow_init:
        raise HTTPException(
            status_code=404,
            detail={
                "success": False,
                "message": "No HIP consent row found for this request. Wait for ABDM HIP consent notify first.",
            },
        )

    crow = get_consent_request(crow_init["consentRequestId"], direction_filter=("HIP",)) or crow_init
    canon_crid = crow["consentRequestId"]
    resolved_pid = pid_in or _clean(crow.get("patientId"))
    arts = crow.get("consentArtefactIds") or []
    resolved_cid = cid_in or (_clean(arts[0]) if arts else "")
    resolved_tid = tid_in or _clean(crow.get("transactionId"))
    if not resolved_cid and resolved_pid:
        saved_hip = find_m1_otp_session([f"{C.PREFIX_HIP_CONSENT_PAT}{resolved_pid}"])
        if isinstance(saved_hip, dict) and saved_hip.get("consentId"):
            resolved_cid = _clean(saved_hip["consentId"])

    tx_gate = None
    if resolved_tid:
        tx_gate = get_health_information_transfer(resolved_tid, allow_patient_fallback=False)
    if not tx_gate and resolved_cid:
        tx_gate = get_health_information_transfer(resolved_cid, allow_patient_fallback=False)
    if tx_gate and not resolved_tid:
        resolved_tid = _clean(tx_gate.get("transactionId"))
    push_url_gate = _clean((tx_gate or {}).get("dataPushUrl"))
    if not tx_gate or not push_url_gate:
        raise HTTPException(
            status_code=400,
            detail={
                "success": False,
                "message": "HI Request from HIU has not arrived yet (missing transfer record / dataPushUrl). Wait for ABDM /api/v3/hip/health-information/request first.",
            },
        )

    completed_map = {} if force_retry else _completed_step_map(crow)
    steps_out: list[dict[str, Any]] = []
    raw_steps: dict[str, Any] = {}

    # Step 1: /api/abdm/hip/consent/on-notify
    if C.STEP_HIP_ON_NOTIFY in completed_map:
        steps_out.append({
            "name": C.STEP_HIP_ON_NOTIFY,
            "label": C.LABEL_HIP_ON_NOTIFY,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
        raw_steps["onNotify"] = {"success": True, "status": "SKIPPED_COMPLETED", "consentId": resolved_cid, "patientId": resolved_pid}
    else:
        ok1, res1, entry1, err1 = await _run_step_with_retry(
            C.STEP_HIP_ON_NOTIFY,
            C.LABEL_HIP_ON_NOTIFY,
            lambda: ra.hip_consent_on_notify(
                ra.HipConsentOnNotifyRequest(
                    consentId=resolved_cid or None,
                    patientId=resolved_pid or None,
                ),
                request=request,
            ),
            treat_gateway_error_as_failure=strict_gateway_ack,
        )
        raw_steps["onNotify"] = res1 or {}
        if not ok1 or not isinstance(res1, dict):
            if _is_duplicate_ack_error(res1, err1):
                dup_entry1 = {
                    "name": C.STEP_HIP_ON_NOTIFY,
                    "label": C.LABEL_HIP_ON_NOTIFY,
                    "status": "SKIPPED_ALREADY_ACKNOWLEDGED",
                    "timestamp": now_iso(),
                    "durationMs": (entry1 or {}).get("durationMs", 0),
                }
                resolved_cid = resolved_cid or _clean((res1 or {}).get("consentId"))
                resolved_pid = resolved_pid or _clean((res1 or {}).get("patientId"))
                steps_out.append(dup_entry1)
                update_consent_flow_state(
                    canon_crid,
                    C.STEP_HIP_ON_NOTIFY,
                    C.LABEL_HIP_ON_NOTIFY,
                    status=C.STATUS_GRANTED,
                    step_record=dup_entry1,
                    direction_filter=("HIP",),
                    clear_error=True,
                    allow_from_failed=True,
                )
                refresh_consent_flow_lock(canon_crid, owner_token)
            else:
                _, _, err_src, err_code, err_msg = err1 or (False, False, "TECHNICAL_ERROR", "HIP_ON_NOTIFY_FAILED", "Failed")
                steps_out.append(entry1)
                save_consent_error(
                    canon_crid, err_src, err_code, err_msg,
                    status=C.STATUS_FAILED, flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIP_ON_NOTIFY}",
                    flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIP_ON_NOTIFY})", step_record=entry1,
                )
                return {
                    "flow": "hip_process",
                    "success": False,
                    "consentRequestId": canon_crid,
                    "consentId": resolved_cid,
                    "patientId": resolved_pid,
                    "transactionId": resolved_tid,
                    "steps": steps_out,
                    "rawSteps": raw_steps,
                    "failedStep": C.STEP_HIP_ON_NOTIFY,
                    "overallStatus": C.STATUS_FAILED,
                    "message": f"Step {C.STEP_HIP_ON_NOTIFY} failed: {err_msg}",
                }
        else:
            resolved_cid = resolved_cid or _clean(res1.get("consentId"))
            resolved_pid = resolved_pid or _clean(res1.get("patientId"))
            steps_out.append(entry1)
            update_consent_flow_state(
                canon_crid,
                C.STEP_HIP_ON_NOTIFY,
                C.LABEL_HIP_ON_NOTIFY,
                status=C.STATUS_GRANTED,
                step_record=entry1,
                direction_filter=("HIP",),
                clear_error=True,
                allow_from_failed=True,
            )
            refresh_consent_flow_lock(canon_crid, owner_token)

    # Step 2: /api/abdm/hip/health-information/on-request
    if C.STEP_HIP_ON_REQUEST in completed_map:
        steps_out.append({
            "name": C.STEP_HIP_ON_REQUEST,
            "label": C.LABEL_HIP_ON_REQUEST,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
        raw_steps["onRequest"] = {"success": True, "status": "SKIPPED_COMPLETED", "transactionId": resolved_tid}
    else:
        ok2, res2, entry2, err2 = await _run_step_with_retry(
            C.STEP_HIP_ON_REQUEST,
            C.LABEL_HIP_ON_REQUEST,
            lambda: ra.hip_health_information_on_request(
                ra.HipHealthInfoOnRequest(
                    consentId=resolved_cid or None,
                    transactionId=resolved_tid or None,
                    patientId=resolved_pid or None,
                ),
                request=request,
            ),
            treat_gateway_error_as_failure=strict_gateway_ack,
        )
        raw_steps["onRequest"] = res2 or {}
        if not ok2 or not isinstance(res2, dict):
            if _is_duplicate_ack_error(res2, err2):
                dup_entry2 = {
                    "name": C.STEP_HIP_ON_REQUEST,
                    "label": C.LABEL_HIP_ON_REQUEST,
                    "status": "SKIPPED_ALREADY_ACKNOWLEDGED",
                    "timestamp": now_iso(),
                    "durationMs": (entry2 or {}).get("durationMs", 0),
                }
                resolved_tid = resolved_tid or _clean((res2 or {}).get("transactionId"))
                steps_out.append(dup_entry2)
                update_consent_flow_state(
                    canon_crid,
                    C.STEP_HIP_ON_REQUEST,
                    C.LABEL_HIP_ON_REQUEST,
                    status=C.STATUS_GRANTED,
                    transaction_id=resolved_tid or None,
                    step_record=dup_entry2,
                    direction_filter=("HIP",),
                    clear_error=True,
                    allow_from_failed=True,
                )
                refresh_consent_flow_lock(canon_crid, owner_token)
            else:
                _, _, err_src, err_code, err_msg = err2 or (False, False, "TECHNICAL_ERROR", "HIP_ON_REQUEST_FAILED", "Failed")
                steps_out.append(entry2)
                save_consent_error(
                    canon_crid, err_src, err_code, err_msg,
                    status=C.STATUS_FAILED, flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIP_ON_REQUEST}",
                    flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIP_ON_REQUEST})", step_record=entry2,
                )
                return {
                    "flow": "hip_process",
                    "success": False,
                    "consentRequestId": canon_crid,
                    "consentId": resolved_cid,
                    "patientId": resolved_pid,
                    "transactionId": resolved_tid,
                    "steps": steps_out,
                    "rawSteps": raw_steps,
                    "failedStep": C.STEP_HIP_ON_REQUEST,
                    "overallStatus": C.STATUS_FAILED,
                    "message": f"Step {C.STEP_HIP_ON_REQUEST} failed: {err_msg}",
                }
        else:
            resolved_tid = resolved_tid or _clean(res2.get("transactionId"))
            steps_out.append(entry2)
            update_consent_flow_state(
                canon_crid,
                C.STEP_HIP_ON_REQUEST,
                C.LABEL_HIP_ON_REQUEST,
                status=C.STATUS_GRANTED,
                transaction_id=resolved_tid or None,
                step_record=entry2,
                direction_filter=("HIP",),
                clear_error=True,
                allow_from_failed=True,
            )
            refresh_consent_flow_lock(canon_crid, owner_token)

    # Step 3: /api/abdm/hip/data/push-send
    records_pushed = 0
    delivery_status = None
    if C.STEP_HIP_DATA_PUSHED in completed_map:
        steps_out.append({
            "name": C.STEP_HIP_DATA_PUSHED,
            "label": C.LABEL_HIP_DATA_PUSHED,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
        raw_steps["pushSend"] = {"success": True, "status": "SKIPPED_COMPLETED", "transactionId": resolved_tid}
    else:
        ok3, res3, entry3, err3 = await _run_step_with_retry(
            C.STEP_HIP_DATA_PUSHED,
            C.LABEL_HIP_DATA_PUSHED,
            lambda: ra.calling_data_push_url(
                ra.CallingDataPushUrlRequest(
                    consentId=resolved_cid or None,
                    patientId=resolved_pid or None,
                    transactionId=resolved_tid or None,
                ),
                request=request,
            ),
        )
        raw_steps["pushSend"] = res3 or {}
        if not ok3 or not isinstance(res3, dict):
            _, _, err_src, err_code, err_msg = err3 or (False, False, "TECHNICAL_ERROR", "HIP_DATA_PUSH_FAILED", "Failed")
            steps_out.append(entry3)
            save_consent_error(
                canon_crid, err_src, err_code, err_msg,
                status=C.STATUS_FAILED, flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIP_DATA_PUSHED}",
                flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIP_DATA_PUSHED})", step_record=entry3,
            )
            return {
                "flow": "hip_process",
                "success": False,
                "consentRequestId": canon_crid,
                "consentId": resolved_cid,
                "patientId": resolved_pid,
                "transactionId": resolved_tid,
                "recordsPushed": (res3 or {}).get("recordsPushed", 0) if isinstance(res3, dict) else 0,
                "deliveryStatus": (res3 or {}).get("deliveryStatus") if isinstance(res3, dict) else None,
                "steps": steps_out,
                "rawSteps": raw_steps,
                "failedStep": C.STEP_HIP_DATA_PUSHED,
                "overallStatus": C.STATUS_FAILED,
                "message": f"Step {C.STEP_HIP_DATA_PUSHED} failed: {err_msg}",
            }
        resolved_tid = resolved_tid or _clean(res3.get("transactionId"))
        records_pushed = int(res3.get("recordsPushed") or 0)
        delivery_status = res3.get("deliveryStatus")
        steps_out.append(entry3)
        update_consent_flow_state(
            canon_crid,
            C.STEP_HIP_DATA_PUSHED,
            C.LABEL_HIP_DATA_PUSHED,
            status=C.STATUS_GRANTED,
            transaction_id=resolved_tid or None,
            step_record=entry3,
            direction_filter=("HIP",),
            clear_error=True,
            allow_from_failed=True,
        )
        refresh_consent_flow_lock(canon_crid, owner_token)

    # Step 4: /api/abdm/hip/health-information/notify
    if C.STEP_HIP_NOTIFIED in completed_map:
        steps_out.append({
            "name": C.STEP_HIP_NOTIFIED,
            "label": C.LABEL_HIP_NOTIFIED,
            "status": "SKIPPED_COMPLETED",
            "durationMs": 0,
        })
        raw_steps["notify"] = {"success": True, "status": "SKIPPED_COMPLETED", "transactionId": resolved_tid}
    else:
        ok4, res4, entry4, err4 = await _run_step_with_retry(
            C.STEP_HIP_NOTIFIED,
            C.LABEL_HIP_NOTIFIED,
            lambda: ra.hip_data_flow_notification(
                ra.HipDataFlowNotificationRequest(
                    consentId=resolved_cid or None,
                    transactionId=resolved_tid or None,
                    patientId=resolved_pid or None,
                )
            ),
            treat_gateway_error_as_failure=strict_gateway_ack,
        )
        raw_steps["notify"] = res4 or {}
        if not ok4 or not isinstance(res4, dict):
            _, _, err_src, err_code, err_msg = err4 or (False, False, "TECHNICAL_ERROR", "HIP_NOTIFY_FAILED", "Failed")
            steps_out.append(entry4)
            save_consent_error(
                canon_crid, err_src, err_code, err_msg,
                status=C.STATUS_FAILED, flow_step=f"{C.STATUS_FAILED}:{C.STEP_HIP_NOTIFIED}",
                flow_status=f"{C.STATUS_FAILED} ({C.STEP_HIP_NOTIFIED})", step_record=entry4,
            )
            return {
                "flow": "hip_process",
                "success": False,
                "consentRequestId": canon_crid,
                "consentId": resolved_cid,
                "patientId": resolved_pid,
                "transactionId": resolved_tid,
                "recordsPushed": records_pushed,
                "deliveryStatus": delivery_status,
                "steps": steps_out,
                "rawSteps": raw_steps,
                "failedStep": C.STEP_HIP_NOTIFIED,
                "overallStatus": C.STATUS_FAILED,
                "message": f"Step {C.STEP_HIP_NOTIFIED} failed: {err_msg}",
            }
        steps_out.append(entry4)
        update_consent_flow_state(
            canon_crid,
            C.STEP_HIP_NOTIFIED,
            C.LABEL_HIP_NOTIFIED,
            status=C.STATUS_GRANTED,
            transaction_id=resolved_tid or None,
            step_record=entry4,
            direction_filter=("HIP",),
            clear_error=True,
            allow_from_failed=True,
        )

    # Check final transfer/consent status cleanly on the HIP row only
    crow_after = get_consent_request(canon_crid, direction_filter=("HIP",))
    final_flow_status = (crow_after or {}).get("flowStatus") or C.LABEL_HIP_NOTIFIED
    return {
        "flow": "hip_process",
        "success": True,
        "consentRequestId": canon_crid,
        "consentId": resolved_cid,
        "patientId": resolved_pid,
        "transactionId": resolved_tid,
        "recordsPushed": records_pushed,
        "deliveryStatus": delivery_status,
        "gatewayStatus": (raw_steps.get("notify") or {}).get("gatewayStatus"),
        "flowStatus": final_flow_status,
        "steps": steps_out,
        "rawSteps": raw_steps,
        "overallStatus": C.STATUS_COMPLETED,
        "message": f"Transferred {records_pushed} consented encrypted FHIR record(s) and notified ABDM Gateway.",
    }


# ==============================================================================
# A3: HIU View Flow (health-information/status -> patients/records)
# ==============================================================================

async def run_hiu_view_flow(
    consent_request_id: str | None = None,
    patient_id: str | None = None,
    transaction_id: str | None = None,
) -> dict[str, Any]:
    """
    Orchestrate HIU View flow:
      1. post_health_information_status
      2. post_received_health_records
    Returns decrypted records for display without logging keys or PHI.
    """
    import routes_abdm as ra

    crid_in = _clean(consent_request_id)
    pid_in = _clean(patient_id)
    tid_in = _clean(transaction_id)
    if not any((crid_in, pid_in, tid_in)):
        raise HTTPException(
            status_code=400,
            detail={"success": False, "message": "consentRequestId, transactionId, or patientId is required"},
        )

    crow = None
    for lk in (crid_in, tid_in, pid_in):
        if lk:
            crow = get_consent_request(lk, direction_filter=("HIU", "BOTH"))
            if crow:
                break
    if crid_in and not crow:
        raise HTTPException(
            status_code=404,
            detail={"success": False, "message": f"No HIU consent request found for '{crid_in}'"},
        )
    canon_crid = (crow or {}).get("consentRequestId") or ""
    resolved_pid = pid_in or _clean((crow or {}).get("patientId"))
    resolved_tid = tid_in or _clean((crow or {}).get("transactionId"))
    if not resolved_tid and crow:
        arts = crow.get("consentArtefactIds") or []
        if arts:
            tx = get_health_information_transfer(_clean(arts[0]))
            if tx:
                resolved_tid = _clean(tx.get("transactionId"))
    if not resolved_tid and resolved_pid:
        tx = get_health_information_transfer(resolved_pid)
        if tx:
            resolved_tid = _clean(tx.get("transactionId"))

    steps_out: list[dict[str, Any]] = []

    # Step 1: /api/abdm/hiu/health-information/status
    ok1, res1, entry1, err1 = await _run_step_with_retry(
        "HIU_HI_STATUS",
        "Health info transfer status",
        lambda: ra.post_health_information_status(
            ra.HealthTransferStatusQuery(
                transactionId=resolved_tid or None,
                patientId=resolved_pid or None,
            )
        ),
    )
    steps_out.append(entry1)
    if not ok1 or not isinstance(res1, dict):
        _, _, _, _, err_msg = err1 or (False, False, "TECHNICAL_ERROR", "HI_STATUS_FAILED", "Failed")
        return {
            "flow": "hiu_view",
            "success": False,
            "consentRequestId": canon_crid,
            "patientId": resolved_pid,
            "transactionId": resolved_tid,
            "steps": steps_out,
            "failedStep": "HIU_HI_STATUS",
            "overallStatus": "FAILED",
            "records": [],
            "totalRecords": 0,
            "message": f"Step HIU_HI_STATUS failed: {err_msg}",
        }

    resolved_tid = resolved_tid or _clean(res1.get("transactionId"))
    resolved_pid = resolved_pid or _clean(res1.get("patientId"))

    # Step 2: /api/abdm/hiu/patients/records
    ok2, res2, entry2, err2 = await _run_step_with_retry(
        "HIU_PATIENTS_RECORDS",
        "Received health records fetched",
        lambda: ra.post_received_health_records(
            ra.ListHealthRecordsQuery(
                patientId=resolved_pid or None,
                transactionId=resolved_tid or None,
            )
        ),
    )
    steps_out.append(entry2)
    if not ok2 or not isinstance(res2, dict):
        _, _, _, _, err_msg = err2 or (False, False, "TECHNICAL_ERROR", "HI_RECORDS_FAILED", "Failed")
        return {
            "flow": "hiu_view",
            "success": False,
            "consentRequestId": canon_crid,
            "patientId": resolved_pid,
            "transactionId": resolved_tid,
            "steps": steps_out,
            "failedStep": "HIU_PATIENTS_RECORDS",
            "overallStatus": "FAILED",
            "records": [],
            "totalRecords": 0,
            "message": f"Step HIU_PATIENTS_RECORDS failed: {err_msg}",
        }

    records = res2.get("records") or []
    tx_status = str(res2.get("status") or res1.get("status") or C.STATUS_REQUESTED).upper()
    if tx_status == C.STATUS_COMPLETED and len(records) > 0 and canon_crid:
        record_hiu_data_received_on_consent(
            transaction_id=resolved_tid,
            patient_id=resolved_pid,
            record_count=len(records),
            consent_request_id=canon_crid,
        )

    return {
        "flow": "hiu_view",
        "success": True,
        "consentRequestId": canon_crid,
        "patientId": res2.get("patientId", resolved_pid),
        "transactionId": res2.get("transactionId", resolved_tid),
        "status": tx_status,
        "patientSummary": res2.get("patientSummary") or {},
        "totalRecords": len(records),
        "records": records,
        "steps": steps_out,
        "overallStatus": C.STATUS_COMPLETED if tx_status == C.STATUS_COMPLETED else tx_status,
        "message": res2.get("message") or "Health records fetched cleanly.",
    }
