"""
Server-side FHIR R4 -> Doctor-Friendly Readable Formatter for ProDoc HIU View.

Normalizes both ProDoc's own `fhir_builder.py` NRCeS DocumentBundles and
external HIP FHIR R4 bundles into a structured `readable` dictionary suitable
for clinical rendering without raw JSON or cryptographic material.
"""
from __future__ import annotations

import base64
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))

_SENSITIVE_KEY_RE = re.compile(
    r"(private[_]?key|priv[_]?key|key[_]?material|nonce|link[_]?token|client[_]?secret|password|authorization|access[_]?token|jwt|signature)",
    re.IGNORECASE,
)

HI_TYPE_DISPLAY_MAP = {
    "OPConsultation": "OP Consultation",
    "Prescription": "Prescription",
    "DiagnosticReport": "Diagnostic Report",
    "DischargeSummary": "Discharge Summary",
    "ImmunizationRecord": "Immunization Record",
    "HealthDocumentRecord": "Health Document Record",
    "WellnessRecord": "Wellness Record",
}

ABNORMAL_CODE_MAP = {
    "H": "High",
    "HH": "Critical High",
    "HU": "Significantly High",
    "L": "Low",
    "LL": "Critical Low",
    "LU": "Significantly Low",
    "A": "Abnormal",
    "AA": "Critical Abnormal",
    "POS": "Positive",
    "DET": "Detected",
    "R": "Resistant",
    "RR": "Critically Abnormal",
}

VITAL_KEYWORDS = (
    "blood pressure", "systolic", "diastolic", "heart rate", "pulse",
    "temperature", "respiratory rate", "spo2", "oxygen saturation",
    "weight", "height", "bmi", "body mass", "head circumference",
)
VITAL_SHORT_CODES = {"bp", "temp", "hr", "rr", "spo2", "pr", "wt", "ht", "bmi"}

CHIEF_COMPLAINT_CODES = {"chief-complaint", "chief_complaint", "reason-for-visit", "presenting-complaint"}
ALLERGY_SECTION_KEYWORDS = ("allerg", "intolerance")
COMPLAINT_SECTION_KEYWORDS = ("chief complaint", "complaint", "presenting", "history of present", "symptoms")
VITAL_SECTION_KEYWORDS = ("vital", "physical examination")
DIAGNOSIS_SECTION_KEYWORDS = ("diagnosis", "assessment", "problem", "impression", "condition")
PROCEDURE_SECTION_KEYWORDS = ("procedure", "surgery", "intervention")
ADVICE_SECTION_KEYWORDS = ("advice", "follow", "plan", "instruction", "recommendation", "care plan", "counsel")


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in {"none", "null", "undefined", "nan"}:
        return ""
    return s


