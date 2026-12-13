import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from main import app

client = TestClient(app)

def test_suite():
    print("--- 1. Testing GET on strict POST endpoints (Expect 405 Method Not Allowed) ---")
    urls = [
        "/api/abdm/hiu/consent/init",
        "/api/abdm/hiu/consent/status",
        "/api/abdm/hiu/consent/artefact",
        "/api/abdm/hiu/health-information/request",
        "/api/abdm/hiu/health-information/status",
        "/api/abdm/hiu/patients/records",
        "/api/abdm/hip/data-transfer/send"
    ]
    for url in urls:
        r = client.get(url)
        assert r.status_code == 405, f"Expected 405 on GET {url}, got {r.status_code}: {r.text}"
        print(f"PASS: GET {url} -> {r.status_code}")

    print("\n--- 2. Testing POST with empty body {} (Expect 400 Bad Request) ---")
    for url in urls:
        r = client.post(url, json={})
        assert r.status_code == 400, f"Expected 400 on POST {url} with {{}}, got {r.status_code}: {r.text}"
        print(f"PASS: POST {url} {{}} -> {r.status_code} ({r.json().get('detail', {}).get('message')})")

    print("\n--- 3. Testing POST with patientId = '145' (Expect 200 OK) ---")
    
    # API 12: Status
    r12 = client.post("/api/abdm/hiu/consent/status", json={"patientId": "145"})
    assert r12.status_code == 200, f"API 12 failed: {r12.text}"
    j12 = r12.json()
    assert j12["status"] == "GRANTED", f"Expected GRANTED, got {j12}"
    assert len(j12["consentArtefactIds"]) > 0, "Expected at least 1 artefact UUID"
    art_id = j12["consentArtefactIds"][0]
    print(f"PASS: API 12 Status -> status={j12['status']}, artefact={art_id}")

    # API 13: Artefact
    r13 = client.post("/api/abdm/hiu/consent/artefact", json={"patientId": "145"})
    assert r13.status_code == 200, f"API 13 failed: {r13.text}"
    j13 = r13.json()
    assert j13["consentArtefactId"] == art_id, f"Expected {art_id}, got {j13}"
    print(f"PASS: API 13 Artefact -> id={j13['consentArtefactId']}")

    # API 14: Health Information Request
    r14 = client.post("/api/abdm/hiu/health-information/request", json={"patientId": "145"})
    assert r14.status_code == 200, f"API 14 failed: {r14.text}"
    j14 = r14.json()
    txn_id = j14["transactionId"]
    assert len(txn_id) == 36, f"Expected standard 36-char UUID transactionId, got: {txn_id}"
    assert "keyMaterial" in j14 and "dhPublicKey" in j14["keyMaterial"], "Missing Fidelius keyMaterial"
    print(f"PASS: API 14 Health Information Request -> txn_id={txn_id} (Length: {len(txn_id)})")

    # API 14.1 / HIP Data Transfer (Calling Data push URL) with custom record
    r_hip = client.post("/api/abdm/hip/data-transfer/send", json={
        "patientId": "145",
        "transactionId": txn_id,
        "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push",
        "records": [
            {
                "title": "Custom OPD Note",
                "hiType": "OPConsultation",
                "careContextReference": "OPD-999",
                "content": {"doctor": "Dr. Verma", "symptoms": "Fever", "prescription": "PCM 500mg"}
            }
        ]
    })
    assert r_hip.status_code == 200, f"HIP transfer failed: {r_hip.text}"
    j_hip = r_hip.json()
    assert j_hip["status"] == "COMPLETED", f"Expected COMPLETED, got {j_hip}"
    print(f"PASS: HIP Data Transfer -> status={j_hip['status']}, recordsPushed={j_hip['recordsPushed']}")

    # API 15: Transfer Status
    r15 = client.post("/api/abdm/hiu/health-information/status", json={"patientId": "145"})
    assert r15.status_code == 200, f"API 15 failed: {r15.text}"
    j15 = r15.json()
    assert j15["status"] == "COMPLETED", f"Expected COMPLETED, got {j15}"
    assert len(j15["transactionId"]) == 36, f"Expected UUID in status, got {j15['transactionId']}"
    print(f"PASS: API 15 Transfer Status -> status={j15['status']}, txn_id={j15['transactionId']}")

    # API 16: List Records
    r16 = client.post("/api/abdm/hiu/patients/records", json={"patientId": "145"})
    assert r16.status_code == 200, f"API 16 failed: {r16.text}"
    j16 = r16.json()
    assert j16["totalRecords"] > 0, "Expected records saved in DB"
    print(f"PASS: API 16 View Records -> totalRecords={j16['totalRecords']}")

    # Direct manual test of API 14.2: Calling Data push URL (Direct receiver with empty transactionId -> AUTO-MAP)
    r14_2 = client.post("/api/abdm/hiu/data/push", json={
        "transactionId": "",
        "patientId": "145",
        "pageNumber": 0,
        "pageCount": 1,
        "entries": [
            {
                "content": "{\"resourceType\":\"Bundle\",\"id\":\"manual-fhir-bundle\",\"type\":\"document\"}",
                "media": "application/fhir+json",
                "careContextReference": "OPD-MANUAL-1"
            }
        ]
    })
    assert r14_2.status_code == 200, f"Direct data push failed: {r14_2.text}"
    j14_2 = r14_2.json()
    assert len(j14_2.get("transactionId", "")) == 36, f"Expected 36-char auto-mapped UUID, got {j14_2.get('transactionId')}"
    print(f"PASS: Direct Calling Data push URL -> status={j14_2['status']}, auto-mapped txn_id={j14_2['transactionId']}")

    print("\nALL VERIFICATION CHECKS PASSED PERFECTLY!")

if __name__ == "__main__":
    test_suite()
