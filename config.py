"""Application configuration loaded strictly from environment variables / .env."""
import os
from pathlib import Path
from dotenv import load_dotenv

import abdm_constants as C

ENV_FILE = Path(__file__).parent / ".env"
load_dotenv(ENV_FILE, override=True)


def require(name: str) -> str:
    """Return a required env variable or fail fast on startup."""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required setting: {name}")
    return value


# Feature toggles (keep production Inbox enabled; disable demo rehearsal routes & polling in production)
ENABLE_WEBHOOK_POLLING = os.getenv("ENABLE_WEBHOOK_POLLING", "0") == "1"
ENABLE_INBOX_ROUTES = os.getenv("ENABLE_INBOX_ROUTES", "1") == "1"
ENABLE_DEMO_ROUTES = os.getenv("ENABLE_DEMO_ROUTES", "0") == "1"
# Must be 0 when Postman (not Python) sends the ABDM requests (e.g. CEO demo)
ONLY_MATCHED_CALLBACKS = os.getenv("ONLY_MATCHED_CALLBACKS", "0") == "1"
DEBUG_BREAKPOINTS = os.getenv("DEBUG_BREAKPOINTS", "0") == "1"

# Required ABDM credentials & facility identity
CLIENT_ID = require("ABDM_CLIENT_ID")
CLIENT_SECRET = require("ABDM_CLIENT_SECRET")
HIP_ID = require("ABDM_HIP_ID")
HIU_ID = os.getenv("ABDM_HIU_ID", HIP_ID)
CM_ID = require("ABDM_CM_ID")

FACILITY_NAME = os.getenv("FACILITY_NAME", HIP_ID)
REQUESTER_IDENTIFIER = os.getenv("ABDM_REQUESTER_ID", HIP_ID)
DEFAULT_COUNTER_ID = os.getenv("ABDM_DEFAULT_COUNTER_ID", "REG-01")
DEFAULT_HI_TYPE = os.getenv("DEFAULT_HI_TYPE", C.HI_TYPE_OP_CONSULTATION)
DEFAULT_PATIENT_MOBILE = os.getenv("DEFAULT_PATIENT_MOBILE", "")
DEMO_ABHA_ADDRESS = os.getenv("DEMO_ABHA_ADDRESS", "")

# Server & local public URL settings
SERVER_HOST = os.getenv("SERVER_HOST", "0.0.0.0")
SERVER_PORT = int(os.getenv("SERVER_PORT", "8000"))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", f"http://localhost:{SERVER_PORT}").rstrip("/")
DATA_PUSH_URL = os.getenv("ABDM_DATA_PUSH_URL", f"{PUBLIC_BASE_URL}/api/abdm/hiu/data/push")
NGROK_INSPECTOR_URL = os.getenv("NGROK_INSPECTOR_URL", "http://127.0.0.1:4040/api/tunnels")

# ABDM Gateway base & endpoint URLs
ABDM_BASE_URL = require("ABDM_BASE_URL").rstrip("/")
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
ABDM_PATIENT_ON_SHARE_URL = os.getenv(
    "ABDM_PATIENT_ON_SHARE_URL",
    f"{ABDM_BASE_URL}/api/hiecm/patient-share/v3/on-share",
)

# Milestone 1 (M1 - ABHA) endpoints & settings
ABHA_BASE_URL = require("ABHA_BASE_URL").rstrip("/")
ABHA_CERT_URL = os.getenv("ABHA_CERT_URL", f"{ABHA_BASE_URL}/abha/api/v3/profile/public/certificate")
ABDM_PUBLIC_CERT_PEM = os.getenv("ABDM_PUBLIC_CERT_PEM", "")
RSA_PADDING_ALGORITHM = os.getenv("RSA_PADDING_ALGORITHM", "OAEP-SHA1")
ABHA_CONSENT_CODE = os.getenv("ABHA_CONSENT_CODE", "abha-enrollment")
ABHA_CONSENT_VERSION = os.getenv("ABHA_CONSENT_VERSION", "1.4")

