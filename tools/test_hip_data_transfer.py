import os
import sys

# Ensure project root is in sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from main import app
from store import get_db_connection

client = TestClient(app)

def test_hip_flow():
    print("=== Testing Official ABDM HIP Data Transfer Flow ===")
    
    # 0. Setup: Initiate Consent (API 11) and Request Health Info (API 14) so active keys & records exist
    r_init = client.post("/api/abdm/hiu/consent/init", json={
        "patientId": "145",
        "patientAbhaAddress": "patient@sbx",
        "purpose": "CAREMGT",
        "hiTypes": ["DiagnosticReport", "OPConsultation", "Prescription"],
        "fromDate": "2024-01-01T00:00:00.000Z",
        "toDate": "2026-11-25T23:59:59.000Z"
    })
    assert r_init.status_code == 200
    cid = r_init.json()["consentRequestId"]
    print(f"Step 0A: Consent Initiated -> consentRequestId={cid}")

    # Mark consent GRANTED for patient 145 with an artefact
    art_id = f"CA-{cid[:8]}"
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE tbl_ABHA_Consent_Requests SET Status = 'GRANTED', ConsentArtefactIds = %s WHERE ConsentRequestId = %s OR PatientId = '145'",
            (f'["{art_id}"]', cid)
        )
        conn.commit()

    # HIU requests health info (API 14) to generate HIU Curve25519 keypair
    r_hiu = client.post("/api/abdm/hiu/health-information/request", json={
        "patientId": "145",
        "consentArtefactId": art_id
    })
    assert r_hiu.status_code == 200
    txn_id = r_hiu.json()["transactionId"]
    print(f"Step 0B: HIU Health Info Requested -> transactionId={txn_id}")

    # 1. API 1: Consent HIP on notify
    r1 = client.post("/api/abdm/hip/consent/on-notify", json={
        "consentId": cid,
        "patientId": "145"
    })
    print(f"Step 1: Consent HIP on notify -> Status: {r1.status_code}, Body: {r1.json()}")
    assert r1.status_code == 200
    assert r1.json()["success"] is True

    # 2. API 2: HIP Health Information Response
    r2 = client.post("/api/abdm/hip/health-information/on-request", json={
        "transactionId": txn_id,
        "patientId": "145"
    })
    print(f"Step 2: HIP Health Information Response -> Status: {r2.status_code}, Body: {r2.json()}")
    assert r2.status_code == 200
    assert r2.json()["success"] is True

    # 3. API 3: Calling Data push URL
    r3 = client.post("/api/abdm/hip/data/push-send", json={
        "patientId": "145",
        "transactionId": txn_id,
        "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push"
    })
    print(f"Step 3: Calling Data push URL -> Status: {r3.status_code}, Body: {r3.json()}")
    assert r3.status_code == 200
    assert r3.json()["success"] is True
    assert r3.json()["recordsPushed"] >= 3

    # 4. API 4: HIP Data Flow Notification Request
    r4 = client.post("/api/abdm/hip/health-information/notify", json={
        "consentId": cid,
        "transactionId": txn_id,
        "patientId": "145"
    })
    print(f"Step 4: HIP Data Flow Notification Request -> Status: {r4.status_code}, Body: {r4.json()}")
    assert r4.status_code == 200
    assert r4.json()["success"] is True
    assert r4.json()["status"] == "TRANSFERRED"

    # 5. Verify Decrypted Records fetched by HIU (API 16)
    r_records = client.post("/api/abdm/hiu/patients/records", json={"patientId": "145"})
    print(f"Step 5: HIU Fetch Decrypted Records -> Status: {r_records.status_code}, Total: {r_records.json().get('totalRecords')}")
    assert r_records.status_code == 200
    assert r_records.json()["totalRecords"] >= 3

    print("ALL 4 HIP DATA TRANSFER APIS PASSED 100% PERFECTLY!")

if __name__ == "__main__":
    test_hip_flow()
