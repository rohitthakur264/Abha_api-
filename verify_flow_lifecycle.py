"""
Regression & Lifecycle Verification Suite for ABDM Flow Orchestration & Inbox Consolidation.

Runs against an isolated dedicated MySQL test database (`abdm_test` by default, created & dropped cleanly),
and strictly refuses to run against the production `abdm` database:
1. Condition 1 & 2: Two REQUESTED rows for different patients; single GRANTED callback updates ONLY matching row;
   missing IDs never trigger unbounded UPDATE.
2. Condition 3 & 4: Monotonic state updates never move backwards; duplicate callbacks after completion do not rewind
   FlowStatus or re-fire A1; DENIED/REVOKED/EXPIRED & FAILED override cleanly.
3. B2 Rule: One inbox row per patient consent request (suppresses child transfer & flow sub-step log duplicates);
   two requests for the same patient create two separate rows without overwriting the older one.
4. A1 Auto-Chain, 5xx Retry + Q4 Fallback (SKIPPED_FALLBACK), and 4xx No-Retry Hard Stop.
5. Q1/Q2/A2/A3 & Condition 6 + ON DUPLICATE KEY UPDATE check:
   - External-HIP consent shows action=None until data arrives (then VIEW).
   - Inbound HIP notify upserts Direction='HIP' with ON DUPLICATE KEY UPDATE (strictly 1 row; duplicate notify does NOT
     reset FlowStatus/CompletedStepsJson of an existing row) and shows action='PROCESS'.
   - Mid-way failure in Process stops cleanly and resumes from failed step skipping completed steps.
   - Concurrent double-click lock serializes calls and pushes once.
   - A3 View returns decrypted records cleanly; /api/abdm/hip/transfer/execute preserves response shape.
6. Multi-worker DB claim lock, BG task GC tracking, startup sweep recovery, /hiu/consent/request/notify & /inbox HTML.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from unittest.mock import AsyncMock, patch

import pymysql

import config

PROD_DB_NAME = (config.MYSQL_DATABASE or "abdm").strip()
TEST_DB_NAME = os.getenv("ABDM_TEST_DATABASE", "abdm_test").strip()

if not TEST_DB_NAME or TEST_DB_NAME.lower() in ("abdm", PROD_DB_NAME.lower()):
    raise RuntimeError(
        f"Refusing to run test suite against production database '{TEST_DB_NAME or PROD_DB_NAME}'. "
        "Use a dedicated test database such as 'abdm_test'."
    )

# Point runtime config strictly at the dedicated MySQL test database BEFORE importing store
config.MYSQL_DATABASE = TEST_DB_NAME
config.ENABLE_WEBHOOK_POLLING = False
config.ENABLE_INBOX_ROUTES = True
config.ENABLE_DEMO_ROUTES = False
config.ABDM_CLIENT_ID = "TEST_CID"
config.ABDM_CLIENT_SECRET = "TEST_SECRET"
config.ABDM_HIP_ID = "TEST_HIP"
config.ABDM_HIU_ID = "TEST_HIP"
config.CM_ID = "sbx"
config.ABDM_FLOW_RETRY_BACKOFF_SECONDS = 0.01
config.ABDM_FLOW_STEP_MAX_RETRIES = 2
config.ABDM_FLOW_ALLOW_CALLBACK_ARTEFACT_FALLBACK = True
config.ABDM_HI_ON_REQUEST_WAIT_SECONDS = 0.2


def _drop_test_db() -> None:
    conn = pymysql.connect(
        host=config.MYSQL_HOST,
        port=int(config.MYSQL_PORT),
        user=config.MYSQL_USER,
        password=config.MYSQL_PASSWORD,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`;")
    finally:
        conn.close()


def _recreate_test_db() -> None:
    conn = pymysql.connect(
        host=config.MYSQL_HOST,
        port=int(config.MYSQL_PORT),
        user=config.MYSQL_USER,
        password=config.MYSQL_PASSWORD,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`;")
            cur.execute(f"CREATE DATABASE `{TEST_DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
    finally:
        conn.close()


# Recreate isolated test database before store.init_db() executes (store no longer auto-creates DBs)
_recreate_test_db()

import store
import abdm_flows
import routes_abdm
import routes_inbox
from webhook_reader import process_callback
from fastapi import HTTPException
from fastapi.testclient import TestClient
from main import app


def _assert_on_test_db() -> None:
    with store.get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DATABASE() AS db_name")
        row = cur.fetchone()
        active = row["db_name"] if row else ""
        assert active == TEST_DB_NAME, f"Expected test DB '{TEST_DB_NAME}', got '{active}'"


def _reset_db():
    _assert_on_test_db()
    with store.get_db_connection() as conn:
        for tbl in (
            "abha_consent_requests",
            "abha_health_information_transfers",
            "abha_health_records",
            "abha_patient_mapping",
            "abha_otp_sessions",
            "abha_api_logs",
            "abha_care_contexts",
        ):
            conn.execute(f"DELETE FROM `{tbl}`")
        conn.commit()
    store.seen_uuids.clear()
    store.health_info_transfers.clear()
    abdm_flows._consent_locks.clear()


def _seed_patient(pid: str, name: str, abha_addr: str):
    store.save_m1_linked(pid, {
        "patientId": pid,
        "regNo": pid,
        "ABHANumber": f"91-0000-0000-{pid.zfill(4)}",
        "ABHAAddress": abha_addr,
        "name": name,
        "gender": "M",
        "dob": "1995-01-01",
        "mobile": "9876543210",
        "status": "LINKED",
    })


def test_1_regression_two_patients_isolated_callback():
    _reset_db()
    _seed_patient("101", "Alice Rao", "alice@sbx")
    _seed_patient("102", "Bob Verma", "bob@sbx")

    store.save_consent_request(
        consent_request_id="cr-alice-1",
        patient_id="101",
        patient_abha_address="alice@sbx",
        hip_id="EXTERNAL_HIP_X",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
        abdm_request_id="cr-alice-1",
    )
    store.save_consent_request(
        consent_request_id="cr-bob-1",
        patient_id="102",
        patient_abha_address="bob@sbx",
        hip_id="EXTERNAL_HIP_X",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
        abdm_request_id="cr-bob-1",
    )

    # Callback WITH missing IDs must do nothing (no unbounded UPDATE!)
    process_callback(
        source="test",
        method="POST",
        path="/api/v3/hiu/consent/request/notify",
        headers={},
        raw_content=json.dumps({
            "notification": {
                "status": "GRANTED",
                "consentArtefacts": [{"id": "art-ghost"}],
            }
        }),
        uid=f"cb-missing-{uuid.uuid4().hex[:6]}",
    )
    assert store.get_consent_request("cr-alice-1")["status"] == "REQUESTED"
    assert store.get_consent_request("cr-bob-1")["status"] == "REQUESTED"

    # Real GRANTED callback for Alice ONLY
    process_callback(
        source="test",
        method="POST",
        path="/api/v3/hiu/consent/request/notify",
        headers={},
        raw_content=json.dumps({
            "notification": {
                "consentRequestId": "cr-alice-1",
                "status": "GRANTED",
                "consentArtefacts": [{"id": "art-alice-1"}],
            }
        }),
        uid=f"cb-alice-{uuid.uuid4().hex[:6]}",
    )
    alice = store.get_consent_request("cr-alice-1")
    bob = store.get_consent_request("cr-bob-1")
    assert alice["status"] == "GRANTED", alice
    assert alice["consentArtefactIds"] == ["art-alice-1"], alice
    assert alice["flowStatus"] == "Patient approved consent", alice
    assert bob["status"] == "REQUESTED", f"Bob row must stay REQUESTED, got {bob}"
    assert bob["consentArtefactIds"] == [], bob
    print("[PASS] Test 1: Two REQUESTED rows isolated; missing IDs ignored; only matching row granted.")


def test_2_monotonic_no_rewind_and_patient_decisions():
    _reset_db()
    _seed_patient("103", "Cara Patel", "cara@sbx")
    store.save_consent_request(
        consent_request_id="cr-cara-1",
        patient_id="103",
        patient_abha_address="cara@sbx",
        hip_id="TEST_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-cara-1", "GRANTED", ["art-cara-1"])
    store.update_consent_flow_state("cr-cara-1", "COMPLETED", "Health information received")

    # Late callback or backward transition must NEVER rewind FlowStatus
    moved = store.update_consent_flow_state("cr-cara-1", "HIU_CONSENT_ARTEFACT", "Consent artefact fetched")
    assert not moved
    store.update_consent_status("cr-cara-1", "GRANTED", ["art-cara-1"])
    crow = store.get_consent_request("cr-cara-1")
    assert crow["flowStep"] == "COMPLETED"
    assert crow["flowStatus"] == "Health information received"

    # Patient decision (DENIED) must be allowed to override & appear in completedRequests with isPatientDecision=True
    store.save_consent_request(
        consent_request_id="cr-cara-2",
        patient_id="103",
        patient_abha_address="cara@sbx",
        hip_id="TEST_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-cara-2", "DENIED", [])
    inbox = asyncio.run(routes_inbox.get_notifications_inbox())
    # Same patient has 2 distinct rows (cr-cara-1 and cr-cara-2)
    ids = [x["id"] for x in inbox["completedRequests"]]
    assert "cr-cara-1" in ids and "cr-cara-2" in ids, ids
    denied_item = next(x for x in inbox["completedRequests"] if x["id"] == "cr-cara-2")
    assert denied_item["isPatientDecision"] is True
    assert denied_item["hasError"] is False
    assert denied_item["action"] is None
    print("[PASS] Test 2: Monotonic no-rewind, two requests per patient preserved, patient decision cleanly bucketed.")


def test_3_hiu_auto_flow_retries_fallback_and_4xx_stop():
    _reset_db()
    _seed_patient("104", "Dev Singh", "dev@sbx")

    # 3a: Happy path A1
    store.save_consent_request(
        consent_request_id="cr-dev-ok",
        patient_id="104",
        patient_abha_address="dev@sbx",
        hip_id="EXTERNAL_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-dev-ok", "GRANTED", ["art-dev-ok"])

    class FakeResp:
        def __init__(self, status_code, text="{}"):
            self.status_code = status_code
            self.text = text

    async def fake_abdm_http(*args, **kwargs):
        return FakeResp(202, "")

    with patch.object(routes_abdm, "_safe_access_token", AsyncMock(return_value="tok")), \
         patch.object(routes_abdm, "_resolve_public_data_push_url", AsyncMock(return_value="https://tunnel.test/api/abdm/hiu/data/push")), \
         patch.object(routes_abdm, "abdm_http_request", side_effect=fake_abdm_http), \
         patch.object(routes_abdm, "wait_for_callback", AsyncMock(return_value=None)):
        res_ok = asyncio.run(abdm_flows.run_hiu_auto_flow("cr-dev-ok"))

    assert res_ok["success"] is True, res_ok
    assert [s["name"] for s in res_ok["steps"]] == ["HIU_CONSENT_STATUS", "HIU_CONSENT_ARTEFACT", "HIU_HI_REQUESTED"]
    crow = store.get_consent_request("cr-dev-ok")
    assert crow["flowStep"] == "HIU_HI_REQUESTED"
    assert crow["flowStatus"] == "Health info requested"

    # External HIP -> Inbox MUST NOT show PROCESS button!
    inbox = asyncio.run(routes_inbox.get_notifications_inbox())
    dev_item = next(x for x in inbox["pendingRequests"] if x["id"] == "cr-dev-ok")
    assert dev_item["action"] is None, f"External HIP must not show PROCESS, got {dev_item['action']}"

    # 3b: Q4 Fallback when post_consent_artefact raises 503 after retries & callback artefact exists
    store.save_consent_request(
        consent_request_id="cr-dev-fb",
        patient_id="104",
        patient_abha_address="dev@sbx",
        hip_id="EXTERNAL_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-dev-fb", "GRANTED", ["art-dev-fb"])

    art_calls = {"n": 0}
    async def flaky_artefact(req):
        art_calls["n"] += 1
        raise HTTPException(status_code=503, detail="Sandbox gateway timeout")

    with patch.object(routes_abdm, "post_consent_artefact", side_effect=flaky_artefact), \
         patch.object(routes_abdm, "_safe_access_token", AsyncMock(return_value="tok")), \
         patch.object(routes_abdm, "_resolve_public_data_push_url", AsyncMock(return_value="https://tunnel.test/api/abdm/hiu/data/push")), \
         patch.object(routes_abdm, "abdm_http_request", side_effect=fake_abdm_http), \
         patch.object(routes_abdm, "wait_for_callback", AsyncMock(return_value=None)):
        res_fb = asyncio.run(abdm_flows.run_hiu_auto_flow("cr-dev-fb"))

    assert art_calls["n"] == 3, f"Expected 1 initial + 2 retries = 3 calls, got {art_calls['n']}"
    assert res_fb["success"] is True, res_fb
    assert res_fb["steps"][1]["status"] == "SKIPPED_FALLBACK", res_fb["steps"]

    # 3c: 4xx on consent/artefact NEVER retries & stops hard even if fallback enabled
    store.save_consent_request(
        consent_request_id="cr-dev-4xx",
        patient_id="104",
        patient_abha_address="dev@sbx",
        hip_id="EXTERNAL_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-dev-4xx", "GRANTED", ["art-dev-4xx"])

    bad_calls = {"n": 0}
    async def bad_req_artefact(req):
        bad_calls["n"] += 1
        raise HTTPException(status_code=400, detail="Bad request from gateway")

    with patch.object(routes_abdm, "post_consent_artefact", side_effect=bad_req_artefact):
        res_4xx = asyncio.run(abdm_flows.run_hiu_auto_flow("cr-dev-4xx"))

    assert bad_calls["n"] == 1, f"4xx must NEVER retry, got {bad_calls['n']} calls"
    assert res_4xx["success"] is False
    assert res_4xx["failedStep"] == "HIU_CONSENT_ARTEFACT"
    crow_4xx = store.get_consent_request("cr-dev-4xx")
    assert crow_4xx["status"] == "FAILED"
    assert crow_4xx["flowStep"] == "FAILED:HIU_CONSENT_ARTEFACT"
    print("[PASS] Test 3: A1 happy path, 5xx retries + Q4 SKIPPED_FALLBACK, and 4xx no-retry hard stop passed.")


def test_4_hip_inbound_process_resume_double_click_and_view():
    _reset_db()
    _seed_patient("105", "Esha Mehta", "esha@sbx")
    store.save_care_context(
        "105",
        "CC-ESHA-01",
        "OPD Visit Esha",
        hi_type="OPConsultation",
    )
    store.save_health_record(
        record_id="REC-ESHA-01",
        patient_id="105",
        hi_type="OPConsultation",
        record_date="2026-12-10",
        display="OPD Visit Esha",
        data_json={
            "careContextReference": "CC-ESHA-01",
            "clinicalData": {
                "doctor": "Dr. Kapoor",
                "diagnosis": "Seasonal Flu",
                "medications": ["Paracetamol 500mg"],
                "notes": "Hydration",
            },
        },
    )

    client = TestClient(app)

    # Q2: Inbound HIP notify with NO prior HIU row inserts Direction='HIP' idempotently (no duplicate on retry)
    class FakeResp:
        def __init__(self, status_code=202, text=""):
            self.status_code = status_code
            self.text = text

    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=FakeResp(202, ""))):
        r1 = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-notify-esha-01"}, json={
            "notification": {
                "consentRequestId": "cr-inbound-esha",
                "consentId": "art-inbound-esha",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-inbound-esha",
                    "hip": {"id": "TEST_HIP"},
                    "patient": {"id": "esha@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "105", "careContextReference": "CC-ESHA-01"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r1.status_code == 200, r1.text
        # Duplicate callback retry
        r2 = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-notify-esha-02"}, json={
            "notification": {
                "consentRequestId": "cr-inbound-esha",
                "consentId": "art-inbound-esha",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-inbound-esha",
                    "hip": {"id": "TEST_HIP"},
                    "patient": {"id": "esha@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "105", "careContextReference": "CC-ESHA-01"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r2.status_code == 200, r2.text

        # Item 4 Gate: Before inbound HI request arrives, Process button MUST be hidden (action=None) & manual Process returns 400
        inbox_pre = client.get("/api/abdm/notifications/inbox").json()
        pre_rows = [x for x in inbox_pre["hipTransferRequests"] if x["id"] == "hip-art-inbound-esha"]
        assert len(pre_rows) == 1, pre_rows
        assert pre_rows[0]["action"] is None, f"Process must stay hidden before HI request arrives: {pre_rows[0]}"
        early_proc = client.post("/api/abdm/hip/flow/process", json={"consentRequestId": "hip-art-inbound-esha"})
        assert early_proc.status_code == 400, early_proc.text

        # Inbound HI request callback carrying external HIU Fidelius keyMaterial & transactionId
        import crypto_fidelius
        _hiu_priv, hiu_pub, hiu_nonce = crypto_fidelius.generate_keypair()
        hiu_km = crypto_fidelius.create_key_material(hiu_pub, hiu_nonce)
        routes_abdm._save_hiu_fidelius_keys("txn-esha-01", "105", {"priv": _hiu_priv, "pub": hiu_pub, "nonce": hiu_nonce, "patientId": "105"})
        r_hireq = client.post("/api/v3/hip/health-information/request", headers={"request-id": "req-hi-esha-01"}, json={
            "requestId": "req-hi-esha-01",
            "hiRequest": {
                "transactionId": "txn-esha-01",
                "consent": {"id": "art-inbound-esha"},
                "dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push",
                "keyMaterial": hiu_km,
            },
        })
        assert r_hireq.status_code == 200, r_hireq.text

    inbox1 = client.get("/api/abdm/notifications/inbox").json()
    esha_rows = [x for x in inbox1["hipTransferRequests"] if x["id"] == "hip-art-inbound-esha"]
    assert len(esha_rows) == 1, f"Expected strictly 1 row after duplicate notify, got {len(esha_rows)}"
    assert esha_rows[0]["direction"] == "HIP"
    assert esha_rows[0]["action"] == "PROCESS"

    # Simulate mid-way failure on step 3 (HIP_DATA_PUSHED); ACK steps 1 & 2 already recorded at webhook time -> SKIPPED_COMPLETED!
    mock_gw = AsyncMock(return_value=FakeResp(202, ""))
    with patch.object(routes_abdm, "abdm_http_request", mock_gw), \
         patch.object(routes_abdm, "calling_data_push_url", AsyncMock(return_value={"success": False, "status": "FAILED", "message": "Push target down"})):
        res_mid_fail = client.post("/api/abdm/hip/flow/process", json={"consentRequestId": "hip-art-inbound-esha"}).json()
    assert res_mid_fail["success"] is False, res_mid_fail
    assert res_mid_fail["failedStep"] == "HIP_DATA_PUSHED"
    assert res_mid_fail["steps"][0]["name"] == "HIP_ON_NOTIFY" and res_mid_fail["steps"][0]["status"] == "SKIPPED_COMPLETED"
    assert res_mid_fail["steps"][1]["name"] == "HIP_ON_REQUEST" and res_mid_fail["steps"][1]["status"] == "SKIPPED_COMPLETED"
    assert mock_gw.call_count == 0, f"Expected 0 duplicate gateway ACK calls, got {mock_gw.call_count}"

    inbox_err = client.get("/api/abdm/notifications/inbox").json()
    consent_errs = [x for x in inbox_err["failedRequests"] if x.get("category") == "CONSENT_REQUEST"]
    assert len(consent_errs) == 1, inbox_err["failedRequests"]
    assert consent_errs[0]["id"] == "hip-art-inbound-esha" and consent_errs[0]["action"] == "PROCESS", consent_errs[0]

    # Resume with push succeeding into local HIU data push
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=FakeResp(202, ""))):
        res_resume = client.post("/api/abdm/hip/flow/process", json={"consentRequestId": "hip-art-inbound-esha"}).json()
    assert res_resume["success"] is True, res_resume
    assert res_resume["steps"][0]["status"] == "SKIPPED_COMPLETED", res_resume["steps"]
    assert res_resume["steps"][1]["status"] == "SKIPPED_COMPLETED", res_resume["steps"]
    assert res_resume["steps"][2]["name"] == "HIP_DATA_PUSHED" and res_resume["steps"][2]["status"] == "COMPLETED"
    assert res_resume["steps"][3]["name"] == "HIP_NOTIFIED" and res_resume["steps"][3]["status"] == "COMPLETED"

    # Verify duplicate HIP notify arriving AFTER HIP completion (ON DUPLICATE KEY UPDATE path)
    # produces strictly 1 DB row and does NOT reset FlowStatus or CompletedStepsJson!
    crow_before_dup = store.get_consent_request("hip-art-inbound-esha", direction_filter=("HIP",))
    saved_flow_status = crow_before_dup["flowStatus"]
    saved_flow_step = crow_before_dup["flowStep"]
    saved_steps_count = len(crow_before_dup["completedSteps"])
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=FakeResp(202, ""))):
        r_dup_after = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-notify-esha-03"}, json={
            "notification": {
                "consentRequestId": "cr-inbound-esha",
                "consentId": "art-inbound-esha",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-inbound-esha",
                    "hip": {"id": "TEST_HIP"},
                    "patient": {"id": "esha@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "105", "careContextReference": "CC-ESHA-01"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r_dup_after.status_code == 200, r_dup_after.text
    with store.get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS cnt FROM abha_consent_requests WHERE ConsentRequestId = %s", ("hip-art-inbound-esha",))
        assert cur.fetchone()["cnt"] == 1
    crow_after_dup = store.get_consent_request("hip-art-inbound-esha", direction_filter=("HIP",))
    assert crow_after_dup["flowStatus"] == saved_flow_status, crow_after_dup
    assert crow_after_dup["flowStep"] == saved_flow_step, crow_after_dup
    assert len(crow_after_dup["completedSteps"]) >= saved_steps_count, crow_after_dup

    # Second click (double click) skips all 4 steps
    res_dup = client.post("/api/abdm/hip/flow/process", json={"consentRequestId": "hip-art-inbound-esha"}).json()
    assert res_dup["success"] is True
    assert all(s["status"] == "SKIPPED_COMPLETED" for s in res_dup["steps"]), res_dup["steps"]

    # Also verify concurrent double-click (two simultaneous calls) acquires per-consent lock and runs push-send ONLY ONCE
    store.update_consent_flow_state(
        "hip-art-inbound-esha",
        "HIP_CONSENT_RECEIVED",
        "Consent notified to HIP",
        direction_filter=("HIP",),
        force=True,
    )
    with store.get_db_connection() as conn:
        conn.execute(
            "UPDATE abha_consent_requests SET CompletedStepsJson = '[]' WHERE ConsentRequestId = %s",
            ("hip-art-inbound-esha",),
        )
        conn.commit()
    push_count = {"n": 0}
    orig_push = routes_abdm.calling_data_push_url

    async def counting_push(req, request=None):
        push_count["n"] += 1
        await asyncio.sleep(0.05)
        return await orig_push(req, request=request)

    async def run_concurrent_double_click():
        with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=FakeResp(202, ""))), \
             patch.object(routes_abdm, "calling_data_push_url", side_effect=counting_push):
            return await asyncio.gather(
                abdm_flows.run_hip_process_flow(consent_request_id="hip-art-inbound-esha", patient_id="105"),
                abdm_flows.run_hip_process_flow(consent_request_id="hip-art-inbound-esha", patient_id="105"),
            )

    r_par_1, r_par_2 = asyncio.run(run_concurrent_double_click())
    assert r_par_1["success"] and r_par_2["success"]
    assert push_count["n"] == 1, f"Double-click lock failed: push ran {push_count['n']} times instead of 1!"

    res_view = client.post("/api/abdm/hiu/flow/view", json={"transactionId": "txn-esha-01", "patientId": "105"}).json()
    assert res_view["success"] is True, res_view
    assert res_view["totalRecords"] >= 1 and "readable" in res_view["records"][0], res_view

    # Condition 6: /api/abdm/hip/transfer/execute delegates cleanly & keeps original shape
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=FakeResp(202, ""))):
        res_1click = client.post("/api/abdm/hip/transfer/execute", json={"patientId": 105}).json()
    assert res_1click["success"] is True, res_1click
    assert set(("onNotify", "onRequest", "pushSend", "notify")).issubset(res_1click["steps"].keys()), res_1click["steps"]

    inbox_final = client.get("/api/abdm/notifications/inbox").json()
    assert not any(x["category"] == "HEALTH_DATA_TRANSFER" for x in inbox_final["pendingRequests"] + inbox_final["completedRequests"]), "Child transfer row leaked!"
    print("[PASS] Test 4: Prefixed HIP row, Process gating, webhook ACK skipping, mid-way fail & resume, double-click lock, A3 view, and /hip-transfer compat passed.")


def test_5_worker_lock_gc_startup_sweep_and_hiu_notify_route():
    _reset_db()
    _seed_patient("106", "Farhan Ali", "farhan@sbx")
    store.save_consent_request(
        consent_request_id="cr-farhan-1",
        patient_id="106",
        patient_abha_address="farhan@sbx",
        hip_id="EXTERNAL_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-farhan-1", "GRANTED", ["art-farhan-1"])

    # 5a. Multi-worker DB atomic claim: Worker 1 wins, Worker 2 gets False and receives alreadyRunning=True
    assert store.claim_consent_flow_lock("cr-farhan-1", "worker-1", stale_after_sec=120) is True
    assert store.claim_consent_flow_lock("cr-farhan-1", "worker-2", stale_after_sec=120) is False
    busy_res = asyncio.run(abdm_flows.run_hiu_auto_flow("cr-farhan-1"))
    assert busy_res.get("alreadyRunning") is True and busy_res.get("overallStatus") == "IN_PROGRESS", busy_res
    store.release_consent_flow_lock("cr-farhan-1", "worker-1")

    # 5b. Stale DATETIME lock (crashed worker mid-chain at HIU_CONSENT_STATUS) recovered on startup sweep
    with store.get_db_connection() as conn:
        conn.execute(
            "UPDATE abha_consent_requests SET FlowStep = 'HIU_CONSENT_STATUS', FlowLockedBy = 'dead-worker', FlowLockedAt = DATE_SUB(UTC_TIMESTAMP(), INTERVAL 600 SECOND) WHERE ConsentRequestId = %s",
            ("cr-farhan-1",),
        )
        conn.commit()

    class FakeResp:
        def __init__(self, status_code=202, text=""):
            self.status_code = status_code
            self.text = text

    async def _run_sweep():
        with patch.object(routes_abdm, "_safe_access_token", AsyncMock(return_value="tok")), \
             patch.object(routes_abdm, "_resolve_public_data_push_url", AsyncMock(return_value="https://tunnel.test/api/abdm/hiu/data/push")), \
             patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=FakeResp(202, ""))), \
             patch.object(routes_abdm, "wait_for_callback", AsyncMock(return_value=None)):
            sweep = await abdm_flows.resume_stale_hiu_flows()
            assert "cr-farhan-1" in sweep["resumed"], sweep
            assert len(abdm_flows._background_tasks) >= 1 or store.get_consent_request("cr-farhan-1")["flowStep"] == "HIU_HI_REQUESTED"
            if abdm_flows._background_tasks:
                await asyncio.gather(*list(abdm_flows._background_tasks))

    asyncio.run(_run_sweep())
    assert len(abdm_flows._background_tasks) == 0, "Background tasks set should be empty after completion"
    recovered = store.get_consent_request("cr-farhan-1")
    assert recovered["flowStep"] == "HIU_HI_REQUESTED", recovered

    # 5c. Explicit POST /api/v3/hiu/consent/request/notify route + Inbox HTML + fail-fast MySQL check
    client = TestClient(app)
    store.save_consent_request(
        consent_request_id="cr-farhan-2",
        patient_id="106",
        patient_abha_address="farhan@sbx",
        hip_id="EXTERNAL_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    with patch.object(abdm_flows, "run_hiu_auto_flow", AsyncMock(return_value={"success": True})):
        r_notify = client.post("/api/v3/hiu/consent/request/notify", json={
            "notification": {
                "consentRequestId": "cr-farhan-2",
                "status": "GRANTED",
                "consentArtefacts": [{"id": "art-farhan-2"}],
            }
        })
        assert r_notify.status_code == 200, r_notify.text

    inbox_html = client.get("/inbox").text
    assert "runProcessAction" in inbox_html and "runViewAction" in inbox_html and "runResumeHiuAction" in inbox_html
    assert "viewRecordsModal" in inbox_html and "inFlightActions" in inbox_html and "alreadyRunningIds" in inbox_html

    # 5d. Verify store.py fails fast with RuntimeError when MySQL is unreachable (no silent fallback)
    orig_port = config.MYSQL_PORT
    try:
        config.MYSQL_PORT = 1
        failed_fast = False
        try:
            store.get_db_connection()
        except RuntimeError:
            failed_fast = True
        assert failed_fast, "store.get_db_connection() must fail fast with RuntimeError when MySQL is unreachable"
    finally:
        config.MYSQL_PORT = orig_port

    print("[PASS] Test 5: Multi-worker MySQL lock, BG task GC tracking, startup sweep, /hiu/consent/request/notify, /inbox HTML, & fail-fast check passed.")


def test_6_two_thread_mysql_lock_refresh_stale_and_sweep_filter():
    """
    Use two concurrent threads opening two separate real MySQL connections against abdm_test to prove:
    - Exactly one connection wins claim_consent_flow_lock (even in the same second via CLIENT.FOUND_ROWS).
    - Non-owner release returns False and cannot clear owner's lock.
    - refresh_consent_flow_lock updates FlowLockedAt cleanly; same-owner re-claim succeeds cleanly.
    - Stale DATETIME lock (DATE_SUB) can be taken over by a second connection.
    - list_stale_hiu_consent_requests selects ONLY the 3 intermediate HIU steps and never FAILED*/COMPLETED/PATIENT_DECISION.
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _reset_db()
    _seed_patient("107", "Gita Nair", "gita@sbx")

    store.save_consent_request(
        consent_request_id="cr-gita-lock",
        patient_id="107",
        patient_abha_address="gita@sbx",
        hip_id="EXTERNAL_HIP",
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-gita-lock", "GRANTED", ["art-gita-1"])

    barrier = threading.Barrier(2)

    def worker_claim(worker_id: str) -> tuple[str, bool]:
        barrier.wait(timeout=5)
        won = store.claim_consent_flow_lock("cr-gita-lock", worker_id, stale_after_sec=300)
        return worker_id, won

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker_claim, "worker-A")
        f2 = pool.submit(worker_claim, "worker-B")
        res1, res2 = f1.result(), f2.result()

    winners = [wid for wid, ok in (res1, res2) if ok]
    losers = [wid for wid, ok in (res1, res2) if not ok]
    assert len(winners) == 1 and len(losers) == 1, f"Expected strictly 1 winner and 1 loser, got {(res1, res2)}"
    winner_id, loser_id = winners[0], losers[0]

    # Non-owner release must fail (False) and leave lock intact
    assert store.release_consent_flow_lock("cr-gita-lock", loser_id) is False
    assert store.claim_consent_flow_lock("cr-gita-lock", loser_id, stale_after_sec=300) is False

    # Same-owner refresh + same-second FOUND_ROWS re-claim must succeed cleanly
    assert store.refresh_consent_flow_lock("cr-gita-lock", winner_id) is True
    assert store.claim_consent_flow_lock("cr-gita-lock", winner_id, stale_after_sec=300) is True

    # Age FlowLockedAt past TTL -> loser can now take over stale DATETIME lock
    with store.get_db_connection() as conn:
        conn.execute(
            "UPDATE abha_consent_requests SET FlowLockedAt = DATE_SUB(UTC_TIMESTAMP(), INTERVAL 600 SECOND) WHERE ConsentRequestId = %s",
            ("cr-gita-lock",),
        )
        conn.commit()
    assert store.claim_consent_flow_lock("cr-gita-lock", loser_id, stale_after_sec=300) is True
    assert store.release_consent_flow_lock("cr-gita-lock", winner_id) is False
    assert store.release_consent_flow_lock("cr-gita-lock", loser_id) is True

    # Verify list_stale_hiu_consent_requests ONLY includes the 3 intermediate HIU steps, never FAILED/COMPLETED/PATIENT_DECISION
    for cid_s, step_s, st_s in (
        ("cr-gita-granted", "HIU_CONSENT_GRANTED", "GRANTED"),
        ("cr-gita-status", "HIU_CONSENT_STATUS", "GRANTED"),
        ("cr-gita-artefact", "HIU_CONSENT_ARTEFACT", "GRANTED"),
        ("cr-gita-failed", "FAILED:HIU_CONSENT_STATUS", "FAILED"),
        ("cr-gita-done", "COMPLETED", "GRANTED"),
        ("cr-gita-hi-req", "HIU_HI_REQUESTED", "GRANTED"),
        ("cr-gita-denied", "PATIENT_DECISION", "DENIED"),
    ):
        store.save_consent_request(
            consent_request_id=cid_s,
            patient_id="107",
            patient_abha_address="gita@sbx",
            hip_id="EXTERNAL_HIP",
            purpose={"code": "CAREMGT", "text": "Care Management"},
            hi_types=["OPConsultation"],
            date_from="2026-01-01T00:00:00Z",
            date_to="2026-12-31T00:00:00Z",
        )
        store.update_consent_flow_state(cid_s, step_s, step_s, status=st_s, force=True)

    # Clear lock on cr-gita-lock (status still HIU_CONSENT_GRANTED) or inspect returned set
    stale = set(store.list_stale_hiu_consent_requests(stale_after_sec=300))
    assert {"cr-gita-lock", "cr-gita-granted", "cr-gita-status", "cr-gita-artefact"} <= stale, stale
    for excluded in ("cr-gita-failed", "cr-gita-done", "cr-gita-hi-req", "cr-gita-denied"):
        assert excluded not in stale, f"{excluded} must NOT appear in stale HIU sweep!"

    print("[PASS] Test 6: 2-thread MySQL contention lock, owner release, refresh, DATETIME stale takeover, & sweep filter passed.")