def sanitize_sensitive_data(obj: Any) -> Any:
    """Recursively strip private keys, nonces, keyMaterial, and tokens from any object."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                continue
            cleaned[k] = sanitize_sensitive_data(v)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_sensitive_data(item) for item in obj]
    return obj


def format_ist_date(value: Any) -> str:
    """Format an ISO timestamp or YYYY-MM-DD date string as dd-MMM-yyyy in IST."""
    s = _clean_text(value)
    if not s:
        return ""
    # Handle plain YYYY-MM-DD directly
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            d = datetime.strptime(s, "%Y-%m-%d")
            return d.strftime("%d-%b-%Y")
        except ValueError:
            return s
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_ist = dt.astimezone(IST)
        return dt_ist.strftime("%d-%b-%Y")
    except Exception:
        # Try prefix date fallback YYYY-MM-DD
        m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
        if m:
            try:
                return datetime.strptime(m.group(1), "%Y-%m-%d").strftime("%d-%b-%Y")
            except ValueError:
                pass
        return s


def _compute_age(birth_date_str: str) -> str:
    s = _clean_text(birth_date_str)
    if not s:
        return ""
    m = re.match(r"(\d{4})(?:-(\d{2})-(\d{2}))?", s)
    if not m:
        return ""
    try:
        year = int(m.group(1))
        month = int(m.group(2) or 1)
        day = int(m.group(3) or 1)
        dob = date(year, month, day)
        today = datetime.now(IST).date()
        years = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if years < 0:
            return ""
        if years == 0 and m.group(2):
            months = max(1, (today.year - dob.year) * 12 + today.month - dob.month)
            return f"{months} mo"
        return f"{years} yrs"
    except Exception:
        return ""


def _human_gender(gender: Any) -> str:
    g = _clean_text(gender).lower()
    if g in {"m", "male"}:
        return "Male"
    if g in {"f", "female"}:
        return "Female"
    if g in {"o", "other"}:
        return "Other"
    if g in {"u", "unknown"}:
        return "Unknown"
    return g.capitalize() if g else ""


def _codeable_text(cc: Any) -> str:
    if isinstance(cc, str):
        return _clean_text(cc)
    if not isinstance(cc, dict):
        return ""
    t = _clean_text(cc.get("text"))
    if t:
        return t
    codings = cc.get("coding")
    if isinstance(codings, list):
        for c in codings:
            if isinstance(c, dict):
                disp = _clean_text(c.get("display")) or _clean_text(c.get("code"))
                if disp:
                    return disp
    return ""


def _human_name(name_field: Any) -> str:
    if isinstance(name_field, str):
        return _clean_text(name_field)
    if isinstance(name_field, list) and name_field:
        return _human_name(name_field[0])
    if isinstance(name_field, dict):
        t = _clean_text(name_field.get("text"))
        if t:
            return t
        parts: list[str] = []
        prefix = name_field.get("prefix")
        if isinstance(prefix, list):
            parts.extend(_clean_text(p) for p in prefix if _clean_text(p))
        given = name_field.get("given")
        if isinstance(given, list):
            parts.extend(_clean_text(g) for g in given if _clean_text(g))
        elif isinstance(given, str) and _clean_text(given):
            parts.append(_clean_text(given))
        fam = _clean_text(name_field.get("family"))
        if fam:
            parts.append(fam)
        return " ".join(p for p in parts if p)
    return ""


def _add_unique(target: list[str], item: Any) -> None:
    text = _clean_text(item)
    if text and text not in target:
        target.append(text)


def _extract_reference_map(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    ref_map: dict[str, dict[str, Any]] = {}
    for entry in bundle.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        res = entry.get("resource")
        if not isinstance(res, dict):
            continue
        full_url = _clean_text(entry.get("fullUrl"))
        if full_url:
            ref_map[full_url] = res
        rtype = _clean_text(res.get("resourceType"))
        rid = _clean_text(res.get("id"))
        if rtype and rid:
            ref_map[f"{rtype}/{rid}"] = res
            ref_map[rid] = res
    return ref_map


def _resolve_ref(ref_obj: Any, ref_map: dict[str, dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(ref_obj, dict):
        return None, ""
    disp = _clean_text(ref_obj.get("display"))
    ref = _clean_text(ref_obj.get("reference"))
    res = ref_map.get(ref) if ref else None
    return res, disp


def _extract_patient_info(res: dict[str, Any] | None, ref_display: str = "") -> dict[str, str]:
    info = {
        "name": ref_display,
        "gender": "",
        "age": "",
        "ageGender": "",
        "abhaAddress": "",
        "abhaNumber": "",
    }
    if not isinstance(res, dict):
        return info
    nm = _human_name(res.get("name")) or ref_display
    gender = _human_gender(res.get("gender"))
    age = _compute_age(_clean_text(res.get("birthDate")))
    abha_addr = ""
    abha_num = ""
    for ident in res.get("identifier") or []:
        if not isinstance(ident, dict):
            continue
        sys_str = _clean_text(ident.get("system")).lower()
        val = _clean_text(ident.get("value"))
        if not val:
            continue
        if "phr" in sys_str or "@" in val:
            abha_addr = abha_addr or val
        elif "healthid" in sys_str or re.fullmatch(r"\d{2}-\d{4}-\d{4}-\d{4}|\d{14}", val):
            abha_num = abha_num or val
    age_gender_parts = [p for p in (age, gender) if p]
    info.update({
        "name": nm,
        "gender": gender,
        "age": age,
        "ageGender": " / ".join(age_gender_parts),
        "abhaAddress": abha_addr,
        "abhaNumber": abha_num,
    })
    return info


def _quantity_str(q: Any) -> tuple[str, str]:
    if not isinstance(q, dict):
        return "", ""
    val = q.get("value")
    unit = _clean_text(q.get("unit")) or _clean_text(q.get("code"))
    if val is None:
        return "", unit
    return str(val), unit


def _extract_medication_row(res: dict[str, Any], ref_map: dict[str, dict[str, Any]]) -> dict[str, str] | None:
    drug = _codeable_text(res.get("medicationCodeableConcept"))
    if not drug and isinstance(res.get("medicationReference"), dict):
        med_res, med_disp = _resolve_ref(res.get("medicationReference"), ref_map)
        drug = med_disp or (_codeable_text(med_res.get("code")) if isinstance(med_res, dict) else "")
    if not drug:
        return None

    dose = ""
    frequency = ""
    duration = ""

    # Handle fhir_builder.py dict fallback where medication dict was json.dumps'd into .text
    if drug.startswith("{") and drug.endswith("}"):
        try:
            parsed_m = json.loads(drug)
        except Exception:
            parsed_m = None
        if isinstance(parsed_m, dict):
            drug = _clean_text(parsed_m.get("drug") or parsed_m.get("name") or parsed_m.get("medication")) or drug
            dose = _clean_text(parsed_m.get("dose") or parsed_m.get("dosage"))
            frequency = _clean_text(parsed_m.get("frequency"))
            duration = _clean_text(parsed_m.get("duration"))

    dosages = res.get("dosageInstruction")
    if isinstance(dosages, list) and dosages:
        d0 = dosages[0] if isinstance(dosages[0], dict) else {}
        text = _clean_text(d0.get("text"))
        # Dose quantity
        dose_rates = d0.get("doseAndRate")
        if isinstance(dose_rates, list) and dose_rates and isinstance(dose_rates[0], dict):
            dq = dose_rates[0].get("doseQuantity")
            dv, du = _quantity_str(dq)
            if dv:
                dose = f"{dv} {du}".strip()
        # Timing
        timing = d0.get("timing")
        if isinstance(timing, dict):
            t_code = _codeable_text(timing.get("code"))
            rep = timing.get("repeat") if isinstance(timing.get("repeat"), dict) else {}
            if t_code:
                frequency = t_code
            elif rep.get("frequency") and rep.get("period"):
                pu = _clean_text(rep.get("periodUnit")) or "day"
                pu_label = {"d": "day", "h": "hr", "wk": "week", "mo": "month"}.get(pu, pu)
                frequency = f"{rep.get('frequency')}x / {rep.get('period')} {pu_label}"
            bd = rep.get("boundsDuration") if isinstance(rep.get("boundsDuration"), dict) else {}
            bv, bu = _quantity_str(bd)
            if bv:
                duration = f"{bv} {bu}".strip()
        if not dose and not frequency and text:
            frequency = text
        elif not dose and text:
            dose = text

    if not duration and isinstance(res.get("dispenseRequest"), dict):
        sup = res["dispenseRequest"].get("expectedSupplyDuration")
        sv, su = _quantity_str(sup)
        if sv:
            duration = f"{sv} {su}".strip()

    if not dose and not frequency and not duration and isinstance(res.get("note"), list) and res["note"]:
        n0 = res["note"][0]
        if isinstance(n0, dict):
            frequency = _clean_text(n0.get("text"))

    return {
        "drug": drug,
        "dose": dose or "-",
        "frequency": frequency or "-",
        "duration": duration or "-",
    }


def _extract_observation(res: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Return ('vital', {label, value}) or ('lab', {test, result, unit, referenceRange, abnormalFlag})."""
    cats = []
    for cat in res.get("category") or []:
        if isinstance(cat, dict):
            cats.append(_codeable_text(cat).lower())
            for cd in cat.get("coding") or []:
                if isinstance(cd, dict):
                    cats.append(_clean_text(cd.get("code")).lower())

    code_text = _codeable_text(res.get("code")) or "Observation"
    code_lower = code_text.lower()
    code_tokens = set(re.findall(r"[a-z0-9]+", code_lower))
    is_vital = (
        any("vital" in c for c in cats)
        or any(kw in code_lower for kw in VITAL_KEYWORDS)
        or bool(code_tokens & VITAL_SHORT_CODES)
    )
    is_lab = any("lab" in c or "imaging" in c for c in cats)

    # Components (e.g. Blood Pressure systolic / diastolic)
    comps = res.get("component")
    if isinstance(comps, list) and comps:
        comp_parts: list[str] = []
        unit_shared = ""
        for comp in comps:
            if not isinstance(comp, dict):
                continue
            cn = _codeable_text(comp.get("code"))
            vq, vu = _quantity_str(comp.get("valueQuantity"))
            vs = vq or _clean_text(comp.get("valueString")) or _codeable_text(comp.get("valueCodeableConcept"))
            if vu and not unit_shared:
                unit_shared = vu
            if vs:
                comp_parts.append(f"{cn}: {vs}" if (cn and len(comps) > 2) else vs)
        val_display = " / ".join(comp_parts)
        if val_display:
            full_val = f"{val_display} {unit_shared}".strip()
            if is_vital or not is_lab:
                return "vital", {"label": code_text, "value": full_val}
            return "lab", {
                "test": code_text,
                "result": val_display,
                "unit": unit_shared or "-",
                "referenceRange": "-",
                "abnormalFlag": "",
            }

    vq, vu = _quantity_str(res.get("valueQuantity"))
    vs = _clean_text(res.get("valueString"))
    vc = _codeable_text(res.get("valueCodeableConcept"))
    vb = ""
    if res.get("valueBoolean") is not None:
        vb = "Yes" if res.get("valueBoolean") else "No"
    result_val = vq or vs or vc or vb

    # Reference range
    ref_ranges: list[str] = []
    for rr in res.get("referenceRange") or []:
        if not isinstance(rr, dict):
            continue
        rtext = _clean_text(rr.get("text"))
        if rtext:
            ref_ranges.append(rtext)
        else:
            lo_v, lo_u = _quantity_str(rr.get("low"))
            hi_v, hi_u = _quantity_str(rr.get("high"))
            if lo_v and hi_v:
                u = hi_u or lo_u
                ref_ranges.append(f"{lo_v} - {hi_v} {u}".strip())
            elif lo_v:
                ref_ranges.append(f">= {lo_v} {lo_u}".strip())
            elif hi_v:
                ref_ranges.append(f"<= {hi_v} {hi_u}".strip())
    ref_range_str = ", ".join(ref_ranges) or "-"

    # Abnormal flag
    flag = ""
    for interp in res.get("interpretation") or []:
        if not isinstance(interp, dict):
            continue
        for cd in interp.get("coding") or []:
            if isinstance(cd, dict):
                code = _clean_text(cd.get("code")).upper()
                disp = _clean_text(cd.get("display"))
                if code and code != "N":
                    flag = ABNORMAL_CODE_MAP.get(code, disp or code)
                    break
        if not flag:
            itxt = _clean_text(interp.get("text"))
            if itxt and itxt.lower() != "normal":
                flag = itxt
        if flag:
            break

    if not result_val:
        if isinstance(res.get("note"), list) and res["note"]:
            n0 = res["note"][0]
            if isinstance(n0, dict):
                result_val = _clean_text(n0.get("text"))
    if not result_val:
        return "", None

    if is_vital and not is_lab:
        return "vital", {"label": code_text, "value": f"{result_val} {vu}".strip()}

    return "lab", {
        "test": code_text,
        "result": result_val,
        "unit": vu or "-",
        "referenceRange": ref_range_str,
        "abnormalFlag": flag,
    }


