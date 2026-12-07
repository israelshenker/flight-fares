# What Task Scheduler runs every 15 minutes: loads the saved settings (setup-pc.ps1) and starts
# pc_check.py, which decides whether a check is due. Also usable by hand:
#   run-check.ps1               the same as a scheduled start
#   run-check.ps1 -Only verify  just check that the saved passphrase opens the data
#   run-check.ps1 -Only test    send a test email and push
param([string]$Only = "")
Set-Location $PSScriptRoot
$file = Join-Path $env:LOCALAPPDATA "flight-tracker\secrets.xml"
if (-not (Test-Path $file)) { Write-Host "No saved settings: run setup-pc.ps1 first."; exit 1 }
$secrets = Import-Clixml $file
foreach ($name in $secrets.Keys) {
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secrets[$name])
    try { Set-Item "Env:$name" ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
$env:PYTHONUTF8 = "1"

if ($Only -eq "verify") {
    python -c "import vault, json, pathlib; json.loads(vault.read_text(pathlib.Path('data/state.json'))); print('The passphrase opens the saved data.')"
    if ($LASTEXITCODE -ne 0) { Write-Host "The passphrase didn't open the data. Run setup-pc.ps1 again." }
    exit $LASTEXITCODE
}
if ($Only -eq "test") { python notify.py; exit $LASTEXITCODE }
python pc_check.py
exit $LASTEXITCODE
