"""
settings.py - Centralized operational settings and timeout configuration for ABDM Middleware.

Configures fast acknowledgment timeouts so hospital UI (ProDoc) never freezes.
If ABDM callback arrives after 1-2 seconds (can take up to 10 minutes in sandbox),
Python immediately returns 'PENDING' to ProDoc with transactionId.
ProDoc later checks status via API 9: GET /api/abdm/hip/care-context/status/{transactionId}.
"""
import config

# Fast acknowledgment timeout (centralized in config.py)
CALLBACK_WAIT_SECONDS: float = config.CALLBACK_WAIT_SECONDS
POLL_STEP_SECONDS: float = config.POLL_STEP_SECONDS

# Re-export all config attributes for convenience
for attr in dir(config):
    if not attr.startswith("__"):
        globals()[attr] = getattr(config, attr)
