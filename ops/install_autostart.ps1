# Registra l'avvio del bot all'accesso a Windows, per l'utente corrente.
#   powershell -ExecutionPolicy Bypass -File ops\install_autostart.ps1
#   powershell -ExecutionPolicy Bypass -File ops\install_autostart.ps1 -Remove
param([switch]$Remove)

$taskName = "AdaptiveBot"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Output "Avvio automatico rimosso."
    return
}

$bat = Join-Path $PSScriptRoot "start_bot.bat"
$action = New-ScheduledTaskAction -Execute $bat -WorkingDirectory (Split-Path $PSScriptRoot)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output "Avvio automatico registrato: il bot parte al prossimo accesso a Windows."
