#Requires -RunAsAdministrator
<#
.SYNOPSIS
  Install or upgrade minner (cross-platform isolated NVIDIA GPU mining manager) on Windows.
.DESCRIPTION
  Sets up C:\ProgramData\gpu-miner with strict SHA256-verified KRig v1.8.2 & Rigel 1.23.2,
  Windows Firewall outbound LAN blocking, NTFS ACL locking, Windows Defender exclusion
  scoped ONLY to the miner bin folder, CLI wrapper on Machine PATH, and a hidden SYSTEM
  Scheduled Task for the watchdog + interactive Telegram Bot.
#>

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Ensure TLS 1.2+ for GitHub release downloads on Windows PowerShell 5.1
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
    # PowerShell 7+ handles TLS negotiation automatically
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoDir   = Split-Path -Parent $ScriptDir

$RigelVersion = "1.23.2"
$RigelZip     = "rigel-$RigelVersion-win.zip"
$RigelUrl     = "https://github.com/rigelminer/rigel/releases/download/$RigelVersion/$RigelZip"
$RigelSha256  = "0a35d37504e2595f2cd9bb25ae69eae39625be6f0ebbdbaf7427d4c381a7fd79"

$KrigVersion  = "1.8.2"
$KrigZip      = "krig-miner-$KrigVersion-win-x64.zip"
$KrigUrl      = "https://github.com/kryptex/krig-miner/releases/download/v$KrigVersion/$KrigZip"
$KrigSha256   = "c82155840127270abf9a41c8129a9e3d4559c32a6224982e86b39cafdc6663c4"

$BaseDir      = Join-Path $env:ProgramData "gpu-miner"
$BinDir       = Join-Path $BaseDir "bin"
$RigelDir     = Join-Path $BinDir "rigel"
$KrigDir      = Join-Path $BinDir "krig"
$SrcDir       = Join-Path $BaseDir "src"
$ConfigDir    = Join-Path $BaseDir "config"
$StateDir     = Join-Path $BaseDir "state"
$LogsDir      = Join-Path $BaseDir "logs"

$ConfigFile   = Join-Path $ConfigDir "config.toml"
$SecretsFile  = Join-Path $ConfigDir "secrets.env"
$MinerEnvFile = Join-Path $ConfigDir "miner.env"
$TaskName     = "MinnerGpuWatchdog"

function Resolve-PythonExe {
    $probes = @()
    foreach ($cmdName in @("python", "py")) {
        $found = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($found) {
            $probes += @{ Exe = $found.Source; IsPyLauncher = ($cmdName -eq "py") }
        }
    }
    foreach ($glob in @("$env:ProgramFiles\Python3*\python.exe", "C:\Python3*\python.exe")) {
        Get-Item -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object {
            $probes += @{ Exe = $_.FullName; IsPyLauncher = $false }
        }
    }
    foreach ($probe in $probes) {
        $argsList = if ($probe.IsPyLauncher) {
            @("-3", "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}|{sys.executable}')")
        } else {
            @("-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}|{sys.executable}')")
        }
        try {
            $out = & $probe.Exe @argsList 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $parts = ($out | Select-Object -First 1).Trim().Split("|")
                if ($parts.Count -eq 2) {
                    $ver = [Version]$parts[0]
                    if ($ver -ge [Version]"3.11") {
                        return $parts[1]
                    }
                }
            }
        } catch {
            continue
        }
    }
    throw "Python 3.11+ is required. Install Python 3.11+ for ALL USERS (with 'Add python.exe to PATH') from https://www.python.org/downloads/windows/"
}

function Resolve-NvidiaSmi {
    $found = Get-Command "nvidia-smi" -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $fallbacks = @(
        "$env:SystemRoot\System32\nvidia-smi.exe",
        "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe"
    )
    foreach ($p in $fallbacks) {
        if (Test-Path $p) { return $p }
    }
    throw "nvidia-smi.exe not found. Please install the latest NVIDIA Game Ready / Studio Driver first."
}

function Set-PrivateAcl {
    param([string]$TargetPath)
    if (-not (Test-Path $TargetPath)) {
        New-Item -ItemType Directory -Path $TargetPath -Force | Out-Null
    }
    & icacls.exe $TargetPath /inheritance:r /grant:r "NT AUTHORITY\SYSTEM:(OI)(CI)F" "BUILTIN\Administrators:(OI)(CI)F" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Failed setting NTFS ACL on $TargetPath"
    }
}

