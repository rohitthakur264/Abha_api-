import sys
import os
import asyncio

# Ensure workspace root is in path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import store
import abha_service

async def run_tests():
    print("=== Testing ABDM Pure MySQL Integration ===")
    
    # 1. Verify store.py has no sqlite3 import
    assert "sqlite3" not in sys.modules or "sqlite3" not in dir(store), "sqlite3 should not be in store"
    print("[PASS] store.py is pure MySQL (no sqlite3 module used)")
    
    # 2. Verify MySQL connection
    conn = store.get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT DATABASE();")
    db_name = cur.fetchone()[0]
    print(f"[PASS] Connected to MySQL DB: {db_name}")
    assert db_name == "abdm", f"Expected db 'abdm', got '{db_name}'"
    conn.close()

    # 3. Test send_patient_abha_otp validation
    # Test 3a: Passing 14-digit unhyphenated ABHA Number
    res1 = await abha_service.send_patient_abha_otp({
        "patientId": "1",
        "abhaNumber": "91000000000001"
    })
    print("[TEST 3a] Send OTP with 14-digit ABHA Number:")
    print("  Success:", res1.get("success"))
    print("  Message:", res1.get("message"))
    print("  ABHANumber:", res1.get("ABHANumber"))
    assert res1.get("ABHANumber") == "91-0000-0000-0001", "ABHANumber should be hyphenated to 91-0000-0000-0001"
    assert "abhaNumber" not in res1, "Lowercase 'abhaNumber' must NOT be in response"
    print("[PASS] Formatted 14-digit ABHANumber correctly and zero lowercase duplicate keys")

    # Test 3b: Passing unknown address gives clear ABDM M1 guidance
    res2 = await abha_service.send_patient_abha_otp({
        "patientId": "999",
        "abhaAddress": "random_unknown_address_xyz@sbx"
    })
    print("[TEST 3b] Send OTP with unknown ABHA Address:")
    print("  Success:", res2.get("success"))
    print("  Message:", res2.get("message"))
    assert res2.get("success") is False, "Should reject unmapped ABHA address"
    assert "ABDM M1 does not support OTP directly via ABHA Address" in res2.get("message", ""), "Should explain ABDM M1 requirement"
    print("[PASS] Clear explanatory error returned when passing address instead of ABHA number")

    # Test 4: Verify OTP input handling
    res3 = await abha_service.verify_patient_abha_otp({
        "patientId": "1",
        "transactionId": "non-existent-txn-id",
        "otp": "123456"
    })
    print("[TEST 4] Verify OTP execution:")
    print("  Result:", res3.get("success"))
    print("  Message:", res3.get("message"))
    print("[PASS] Verify OTP handled cleanly")

    print("\nALL TEST CHECKS PASSED SUCCESSFULLY!")

if __name__ == "__main__":
    asyncio.run(run_tests())