def test_7_crypto_debug_uses_cm_id():
    _reset_db()
    import httpx

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            assert headers and headers.get("X-CM-ID") == config.CM_ID, headers
            return httpx.Response(200, json={"keys": []})

    orig_admin_pass = config.ADMIN_VIEWER_PASSWORD
    try:
        config.ADMIN_VIEWER_PASSWORD = "test-admin-secret"
        with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=httpx.Response(200, text="CERT"))), \
             patch.object(routes_abdm, "build_httpx_client", return_value=_FakeClient()):
            client = TestClient(app)
            resp = client.get("/api/abdm/crypto/debug", headers={"X-Admin-Token": "test-admin-secret"})
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["endpoints"]["abha_cert_url"]["status"] == 200
            assert body["endpoints"]["gateway_certs_url"]["status"] == 200
    finally:
        config.ADMIN_VIEWER_PASSWORD = orig_admin_pass
    print("[PASS] Test 7: GET /api/abdm/crypto/debug uses config.CM_ID and succeeds cleanly.")


def test_8_abdm_constants_byte_for_byte():
    import abdm_constants as C

    assert C.STATUS_REQUESTED == "REQUESTED"
    assert C.STATUS_GRANTED == "GRANTED"
    assert C.STATUS_DENIED == "DENIED"
    assert C.STATUS_REVOKED == "REVOKED"
    assert C.STATUS_EXPIRED == "EXPIRED"
    assert C.STATUS_FAILED == "FAILED"
    assert C.STATUS_COMPLETED == "COMPLETED"
    assert C.STATUS_IN_PROGRESS == "IN_PROGRESS"
    assert C.STATUS_SKIPPED_FALLBACK == "SKIPPED_FALLBACK"
    assert C.STATUS_SUCCESS == "SUCCESS"
    assert C.STATUS_PENDING == "PENDING"
    assert C.PATIENT_DECISION_STATUSES == ("DENIED", "REVOKED", "EXPIRED")
    assert C.COMPLETED_STEP_STATUSES == ("COMPLETED", "SKIPPED_FALLBACK")

    assert C.STEP_HIU_CONSENT_INIT == "HIU_CONSENT_INIT"
    assert C.STEP_HIU_CONSENT_GRANTED == "HIU_CONSENT_GRANTED"
    assert C.STEP_HIU_CONSENT_STATUS == "HIU_CONSENT_STATUS"
    assert C.STEP_HIU_CONSENT_ARTEFACT == "HIU_CONSENT_ARTEFACT"
    assert C.STEP_HIU_HI_REQUESTED == "HIU_HI_REQUESTED"
    assert C.STEP_HIP_CONSENT_RECEIVED == "HIP_CONSENT_RECEIVED"
    assert C.STEP_HIP_ON_NOTIFY == "HIP_ON_NOTIFY"
    assert C.STEP_HIP_ON_REQUEST == "HIP_ON_REQUEST"
    assert C.STEP_HIP_DATA_PUSHED == "HIP_DATA_PUSHED"
    assert C.STEP_HIP_NOTIFIED == "HIP_NOTIFIED"
    assert C.STEP_COMPLETED == "COMPLETED"
    assert C.STEP_PATIENT_DECISION == "PATIENT_DECISION"

    assert C.LABEL_HIU_CONSENT_INIT == "Requested to Patient"
    assert C.LABEL_HIU_CONSENT_GRANTED == "Patient approved consent"
    assert C.LABEL_HIU_CONSENT_STATUS == "Consent status checked"
    assert C.LABEL_HIU_CONSENT_ARTEFACT == "Consent artefact loaded"
    assert C.LABEL_HIU_HI_REQUESTED == "Health info requested"
    assert C.LABEL_HIP_CONSENT_RECEIVED == "Consent notified to HIP"
    assert C.LABEL_HIP_ON_NOTIFY == "HIP notified"
    assert C.LABEL_HIP_HI_REQUESTED == "HI request received"
    assert C.LABEL_HIP_ON_REQUEST == "HIP acknowledged request"
    assert C.LABEL_HIP_DATA_PUSHED == "Data pushed"
    assert C.LABEL_HIP_NOTIFIED == "Transfer notified"
    assert C.LABEL_COMPLETED == "Health information received"

    assert C.FLOW_STEP_ORDER == {
        "HIU_CONSENT_INIT": 10,
        "HIU_CONSENT_GRANTED": 20,
        "HIU_CONSENT_STATUS": 30,
        "HIU_CONSENT_ARTEFACT": 40,
        "HIU_HI_REQUESTED": 50,
        "HIP_CONSENT_RECEIVED": 55,
        "HIP_ON_NOTIFY": 60,
        "HIP_HI_REQUESTED": 65,
        "HIP_ON_REQUEST": 70,
        "HIP_DATA_PUSHED": 80,
        "HIP_NOTIFIED": 90,
        "COMPLETED": 100,
    }
    assert C.FLOW_STEP_LABELS == {
        "HIU_CONSENT_INIT": "Requested to Patient",
        "HIU_CONSENT_GRANTED": "Patient approved consent",
        "HIU_CONSENT_STATUS": "Consent status checked",
        "HIU_CONSENT_ARTEFACT": "Consent artefact loaded",
        "HIU_HI_REQUESTED": "Health info requested",
        "HIP_CONSENT_RECEIVED": "Consent notified to HIP",
        "HIP_ON_NOTIFY": "HIP notified",
        "HIP_HI_REQUESTED": "HI request received",
        "HIP_ON_REQUEST": "HIP acknowledged request",
        "HIP_DATA_PUSHED": "Data pushed",
        "HIP_NOTIFIED": "Transfer notified",
        "COMPLETED": "Health information received",
    }
    assert C.PREFIX_HIP_CONSENT == "HIP_CONSENT:"
    assert C.PREFIX_HIP_CONSENT_PAT == "HIP_CONSENT_PAT:"
    assert C.PURPOSE_CODE_CAREMGT == "CAREMGT"
    assert C.PURPOSE_TEXT_CAREMGT == "Care Management"
    assert C.HI_TYPE_OP_CONSULTATION == "OPConsultation"
    assert C.HI_TYPE_PRESCRIPTION == "Prescription"
    assert C.HI_TYPE_DIAGNOSTIC_REPORT == "DiagnosticReport"
    assert C.HI_TYPE_DISCHARGE_SUMMARY == "DischargeSummary"
    assert C.HI_TYPE_IMMUNIZATION_RECORD == "ImmunizationRecord"
    assert C.HI_TYPE_HEALTH_DOCUMENT_RECORD == "HealthDocumentRecord"
    assert C.HI_TYPE_WELLNESS_RECORD == "WellnessRecord"
    assert C.HI_TYPE_INVOICE_RECORD == "InvoiceRecord"
    print("[PASS] Test 8: abdm_constants.py values match original literals byte-for-byte.")


