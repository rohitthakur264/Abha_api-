"""Command-line viewer for ABDM MySQL database ('abdm').
Usage:
    python view_db.py                  # Shows full summary and all tables
    python view_db.py patients         # Shows only abha_patient_mapping
    python view_db.py care             # Shows only abha_care_contexts
    python view_db.py tokens           # Shows only abha_tokens
    python view_db.py consents         # Shows only abha_consent_requests
    python view_db.py records          # Shows only abha_health_records
"""
import sys
import config
from store import get_db_connection


def print_banner(title: str):
    print("\n" + "=" * 80)
    print(f"  {title.upper()}")
    print("=" * 80)


def view_patients(conn):
    print_banner("abha_patient_mapping (Linked Hospital Patients)")
    cur = conn.cursor()
    cur.execute("""
        SELECT PatientId, RegNo, ABHANumber, ABHAAddress, PatientName, Mobile, 
               CASE WHEN LinkToken IS NOT NULL AND LinkToken != '' THEN 'YES (Active)' ELSE 'NO' END AS HasToken,
               LinkTokenExpiry, Status
        FROM abha_patient_mapping
        ORDER BY PatientId ASC
    """)
    rows = cur.fetchall()
    if not rows:
        print("  (No records found)")
        return

    fmt = "{:<10} {:<10} {:<18} {:<24} {:<20} {:<12} {:<10}"
    print(fmt.format("PatientId", "RegNo", "ABHANumber", "ABHAAddress", "Name", "Mobile", "Status"))
    print("-" * 105)
    for r in rows:
        print(fmt.format(
            str(r[0] or "")[:10],
            str(r[1] or "")[:10],
            str(r[2] or "")[:18],
            str(r[3] or "")[:24],
            str(r[4] or "")[:20],
            str(r[5] or "")[:12],
            str(r[8] or "")[:10]
        ))
    print(f"\nTotal Patients: {len(rows)}")


def view_care_contexts(conn):
    print_banner("abha_care_contexts (Linked Encounters / OPD Visits)")
    cur = conn.cursor()
    cur.execute("""
        SELECT Id, PatientId, ReferenceNumber, DisplayTitle, TransactionId, Status, LinkedDate
        FROM abha_care_contexts
        ORDER BY Id DESC
    """)
    rows = cur.fetchall()
    if not rows:
        print("  (No care contexts recorded yet)")
        return

    fmt = "{:<6} {:<10} {:<18} {:<32} {:<12} {:<20}"
    print(fmt.format("Id", "PatientId", "ReferenceNo", "DisplayTitle", "Status", "LinkedDate"))
    print("-" * 105)
    for r in rows:
        print(fmt.format(
            str(r[0]),
            str(r[1] or "")[:10],
            str(r[2] or "")[:18],
            str(r[3] or "")[:32],
            str(r[5] or "")[:12],
            str(r[6] or "")[:20]
        ))
    print(f"\nTotal Care Contexts: {len(rows)}")


def view_tokens(conn):
    print_banner("abha_tokens (180-Day Link Tokens & M1 Tokens)")
    cur = conn.cursor()
    cur.execute("""
        SELECT TokenType, TokenKey, ExpiresAtIso, 
               SUBSTR(TokenValue, 1, 25) AS Preview,
               UpdatedDate
        FROM abha_tokens
        ORDER BY TokenType, TokenKey
    """)
    rows = cur.fetchall()
    if not rows:
        print("  (No tokens found)")
        return

    fmt = "{:<16} {:<24} {:<24} {:<30}"
    print(fmt.format("TokenType", "TokenKey (ABHA/Id)", "ExpiresAt", "TokenPreview"))
    print("-" * 98)
    for r in rows:
        preview = f"{str(r[3] or '')[:25]}..." if r[3] else ""
        print(fmt.format(
            str(r[0] or "")[:16],
            str(r[1] or "")[:24],
            str(r[2] or "N/A")[:24],
            preview
        ))
    print(f"\nTotal Tokens: {len(rows)}")


