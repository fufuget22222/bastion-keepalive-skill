# Register the bastion keepalive scheduled task (run with normal user rights, no UAC).
# Usage: powershell -ExecutionPolicy Bypass -File .\install-autostart.ps1
# Optional: -PythonExe "C:\path\pythonw.exe" -TaskName "Bastion-Keepalive" -Root "C:\bh-keepalive"
# NOTE: keep this file ASCII-only. Windows PowerShell 5.1 reads BOM-less files as ANSI and
#       non-ASCII comments can corrupt string parsing.
param(
    [string]$Root = '',
    [string]$PythonExe = '',
    [string]$TaskName = ''
)

$ErrorActionPreference = 'Stop'

if (-not $Root) {
    $Root = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
}
if (-not $Root) { throw 'Cannot resolve script directory, pass -Root explicitly.' }

$supervisor = Join-Path $Root 'bh-supervisor.py'
$configPath = Join-Path $Root 'bh-config.json'
$passPath   = Join-Path $Root 'bh-pass.txt'

if (-not (Test-Path -LiteralPath $supervisor -PathType Leaf)) { throw "Missing supervisor script: $supervisor" }
if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { throw "Missing config: $configPath (copy from bh-config.example.json)" }
try {
    $configText = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8
    $config = ConvertFrom-Json -InputObject $configText
} catch {
    throw "Cannot read JSON config: $configPath"
}
$fingerprint = ($config.PSObject.Properties | Where-Object Name -CEQ 'host_key_sha256').Value
# The last character of a 32-byte Base64 digest must have two zero padding bits.
if ($configText -notmatch '\A\s*\{' -or $fingerprint -isnot [string] -or
    $fingerprint -cnotmatch '\ASHA256:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]\z') {
    throw 'Set host_key_sha256 in bh-config.json to a verified OpenSSH SHA256 fingerprint before installing.'
}
if (-not (Test-Path -LiteralPath $passPath -PathType Leaf)) { throw "Missing password file: $passPath" }

if (-not $TaskName) {
    $TaskName = $config.task_name
    if (-not $TaskName) { $TaskName = 'Bastion-Keepalive' }
}

# Locate pythonw.exe (GUI subsystem: no console window will pop up).
if (-not $PythonExe) {
    $py = Get-Command python -ErrorAction SilentlyContinue
    if ($py) { $PythonExe = Join-Path (Split-Path -Parent $py.Source) 'pythonw.exe' }
}
if (-not $PythonExe -or -not (Test-Path -LiteralPath $PythonExe)) {
    throw 'pythonw.exe not found. Pass -PythonExe with the full path to pythonw.exe (not python.exe, not powershell.exe).'
}
if ((Split-Path -Leaf $PythonExe) -ne 'pythonw.exe') {
    Write-Warning "Use pythonw.exe instead of $PythonExe, otherwise Windows Terminal will take over and show a window you cannot close."
}

$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $PythonExe -Argument ('"{0}"' -f $supervisor) -WorkingDirectory $Root
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$triggerWatchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -Priority 4

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($triggerLogon, $triggerWatchdog) `
    -Principal $principal -Settings $settings `
    -Description 'Bastion SSH keepalive; supervisor relaunches session after exit. Password: bh-pass.txt, SMS code: sms-code.txt.' `
    -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3

$task = Get-ScheduledTask -TaskName $TaskName
[pscustomobject]@{
    TaskName = $task.TaskName
    State    = [string]$task.State
    RunAs    = $currentUser
    Pythonw  = $PythonExe
    Root     = $Root
}
