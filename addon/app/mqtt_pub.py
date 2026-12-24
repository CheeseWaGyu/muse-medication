"""Minimal MQTT 3.1.1 publisher + HA discovery for muse-medication.

Stdlib only, like the rest of the add-on. Publishes one HA device per
medicine (last taken / elapsed / remaining / today count sensors and a
take button) via MQTT discovery, retained state, and an availability
topic with LWT. Button presses arrive on the command topic and are
handed to a callback that records the intake.
"""
from __future__ import annotations

import json
import socket
import ssl
import struct
import threading
import time


def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        digit = n % 128
        n //= 128
        if n:
            digit |= 0x80
        out.append(digit)
        if not n:
            return bytes(out)


def _enc_str(s: str) -> bytes:
    raw = s.encode()
    return struct.pack("!H", len(raw)) + raw


def _packet(kind: int, payload: bytes) -> bytes:
    return bytes([kind]) + _enc_len(len(payload)) + payload


def discovery_messages(status: list[dict], base: str = "muse_medication",
                       prefix: str = "homeassistant") -> list[tuple[str, str]]:
    """(topic, payload) discovery configs, one device per medicine."""
    messages = []
    for med in status:
        mid = med["id"]
        device = {"identifiers": [f"muse_medication_{mid}"],
                  "name": med["name"], "manufacturer": "muse-medication",
                  "model": "お薬記録"}
        state_topic = f"{base}/{mid}/state"
        common = {"state_topic": state_topic,
                  "json_attributes_topic": state_topic, "device": device,
                  "availability_topic": f"{base}/availability",
                  "payload_available": "online",
                  "payload_not_available": "offline"}
        sensors = [
            ("last_taken", "最終服用", "timestamp", None,
             "{{ value_json.last_taken_at }}"),
            ("elapsed_minutes", "前回からの経過", "duration", "min",
             "{{ value_json.minutes_since_last }}"),
            ("remaining", "残量目安", None, med.get("unit") or None,
             "{{ value_json.remaining }}"),
            ("today_count", "今日の回数", None, "回",
             "{{ value_json.count_today }}"),
        ]
        for key, name, device_class, unit, template in sensors:
            config = dict(common, name=name,
                          unique_id=f"muse_medication_{mid}_{key}",
                          value_template=template)
            if device_class:
                config["device_class"] = device_class
            if unit:
                config["unit_of_measurement"] = unit
            messages.append(
                (f"{prefix}/sensor/muse_medication_{mid}_{key}/config",
                 json.dumps(config, ensure_ascii=False)))
        button = dict(common, name="飲んだ",
                      unique_id=f"muse_medication_{mid}_take",
                      command_topic=f"{base}/{mid}/take/set",
                      payload_press="PRESS", icon="mdi:pill")
        button.pop("state_topic")
        messages.append(
            (f"{prefix}/button/muse_medication_{mid}_take/config",
             json.dumps(button, ensure_ascii=False)))
    return messages


def state_message(med: dict, base: str = "muse_medication") -> tuple[str, str]:
    state = {"last_taken_at": med.get("last_taken_at"),
             "minutes_since_last": med.get("minutes_since_last"),
             "remaining": med.get("remaining"),
             "count_today": med.get("count_today"),
             "count_7d": med.get("count_7d"),
             "count_30d": med.get("count_30d"),
             "count_total": med.get("count_total"),
             "classification": med.get("classification")}
    cls = med.get("classification") or {}
    for key in ("product_code", "product_number", "sachet_colour", "thick_lines",
                "thin_lines", "line_colour"):
        state[key] = cls.get(key)
    return (f"{base}/{med['id']}/state",
            json.dumps(state, ensure_ascii=False))


def normalize_ca(ca: str) -> str:
    """Accept PEM pasted into a single-line form field.

    The HA options UI may collapse newlines, so rebuild a PEM block
    from a one-line paste (with or without the BEGIN/END markers).
    """
    ca = (ca or "").strip().replace("\\n", "\n")
    if not ca or "\n" in ca:
        return ca
    body = ca.replace("-----BEGIN CERTIFICATE-----", "")
    body = body.replace("-----END CERTIFICATE-----", "")
    body = "".join(body.split())
    if not body or ("BEGIN CERTIFICATE" not in ca and len(body) < 100):
        return ca
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return ("-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) +
            "\n-----END CERTIFICATE-----\n")


