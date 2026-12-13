"""ABDM / NRCeS HL7 FHIR R4 Document Bundle builder for M3 health records."""
from datetime import datetime, timezone
import json
from typing import Any
import uuid

import abdm_constants as C


_HI_TYPE_META: dict[str, dict[str, str]] = {
    C.HI_TYPE_OP_CONSULTATION: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/OPConsultRecord",
        "code": "371530004",
        "display": "Clinical consultation report",
        "title": "OP Consultation Record",
    },
    C.HI_TYPE_PRESCRIPTION: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/PrescriptionRecord",
        "code": "440545006",
        "display": "Prescription record",
        "title": "Prescription Record",
    },
    C.HI_TYPE_DIAGNOSTIC_REPORT: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DiagnosticReportRecord",
        "code": "721981007",
        "display": "Diagnostic studies report",
        "title": "Diagnostic Report",
    },
    C.HI_TYPE_DISCHARGE_SUMMARY: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DischargeSummaryRecord",
        "code": "373942005",
        "display": "Discharge summary",
        "title": "Discharge Summary",
    },
    C.HI_TYPE_IMMUNIZATION_RECORD: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/ImmunizationRecord",
        "code": "41000179103",
        "display": "Immunization record",
        "title": "Immunization Record",
    },
    C.HI_TYPE_HEALTH_DOCUMENT_RECORD: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/HealthDocumentRecord",
        "code": "419891008",
        "display": "Record artifact",
        "title": "Health Document Record",
    },
    C.HI_TYPE_WELLNESS_RECORD: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/WellnessRecord",
        "code": "371525003",
        "display": "Clinical procedure report",
        "title": "Wellness Record",
    },
    C.HI_TYPE_INVOICE_RECORD: {
        "profile": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/InvoiceRecord",
        "code": "371530004",
        "display": "Clinical consultation report",
        "title": "Invoice Record",
    },
}


def _fhir_gender(raw_gender: Any) -> str:
    g = str(raw_gender or "").strip().lower()
    if g in ("m", "male"):
        return "male"
    if g in ("f", "female"):
        return "female"
    if g in ("o", "other", "t", "transgender"):
        return "other"
    return "unknown"


def _parse_content(raw_content: Any) -> Any:
    if isinstance(raw_content, (dict, list)):
        return raw_content
    if isinstance(raw_content, str):
        s = raw_content.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                return json.loads(s)
            except Exception:
                return {"text": s}
        return {"text": s} if s else {}
    return {}


def _now_fhir_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _make_entry(resource: dict) -> tuple[str, dict]:
    res_uuid = str(uuid.uuid4())
    res_copy = dict(resource)
    res_copy.setdefault("id", res_uuid)
    full_url = f"urn:uuid:{res_uuid}"
    return full_url, {"fullUrl": full_url, "resource": res_copy}


