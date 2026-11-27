param(
    [string]$CandidateRoot = "build\candidate-native-20261122"
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$buildRoot = [System.IO.Path]::GetFullPath((Join-Path $projectRoot 'build'))
$target = [System.IO.Path]::GetFullPath((Join-Path $projectRoot $CandidateRoot))
$candidatePrefix = $buildRoot.TrimEnd('\') + '\candidate-'
if (-not $target.StartsWith($candidatePrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "CandidateRoot must resolve beneath build\candidate-*"
}

$nativeTarget = Join-Path $target 'native'
New-Item -ItemType Directory -Force -Path $nativeTarget | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'refresh_worker.py') -Destination $nativeTarget
Copy-Item -LiteralPath (Join-Path $projectRoot 'monitor_presentation.py') -Destination $target
Copy-Item -LiteralPath (Join-Path $projectRoot 'app.py') -Destination $target
Copy-Item -LiteralPath (Join-Path $projectRoot 'quota_logic.py') -Destination $target
Write-Output "Headless refresh candidate assets staged at $target"
