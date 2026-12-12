import os
import sys

# Ensure project root is in sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from main import app
from store import get_db_connection

client = TestClient(app)

def test_api11_variants():
    print("=== Testing ProDoc API 11 (/api/abdm/hiu/consent/init) ===")

    # Test 1: Exact body from user screenshot that caused 422
    b1 = {
        "patientId": "145",
        "patientAbhaAddress": "patient@sbx",
        "purpose": "CAREMGT",
        "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"]
    }
    r1 = client.post("/api/abdm/hiu/consent/init", json=b1)
    print(f"Test 1 (Flat 'purpose: CAREMGT') -> Status: {r1.status_code}")
    print("Response:", r1.json())
    assert r1.status_code == 200, f"Expected 200, got {r1.status_code}: {r1.text}"
    data1 = r1.json()
    assert data1["success"] is True
    assert "dateRange" in data1
    assert data1["patientId"] == "145"

    # Test 2: Flat body with fromDate and toDate
    b2 = {
        "patientId": "145",
        "patientAbhaAddress": "patient@sbx",
        "purpose": "CAREMGT",
        "hiTypes": ["OPConsultation", "DiagnosticReport", "Prescription"],
        "fromDate": "2024-01-01T00:00:00.000Z",
        "toDate": "2026-11-25T23:59:59.000Z"
    }
    r2 = client.post("/api/abdm/hiu/consent/init", json=b2)
    print(f"Test 2 (Flat with fromDate & toDate) -> Status: {r2.status_code}")
    print("Response:", r2.json())
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["success"] is True
    assert data2["dateRange"]["from"] == "2024-01-01T00:00:00.000Z"

    # Test 3: Official NHA nested body
    b3 = {
        "consent": {
            "purpose": {
                "text": "Care Management",
                "code": "CAREMGT",
                "refUri": "https://dev.abdm.gov.in"
            },
            "patient": {
                "id": "patient@sbx"
            },
            "hiu": {
                "id": "<HIP_ID>"
            },
            "requester": {
                "name": "Your Healthcare Facility",
                "identifier": {
                    "type": "REGNO",
                    "value": "MH101",
                    "system": "https://abdm.gov.in"
                }
            },
            "hiTypes": [
                "OPConsultation", "DiagnosticReport", "Prescription"
            ],
            "permission": {
                "accessMode": "VIEW",
                "dateRange": {
                    "from": "2024-05-01T00:00:00.000Z",
                    "to": "2026-11-25T23:59:59.000Z"
                },
                "dataEraseAt": "2026-12-25T23:59:59.000Z"
            }
        }
    }
    r3 = client.post("/api/abdm/hiu/consent/init", json=b3)
    print(f"Test 3 (Official NHA nested 'consent' structure) -> Status: {r3.status_code}")
    print("Response:", r3.json())
    assert r3.status_code == 200
    data3 = r3.json()
    assert data3["success"] is True
    assert data3["patientAbhaAddress"] == "patient@sbx"
    assert data3["dateRange"]["from"] == "2024-05-01T00:00:00.000Z"

    # Test 4: Verify MySQL persistence
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT ConsentRequestId, PatientId, PatientAbhaAddress, Status, DateFrom, DateTo FROM tbl_ABHA_Consent_Requests ORDER BY CreatedDate DESC LIMIT 3")
        rows = cur.fetchall()
        print(f"MySQL rows in tbl_ABHA_Consent_Requests: {len(rows)}")
        for r in rows:
            print("  DB Record:", dict(r))
        assert len(rows) >= 3

    # Test 5: Verify API 12 and API 13 work with these saved records
    consent_id = data1["consentRequestId"]
    r_status = client.post("/api/abdm/hiu/consent/status", json={"consentRequestId": consent_id})
    print(f"API 12 (Status check) -> Status: {r_status.status_code}, Body: {r_status.json()}")
    assert r_status.status_code == 200
    assert r_status.json()["success"] is True
    assert r_status.json()["patientId"] == "145"
    assert bool(r_status.json().get("consentRequestId"))

    print("ALL API 11, 12 TESTS PASSED PERFECTLY!")

if __name__ == "__main__":
    test_api11_variants()
