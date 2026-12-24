#!/usr/bin/env python3
"""muse-medication add-on: Ingress panel + Muse API, stdlib only.

Two listeners, deliberately separated (same pattern as muse-mail viewer):
  - Ingress (default 8099, not host-published): HA-authenticated panel.
    QR import (camera / image / paste), one-tap intake, history, export.
  - API (default 8098, host-published for Tailscale Service only):
    bearer-token JSON API so Muse can record/report intakes.
Long-term records live in SQLite under /data (included in HA backups).
"""
from __future__ import annotations

import csv
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).parent))
from jahis import decode_payload, merge_split, parse_text, summarise  # noqa: E402
from store import Store  # noqa: E402
import interop  # noqa: E402
from mqtt_pub import MqttPublisher  # noqa: E402

DATA_DIR = Path(os.environ.get("MED_DATA_DIR", "/data"))
STORE = Store(DATA_DIR / "medication.sqlite3")
STATIC = Path(__file__).parent / "static"
ALLOW_LOCAL = os.environ.get("MED_ALLOW_LOCAL") == "1"


def _token() -> str:
    env = os.environ.get("MED_MUSE_TOKEN", "")
    if env:
        return env
    path = DATA_DIR / "muse_token"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32))
        path.chmod(0o600)
    return path.read_text().strip()


MUSE_TOKEN = _token()


