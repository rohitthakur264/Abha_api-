import os
import json

with open("generate_full_documentation.py", "r", encoding="utf-8") as f:
    docx_code = f.read()

# Update title & executive summary
docx_code = docx_code.replace(
    'It covers the 10 Base Specification APIs (100% of Milestone 1 and Milestone 2) from the XML/Excel specification sheet,',
    'It covers all 16 Base Specification APIs (100% of Milestone 1, Milestone 2, and Milestone 3), the complete HIP Encrypted FHIR Data Transfer flow,'
)

# Update table rows count
docx_code = docx_code.replace(
    'tbl = doc.add_table(rows=5, cols=5)',
    'tbl = doc.add_table(rows=6, cols=5)'
)

# Update summary_rows
old_docx_summary = '''    summary_rows = [
        ("Milestone 1 (M1): Patient Enrolment & Discovery", "7", "7", "100% Created", "APIs 1 to 7 fully operational"),
        ("Milestone 2 (M2): HIP Care Context Linking", "3", "3", "100% Created", "APIs 8 to 10 fully operational"),
        ("Milestone 3 (M3): HIU Consent & Data Transfer", "6", "0", "Roadmap", "Scheduled for HIU records retrieval phase"),
        ("EXTRA APIS: ProDoc OPD Dedicated Flow", "-", "5", "100% Created", "Specialized endpoints for frmRegisterABHAPatient"),
    ]'''

new_docx_summary = '''    summary_rows = [
        ("Milestone 1 (M1): Patient Enrolment & Discovery", "7", "7", "100% Created", "APIs 1 to 7 fully operational"),
        ("Milestone 2 (M2): HIP Care Context Linking", "3", "3", "100% Created", "APIs 8 to 10 + Citizen Linking Flow"),
        ("Milestone 3 (M3): HIU Consent & Health Data", "6", "6", "100% Created", "APIs 11 to 16 fully operational"),
        ("HIP Data Transfer & Encrypted FHIR Push", "4", "4", "100% Created", "Fidelius Curve25519 ECDH + AES-GCM"),
        ("EXTRA APIS: ProDoc OPD Dedicated Flow", "5", "5", "100% Created", "Specialized endpoints for frmRegisterABHAPatient"),
    ]'''

docx_code = docx_code.replace(old_docx_summary, new_docx_summary)

