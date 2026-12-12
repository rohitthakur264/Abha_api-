"""Dedicated MySQL database store & logging/breakpoint helpers.
Architecture:
- Connects directly to dedicated MySQL database 'abdm' on localhost:3306.
- Auto-migrates existing cache on startup so patient test data is 100% preserved.
- Tables match ABDM M1, M2, M3 standards:
    abha_patient_mapping, abha_care_contexts, abha_tokens, abha_profiles,
    abha_searches, abha_consent_requests, abha_health_information_transfers,
    abha_health_records.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import abdm_constants as C
import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("abdm-linktoken")

import json
import base64
import time


def _load_dashboard_state() -> dict:
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT DataJson FROM abha_tokens WHERE TokenKey = %s AND TokenType = 'SYSTEM_STATE' LIMIT 1",
                ("__DASHBOARD_STATE__",),
            )
            row = cur.fetchone()
            if row and row.get("DataJson"):
                data = json.loads(row["DataJson"])
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_dashboard_state(updates: dict) -> None:
    try:
        state = _load_dashboard_state()
        state.update(updates)
        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT INTO abha_tokens (
                    TokenKey, TokenType, TokenValue, ExpiresAt, ExpiresAtIso, DataJson, UpdatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    TokenType = VALUES(TokenType),
                    TokenValue = VALUES(TokenValue),
                    ExpiresAt = VALUES(ExpiresAt),
                    ExpiresAtIso = VALUES(ExpiresAtIso),
                    DataJson = VALUES(DataJson),
                    UpdatedDate = VALUES(UpdatedDate)
                """,
                ("__DASHBOARD_STATE__", "SYSTEM_STATE", "", None, None, json.dumps(state), now_iso()),
            )
            conn.commit()
    except Exception as e:
        log.warning("Could not save dashboard state to DB: %s", e)


def get_dashboard_min_log_id() -> int:
    """Return the minimum abha_api_logs Id to display on the dashboard (supports Clear View)."""
    try:
        return int(_load_dashboard_state().get("min_log_id", 0))
    except Exception:
        return 0


def set_dashboard_min_log_id(min_id: int) -> None:
    """Persist the minimum abha_api_logs Id for the dashboard view."""
    _save_dashboard_state({"min_log_id": int(min_id)})


def get_inbox_min_care_context_id() -> int:
    """Return the minimum abha_care_contexts Id to display on /inbox."""
    try:
        return int(_load_dashboard_state().get("min_care_context_id", 0))
    except Exception:
        return 0


def set_inbox_min_care_context_id(min_id: int) -> None:
    """Persist the minimum abha_care_contexts Id for /inbox."""
    _save_dashboard_state({"min_care_context_id": int(min_id)})


try:
    import pymysql
    import pymysql.cursors
    HAS_PYMYSQL = True
except ImportError:
    HAS_PYMYSQL = False


class RowWrapper(dict):
    """Allows dict key access r['Col'] and index access r[0] matching dict row."""
    def __init__(self, d: dict):
        super().__init__(d)
        self._vals = list(d.values())

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._vals[key]
        return super().__getitem__(key)


class MySQLCursorWrapper:
    def __init__(self, raw_cursor):
        self._cur = raw_cursor

    def execute(self, query: str, args=None):
        if args is None:
            return self._cur.execute(query)
        return self._cur.execute(query, args)

    def fetchone(self):
        r = self._cur.fetchone()
        return RowWrapper(r) if r is not None else None

    def fetchall(self):
        return [RowWrapper(r) for r in self._cur.fetchall()]

    @property
    def rowcount(self):
        return self._cur.rowcount

    def close(self):
        self._cur.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class MySQLConnectionWrapper:
    def __init__(self, raw_conn):
        self._conn = raw_conn

    def cursor(self):
        return MySQLCursorWrapper(self._conn.cursor(pymysql.cursors.DictCursor))

    def execute(self, query: str, args=None):
        cur = self.cursor()
        cur.execute(query, args)
        return cur

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()


def _get_mysql_connection():
    """Connect strictly to the configured MySQL database and fail fast if it is unreachable or missing."""
    if not HAS_PYMYSQL:
        raise RuntimeError("pymysql is required for MySQL connectivity. Install it with: pip install pymysql")

    db_name = config.MYSQL_DATABASE
    host = config.MYSQL_HOST
    port = int(config.MYSQL_PORT)
    user = config.MYSQL_USER
    password = config.MYSQL_PASSWORD

    try:
        conn = pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=db_name,
            charset="utf8mb4",
            autocommit=False,
            cursorclass=pymysql.cursors.DictCursor,
            client_flag=pymysql.constants.CLIENT.FOUND_ROWS,
        )
        return MySQLConnectionWrapper(conn)
    except Exception as e:
        raise RuntimeError(
            f"Fatal: Could not connect to MySQL database `{db_name}` at {host}:{port}: {e}. "
            "Verify MYSQL_HOST/MYSQL_PORT/MYSQL_USER/MYSQL_PASSWORD/MYSQL_DATABASE in .env and ensure the database exists (run abdm_mysql_schema.sql first)."
        ) from e


def get_db_connection():
    """Return active connection to the dedicated MySQL database."""
    return _get_mysql_connection()


def _ensure_table_columns(conn) -> None:
    """Safely add evolved schema columns to pre-existing MySQL tables."""
    migrations = [
        ("abha_health_information_transfers", "DataPushUrl", "VARCHAR(255) AFTER `DateTo`"),
        ("abha_health_information_transfers", "RecordCount", "INT DEFAULT 0"),
        ("abha_health_information_transfers", "ReceivedAt", "VARCHAR(64)"),
        ("abha_health_information_transfers", "CreatedDate", "VARCHAR(64)"),
        ("abha_health_information_transfers", "UpdatedDate", "VARCHAR(64)"),
        ("abha_health_information_transfers", "ErrorSource", "VARCHAR(32)"),
        ("abha_health_information_transfers", "ErrorCode", "VARCHAR(64)"),
        ("abha_health_information_transfers", "ErrorMessage", "TEXT"),
        ("abha_health_information_transfers", "ErrorAt", "VARCHAR(64)"),
        ("abha_consent_requests", "ErrorSource", "VARCHAR(32)"),
        ("abha_consent_requests", "ErrorCode", "VARCHAR(64)"),
        ("abha_consent_requests", "ErrorMessage", "TEXT"),
        ("abha_consent_requests", "ErrorAt", "VARCHAR(64)"),
        ("abha_consent_requests", "FlowStatus", "VARCHAR(64) DEFAULT 'Requested to Patient'"),
        ("abha_consent_requests", "FlowStep", "VARCHAR(64) DEFAULT 'HIU_CONSENT_INIT'"),
        ("abha_consent_requests", "TransactionId", "VARCHAR(64)"),
        ("abha_consent_requests", "CompletedStepsJson", "MEDIUMTEXT"),
        ("abha_consent_requests", "CareContextsJson", "MEDIUMTEXT"),
        ("abha_consent_requests", "LastError", "TEXT"),
        ("abha_consent_requests", "StatusUpdatedAt", "VARCHAR(64)"),
        ("abha_consent_requests", "Direction", "VARCHAR(16) DEFAULT 'HIU'"),
        ("abha_consent_requests", "FlowLockedBy", "VARCHAR(64)"),
        ("abha_consent_requests", "FlowLockedAt", "DATETIME DEFAULT NULL"),
        ("abha_consent_requests", "SweepAttempts", "INT DEFAULT 0"),
        ("abha_care_contexts", "HiType", "VARCHAR(64) DEFAULT 'OPConsultation'"),
        ("abha_care_contexts", "AbdmRequestId", "VARCHAR(128)"),
        ("abha_care_contexts", "AbhaAddress", "VARCHAR(128)"),
        ("abha_care_contexts", "UpdatedDate", "VARCHAR(64)"),
        ("abha_care_contexts", "ErrorSource", "VARCHAR(32)"),
        ("abha_care_contexts", "ErrorCode", "VARCHAR(64)"),
        ("abha_care_contexts", "ErrorMessage", "TEXT"),
        ("abha_care_contexts", "ErrorAt", "VARCHAR(64)"),
    ]
    cur = conn.cursor()
    for table, col, mysql_def in migrations:
        try:
            cur.execute(f"SHOW COLUMNS FROM `{table}` LIKE %s", (col,))
            col_row = cur.fetchone()
            if not col_row:
                conn.execute(f"ALTER TABLE `{table}` ADD COLUMN `{col}` {mysql_def}")
                log.info("[DB Migration] Added missing column %s.%s", table, col)
            elif col == "FlowLockedAt" and "varchar" in str(col_row.get("Type") or "").lower():
                conn.execute("UPDATE `abha_consent_requests` SET `FlowLockedAt` = NULL, `FlowLockedBy` = NULL")
                conn.execute("ALTER TABLE `abha_consent_requests` MODIFY COLUMN `FlowLockedAt` DATETIME DEFAULT NULL")
                log.info("[DB Migration] Migrated abha_consent_requests.FlowLockedAt from VARCHAR to DATETIME")
        except Exception as exc:
            log.warning("[DB Migration] Could not verify/add %s.%s: %s", table, col, exc)


