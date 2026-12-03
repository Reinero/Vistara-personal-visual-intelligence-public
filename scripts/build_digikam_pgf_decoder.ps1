param(
    [Parameter(Mandatory)][string]$DigiKamSource,
    [Parameter(Mandatory)][string]$Output
)
$ErrorActionPreference = 'Stop'
$library = (Resolve-Path -LiteralPath (Join-Path $DigiKamSource 'core/libs/pgfutils/libpgf')).Path
$source = Join-Path $PSScriptRoot 'digikam_pgf_decode.cpp'
$destination = [IO.Path]::GetFullPath($Output)
if (-not (Get-Command cl.exe -ErrorAction SilentlyContinue)) {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
    $vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vs) { throw 'MSVC x64 C++ Build Tools are required.' }
    Import-Module (Join-Path $vs 'Common7/Tools/Microsoft.VisualStudio.DevShell.dll')
    Enter-VsDevShell -VsInstallPath $vs -SkipAutomaticLocation -DevCmdArguments '-arch=x64 -host_arch=x64'
}
$objects = Join-Path ([IO.Path]::GetTempPath()) ('pvi-pgf-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $objects | Out-Null
New-Item -ItemType Directory -Path ([IO.Path]::GetDirectoryName($destination)) -Force | Out-Null
$librarySources = 'Decoder', 'Encoder', 'PGFimage', 'PGFstream', 'Subband', 'WaveletTransform' | ForEach-Object {
    Join-Path $library "$_.cpp"
}
Push-Location -LiteralPath $objects
try {
    '#define DIGIKAM_EXPORT' | Set-Content -LiteralPath (Join-Path $objects 'digikam_export.h') -Encoding ascii
    & cl.exe /nologo /O2 /EHsc /std:c++17 /MT /DNDEBUG /DWIN32 /DNOMINMAX "/I$objects" "/I$library" "/Fe:$destination" $source $librarySources
    if ($LASTEXITCODE -ne 0) { throw "PGF decoder compilation failed ($LASTEXITCODE)." }
} finally {
    Pop-Location
    Get-ChildItem -LiteralPath $objects -File | ForEach-Object { Remove-Item -LiteralPath $_.FullName }
    Remove-Item -LiteralPath $objects
}