docx_m3_and_hip_block = '''
    # =========================================================================
    # MILESTONE 2: CITIZEN-INITIATED CARE CONTEXT LINKING FLOW (M2 CERTIFICATION)
    # =========================================================================
    h_m2_flow = doc.add_heading("2.1 Citizen-Initiated Care Context Discovery & Linking Flow (M2 Certification)", level=1)
    h_m2_flow.paragraph_format.space_before = Pt(18)
    h_m2_flow.paragraph_format.space_after = Pt(8)
    for r in h_m2_flow.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(15, 76, 129)

    add_callout(
        doc,
        "CITIZEN-INITIATED LINKING (M2 CERTIFICATION CASES 601-607)",
        "Triggered when a citizen opens their official ABHA mobile app and searches for hospital Your Healthcare Facility (<HIP_ID>). "
        "Python handles the Discovery query, dispatches OTP via Link Init with a 15-minute expiry, and permanently verifies the linking via Link Confirm.",
        bg_color="EFF6FF",
        border_color="1D4ED8"
    )

    format_api_entry(
        doc,
        api_num="M2-DISCOVER",
        name="Citizen Discovery: Care Context Search",
        category="Milestone 2 (Citizen Flow)",
        method="POST",
        url="/api/v3/hip/patient/care-context/discover",
        desc="ABDM sends patient discovery request when citizen searches for hospital in ABHA App. Python queries MySQL abha_patient_mapping & abha_care_contexts and sends /on-discover back to ABDM Gateway.",
        req_body=json.dumps({
            "requestId": "c2beb897-9647-4ebe-82a9-c7db9e5afbc4",
            "transactionId": "9b2e1018-91b8-4545-a2ef-b15ecb922811",
            "patient": {
                "id": "patient@sbx",
                "verifiedIdentifiers": [{"type": "MOBILE", "value": "9999999999"}]
            }
        }, indent=2),
        res_body=json.dumps({
            "response": {"requestId": "c2beb897-9647-4ebe-82a9-c7db9e5afbc4"},
            "patient": {
                "referenceNumber": "13",
                "display": "Sample Patient",
                "careContexts": [
                    {
                        "referenceNumber": "OPD-13-001",
                        "display": "OPD Consultation - Sample Patient Prescription"
                    }
                ],
                "matchedBy": ["MOBILE"]
            }
        }, indent=2),
        internal_logic=[
            "ABDM Gateway POSTs discover request with citizen ABHA Address or Mobile.",
            "Python queries MySQL abha_patient_mapping by ABHAAddress or Mobile.",
            "Fetches unlinked patient care contexts from abha_care_contexts.",
            "Asynchronously POSTs /api/v3/patient/care-context/on-discover back to ABDM Gateway."
        ],
        abdm_hits=1,
        abdm_calls=["POST /api/v3/patient/care-context/on-discover"]
    )

    format_api_entry(
        doc,
        api_num="M2-INIT",
        name="Citizen Linking: Link Init (OTP Dispatch)",
        category="Milestone 2 (Citizen Flow)",
        method="POST",
        url="/api/v3/hip/link/care-context/init",
        desc="Triggered when citizen taps 'Link Records' in ABHA App. Python generates link reference, sets 15-minute OTP validity, and responds via /on-init to ABDM Gateway.",
        req_body=json.dumps({
            "requestId": "9d0df826-5044-45f6-8a6a-eb56985c42e8",
            "transactionId": "9b2e1018-91b8-4545-a2ef-b15ecb922811",
            "patient": {
                "referenceNumber": "13",
                "careContexts": [{"referenceNumber": "OPD-13-001"}]
            }
        }, indent=2),
        res_body=json.dumps({
            "response": {"requestId": "9d0df826-5044-45f6-8a6a-eb56985c42e8"},
            "link": {
                "referenceNumber": "LINK-REF-13",
                "authenticationType": "DIRECT",
                "meta": {
                    "communicationMedium": "MOBILE",
                    "communicationHint": "******1274",
                    "communicationExpiry": "2026-11-27T12:45:00.000Z"
                }
            }
        }, indent=2),
        internal_logic=[
            "ABDM Gateway requests OTP dispatch for care context linking.",
            "Python creates transaction link reference and sets 15-minute expiry in UTC.",
            "Asynchronously POSTs /api/v3/link/care-context/on-init back to ABDM Gateway."
        ],
        abdm_hits=1,
        abdm_calls=["POST /api/v3/link/care-context/on-init"]
    )

    format_api_entry(
        doc,
        api_num="M2-CONFIRM",
        name="Citizen Linking: Link Confirm (OTP Verification)",
        category="Milestone 2 (Citizen Flow)",
        method="POST",
        url="/api/v3/hip/link/care-context/confirm",
        desc="Triggered when citizen enters OTP in ABHA App. Python verifies OTP, marks care contexts as LINKED in MySQL, and responds via /on-confirm.",
        req_body=json.dumps({
            "requestId": "e1f2a3b4-5c6d-4e7f-8a9b-0c1d2e3f4a5b",
            "confirmation": {
                "linkRefNumber": "LINK-REF-13",
                "token": "123456"
            }
        }, indent=2),
        res_body=json.dumps({
            "response": {"requestId": "e1f2a3b4-5c6d-4e7f-8a9b-0c1d2e3f4a5b"},
            "patient": {
                "referenceNumber": "13",
                "display": "Sample Patient",
                "careContexts": [
                    {
                        "referenceNumber": "OPD-13-001",
                        "display": "OPD Consultation - Sample Patient Prescription"
                    }
                ]
            }
        }, indent=2),
        internal_logic=[
            "ABDM Gateway submits citizen OTP token and linkRefNumber.",
            "Python verifies OTP against session store.",
            "Updates status to 'LINKED' in MySQL abha_care_contexts.",
            "Asynchronously POSTs /api/v3/link/care-context/on-confirm back to ABDM Gateway."
        ],
        abdm_hits=1,
        abdm_calls=["POST /api/v3/link/care-context/on-confirm"]
    )

    # =========================================================================
    # MILESTONE 3: CONSENT & HEALTH INFORMATION TRANSFER (APIS 11 TO 16)
    # =========================================================================
    h_m3 = doc.add_heading("2.2 Milestone 3: Consent Management & HIU Health Data Retrieval (APIs 11-16)", level=1)
    h_m3.paragraph_format.space_before = Pt(18)
    h_m3.paragraph_format.space_after = Pt(8)
    for r in h_m3.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(15, 76, 129)

    # API 11
    format_api_entry(
        doc,
        api_num="11",
        name="Initiate Consent Request (M3 HIU)",
        category="Milestone 3 (Base Contract)",
        method="POST",
        url="/api/abdm/hiu/consent/init",
        desc="Hospital doctor requests consent to view patient records from another hospital. Generates official NHA Consent Request and triggers push notification on patient's ABHA App.",
        req_body=json.dumps({
            "patientId": "145",
            "patientAbhaAddress": "patient@sbx",
            "purpose": "CAREMGT",
            "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
            "fromDate": "2024-01-01T00:00:00.000Z",
            "toDate": "2026-11-26T23:59:59.000Z"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "consentRequestId": "6ef90471-7ef2-42a3-958a-173287190bf2",
            "patientId": "145",
            "status": "REQUESTED",
            "message": "Consent request initiated successfully. Awaiting patient approval on ABHA App."
        }, indent=2),
        internal_logic=[
            "Auto-resolves patient ABHA address from MySQL abha_patient_mapping if omitted.",
            "Structures NHA compliant consent request with HIU ID <HIP_ID> and purpose CAREMGT.",
            "POSTs to ABDM Gateway /api/hiecm/gateway/v3/consent/request/init.",
            "Stores consent session in MySQL abha_consent_requests with status 'REQUESTED'."
        ],
        abdm_hits=2,
        abdm_calls=["POST /api/hiecm/gateway/v3/sessions", "POST /api/hiecm/gateway/v3/consent/request/init"]
    )

    # API 12
    format_api_entry(
        doc,
        api_num="12",
        name="Get Consent Request Status (M3 HIU)",
        category="Milestone 3 (Base Contract)",
        method="POST",
        url="/api/abdm/hiu/consent/status",
        desc="Checks whether patient has approved consent on ABHA App. Updates automatically via zero-polling push webhook callback when patient clicks Approve.",
        req_body=json.dumps({
            "patientId": "145",
            "consentRequestId": "6ef90471-7ef2-42a3-958a-173287190bf2"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "consentRequestId": "6ef90471-7ef2-42a3-958a-173287190bf2",
            "patientId": "145",
            "status": "GRANTED",
            "consentArtefactIds": ["cec8d032-e125-42ea-98cc-bce8c6dddc36"],
            "message": "Consent status retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Looks up active consent request in MySQL abha_consent_requests by patientId or consentRequestId.",
            "When citizen approves in mobile app, ABDM Gateway posts webhook /api/v3/hiu/consent/request/notify.",
            "Webhook receiver updates status to 'GRANTED' and stores real consentArtefactIds."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # API 13
    format_api_entry(
        doc,
        api_num="13",
        name="Get Consent Artefact (M3 HIU)",
        category="Milestone 3 (Base Contract)",
        method="POST",
        url="/api/abdm/hiu/consent/artefact",
        desc="Retrieves granted consent artefact details including granted date ranges and clinical HiTypes permitted by citizen.",
        req_body=json.dumps({
            "patientId": "145",
            "consentArtefactId": "cec8d032-e125-42ea-98cc-bce8c6dddc36"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "consentArtefactId": "cec8d032-e125-42ea-98cc-bce8c6dddc36",
            "patientId": "145",
            "status": "GRANTED",
            "consentArtefact": {
                "schemaVersion": "v1.0",
                "consentId": "cec8d032-e125-42ea-98cc-bce8c6dddc36",
                "patient": {"id": "patient@sbx"},
                "purpose": {"text": "Care Management", "code": "CAREMGT"},
                "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
                "hip": {"id": "<HIP_ID>"}
            },
            "message": "Consent artefact retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Queries MySQL abha_consent_requests for granted artefact record.",
            "Returns structured consent agreement object confirming legal authorization to fetch records."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # API 14
    format_api_entry(
        doc,
        api_num="14",
        name="Request Health Information Data Flow (M3 HIU)",
        category="Milestone 3 (Base Contract)",
        method="POST",
        url="/api/abdm/hiu/health-information/request",
        desc="Hospital triggers data flow request to fetch encrypted FHIR records. Generates Curve25519 ECDH keypair and registers public dataPushUrl.",
        req_body=json.dumps({
            "patientId": "145",
            "consentArtefactId": "cec8d032-e125-42ea-98cc-bce8c6dddc36",
            "fromDate": "2024-01-01T00:00:00.000Z",
            "toDate": "2026-11-26T23:59:59.000Z"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
            "requestId": "9c123456-789a-bcde-f012-3456789abcde",
            "patientId": "145",
            "status": "REQUESTED",
            "dataPushUrl": "https://<PUBLIC_TUNNEL_HOST>/api/abdm/hiu/data/push",
            "message": "Health information request initiated successfully. Awaiting data transfer from HIP."
        }, indent=2),
        internal_logic=[
            "Auto-resolves consentArtefactId from MySQL abha_consent_requests if not passed.",
            "Generates ephemeral Fidelius Curve25519 ECDH keypair and 32-byte cryptographic nonce.",
            "Calls ABDM Gateway POST /api/hiecm/gateway/v3/health-information/hiu/request.",
            "Initializes transfer tracking record in MySQL abha_health_information_transfers."
        ],
        abdm_hits=2,
        abdm_calls=["POST /api/hiecm/gateway/v3/sessions", "POST /api/hiecm/gateway/v3/health-information/hiu/request"]
    )

    # =========================================================================
    # HIP HEALTH DATA TRANSFER FLOW (HOSPITAL AS HIP SHARING ENCRYPTED FHIR)
    # =========================================================================
    h_hip = doc.add_heading("2.3 HIP Health Data Transfer Flow (Hospital Providing Encrypted FHIR)", level=1)
    h_hip.paragraph_format.space_before = Pt(18)
    h_hip.paragraph_format.space_after = Pt(8)
    for r in h_hip.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(15, 76, 129)

    add_callout(
        doc,
        "HIP FHIR DATA TRANSFER ARCHITECTURE",
        "When our hospital acts as a Health Information Provider (HIP), ABDM routes consent notifications and data transfer requests to Python. "
        "Python securely retrieves clinical encounter records from MySQL abha_health_records, transforms them into HL7 FHIR bundles, "
        "performs Fidelius Curve25519 ECDH + AES-256-GCM encryption, and HTTP POSTs the payload directly to the requester's dataPushUrl.",
        bg_color="EFF6FF",
        border_color="1D4ED8"
    )

    format_api_entry(
        doc,
        api_num="HIP-1",
        name="Consent HIP On-Notify (Consent Granted Notification)",
        category="HIP Data Transfer Flow",
        method="POST",
        url="/api/v3/consent/request/hip/notify",
        desc="ABDM Gateway notifies our hospital (HIP) that a patient granted consent to share records with an HIU. Python acknowledges notification via /on-notify.",
        req_body=json.dumps({
            "requestId": "e2a3b4c5-6d7e-4f8a-9b0c-1d2e3f4a5b6c",
            "notification": {
                "consentId": "cec8d032-e125-42ea-98cc-bce8c6dddc36",
                "status": "GRANTED",
                "consentArtefact": {
                    "consentId": "cec8d032-e125-42ea-98cc-bce8c6dddc36",
                    "patient": {"id": "patient@sbx"},
                    "careContexts": [{"patientReference": "145", "careContextReference": "OPD-2026-00145"}]
                }
            }
        }, indent=2),
        res_body=json.dumps({
            "status": "SUCCESS",
            "message": "HIP consent notification acknowledged successfully",
            "response": {"requestId": "e2a3b4c5-6d7e-4f8a-9b0c-1d2e3f4a5b6c"},
            "acknowledgement": {"status": "OK", "consentId": "cec8d032-e125-42ea-98cc-bce8c6dddc36"}
        }, indent=2),
        internal_logic=[
            "Receives incoming consent grant notification from ABDM Gateway.",
            "Updates MySQL abha_consent_requests status to 'GRANTED'.",
            "Asynchronously POSTs /api/hiecm/consent/v3/request/hip/on-notify to ABDM Gateway."
        ],
        abdm_hits=1,
        abdm_calls=["POST /api/hiecm/consent/v3/request/hip/on-notify"]
    )

    format_api_entry(
        doc,
        api_num="HIP-2",
        name="HIP Health Information Response (Request Acknowledgment)",
        category="HIP Data Transfer Flow",
        method="POST",
        url="/api/v3/hip/health-information/request",
        desc="ABDM Gateway requests our hospital to transfer patient health records to HIU dataPushUrl. Python acknowledges request with sessionStatus: ACKNOWLEDGED.",
        req_body=json.dumps({
            "requestId": "f3b4c5d6-7e8f-4a9b-0c1d-2e3f4a5b6c7d",
            "hiRequest": {
                "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
                "consent": {"id": "cec8d032-e125-42ea-98cc-bce8c6dddc36"},
                "dataPushUrl": "https://hiu.example.com/api/data-push",
                "keyMaterial": {
                    "cryptoAlg": "ECDH",
                    "curve": "Curve25519",
                    "dhPublicKey": {"keyValue": "HIU_PUBLIC_KEY_BASE64"},
                    "nonce": "HIU_NONCE_BASE64"
                }
            }
        }, indent=2),
        res_body=json.dumps({
            "status": "SUCCESS",
            "message": "HIP health information request acknowledged",
            "hiRequest": {"transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890", "sessionStatus": "ACKNOWLEDGED"},
            "response": {"requestId": "f3b4c5d6-7e8f-4a9b-0c1d-2e3f4a5b6c7d"}
        }, indent=2),
        internal_logic=[
            "Receives data flow trigger from ABDM Gateway containing HIU's Curve25519 public key and dataPushUrl.",
            "Records transfer metadata in MySQL abha_health_information_transfers.",
            "Asynchronously POSTs /api/hiecm/data-flow/v3/health-information/hip/on-request to ABDM Gateway."
        ],
        abdm_hits=1,
        abdm_calls=["POST /api/hiecm/data-flow/v3/health-information/hip/on-request"]
    )

    format_api_entry(
        doc,
        api_num="HIP-3",
        name="Calling Data Push URL (Encrypted FHIR Transfer to HIU)",
        category="HIP Data Transfer Flow",
        method="POST",
        url="/api/abdm/hip/data/push-send",
        desc="Fetches clinical OPD records from ProDoc / MySQL abha_health_records, encrypts with Fidelius Curve25519 ECDH + AES-256-GCM, and HTTP POSTs encrypted bundle to HIU dataPushUrl.",
        req_body=json.dumps({
            "patientId": "145",
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
            "dataPushUrl": "https://hiu.example.com/api/data-push"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
            "patientId": "145",
            "status": "TRANSFERRED",
            "recordCount": 2,
            "dataPushUrl": "https://hiu.example.com/api/data-push",
            "message": "HIP encrypted health data successfully pushed to HIU"
        }, indent=2),
        internal_logic=[
            "Queries MySQL abha_health_records for requested patient encounters.",
            "Formats records into standard FHIR JSON documents (Composition, MedicationRequest, Condition).",
            "Generates sender ECDH keypair and computes shared secret using HIU's Curve25519 public key.",
            "Encrypts bundle using AES-256-GCM with SHA-256 HKDF.",
            "Directly POSTs encrypted payload to HIU's dataPushUrl."
        ],
        abdm_hits=1,
        abdm_calls=["POST {HIU_dataPushUrl}"]
    )

    format_api_entry(
        doc,
        api_num="HIP-4",
        name="HIP Data Flow Notification (Transfer Completed)",
        category="HIP Data Transfer Flow",
        method="POST",
        url="/api/abdm/hip/health-information/notify",
        desc="Notifies ABDM Gateway that the encrypted health data has been successfully transferred to the HIU.",
        req_body=json.dumps({
            "notification": {
                "consentId": "cec8d032-e125-42ea-98cc-bce8c6dddc36",
                "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
                "doneAt": "2026-11-27T12:05:00.000Z",
                "status": "TRANSFERRED"
            }
        }, indent=2),
        res_body=json.dumps({
            "status": "SUCCESS",
            "message": "HIP data flow completion notification sent to ABDM Gateway",
            "gateway_status": 202
        }, indent=2),
        internal_logic=[
            "Submits completion notification to ABDM Gateway.",
            "Marks transfer session as 'COMPLETED' in MySQL abha_health_information_transfers.",
            "Gateway returns HTTP 202 Accepted."
        ],
        abdm_hits=1,
        abdm_calls=["POST /api/hiecm/data-flow/v3/health-information/notify"]
    )

    # API 15
    format_api_entry(
        doc,
        api_num="15",
        name="Get Health Information Transfer Status (M3 HIU)",
        category="Milestone 3 (Base Contract)",
        method="POST",
        url="/api/abdm/hiu/health-information/status",
        desc="Queries live status of health information transfer session (REQUESTED, IN_PROGRESS, or COMPLETED).",
        req_body=json.dumps({
            "patientId": "145",
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
            "patientId": "145",
            "status": "COMPLETED",
            "receivedAt": "2026-11-27T12:06:00.000Z",
            "recordCount": 2,
            "message": "Health information transfer status retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Looks up transactionId in MySQL abha_health_information_transfers.",
            "Returns transfer status and count of received encrypted records."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # API 16
    format_api_entry(
        doc,
        api_num="16",
        name="List Received Health Records (M3 HIU Decrypted Clinical Data)",
        category="Milestone 3 (Base Contract)",
        method="POST",
        url="/api/abdm/hiu/patients/records",
        desc="Retrieves decrypted clinical records received from external hospitals. Strictly verifies transfer status == 'COMPLETED' before exposing records.",
        req_body=json.dumps({
            "patientId": "145",
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "transactionId": "7b8a3e14-2c5d-4f18-9a22-d81234567890",
            "status": "COMPLETED",
            "totalRecords": 2,
            "records": [
                {
                    "recordId": "REC-0D8FF",
                    "hiType": "OPConsultation",
                    "displayTitle": "OPD Consultation Summary",
                    "recordDate": "2026-11-24",
                    "sourceHipId": "<HIP_ID>",
                    "status": "AVAILABLE",
                    "fhirBundle": {
                        "resourceType": "Bundle",
                        "type": "document",
                        "entry": [
                            {
                                "resource": {
                                    "resourceType": "Composition",
                                    "title": "OPD Consultation Note",
                                    "section": [
                                        {"title": "Chief Complaint", "text": {"div": "<div>Fever and cough for 3 days</div>"}}
                                    ]
                                }
                            }
                        ]
                    }
                }
            ],
            "message": "Health records retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Strictly verifies transfer status == 'COMPLETED' in abha_health_information_transfers.",
            "Queries MySQL abha_health_records for decrypted FHIR bundles for patientId.",
            "Returns structured clinical data ready for display in ProDoc Doctor consultation window."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )
'''

target_docx_insertion = "    # =========================================================================\n    # PART 2: EXTRA APIS"
if target_docx_insertion in docx_code:
    docx_code = docx_code.replace(target_docx_insertion, docx_m3_and_hip_block + "\n" + target_docx_insertion)
    print("Injected M2 Flow, M3 APIs 11-16, and HIP Data Transfer into generate_full_documentation.py")
else:
    print("Could not find target_docx_insertion in generate_full_documentation.py!")

with open("generate_full_documentation.py", "w", encoding="utf-8") as f:
    f.write(docx_code)

print("generate_full_documentation.py updated successfully!")