def test_9_inbox_routes_work_when_demo_disabled():
    _reset_db()
    assert config.ENABLE_INBOX_ROUTES is True
    assert config.ENABLE_DEMO_ROUTES is False
    client = TestClient(app)

    assert client.get("/api/abdm/notifications/inbox").status_code == 200
    assert client.get("/inbox").status_code == 200
    assert client.get("/api/abdm/inbox").status_code == 200
    assert client.get("/hip-transfer").status_code == 200
    assert client.get("/api/abdm/hip-transfer").status_code == 200
    assert client.post("/api/abdm/inbox/clear").status_code == 200

    # Demo routes stay disabled (404) when ENABLE_DEMO_ROUTES=False
    orig_admin_pass = config.ADMIN_VIEWER_PASSWORD
    try:
        config.ADMIN_VIEWER_PASSWORD = "test-admin-secret"
        assert client.get("/dashboard", headers={"X-Admin-Token": "test-admin-secret"}).status_code == 404
    finally:
        config.ADMIN_VIEWER_PASSWORD = orig_admin_pass
    assert client.get("/callbacks").status_code == 404
    assert client.post("/simulate").status_code == 404
    print("[PASS] Test 9: Inbox & HIP-transfer routes work cleanly with ENABLE_DEMO_ROUTES=0 while demo routes stay off.")


