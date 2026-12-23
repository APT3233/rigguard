#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run with sudo: sudo $0" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

RIGEL_VERSION="1.23.2"
RIGEL_TARBALL="rigel-${RIGEL_VERSION}-linux.tar.gz"
RIGEL_URL="https://github.com/rigelminer/rigel/releases/download/${RIGEL_VERSION}/${RIGEL_TARBALL}"
RIGEL_SHA256="eae492ffb64aeb4ab4ba7e66631567984a31d5adb1ef547bda6601aee1793f0d"

KRIG_VERSION="1.8.2"
KRIG_TARBALL="krig-miner-${KRIG_VERSION}-linux-x64.tar.gz"
KRIG_URL="https://github.com/kryptex/krig-miner/releases/download/v${KRIG_VERSION}/${KRIG_TARBALL}"
KRIG_SHA256="7a104c3dba3a41b9787fc43413f0cedaae78dab4284ab856633821161634c01d"

OPT_DIR="/opt/gpu-miner"
ETC_DIR="/etc/gpu-miner"
STATE_DIR="/var/lib/gpu-miner"

for bin in python3 curl sha256sum tar nvidia-smi systemctl; do
  if ! command -v "${bin}" >/dev/null 2>&1; then
    echo "ERROR: Missing required dependency: ${bin}" >&2
    exit 1
  fi
done

install_verified_binary() {
  local label="$1"
  local url="$2"
  local tarball="$3"
  local expected_sha="$4"
  local find_name="$5"
  local dest_dir="$6"
  local dest_bin="${dest_dir}/${find_name}"
  local stamp_file="${dest_dir}/.installed_sha256"

  install -d -m 0755 -o root -g root "${dest_dir}"
  if [[ -x "${dest_bin}" && -f "${stamp_file}" ]]; then
    if sha256sum -c --status "${stamp_file}" 2>/dev/null && grep -q "# tarball=${expected_sha}$" "${stamp_file}"; then
      echo "  -> Verified existing ${label} binary integrity; skipping download."
      return 0
    fi
    echo "  -> Existing ${label} version/checksum changed; re-downloading..."
  fi

  local tmp_dir
  tmp_dir="$(mktemp -d)"
  curl -fsSL --retry 3 "${url}" -o "${tmp_dir}/${tarball}"
  if ! echo "${expected_sha}  ${tmp_dir}/${tarball}" | sha256sum -c -; then
    rm -rf "${tmp_dir}"
    echo "ERROR: SHA256 mismatch for ${tarball}!" >&2
    exit 1
  fi
  tar -xzf "${tmp_dir}/${tarball}" -C "${tmp_dir}"
  local extracted
  extracted="$(find "${tmp_dir}" -maxdepth 3 -type f -name "${find_name}" | head -n 1)"
  if [[ -z "${extracted}" ]]; then
    rm -rf "${tmp_dir}"
    echo "ERROR: Could not locate '${find_name}' inside ${tarball}" >&2
    exit 1
  fi
  install -m 0755 -o root -g root "${extracted}" "${dest_bin}"
  {
    sha256sum "${dest_bin}"
    echo "# tarball=${expected_sha}"
  } > "${stamp_file}"
  chmod 0644 "${stamp_file}"
  rm -rf "${tmp_dir}"
}

echo "[1/8] Creating unprivileged system user 'gpu-miner' (if absent)..."
if ! id -u gpu-miner >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin gpu-miner
fi
if getent group video >/dev/null 2>&1; then
  usermod -aG video gpu-miner || true
fi

echo "[2/8] Installing & verifying Rigel ${RIGEL_VERSION} and KRig ${KRIG_VERSION} (strict SHA256)..."
install -d -m 0755 -o root -g root "${OPT_DIR}/src"
install_verified_binary "Rigel ${RIGEL_VERSION}" "${RIGEL_URL}" "${RIGEL_TARBALL}" "${RIGEL_SHA256}" "rigel" "${OPT_DIR}/rigel"
install_verified_binary "KRig ${KRIG_VERSION}" "${KRIG_URL}" "${KRIG_TARBALL}" "${KRIG_SHA256}" "krig-miner" "${OPT_DIR}/krig"

echo "[3/8] Installing whitelisted miner launcher ${OPT_DIR}/run-miner.sh..."
cat <<'EOF' > "${OPT_DIR}/run-miner.sh"
#!/usr/bin/env bash
set -euo pipefail
case "${MINER_BIN:-}" in
  /opt/gpu-miner/rigel/rigel|/opt/gpu-miner/krig/krig-miner)
    # Intentional word splitting of validated MINER_ARGS tokens
    # shellcheck disable=SC2086
    exec "${MINER_BIN}" ${MINER_ARGS:?MINER_ARGS is required}
    ;;
  *)
    echo "ERROR: Disallowed MINER_BIN: ${MINER_BIN:-<empty>}" >&2
    exit 1
    ;;
