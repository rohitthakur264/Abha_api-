import os
import json
import docx
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from make_docx_helpers import (
    set_cell_background,
    set_cell_margins,
    add_code_block,
    add_callout,
    format_api_entry,
)

def build_word_document():
    doc = docx.Document()

    # Set page margins (0.75 in / 54 pt)
    sections = doc.sections
    for s in sections:
        s.top_margin = Inches(0.75)
        s.bottom_margin = Inches(0.75)
        s.left_margin = Inches(0.75)
        s.right_margin = Inches(0.75)

    # =========================================================================
    # COVER / HEADER
    # =========================================================================
    p_title = doc.add_paragraph()
    p_title.paragraph_format.space_before = Pt(10)
    p_title.paragraph_format.space_after = Pt(2)
    run_title = p_title.add_run("ProDoc HMIS ↔ ABDM Middleware")
    run_title.bold = True
    run_title.font.name = "Calibri"
    run_title.font.size = Pt(24)
    run_title.font.color.rgb = RGBColor(15, 76, 129)

    p_sub = doc.add_paragraph()
    p_sub.paragraph_format.space_before = Pt(0)
    p_sub.paragraph_format.space_after = Pt(14)
    run_sub = p_sub.add_run("Complete Technical API Integration Manual & Architecture Specification")
    run_sub.font.name = "Calibri"
    run_sub.font.size = Pt(13)
    run_sub.font.color.rgb = RGBColor(71, 85, 105)

    add_callout(
        doc,
        "EXECUTIVE SUMMARY & API AUDIT",
        "This document details all APIs created for the ProDoc HMIS integration with the Ayushman Bharat Digital Mission (ABDM). "
        "It covers all 16 Base Specification APIs (100% of Milestone 1, Milestone 2, and Milestone 3), the complete HIP Encrypted FHIR Data Transfer flow, "
        "plus the 5 Dedicated Extra APIs built for the live ProDoc OPD form (frmRegisterABHAPatient) and internal orchestration. "
        "All JSON keys strictly adhere to standardized naming conventions (ABHANumber, ABHAAddress).",
        bg_color="EFF6FF",
        border_color="1D4ED8"
    )

    doc.add_paragraph().paragraph_format.space_after = Pt(10)

    # =========================================================================
    # SUMMARY TABLE: BASE VS EXTRA APIS
    # =========================================================================
    h_sum = doc.add_heading("1. API Architecture & Inventory Summary", level=1)
    h_sum.paragraph_format.space_before = Pt(14)
    h_sum.paragraph_format.space_after = Pt(6)
    for r in h_sum.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(15, 76, 129)

    p_table_desc = doc.add_paragraph(
        "Below is the exact audit comparing the 16 APIs from the original specification sheet "
        "against the actual endpoints implemented in the Python FastAPI middleware:"
    )
    p_table_desc.paragraph_format.space_after = Pt(6)

    tbl = doc.add_table(rows=6, cols=5)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False

    headers = ["Milestone / Category", "Total in Doc", "Created & Ready", "Status", "Description"]
    col_widths = [Inches(1.8), Inches(0.9), Inches(1.1), Inches(1.2), Inches(2.0)]

    hdr_row = tbl.rows[0]
    for c_idx, h_text in enumerate(headers):
        cell = hdr_row.cells[c_idx]
        cell.width = col_widths[c_idx]
        set_cell_background(cell, "0F4C81")
        set_cell_margins(cell, top=100, bottom=100, left=100, right=100)
        p = cell.paragraphs[0]
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after = Pt(2)
        r = p.add_run(h_text)
        r.bold = True
        r.font.name = "Calibri"
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(255, 255, 255)

    summary_rows = [
        ("Milestone 1 (M1): Patient Enrolment & Discovery", "7", "7", "100% Created", "APIs 1 to 7 fully operational"),
        ("Milestone 2 (M2): HIP Care Context Linking", "3", "3", "100% Created", "APIs 8 to 10 + Citizen Linking Flow"),
        ("Milestone 3 (M3): HIU Consent & Health Data", "6", "6", "100% Created", "APIs 11 to 16 fully operational"),
        ("HIP Data Transfer & Encrypted FHIR Push", "4", "4", "100% Created", "Fidelius Curve25519 ECDH + AES-GCM"),
        ("EXTRA APIS: ProDoc OPD Dedicated Flow", "5", "5", "100% Created", "Specialized endpoints for frmRegisterABHAPatient"),
    ]

    for r_idx, row_data in enumerate(summary_rows, start=1):
        row = tbl.rows[r_idx]
        bg_col = "F8FAFC" if r_idx % 2 == 1 else "FFFFFF"
        for c_idx, val in enumerate(row_data):
            cell = row.cells[c_idx]
            cell.width = col_widths[c_idx]
            set_cell_background(cell, bg_col)
            set_cell_margins(cell, top=80, bottom=80, left=100, right=100)
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(1)
            p.paragraph_format.space_after = Pt(1)
            r = p.add_run(val)
            r.font.name = "Calibri"
            r.font.size = Pt(9)
            if c_idx == 2:
                r.bold = True
                r.font.color.rgb = RGBColor(22, 101, 52)
            elif c_idx == 3:
                r.bold = True
                r.font.color.rgb = RGBColor(14, 116, 144) if "100%" in val else RGBColor(180, 83, 9)
            else:
                r.font.color.rgb = RGBColor(30, 41, 59)

    doc.add_paragraph().paragraph_format.space_after = Pt(12)

    # =========================================================================
    # SECTION 2: INTERNAL AUTO-MAPPING & TOKEN ARCHITECTURE
    # =========================================================================
    h_auto = doc.add_heading("2. Internal Auto-Mapping & Token Management Architecture", level=1)
    h_auto.paragraph_format.space_before = Pt(16)
    h_auto.paragraph_format.space_after = Pt(6)
    for r in h_auto.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(15, 76, 129)

    p_auto_desc = doc.add_paragraph(
        "To make hospital integration effortless for ProDoc and prevent complex token handling in VB.NET, "
        "the Python middleware implements 4 dedicated automated state engines:"
    )
    p_auto_desc.paragraph_format.space_after = Pt(6)

    tbl_auto = doc.add_table(rows=5, cols=3)
    tbl_auto.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl_auto.autofit = False
    col_w_auto = [Inches(1.8), Inches(2.3), Inches(2.5)]

    for i, h_text in enumerate(["Engine / Feature", "Internal Mechanism in Code", "Impact on ProDoc & Hospital Workflow"]):
        cell = tbl_auto.rows[0].cells[i]
        cell.width = col_w_auto[i]
        set_cell_background(cell, "0F4C81")
        set_cell_margins(cell, top=100, bottom=100, left=100, right=100)
        p = cell.paragraphs[0]
        r = p.add_run(h_text)
        r.bold = True
        r.font.name = "Calibri"
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(255, 255, 255)

    auto_data = [
        ("1. Global Gateway Session Token (GLOBAL_ACCESS_TOKEN)",
         "Stored in global memory variables: GLOBAL_ACCESS_TOKEN & GLOBAL_ACCESS_TOKEN_EXPIRY. get_access_token() checks if now < expiry - 30s. If expired or not set, calls Gateway /sessions and auto-refreshes.",
         "Zero token management for ProDoc. Outbound calls never fail with 401 Unauthorized. Auto-refreshes seamlessly in background."),
        
        ("2. X-LINK-TOKEN (180-Day Care Context Token)",
         "Evaluated via is_link_token_valid(). If ProDoc has a token, passes it. If missing or expired, Python auto-calls /token/generate-token, receives token via webhook, and returns linkToken + remainingDays (180) to ProDoc.",
         "ProDoc stores the returned linkToken in hospital DB. Care context linking runs with 180-day validity without re-authenticating the patient repeatedly."),
        
        ("3. txnId / transactionId Multi-Key Auto-Mapping",
         "When Send OTP returns txnId, store.m1_otp_txns maps it under 4 keys: txnId, patientId, mobile, abhaAddress. Verify OTP & get-abha-profile auto-resolve txnId from active session.",
         "VB.NET buttons don't need to pass transaction IDs manually. User clicks 'Select Account' with zero body {}, and Python auto-maps txnId."),
        
        ("4. T-token vs X-token Header Routing",
         "ABDM requires T-token for /verify/user, and X-token for /profile/account. Python inspects the endpoint and dynamically attaches 'T-token: Bearer ...' or 'X-token: Bearer ...'.",
         "ProDoc developers do not need to understand ABDM's dual-token system. Python handles both tokens internally.")
    ]

    for r_idx, (c0, c1, c2) in enumerate(auto_data, start=1):
        row = tbl_auto.rows[r_idx]
        bg_col = "F8FAFC" if r_idx % 2 == 1 else "FFFFFF"
        for c_idx, val in enumerate([c0, c1, c2]):
            cell = row.cells[c_idx]
            cell.width = col_w_auto[c_idx]
            set_cell_background(cell, bg_col)
            set_cell_margins(cell, top=80, bottom=80, left=100, right=100)
            p = cell.paragraphs[0]
            r = p.add_run(val)
            r.font.name = "Calibri"
            r.font.size = Pt(8.5)
            if c_idx == 0:
                r.bold = True
                r.font.color.rgb = RGBColor(15, 76, 129)
            elif c_idx == 1:
                r.font.name = "Consolas"
                r.font.size = Pt(8)
                r.font.color.rgb = RGBColor(180, 83, 9)
            else:
                r.font.color.rgb = RGBColor(30, 41, 59)

    doc.add_paragraph().paragraph_format.space_after = Pt(12)

    # =========================================================================
    # PART 1: BASE SPECIFICATION APIS (APIS 1 TO 10)
    # =========================================================================
    h_p1 = doc.add_heading("3. Base Specification APIs (From Excel/XML Contract)", level=1)
    h_p1.paragraph_format.space_before = Pt(18)
    h_p1.paragraph_format.space_after = Pt(8)
    for r in h_p1.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(15, 76, 129)

    # API 1
    format_api_entry(
        doc,
        api_num="1",
        name="Register Patient / Generate ABHA OTP (Aadhaar Enrolment)",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/patients/register",
        desc="Initiates citizen ABHA registration via Aadhaar OTP. Python RSA-encrypts Aadhaar number and returns a transactionId.",
        req_body=json.dumps({
            "patientId": "145",
            "name": "Sample Patient",
            "dob": "2008-10-08",
            "gender": "M",
            "mobile": "9999999999",
            "aadhaarNumber": "987654321012",
            "consent": True
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "TXN-ABHA-5fc4645d-dd56-4c52-a5b6",
            "patientId": "145",
            "status": "OTP_PENDING",
            "message": "Aadhaar OTP sent successfully to mobile linked with Aadhaar"
        }, indent=2),
        internal_logic=[
            "Validates the 12-digit Aadhaar number and patient mandatory fields.",
            "Retrieves active ABDM Gateway Bearer session token (auto-refreshed if expired).",
            "Encrypts Aadhaar number using ABDM official RSA public certificate.",
            "Calls ABDM v3 enrollment OTP endpoint and tracks transactionId against patientId in memory/disk store."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://dev.abdm.gov.in/api/hiecm/gateway/v3/sessions (Gateway Auth)",
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/request/otp (Request Aadhaar OTP)"
        ]
    )

    # API 2
    format_api_entry(
        doc,
        api_num="2",
        name="Verify ABHA OTP (Enrolment Verification)",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/patients/verify-otp",
        desc="Submits citizen OTP to ABDM, verifies Aadhaar identity, generates ABHANumber and ABHAAddress, and links to ProDoc record.",
        req_body=json.dumps({
            "patientId": "145",
            "transactionId": "TXN-ABHA-5fc4645d-dd56-4c52-a5b6",
            "otp": "123456"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "name": "Sample Patient",
            "gender": "M",
            "dob": "2008-10-08",
            "status": "VERIFIED",
            "message": "ABHA Enrolment verified successfully"
        }, indent=2),
        internal_logic=[
            "Retrieves active transactionId mapped to patientId.",
            "RSA-encrypts the 6-digit OTP using ABDM public certificate.",
            "Calls ABDM enrol by Aadhaar verification endpoint.",
            "Receives authenticated citizen JWT token and new ABHA credentials.",
            "Persists verified identity to disk cache (m1_linked_cache.json & m1_tokens_cache.json)."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://dev.abdm.gov.in/api/hiecm/gateway/v3/sessions (Gateway Auth)",
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/enrollment/enrol/byAadhaar (Verify OTP & Enrol)"
        ]
    )

    # API 3
    format_api_entry(
        doc,
        api_num="3",
        name="Search Existing ABHA",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/abha/search",
        desc="Searches ABDM database for existing citizen ABHA profile using Mobile number, ABHA Number, or ABHA Address.",
        req_body=json.dumps({
            "patientId": "145",
            "searchType": "MOBILE",
            "searchValue": "9999999999"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "5fc4645d-dd56-4c52-a5b6-7bf41c8c3edc",
            "patientId": "145",
            "verificationRequired": True,
            "accounts": [
                {
                    "ABHANumber": "91000000000001",
                    "ABHAAddress": "patient@sbx",
                    "name": "Sample Patient",
                    "gender": "M",
                    "dob": "2008-10-08",
                    "status": "ACTIVE"
                }
            ],
            "message": "ABHA accounts found. OTP required to verify."
        }, indent=2),
        internal_logic=[
            "Parses searchType (MOBILE, ABHA_NUMBER, ABHA_ADDRESS).",
            "Encrypts search value with ABDM public key.",
            "Calls ABDM Login Search / Request OTP endpoint.",
            "Returns found accounts and sets up authentication transaction reference."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://dev.abdm.gov.in/api/hiecm/gateway/v3/sessions (Gateway Auth)",
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/search (or /request/otp)"
        ]
    )

    # API 4
    format_api_entry(
        doc,
        api_num="4",
        name="Link Existing ABHA to ProDoc Patient",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/abha/link-existing",
        desc="Links a previously verified ABHA identity to the ProDoc hospital patient record.",
        req_body=json.dumps({
            "patientId": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "regNo": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "status": "LINKED",
            "message": "ABHA linked to ProDoc patient record successfully"
        }, indent=2),
        internal_logic=[
            "Validates that citizen ABHA credentials exist and match verified session.",
            "Stores permanent linkage record in m1_linked_cache.json.",
            "Returns confirmation to ProDoc to save in hospital database."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # API 5
    format_api_entry(
        doc,
        api_num="5",
        name="Get Patient ABHA Profile",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/patients/abha-profile",
        desc="Fetches full demographic profile for a linked patient. ProDoc sends POST with patientId in JSON body (also supports GET).",
        req_body=json.dumps({
            "patientId": "145"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "firstName": "Rohan",
            "middleName": "Kumar",
            "lastName": "Thakur",
            "name": "Sample Patient",
            "dob": "2008-10-08",
            "gender": "M",
            "mobile": "9999999999",
            "status": "ACTIVE",
            "message": "ABHA profile retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Receives patientId from JSON request body.",
            "Retrieves cached citizen token (X-token) for the patientId.",
            "Attempts live fetch from ABDM profile/account endpoint with X-token header.",
            "Falls back gracefully to cached profile if sandbox session is expired or offline."
        ],
        abdm_hits=1,
        abdm_calls=[
            "GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account"
        ]
    )

    # API 6
    format_api_entry(
        doc,
        api_num="6",
        name="Get ABHA Card (PDF / Base64)",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/patients/abha-card",
        desc="Downloads the official graphical ABHA card (PDF). ProDoc sends POST with patientId in JSON body (also supports GET).",
        req_body=json.dumps({
            "patientId": "145",
            "format": "PDF"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "format": "PDF",
            "cardData": "JVBERi0xLjQKJ...",
            "message": "ABHA card retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Receives patientId and desired format from JSON request body.",
            "Resolves user token for patientId from persistent store.",
            "Sends request to ABDM ABHA Card endpoint with X-token header.",
            "Encodes binary stream into base64 string for ProDoc."
        ],
        abdm_hits=1,
        abdm_calls=[
            "GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/abha-card"
        ]
    )

    # API 7
    format_api_entry(
        doc,
        api_num="7",
        name="Get ABHA QR Code",
        category="Milestone 1 (Base Contract)",
        method="POST",
        url="/api/abdm/patients/abha-qr",
        desc="Retrieves the official ABDM QR code image. ProDoc sends POST with patientId in JSON body (also supports GET).",
        req_body=json.dumps({
            "patientId": "145"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "qrCode": "data:image/png;base64,iVBORw0KGgoAAAANSUh...",
            "message": "ABHA QR code retrieved successfully"
        }, indent=2),
        internal_logic=[
            "Receives patientId from JSON request body.",
            "Retrieves patient session token from store.",
            "Calls ABDM qrCode endpoint.",
            "Returns base64 data URI to render directly in ProDoc picture box."
        ],
        abdm_hits=1,
        abdm_calls=[
            "GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account/qrCode"
        ]
    )

    # API 8
    format_api_entry(
        doc,
        api_num="8",
        name="Register HIP Care Contexts",
        category="Milestone 2 (Base Contract)",
        method="POST",
        url="/api/abdm/hip/care-context/register",
        desc="Links hospital care encounters (OPD visits, lab tests, prescriptions) to the patient's ABHA address using 180-day linkToken. Single unified API automatically handles X-Link-Token auto-resolution and care context linking.",
        req_body=json.dumps({
            "abhaAddress": "patient@sbx",
            "patient": [
                {
                    "referenceNumber": "PRODOC-145",
                    "display": "Sample Patient",
                    "careContexts": [
                        {
                            "referenceNumber": "OPD-2026-00145",
                            "display": "OPD Consultation - 2026-11-26"
                        }
                    ],
                    "hiType": "OPConsultation",
                    "count": 1
                }
            ]
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "status": "SUCCESS",
            "patientId": "145",
            "transactionId": "TXN-CC-7AAD4C97",
            "linkedCareContexts": ["OPD-2026-00145"],
            "linkToken": "eyJhbGciOi...",
            "linkTokenExpiresAt": 1810325570,
            "linkTokenExpiresAtIso": "2027-05-14T20:12:50Z",
            "remainingDays": 165,
            "tokenSource": "PRODOC_DB_OR_CACHE",
            "message": "Care context linking completed successfully"
        }, indent=2),
        internal_logic=[
            "Accepts single unified request with abhaAddress and patient/careContexts array.",
            "Validates or auto-generates 180-day patient linkToken with ABDM (reuses active token).",
            "Calls POST /v3/hip/link/carecontext signed with X-Link-Token.",
            "Direct webhook receiver catches asynchronous ABDM confirmation callback.",
            "Stores linked records in MySQL abha_care_contexts and abha_health_records."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://dev.abdm.gov.in/api/hiecm/hip/v3/token/generate-token (If token expired)",
            "POST https://dev.abdm.gov.in/api/hiecm/hip/v3/link/carecontext"
        ]
    )

    # API 9
    format_api_entry(
        doc,
        api_num="9",
        name="Get Care Context Linking Status",
        category="Milestone 2 (Base Contract)",
        method="POST",
        url="/api/abdm/hip/care-context/status",
        desc="Queries live status of an asynchronous care-context linking transaction. ProDoc sends POST with transactionId in JSON body (also supports GET).",
        req_body=json.dumps({
            "transactionId": "TXN-CC-48DF1A0E",
            "patientId": "145"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "TXN-CC-48DF1A0E",
            "status": "SUCCESS",
            "patientId": "145",
            "abhaAddress": "patient@sbx",
            "message": "Care context linking completed successfully"
        }, indent=2),
        internal_logic=[
            "Receives transactionId from JSON request body.",
            "Looks up transactionId in care_context_transactions store.",
            "Returns status updated by ABDM webhook callback (SUCCESS, PENDING, or FAILED)."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # API 10
    format_api_entry(
        doc,
        api_num="10",
        name="List Patient Care Contexts",
        category="Milestone 2 (Base Contract)",
        method="POST",
        url="/api/abdm/patients/care-contexts",
        desc="Lists all care contexts linked to a patient record in ProDoc. ProDoc sends POST with patientId in JSON body (also supports GET).",
        req_body=json.dumps({
            "patientId": "145"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "careContexts": [
                {
                    "referenceNumber": "OPD-145-001",
                    "display": "OPD Consultation - Patient 145",
                    "status": "LINKED"
                }
            ]
        }, indent=2),
        internal_logic=[
            "Receives patientId from JSON request body.",
            "Queries all historical care-context records linked to patientId.",
            "Returns array of encounter reference numbers and display titles."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )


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

    # =========================================================================
    # PART 2: EXTRA APIS (DEDICATED PRODOC OPD WORKFLOW)
    # =========================================================================
    h_p2 = doc.add_heading("3. EXTRA APIS (Dedicated ProDoc OPD Workflow & System Utilities)", level=1)
    h_p2.paragraph_format.space_before = Pt(18)
    h_p2.paragraph_format.space_after = Pt(8)
    for r in h_p2.runs:
        r.font.name = "Calibri"
        r.font.size = Pt(16)
        r.font.color.rgb = RGBColor(180, 83, 9)

    add_callout(
        doc,
        "PURPOSE OF EXTRA APIS",
        "These endpoints were specifically created to power the live ProDoc OPD UI screen (frmRegisterABHAPatient) "
        "and senior architectural requirements (internal 2-in-1 orchestration, zero-body button clicks, "
        "global auto-refreshing session, and zero-polling push webhook callbacks).",
        bg_color="FEF3C7",
        border_color="D97706"
    )

    doc.add_paragraph().paragraph_format.space_after = Pt(10)

    # Extra API 1
    format_api_entry(
        doc,
        api_num="EXTRA 1",
        name="Send OTP (Mobile / ABHA Address / ABHA Number)",
        category="Extra API: ProDoc OPD Flow",
        method="POST",
        url="/api/abdm/register-patient/send-otp",
        desc="Called by btnSendOTP_Click. Accepts 10-digit mobile number, ABHA number, or ABHA address, resolves the citizen identifier, encrypts it, and triggers an OTP from ABDM.",
        req_body=json.dumps({
            "mobile": "9999999999",
            "patientId": "145"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "transactionId": "5fc4645d-dd56-4c52-a5b6-7bf41c8c3edc",
            "patientId": "145",
            "message": "OTP sent successfully to registered mobile number"
        }, indent=2),
        internal_logic=[
            "Auto-resolves input identifier: supports mobile, 14-digit ABHA number, or username@sbx.",
            "Fetches Gateway Bearer token.",
            "RSA-encrypts the target loginId using ABDM public key.",
            "Calls ABDM profile login request OTP endpoint.",
            "Stores transaction mapping across patientId, mobile, and transactionId."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://dev.abdm.gov.in/api/hiecm/gateway/v3/sessions (Gateway Auth)",
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/request/otp (Request OTP)"
        ]
    )

    # Extra API 2
    format_api_entry(
        doc,
        api_num="EXTRA 2",
        name="Verify OTP & Return Accounts & Real Citizen DOB",
        category="Extra API: ProDoc OPD Flow",
        method="POST",
        url="/api/abdm/register-patient/verify-otp",
        desc="Called by btnVerifyOTP_Click. Submits entered OTP, extracts all linked citizen accounts, parses real DOB from JWT claims, and standardizes keys to ABHANumber & ABHAAddress.",
        req_body=json.dumps({
            "otp": "123456",
            "patientId": "145",
            "transactionId": "5fc4645d-dd56-4c52-a5b6-7bf41c8c3edc"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "message": "OTP Verified Successfully",
            "transactionId": "5fc4645d-dd56-4c52-a5b6-7bf41c8c3edc",
            "patientId": "145",
            "regNo": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "patientName": "Sample Patient",
            "gender": "M",
            "dob": "2008-10-08",
            "status": "ACTIVE",
            "accounts": [
                {
                    "ABHANumber": "91000000000001",
                    "ABHAAddress": "patient@sbx",
                    "name": "Sample Patient",
                    "gender": "M",
                    "dob": "2008-10-08",
                    "status": "ACTIVE"
                }
            ]
        }, indent=2),
        internal_logic=[
            "RSA-encrypts the entered 6-digit OTP.",
            "Calls ABDM profile login verify endpoint.",
            "Extracts JWT claims and accounts list from response.",
            "Resolves citizen DOB from ABDM profile / claims.",
            "Normalizes keys strictly to ABHANumber and ABHAAddress.",
            "Caches user token for immediate subsequent profile lookup."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify (Verify OTP)",
            "GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account (Profile snapshot)"
        ]
    )

    # Extra API 3
    format_api_entry(
        doc,
        api_num="EXTRA 3",
        name="Select Account & Get ABHA Profile (2-in-1 Internal Orchestration)",
        category="Extra API: ProDoc OPD Flow",
        method="POST",
        url="/api/abdm/register-patient/get-abha-profile",
        desc="Combined 2-in-1 endpoint called by btnSelectABHAAccount_Click. Requires ZERO BODY ({}) from VB.NET. Python internally calls ABDM Verify User followed by Get Profile Details.",
        req_body=json.dumps({}, indent=2) + "  // Empty body or {'patientId': '145'}",
        res_body=json.dumps({
            "success": True,
            "message": "Patient profile details retrieved successfully",
            "patientId": "145",
            "regNo": "145",
            "firstName": "Rohan",
            "middleName": "Kumar",
            "lastName": "Thakur",
            "name": "Sample Patient",
            "dob": "2008-10-08",
            "yearOfBirth": "2008",
            "monthOfBirth": "10",
            "dayOfBirth": "08",
            "gender": "M",
            "mobile": "9999999999",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "address": "plot no 14/b/3, road no 2, hari masjid, Mumbai",
            "pincode": "400043",
            "districtName": "MUMBAI SUBURBAN",
            "stateName": "MAHARASHTRA",
            "status": "ACTIVE"
        }, indent=2),
        internal_logic=[
            "Auto-resolves active patientId and transactionId from verified session.",
            "Internal Step 1: Calls ABDM POST /profile/login/verify/user with T-token to receive X-Token.",
            "Internal Step 2: Calls ABDM GET /profile/account with X-token to receive full profile breakdown.",
            "Splits name cleanly into firstName, middleName, lastName.",
            "Handles sandbox session expiry automatically via cache fallback so VB.NET never receives 400 error.",
            "Returns separated demographic fields ready for the ProDoc verification grid."
        ],
        abdm_hits=2,
        abdm_calls=[
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify/user (Receive X-Token)",
            "GET https://abhasbx.abdm.gov.in/abha/api/v3/profile/account (Retrieve Profile Details)"
        ]
    )

    # Extra API 4
    format_api_entry(
        doc,
        api_num="EXTRA 4",
        name="Standalone Verify User Account",
        category="Extra API: ProDoc OPD Flow",
        method="POST",
        url="/api/abdm/register-patient/verify-user",
        desc="Standalone endpoint to execute the ABDM Verify User step independently if testing separate steps in Postman.",
        req_body=json.dumps({
            "patientId": "145",
            "ABHANumber": "91000000000001"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "message": "User verified successfully",
            "token": "eyJhbGciOi...",
            "patientId": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx"
        }, indent=2),
        internal_logic=[
            "Sends ABHANumber and transactionId with T-token header to ABDM.",
            "Saves returned X-Token to patient token cache.",
            "Includes session fallback to prevent 'Invalid T-token' error if sandbox OTP expired."
        ],
        abdm_hits=1,
        abdm_calls=[
            "POST https://abhasbx.abdm.gov.in/abha/api/v3/profile/login/verify/user"
        ]
    )

    # Extra API 5
    format_api_entry(
        doc,
        api_num="EXTRA 5",
        name="Register Patient ABHA Link",
        category="Extra API: ProDoc OPD Flow",
        method="POST",
        url="/api/abdm/register-patient/link",
        desc="Called by btnRegisterABHA_Click. Finalizes the registration and permanently binds citizen ABHA to hospital RegNo/PatientId.",
        req_body=json.dumps({
            "regNo": "145",
            "patientId": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "firstName": "Rohan",
            "middleName": "Kumar",
            "lastName": "Thakur",
            "dob": "2008-10-08",
            "gender": "M"
        }, indent=2),
        res_body=json.dumps({
            "success": True,
            "patientId": "145",
            "regNo": "145",
            "ABHANumber": "91000000000001",
            "ABHAAddress": "patient@sbx",
            "status": "LINKED",
            "message": "Patient ABHA registration linked successfully"
        }, indent=2),
        internal_logic=[
            "Validates patient RegNo and ABHA credentials.",
            "Updates permanent local cache and disk file m1_linked_cache.json.",
            "Prepares patient for subsequent Milestone 2 Care Context linking."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # Extra API 6
    format_api_entry(
        doc,
        api_num="EXTRA 6",
        name="Global ABDM Session Token & Auto-Refresh Monitor",
        category="Extra API: System Utility",
        method="GET",
        url="/api/abdm/session/token",
        desc="Senior Requirement 1: Monitors the global ABDM Gateway Bearer token, auto-refreshing 5 minutes prior to expiry.",
        req_body="None",
        res_body=json.dumps({
            "success": True,
            "status": "ACTIVE",
            "session": {
                "is_valid": True,
                "expires_at": 1805495000,
                "expires_at_iso": "2026-11-24T12:00:00.000Z",
                "remaining_seconds": 1250
            },
            "message": "Global session accessToken is active and auto-refreshes on expiry"
        }, indent=2),
        internal_logic=[
            "Checks cached Gateway Bearer session.",
            "Triggers automatic background refresh if remaining duration < 300 seconds."
        ],
        abdm_hits=1,
        abdm_calls=[
            "POST https://dev.abdm.gov.in/api/hiecm/gateway/v3/sessions (Only on refresh)"
        ]
    )

    # Extra API 7
    format_api_entry(
        doc,
        api_num="EXTRA 7",
        name="Direct Webhook Push Callback Receiver",
        category="Extra API: System Utility",
        method="POST",
        url="/api/abdm/webhook/callback",
        desc="Senior Requirement 3: Dedicated webhook receiver that immediately accepts ABDM asynchronous push callbacks without polling.",
        req_body=json.dumps({
            "requestId": "uuid",
            "resp": {"requestId": "uuid"},
            "acknowledgement": {"status": "SUCCESS"}
        }, indent=2),
        res_body=json.dumps({
            "status": "acknowledged",
            "action": "push-received",
            "message": "I have received this message",
            "abdm_request_id": "uuid"
        }, indent=2),
        internal_logic=[
            "Zero polling. ABDM pushes event directly to Python endpoint.",
            "Immediately replies with acknowledgment: 'I have received this message'.",
            "Updates matching pending transaction in memory/disk."
        ],
        abdm_hits=0,
        abdm_calls=[]
    )

    # Save document
    filename = "ProDoc_ABDM_API_Documentation.docx"
    doc.save(filename)
    print(f"Successfully generated {filename} ({os.path.getsize(filename):,} bytes)!")

if __name__ == "__main__":
    build_word_document()
