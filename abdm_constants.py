"""Shared ABDM protocol constants, flow lifecycle steps, display labels, and status strings.

All string values defined here match the persisted database values, inbox UI filters,
and ABDM gateway payloads byte-for-byte.
"""

# ------------------------------------------------------------------------------
# Consent & Transfer Statuses
# ------------------------------------------------------------------------------
STATUS_REQUESTED = "REQUESTED"
STATUS_GRANTED = "GRANTED"
STATUS_DENIED = "DENIED"
STATUS_REVOKED = "REVOKED"
STATUS_EXPIRED = "EXPIRED"
STATUS_FAILED = "FAILED"
STATUS_COMPLETED = "COMPLETED"
STATUS_IN_PROGRESS = "IN_PROGRESS"
STATUS_SKIPPED_FALLBACK = "SKIPPED_FALLBACK"
STATUS_SKIPPED_COMPLETED = "SKIPPED_COMPLETED"
STATUS_SKIPPED_ALREADY_ACKNOWLEDGED = "SKIPPED_ALREADY_ACKNOWLEDGED"
STATUS_SUCCESS = "SUCCESS"
STATUS_PENDING = "PENDING"

PATIENT_DECISION_STATUSES = (STATUS_DENIED, STATUS_REVOKED, STATUS_EXPIRED)
COMPLETED_STEP_STATUSES = (STATUS_COMPLETED, STATUS_SKIPPED_FALLBACK)
PRESERVED_STEP_STATUSES = (
    STATUS_COMPLETED,
    STATUS_SKIPPED_FALLBACK,
    STATUS_SKIPPED_COMPLETED,
    STATUS_SKIPPED_ALREADY_ACKNOWLEDGED,
)

# ------------------------------------------------------------------------------
# Consent Lifecycle Flow Steps (abha_consent_requests.FlowStep)
# ------------------------------------------------------------------------------
STEP_HIU_CONSENT_INIT = "HIU_CONSENT_INIT"
STEP_HIU_CONSENT_GRANTED = "HIU_CONSENT_GRANTED"
STEP_HIU_CONSENT_STATUS = "HIU_CONSENT_STATUS"
STEP_HIU_CONSENT_ARTEFACT = "HIU_CONSENT_ARTEFACT"
STEP_HIU_HI_REQUESTED = "HIU_HI_REQUESTED"
STEP_HIP_CONSENT_RECEIVED = "HIP_CONSENT_RECEIVED"
STEP_HIP_ON_NOTIFY = "HIP_ON_NOTIFY"
STEP_HIP_HI_REQUESTED = "HIP_HI_REQUESTED"
STEP_HIP_ON_REQUEST = "HIP_ON_REQUEST"
STEP_HIP_DATA_PUSHED = "HIP_DATA_PUSHED"
STEP_HIP_NOTIFIED = "HIP_NOTIFIED"
STEP_COMPLETED = "COMPLETED"
STEP_PATIENT_DECISION = "PATIENT_DECISION"

# ------------------------------------------------------------------------------
# Human-Readable Flow Status Texts (abha_consent_requests.FlowStatus)
# ------------------------------------------------------------------------------
LABEL_HIU_CONSENT_INIT = "Requested to Patient"
LABEL_HIU_CONSENT_GRANTED = "Patient approved consent"
LABEL_HIU_CONSENT_STATUS = "Consent status checked"
LABEL_HIU_CONSENT_ARTEFACT = "Consent artefact loaded"
LABEL_HIU_HI_REQUESTED = "Health info requested"
LABEL_HIP_CONSENT_RECEIVED = "Consent notified to HIP"
LABEL_HIP_ON_NOTIFY = "HIP notified"
LABEL_HIP_HI_REQUESTED = "HI request received"
LABEL_HIP_ON_REQUEST = "HIP acknowledged request"
LABEL_HIP_DATA_PUSHED = "Data pushed"
LABEL_HIP_NOTIFIED = "Transfer notified"
LABEL_COMPLETED = "Health information received"

