"""Webhook callback parser (shared by direct endpoint & webhook.site poller)."""
import asyncio
import json
import time
import uuid
from typing import Any

import abdm_constants as C
import config
from abdm_client import build_httpx_client
from store import (
    care_context_transactions,
    hit_breakpoint,
    link_tokens,
    log,
    now_iso,
    pending_events,
    received,
    save_token,
    seen_uuids,
    sent_requests,
)

_poll_lock = asyncio.Lock()
_rate_limit_until = 0.0
_callback_listeners: list = []


def register_callback_listener(func) -> None:
    """Register a callback function to be invoked automatically when a message is received on the webhook."""
    if func not in _callback_listeners:
        _callback_listeners.append(func)


def _first(value: Any) -> Any:
    """webhook.site returns header values as lists; normalise to a single string."""
    return value[0] if isinstance(value, list) and value else value


def on_message_received(message: dict) -> dict:
    """
    Senior Requirement 3 Callback Function:
    Invoked automatically the exact millisecond an incoming message arrives.
    Acknowledges: 'I have received this message' and processes the content.
    """
    req_id = message.get("request_id")
    has_token = message.get("has_link_token", False)
    matched = message.get("matched_request")
    log.info("🔔 [WEBHOOK CALLBACK] 'I have received this message!' | request_id=%s | has_link_token=%s | matched=%s", req_id, has_token, matched)
    message["listener_confirmation"] = "I have received this message"
    message["listener_status"] = "PROCESSED_BY_LISTENER"
    return {
        "status": "ACK",
        "confirmation": "I have received this message",
        "request_id": req_id,
        "matched_request": matched,
        "has_link_token": has_token,
        "received_at": message.get("received_at") or now_iso(),
    }


# Automatically register listener so incoming messages are acknowledged immediately
register_callback_listener(on_message_received)


async def open_webhook(callback=None) -> dict:
    """
    Senior Requirement 3:
    Opens and activates the webhook channel:
      1. Registers the callback URL with ABDM Gateway.
      2. Attaches the callback function so whenever ABDM sends a message,
         the callback is automatically triggered without manual polling.
    """
    from abdm_client import register_bridge_url
    log.info("[WEBHOOK] Opening webhook channel and registering URL with ABDM...")
    res = await register_bridge_url()
    
    cb_func = callback or on_message_received
    register_callback_listener(cb_func)
    
    log.info("[WEBHOOK] Webhook channel is OPEN. Callback attached: %s", cb_func.__name__)
    return {
        "status": "OPEN",
        "webhook_url": config.WEBHOOK_SITE_URL,
        "mode": "EVENT_DRIVEN_PUSH_CALLBACK",
        "callback_attached": cb_func.__name__,
        "abdm_registration": res,
    }


async def open_webhook_listener() -> dict:
    """Alias for open_webhook() for backward compatibility."""
    return await open_webhook()


def handle_webhook_callback(
    *,
    source: str = "direct-webhook",
    method: str = "POST",
    path: str = "/webhook",
    headers: dict | None = None,
    raw_content: str | dict = "",
    uid: str | None = None,
    received_at: str | None = None,
) -> dict | None:
    """
    Senior Requirement 3:
    Dedicated callback handler invoked when an incoming webhook message is received.
    Parses payload, extracts tokens, executes listeners, and updates local DB/store.
    """
    return process_callback(
        source=source,
        method=method,
        path=path,
        headers=headers,
        raw_content=raw_content,
        uid=uid or f"cb-{uuid.uuid4()}",
        received_at=received_at,
    )


