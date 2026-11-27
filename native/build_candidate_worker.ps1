param(
    [Parameter(Mandatory = $true)][string]$PythonExe,
    [string]$CandidateRoot = "build\candidate-native-20261122"
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$buildRoot = [System.IO.Path]::GetFullPath((Join-Path $projectRoot 'build'))
$candidate = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $CandidateRoot))
$candidatePrefix = $buildRoot.TrimEnd('\') + '\candidate-'
if (-not $candidate.StartsWith($candidatePrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "CandidateRoot must resolve beneath build\candidate-*"
}
$pythonPath = [System.IO.Path]::GetFullPath($PythonExe)
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) { throw "PythonExe not found: $pythonPath" }

& (Join-Path $PSScriptRoot 'package_candidate.ps1') -CandidateRoot $CandidateRoot
$nativeTarget = Join-Path $candidate 'native'
$distRoot = Join-Path $nativeTarget 'frozen-dist'
$workRoot = Join-Path $nativeTarget 'frozen-work'
$frozenTarget = Join-Path $nativeTarget 'worker'
if (Test-Path -LiteralPath $frozenTarget) { throw "Frozen worker target already exists: $frozenTarget" }
New-Item -ItemType Directory -Force -Path $distRoot, $workRoot | Out-Null

$cleanPath = (($env:Path -split ';' | Where-Object { $_ -and $_ -notmatch 'codex-runtimes|OpenAI\.Codex(?:PrimaryRuntime\.|_)|poppler' }) -join ';')
$modulePath = $projectRoot
$logRoot = Join-Path $buildRoot 'logs'
New-Item -ItemType Directory -Force -Path $logRoot | Out-Null
$candidateName = Split-Path -Leaf $candidate
$stdoutLog = Join-Path $logRoot ($candidateName + '-worker-build-stdout.log')
$stderrLog = Join-Path $logRoot ($candidateName + '-worker-build-stderr.log')
$arguments = "-m PyInstaller --noconfirm --clean --distpath `"$distRoot`" --workpath `"$workRoot`" `"$(Join-Path $PSScriptRoot 'refresh_worker.spec')`""
$process = Start-Process -FilePath $pythonPath `
    -ArgumentList $arguments `
    -WorkingDirectory $projectRoot `
    -Environment @{ PATH = $cleanPath; PYTHONPATH = $modulePath } `
    -WindowStyle Hidden -Wait -PassThru `
    -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog
if ($process.ExitCode -ne 0) { throw "PyInstaller failed with exit code $($process.ExitCode). See $stderrLog" }

$builtRoot = Join-Path $distRoot 'refresh_worker'
$builtExe = Join-Path $builtRoot 'refresh_worker.exe'
if (-not (Test-Path -LiteralPath $builtExe -PathType Leaf)) { throw "Frozen worker executable missing: $builtExe" }
Move-Item -LiteralPath $builtRoot -Destination $frozenTarget
Write-Output "Frozen headless worker staged at $(Join-Path $frozenTarget 'refresh_worker.exe')"
