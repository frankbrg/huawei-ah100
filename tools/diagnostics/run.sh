#!/bin/sh
# Transient AH100 HCI diagnostic: HCI monitor socket (memory only) -> metadata filter -> journal.
# Requires root and AH100_MAC in the environment.
exec python3 -I -u "$(dirname "$0")/ah100_hci_diag.py" --monitor-socket