def process_callback(
    *,
    source: str,
    method: str,
    path: str,
    headers: dict | None,
    raw_content: str | dict,
    uid: str,
    received_at: str | None = None,
) -> dict | None:
    """
    Core webhook reader:
      1. Deduplicate by uid
      2. Parse JSON body
      3. Match echoed requestId back to sent_requests
      4. Extract linkToken & abhaAddress
      5. Store entry & signal waiting request
    """
    # === BREAKPOINT 4 (BP-1): Deduplicate so Python never reads the same callback twice ===
    if uid in seen_uuids:
        return None
    seen_uuids.add(uid)

    # Parse raw HTTP body string into Python dict
    if isinstance(raw_content, dict):
        payload = raw_content
    else:
        try:
            payload = json.loads(raw_content or "{}")
        except json.JSONDecodeError:
            payload = {"raw": str(raw_content)}
    body = payload if isinstance(payload, dict) else {}

    # Extract REQUEST-ID echoed by ABDM and check whether Python sent it
    norm_headers = {k.lower(): _first(v) for k, v in (headers or {}).items()}
    request_id = (
        (body.get("response") or {}).get("requestId")
        or (body.get("resp") or {}).get("requestId")
        or norm_headers.get("request-id")
    )
    matched = sent_requests.get(request_id, {}).get("label") if request_id else None

    if config.ONLY_MATCHED_CALLBACKS and (not request_id or request_id not in sent_requests):
        log.info("[SKIP] Ignored callback with unknown/old request_id=%s (%s)", request_id, path)
        return None

    hit_breakpoint("4", "Python fetched new matching webhook", source=source, method=method, path=path)
    # === BREAKPOINT 5 (BP-2): Parsed JSON body ===
    hit_breakpoint("5", "Parsed webhook JSON body", keys=list(body.keys()))
    # === BREAKPOINT 6 (BP-3): Matched echoed REQUEST-ID back to our sent request ===
    hit_breakpoint("6", "Matched response.requestId to sent request", request_id=request_id, matched=matched)

    # === BREAKPOINT 7 (BP-4): Extract linkToken & abhaAddress from JSON / JWT and auto-map to DB ===
    data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
    link_token = body.get("linkToken") or data_obj.get("linkToken")
    abha_address = body.get("abhaAddress") or data_obj.get("abhaAddress")
    if link_token and not (isinstance(abha_address, str) and abha_address.strip()):
        try:
            from store import parse_jwt_payload
            jwt_claims = parse_jwt_payload(link_token)
            abha_address = jwt_claims.get("abhaAddress") or jwt_claims.get("sub") or abha_address
        except Exception:
            pass
    if link_token and not (isinstance(abha_address, str) and abha_address.strip()) and request_id:
        try:
            from store import get_db_connection
            with get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT AbhaAddress FROM abha_api_logs WHERE RequestId = %s AND AbhaAddress IS NOT NULL AND AbhaAddress != '' ORDER BY Id DESC LIMIT 1",
                    (str(request_id),),
                )
                lrow = cur.fetchone()
                if lrow and lrow.get("AbhaAddress"):
                    abha_address = lrow["AbhaAddress"]
        except Exception:
            pass
    if link_token:
        norm_abha = abha_address.strip().lower() if isinstance(abha_address, str) and abha_address.strip() else None
        key = norm_abha or request_id or uid
        save_token(key, {
            "abhaAddress": abha_address,
            "linkToken": link_token,
            "request_id": request_id,
            "received_at": received_at or now_iso(),
        })
        preview = link_token[:config.TOKEN_PREVIEW_LENGTH] + "..."
        hit_breakpoint("7", "Extracted linkToken & saved for UI", abhaAddress=key, token_preview=preview)
    elif body.get("error"):
        hit_breakpoint("7", "ABDM returned error in callback", error=body["error"])

    entry = {
        "uid": uid,
        "source": source,
        "path": path,
        "method": method,
        "request_id": request_id,
        "matched_request": matched,
        "received_at": received_at or now_iso(),
        "has_link_token": bool(link_token),
        "abhaAddress": abha_address,
        "payload": payload,
        "listener_confirmation": "I have received this message",
        "listener_status": "PROCESSED_BY_LISTENER",

    }
    received.append(entry)

    # === Audit Logging: Save incoming ABDM callback to MySQL ===
    try:
        from store import save_api_log
        save_api_log(
            log_type="ABDM_CALLBACK",
            endpoint=path,
            method=method,
            request_id=str(request_id or ""),
            abha_address=str(abha_address or ""),
            request_body=payload,
            response_body="PROCESSED_BY_LISTENER",
            http_status=200,
        )
    except Exception as e_cb:
        log.warning("[AUDIT-LOG] Failed to save callback log: %s", e_cb)

    # === BREAKPOINT 8 (BP-5): Callback stored -> dashboard refreshes & caller wakes up ===
    if request_id and request_id in pending_events:
        pending_events[request_id].set()
    hit_breakpoint("8", "Stored callback for dashboard display", total_callbacks=len(received))

    # Update live care context transaction state if matching request_id
    if request_id and request_id in care_context_transactions:
        txn = care_context_transactions[request_id]
        has_err = bool(body.get("error"))
        txn["status"] = "FAILED" if has_err else "SUCCESS"
        txn["message"] = "Care context linking failed via callback" if has_err else "Care context linking completed successfully via webhook callback"
        txn["updated_at"] = now_iso()
        txn["callback_payload"] = payload

    # ABDM Link-Token Generation Callback (/api/v3/hip/token/on-generate-token)
    if "on-generate-token" in path or "on_generate_token" in path or link_token:
        resp_rid = (body.get("response") or {}).get("requestId") or request_id or ""
        err = body.get("error")
        if resp_rid or abha_address:
            new_lt_status = "FAILED" if err else ("SUCCESS" if link_token else None)
            if new_lt_status:
                err_src = "ABDM_ERROR" if isinstance(err, dict) else None
                err_code = str(err.get("code") or "") if isinstance(err, dict) else None
                err_msg = str(err.get("message") or "") if isinstance(err, dict) else None
                try:
                    from store import update_care_context_status_by_request
                    update_care_context_status_by_request(
                        identifier=resp_rid,
                        status=new_lt_status,
                        abha_address=str(abha_address or ""),
                        error_source=err_src,
                        error_code=err_code,
                        error_message=err_msg,
                        ref_filter="LINK-TOKEN",
                    )
                except Exception as e:
                    log.warning("Could not update pending link-token status in DB from callback: %s", e)

    # ABDM Care Context Linking Callback (/api/v3/hip/link/on-carecontext or on_carecontext)
    if "on_carecontext" in path or "on-carecontext" in path or "Successfully Linked" in str(body.get("status", "")):
        abha = body.get("abhaAddress") or abha_address or ""
        resp_rid = (body.get("response") or {}).get("requestId") or request_id or ""
        err = body.get("error")
        new_status = "FAILED" if err else "SUCCESS"
        err_src = "ABDM_ERROR" if isinstance(err, dict) else None
        err_code = str(err.get("code") or "") if isinstance(err, dict) else None
        err_msg = str(err.get("message") or "") if isinstance(err, dict) else None
        log.info("[WEBHOOK] Care Context linking callback: abha=%s, resp_rid=%s, status=%s", abha, resp_rid, new_status)
        try:
            from store import update_care_context_status_by_request
            update_care_context_status_by_request(
                identifier=resp_rid,
                status=new_status,
                abha_address=abha,
                error_source=err_src,
                error_code=err_code,
                error_message=err_msg,
                exclude_link_token=True,
            )
            log.info("[WEBHOOK] Successfully updated abha_care_contexts to %s for abha=%s", new_status, abha)
        except Exception as e:
            log.warning("Could not update care context status in DB from callback: %s", e)

    # Inbound M2 Discovery Handler (dispatched when user searches records in ABHA app)
    if "discover" in path and (body.get("patient") or body.get("requestId")):
        log.info("[WEBHOOK] Dispatched inbound care-context discover to HIP handler")
        try:
            from routes_abdm import hip_patient_care_context_discover_internal
            asyncio.create_task(hip_patient_care_context_discover_internal(body, norm_headers))
        except Exception as e:
            log.warning("[WEBHOOK] Inbound discover dispatch error: %s", e)

    # Inbound M2 Link Init Handler
    if "link/care-context/init" in path:
        log.info("[WEBHOOK] Dispatched inbound link-init to HIP handler")
        try:
            from routes_abdm import hip_link_care_context_init_internal
            asyncio.create_task(hip_link_care_context_init_internal(body, norm_headers))
        except Exception as e:
            log.warning("[WEBHOOK] Inbound link-init dispatch error: %s", e)

    # Inbound M2 Link Confirm Handler
    if "link/care-context/confirm" in path:
        log.info("[WEBHOOK] Dispatched inbound link-confirm to HIP handler")
        try:
            from routes_abdm import hip_link_care_context_confirm_internal
            asyncio.create_task(hip_link_care_context_confirm_internal(body, norm_headers))
        except Exception as e:
            log.warning("[WEBHOOK] Inbound link-confirm dispatch error: %s", e)

    # ABDM on-init consentRequest mapping
    creq = body.get("consentRequest")
    cb_err_top = body.get("error")
    if (isinstance(creq, dict) and creq.get("id")) or ("consent" in path and cb_err_top):
        gw_cid = creq.get("id") if isinstance(creq, dict) else None
        resp_req_id = (body.get("response") or {}).get("requestId") or (body.get("resp") or {}).get("requestId") or request_id
        log.info("[WEBHOOK] Received on-init consentRequestId: %s (resp_req_id: %s, err=%s)", gw_cid, resp_req_id, bool(cb_err_top))
        from store import extract_error_details, get_db_connection, save_consent_error
        if gw_cid:
            try:
                with get_db_connection() as conn:
                    if resp_req_id:
                        conn.execute("""
                            UPDATE abha_consent_requests
                            SET ConsentRequestId = %s, UpdatedDate = %s
                            WHERE AbdmRequestId = %s OR ConsentRequestId = %s
                        """, (gw_cid, now_iso(), resp_req_id, resp_req_id))
                    else:
                        log.warning("[WEBHOOK] Received on-init consentRequestId=%s without resp_req_id; skipping unbounded update.", gw_cid)
                    conn.commit()
            except Exception as e:
                log.warning("Could not map gateway consentRequest id: %s", e)
        if cb_err_top:
            e_code, e_msg = extract_error_details(cb_err_top, "ABDM_ON_INIT_ERROR")
            save_consent_error(gw_cid or resp_req_id, "ABDM_ERROR", e_code, e_msg, status="FAILED")

    # ABDM Consent Request HIU / HIP Notification handler
    notif = body.get("notification")
    if isinstance(notif, dict):
        c_req_id = str(notif.get("consentRequestId") or "").strip()
        resp_req_fallback = str(
            ((body.get("response") or {}).get("requestId"))
            or ((body.get("resp") or {}).get("requestId"))
            or ""
        ).strip()
        c_status = str(notif.get("status") or "GRANTED").strip()
        artefacts = notif.get("consentArtefacts") or []
        artefact_ids = [a.get("id") for a in artefacts if isinstance(a, dict) and a.get("id")]
        if not artefact_ids and notif.get("consentId"):
            artefact_ids = [notif.get("consentId")]

        cdetail = notif.get("consentDetail")
        if isinstance(cdetail, dict) and notif.get("consentId"):
            if notif.get("consentId") not in artefact_ids:
                artefact_ids.append(notif.get("consentId"))
            try:
                from store import save_m1_otp_session, upsert_hip_consent_row
                cd_cid = str(notif.get("consentId")).strip()
                cd_pat_addr = str((cdetail.get("patient") or {}).get("id") or "").strip()
                cd_ccs = cdetail.get("careContexts") or []
                cd_hi_types = cdetail.get("hiTypes") or []
                cd_dr = ((cdetail.get("permission") or {}).get("dateRange") if isinstance(cdetail.get("permission"), dict) else {}) or {}
                cd_hip_id = str(((cdetail.get("hip") or {}).get("id")) or "").strip()
                cd_pid = ""
                if cd_pat_addr:
                    with get_db_connection() as conn:
                        cur = conn.cursor()
                        cur.execute(
                            "SELECT PatientId FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s ORDER BY UpdatedDate DESC LIMIT 1",
                            (cd_pat_addr.lower(),),
                        )
                        prow = cur.fetchone()
                        if prow and prow.get("PatientId"):
                            cd_pid = str(prow["PatientId"]).strip()
                hip_sess = {
                    "consentId": cd_cid,
                    "requestId": str((body.get("response") or {}).get("requestId") or request_id or ""),
                    "patientId": cd_pid,
                    "abhaAddress": cd_pat_addr,
                    "hipId": cd_hip_id,
                    "careContexts": cd_ccs,
                    "hiTypes": cd_hi_types,
                    "dateRange": cd_dr,
                    "created_at": now_iso(),
                }
                save_m1_otp_session(f"{C.PREFIX_HIP_CONSENT}{cd_cid}", hip_sess)
                if cd_pid:
                    save_m1_otp_session(f"{C.PREFIX_HIP_CONSENT_PAT}{cd_pid}", hip_sess)
                upsert_hip_consent_row(
                    consent_id=cd_cid,
                    consent_request_id=c_req_id or None,
                    patient_id=cd_pid,
                    patient_abha_address=cd_pat_addr,
                    hip_id=cd_hip_id,
                    hi_types=cd_hi_types,
                    date_from=str(cd_dr.get("from") or ""),
                    date_to=str(cd_dr.get("to") or ""),
                    care_contexts=cd_ccs,
                )
            except Exception as e_hc:
                log.warning("Could not cache HIP_CONSENT from webhook: %s", e_hc)

        log.info("[WEBHOOK] Consent notification received: req=%s, status=%s, artefacts=%s", c_req_id, c_status, artefact_ids)
        from store import extract_error_details, get_consent_request, get_db_connection, save_consent_error, update_consent_status

        target_id = c_req_id or resp_req_fallback
        if target_id:
            update_consent_status(target_id, c_status, artefact_ids)
        elif not isinstance(cdetail, dict):
            # Strict ID match only (Condition 1): never match all Status = 'REQUESTED' rows
            log.warning("[WEBHOOK] Consent notification missing both consentRequestId and response.requestId; skipping unbounded update.")

        notif_err = body.get("error") or notif.get("error")
        if notif_err and target_id:
            e_code, e_msg = extract_error_details(notif_err, "ABDM_NOTIFY_ERROR")
            save_consent_error(target_id, "ABDM_ERROR", e_code, e_msg, status=C.STATUS_FAILED)
        # Note: DENIED / REVOKED / EXPIRED are normal patient/ABDM decisions, not errors

        # A1 auto-chain trigger (Condition 3): fire ONLY when status == GRANTED, no error,
        # Direction is HIU/BOTH, and FlowStep is still HIU_CONSENT_INIT or HIU_CONSENT_GRANTED.
        if c_status.upper() == C.STATUS_GRANTED and not notif_err and target_id:
            try:
                crow = get_consent_request(target_id)
                if crow and str(crow.get("direction") or "HIU").upper() in ("HIU", "BOTH"):
                    fstep = str(crow.get("flowStep") or "").strip()
                    if fstep in ("", C.STEP_HIU_CONSENT_INIT, C.STEP_HIU_CONSENT_GRANTED):
                        try:
                            from abdm_flows import run_hiu_auto_flow, spawn_background_task
                            task = spawn_background_task(
                                run_hiu_auto_flow(crow["consentRequestId"]),
                                label=f"hiu_auto:{crow['consentRequestId']}",
                            )
                            if task is not None:
                                log.info("[WEBHOOK] Triggered background A1 HIU auto-flow for ConsentRequestId=%s", crow["consentRequestId"])
                        except RuntimeError:
                            # No running event loop (e.g. synchronous unit test invocation)
                            pass
            except Exception as e_a1:
                log.warning("Could not evaluate/trigger A1 HIU auto-flow for %s: %s", target_id, e_a1)

    # ABDM HIU Health Information on-request callback (/api/v3/hiu/health-information/on-request)
    hi_req_cb = body.get("hiRequest")
    if (isinstance(hi_req_cb, dict) and hi_req_cb.get("transactionId")) or ("hiu/health-information/on-request" in path and body.get("error")):
        abdm_txn_id = str((hi_req_cb or {}).get("transactionId") or "").strip()
        resp_rid = (body.get("response") or {}).get("requestId") or (body.get("resp") or {}).get("requestId") or request_id
        cb_err = body.get("error")
        if resp_rid or abdm_txn_id:
            try:
                from store import extract_error_details, rekey_health_information_transfer, save_transfer_error
                if abdm_txn_id and resp_rid:
                    rekey_health_information_transfer(
                        resp_rid,
                        abdm_txn_id,
                        status="FAILED" if cb_err else None,
                    )
                    log.info("[WEBHOOK] Mapped HIU on-request transactionId=%s for requestId=%s", abdm_txn_id, resp_rid)
                if cb_err:
                    e_code, e_msg = extract_error_details(cb_err, "ABDM_HI_ON_REQUEST_ERROR")
                    save_transfer_error(abdm_txn_id or resp_rid, "ABDM_ERROR", e_code, e_msg, status="FAILED")
            except Exception as e_hi:
                log.warning("Could not rekey HIU transactionId from on-request callback: %s", e_hi)

    # Senior Requirement 3: Invoke any registered callback listeners (retain task ref to avoid GC)
    for listener in _callback_listeners:
        try:
            if asyncio.iscoroutinefunction(listener):
                from abdm_flows import spawn_background_task
                spawn_background_task(listener(entry), label="callback_listener")
            else:
                listener(entry)
        except Exception as e:
            log.warning("Callback listener error: %s", e)

    if len(received) > 200:
        del received[:-200]
    return entry