def build_abdm_fhir_bundle(
    patient_id: str,
    care_context_ref: str,
    hi_type: str = C.HI_TYPE_OP_CONSULTATION,
    title: str = "",
    record_date: str = "",
    clinical_content: Any = None,
    patient_info: dict | None = None,
    hip_id: str = "",
    facility_name: str = "",
) -> dict:
    """
    Build an NRCeS ABDM FHIR R4 Document Bundle (`resourceType: "Bundle"`, `type: "document"`).
    If clinical_content is already a FHIR Bundle, returns it unchanged.
    """
    parsed = _parse_content(clinical_content)
    if isinstance(parsed, dict) and parsed.get("resourceType") == "Bundle":
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("fhirBundle"), dict) and parsed["fhirBundle"].get("resourceType") == "Bundle":
        return parsed["fhirBundle"]

    content_dict = parsed if isinstance(parsed, dict) else {"items": parsed}
    meta_info = _HI_TYPE_META.get(hi_type, _HI_TYPE_META[C.HI_TYPE_OP_CONSULTATION])
    ts = _now_fhir_iso()
    rec_date = (record_date or ts[:10])[:10]
    p_info = patient_info or {}

    bundle_id = str(uuid.uuid4())
    doc_title = title or content_dict.get("title") or meta_info["title"]

    # 1. Core participants: Patient, Practitioner, Organization
    patient_name = str(p_info.get("name") or p_info.get("PatientName") or f"Patient {patient_id}").strip()
    patient_identifiers = [{"system": "https://prodoc.in/patient-id", "value": str(patient_id)}]
    abha_num = p_info.get("ABHANumber") or p_info.get("abhaNumber") or ""
    abha_addr = p_info.get("ABHAAddress") or p_info.get("abhaAddress") or ""
    if abha_num:
        patient_identifiers.append({"system": "https://healthid.ndhm.gov.in", "value": str(abha_num)})
    if abha_addr:
        patient_identifiers.append({"system": "https://phr.abdm.gov.in", "value": str(abha_addr)})

    patient_res: dict[str, Any] = {
        "resourceType": "Patient",
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Patient"]},
        "identifier": patient_identifiers,
        "name": [{"text": patient_name}],
        "gender": _fhir_gender(p_info.get("gender") or p_info.get("Gender")),
    }
    dob = str(p_info.get("dob") or p_info.get("DOB") or "").strip()
    if dob and len(dob) >= 4:
        patient_res["birthDate"] = dob[:10] if len(dob) >= 10 else dob[:4]
    mobile = str(p_info.get("mobile") or p_info.get("Mobile") or "").strip()
    if mobile:
        patient_res["telecom"] = [{"system": "phone", "value": mobile}]
    pat_ref, pat_entry = _make_entry(patient_res)

    import config as _cfg
    eff_hip_id = str(hip_id or getattr(_cfg, "HIP_ID", "") or "").strip()
    eff_facility = str(facility_name or getattr(_cfg, "FACILITY_NAME", "") or "").strip()
    if not eff_hip_id:
        raise ValueError("hip_id / ABDM_HIP_ID is required for FHIR Organization resource")
    org_name = eff_facility or eff_hip_id

    prac_raw = str(content_dict.get("doctor") or content_dict.get("practitioner") or p_info.get("doctor") or "").strip()
    prac_id = str(content_dict.get("doctorId") or content_dict.get("practitionerId") or eff_hip_id).strip()
    prac_name = prac_raw or f"Medical Officer ({org_name})"
    prac_ref, prac_entry = _make_entry({
        "resourceType": "Practitioner",
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Practitioner"]},
        "identifier": [{"system": "https://doctor.ndhm.gov.in", "value": prac_id}],
        "name": [{"text": prac_name}],
    })

    org_ref, org_entry = _make_entry({
        "resourceType": "Organization",
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Organization"]},
        "identifier": [{"system": "https://facility.ndhm.gov.in", "value": eff_hip_id}],
        "name": org_name,
    })

    enc_ref, enc_entry = _make_entry({
        "resourceType": "Encounter",
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Encounter"]},
        "status": "finished",
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB", "display": "ambulatory"},
        "subject": {"reference": pat_ref, "display": patient_name},
        "period": {"start": f"{rec_date}T00:00:00Z"},
    })

    clinical_entries: list[dict] = []
    sections: list[dict] = []

    def _add_section(sec_title: str, snomed_code: str, snomed_display: str, resource: dict) -> None:
        r_ref, r_entry = _make_entry(resource)
        clinical_entries.append(r_entry)
        sections.append({
            "title": sec_title,
            "code": {"coding": [{"system": "http://snomed.info/sct", "code": snomed_code, "display": snomed_display}]},
            "entry": [{"reference": r_ref}],
        })

    # 2. Diagnosis / Chief Complaints -> Condition
    diag = content_dict.get("diagnosis") or content_dict.get("chiefComplaint") or content_dict.get("complaints")
    if diag:
        diag_list = diag if isinstance(diag, list) else [diag]
        for d_item in diag_list:
            d_text = d_item.get("name") or json.dumps(d_item) if isinstance(d_item, dict) else str(d_item)
            _add_section(
                "Chief complaints",
                "422843007",
                "Chief complaint section",
                {
                    "resourceType": "Condition",
                    "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Condition"]},
                    "clinicalStatus": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}]},
                    "code": {"text": d_text},
                    "subject": {"reference": pat_ref},
                    "encounter": {"reference": enc_ref},
                    "recordedDate": ts,
                },
            )

    # 3. Medications -> MedicationRequest
    meds = content_dict.get("medications") or content_dict.get("prescription") or content_dict.get("medicines")
    if meds:
        med_list = meds if isinstance(meds, list) else [meds]
        for m_item in med_list:
            m_text = m_item.get("name") or json.dumps(m_item) if isinstance(m_item, dict) else str(m_item)
            med_res: dict[str, Any] = {
                "resourceType": "MedicationRequest",
                "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/MedicationRequest"]},
                "status": "active",
                "intent": "order",
                "medicationCodeableConcept": {"text": m_text},
                "subject": {"reference": pat_ref},
                "requester": {"reference": prac_ref},
                "authoredOn": ts,
            }
            if isinstance(m_item, dict) and (m_item.get("dosage") or m_item.get("instructions")):
                med_res["dosageInstruction"] = [{"text": str(m_item.get("dosage") or m_item.get("instructions"))}]
            _add_section("Medications", "721912009", "Medication summary document", med_res)

    # 4. Lab / Vitals / Observations -> Observation (+ DiagnosticReport when hiType is DiagnosticReport)
    obs_data = content_dict.get("observations") or content_dict.get("vitals") or content_dict.get("labResults") or content_dict.get("results")
    obs_refs: list[dict] = []
    if obs_data:
        if isinstance(obs_data, dict):
            obs_items = [{"name": k, "value": v} for k, v in obs_data.items()]
        elif isinstance(obs_data, list):
            obs_items = obs_data
        else:
            obs_items = [{"name": "Finding", "value": str(obs_data)}]
        for o_item in obs_items:
            if isinstance(o_item, dict):
                o_name = str(o_item.get("name") or o_item.get("test") or "Observation")
                o_val = o_item.get("value") if "value" in o_item else json.dumps(o_item)
            else:
                o_name = "Observation"
                o_val = str(o_item)
            obs_res = {
                "resourceType": "Observation",
                "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/ObservationVitalSigns"]},
                "status": "final",
                "code": {"text": o_name},
                "subject": {"reference": pat_ref},
                "effectiveDateTime": ts,
                "valueString": str(o_val),
            }
            o_ref, o_entry = _make_entry(obs_res)
            clinical_entries.append(o_entry)
            obs_refs.append({"reference": o_ref})
            if hi_type != "DiagnosticReport":
                sections.append({
                    "title": "Physical examination",
                    "code": {"coding": [{"system": "http://snomed.info/sct", "code": "425044008", "display": "Physical exam section"}]},
                    "entry": [{"reference": o_ref}],
                })

    if hi_type == "DiagnosticReport":
        dr_res: dict[str, Any] = {
            "resourceType": "DiagnosticReport",
            "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/DiagnosticReportLab"]},
            "status": "final",
            "category": [{"coding": [{"system": "http://snomed.info/sct", "code": "252275004", "display": "Hematology test"}]}],
            "code": {"text": doc_title},
            "subject": {"reference": pat_ref},
            "effectiveDateTime": ts,
            "issued": ts,
            "conclusion": str(content_dict.get("conclusion") or content_dict.get("notes") or doc_title),
        }
        if obs_refs:
            dr_res["result"] = obs_refs
        _add_section("Diagnostic Report", "721981007", "Diagnostic studies report", dr_res)

    # 5. Notes / Summary / Fallback clinical DocumentReference so Composition.section is never empty
    notes = content_dict.get("notes") or content_dict.get("summary") or content_dict.get("text")
    if notes or not sections:
        summary_text = str(notes or json.dumps(content_dict) or doc_title)
        _add_section(
            "Clinical Document",
            "371530004",
            "Clinical consultation report",
            {
                "resourceType": "DocumentReference",
                "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/DocumentReference"]},
                "status": "current",
                "type": {"text": doc_title},
                "subject": {"reference": pat_ref},
                "date": ts,
                "description": summary_text,
                "content": [{
                    "attachment": {
                        "contentType": "application/json",
                        "title": f"{care_context_ref} - {doc_title}",
                        "creation": ts,
                    }
                }],
            },
        )

    # 6. Composition (MUST be the first entry in an ABDM DocumentBundle)
    comp_res = {
        "resourceType": "Composition",
        "id": str(uuid.uuid4()),
        "meta": {
            "versionId": "1",
            "lastUpdated": ts,
            "profile": [meta_info["profile"]],
        },
        "identifier": {"system": "https://prodoc.in/care-context", "value": care_context_ref},
        "status": "final",
        "type": {
            "coding": [{
                "system": "http://snomed.info/sct",
                "code": meta_info["code"],
                "display": meta_info["display"],
            }],
            "text": doc_title,
        },
        "subject": {"reference": pat_ref, "display": patient_name},
        "encounter": {"reference": enc_ref},
        "date": ts,
        "author": [{"reference": prac_ref, "display": prac_name}],
        "title": doc_title,
        "custodian": {"reference": org_ref, "display": org_name},
        "section": sections,
    }
    comp_entry = {"fullUrl": f"urn:uuid:{comp_res['id']}", "resource": comp_res}

    return {
        "resourceType": "Bundle",
        "id": bundle_id,
        "meta": {
            "versionId": "1",
            "lastUpdated": ts,
            "profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/DocumentBundle"],
            "security": [{
                "system": "http://terminology.hl7.org/CodeSystem/v3-Confidentiality",
                "code": "V",
                "display": "very restricted",
            }],
        },
        "identifier": {"system": "https://prodoc.in/fhir-bundle", "value": bundle_id},
        "type": "document",
        "timestamp": ts,
        "entry": [comp_entry, pat_entry, prac_entry, org_entry, enc_entry, *clinical_entries],
    }
