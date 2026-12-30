#!/usr/bin/env bash
# packaging/build_arch.sh
#
# Build a self-contained Arch Linux package (.pkg.tar.zst) for NemoHeadUnit-Wireless.
# Supports two packaging modes:
#   1. --method venv (Default): uses system python + venv + uv installer.
#   2. --method micromamba (or --micromamba): uses standalone Micromamba conda environment.
#
# Usage:
#   bash packaging/build_arch.sh [--method venv|micromamba] [--arch x86_64|aarch64|amd64|arm64] [--output-dir /path]
#
set -euo pipefail

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

BOLD=$(tput bold 2>/dev/null || true)
RESET=$(tput sgr0 2>/dev/null || true)

log()  { echo "${BOLD}[build_arch]${RESET} $*"; }
die()  { echo "${BOLD}[build_arch] ERROR:${RESET} $*" >&2; exit 1; }
step() { echo; echo "${BOLD}>>> $* ${RESET}"; }

# ---------------------------------------------------------------------------
# Defaults / CLI args
# ---------------------------------------------------------------------------

ARCH="x86_64"
OUTPUT_DIR="dist"
METHOD="venv"

while [[ $# -gt 0 ]]; do
    case $1 in
        --method)
            METHOD="$2"
            shift 2
            ;;
        --venv)
            METHOD="venv"
            shift 1
            ;;
        --micromamba|--conda)
            METHOD="micromamba"
            shift 1
            ;;
        --auto)
            METHOD="auto"
            shift 1
            ;;
        --arch)
            RAW_ARCH="$2"
            case "${RAW_ARCH}" in
                amd64|x86_64) ARCH="x86_64" ;;
                arm64|aarch64) ARCH="aarch64" ;;
                *) die "Unsupported architecture: ${RAW_ARCH} (expected x86_64, aarch64, amd64, arm64)" ;;
            esac
            shift 2
            ;;
        --output-dir)
            OUTPUT_DIR="$2"
            shift 2
            ;;
        *)
            die "Unknown argument: $1"
            ;;
    esac
done

[[ "$METHOD" == "venv" || "$METHOD" == "micromamba" || "$METHOD" == "auto" ]] \
    || die "--method must be 'venv', 'micromamba', or 'auto'"

log "Packaging target: ARCH=${ARCH}, METHOD=${METHOD}"

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BUILD_DIR="${REPO_ROOT}/build"
STAGE_DIR="${BUILD_DIR}/stage_arch"
OUTPUT_DIR="${REPO_ROOT}/${OUTPUT_DIR}"

VERSION_FILE="${REPO_ROOT}/VERSION"
ENV_YML="${REPO_ROOT}/environment.yml"
REQUIREMENTS_TXT="${REPO_ROOT}/packaging/requirements.txt"
SYS_DEPS_FILE="${REPO_ROOT}/packaging/system-deps-arch.txt"

if [ "$METHOD" = "venv" ]; then
    BOOTSTRAP_TOOL="${REPO_ROOT}/packaging/bootstrap_uv.sh"
else
    BOOTSTRAP_TOOL="${REPO_ROOT}/packaging/bootstrap_micromamba.sh"
fi

POSTINST="${REPO_ROOT}/packaging/postinst"
PRERM="${REPO_ROOT}/packaging/prerm"
PACMAN_INSTALL_TEMPLATE="${REPO_ROOT}/packaging/arch_install_template.sh"
BT_RULES="${REPO_ROOT}/packaging/org.nemo.bluetooth.rules"
HW_FIXES_SRC="${REPO_ROOT}/packaging/hardware_fixes"
LAUNCHER_SRC="${REPO_ROOT}/packaging"

SERVICES_SRC="${REPO_ROOT}/services/linux/ap_manager_service"
BOOT_DIAG_SRC="${REPO_ROOT}/services/linux/boot_diag_service"

# ---------------------------------------------------------------------------
# Step 0 — Read & Increment version
# ---------------------------------------------------------------------------
step "Reading & Auto-Incrementing version"
[[ -f "${VERSION_FILE}" ]] || die "VERSION file not found at ${REPO_ROOT}/VERSION"
RAW_VERSION="$(tr -d '[:space:]' < "${VERSION_FILE}")"
[[ -n "${RAW_VERSION}" ]] || die "VERSION file is empty"

