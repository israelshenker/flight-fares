# Turns the automatic checks off (removes the scheduled task start-checks.ps1 made).
# A check that is already running finishes; nothing new starts.
$name = "Flight tracker checks"
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host "Checks are off."
} else {
    Write-Host "Checks were already off."
}
