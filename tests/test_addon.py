import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "addon" / "app"))
os.environ["MED_DATA_DIR"] = tempfile.mkdtemp()
os.environ["MED_ALLOW_LOCAL"] = "1"

from store import Store  # noqa: E402
import main  # noqa: E402

SAMPLE = """JAHISTC08,1
1,鈴木 太郎,1,19580303,,,,,,,
5,20261223,1
11,工業会薬局,13,4,1234567,,,,1
51,工業会病院,13,1,1234567,1
201,1,テスト錠1mg,1,錠,2,620000001,1,,,
301,1,頓服時1錠服用,10,回分,3,1,,1
"""


def test_preview_prn_and_patient_redacted():
    d = main.preview_candidates([SAMPLE])
    assert d["candidates"][0]["amount_per_intake"] == 1
    assert d["candidates"][0]["remaining"] == 10
    assert "鈴木" not in str(d["summary"])


def test_ingress_mutations_require_json_content_type():
    assert main._is_json_content_type("application/json")
    assert main._is_json_content_type("Application/JSON; charset=utf-8")
    assert not main._is_json_content_type("text/plain")
    assert not main._is_json_content_type("application/x-www-form-urlencoded")
    server = main.make_server("ingress", 0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/intakes",
            data=b"{}", headers={"Content-Type": "text/plain"}, method="POST")
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as error:
            assert error.code == 415
        else:
            raise AssertionError("simple cross-origin request was accepted")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_csv_formula_values_are_neutralized():
    assert main._csv_safe("=1+1") == "'=1+1"
    assert main._csv_safe("  @SUM(A1:A2)") == "'  @SUM(A1:A2)"
    assert main._csv_safe("\t=1+1") == "'\t=1+1"
    assert main._csv_safe("\t") == "'\t"
    assert main._csv_safe("-1+cmd") == "'-1+cmd"
    assert main._csv_safe(-1) == -1
    assert main._csv_safe("Medication") == "Medication"


def test_decode_image_bytes_shift_jis():
    # Fake zbarimg emitting Shift-JIS payload bytes, as a real QR would.
    fake = Path(tempfile.mkdtemp()) / "zbarimg"
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        "sys.stdout.buffer.write('JAHISTC08,1\\r\\n201,1,テスト錠,1,錠\\r\\n'"
        ".encode('cp932'))\n")
    fake.chmod(0o755)
    os.environ["MED_ZBARIMG"] = str(fake)
    try:
        text = main.decode_image_bytes(b"not really an image")
    finally:
        del os.environ["MED_ZBARIMG"]
    assert "テスト錠" in text


def test_intake_idempotent_and_undo():
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    med = store.upsert_medicine({"name": "テスト錠", "unit": "錠",
                                 "amount_per_intake": 1, "remaining": 10})
    intake, created = store.add_intake(med["id"], idempotency_key="k1")
    again, created2 = store.add_intake(med["id"], idempotency_key="k1")
    assert created and not created2 and intake["id"] == again["id"]
    assert store.get_medicine(med["id"])["remaining"] == 9
    assert store.status()[0]["count_today"] == 1
    assert store.delete_intake(intake["id"])
    assert store.get_medicine(med["id"])["remaining"] == 10
    assert store.status()[0]["count_today"] == 0


def test_fhir_and_jahis_roundtrip():
    import interop
    from jahis import parse_text, summarise
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    med = store.upsert_medicine({
        "name": "テスト錠1mg", "code_type": "4", "code": "1234567F1234",
        "unit": "錠", "dosage": "1", "usage": "頓服時1錠服用",
        "quantity": "10", "quantity_unit": "回分", "dosage_form": "屯服",
        "dispensing_date": "2026-12-23", "pharmacy": "工業会薬局",
        "amount_per_intake": 1, "remaining": 10, "rp": "1"})
    store.add_intake(med["id"], taken_at="2026-12-23T20:00:00+09:00")
    store.add_patient_note("allergy", "テスト薬剤で発疹", source="test")

    bundle = interop.fhir_bundle(store)
    types = [e["resource"]["resourceType"] for e in bundle["entry"]]
    assert types.count("MedicationDispense") == 1
    assert types.count("MedicationAdministration") == 1
    assert types.count("AllergyIntolerance") == 1
    dispense = next(e["resource"] for e in bundle["entry"]
                    if e["resource"]["resourceType"] == "MedicationDispense")
    assert dispense["medicationCodeableConcept"]["coding"][0]["system"] \
        == "http://capstandard.jp/CodeSystem/YJ-code"
    assert dispense["dosageInstruction"][0]["asNeededBoolean"] is True

    fresh = Store(Path(tempfile.mkdtemp()) / "t2.sqlite3")
    counts = interop.import_fhir_bundle(fresh, bundle)
    assert counts == {"medicines": 1, "intakes": 1, "notes": 1, "skipped": 0}
    again = interop.import_fhir_bundle(fresh, bundle)  # idempotent intakes
    assert again["intakes"] == 0
    assert fresh.status()[0]["count_total"] == 1

    text = interop.jahis_export(store)
    assert text.startswith("JAHISTC08,2")
    summary = summarise(parse_text(text))
    assert summary["patient_notes"][0]["content"] == "テスト薬剤で発疹"
    exported = summary["dispensing_events"][0]["rps"][0]["medicines"][0]
    assert exported["name"] == "テスト錠1mg"
    assert exported["code"] == "1234567F1234"


