"""FastAPI entrypoint wiring production ABDM routes and optional demo routes."""
import asyncio
import json
import secrets
import time
import uuid
from contextlib import asynccontextmanager

# Application entrypoint
import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

import config
import routes_abdm
import routes_demo
import routes_inbox
from abdm_client import detect_active_ngrok_url, format_proxy_error_detail, register_bridge_url
from store import log, now_iso, received, save_api_log


async def _auto_patch_ngrok_bridge():
    """Auto-detect active ngrok URL on startup and register it as the ABDM bridge URL."""
    try:
        ngrok_url = await detect_active_ngrok_url()
        if ngrok_url:
            log.info("[NGROK] Active tunnel detected: %s", ngrok_url)
            res = await register_bridge_url(ngrok_url)
            log.info("[NGROK] Registered bridge URL with ABDM Gateway (HTTP %s)", res.get("http_status"))
    except Exception as exc:
        log.warning("[NGROK] Startup auto-patch skipped: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("=== ProDoc ABDM Production Middleware starting (Zero Polling, Event-Driven) ===")
    if not config.PRODOC_API_KEY:
        log.warning(
            "[SECURITY WARNING] PRODOC_API_KEY is not set; ProDoc API endpoints do not require an API key."
        )
    from abdm_flows import resume_stale_hiu_flows, run_periodic_hiu_sweep, spawn_background_task
    spawn_background_task(_auto_patch_ngrok_bridge(), label="ngrok_bridge_patch")
    spawn_background_task(resume_stale_hiu_flows(), label="hiu_recovery_sweep")
    sweep_task = asyncio.create_task(run_periodic_hiu_sweep())
    try:
        yield
    finally:
        sweep_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="ProDoc ABDM Middleware (M1, M2 & M3)", lifespan=lifespan)


@app.exception_handler(httpx.RequestError)
async def proxy_error_handler(request: Request, exc: httpx.RequestError):
    """Return an actionable HTTP 502 error instead of an unhandled 500 traceback on proxy/network failures."""
    detail = format_proxy_error_detail(exc)
    log.error("[HTTPX-TRANSPORT] %s %s -> %s", request.method, request.url.path, detail)
    return JSONResponse(status_code=502, content={"detail": detail})


_PUBLIC_AND_WEBHOOK_EXACT = {
    "/health",
    "/favicon.ico",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/callbacks",
    "/api/abdm/hiu/data/push",
    "/api-hiu/data/notification",
}
_ABDM_INBOUND_PREFIXES = (
    "/api/v3/",
    "/api/hiecm/",
    "/v1.0/",
    "/v0.5/",
    "/api/abdm/webhook/",
    "/webhook",
)


def _check_prodoc_api_key(request: Request) -> bool:
    """Validate X-API-Key or Bearer token when PRODOC_API_KEY is configured."""
    expected = config.PRODOC_API_KEY
    if not expected:
        return True
    hdr_key = (request.headers.get("x-api-key") or "").strip()
    if hdr_key and secrets.compare_digest(hdr_key, expected):
        return True
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok and secrets.compare_digest(tok, expected):
            return True
    return False


