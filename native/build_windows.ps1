param(
    [string]$CandidateRoot = 'build\candidate-native-release',
    [string]$PythonExe,
    [string]$BuildToolsRoot
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$buildRoot = [IO.Path]::GetFullPath((Join-Path $projectRoot 'build'))
$candidatePath = [IO.Path]::GetFullPath((Join-Path $projectRoot $CandidateRoot))
if ([IO.Path]::GetDirectoryName($candidatePath) -ne $buildRoot -or
    -not [IO.Path]::GetFileName($candidatePath).StartsWith('candidate-', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'CandidateRoot must be a direct build\candidate-* directory.'
}
if (Test-Path -LiteralPath $candidatePath) { throw "Candidate output already exists; choose a new CandidateRoot: $candidatePath" }

if (-not $PythonExe) {
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if (-not $launcher) { throw 'Python 3.14.6 is required. Install it with the py launcher, or pass -PythonExe.' }
    & $launcher.Source -3.14 -c 'import sys; assert sys.version_info[:3] == (3, 14, 6); print(sys.executable)'
    if ($LASTEXITCODE -ne 0) { throw 'Python launcher could not start Python 3.14.6.' }
    $PythonExe = (& $launcher.Source -3.14 -c 'import sys; print(sys.executable)').Trim()
}
$PythonExe = [IO.Path]::GetFullPath($PythonExe)
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python executable not found: $PythonExe" }
$pythonVersion = & $PythonExe -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")'
if ($LASTEXITCODE -ne 0 -or $pythonVersion.Trim() -ne '3.14.6') { throw 'The build Python must be CPython 3.14.6 to keep the frozen runtime dependency set fixed.' }

New-Item -ItemType Directory -Force -Path $buildRoot | Out-Null
$buildEnvironment = Join-Path $buildRoot 'tools-venv'
if (-not (Test-Path -LiteralPath $buildEnvironment -PathType Container)) {
    & $PythonExe -m venv $buildEnvironment
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated build environment.' }
}
$buildPython = Join-Path $buildEnvironment 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $buildPython -PathType Leaf)) { throw "Build environment is incomplete: $buildPython" }
$venvVersion = & $buildPython -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")'
if ($LASTEXITCODE -ne 0 -or $venvVersion.Trim() -ne '3.14.6') { throw 'The existing build environment does not use Python 3.14.6.' }

& $buildPython -m pip install --disable-pip-version-check --requirement (Join-Path $projectRoot 'requirements-build.txt')
if ($LASTEXITCODE -ne 0) { throw 'Could not install the pinned PyInstaller build dependencies.' }

$relativeCandidate = [IO.Path]::GetRelativePath($projectRoot, $candidatePath)
$workerBuild = Join-Path $PSScriptRoot 'build_candidate_worker.ps1'
$hostBuild = Join-Path $PSScriptRoot 'build_native_host.ps1'
if ($BuildToolsRoot) {
    & $workerBuild -PythonExe $buildPython -CandidateRoot $relativeCandidate
    & $hostBuild -CandidateRoot $relativeCandidate -OutputName 'CodexCostMonitor.exe' -BuildToolsRoot $BuildToolsRoot
} else {
    & $workerBuild -PythonExe $buildPython -CandidateRoot $relativeCandidate
    & $hostBuild -CandidateRoot $relativeCandidate -OutputName 'CodexCostMonitor.exe'
}
if ($LASTEXITCODE -ne 0) { throw 'The native host build failed.' }

$workerSource = Join-Path $candidatePath 'native\worker'
$runtimeWorker = Join-Path $candidatePath 'native-runtime\worker'
if (-not (Test-Path -LiteralPath (Join-Path $workerSource 'refresh_worker.exe') -PathType Leaf)) {
    throw 'The frozen worker output is missing.'
}
if (-not (Test-Path -LiteralPath (Join-Path $candidatePath 'native\CodexCostMonitor.exe') -PathType Leaf)) {
    throw 'The native host output is missing.'
}
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $runtimeWorker) | Out-Null
Move-Item -LiteralPath $workerSource -Destination $runtimeWorker
Move-Item -LiteralPath (Join-Path $candidatePath 'native\CodexCostMonitor.exe') -Destination (Join-Path $candidatePath 'CodexCostMonitor.exe')
New-Item -ItemType Directory -Force -Path (Join-Path $candidatePath 'data') | Out-Null
Copy-Item -LiteralPath (Join-Path $projectRoot 'LICENSE') -Destination $candidatePath
$licensesPath = Join-Path $candidatePath 'licenses'
& $buildPython (Join-Path $PSScriptRoot 'collect_build_licenses.py') $licensesPath
if ($LASTEXITCODE -ne 0) { throw 'Could not collect Python and build tool license files.' }
Move-Item -LiteralPath (Join-Path $licensesPath 'THIRD_PARTY_NOTICES.txt') -Destination (Join-Path $candidatePath 'THIRD_PARTY_NOTICES.txt')

Write-Output "Portable Windows candidate built at $candidatePath"
