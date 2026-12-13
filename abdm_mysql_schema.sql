-- ==============================================================================
-- ABDM Python Middleware Dedicated MySQL Database Schema
-- Database Name: abdm (Configurable via MYSQL_DATABASE in .env)
-- Description: Dedicated database for ABDM Gateway integration, ABHA tokens,
--              care contexts, M3 consent requests, and clinical records.
--              (Completely separate from ProDoc Hospital Management Database)
-- ==============================================================================

CREATE DATABASE IF NOT EXISTS `abdm`
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE `abdm`;

-- ------------------------------------------------------------------------------
-- 1. Patient ABHA Mapping Table
-- Stores linked ABHA numbers, ABHA addresses, and 180-day link tokens
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_patient_mapping` (
    `PatientId` VARCHAR(64) NOT NULL,
    `RegNo` VARCHAR(64) DEFAULT NULL,
    `ABHANumber` VARCHAR(64) DEFAULT NULL,
    `ABHAAddress` VARCHAR(128) DEFAULT NULL,
    `PatientName` VARCHAR(255) DEFAULT NULL,
    `DOB` VARCHAR(32) DEFAULT NULL,
    `Gender` VARCHAR(16) DEFAULT NULL,
    `Mobile` VARCHAR(32) DEFAULT NULL,
    `LinkToken` TEXT DEFAULT NULL,
    `LinkTokenExpiry` VARCHAR(64) DEFAULT NULL,
    `Status` VARCHAR(32) DEFAULT 'LINKED',
    `CreatedDate` VARCHAR(64) DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`PatientId`),
    KEY `ix_patient_abha_addr` (`ABHAAddress`),
    KEY `ix_patient_abha_num` (`ABHANumber`),
    KEY `ix_patient_mobile` (`Mobile`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 2. Care Contexts Table
-- Stores care context linkages (OPD-100, IPD-200, etc.) with HiType & Request ID
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_care_contexts` (
    `Id` INT NOT NULL AUTO_INCREMENT,
    `PatientId` VARCHAR(64) NOT NULL,
    `ReferenceNumber` VARCHAR(128) NOT NULL,
    `DisplayTitle` VARCHAR(255) NOT NULL,
    `TransactionId` VARCHAR(64) DEFAULT NULL,
    `Status` VARCHAR(32) DEFAULT 'LINKED',
    `LinkedDate` VARCHAR(64) DEFAULT NULL,
    `HiType` VARCHAR(64) DEFAULT 'OPConsultation',
    `AbdmRequestId` VARCHAR(128) DEFAULT NULL,
    `AbhaAddress` VARCHAR(128) DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    `ErrorSource` VARCHAR(32) DEFAULT NULL,
    `ErrorCode` VARCHAR(64) DEFAULT NULL,
    `ErrorMessage` TEXT DEFAULT NULL,
    `ErrorAt` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`Id`),
    KEY `ix_care_context_pat` (`PatientId`),
    KEY `ix_care_context_ref` (`ReferenceNumber`),
    KEY `ix_care_context_status` (`Status`),
    KEY `ix_care_context_hitype` (`HiType`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 3. ABHA Tokens Table
-- Stores Gateway session tokens, 180-day link tokens, and M1 user tokens
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_tokens` (
    `TokenKey` VARCHAR(128) NOT NULL,
    `TokenType` VARCHAR(64) DEFAULT NULL,
    `TokenValue` MEDIUMTEXT DEFAULT NULL,
    `ExpiresAt` DOUBLE DEFAULT NULL,
    `ExpiresAtIso` VARCHAR(64) DEFAULT NULL,
    `DataJson` MEDIUMTEXT DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`TokenKey`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 4. ABHA Profiles Cache Table
-- Stores full ABHA profile JSON received from Gateway
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_profiles` (
    `PatientId` VARCHAR(64) NOT NULL,
    `ProfileDataJson` MEDIUMTEXT DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`PatientId`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 5. ABHA Searches Cache Table
-- Stores candidate searches matching mobile numbers
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_searches` (
    `SearchKey` VARCHAR(128) NOT NULL,
    `SearchDataJson` MEDIUMTEXT DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`SearchKey`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 6. ABHA OTP Sessions Table
-- Stores active OTP verification transactions across patient registration
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_otp_sessions` (
    `SessionKey` VARCHAR(128) NOT NULL,
    `TxnId` VARCHAR(128) NOT NULL,
    `PatientId` VARCHAR(64) DEFAULT NULL,
    `ABHANumber` VARCHAR(64) DEFAULT NULL,
    `Mobile` VARCHAR(32) DEFAULT NULL,
    `DataJson` MEDIUMTEXT DEFAULT NULL,
    `CreatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`SessionKey`),
    KEY `ix_otp_patient` (`PatientId`),
    KEY `ix_otp_abhanum` (`ABHANumber`),
    KEY `ix_otp_created` (`CreatedDate`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 7. Milestone 3: Consent Requests Table
-- Stores HIU consent requests and approvals (GRANTED / REQUESTED / DENIED)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_consent_requests` (
    `ConsentRequestId` VARCHAR(64) NOT NULL,
    `PatientId` VARCHAR(64) NOT NULL,
    `PatientAbhaAddress` VARCHAR(128) DEFAULT NULL,
    `HipId` VARCHAR(64) DEFAULT NULL,
    `PurposeCode` VARCHAR(64) DEFAULT NULL,
    `PurposeText` VARCHAR(255) DEFAULT NULL,
    `HiTypes` TEXT DEFAULT NULL,
    `DateFrom` VARCHAR(64) DEFAULT NULL,
    `DateTo` VARCHAR(64) DEFAULT NULL,
    `ExpiryDate` VARCHAR(64) DEFAULT NULL,
    `AccessMode` VARCHAR(32) DEFAULT 'VIEW',
    `Status` VARCHAR(32) DEFAULT 'REQUESTED',
    `ConsentArtefactIds` TEXT DEFAULT NULL,
    `AbdmRequestId` VARCHAR(64) DEFAULT NULL,
    `FlowStatus` VARCHAR(64) DEFAULT 'Requested to Patient',
    `FlowStep` VARCHAR(64) DEFAULT 'HIU_CONSENT_INIT',
    `TransactionId` VARCHAR(64) DEFAULT NULL,
    `CompletedStepsJson` MEDIUMTEXT DEFAULT NULL,
    `CareContextsJson` MEDIUMTEXT DEFAULT NULL,
    `LastError` TEXT DEFAULT NULL,
    `StatusUpdatedAt` VARCHAR(64) DEFAULT NULL,
    `Direction` VARCHAR(16) DEFAULT 'HIU',
    `FlowLockedBy` VARCHAR(64) DEFAULT NULL,
    `FlowLockedAt` DATETIME DEFAULT NULL,
    `SweepAttempts` INT DEFAULT 0,
    `ErrorSource` VARCHAR(32) DEFAULT NULL,
    `ErrorCode` VARCHAR(64) DEFAULT NULL,
    `ErrorMessage` TEXT DEFAULT NULL,
    `ErrorAt` VARCHAR(64) DEFAULT NULL,
    `CreatedDate` VARCHAR(64) DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`ConsentRequestId`),
    KEY `ix_consent_patient` (`PatientId`),
    KEY `ix_consent_status` (`Status`),
    KEY `ix_consent_txn` (`TransactionId`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 8. Milestone 3: Health Information Transfers Table
-- Tracks health record exchange transactions (REQUESTED / COMPLETED)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_health_information_transfers` (
    `TransactionId` VARCHAR(64) NOT NULL,
    `RequestId` VARCHAR(64) DEFAULT NULL,
    `PatientId` VARCHAR(64) DEFAULT NULL,
    `ConsentArtefactId` VARCHAR(64) DEFAULT NULL,
    `DateFrom` VARCHAR(64) DEFAULT NULL,
    `DateTo` VARCHAR(64) DEFAULT NULL,
    `DataPushUrl` VARCHAR(255) DEFAULT NULL,
    `Status` VARCHAR(32) DEFAULT 'REQUESTED',
    `RecordCount` INT DEFAULT 0,
    `ReceivedAt` VARCHAR(64) DEFAULT NULL,
    `CreatedDate` VARCHAR(64) DEFAULT NULL,
    `UpdatedDate` VARCHAR(64) DEFAULT NULL,
    `ErrorSource` VARCHAR(32) DEFAULT NULL,
    `ErrorCode` VARCHAR(64) DEFAULT NULL,
    `ErrorMessage` TEXT DEFAULT NULL,
    `ErrorAt` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`TransactionId`),
    KEY `ix_hi_txn_patient` (`PatientId`),
    KEY `ix_hi_txn_status` (`Status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 9. Milestone 3: Received Health Records Table
-- Stores clinical records and decrypted FHIR bundles (CBC, OPD Notes, Prescriptions)
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_health_records` (
    `RecordId` VARCHAR(64) NOT NULL,
    `PatientId` VARCHAR(64) NOT NULL,
    `TransactionId` VARCHAR(64) DEFAULT NULL,
    `ConsentArtefactId` VARCHAR(64) DEFAULT NULL,
    `HiType` VARCHAR(64) DEFAULT NULL,
    `RecordDate` VARCHAR(32) DEFAULT NULL,
    `SourceHipId` VARCHAR(64) DEFAULT NULL,
    `DisplayTitle` VARCHAR(255) DEFAULT NULL,
    `Status` VARCHAR(32) DEFAULT 'AVAILABLE',
    `DataJson` LONGTEXT DEFAULT NULL,
    `CreatedDate` VARCHAR(64) DEFAULT NULL,
    PRIMARY KEY (`RecordId`),
    KEY `ix_records_patient` (`PatientId`),
    KEY `ix_records_hitype` (`HiType`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------------------------
-- 10. API Audit Logs Table & Compatibility View
-- Stores ProDoc requests, ABDM outbound requests, and ABDM inbound callbacks
-- ------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `abha_api_logs` (
    `Id` INT NOT NULL AUTO_INCREMENT,
    `LogType` VARCHAR(32) NOT NULL,
    `Endpoint` VARCHAR(255) NOT NULL,
    `Method` VARCHAR(16) NOT NULL,
    `RequestId` VARCHAR(128) DEFAULT NULL,
    `PatientId` VARCHAR(64) DEFAULT NULL,
    `AbhaAddress` VARCHAR(128) DEFAULT NULL,
    `RequestBody` MEDIUMTEXT DEFAULT NULL,
    `ResponseBody` MEDIUMTEXT DEFAULT NULL,
    `HttpStatus` INT DEFAULT NULL,
    `ExecutionTimeMs` FLOAT DEFAULT NULL,
    `Timestamp` VARCHAR(64) NOT NULL,
    PRIMARY KEY (`Id`),
    KEY `ix_log_req_id` (`RequestId`),
    KEY `ix_log_patient` (`PatientId`),
    KEY `ix_log_type` (`LogType`),
    KEY `ix_log_timestamp` (`Timestamp`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE OR REPLACE VIEW `tbl_ABHA_Api_Logs` AS SELECT * FROM `abha_api_logs`;