class MqttPublisher:
    def __init__(self, host: str, port: int, username: str, password: str,
                 status_fn, on_take, base: str = "muse_medication",
                 prefix: str = "homeassistant", tls: bool = True,
                 ca_cert: str = ""):
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.status_fn, self.on_take = status_fn, on_take
        self.base, self.prefix = base, prefix
        self.tls, self.ca_cert = tls, ca_cert
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._last_take: dict[str, float] = {}

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def notify(self) -> None:
        self._wake.set()

    # -- wire ---------------------------------------------------------
    def _send(self, data: bytes) -> None:
        with self._lock:
            if self._sock is None:
                raise ConnectionError("not connected")
            self._sock.sendall(data)

    def _publish(self, topic: str, payload: str, retain: bool = True) -> None:
        flags = 0x30 | (0x01 if retain else 0)
        self._send(_packet(flags, _enc_str(topic) + payload.encode()))

    def _connect(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=10)
        if self.tls:
            try:
                context = ssl.create_default_context(
                    cadata=normalize_ca(self.ca_cert) or None)
                sock = context.wrap_socket(sock, server_hostname=self.host)
            except Exception:
                sock.close()
                raise
        sock.settimeout(70)
        flags = 0x02  # clean session
        payload = _enc_str("muse-medication-addon")
        will_topic = f"{self.base}/availability"
        flags |= 0x04 | 0x20  # will + will retain
        payload += _enc_str(will_topic) + _enc_str("offline")
        if self.username:
            flags |= 0x80
            payload += _enc_str(self.username)
            if self.password:
                flags |= 0x40
                payload += _enc_str(self.password)
        variable = _enc_str("MQTT") + bytes([4, flags]) + struct.pack("!H", 60)
        sock.sendall(_packet(0x10, variable + payload))
        head = sock.recv(4)
        if len(head) < 4 or head[0] != 0x20 or head[3] != 0:
            sock.close()
            raise ConnectionError(f"MQTT CONNACK refused: {head!r}")
        return sock

    def _subscribe_buttons(self) -> None:
        topic = f"{self.base}/+/take/set"
        payload = struct.pack("!H", 1) + _enc_str(topic) + bytes([0])
        self._send(_packet(0x82, payload))

    def _publish_all(self) -> None:
        status = self.status_fn()
        self._publish(f"{self.base}/availability", "online")
        for topic, payload in discovery_messages(status, self.base,
                                                 self.prefix):
            self._publish(topic, payload)
        for med in status:
            topic, payload = state_message(med, self.base)
            self._publish(topic, payload)

    def _read_packet(self, sock: socket.socket) -> tuple[int, bytes] | None:
        head = sock.recv(1)
        if not head:
            return None
        length, shift = 0, 0
        while True:
            digit = sock.recv(1)
            if not digit:
                return None
            length |= (digit[0] & 0x7F) << shift
            shift += 7
            if not digit[0] & 0x80:
                break
        body = b""
        while len(body) < length:
            chunk = sock.recv(length - len(body))
            if not chunk:
                return None
            body += chunk
        return head[0], body

    def _handle_publish(self, body: bytes, retained: bool = False) -> None:
        if retained or len(body) < 2:
            return
        topic_len = struct.unpack("!H", body[:2])[0]
        if not topic_len or len(body) < 2 + topic_len:
            return
        try:
            topic = body[2:2 + topic_len].decode()
        except UnicodeDecodeError:
            return
        parts = topic.split("/")
        if (len(parts) != 4 or parts[0] != self.base or
                not parts[1] or parts[2:] != ["take", "set"] or
                body[2 + topic_len:] != b"PRESS" or
                not any(m["id"] == parts[1] for m in self.status_fn())):
            return
        now = time.monotonic()
        previous = self._last_take.get(parts[1])
        if previous is not None and now - previous < 2:
            return
        self._last_take[parts[1]] = now
        self.on_take(parts[1])
        self.notify()

    def _run(self) -> None:
        while True:
            try:
                self._sock = self._connect()
                self._subscribe_buttons()
                self._publish_all()
                print("mqtt: connected, discovery published", flush=True)
                last_ping = last_publish = time.monotonic()
                while True:
                    self._sock.settimeout(5)
                    try:
                        packet = self._read_packet(self._sock)
                    except socket.timeout:
                        packet = (0, b"")
                    if packet is None:
                        raise ConnectionError("broker closed connection")
                    kind, body = packet
                    if kind & 0xF0 == 0x30:
                        self._handle_publish(body, retained=bool(kind & 0x01))
                    now = time.monotonic()
                    if self._wake.is_set() or now - last_publish >= 60:
                        self._wake.clear()
                        self._publish_all()
                        last_publish = now
                    if now - last_ping >= 30:
                        self._send(_packet(0xC0, b""))
                        last_ping = now
            except Exception as exc:  # noqa: BLE001 - reconnect loop
                print(f"mqtt: {exc}; retry in 30s", flush=True)
                try:
                    if self._sock:
                        self._sock.close()
                except OSError:
                    pass
                self._sock = None
                time.sleep(30)