@app.middleware("http")
async def audit_logging_middleware(request: Request, call_next):
    """
    Audit Middleware:
    Captures:
      1. What ProDoc/Postman sends (Request body, method, path)
      2. What Python returns to ProDoc/Postman (Response body, HTTP status, execution time)
    Stores both in MySQL table `abha_api_logs` for live debugging and audit trail.
    """
    path = request.url.path
    # Ignore polling, UI dashboard, documentation, and static endpoints to avoid log noise
    if path in ("/callbacks", "/docs", "/openapi.json", "/favicon.ico", "/inbox/data", "/dashboard", "/inbox", "/api/abdm/inbox", "/api/abdm/inbox/clear", "/api/abdm/logs", "/api/abdm/notifications/inbox", "/hip-transfer", "/api/abdm/hip-transfer", "/api/abdm/hip/requests", "/reset-demo", "/bridge-url"):
        return await call_next(request)

    start_time = time.time()

    # Read incoming request body from ProDoc / Postman
    req_body_bytes = await request.body()
    patient_id = ""
    abha_address = ""
    req_payload = None
    if req_body_bytes:
        try:
            req_payload = json.loads(req_body_bytes.decode("utf-8"))
            if isinstance(req_payload, dict):
                patient_id = str(req_payload.get("patientId") or "")
                abha_address = str(req_payload.get("abhaAddress") or "")
                if not patient_id and req_payload.get("patient") and isinstance(req_payload["patient"], list) and len(req_payload["patient"]) > 0:
                    patient_id = str(req_payload["patient"][0].get("referenceNumber") or "")
        except Exception:
            req_payload = req_body_bytes.decode("utf-8", errors="replace")

    # Process the request through FastAPI routes
    try:
        response = await call_next(request)
    except Exception as unhandled_exc:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        try:
            save_api_log(
                log_type="PRODOC_REQUEST",
                endpoint=path,
                method=request.method,
                patient_id=patient_id,
                abha_address=abha_address,
                request_body=req_payload,
                response_body=json.dumps({"error": {"code": "INTERNAL_SERVER_ERROR", "message": str(unhandled_exc)}}),
                http_status=500,
                execution_time_ms=duration_ms,
            )
        except Exception:
            pass
        raise
    duration_ms = round((time.time() - start_time) * 1000, 2)

    # Read response body sent back to ProDoc
    res_body_bytes = b""
    async for chunk in response.body_iterator:
        res_body_bytes += chunk

    res_text = res_body_bytes.decode("utf-8", errors="replace")

    # Save ProDoc <-> Python interaction to MySQL abha_api_logs
    try:
        save_api_log(
            log_type="PRODOC_REQUEST",
            endpoint=path,
            method=request.method,
            patient_id=patient_id,
            abha_address=abha_address,
            request_body=req_payload,
            response_body=res_text,
            http_status=response.status_code,
            execution_time_ms=duration_ms,
        )
    except Exception as e_log:
        log.warning("[AUDIT-LOG] Failed to save ProDoc API log: %s", e_log)

    # Ensure any incoming ngrok / ABDM callback or push not handled by catch-all also appears on Dashboard
    host_hdr = (request.headers.get("x-forwarded-host", "") + " " + request.headers.get("host", "")).lower()
    is_ngrok_req = "ngrok" in host_hdr
    is_callback_path = any(seg in path for seg in (
        "/api/v3/", "/api/hiecm/", "/v0.5/", "/v1.0/", "/webhook",
        "/care-context/discover", "/link/care-context/", "/hiu/data/push",
        "/data/notification", "/consent/on-notify", "/health-information/on-request",
        "/health-information/notify", "/patients/profile/share", "/patient/share",
    ))
    if not getattr(request.state, "webhook_logged", False) and (is_callback_path or (is_ngrok_req and request.method != "GET")):
        try:
            body_obj = req_payload if req_payload is not None else {"raw": req_body_bytes.decode("utf-8", errors="replace")}
            rid_hdr = request.headers.get("request-id") or (body_obj.get("requestId") if isinstance(body_obj, dict) else None)
            received.append({
                "uid": f"cb-{uuid.uuid4()}",
                "source": "ngrok-incoming" if is_ngrok_req else "direct-endpoint",
                "path": path,
                "method": request.method,
                "request_id": rid_hdr,
                "matched_request": "Ngrok / ABDM Incoming" if is_ngrok_req else "Direct Endpoint",
                "received_at": now_iso(),
                "has_link_token": isinstance(body_obj, dict) and bool(body_obj.get("linkToken")),
                "abhaAddress": abha_address or (body_obj.get("abhaAddress") if isinstance(body_obj, dict) else ""),
                "payload": body_obj,
                "listener_confirmation": "I have received this message",
                "listener_status": "CAPTURED_BY_MIDDLEWARE",
            })
            if len(received) > 200:
                del received[:-200]
            save_api_log(
                log_type="ABDM_CALLBACK",
                endpoint=path,
                method=request.method,
                request_id=str(rid_hdr or ""),
                patient_id=patient_id,
                abha_address=str(abha_address or (body_obj.get("abhaAddress") if isinstance(body_obj, dict) else "") or ""),
                request_body=body_obj,
                response_body=res_text or "CAPTURED_BY_MIDDLEWARE",
                http_status=response.status_code,
                execution_time_ms=duration_ms,
            )
        except Exception as e_cb_rec:
            log.warning("[WEBHOOK-MIRROR] Could not mirror request to dashboard feed: %s", e_cb_rec)

    return Response(
        content=res_body_bytes,
        status_code=response.status_code,
        headers=dict(response.headers),
        media_type=response.media_type,
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Return 204 No Content for browser favicon requests to keep server logs clean."""
    return Response(status_code=204)


@app.middleware("http")
async def security_auth_middleware(request: Request, call_next):
    """Enforce optional X-API-Key on ProDoc API routes when PRODOC_API_KEY is configured."""
    path = request.url.path.rstrip("/") or "/"
    if config.PRODOC_API_KEY:
        if path not in _PUBLIC_AND_WEBHOOK_EXACT and not any(path.startswith(pfx) for pfx in _ABDM_INBOUND_PREFIXES):
            if not _check_prodoc_api_key(request):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or missing X-API-Key for ProDoc ABDM API."},
                )

    return await call_next(request)


app.include_router(routes_abdm.router)
if config.ENABLE_INBOX_ROUTES:
    app.include_router(routes_inbox.router)
if config.ENABLE_DEMO_ROUTES:
    app.include_router(routes_demo.router)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=config.SERVER_HOST, port=config.SERVER_PORT, reload=True)

