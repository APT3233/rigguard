<div align="center">

# RigGuard

**Sandboxed, Thermal-Safe, Auto-Yield NVIDIA GPU Mining Watchdog & Manager**

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-2ea44f)](#architecture)
[![Platforms: Linux & Windows](https://img.shields.io/badge/platform-Linux%20%7C%20Windows-0078D6)](#installation)
[![Miners: KRig & Rigel](https://img.shields.io/badge/miners-KRig%201.8.2%20%7C%20Rigel%201.23.2-orange)](#supported-miners--profiles)

*Run closed-source GPU miners safely on personal workstations and home servers — isolated from your LAN, protected by a hardware thermal circuit breaker, and polite enough to yield your GPU the instant you game or run AI workloads.*

</div>

---

## Highlights

- **Zero External Dependencies** — 100% Python 3.11+ standard library (`tomllib`, `urllib`, `subprocess`, `unittest`). No `pip install`, no virtualenv bloat.
- **Defense-in-Depth Sandbox (Linux & Windows)** — Closed-source miner binaries (`krig-miner`, `rigel`) are pinned by strict **SHA-256 checksums**, launched without any API port, and blocked from touching localhost, LAN, Docker bridges, or Tailscale subnets.
- **Auto-Yield for Gaming, Desktop & AI** — Detects external (non-miner) VRAM usage `> 3.5 GiB`, stops mining immediately, restores default GPU clocks & power limits, and only resumes after external VRAM stays `<= 2.5 GiB` for 60 consecutive seconds.
- **Core-Bound VRAM Locking & Multi-Region Pool Failover** — Automatically locks memory clocks to **`810 MHz`** (`nvidia-smi -lmc 810,810`) on core-bound algorithms (`Quantus`) to cut wasted VRAM power/heat, keeps full VRAM clocks (`-rmc`) on memory-heavy algorithms (`Pearl`, `Conflux`, `Ergo`, `Ravencoin`) or GPU yield, and passes multi-region failover pools (`SG → EU → US`) to KRig & Rigel.
- **Dynamic Thermal Step-Down / Step-Up & Circuit Breaker** — Soft-throttles down one clock tier live (zero downtime) when approaching `gpu_stop_c - 2°C`, steps back up after 10 minutes of cool stability, monitors GPU + NVMe temperatures, auto-restarts stalled zero-hashrate miners (bounded to 3x/hour), and locks hard (`LOCKED_THERMAL`) after `>= 3` thermal trips/hour.
- **Net-Profit Auto-Switcher & EMA Benchmarks** — Tracks real measured per-profile hashrate & wattage EMAs (`benchmarks.json`), ranks Top 5 coins by **net daily profit** (subtracting pool fees, miner dev fees, and configurable electricity cost), and supports optional hysteresis-guarded auto-profit-switching (`>= 12%` gain across 2 consecutive checks + 60m minimum dwell).
- **Dynamic 5-Tier GPU Power Calibration** — Automatically detects your NVIDIA GPU via `nvidia-smi` with calibrated profiles for **RTX 5060 Ti 16GB**, **RTX 3060 12GB**, and auto-scaled tiers for other NVIDIA GPUs.
- **Passcode-Gated NVML Core/Memory OC Offsets** — Zero-dependency Python `ctypes` NVML control (Linux `libnvidia-ml.so.1` & Windows `nvml.dll`, supporting active P0/P1/P2 P-states with VF fallback) with GPU-matched presets, an inline masked Telegram PIN keypad (`OC_UNLOCK_PASS` stored privately in `secrets.env`, 5-attempt lockout, 1-tap passwordless emergency OFF), and automatic reset to `0 / 0 MHz` on pause, VRAM yield, thermal step-down, or `LOCKED_THERMAL`.
- **100% Button-Driven Telegram Control** — Dedicated Bot Token + Chat ID per machine with persistent quick-reply keyboard, inline menus, live net-profit Top 5 coin switcher, one-tap Auto-Switch toggle, PIN-protected OC menu, and real-time Kryptex earnings in USD / VND / BTC.

> [!NOTE]
> The repository is named **RigGuard**, while the installed Python package and CLI binary currently use the command name `minner` for backward compatibility with existing Linux/Windows deployments.

---

## Architecture

RigGuard separates untrusted closed-source miner execution from the privileged watchdog controller:

```mermaid
flowchart LR
    TG["Telegram Bot<br/>(Authorized Chat ID Only)"] <--> WD["Watchdog Daemon<br/>(Pure Functional State Machine)"]
    CLI["CLI (minner)"] <--> STATE[("state.json &<br/>config.toml")]
    WD <--> STATE
    WD -->|"nvidia-smi + hwmon/SMART"| SENS["GPU / VRAM / NVMe<br/>Telemetry"]
    WD -->|"Start / Stop / Reset Clocks"| CTRL["OS Host Controller<br/>(systemd / Windows Process)"]
    CTRL -->|"Whitelisted Binary<br/>+ SHA-256 Verified"| SB["Sandboxed Miner<br/>(KRig / Rigel — No LAN, No API Port)"]
```

### Watchdog State Machine

| State | Meaning | Recovery Behavior |
| :--- | :--- | :--- |
| `MINING` | Actively mining with locked core clock & power limit | Transitions on thermal breach, VRAM busy, telemetry error, or manual pause |
| `PAUSED_MANUAL` | Paused by operator (indefinitely or timed `--duration`) | Resumes via `minner resume`, Telegram button, or timer expiry |
| `PAUSED_BOOT_DELAY` | Post-reboot stabilization wait (`900s` / 15 min default) | Auto-resumes after uptime passes threshold, or bypass via `minner resume` |
| `PAUSED_GPU_BUSY` | External VRAM `> 3584 MiB`; clocks restored to VBIOS default | Auto-resumes when external VRAM `<= 2560 MiB` continuously for `60s` |
| `PAUSED_THERMAL` | GPU or NVMe exceeded stop threshold | Waits `300s` cooldown + safe resume temperatures |
| `LOCKED_THERMAL` | Hard circuit breaker (`>= 3` thermal trips in `3600s`) | **Manual only** — inspect cooling, then run `minner unlock` |
| `PAUSED_TELEMETRY_ERR` | `>= 3` consecutive sensor read failures (fail-safe stop) | Auto-recovers once telemetry succeeds again |

---

## Security & Isolation Model

| Protection Layer | Linux (Ubuntu / systemd) | Windows 10 / 11 |
| :--- | :--- | :--- |
| **Binary Integrity** | Strict SHA-256 verification of tarball + installed binary stamp; whitelisted `/opt/gpu-miner/run-miner.sh` launcher | Strict SHA-256 verification of release `.zip` + installed `.exe` hash stamp |
| **Network Isolation** | `systemd` eBPF `IPAddressDeny` blocking `localhost`, `10/8`, `172.16/12`, `192.168/16`, `100.64/10` (Tailscale/CGNAT), `169.254/16`, `fc00::/7`, `fe80::/10` (allows only DNS stubs `127.0.0.53/54`) | Windows Firewall Outbound `Block` rules per binary for all RFC1918, CGNAT, link-local, and IPv6 ULA/link-local ranges |
| **Privilege & Filesystem** | Dedicated unprivileged user `gpu-miner` (`nologin`, no home), `ProtectHome=true`, `ProtectSystem=strict`, `PrivateTmp=true`, `NoNewPrivileges=true`, zero Linux capabilities, closed `DevicePolicy` (NVIDIA devices only) | NTFS ACL locked exclusively to `NT AUTHORITY\SYSTEM` & `Administrators` (inheritance disabled) on `config/` & `state/` |
| **Resource & AV Hygiene** | `MemoryMax=1536M`, `MemorySwapMax=0` (protects NVMe), `CPUQuota=100%`, `TasksMax=64`, `Nice=15`, `IOSchedulingClass=idle` | Defender exclusion scoped **strictly** to `C:\ProgramData\gpu-miner\bin`; hidden `SYSTEM` Scheduled Task (`MinnerGpuWatchdog`) |
| **Secrets Handling** | `/etc/gpu-miner` (`0700 root:root`), `secrets.env` (`0600`), never passed to miner environment; miner API port disabled | `C:\ProgramData\gpu-miner\config\secrets.env` ACL-protected; Telegram bot rejects all unauthorized `chat_id` values |

---

## Supported Miners & Profiles

All pre-configured profiles verify binaries against pinned SHA-256 digests and disable miner HTTP/API ports.

| Profile Name | Coin | Algorithm | Miner | Pool / Payout |
| :--- | :--- | :--- | :--- | :--- |
| `kryptex_prl_sg` | Pearl (`PRL`) | `pearl` | **KRig `v1.8.2`** (0% dev fee, TLSv1.3) | Kryptex SG (Auto-BTC) |
| `kryptex_qtc_sg` | Quantus (`QTC`) | `quantus` | **KRig `v1.8.2`** (0% dev fee, TLSv1.3) | Kryptex SG (Auto-BTC) |
| `kryptex_cfx_sg` | Conflux (`CFX`) | `octopus` | **Rigel `1.23.2`** | Kryptex SG (Auto-BTC) |
| `kryptex_xel_sg` | Xelis (`XEL`) | `xelishashv3` | **Rigel `1.23.2`** | Kryptex SG (Auto-BTC) |
| `kryptex_erg_sg` | Ergo (`ERG`) | `autolykos2` | **Rigel `1.23.2`** | Kryptex SG (Auto-BTC, lowest heat) |
| `kryptex_rvn_sg` | Ravencoin (`RVN`) | `kawpow` | **Rigel `1.23.2`** | Kryptex SG (Auto-BTC) |
| `2miners_rvn_btc` | Ravencoin (`RVN`) | `kawpow` | **Rigel `1.23.2`** | 2Miners (Direct BTC wallet) |

---

## Dynamic GPU Power Tiers

Selecting a core clock (via `minner clock <MHz>` or Telegram `/clock`) automatically adjusts the target power limit and GPU thermal cutoff for your detected hardware:

| Tier | RTX 5060 Ti 16GB | RTX 3060 12GB | GPU Stop / Resume |
| :--- | :--- | :--- | :--- |
| **Quiet** | `2000 MHz` (~68W, PL 150W) | `1200 MHz` (~90W, PL 110W) | `70°C` / `58°C` |
| **Mild** | `2200 MHz` (~85W, PL 150W) | `1400 MHz` (~110W, PL 125W) | `72°C` / `60°C` |
| **Balanced** | `2400 MHz` (~100W, PL 150W) | `1550 MHz` (~125W, PL 135W) | `73–74°C` / `61–62°C` |
| **Strong** | `2550 MHz` (~115W, PL 150W) | `1700 MHz` (~140W, PL 150W) | `75–76°C` / `63–64°C` |
| **High** | `2700 MHz` (~130W, PL 160W) | `1850 MHz` (~160W, PL 165W) | `78–79°C` / `66–67°C` |

*Other NVIDIA GPUs (RTX 3060 Ti, 3070, 4060, 4070, 5070, etc.) are auto-calibrated into 5 tiers using live VBIOS limits from `nvidia-smi`.*

---

## Installation

> [!IMPORTANT]
> First-time installs always start in **`PAUSED_MANUAL`** mode for safety. Mining will not begin until you configure your wallet/credentials and explicitly run `minner resume`.

### Prerequisites

- **NVIDIA GPU** with working `nvidia-smi`
- **Python 3.11+** (on Windows, install for **All Users** with *Add python.exe to PATH* checked)
- **Linux only:** `systemd`, `curl`, `tar`, `sha256sum`

### Linux (Ubuntu / Debian)

```bash
git clone https://github.com/APT3233/rigguard.git
cd rigguard

# 1. Install or upgrade (leaves Docker untouched; starts safely in PAUSED_MANUAL)
sudo ./scripts/install.sh

# 2. Configure your wallet (Kryptex krx... or BTC address), WORKER_NAME, and Telegram Bot
sudo nano /etc/gpu-miner/secrets.env

# 3. Run read-only pre-flight checks (config, pool DNS, GPU & NVMe sensors)
sudo minner check-config

# 4. Send a test Telegram status card (optional)
sudo minner test-alert

# 5. Start mining
sudo minner resume
```

**Uninstall (Linux):**
```bash
sudo ./scripts/uninstall.sh          # Remove services & reset GPU clocks (keeps /etc/gpu-miner)
sudo ./scripts/uninstall.sh --purge  # Remove everything including /etc/gpu-miner
```

### Windows 10 / 11

Open **PowerShell as Administrator**:

```powershell
git clone https://github.com/APT3233/rigguard.git
cd rigguard

# 1. Install or upgrade (auto-detects GPU VBIOS limits, verifies SHA-256, configures Firewall & Scheduled Task)
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1

# 2. Configure wallet, distinct WORKER_NAME, and this machine's dedicated Telegram Bot
notepad C:\ProgramData\gpu-miner\config\secrets.env

# 3. Verify configuration, pool DNS, GPU & SMART disk telemetry
minner check-config

# 4. Test Telegram integration (optional)
minner test-alert

# 5. Start mining (defaults to Top #1 Pearl PRL via KRig 0% fee)
minner resume
```

**Uninstall (Windows — Administrator PowerShell):**
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1         # Keeps config & secrets.env
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1 -Purge  # Removes C:\ProgramData\gpu-miner completely
```

---

## CLI Reference

Identical commands across Linux (`sudo minner ...`) and Windows (Administrator PowerShell `minner ...`):

| Command | Description |
| :--- | :--- |
| `minner status` | Display live watchdog mode, active profile, hashrate, GPU/NVMe temps, and VRAM breakdown |
| `minner earnings` | Fetch live Kryptex Pool unpaid/paid balances and estimated USD / VND / BTC rates |
| `minner top` | Show live Top 5 coins ranked by **net profit** (after dev fee & power cost) using measured EMA benchmarks |
| `minner auto-switch [on\|off\|status]` | Toggle or inspect hysteresis-guarded net-profit auto-coin-switching |
| `minner switch <profile>` | Switch active coin/pool profile, adjust VRAM lock (`810 MHz` vs default), and regenerate `miner.env` |
| `minner clock <MHz>` | Update `lock_core_clock_mhz`, matched power limit, and thermal thresholds live |
| `minner oc [status\|off\|on --core N --mem M]` | Inspect, disable, or enable NVML Core/Memory clock offsets live |
| `minner pause [--duration 2h]` | Pause mining indefinitely or for a timed duration (`30m`, `2h`, `1d`) and restore default clocks |
| `minner resume` | Clear manual pause (or bypass boot delay) and resume mining |
| `minner unlock` | Reset the `LOCKED_THERMAL` circuit breaker after verifying cooling |
| `minner check-config` | Validate config/secrets, pool DNS reachability, and read-only GPU/NVMe telemetry |
| `minner test-alert` | Send a live status card to your configured Telegram chat |
| `minner logs [-f] [-n 50]` | View or follow miner & watchdog logs (`journalctl` on Linux, log files on Windows) |

---

## Telegram Bot Control

Each rig reads its own `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from `secrets.env`. You can share the same `MINER_WALLET` across rigs to consolidate payouts while controlling each machine independently.

- **Persistent Reply Keyboard:** `📊 Trạng thái`, `💰 Thu nhập`, `🏆 Top 5 Coin`, `⚡ Chỉnh Watt`, `⏸️ Tạm dừng`, `▶️ Tiếp tục`, `🎛️ Menu`
- **Slash Commands:** `/start`, `/menu`, `/status`, `/earnings`, `/top`, `/switch`, `/clock`, `/oc`, `/pause`, `/resume`, `/unlock`, `/help`
- **Inline Actions:** One-tap coin switching from the live Top 5 profitability table, 5-tier Watt/clock selector matched to the rig's GPU, masked inline PIN keypad for NVML Core/Memory OC presets (with passwordless 1-tap OC OFF), timed pause presets, and thermal breaker unlock.

---

## Project Structure

```text
rigguard/
├── config/
│   ├── config.example.toml                 # Linux default config (RTX 5060 Ti baseline)
│   ├── config.windows.rtx3060.example.toml # Windows default config (auto-calibrated on install)
│   ├── secrets.env.example                 # Linux secrets template
│   └── secrets.windows.env.example         # Windows secrets template
├── scripts/
│   ├── install.sh / uninstall.sh           # Linux systemd + eBPF installer/uninstaller
│   └── install.ps1 / uninstall.ps1         # Windows Firewall + ACL + Task Scheduler installer
├── systemd/
│   ├── gpu-miner.service.tmpl              # Hardened unprivileged miner sandbox unit
│   └── gpu-miner-watchdog.service.tmpl     # Watchdog + Telegram Bot daemon unit
├── src/minner/
│   ├── benchmarks.py                       # Atomic EMA benchmark store (measured hashrate & power)
│   ├── cli.py                              # Unified cross-platform CLI
│   ├── config.py                           # TOML/env loader, failover args, sanitizer & validator
│   ├── controller.py                       # Linux (systemd) & Windows host controllers (-lgc/-lmc/-rmc)
│   ├── earnings.py                         # Kryptex API earnings, dev fees & net-profit Top 5 calculator
│   ├── gpu_tiers.py                        # Dynamic 5-tier GPU clock/power/thermal & step-offset helpers
│   ├── notifier.py                         # Rate-limited Telegram alert sender
│   ├── nvml_oc.py                          # Zero-dep ctypes NVML Core/Memory clock offsets & presets
│   ├── platform_paths.py                   # OS paths & private atomic file writer
│   ├── policy.py                           # Pure functional watchdog state machine & soft step-down/up
│   ├── profit_switcher.py                  # Hysteresis-guarded net-profit auto-switcher evaluator
│   ├── telegram_bot.py                     # Interactive Telegram bot (reply + inline menus)
│   ├── telemetry.py                        # NVIDIA GPU, NVMe hwmon/SMART & hashrate readers
│   └── watchdog.py                         # Main polling loop, zero-hashrate recovery & daemon entrypoint
└── tests/                                  # Standard-library unit test suite
```

---

## Development & Testing

Run the full unit test suite with zero external packages:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Disclaimer

RigGuard manages third-party closed-source mining executables (`KRig`, `Rigel`) under strict OS sandboxing and thermal guardrails, but hardware operation remains your responsibility. Always verify fan curves, case airflow, and electricity costs before continuous mining, and never commit real `secrets.env` files.