async def seed_existing_webhook_items() -> None:
    """Read pre-existing webhook.site items, extract/cache all tokens, and mark as seen."""
    if not config.WEBHOOK_SITE_API:
        return
    try:
        async with build_httpx_client(config.POLL_TIMEOUT, url=config.WEBHOOK_SITE_API) as client:
            r = await client.get(
                config.WEBHOOK_SITE_API,
                params={"sorting": "newest", "per_page": config.WEBHOOK_PER_PAGE},
            )
        if r.status_code == 200:
            items = r.json().get("data", [])
            for item in reversed(items):
                uid = item.get("uuid")
                if not uid or uid in seen_uuids:
                    continue
                path = (item.get("url", "").split(config.WEBHOOK_SITE_TOKEN, 1)[-1]) or "/"
                process_callback(
                    source="startup-cache",
                    method=item.get("method", "POST"),
                    path=path,
                    headers=item.get("headers") or {},
                    raw_content=item.get("content") or "{}",
                    uid=uid,
                    received_at=item.get("created_at"),
                )
            log.info("[STARTUP] Processed & cached %d webhook items from webhook.site", len(items))
    except Exception as exc:
        log.warning("[STARTUP] Could not seed webhook.site items: %s", exc)


async def poll_webhook_site(force: bool = False, clear_seen: bool = False) -> int:
    """Demo-only transport: poll webhook.site API and pass new callbacks to process_callback()."""
    global _rate_limit_until
    if clear_seen:
        seen_uuids.clear()
        _rate_limit_until = 0.0

    if force:
        _rate_limit_until = 0.0

    if (not force and not config.ENABLE_WEBHOOK_POLLING) or not config.WEBHOOK_SITE_API or time.time() < _rate_limit_until:
        return 0

    async with _poll_lock:
        if not force and time.time() < _rate_limit_until:
            return 0
        try:
            async with build_httpx_client(config.POLL_TIMEOUT, url=config.WEBHOOK_SITE_API) as client:
                r = await client.get(
                    config.WEBHOOK_SITE_API,
                    params={"sorting": "newest", "per_page": config.WEBHOOK_PER_PAGE},
                )
        except Exception as exc:
            log.warning("[POLL] Failed to connect to webhook.site: %s", exc)
            return 0

        if r.status_code == 429:
            # Respect Webhook.site 40-second rate limiting window
            _rate_limit_until = time.time() + 40.0
            log.warning("[POLL] webhook.site rate-limited (429); backing off 40s")
            return 0
        if r.status_code != 200:
            log.warning("[POLL] webhook.site poll failed: %s %s", r.status_code, r.text[:config.LOG_PREVIEW_LENGTH])
            return 0

        new_count = 0
        for item in reversed(r.json().get("data", [])):
            uid = item.get("uuid")
            if not uid or uid in seen_uuids:
                continue
            path = (item.get("url", "").split(config.WEBHOOK_SITE_TOKEN, 1)[-1]) or "/"
            res = process_callback(
                source="webhook.site-poll",
                method=item.get("method", "POST"),
                path=path,
                headers=item.get("headers") or {},
                raw_content=item.get("content") or "{}",
                uid=uid,
                received_at=item.get("created_at"),
            )
            if res:
                new_count += 1
        return new_count