def test_10_duplicate_hip_ack_and_orphan_merge():
    _reset_db()
    import httpx
    _seed_patient("108", "Hari Om", "hari@sbx")

    # 1. Create HIU row first (status=REQUESTED)
    store.save_consent_request(
        consent_request_id="cr-hari-1",
        patient_id="108",
        patient_abha_address="hari@sbx",
        hip_id=config.HIP_ID,
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )

    # 2. Out-of-order race: HIP notify arrives BEFORE HIU GRANTED stores artefact ID on cr-hari-1,
    #    with webhook-time ACK transiently failing (500) so Process later retries & recovers duplicate ACK.
    #    HIP and HIU rows MUST remain cleanly separated (Direction='HIP' vs Direction='HIU').
    err_500 = httpx.Response(500, json={"error": {"code": "ABDM-500", "message": "Gateway temporary error"}})
    client = TestClient(app)
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=err_500)):
        r_hip_notif = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-notify-hari-1"}, json={
            "notification": {
                "consentRequestId": "cr-hari-1",
                "consentId": "art-hari-1",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-hari-1",
                    "hip": {"id": config.HIP_ID},
                    "patient": {"id": "hari@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "108", "careContextReference": "CC-HARI-01"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r_hip_notif.status_code == 200, r_hip_notif.text
    # Now HIU GRANTED arrives with consentArtefactIds=['art-hari-1'] -> cr-hari-1 stays HIU, hip-art-hari-1 stays HIP
    store.update_consent_status("cr-hari-1", "GRANTED", ["art-hari-1"])
    with store.get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS cnt FROM abha_consent_requests")
        assert int(cur.fetchone()["cnt"]) == 2, "Expected separate HIU and HIP consent rows!"
    hiu_row = store.get_consent_request("cr-hari-1", direction_filter=("HIU", "BOTH"))
    hip_row = store.get_consent_request("hip-art-hari-1", direction_filter=("HIP",))
    assert hiu_row and hiu_row["direction"] == "HIU", hiu_row
    assert hip_row and hip_row["direction"] == "HIP", hip_row

    # Seed care context + record + inbound HI request so Process pushes data & flips HIU row action to VIEW
    store.save_care_context("108", "CC-HARI-01", "OPD Hari", "txn-cc-108", status="LINKED", hi_type="OPConsultation")
    store.save_health_record(
        record_id="REC-HARI-01",
        patient_id="108",
        hi_type="OPConsultation",
        record_date="2026-12-10",
        display="OPD Hari",
        data_json={
            "careContextReference": "CC-HARI-01",
            "clinicalData": {"doctor": "Dr. Hari", "diagnosis": "Routine Checkup"},
        },
    )
    import crypto_fidelius
    _hiu_priv, hiu_pub, hiu_nonce = crypto_fidelius.generate_keypair()
    hiu_km = crypto_fidelius.create_key_material(hiu_pub, hiu_nonce)
    tid = "txn-hari-01"
    routes_abdm._save_hiu_fidelius_keys(tid, "108", {"priv": _hiu_priv, "pub": hiu_pub, "nonce": hiu_nonce, "patientId": "108"})

    dup_resp_1 = httpx.Response(400, json={"error": {"code": "ABDM-1042", "message": "Duplicate consent notification response"}})
    dup_resp_2 = httpx.Response(400, json={"error": {"code": "ABDM-1043", "message": "Duplicate health information provider data flow response"}})
    ok_202 = httpx.Response(202, text="")

    client = TestClient(app)
    # Webhook ACK fails at HI request time (HTTP 500) -> step stays uncompleted so Process will run & hit duplicate recovery
    err_500 = httpx.Response(500, json={"error": {"code": "ABDM-500", "message": "Gateway temporary error"}})
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=err_500)):
        r_hireq = client.post("/api/v3/hip/health-information/request", headers={"request-id": "req-hi-hari-01"}, json={
            "requestId": "req-hi-hari-01",
            "hiRequest": {
                "transactionId": tid,
                "consent": {"id": "art-hari-1"},
                "dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push",
                "keyMaterial": hiu_km,
            },
        })
        assert r_hireq.status_code == 200, r_hireq.text

    # 3. Simulate Process on HIP row when ABDM rejects hip/on-notify & hip/on-request with "Duplicate ... response"
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(side_effect=[dup_resp_1, dup_resp_2, ok_202])):
        proc_res = asyncio.run(abdm_flows.run_hip_process_flow(
            consent_request_id="hip-art-hari-1",
            consent_id="art-hari-1",
            patient_id="108",
            transaction_id=tid,
            strict_gateway_ack=True,
        ))
    assert proc_res["success"] is True, proc_res
    assert proc_res["recordsPushed"] >= 1, proc_res
    assert proc_res["steps"][0]["status"] == "SKIPPED_ALREADY_ACKNOWLEDGED"
    assert proc_res["steps"][1]["status"] == "SKIPPED_ALREADY_ACKNOWLEDGED"

    inbox = client.get("/api/abdm/notifications/inbox").json()
    comp_ids = [x for x in inbox["completedRequests"] if x["id"] == "cr-hari-1"]
    assert len(comp_ids) == 1, inbox
    assert comp_ids[0]["direction"] == "HIU", comp_ids[0]
    assert comp_ids[0]["action"] == "VIEW", comp_ids[0]
    assert comp_ids[0]["flowStatus"] == "Health information received", comp_ids[0]
    hip_ids = [x for x in inbox["hipTransferRequests"] if x["id"] == "hip-art-hari-1"]
    assert len(hip_ids) == 1 and hip_ids[0]["isCompleted"], inbox["hipTransferRequests"]
    print("[PASS] Test 10: Prefixed HIP row + separate HIU row preserved, duplicate ABDM ACKs skipped idempotently, and VIEW button appeared on HIU row.")


