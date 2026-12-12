# ==============================================================================
# Register Windows Scheduled Task "Jarvis_System_Core"
# Runs silently At Logon with Highest (Administrator) privileges and zero UAC prompt.
# ==============================================================================

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonW = Join-Path $ProjectDir ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonW)) {
    $PythonW = Join-Path $ProjectDir "venv\Scripts\pythonw.exe"
}
if (-not (Test-Path $PythonW)) {
    throw "Could not find pythonw.exe in .venv\Scripts or venv\Scripts under $ProjectDir"
}

$TaskName = "Jarvis_System_Core"
$CurrentPrincipal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$IsAdmin = $CurrentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $IsAdmin) {
    Write-Warning "Registering a task with RunLevel Highest requires an elevated Administrator PowerShell."
    Write-Host "Attempting elevated UAC prompt..." -ForegroundColor Cyan
    try {
        Start-Process -FilePath "powershell.exe" -Verb RunAs -Wait -ArgumentList @(
            "-NoProfile",
            "-ExecutionPolicy", "Bypass",
            "-File", "`"$PSCommandPath`""
        )
        exit $LASTEXITCODE
    } catch {
        Write-Error "Elevation declined or blocked: $_"
        exit 1
    }
}

$UserId = "$env:USERDOMAIN\$env:USERNAME"
$Action = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "main.py --minimized" `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId

$Principal = New-ScheduledTaskPrincipal `
    -UserId $UserId `
    -LogonType Interactive `
    -RunLevel Highest

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description "J.A.R.V.I.S. AI Desktop Core (Admin Silent Tray Boot)" `
    -Force | Out-Null

$Registered = Get-ScheduledTask -TaskName $TaskName
Write-Host "Scheduled Task '$($Registered.TaskName)' registered cleanly:" -ForegroundColor Green
Write-Host "  Trigger : AtLogOn ($UserId)"
Write-Host "  RunLevel: $($Registered.Principal.RunLevel)"
Write-Host "  Command : $PythonW main.py --minimized"
Write-Host "  WorkDir : $ProjectDir"