def test_structured_append_continuation_without_911():
    # Two QR symbols, second is a raw continuation cut mid-record,
    # older JAHISTC07 header, no 911 split record.
    from jahis import merge_split, parse_text, summarise
    a = "JAHISTC07,1\n1,サンプ"
    b = ("ル 太郎,1,     \n5,20261223,1\n"
         "11,サンプル薬局,13,4,1234567,,,,1\n"
         "201,1,サンプル薬A,2.5,ｇ,4,5200000D1000,1\n"
         "301,1,不安時,15,回分,3,1,,1\n")
    parsed = merge_split([parse_text(a), parse_text(b)])
    assert parsed.version == "JAHISTC07"
    ev = summarise(parsed)["dispensing_events"][0]
    assert ev["pharmacy"]["name"] == "サンプル薬局"
    assert ev["rps"][0]["medicines"][0]["name"] == "サンプル薬A"
    # patient record stayed redacted through the re-parse
    assert parsed.by_no("1")[0]["patient_name"] == "<redacted>"


def test_intake_edit_time_and_amount():
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    med = store.upsert_medicine({"name": "テスト薬", "amount_per_intake": 2.5,
                                 "remaining": 37.5, "unit": "ｇ"})
    intake, _ = store.add_intake(med["id"],
                                 taken_at="2026-12-23T20:00:00+09:00")
    assert store.get_medicine(med["id"])["remaining"] == 35.0
    # tapped late: move the time back, amount unchanged
    edited = store.update_intake(intake["id"],
                                 {"taken_at": "2026-12-23T19:30"})
    assert edited["taken_at"] == "2026-12-23T19:30:00+09:00"
    assert store.get_medicine(med["id"])["remaining"] == 35.0
    # amount correction adjusts remaining by the difference
    store.update_intake(intake["id"], {"amount": 5.0, "note": "2包"})
    assert store.get_medicine(med["id"])["remaining"] == 32.5
    assert store.list_intakes()[0]["note"] == "2包"