def test_11_multi_consent_carecontext_isolation():
    """
    Regression for ABDM-7727 (Mismatch of careContextReference(s) with consent):
    - Patient 109 has two care contexts (CC-109-A and CC-109-B) and two separate consents.
    - Consent 1 (art-109-phr, self-requested) grants ONLY CC-109-A.
    - Consent 2 (art-109-hiu) arrives later and grants CC-109-B, overwriting HIP_CONSENT_PAT:109.
    - Even if HIP_CONSENT:art-109-phr is removed from abha_otp_sessions, CareContextsJson on abha_consent_requests
      and strict consentId-scoped lookup ensure Process pushes ONLY CC-109-A (never CC-109-B).
    - Also verifies attach_consent_transaction_id preserves HIU_HI_REQUESTED FlowStatus while linking TransactionId.
    """
    _reset_db()
    _seed_patient("109", "Indira Devi", "indira@sbx")
    store.save_care_context("109", "CC-109-A", "OPD A", "txn-cc-109a", status="LINKED", hi_type="OPConsultation")
    store.save_care_context("109", "CC-109-B", "OPD B", "txn-cc-109b", status="LINKED", hi_type="OPConsultation")
    store.save_health_record(
        record_id="REC-109-A", patient_id="109", hi_type="OPConsultation", record_date="2026-12-11",
        display="OPD A", data_json={"careContextReference": "CC-109-A", "clinicalData": {"doctor": "Dr. A"}},
    )
    store.save_health_record(
        record_id="REC-109-B", patient_id="109", hi_type="OPConsultation", record_date="2026-12-11",
        display="OPD B", data_json={"careContextReference": "CC-109-B", "clinicalData": {"doctor": "Dr. B"}},
    )

    import httpx
    import crypto_fidelius
    client = TestClient(app)
    ok_202 = httpx.Response(202, text="")
    _, hiu_pub1, hiu_nonce1 = crypto_fidelius.generate_keypair()
    km1 = crypto_fidelius.create_key_material(hiu_pub1, hiu_nonce1)
    _, hiu_pub2, hiu_nonce2 = crypto_fidelius.generate_keypair()
    km2 = crypto_fidelius.create_key_material(hiu_pub2, hiu_nonce2)

    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=ok_202)):
        # Consent 1: PHR App self-consent for CC-109-A ONLY
        r1 = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-notify-109-phr"}, json={
            "notification": {
                "consentId": "art-109-phr",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-109-phr",
                    "hip": {"id": config.HIP_ID},
                    "patient": {"id": "indira@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "109", "careContextReference": "CC-109-A"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r1.status_code == 200, r1.text
        r1_hi = client.post("/api/v3/hip/health-information/request", headers={"request-id": "req-109-phr"}, json={
            "requestId": "req-109-phr",
            "transactionId": "txn-109-phr",
            "hiRequest": {
                "consent": {"id": "art-109-phr"},
                "dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                "dataPushUrl": "https://mock-phr.abdm.gov.in/v0.5/health-information/transfer",
                "keyMaterial": km1,
            },
        })
        assert r1_hi.status_code == 200, r1_hi.text

        # Consent 2: HIU consent for CC-109-B arrives AFTER Consent 1 and overwrites HIP_CONSENT_PAT:109
        store.save_consent_request(
            "cr-109-hiu",
            "109",
            "indira@sbx",
            config.HIP_ID,
            {"code": "CAREMGT", "text": "Care Management"},
            ["OPConsultation"],
            "2026-01-01T00:00:00Z",
            "2026-12-31T00:00:00Z",
        )
        store.update_consent_status("cr-109-hiu", "GRANTED", ["art-109-hiu"])
        store.update_consent_flow_state("cr-109-hiu", "HIU_HI_REQUESTED", "Health info requested", transaction_id="")
        r2 = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-notify-109-hiu"}, json={
            "notification": {
                "consentRequestId": "cr-109-hiu",
                "consentId": "art-109-hiu",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-109-hiu",
                    "hip": {"id": config.HIP_ID},
                    "patient": {"id": "indira@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "109", "careContextReference": "CC-109-B"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r2.status_code == 200, r2.text
        r2_hi = client.post("/api/v3/hip/health-information/request", headers={"request-id": "req-109-hiu"}, json={
            "requestId": "req-109-hiu",
            "transactionId": "txn-109-hiu",
            "hiRequest": {
                "consent": {"id": "art-109-hiu"},
                "dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                "dataPushUrl": "http://localhost:8000/api/abdm/hiu/data/push",
                "keyMaterial": km2,
            },
        })
        assert r2_hi.status_code == 200, r2_hi.text

    # Delete HIP_CONSENT:art-109-phr from abha_otp_sessions to verify durable CareContextsJson fallback + zero cross-bleed
    with store.get_db_connection() as conn:
        conn.execute("DELETE FROM abha_otp_sessions WHERE SessionKey = %s", ("HIP_CONSENT:art-109-phr",))
        conn.commit()
    store.m1_otp_txns.pop("HIP_CONSENT:art-109-phr", None)

    captured_pushes: list[tuple[str, dict]] = []

    class _FakePushClient:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            return False
        async def post(self, url, json=None, **_kwargs):
            captured_pushes.append((url, json or {}))
            return httpx.Response(202, text="")

    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=ok_202)), \
         patch.object(routes_abdm, "build_httpx_client", lambda *_a, **_kw: _FakePushClient()):
        res_phr = client.post("/api/abdm/hip/flow/process", json={"consentRequestId": "hip-art-109-phr"}).json()

    assert res_phr["success"] is True, res_phr
    assert len(captured_pushes) == 1, captured_pushes
    push_url, push_body = captured_pushes[0]
    assert push_url == "https://mock-phr.abdm.gov.in/v0.5/health-information/transfer"
    pushed_refs = [e.get("careContextReference") for e in (push_body.get("entries") or [])]
    assert pushed_refs == ["CC-109-A"], f"Expected ONLY ['CC-109-A'], got {pushed_refs}"
    print("[PASS] Test 11: Multi-consent careContexts isolated cleanly (only CC-109-A pushed, zero ABDM-7727 cross-bleed).")


def test_12_webhook_ack_failure_timestamp_preservation_push_guards_and_legacy_both():
    """
    Verifies the remaining review defect fixes:
    1. Change 1 + Item 4: Malformed ABDM inbound webhooks STILL return 200 ACK (never 400 to ABDM),
       while manual/Postman calls without real IDs raise 400 instead of generating uuid4().
    2. Item 2: Real arrival timestamp in CompletedStepsJson is NEVER overwritten by later calls.
    3. Q3: When webhook-time ACK fails (500), step stays pending so Process retries and succeeds.
    4. Item 7 + Item 6/Q2: receive_data_push rejects empty/unknown transactionId (400/404, no patientId fallback),
       marks transfer FAILED (422) if 0 records stored, and never downgrades HIU COMPLETED row on HIP failure.
    5. Change 3: Legacy Direction='BOTH' row renders safely as HIU (VIEW when completed, never PROCESS).
    """
    _reset_db()
    import httpx
    _seed_patient("110", "Kavita Rao", "kavita@sbx")
    store.save_care_context("110", "CC-110-01", "OPD Kavita", "txn-cc-110", status="LINKED", hi_type="OPConsultation")
    store.save_health_record(
        record_id="REC-110-01", patient_id="110", hi_type="OPConsultation", record_date="2026-12-12",
        display="OPD Kavita", data_json={"careContextReference": "CC-110-01", "clinicalData": {"doctor": "Dr. Rao"}},
    )
    client = TestClient(app)

    # 1. Malformed ABDM webhooks return 200 ACK; manual Postman calls missing real IDs return 400
    r_bad_wb1 = client.post("/api/v3/consent/request/hip/notify", json={"notification": {}})
    assert r_bad_wb1.status_code == 200, r_bad_wb1.text
    r_bad_wb2 = client.post("/api/v3/hip/health-information/request", json={"hiRequest": {}})
    assert r_bad_wb2.status_code == 200, r_bad_wb2.text
    r_bad_manual1 = client.post("/api/abdm/hip/consent/on-notify", json={})
    assert r_bad_manual1.status_code == 400, r_bad_manual1.text
    r_bad_manual2 = client.post("/api/abdm/hip/health-information/on-request", json={})
    assert r_bad_manual2.status_code == 400, r_bad_manual2.text
    r_bad_manual3 = client.post("/api/abdm/hip/health-information/notify", json={})
    assert r_bad_manual3.status_code == 400, r_bad_manual3.text

    # 2. Item 2 & Q3: HIP notify arrives (timestamp T0 preserved), then HI request ACK fails at webhook (500) -> pending -> Process retries
    err_500 = httpx.Response(500, json={"error": {"message": "ABDM transient failure"}})
    ok_202 = httpx.Response(202, text="")
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=ok_202)):
        r_notif = client.post("/api/v3/consent/request/hip/notify", headers={"request-id": "req-110-n1"}, json={
            "notification": {
                "consentId": "art-110",
                "status": "GRANTED",
                "consentDetail": {
                    "consentId": "art-110",
                    "hip": {"id": config.HIP_ID},
                    "patient": {"id": "kavita@sbx"},
                    "hiTypes": ["OPConsultation"],
                    "careContexts": [{"patientReference": "110", "careContextReference": "CC-110-01"}],
                    "permission": {"dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"}},
                },
            }
        })
        assert r_notif.status_code == 200

    # Stamp a fixed past timestamp on HIP_ON_NOTIFY and verify later _merge_completed_steps / duplicate notify keeps it intact
    fixed_ts = "2026-01-01T01:02:03.000Z"
    store.update_consent_flow_state(
        "hip-art-110",
        "HIP_ON_NOTIFY",
        "HIP notified",
        step_record={"name": "HIP_ON_NOTIFY", "label": "HIP notified", "status": "COMPLETED", "timestamp": fixed_ts, "durationMs": 42},
        force=True,
    )
    # Overwrite timestamp explicitly to prove a second COMPLETED call preserves it
    with store.get_db_connection() as conn:
        import json as _json
        row = store.get_consent_request("hip-art-110", direction_filter=("HIP",))
        steps_mod = []
        for s in row["completedSteps"]:
            if s.get("name") == "HIP_ON_NOTIFY":
                s["timestamp"] = fixed_ts
                s["durationMs"] = 42
            steps_mod.append(s)
        conn.execute("UPDATE abha_consent_requests SET CompletedStepsJson = %s WHERE ConsentRequestId = %s", (_json.dumps(steps_mod), "hip-art-110"))
        conn.commit()
    store.update_consent_flow_state(
        "hip-art-110",
        "HIP_ON_NOTIFY",
        "HIP notified",
        step_record={"name": "HIP_ON_NOTIFY", "label": "HIP notified", "status": "COMPLETED", "timestamp": "2099-12-31T00:00:00.000Z", "durationMs": 999},
    )
    row_ts_check = store.get_consent_request("hip-art-110", direction_filter=("HIP",))
    on_notify_entry = [s for s in row_ts_check["completedSteps"] if s.get("name") == "HIP_ON_NOTIFY"][0]
    assert on_notify_entry["timestamp"] == fixed_ts, f"Timestamp was overwritten! {on_notify_entry}"

    import crypto_fidelius
    _, hiu_pub, hiu_nonce = crypto_fidelius.generate_keypair()
    hiu_km = crypto_fidelius.create_key_material(hiu_pub, hiu_nonce)
    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=err_500)):
        r_hi = client.post("/api/v3/hip/health-information/request", headers={"request-id": "req-110-hi"}, json={
            "requestId": "req-110-hi",
            "transactionId": "txn-110-hi",
            "hiRequest": {
                "consent": {"id": "art-110"},
                "dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                "dataPushUrl": "https://mock-remote.abdm.gov.in/data/push",
                "keyMaterial": hiu_km,
            },
        })
        assert r_hi.status_code == 200
    row_after_fail_ack = store.get_consent_request("hip-art-110", direction_filter=("HIP",))
    completed_names = {s["name"] for s in row_after_fail_ack["completedSteps"] if s.get("status") == "COMPLETED"}
    assert "HIP_ON_REQUEST" not in completed_names, f"Failed ACK should remain pending for Process retry: {completed_names}"

    # 3. Item 7 & Item 6/Q2: receive_data_push rejects empty/unknown transactionId and 0-record pushes (422)
    assert client.post("/api/abdm/hiu/data/push", json={"patientId": "110", "transactionId": "", "entries": []}).status_code == 400
    assert client.post("/api/abdm/hiu/data/push", json={"patientId": "110", "transactionId": "unknown-txn-110", "entries": []}).status_code == 404
    store.save_consent_request("cr-110-hiu", "110", "kavita@sbx", config.HIP_ID, {"code": "CAREMGT"}, ["OPConsultation"], "2026-01-01", "2026-12-31")
    store.update_consent_status("cr-110-hiu", "GRANTED", ["art-110-hiu"])
    store.save_health_information_transfer("txn-110-hiu", "req-110-hiu", "110", "art-110-hiu", "2026-01-01", "2026-12-31", status="REQUESTED", data_push_url="https://cb")
    r_empty_push = client.post("/api/abdm/hiu/data/push", json={"patientId": "110", "transactionId": "txn-110-hiu", "entries": []})
    assert r_empty_push.status_code == 422, r_empty_push.text
    assert store.get_consent_request("cr-110-hiu")["flowStatus"].startswith("FAILED"), store.get_consent_request("cr-110-hiu")

    # 4. Change 3: Legacy Direction='BOTH' row treated safely as HIU in inbox
    store.save_consent_request("cr-legacy-both", "110", "kavita@sbx", config.HIP_ID, {"code": "CAREMGT"}, ["OPConsultation"], "2026-01-01", "2026-12-31")
    with store.get_db_connection() as conn:
        conn.execute("UPDATE abha_consent_requests SET Direction = 'BOTH', Status = 'GRANTED', FlowStep = 'COMPLETED', FlowStatus = 'Health information received' WHERE ConsentRequestId = %s", ("cr-legacy-both",))
        conn.commit()
    inbox_both = client.get("/api/abdm/notifications/inbox").json()
    legacy_items = [x for x in inbox_both["completedRequests"] if x["id"] == "cr-legacy-both"]
    assert len(legacy_items) == 1 and legacy_items[0]["direction"] == "HIU" and legacy_items[0]["action"] == "VIEW", legacy_items
    assert not any(x["id"] == "cr-legacy-both" for x in inbox_both["hipTransferRequests"])
    print("[PASS] Test 12: Malformed webhook ACKs, timestamp preservation, ACK-failure retry, strict push checks, and BOTH->HIU safety passed.")


