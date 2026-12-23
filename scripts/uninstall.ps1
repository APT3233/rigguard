#Requires -RunAsAdministrator
<#
.SYNOPSIS
  Uninstall minner from Windows and restore GPU clocks/power limit to factory default.
.PARAMETER Purge
  Also delete C:\ProgramData\gpu-miner\config (config.toml and secrets.env).
#>

[CmdletBinding()]
param(
    [switch]$Purge
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Continue"

$BaseDir    = Join-Path $env:ProgramData "gpu-miner"
$BinDir     = Join-Path $BaseDir "bin"
$ConfigFile = Join-Path $BaseDir "config\config.toml"
$TaskName   = "MinnerGpuWatchdog"

Write-Host "[1/5] Stopping and removing Scheduled Task '$TaskName'..."
$Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($Task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
}

Write-Host "[2/5] Stopping miner processes (if running) and restoring GPU clocks/power limit..."
$PidFile = Join-Path $BaseDir "state\miner.pid"
if (Test-Path $PidFile) {
    $rawPid = (Get-Content -Path $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($rawPid -match '^\d+$') {
        & taskkill.exe /PID $rawPid /T /F 2>$null | Out-Null
    }
}
foreach ($exeProc in @("krig-miner", "rigel")) {
    Get-Process -Name $exeProc -ErrorAction SilentlyContinue | Where-Object {
        $_.Path -and $_.Path.StartsWith($BinDir, [System.StringComparison]::OrdinalIgnoreCase)
    } | Stop-Process -Force -ErrorAction SilentlyContinue
}

$NvidiaSmi = Get-Command "nvidia-smi" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source
if (-not $NvidiaSmi -and (Test-Path "$env:SystemRoot\System32\nvidia-smi.exe")) {
    $NvidiaSmi = "$env:SystemRoot\System32\nvidia-smi.exe"
}
if ($NvidiaSmi) {
    $DefaultPl = 170
    if (Test-Path $ConfigFile) {
        $m = Select-String -Path $ConfigFile -Pattern '^\s*default_power_limit_w\s*=\s*(\d+)' | Select-Object -First 1
        if ($m) { $DefaultPl = [int]$m.Matches[0].Groups[1].Value }
    } else {
        try {
            $plOut = (& $NvidiaSmi --query-gpu=power.default_limit --format=csv,noheader,nounits | Select-Object -First 1)
            if ($plOut) { $DefaultPl = [int][Math]::Round([double]$plOut.Trim()) }
        } catch {}
    }
    $PyExe = Get-Command "python" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source
    if ($PyExe -and (Test-Path (Join-Path $BaseDir "src\minner\nvml_oc.py"))) {
        try {
            $env:PYTHONPATH = (Join-Path $BaseDir "src")
            & $PyExe -c "from minner.nvml_oc import reset_nvml_clock_offsets; reset_nvml_clock_offsets()" 2>$null | Out-Null
        } catch {}
    }
    & $NvidiaSmi -rgc | Out-Null
    & $NvidiaSmi -rmc | Out-Null
    & $NvidiaSmi -pl $DefaultPl | Out-Null
    Write-Host "  -> GPU clocks unlocked and power limit reset to ${DefaultPl}W."
}

Write-Host "[3/5] Removing Windows Firewall rules and Defender exclusion..."
foreach ($ruleName in @("Minner-Block-LAN-KRig", "Minner-Block-LAN-Rigel")) {
    Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
}
try {
    Remove-MpPreference -ExclusionPath $BinDir -ErrorAction SilentlyContinue
} catch {}

Write-Host "[4/5] Removing $BinDir from Machine PATH..."
$MachinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
if ($MachinePath) {
    $Filtered = $MachinePath.Split(";") | Where-Object {
        $_ -ne "" -and ($_.TrimEnd("\") -ine $BinDir.TrimEnd("\"))
    }
    [Environment]::SetEnvironmentVariable("Path", ($Filtered -join ";"), "Machine")
}

Write-Host "[5/5] Removing installed files..."
foreach ($sub in @("bin", "src", "logs", "state")) {
    $target = Join-Path $BaseDir $sub
    if (Test-Path $target) {
        Remove-Item -Path $target -Recurse -Force -ErrorAction SilentlyContinue
    }
}
if ($Purge) {
    if (Test-Path $BaseDir) {
        Remove-Item -Path $BaseDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Host "OK: Fully purged $BaseDir (including config.toml and secrets.env)." -ForegroundColor Green
} else {
    Write-Host "OK: Uninstalled minner. Preserved $BaseDir\config (use -Purge to remove)." -ForegroundColor Green
}