def test_invalid_intake_amount_rejected_without_partial_write():
    db_path = Path(tempfile.mkdtemp()) / "t.sqlite3"
    store = Store(db_path)
    med = store.upsert_medicine({"name": "テスト薬", "amount_per_intake": 2,
                                 "remaining": 10})
    intake, _ = store.add_intake(med["id"])
    assert store.get_medicine(med["id"])["remaining"] == 8

    for invalid in ("abc", -1, float("nan"), float("inf"), True, 10**400):
        try:
            store.update_intake(intake["id"], {"amount": invalid})
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid amount was accepted: {invalid!r}")
        try:
            store.add_intake(med["id"], amount=invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(
                f"invalid initial amount was accepted: {invalid!r}")

    assert store.list_intakes()[0]["amount"] == 2
    assert store.get_medicine(med["id"])["remaining"] == 8

    # A later successful commit must not persist a failed edit.
    store.update_medicine(med["id"], {"remarks": "備考"})
    reopened = Store(db_path)
    assert reopened.list_intakes()[0]["amount"] == 2
    assert reopened.get_medicine(med["id"])["remaining"] == 8


def test_remarks_roundtrip_standard_formats():
    import interop
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    med = store.upsert_medicine({"name": "テスト薬", "unit": "ｇ",
                                 "remarks": "水なしで飲める"})
    assert store.get_medicine(med["id"])["remarks"] == "水なしで飲める"
    # JAHIS: standard remarks record 501, and it parses back
    text = interop.jahis_export(store)
    assert "501,水なしで飲める,2" in text
    # FHIR: MedicationDispense.note, imported back into remarks
    bundle = interop.fhir_bundle(store)
    fresh = Store(Path(tempfile.mkdtemp()) / "t2.sqlite3")
    interop.import_fhir_bundle(fresh, bundle)
    assert fresh.list_medicines()[0]["remarks"] == "水なしで飲める"
    # editing via update_medicine
    store.update_medicine(med["id"], {"remarks": "食前に"})
    assert store.get_medicine(med["id"])["remarks"] == "食前に"


def test_reimport_tops_up_remaining():
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    cand = {"name": "テスト錠", "code_type": "2", "code": "620000001",
            "unit": "錠", "amount_per_intake": 1, "remaining": 10}
    med = store.upsert_medicine(cand)
    store.add_intake(med["id"])
    store.upsert_medicine(cand, mode="add")  # refill: 9 + 10
    assert store.get_medicine(med["id"])["remaining"] == 19
    assert len(store.list_medicines()) == 1


def test_fhir_reimport_is_idempotent_for_dispenses_and_idless_intakes():
    import interop
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    bundle = {
        "resourceType": "Bundle",
        "entry": [
            {"resource": {
                "resourceType": "MedicationDispense", "id": "dispense-1",
                "medicationCodeableConcept": {"text": "Test medicine"},
                "extension": [{"url": f"{interop.EXT_BASE}/remaining-quantity",
                               "valueQuantity": {"value": 10}}]}},
            {"resource": {
                "resourceType": "MedicationAdministration",
                "medicationCodeableConcept": {"text": "Test medicine"},
                "effectiveDateTime": "2026-12-23T08:00:00+09:00",
                "dosage": {"dose": {"value": 1}}}},
        ],
    }

    interop.import_fhir_bundle(store, bundle)
    medicine = store.list_medicines()[0]
    assert medicine["remaining"] == 9
    assert store.status()[0]["count_total"] == 1

    interop.import_fhir_bundle(store, bundle)
    assert store.get_medicine(medicine["id"])["remaining"] == 9
    assert store.status()[0]["count_total"] == 1

    refill = {
        "resourceType": "Bundle",
        "entry": [{"resource": {
            "resourceType": "MedicationDispense", "id": "dispense-2",
            "medicationCodeableConcept": {"text": "Test medicine"},
            "extension": [{"url": f"{interop.EXT_BASE}/remaining-quantity",
                           "valueQuantity": {"value": 4}}]}}],
    }
    interop.import_fhir_bundle(store, refill)
    assert store.get_medicine(medicine["id"])["remaining"] == 13
    interop.import_fhir_bundle(store, refill)
    assert store.get_medicine(medicine["id"])["remaining"] == 13


def test_jahis_export_sanitizes_dynamic_fields_and_rejects_bad_dates():
    import interop
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    store.upsert_medicine({
        "name": "Test,\n999,Injected", "unit": "錠,\r\n999,Injected",
        "rp": "1,\n999,Injected", "code_type": "2,\r\n999,Injected",
        "dispensing_date": "2026-12-23,\r\n999,Injected",
        "remaining": "10,\r\n999,Injected",
    })

    lines = interop.jahis_export(store).splitlines()
    assert not any(line.startswith("999,Injected") for line in lines)
    assert not any(line.startswith("5,") for line in lines)
    assert any(line.startswith("421,") and "999,Injected" not in line
               for line in lines)


def test_mqtt_discovery_and_state():
    import json as _json
    import mqtt_pub
    status = [{"id": "med_x", "name": "テスト薬", "unit": "錠",
               "last_taken_at": "2026-12-24T09:00:00+09:00",
               "minutes_since_last": 30, "remaining": 10,
               "count_today": 1, "count_7d": 2, "count_30d": 3,
               "count_total": 4}]
    messages = mqtt_pub.discovery_messages(status)
    topics = [t for t, _ in messages]
    assert "homeassistant/sensor/muse_medication_med_x_last_taken/config" in topics
    assert "homeassistant/button/muse_medication_med_x_take/config" in topics
    button = _json.loads(dict(messages)[
        "homeassistant/button/muse_medication_med_x_take/config"])
    assert button["command_topic"] == "muse_medication/med_x/take/set"
    assert button["device"]["name"] == "テスト薬"
    topic, payload = mqtt_pub.state_message(status[0])
    assert topic == "muse_medication/med_x/state"
    assert _json.loads(payload)["minutes_since_last"] == 30


def test_mqtt_button_validates_payload_retention_and_duplicate():
    from unittest.mock import patch
    import mqtt_pub

    taken = []
    publisher = mqtt_pub.MqttPublisher(
        "broker", 8883, "", "", lambda: [{"id": "med_x"}], taken.append)

    def body(topic, payload):
        encoded_topic = topic.encode()
        return (len(encoded_topic).to_bytes(2, "big") + encoded_topic +
                payload)

    topic = "muse_medication/med_x/take/set"
    publisher._handle_publish(body(topic, b"PRESS"), retained=True)
    publisher._handle_publish(body(topic, b"press"))
    publisher._handle_publish(
        body("muse_medication/unknown/take/set", b"PRESS"))
    with patch("mqtt_pub.time.monotonic", side_effect=[100, 101, 103]):
        publisher._handle_publish(body(topic, b"PRESS"))
        publisher._handle_publish(body(topic, b"PRESS"))
        publisher._handle_publish(body(topic, b"PRESS"))

    assert taken == ["med_x", "med_x"]


def test_mqtt_uses_verified_tls_by_default():
    from unittest.mock import Mock, patch
    import mqtt_pub

    raw_socket = Mock()
    tls_socket = Mock()
    tls_socket.recv.return_value = b"\x20\x02\x00\x00"
    context = Mock()
    context.wrap_socket.return_value = tls_socket
    publisher = mqtt_pub.MqttPublisher(
        "broker.example", 8883, "user", "password",
        lambda: [], lambda _medicine_id: None, ca_cert="custom CA")

    with patch("mqtt_pub.socket.create_connection",
               return_value=raw_socket) as connect, \
            patch("mqtt_pub.ssl.create_default_context",
                  return_value=context) as create_context:
        assert publisher._connect() is tls_socket

    connect.assert_called_once_with(("broker.example", 8883), timeout=10)
    create_context.assert_called_once_with(cadata="custom CA")
    context.wrap_socket.assert_called_once_with(
        raw_socket, server_hostname="broker.example")


def test_mqtt_ca_pem_survives_single_line_paste():
    import ssl
    import mqtt_pub
    # A real self-signed PEM is not needed: normalization is textual.
    body = "QUJD" * 40
    pem = ("-----BEGIN CERTIFICATE-----\n" + body +
           "\n-----END CERTIFICATE-----\n")
    one_line = pem.replace("\n", " ")
    normalized = mqtt_pub.normalize_ca(one_line)
    assert normalized.startswith("-----BEGIN CERTIFICATE-----\n")
    assert normalized.rstrip().endswith("-----END CERTIFICATE-----")
    assert "".join(normalized.splitlines()[1:-1]) == body
    assert mqtt_pub.normalize_ca(pem) == pem.strip()
    assert mqtt_pub.normalize_ca("") == ""


def test_tsumura_packaging_classification():
    import tsumura
    a = tsumura.classify("ツムラ半夏厚朴湯エキス顆粒（医療用）")
    assert a["product_code"] == "TJ-16"
    assert a["sachet_colour"] == "ベージュ色" and a["line_colour"] == "黒色"
    assert (a["thick_lines"], a["thin_lines"]) == (0, 1)
    b = tsumura.classify("ツムラ抑肝散エキス顆粒（医療用）")
    assert b["product_code"] == "TJ-54"
    assert b["sachet_colour"] == "黄色" and b["line_colour"] == "黒色"
    assert (b["thick_lines"], b["thin_lines"]) == (1, 0)
    assert tsumura.classify("ツムラ抑肝散加陳皮半夏エキス顆粒")["product_code"] == "TJ-83"
    assert tsumura.classify("ツムラ未知の薬") is None
    assert tsumura.classify("他社半夏厚朴湯") is None
    assert tsumura.classify("ツムラ何か", "TJ-100")["thick_lines"] == 2


def test_mqtt_classification_attributes():
    import json as _json
    import mqtt_pub
    med = {"id": "med_x", "name": "ツムラ半夏厚朴湯エキス顆粒（医療用）",
           "unit": "ｇ", "last_taken_at": None, "minutes_since_last": None,
           "remaining": 10, "count_today": 0, "count_7d": 0,
           "count_30d": 0, "count_total": 0,
           "classification": {"product_code": "TJ-16",
                              "sachet_colour": "ベージュ色",
                              "thick_lines": 0, "thin_lines": 1,
                              "line_colour": "黒色"}}
    msgs = mqtt_pub.discovery_messages([med])
    assert all(_json.loads(p).get("json_attributes_topic")
               == "muse_medication/med_x/state" for _, p in msgs)
    _, payload = mqtt_pub.state_message(med)
    state = _json.loads(payload)
    assert state["product_code"] == "TJ-16"
    assert state["sachet_colour"] == "ベージュ色"
    assert state["classification"]["thin_lines"] == 1