ABHA_ENROL_REQUEST_OTP_URL = os.getenv("ABHA_ENROL_REQUEST_OTP_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/request/otp")
ABHA_ENROL_BY_AADHAAR_URL = os.getenv("ABHA_ENROL_BY_AADHAAR_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/enrol/byAadhaar")
ABHA_ENROL_AUTH_BY_ABDM_URL = os.getenv("ABHA_ENROL_AUTH_BY_ABDM_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/auth/byAbdm")
ABHA_ENROL_SUGGESTION_URL = os.getenv("ABHA_ENROL_SUGGESTION_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/enrol/suggestion")
ABHA_ENROL_ABHA_ADDRESS_URL = os.getenv("ABHA_ENROL_ABHA_ADDRESS_URL", f"{ABHA_BASE_URL}/abha/api/v3/enrollment/enrol/abha-address")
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
ABDM_SHORT_TIMEOUT = float(os.getenv("ABDM_SHORT_TIMEOUT", "10.0"))
POLL_TIMEOUT = float(os.getenv("POLL_TIMEOUT", "20"))
ABDM_PROXY_URL = os.getenv("ABDM_PROXY_URL", "").strip()
ABDM_PROXY_AUTO_DETECT = os.getenv("ABDM_PROXY_AUTO_DETECT", "1").strip().lower() not in ("0", "false", "no")
ABDM_PROXY_CHECK_TTL_SECONDS = float(os.getenv("ABDM_PROXY_CHECK_TTL_SECONDS", "15.0"))
ABDM_PROXY_PROBE_TIMEOUT = float(os.getenv("ABDM_PROXY_PROBE_TIMEOUT", "0.35"))
HTTPX_TRUST_ENV = os.getenv("HTTPX_TRUST_ENV", "1").strip().lower() not in ("0", "false", "no")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "5"))
POLL_STEP_SECONDS = float(os.getenv("POLL_STEP_SECONDS", "0.5"))
# Reduced from 35s to 2.0s: if ABDM callback takes longer (up to 10 min),
# returns 'PENDING' immediately after 2 sec so ProDoc UI never hangs.
CALLBACK_WAIT_SECONDS = float(os.getenv("CALLBACK_WAIT_SECONDS", "2.0"))
LINK_TOKEN_CALLBACK_WAIT_SECONDS = float(os.getenv("LINK_TOKEN_CALLBACK_WAIT_SECONDS", "10.0"))
SIMULATE_WAIT_SECONDS = float(os.getenv("SIMULATE_WAIT_SECONDS", "2.0"))
WEBHOOK_PER_PAGE = int(os.getenv("WEBHOOK_PER_PAGE", "50"))
TOKEN_EXPIRY_FALLBACK = int(os.getenv("TOKEN_EXPIRY_FALLBACK", "600"))
TOKEN_REFRESH_BUFFER_SECONDS = int(os.getenv("TOKEN_REFRESH_BUFFER_SECONDS", "30"))
M1_OTP_SESSION_TTL_SECONDS = int(os.getenv("M1_OTP_SESSION_TTL_SECONDS", "1800"))
LOG_PREVIEW_LENGTH = int(os.getenv("LOG_PREVIEW_LENGTH", "400"))
TOKEN_PREVIEW_LENGTH = int(os.getenv("TOKEN_PREVIEW_LENGTH", "24"))
DEFAULT_CONSENT_LOOKBACK_DAYS = int(os.getenv("DEFAULT_CONSENT_LOOKBACK_DAYS", "365"))
DEFAULT_CONSENT_ERASE_DAYS = int(os.getenv("DEFAULT_CONSENT_ERASE_DAYS", "30"))
INBOX_REFRESH_INTERVAL_MS = int(os.getenv("INBOX_REFRESH_INTERVAL_MS", "5000"))
DASHBOARD_REFRESH_INTERVAL_MS = int(os.getenv("DASHBOARD_REFRESH_INTERVAL_MS", "1500"))
HIP_REFRESH_INTERVAL_MS = int(os.getenv("HIP_REFRESH_INTERVAL_MS", "4000"))

# Flow Orchestration & Retry Settings (A1 / A2 / A3)
ABDM_HI_ON_REQUEST_WAIT_SECONDS = float(os.getenv("ABDM_HI_ON_REQUEST_WAIT_SECONDS", "8.0"))
ABDM_HI_ON_REQUEST_POLL_STEP = float(os.getenv("ABDM_HI_ON_REQUEST_POLL_STEP", "0.5"))
ABDM_FLOW_STEP_MAX_RETRIES = int(os.getenv("ABDM_FLOW_STEP_MAX_RETRIES", "2"))
ABDM_FLOW_RETRY_BACKOFF_SECONDS = float(os.getenv("ABDM_FLOW_RETRY_BACKOFF_SECONDS", "1.0"))
ABDM_FLOW_LOCK_TTL_SECONDS = int(os.getenv("ABDM_FLOW_LOCK_TTL_SECONDS", "300"))
ABDM_HIU_SWEEP_INTERVAL_SECONDS = int(os.getenv("ABDM_HIU_SWEEP_INTERVAL_SECONDS", "120"))
ABDM_HIU_SWEEP_MIN_AGE_SECONDS = int(os.getenv("ABDM_HIU_SWEEP_MIN_AGE_SECONDS", "60"))
ABDM_HIU_SWEEP_MAX_ATTEMPTS = int(os.getenv("ABDM_HIU_SWEEP_MAX_ATTEMPTS", "5"))
ABDM_REKEY_MAX_ATTEMPTS = int(os.getenv("ABDM_REKEY_MAX_ATTEMPTS", "3"))
ABDM_REKEY_RETRY_BACKOFF_SECONDS = float(os.getenv("ABDM_REKEY_RETRY_BACKOFF_SECONDS", "0.05"))
ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK = (
    os.getenv("ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK", "1").strip().lower() not in ("0", "false", "no")
)

# Security & Authentication Settings
# PRODOC_API_KEY: if set, ProDoc/Postman calls must send X-API-Key or Bearer <key>
PRODOC_API_KEY = os.getenv("PRODOC_API_KEY", "").strip()
ADMIN_VIEWER_USERNAME = os.getenv("ADMIN_VIEWER_USERNAME", "prodoc_admin").strip()
ADMIN_VIEWER_PASSWORD = os.getenv("ADMIN_VIEWER_PASSWORD", "").strip()

# Database Settings (Python Middleware Dedicated MySQL Database)
MYSQL_HOST = require("MYSQL_HOST")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
MYSQL_USER = require("MYSQL_USER")
ALLOW_EMPTY_DB_PASSWORD = os.getenv("ALLOW_EMPTY_DB_PASSWORD", "0").strip().lower() in ("1", "true", "yes")
MYSQL_PASSWORD = (os.getenv("MYSQL_PASSWORD") or "") if ALLOW_EMPTY_DB_PASSWORD else require("MYSQL_PASSWORD")
MYSQL_DATABASE = require("MYSQL_DATABASE")