def _float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _csv_safe(value: str | int | float | None) -> str | int | float | None:
    if not isinstance(value, str):
        return value
    stripped = value.lstrip(" \t\r\n")
    if value[:1] in ("\t", "\r", "\n") or stripped[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _is_json_content_type(value: str) -> bool:
    return value.split(";", 1)[0].strip().lower() == "application/json"


def decode_image_bytes(data: bytes) -> str:
    """Decode one QR code from a photo with zbarimg (server-side).

    This is the path for older phones/browsers: BarcodeDetector needs
    Chrome/WebView 83+ in a secure context, which an HA Ingress page on
    a LAN http address is not. A photo taken through the file picker
    needs neither. --raw keeps the payload bytes untouched so Shift-JIS
    JAHIS text decodes correctly here instead of in the browser.
    """
    cmd = os.environ.get("MED_ZBARIMG", "zbarimg")
    with tempfile.NamedTemporaryFile(suffix=".img", delete=True) as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            proc = subprocess.run(
                [cmd, "--quiet", "--raw",
                 "-S*.enable=0", "-Sqrcode.enable=1", tmp.name],
                capture_output=True, timeout=30)
        except FileNotFoundError:
            raise RuntimeError("zbarimg is not available in this add-on image")
        except subprocess.TimeoutExpired:
            raise RuntimeError("QR decoding timed out")
    if proc.returncode == 4 or not proc.stdout.strip():
        raise ValueError("no QR code found in the image")
    if proc.returncode != 0:
        raise RuntimeError(f"zbarimg failed ({proc.returncode})")
    return decode_payload(proc.stdout.rstrip(b"\r\n"))


def preview_candidates(texts: list[str]) -> dict:
    parsed = merge_split([parse_text(t) for t in texts])  # patient record redacted
    summary = summarise(parsed)
    candidates = []
    for ev in summary["dispensing_events"]:
        for rp in ev["rps"]:
            usage = rp["usage"] or {}
            for med in rp["medicines"]:
                dosage, qty = _float(med["dosage"]), _float(usage.get("quantity"))
                form = usage.get("dosage_form_label", "")
                amount = remaining = None
                if dosage is not None and qty is not None:
                    if form == "屯服":      # dosage = per intake, qty = 回分
                        amount, remaining = dosage, dosage * qty
                    elif form in ("内服", "浸煎薬", "湯薬"):  # dosage = per day
                        remaining = dosage * qty
                    else:                   # 外用など dosage = 全量
                        remaining = dosage
                candidates.append({
                    "name": med["name"], "generic_name": med.get("generic_name", ""),
                    "dosage": med["dosage"], "unit": med["unit"],
                    "code_type": med["code_type"], "code": med["code"],
                    "usage": usage.get("usage", ""),
                    "quantity": usage.get("quantity", ""),
                    "quantity_unit": usage.get("quantity_unit", ""),
                    "dosage_form": form,
                    "dispensing_date": ev["dispensing_date"] or "",
                    "pharmacy": (ev["pharmacy"] or {}).get("name", ""),
                    "supplements": med.get("supplements", []),
                    "cautions": rp["cautions"],
                    "amount_per_intake": amount, "remaining": remaining,
                    "rp": rp.get("rp", ""),
                    "usage_code_type": usage.get("usage_code_type", ""),
                    "usage_code": usage.get("usage_code", ""),
                    "generic_code_type": med.get("generic_code_type", ""),
                    "generic_code": med.get("generic_code", ""),
                    "remarks": " / ".join(
                        [r for r in ev.get("remarks", []) if r] +
                        [c for c in rp["cautions"] if c]),
                })
    return {"version": summary["version"], "warnings": summary["warnings"],
            "candidates": candidates, "summary": summary}


MQTT: MqttPublisher | None = None


def mqtt_notify() -> None:
    if MQTT is not None:
        MQTT.notify()


def mqtt_take(medicine_id: str) -> None:
    try:
        intake, created = STORE.add_intake(medicine_id, source="mqtt")
    except KeyError:
        return
    if created:
        threading.Thread(target=sync_helpers, args=(medicine_id,),
                         daemon=True).start()


def sync_helpers(medicine_id: str) -> None:
    """Best-effort mirror into HA helpers for dashboards/automations.
    The SQLite record is the source of truth; a sync failure never
    fails the intake itself."""
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    last_helper = os.environ.get("MED_HELPER_LAST_TAKEN", "")
    count_helper = os.environ.get("MED_HELPER_TODAY_COUNT", "")
    if not token or not (last_helper or count_helper):
        return
    status = next((s for s in STORE.status() if s["id"] == medicine_id), None)
    if not status:
        return
    calls = []
    if last_helper and status["last_taken_at"]:
        calls.append(("input_datetime/set_datetime",
                      {"entity_id": last_helper,
                       "datetime": status["last_taken_at"].replace("T", " ")[:19]}))
    if count_helper:
        calls.append(("input_number/set_value",
                      {"entity_id": count_helper, "value": status["count_today"]}))
    for service, data in calls:
        try:
            req = urllib.request.Request(
                f"http://supervisor/core/api/services/{service}",
                data=json.dumps(data).encode(),
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as exc:  # noqa: BLE001 - best effort by design
            print(f"helper sync failed ({service}): {exc}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_kind = "ingress"  # or "api"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep medicine names out of logs
        sys.stderr.write("%s %s\n" % (self.command, urlparse(self.path).path))

    # ---- plumbing ------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _ingress_json_required(self) -> bool:
        # Reject simple cross-origin form requests before parsing mutations.
        if self.server_kind == "ingress" and not _is_json_content_type(
                self.headers.get("Content-Type", "")):
            self._json(415, {"error": "application/json required"})
            return False
        return True

    def _authorized(self) -> bool:
        if self.server_kind == "api":
            return secrets.compare_digest(
                self.headers.get("Authorization", ""), f"Bearer {MUSE_TOKEN}")
        if ALLOW_LOCAL:
            return True
        # Ingress: HA passes the logged-in user; panel_admin:true in
        # config.yaml plus this fail-closed admin check.
        groups = self.headers.get("X-Remote-User-Groups", "")
        return bool(self.headers.get("X-Remote-User-Id")) and "system-admin" in groups

    # ---- routes --------------------------------------------------------
    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        if self.server_kind == "ingress" and path == "/":
            return self._send(200, (STATIC / "index.html").read_bytes(),
                              "text/html; charset=utf-8")
        if not self._authorized():
            return self._json(403, {"error": "forbidden"})
        qs = parse_qs(url.query)
        try:
            if path in ("/api/status", "/v1/status"):
                return self._json(200, {"medicines": STORE.status()})
            if path in ("/api/medicines", "/v1/medicines"):
                return self._json(200, {"medicines": STORE.list_medicines()})
            if path in ("/api/intakes", "/v1/intakes"):
                return self._json(200, {"intakes": STORE.list_intakes(
                    medicine_id=(qs.get("medicine_id") or [None])[0],
                    limit=min(int((qs.get("limit") or ["200"])[0]), 1000))})
            if path in ("/api/export.fhir.json", "/v1/fhir/Bundle"):
                return self._json(200, interop.fhir_bundle(STORE))
            if path in ("/api/export.jahis.txt", "/v1/export/jahis"):
                return self._send(200, interop.jahis_export(STORE).encode(),
                                  "text/plain; charset=utf-8")
            if path in ("/api/export.json", "/v1/export.json"):
                return self._json(200, interop.own_json_export(STORE))
            if path == "/api/export.csv" and self.server_kind == "ingress":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["taken_at", "medicine", "amount", "unit_note",
                            "source", "note"])
                for r in reversed(STORE.list_intakes(limit=100000)):
                    w.writerow([_csv_safe(r["taken_at"]),
                                _csv_safe(r["medicine_name"]),
                                _csv_safe(r["amount"]),
                                "", _csv_safe(r["source"]), _csv_safe(r["note"])])
                return self._send(200, buf.getvalue().encode("utf-8-sig"),
                                  "text/csv; charset=utf-8")
            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            return self._json(500, {"error": str(exc)})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if not self._authorized():
            return self._json(403, {"error": "forbidden"})
        if path == "/api/decode-image" and self.server_kind == "ingress":
            # Photo upload for server-side QR decoding. No state changes,
            # but require a custom header so a cross-origin simple request
            # cannot trigger it (same CSRF reasoning as the JSON rule).
            if self.headers.get("X-Med-Decode") != "1":
                return self._json(415, {"error": "X-Med-Decode header required"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 15_000_000:
                return self._json(413, {"error": "image too large"})
            try:
                text = decode_image_bytes(self.rfile.read(length))
            except ValueError as exc:
                return self._json(422, {"error": str(exc)})
            except RuntimeError as exc:
                return self._json(501, {"error": str(exc)})
            return self._json(200, {"texts": [text]})
        if not self._ingress_json_required():
            return
        try:
            body = self._body()
            if path in ("/api/import/preview", "/v1/import/preview"):
                texts = body.get("texts") or [body.get("text", "")]
                return self._json(200, preview_candidates(texts))
            if path in ("/api/import", "/v1/import"):
                texts = body.get("texts") or [body.get("text", "")]
                preview = preview_candidates(texts)
                chosen = body.get("candidates")
                if chosen is None:
                    chosen = preview["candidates"]
                mode = body.get("mode", "add")
                saved = [STORE.upsert_medicine(c, mode=mode) for c in chosen]
                note_kinds = {"1": "allergy", "2": "adverse",
                              "3": "history", "9": "other"}
                for note in preview["summary"].get("patient_notes", []):
                    STORE.add_patient_note(
                        note_kinds.get(note.get("note_type", ""), "other"),
                        note.get("content", ""), source="jahis-import")
                STORE.record_import(preview["version"], preview["summary"])
                mqtt_notify()
                return self._json(200, {"medicines": saved})
            if path in ("/api/import/fhir", "/v1/fhir/Bundle"):
                bundle = body if body.get("resourceType") == "Bundle" \
                    else body.get("bundle", {})
                imported = interop.import_fhir_bundle(STORE, bundle)
                mqtt_notify()
                return self._json(200, {"imported": imported})
            if path in ("/api/intakes", "/v1/intakes"):
                mid = body.get("medicine_id")
                if not mid and body.get("medicine_name"):
                    hits = [m for m in STORE.list_medicines()
                            if body["medicine_name"] in m["name"]]
                    if len(hits) != 1:
                        return self._json(400, {"error": "medicine not unique",
                                                "candidates": [h["name"] for h in hits]})
                    mid = hits[0]["id"]
                intake, created = STORE.add_intake(
                    mid, taken_at=body.get("taken_at"), amount=body.get("amount"),
                    note=body.get("note", ""),
                    source="muse" if self.server_kind == "api" else "ingress",
                    idempotency_key=body.get("idempotency_key"))
                if created:
                    threading.Thread(target=sync_helpers, args=(mid,),
                                     daemon=True).start()
                    mqtt_notify()
                return self._json(201 if created else 200,
                                  {"intake": intake, "created": created,
                                   "status": STORE.status()})
            return self._json(404, {"error": "not found"})
        except KeyError:
            return self._json(404, {"error": "medicine not found"})
        except Exception as exc:  # noqa: BLE001
            return self._json(400, {"error": str(exc)})

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if not self._authorized() or self.server_kind != "ingress":
            return self._json(403, {"error": "forbidden"})
        if not self._ingress_json_required():
            return
        if path.startswith("/api/intakes/"):
            ok = STORE.delete_intake(path.rsplit("/", 1)[1])
            mqtt_notify()
            return self._json(200 if ok else 404, {"deleted": ok,
                                                   "status": STORE.status()})
        return self._json(404, {"error": "not found"})

    def do_PATCH(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if not self._authorized() or self.server_kind != "ingress":
            return self._json(403, {"error": "forbidden"})
        if not self._ingress_json_required():
            return
        if path.startswith("/api/medicines/"):
            med = STORE.update_medicine(path.rsplit("/", 1)[1], self._body())
            mqtt_notify()
            return self._json(200 if med else 404, {"medicine": med})
        if path.startswith("/api/intakes/"):
            try:
                intake = STORE.update_intake(path.rsplit("/", 1)[1], self._body())
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            mqtt_notify()
            return self._json(200 if intake else 404, {"intake": intake})
        return self._json(404, {"error": "not found"})


def make_server(kind: str, port: int) -> ThreadingHTTPServer:
    cls = type(f"{kind}Handler", (Handler,), {"server_kind": kind})
    return ThreadingHTTPServer(("0.0.0.0", port), cls)


def main() -> None:
    global MQTT
    mqtt_host = os.environ.get("MED_MQTT_HOST", "")
    if mqtt_host:
        MQTT = MqttPublisher(
            mqtt_host, int(os.environ.get("MED_MQTT_PORT", "8883")),
            os.environ.get("MED_MQTT_USERNAME", ""),
            os.environ.get("MED_MQTT_PASSWORD", ""),
            STORE.status, mqtt_take,
            prefix=os.environ.get("MED_MQTT_DISCOVERY_PREFIX",
                                  "homeassistant"),
            tls=os.environ.get("MED_MQTT_TLS", "true").lower()
                not in ("0", "false", "no"),
            ca_cert=os.environ.get("MED_MQTT_TLS_CA", ""))
        MQTT.start()
    ingress_port = int(os.environ.get("MED_INGRESS_PORT", "8099"))
    api_port = int(os.environ.get("MED_API_PORT", "8098"))
    api = make_server("api", api_port)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    print(f"muse-medication: ingress :{ingress_port} api :{api_port} "
          f"data={DATA_DIR}", flush=True)
    make_server("ingress", ingress_port).serve_forever()


if __name__ == "__main__":
    main()
