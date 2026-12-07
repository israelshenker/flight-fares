# One-time setup for running the price checks on this PC. Run it yourself in PowerShell:
#   powershell -ExecutionPolicy Bypass -File "C:\Users\israe\flight-tracker\setup-pc.ps1"
# It installs the Python packages the tracker needs, then asks for your passphrase and alert
# settings (typing is hidden). They are saved encrypted with your Windows login
# (only your Windows account on this PC can read them) in
# %LOCALAPPDATA%\flight-tracker\secrets.xml, never in the tracker folder or on GitHub.
# Run it again any time to change them.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "Installing the Python packages..."
python -m pip install -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { Write-Host "Installing failed; see the message above."; exit 1 }

$dir = Join-Path $env:LOCALAPPDATA "flight-tracker"
New-Item -ItemType Directory -Force $dir | Out-Null
$file = Join-Path $dir "secrets.xml"

Write-Host ""
Write-Host "Now the same values that were saved on GitHub before. Typing is hidden."
Write-Host "Press Enter on an empty line to skip one."
$secrets = @{}
foreach ($name in "DATA_KEY", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "ALERT_EMAIL_TO", "NTFY_TOPIC") {
    $label = @{
        DATA_KEY = "Fare page passphrase (DATA_KEY)";
        GMAIL_ADDRESS = "Gmail address that sends the alerts (GMAIL_ADDRESS)";
        GMAIL_APP_PASSWORD = "Gmail app password (GMAIL_APP_PASSWORD)";
        ALERT_EMAIL_TO = "Address alerts go to, if different (ALERT_EMAIL_TO)";
        NTFY_TOPIC = "ntfy push topic (NTFY_TOPIC)"
    }[$name]
    $value = Read-Host $label -AsSecureString
    if ($value.Length -gt 0) { $secrets[$name] = $value }
}
$secrets | Export-Clixml -Path $file
Write-Host ""
Write-Host "Saved $($secrets.Count) settings."

# Check the passphrase against the data before going further.
& (Join-Path $PSScriptRoot "run-check.ps1") -Only "verify"
if ($LASTEXITCODE -ne 0) { exit 1 }
Write-Host ""
Write-Host "Done. Tell Claude the setup finished."