def _classify_condition(res: dict[str, Any], section_hint: str = "") -> str:
    cats = []
    for cat in res.get("category") or []:
        if isinstance(cat, dict):
            cats.append(_codeable_text(cat).lower())
            for cd in cat.get("coding") or []:
                if isinstance(cd, dict):
                    cats.append(_clean_text(cd.get("code")).lower())
    hint = section_hint.lower()
    if any(c in CHIEF_COMPLAINT_CODES or "complaint" in c or "symptom" in c for c in cats) or any(
        kw in hint for kw in COMPLAINT_SECTION_KEYWORDS
    ):
        return "chiefComplaints"
    return "diagnosis"


def _extract_document_reference_items(
    res: dict[str, Any],
    *,
    chief_complaints: list[str],
    diagnosis: list[str],
    allergies: list[str],
    procedures: list[str],
    advice: list[str],
    vitals: list[dict[str, str]],
    medications: list[dict[str, str]],
    labs: list[dict[str, Any]],
) -> tuple[str, str]:
    """Decode text/json DocumentReference content without leaking raw JSON."""
    doc_type = _codeable_text(res.get("type"))
    doc_desc = _clean_text(res.get("description"))
    extracted_doctor = ""
    extracted_facility = ""

    for content_item in res.get("content") or []:
        if not isinstance(content_item, dict):
            continue
        att = content_item.get("attachment")
        if not isinstance(att, dict):
            continue
        ctype = _clean_text(att.get("contentType")).lower()
        b64 = _clean_text(att.get("data"))
        if not b64:
            continue
        if ctype and not (ctype.startswith("text/") or "json" in ctype):
            _add_unique(advice, f"Attached document ({_clean_text(att.get('title')) or doc_type or ctype})")
            continue
        try:
            decoded = base64.b64decode(b64).decode("utf-8", errors="ignore").strip()
        except Exception:
            continue
        if not decoded:
            continue
        if decoded.startswith("{") and decoded.endswith("}"):
            try:
                payload = json.loads(decoded)
            except Exception:
                payload = None
            if isinstance(payload, dict):
                extracted_doctor = extracted_doctor or _clean_text(payload.get("doctor") or payload.get("doctorName"))
                extracted_facility = extracted_facility or _clean_text(payload.get("facility") or payload.get("facilityName"))
                for key_cc in ("chiefComplaint", "chiefComplaints", "symptoms", "complaints"):
                    val = payload.get(key_cc)
                    if isinstance(val, list):
                        for v in val:
                            _add_unique(chief_complaints, v)
                    else:
                        _add_unique(chief_complaints, val)
                for key_dx in ("diagnosis", "diagnoses", "impression", "clinicalDiagnosis"):
                    val = payload.get(key_dx)
                    if isinstance(val, list):
                        for v in val:
                            _add_unique(diagnosis, v)
                    else:
                        _add_unique(diagnosis, val)
                for key_alg in ("allergies", "allergy"):
                    val = payload.get(key_alg)
                    if isinstance(val, list):
                        for v in val:
                            _add_unique(allergies, v)
                    else:
                        _add_unique(allergies, val)
                for key_proc in ("procedures", "procedure"):
                    val = payload.get(key_proc)
                    if isinstance(val, list):
                        for v in val:
                            _add_unique(procedures, v)
                    else:
                        _add_unique(procedures, val)
                for key_adv in ("notes", "advice", "followUp", "followup", "instructions", "plan"):
                    val = payload.get(key_adv)
                    if isinstance(val, list):
                        for v in val:
                            _add_unique(advice, v)
                    else:
                        _add_unique(advice, val)
                if isinstance(payload.get("vitals"), dict):
                    for vk, vv in payload["vitals"].items():
                        vtxt = _clean_text(vv)
                        if vtxt and not any(v["label"] == str(vk) for v in vitals):
                            vitals.append({"label": _humanize_key(str(vk)), "value": vtxt})
                if isinstance(payload.get("medications"), list):
                    for m in payload["medications"]:
                        if isinstance(m, str):
                            ms = _clean_text(m)
                            if ms and not any(x["drug"].lower() == ms.lower() for x in medications):
                                medications.append({"drug": ms, "dose": "-", "frequency": "-", "duration": "-"})
                        elif isinstance(m, dict):
                            dn = _clean_text(m.get("drug") or m.get("name") or m.get("medication"))
                            if dn and not any(x["drug"].lower() == dn.lower() for x in medications):
                                medications.append({
                                    "drug": dn,
                                    "dose": _clean_text(m.get("dose") or m.get("dosage")) or "-",
                                    "frequency": _clean_text(m.get("frequency")) or "-",
                                    "duration": _clean_text(m.get("duration")) or "-",
                                })
                if isinstance(payload.get("labs"), list):
                    for lb in payload["labs"]:
                        if isinstance(lb, dict):
                            tn = _clean_text(lb.get("test") or lb.get("name"))
                            rv = _clean_text(lb.get("result") or lb.get("value"))
                            if tn and rv and not any(x["test"].lower() == tn.lower() for x in labs):
                                labs.append({
                                    "test": tn,
                                    "result": rv,
                                    "unit": _clean_text(lb.get("unit")) or "-",
                                    "referenceRange": _clean_text(lb.get("referenceRange") or lb.get("range")) or "-",
                                    "abnormalFlag": _clean_text(lb.get("abnormalFlag") or lb.get("flag")),
                                })
                continue
        # Plain text attachment
        for line in decoded.splitlines():
            clean_line = _clean_text(line)
            if clean_line and not _SENSITIVE_KEY_RE.search(clean_line):
                _add_unique(advice, clean_line)

    if doc_desc and not any(doc_desc.lower() in a.lower() for a in advice) and not diagnosis:
        _add_unique(advice, doc_desc)
    return extracted_doctor, extracted_facility


