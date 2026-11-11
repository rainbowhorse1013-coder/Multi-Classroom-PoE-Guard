$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ScriptRoot
. (Join-Path $ScriptRoot 'bootstrap.ps1')

if (-not $env:A209_MQTT_PASSWORD) {
    $secure = Read-Host 'MQTT password' -AsSecureString
    $env:A209_MQTT_PASSWORD = [System.Net.NetworkCredential]::new('', $secure).Password
}
if (-not $env:A209_SSH_PASSWORD) {
    $secure = Read-Host 'Switch SSH password' -AsSecureString
    $env:A209_SSH_PASSWORD = [System.Net.NetworkCredential]::new('', $secure).Password
}

& $VenvPython (Join-Path $ScriptRoot 'multi_guard.py') --config (Join-Path $ScriptRoot 'config.json') --check-only
