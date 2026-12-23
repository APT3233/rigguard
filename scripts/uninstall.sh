#!/usr/bin/env bash
set -euo pipefail

PURGE=0
for arg in "$@"; do
  case "${arg}" in
    --purge)
      PURGE=1
      ;;
    -h|--help)
      echo "Usage: sudo $0 [--purge]"
      echo "  --purge   Also delete /etc/gpu-miner (config.toml and secrets.env)"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: ${arg} (use --help)" >&2
      exit 1
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run with sudo: sudo $0 [--purge]" >&2
  exit 1
fi

echo "[1/5] Stopping and disabling systemd services..."
systemctl disable --now gpu-miner-watchdog.service 2>/dev/null || true
systemctl disable --now gpu-miner.service 2>/dev/null || true

echo "[2/5] Resetting RTX 5060 Ti clocks and power limit to factory defaults (180W)..."
if [[ -d /opt/gpu-miner/src/minner ]] && command -v python3 >/dev/null 2>&1; then
  PYTHONPATH=/opt/gpu-miner/src python3 -c "from minner.nvml_oc import reset_nvml_clock_offsets; reset_nvml_clock_offsets()" 2>/dev/null || true
fi
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi -rgc || true
  nvidia-smi -rmc || true
  nvidia-smi -pl 180 || true
fi

echo "[3/5] Removing systemd unit files and CLI wrapper..."
rm -f /etc/systemd/system/gpu-miner.service
rm -f /etc/systemd/system/gpu-miner-watchdog.service
rm -f /usr/local/bin/minner
systemctl daemon-reload

echo "[4/5] Removing /opt/gpu-miner and /var/lib/gpu-miner..."
rm -rf /opt/gpu-miner /var/lib/gpu-miner
if [[ "${PURGE}" -eq 1 ]]; then
  echo "  -> --purge specified: removing /etc/gpu-miner as well."
  rm -rf /etc/gpu-miner
else
  if [[ -d /etc/gpu-miner ]]; then
    chown -R root:root /etc/gpu-miner
    chmod 0700 /etc/gpu-miner
  fi
  echo "  -> Preserving /etc/gpu-miner (pass --purge to delete config & secrets)."
fi

echo "[5/5] Removing system user 'gpu-miner' (if exists)..."
if id -u gpu-miner >/dev/null 2>&1; then
  userdel gpu-miner || true
fi

echo "=== Uninstall complete. GPU restored to default settings. ==="