function Install-VerifiedZip {
    param(
        [string]$Label,
        [string]$Url,
        [string]$ZipName,
        [string]$ExpectedSha256,
        [string]$ExeName,
        [string]$DestDir
    )

    New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    $DestExe   = Join-Path $DestDir $ExeName
    $StampFile = Join-Path $DestDir ".installed_sha256"

    if ((Test-Path $DestExe) -and (Test-Path $StampFile)) {
        $stampLines = Get-Content -Path $StampFile -ErrorAction SilentlyContinue
        $curExeHash = (Get-FileHash -Path $DestExe -Algorithm SHA256).Hash.ToLowerInvariant()
        if (($stampLines -contains "exe=$curExeHash") -and ($stampLines -contains "zip=$($ExpectedSha256.ToLowerInvariant())")) {
            Write-Host "  -> Verified existing $Label integrity; skipping download."
            return
        }
        Write-Host "  -> Existing $Label version/checksum changed; re-downloading..."
    }

    $TmpDir = Join-Path $env:TEMP ("minner_dl_" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    try {
        $ZipPath = Join-Path $TmpDir $ZipName
        Write-Host "  -> Downloading $Label..."
        Invoke-WebRequest -Uri $Url -OutFile $ZipPath -UseBasicParsing
        $ActualSha = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($ActualSha -ne $ExpectedSha256.ToLowerInvariant()) {
            throw "SHA256 mismatch for $ZipName! Expected $ExpectedSha256, got $ActualSha"
        }
        $ExtractDir = Join-Path $TmpDir "extracted"
        Expand-Archive -Path $ZipPath -DestinationPath $ExtractDir -Force
        $FoundExe = Get-ChildItem -Path $ExtractDir -Recurse -Filter $ExeName -File | Select-Object -First 1
        if (-not $FoundExe) {
            throw "Could not locate '$ExeName' inside $ZipName"
        }
        # Copy the executable and any sibling runtime DLLs if present
        Copy-Item -Path $FoundExe.FullName -Destination $DestExe -Force
        Get-ChildItem -Path $FoundExe.DirectoryName -Filter "*.dll" -File -ErrorAction SilentlyContinue | ForEach-Object {
            Copy-Item -Path $_.FullName -Destination (Join-Path $DestDir $_.Name) -Force
        }
        $InstalledExeHash = (Get-FileHash -Path $DestExe -Algorithm SHA256).Hash.ToLowerInvariant()
        @(
            "exe=$InstalledExeHash"
            "zip=$($ExpectedSha256.ToLowerInvariant())"
        ) | Set-Content -Path $StampFile -Encoding UTF8
    } finally {
        if (Test-Path $TmpDir) {
            Remove-Item -Path $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host "[1/8] Checking Python 3.11+ and NVIDIA GPU driver..."
$PythonExe = Resolve-PythonExe
$NvidiaSmi = Resolve-NvidiaSmi
Write-Host "  -> Python    : $PythonExe"
Write-Host "  -> nvidia-smi: $NvidiaSmi"

if ($PythonExe -like "$env:USERPROFILE*") {
    Write-Warning "Python is installed inside your user profile ($PythonExe). Ensure NT AUTHORITY\SYSTEM can read it, or install Python for All Users if the Scheduled Task fails to start."
}

$GpuName = "NVIDIA GPU"
$MinPl = $null; $DefPl = $null; $MaxPl = $null
try {
    $hwRaw = (& $NvidiaSmi --query-gpu=name,power.min_limit,power.default_limit,power.max_limit,clocks.max.graphics,memory.total --format=csv,noheader,nounits | Select-Object -First 1)
    if ($hwRaw) {
        $p = $hwRaw.Split(",") | ForEach-Object { $_.Trim() }
        if ($p.Count -ge 6) {
            $GpuName = $p[0]
            $MinPl   = [int][Math]::Round([double]$p[1])
            $DefPl   = [int][Math]::Round([double]$p[2])
            $MaxPl   = [int][Math]::Round([double]$p[3])
            Write-Host "  -> Detected  : $GpuName (VBIOS PL $MinPl-$DefPl-${MaxPl}W, Max Clock $($p[4]) MHz, VRAM $($p[5]) MiB)"
        }
    }
} catch {
    Write-Warning "Could not query detailed GPU VBIOS limits; using RTX 3060 defaults."
}

Write-Host "[2/8] Stopping existing watchdog task (if upgrading) and creating directories..."
$ExistingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($ExistingTask) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}
foreach ($exeProc in @("krig-miner", "rigel")) {
    Get-Process -Name $exeProc -ErrorAction SilentlyContinue | Where-Object {
        $_.Path -and $_.Path.StartsWith($BinDir, [System.StringComparison]::OrdinalIgnoreCase)
    } | Stop-Process -Force -ErrorAction SilentlyContinue
}

foreach ($d in @($BaseDir, $BinDir, $RigelDir, $KrigDir, $SrcDir, $LogsDir)) {
    New-Item -ItemType Directory -Path $d -Force | Out-Null
}
Set-PrivateAcl -TargetPath $ConfigDir
Set-PrivateAcl -TargetPath $StateDir

Write-Host "[3/8] Adding scoped Windows Defender exclusion for $BinDir..."
try {
    Add-MpPreference -ExclusionPath $BinDir -ErrorAction Stop
    Write-Host "  -> Added Defender exclusion for $BinDir only."
} catch {
    Write-Warning "Could not automatically add Windows Defender exclusion ($($_.Exception.Message)). If Windows Defender quarantines krig-miner.exe or rigel.exe, add '$BinDir' manually in Windows Security -> Exclusions."
}

Write-Host "[4/8] Installing & verifying Rigel $RigelVersion and KRig $KrigVersion (strict SHA256)..."
Install-VerifiedZip -Label "Rigel $RigelVersion" -Url $RigelUrl -ZipName $RigelZip -ExpectedSha256 $RigelSha256 -ExeName "rigel.exe" -DestDir $RigelDir
Install-VerifiedZip -Label "KRig $KrigVersion"   -Url $KrigUrl  -ZipName $KrigZip  -ExpectedSha256 $KrigSha256  -ExeName "krig-miner.exe" -DestDir $KrigDir

Write-Host "[5/8] Deploying Python watchdog & CLI source to $SrcDir..."
$DestMinnerSrc = Join-Path $SrcDir "minner"
if (Test-Path $DestMinnerSrc) {
    Remove-Item -Path $DestMinnerSrc -Recurse -Force
}
Copy-Item -Path (Join-Path $RepoDir "src\minner") -Destination $DestMinnerSrc -Recurse -Force

Write-Host "[6/8] Initializing config.toml, secrets.env, and probing Windows disk temperature sensor..."
$ExampleCfg     = Join-Path $RepoDir "config\config.windows.rtx3060.example.toml"
$ExampleSecrets = Join-Path $RepoDir "config\secrets.windows.env.example"

if (-not (Test-Path $ConfigFile)) {
    $cfgText = Get-Content -Path $ExampleCfg -Raw -Encoding UTF8
    if ($null -ne $MinPl -and $null -ne $DefPl -and $null -ne $MaxPl -and $MinPl -ge 40 -and $MaxPl -ge $MinPl) {
        $cfgText = ([regex]'(?m)^(\s*min_power_limit_w\s*=\s*)\d+').Replace($cfgText, "`${1}$MinPl", 1)
        $cfgText = ([regex]'(?m)^(\s*default_power_limit_w\s*=\s*)\d+').Replace($cfgText, "`${1}$DefPl", 1)
        $cfgText = ([regex]'(?m)^(\s*max_power_limit_w\s*=\s*)\d+').Replace($cfgText, "`${1}$MaxPl", 1)
        $initPl = [Math]::Max($MinPl, [Math]::Min($MaxPl, 125))
        $cfgText = ([regex]'(?m)^(\s*power_limit_w\s*=\s*)\d+').Replace($cfgText, "`${1}$initPl", 1)
    }

    # Probe Windows disk SMART temperature support
    $diskTempOk = $false
    try {
        $temps = Get-PhysicalDisk | Get-StorageReliabilityCounter | Where-Object { $_.Temperature -gt 0 } | Select-Object -ExpandProperty Temperature
        if ($temps) { $diskTempOk = $true }
    } catch {
        $diskTempOk = $false
    }
    if (-not $diskTempOk) {
        Write-Warning "Windows StorageReliabilityCounter did not return a disk temperature on this PC. Setting nvme_monitoring = false in config.toml so GPU thermal watchdog still runs cleanly."
        $cfgText = ([regex]'(?m)^(\s*nvme_monitoring\s*=\s*)true').Replace($cfgText, '${1}false', 1)
    } else {
        Write-Host "  -> Windows disk SMART temperature sensor verified."
    }

    [System.IO.File]::WriteAllText($ConfigFile, $cfgText, (New-Object System.Text.UTF8Encoding($false)))
} else {
    $env:PYTHONPATH = $SrcDir
    & $PythonExe -m minner.cli --config $ConfigFile sync-profiles --example $ExampleCfg
}

if (-not (Test-Path $SecretsFile)) {
    Copy-Item -Path $ExampleSecrets -Destination $SecretsFile -Force
}

$env:PYTHONPATH = $SrcDir
& $PythonExe -m minner.cli --config $ConfigFile --secrets $SecretsFile --miner-env $MinerEnvFile render-env
Set-PrivateAcl -TargetPath $ConfigDir
Set-PrivateAcl -TargetPath $StateDir

Write-Host "[7/8] Configuring Windows Firewall outbound LAN-block rules and minner CLI..."
$LanSubnets = @("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "fe80::/10", "fc00::/7")
$FwRules = @(
    @{ Name = "Minner-Block-LAN-KRig";  Program = (Join-Path $KrigDir  "krig-miner.exe") },
    @{ Name = "Minner-Block-LAN-Rigel"; Program = (Join-Path $RigelDir "rigel.exe") }
)
foreach ($rule in $FwRules) {
    Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
    New-NetFirewallRule `
        -DisplayName $rule.Name `
        -Direction Outbound `
        -Action Block `
        -Program $rule.Program `
        -RemoteAddress $LanSubnets `
        -Profile Any `
        -Enabled True | Out-Null
}

# Create minner.cmd CLI shim and add to Machine PATH
$MinnerCmd = Join-Path $BinDir "minner.cmd"
$CmdBody = @"
@echo off
setlocal
set "PYTHONPATH=$SrcDir"
"$PythonExe" -m minner.cli %*
"@
[System.IO.File]::WriteAllText($MinnerCmd, $CmdBody, (New-Object System.Text.UTF8Encoding($false)))

$MachinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$PathEntries = @()
if ($MachinePath) { $PathEntries = $MachinePath.Split(";") | Where-Object { $_ -ne "" } }
if (-not ($PathEntries | Where-Object { $_.TrimEnd("\") -ieq $BinDir.TrimEnd("\") })) {
    $NewPath = ($PathEntries + $BinDir) -join ";"
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "Machine")
    $env:Path = "$env:Path;$BinDir"
    Write-Host "  -> Added $BinDir to Machine PATH."
}

Write-Host "[8/8] Registering & starting hidden SYSTEM Scheduled Task '$TaskName'..."
$EntryPy = Join-Path $BinDir "watchdog_entry.py"
$EntryCode = @"
import sys
sys.path.insert(0, r"$SrcDir")
from minner.watchdog import main
raise SystemExit(main())
"@
[System.IO.File]::WriteAllText($EntryPy, $EntryCode, (New-Object System.Text.UTF8Encoding($false)))

$WatchdogLog = Join-Path $LogsDir "watchdog.log"
$TaskArgs = "`"$EntryPy`" --config `"$ConfigFile`" --secrets `"$SecretsFile`" --miner-env `"$MinerEnvFile`" --log-file `"$WatchdogLog`""

$Action    = New-ScheduledTaskAction -Execute $PythonExe -Argument $TaskArgs -WorkingDirectory $BaseDir
$Trigger   = New-ScheduledTaskTrigger -AtStartup
$Principal = New-ScheduledTaskPrincipal -UserId "NT AUTHORITY\SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$Settings  = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -Hidden `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description "minner isolated NVIDIA GPU thermal watchdog and interactive Telegram Bot" `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName

Write-Host ""
Write-Host "=== Windows Installation / Upgrade Complete ===" -ForegroundColor Green
Write-Host "Next steps (in an Administrator PowerShell window):"
Write-Host "  1. Edit secrets (fill MINER_WALLET, WORKER_NAME, and this PC's TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID):"
Write-Host "       notepad `"$SecretsFile`""
Write-Host "  2. Verify config, DNS, GPU & disk telemetry:"
Write-Host "       minner check-config"
Write-Host "  3. Test Telegram Bot card:"
Write-Host "       minner test-alert"
Write-Host "  4. Start mining (defaults to Top #1 Pearl PRL via KRig 0% fee):"
Write-Host "       minner resume"
Write-Host "  5. Check live status & logs:"
Write-Host "       minner status"
Write-Host "       minner logs -f"
