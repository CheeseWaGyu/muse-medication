"""Parser for JAHIS electronic medication notebook (電子版お薬手帳) data.

Reference: JAHIS技術文書 24-104
「JAHIS電子版お薬手帳データフォーマット仕様書 Ver.2.6」(2024-09)
https://www.jahis.jp/files/user/04_JAHIS%20standard/24-104_JAHIS%E9%9B%BB%E5%AD%90%E7%89%88%E3%81%8A%E8%96%AC%E6%89%8B%E5%B8%B3%E3%83%87%E3%83%BC%E3%82%BF%E3%83%95%E3%82%A9%E3%83%BC%E3%83%9E%E3%83%83%E3%83%88%E4%BB%95%E6%A7%98%E6%9B%B8Ver.2.6.pdf

The QR payload itself is not defined by that document (QR version / error
correction / symbol splitting are out of scope).  What is defined is the
text inside: comma-separated records, one per CRLF line, ASCII/Shift-JIS,
no quoting (a half-width comma never appears inside a field), empty field
= omitted, optional EOF (0x1A).

This parser is deliberately tolerant of older versions (shorter records,
missing trailing fields) and of unknown record numbers (kept raw).
Patient-identifying record 1 is redacted unless keep_patient=True.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

# record number -> ordered field names (Ver.2.6 layouts)
RECORD_FIELDS: dict[str, list[str]] = {
    "1": ["patient_name", "sex", "birth_date", "postal_code", "address",
          "phone", "emergency_contact", "blood_type", "weight_kg", "name_kana"],
    "2": ["note_type", "content", "creator"],          # 1 allergy 2 adverse 3 history 9 other
    "3": ["name", "start_date", "end_date", "creator", "seq", "jan_code"],  # OTC
    "31": ["seq", "ingredient", "code_type", "code", "creator"],
    "4": ["memo", "input_date", "creator"],
    "5": ["dispensing_date", "creator"],
    "11": ["name", "prefecture_code", "point_table", "institution_code",
           "postal_code", "address", "phone", "creator"],
    "15": ["name", "contact", "creator"],
    "51": ["name", "prefecture_code", "point_table", "institution_code", "creator"],
    "55": ["name", "department", "creator"],
    "201": ["rp", "name", "dosage", "unit", "code_type", "code", "creator",
            "generic_name", "generic_code_type", "generic_code"],
    "281": ["rp", "supplement", "creator"],
    "291": ["rp", "caution", "creator"],
    "301": ["rp", "usage", "quantity", "quantity_unit", "dosage_form_code",
            "usage_code_type", "usage_code", "creator"],
    "311": ["rp", "supplement", "creator"],
    "391": ["rp", "caution", "creator"],
    "401": ["caution", "creator"],
    "411": ["content", "info_type", "creator"],
    "421": ["remaining_medicine", "creator"],
    "501": ["remark", "creator"],
    "601": ["patient_note", "input_date"],
    "701": ["pharmacist_name", "pharmacy_name", "contact",
            "start_date", "end_date", "creator"],
    "911": ["data_id", "split_total", "split_seq"],
}

DRUG_CODE_TYPES = {"1": "コードなし", "2": "レセプト電算コード",
                   "3": "厚労省コード", "4": "YJコード", "6": "HOTコード"}
# 別表4 剤形コード (common values)
DOSAGE_FORMS = {"1": "内服", "2": "内滴", "3": "屯服", "4": "注射", "5": "外用",
                "6": "浸煎薬", "7": "湯薬", "8": "材料", "9": "材料", "10": "その他"}
# What 201.dosage means depends on the 301 dosage form (spec table 3-20).
DOSAGE_MEANING = {"1": "1日量", "2": "全量", "3": "1回量", "4": "全量", "5": "全量",
                  "6": "1日量", "7": "1日量", "10": "全量"}

_ERA_BASE = {"M": 1868, "T": 1912, "S": 1926, "H": 1989, "R": 2019}


def parse_jahis_date(value: str) -> str | None:
    """YYYYMMDD or GYYMMDD (e.g. R020410, H280411) -> ISO date, else None."""
    value = (value or "").strip()
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", value)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    else:
        m = re.fullmatch(r"([MTSHR])(\d{2})(\d{2})(\d{2})", value)
        if not m:
            return None
        era, yy, mo, d = m.group(1), int(m.group(2)), int(m.group(3)), int(m.group(4))
        y = _ERA_BASE[era] + yy - 1
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def decode_payload(raw: bytes) -> str:
    """QR bytes -> text. Spec says ASCII or Shift-JIS; some generators emit UTF-8."""
    raw = raw.rstrip(b"\x1a")
    for enc in ("utf-8", "cp932"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "JAHISTC" in text or enc == "cp932":
            return text
    return raw.decode("cp932", errors="replace")


@dataclass
class Parsed:
    version: str = ""            # e.g. JAHISTC08
    output_type: str = ""        # 1: institution->patient, 2: patient->institution
    records: list[dict] = field(default_factory=list)   # {no, fields{}, raw[]}
    split: dict | None = None    # 911 info if present
    warnings: list[str] = field(default_factory=list)
    raw_text: str = ""

    def by_no(self, no: str) -> list[dict]:
        return [r["fields"] for r in self.records if r["no"] == no]


def parse_text(text: str, *, keep_patient: bool = False) -> Parsed:
    text = text.replace("\x1a", "").strip("\r\n")
    lines = [ln for ln in re.split(r"\r\n|\r|\n", text) if ln.strip() != ""]
    out = Parsed(raw_text=text)
    if not lines:
        out.warnings.append("empty payload")
        return out
    head = lines[0].split(",")
    if not re.fullmatch(r"JAHISTC\d{2}", head[0].strip()):
        out.warnings.append(
            f"先頭行が JAHISTCxx ではありません: {head[0]!r} "
            "(院外処方箋QRは JAHISxx、独自形式の可能性もあります)")
    else:
        out.version = head[0].strip()
        out.output_type = head[1].strip() if len(head) > 1 else ""
        lines = lines[1:]
    for ln in lines:
        parts = ln.split(",")  # no quoting in this format; fields never contain ','
        no = parts[0].strip()
        values = [p.strip() for p in parts[1:]]
        names = RECORD_FIELDS.get(no)
        if names is None:
            out.records.append({"no": no, "fields": {}, "raw": values})
            out.warnings.append(f"未知のレコードNo.{no} を raw のまま保持")
            continue
        if len(values) > len(names):
            out.warnings.append(f"レコード{no}: 項目数が仕様より多い ({len(values)}>{len(names)})")
        fields = {name: (values[i] if i < len(values) else "")
                  for i, name in enumerate(names)}
        if no == "911":
            out.split = fields
        if no == "1" and not keep_patient:
            fields = {k: ("<redacted>" if v else "") for k, v in fields.items()}
        out.records.append({"no": no, "fields": fields, "raw": values})
    return out


def merge_split(parts: list[Parsed]) -> Parsed:
    """Merge split data in any of the forms seen in the wild:

    - JAHIS-level split: every part has a header and a 911 record.
    - QR structured-append read symbol by symbol: later parts are raw
      continuations without a header, possibly cut mid-record, so the
      texts are concatenated in scan order and parsed once.
    - Several complete payloads: records are merged in order.
    """
    if len(parts) == 1:
        return parts[0]
    splits = [p.split for p in parts]
    if all(s is None for s in splits):
        if any(not p.version for p in parts[1:]):
            return parse_text("".join(p.raw_text for p in parts))
        merged = Parsed(version=parts[0].version,
                        output_type=parts[0].output_type)
        for p in parts:
            merged.records += p.records
            merged.warnings += p.warnings
        return merged
    if any(s is None for s in splits):
        raise ValueError("分割データの一部に 911 レコードがありません")
    ids = {s["data_id"] for s in splits}
    totals = {s["split_total"] for s in splits}
    seqs = sorted(int(s["split_seq"]) for s in splits)
    if len(ids) != 1 or len(totals) != 1:
        raise ValueError(f"911 の data_id/分割数が一致しません: {splits}")
    total = int(totals.pop())
    if seqs != list(range(1, total + 1)):
        raise ValueError(f"分割が揃っていません: 必要 1..{total}, 取得 {seqs}")
    merged = Parsed(version=parts[0].version, output_type=parts[0].output_type)
    for p in sorted(parts, key=lambda p: int(p.split["split_seq"])):
        merged.records += [r for r in p.records if r["no"] != "911"]
        merged.warnings += p.warnings
    return merged


def summarise(parsed: Parsed) -> dict:
    """Group records into dispensing events -> RP groups -> medicines.

    A new dispensing event starts at each record 5. Within it, medicines
    (201) and usage (301) are joined by RP number. Note the spec warns an
    RP is a prescription instruction unit, not necessarily one intake time.
    """
    events: list[dict] = []
    current: dict | None = None

    def ensure_event() -> dict:
        nonlocal current
        if current is None:
            current = {"dispensing_date": None, "pharmacy": None,
                       "prescriber_institution": None, "rps": {},
                       "cautions": [], "remarks": []}
            events.append(current)
        return current

    for rec in parsed.records:
        no, f = rec["no"], rec["fields"]
        if no == "5":
            current = None
            ev = ensure_event()
            ev["dispensing_date"] = parse_jahis_date(f.get("dispensing_date", "")) \
                or f.get("dispensing_date")
        elif no == "11":
            ensure_event()["pharmacy"] = f
        elif no == "51":
            ensure_event()["prescriber_institution"] = f
        elif no in ("201", "281", "291", "301", "311", "391"):
            ev = ensure_event()
            rp = ev["rps"].setdefault(f.get("rp", ""), {
                "rp": f.get("rp", ""), "medicines": [], "usage": None,
                "usage_supplements": [], "cautions": []})
            if no == "201":
                med = dict(f)
                med["code_type_label"] = DRUG_CODE_TYPES.get(f.get("code_type", ""), "")
                rp["medicines"].append(med)
            elif no == "301":
                usage = dict(f)
                usage["dosage_form_label"] = DOSAGE_FORMS.get(f.get("dosage_form_code", ""), "")
                usage["dosage_meaning"] = DOSAGE_MEANING.get(f.get("dosage_form_code", ""), "")
                rp["usage"] = usage
            elif no == "281":
                # supplement belongs to the preceding medicine in practice;
                # spec only ties it to the RP, so keep both views.
                if rp["medicines"]:
                    rp["medicines"][-1].setdefault("supplements", []).append(f["supplement"])
                rp.setdefault("medicine_supplements", []).append(f["supplement"])
            elif no == "311":
                rp["usage_supplements"].append(f["supplement"])
            else:  # 291 / 391
                rp["cautions"].append(f["caution"])
        elif no == "401":
            ensure_event()["cautions"].append(f["caution"])
        elif no == "501":
            ensure_event()["remarks"].append(f["remark"])
    for ev in events:
        ev["rps"] = [ev["rps"][k] for k in sorted(ev["rps"], key=lambda x: (len(x), x))]
    return {
        "version": parsed.version,
        "output_type": parsed.output_type,
        "warnings": parsed.warnings,
        "patient_notes": parsed.by_no("2"),
        "otc": parsed.by_no("3"),
        "dispensing_events": events,
    }
