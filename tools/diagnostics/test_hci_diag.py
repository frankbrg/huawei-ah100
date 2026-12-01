# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline test: synthetic weigh-in stream -> filter output must reveal stages, never values."""

import importlib.util
import io
import os
import re
import struct
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
pspec = importlib.util.spec_from_file_location(
    "protocol", ROOT / "custom_components/huawei_ah100/protocol.py"
)
protocol = importlib.util.module_from_spec(pspec)
pspec.loader.exec_module(protocol)

os.environ.setdefault("AH100_MAC", "AA:BB:CC:11:22:33")
spec = importlib.util.spec_from_file_location("diag", HERE / "ah100_hci_diag.py")
diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diag)

MAC = bytes.fromhex("AABBCC112233")
AUTH = protocol.auth_token(1)
TZ = ZoneInfo("Europe/Paris")
WEIGHT = 87.3
H = 0x040


def rec(op, data, ts):
    us = int(ts * 1e6) + diag.BTSNOOP_EPOCH_DELTA_US
    return struct.pack(">IIIIq", len(data), len(data), op, 0, us) + data


def acl(att):
    l2 = struct.pack("<HH", len(att), 4) + att
    return struct.pack("<HH", H | 0x2000, len(l2)) + l2


def notify(frame):
    return acl(b"\x1b" + struct.pack("<H", 0x0012) + frame)


def write(frame):
    return acl(b"\x52" + struct.pack("<H", 0x000F) + frame)


def notif_frame(hdr, op, payload):
    ob = protocol.obfuscate(payload, MAC)
    return bytes((hdr, len(ob), op)) + ob


now = time.time()
nowdt = datetime.fromtimestamp(now + 4.5, TZ)
clock = nowdt.year.to_bytes(2, "little") + bytes(
    (nowdt.month, nowdt.day, nowdt.hour, nowdt.minute, nowdt.second, nowdt.isoweekday())
)
meas_time = datetime.fromtimestamp(now + 6.5, TZ).replace(microsecond=0)
plain = (
    bytes((1,))
    + int(WEIGHT * 10).to_bytes(2, "little")
    + (225).to_bytes(2, "little")
    + meas_time.year.to_bytes(2, "little")
    + bytes((meas_time.month, meas_time.day, meas_time.hour, meas_time.minute, meas_time.second, 2))
    + (512).to_bytes(2, "little")
    + b"\x00"
)
enc = protocol.aes_ctr(plain, protocol.derive_session_key(AUTH, MAC))
user_info = protocol.user_info_command(AUTH, MAC, 40, 180, "male", WEIGHT)

conn = (
    bytes((0x3E, 19, 0x01, 0x00))
    + struct.pack("<H", H)
    + b"\x00\x00"
    + MAC[::-1]
    + struct.pack("<HHH", 36, 0, 500)
    + b"\x00"
)
adv = (
    bytes((0x3E, 0, 0x02, 1, 0x00, 0x00)) + MAC[::-1] + bytes((3, 2, 1, 6)) + struct.pack("b", -71)
)
disc = bytes((0x05, 4, 0x00)) + struct.pack("<H", H) + b"\x13"
stream = b"btsnoop\x00" + struct.pack(">II", 1, 2001)
t = now
events = [
    (3, adv),
    (3, conn),
    (4, acl(b"\x02" + struct.pack("<H", 247))),
    (4, acl(b"\x12" + struct.pack("<H", 0x0013) + b"\x01\x00")),
    (5, notify(notif_frame(0xBD, 0x00, b"\x00"))),
    (4, write(protocol.plain_command(0x24, AUTH, MAC))),
    (5, notify(notif_frame(0xBD, 0x26, b"\x01"))),
    (4, write(protocol.plain_command(0x02, b"\x01", MAC))),
    (4, write(protocol.plain_command(0x08, clock, MAC))),
    (4, write(user_info)),
    (5, notify(notif_frame(0xBC, 0x0E, enc))),
    (5, notify(notif_frame(0xBD, 0x01, b"\x00"))),
    (3, disc),
]
for op, d in events:
    t += 0.5
    stream += rec(op, d, t)

out = io.StringIO()
d = diag.Diag(out)
f = io.BytesIO(stream)
f.read(16)
while rh := f.read(24):
    _o, il, fl, _dr, tsr = struct.unpack(">IIIIq", rh)
    d.record((tsr - diag.BTSNOOP_EPOCH_DELTA_US) / 1e6, fl & 0xFFFF, f.read(il))
text = out.getvalue()
print(text)

# Stage coverage
for needle in [
    "LINK connected",
    "auth=accepted",
    "op=0x08(set_clock)",
    "op=0x09(user_info)",
    "op=0x0e(measurement_live)",
    "user_id_ok=True",
    "weight_plausible=True",
    "fresh_ok=True",
    "op=0x01(sleep)",
    "remote_user_terminated",
    "ADV scale advertising rssi=-71",
]:
    assert needle in text, needle
assert re.search(r"clock_offset_s=(0|-1) weekday_ok=True", text), "clock offset"
# Privacy: no weight, no fat, impedance, height/age, no payload hex of frames
for bad in [
    "87.3",
    "873",
    "22.5",
    "512",
    "180",
    "weight_kg",
    "fat",
    "imped",
    enc.hex()[:8],
    user_info.hex()[6:14],
    AUTH.hex(),
    protocol.obfuscate(AUTH, MAC).hex(),
]:
    assert bad not in text, bad
assert not re.search(r"[0-9a-f]{8,}", text), "long hex run leaked"
print("OK: stages visible, no sensitive value in output")