def test_13_fhir_readable_formatter_and_view_modal():
    """
    Verifies server-side FHIR R4 -> doctor-friendly `readable` formatter (additive on /patients/records)
    on both fhir_builder.py DocumentBundles and external HIP bundles with missing sections.
    """
    from fhir_builder import build_abdm_fhir_bundle
    from fhir_readable import format_fhir_record_readable, build_patient_summary

    bundle_opd = build_abdm_fhir_bundle(
        patient_id="111",
        care_context_ref="OPD-2026-111",
        hi_type="OPConsultation",
        title="OPD Consultation - Dr. Ananya Sen",
        clinical_content={
            "doctor": "Dr. Ananya Sen",
            "facility": "Apex Care Hospital",
            "vitals": {"BP": "120/80 mmHg", "Temp": "99.4 F", "SpO2": "98%"},
            "diagnosis": "Acute Upper Respiratory Infection",
            "medications": [
                {"drug": "Azithromycin 500mg", "dose": "500 mg", "frequency": "Once daily", "duration": "3 days"}
            ],
            "notes": "Warm saline gargles; review after 3 days",
        },
        patient_info={"name": "Rohan Kumar", "abhaAddress": "rohan@sbx", "abhaNumber": "91-1111-2222-3333", "gender": "M", "dob": "1995-05-10"},
        record_date="2026-12-12T10:30:00Z",
    )
    # Inject rich external-HIP resources (Diagnosis Condition, AllergyIntolerance, Procedure, Lab Observation, CarePlan, Immunization)
    bundle_opd["entry"].extend([
        {
            "fullUrl": "urn:uuid:cond-dx-1",
            "resource": {
                "resourceType": "Condition",
                "category": [{"coding": [{"code": "encounter-diagnosis"}]}],
                "code": {"text": "Acute Upper Respiratory Infection"},
            },
        },
        {
            "fullUrl": "urn:uuid:alg-1",
            "resource": {
                "resourceType": "AllergyIntolerance",
                "code": {"text": "Penicillin"},
                "criticality": "high",
                "reaction": [{"manifestation": [{"text": "Rash"}]}],
            },
        },
        {
            "fullUrl": "urn:uuid:proc-1",
            "resource": {"resourceType": "Procedure", "code": {"text": "Nebulization"}, "performedDateTime": "2026-12-12T10:30:00Z"},
        },
        {
            "fullUrl": "urn:uuid:lab-crp-1",
            "resource": {
                "resourceType": "Observation",
                "category": [{"coding": [{"code": "laboratory"}]}],
                "code": {"text": "CRP (Quantitative)"},
                "valueQuantity": {"value": 18.5, "unit": "mg/L"},
                "referenceRange": [{"text": "< 5.0 mg/L"}],
                "interpretation": [{"coding": [{"code": "H", "display": "High"}]}],
            },
        },
        {
            "fullUrl": "urn:uuid:custom-imm-1",
            "resource": {
                "resourceType": "Immunization",
                "id": "imm-1",
                "status": "completed",
                "vaccineCode": {"text": "Influenza Vaccine"},
                "occurrenceDateTime": "2026-12-12T10:30:00Z",
            },
        },
    ])
    rec_1 = {
        "recordId": "REC-111",
        "title": "OPD Consultation - Dr. Ananya Sen",
        "hiType": "OPConsultation",
        "date": "2026-12-12T10:30:00Z",
        "careContextReference": "OPD-2026-111",
        "privateKey": "SHOULD_NEVER_APPEAR",
        "fhirBundle": bundle_opd,
    }
    rd1 = format_fhir_record_readable(rec_1)
    assert rd1["hiTypeDisplay"] == "OP Consultation", rd1
    assert rd1["dateDisplay"] == "12-Dec-2026", rd1["dateDisplay"]
    assert rd1["patient"]["name"] == "Rohan Kumar", rd1["patient"]
    assert rd1["patient"]["abhaAddress"] == "rohan@sbx", rd1["patient"]
    assert "Male" in rd1["patient"]["ageGender"], rd1["patient"]
    assert "Acute Upper Respiratory Infection" in rd1["sections"]["diagnosis"], rd1["sections"]
    assert len(rd1["sections"]["vitals"]) == 3, rd1["sections"]["vitals"]
    assert any("Penicillin" in a for a in rd1["sections"]["allergies"]), rd1["sections"]
    assert any("Nebulization" in p for p in rd1["sections"]["procedures"]), rd1["sections"]
    assert any(m["drug"] == "Azithromycin 500mg" and m["dose"] == "500 mg" for m in rd1["medications"]), rd1["medications"]
    assert any(l["test"] == "CRP (Quantitative)" and l["abnormalFlag"] == "High" for l in rd1["labs"]), rd1["labs"]
    assert any(o["resourceType"] == "Immunization" for o in rd1["otherResources"]), rd1["otherResources"]
    assert "SHOULD_NEVER_APPEAR" not in str(rd1)
    assert "undefined" not in str(rd1).lower()

    # External HIP minimal bundle with missing sections -> clean omission, no 'null'/'undefined'
    ext_minimal_bundle = {
        "resourceType": "Bundle",
        "type": "document",
        "timestamp": "2026-12-11T19:00:00Z",  # 12-Dec-2026 in IST (+05:30)!
        "entry": [
            {"resource": {"resourceType": "Composition", "title": "External Lab Summary", "date": "2026-12-11T19:00:00Z"}},
            {"resource": {"resourceType": "Observation", "code": {"text": "Hemoglobin"}, "valueQuantity": {"value": 10.2, "unit": "g/dL"}, "interpretation": [{"coding": [{"code": "L"}]}]}},
        ],
    }
    rd2 = format_fhir_record_readable({"recordId": "EXT-1", "hiType": "DiagnosticReport", "fhirBundle": ext_minimal_bundle})
    assert rd2["dateDisplay"] == "12-Dec-2026", f"IST conversion expected 12-Dec-2026, got {rd2['dateDisplay']}"
    assert rd2["sections"] == {}, f"Missing sections should be omitted cleanly, got {rd2['sections']}"
    assert rd2["medications"] == []
    assert len(rd2["labs"]) == 1 and rd2["labs"][0]["abnormalFlag"] == "Low", rd2["labs"]
    summary = build_patient_summary([{"readable": rd1}, {"readable": rd2}])
    assert summary["name"] == "Rohan Kumar" and summary["abhaAddress"] == "rohan@sbx"
    print("[PASS] Test 13: Server-side FHIR readable formatter + IST dd-MMM-yyyy + missing sections + unknown resource pairs passed.")


def test_14_role_isolation_no_cross_role_fallback():
    """
    Risk 2 regression:
    - HIU flows (run_hiu_auto_flow, _run_hiu_auto_flow_inner, run_hiu_view_flow) never fall back to an HIP row.
    - HIP flow (run_hip_process_flow) never falls back to an HIU row.
    """
    _reset_db()
    _seed_patient("112", "Lakshmi Nair", "lakshmi@sbx")
    client = TestClient(app)

    # Seed ONLY an HIP row for patient 112
    store.upsert_hip_consent_row(
        consent_id="art-risk2-hip",
        patient_id="112",
        patient_abha_address="lakshmi@sbx",
        hip_id=config.HIP_ID,
    )
    for lk in ("hip-art-risk2-hip", "art-risk2-hip", "112"):
        r = client.post("/api/abdm/hiu/flow/auto", json={"consentRequestId": lk})
        assert r.status_code == 404, f"Expected 404 for HIU auto on HIP row ({lk}), got {r.status_code}: {r.text}"
    rv = client.post("/api/abdm/hiu/flow/view", json={"consentRequestId": "hip-art-risk2-hip"})
    assert rv.status_code == 404, f"Expected 404 for HIU view on HIP consentId, got {rv.status_code}: {rv.text}"

    # Seed ONLY an HIU row for patient 112b and verify HIP Process refuses with 404
    _seed_patient("112b", "Mohan Das", "mohan@sbx")
    store.save_consent_request(
        consent_request_id="cr-risk2-hiu",
        patient_id="112b",
        patient_abha_address="mohan@sbx",
        hip_id=config.HIP_ID,
        purpose={"code": "CAREMGT", "text": "Care Management"},
        hi_types=["OPConsultation"],
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
    )
    rp = client.post("/api/abdm/hip/flow/process", json={"consentRequestId": "cr-risk2-hiu"})
    assert rp.status_code == 404, f"Expected 404 for HIP process on HIU row, got {rp.status_code}: {rp.text}"
    print("[PASS] Test 14: Risk 2 role isolation verified (HIU and HIP flows never cross-fallback to wrong role).")