esac
EOF
chown root:root "${OPT_DIR}/run-miner.sh"
chmod 0755 "${OPT_DIR}/run-miner.sh"

echo "[4/8] Deploying Python watchdog & CLI source to ${OPT_DIR}/src..."
rm -rf "${OPT_DIR}/src/minner"
cp -R "${REPO_DIR}/src/minner" "${OPT_DIR}/src/minner"
chown -R root:root "${OPT_DIR}/src/minner"
chmod -R a+rX "${OPT_DIR}/src/minner"

echo "[5/8] Initializing ${ETC_DIR} (0700 root:root) and syncing new profiles..."
install -d -m 0700 -o root -g root "${ETC_DIR}"
install -d -m 0750 -o root -g root "${STATE_DIR}"

if [[ ! -f "${ETC_DIR}/config.toml" ]]; then
  install -m 0600 -o root -g root "${REPO_DIR}/config/config.example.toml" "${ETC_DIR}/config.toml"
else
  PYTHONPATH="${OPT_DIR}/src" python3 -m minner.cli \
    --config "${ETC_DIR}/config.toml" \
    sync-profiles --example "${REPO_DIR}/config/config.example.toml"
  chown root:root "${ETC_DIR}/config.toml"
  chmod 0600 "${ETC_DIR}/config.toml"
fi
if [[ ! -f "${ETC_DIR}/secrets.env" ]]; then
  install -m 0600 -o root -g root "${REPO_DIR}/config/secrets.env.example" "${ETC_DIR}/secrets.env"
fi

echo "[6/8] Rendering /etc/gpu-miner/miner.env (0600 root:root) and systemd units (Docker untouched)..."
PYTHONPATH="${OPT_DIR}/src" python3 -m minner.cli \
  --config "${ETC_DIR}/config.toml" \
  --secrets "${ETC_DIR}/secrets.env" \
  --miner-env "${ETC_DIR}/miner.env" \
  render-env
chown root:root "${ETC_DIR}/miner.env"
chmod 0600 "${ETC_DIR}/miner.env"

sed \
  -e "s|{{LAUNCHER_BIN}}|${OPT_DIR}/run-miner.sh|g" \
  -e "s|{{MINER_ENV_PATH}}|${ETC_DIR}/miner.env|g" \
  "${REPO_DIR}/systemd/gpu-miner.service.tmpl" > /etc/systemd/system/gpu-miner.service
chmod 0644 /etc/systemd/system/gpu-miner.service

install -m 0644 -o root -g root \
  "${REPO_DIR}/systemd/gpu-miner-watchdog.service.tmpl" \
  /etc/systemd/system/gpu-miner-watchdog.service

echo "[7/8] Installing /usr/local/bin/minner CLI wrapper..."
cat <<'EOF' > /usr/local/bin/minner
#!/usr/bin/env bash
exec env PYTHONPATH=/opt/gpu-miner/src /usr/bin/python3 -m minner.cli "$@"
EOF
chmod 0755 /usr/local/bin/minner

echo "[8/8] Reloading systemd and restarting watchdog..."
WAS_MINING=0
if systemctl is-active --quiet gpu-miner.service; then
  WAS_MINING=1
fi
systemctl daemon-reload
systemctl disable gpu-miner.service 2>/dev/null || true
if [[ "${WAS_MINING}" -eq 1 ]]; then
  systemctl restart gpu-miner.service
fi
systemctl enable gpu-miner-watchdog.service
systemctl restart gpu-miner-watchdog.service

echo ""
echo "=== Installation / Upgrade complete ==="
echo "Available top profiles on Kryptex Pool (auto-BTC):"
echo "  - kryptex_prl_sg  (Top #1 Pearl PRL via KRig 1.8.2, 0% fee, TLS)"
echo "  - kryptex_qtc_sg  (Top #2 Quantus QTC via KRig 1.8.2, 0% fee, TLS)"
echo "  - kryptex_cfx_sg  (Top #3 Conflux CFX via Rigel 1.23.2)"
echo "  - kryptex_erg_sg  (Ergo ERG via Rigel 1.23.2, coolest)"
echo ""
echo "Switch to Top #1 Pearl now: sudo minner switch kryptex_prl_sg"
echo "Monitor status:             sudo minner status"
