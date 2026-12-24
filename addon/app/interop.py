"""Standards-based import/export.

Two standard formats, plus our own versioned JSON:

- JAHIS electronic medication notebook format (JAHISTC08): the format
  pharmacies already exchange by QR. Import is in jahis.py; here we
  export back in the patient -> pharmacy direction (output type 2).
  The standard has no intake-timestamp record, so intake history is
  carried as patient-entered notes (record 601) -- a documented local
  extension, readable by any JAHIS consumer as free text.

- HL7 FHIR R4, aligned with the JP Core profiles where practical:
  MedicationDispense (dispensing), MedicationAdministration (actual
  intake -- the part the notebook standard lacks), AllergyIntolerance
  (allergy / adverse-reaction notes), Patient and Organization.
  Japanese code systems use the JP Core URIs (HOT, YJ, JAMI usage,
  MERIT-9 units); code types without a JP Core URI keep a local URN
  that preserves the original JAHIS code type, so nothing is lost.
  Remaining quantity and intake source are local extensions.

See docs/STANDARDS.md for the full mapping and rationale.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
EXT_BASE = "https://github.com/CheeseWaGyu/muse-medication/fhir/StructureDefinition"

# JAHIS drug code type -> FHIR CodeSystem URI (JP Core where one exists)
def drug_code_system(code_type: str, code: str) -> str | None:
    if not code:
        return None
    if code_type == "4":
        return "http://capstandard.jp/CodeSystem/YJ-code"
    if code_type == "6":  # HOT, granularity by length
        return f"http://medis.or.jp/CodeSystem/master-HOT{len(code)}"
    if code_type in ("2", "3"):
        # レセプト電算 / 厚労省コード: no JP Core URI in the profile table,
        # keep the JAHIS type in a local URN so the code round-trips.
        return f"urn:muse-medication:jahis-drug-code-type-{code_type}"
    return None


UNIT_CODES = {  # MERIT-9 unit codes for common units; UCUM for metric
    "錠": ("http://jpfhir.jp/fhir/core/mhlw/CodeSystem/MedicationUnitMERIT9Code", "TAB"),
    "カプセル": ("http://jpfhir.jp/fhir/core/mhlw/CodeSystem/MedicationUnitMERIT9Code", "CAP"),
    "包": ("http://jpfhir.jp/fhir/core/mhlw/CodeSystem/MedicationUnitMERIT9Code", "包"),
    "mg": ("http://unitsofmeasure.org", "mg"),
    "ｇ": ("http://unitsofmeasure.org", "g"),
    "g": ("http://unitsofmeasure.org", "g"),
    "mL": ("http://unitsofmeasure.org", "mL"),
    "ml": ("http://unitsofmeasure.org", "mL"),
}


def _quantity(value, unit: str) -> dict | None:
    if value is None:
        return None
    q: dict = {"value": value}
    if unit:
        q["unit"] = unit
        if unit in UNIT_CODES:
            q["system"], q["code"] = UNIT_CODES[unit]
    return q


def _medication_concept(med: dict) -> dict:
    concept: dict = {"text": med["name"]}
    system = drug_code_system(med.get("code_type", ""), med.get("code", ""))
    if system:
        concept["coding"] = [{"system": system, "code": med["code"],
                              "display": med["name"]}]
    return concept


def _fhir_id(prefix: str, raw: str) -> str:
    return prefix + "-" + re.sub(r"[^A-Za-z0-9\-.]", "-", raw)


def fhir_bundle(store) -> dict:
    entries = [{"fullUrl": "Patient/local", "resource": {
        "resourceType": "Patient", "id": "local", "active": True,
        "meta": {"tag": [{"system": EXT_BASE, "code": "anonymous-local-patient",
                          "display": "Identifying details are not stored"}]}}}]
    medicines = store.list_medicines(active_only=False)
    by_id = {}
    pharmacies = {}
    for med in medicines:
        by_id[med["id"]] = med
        if med.get("pharmacy"):
            pharmacies.setdefault(med["pharmacy"], _fhir_id("org", med["pharmacy"]))
    for name, oid in pharmacies.items():
        entries.append({"fullUrl": f"Organization/{oid}", "resource": {
            "resourceType": "Organization", "id": oid, "name": name}})
    for med in medicines:
        dosage_instruction: dict = {"text": med.get("usage", "")}
        if med.get("dosage_form") == "屯服":
            dosage_instruction["asNeededBoolean"] = True
        if med.get("usage_code"):
            dosage_instruction["timing"] = {"code": {"coding": [{
                "system": "http://jami.jp/CodeSystem/MedicationUsage",
                "code": med["usage_code"], "display": med.get("usage", "")}]}}
        if med.get("amount_per_intake") is not None:
            dosage_instruction["doseAndRate"] = [{
                "doseQuantity": _quantity(med["amount_per_intake"], med.get("unit", ""))}]
        dispense: dict = {
            "resourceType": "MedicationDispense",
            "id": _fhir_id("dispense", med["id"]),
            "status": "completed" if med["active"] else "stopped",
            "medicationCodeableConcept": _medication_concept(med),
            "subject": {"reference": "Patient/local"},
            "dosageInstruction": [dosage_instruction],
        }
        if med.get("pharmacy"):
            dispense["performer"] = [{"actor": {
                "reference": f"Organization/{pharmacies[med['pharmacy']]}"}}]
        if med.get("dispensing_date"):
            dispense["whenHandedOver"] = med["dispensing_date"]
        qty = None
        try:
            qty = float(med["quantity"]) if med.get("quantity") else None
        except ValueError:
            pass
        if qty is not None:
            if med.get("quantity_unit") == "日分":
                dispense["daysSupply"] = {"value": qty, "unit": "日",
                                          "system": "http://unitsofmeasure.org",
                                          "code": "d"}
            dispense["quantity"] = _quantity(
                qty if med.get("dosage_form") != "屯服" or med.get("amount_per_intake") is None
                else qty * med["amount_per_intake"], med.get("unit", ""))
        if med.get("remarks"):
            dispense["note"] = [{"text": med["remarks"]}]
        ext = []
        import tsumura as _tsumura
        cls = _tsumura.classify(med.get("name", ""),
                                med.get("manufacturer_code", ""))
        if cls:
            ext.append({"url": f"{EXT_BASE}/tsumura-packaging",
                        "valueString": cls["product_code"]})
        if med.get("remaining") is not None:
            ext.append({"url": f"{EXT_BASE}/remaining-quantity",
                        "valueQuantity": _quantity(med["remaining"],
                                                   med.get("unit", ""))})
        if ext:
            dispense["extension"] = ext
        entries.append({"fullUrl": f"MedicationDispense/{dispense['id']}",
                        "resource": dispense})
    for intake in reversed(store.list_intakes(limit=100000)):
        med = by_id.get(intake["medicine_id"], {})
        admin: dict = {
            "resourceType": "MedicationAdministration",
            "id": _fhir_id("intake", intake["id"]),
            "status": "completed",
            "medicationCodeableConcept": _medication_concept(
                {**med, "name": intake["medicine_name"]}),
            "subject": {"reference": "Patient/local"},
            "effectiveDateTime": intake["taken_at"],
            "extension": [{"url": f"{EXT_BASE}/intake-source",
                           "valueCode": intake["source"]}],
        }
        if intake.get("amount") is not None:
            admin["dosage"] = {"dose": _quantity(intake["amount"], med.get("unit", ""))}
        if intake.get("note"):
            admin["note"] = [{"text": intake["note"]}]
        entries.append({"fullUrl": f"MedicationAdministration/{admin['id']}",
                        "resource": admin})
    for note in store.list_patient_notes():
        if note["kind"] in ("allergy", "adverse"):
            entries.append({"fullUrl": f"AllergyIntolerance/{_fhir_id('note', note['id'])}",
                            "resource": {
                                "resourceType": "AllergyIntolerance",
                                "id": _fhir_id("note", note["id"]),
                                "clinicalStatus": {"coding": [{
                                    "system": "http://terminology.hl7.org/CodeSystem/allergyintolerance-clinical",
                                    "code": "active"}]},
                                "type": "allergy" if note["kind"] == "allergy" else "intolerance",
                                "category": ["medication"],
                                "code": {"text": note["text"]},
                                "patient": {"reference": "Patient/local"},
                                "recordedDate": note["recorded_at"]}})
    return {"resourceType": "Bundle", "type": "collection",
            "timestamp": datetime.now(JST).isoformat(timespec="seconds"),
            "entry": entries}


def import_fhir_bundle(store, bundle: dict) -> dict:
    """Import MedicationDispense / MedicationAdministration /
    AllergyIntolerance resources. Dispenses and administrations are
    idempotent by resource id, or by a content hash when the id is absent."""
    counts = {"medicines": 0, "intakes": 0, "notes": 0, "skipped": 0}
    med_by_key: dict[str, str] = {}
    resources = [e.get("resource", {}) for e in bundle.get("entry", [])]
    for res in resources:
        if res.get("resourceType") != "MedicationDispense":
            continue
        concept = res.get("medicationCodeableConcept", {})
        coding = (concept.get("coding") or [{}])[0]
        name = concept.get("text") or coding.get("display")
        if not name:
            counts["skipped"] += 1
            continue
        dosage = (res.get("dosageInstruction") or [{}])[0]
        dose = ((dosage.get("doseAndRate") or [{}])[0].get("doseQuantity") or {})
        remaining = None
        manufacturer_code = ""
        for ext in res.get("extension", []):
            if ext.get("url", "").endswith("/remaining-quantity"):
                remaining = (ext.get("valueQuantity") or {}).get("value")
            if ext.get("url", "").endswith("/tsumura-packaging"):
                manufacturer_code = ext.get("valueString", "")
        med = store.upsert_medicine({
            "name": name, "code": coding.get("code", ""),
            "code_type": _code_type_from_system(coding.get("system", "")),
            "usage": dosage.get("text", ""),
            "dosage_form": "屯服" if dosage.get("asNeededBoolean") else "",
            "dispensing_date": (res.get("whenHandedOver") or "")[:10],
            "amount_per_intake": dose.get("value"),
            "unit": dose.get("unit", "") or (res.get("quantity") or {}).get("unit", ""),
            "remaining": remaining,
            "remarks": ((res.get("note") or [{}])[0].get("text", "")),
        }, mode="add", idempotency_key=_fhir_idempotency_key("dispense", res))
        if manufacturer_code:
            store.update_medicine(med["id"],
                                  {"manufacturer_code": manufacturer_code})
        counts["medicines"] += 1
        med_by_key[name] = med["id"]
        if coding.get("code"):
            med_by_key[coding["code"]] = med["id"]
    for res in resources:
        rtype = res.get("resourceType")
        if rtype == "MedicationAdministration":
            concept = res.get("medicationCodeableConcept", {})
            coding = (concept.get("coding") or [{}])[0]
            name = concept.get("text") or coding.get("display", "")
            mid = med_by_key.get(coding.get("code", "")) or med_by_key.get(name)
            if not mid:
                hits = [m for m in store.list_medicines() if m["name"] == name]
                mid = hits[0]["id"] if len(hits) == 1 else None
            if not mid or not res.get("effectiveDateTime"):
                counts["skipped"] += 1
                continue
            dose = ((res.get("dosage") or {}).get("dose") or {})
            _, created = store.add_intake(
                mid, taken_at=res["effectiveDateTime"], amount=dose.get("value"),
                note=((res.get("note") or [{}])[0].get("text", "")),
                source="fhir-import",
                idempotency_key=_fhir_idempotency_key("administration", res))
            counts["intakes"] += 1 if created else 0
        elif rtype == "AllergyIntolerance":
            text = (res.get("code") or {}).get("text", "")
            if text:
                kind = "allergy" if res.get("type") == "allergy" else "adverse"
                if store.add_patient_note(kind, text, source="fhir-import"):
                    counts["notes"] += 1
    return counts


def _fhir_idempotency_key(resource_type: str, resource: dict) -> str:
    resource_id = resource.get("id")
    if resource_id:
        if resource_type == "administration":
            return f"fhir:{resource_id}"
        return f"fhir:{resource_type}:{resource_id}"
    canonical = json.dumps(resource, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False).encode("utf-8")
    return f"fhir:{resource_type}:sha256:{hashlib.sha256(canonical).hexdigest()}"


def _code_type_from_system(system: str) -> str:
    if "YJ-code" in system:
        return "4"
    if "master-HOT" in system:
        return "6"
    m = re.search(r"jahis-drug-code-type-(\d)", system)
    return m.group(1) if m else ""


def _jahis_field(value) -> str:
    if value is None:
        return ""
    return re.sub(r"[,\x00-\x1f\x7f-\x9f\u2028\u2029]", " ",
                  str(value)).strip()


def _jahis_date(value) -> str:
    if not isinstance(value, str):
        return ""
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    return ""


def jahis_export(store) -> str:
    """JAHISTC08 text, patient -> pharmacy direction (output type 2).

    Intake history has no standard record, so it is summarised into
    patient-entered notes (601). Patient identity record 1 is omitted:
    this system does not store it.
    """
    lines = ["JAHISTC08,2"]
    note_types = {"allergy": "1", "adverse": "2", "history": "3", "other": "9"}
    for note in store.list_patient_notes():
        if note["kind"] in note_types:
            lines.append(f"2,{note_types[note['kind']]},{_jahis_field(note['text'])},2")
    status = {s["id"]: s for s in store.status()}
    for med in store.list_medicines(active_only=False):
        date = _jahis_date(med.get("dispensing_date"))
        if date:
            lines.append(f"5,{date},2")
        if med.get("pharmacy"):
            lines.append(f"11,{_jahis_field(med['pharmacy'])},,,,,,,2")
        rp = med.get("rp") or "1"
        lines.append(
            f"201,{_jahis_field(rp)},{_jahis_field(med['name'])},"
            f"{_jahis_field(med.get('dosage'))},"
            f"{_jahis_field(med.get('unit'))},{_jahis_field(med.get('code_type') or '1')},"
            f"{_jahis_field(med.get('code'))},2,{_jahis_field(med.get('generic_name'))},"
            f"{_jahis_field(med.get('generic_code_type'))},"
            f"{_jahis_field(med.get('generic_code'))}")
        form_code = {"内服": "1", "内滴": "2", "屯服": "3", "注射": "4",
                     "外用": "5", "浸煎薬": "6", "湯薬": "7"}.get(
                         med.get("dosage_form", ""), "10")
        lines.append(
            f"301,{_jahis_field(rp)},{_jahis_field(med.get('usage'))},"
            f"{_jahis_field(med.get('quantity'))},"
            f"{_jahis_field(med.get('quantity_unit'))},{form_code},"
            f"{_jahis_field(med.get('usage_code_type') or '1')},"
            f"{_jahis_field(med.get('usage_code'))},2")
        if med.get("remarks"):
            lines.append(f"501,{_jahis_field(med['remarks'])},2")
        if med.get("remaining") is not None:
            remaining_text = _jahis_field(
                f"残量目安 {med['remaining']}{med.get('unit', '')}")
            lines.append(
                f"421,{remaining_text},2")
        s = status.get(med["id"])
        if s and s["count_total"]:
            last_taken = _jahis_field(
                (s["last_taken_at"] or "")[:16].replace("T", " "))
            intake_summary = _jahis_field(
                f"{med['name']} 服用記録 累計{s['count_total']}回 最終 {last_taken}")
            lines.append(
                f"601,{intake_summary},"
                f"{datetime.now(JST).strftime('%Y%m%d')}")
    return "\r\n".join(lines) + "\r\n"


def own_json_export(store) -> dict:
    return {
        "schema": "muse-medication/export",
        "schema_version": 1,
        "exported_at": datetime.now(JST).isoformat(timespec="seconds"),
        "medicines": store.list_medicines(active_only=False),
        "intakes": list(reversed(store.list_intakes(limit=100000))),
        "patient_notes": store.list_patient_notes(),
    }