def init_db() -> None:
    """Initialize dedicated MySQL database tables; fails fast on startup if MySQL is unreachable."""
    try:
        conn = get_db_connection()
    except Exception as exc:
        log.critical("[DB] Startup aborted: %s", exc)
        raise
    try:

        mysql_tables = [
            """CREATE TABLE IF NOT EXISTS `abha_patient_mapping` (
                `PatientId` VARCHAR(64) NOT NULL, `RegNo` VARCHAR(64), `ABHANumber` VARCHAR(64),
                `ABHAAddress` VARCHAR(128), `PatientName` VARCHAR(255), `DOB` VARCHAR(32),
                `Gender` VARCHAR(16), `Mobile` VARCHAR(32), `LinkToken` TEXT,
                `LinkTokenExpiry` VARCHAR(64), `Status` VARCHAR(32) DEFAULT 'LINKED',
                `CreatedDate` VARCHAR(64), `UpdatedDate` VARCHAR(64), PRIMARY KEY (`PatientId`),
                KEY `ix_patient_abha_addr` (`ABHAAddress`), KEY `ix_patient_mobile` (`Mobile`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_care_contexts` (
                `Id` INT NOT NULL AUTO_INCREMENT, `PatientId` VARCHAR(64) NOT NULL,
                `ReferenceNumber` VARCHAR(128) NOT NULL, `DisplayTitle` VARCHAR(255) NOT NULL,
                `TransactionId` VARCHAR(64), `Status` VARCHAR(32) DEFAULT 'LINKED',
                `LinkedDate` VARCHAR(64), `HiType` VARCHAR(64) DEFAULT 'OPConsultation',
                `AbdmRequestId` VARCHAR(128), `AbhaAddress` VARCHAR(128), `UpdatedDate` VARCHAR(64),
                `ErrorSource` VARCHAR(32), `ErrorCode` VARCHAR(64), `ErrorMessage` TEXT, `ErrorAt` VARCHAR(64),
                PRIMARY KEY (`Id`),
                KEY `ix_care_context_pat` (`PatientId`), KEY `ix_care_context_ref` (`ReferenceNumber`),
                KEY `ix_care_context_status` (`Status`), KEY `ix_care_context_hitype` (`HiType`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_tokens` (
                `TokenKey` VARCHAR(128) NOT NULL, `TokenType` VARCHAR(64), `TokenValue` MEDIUMTEXT,
                `ExpiresAt` DOUBLE, `ExpiresAtIso` VARCHAR(64), `DataJson` MEDIUMTEXT,
                `UpdatedDate` VARCHAR(64), PRIMARY KEY (`TokenKey`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_profiles` (
                `PatientId` VARCHAR(64) NOT NULL, `ProfileDataJson` MEDIUMTEXT,
                `UpdatedDate` VARCHAR(64), PRIMARY KEY (`PatientId`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_searches` (
                `SearchKey` VARCHAR(128) NOT NULL, `SearchDataJson` MEDIUMTEXT,
                `UpdatedDate` VARCHAR(64), PRIMARY KEY (`SearchKey`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_consent_requests` (
                `ConsentRequestId` VARCHAR(64) NOT NULL, `PatientId` VARCHAR(64) NOT NULL,
                `PatientAbhaAddress` VARCHAR(128), `HipId` VARCHAR(64), `PurposeCode` VARCHAR(64),
                `PurposeText` VARCHAR(255), `HiTypes` TEXT, `DateFrom` VARCHAR(64), `DateTo` VARCHAR(64),
                `ExpiryDate` VARCHAR(64), `AccessMode` VARCHAR(32) DEFAULT 'VIEW', `Status` VARCHAR(32) DEFAULT 'REQUESTED',
                `ConsentArtefactIds` TEXT, `AbdmRequestId` VARCHAR(64),
                `FlowStatus` VARCHAR(64) DEFAULT 'Requested to Patient',
                `FlowStep` VARCHAR(64) DEFAULT 'HIU_CONSENT_INIT',
                `TransactionId` VARCHAR(64),
                `CompletedStepsJson` MEDIUMTEXT,
                `CareContextsJson` MEDIUMTEXT,
                `LastError` TEXT,
                `StatusUpdatedAt` VARCHAR(64),
                `Direction` VARCHAR(16) DEFAULT 'HIU',
                `FlowLockedBy` VARCHAR(64),
                `FlowLockedAt` DATETIME DEFAULT NULL,
                `SweepAttempts` INT DEFAULT 0,
                `CreatedDate` VARCHAR(64),
                `UpdatedDate` VARCHAR(64), `ErrorSource` VARCHAR(32), `ErrorCode` VARCHAR(64),
                `ErrorMessage` TEXT, `ErrorAt` VARCHAR(64), PRIMARY KEY (`ConsentRequestId`),
                KEY `ix_consent_patient` (`PatientId`), KEY `ix_consent_status` (`Status`),
                KEY `ix_consent_txn` (`TransactionId`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_health_information_transfers` (
                `TransactionId` VARCHAR(64) NOT NULL, `RequestId` VARCHAR(64), `PatientId` VARCHAR(64),
                `ConsentArtefactId` VARCHAR(64), `DateFrom` VARCHAR(64), `DateTo` VARCHAR(64),
                `DataPushUrl` VARCHAR(255), `Status` VARCHAR(32) DEFAULT 'REQUESTED', `RecordCount` INT DEFAULT 0,
                `ReceivedAt` VARCHAR(64), `CreatedDate` VARCHAR(64), `UpdatedDate` VARCHAR(64),
                `ErrorSource` VARCHAR(32), `ErrorCode` VARCHAR(64), `ErrorMessage` TEXT, `ErrorAt` VARCHAR(64),
                PRIMARY KEY (`TransactionId`), KEY `ix_hi_txn_patient` (`PatientId`),
                KEY `ix_hi_txn_status` (`Status`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_health_records` (
                `RecordId` VARCHAR(64) NOT NULL, `PatientId` VARCHAR(64) NOT NULL,
                `TransactionId` VARCHAR(64), `ConsentArtefactId` VARCHAR(64), `HiType` VARCHAR(64),
                `RecordDate` VARCHAR(32), `SourceHipId` VARCHAR(64), `DisplayTitle` VARCHAR(255),
                `Status` VARCHAR(32) DEFAULT 'AVAILABLE', `DataJson` LONGTEXT, `CreatedDate` VARCHAR(64),
                PRIMARY KEY (`RecordId`), KEY `ix_records_patient` (`PatientId`), KEY `ix_records_hitype` (`HiType`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_otp_sessions` (
                `SessionKey` VARCHAR(128) NOT NULL,
                `TxnId` VARCHAR(128) NOT NULL,
                `PatientId` VARCHAR(64),
                `ABHANumber` VARCHAR(64),
                `Mobile` VARCHAR(32),
                `DataJson` MEDIUMTEXT,
                `CreatedDate` VARCHAR(64),
                PRIMARY KEY (`SessionKey`),
                KEY `ix_otp_patient` (`PatientId`),
                KEY `ix_otp_abhanum` (`ABHANumber`),
                KEY `ix_otp_created` (`CreatedDate`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE TABLE IF NOT EXISTS `abha_api_logs` (
                `Id` INT NOT NULL AUTO_INCREMENT,
                `LogType` VARCHAR(32) NOT NULL,
                `Endpoint` VARCHAR(255) NOT NULL,
                `Method` VARCHAR(16) NOT NULL,
                `RequestId` VARCHAR(128),
                `PatientId` VARCHAR(64),
                `AbhaAddress` VARCHAR(128),
                `RequestBody` MEDIUMTEXT,
                `ResponseBody` MEDIUMTEXT,
                `HttpStatus` INT,
                `ExecutionTimeMs` FLOAT,
                `Timestamp` VARCHAR(64) NOT NULL,
                PRIMARY KEY (`Id`),
                KEY `ix_log_req_id` (`RequestId`),
                KEY `ix_log_patient` (`PatientId`),
                KEY `ix_log_type` (`LogType`),
                KEY `ix_log_timestamp` (`Timestamp`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",
            """CREATE OR REPLACE VIEW `tbl_ABHA_Api_Logs` AS SELECT * FROM `abha_api_logs`;"""
        ]
        for sql in mysql_tables:
            conn.execute(sql)
        _ensure_table_columns(conn)
        conn.commit()
        log.info("[DB] Initialized dedicated MySQL database tables successfully.")
    except Exception as exc:
        log.critical("[DB] Failed initializing MySQL schema: %s", exc)
        raise RuntimeError(f"Fatal: MySQL schema initialization failed: {exc}") from exc
    finally:
        conn.close()


def now_iso() -> str:
    """Return UTC timestamp in ABDM ISO-8601 millisecond format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_jwt_expiry(token: str | None) -> float | None:
    """Decode JWT payload without verifying signature to extract the 'exp' timestamp."""
    payload = parse_jwt_payload(token)
    if "exp" in payload:
        try:
            return float(payload["exp"])
        except Exception:
            pass
    return None


def parse_jwt_payload(token: str | None) -> dict:
    """Decode JWT payload dictionary without verifying signature."""
    if not token or not isinstance(token, str):
        return {}
    try:
        parts = token.split(".")
        if len(parts) >= 2:
            payload_b64 = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
            payload_json = base64.urlsafe_b64decode(payload_b64.encode("utf-8")).decode("utf-8")
            return json.loads(payload_json)
    except Exception:
        pass
    return {}


def is_m2_link_token(token: str | None) -> bool:
    """Return True if token is an M2 HIP X-LINK-TOKEN (not an M1 Citizen login X-token)."""
    if not token or not isinstance(token, str):
        return False
    payload = parse_jwt_payload(token)
    if payload:
        if payload.get("hipId"):
            return True
        if (
            payload.get("clientId") == "abha-profile-app-api"
            or payload.get("typ") == "Transaction"
            or payload.get("auth_type")
            or payload.get("gen_source")
        ):
            return False
        return True
    return "." not in token or token.startswith("DEMO.")


def is_link_token_valid(token_or_data: dict | str | None) -> bool:
    """Check if linkToken exists, is an M2 X-LINK-TOKEN (not an M1 X-token), and has not expired."""
    if not token_or_data:
        return False
    now = time.time()
    if isinstance(token_or_data, str):
        if not is_m2_link_token(token_or_data):
            return False
        exp = parse_jwt_expiry(token_or_data)
        return exp is not None and now < exp
    if isinstance(token_or_data, dict):
        raw_tok = token_or_data.get("linkToken")
        if not raw_tok or not is_m2_link_token(raw_tok):
            return False
        exp = token_or_data.get("expires_at") or parse_jwt_expiry(raw_tok)
        if exp is not None:
            return now < float(exp)
        return True
    return False


def get_token_expiry_info(token_or_data: dict | str | None) -> dict:
    """Return structured expiry details for a linkToken."""
    raw_token = token_or_data if isinstance(token_or_data, str) else (token_or_data or {}).get("linkToken")
    if not raw_token:
        return {"has_token": False, "is_valid": False, "expires_at": None, "expires_at_iso": None, "remaining_days": 0}
    
    exp = None
    if isinstance(token_or_data, dict) and token_or_data.get("expires_at"):
        exp = float(token_or_data["expires_at"])
    else:
        exp = parse_jwt_expiry(raw_token)
    
    # Fallback if unparsable: 180 days (6 months) from now
    if not exp:
        exp = time.time() + (180 * 86400)

    now = time.time()
    is_valid = now < exp
    remaining_secs = max(0.0, exp - now)
    remaining_days = int(remaining_secs // 86400)
    iso_str = datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "has_token": True,
        "is_valid": is_valid,
        "expires_at": exp,
        "expires_at_iso": iso_str,
        "remaining_days": remaining_days,
        "remaining_seconds": int(remaining_secs),
    }


def _load_cache() -> dict[str, dict]:
    """Load 180-day M2 link tokens strictly from MySQL abha_tokens."""
    tokens = {}
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT TokenKey, TokenValue, ExpiresAt, ExpiresAtIso, DataJson FROM abha_tokens WHERE TokenType = 'LINK_TOKEN'")
            for r in cur.fetchall():
                key = r["TokenKey"]
                data = json.loads(r["DataJson"]) if r["DataJson"] else {"linkToken": r["TokenValue"], "expires_at": r["ExpiresAt"], "expires_at_iso": r["ExpiresAtIso"]}
                tokens[key] = data
            if "link_tokens" in globals():
                link_tokens.clear()
                link_tokens.update(tokens)
            return tokens
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not load tokens from MySQL: %s", e)
    return {}

load_cache = _load_cache


def save_token(key: str, data: dict) -> None:
    """Save 180-day link token to MySQL abha_tokens and memory (also backup to JSON)."""
    raw_token = data.get("linkToken")
    if raw_token and not is_m2_link_token(raw_token):
        log.warning("[LinkToken] Refusing to save non-M2 token under LINK_TOKEN for %s", key)
        return
    if raw_token and not data.get("expires_at"):
        info = get_token_expiry_info(raw_token)
        data["expires_at"] = info["expires_at"]
        data["expires_at_iso"] = info["expires_at_iso"]

    norm_key = str(key or "").strip().lower() or str(key)
    link_tokens[norm_key] = data

    # 1. Save to MySQL
    try:
        conn = get_db_connection()
        try:
            conn.execute("""
                INSERT INTO abha_tokens (
                    TokenKey, TokenType, TokenValue, ExpiresAt, ExpiresAtIso, DataJson, UpdatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    TokenType = VALUES(TokenType),
                    TokenValue = VALUES(TokenValue),
                    ExpiresAt = VALUES(ExpiresAt),
                    ExpiresAtIso = VALUES(ExpiresAtIso),
                    DataJson = VALUES(DataJson),
                    UpdatedDate = VALUES(UpdatedDate)
            """, (norm_key, "LINK_TOKEN", raw_token, data.get("expires_at"), data.get("expires_at_iso"), json.dumps(data), now_iso()))

            # Enrich matching patient(s) in abha_patient_mapping case-insensitively
            conn.execute("""
                UPDATE abha_patient_mapping
                SET LinkToken = %s, LinkTokenExpiry = %s, UpdatedDate = %s
                WHERE LOWER(ABHAAddress) = %s
            """, (raw_token, data.get("expires_at_iso"), now_iso(), norm_key))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not persist token to MySQL: %s", e)


def _load_m1_cache() -> dict[str, dict]:
    """Load M1 user tokens strictly from MySQL abha_tokens."""
    tokens = {}
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT TokenKey, TokenValue, DataJson FROM abha_tokens WHERE TokenType = 'M1_USER_TOKEN'")
            for r in cur.fetchall():
                raw_key = str(r["TokenKey"] or "")
                key = raw_key[4:] if raw_key.startswith("M1::") else raw_key
                data = json.loads(r["DataJson"]) if r["DataJson"] else {"token": r["TokenValue"]}
                tokens[key] = data
            return tokens
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not load M1 tokens from MySQL: %s", e)
    return {}


def save_m1_token(patient_id: str, data: Any, abha_number: str = "", abha_address: str = "") -> None:
    """Save M1 user token to MySQL without colliding with 180-day M2 LINK_TOKEN keys."""
    if isinstance(data, str):
        data = {
            "token": data,
            "ABHANumber": abha_number,
            "ABHAAddress": abha_address,
            "saved_at": now_iso(),
        }
    elif isinstance(data, dict):
        if abha_number:
            data.setdefault("ABHANumber", abha_number)
        if abha_address:
            data.setdefault("ABHAAddress", abha_address)
    m1_patient_tokens[patient_id] = data

    try:
        conn = get_db_connection()
        try:
            tok_val = data.get("token", "") if isinstance(data, dict) else str(data)
            ns_key = f"M1::{patient_id}"
            conn.execute("""
                INSERT INTO abha_tokens (
                    TokenKey, TokenType, TokenValue, ExpiresAt, ExpiresAtIso, DataJson, UpdatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    TokenType = VALUES(TokenType),
                    TokenValue = VALUES(TokenValue),
                    DataJson = VALUES(DataJson),
                    UpdatedDate = VALUES(UpdatedDate)
            """, (ns_key, "M1_USER_TOKEN", tok_val, None, None, json.dumps(data) if isinstance(data, dict) else tok_val, now_iso()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not persist M1 token to MySQL: %s", e)


def get_m1_token(patient_id: str) -> dict:
    """Retrieve M1 token data strictly from MySQL."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT TokenValue, DataJson FROM abha_tokens WHERE TokenType = 'M1_USER_TOKEN' AND TokenKey IN (%s, %s) ORDER BY UpdatedDate DESC LIMIT 1",
                (f"M1::{patient_id}", patient_id),
            )
            row = cur.fetchone()
            if row:
                raw_json = row.get("DataJson") or ""
                try:
                    parsed = json.loads(raw_json) if raw_json.strip().startswith("{") else {"token": row.get("TokenValue") or raw_json}
                except Exception:
                    parsed = {"token": row.get("TokenValue") or raw_json}
                m1_patient_tokens[patient_id] = parsed
                return parsed
            m1_patient_tokens.pop(patient_id, None)
            return {}
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not query M1 token from MySQL: %s", e)
    return {}


def mask_abha_number(val: str | None) -> str:
    """Mask 14-digit ABHA number as XX-XXXX-XXXX-XXXX."""
    if not val:
        return ""
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    if len(digits) == 14:
        return f"{digits[:2]}-XXXX-XXXX-{digits[-4:]}"
    if len(val) >= 8:
        return f"{val[:2]}-XXXX-{val[-4:]}"
    return val


def _load_m1_linked() -> dict[str, dict]:
    """Load linked patients strictly from MySQL abha_patient_mapping."""
    patients = {}
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT PatientId, RegNo, ABHANumber, ABHAAddress, PatientName, DOB, Gender, Mobile, LinkToken, LinkTokenExpiry, Status, UpdatedDate
                FROM abha_patient_mapping
            """)
            for r in cur.fetchall():
                pid = r["PatientId"]
                patients[pid] = {
                    "patientId": pid,
                    "regNo": r["RegNo"] or pid,
                    "ABHANumber": r["ABHANumber"],
                    "ABHAAddress": r["ABHAAddress"],
                    "name": r["PatientName"],
                    "dob": r["DOB"],
                    "gender": r["Gender"],
                    "mobile": r["Mobile"],
                    "linkToken": r["LinkToken"],
                    "linkTokenExpiry": r["LinkTokenExpiry"],
                    "status": r["Status"] or "LINKED",
                    "linked_at": r["UpdatedDate"]
                }
            return patients
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not load linked patients from MySQL: %s", e)
    return {}


def save_m1_linked(patient_id: str, data: dict) -> None:
    """Save linked patient to MySQL abha_patient_mapping and memory."""
    clean_data = dict(data)
    abha_addr = (clean_data.get("ABHAAddress") or clean_data.get("abhaAddress") or "").strip()
    cand_tok = clean_data.get("linkToken") or ""
    if cand_tok and is_m2_link_token(cand_tok):
        resolved_tok = cand_tok
        resolved_exp = clean_data.get("linkTokenExpiry") or get_token_expiry_info(cand_tok).get("expires_at_iso", "")
    else:
        resolved_tok = ""
        resolved_exp = ""
        if abha_addr:
            norm_addr = abha_addr.lower()
            cached = link_tokens.get(abha_addr) or link_tokens.get(norm_addr)
            if cached and is_link_token_valid(cached):
                resolved_tok = cached.get("linkToken", "") if isinstance(cached, dict) else str(cached)
                resolved_exp = (cached.get("expires_at_iso", "") if isinstance(cached, dict) else "") or get_token_expiry_info(resolved_tok).get("expires_at_iso", "")

    # 1. MySQL
    try:
        conn = get_db_connection()
        try:
            if not resolved_tok and abha_addr:
                cur = conn.cursor()
                cur.execute(
                    "SELECT TokenValue, ExpiresAtIso FROM abha_tokens WHERE TokenType = 'LINK_TOKEN' AND LOWER(TokenKey) = %s ORDER BY UpdatedDate DESC LIMIT 1",
                    (abha_addr.lower(),),
                )
                trow = cur.fetchone()
                if trow and is_link_token_valid(trow.get("TokenValue")):
                    resolved_tok = trow.get("TokenValue") or ""
                    resolved_exp = trow.get("ExpiresAtIso") or ""
                if not resolved_tok:
                    cur.execute(
                        "SELECT LinkToken, LinkTokenExpiry FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s AND LinkToken IS NOT NULL AND LinkToken != '' ORDER BY UpdatedDate DESC LIMIT 5",
                        (abha_addr.lower(),),
                    )
                    for mrow in cur.fetchall():
                        mtok = mrow.get("LinkToken") or ""
                        if is_link_token_valid(mtok):
                            resolved_tok = mtok
                            resolved_exp = mrow.get("LinkTokenExpiry") or get_token_expiry_info(mtok).get("expires_at_iso", "")
                            break

            if resolved_tok:
                clean_data["linkToken"] = resolved_tok
                if resolved_exp:
                    clean_data["linkTokenExpiry"] = resolved_exp
            else:
                clean_data.pop("linkToken", None)
                clean_data.pop("linkTokenExpiry", None)
            m1_linked_patients[patient_id] = clean_data

            name_val = clean_data.get("name") or f"{clean_data.get('firstName', '')} {clean_data.get('lastName', '')}".strip()
            ts = now_iso()
            conn.execute("""
                INSERT INTO abha_patient_mapping (
                    PatientId, RegNo, ABHANumber, ABHAAddress, PatientName, DOB, Gender, Mobile, LinkToken, LinkTokenExpiry, Status, CreatedDate, UpdatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    RegNo = VALUES(RegNo),
                    ABHANumber = VALUES(ABHANumber),
                    ABHAAddress = VALUES(ABHAAddress),
                    PatientName = VALUES(PatientName),
                    DOB = VALUES(DOB),
                    Gender = VALUES(Gender),
                    Mobile = VALUES(Mobile),
                    LinkToken = VALUES(LinkToken),
                    LinkTokenExpiry = VALUES(LinkTokenExpiry),
                    Status = VALUES(Status),
                    UpdatedDate = VALUES(UpdatedDate)
            """, (
                patient_id,
                clean_data.get("regNo", patient_id),
                clean_data.get("ABHANumber") or clean_data.get("abhaNumber", ""),
                abha_addr,
                name_val,
                clean_data.get("dob", ""),
                clean_data.get("gender", ""),
                clean_data.get("mobile", ""),
                resolved_tok,
                resolved_exp,
                clean_data.get("status", "LINKED"),
                clean_data.get("linked_at", ts),
                ts,
            ))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not persist to MySQL abha_patient_mapping: %s", e)
        if resolved_tok:
            clean_data["linkToken"] = resolved_tok
            if resolved_exp:
                clean_data["linkTokenExpiry"] = resolved_exp
        else:
            clean_data.pop("linkToken", None)
        m1_linked_patients[patient_id] = clean_data


def get_m1_linked(patient_id: str) -> dict:
    """Retrieve linked patient strictly from MySQL (evicts stale RAM if deleted/truncated)."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT PatientId, RegNo, ABHANumber, ABHAAddress, PatientName, DOB, Gender, Mobile, LinkToken, LinkTokenExpiry, Status, UpdatedDate
                FROM abha_patient_mapping
                WHERE PatientId = %s OR RegNo = %s OR LOWER(ABHAAddress) = %s
                ORDER BY UpdatedDate DESC LIMIT 1
            """, (patient_id, patient_id, str(patient_id or "").strip().lower()))
            row = cur.fetchone()
            if row:
                res = {
                    "patientId": row["PatientId"],
                    "regNo": row["RegNo"] or row["PatientId"],
                    "ABHANumber": row["ABHANumber"],
                    "ABHAAddress": row["ABHAAddress"],
                    "name": row["PatientName"],
                    "dob": row["DOB"],
                    "gender": row["Gender"],
                    "mobile": row["Mobile"],
                    "linkToken": row["LinkToken"],
                    "linkTokenExpiry": row["LinkTokenExpiry"],
                    "status": row["Status"] or "LINKED",
                    "linked_at": row["UpdatedDate"]
                }
                m1_linked_patients[patient_id] = res
                return res
            m1_linked_patients.pop(patient_id, None)
            return {}
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not query MySQL abha_patient_mapping: %s", e)
    return {}


def promote_temp_patient_id(temp_pid: str, real_pid: str) -> bool:
    """Replace a provisional TMP-* patientId with ProDoc's permanent patientId across memory and DB."""
    t_pid = str(temp_pid or "").strip()
    r_pid = str(real_pid or "").strip()
    if not t_pid or not r_pid or t_pid == r_pid or not t_pid.startswith("TMP-") or r_pid.startswith("TMP-"):
        return False

    # 1. Update in-memory caches
    if t_pid in m1_linked_patients:
        rec = dict(m1_linked_patients.pop(t_pid))
        rec["patientId"] = r_pid
        rec["regNo"] = r_pid
        m1_linked_patients[r_pid] = rec
    if t_pid in m1_patient_profiles:
        m1_patient_profiles[r_pid] = m1_patient_profiles.pop(t_pid)
    if t_pid in m1_patient_tokens:
        m1_patient_tokens[r_pid] = m1_patient_tokens.pop(t_pid)
    if t_pid in m1_enrolments:
        rec = dict(m1_enrolments.pop(t_pid))
        rec["patientId"] = r_pid
        m1_enrolments[r_pid] = rec
    for s_meta in m1_searches.values():
        if isinstance(s_meta, dict) and s_meta.get("patientId") == t_pid:
            s_meta["patientId"] = r_pid
    if t_pid in m1_searches:
        m1_searches[r_pid] = m1_searches.pop(t_pid)
    for o_meta in m1_otp_txns.values():
        if isinstance(o_meta, dict) and o_meta.get("patientId") == t_pid:
            o_meta["patientId"] = r_pid
    for v_meta in m1_verifications.values():
        if isinstance(v_meta, dict) and v_meta.get("patientId") == t_pid:
            v_meta["patientId"] = r_pid

    # 2. Migrate DB tables atomically
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT PatientId FROM abha_patient_mapping WHERE PatientId = %s", (r_pid,))
            has_real_map = cur.fetchone() is not None
            if has_real_map:
                conn.execute("DELETE FROM abha_patient_mapping WHERE PatientId = %s", (t_pid,))
            else:
                conn.execute(
                    "UPDATE abha_patient_mapping SET PatientId = %s, RegNo = %s, UpdatedDate = %s WHERE PatientId = %s",
                    (r_pid, r_pid, now_iso(), t_pid),
                )

            for tbl, col in (
                ("abha_profiles", "PatientId"),
                ("abha_tokens", "TokenKey"),
            ):
                cur.execute(f"SELECT {col} FROM {tbl} WHERE {col} = %s", (r_pid,))
                if cur.fetchone() is not None:
                    conn.execute(f"DELETE FROM {tbl} WHERE {col} = %s", (t_pid,))
                else:
                    conn.execute(f"UPDATE {tbl} SET {col} = %s WHERE {col} = %s", (r_pid, t_pid))

            for tbl in (
                "abha_care_contexts",
                "abha_consent_requests",
                "abha_health_information_transfers",
                "abha_health_records",
                "abha_otp_sessions",
                "abha_api_logs",
            ):
                conn.execute(f"UPDATE {tbl} SET PatientId = %s WHERE PatientId = %s", (r_pid, t_pid))

            conn.commit()
            log.info("[DB] Promoted temporary patientId %s -> %s", t_pid, r_pid)
            return True
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not promote temporary patientId %s -> %s: %s", t_pid, r_pid, e)
    return False


def save_care_context(
    patient_id: str,
    reference_number: str,
    display_title: str,
    transaction_id: str = "",
    status: str = "LINKED",
    hi_type: str = "",
    abdm_request_id: str = "",
    abha_address: str = "",
    error_source: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    """Save an encounter / care-context record (and optional error details) to abha_care_contexts."""
    try:
        conn = get_db_connection()
        try:
            ts = now_iso()
            resolved_hi_type = hi_type or config.DEFAULT_HI_TYPE
            err_at = ts if (error_message or status == "FAILED") else None
            conn.execute("""
                INSERT INTO abha_care_contexts (
                    PatientId, ReferenceNumber, DisplayTitle, TransactionId, Status,
                    LinkedDate, HiType, AbdmRequestId, AbhaAddress, UpdatedDate,
                    ErrorSource, ErrorCode, ErrorMessage, ErrorAt
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                patient_id, reference_number, display_title, transaction_id, status,
                ts, resolved_hi_type, abdm_request_id or "", abha_address or "", ts,
                error_source, error_code, error_message, err_at,
            ))
            conn.commit()
            log.info("[MySQL] Saved Care Context %s for patient %s (hiType: %s, status: %s)", reference_number, patient_id, resolved_hi_type, status)
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not save care context to MySQL: %s", e)


def update_care_context_status_by_request(
    identifier: str,
    status: str,
    abha_address: str = "",
    error_source: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    ref_filter: str | None = None,
    exclude_link_token: bool = False,
) -> None:
    """Update care context status and error metadata from async ABDM callbacks."""
    try:
        conn = get_db_connection()
        try:
            ts = now_iso()
            st = str(status or "").upper()
            clear_err = st in ("SUCCESS", "LINKED")
            ref_clause = ""
            ref_params: tuple[Any, ...] = ()
            if ref_filter:
                ref_clause = " AND ReferenceNumber = %s"
                ref_params = (ref_filter,)
            elif exclude_link_token:
                ref_clause = " AND ReferenceNumber != 'LINK-TOKEN'"
            if identifier:
                if clear_err:
                    conn.execute(f"""
                        UPDATE abha_care_contexts
                        SET Status = %s, UpdatedDate = %s,
                            ErrorSource = NULL, ErrorCode = NULL, ErrorMessage = NULL, ErrorAt = NULL
                        WHERE (AbdmRequestId = %s OR TransactionId = %s){ref_clause}
                    """, (st, ts, identifier, identifier) + ref_params)
                else:
                    conn.execute(f"""
                        UPDATE abha_care_contexts
                        SET Status = %s, UpdatedDate = %s,
                            ErrorSource = COALESCE(%s, ErrorSource),
                            ErrorCode = COALESCE(%s, ErrorCode),
                            ErrorMessage = COALESCE(%s, ErrorMessage),
                            ErrorAt = COALESCE(%s, ErrorAt)
                        WHERE (AbdmRequestId = %s OR TransactionId = %s){ref_clause}
                    """, (st, ts, error_source, error_code, error_message, ts if error_message else None, identifier, identifier) + ref_params)
            if abha_address:
                norm_addr = abha_address.strip().lower()
                if clear_err:
                    conn.execute(f"""
                        UPDATE abha_care_contexts
                        SET Status = %s, UpdatedDate = %s,
                            ErrorSource = NULL, ErrorCode = NULL, ErrorMessage = NULL, ErrorAt = NULL
                        WHERE (LOWER(AbhaAddress) = %s OR PatientId IN (SELECT PatientId FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s))
                          AND Status = 'PENDING'{ref_clause}
                    """, (st, ts, norm_addr, norm_addr) + ref_params)
                elif error_message:
                    conn.execute(f"""
                        UPDATE abha_care_contexts
                        SET Status = %s, UpdatedDate = %s,
                            ErrorSource = COALESCE(%s, ErrorSource),
                            ErrorCode = COALESCE(%s, ErrorCode),
                            ErrorMessage = COALESCE(%s, ErrorMessage),
                            ErrorAt = COALESCE(%s, ErrorAt)
                        WHERE (LOWER(AbhaAddress) = %s OR PatientId IN (SELECT PatientId FROM abha_patient_mapping WHERE LOWER(ABHAAddress) = %s))
                          AND Status = 'PENDING'{ref_clause}
                    """, (st, ts, error_source, error_code, error_message, ts, norm_addr, norm_addr) + ref_params)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not update care context status from callback: %s", e)


def get_care_contexts(patient_id: str) -> list[dict]:
    """Retrieve all linked care contexts for a patient from DB."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT Id, PatientId, ReferenceNumber, DisplayTitle, TransactionId, Status, LinkedDate, HiType
                FROM abha_care_contexts WHERE PatientId = %s ORDER BY Id DESC
            """, (patient_id,))
            rows = cur.fetchall()
            return [
                {
                    "referenceNumber": r["ReferenceNumber"],
                    "display": r["DisplayTitle"],
                    "hiType": r.get("HiType") or config.DEFAULT_HI_TYPE,
                    "transactionId": r["TransactionId"],
                    "status": r["Status"],
                    "linkedDate": r["LinkedDate"]
                }
                for r in rows
            ]
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not fetch care contexts from MySQL: %s", e)
    return []


# ==============================================================================
# MILESTONE 3 (HIU) PERSISTENCE FUNCTIONS
# ==============================================================================

FLOW_STEP_ORDER: dict[str, int] = C.FLOW_STEP_ORDER

FLOW_STEP_LABELS: dict[str, str] = C.FLOW_STEP_LABELS


def _find_consent_row_conn(cur, lookup: str, *, direction_filter: tuple[str, ...] | None = None):
    """Find a consent row cleanly by ConsentRequestId, AbdmRequestId, TransactionId, or ConsentArtefactIds token."""
    lk = str(lookup or "").strip()
    if not lk:
        return None
    dir_sql = ""
    dir_params: tuple = ()
    if direction_filter:
        placeholders = ", ".join(["%s"] * len(direction_filter))
        dir_sql = f" AND COALESCE(Direction, 'HIU') IN ({placeholders})"
        dir_params = tuple(direction_filter)
    cur.execute(f"""
        SELECT * FROM abha_consent_requests
        WHERE (ConsentRequestId = %s OR AbdmRequestId = %s OR TransactionId = %s){dir_sql}
        ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
    """, (lk, lk, lk, *dir_params))
    row = cur.fetchone()
    if row:
        return row
    if len(lk) >= 8:
        cur.execute(f"""
            SELECT * FROM abha_consent_requests
            WHERE ConsentArtefactIds LIKE %s{dir_sql}
            ORDER BY UpdatedDate DESC, CreatedDate DESC LIMIT 1
        """, (f"%{lk}%", *dir_params))
        return cur.fetchone()
    return None


def _merge_completed_steps(existing_json: str | None, step_record: dict | None) -> str:
    """Merge a step result dict (name, status, durationMs, timestamp, error?) into CompletedStepsJson without losing history."""
    steps: list[dict] = []
    if existing_json:
        try:
            parsed = json.loads(existing_json)
            if isinstance(parsed, list):
                steps = [s for s in parsed if isinstance(s, dict)]
        except Exception:
            steps = []
    if isinstance(step_record, dict) and step_record.get("name"):
        s_name = str(step_record["name"])
        rec = {
            "name": s_name,
            "status": str(step_record.get("status") or "COMPLETED"),
            "timestamp": str(step_record.get("timestamp") or now_iso()),
            "durationMs": int(step_record.get("durationMs") or 0),
        }
        if step_record.get("label"):
            rec["label"] = str(step_record["label"])
        if step_record.get("error"):
            rec["error"] = str(step_record["error"])[:500]
        replaced = False
        for i, old in enumerate(steps):
            if old.get("name") == s_name:
                old_status = str(old.get("status") or "").upper()
                new_status = str(rec.get("status") or "").upper()
                # Preserve original arrival timestamp for an already recorded completed/skipped step (Item 2)
                if old_status in C.PRESERVED_STEP_STATUSES and new_status != C.STATUS_FAILED:
                    if old.get("timestamp"):
                        rec["timestamp"] = old["timestamp"]
                    if old.get("durationMs") is not None:
                        rec["durationMs"] = old["durationMs"]
                    if old_status == C.STATUS_COMPLETED:
                        # Keep original COMPLETED status & timing if it had already executed earlier
                        rec["status"] = old["status"]
                steps[i] = rec
                replaced = True
                break
        if not replaced:
            steps.append(rec)
    return json.dumps(steps)


def save_consent_request(
    consent_request_id: str,
    patient_id: str,
    patient_abha_address: str,
    hip_id: str,
    purpose: dict | None,
    hi_types: list[str],
    date_from: str,
    date_to: str,
    access_mode: str = "VIEW",
    status: str = C.STATUS_REQUESTED,
    consent_artefact_ids: list[str] | None = None,
    abdm_request_id: str = "",
    flow_status: str = C.LABEL_HIU_CONSENT_INIT,
    flow_step: str = C.STEP_HIU_CONSENT_INIT,
    direction: str = "HIU",
) -> None:
    try:
        conn = get_db_connection()
        try:
            ts = now_iso()
            p_code = purpose.get("code", "") if purpose else ""
            p_text = purpose.get("text", "") if purpose else ""
            hi_types_str = json.dumps(hi_types or [])
            art_str = json.dumps(consent_artefact_ids or [])
            init_steps = json.dumps([{
                "name": flow_step,
                "label": flow_status,
                "status": C.STATUS_COMPLETED,
                "timestamp": ts,
                "durationMs": 0,
            }])
            sql = """
                INSERT INTO abha_consent_requests (
                    ConsentRequestId, PatientId, PatientAbhaAddress, HipId, PurposeCode, PurposeText,
                    HiTypes, DateFrom, DateTo, AccessMode, Status, ConsentArtefactIds, AbdmRequestId,
                    FlowStatus, FlowStep, CompletedStepsJson, StatusUpdatedAt, Direction,
                    CreatedDate, UpdatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    PatientAbhaAddress = VALUES(PatientAbhaAddress),
                    HipId = VALUES(HipId),
                    PurposeCode = VALUES(PurposeCode),
                    PurposeText = VALUES(PurposeText),
                    HiTypes = VALUES(HiTypes),
                    DateFrom = VALUES(DateFrom),
                    DateTo = VALUES(DateTo),
                    AccessMode = VALUES(AccessMode),
                    AbdmRequestId = IF(COALESCE(AbdmRequestId, '') = '', VALUES(AbdmRequestId), AbdmRequestId),
                    UpdatedDate = VALUES(UpdatedDate)
            """
            params = (
                consent_request_id, patient_id, patient_abha_address, hip_id, p_code, p_text,
                hi_types_str, date_from, date_to, access_mode, status, art_str, abdm_request_id,
                flow_status, flow_step, init_steps, ts, direction,
                ts, ts,
            )
            try:
                conn.execute(sql, params)
            except Exception:
                _ensure_table_columns(conn)
                conn.execute(sql, params)
            conn.commit()
            log.info("[MySQL] Saved Consent Request %s for patient %s (Status: %s)", consent_request_id, patient_id, status)
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not save consent request to MySQL: %s", e)


def get_consent_request(consent_request_id: str, *, direction_filter: tuple[str, ...] | None = None) -> dict | None:
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            try:
                r = _find_consent_row_conn(cur, consent_request_id, direction_filter=direction_filter)
            except Exception:
                _ensure_table_columns(conn)
                r = _find_consent_row_conn(cur, consent_request_id, direction_filter=direction_filter)
            if not r and consent_request_id:
                dir_sql = ""
                dir_params: tuple = ()
                if direction_filter:
                    placeholders = ", ".join(["%s"] * len(direction_filter))
                    dir_sql = f" AND COALESCE(Direction, 'HIU') IN ({placeholders})"
                    dir_params = tuple(direction_filter)
                cur.execute(f"""
                    SELECT * FROM abha_consent_requests
                    WHERE PatientId = %s{dir_sql}
                    ORDER BY CreatedDate DESC LIMIT 1
                """, (consent_request_id, *dir_params))
                r = cur.fetchone()
            if r:
                arts = json.loads(r["ConsentArtefactIds"]) if r["ConsentArtefactIds"] else []
                try:
                    steps = json.loads(r["CompletedStepsJson"]) if r.get("CompletedStepsJson") else []
                except Exception:
                    steps = []
                try:
                    ccs = json.loads(r["CareContextsJson"]) if r.get("CareContextsJson") else []
                except Exception:
                    ccs = []
                return {
                    "consentRequestId": r["ConsentRequestId"],
                    "patientId": r["PatientId"],
                    "patientAbhaAddress": r["PatientAbhaAddress"],
                    "hipId": r["HipId"],
                    "purpose": {"code": r["PurposeCode"], "text": r["PurposeText"]},
                    "hiTypes": json.loads(r["HiTypes"]) if r["HiTypes"] else [],
                    "careContexts": ccs if isinstance(ccs, list) else [],
                    "dateRange": {"from": r["DateFrom"], "to": r["DateTo"]},
                    "accessMode": r["AccessMode"],
                    "status": r["Status"],
                    "consentArtefactIds": arts,
                    "abdmRequestId": r["AbdmRequestId"],
                    "flowStatus": r.get("FlowStatus") or "",
                    "flowStep": r.get("FlowStep") or "",
                    "transactionId": r.get("TransactionId") or "",
                    "completedSteps": steps if isinstance(steps, list) else [],
                    "lastError": r.get("LastError") or "",
                    "statusUpdatedAt": r.get("StatusUpdatedAt") or "",
                    "direction": r.get("Direction") or "HIU",
                    "createdDate": r["CreatedDate"],
                    "updatedDate": r["UpdatedDate"],
                }
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not fetch consent request from MySQL: %s", e)
    return None


def update_consent_flow_state(
    consent_or_req_id: str,
    flow_step: str,
    flow_status: str,
    *,
    status: str | None = None,
    transaction_id: str | None = None,
    last_error: str | None = None,
    step_record: dict | None = None,
    direction: str | None = None,
    direction_filter: tuple[str, ...] | None = None,
    clear_error: bool = False,
    force: bool = False,
    allow_from_failed: bool = False,
) -> bool:
    """
    Monotonically advance a consent request row in place by ConsentRequestId.
    - Rejects moving backwards in FLOW_STEP_ORDER unless force=True or FAILED/PATIENT_DECISION.
    - Always persists step_record into CompletedStepsJson and TransactionId if supplied.
    Returns True if FlowStep/FlowStatus advanced (or was forced), False if rejected/not found.
    """
    lk = str(consent_or_req_id or "").strip()
    if not lk:
        return False
    ts = now_iso()
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            try:
                row = _find_consent_row_conn(cur, lk, direction_filter=direction_filter)
            except Exception:
                _ensure_table_columns(conn)
                row = _find_consent_row_conn(cur, lk, direction_filter=direction_filter)
            if not row:
                return False

            crid = row["ConsentRequestId"]
            cur_step = str(row.get("FlowStep") or "").strip()
            cur_raw_status = str(row.get("Status") or "").upper()
            new_steps_json = _merge_completed_steps(row.get("CompletedStepsJson"), step_record)

            is_override = (
                flow_step == C.STEP_PATIENT_DECISION
                or flow_step.startswith(C.STATUS_FAILED)
                or force
            )
            cur_is_failed = cur_step.startswith(C.STATUS_FAILED) or cur_raw_status == C.STATUS_FAILED
            can_advance = True
            if not is_override:
                if cur_step == C.STEP_PATIENT_DECISION:
                    can_advance = False
                elif cur_is_failed and not allow_from_failed and flow_step not in (C.STEP_HIU_CONSENT_GRANTED, C.STEP_COMPLETED):
                    can_advance = False
                elif cur_step in FLOW_STEP_ORDER and flow_step in FLOW_STEP_ORDER:
                    if FLOW_STEP_ORDER[flow_step] < FLOW_STEP_ORDER[cur_step]:
                        can_advance = False

            eff_step = flow_step if can_advance else cur_step
            eff_flow_status = flow_status if can_advance else (row.get("FlowStatus") or flow_status)
            eff_status = status if (status and (can_advance or is_override)) else row.get("Status")
            eff_txn = transaction_id or row.get("TransactionId")
            eff_dir = direction or row.get("Direction") or "HIU"

            if clear_error and can_advance:
                eff_last_err = None
                err_sql = ", ErrorSource = NULL, ErrorCode = NULL, ErrorMessage = NULL, ErrorAt = NULL"
            elif last_error is not None:
                eff_last_err = str(last_error)[:1000]
                err_sql = ""
            else:
                eff_last_err = row.get("LastError")
                err_sql = ""

            conn.execute(f"""
                UPDATE abha_consent_requests
                SET Status = %s,
                    FlowStatus = %s,
                    FlowStep = %s,
                    TransactionId = %s,
                    CompletedStepsJson = %s,
                    LastError = %s,
                    StatusUpdatedAt = %s,
                    Direction = %s,
                    SweepAttempts = IF(%s, 0, COALESCE(SweepAttempts, 0)),
                    UpdatedDate = %s{err_sql}
                WHERE ConsentRequestId = %s
            """, (
                eff_status, eff_flow_status, eff_step, eff_txn,
                new_steps_json, eff_last_err, ts, eff_dir,
                1 if (clear_error and can_advance) else 0, ts, crid
            ))
            conn.commit()
            return can_advance
    except Exception as e:
        log.warning("Could not update consent flow state for %s: %s", lk, e)
        return False


def attach_consent_transaction_id(
    consent_or_req_id: str,
    transaction_id: str,
    *,
    direction_filter: tuple[str, ...] | None = ("HIP",),
) -> bool:
    """Attach TransactionId onto matching consent request row without regressing or overwriting FlowStep/FlowStatus."""
    lk = str(consent_or_req_id or "").strip()
    tid = str(transaction_id or "").strip()
    if not lk or not tid:
        return False
    ts = now_iso()
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            row = _find_consent_row_conn(cur, lk, direction_filter=direction_filter)
            if not row and direction_filter:
                row = _find_consent_row_conn(cur, lk)
            if not row:
                return False
            crid = row["ConsentRequestId"]
            conn.execute(
                "UPDATE abha_consent_requests SET TransactionId = %s, UpdatedDate = %s WHERE ConsentRequestId = %s",
                (tid, ts, crid),
            )
            conn.commit()
            return True
    except Exception as e:
        log.warning("Could not attach TransactionId for %s: %s", lk, e)
        return False


def upsert_hip_consent_row(
    consent_id: str,
    consent_request_id: str | None = None,
    patient_id: str | None = None,
    patient_abha_address: str = "",
    hip_id: str = "",
    hi_types: list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    care_contexts: list[dict] | None = None,
) -> str:
    """
    Ensure a dedicated Direction='HIP' row exists for an inbound HIP consent notification
    without merging into or overwriting any HIU ConsentRequest row.
    Always uses the prefixed PK `hip-<consentId>` (Change 2).
    Uses INSERT ... ON DUPLICATE KEY UPDATE and preserves existing step timestamps.
    Returns the canonical HIP ConsentRequestId PK (`hip-<consentId>`).
    """
    cid = str(consent_id or "").strip()
    crid_cand = str(consent_request_id or "").strip()
    ts = now_iso()
    step_rec = {
        "name": C.STEP_HIP_CONSENT_RECEIVED,
        "label": C.LABEL_HIP_CONSENT_RECEIVED,
        "status": C.STATUS_COMPLETED,
        "timestamp": ts,
        "durationMs": 0,
    }
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            base_hip_id = cid or crid_cand
            prefixed_id = base_hip_id if base_hip_id.startswith("hip-") else f"hip-{base_hip_id}"
            row = None
            for lk in (prefixed_id, cid, crid_cand):
                if lk:
                    try:
                        row = _find_consent_row_conn(cur, lk, direction_filter=("HIP",))
                    except Exception:
                        _ensure_table_columns(conn)
                        row = _find_consent_row_conn(cur, lk, direction_filter=("HIP",))
                    if row:
                        break
            if row:
                canon_id = row["ConsentRequestId"]
                try:
                    arts = json.loads(row.get("ConsentArtefactIds") or "[]")
                    if not isinstance(arts, list):
                        arts = []
                except Exception:
                    arts = []
                if cid and cid not in arts:
                    arts.append(cid)
                cur_step = str(row.get("FlowStep") or "")
                can_advance = (
                    cur_step in FLOW_STEP_ORDER
                    and FLOW_STEP_ORDER[cur_step] < FLOW_STEP_ORDER[C.STEP_HIP_CONSENT_RECEIVED]
                ) or (not cur_step)
                eff_step = C.STEP_HIP_CONSENT_RECEIVED if can_advance else cur_step
                eff_flow_status = C.LABEL_HIP_CONSENT_RECEIVED if can_advance else (row.get("FlowStatus") or C.LABEL_HIP_CONSENT_RECEIVED)
                eff_status = row.get("Status")
                if eff_status == C.STATUS_REQUESTED:
                    eff_status = C.STATUS_GRANTED
                steps_json = _merge_completed_steps(row.get("CompletedStepsJson"), step_rec)
                ccs_json = json.dumps(care_contexts) if care_contexts else (row.get("CareContextsJson") or "[]")
                conn.execute("""
                    UPDATE abha_consent_requests
                    SET Status = %s,
                        ConsentArtefactIds = %s,
                        Direction = 'HIP',
                        FlowStep = %s,
                        FlowStatus = %s,
                        CompletedStepsJson = %s,
                        CareContextsJson = %s,
                        StatusUpdatedAt = %s,
                        UpdatedDate = %s
                    WHERE ConsentRequestId = %s
                """, (
                    eff_status or C.STATUS_GRANTED, json.dumps(arts),
                    eff_step, eff_flow_status, steps_json, ccs_json, ts, ts, canon_id
                ))
                conn.commit()
                return canon_id

            canon_id = prefixed_id
            arts_json = json.dumps([cid] if cid else [])
            hi_json = json.dumps(hi_types or [])
            ccs_json = json.dumps(care_contexts or [])
            steps_json = _merge_completed_steps(None, step_rec)
            eff_hip = hip_id or config.HIP_ID
            eff_pid = str(patient_id or "")
            conn.execute("""
                INSERT INTO abha_consent_requests (
                    ConsentRequestId, PatientId, PatientAbhaAddress, HipId,
                    HiTypes, DateFrom, DateTo, AccessMode, Status, ConsentArtefactIds,
                    FlowStatus, FlowStep, CompletedStepsJson, CareContextsJson, StatusUpdatedAt, Direction,
                    CreatedDate, UpdatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'VIEW', 'GRANTED', %s, 'Consent notified to HIP', 'HIP_CONSENT_RECEIVED', %s, %s, %s, 'HIP', %s, %s)
                ON DUPLICATE KEY UPDATE
                    PatientId = IF(COALESCE(PatientId, '') = '', VALUES(PatientId), PatientId),
                    PatientAbhaAddress = IF(COALESCE(PatientAbhaAddress, '') = '', VALUES(PatientAbhaAddress), PatientAbhaAddress),
                    ConsentArtefactIds = IF(COALESCE(ConsentArtefactIds, '') IN ('', '[]'), VALUES(ConsentArtefactIds), ConsentArtefactIds),
                    CareContextsJson = IF(COALESCE(VALUES(CareContextsJson), '') IN ('', '[]'), CareContextsJson, VALUES(CareContextsJson)),
                    Direction = 'HIP',
                    StatusUpdatedAt = VALUES(StatusUpdatedAt),
                    UpdatedDate = VALUES(UpdatedDate)
            """, (
                canon_id, eff_pid, patient_abha_address, eff_hip,
                hi_json, date_from, date_to, arts_json,
                steps_json, ccs_json, ts, ts, ts
            ))
            conn.commit()
            return canon_id
    except Exception as e:
        log.warning("Could not upsert HIP consent row for %s: %s", cid or crid_cand, e)
        fallback_base = cid or crid_cand
        return fallback_base if (not fallback_base or fallback_base.startswith("hip-")) else f"hip-{fallback_base}"


def record_hiu_data_received_on_consent(
    transaction_id: str,
    patient_id: str = "",
    consent_artefact_id: str = "",
    record_count: int = 0,
    consent_request_id: str = "",
) -> None:
    """
    Mark matching HIU/BOTH consent request row as COMPLETED ('Health information received')
    strictly by consentRequestId, transactionId, or consentArtefactId (no PatientId fallback — Item 7).
    """
    ts = now_iso()
    step_rec = {
        "name": C.STEP_COMPLETED,
        "label": C.LABEL_COMPLETED,
        "status": C.STATUS_COMPLETED,
        "timestamp": ts,
        "durationMs": 0,
    }
    for candidate in (consent_request_id, transaction_id, consent_artefact_id):
        if candidate:
            ok = update_consent_flow_state(
                candidate,
                C.STEP_COMPLETED,
                C.LABEL_COMPLETED,
                status=C.STATUS_GRANTED,
                transaction_id=transaction_id or None,
                step_record=step_rec,
                direction_filter=("HIU", "BOTH"),
                clear_error=True,
                allow_from_failed=True,
            )
            if ok:
                return


def claim_consent_flow_lock(consent_request_id: str, owner_token: str, stale_after_sec: int = 300) -> bool:
    """
    Process-safe MySQL-side atomic lock for multi-worker Uvicorn / horizontal scale.
    Uses MySQL DATETIME + UTC_TIMESTAMP() comparisons and CLIENT.FOUND_ROWS (matched rows)
    so claim status is timezone-uniform and independent of 1-second changed-row collisions.
    """
    crid = str(consent_request_id or "").strip()
    owner = str(owner_token or "").strip()
    if not crid or not owner:
        return True
    ttl_sec = max(1, int(stale_after_sec))
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            sql = """
                UPDATE abha_consent_requests
                SET FlowLockedBy = %s, FlowLockedAt = UTC_TIMESTAMP()
                WHERE ConsentRequestId = %s
                  AND (
                      FlowLockedBy IS NULL
                      OR FlowLockedBy = ''
                      OR FlowLockedBy = %s
                      OR FlowLockedAt IS NULL
                      OR FlowLockedAt < DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)
                  )
            """
            try:
                cur.execute(sql, (owner, crid, owner, ttl_sec))
            except Exception:
                _ensure_table_columns(conn)
                cur.execute(sql, (owner, crid, owner, ttl_sec))
            conn.commit()
            return int(cur.rowcount or 0) > 0
    except Exception as e:
        log.warning("Could not claim DB flow lock for %s: %s", crid, e)
        return False


def refresh_consent_flow_lock(consent_request_id: str, owner_token: str) -> bool:
    """Extend FlowLockedAt to UTC_TIMESTAMP() after a completed step while still owned by owner_token."""
    crid = str(consent_request_id or "").strip()
    owner = str(owner_token or "").strip()
    if not crid or not owner:
        return False
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE abha_consent_requests SET FlowLockedAt = UTC_TIMESTAMP() WHERE ConsentRequestId = %s AND FlowLockedBy = %s",
                (crid, owner),
            )
            conn.commit()
            return int(cur.rowcount or 0) > 0
    except Exception as e:
        log.warning("Could not refresh DB flow lock for %s: %s", crid, e)
        return False


def release_consent_flow_lock(consent_request_id: str, owner_token: str) -> bool:
    """Owner-checked DB lock release (only clears if FlowLockedBy matches owner_token)."""
    crid = str(consent_request_id or "").strip()
    owner = str(owner_token or "").strip()
    if not crid or not owner:
        return False
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE abha_consent_requests SET FlowLockedBy = NULL, FlowLockedAt = NULL WHERE ConsentRequestId = %s AND FlowLockedBy = %s",
                (crid, owner),
            )
            conn.commit()
            return int(cur.rowcount or 0) > 0
    except Exception as e:
        log.warning("Could not release DB flow lock for %s: %s", crid, e)
        return False


def list_stale_hiu_consent_requests(stale_after_sec: int = 300, min_age_sec: int = 0) -> list[str]:
    """
    Return ConsentRequestIds for HIU/BOTH rows left mid-chain at HIU_CONSENT_GRANTED/STATUS/ARTEFACT
    with no active worker lock (or stale DATETIME lock after crash/restart).
    When min_age_sec > 0, requires row age >= min_age_sec so fresh callbacks are not double-picked.
    Never picks up FAILED*, COMPLETED, or PATIENT_DECISION rows.
    """
    ttl_sec = max(1, int(stale_after_sec))
    age_sec = max(0, int(min_age_sec))
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            age_sql = ""
            params: tuple = (ttl_sec,)
            if age_sec > 0:
                age_sql = """
                  AND STR_TO_DATE(
                        SUBSTRING(COALESCE(NULLIF(StatusUpdatedAt, ''), NULLIF(UpdatedDate, ''), CreatedDate), 1, 19),
                        '%%Y-%%m-%%dT%%H:%%i:%%s'
                      ) <= DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)
                """
                params = (ttl_sec, age_sec)
            sql = f"""
                SELECT ConsentRequestId FROM abha_consent_requests
                WHERE Direction IN ('HIU', 'BOTH')
                  AND Status = 'GRANTED'
                  AND FlowStep IN ('HIU_CONSENT_GRANTED', 'HIU_CONSENT_STATUS', 'HIU_CONSENT_ARTEFACT')
                  AND (
                      FlowLockedBy IS NULL
                      OR FlowLockedBy = ''
                      OR FlowLockedAt IS NULL
                      OR FlowLockedAt < DATE_SUB(UTC_TIMESTAMP(), INTERVAL %s SECOND)
                  )
                  {age_sql}
                ORDER BY UpdatedDate ASC LIMIT 50
            """
            try:
                cur.execute(sql, params)
            except Exception:
                _ensure_table_columns(conn)
                cur.execute(sql, params)
            return [str(r["ConsentRequestId"]) for r in cur.fetchall() if r.get("ConsentRequestId")]
    except Exception as e:
        log.warning("Could not list stale HIU consent requests: %s", e)
        return []


def record_hiu_sweep_attempt(consent_request_id: str, max_attempts: int) -> str:
    """
    Track periodic sweep attempts for a stuck HIU consent row.
    Returns 'RETRY' and increments SweepAttempts if attempts < max_attempts;
    otherwise marks the row FAILED (SWEEP_MAX_ATTEMPTS_EXCEEDED) and returns 'EXHAUSTED'.
    """
    crid = str(consent_request_id or "").strip()
    limit = max(1, int(max_attempts))
    if not crid:
        return "RETRY"
    ts = now_iso()
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT SweepAttempts, FlowStep, Status FROM abha_consent_requests WHERE ConsentRequestId = %s FOR UPDATE",
                    (crid,),
                )
            except Exception:
                _ensure_table_columns(conn)
                cur.execute(
                    "SELECT SweepAttempts, FlowStep, Status FROM abha_consent_requests WHERE ConsentRequestId = %s FOR UPDATE",
                    (crid,),
                )
            row = cur.fetchone()
            if not row:
                return "EXHAUSTED"
            attempts = int(row.get("SweepAttempts") or 0)
            if attempts >= limit:
                err_msg = (
                    f"HIU auto-flow recovery stopped after exceeding maximum {limit} periodic sweep attempt(s); "
                    "click Resume HIU to retry."
                )
                cur.execute(
                    """
                    UPDATE abha_consent_requests
                    SET Status = %s,
                        FlowStep = %s,
                        FlowStatus = %s,
                        ErrorSource = %s,
                        ErrorCode = %s,
                        ErrorMessage = %s,
                        LastError = %s,
                        ErrorAt = %s,
                        StatusUpdatedAt = %s,
                        UpdatedDate = %s,
                        FlowLockedBy = NULL,
                        FlowLockedAt = NULL
                    WHERE ConsentRequestId = %s
                    """,
                    (
                        C.STATUS_FAILED,
                        f"{C.STATUS_FAILED}:SWEEP_EXHAUSTED",
                        f"{C.STATUS_FAILED} (SWEEP_EXHAUSTED)",
                        "TECHNICAL_ERROR",
                        "SWEEP_MAX_ATTEMPTS_EXCEEDED",
                        err_msg,
                        err_msg,
                        ts,
                        ts,
                        ts,
                        crid,
                    ),
                )
                conn.commit()
                log.error("[HIU-SWEEP] Consent %s reached max sweep attempts (%d); marked FAILED.", crid, limit)
                return "EXHAUSTED"
            cur.execute(
                "UPDATE abha_consent_requests SET SweepAttempts = %s, UpdatedDate = %s WHERE ConsentRequestId = %s",
                (attempts + 1, ts, crid),
            )
            conn.commit()
            return "RETRY"
    except Exception as e:
        log.warning("Could not update sweep attempt counter for %s: %s", crid, e)
        return "RETRY"


def extract_error_details(raw_err: Any, fallback_code: str = "") -> tuple[str, str]:
    """Normalize ABDM or middleware error payloads into (error_code, error_message)."""
    if isinstance(raw_err, dict):
        inner = raw_err.get("error") if isinstance(raw_err.get("error"), dict) else raw_err
        code = str(inner.get("code") or raw_err.get("code") or fallback_code or "").strip()
        msg = str(inner.get("message") or raw_err.get("message") or raw_err.get("reason") or "").strip()
        if msg:
            return code, msg[:500]
        return code, json.dumps(raw_err)[:500]
    if isinstance(raw_err, list) and raw_err:
        return extract_error_details(raw_err[0], fallback_code)
    text = str(raw_err or "").strip()
    if text.startswith("{") or text.startswith("["):
        try:
            return extract_error_details(json.loads(text), fallback_code)
        except Exception:
            pass
    return fallback_code, text[:500]


def save_consent_error(
    consent_or_req_id: str,
    error_source: str,
    error_code: str = "",
    error_message: str = "",
    status: str | None = "FAILED",
    flow_step: str | None = None,
    flow_status: str | None = None,
    step_record: dict | None = None,
) -> None:
    """Persist ABDM_ERROR or TECHNICAL_ERROR details on a consent request row."""
    lookup = str(consent_or_req_id or "").strip()
    if not lookup:
        return
    ts = now_iso()
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            row = _find_consent_row_conn(cur, lookup)
            if not row:
                return
            crid = row["ConsentRequestId"]
            new_steps = _merge_completed_steps(row.get("CompletedStepsJson"), step_record)
            eff_flow_step = flow_step or ("FAILED" if status == "FAILED" else row.get("FlowStep"))
            eff_flow_status = flow_status or (f"FAILED ({flow_step})" if flow_step and not str(flow_step).startswith("FAILED") else ("FAILED" if status == "FAILED" else row.get("FlowStatus")))
            if status:
                conn.execute("""
                    UPDATE abha_consent_requests
                    SET Status = %s, ErrorSource = %s, ErrorCode = %s, ErrorMessage = %s, ErrorAt = %s,
                        FlowStep = %s, FlowStatus = %s, LastError = %s, CompletedStepsJson = %s, StatusUpdatedAt = %s, UpdatedDate = %s
                    WHERE ConsentRequestId = %s
                """, (
                    status, error_source, error_code[:64], error_message[:1000], ts,
                    eff_flow_step, eff_flow_status, error_message[:1000], new_steps, ts, ts, crid
                ))
            else:
                conn.execute("""
                    UPDATE abha_consent_requests
                    SET ErrorSource = %s, ErrorCode = %s, ErrorMessage = %s, ErrorAt = %s,
                        LastError = %s, CompletedStepsJson = %s, StatusUpdatedAt = %s, UpdatedDate = %s
                    WHERE ConsentRequestId = %s
                """, (
                    error_source, error_code[:64], error_message[:1000], ts,
                    error_message[:1000], new_steps, ts, ts, crid
                ))
            conn.commit()
    except Exception as e:
        log.warning("Could not save consent error in DB: %s", e)


def save_transfer_error(
    txn_or_req_id: str,
    error_source: str,
    error_code: str = "",
    error_message: str = "",
    status: str | None = "FAILED",
) -> None:
    """Persist ABDM_ERROR or TECHNICAL_ERROR details on a health information transfer row."""
    lookup = str(txn_or_req_id or "").strip()
    if not lookup:
        return
    ts = now_iso()
    cached = health_info_transfers.get(lookup)
    if isinstance(cached, dict):
        if status:
            cached["status"] = status
        cached["errorSource"] = error_source
        cached["errorCode"] = error_code
        cached["errorMessage"] = error_message
        cached["errorAt"] = ts
    try:
        with get_db_connection() as conn:
            if status:
                conn.execute("""
                    UPDATE abha_health_information_transfers
                    SET Status = %s, ErrorSource = %s, ErrorCode = %s, ErrorMessage = %s, ErrorAt = %s, UpdatedDate = %s
                    WHERE TransactionId = %s OR RequestId = %s
                """, (status, error_source, error_code[:64], error_message[:1000], ts, ts, lookup, lookup))
            else:
                conn.execute("""
                    UPDATE abha_health_information_transfers
                    SET ErrorSource = %s, ErrorCode = %s, ErrorMessage = %s, ErrorAt = %s, UpdatedDate = %s
                    WHERE TransactionId = %s OR RequestId = %s
                """, (error_source, error_code[:64], error_message[:1000], ts, ts, lookup, lookup))
            conn.commit()
    except Exception as e:
        log.warning("Could not save transfer error in DB: %s", e)


def update_consent_status(consent_request_id: str, status: str, consent_artefact_ids: list[str] | None = None) -> None:
    """Update consent Status/Artefacts AND advance FlowStatus/FlowStep monotonically without moving backwards."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            row = _find_consent_row_conn(cur, consent_request_id, direction_filter=("HIU", "BOTH"))
            if not row:
                row = _find_consent_row_conn(cur, consent_request_id)
            if not row:
                return
            crid = row["ConsentRequestId"]
            ts = now_iso()
            st_upper = str(status or "").upper()
            art_str = json.dumps(consent_artefact_ids or [])

            cur_step = str(row.get("FlowStep") or "").strip()
            target_step = None
            target_flow_status = None
            if st_upper == C.STATUS_GRANTED:
                target_step = C.STEP_HIU_CONSENT_GRANTED
                target_flow_status = C.LABEL_HIU_CONSENT_GRANTED
            elif st_upper in C.PATIENT_DECISION_STATUSES:
                target_step = C.STEP_PATIENT_DECISION
                target_flow_status = f"Consent {st_upper.title()} by Patient" if st_upper == C.STATUS_DENIED else f"Consent {st_upper.title()}"

            can_advance = True
            if target_step == C.STEP_HIU_CONSENT_GRANTED:
                if cur_step == C.STEP_PATIENT_DECISION:
                    can_advance = False
                elif cur_step in FLOW_STEP_ORDER and FLOW_STEP_ORDER[cur_step] > FLOW_STEP_ORDER[C.STEP_HIU_CONSENT_GRANTED]:
                    can_advance = False

            eff_step = target_step if (target_step and can_advance) else cur_step
            eff_flow_status = target_flow_status if (target_flow_status and can_advance) else (row.get("FlowStatus") or target_flow_status)
            step_rec = (
                {"name": target_step, "label": target_flow_status, "status": C.STATUS_COMPLETED, "timestamp": ts, "durationMs": 0}
                if (target_step and can_advance)
                else None
            )
            new_steps = _merge_completed_steps(row.get("CompletedStepsJson"), step_rec)
            eff_dir = str(row.get("Direction") or "HIU").upper()
            eff_txn = row.get("TransactionId")
            eff_ccs_json = row.get("CareContextsJson")

            # Never downgrade an already GRANTED/COMPLETED consent back on late notifications
            eff_raw_status = status
            if st_upper == C.STATUS_GRANTED or target_step == C.STEP_PATIENT_DECISION or row.get("Status") in (None, "", C.STATUS_REQUESTED):
                eff_raw_status = status
            else:
                eff_raw_status = row.get("Status")

            clear_err = st_upper in (C.STATUS_GRANTED, C.STATUS_COMPLETED)
            if clear_err:
                conn.execute("""
                    UPDATE abha_consent_requests
                    SET Status = %s, ConsentArtefactIds = CASE WHEN %s != '[]' THEN %s ELSE ConsentArtefactIds END,
                        Direction = %s, TransactionId = %s, CareContextsJson = %s,
                        FlowStep = %s, FlowStatus = %s, CompletedStepsJson = %s, LastError = NULL, StatusUpdatedAt = %s,
                        ErrorSource = NULL, ErrorCode = NULL, ErrorMessage = NULL, ErrorAt = NULL, UpdatedDate = %s
                    WHERE ConsentRequestId = %s
                """, (eff_raw_status, art_str, art_str, eff_dir, eff_txn, eff_ccs_json, eff_step, eff_flow_status, new_steps, ts, ts, crid))
            else:
                conn.execute("""
                    UPDATE abha_consent_requests
                    SET Status = %s, ConsentArtefactIds = CASE WHEN %s != '[]' THEN %s ELSE ConsentArtefactIds END,
                        Direction = %s, TransactionId = %s, CareContextsJson = %s,
                        FlowStep = %s, FlowStatus = %s, CompletedStepsJson = %s, StatusUpdatedAt = %s, UpdatedDate = %s
                    WHERE ConsentRequestId = %s
                """, (eff_raw_status, art_str, art_str, eff_dir, eff_txn, eff_ccs_json, eff_step, eff_flow_status, new_steps, ts, ts, crid))
            conn.commit()
            log.info("[MySQL] Updated Consent Request %s status to %s (FlowStep=%s)", crid, eff_raw_status, eff_step)
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not update consent status in MySQL: %s", e)


health_info_transfers: dict[str, dict] = {}


def _is_mysql_deadlock_or_lock_wait(exc: Exception) -> bool:
    """Return True when MySQL raised ER_LOCK_DEADLOCK (1213) or ER_LOCK_WAIT_TIMEOUT (1205)."""
    cur_exc: Any = exc
    seen: set[int] = set()
    while cur_exc is not None and id(cur_exc) not in seen:
        seen.add(id(cur_exc))
        args = getattr(cur_exc, "args", ()) or ()
        if args and isinstance(args[0], int) and args[0] in (1213, 1205):
            return True
        msg = str(cur_exc).lower()
        if "1213" in msg or "1205" in msg or "deadlock" in msg or "lock wait timeout" in msg:
            return True
        cur_exc = getattr(cur_exc, "__cause__", None) or getattr(cur_exc, "__context__", None)
    return False


def save_health_information_transfer(
    transaction_id: str,
    request_id: str,
    patient_id: str,
    consent_artefact_id: str,
    date_from: str,
    date_to: str,
    status: str = "REQUESTED",
    record_count: int = 0,
    received_at: str | None = None,
    data_push_url: str = "",
) -> None:
    ts = now_iso()
    rx_at = received_at or ts
    entry = {
        "transactionId": transaction_id,
        "requestId": request_id,
        "patientId": str(patient_id),
        "consentArtefactId": consent_artefact_id,
        "dateRange": {"from": date_from, "to": date_to},
        "dataPushUrl": data_push_url or "",
        "status": status,
        "recordCount": record_count,
        "receivedAt": rx_at,
        "createdDate": ts,
    }
    health_info_transfers[transaction_id] = entry
    if request_id:
        health_info_transfers[request_id] = entry
    if patient_id:
        health_info_transfers[f"PAT:{patient_id}"] = entry

    sql = """
        INSERT INTO abha_health_information_transfers (
            TransactionId, RequestId, PatientId, ConsentArtefactId, DateFrom, DateTo,
            DataPushUrl, Status, RecordCount, ReceivedAt, CreatedDate, UpdatedDate
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            RequestId = IF(COALESCE(VALUES(RequestId), '') = '', RequestId, VALUES(RequestId)),
            PatientId = IF(COALESCE(VALUES(PatientId), '') = '', PatientId, VALUES(PatientId)),
            ConsentArtefactId = IF(COALESCE(VALUES(ConsentArtefactId), '') = '', ConsentArtefactId, VALUES(ConsentArtefactId)),
            DateFrom = IF(COALESCE(VALUES(DateFrom), '') = '', DateFrom, VALUES(DateFrom)),
            DateTo = IF(COALESCE(VALUES(DateTo), '') = '', DateTo, VALUES(DateTo)),
            DataPushUrl = IF(COALESCE(VALUES(DataPushUrl), '') = '', DataPushUrl, VALUES(DataPushUrl)),
            Status = VALUES(Status),
            RecordCount = VALUES(RecordCount),
            ReceivedAt = VALUES(ReceivedAt),
            UpdatedDate = VALUES(UpdatedDate)
    """
    params = (
        transaction_id, request_id, str(patient_id), consent_artefact_id, date_from, date_to,
        data_push_url, status, record_count, rx_at, ts, ts
    )
    max_attempts = max(1, int(config.ABDM_REKEY_MAX_ATTEMPTS))
    backoff_base = max(0.01, float(config.ABDM_REKEY_RETRY_BACKOFF_SECONDS))
    for attempt in range(1, max_attempts + 1):
        try:
            with get_db_connection() as conn:
                try:
                    conn.execute(sql, params)
                except Exception as col_exc:
                    if _is_mysql_deadlock_or_lock_wait(col_exc):
                        raise
                    _ensure_table_columns(conn)
                    conn.execute(sql, params)
                conn.commit()
                log.info("[MySQL] Saved Health Information Transfer %s (Status: %s)", transaction_id, status)
                return
        except Exception as e:
            if _is_mysql_deadlock_or_lock_wait(e) and attempt < max_attempts:
                time.sleep(backoff_base * attempt)
                continue
            log.warning("Could not save health info transfer to DB: %s", e)
            return


def update_health_information_transfer_status(
    transaction_id: str,
    status: str,
    record_count: int | None = None,
    received_at: str | None = None,
) -> None:
    """Keep both in-memory cache and DB updated when a transfer progresses/completes."""
    ts = now_iso()
    cached = health_info_transfers.get(transaction_id)
    if isinstance(cached, dict):
        cached["status"] = status
        if record_count is not None:
            cached["recordCount"] = record_count
        if received_at is not None:
            cached["receivedAt"] = received_at
        if status == "COMPLETED":
            for k in ("errorSource", "errorCode", "errorMessage", "errorAt"):
                cached.pop(k, None)
    try:
        conn = get_db_connection()
        try:
            clear_err = ", ErrorSource = NULL, ErrorCode = NULL, ErrorMessage = NULL, ErrorAt = NULL" if status == "COMPLETED" else ""
            if record_count is not None and received_at is not None:
                conn.execute(
                    f"UPDATE abha_health_information_transfers SET Status = %s, RecordCount = %s, ReceivedAt = %s, UpdatedDate = %s{clear_err} WHERE TransactionId = %s",
                    (status, record_count, received_at, ts, transaction_id),
                )
            elif record_count is not None:
                conn.execute(
                    f"UPDATE abha_health_information_transfers SET Status = %s, RecordCount = %s, UpdatedDate = %s{clear_err} WHERE TransactionId = %s",
                    (status, record_count, ts, transaction_id),
                )
            else:
                conn.execute(
                    f"UPDATE abha_health_information_transfers SET Status = %s, UpdatedDate = %s{clear_err} WHERE TransactionId = %s",
                    (status, ts, transaction_id),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not update health transfer status in DB: %s", e)


def _is_transfer_placeholder(val: Any, *extra_placeholders: str) -> bool:
    s = str(val or "").strip()
    if not s or s.lower() in ("none", "null", "undefined", "-", "unknown", "placeholder"):
        return True
    return bool(extra_placeholders and s in extra_placeholders)


def _merge_transfer_field(dest_val: Any, prov_val: Any, *extra_placeholders: str) -> str:
    if not _is_transfer_placeholder(dest_val, *extra_placeholders):
        return str(dest_val).strip()
    if not _is_transfer_placeholder(prov_val):
        return str(prov_val).strip()
    return str(dest_val or "").strip()


def _merge_hiu_key_sessions_conn(
    cur,
    *,
    lookup: str,
    old_tid: str,
    new_tid: str,
    patient_id: str,
    ts: str,
) -> None:
    """Copy/merge HIU Fidelius keys to HIU_KEY:<new_tid> within the caller's DB transaction."""
    cand_keys = [f"HIU_KEY:{new_tid}"]
    for ref in (old_tid, lookup):
        if ref and ref != new_tid:
            k = f"HIU_KEY:{ref}"
            if k not in cand_keys:
                cand_keys.append(k)
    placeholders = ", ".join(["%s"] * len(cand_keys))
    cur.execute(
        f"SELECT SessionKey, TxnId, PatientId, DataJson FROM abha_otp_sessions WHERE SessionKey IN ({placeholders}) FOR UPDATE",
        tuple(cand_keys),
    )
    by_key: dict[str, dict] = {}
    for row in cur.fetchall():
        raw_dj = row.get("DataJson")
        parsed: dict = {}
        if isinstance(raw_dj, str) and raw_dj.strip():
            try:
                v = json.loads(raw_dj)
                if isinstance(v, dict):
                    parsed = v
            except Exception:
                parsed = {}
        elif isinstance(raw_dj, dict):
            parsed = raw_dj
        by_key[row["SessionKey"]] = parsed

    merged_km: dict[str, Any] = {}
    # Start from new_tid session (if present) and fill/prefer priv/pub/nonce from provisional key(s)
    new_km = by_key.get(f"HIU_KEY:{new_tid}") or {}
    merged_km.update(new_km)
    for k in cand_keys:
        if k == f"HIU_KEY:{new_tid}":
            continue
        src_km = by_key.get(k) or {}
        for fld, fval in src_km.items():
            if fval and (fld == "priv" or not merged_km.get(fld)):
                merged_km[fld] = fval
    if not (merged_km.get("priv") or merged_km.get("pub")):
        return
    merged_km["txnId"] = new_tid
    if patient_id and not merged_km.get("patientId"):
        merged_km["patientId"] = patient_id
    cur.execute(
        """
        INSERT INTO abha_otp_sessions (SessionKey, TxnId, PatientId, ABHANumber, Mobile, DataJson, CreatedDate)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            TxnId = VALUES(TxnId),
            PatientId = COALESCE(NULLIF(VALUES(PatientId), ''), PatientId),
            DataJson = VALUES(DataJson)
        """,
        (f"HIU_KEY:{new_tid}", new_tid, patient_id or None, None, None, json.dumps(merged_km), ts),
    )


def rekey_health_information_transfer(
    request_or_old_txn_id: str,
    new_txn_id: str,
    status: str | None = None,
) -> dict | None:
    """
    Replace or collision-merge a provisional local TransactionId with ABDM Gateway's real
    transactionId received on POST /api/v3/hiu/health-information/on-request, copying HIU
    Fidelius keys and updating the parent HIU consent row inside a single DB transaction.
    """
    lookup = str(request_or_old_txn_id or "").strip()
    new_tid = str(new_txn_id or "").strip()
    if not new_tid:
        return None

    old_tid = ""
    merged_entry: dict | None = None
    max_attempts = max(1, int(config.ABDM_REKEY_MAX_ATTEMPTS))
    backoff_base = max(0.01, float(config.ABDM_REKEY_RETRY_BACKOFF_SECONDS))

    for attempt in range(1, max_attempts + 1):
        try:
            with get_db_connection() as conn:
                cur = conn.cursor()
                try:
                    old_row = None
                    if lookup:
                        cur.execute(
                            """
                            SELECT * FROM abha_health_information_transfers
                            WHERE RequestId = %s OR TransactionId = %s
                            ORDER BY (TransactionId = %s) DESC, CreatedDate DESC
                            LIMIT 1 FOR UPDATE
                            """,
                            (lookup, lookup, lookup),
                        )
                        old_row = cur.fetchone()
                    cur.execute(
                        "SELECT * FROM abha_health_information_transfers WHERE TransactionId = %s LIMIT 1 FOR UPDATE",
                        (new_tid,),
                    )
                    dest_row = cur.fetchone()

                    ts = now_iso()
                    old_tid = str((old_row or {}).get("TransactionId") or "").strip()
                    prov_req_id = str((old_row or {}).get("RequestId") or "").strip()
                    art_id = str((dest_row or {}).get("ConsentArtefactId") or (old_row or {}).get("ConsentArtefactId") or "").strip()

                    if dest_row and old_row and old_tid and old_tid != new_tid:
                        # Collision case (HIP request arrived before HIU on-request): merge into dest_row without losing fields
                        dest_placeholders = (new_tid,)
                        m_req_id = _merge_transfer_field(dest_row.get("RequestId"), old_row.get("RequestId"), *dest_placeholders)
                        m_pid = _merge_transfer_field(dest_row.get("PatientId"), old_row.get("PatientId"))
                        m_art = _merge_transfer_field(dest_row.get("ConsentArtefactId"), old_row.get("ConsentArtefactId"))
                        m_dfrom = _merge_transfer_field(dest_row.get("DateFrom"), old_row.get("DateFrom"))
                        m_dto = _merge_transfer_field(dest_row.get("DateTo"), old_row.get("DateTo"))
                        m_push = _merge_transfer_field(dest_row.get("DataPushUrl"), old_row.get("DataPushUrl"))
                        m_rx = _merge_transfer_field(dest_row.get("ReceivedAt"), old_row.get("ReceivedAt"))
                        m_err_src = _merge_transfer_field(dest_row.get("ErrorSource"), old_row.get("ErrorSource")) or None
                        m_err_code = _merge_transfer_field(dest_row.get("ErrorCode"), old_row.get("ErrorCode")) or None
                        m_err_msg = _merge_transfer_field(dest_row.get("ErrorMessage"), old_row.get("ErrorMessage")) or None
                        m_err_at = _merge_transfer_field(dest_row.get("ErrorAt"), old_row.get("ErrorAt")) or None
                        m_count = max(int(dest_row.get("RecordCount") or 0), int(old_row.get("RecordCount") or 0))
                        dest_st = str(dest_row.get("Status") or "").strip().upper()
                        old_st = str(old_row.get("Status") or "").strip().upper()
                        if status:
                            m_status = status
                        elif dest_st == C.STATUS_COMPLETED or old_st == C.STATUS_COMPLETED:
                            m_status = C.STATUS_COMPLETED
                        else:
                            m_status = dest_st or old_st or C.STATUS_REQUESTED

                        cur.execute(
                            """
                            UPDATE abha_health_information_transfers
                            SET RequestId = %s, PatientId = %s, ConsentArtefactId = %s,
                                DateFrom = %s, DateTo = %s, DataPushUrl = %s,
                                Status = %s, RecordCount = %s, ReceivedAt = %s, UpdatedDate = %s,
                                ErrorSource = %s, ErrorCode = %s, ErrorMessage = %s, ErrorAt = %s
                            WHERE TransactionId = %s
                            """,
                            (
                                m_req_id, m_pid, m_art,
                                m_dfrom, m_dto, m_push,
                                m_status, m_count, m_rx or ts, ts,
                                m_err_src, m_err_code, m_err_msg, m_err_at,
                                new_tid,
                            ),
                        )
                        art_id = m_art or art_id
                        final_pid = m_pid
                    elif old_row and not dest_row:
                        # Normal order (HIU callback arrives first): rename provisional TransactionId in place
                        final_pid = str(old_row.get("PatientId") or "").strip()
                        if status:
                            cur.execute(
                                "UPDATE abha_health_information_transfers SET TransactionId = %s, Status = %s, UpdatedDate = %s WHERE TransactionId = %s",
                                (new_tid, status, ts, old_tid),
                            )
                        else:
                            cur.execute(
                                "UPDATE abha_health_information_transfers SET TransactionId = %s, UpdatedDate = %s WHERE TransactionId = %s",
                                (new_tid, ts, old_tid),
                            )
                    elif dest_row:
                        # Duplicate callback or dest_row already present without provisional row
                        final_pid = str(dest_row.get("PatientId") or "").strip()
                        if status:
                            cur.execute(
                                "UPDATE abha_health_information_transfers SET Status = %s, UpdatedDate = %s WHERE TransactionId = %s",
                                (status, ts, new_tid),
                            )
                    else:
                        final_pid = ""

                    # Copy/merge Fidelius HIU key session BEFORE removing any provisional row
                    _merge_hiu_key_sessions_conn(
                        cur,
                        lookup=lookup,
                        old_tid=old_tid,
                        new_tid=new_tid,
                        patient_id=final_pid,
                        ts=ts,
                    )

                    # Propagate new_tid onto parent HIU/BOTH consent request strictly (no cross-patient bleed)
                    if old_tid and old_tid != new_tid:
                        cur.execute(
                            """
                            UPDATE abha_consent_requests
                            SET TransactionId = %s, UpdatedDate = %s
                            WHERE COALESCE(Direction, 'HIU') IN ('HIU', 'BOTH')
                              AND TransactionId = %s
                            """,
                            (new_tid, ts, old_tid),
                        )
                    if prov_req_id:
                        cur.execute(
                            """
                            UPDATE abha_consent_requests
                            SET TransactionId = %s, UpdatedDate = %s
                            WHERE COALESCE(Direction, 'HIU') IN ('HIU', 'BOTH')
                              AND COALESCE(AbdmRequestId, '') = %s
                              AND (TransactionId IS NULL OR TransactionId = '' OR TransactionId = %s OR TransactionId = %s)
                            """,
                            (new_tid, ts, prov_req_id, old_tid or "", lookup),
                        )
                    if art_id and len(art_id) >= 8:
                        cur.execute(
                            """
                            UPDATE abha_consent_requests
                            SET TransactionId = %s, UpdatedDate = %s
                            WHERE COALESCE(Direction, 'HIU') IN ('HIU', 'BOTH')
                              AND (TransactionId IS NULL OR TransactionId = '' OR TransactionId = %s)
                              AND (ConsentRequestId = %s OR ConsentArtefactIds LIKE %s)
                            """,
                            (new_tid, ts, old_tid or "", art_id, f"%{art_id}%"),
                        )

                    if old_tid and old_tid != new_tid:
                        cur.execute(
                            "UPDATE abha_health_records SET TransactionId = %s WHERE TransactionId = %s",
                            (new_tid, old_tid),
                        )
                        if dest_row:
                            cur.execute(
                                "DELETE FROM abha_health_information_transfers WHERE TransactionId = %s AND TransactionId <> %s",
                                (old_tid, new_tid),
                            )

                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

            merged_entry = get_health_information_transfer(new_tid, allow_patient_fallback=False)
            if merged_entry:
                if old_tid and old_tid != new_tid:
                    health_info_transfers.pop(old_tid, None)
                health_info_transfers[new_tid] = merged_entry
                if merged_entry.get("requestId"):
                    health_info_transfers[merged_entry["requestId"]] = merged_entry
                mpid = str(merged_entry.get("patientId") or "").strip()
                if mpid:
                    cur_pat = health_info_transfers.get(f"PAT:{mpid}")
                    if not cur_pat or cur_pat.get("transactionId") in (old_tid, new_tid):
                        health_info_transfers[f"PAT:{mpid}"] = merged_entry
            return merged_entry
        except Exception as e:
            if _is_mysql_deadlock_or_lock_wait(e) and attempt < max_attempts:
                delay = backoff_base * attempt
                log.warning(
                    "[REKEY] Deadlock/lock-wait on attempt %d/%d for old_tid=%s new_tid=%s; retrying in %.2fs: %s",
                    attempt, max_attempts, old_tid or lookup, new_tid, delay, e,
                )
                time.sleep(delay)
                continue
            log.error(
                "[REKEY] Could not rekey health transfer old_tid=%s new_tid=%s after %d attempt(s): %s",
                old_tid or lookup, new_tid, attempt, e,
            )
            return None


def get_health_information_transfer(transaction_id: str, allow_patient_fallback: bool = True) -> dict | None:
    lookup = str(transaction_id or "").strip()
    if not lookup:
        return None
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            sql_by_txn = """
                SELECT TransactionId, RequestId, PatientId, ConsentArtefactId, DateFrom, DateTo,
                       DataPushUrl, Status, RecordCount, ReceivedAt, CreatedDate, UpdatedDate
                FROM abha_health_information_transfers
                WHERE TransactionId = %s OR RequestId = %s OR ConsentArtefactId = %s
                ORDER BY CreatedDate DESC LIMIT 1
            """
            try:
                cur.execute(sql_by_txn, (lookup, lookup, lookup))
            except Exception:
                _ensure_table_columns(conn)
                cur.execute(sql_by_txn, (lookup, lookup, lookup))
            r = cur.fetchone()
            if not r and allow_patient_fallback:
                cur.execute("""
                    SELECT TransactionId, RequestId, PatientId, ConsentArtefactId, DateFrom, DateTo,
                           DataPushUrl, Status, RecordCount, ReceivedAt, CreatedDate, UpdatedDate
                    FROM abha_health_information_transfers
                    WHERE PatientId = %s
                    ORDER BY CreatedDate DESC LIMIT 1
                """, (lookup,))
                r = cur.fetchone()
            if r:
                return {
                    "transactionId": r["TransactionId"],
                    "requestId": r["RequestId"],
                    "patientId": r["PatientId"],
                    "consentArtefactId": r["ConsentArtefactId"],
                    "dateRange": {"from": r["DateFrom"], "to": r["DateTo"]},
                    "dataPushUrl": r.get("DataPushUrl") or "",
                    "status": r["Status"],
                    "recordCount": r["RecordCount"],
                    "receivedAt": r["ReceivedAt"],
                    "createdDate": r["CreatedDate"],
                }
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not fetch health transfer from DB: %s", e)

    if allow_patient_fallback:
        return health_info_transfers.get(lookup) or health_info_transfers.get(f"PAT:{lookup}")
    return health_info_transfers.get(lookup)


def save_health_record(
    record_id: str,
    patient_id: str,
    transaction_id: str = "",
    consent_artefact_id: str = "",
    hi_type: str = "",
    record_date: str = "",
    source_hip_id: str = "",
    display: str = "",
    status: str = "AVAILABLE",
    data_json: dict | str | None = None,
) -> None:
    try:
        conn = get_db_connection()
        try:
            resolved_hip = source_hip_id or config.HIP_ID
            resolved_hi_type = hi_type or config.DEFAULT_HI_TYPE
            d_str = json.dumps(data_json) if isinstance(data_json, dict) else str(data_json or "")
            conn.execute("""
                INSERT INTO abha_health_records (
                    RecordId, PatientId, TransactionId, ConsentArtefactId, HiType, RecordDate,
                    SourceHipId, DisplayTitle, Status, DataJson, CreatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    PatientId = VALUES(PatientId),
                    TransactionId = VALUES(TransactionId),
                    ConsentArtefactId = VALUES(ConsentArtefactId),
                    HiType = VALUES(HiType),
                    RecordDate = VALUES(RecordDate),
                    SourceHipId = VALUES(SourceHipId),
                    DisplayTitle = VALUES(DisplayTitle),
                    Status = VALUES(Status),
                    DataJson = VALUES(DataJson)
            """, (
                record_id, patient_id, transaction_id, consent_artefact_id, resolved_hi_type, record_date or now_iso()[:10],
                resolved_hip, display, status, d_str, now_iso()
            ))
            conn.commit()
            log.info("[MySQL] Saved Health Record %s for patient %s", record_id, patient_id)
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not save health record to MySQL: %s", e)


def get_health_records(
    patient_id: str,
    date_from: str | None = None,
    date_to: str | None = None,
    hi_type: str | None = None,
    transaction_id: str | None = None,
) -> list[dict]:
    records = []
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            query = "SELECT RecordId, PatientId, TransactionId, ConsentArtefactId, HiType, RecordDate, SourceHipId, DisplayTitle, Status, DataJson FROM abha_health_records WHERE PatientId = %s"
            params = [patient_id]
            if transaction_id:
                query += " AND TransactionId = %s"
                params.append(transaction_id)
            if hi_type:
                query += " AND HiType = %s"
                params.append(hi_type)
            if date_from:
                query += " AND RecordDate >= %s"
                params.append(date_from[:10])
            if date_to:
                query += " AND RecordDate <= %s"
                params.append(date_to[:10])
            query += " ORDER BY RecordDate DESC, CreatedDate DESC"
            cur.execute(query, params)
            for r in cur.fetchall():
                raw_data = r.get("DataJson")
                parsed_data: Any = raw_data
                if isinstance(raw_data, str) and raw_data.strip():
                    try:
                        parsed_data = json.loads(raw_data)
                    except Exception:
                        parsed_data = raw_data
                rec_item = {
                    "recordId": r["RecordId"],
                    "hiType": r["HiType"],
                    "date": r["RecordDate"],
                    "sourceHipId": r["SourceHipId"],
                    "display": r["DisplayTitle"],
                    "status": r["Status"],
                }
                if parsed_data is not None and parsed_data != "":
                    rec_item["data"] = parsed_data
                    if isinstance(parsed_data, dict):
                        inner_c = parsed_data.get("fhirBundle") or parsed_data.get("content")
                        if isinstance(inner_c, str):
                            try:
                                inner_c = json.loads(inner_c)
                            except Exception:
                                pass
                        if isinstance(inner_c, dict) and inner_c.get("resourceType") == "Bundle":
                            rec_item["fhirBundle"] = inner_c
                        elif parsed_data.get("resourceType") == "Bundle":
                            rec_item["fhirBundle"] = parsed_data
                records.append(rec_item)
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not fetch health records from MySQL: %s", e)
    return records


def _load_m1_profiles() -> dict[str, dict]:
    """Load profiles strictly from MySQL abha_profiles."""
    profiles = {}
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT PatientId, ProfileDataJson FROM abha_profiles")
            for r in cur.fetchall():
                pid = r["PatientId"]
                profiles[pid] = json.loads(r["ProfileDataJson"])
            return profiles
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not load profiles from MySQL: %s", e)
    return {}


def save_m1_profile(patient_id: str, data: dict) -> None:
    """Save citizen demographic profile to MySQL."""
    m1_patient_profiles[patient_id] = data

    try:
        conn = get_db_connection()
        try:
            conn.execute("""
                INSERT INTO abha_profiles (
                    PatientId, ProfileDataJson, UpdatedDate
                ) VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    ProfileDataJson = VALUES(ProfileDataJson),
                    UpdatedDate = VALUES(UpdatedDate)
            """, (patient_id, json.dumps(data), now_iso()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not save profile to MySQL: %s", e)


def get_m1_profile(patient_id: str) -> dict:
    """Retrieve citizen profile strictly from MySQL (evicts stale RAM if deleted/truncated)."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT ProfileDataJson FROM abha_profiles WHERE PatientId = %s LIMIT 1", (patient_id,))
            row = cur.fetchone()
            if row and row.get("ProfileDataJson"):
                parsed = json.loads(row["ProfileDataJson"])
                m1_patient_profiles[patient_id] = parsed
                return parsed
            m1_patient_profiles.pop(patient_id, None)
            return {}
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not query MySQL abha_profiles: %s", e)
    return {}


def _load_m1_searches() -> dict[str, dict]:
    """Load searches strictly from MySQL abha_searches."""
    searches = {}
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT SearchKey, SearchDataJson FROM abha_searches ORDER BY UpdatedDate ASC")
            for r in cur.fetchall():
                k = r["SearchKey"]
                searches[k] = json.loads(r["SearchDataJson"])
            return searches
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not load searches from MySQL: %s", e)
    return {}


def save_m1_search(key: str, data: dict) -> None:
    """Save search query results to MySQL."""
    m1_searches[key] = data

    try:
        conn = get_db_connection()
        try:
            conn.execute("""
                INSERT INTO abha_searches (
                    SearchKey, SearchDataJson, UpdatedDate
                ) VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    SearchDataJson = VALUES(SearchDataJson),
                    UpdatedDate = VALUES(UpdatedDate)
            """, (key, json.dumps(data), now_iso()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not save search to MySQL: %s", e)


def load_all_m1_linked() -> dict[str, dict]:
    return _load_m1_linked()


def load_all_m1_tokens() -> dict[str, dict]:
    return _load_m1_cache()


def load_all_m1_profiles() -> dict[str, dict]:
    return _load_m1_profiles()


def load_all_m1_searches() -> dict[str, dict]:
    return _load_m1_searches()


def save_m1_otp_session(key: str, data: dict) -> None:
    """Save OTP session to MySQL and memory cache."""
    if not key or not data:
        return
    m1_otp_txns[key] = data
    try:
        conn = get_db_connection()
        try:
            conn.execute("""
                INSERT INTO abha_otp_sessions (
                    SessionKey, TxnId, PatientId, ABHANumber, Mobile, DataJson, CreatedDate
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    TxnId = VALUES(TxnId),
                    PatientId = VALUES(PatientId),
                    ABHANumber = VALUES(ABHANumber),
                    Mobile = VALUES(Mobile),
                    DataJson = VALUES(DataJson),
                    CreatedDate = VALUES(CreatedDate)
            """, (
                key,
                str(data.get("txnId") or data.get("transactionId") or ""),
                str(data.get("patientId") or ""),
                str(data.get("ABHANumber") or data.get("abhaNumber") or ""),
                str(data.get("mobile") or ""),
                json.dumps(data),
                now_iso(),
            ))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not save OTP session to MySQL: %s", e)


def find_m1_otp_session(lookup_keys: list[str]) -> dict | None:
    """Search for OTP session across memory and MySQL by multiple candidate keys, returning the LATEST session."""
    valid_keys = [str(k).strip() for k in lookup_keys if k and str(k).strip()]
    if not valid_keys:
        return None

    candidates: list[dict] = []
    db_ok = False

    # 1. Query MySQL abha_otp_sessions FIRST as single source of truth
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            placeholders = ",".join(["%s"] * len(valid_keys))
            cur.execute(f"""
                SELECT DataJson, CreatedDate FROM abha_otp_sessions
                WHERE SessionKey IN ({placeholders}) 
                   OR PatientId IN ({placeholders}) 
                   OR ABHANumber IN ({placeholders})
                   OR Mobile IN ({placeholders})
                ORDER BY CreatedDate DESC LIMIT 5
            """, tuple(valid_keys * 4))
            db_ok = True
            for r in cur.fetchall():
                if r and r["DataJson"]:
                    try:
                        d = json.loads(r["DataJson"])
                        if d not in candidates:
                            candidates.append(d)
                    except Exception:
                        pass
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not query OTP session from MySQL: %s", e)

    # Fallback to RAM only if DB failed; if DB succeeded and returned 0 rows, evict stale RAM keys
    if db_ok and not candidates:
        for k in valid_keys:
            m1_otp_txns.pop(k, None)
        return None
    if not db_ok:
        for k in valid_keys:
            if k in m1_otp_txns and isinstance(m1_otp_txns[k], dict):
                cand = m1_otp_txns[k]
                if cand not in candidates:
                    candidates.append(cand)

    if not candidates:
        return None

    # Sort candidates by created timestamp descending so the most recently requested OTP is selected
    candidates.sort(key=lambda x: str(x.get("created_at") or x.get("CreatedDate") or ""), reverse=True)
    best = candidates[0]
    return best


# ==============================================================================
# AUDIT LOGGING: What we send from ProDoc & What we receive from ABDM
# ==============================================================================

def save_api_log(
    log_type: str,
    endpoint: str,
    method: str,
    request_id: str = "",
    patient_id: str = "",
    abha_address: str = "",
    request_body: Any = None,
    response_body: Any = None,
    http_status: int | None = None,
    execution_time_ms: float | None = None,
) -> None:
    """Save an API audit record (ProDoc request/response or ABDM outbound/callback) to MySQL."""
    try:
        req_str = json.dumps(request_body) if isinstance(request_body, (dict, list)) else (str(request_body) if request_body is not None else "")
        res_str = json.dumps(response_body) if isinstance(response_body, (dict, list)) else (str(response_body) if response_body is not None else "")
        
        # Trim very large binary bodies (like base64 cards) if needed to avoid database bloat
        if len(req_str) > 500000:
            req_str = req_str[:500000] + "... [TRUNCATED]"
        if len(res_str) > 500000:
            res_str = res_str[:500000] + "... [TRUNCATED]"

        conn = get_db_connection()
        try:
            conn.execute("""
                INSERT INTO abha_api_logs (
                    LogType, Endpoint, Method, RequestId, PatientId, AbhaAddress,
                    RequestBody, ResponseBody, HttpStatus, ExecutionTimeMs, Timestamp
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                log_type,
                endpoint,
                method.upper(),
                str(request_id or ""),
                str(patient_id or ""),
                str(abha_address or ""),
                req_str,
                res_str,
                http_status,
                execution_time_ms,
                now_iso(),
            ))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not persist API log to MySQL abha_api_logs: %s", e)


def get_api_logs(limit: int = 50, log_type: str | None = None, patient_id: str | None = None) -> list[dict]:
    """Query recent API audit logs from MySQL."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            query = "SELECT Id, LogType, Endpoint, Method, RequestId, PatientId, AbhaAddress, RequestBody, ResponseBody, HttpStatus, ExecutionTimeMs, Timestamp FROM abha_api_logs"
            clauses = []
            params = []
            if log_type:
                clauses.append("LogType = %s")
                params.append(log_type)
            if patient_id:
                clauses.append("PatientId = %s")
                params.append(patient_id)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += f" ORDER BY Id DESC LIMIT {int(limit)}"
            cur.execute(query, tuple(params))
            return cur.fetchall()
        finally:
            conn.close()
    except Exception as e:
        log.warning("Could not query abha_api_logs from MySQL: %s", e)
    return []


def to_patient_id_num(pid: Any) -> int | str | None:
    """Format patientId as integer number if numeric (e.g. 145), or None if empty."""
    if pid is None:
        return None
    s = str(pid).strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s.upper().startswith("PRODOC-") and s[7:].isdigit():
        return int(s[7:])
    return s


# Initialize MySQL Database and auto-migrate JSON files on module load
init_db()

# Memory & State (M1 & M2)
sent_requests: dict[str, dict] = {}
received: list[dict] = []
link_tokens: dict[str, dict] = _load_cache()
seen_uuids: set[str] = set()
pending_events: dict[str, asyncio.Event] = {}
token_cache: dict[str, Any] = {"value": None, "exp": 0.0}
care_context_transactions: dict[str, dict] = {}

m1_patient_tokens: dict[str, dict] = _load_m1_cache()
m1_enrolments: dict[str, dict] = {}
m1_searches: dict[str, dict] = _load_m1_searches()
m1_otp_txns: dict[str, dict] = {}
m1_verifications: dict[str, dict] = {}
m1_linked_patients: dict[str, dict] = _load_m1_linked()
m1_patient_profiles: dict[str, dict] = _load_m1_profiles()


def hit_breakpoint(bp_id: str, title: str, **context: Any) -> None:
    """Log demo breakpoint in terminal and optionally pause in pdb."""
    summary = ", ".join(f"{k}={v}" for k, v in context.items())
    log.info("[BREAKPOINT %s] %s | %s", bp_id, title, summary)
    if config.DEBUG_BREAKPOINTS:
        breakpoint()


def clear_demo_store() -> None:
    """Clear tracked outbound/inbound demo records, DB consent requests, and reset dashboard log cutoff."""
    sent_requests.clear()
    received.clear()
    seen_uuids.clear()
    link_tokens.clear()
    try:
        with get_db_connection() as conn:
            conn.execute("DELETE FROM abha_consent_requests")
            cur = conn.cursor()
            cur.execute("SELECT COALESCE(MAX(Id), 0) AS max_id FROM abha_api_logs")
            row = cur.fetchone()
            max_id = int(row["max_id"] if isinstance(row, dict) else row[0]) if row else 0
            set_dashboard_min_log_id(max_id)
            cur.execute("SELECT COALESCE(MAX(Id), 0) AS max_id FROM abha_care_contexts")
            crow = cur.fetchone()
            max_cc_id = int(crow["max_id"] if isinstance(crow, dict) else crow[0]) if crow else 0
            set_inbox_min_care_context_id(max_cc_id)
            conn.commit()
    except Exception as e:
        log.warning("Could not clear demo store / consent requests from DB: %s", e)
