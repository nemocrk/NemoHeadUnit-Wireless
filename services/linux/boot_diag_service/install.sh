#!/bin/bash
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
    echo "Error: install.sh must be run as root (use sudo)." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/nemo-headunit/services/linux/boot_diag_service"
PYTHON_BIN="${1:-/opt/nemo-headunit/env/bin/python}"

if [[ "${PYTHON_BIN}" != /* ]]; then
    if [ ! -e "${PYTHON_BIN}" ]; then
        echo "Error: PYTHON_BIN '${PYTHON_BIN}' does not exist." >&2
        exit 1
    fi
    PYTHON_BIN="$(cd "$(dirname "${PYTHON_BIN}")" && pwd)/$(basename "${PYTHON_BIN}")"
fi

if [ ! -f "${PYTHON_BIN}" ] || [ ! -x "${PYTHON_BIN}" ]; then
    echo "Error: PYTHON_BIN '${PYTHON_BIN}' does not exist or is not an executable file." >&2
    exit 1
fi

RESOLVED_PYTHON="$(readlink -f "${PYTHON_BIN}")"
if [ ! -f "${RESOLVED_PYTHON}" ] || [ ! -x "${RESOLVED_PYTHON}" ]; then
    echo "Error: resolved PYTHON_BIN '${RESOLVED_PYTHON}' is not an executable file." >&2
    exit 1
fi

validate_root_owned_path() {
    local target="$1"
    local cur="$target"
    while :; do
        local info uid mode_oct mode parent resolved_link
        if [ -L "${cur}" ]; then
            uid="$(stat -c '%u' "${cur}")"
            if [ "${uid}" -ne 0 ]; then
                echo "Error: symlink '${cur}' (in '${target}') must be owned by root (uid=${uid})." >&2
                exit 1
            fi
            resolved_link="$(readlink -f "${cur}")"
            if [ -z "${resolved_link}" ] || [ ! -e "${resolved_link}" ]; then
                echo "Error: symlink '${cur}' (in '${target}') does not resolve to an existing target." >&2
                exit 1
            fi
            if [ "${resolved_link}" != "${cur}" ]; then
                validate_root_owned_path "${resolved_link}"
            fi
        else
            info="$(stat -c '%u %a' "${cur}")"
            uid="${info%% *}"
            mode_oct="${info##* }"
            mode=$((8#${mode_oct}))
            if [ "${uid}" -ne 0 ] || [ $((mode & 8#022)) -ne 0 ]; then
                echo "Error: '${cur}' (in '${target}') must be owned by root and not group/world-writable (uid=${uid}, mode=${mode_oct})." >&2
                exit 1
            fi
        fi
        [ "${cur}" = "/" ] && break
        parent="$(dirname "${cur}")"
        [ "${parent}" = "${cur}" ] && break
        cur="${parent}"
    done
}

validate_root_owned_path "${PYTHON_BIN}"
if [ "${RESOLVED_PYTHON}" != "${PYTHON_BIN}" ]; then
    validate_root_owned_path "${RESOLVED_PYTHON}"
fi

# Validate every existing ancestor of INSTALL_DIR before creating directories.
ANC="${INSTALL_DIR}"
while [ ! -e "${ANC}" ] && [ ! -L "${ANC}" ] && [ "${ANC}" != "/" ]; do
    ANC="$(dirname "${ANC}")"
done
validate_root_owned_path "${ANC}"

STAGED_TMP_FILES=()
cleanup_tmp_files() {
    local f
    for f in "${STAGED_TMP_FILES[@]:-}"; do
        [ -n "${f}" ] && rm -f "${f}"
    done
}
trap cleanup_tmp_files EXIT

render_exec() {
    local src="$1"
    local dst="$2"
    "${PYTHON_BIN}" - "${src}" "${dst}" "${PYTHON_BIN}" "${INSTALL_DIR}/boot_diag_service.py" <<'PYEOF'
import sys

src, dst, py_bin, svc_py = sys.argv[1:5]

def quote_exec(arg: str) -> str:
    if any(ch.isspace() or ch in ('"', "\\") for ch in arg):
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return arg

old = "/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py"
new = f"{quote_exec(py_bin)} {quote_exec(svc_py)}"
with open(src, "r", encoding="utf-8") as fh:
    content = fh.read()
if old not in content:
    raise SystemExit(f"Expected Exec template not found in {src}")
with open(dst, "w", encoding="utf-8") as fh:
    fh.write(content.replace(old, new))
PYEOF
}

atomic_install_file() {
    local src="$1"
    local dest="$2"
    local mode="$3"
    local render="${4:-no}"
    local dest_dir tmp
    dest_dir="$(dirname "${dest}")"
    install -d -o root -g root -m 755 "${dest_dir}"
    tmp="$(mktemp "${dest_dir}/.tmp.XXXXXX")"
    STAGED_TMP_FILES+=("${tmp}")
    if [ "${render}" = "render" ]; then
        render_exec "${src}" "${tmp}"
    else
        cp "${src}" "${tmp}"
    fi
    chown root:root "${tmp}"
    chmod "${mode}" "${tmp}"
    mv -f "${tmp}" "${dest}"
}

install -d -o root -g root -m 755 "${INSTALL_DIR}"
atomic_install_file "${SCRIPT_DIR}/boot_diag_service.py" "${INSTALL_DIR}/boot_diag_service.py" 700
atomic_install_file "${SCRIPT_DIR}/org.nemo.BootDiag.conf" /etc/dbus-1/system.d/org.nemo.BootDiag.conf 644
# Lowercase filename matches action ID org.nemo.bootdiag.collect (polkitd 127+ is case-sensitive).
atomic_install_file "${SCRIPT_DIR}/org.nemo.BootDiag.policy" /usr/share/polkit-1/actions/org.nemo.bootdiag.policy 644
atomic_install_file "${SCRIPT_DIR}/org.nemo.BootDiag.dbus-service" /usr/share/dbus-1/system-services/org.nemo.BootDiag.service 644 render
atomic_install_file "${SCRIPT_DIR}/org.nemo.BootDiag.service" /etc/systemd/system/org.nemo.BootDiag.service 644 render

systemctl daemon-reload
systemctl reload dbus || true
systemctl restart polkit || true
systemctl enable --now org.nemo.BootDiag.service
