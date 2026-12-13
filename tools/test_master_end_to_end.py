import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from main import app
from store import get_db_connection

client = TestClient(app)

def run_master_suite():
    print("==================================================================")
    print("  PRODOC ABDM MASTER END-TO-END VERIFICATION SUITE")
    print("  Vasa Certification Compliance: M1, M2 & M3")
    print("==================================================================")

    # ------------------------------------------------------------------
    # PHASE 1: MILESTONE 2 - Care Context Linking (API 8)
    # ------------------------------------------------------------------
    print("\n--- [Phase 1.1] API 8: Register Care Context (1-Click ProDoc Linking) ---")
    r8 = client.post("/api/abdm/hip/care-context/register", json={
        "patientId": "145",
        "abhaAddress": "patient@sbx",
        "patientReferenceNumber": "PRODOC-145",
        "name": "Sample Patient",
        "yearOfBirth": 2008,
        "careContexts": [
            {
                "referenceNumber": "OPD-2026-00145",
                "display": "OPD Consultation - 2026-11-24"
            }
        ]
    })
    print(f"API 8 Status: {r8.status_code}")
    assert r8.status_code == 200, f"Expected 200, got {r8.status_code}: {r8.text}"
    resp8 = r8.json()
    assert resp8["success"] is True
    print(f"API 8 Linking Status: {resp8.get('status')}, linkToken present: {bool(resp8.get('linkToken'))}")

    # ------------------------------------------------------------------
    # PHASE 1.2: MILESTONE 2 - User-Initiated Linking (Vasa Cases 601-607)
    # ------------------------------------------------------------------
    print("\n--- [Phase 1.2] Vasa M2: User-Initiated Care Context Discovery ---")
    r_disc = client.post("/api/abdm/hip/patient/care-context/discover", json={
        "requestId": "test-req-disc-001",
        "timestamp": "2026-11-26T10:00:00.000Z",
        "transactionId": "test-txn-disc-001",
        "patient": {
            "id": "patient@sbx",
            "verifiedIdentifiers": [{"type": "MOBILE", "value": "+91-9999999999"}],
            "unverifiedIdentifiers": [],
            "name": "Sample Patient",
            "gender": "M",
            "yearOfBirth": 2008
        }
    })
    print(f"User-Init Discovery Status: {r_disc.status_code}")
    assert r_disc.status_code == 200
    assert r_disc.json()["status"] == "OK"

    print("\n--- [Phase 1.3] Vasa M2: User-Initiated Care Context Init ---")
    r_uinit = client.post("/api/abdm/hip/link/care-context/init", json={
        "requestId": "test-req-init-001",
        "timestamp": "2026-11-26T10:00:00.000Z",
        "transactionId": "test-txn-disc-001",
        "patient": {
            "referenceNumber": "145",
            "careContexts": [{"referenceNumber": "OPD-2026-00145"}]
        }
    })
    print(f"User-Init Init Status: {r_uinit.status_code}")
    assert r_uinit.status_code == 200
    assert r_uinit.json()["status"] == "OK"

    print("\n--- [Phase 1.4] Vasa M2: User-Initiated Care Context Confirm ---")
    r_uconf = client.post("/api/abdm/hip/link/care-context/confirm", json={
        "requestId": "test-req-conf-001",
        "timestamp": "2026-11-26T10:00:00.000Z",
        "confirmation": {
            "linkRefNumber": "test-link-ref-001",
            "token": "123456"
        }
    })
    print(f"User-Init Confirm Status: {r_uconf.status_code}")
    assert r_uconf.status_code == 200
    assert r_uconf.json()["status"] == "OK"

    print("\n--- [Phase 1.5] Vasa M2: Deep Link SMS Notify ---")
    r_sms = client.post("/api/abdm/hip/sms/notify", json={
        "phoneNo": "9999999999",
        "hipId": "<HIP_ID>",
        "hipName": "Your Healthcare Facility"
    })
    print(f"SMS Notify Status: {r_sms.status_code}")
    assert r_sms.status_code == 200
    assert r_sms.json()["success"] is True

    # ------------------------------------------------------------------
    # PHASE 2: MILESTONE 3 - HIU Consent & Health Information Flow
    # ------------------------------------------------------------------
    print("\n--- [Phase 2.1] API 11: Initiate Consent Request ---")
    r11 = client.post("/api/abdm/hiu/consent/init", json={
        "patientId": "145",
        "patientAbhaAddress": "patient@sbx",
        "purpose": "CAREMGT",
        "hiTypes": ["DiagnosticReport", "OPConsultation", "Prescription"],
        "fromDate": "2024-01-01T00:00:00.000Z",
        "toDate": "2026-11-25T23:59:59.000Z"
    })
    print(f"API 11 Status: {r11.status_code}")
    assert r11.status_code == 200
    cid = r11.json()["consentRequestId"]
    print(f"Consent Request ID: {cid}")

    # Mark GRANTED in DB with artefact
    art_id = f"CA-{cid[:8]}"
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE tbl_ABHA_Consent_Requests SET Status = 'GRANTED', ConsentArtefactIds = %s WHERE ConsentRequestId = %s OR PatientId = '145'",
            (f'["{art_id}"]', cid)
        )
        conn.commit()

    print("\n--- [Phase 2.2] API 12: Get Consent Request Status ---")
    r12 = client.post("/api/abdm/hiu/consent/status", json={
        "consentRequestId": cid,
        "patientId": "145"
    })
    print(f"API 12 Status: {r12.status_code}, Consent Status: {r12.json().get('status')}")
    assert r12.status_code == 200
    assert r12.json()["success"] is True

    print("\n--- [Phase 2.3] API 13: Get Consent Artefact ---")
    r13 = client.post("/api/abdm/hiu/consent/artefact", json={
        "consentArtefactId": art_id,
        "patientId": "145"
    })
    print(f"API 13 Status: {r13.status_code}, Artefact: {r13.json().get('consentArtefactId')}")
    assert r13.status_code == 200
    assert r13.json()["success"] is True

    print("\n--- [Phase 2.4] API 14: Request Health Information ---")
    r14 = client.post("/api/abdm/hiu/health-information/request", json={
        "patientId": "145",
        "consentArtefactId": art_id
    })
    print(f"API 14 Status: {r14.status_code}")
    assert r14.status_code == 200
    txn_id = r14.json()["transactionId"]
    print(f"Transaction ID: {txn_id}")
    assert "keyMaterial" in r14.json()

    # ------------------------------------------------------------------
    # PHASE 3: DEDICATED HIP FLOW - 4 Official Endpoints
    # ------------------------------------------------------------------
    print("\n--- [Phase 3.1] Dedicated HIP Flow: Consent HIP on notify ---")
    r_hip1 = client.post("/api/abdm/hip/consent/on-notify", json={
        "consentId": cid,
        "patientId": "145"
    })
    print(f"Consent on-notify Status: {r_hip1.status_code}, Resp: {r_hip1.json()}")
    assert r_hip1.status_code == 200

    print("\n--- [Phase 3.2] Dedicated HIP Flow: HIP Health Information Response ---")
    r_hip2 = client.post("/api/abdm/hip/health-information/on-request", json={
        "transactionId": txn_id,
        "patientId": "145"
    })
    print(f"Health info on-request Status: {r_hip2.status_code}, Resp: {r_hip2.json()}")
    assert r_hip2.status_code == 200

    print("\n--- [Phase 3.3] Dedicated HIP Flow: Calling Data push URL (Fidelius Encrypted FHIR) ---")
    r_hip3 = client.post("/api/abdm/hip/data/push-send", json={
        "patientId": "145",
        "transactionId": txn_id,
        "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push"
    })
    print(f"Calling Data push URL Status: {r_hip3.status_code}, Pushed: {r_hip3.json().get('recordsPushed')}")
    assert r_hip3.status_code == 200
    assert r_hip3.json()["recordsPushed"] >= 3

    print("\n--- [Phase 3.4] Dedicated HIP Flow: HIP Data Flow Notification Request ---")
    r_hip4 = client.post("/api/abdm/hip/health-information/notify", json={
        "consentId": cid,
        "transactionId": txn_id,
        "patientId": "145"
    })
    print(f"Data flow notify Status: {r_hip4.status_code}, Resp: {r_hip4.json()}")
    assert r_hip4.status_code == 200
    assert r_hip4.json()["status"] == "TRANSFERRED"

    # ------------------------------------------------------------------
    # PHASE 4: MILESTONE 3 - HIU Transfer Status & Decryption
    # ------------------------------------------------------------------
    print("\n--- [Phase 4.1] API 15: Get Health Information Transfer Status ---")
    r15 = client.post("/api/abdm/hiu/health-information/status", json={
        "transactionId": txn_id,
        "patientId": "145"
    })
    print(f"API 15 Status: {r15.status_code}, Transfer Status: {r15.json().get('status')}")
    assert r15.status_code == 200
    assert r15.json()["success"] is True

    print("\n--- [Phase 4.2] API 16: List Received Decrypted Health Records ---")
    r16 = client.post("/api/abdm/hiu/patients/records", json={"patientId": "145"})
    print(f"API 16 Status: {r16.status_code}, Total Decrypted Records: {r16.json().get('totalRecords')}")
    assert r16.status_code == 200
    assert r16.json()["totalRecords"] >= 3

    # ------------------------------------------------------------------
    # PHASE 5: MYSQL PERSISTENCE VERIFICATION
    # ------------------------------------------------------------------
    print("\n--- [Phase 5] Checking MySQL Database Integrity ---")
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS c FROM tbl_ABHA_Care_Contexts WHERE PatientId = '145'")
        c_ccs = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM tbl_ABHA_Consent_Requests")
        c_reqs = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM tbl_ABHA_Health_Information_Transfers")
        c_txns = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(*) AS c FROM tbl_ABHA_Health_Records WHERE PatientId = '145'")
        c_recs = cur.fetchone()["c"]
        print(f"MySQL Care Contexts (PatientId 145): {c_ccs}")
        print(f"MySQL Consent Requests: {c_reqs}")
        print(f"MySQL Health Transfers: {c_txns}")
        print(f"MySQL Decrypted Health Records: {c_recs}")
        assert c_ccs >= 1
        assert c_recs >= 3

    print("\n==================================================================")
    print("  >>> ALL OFFICIAL ABDM ENDPOINTS & VASA FLOW PASSED 100% <<<")
    print("==================================================================")

if __name__ == "__main__":
    run_master_suite()
