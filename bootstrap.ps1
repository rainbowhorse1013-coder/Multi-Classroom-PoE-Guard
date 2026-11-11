$ErrorActionPreference = 'Stop'

if (-not $ScriptRoot) {
    $ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
}
Set-Location -LiteralPath $ScriptRoot

function Test-PythonCandidate {
    param([string]$Executable, [string[]]$PrefixArgs = @())
    try {
        $text = & $Executable @PrefixArgs -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $text) { return $null }
        $version = [version]($text | Select-Object -Last 1)
        if ($version.Major -eq 3 -and $version.Minor -ge 9 -and $version.Minor -le 15) {
            return [pscustomobject]@{ Executable = $Executable; PrefixArgs = $PrefixArgs; Version = $version }
        }
    } catch {}
    return $null
}

$venvDir = Join-Path $ScriptRoot '.venv'
$VenvPython = Join-Path $venvDir 'Scripts\python.exe'
$VenvPythonw = Join-Path $venvDir 'Scripts\pythonw.exe'
$venvValid = $false
if ((Test-Path -LiteralPath $VenvPython) -and (Test-Path -LiteralPath $VenvPythonw)) {
    try {
        & $VenvPython -c "import sys; assert (3, 9) <= sys.version_info[:2] <= (3, 15)" 2>$null
        $venvValid = $LASTEXITCODE -eq 0
    } catch {}
}

if (-not $venvValid) {
    if (Test-Path -LiteralPath $venvDir) {
        $backup = Join-Path $ScriptRoot ('.venv-invalid-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
        Move-Item -LiteralPath $venvDir -Destination $backup
    }
    $candidate = $null
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) { $candidate = Test-PythonCandidate $pyLauncher.Source @('-3') }
    if (-not $candidate) {
        $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($pythonCommand) { $candidate = Test-PythonCandidate $pythonCommand.Source }
    }
    if (-not $candidate) {
        $searchRoots = @(
            (Join-Path $env:LOCALAPPDATA 'Programs\Python'),
            'C:\Program Files\Python',
            'C:\Program Files (x86)\Microsoft Visual Studio\Shared'
        )
        foreach ($root in $searchRoots) {
            if (-not (Test-Path -LiteralPath $root)) { continue }
            foreach ($file in Get-ChildItem -LiteralPath $root -Filter python.exe -File -Recurse -ErrorAction SilentlyContinue) {
                $candidate = Test-PythonCandidate $file.FullName
                if ($candidate) { break }
            }
            if ($candidate) { break }
        }
    }
    if (-not $candidate) {
        throw 'No supported Python found. Install 64-bit Python 3.9-3.15 and enable Add Python to PATH.'
    }
    $prefixArgs = @($candidate.PrefixArgs)
    & $candidate.Executable @prefixArgs -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create the Python virtual environment.' }
}

$requirementsPath = Join-Path $ScriptRoot 'requirements.txt'
$stampPath = Join-Path $venvDir '.requirements.sha256'
$currentHash = (Get-FileHash -LiteralPath $requirementsPath -Algorithm SHA256).Hash
$savedHash = if (Test-Path -LiteralPath $stampPath) { (Get-Content -Raw -LiteralPath $stampPath).Trim() } else { '' }
if ($currentHash -ne $savedHash) {
    & $VenvPython -m pip install --disable-pip-version-check -r $requirementsPath
    if ($LASTEXITCODE -ne 0) { throw 'Failed to install Python dependencies. Check the network and try again.' }
    Set-Content -LiteralPath $stampPath -Value $currentHash -Encoding ASCII
}
