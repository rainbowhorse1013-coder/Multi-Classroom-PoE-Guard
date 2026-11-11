$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ScriptRoot
try {
    . (Join-Path $ScriptRoot 'bootstrap.ps1')
    & $VenvPythonw (Join-Path $ScriptRoot 'tray_app.py')
} catch {
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($_.Exception.Message, 'Multi-Classroom PoE Guard - Startup Error', 'OK', 'Error') | Out-Null
    exit 1
}
