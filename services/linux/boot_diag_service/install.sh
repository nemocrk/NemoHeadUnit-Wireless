#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${1:-/opt/nemo-headunit/env/bin/python}"

chmod 700 "${SCRIPT_DIR}/boot_diag_service.py"
cp "${SCRIPT_DIR}/org.nemo.BootDiag.conf" /etc/dbus-1/system.d/org.nemo.BootDiag.conf
chmod 644 /etc/dbus-1/system.d/org.nemo.BootDiag.conf

sed "s|/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py|${PYTHON_BIN} ${SCRIPT_DIR}/boot_diag_service.py|" \
    "${SCRIPT_DIR}/org.nemo.BootDiag.dbus-service" > /usr/share/dbus-1/system-services/org.nemo.BootDiag.service
chmod 644 /usr/share/dbus-1/system-services/org.nemo.BootDiag.service

# Lowercase filename matches action ID org.nemo.bootdiag.collect (polkitd 127+ is case-sensitive).
cp "${SCRIPT_DIR}/org.nemo.BootDiag.policy" /usr/share/polkit-1/actions/org.nemo.bootdiag.policy
chmod 644 /usr/share/polkit-1/actions/org.nemo.bootdiag.policy

sed "s|/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py|${PYTHON_BIN} ${SCRIPT_DIR}/boot_diag_service.py|" \
    "${SCRIPT_DIR}/org.nemo.BootDiag.service" > /etc/systemd/system/org.nemo.BootDiag.service
chmod 644 /etc/systemd/system/org.nemo.BootDiag.service

systemctl daemon-reload
systemctl reload dbus || true
systemctl restart polkit || true
systemctl enable --now org.nemo.BootDiag.service
