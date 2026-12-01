#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Privacy-safe HCI trace of one Huawei AH100 weigh-in.

Reads a btsnoop monitor stream (btmon -w <fifo>) and prints ONLY metadata
for the scale's BLE link: connection/disconnection events and reasons,
ATT operation types and handles, Huawei frame header/opcode/length, the
auth status flag, the clock offset HA writes, and pass/fail booleans of
the same checks the integration applies to a measurement frame.

It never prints or stores: weight, body fat, impedance, profile values
(age/height/sex/weight in the user-info frame), the auth token, or any
raw/decrypted payload bytes (only 2-byte non-Huawei values such as CCCD).
"""

from __future__ import annotations

import os
import struct
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SCALE = os.environ["AH100_MAC"].upper()  # e.g. AA:BB:CC:DD:EE:FF, required
USER_ID = int(os.environ.get("AH100_USER_ID", "1"))
WINDOW_AFTER_FIRST_CONNECT = float(os.environ.get("AH100_WINDOW_S", "600"))
TZ = ZoneInfo("Europe/Paris")

MAC = bytes.fromhex(SCALE.replace(":", ""))
MAC_LE = MAC[::-1]  # HCI carries addresses little-endian
BTSNOOP_EPOCH_DELTA_US = 0x00DCDDB30F2F8000  # µs from 0000-01-01 to 1970-01-01

_INITIAL_KEY = bytes.fromhex("3da2784afb87b12a980fde3456732156")
_INITIAL_IV = bytes.fromhex("4ef764322fda7632123deb8790fea219")

FRAME_OPS_RX = {
    0x00: "wake",
    0x01: "sleep",
    0x0E: "measurement_live",
    0x0F: "early_response",
    0x10: "measurement_history",
    0x20: "user_changed",
    0x26: "auth_result",
    0x27: "bind_ack",
}
FRAME_OPS_TX = {
    0x02: "configure",
    0x08: "set_clock",
    0x09: "user_info",
    0x13: "measurement_ack",
    0x20: "heartbeat",
    0x24: "auth",
    0x25: "bind",
}
ATT_OPS = {
    0x01: "error_rsp",
    0x02: "mtu_req",
    0x03: "mtu_rsp",
    0x04: "find_info_req",
    0x05: "find_info_rsp",
    0x06: "find_by_type_req",
    0x07: "find_by_type_rsp",
    0x08: "read_by_type_req",
    0x09: "read_by_type_rsp",
    0x0A: "read_req",
    0x0B: "read_rsp",
    0x10: "read_by_group_req",
    0x11: "read_by_group_rsp",
    0x12: "write_req",
    0x13: "write_rsp",
    0x1B: "notify",
    0x1D: "indicate",
    0x1E: "confirm",
    0x52: "write_cmd",
}
DISCONNECT_REASONS = {
    0x08: "supervision_timeout",
    0x13: "remote_user_terminated",
    0x14: "remote_low_resources",
    0x15: "remote_power_off",
    0x16: "local_host_terminated",
    0x1F: "unspecified",
    0x22: "ll_response_timeout",
    0x28: "instant_passed",
    0x3B: "unacceptable_conn_params",
    0x3D: "mic_failure",
    0x3E: "failed_to_establish",
}


def obfuscate(data: bytes) -> bytes:
    return bytes(v ^ MAC[i % 6] for i, v in enumerate(data))


def auth_token(user_id: int) -> bytes:
    token = bytearray((0x11, 0x22, 0x33, 0x44, 0x55, 0x00, user_id & 0xFF))
    c = 0
    for v in token:
        c ^= v
    token[5] = c
    return bytes(token)


AUTH = auth_token(USER_ID)


def decrypt(payload: bytes) -> bytes | None:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception:  # noqa: BLE001
        return None
    key = obfuscate(AUTH) + _INITIAL_KEY[7:]
    d = Cipher(algorithms.AES(key), modes.CTR(_INITIAL_IV)).encryptor()
    return d.update(payload) + d.finalize()


class Diag:
    def __init__(self, out=sys.stdout) -> None:
        self.out = out
        self.handles: set[int] = set()
        self.pending_connect = False
        self.first_connect_at: float | None = None
        self.last_clock_write: datetime | None = None
        self.adv_window_start = 0.0
        self.adv_count = 0
        self.adv_rssi_max = -999
        self.frag: dict[tuple[int, int], bytearray] = {}
        self.drops = 0
        self.stats = {"connections": 0, "frames_rx": 0, "frames_tx": 0}

    # -- output -------------------------------------------------------------
    def log(self, ts: float, msg: str) -> None:
        stamp = datetime.fromtimestamp(ts, TZ).strftime("%H:%M:%S.%f")[:-3]
        print(f"{stamp} {msg}", file=self.out, flush=True)

    # -- record dispatch ----------------------------------------------------
    def record(self, ts: float, opcode: int, data: bytes) -> None:
        if opcode == 2:
            self.command(ts, data)
        elif opcode == 3:
            self.event(ts, data)
        elif opcode in (4, 5):
            self.acl(ts, data, "TX" if opcode == 4 else "RX")

    def command(self, ts: float, d: bytes) -> None:
        if len(d) < 3:
            return
        op = struct.unpack_from("<H", d)[0]
        p = d[3:]
        if op == 0x200D and len(p) >= 12:  # LE Create Connection
            policy, addr = p[4], p[6:12]
            if policy == 1:
                self.pending_connect = True
                self.log(ts, "HCI le_create_connection via accept list")
            elif addr == MAC_LE:
                self.pending_connect = True
                self.log(ts, "HCI le_create_connection -> scale")
        elif op == 0x2043 and len(p) >= 9:  # LE Extended Create Connection
            policy, addr = p[0], p[3:9]
            if policy == 1 or addr == MAC_LE:
                self.pending_connect = True
                self.log(
                    ts,
                    "HCI le_ext_create_connection "
                    + ("via accept list" if policy == 1 else "-> scale"),
                )
        elif op == 0x200E and self.pending_connect:
            self.log(ts, "HCI le_create_connection_cancel")
        elif op == 0x2011 and len(p) >= 7 and p[1:7] == MAC_LE:
            self.log(ts, "HCI accept_list_add scale")
        elif op == 0x0406 and len(p) >= 3:  # Disconnect
            h = struct.unpack_from("<H", p)[0] & 0x0FFF
            if h in self.handles:
                self.log(ts, f"HCI disconnect requested by host reason=0x{p[2]:02x}")

    def event(self, ts: float, d: bytes) -> None:
        if len(d) < 2:
            return
        code, p = d[0], d[2:]
        if code == 0x3E and p:
            self.le_meta(ts, p)
        elif code == 0x05 and len(p) >= 4:
            h = struct.unpack_from("<H", p, 1)[0] & 0x0FFF
            if h in self.handles:
                r = p[3]
                self.log(
                    ts,
                    f"LINK disconnected status=0x{p[0]:02x} reason=0x{r:02x} "
                    f"({DISCONNECT_REASONS.get(r, 'other')})",
                )
                self.handles.discard(h)
        elif code == 0x0F and len(p) >= 4:  # Command Status
            op = struct.unpack_from("<H", p, 2)[0]
            if op in (0x200D, 0x2043) and self.pending_connect and p[0] != 0:
                self.log(ts, f"HCI create_connection status=0x{p[0]:02x}")
        elif code == 0x08 and len(p) >= 4:
            h = struct.unpack_from("<H", p, 1)[0] & 0x0FFF
            if h in self.handles:
                self.log(ts, f"LINK encryption_change status=0x{p[0]:02x} on={p[3]}")

    def le_meta(self, ts: float, p: bytes) -> None:
        sub = p[0]
        if sub in (0x01, 0x0A, 0x29) and len(p) >= 12:
            status, h, addr = p[1], struct.unpack_from("<H", p, 2)[0] & 0x0FFF, p[6:12]
            if addr == MAC_LE or (self.pending_connect and status != 0 and addr == bytes(6)):
                self.pending_connect = False
                if status == 0:
                    self.handles.add(h)
                    self.stats["connections"] += 1
                    if self.first_connect_at is None:
                        self.first_connect_at = ts
                    off = 12 if sub == 0x01 else (24 if sub == 0x0A else 24)
                    extra = ""
                    if len(p) >= off + 6:
                        iv, lat, to = struct.unpack_from("<HHH", p, off)
                        extra = f" interval={iv * 1.25:.2f}ms latency={lat} timeout={to * 10}ms"
                    self.log(ts, f"LINK connected handle=0x{h:03x}{extra}")
                else:
                    self.log(ts, f"LINK connect_failed status=0x{status:02x}")
        elif sub == 0x03 and len(p) >= 10:
            h = struct.unpack_from("<H", p, 2)[0] & 0x0FFF
            if h in self.handles:
                iv, lat, to = struct.unpack_from("<HHH", p, 4)
                self.log(
                    ts,
                    f"LINK conn_update status=0x{p[1]:02x} interval={iv * 1.25:.2f}ms "
                    f"latency={lat} timeout={to * 10}ms",
                )
        elif sub in (0x0C, 0x14) and len(p) >= 4:
            h = struct.unpack_from("<H", p, 2)[0] & 0x0FFF
            if h in self.handles:
                self.log(ts, f"LINK {'phy_update' if sub == 0x0C else 'data_length_change'}")
        elif sub == 0x02 and len(p) >= 11:
            # legacy report (num=1 in practice): type, addr_type, addr, len, data, rssi
            if p[4:10] == MAC_LE:
                dl = p[10]
                rssi = struct.unpack_from("b", p, 11 + dl)[0] if len(p) > 11 + dl else -999
                self.adv(ts, rssi)
        elif sub == 0x0D and len(p) >= 26:
            if p[5:11] == MAC_LE:
                self.adv(ts, struct.unpack_from("b", p, 15)[0])

    def adv(self, ts: float, rssi: int) -> None:
        if ts - self.adv_window_start >= 30:
            if self.adv_count:
                self.log(
                    ts,
                    f"ADV scale seen {self.adv_count}x in last window, best rssi={self.adv_rssi_max}",
                )
            self.adv_window_start, self.adv_count, self.adv_rssi_max = ts, 0, -999
            self.log(ts, f"ADV scale advertising rssi={rssi}")
        self.adv_count += 1
        self.adv_rssi_max = max(self.adv_rssi_max, rssi)

    # -- ACL / L2CAP / ATT --------------------------------------------------
    def acl(self, ts: float, d: bytes, direction: str) -> None:
        if len(d) < 4:
            return
        hf, ln = struct.unpack_from("<HH", d)
        h, pb = hf & 0x0FFF, (hf >> 12) & 0x3
        if h not in self.handles:
            return
        body = d[4 : 4 + ln]
        key = (h, 0 if direction == "TX" else 1)
        if pb == 0x1:  # continuation
            buf = self.frag.get(key)
            if buf is None:
                return
            buf += body
        else:
            buf = self.frag[key] = bytearray(body)
        if len(buf) < 4:
            return
        l2len, cid = struct.unpack_from("<HH", buf)
        if len(buf) < 4 + l2len:
            return
        pdu = bytes(buf[4 : 4 + l2len])
        self.frag.pop(key, None)
        if cid == 0x0004:
            self.att(ts, pdu, direction)
        elif cid == 0x0006 and pdu:
            self.log(ts, f"SMP {direction} opcode=0x{pdu[0]:02x}")

    def att(self, ts: float, pdu: bytes, direction: str) -> None:
        if not pdu:
            return
        op = pdu[0]
        name = ATT_OPS.get(op, f"0x{op:02x}")
        if op == 0x01 and len(pdu) >= 5:
            self.log(
                ts,
                f"ATT {direction} error_rsp req=0x{pdu[1]:02x} handle=0x{struct.unpack_from('<H', pdu, 2)[0]:04x} "
                f"error=0x{pdu[4]:02x}",
            )
        elif op in (0x02, 0x03) and len(pdu) >= 3:
            self.log(ts, f"ATT {direction} {name} mtu={struct.unpack_from('<H', pdu, 1)[0]}")
        elif op in (0x12, 0x52, 0x1B, 0x1D) and len(pdu) >= 3:
            handle = struct.unpack_from("<H", pdu, 1)[0]
            self.log(
                ts,
                f"ATT {direction} {name} handle=0x{handle:04x} "
                + self.describe(ts, pdu[3:], direction),
            )
        elif op in (0x13, 0x1E):
            self.log(ts, f"ATT {direction} {name}")
        else:
            self.log(ts, f"ATT {direction} {name} len={len(pdu) - 1}")

    def describe(self, ts: float, v: bytes, direction: str) -> str:
        if len(v) >= 3 and v[0] in (0xDB, 0xDC, 0xBC, 0xBD):
            hdr, ln, op = v[0], v[1], v[2]
            payload = obfuscate(v[3:])
            ops = FRAME_OPS_RX if direction == "RX" else FRAME_OPS_TX
            parts = [
                f"frame hdr=0x{hdr:02x} op=0x{op:02x}({ops.get(op, '?')}) len_byte={ln} payload_len={len(payload)}"
            ]
            if direction == "RX":
                self.stats["frames_rx"] += 1
                parse_ok = hdr in (0xBC, 0xBD) and ln in (len(payload), len(payload) + 1)
                parts.append(f"parse_ok={parse_ok} encrypted={hdr == 0xBC}")
                if op == 0x26 and payload:
                    parts.append(
                        {0: "auth=rejected", 1: "auth=accepted"}.get(payload[0], "auth=other")
                    )
                if op in (0x0E, 0x10) and hdr == 0xBC:
                    parts.append(self.measurement_checks(ts, op, payload))
            else:
                self.stats["frames_tx"] += 1
                if op == 0x08 and hdr == 0xDB and len(payload) >= 8:
                    try:
                        y = int.from_bytes(payload[0:2], "little")
                        written = datetime(y, *payload[2:7], tzinfo=TZ)
                        now = datetime.fromtimestamp(ts, TZ)
                        self.last_clock_write = now
                        parts.append(
                            f"clock_offset_s={round((written - now).total_seconds())} "
                            f"weekday_ok={payload[7] == written.isoweekday()}"
                        )
                    except ValueError:
                        parts.append("clock=invalid")
            return " ".join(parts)
        if len(v) <= 2:
            return f"value={v.hex()}"
        return f"value_len={len(v)} (non-Huawei, not shown)"

    def measurement_checks(self, ts: float, op: int, payload: bytes) -> str:
        if len(payload) < 15:
            return "decode=too_short"
        dec = decrypt(payload)
        if dec is None:
            return "decode=unavailable"
        uid = dec[0]
        weight_ok = 0 < int.from_bytes(dec[1:3], "little") / 10 <= 300
        res = [
            f"user_id={uid} user_id_ok={uid == AUTH[6] or op == 0x10}",
            f"weight_plausible={weight_ok}",
        ]
        year = int.from_bytes(dec[5:7], "little")
        try:
            dev = datetime(year, *dec[7:12], tzinfo=TZ) if 2000 <= year <= 2100 else None
        except ValueError:
            dev = None
        if dev is None:
            res.append("device_time=invalid")
        else:
            now = datetime.fromtimestamp(ts, TZ)
            res.append(f"device_minus_rx_s={round((dev - now).total_seconds())}")
            if self.last_clock_write is not None:
                # integration requires: clock_write(sec-truncated) < device_time <= rx + 2 s
                cw = self.last_clock_write.replace(microsecond=0)
                res.append(f"device_minus_clockwrite_s={round((dev - cw).total_seconds())}")
                res.append(f"fresh_ok={cw < dev <= now + timedelta(seconds=2)}")
            else:
                res.append("fresh_ok=no_clock_write_seen")
        # Drop decrypted bytes immediately; nothing else is derived from them.
        del dec
        return " ".join(res)


def open_monitor_socket():
    """Bind a raw HCI monitor socket (read-only copy of all HCI traffic, needs root)."""
    import ctypes
    import socket

    sock = socket.socket(31, socket.SOCK_RAW, 1)  # AF_BLUETOOTH, BTPROTO_HCI
    addr = struct.pack("<HHH", 31, 0xFFFF, 2)  # sockaddr_hci: HCI_DEV_NONE, HCI_CHANNEL_MONITOR
    libc = ctypes.CDLL(None, use_errno=True)
    buf = ctypes.create_string_buffer(addr, len(addr))
    if libc.bind(sock.fileno(), buf, len(addr)) != 0:
        raise OSError(ctypes.get_errno(), "bind HCI monitor channel failed")
    return sock


def run_socket(diag: Diag) -> int:
    sock = open_monitor_socket()
    alive_every = float(os.environ.get("AH100_ALIVE_S", "3600"))
    next_alive, records = time.time() + alive_every, 0
    while True:
        pkt = sock.recv(4096)
        ts = time.time()
        records += 1
        if ts >= next_alive:
            diag.log(ts, f"alive: hci_records={records} scale_links={diag.stats['connections']}")
            next_alive = ts + alive_every
        if len(pkt) < 6:
            continue
        opcode, index, length = struct.unpack_from("<HHH", pkt)
        if index == 0:  # hci0 only
            try:
                diag.record(ts, opcode, pkt[6 : 6 + length])
            except Exception as err:  # noqa: BLE001 - never die on one odd record
                diag.log(ts, f"WARN parse error {type(err).__name__}")
        if (
            diag.first_connect_at is not None
            and ts - diag.first_connect_at > WINDOW_AFTER_FIRST_CONNECT
            and not diag.handles
        ):
            diag.log(ts, f"done: {diag.stats}")
            return 0


def main(path: str) -> int:
    diag = Diag()
    started = time.time()
    diag.log(
        started,
        f"armed: scale={SCALE[:8]}..., user_id={USER_ID}, stops {int(WINDOW_AFTER_FIRST_CONNECT)}s "
        "after the first scale connection or at unit expiry",
    )
    if path == "--monitor-socket":
        return run_socket(diag)
    with open(path, "rb") as f:
        hdr = f.read(16)
        if hdr[:8] != b"btsnoop\x00":
            diag.log(time.time(), "ERROR unexpected stream header")
            return 2
        while True:
            rh = f.read(24)
            if len(rh) < 24:
                diag.log(time.time(), "stream ended")
                break
            _ol, il, flags, drops, tsr = struct.unpack(">IIIIq", rh)
            data = f.read(il)
            if drops:
                diag.drops += drops
            ts = (tsr - BTSNOOP_EPOCH_DELTA_US) / 1e6
            if not 1.7e9 < ts < 2.2e9:
                ts = time.time()
            if (flags >> 16) == 0:  # hci0 only
                try:
                    diag.record(ts, flags & 0xFFFF, data)
                except Exception as err:  # noqa: BLE001 - never die on one odd record
                    diag.log(ts, f"WARN parse error {type(err).__name__}")
            if (
                diag.first_connect_at is not None
                and ts - diag.first_connect_at > WINDOW_AFTER_FIRST_CONNECT
                and not diag.handles
            ):
                diag.log(ts, f"done: {diag.stats} monitor_drops={diag.drops}")
                return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