if [[ "${RAW_VERSION}" =~ ^([0-9]+\.[0-9]+\.)([0-9]+)$ ]]; then
  BASE_VERSION="${BASH_REMATCH[1]}"
  PATCH_REV="${BASH_REMATCH[2]}"
  NEW_PATCH_REV=$((PATCH_REV + 1))
  VERSION="${BASE_VERSION}${NEW_PATCH_REV}"
  echo "${VERSION}" > "${VERSION_FILE}"
  log "Auto-incremented version: ${RAW_VERSION} -> ${VERSION}"
else
  VERSION="${RAW_VERSION}"
  log "Version: ${VERSION}"
fi

PACKAGE_NAME="nemo-headunit"
PKG_FILENAME="${PACKAGE_NAME}-${VERSION}-1-${ARCH}.pkg.tar.zst"

# ---------------------------------------------------------------------------
# Step 1 — Check required tools
# ---------------------------------------------------------------------------
step "Checking required tools"

for tool in fpm zstd tar; do
    if ! command -v "${tool}" &>/dev/null; then
        die "'${tool}' not found. Install it before running this script."
    fi
    log "  ${tool}: $(command -v "${tool}")"
done

if [ "$METHOD" = "venv" ]; then
    [[ -f "${REQUIREMENTS_TXT}" ]] || die "requirements.txt not found at ${REQUIREMENTS_TXT}"
    log "  requirements.txt: found"
else
    [[ -f "${ENV_YML}" ]] || die "environment.yml not found at ${ENV_YML}"
    log "  environment.yml: found"
fi

[[ -f "${SYS_DEPS_FILE}" ]] || die "system-deps-arch.txt not found at ${SYS_DEPS_FILE}"
log "  system-deps-arch.txt: found"

# ---------------------------------------------------------------------------
# Step 2 — Clean previous build
# ---------------------------------------------------------------------------
step "Cleaning previous build artefacts"
rm -rf "${STAGE_DIR}" "${OUTPUT_DIR}/${PKG_FILENAME}"
mkdir -p "${OUTPUT_DIR}"
log "Stage dir: ${STAGE_DIR}"

# ---------------------------------------------------------------------------
# Step 3 — Assemble staging directory
# ---------------------------------------------------------------------------
step "Assembling staging directory (${METHOD} mode)"

APP_OPT="${STAGE_DIR}/opt/nemo-headunit"
mkdir -p "${APP_OPT}"

# Always place executable postinst & prerm in /opt/nemo-headunit for Pacman .INSTALL delegation
cp "${POSTINST}" "${APP_OPT}/postinst"
chmod 755 "${APP_OPT}/postinst"
cp "${PRERM}" "${APP_OPT}/prerm"
chmod 755 "${APP_OPT}/prerm"

# Stage both venv and micromamba environment descriptors so postinst can preserve existing runtime
if [ -f "${REQUIREMENTS_TXT}" ]; then
    log "  Copying requirements.txt"
    cp "${REQUIREMENTS_TXT}" "${APP_OPT}/requirements.txt"
fi
if [ -f "${REPO_ROOT}/packaging/bootstrap_uv.sh" ]; then
    log "  Copying bootstrap_uv.sh"
    cp "${REPO_ROOT}/packaging/bootstrap_uv.sh" "${APP_OPT}/bootstrap_uv.sh"
    chmod +x "${APP_OPT}/bootstrap_uv.sh"
fi
if [ -f "${ENV_YML}" ]; then
    log "  Copying environment.yml"
    cp "${ENV_YML}" "${APP_OPT}/environment.yml"
fi
if [ -f "${REPO_ROOT}/packaging/bootstrap_micromamba.sh" ]; then
    log "  Copying bootstrap_micromamba.sh"
    cp "${REPO_ROOT}/packaging/bootstrap_micromamba.sh" "${APP_OPT}/bootstrap_micromamba.sh"
    chmod +x "${APP_OPT}/bootstrap_micromamba.sh"
fi
if [ "$METHOD" != "auto" ]; then
    echo "${METHOD}" > "${APP_OPT}/.packaging_mode"
fi

log "  Copying application source"
cp "${REPO_ROOT}/main.py"      "${APP_OPT}/main.py"
cp -a "${REPO_ROOT}/backend"   "${APP_OPT}/backend"
cp -a "${REPO_ROOT}/frontend"  "${APP_OPT}/frontend"
cp -a "${REPO_ROOT}/scripts"   "${APP_OPT}/scripts"
cp -a "${REPO_ROOT}/protos"   "${APP_OPT}/protos"