async def wait_for_callback(
    request_id: str,
    timeout_sec: float | None = None,
    expected_abha: str | None = None,
    require_link_token: bool = False,
) -> dict | None:
    """Poll briefly until the callback matching request_id or expected_abha arrives or timeout expires."""
    wait_sec = config.CALLBACK_WAIT_SECONDS if timeout_sec is None else timeout_sec
    norm_expected = expected_abha.strip().lower() if expected_abha else None
    ev = asyncio.Event()
    pending_events[request_id] = ev

    def _matches(cb: dict) -> bool:
        if require_link_token and not cb.get("has_link_token"):
            return False
        if cb.get("request_id") == request_id:
            return True
        if require_link_token and norm_expected and cb.get("abhaAddress") and cb.get("abhaAddress").strip().lower() == norm_expected:
            return True
        return False

    try:
        for cb in reversed(received):
            if _matches(cb):
                return cb
        if require_link_token and norm_expected and norm_expected in link_tokens and link_tokens[norm_expected].get("linkToken"):
            return {"payload": link_tokens[norm_expected], "request_id": request_id}

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            await asyncio.sleep(config.POLL_STEP_SECONDS)
            await poll_webhook_site()
            for cb in reversed(received):
                if _matches(cb):
                    return cb
            if require_link_token and norm_expected and norm_expected in link_tokens and link_tokens[norm_expected].get("linkToken"):
                return {"payload": link_tokens[norm_expected], "request_id": request_id}
            if ev.is_set():
                match = next((cb for cb in reversed(received) if _matches(cb)), None)
                if match:
                    return match
        return None
    finally:
        pending_events.pop(request_id, None)


async def poll_loop() -> None:
    """Background polling task (demo-only)."""
    if not config.ENABLE_WEBHOOK_POLLING:
        return
    log.info("[POLL-LOOP] Background poller started (every %ss)", config.POLL_SECONDS)
    while True:
        await asyncio.sleep(config.POLL_SECONDS)
        # Avoid double-polling webhook.site when an active request is already polling
        if pending_events:
            continue
        try:
            await poll_webhook_site()
        except Exception as exc:
            log.warning("[POLL-LOOP] error: %s", exc)