def test_15_rekey_collision_merge_and_periodic_sweep():
    """
    Risk 3 + Periodic Sweep regression on abdm_test:
      (a) HIP request arrives FIRST (creating row under abdm_tid), HIU on-request callback arrives SECOND -> merges without PK collision or data loss, keys + decrypt succeed.
      (b) HIU on-request callback arrives FIRST (normal order).
      (c) Same on-request callback delivered twice (idempotent).
      (d) Two requests for the SAME patient never cross-link (rows + Fidelius keys stay strictly isolated).
      (e) Periodic HIU sweep config default (120s) + periodic tick respects DB lock.
    """
    import json as _json
    import crypto_fidelius

    _reset_db()
    routes_abdm._hiu_fidelius_keys.clear()
    _seed_patient("113", "Vikramaditya Rao", "vikram@sbx")
    client = TestClient(app)

    def _encrypt_sample_push(hiu_pub: str, hiu_nonce: str, txn_id: str, cc_ref: str, diagnosis: str) -> dict:
        hip_priv, hip_pub, hip_nonce = crypto_fidelius.generate_keypair()
        km = crypto_fidelius.create_key_material(hip_pub, hip_nonce)
        bundle = {"resourceType": "Bundle", "type": "document", "diagnosis": diagnosis}
        enc_res = crypto_fidelius.encrypt_health_data(
            json.dumps(bundle),
            sender_priv_b64=hip_priv,
            sender_nonce_b64=hip_nonce,
            receiver_pub_b64=hiu_pub,
            receiver_nonce_b64=hiu_nonce,
        )
        enc_b64, checksum = enc_res if isinstance(enc_res, tuple) else (enc_res, "")
        return {
            "pageNumber": 0,
            "pageCount": 1,
            "transactionId": txn_id,
            "patientId": "113",
            "entries": [{"content": enc_b64, "checksum": checksum, "media": "application/fhir+json", "careContextReference": cc_ref}],
            "keyMaterial": km,
        }

    # --- (a) HIP request arrives FIRST under abdm_tid, HIU on-request callback arrives SECOND ---
    store.save_consent_request(
        "cr-113-a", "113", "vikram@sbx", config.HIP_ID,
        {"code": "CAREMGT", "text": "Care Management"}, ["OPConsultation"],
        "2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z",
        abdm_request_id="req-113-a",
    )
    store.update_consent_status("cr-113-a", "GRANTED", ["art-113-a"])
    priv_a, pub_a, nonce_a = crypto_fidelius.generate_keypair()
    routes_abdm._save_hiu_fidelius_keys("req-113-a", "113", {"priv": priv_a, "pub": pub_a, "nonce": nonce_a, "patientId": "113"})
    store.save_health_information_transfer(
        transaction_id="req-113-a",
        request_id="req-113-a",
        patient_id="113",
        consent_artefact_id="art-113-a",
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
        status="REQUESTED",
        data_push_url="https://hiu.example/push-a",
    )

    # Now HIP request arrives FIRST under real abdm_tid_a BEFORE HIU on-request rekeys!
    # Also simulate minimal/partial fields + pub/nonce-only key overwrite on abdm_tid_a.
    store.save_health_information_transfer(
        transaction_id="abdm-tid-113-a",
        request_id="",
        patient_id="",
        consent_artefact_id="",
        date_from="",
        date_to="",
        status="REQUESTED",
        data_push_url="https://hip-or-ext.example/push-a",
    )
    routes_abdm._save_hiu_fidelius_keys("abdm-tid-113-a", "113", {"pub": pub_a, "nonce": nonce_a, "patientId": "113"})

    # Now HIU on-request callback arrives SECOND
    r_cb_a = client.post("/api/v3/hiu/health-information/on-request", json={
        "response": {"requestId": "req-113-a"},
        "hiRequest": {"transactionId": "abdm-tid-113-a", "sessionStatus": "ACKNOWLEDGED"},
    })
    assert r_cb_a.status_code == 200, r_cb_a.text

    with store.get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM abha_health_information_transfers WHERE TransactionId IN (%s, %s)",
            ("req-113-a", "abdm-tid-113-a"),
        )
        rows_a = cur.fetchall()
        assert len(rows_a) == 1, f"Expected 1 merged transfer row, got {rows_a}"
        assert rows_a[0]["TransactionId"] == "abdm-tid-113-a"
        assert rows_a[0]["RequestId"] == "req-113-a", rows_a[0]
        assert rows_a[0]["PatientId"] == "113", rows_a[0]
        assert rows_a[0]["ConsentArtefactId"] == "art-113-a", rows_a[0]
        assert rows_a[0]["DataPushUrl"] == "https://hip-or-ext.example/push-a", rows_a[0]

    crow_a = store.get_consent_request("cr-113-a", direction_filter=("HIU",))
    assert crow_a["transactionId"] == "abdm-tid-113-a", crow_a
    res_keys_a = routes_abdm._resolve_hiu_fidelius_keys("abdm-tid-113-a", "113")
    assert res_keys_a and res_keys_a.get("priv") == priv_a, res_keys_a

    # --- (b) Normal order (HIU callback FIRST) + (c) Duplicate callback + (d) Second consent on SAME patient ---
    store.save_consent_request(
        "cr-113-b", "113", "vikram@sbx", config.HIP_ID,
        {"code": "CAREMGT", "text": "Care Management"}, ["Prescription"],
        "2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z",
        abdm_request_id="req-113-b",
    )
    store.update_consent_status("cr-113-b", "GRANTED", ["art-113-b"])
    priv_b, pub_b, nonce_b = crypto_fidelius.generate_keypair()
    routes_abdm._save_hiu_fidelius_keys("req-113-b", "113", {"priv": priv_b, "pub": pub_b, "nonce": nonce_b, "patientId": "113"})
    store.save_health_information_transfer(
        transaction_id="req-113-b",
        request_id="req-113-b",
        patient_id="113",
        consent_artefact_id="art-113-b",
        date_from="2026-01-01T00:00:00Z",
        date_to="2026-12-31T00:00:00Z",
        status="REQUESTED",
        data_push_url="https://hiu.example/push-b",
    )
    # Normal order rekey
    r_cb_b1 = client.post("/api/v3/hiu/health-information/on-request", json={
        "response": {"requestId": "req-113-b"},
        "hiRequest": {"transactionId": "abdm-tid-113-b", "sessionStatus": "ACKNOWLEDGED"},
    })
    assert r_cb_b1.status_code == 200
    # (c) Duplicate callback delivered twice
    r_cb_b2 = client.post("/api/v3/hiu/health-information/on-request", json={
        "response": {"requestId": "req-113-b"},
        "hiRequest": {"transactionId": "abdm-tid-113-b", "sessionStatus": "ACKNOWLEDGED"},
    })
    assert r_cb_b2.status_code == 200

    with store.get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS cnt FROM abha_health_information_transfers WHERE TransactionId IN (%s, %s)", ("req-113-b", "abdm-tid-113-b"))
        assert cur.fetchone()["cnt"] == 1

    # (d) Confirm NO cross-linking on same patient 113 and BOTH transactions decrypt cleanly with their own keys!
    crow_a_after = store.get_consent_request("cr-113-a", direction_filter=("HIU",))
    crow_b_after = store.get_consent_request("cr-113-b", direction_filter=("HIU",))
    assert crow_a_after["transactionId"] == "abdm-tid-113-a", crow_a_after
    assert crow_b_after["transactionId"] == "abdm-tid-113-b", crow_b_after
    assert routes_abdm._resolve_hiu_fidelius_keys("abdm-tid-113-a", "113")["priv"] == priv_a
    assert routes_abdm._resolve_hiu_fidelius_keys("abdm-tid-113-b", "113")["priv"] == priv_b

    push_a = client.post("/api/abdm/hiu/data/push", json=_encrypt_sample_push(pub_a, nonce_a, "abdm-tid-113-a", "CC-113-A", "Flu A"))
    assert push_a.status_code == 200, push_a.text
    push_b = client.post("/api/abdm/hiu/data/push", json=_encrypt_sample_push(pub_b, nonce_b, "abdm-tid-113-b", "CC-113-B", "Rx B"))
    assert push_b.status_code == 200, push_b.text
    recs_a = store.get_health_records("113", transaction_id="abdm-tid-113-a")
    recs_b = store.get_health_records("113", transaction_id="abdm-tid-113-b")
    assert len(recs_a) == 1 and "Flu A" in _json.dumps(recs_a[0]), recs_a
    assert len(recs_b) == 1 and "Rx B" in _json.dumps(recs_b[0]), recs_b

    # --- (e) Periodic sweep config + tick respects DB lock ---
    assert config.ABDM_HIU_SWEEP_INTERVAL_SECONDS == 120
    store.save_consent_request(
        "cr-113-sweep", "113", "vikram@sbx", config.HIP_ID,
        {"code": "CAREMGT", "text": "Care Management"}, ["OPConsultation"],
        "2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-113-sweep", "GRANTED", ["art-113-sweep"])
    assert store.claim_consent_flow_lock("cr-113-sweep", "other-worker", stale_after_sec=120) is True

    async def _run_one_periodic_tick():
        with patch.object(abdm_flows, "run_hiu_auto_flow", AsyncMock(return_value={"success": True})) as mock_auto:
            task = asyncio.create_task(abdm_flows.run_periodic_hiu_sweep(interval_sec=60))
            await asyncio.sleep(0.15)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            # Because other-worker holds the DB lock on cr-113-sweep, periodic sweep must NOT enqueue it!
            assert mock_auto.call_count == 0, f"Sweep should skip locked rows, called {mock_auto.call_count} times"

    asyncio.run(_run_one_periodic_tick())
    store.release_consent_flow_lock("cr-113-sweep", "other-worker")
    print("[PASS] Test 15: Risk 3 collision-safe transactional rekey (a/b/c/d) + periodic HIU sweep verified cleanly.")