log "  Copying services/"
cp -a "${REPO_ROOT}/services" "${APP_OPT}/services"

log "  Copying hardware_fixes/"
cp -a "${HW_FIXES_SRC}" "${APP_OPT}/hardware_fixes"
chmod +x "${APP_OPT}/hardware_fixes/run_hardware_fixes.sh"
find "${APP_OPT}/hardware_fixes" -name 'fix_*.sh' -exec chmod +x {} \;

if [ -d "${REPO_ROOT}/third_party/hp-omni-battery" ]; then
    log "  Copying third_party/hp-omni-battery/"
    mkdir -p "${APP_OPT}/third_party"
    cp -a "${REPO_ROOT}/third_party/hp-omni-battery" "${APP_OPT}/third_party/hp-omni-battery"
fi

# —— /opt/nemo-headunit/bin/ (launcher wrapper) ——
mkdir -p "${APP_OPT}/bin"
log "  Copying launcher script"
cp "${REPO_ROOT}/packaging/nemo-headunit.sh" "${APP_OPT}/bin/nemo-headunit"
chmod 755 "${APP_OPT}/bin/nemo-headunit"

# Prune bytecode / tests
log "  Pruning bytecode and test files"
find "${APP_OPT}" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
find "${APP_OPT}" -name '*.pyc' -delete 2>/dev/null || true
find "${APP_OPT}" -name '*.pyo' -delete 2>/dev/null || true
rm -rf "${APP_OPT}/tests" 2>/dev/null || true

# —— /usr/lib/systemd/system/ ——
SYSTEMD_STAGE="${STAGE_DIR}/usr/lib/systemd/system"
mkdir -p "${SYSTEMD_STAGE}"
log "  Copying systemd unit"
cp "${SERVICES_SRC}/org.nemo.APManager.service" "${SYSTEMD_STAGE}/"
sed -i \
    "s|ExecStart=.*ap_manager_service.py|ExecStart=/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/ap_manager_service/ap_manager_service.py|" \
    "${SYSTEMD_STAGE}/org.nemo.APManager.service"
cp "${BOOT_DIAG_SRC}/org.nemo.BootDiag.service" "${SYSTEMD_STAGE}/"
sed -i \
    "s|ExecStart=.*boot_diag_service.py|ExecStart=/opt/nemo-headunit/env/bin/python /opt/nemo-headunit/services/linux/boot_diag_service/boot_diag_service.py|" \
    "${SYSTEMD_STAGE}/org.nemo.BootDiag.service"
if [ -f "${REPO_ROOT}/packaging/nemo-kiosk.service" ]; then
    cp "${REPO_ROOT}/packaging/nemo-kiosk.service" "${SYSTEMD_STAGE}/"
fi
if [ -f "${REPO_ROOT}/packaging/systemd/bluez-obex.service" ]; then
    cp "${REPO_ROOT}/packaging/systemd/bluez-obex.service" "${SYSTEMD_STAGE}/"
fi

# —— /etc/dbus-1/system.d/ ——
DBUS_STAGE="${STAGE_DIR}/etc/dbus-1/system.d"
mkdir -p "${DBUS_STAGE}"
log "  Copying D-Bus policies"
cp "${SERVICES_SRC}/org.nemo.APManager.conf" "${DBUS_STAGE}/"
cp "${BOOT_DIAG_SRC}/org.nemo.BootDiag.conf" "${DBUS_STAGE}/"
cp "${REPO_ROOT}/packaging/org.nemo.bluez.conf" "${DBUS_STAGE}/"

# —— /etc/wireplumber/wireplumber.conf.d/ ——
WIREPLUMBER_STAGE="${STAGE_DIR}/etc/wireplumber/wireplumber.conf.d"
mkdir -p "${WIREPLUMBER_STAGE}"
log "  Copying WirePlumber configuration"
cp "${REPO_ROOT}/packaging/50-bluez.conf" "${WIREPLUMBER_STAGE}/"

# —— /usr/share/dbus-1/system-services/ ——
DBUS_SERVICES_STAGE="${STAGE_DIR}/usr/share/dbus-1/system-services"
mkdir -p "${DBUS_SERVICES_STAGE}"
log "  Copying D-Bus activation file"
cp "${SERVICES_SRC}/org.nemo.APManager.dbus-service" \
   "${DBUS_SERVICES_STAGE}/org.nemo.APManager.service"