FLOW_STEP_ORDER: dict[str, int] = {
    STEP_HIU_CONSENT_INIT: 10,
    STEP_HIU_CONSENT_GRANTED: 20,
    STEP_HIU_CONSENT_STATUS: 30,
    STEP_HIU_CONSENT_ARTEFACT: 40,
    STEP_HIU_HI_REQUESTED: 50,
    STEP_HIP_CONSENT_RECEIVED: 55,
    STEP_HIP_ON_NOTIFY: 60,
    STEP_HIP_HI_REQUESTED: 65,
    STEP_HIP_ON_REQUEST: 70,
    STEP_HIP_DATA_PUSHED: 80,
    STEP_HIP_NOTIFIED: 90,
    STEP_COMPLETED: 100,
}

FLOW_STEP_LABELS: dict[str, str] = {
    STEP_HIU_CONSENT_INIT: LABEL_HIU_CONSENT_INIT,
    STEP_HIU_CONSENT_GRANTED: LABEL_HIU_CONSENT_GRANTED,
    STEP_HIU_CONSENT_STATUS: LABEL_HIU_CONSENT_STATUS,
    STEP_HIU_CONSENT_ARTEFACT: LABEL_HIU_CONSENT_ARTEFACT,
    STEP_HIU_HI_REQUESTED: LABEL_HIU_HI_REQUESTED,
    STEP_HIP_CONSENT_RECEIVED: LABEL_HIP_CONSENT_RECEIVED,
    STEP_HIP_ON_NOTIFY: LABEL_HIP_ON_NOTIFY,
    STEP_HIP_HI_REQUESTED: LABEL_HIP_HI_REQUESTED,
    STEP_HIP_ON_REQUEST: LABEL_HIP_ON_REQUEST,
    STEP_HIP_DATA_PUSHED: LABEL_HIP_DATA_PUSHED,
    STEP_HIP_NOTIFIED: LABEL_HIP_NOTIFIED,
    STEP_COMPLETED: LABEL_COMPLETED,
}

# ------------------------------------------------------------------------------
# Session Key Prefixes
# ------------------------------------------------------------------------------
PREFIX_HIP_CONSENT = "HIP_CONSENT:"
PREFIX_HIP_CONSENT_PAT = "HIP_CONSENT_PAT:"

# ------------------------------------------------------------------------------
# ABDM Purpose Defaults
# ------------------------------------------------------------------------------
PURPOSE_CODE_CAREMGT = "CAREMGT"
PURPOSE_TEXT_CAREMGT = "Care Management"

# ------------------------------------------------------------------------------
# ABDM Health Information (HI) Types
# ------------------------------------------------------------------------------
HI_TYPE_OP_CONSULTATION = "OPConsultation"
HI_TYPE_PRESCRIPTION = "Prescription"
HI_TYPE_DIAGNOSTIC_REPORT = "DiagnosticReport"
HI_TYPE_DISCHARGE_SUMMARY = "DischargeSummary"
HI_TYPE_IMMUNIZATION_RECORD = "ImmunizationRecord"
HI_TYPE_HEALTH_DOCUMENT_RECORD = "HealthDocumentRecord"
HI_TYPE_WELLNESS_RECORD = "WellnessRecord"
HI_TYPE_INVOICE_RECORD = "InvoiceRecord"

SUPPORTED_HI_TYPES = (
    HI_TYPE_OP_CONSULTATION,
    HI_TYPE_PRESCRIPTION,
    HI_TYPE_DIAGNOSTIC_REPORT,
    HI_TYPE_DISCHARGE_SUMMARY,
    HI_TYPE_IMMUNIZATION_RECORD,
    HI_TYPE_HEALTH_DOCUMENT_RECORD,
    HI_TYPE_WELLNESS_RECORD,
    HI_TYPE_INVOICE_RECORD,
)
