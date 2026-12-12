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


def _is_proxy_reachable(proxy_url: str, timeout: float | None = None) -> bool:
    """Check TCP connectivity to configured proxy host:port (cached by ABDM_PROXY_CHECK_TTL_SECONDS)."""
    probe_timeout = timeout if timeout is not None else config.ABDM_PROXY_PROBE_TIMEOUT
    now = time.time()
    cached = _proxy_reachability_cache.get(proxy_url)
    if cached is not None and (now - cached[1]) < config.ABDM_PROXY_CHECK_TTL_SECONDS:
        return cached[0]

    parsed = urlparse(proxy_url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 8080)
    if not host:
        return False

    reachable = False
    try:
        with socket.create_connection((host, port), timeout=probe_timeout):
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


def _persist_bridge_url_to_env(url: str) -> None:
    """Keep .env WEBHOOK_SITE_BASE synced with the active ngrok/bridge URL."""
    try:
        env_path = config.ENV_FILE
        if env_path.exists():
            lines = env_path.read_text(encoding="utf-8").splitlines()
            updated = False
            new_lines = []
            for line in lines:
                if line.startswith("WEBHOOK_SITE_BASE="):
                    new_lines.append(f"WEBHOOK_SITE_BASE={url}")
                    updated = True
                else:
                    new_lines.append(line)
            if not updated:
                new_lines.append(f"WEBHOOK_SITE_BASE={url}")
            env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception as exc:
        log.warning("Could not persist WEBHOOK_SITE_BASE to .env: %s", exc)


async def register_bridge_url(custom_url: str | None = None) -> dict:
    """Register callback URL with ABDM gateway (auto-detecting live ngrok if available)."""
    target_url = custom_url.strip().rstrip("/") if custom_url and custom_url.strip() else None
    if not target_url:
        target_url = await detect_active_ngrok_url() or config.WEBHOOK_SITE_URL
    if not target_url:
        raise HTTPException(400, "No bridge URL configured")
    res = await send_to_abdm("PATCH", config.BRIDGE_URL_ENDPOINT, {"url": target_url}, "register-bridge")
    res["bridge_url"] = target_url
    config.WEBHOOK_SITE_BASE = target_url
    config.WEBHOOK_SITE_URL = target_url
    # Keep runtime PUBLIC_BASE_URL / DATA_PUSH_URL synced with live HTTPS tunnel so HIU API 14 uses HTTPS
    if target_url.startswith("https://") and "webhook.site" not in target_url.lower():
        if "localhost" in config.PUBLIC_BASE_URL or "127.0.0.1" in config.PUBLIC_BASE_URL or not config.PUBLIC_BASE_URL.startswith("https://"):
            config.PUBLIC_BASE_URL = target_url
        if "localhost" in config.DATA_PUSH_URL or "127.0.0.1" in config.DATA_PUSH_URL or not config.DATA_PUSH_URL.startswith("https://"):
            config.DATA_PUSH_URL = f"{target_url}/api/abdm/hiu/data/push"
    _persist_bridge_url_to_env(target_url)
    return res