def _humanize_key(k: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", k).replace("_", " ").strip()
    return s[:1].upper() + s[1:] if s else k


def _flatten_resource_pairs(res: dict[str, Any]) -> list[dict[str, str]]:
    """Turn an unknown FHIR resource into safe label/value pairs (never raw JSON)."""
    pairs: list[dict[str, str]] = []
    skip_keys = {"resourceType", "id", "meta", "text", "extension", "modifierExtension"}
    for k, v in res.items():
        if k in skip_keys or _SENSITIVE_KEY_RE.search(str(k)):
            continue
        label = _humanize_key(str(k))
        val_str = ""
        if isinstance(v, (str, int, float, bool)):
            val_str = _clean_text(v)
        elif isinstance(v, dict):
            if "text" in v or "coding" in v:
                val_str = _codeable_text(v)
            elif "value" in v:
                qv, qu = _quantity_str(v)
                val_str = f"{qv} {qu}".strip()
            elif "display" in v:
                val_str = _clean_text(v.get("display"))
            elif "start" in v or "end" in v:
                st = format_ist_date(v.get("start"))
                en = format_ist_date(v.get("end"))
                val_str = " to ".join(x for x in (st, en) if x)
        elif isinstance(v, list) and v:
            items: list[str] = []
            for el in v[:6]:
                if isinstance(el, str):
                    s = _clean_text(el)
                    if s:
                        items.append(s)
                elif isinstance(el, dict):
                    s = _codeable_text(el) or _clean_text(el.get("text")) or _clean_text(el.get("display")) or _human_name(el)
                    if s:
                        items.append(s)
            val_str = ", ".join(items)
        if val_str and not val_str.startswith("urn:uuid:"):
            pairs.append({"label": label, "value": val_str})
    return pairs


def format_fhir_record_readable(rec: dict[str, Any]) -> dict[str, Any]:
    """Convert one DB/push health record dict into a normalized clinical `readable` dict."""
    rec = rec if isinstance(rec, dict) else {}
    record_id = _clean_text(rec.get("recordId") or rec.get("id"))
    hi_type = _clean_text(rec.get("hiType"))
    cc_ref = _clean_text(rec.get("careContextReference"))
    raw_title = _clean_text(rec.get("title"))
    raw_date = _clean_text(rec.get("date"))

    bundle = rec.get("fhirBundle")
    if isinstance(bundle, str):
        try:
            bundle = json.loads(bundle)
        except Exception:
            bundle = {}
    if not isinstance(bundle, dict):
        bundle = {}

    ref_map = _extract_reference_map(bundle)
    entries = [e.get("resource") for e in (bundle.get("entry") or []) if isinstance(e, dict) and isinstance(e.get("resource"), dict)]

    # Build section hint map (fullUrl/ref -> section title)
    section_hint_by_ref: dict[str, str] = {}
    composition = next((r for r in entries if r.get("resourceType") == "Composition"), None)
    if composition:
        for sec in composition.get("section") or []:
            if not isinstance(sec, dict):
                continue
            sec_title = _clean_text(sec.get("title")) or _codeable_text(sec.get("code"))
            for er in sec.get("entry") or []:
                if isinstance(er, dict) and er.get("reference"):
                    section_hint_by_ref[_clean_text(er["reference"])] = sec_title

    # Map reverse ref lookup so each resource can know its Composition section title
    ref_by_id = {id(r): _clean_text(e.get("fullUrl")) for e, r in ((e, e.get("resource")) for e in (bundle.get("entry") or []) if isinstance(e, dict) and isinstance(e.get("resource"), dict))}

    patient_res = next((r for r in entries if r.get("resourceType") == "Patient"), None)
    patient_disp = ""
    comp_date = ""
    comp_title = ""
    doctor = ""
    facility = ""

    if composition:
        comp_title = _clean_text(composition.get("title")) or _codeable_text(composition.get("type"))
        comp_date = _clean_text(composition.get("date"))
        if isinstance(composition.get("subject"), dict):
            subj_res, subj_disp = _resolve_ref(composition["subject"], ref_map)
            patient_res = patient_res or subj_res
            patient_disp = subj_disp
        for auth in composition.get("author") or []:
            auth_res, auth_disp = _resolve_ref(auth, ref_map)
            if auth_res and auth_res.get("resourceType") == "Practitioner":
                doctor = doctor or _human_name(auth_res.get("name")) or auth_disp
            elif auth_res and auth_res.get("resourceType") == "Organization":
                facility = facility or _clean_text(auth_res.get("name")) or auth_disp
            else:
                doctor = doctor or auth_disp
        if isinstance(composition.get("custodian"), dict):
            cust_res, cust_disp = _resolve_ref(composition["custodian"], ref_map)
            facility = facility or (_clean_text(cust_res.get("name")) if cust_res else "") or cust_disp

    if not doctor:
        prac = next((r for r in entries if r.get("resourceType") == "Practitioner"), None)
        if prac:
            doctor = _human_name(prac.get("name"))
    if not facility:
        org = next((r for r in entries if r.get("resourceType") == "Organization"), None)
        if org:
            facility = _clean_text(org.get("name"))

    patient_info = _extract_patient_info(patient_res, patient_disp)

    chief_complaints: list[str] = []
    vitals: list[dict[str, str]] = []
    diagnosis: list[str] = []
    allergies: list[str] = []
    procedures: list[str] = []
    advice_follow_up: list[str] = []
    medications: list[dict[str, str]] = []
    labs: list[dict[str, Any]] = []
    other_resources: list[dict[str, Any]] = []

    known_handled_types = {
        "Composition",
        "Patient",
        "Practitioner",
        "Organization",
        "Encounter",
        "Condition",
        "MedicationRequest",
        "MedicationStatement",
        "Observation",
        "DiagnosticReport",
        "AllergyIntolerance",
        "Procedure",
        "CarePlan",
        "Appointment",
        "DocumentReference",
    }

    for res in entries:
        rtype = _clean_text(res.get("resourceType"))
        if not rtype or rtype in {"Composition", "Patient", "Practitioner", "Organization"}:
            continue

        full_ref = ref_by_id.get(id(res), "")
        sec_hint = section_hint_by_ref.get(full_ref, "")
        if not sec_hint and res.get("id"):
            sec_hint = section_hint_by_ref.get(f"{rtype}/{res['id']}", "")

        if rtype == "Encounter":
            for rc in res.get("reasonCode") or []:
                _add_unique(chief_complaints, _codeable_text(rc))
            continue

        if rtype == "Condition":
            cond_text = _codeable_text(res.get("code"))
            bucket = _classify_condition(res, sec_hint)
            if cond_text:
                if bucket == "chiefComplaints":
                    _add_unique(chief_complaints, cond_text)
                else:
                    _add_unique(diagnosis, cond_text)
            for nt in res.get("note") or []:
                if isinstance(nt, dict):
                    _add_unique(advice_follow_up, nt.get("text"))
            continue

        if rtype in {"MedicationRequest", "MedicationStatement"}:
            row = _extract_medication_row(res, ref_map)
            if row:
                medications.append(row)
            continue

        if rtype == "Observation":
            kind, obs_item = _extract_observation(res)
            if kind == "vital" and obs_item:
                vitals.append(obs_item)
            elif kind == "lab" and obs_item:
                labs.append(obs_item)
            continue

        if rtype == "DiagnosticReport":
            rep_title = _codeable_text(res.get("code"))
            concl = _clean_text(res.get("conclusion"))
            if concl:
                _add_unique(diagnosis, f"{rep_title}: {concl}" if rep_title else concl)
            for cc in res.get("conclusionCode") or []:
                _add_unique(diagnosis, _codeable_text(cc))
            continue

        if rtype == "AllergyIntolerance":
            alg_name = _codeable_text(res.get("code"))
            crit = _clean_text(res.get("criticality"))
            reactions: list[str] = []
            for rx in res.get("reaction") or []:
                if isinstance(rx, dict):
                    for mf in rx.get("manifestation") or []:
                        mt = _codeable_text(mf)
                        if mt:
                            reactions.append(mt)
            if alg_name:
                extra = []
                if reactions:
                    extra.append(", ".join(reactions))
                if crit:
                    extra.append(crit)
                _add_unique(allergies, f"{alg_name} ({'; '.join(extra)})" if extra else alg_name)
            continue

        if rtype == "Procedure":
            pname = _codeable_text(res.get("code"))
            pdate = format_ist_date(res.get("performedDateTime") or (res.get("performedPeriod") or {}).get("start"))
            if pname:
                _add_unique(procedures, f"{pname} ({pdate})" if pdate else pname)
            continue

        if rtype == "CarePlan":
            _add_unique(advice_follow_up, res.get("title"))
            _add_unique(advice_follow_up, res.get("description"))
            for act in res.get("activity") or []:
                if isinstance(act, dict) and isinstance(act.get("detail"), dict):
                    dtl = act["detail"]
                    _add_unique(advice_follow_up, dtl.get("description") or _codeable_text(dtl.get("code")))
            continue

        if rtype == "Appointment":
            appt_dt = format_ist_date(res.get("start"))
            appt_desc = _clean_text(res.get("description"))
            if appt_dt or appt_desc:
                lbl = f"Follow-up: {appt_dt}" if appt_dt else "Follow-up"
                if appt_desc:
                    lbl = f"{lbl} — {appt_desc}"
                _add_unique(advice_follow_up, lbl)
            continue

        if rtype == "DocumentReference":
            doc_doc, doc_fac = _extract_document_reference_items(
                res,
                chief_complaints=chief_complaints,
                diagnosis=diagnosis,
                allergies=allergies,
                procedures=procedures,
                advice=advice_follow_up,
                vitals=vitals,
                medications=medications,
                labs=labs,
            )
            doctor = doctor or doc_doc
            facility = facility or doc_fac
            continue

        if rtype not in known_handled_types:
            fields = _flatten_resource_pairs(res)
            if fields:
                other_resources.append({
                    "resourceType": rtype,
                    "heading": _humanize_key(rtype),
                    "fields": fields,
                })

    # Fallback: if Bundle is empty or record only carries flat clinical fields
    if isinstance(rec.get("content"), dict):
        flat = rec["content"]
        doctor = doctor or _clean_text(flat.get("doctor"))
        facility = facility or _clean_text(flat.get("facility"))
        _add_unique(diagnosis, flat.get("diagnosis"))
        _add_unique(advice_follow_up, flat.get("notes") or flat.get("advice"))

    effective_date = comp_date or _clean_text(bundle.get("timestamp")) or raw_date
    date_display = format_ist_date(effective_date)
    hi_display = HI_TYPE_DISPLAY_MAP.get(hi_type, _humanize_key(hi_type) if hi_type else "Health Record")
    title_final = comp_title or raw_title or hi_display

    sections: dict[str, Any] = {}
    if chief_complaints:
        sections["chiefComplaints"] = chief_complaints
    if vitals:
        sections["vitals"] = vitals
    if diagnosis:
        sections["diagnosis"] = diagnosis
    if allergies:
        sections["allergies"] = allergies
    if procedures:
        sections["procedures"] = procedures
    if advice_follow_up:
        sections["adviceAndFollowUp"] = advice_follow_up

    return {
        "recordId": record_id,
        "title": title_final,
        "hiType": hi_type,
        "hiTypeDisplay": hi_display,
        "careContextReference": cc_ref,
        "dateDisplay": date_display,
        "doctor": doctor,
        "facility": facility,
        "patient": patient_info,
        "sections": sections,
        "medications": medications,
        "labs": labs,
        "otherResources": other_resources,
    }


def build_patient_summary(records: list[dict[str, Any]]) -> dict[str, str]:
    """Compute a unified patient header {name, ageGender, abhaAddress} across formatted records."""
    summary = {"name": "", "ageGender": "", "abhaAddress": ""}
    for rec in records or []:
        rd = rec.get("readable") if isinstance(rec, dict) else None
        p = rd.get("patient") if isinstance(rd, dict) else None
        if not isinstance(p, dict):
            continue
        if not summary["name"] and _clean_text(p.get("name")):
            summary["name"] = _clean_text(p["name"])
        if not summary["ageGender"] and _clean_text(p.get("ageGender")):
            summary["ageGender"] = _clean_text(p["ageGender"])
        if not summary["abhaAddress"] and _clean_text(p.get("abhaAddress")):
            summary["abhaAddress"] = _clean_text(p["abhaAddress"])
        if all(summary.values()):
            break
    return summary
