param(
    [Parameter(Mandatory = $true)]
    [string]$CandidateRoot,
    [string]$OutputName = 'native_candidate.exe',
    [string]$BuildToolsRoot
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$buildRoot = [IO.Path]::GetFullPath((Join-Path $projectRoot 'build'))
$candidatePath = [IO.Path]::GetFullPath((Join-Path $projectRoot $CandidateRoot))
$candidateParent = [IO.Path]::GetDirectoryName($candidatePath)
$candidateName = [IO.Path]::GetFileName($candidatePath)
$sourcePath = Join-Path $PSScriptRoot 'native_window.cpp'
$jsonPath = Join-Path $PSScriptRoot 'mini_json.h'

if (-not [string]::Equals($candidateParent, $buildRoot, [StringComparison]::OrdinalIgnoreCase) -or
    -not $candidateName.StartsWith('candidate-', [StringComparison]::OrdinalIgnoreCase)) {
    throw 'CandidateRoot must be a direct build\candidate-* directory.'
}
if ($OutputName -notmatch '^[A-Za-z0-9_.-]+\.exe$') { throw 'OutputName must be an executable file name.' }
if (-not (Test-Path -LiteralPath $candidatePath -PathType Container)) {
    New-Item -ItemType Directory -Force -Path $candidatePath | Out-Null
}
$nativePath = Join-Path $candidatePath 'native'
New-Item -ItemType Directory -Force -Path $nativePath | Out-Null
if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf) -or -not (Test-Path -LiteralPath $jsonPath -PathType Leaf)) {
    throw 'Native host sources are missing.'
}
if (-not $BuildToolsRoot) {
    $vswhereCandidates = @(
        (Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'),
        (Join-Path $env:ProgramFiles 'Microsoft Visual Studio\Installer\vswhere.exe')
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) }
    foreach ($vswhere in $vswhereCandidates) {
        $discovered = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
        if ($LASTEXITCODE -eq 0 -and $discovered) { $BuildToolsRoot = $discovered.Trim(); break }
    }
    if (-not $BuildToolsRoot) {
        $BuildToolsRoot = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\2022\BuildTools'
    }
}
$vcvars = Join-Path $BuildToolsRoot 'VC\Auxiliary\Build\vcvars64.bat'
if (-not (Test-Path -LiteralPath $vcvars -PathType Leaf)) { throw "Visual Studio C++ Build Tools not found. Install the MSVC x64/x86 build tools and Windows SDK, or pass -BuildToolsRoot. Checked: $vcvars" }

Copy-Item -LiteralPath $sourcePath,$jsonPath -Destination $nativePath -Force
$sourceName = Join-Path $nativePath 'native_window.cpp'
$outputName = Join-Path $nativePath $OutputName
$objectName = Join-Path $nativePath 'native_window.obj'
$compile = 'call "{0}" && cl /nologo /utf-8 /EHsc /std:c++17 /O2 /Fo:"{3}" "{1}" /link user32.lib gdi32.lib comctl32.lib shell32.lib /out:"{2}"' -f $vcvars,$sourceName,$outputName,$objectName
$originalPath = $env:Path
$env:Path = (($originalPath -split ';' | Where-Object { $_ -and $_ -notmatch 'codex-runtimes|OpenAI\.Codex(?:PrimaryRuntime\.|_)|poppler' }) -join ';')
try {
    & $env:ComSpec /d /s /c $compile
    $compileExitCode = $LASTEXITCODE
}
finally {
    $env:Path = $originalPath
}
if ($compileExitCode -ne 0) { throw "Native host build failed with exit code $compileExitCode." }
Write-Output $outputName