cp "${BOOT_DIAG_SRC}/org.nemo.BootDiag.dbus-service" \
   "${DBUS_SERVICES_STAGE}/org.nemo.BootDiag.service"

# —— /usr/share/polkit-1/actions/ ——
POLKIT_STAGE="${STAGE_DIR}/usr/share/polkit-1/actions"
mkdir -p "${POLKIT_STAGE}"
log "  Copying PolicyKit policy"
cp "${SERVICES_SRC}/org.nemo.APManager.policy" \
    "${POLKIT_STAGE}/org.nemo.apmanager.policy"
cp "${BOOT_DIAG_SRC}/org.nemo.BootDiag.policy" \
    "${POLKIT_STAGE}/org.nemo.bootdiag.policy"

# —— /etc/polkit-1/rules.d/ ——
POLKIT_RULES_STAGE="${STAGE_DIR}/etc/polkit-1/rules.d"
mkdir -p "${POLKIT_RULES_STAGE}"
log "  Copying polkit JS rules"
cp "${BT_RULES}" "${POLKIT_RULES_STAGE}/"

# —— /usr/share/applications/ (.desktop entry & icon) ——
APPS_STAGE="${STAGE_DIR}/usr/share/applications"
mkdir -p "${APPS_STAGE}"
log "  Copying .desktop entry"
cp "${REPO_ROOT}/packaging/nemo-headunit.desktop" "${APPS_STAGE}/"

PIXMAPS_STAGE="${STAGE_DIR}/usr/share/pixmaps"
mkdir -p "${PIXMAPS_STAGE}"
log "  Copying application icon"
cp "${REPO_ROOT}/packaging/assets/nemo-headunit.png" "${PIXMAPS_STAGE}/nemo-headunit.png"

# ---------------------------------------------------------------------------
# Step 4 — Build --depends list
# ---------------------------------------------------------------------------
step "Building --depends list"

DEPENDS_ARGS=()
while IFS= read -r line; do
    [[ -z "${line}" || "${line}" =~ ^[[:space:]]*# ]] && continue
    DEPENDS_ARGS+=("--depends" "${line}")
done < "${SYS_DEPS_FILE}"

log "  ${#DEPENDS_ARGS[@]} --depends flags assembled"

# ---------------------------------------------------------------------------
# Step 5 — Run FPM (Pacman format)
# ---------------------------------------------------------------------------
step "Running FPM (Arch Linux pacman output)"

fpm \
    --input-type  dir \
    --output-type pacman \
    --name        "${PACKAGE_NAME}" \
    --version     "${VERSION}" \
    --iteration   "1" \
    --architecture "${ARCH}" \
    --description "NemoHeadUnit-Wireless — Android Auto wireless head unit (${METHOD})" \
    --url         "https://github.com/nemocrk/NemoHeadUnit-Wireless" \
    --maintainer  "nemocrk <nemocrk@users.noreply.github.com>" \
    --license     "GPL-2.0-only" \
    --after-install   "${REPO_ROOT}/packaging/arch_postinst.sh" \
    --after-upgrade   "${REPO_ROOT}/packaging/arch_postupgrade.sh" \
    --before-remove   "${REPO_ROOT}/packaging/arch_prerm.sh" \
    --before-upgrade  "${REPO_ROOT}/packaging/arch_preupgrade.sh" \
    "${DEPENDS_ARGS[@]}" \
    -C "${STAGE_DIR}" \
    -p "${OUTPUT_DIR}/${PKG_FILENAME}" \
    .

log "Arch Linux package created: ${OUTPUT_DIR}/${PKG_FILENAME}"

# ---------------------------------------------------------------------------
# Step 6 — Verify package
# ---------------------------------------------------------------------------
step "Verifying package contents"

log "Package archive contents (first 25 entries):"
tar -tvf "${OUTPUT_DIR}/${PKG_FILENAME}" | head -n 25 || true

echo
log "Package size:"
ls -lh "${OUTPUT_DIR}/${PKG_FILENAME}"

echo
log "Build successful!"
log "Output: ${OUTPUT_DIR}/${PKG_FILENAME}"
log "Install on Arch Linux target:"
log "  sudo pacman -U ./${PKG_FILENAME}"
