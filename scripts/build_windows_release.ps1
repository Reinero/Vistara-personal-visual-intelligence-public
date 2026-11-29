param([string]$OutputDirectory)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (!$OutputDirectory) { $OutputDirectory = Join-Path $repo 'dist' }
$output = [IO.Path]::GetFullPath($OutputDirectory)
New-Item -ItemType Directory -Force -Path $output | Out-Null

$framework = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319'
$compiler = Join-Path $framework 'csc.exe'
$references = @('System.Windows.Forms.dll', 'System.IO.Compression.dll', 'Microsoft.CSharp.dll') |
    ForEach-Object { '/reference:' + (Join-Path $framework $_) }
$revision = git -C $repo rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $revision -notmatch '^[0-9a-f]{40}$') { throw 'Git revision unavailable.' }
$metadata = (git -C $repo show "$($revision):pyproject.toml") -join [char]10
if ($LASTEXITCODE -ne 0 -or $metadata -notmatch '(?m)^version = "([0-9]+\.[0-9]+\.[0-9]+)"$') {
    throw 'Expected a numeric release version in pyproject.toml.'
}
$version = $Matches[1]
$filename = "Vistara-pvi-$version-windows-x64-setup.exe"
$temporary = Join-Path ([IO.Path]::GetTempPath()) ('pvi-release-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $temporary | Out-Null
$payload = Join-Path $temporary 'payload.zip'
$identity = Join-Path $temporary 'ReleaseIdentity.cs'
$source = Join-Path $temporary 'WindowsSetup.cs'
$binary = Join-Path $temporary $filename
try {
    git -C $repo archive --format=zip "--output=$payload" $revision -- `
        .python-version LICENSE README.md PVI.pyw Vistara-pvi.pyw __main__.py pyproject.toml uv.lock `
        configs migrations pvi_core services scripts/install_windows.ps1 scripts/initialize_windows_models.py
    if ($LASTEXITCODE -ne 0) { throw 'Could not archive the application.' }
    $entry = git -C $repo show "$($revision):scripts/WindowsSetup.cs"
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the committed setup source.' }
    $entry | Set-Content -LiteralPath $source -Encoding utf8
    @"
using System.Reflection;
[assembly: AssemblyTitle("Vistara-pvi Setup")]
[assembly: AssemblyVersion("$version.0")]
[assembly: AssemblyFileVersion("$version.0")]
internal static class ReleaseIdentity
{
    internal const string Version = "$version";
    internal const string Revision = "$revision";
}
"@ | Set-Content -LiteralPath $identity -Encoding utf8
    & $compiler /nologo /target:winexe /platform:x64 /optimize+ "/out:$binary" `
        "/resource:$payload,PVI.Payload.zip" @references $source $identity
    if ($LASTEXITCODE -ne 0) { throw 'Could not compile the Windows setup executable.' }
    $destination = Join-Path $output $filename
    Move-Item -LiteralPath $binary -Destination $destination -Force
    $digest = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash.ToLowerInvariant()
    "$digest *$filename" | Set-Content -LiteralPath (Join-Path $output 'SHA256SUMS.txt') -Encoding ascii
    Write-Host "$destination ($digest)"
} finally {
    foreach ($file in @($payload, $identity, $source, $binary)) {
        if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file }
    }
    Remove-Item -LiteralPath $temporary
}
