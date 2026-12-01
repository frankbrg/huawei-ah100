# One-weigh-in HCI diagnostic

`ah100_hci_diag.py` shows which step of a BLE session with the scale fails, without
exposing any measurement. It reads the Linux HCI monitor channel (a read-only copy of all
HCI traffic, no effect on BlueZ or Home Assistant) in memory and prints only metadata for
the scale's link:

- advertising sightings (RSSI), connection attempts, connection/disconnection and reason;
- ATT operation, handle, MTU, error codes;
- Huawei frame header, opcode name, lengths, `parse_ok` (the integration silently drops
  frames that fail this check), `auth=accepted|rejected`;
- the clock offset Home Assistant writes to the scale (`set_clock`);
- for measurement frames, only the pass/fail of the checks the integration applies:
  `user_id_ok`, `weight_plausible`, `fresh_ok` and the device-time offsets.

It never prints weight, body fat, impedance, profile values (age, height, sex, weight in
the user-info frame), the auth token, or any raw or decrypted payload bytes. Nothing is
written to disk except those lines (journal). `test_hci_diag.py` replays a synthetic
weigh-in and asserts both the stage coverage and the absence of sensitive values.

Why not `logger: debug`? `session.py` logs nothing, and the observed session ends
(`sleep`, `session_ended`, `disconnected`) are normal returns, so a debug logger only adds
the connection retries from `bleak_retry_connector`.

## Arm (root, bounded)

```sh
install -d /usr/local/lib/ah100-diag
install -m 644 ah100_hci_diag.py /usr/local/lib/ah100-diag/
install -m 755 run.sh /usr/local/lib/ah100-diag/
end=$(date -d "tomorrow 12:00" +%s)
systemd-run --unit=ah100-diag --collect \
  -p RuntimeMaxSec=$((end - $(date +%s))) -p CPUQuota=25% -p MemoryMax=128M \
  -p Nice=10 -p NoNewPrivileges=yes \
  -E AH100_MAC=AA:BB:CC:DD:EE:FF -E AH100_USER_ID=1 \
  /usr/local/lib/ah100-diag/run.sh
```

The unit stops by itself 10 minutes after the first scale connection (one weigh-in,
including retries; `AH100_WINDOW_S`) or at `RuntimeMaxSec`, whichever comes first. It is
transient: a reboot also removes it. Cost measured on a Raspberry Pi 4: about 2 % of one
core with ~220 advertisements/s.

## Read and disarm

```sh
journalctl -u ah100-diag -o cat
systemctl stop ah100-diag              # early stop
rm -rf /usr/local/lib/ah100-diag       # remove the files afterwards
```
