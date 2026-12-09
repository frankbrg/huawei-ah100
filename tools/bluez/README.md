# BlueZ 5.82 stale-link backport

## Symptom

On Raspberry Pi OS / Debian trixie (`bluez 5.82-1.1+rpt*`, kernel 6.x), one weigh-in
succeeds, then every later session fails with

```
Huawei service is missing FAA1 or FAA2 or its properties (FAA1=False, FAA2=False, services=0, characteristics=0)
```

while `bluetoothd` logs `Failed to disconnect device: Disconnected (0x0e)` once per attempt.

## Cause

A link to the scale dies while BlueZ still tracks it. `btmgmt con` lists no connection,
but `org.bluez.Device1` keeps `Connected=true` and `ServicesResolved=true` with no GATT
objects. Every `Connect()` then returns at once on this ghost link, so the session sees zero
services. The disconnect that should clear it gets `MGMT_STATUS_DISCONNECTED` (0x0e) from
the kernel; BlueZ 5.82 treats that status as an error, returns without cleaning the device
state and never answers the D-Bus call. The ghost stays until the adapter or `bluetoothd`
is reset. Reloading the integration does not touch BlueZ, so it cannot help.

Upstream fixed it in [bluez 8c9977b021](https://github.com/bluez/bluez/commit/8c9977b021)
("adapter: Fix RemoveDevice timeout when device already disconnected", issue
[#1421](https://github.com/bluez/bluez/issues/1421)), released in 5.84. Debian trixie and
Raspberry Pi OS still ship 5.82.

## Fix

`build-bluez.sh` rebuilds the distribution package with that two-line patch and a local
version suffix (`+ah1`), so a later official update replaces it normally.

```sh
sudo install -d /var/tmp/bluez-ah1
sudo cp 8c9977b021.patch build-bluez.sh /var/tmp/bluez-ah1/
sudo systemd-run --unit=bluez-ah1-build --collect -p Nice=15 /var/tmp/bluez-ah1/build-bluez.sh
# then, once BUILD_OK is logged:
sudo apt-get install /var/tmp/bluez-ah1/out/bluez_*+ah1_arm64.deb /var/tmp/bluez-ah1/out/libbluetooth3_*+ah1_arm64.deb
sudo apt-mark hold bluez libbluetooth3   # remove the hold once 5.84+ is available
```

Installing restarts `bluetoothd`, which also clears a ghost link that is present at that time.
Roll back with `sudo apt-mark unhold bluez libbluetooth3 && sudo apt-get install --allow-downgrades bluez=<previous> libbluetooth3=<previous>`.

The integration (0.3.3+) also detects the ghost link on its own: after two sessions with no
GATT services it power-cycles the local adapter, at most once per 10 minutes.