def test_16_concurrent_barrier_rekey_race_20x():
    """
    Runs 20 synchronized two-thread barrier races between:
      - Thread A: POST /api/v3/hip/health-information/request
      - Thread B: POST /api/v3/hiu/health-information/on-request
    plus deterministic PyMySQL 1213 deadlock retry & error-escalation verification.
    """
    import logging
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import httpx
    import crypto_fidelius

    _reset_db()
    routes_abdm._hiu_fidelius_keys.clear()
    _seed_patient("114", "Suresh Menon", "suresh@sbx")
    ok_202 = httpx.Response(202, text="")

    client_a = TestClient(app)
    client_b = TestClient(app)
    client_push = TestClient(app)

    with patch.object(routes_abdm, "abdm_http_request", AsyncMock(return_value=ok_202)):
        for i in range(20):
            crid = f"cr-bar-{i}"
            art = f"art-bar-{i:04d}"
            req_id = f"req-bar-{i}"
            abdm_tid = f"abdm-bar-{i}"

            store.save_consent_request(
                crid, "114", "suresh@sbx", config.HIP_ID,
                {"code": "CAREMGT", "text": "Care Management"}, ["OPConsultation"],
                "2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z",
                abdm_request_id=req_id,
            )
            store.update_consent_status(crid, "GRANTED", [art])
            store.upsert_hip_consent_row(consent_id=art, consent_request_id=crid, patient_id="114", patient_abha_address="suresh@sbx", hip_id=config.HIP_ID)

            hiu_priv, hiu_pub, hiu_nonce = crypto_fidelius.generate_keypair()
            routes_abdm._save_hiu_fidelius_keys(req_id, "114", {"priv": hiu_priv, "pub": hiu_pub, "nonce": hiu_nonce, "patientId": "114"})
            store.save_health_information_transfer(
                transaction_id=req_id,
                request_id=req_id,
                patient_id="114",
                consent_artefact_id=art,
                date_from="2026-01-01T00:00:00Z",
                date_to="2026-12-31T00:00:00Z",
                status="REQUESTED",
                data_push_url="https://hiu.example/push",
            )
            km_hiu = crypto_fidelius.create_key_material(hiu_pub, hiu_nonce)
            barrier = threading.Barrier(2)

            def _call_hip():
                barrier.wait(timeout=5)
                return client_a.post(
                    "/api/v3/hip/health-information/request",
                    headers={"request-id": f"req-hip-bar-{i}"},
                    json={
                        "requestId": f"req-hip-bar-{i}",
                        "hiRequest": {
                            "transactionId": abdm_tid,
                            "consent": {"id": art},
                            "dateRange": {"from": "2026-01-01T00:00:00Z", "to": "2026-12-31T00:00:00Z"},
                            "dataPushUrl": "https://ext-bar.example/push",
                            "keyMaterial": km_hiu,
                        },
                    },
                )

            def _call_hiu_on_req():
                barrier.wait(timeout=5)
                return client_b.post(
                    "/api/v3/hiu/health-information/on-request",
                    json={
                        "response": {"requestId": req_id},
                        "hiRequest": {"transactionId": abdm_tid, "sessionStatus": "ACKNOWLEDGED"},
                    },
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(_call_hip)
                fb = pool.submit(_call_hiu_on_req)
                ra = fa.result(timeout=15)
                rb = fb.result(timeout=15)

            assert ra.status_code == 200, f"Iter {i} HIP error: {ra.text}"
            assert rb.status_code == 200, f"Iter {i} HIU error: {rb.text}"

            with store.get_db_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT * FROM abha_health_information_transfers WHERE TransactionId IN (%s, %s)",
                    (req_id, abdm_tid),
                )
                rows = cur.fetchall()
                assert len(rows) == 1, f"Iter {i}: Expected 1 transfer row, got {rows}"
                assert rows[0]["TransactionId"] == abdm_tid, rows[0]
                assert rows[0]["PatientId"] == "114", rows[0]
                assert rows[0]["ConsentArtefactId"] == art, rows[0]
                assert rows[0]["DataPushUrl"], rows[0]

            crow = store.get_consent_request(crid, direction_filter=("HIU",))
            assert crow["transactionId"] == abdm_tid, f"Iter {i}: {crow}"
            resolved_k = routes_abdm._resolve_hiu_fidelius_keys(abdm_tid, "114")
            assert resolved_k and resolved_k.get("priv") == hiu_priv, f"Iter {i}: lost priv key"

            # Encrypt and push sample payload on final iteration (and first/tenth) to confirm full decrypt path
            if i in (0, 9, 19):
                hip_priv, hip_pub, hip_nonce = crypto_fidelius.generate_keypair()
                hip_km = crypto_fidelius.create_key_material(hip_pub, hip_nonce)
                enc_b64, csum = crypto_fidelius.encrypt_health_data(
                    json.dumps({"resourceType": "Bundle", "type": "document", "diagnosis": f"BarrierDiag-{i}"}),
                    sender_priv_b64=hip_priv,
                    sender_nonce_b64=hip_nonce,
                    receiver_pub_b64=hiu_pub,
                    receiver_nonce_b64=hiu_nonce,
                )
                rpush = client_push.post("/api/abdm/hiu/data/push", json={
                    "pageNumber": 0,
                    "pageCount": 1,
                    "transactionId": abdm_tid,
                    "patientId": "114",
                    "entries": [{"content": enc_b64, "checksum": csum, "media": "application/fhir+json", "careContextReference": f"CC-BAR-{i}"}],
                    "keyMaterial": hip_km,
                })
                assert rpush.status_code == 200, f"Iter {i} push failed: {rpush.text}"
                recs = store.get_health_records("114", transaction_id=abdm_tid)
                assert len(recs) == 1 and f"BarrierDiag-{i}" in json.dumps(recs[0]), recs

    # Verify deadlock (1213) retries up to 3 attempts, warning on retries and logging ERROR only on final failure
    class _ListHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []
        def emit(self, record):
            self.records.append(record)

    store.save_health_information_transfer("req-dl-1", "req-dl-1", "114", "art-dl-1", "2026-01-01", "2026-12-31", data_push_url="https://hiu.example/dl")
    orig_get_conn = store.get_db_connection
    dl_calls = {"n": 0}

    def _deadlock_twice_then_ok():
        dl_calls["n"] += 1
        if dl_calls["n"] <= 2:
            raise pymysql.err.OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")
        return orig_get_conn()

    handler = _ListHandler()
    store.log.addHandler(handler)
    try:
        with patch.object(store, "get_db_connection", side_effect=_deadlock_twice_then_ok):
            res_dl_ok = store.rekey_health_information_transfer("req-dl-1", "abdm-dl-1")
        assert res_dl_ok and res_dl_ok["transactionId"] == "abdm-dl-1", res_dl_ok
        err_logs_1 = [r for r in handler.records if r.levelno >= logging.ERROR]
        warn_logs_1 = [r for r in handler.records if r.levelno == logging.WARNING and "Deadlock/lock-wait" in r.getMessage()]
        assert len(err_logs_1) == 0, f"Unexpected ERROR during retried deadlock recovery: {[r.getMessage() for r in err_logs_1]}"
        assert len(warn_logs_1) == 2, warn_logs_1

        handler.records.clear()
        with patch.object(store, "get_db_connection", side_effect=pymysql.err.OperationalError(1213, "Deadlock found")):
            res_dl_fail = store.rekey_health_information_transfer("abdm-dl-1", "abdm-dl-2")
        assert res_dl_fail is None
        err_logs_2 = [r for r in handler.records if r.levelno >= logging.ERROR]
        assert len(err_logs_2) == 1 and "abdm-dl-1" in err_logs_2[0].getMessage() and "abdm-dl-2" in err_logs_2[0].getMessage()
    finally:
        store.log.removeHandler(handler)

    print("[PASS] Test 16: 20x barrier race + 1213 deadlock retry (3 attempts, error only on final failure) passed.")


def test_17_sweep_min_age_and_max_attempts():
    """
    Periodic sweep hardening:
      - Respects minimum row age (ABDM_HIU_SWEEP_MIN_AGE_SECONDS=60 default) so fresh callbacks are untouched.
      - Tracks SweepAttempts up to configurable max (ABDM_HIU_SWEEP_MAX_ATTEMPTS=5 default).
      - Once attempts reach max, marks the row FAILED (SWEEP_EXHAUSTED / SWEEP_MAX_ATTEMPTS_EXCEEDED) and stops retrying.
    """
    from datetime import datetime, timedelta, timezone

    _reset_db()
    _seed_patient("115", "Deepak Verma", "deepak@sbx")
    assert config.ABDM_HIU_SWEEP_MIN_AGE_SECONDS == 60
    assert config.ABDM_HIU_SWEEP_MAX_ATTEMPTS == 5

    # 1. Fresh row (< 60s old) must NOT be picked up by periodic sweep
    store.save_consent_request(
        "cr-sweep-fresh", "115", "deepak@sbx", config.HIP_ID,
        {"code": "CAREMGT", "text": "Care Management"}, ["OPConsultation"],
        "2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-sweep-fresh", "GRANTED", ["art-sweep-fresh"])

    # 2. Aged row (> 60s old) IS picked up, increments attempts up to max=2, then marks FAILED on attempt 3
    store.save_consent_request(
        "cr-sweep-aged", "115", "deepak@sbx", config.HIP_ID,
        {"code": "CAREMGT", "text": "Care Management"}, ["OPConsultation"],
        "2026-01-01T00:00:00Z", "2026-12-31T00:00:00Z",
    )
    store.update_consent_status("cr-sweep-aged", "GRANTED", ["art-sweep-aged"])
    aged_ts = (datetime.now(timezone.utc) - timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    with store.get_db_connection() as conn:
        conn.execute(
            "UPDATE abha_consent_requests SET StatusUpdatedAt = %s, UpdatedDate = %s WHERE ConsentRequestId = %s",
            (aged_ts, aged_ts, "cr-sweep-aged"),
        )
        conn.commit()

    async def _exercise_sweeps():
        with patch.object(abdm_flows, "run_hiu_auto_flow", AsyncMock(return_value={"success": False})) as mock_auto:
            s1 = await abdm_flows.resume_stale_hiu_flows(min_age_sec=60, max_attempts=2, track_attempts=True)
            if abdm_flows._background_tasks:
                await asyncio.gather(*list(abdm_flows._background_tasks))
            assert "cr-sweep-fresh" not in s1["resumed"] and "cr-sweep-fresh" not in s1["exhausted"], s1
            assert s1["resumed"] == ["cr-sweep-aged"], s1
            assert mock_auto.call_count == 1

            s2 = await abdm_flows.resume_stale_hiu_flows(min_age_sec=60, max_attempts=2, track_attempts=True)
            if abdm_flows._background_tasks:
                await asyncio.gather(*list(abdm_flows._background_tasks))
            assert s2["resumed"] == ["cr-sweep-aged"], s2
            assert mock_auto.call_count == 2

            # Attempt 3 exceeds max_attempts=2 -> marked FAILED, NOT resumed
            s3 = await abdm_flows.resume_stale_hiu_flows(min_age_sec=60, max_attempts=2, track_attempts=True)
            assert s3["resumed"] == [], s3
            assert s3["exhausted"] == ["cr-sweep-aged"], s3
            assert mock_auto.call_count == 2

            # Attempt 4 sees Status='FAILED' so list_stale_hiu_consent_requests skips it completely
            s4 = await abdm_flows.resume_stale_hiu_flows(min_age_sec=60, max_attempts=2, track_attempts=True)
            assert s4["checked"] == 0 and s4["resumed"] == [] and s4["exhausted"] == [], s4

    asyncio.run(_exercise_sweeps())

    with store.get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT Status, FlowStep, FlowStatus, ErrorCode, ErrorMessage, SweepAttempts FROM abha_consent_requests WHERE ConsentRequestId = %s", ("cr-sweep-aged",))
        r_aged = cur.fetchone()
    assert r_aged["Status"] == "FAILED", r_aged
    assert r_aged["FlowStep"] == "FAILED:SWEEP_EXHAUSTED", r_aged
    assert r_aged["ErrorCode"] == "SWEEP_MAX_ATTEMPTS_EXCEEDED", r_aged
    assert "exceeding maximum 2" in (r_aged["ErrorMessage"] or ""), r_aged
    assert int(r_aged["SweepAttempts"] or 0) == 2, r_aged
    print("[PASS] Test 17: Sweep minimum age (60s), attempt counter, and max-attempt FAILED termination passed.")


if __name__ == "__main__":
    test_13_fhir_readable_formatter_and_view_modal()
    try:
        test_1_regression_two_patients_isolated_callback()
        test_2_monotonic_no_rewind_and_patient_decisions()
        test_3_hiu_auto_flow_retries_fallback_and_4xx_stop()
        test_4_hip_inbound_process_resume_double_click_and_view()
        test_5_worker_lock_gc_startup_sweep_and_hiu_notify_route()
        test_6_two_thread_mysql_lock_refresh_stale_and_sweep_filter()
        test_7_crypto_debug_uses_cm_id()
        test_8_abdm_constants_byte_for_byte()
        test_9_inbox_routes_work_when_demo_disabled()
        test_10_duplicate_hip_ack_and_orphan_merge()
        test_11_multi_consent_carecontext_isolation()
        test_12_webhook_ack_failure_timestamp_preservation_push_guards_and_legacy_both()
        test_14_role_isolation_no_cross_role_fallback()
        test_15_rekey_collision_merge_and_periodic_sweep()
        test_16_concurrent_barrier_rekey_race_20x()
        test_17_sweep_min_age_and_max_attempts()
        print("\nALL_MYSQL_FLOW_LIFECYCLE_TESTS_PASSED")
    finally:
        _drop_test_db()