def view_consents(conn):
    print_banner("abha_consent_requests (Milestone 3 HIU Consents)")
    cur = conn.cursor()
    cur.execute("""
        SELECT ConsentRequestId, PatientId, PatientAbhaAddress, HipId, PurposeCode, Status, ConsentArtefactIds, CreatedDate
        FROM abha_consent_requests
        ORDER BY CreatedDate DESC
    """)
    rows = cur.fetchall()
    if not rows:
        print("  (No consent requests recorded yet)")
        return

    fmt = "{:<38} {:<10} {:<24} {:<18} {:<12} {:<12}"
    print(fmt.format("ConsentRequestId (UUID)", "PatientId", "PatientABHA", "HipId", "Purpose", "Status"))
    print("-" * 120)
    for r in rows:
        print(fmt.format(
            str(r[0] or "")[:38],
            str(r[1] or "")[:10],
            str(r[2] or "")[:24],
            str(r[3] or "")[:18],
            str(r[4] or "")[:12],
            str(r[5] or "")[:12]
        ))
    print(f"\nTotal Consents: {len(rows)}")


def view_health_records(conn):
    print_banner("abha_health_records (Milestone 3 Decrypted FHIR/Health Records)")
    cur = conn.cursor()
    cur.execute("""
        SELECT RecordId, PatientId, HiType, RecordDate, SourceHipId, DisplayTitle, Status
        FROM abha_health_records
        ORDER BY RecordDate DESC
    """)
    rows = cur.fetchall()
    if not rows:
        print("  (No health records recorded yet)")
        return

    fmt = "{:<38} {:<10} {:<18} {:<12} {:<18} {:<30} {:<10}"
    print(fmt.format("RecordId", "PatientId", "HiType", "Date", "SourceHip", "DisplayTitle", "Status"))
    print("-" * 140)
    for r in rows:
        print(fmt.format(
            str(r[0] or "")[:38],
            str(r[1] or "")[:10],
            str(r[2] or "")[:18],
            str(r[3] or "")[:12],
            str(r[4] or "")[:18],
            str(r[5] or "")[:30],
            str(r[6] or "")[:10]
        ))
    print(f"\nTotal Health Records: {len(rows)}")


def view_logs(conn):
    print_banner("abha_api_logs (Audit Trail: ProDoc Requests & ABDM Gateway Responses)")
    cur = conn.cursor()
    cur.execute("""
        SELECT Id, LogType, Method, Endpoint, PatientId, HttpStatus, ExecutionTimeMs, Timestamp
        FROM abha_api_logs
        ORDER BY Id DESC LIMIT 30
    """)
    rows = cur.fetchall()
    if not rows:
        print("  (No API logs recorded yet)")
        return

    fmt = "{:<5} {:<16} {:<7} {:<35} {:<10} {:<8} {:<10} {:<24}"
    print(fmt.format("Id", "LogType", "Method", "Endpoint", "PatientId", "Status", "Time(ms)", "Timestamp"))
    print("-" * 130)
    for r in rows:
        print(fmt.format(
            str(r[0] or "")[:5],
            str(r[1] or "")[:16],
            str(r[2] or "")[:7],
            str(r[3] or "")[:35],
            str(r[4] or "")[:10],
            str(r[5] or "")[:8],
            str(r[6] or "")[:10],
            str(r[7] or "")[:24]
        ))
    print(f"\nTotal Logs Shown: {len(rows)} (Check MySQL Workbench 'SELECT * FROM abha_api_logs' for full JSON)")


def main():
    conn = get_db_connection()
    try:
        active_db = f"MySQL Database: '{config.MYSQL_DATABASE}' on {config.MYSQL_HOST}:{config.MYSQL_PORT}"
        arg = (sys.argv[1].lower() if len(sys.argv) > 1 else "all")
        if arg in ("patients", "pat", "patient"):
            view_patients(conn)
        elif arg in ("care", "care-context", "carecontexts", "cc"):
            view_care_contexts(conn)
        elif arg in ("tokens", "token", "tok"):
            view_tokens(conn)
        elif arg in ("consents", "consent", "cr"):
            view_consents(conn)
        elif arg in ("records", "record", "rec", "hr"):
            view_health_records(conn)
        elif arg in ("logs", "log", "audit"):
            view_logs(conn)
        else:
            print("\n" + "=" * 80)
            print(f"  ABDM ACTIVE DATABASE VIEWER ({active_db})")
            print("=" * 80)
            view_patients(conn)
            view_care_contexts(conn)
            view_tokens(conn)
            view_consents(conn)
            view_health_records(conn)
            view_logs(conn)
            print("\n[TIP] You can also view specific tables using:")
            print("  python view_db.py patients")
            print("  python view_db.py care")
            print("  python view_db.py tokens")
            print("  python view_db.py consents")
            print("  python view_db.py records")
            print("  python view_db.py logs\n")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
