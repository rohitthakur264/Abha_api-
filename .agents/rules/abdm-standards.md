# ABDM & ProDoc Standards and Constraints

## 1. Strictly Capitalized Identifiers (NO Duplicates)
- In all API responses and models, ABHA identifiers MUST be strictly capitalized:
  - `ABHANumber` (format: `XX-XXXX-XXXX-XXXX`)
  - `ABHAAddress` (format: `user@sbx`)
- NEVER output lowercase variants (`abhaNumber`, `abhaNumberRaw`, `abhaAddress`, `preferredAbhaAddress`) alongside capitalized keys in any response.
- NEVER duplicate keys in response payloads.

## 2. Milestone 1 ABHA Verification Flow
- ABDM M1 does NOT support OTP via ABHA Address.
- Send OTP input MUST be `abhaNumber` (14 digits) or `mobile` (10 digits).
- Verify OTP receives `token` (`X-token`), and Python automatically calls ABDM `GET /abha/api/v3/profile/account` with `X-token: Bearer <token>` to fetch full citizen demographics.

## 3. Dedicated MySQL Database
- Dedicated database: MySQL `abdm` on `127.0.0.1:3306`, user: `root`.
- Do NOT use SQLite or fallback to SQLite. All data is persisted to MySQL tables:
  `tbl_abha_patient_mapping`, `tbl_abha_care_contexts`, `tbl_abha_tokens`, `tbl_abha_profiles`,
  `tbl_abha_searches`, `tbl_abha_consent_requests`, `tbl_abha_health_information_transfers`,
  `tbl_abha_health_records`.
